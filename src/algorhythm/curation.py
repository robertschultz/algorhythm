"""Deterministic baseline for track selection and ordered set proposals."""

from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta
from math import isfinite, log1p
import re

from algorhythm.catalog import ArtistRadio, Chart, Recording, normalized


@dataclass(frozen=True)
class SetBrief:
    artist: str
    duration_seconds: int = 7200
    lead_seconds: int = 150
    genres: tuple[str, ...] = ()
    target_bpm: float | None = None


@dataclass(frozen=True)
class Selection:
    recording: Recording
    offset_seconds: int
    proposed_lead_seconds: int
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class SetProposal:
    brief: SetBrief
    selections: tuple[Selection, ...]
    unfilled_seconds: int


def song_key(track):
    title = re.sub(r"[\[(][^\])]*\b(?:mix|remix|edit|extended|dub|version)\b[^\])]*[\])]\s*$",
                   "", track.title, flags=re.I)
    return normalized(title) or normalized(track.title), track.credits


def mixed_cut(track):
    return any(re.search(r"\b(?:mixed|mixcut|continuous mix)\s*[)\]]?\s*$", value, re.I)
               for value in (track.title, track.version or ""))


def curate(brief: SetBrief, *, as_of: datetime, radio: ArtistRadio,
           charts: tuple[Chart, ...] = (), candidates: tuple[Recording, ...] = ()) -> SetProposal:
    if not normalized(brief.artist) or brief.duration_seconds <= 0 or brief.lead_seconds <= 0:
        raise ValueError("A set needs an artist, positive duration and positive lead time.")
    if normalized(brief.artist) != normalized(radio.artist):
        raise ValueError("Artist radio must match the set brief.")
    anchor = normalized(brief.artist)
    genres = {normalized(genre) for genre in brief.genres}
    related = {normalized(name) for _, name in radio.related_artists}
    radio_refs = {track.ref for track in radio.recordings} if timedelta(0) <= as_of - radio.observed_at <= timedelta(days=7) else set()
    if not radio_refs:
        related.clear()
    listen_counts = dict(radio.listen_counts)
    chart_ranks = {}
    active = {}
    for chart in charts:
        updated = chart.published_at or chart.observed_at
        if (not timedelta(0) <= as_of - chart.observed_at <= timedelta(days=7)
                or not timedelta(0) <= as_of - updated <= timedelta(days=7)):
            continue
        key = chart.source, chart.name, chart.genre, chart.market
        if key not in active or chart.observed_at > active[key].observed_at:
            active[key] = chart
    for chart in active.values():
        for entry in chart.entries:
            if 1 <= entry.rank <= 100:
                chart_ranks.setdefault(entry.recording.ref, []).append((entry.rank, chart.name))

    pool = {track.ref: track for track in radio.recordings if track.ref in radio_refs}
    pool.update((entry.recording.ref, entry.recording) for chart in active.values() for entry in chart.entries)
    pool.update((track.ref, track) for track in candidates)
    eligible = []
    for track in pool.values():
        affiliation = track.credits & related
        track_genres = {normalized(genre) for genre in track.genres}
        if mixed_cut(track) or (track.released_on and track.released_on > as_of.date()):
            continue
        if genres and not genres & track_genres:
            continue
        # Broad popularity has little value without a connection to the brief.
        if anchor not in track.credits and not affiliation and not genres & track_genres:
            continue
        if track.duration_seconds is not None and (not isfinite(track.duration_seconds) or track.duration_seconds < 1):
            continue
        eligible.append(track)

    counts = Counter()
    selected = []
    previous = None
    offset = 0

    def ranking(track):
        evidence = []
        score = 0.0
        if anchor in track.credits:
            score += 7 if previous is None else 2
            evidence.append("requested artist")
        elif track.credits & related:
            score += 3
            evidence.append("related artist in ListenBrainz")
        if track.ref in radio_refs:
            score += 1
            evidence.append("recording recommended by artist radio")
            if count := listen_counts.get(track.recording_id):
                score += min(2.5, log1p(count) / 6)
                evidence.append(f"{count:,} listens in the artist-radio snapshot")
        if genres & {normalized(value) for value in track.genres}:
            score += 2
            evidence.append("catalog genre matches brief")
        if chart_ranks.get(track.ref):
            rank, chart = min(chart_ranks[track.ref])
            score += 2 * (101 - rank) / 100
            evidence.append(f"rank {rank} on {chart}")
        tempo = previous.bpm if previous and previous.bpm is not None else brief.target_bpm
        if (tempo is not None and track.bpm is not None
                and isfinite(tempo) and isfinite(track.bpm)):
            gap = abs(track.bpm - tempo)
            score += max(-3, 2 - gap * .5)
            evidence.append(f"{gap:g} BPM from the tempo reference")
        score -= max((counts[name] for name in track.credits), default=0) * 1.5
        if previous and previous.credits & track.credits:
            score -= 3
        return score, tuple(evidence)

    while eligible and offset < brief.duration_seconds:
        considered = [track for track in eligible if anchor in track.credits] if previous is None else eligible
        if not considered:
            break
        track = min(considered, key=lambda candidate: (-ranking(candidate)[0], candidate.ref))
        lead = min(brief.lead_seconds, brief.duration_seconds - offset)
        if track.duration_seconds is not None:
            lead = min(lead, int(track.duration_seconds))
        selected.append(Selection(track, offset, lead, ranking(track)[1]))
        offset += lead
        counts.update(track.credits)
        eligible = [candidate for candidate in eligible if song_key(candidate) != song_key(track)]
        previous = track
    return SetProposal(brief, tuple(selected), brief.duration_seconds - offset)
