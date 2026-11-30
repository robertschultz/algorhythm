"""Independent checks of proposed and observed sets."""

from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta
from math import isfinite

from hyphy_curator._vendor.hyphy_providers.catalog import ArtistRadio, Recording, normalized
from hyphy_curator.curation import RELEASE_GROUP_TAG, genre_label, harmonic_fit, mixed_cut, song_key, tempo_fit, valid_bpm
from hyphy_curator.transition_evidence import RecordingRef, StemFit, TransitionRef, _exact_recording_ref


def _artist_ids(values):
    if isinstance(values, (str, bytes)):
        raise ValueError("Artist evidence requires a collection of exact artist IDs.")
    ids = frozenset(values)
    if not all(isinstance(value, str) and value.strip() for value in ids):
        raise ValueError("Artist IDs must be nonempty strings.")
    return ids


@dataclass(frozen=True)
class RecordingAffinityEvidence:
    """Independent catalog evidence bound to one exact recording reference.

    Supply the complete verified artist credit IDs or leave them empty. Artist
    IDs must use the same identity namespace as the supplied radio evidence.
    """

    recording: Recording
    source: str
    artist_ids: frozenset[str] = frozenset()
    rejection_reason: str | None = None

    def __post_init__(self):
        if (not isinstance(self.recording, Recording) or not _exact_recording_ref(self.recording.ref)
                or not isinstance(self.source, str) or not self.source.strip()):
            raise ValueError("Affinity evidence requires an exact recording and an independent source.")
        if self.rejection_reason is not None and (not isinstance(self.rejection_reason, str)
                                                   or not self.rejection_reason.strip()):
            raise ValueError("A rejected recording needs an explicit reason.")
        object.__setattr__(self, "artist_ids", _artist_ids(self.artist_ids))


@dataclass(frozen=True)
class PlayedHandoff:
    """Verified recording pair for one occurrence in the played sequence."""

    incoming_entry: int
    outgoing: RecordingRef
    incoming: RecordingRef

    def __post_init__(self):
        if (type(self.incoming_entry) is not int or self.incoming_entry < 2
                or not _exact_recording_ref(self.outgoing) or not _exact_recording_ref(self.incoming)):
            raise ValueError("A played handoff needs an exact pair and an incoming entry of two or later.")


def _confirmed_handoff_entries(pairs, handoffs):
    if any(isinstance(receipt, PlayedHandoff) for receipt in handoffs):
        if not all(isinstance(receipt, PlayedHandoff) for receipt in handoffs):
            raise ValueError("Use the same evidence format for every handoff in the run.")
        counts = Counter(receipt.incoming_entry for receipt in handoffs)
        return {receipt.incoming_entry for receipt in handoffs
                if counts[receipt.incoming_entry] == 1
                and receipt.incoming_entry <= len(pairs) + 1
                and pairs[receipt.incoming_entry - 2] == (receipt.outgoing, receipt.incoming)}

    if not all(isinstance(pair, tuple) and len(pair) == 2
               and all(_exact_recording_ref(ref) for ref in pair) for pair in handoffs):
        raise ValueError("Playback observations require exact recording references.")
    confirmed, occurrences = Counter(handoffs), Counter(pairs)
    return {entry for entry, pair in enumerate(pairs, 2)
            if confirmed[pair] == 1 and occurrences[pair] == 1}


_GENRE_WEIGHT = {"recording": 1.0, "listenbrainz:recording": 1.0, RELEASE_GROUP_TAG: 0.4}


def _affinity_edges(radios, as_of):
    edges = {}
    for radio in radios:
        if (not isinstance(radio, ArtistRadio) or not isinstance(radio.artist_id, str) or not radio.artist_id.strip()
                or not isinstance(radio.source_url, str) or not radio.source_url.strip()
                or not isinstance(radio.observed_at, datetime) or radio.observed_at.utcoffset() is None
                or not timedelta(0) <= as_of - radio.observed_at <= timedelta(days=7)):
            continue
        for artist_id, _ in radio.related_artists:
            if isinstance(artist_id, str) and artist_id.strip() and artist_id != radio.artist_id:
                edges.setdefault((radio.artist_id, artist_id), radio.source_url)
    return edges


