"""Reproducible checks of set proposals against an independent genre brief."""

from collections import Counter
from math import isfinite

from hyphy_curator._vendor.hyphy_providers.catalog import Recording, normalized
from hyphy_curator.curation import genre_label, harmonic_fit, mixed_cut, song_key, tempo_fit, valid_bpm
from hyphy_curator.transition_evidence import StemFit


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
