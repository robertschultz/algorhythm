"""Command-line inspection of chart and curation evidence."""

import argparse
from dataclasses import asdict
from datetime import datetime, timezone
import json
from pathlib import Path
from urllib.error import URLError

from hyphy_curator.checkpoint import read_checkpoint, recording, write_checkpoint
from hyphy_curator.contributor_evidence import read_contributor_evidence
from hyphy_curator.curation import SetBrief, curate
from hyphy_curator.evaluation import compare_proposals, evaluate_proposal
from hyphy_curator.musicbrainz import resolve_artist
from hyphy_curator.rolling import RollingCurator
from hyphy_curator.transition_evidence import read_stem_evidence
from hyphy_curator._vendor.hyphy_providers.sources import (AppleMostPlayed, ItunesChristianGospel, ItunesDance,
                               ListenBrainzRadio, public_catalog_search)


def read_prepared_openers(path):
    payload = json.loads(path.read_bytes())
    if type(payload["schema_version"]) is not int or payload["schema_version"] != 1:
        raise ValueError("Unsupported prepared-opener contract.")
    result = {}
    for row in payload["openers"]:
        ref = row["source"], row["recording_id"]
        if not all(isinstance(value, str) and value.strip() for value in ref) or ref in result:
            raise ValueError("Every prepared opener needs a unique provider recording reference.")
        result[ref] = row["lead_seconds"]
    return result


def main():
    parser = argparse.ArgumentParser(prog="hyphy-curator", description=__doc__)
    chart_adapters = {
        "apple-music": AppleMostPlayed, "itunes-dance": ItunesDance, "itunes-christian": ItunesChristianGospel,
    }
    subcommands = parser.add_subparsers(dest="command", required=True)
    chart = subcommands.add_parser("chart")
    chart.add_argument("source", choices=chart_adapters)
    radio = subcommands.add_parser("artist-radio")
    plan = subcommands.add_parser("plan")
    evaluation = subcommands.add_parser("evaluate")
    evaluation.add_argument("proposal", type=Path)
    evaluation.add_argument("--baseline", type=Path, help="Compare with another proposal for the same brief")
    evaluation.add_argument("--expect-genre", action="append", default=[])
    evaluation.add_argument("--tempo-tolerance-percent", type=float, default=8.0)
    for command in (radio, plan):
        command.add_argument("artist")
        command.add_argument("--artist-id", help="Use an already resolved MusicBrainz artist identifier")
    plan.add_argument("--hours", type=float, default=2)
    plan.add_argument("--lead-seconds", type=int, default=150)
    plan.add_argument("--genre", action="append", default=[])
    plan.add_argument("--target-bpm", type=float)
    plan.add_argument("--chart", action="append", choices=chart_adapters, default=[])
    plan.add_argument("--catalog", type=Path, help="JSON array of normalized recording metadata")
    plan.add_argument("--prepared-openers", type=Path, help="Consumer-approved opener IDs and lead windows")
    plan.add_argument("--transition-evidence", type=Path, help="Measured overlap evidence for exact recording pairs")
    plan.add_argument("--contributor-evidence", type=Path, help="Sourced producer and remixer credits for exact editions")
    plan.add_argument("--rolling", action="store_true", help="Refill in batches with public catalog discovery")
    plan.add_argument("--max-search-requests", type=int, default=18, help="Total catalog search budget for this run")
    plan.add_argument("--checkpoint", type=Path, help="Save or resume a local rolling checkpoint")
    now = datetime.now(timezone.utc)
    args = parser.parse_args()
    discovery_log = None
    try:
        if args.command == "evaluate":
            proposal = json.loads(args.proposal.read_bytes())
            options = {"tempo_tolerance_percent": args.tempo_tolerance_percent}
            if args.baseline:
                baseline = json.loads(args.baseline.read_bytes())
                result = compare_proposals(baseline, proposal, args.expect_genre, **options)
            else:
                result = evaluate_proposal(proposal, args.expect_genre, **options)
            print(json.dumps(result, indent=2, allow_nan=False))
            return
        if args.command == "chart":
            output = chart_adapters[args.source]().chart(now)
        else:
            artist = args.artist.strip()
            if artist.casefold().startswith("play "):
                artist = artist[5:].strip()
            if args.command == "artist-radio":
                output = ListenBrainzRadio().radio(args.artist_id or resolve_artist(artist), artist, now)
            else:
                brief = SetBrief(artist, int(args.hours * 3600), args.lead_seconds, tuple(args.genre), args.target_bpm)
                if args.checkpoint and not args.rolling:
                    raise ValueError("--checkpoint requires rolling curation.")
                restoring = args.checkpoint and args.checkpoint.exists()
                candidates = tuple(recording(row) for row in json.loads(args.catalog.read_bytes())) if args.catalog else ()
                openers = read_prepared_openers(args.prepared_openers) if args.prepared_openers else None
                stems = read_stem_evidence(json.loads(args.transition_evidence.read_bytes())) if args.transition_evidence else {}
                contributors = (read_contributor_evidence(json.loads(args.contributor_evidence.read_bytes()))
                                if args.contributor_evidence else None)
                if not restoring:
                    radio = ListenBrainzRadio().radio(args.artist_id or resolve_artist(artist), artist, now)
                    charts = tuple(chart_adapters[name]().chart(now) for name in dict.fromkeys(args.chart))
                if args.rolling:
                    if not 0 <= args.max_search_requests <= 100:
                        raise ValueError("Choose a total budget between 0 and 100 catalog searches.")
                    if restoring:
                        engine, output, started, discovery_log = read_checkpoint(args.checkpoint, public_catalog_search())
                        if engine.brief != brief or (args.artist_id and args.artist_id != engine.radio.artist_id):
                            raise ValueError("The checkpoint belongs to a different set brief or artist.")
                        engine.catalog.update((row.ref, row) for row in candidates)
                        engine.stem_evidence.update(stems)
                        if args.chart:
                            engine.charts += tuple(chart_adapters[name]().chart(now) for name in dict.fromkeys(args.chart))
                    else:
                        engine = RollingCurator(brief, radio, public_catalog_search(), charts, {row.ref:row for row in candidates},
                                                stem_evidence=stems)
                        output, started, discovery_log = None, 0, []
                    while output is None or output.unfilled_seconds:
                        before = len(output.selections) if output else 0
                        remaining = max(0, args.max_search_requests - len(discovery_log))
                        output, attempts = engine.refill(
                            now, prefix=output, search_budget=min(3, remaining), prepared_openers=openers,
                            contributor_evidence=contributors,
                        )
                        discovery_log.extend(attempts)
                        if args.checkpoint:
                            write_checkpoint(args.checkpoint, engine, output, started_tracks=started,
                                             searches=discovery_log)
                        if len(output.selections) == before and not attempts:
                            break
                else:
                    output = curate(brief, as_of=now, radio=radio, charts=charts, candidates=candidates,
                                    prepared_openers=openers, stem_evidence=stems, contributor_evidence=contributors)
    except (OSError, URLError, TimeoutError, KeyError, TypeError, ValueError) as exc:
        parser.exit(2, f"Hyphy Curator: {exc}\n")
    serial = asdict(output)
    if discovery_log is not None:
        serial["discovery_searches"] = discovery_log
    print(json.dumps(serial, indent=2, default=lambda value: value.isoformat(), allow_nan=False))


if __name__ == "__main__":
    main()
