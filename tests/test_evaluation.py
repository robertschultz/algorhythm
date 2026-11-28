from dataclasses import asdict
import unittest

from hyphy_curator.catalog import ArtistRadio
from hyphy_curator.curation import Selection, SetBrief, SetDirection, SetProposal, curate
from hyphy_curator.evaluation import compare_proposals, evaluate_proposal

from catalog_fixtures import NOW, SEED_ID, song


class EvaluationTests(unittest.TestCase):
    def test_independent_scorecard_measures_drift_and_rejects_a_gap(self):
        first = song("first", "Seed", "house", 120)
        second = song("second", "Other", "Pop", 150)
        radio = ArtistRadio(SEED_ID, "Seed", NOW, "https://example.com/radio", (first, second), ())
        proposal = asdict(curate(SetBrief("Seed", 300, 150), as_of=NOW, radio=radio))
        proposal["selections"] = list(proposal["selections"])
        proposal["selections"].append({
            "offset_seconds":150, "proposed_lead_seconds":150, "recording":asdict(second),
        })
        proposal["unfilled_seconds"] = 0
        report = evaluate_proposal(proposal, ["House"])
        self.assertEqual(report["genre"]["outside_brief_seconds"], 150)
        self.assertEqual(report["tempo"]["pairs_over_tolerance"], 1)
        proposal["selections"][1]["offset_seconds"] = 160
        with self.assertRaisesRegex(ValueError, "contiguous"):
            evaluate_proposal(proposal, ["House"])

    def test_paired_scorecard_counts_tempo_jumps_hidden_by_missing_bpm(self):
        brief = SetBrief("Seed", 450, 150, ("house",))
        direction = SetDirection("requested", brief.genres, None)
        opening = song("opening", "Seed", bpm=120)
        later = song("later", "Neighbor", bpm=150)

        def proposal(bpm):
            middle = song("middle", "Other", bpm=bpm)
            selections = tuple(Selection(track, i * 150, 150, ()) for i, track in enumerate((opening, middle, later)))
            raw = asdict(SetProposal(brief, selections, 0, direction))
            raw["selections"] = list(raw["selections"])
            return raw

        baseline = proposal(None)
        candidate = proposal(134)
        report = compare_proposals(baseline, candidate, iter(("house",)))
        baseline_tempo = report["baseline"]["tempo"]
        candidate_tempo = report["candidate"]["tempo"]
        self.assertIsNone(baseline_tempo["pairs_over_tolerance_after_pulse_check"])
        self.assertEqual(baseline_tempo["pairs_without_known_bpm"], 2)
        self.assertEqual(baseline_tempo["known_steps_across_missing_tracks"], 1)
        self.assertEqual(baseline_tempo["known_steps_over_tolerance_after_pulse_check"], 1)
        self.assertEqual(candidate_tempo["pairs_without_known_bpm"], 0)
        self.assertEqual(candidate_tempo["known_steps_across_missing_tracks"], 0)
        self.assertEqual(candidate_tempo["pairs_over_tolerance_after_pulse_check"], 2)
        self.assertEqual(report["candidate"]["genre"]["in_brief_seconds"], 450)
        candidate["brief"]["lead_seconds"] = 60
        with self.assertRaisesRegex(ValueError, "same artist"):
            compare_proposals(baseline, candidate)
