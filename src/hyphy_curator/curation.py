"""Deterministic baseline for track selection and ordered set proposals."""

from collections import Counter
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from math import isfinite, log1p
import re
from statistics import median

from hyphy_curator._vendor.hyphy_providers.catalog import ArtistRadio, Chart, Recording, normalized
from hyphy_curator._vendor.hyphy_providers.sources import credits as split_catalog_credits
from hyphy_curator.contributor_evidence import ContributorEvidence, has_contributor_diversity, shared_contributors
from hyphy_curator.transition_evidence import PlaybackFeedback, StemFit, TransitionRef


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
SEQUENCE_HORIZON = 3
SEQUENCE_WIDTH = 8
RELEASE_GROUP_TAG = "listenbrainz:release-group"
RELEASE_TAG_FALLBACK = "genre supported only by a ListenBrainz release-group tag"
ARTIST_SHARE_MIN_TRACKS = 6
ARTIST_SHARE_TARGET = .20
ARTIST_SHARE_WEIGHT = 20
ARTIST_SHARE_MAX_PENALTY = 6
CONTRIBUTOR_APPEARANCE_PENALTY = .35
CONTRIBUTOR_MAX_PENALTY = 1.5
CONTRIBUTOR_COMPARABLE_SCORE_GAP = .75
CONTRIBUTOR_TEMPO_GAP_ALLOWANCE = 1.0
CONTRIBUTOR_EDGE_REPEAT = "sourced producer or remixer repeats from the previous recording"
CONTRIBUTOR_EDGE_DIVERSE = "different sourced contributor on a comparably fitting handoff"


@dataclass(frozen=True)
class _PlanState:
    previous: Recording | None
    offset: int
    counts: Counter
    used_songs: frozenset
    last_known_bpm: float | None = None
    pulse_reference: float | None = None
    tempo_total: float = 0
    tempo_duration: int = 0
    track_count: int = 0
    contributor_counts: Counter | None = None

    def append(self, selection, identity, credits, contributors):
        track, lead = selection.recording, selection.proposed_lead_seconds
        last, pulse = self.last_known_bpm, self.pulse_reference
        total, duration = self.tempo_total, self.tempo_duration
        if valid_bpm(track.bpm):
            pulse = pulse if valid_bpm(pulse) else track.bpm
            _, _, factor = tempo_fit(pulse, track.bpm)
            last, total, duration = track.bpm, total + track.bpm * factor * lead, duration + lead
        contributor_counts = self.contributor_counts
        if contributors:
            contributor_counts = (contributor_counts or Counter()) + Counter(contributors)
        return _PlanState(track, selection.offset_seconds + lead, self.counts + Counter(credits),
                          self.used_songs | {identity}, last, pulse, total, duration, self.track_count + 1,
                          contributor_counts)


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


def _comparable_contributor_mix(outgoing, incumbent, alternative):
    current = tempo_fit(outgoing.bpm, incumbent.recording.bpm)
    candidate = tempo_fit(outgoing.bpm, alternative.recording.bpm)
    if (alternative.proposed_lead_seconds < incumbent.proposed_lead_seconds
            or not current or not candidate or current[2] != candidate[2]
            or candidate[1] > current[1] + CONTRIBUTOR_TEMPO_GAP_ALLOWANCE):
        return False
    harmonic_rank = {None:0, "outside-basic-neighbors":0, "relative-key":1, "adjacent-key":1, "same-key":2}
    current_key = harmonic_fit(outgoing.camelot, incumbent.recording.camelot)
    candidate_key = harmonic_fit(outgoing.camelot, alternative.recording.camelot)
    if (current_key is not None and candidate_key is None) or harmonic_rank[candidate_key] < harmonic_rank[current_key]:
        return False
    if incumbent.stems is None:
        return alternative.stems is None
    return (alternative.stems is not None and alternative.stems.source == incumbent.stems.source and all(
        getattr(alternative.stems, name) <= getattr(incumbent.stems, name)
        for name in ("vocal_overlap", "low_end_overlap", "drums_to_bass_gap")
    ))


def song_key(track):
    title = re.sub(r"[\[(][^\])]*\b(?:mix|remix|edit|extended|dub|version)\b[^\])]*[\])]\s*$",
                   "", track.title, flags=re.I)
    return normalized(title) or normalized(track.title), track.credits