def _credit_link(artists, anchors, edges):
    if shared := artists & anchors:
        return {"kind": "shared_credit", "artist_ids": sorted(shared)}
    for anchor in sorted(anchors):
        for artist in sorted(artists):
            if source := edges.get((anchor, artist)):
                return {"kind": "artist_relationship", "from_artist_id": anchor,
                        "to_artist_id": artist, "source": source}
    return None


def _genre_evidence(recording, expected):
    tags = {genre_label(tag) for tag in recording.genres} - {""}
    basis = recording.genre_evidence
    weight = _GENRE_WEIGHT.get(basis, 0.0)
    matched = expected & tags
    evidence = {"expected": sorted(expected), "matched": sorted(matched),
                "recording_genres": sorted(tags), "basis": basis, "weight": weight}
    if not expected:
        return evidence, "not_required"
    if not tags or weight != 1.0:
        return evidence, "unknown"
    return evidence, "matching" if matched else "conflicting"


def evaluate_played_affinity(
    played: tuple[RecordingRef, ...],
    verified_handoffs: tuple[TransitionRef, ...] | tuple[PlayedHandoff, ...],
    recordings: tuple[RecordingAffinityEvidence, ...],
    *,
    as_of: datetime,
    seed_artist_ids=(),
    artist_radios=(),
    expected_genres=(),
    expected_genres_by_entry=None,
):
    """Grade follow-ups from one playback run against independent evidence.

    Provide the ordered playback observations even if some handoffs lack
    verification. Use PlayedHandoff to bind a receipt to a 1-based incoming
    entry even when recording pairs recur. Pair-only receipts can verify a
    pair that occurs once in the run. The opener is outside this gate. A genre change applies from
    its 1-based played entry until the next change. An active genre brief
    needs recording-level genre evidence to support an affinity verdict.
    """
    if not isinstance(as_of, datetime) or as_of.utcoffset() is None:
        raise ValueError("Affinity evaluation needs a timezone-aware observation time.")
    played = tuple(played)
    handoffs = tuple(verified_handoffs)
    if not all(_exact_recording_ref(ref) for ref in played):
        raise ValueError("Playback observations require exact recording references.")
    facts = {}
    for fact in recordings:
        if not isinstance(fact, RecordingAffinityEvidence) or fact.recording.ref in facts:
            raise ValueError("Supply one affinity evidence row per exact recording.")
        facts[fact.recording.ref] = fact

    edges = _affinity_edges(artist_radios, as_of)
    seed = _artist_ids(seed_artist_ids)
    directions = {entry: {genre_label(value) for value in genres} - {""}
                  for entry, genres in (expected_genres_by_entry or {}).items()}
    if any(type(entry) is not int or entry < 1 for entry in directions):
        raise ValueError("Genre direction changes need positive played entry numbers.")
    genres = directions.get(1, {genre_label(value) for value in expected_genres} - {""})
    pairs = tuple(zip(played, played[1:]))
    confirmed_entries = _confirmed_handoff_entries(pairs, handoffs)
    lineage = []
    if played and (opener := facts.get(played[0])) and opener.artist_ids and not opener.rejection_reason:
        _, opener_genre = _genre_evidence(opener.recording, genres)
        anchored = opener_genre in ("matching", "not_required") and (not seed or bool(seed & opener.artist_ids))
        lineage.append((played[0], opener.artist_ids, anchored))

    followups = []
    for entry, pair in enumerate(pairs, 2):
        outgoing, incoming = pair
        genres = directions.get(entry, genres)
        row = {"entry": entry, "outgoing": outgoing, "incoming": incoming, "affinity": "unknown", "rotation": "unknown"}
        followups.append(row)
        if entry not in confirmed_entries:
            row["reason"] = "matching completed handoff evidence is unavailable"
            continue
        fact = facts.get(incoming)
        if fact is None:
            row["reason"] = "exact recording provenance is unavailable"
            continue
        row.update(recording_source=fact.source, artist_ids=sorted(fact.artist_ids))
        if fact.rejection_reason:
            row.update(affinity="rejected", reason=fact.rejection_reason)
            continue
        prior = facts.get(outgoing)
        if prior and not prior.rejection_reason and prior.artist_ids and fact.artist_ids:
            row["rotation"] = "repeat" if prior.artist_ids & fact.artist_ids else "distinct"
        seed_link = _credit_link(fact.artist_ids, seed, edges)
        recent_link = anchored_link = None
        for ref, artists, anchored in reversed(lineage):
            if link := _credit_link(fact.artist_ids, artists, edges):
                link.update(recording=ref, seed_anchored=anchored)
                recent_link = recent_link or link
                if anchored:
                    anchored_link = link
                    break
        row.update(seed_link=seed_link, history_link=recent_link, seed_history_link=anchored_link)
        row["genre"], genre_status = _genre_evidence(fact.recording, genres)
        seed_supported = bool(seed_link or anchored_link)
        if genre_status == "conflicting":
            row.update(affinity="rejected", reason="recording genre conflicts with the current brief")
        elif genre_status == "unknown":
            row["reason"] = "recording-level genre evidence for the current brief is unavailable"
        elif (not seed or seed_supported) and recent_link:
            row.update(affinity="related", reason="verified credit evidence connects the recording to the set")
        else:
            row["reason"] = "sourced credit connection to the seed or played history is unavailable"
        if fact.artist_ids and row["affinity"] != "rejected":
            lineage.append((incoming, fact.artist_ids, row["affinity"] == "related" and seed_supported))

    counts = Counter(row["affinity"] for row in followups)
    all_related = False if counts["rejected"] else True if followups and counts["related"] == len(followups) else None
    return {"scope": "played-recording-affinity", "followups": followups,
            "affinity_counts": {key: counts[key] for key in ("related", "unknown", "rejected")},
            "all_followups_related": all_related,
            "adjacent_repeated_credits": sum(row["rotation"] == "repeat" for row in followups)}


