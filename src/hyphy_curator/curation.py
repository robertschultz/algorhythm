"""Deterministic baseline for track selection and ordered set proposals."""

from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta
from math import isfinite, log1p
import re
from statistics import median

from hyphy_curator._vendor.hyphy_providers.catalog import ArtistRadio, Chart, Recording, normalized
from hyphy_curator.transition_evidence import StemFit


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
    stems: StemFit | None = None


@dataclass(frozen=True)
class SetDirection:
    basis: str
    genres: tuple[str, ...]
    target_bpm: float | None
    genre_evidence: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class SetProposal:
    brief: SetBrief
    selections: tuple[Selection, ...]
    unfilled_seconds: int
    direction: SetDirection
    schema_version: int = 1
    opening_policy: str = "curator"


HOUSE = ("house", "deep house", "tech house")
CHRISTIAN = ("christian", "christian pop", "contemporary christian", "christian hip hop",
             "christian rap", "christian and gospel", "christian gospel", "gospel", "worship")
GENRE_FAMILIES = {"house": HOUSE, "christian": CHRISTIAN}
BROAD_GENRES = frozenset(("dance", "electronic", "music", "various", "unknown"))
TEMPO_DRIFT_ALLOWANCE = 4.0


def genre_label(value):
    return normalized(value.replace("&", " and "))


def valid_bpm(value):
    return type(value) in (int, float) and isfinite(value) and 40 <= value <= 300


def tempo_fit(reference, incoming):
    """Compare plausible pulse rates; actual beat grids still require verification."""
    if not valid_bpm(reference) or not valid_bpm(incoming):
        return None
    raw = abs(reference / incoming - 1) * 100
    gap, factor = min((abs(reference / (incoming * factor) - 1) * 100, factor)
                      for factor in (1, .5, 2))
    return raw, gap, factor


def harmonic_fit(outgoing, incoming):
    """Classify the basic Camelot relationships when both catalog keys exist."""
    def key(value):
        match = re.fullmatch(r"(1[0-2]|[1-9])([AB])", value.strip().upper()) if isinstance(value, str) else None
        return (int(match[1]), match[2]) if match else None

    left, right = key(outgoing), key(incoming)
    if left is None or right is None:
        return None
    if left == right:
        return "same-key"
    if left[0] == right[0]:
        return "relative-key"
    if left[1] == right[1] and (left[0] - right[0]) % 12 in (1, 11):
        return "adjacent-key"
    return "outside-basic-neighbors"


def song_key(track):
    title = re.sub(r"[\[(][^\])]*\b(?:mix|remix|edit|extended|dub|version)\b[^\])]*[\])]\s*$",
                   "", track.title, flags=re.I)
    return normalized(title) or normalized(track.title), track.credits


def mixed_cut(track):
    return any(re.search(r"\b(?:mixed|mixcut|continuous mix)\s*[)\]]?\s*$", value, re.I)
               for value in (track.title, track.version or ""))


def infer_direction(brief, tracks):
    if brief.genres:
        return SetDirection("requested", brief.genres, brief.target_bpm)
    artist = normalized(brief.artist)
    families = {}
    for track in tracks:
        if artist not in track.credits or mixed_cut(track):
            continue
        for label in track.genres:
            genre = genre_label(label)
            if not genre or genre in BROAD_GENRES:
                continue
            family = next((name for name, labels in GENRE_FAMILIES.items() if genre in labels), genre)
            songs = families.setdefault(family, {})
            key = song_key(track)
            previous = songs.get(key)
            if previous is None or (not valid_bpm(previous.bpm) and valid_bpm(track.bpm)):
                songs[key] = track
    rankings = sorted(families, key=lambda genre: (-len(families[genre]), genre))
    if rankings:
        best = rankings[0]
        evidence = list(families[best].values())
        alternatives = sum(len(families[genre]) for genre in rankings[1:])
        if len(evidence) >= 2 and len(evidence) >= 2 * alternatives:
            genres = GENRE_FAMILIES.get(best, (best,))
            tempos = [track.bpm for track in evidence if valid_bpm(track.bpm) and track.bpm <= 220]
            bpm = brief.target_bpm if brief.target_bpm is not None else (
                round(median(tempos), 1) if len(tempos) >= 2 else None
            )
            return SetDirection("artist-catalog", genres, bpm, tuple(track.ref for track in evidence))
    return SetDirection("unresolved", (), brief.target_bpm)