def rotation_credits(track):
    """Read separately credited artists or the equivalent native display credit."""
    credits = track.credits
    if len(track.artists) == 1:
        credits |= frozenset(normalized(name) for name in split_catalog_credits(track.artists[0]))
    return credits - {""}


def artist_concentration_penalty(counts, credits, track_count):
    """Discount an overrepresented credit without excluding its recording."""
    if track_count < ARTIST_SHARE_MIN_TRACKS:
        return 0.0
    appearances = max((counts.get(name, 0) for name in credits), default=0)
    projected_share = (appearances + 1) / (track_count + 1)
    return min(ARTIST_SHARE_MAX_PENALTY, max(0., projected_share - ARTIST_SHARE_TARGET) * ARTIST_SHARE_WEIGHT)


def mixed_cut(track):
    label = r"\b(?:mixed|mixcut|continuous mix|dj[\s-]+mix)\s*[)\]]?\s*$"
    part_of_mix = r"\bpart of\b.*\b(?:dj[\s-]+mix|continuous mix)\b"
    return any(re.search(label, value, re.I) or re.search(part_of_mix, value, re.I)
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
           stem_evidence: dict[TransitionRef, StemFit] | None = None,
           contributor_evidence: ContributorEvidence | None = None,
           sequence_horizon: int = SEQUENCE_HORIZON,
           playback_feedback: PlaybackFeedback | None = None) -> SetProposal:
    """Propose a suffix for the supplied prefix using current playback constraints."""
    feedback = playback_feedback if playback_feedback is not None else PlaybackFeedback()
    if not normalized(brief.artist) or brief.duration_seconds <= 0 or brief.lead_seconds <= 0:
        raise ValueError("A set needs an artist, positive duration and positive lead time.")
    if normalized(brief.artist) != normalized(radio.artist):
        raise ValueError("Artist radio must match the set brief.")
    if prefix is not None and prefix.brief != brief:
        raise ValueError("A refill must keep the same set brief.")
    if max_new_tracks is not None and (type(max_new_tracks) is not int or max_new_tracks < 1):
        raise ValueError("A refill needs a positive track limit.")
    if type(sequence_horizon) is not int or not 1 <= sequence_horizon <= SEQUENCE_HORIZON:
        raise ValueError(f"Sequence horizon must be between 1 and {SEQUENCE_HORIZON}.")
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
    genre_charts = {}
    for chart in active.values():
        for entry in chart.entries:
            if 1 <= entry.rank <= 100:
                chart_ranks.setdefault(entry.recording.ref, []).append((entry.rank, chart.name))
                if chart.source_url:
                    genre_charts.setdefault(entry.recording.ref, set()).add(genre_label(chart.genre))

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
        if track.ref in feedback.unavailable_recordings or mixed_cut(track):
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
    pairs = stem_evidence or {}
    contributors_by_ref = contributor_evidence or {}
    state = _PlanState(None, 0, Counter(), frozenset(), pulse_reference=direction.target_bpm)
    for row in selected:
        state = state.append(row, song_key(row.recording), rotation_credits(row.recording),
                             contributors_by_ref.get(row.recording.ref, ()))
    identities = {track.ref: song_key(track) for track in eligible}
    artists_by_ref = {track.ref: rotation_credits(track) for track in (*eligible, *(row.recording for row in selected))}
    eligible = [track for track in eligible if identities[track.ref] not in state.used_songs]

    def set_tempo(context):
        if valid_bpm(direction.target_bpm):
            return direction.target_bpm
        return context.tempo_total / context.tempo_duration if context.tempo_duration else None

    def release_tag_only(track):
        return (track.genre_evidence == RELEASE_GROUP_TAG and anchor not in track.credits
                and not (radio_is_fresh and radio.source_url
                         and (track.ref in radio_refs or track.credits & related))
                and not genres.intersection(genre_charts.get(track.ref, ())))

    def ranking(track, context, center):
        previous = context.previous
        evidence = []
        score = 0.0
        if anchor in track.credits:
            score += 7 if previous is None else 2
            evidence.append("requested artist")
        elif track.credits & related:
            score += 3
            evidence.append("related artist in the sourced radio snapshot" if radio.source_url
                            else "related artist supplied by the caller")
        if track.ref in radio_refs:
            score += 1
            evidence.append("recording recommended by artist radio")
            if count := listen_counts.get(track.recording_id):
                score += min(2.5, log1p(count) / 6)
                evidence.append(f"{count:,} listens in the artist-radio snapshot")
        if genres & {genre_label(value) for value in track.genres}:
            if release_tag_only(track):
                evidence.append(RELEASE_TAG_FALLBACK)
            else:
                score += 2
                evidence.append({"listenbrainz:recording": "ListenBrainz recording genre matches brief",
                                 RELEASE_GROUP_TAG: "ListenBrainz release-group genre matches brief"}
                                .get(track.genre_evidence, "catalog genre matches brief"))
        if chart_ranks.get(track.ref):
            rank, chart = min(chart_ranks[track.ref])
            score += 2 * (101 - rank) / 100
            evidence.append(f"rank {rank} on {chart}")
        percentile = popularity_by_ref[track.ref]
        if percentile is not None:
            score += .75 * percentile / 100
            evidence.append(f"source popularity percentile {percentile:.1f}")
        fit = tempo_fit(context.last_known_bpm or center, track.bpm)
        if fit:
            _, gap, factor = fit
            score += max(-6, 2 - gap * .75) - (.5 if factor != 1 else 0)
            if previous and not valid_bpm(previous.bpm) and context.last_known_bpm is not None:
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
        artists = artists_by_ref[track.ref]
        score -= max((context.counts[name] for name in artists), default=0) * 1.5
        if concentration := artist_concentration_penalty(context.counts, artists, context.track_count):
            score -= concentration
            evidence.append("artist is already prominent across this set")
        if context.contributor_counts:
            appearances = max((context.contributor_counts[credit] for credit in contributors_by_ref.get(track.ref, ())),
                              default=0)
            if appearances:
                score -= min(CONTRIBUTOR_MAX_PENALTY, CONTRIBUTOR_APPEARANCE_PENALTY * appearances)
                evidence.append("sourced producer or remixer already appears in this set")
        return score, tuple(evidence)

    def has_successor(track, used):
        return any(identities[other.ref] not in used
                   and artists_by_ref[track.ref].isdisjoint(artists_by_ref[other.ref])
                   and (track.ref, other.ref) not in feedback.rejected_edges for other in eligible)

    def beam_cut(ranked, can_continue):
        kept = ranked[:SEQUENCE_WIDTH]
        if len(ranked) <= SEQUENCE_WIDTH or any(map(can_continue, kept)):
            return kept
        # Every retained path dead-ends on an edge, credit or duplicate.
        # Check one additional beam width and keep the ranked partial paths.
        for choice in ranked[SEQUENCE_WIDTH:2 * SEQUENCE_WIDTH]:
            if can_continue(choice):
                kept[-1] = choice
                break
        return kept

    def ranked_options(context):
        previous = context.previous
        center = set_tempo(context)
        ranked = []
        for track in eligible:
            if identities[track.ref] in context.used_songs:
                continue
            if previous is None:
                if anchor not in track.credits or (prepared_openers is not None and track.ref not in prepared_openers):
                    continue
            elif ((previous.ref, track.ref) in feedback.rejected_edges
                  or not artists_by_ref[previous.ref].isdisjoint(artists_by_ref[track.ref])):
                continue
            score, reasons = ranking(track, context, center)
            lead = min(brief.lead_seconds, brief.duration_seconds - context.offset)
            unknown = center is not None and not valid_bpm(track.bpm)
            if unknown:
                reasons += ("tempo evidence unavailable",)
            if previous is None and prepared_openers is not None:
                lead = min(lead, prepared_openers[track.ref])
                reasons += ("opener supplied by playback consumer",)
            if track.duration_seconds is not None:
                lead = min(lead, int(track.duration_seconds))
            stems = pairs.get((previous.ref, track.ref)) if previous else None
            if previous and contributors_by_ref and shared_contributors(contributors_by_ref, previous.ref, track.ref):
                reasons += (CONTRIBUTOR_EDGE_REPEAT,)
            ranked.append((unknown, score, Selection(track, context.offset, lead, reasons, stems)))
        ranked.sort(key=lambda row: (row[0], -row[1], row[2].recording.ref))
        return ranked

    def can_continue(context, row):
        return (context.offset + row.proposed_lead_seconds >= brief.duration_seconds
                or has_successor(row.recording, context.used_songs | {identities[row.recording.ref]}))

    def options(context, ranked=None):
        if ranked is None:
            ranked = ranked_options(context)
        return beam_cut(ranked, lambda choice: can_continue(context, choice[2]))

    def advance(context, row):
        ref = row.recording.ref
        return context.append(row, identities[ref], artists_by_ref[ref], contributors_by_ref.get(ref, ()))

    def continuation(context, horizon, ranked=None):
        if horizon == 1:
            return tuple(row for _, _, row in options(context, ranked)[:1])
        # Keep a few alternative sequences open before committing the first
        # track. Prefer coverage, known tempo and total musical fit. An
        # in-family recording tag contributes two points, less than a
        # measured clash; a release tag never makes a recording infeasible.
        beam = [(context, (), (), 0.0)]
        for depth in range(horizon):
            expanded = []
            for tail, sequence, unknowns, score in beam:
                choices = options(tail, ranked if depth == 0 else None) if tail.offset < brief.duration_seconds else ()
                if not choices:
                    expanded.append((tail, sequence, unknowns, score))
                for unknown, local_score, row in choices:
                    expanded.append((advance(tail, row),
                                     (*sequence, row), (*unknowns, unknown), score + local_score))
            def priority(node):
                tail, sequence, unknowns, score = node
                release_only = tuple(RELEASE_TAG_FALLBACK in row.reasons for row in sequence)
                return (-tail.offset, sum(unknowns), unknowns, -score, release_only,
                        tuple(row.recording.ref for row in sequence))

            expanded.sort(key=priority)
            if depth + 1 == horizon:
                beam = expanded[:SEQUENCE_WIDTH]
            else:
                beam = beam_cut(expanded, lambda node: node[0].offset >= brief.duration_seconds
                                or (node[0].previous is not None
                                    and has_successor(node[0].previous, node[0].used_songs)))
        return beam[0][1]

    def diverse_continuation(context, horizon):
        outgoing = context.previous
        if outgoing is None or outgoing.ref not in contributors_by_ref:
            return continuation(context, horizon)
        ranked = ranked_options(context)
        ordinary = continuation(context, horizon, ranked)
        if not ordinary or CONTRIBUTOR_EDGE_REPEAT not in ordinary[0].reasons or anchor in ordinary[0].recording.credits:
            return ordinary
        incumbent = ordinary[0]
        frontier = ranked[:2 * SEQUENCE_WIDTH]
        original_unknown, original_score, _ = next(choice for choice in frontier if choice[2] == incumbent)
        for unknown, score, alternate in frontier:
            if (unknown != original_unknown or original_score-score >= CONTRIBUTOR_COMPARABLE_SCORE_GAP
                    or not has_contributor_diversity(contributors_by_ref, outgoing.ref, incumbent.recording.ref,
                                                     alternate.recording.ref)
                    or not _comparable_contributor_mix(outgoing, incumbent, alternate)
                    or not can_continue(context, alternate)):
                continue
            advanced = advance(context, alternate)
            # Preserve the original beam result and give one comparable
            # challenger the same bounded lookahead. It must cover the same
            # amount of the brief to displace the viable ordinary sequence.
            suffix = (continuation(advanced, horizon-1)
                      if horizon > 1 and advanced.offset < brief.duration_seconds else ())
            end = suffix[-1] if suffix else alternate
            ordinary_end = ordinary[-1]
            if end.offset_seconds + end.proposed_lead_seconds < ordinary_end.offset_seconds + ordinary_end.proposed_lead_seconds:
                return ordinary
            return (replace(alternate, reasons=(*alternate.reasons, CONTRIBUTOR_EDGE_DIVERSE)), *suffix)
        return ordinary

    while state.offset < brief.duration_seconds:
        if max_new_tracks is not None and len(selected) - initial_size >= max_new_tracks:
            break
        horizon = 1 if not selected and max_new_tracks == 1 else sequence_horizon
        sequence = diverse_continuation(state, horizon)
        if not sequence:
            break
        row = sequence[0]
        selected.append(row)
        state = advance(state, row)
    return SetProposal(
        brief, tuple(selected), brief.duration_seconds - state.offset, direction,
        opening_policy=prefix.opening_policy if initial_size else (
            "consumer-prepared" if prepared_openers is not None else "curator"
        ),
    )