def evaluate_proposal(proposal, expected_genres=(), *, tempo_tolerance_percent=8.0):
    schema = proposal.get("schema_version", 1)
    if type(schema) is not int or schema != 1:
        raise ValueError("Unsupported set proposal schema.")
    if not isfinite(tempo_tolerance_percent) or tempo_tolerance_percent <= 0:
        raise ValueError("Tempo tolerance needs a positive percentage.")
    brief = proposal["brief"]
    target = brief["duration_seconds"]
    if type(target) is not int or target < 1:
        raise ValueError("The proposal needs a positive whole-second target.")
    picks = proposal["selections"]
    if not isinstance(picks, list):
        raise ValueError("The proposal must include an ordered selections array.")
    expected = {genre_label(label) for label in expected_genres if genre_label(label)}
    anchor = normalized(brief["artist"])
    genre_times = Counter()
    artists = Counter()
    references = Counter()
    songs = Counter()
    tempo_jumps = []
    known_tempo_steps = []
    previous_known_bpm = None
    key_pairs = Counter()
    stem_pairs = []
    offset = 0
    unknown_tempo = mixed_cuts = adjacent_repeats = 0
    previous = None
    opening_matches = None
    for pick in picks:
        recording = pick["recording"]
        track = Recording(**recording)
        start, lead = pick["offset_seconds"], pick["proposed_lead_seconds"]
        if type(start) is not int or start != offset or type(lead) is not int or lead < 1:
            raise ValueError("The proposal timeline must be contiguous with positive lead times.")
        offset += lead
        if offset > target:
            raise ValueError("The proposal exceeds the requested duration.")
        if previous is None:
            opening_matches = anchor in track.credits
        references[track.ref] += 1
        songs[song_key(track)] += 1
        artists.update(track.credits)
        mixed_cuts += bool(mixed_cut(track))
        tags = {genre_label(tag) for tag in track.genres if genre_label(tag)}
        if expected:
            category = "unknown" if not tags else "in_brief" if expected & tags else "outside_brief"
            genre_times[category] += lead
        unknown_tempo += not valid_bpm(track.bpm)
        if valid_bpm(track.bpm):
            if step := tempo_fit(previous_known_bpm, track.bpm):
                known_tempo_steps.append(step)
            previous_known_bpm = track.bpm
        if previous:
            adjacent_repeats += bool(track.credits & previous.credits)
            if fit := tempo_fit(previous.bpm, track.bpm):
                tempo_jumps.append(fit)
            key_pairs[harmonic_fit(previous.camelot, track.camelot) or "unknown"] += 1
            if stem_row := pick.get("stems"):
                stem_pairs.append(StemFit(**stem_row))
        previous = track
    unfilled = proposal["unfilled_seconds"]
    if type(unfilled) is not int or unfilled != target - offset:
        raise ValueError("Unfilled time does not match the proposal timeline.")

    pair_count = max(0, len(picks) - 1)
    return {
        "scope": "proposed-sequence-metadata",
        "target_seconds": target,
        "proposed_seconds": offset,
        "unfilled_seconds": unfilled,
        "tracks": len(picks),
        "opener_matches_requested_artist": opening_matches,
        "genre": {
            "expected": sorted(expected),
            "in_brief_seconds": genre_times["in_brief"],
            "outside_brief_seconds": genre_times["outside_brief"],
            "unknown_seconds": genre_times["unknown"],
        } if expected else None,
        "variety": {
            "distinct_credited_artists": len(artists),
            "most_appearances_by_one_artist": max(artists.values(), default=0),
            "adjacent_pairs_sharing_a_credit": adjacent_repeats,
            "repeat_recording_references": sum(count - 1 for count in references.values()),
            "repeat_song_keys": sum(count - 1 for count in songs.values()),
            "continuous_mix_cuts": mixed_cuts,
        },
        "tempo": {
            "tracks_without_known_bpm": unknown_tempo,
            "pairs_with_known_bpm": len(tempo_jumps),
            "pairs_without_known_bpm": pair_count - len(tempo_jumps),
            "max_incoming_adjustment_percent": round(max(row[0] for row in tempo_jumps), 2) if tempo_jumps else None,
            "pairs_over_tolerance": sum(raw > tempo_tolerance_percent for raw, _, _ in tempo_jumps) if tempo_jumps else None,
            "possible_half_or_double_pulse_pairs": sum(factor != 1 for _, _, factor in tempo_jumps),
            "pairs_over_tolerance_after_pulse_check": (
                sum(gap > tempo_tolerance_percent for _, gap, _ in tempo_jumps) if tempo_jumps else None
            ),
            "known_steps_across_missing_tracks": len(known_tempo_steps) - len(tempo_jumps),
            "known_steps_over_tolerance_after_pulse_check": (
                sum(gap > tempo_tolerance_percent for _, gap, _ in known_tempo_steps) if known_tempo_steps else None
            ),
            "tolerance_percent": tempo_tolerance_percent,
        },
        "harmonic": {
            "pairs_with_both_keys": sum(key_pairs.values()) - key_pairs["unknown"],
            "pairs_without_both_keys": key_pairs["unknown"],
            "same_key": key_pairs["same-key"],
            "relative_key": key_pairs["relative-key"],
            "adjacent_key": key_pairs["adjacent-key"],
            "outside_basic_neighbors": key_pairs["outside-basic-neighbors"],
        },
        "stems": {
            "pairs_with_evidence": len(stem_pairs),
            "pairs_without_evidence": pair_count - len(stem_pairs),
            "max_vocal_overlap": max((pair.vocal_overlap for pair in stem_pairs), default=None),
            "max_low_end_overlap": max((pair.low_end_overlap for pair in stem_pairs), default=None),
        },
    }


def compare_proposals(baseline, candidate, expected_genres=(), *, tempo_tolerance_percent=8.0):
    """Score two alternatives for the same request with the same independent checks."""
    left, right = baseline["brief"], candidate["brief"]
    if (normalized(left["artist"]) != normalized(right["artist"])
            or left["duration_seconds"] != right["duration_seconds"]
            or left["lead_seconds"] != right["lead_seconds"]
            or {genre_label(genre) for genre in left["genres"]} != {genre_label(genre) for genre in right["genres"]}
            or left.get("target_bpm") != right.get("target_bpm")):
        raise ValueError("Compare proposals made for the same artist, duration, cadence, genres and target tempo.")
    genres = tuple(expected_genres)
    reports = [evaluate_proposal(proposal, genres, tempo_tolerance_percent=tempo_tolerance_percent)
               for proposal in (baseline, candidate)]
    return {"scope": "paired-proposal-metadata", "baseline": reports[0], "candidate": reports[1]}
