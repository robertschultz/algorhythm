"""Persist one rolling curation session so a worker can resume its queue."""

from dataclasses import asdict
from datetime import datetime
import json
from pathlib import Path
from tempfile import NamedTemporaryFile

from hyphy_curator._vendor.hyphy_providers.catalog import ArtistRadio, Chart, ChartEntry, recording_from_json as recording
from hyphy_curator.curation import Selection, SetBrief, SetDirection, SetProposal
from hyphy_curator.evaluation import evaluate_proposal
from hyphy_curator.rolling import RollingCurator
from hyphy_curator.transition_evidence import StemFit, read_stem_evidence


def write_checkpoint(path, curator, proposal, *, started_tracks=0, searches=()):
    if proposal.brief != curator.brief or type(started_tracks) is not int or not 0 <= started_tracks <= len(proposal.selections):
        raise ValueError("Checkpoint must belong to the current queue and consumption position.")
    pair_rows = [
        {"outgoing":{"source":left[0], "recording_id":left[1]},
         "incoming":{"source":right[0], "recording_id":right[1]}, "stems":asdict(fit)}
        for (left,right), fit in curator.stem_evidence.items()
    ]
    payload = {
        "schema_version":1, "proposal":asdict(proposal), "started_tracks":started_tracks,
        "radio":asdict(curator.radio), "charts":[asdict(chart) for chart in curator.charts],
        "catalog":[asdict(track) for track in curator.catalog.values()],
        "searched_artists":sorted(curator.searched_artists), "searches":list(searches),
        "genre_pages":curator.genre_pages,
        "genre_refresh_after":curator.genre_refresh_after,
        "lookup_retry_after":curator.lookup_retry_after,
        "transition_evidence":{"schema_version":1, "pairs":pair_rows},
    }
    save_provider_state = getattr(curator.search, "checkpoint_state", None)
    if save_provider_state:
        payload["provider_state"] = save_provider_state()
    data = json.dumps(payload, default=lambda value:value.isoformat(), allow_nan=False).encode()
    path = Path(path)
    with NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", delete=False) as output:
        temporary = Path(output.name)
        try:
            output.write(data)
            output.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def read_checkpoint(path, search):
    payload = json.loads(Path(path).read_bytes())
    if type(payload.get("schema_version")) is not int or payload["schema_version"] != 1:
        raise ValueError("Unsupported rolling checkpoint version.")
    raw = payload["proposal"]
    evaluate_proposal(raw)
    brief = SetBrief(**{**raw["brief"], "genres":tuple(raw["brief"]["genres"])})
    direction = raw["direction"]
    raw_direction = SetDirection(**{**direction, "genres":tuple(direction["genres"]),
        "genre_evidence":tuple(tuple(pair) for pair in direction.get("genre_evidence", ()))})
    selections = tuple(Selection(**{**pick, "recording":recording(pick["recording"]),
        "reasons":tuple(pick["reasons"]), "stems":StemFit(**pick["stems"]) if pick.get("stems") else None,
    }) for pick in raw["selections"])
    proposal = SetProposal(brief, selections, raw["unfilled_seconds"], raw_direction,
                           opening_policy=raw.get("opening_policy", "curator"))
    started = payload["started_tracks"]
    if type(started) is not int or not 0 <= started <= len(selections):
        raise ValueError("Invalid saved queue consumption position.")
    saved = payload["radio"]
    radio = ArtistRadio(**{**saved, "observed_at":datetime.fromisoformat(saved["observed_at"]),
        "recordings":tuple(recording(row) for row in saved["recordings"]),
        "related_artists":tuple(tuple(pair) for pair in saved["related_artists"]),
        "listen_counts":tuple(tuple(pair) for pair in saved.get("listen_counts", ()))})
    charts = tuple(Chart(**{**row, "observed_at":datetime.fromisoformat(row["observed_at"]),
        "published_at":datetime.fromisoformat(row["published_at"]) if row.get("published_at") else None,
        "entries":tuple(ChartEntry(entry["rank"], recording(entry["recording"])) for entry in row["entries"]),
    }) for row in payload["charts"])
    catalog = [recording(row) for row in payload["catalog"]]
    curator = RollingCurator(brief, radio, search, charts, {row.ref:row for row in catalog},
                             set(payload["searched_artists"]), read_stem_evidence(payload["transition_evidence"]),
                             payload.get("genre_pages", {}),
                             {genre: datetime.fromisoformat(value)
                              for genre, value in payload.get("genre_refresh_after", {}).items()},
                             {query: datetime.fromisoformat(value)
                              for query, value in payload.get("lookup_retry_after", {}).items()})
    restore_provider_state = getattr(search, "restore_checkpoint_state", None)
    if restore_provider_state and "provider_state" in payload:
        restore_provider_state(payload["provider_state"])
    return curator, proposal, started, payload["searches"]