def curate(brief: SetBrief, *, as_of: datetime, radio: ArtistRadio,
           charts: tuple[Chart, ...] = (), candidates: tuple[Recording, ...] = (),
           prepared_openers: dict[tuple[str, str], int] | None = None,
           prefix: SetProposal | None = None, max_new_tracks: int | None = None,
           stem_evidence: dict[tuple[tuple[str, str], tuple[str, str]], StemFit] | None = None) -> SetProposal:
    if not normalized(brief.artist) or brief.duration_seconds <= 0 or brief.lead_seconds <= 0:
        raise ValueError("A set needs an artist, positive duration and positive lead time.")
    if normalized(brief.artist) != normalized(radio.artist):
        raise ValueError("Artist radio must match the set brief.")
    if prefix is not None and prefix.brief != brief:
        raise ValueError("A refill must keep the same set brief.")
    if max_new_tracks is not None and (type(max_new_tracks) is not int or max_new_tracks < 1):
        raise ValueError("A refill needs a positive track limit.")
    if prepared_openers is not None and any(type(seconds) is not int or seconds < 1
                                            for seconds in prepared_openers.values()):
        raise ValueError("Prepared openers need positive integer lead windows.")
    anchor = normalized(brief.artist)
    radio_is_fresh = timedelta(0) <= as_of - radio.observed_at <= timedelta(days=7)
    related = {normalized(name) for _, name in radio.related_artists} if radio_is_fresh else set()
    radio_refs = {track.ref for track in radio.recordings} if radio_is_fresh else set()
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

    def popularity(track):
        value = track.popularity_percentile
        if type(value) not in (int, float) or not isfinite(value) or not 0 <= value <= 100:
            return None
        try:
            observed = datetime.fromisoformat(track.popularity_observed_at)
            if timedelta(0) <= as_of - observed <= timedelta(days=7):
                return value
        except (TypeError, ValueError):
            pass
        return None

    pool = {track.ref: track for track in radio.recordings if track.ref in radio_refs}
    pool.update((entry.recording.ref, entry.recording) for chart in active.values() for entry in chart.entries)
    pool.update((track.ref, track) for track in candidates)
    released = [track for track in pool.values()
                if not track.released_on or track.released_on <= as_of.date()]
    direction = prefix.direction if prefix and prefix.selections else infer_direction(brief, released)
    genres = {genre_label(genre) for genre in direction.genres}
    eligible = []
    popularity_by_ref = {}
    for track in released:
        affiliation = track.credits & related
        track_genres = {genre_label(genre) for genre in track.genres}
        if mixed_cut(track):
            continue
        if direction.basis == "unresolved" and anchor not in track.credits:
            continue
        if genres and not genres & track_genres:
            continue
        # Broad popularity has little value without a connection to the brief.
        if anchor not in track.credits and not affiliation and not genres & track_genres:
            continue
        if track.duration_seconds is not None and (not isfinite(track.duration_seconds) or track.duration_seconds < 1):
            continue
        eligible.append(track)
        popularity_by_ref[track.ref] = popularity(track)

    selected = list(prefix.selections) if prefix else []
    initial_size = len(selected)
    counts = Counter(name for row in selected for name in row.recording.credits)
    used_songs = {song_key(row.recording) for row in selected}
    eligible = [track for track in eligible if song_key(track) not in used_songs]
    previous = selected[-1].recording if selected else None
    offset = selected[-1].offset_seconds + selected[-1].proposed_lead_seconds if selected else 0
    pairs = stem_evidence or {}
    last_known_bpm = None
    pulse_reference = direction.target_bpm
    tempo_total = tempo_duration = 0

    def observe_tempo(track, lead):
        nonlocal last_known_bpm, pulse_reference, tempo_total, tempo_duration
        if valid_bpm(track.bpm):
            if not valid_bpm(pulse_reference):
                pulse_reference = track.bpm
            _, _, factor = tempo_fit(pulse_reference, track.bpm)
            last_known_bpm = track.bpm
            tempo_total += track.bpm * factor * lead
            tempo_duration += lead

    for row in selected:
        observe_tempo(row.recording, row.proposed_lead_seconds)

    def set_tempo():
        if valid_bpm(direction.target_bpm):
            return direction.target_bpm
        return tempo_total / tempo_duration if tempo_duration else None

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
        if genres & {genre_label(value) for value in track.genres}:
            score += 2
            evidence.append("catalog genre matches brief")
        if chart_ranks.get(track.ref):
            rank, chart = min(chart_ranks[track.ref])
            score += 2 * (101 - rank) / 100
            evidence.append(f"rank {rank} on {chart}")
        percentile = popularity_by_ref[track.ref]
        if percentile is not None:
            score += .75 * percentile / 100
            evidence.append(f"source popularity percentile {percentile:.1f}")
        center = set_tempo()
        fit = tempo_fit(last_known_bpm or center, track.bpm)
        if fit:
            _, gap, factor = fit
            score += max(-6, 2 - gap * .75) - (.5 if factor != 1 else 0)
            if previous and not valid_bpm(previous.bpm) and last_known_bpm is not None:
                evidence.append(f"{gap:.2f}% from last known set tempo, outgoing BPM unavailable")
            elif factor != 1:
                evidence.append(f"{gap:.2f}% tempo adjustment at {factor:g}× pulse, grid unverified")
            else:
                evidence.append(f"{gap:.2f}% tempo adjustment from catalog BPM")
        if previous and (center_fit := tempo_fit(center, track.bpm)):
            _, gap, _ = center_fit
            if gap > TEMPO_DRIFT_ALLOWANCE:
                score -= min(5, (gap - TEMPO_DRIFT_ALLOWANCE) * .8)
                evidence.append(f"{gap:.2f}% from the set's reference tempo")
        harmonic = harmonic_fit(previous.camelot, track.camelot) if previous else None
        if harmonic and harmonic != "outside-basic-neighbors":
            score += 1.5 if harmonic == "same-key" else 1.25
            evidence.append(f"{harmonic.replace('-', ' ')} in catalog key metadata")
        stem_fit = pairs.get((previous.ref, track.ref)) if previous else None
        if stem_fit is not None:
            score -= stem_fit.adjustment
            evidence.append("catalog pair has measured vocal and bass overlap evidence")
        score -= max((counts[name] for name in track.credits), default=0) * 1.5
        if previous and previous.credits & track.credits:
            score -= 3
        return score, tuple(evidence)

    while (eligible and offset < brief.duration_seconds
           and (max_new_tracks is None or len(selected) - initial_size < max_new_tracks)):
        considered = [track for track in eligible if anchor in track.credits] if previous is None else eligible
        if previous is None and prepared_openers is not None:
            considered = [track for track in considered if track.ref in prepared_openers]
        if not considered:
            break
        # Use chart-only leads after candidates with known catalog tempo.
        tempo_is_known = set_tempo() is not None
        track = min(considered, key=lambda candidate: (
            tempo_is_known and not valid_bpm(candidate.bpm),
            -ranking(candidate)[0], candidate.ref,
        ))
        lead = min(brief.lead_seconds, brief.duration_seconds - offset)
        reasons = ranking(track)[1]
        if tempo_is_known and not valid_bpm(track.bpm):
            reasons += ("tempo evidence unavailable",)
        if previous is None and prepared_openers is not None:
            lead = min(lead, prepared_openers[track.ref])
            reasons += ("opener supplied by playback consumer",)
        if track.duration_seconds is not None:
            lead = min(lead, int(track.duration_seconds))
        selected.append(Selection(track, offset, lead, reasons, pairs.get((previous.ref, track.ref)) if previous else None))
        observe_tempo(track, lead)
        offset += lead
        counts.update(track.credits)
        eligible = [candidate for candidate in eligible if song_key(candidate) != song_key(track)]
        previous = track
    return SetProposal(
        brief, tuple(selected), brief.duration_seconds - offset, direction,
        opening_policy=prefix.opening_policy if initial_size else (
            "consumer-prepared" if prepared_openers is not None else "curator"
        ),
    )
