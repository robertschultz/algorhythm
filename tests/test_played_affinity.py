from dataclasses import replace
from datetime import timedelta
import unittest

from hyphy_curator.catalog import ArtistRadio
from hyphy_curator.evaluation import PlayedHandoff, RecordingAffinityEvidence, evaluate_played_affinity

from catalog_fixtures import NOW, SEED_ID, song


class PlayedAffinityTests(unittest.TestCase):
    def setUp(self):
        self.opening = song("opening", "Seed")
        self.seed = RecordingAffinityEvidence(self.opening, "verified opener credit", (SEED_ID,))

    @staticmethod
    def radio(artist_id, artist, *neighbors, observed_at=NOW, source="https://example.com/graph"):
        return ArtistRadio(artist_id, artist, observed_at, source, (), neighbors)

    def evaluate(self, *evidence, handoffs=None, **kwargs):
        records = (self.seed, *evidence)
        played = tuple(row.recording.ref for row in records)
        if handoffs is None:
            handoffs = tuple(zip(played, played[1:]))
        return evaluate_played_affinity(played, handoffs, records, as_of=NOW, seed_artist_ids=(SEED_ID,), **kwargs)

    def test_scores_each_confirmed_recording_and_follows_sourced_history(self):
        neighbor = RecordingAffinityEvidence(song("neighbor", "Neighbor"), "catalog A", ("neighbor",))
        later = RecordingAffinityEvidence(song("later", "Later"), "catalog B", ("later",))
        radios = (self.radio(SEED_ID, "Seed", ("neighbor", "Neighbor")),
                  self.radio("neighbor", "Neighbor", ("later", "Later")))
        report = self.evaluate(neighbor, later, artist_radios=radios)
        self.assertIs(report["all_followups_related"], True)
        first, second = report["followups"]
        self.assertEqual(first["incoming"], neighbor.recording.ref)
        self.assertEqual(first["seed_link"]["to_artist_id"], "neighbor")
        self.assertEqual(second["recording_source"], "catalog B")
        self.assertIsNone(second["seed_link"])
        self.assertEqual(second["seed_history_link"]["recording"], neighbor.recording.ref)
        self.assertEqual(second["history_link"]["source"], radios[1].source_url)

    def test_queries_names_and_unsupported_or_stale_edges_cannot_earn_affinity(self):
        neighbor = RecordingAffinityEvidence(song("neighbor", "Neighbor", genre_evidence="listenbrainz:release-group"),
                                             "exact recording", ("actual-neighbor-id",))
        for radio in (
            self.radio(SEED_ID, "Seed", ("different-neighbor-id", "Neighbor")),
            self.radio(SEED_ID, "Seed", ("actual-neighbor-id", "Neighbor"), source=""),
            self.radio(SEED_ID, "Seed", ("actual-neighbor-id", "Neighbor"), observed_at=NOW-timedelta(days=8)),
            self.radio(SEED_ID, "Seed", ("actual-neighbor-id", "Neighbor"), observed_at=NOW+timedelta(seconds=1)),
        ):
            with self.subTest(radio=radio):
                report = self.evaluate(neighbor, artist_radios=(radio,), expected_genres=("House",))
                self.assertIsNone(report["all_followups_related"])
                self.assertEqual(report["affinity_counts"], {"related": 0, "unknown": 1, "rejected": 0})
                self.assertEqual(report["followups"][0]["rotation"], "distinct")
                self.assertEqual(report["followups"][0]["genre"]["weight"], .4)

    def test_independent_catalog_rejections_override_matches_in_tempo_name_and_genre(self):
        tribute_track = song("tribute", "Seed", genre_evidence="recording")
        false_title = replace(tribute_track, recording_id="other", artists=("Neighbor",))
        tribute = RecordingAffinityEvidence(tribute_track, "reviewed catalog", (SEED_ID,), "authored tribute")
        other = RecordingAffinityEvidence(false_title, "reviewed catalog", ("related",), "wrong recording")
        report = self.evaluate(tribute, other, expected_genres=("house",),
                               artist_radios=(self.radio(SEED_ID, "Seed", ("related", "Neighbor")),))
        self.assertIs(report["all_followups_related"], False)
        self.assertEqual([row["reason"] for row in report["followups"]], ["authored tribute", "wrong recording"])
        self.assertEqual(report["affinity_counts"]["rejected"], 2)

    def test_explicit_genre_change_persists_across_a_missing_handoff_receipt(self):
        tracks = tuple(RecordingAffinityEvidence(song(key, "Seed", "disco", genre_evidence="recording"),
                                                  "exact recording genre", (SEED_ID,)) for key in ("one", "two"))
        handoffs = ((tracks[0].recording.ref, tracks[1].recording.ref),)
        report = self.evaluate(*tracks, handoffs=handoffs, expected_genres=("house",),
                               expected_genres_by_entry={2: ("Disco",)})
        missing, after_pivot = report["followups"]
        self.assertEqual(missing["affinity"], "unknown")
        self.assertEqual(after_pivot["genre"]["expected"], ["disco"])
        self.assertEqual(after_pivot["affinity"], "related")
        self.assertIsNone(report["all_followups_related"])
        self.assertIs(self.evaluate(*tracks, expected_genres=("house",))["all_followups_related"], False)

    def test_approved_pivot_requires_recording_genre_even_with_a_shared_artist(self):
        track = song("pivot", "Seed & Peer", "soulful house", genre_evidence="recording")
        options = {"expected_genres": ("house",), "expected_genres_by_entry": {2: ("soulful house",)}}
        for genres, basis, expected in (
            ((), None, "unknown"),
            (("soulful house",), "listenbrainz:release-group", "unknown"),
            (("house",), "listenbrainz:release-group", "unknown"),
            (("house",), "recording", "rejected"),
            (("soulful house",), "recording", "related"),
        ):
            with self.subTest(genres=genres, basis=basis):
                evidence = RecordingAffinityEvidence(replace(track, genres=genres, genre_evidence=basis),
                                                     "catalog recording", (SEED_ID, "peer"))
                row = self.evaluate(evidence, **options)["followups"][0]
                self.assertEqual(row["affinity"], expected)
                self.assertEqual(row["rotation"], "repeat")
                self.assertIsNotNone(row["seed_link"])

    def test_unverified_pivot_genre_cannot_anchor_a_later_credit_relation(self):
        pivot = RecordingAffinityEvidence(song("pivot", "Seed & Peer", "soulful house",
                                               genre_evidence="listenbrainz:release-group"),
                                          "catalog recording", (SEED_ID, "peer"))
        next_track = RecordingAffinityEvidence(song("next", "Third", "soulful house", genre_evidence="recording"),
                                               "catalog recording", ("third",))
        report = self.evaluate(pivot, next_track, expected_genres=("house",),
                               expected_genres_by_entry={2: ("soulful house",)},
                               artist_radios=(self.radio("peer", "Peer", ("third", "Third")),))
        first, second = report["followups"]
        self.assertEqual(first["affinity"], "unknown")
        self.assertEqual(second["affinity"], "unknown")
        self.assertIsNone(second["seed_history_link"])
        self.assertFalse(second["history_link"]["seed_anchored"])
        self.assertIsNone(report["all_followups_related"])

    def test_same_exact_credit_counts_as_affinity_and_separately_flags_repetition(self):
        repeated = RecordingAffinityEvidence(song("repeat", "Seed and collaborator"), "catalog recording",
                                             (SEED_ID, "collab"))
        report = self.evaluate(repeated)
        self.assertIs(report["all_followups_related"], True)
        self.assertEqual(report["adjacent_repeated_credits"], 1)
        self.assertEqual(self.evaluate()["followups"], [])
        self.assertIsNone(self.evaluate()["all_followups_related"])

    def test_missing_wrong_provider_or_ambiguous_receipt_stays_unknown(self):
        repeated = RecordingAffinityEvidence(song("repeat", "Seed"), "catalog recording", (SEED_ID,))
        pair = self.opening.ref, repeated.recording.ref
        for handoffs in ((), (pair, pair), ((self.opening.ref, ("other-provider", "repeat")),)):
            with self.subTest(handoffs=handoffs):
                self.assertIsNone(self.evaluate(repeated, handoffs=handoffs)["all_followups_related"])
        wrong_public_recording = replace(repeated.recording, source="other-provider")
        report = evaluate_played_affinity(pair, (pair,), (self.seed, replace(repeated, recording=wrong_public_recording)),
                                          as_of=NOW, seed_artist_ids=(SEED_ID,))
        self.assertIsNone(report["all_followups_related"])
        self.assertEqual(report["followups"][0]["reason"], "exact recording provenance is unavailable")

    def test_positioned_receipts_keep_repeated_recording_pairs_distinct(self):
        neighbor = RecordingAffinityEvidence(song("neighbor", "Neighbor"), "independent catalog", ("peer",))
        a, b = self.opening.ref, neighbor.recording.ref
        played = a, b, a, b
        receipts = PlayedHandoff(2, a, b), PlayedHandoff(3, b, a), PlayedHandoff(4, a, b)
        facts = self.seed, neighbor
        options = {"as_of": NOW, "seed_artist_ids": (SEED_ID,),
                   "artist_radios": (self.radio(SEED_ID, "Seed", ("peer", "Neighbor")),)}
        report = evaluate_played_affinity(played, receipts, facts, **options)
        self.assertIs(report["all_followups_related"], True)
        self.assertEqual([row["rotation"] for row in report["followups"]], ["distinct"]*3)
        legacy = evaluate_played_affinity(played, ((a, b), (b, a), (a, b)), facts, **options)
        self.assertEqual([row["affinity"] for row in legacy["followups"]], ["unknown", "related", "unknown"])

    def test_duplicate_wrong_and_absent_receipts_affect_only_their_occurrence(self):
        neighbor = RecordingAffinityEvidence(song("neighbor", "Neighbor"), "independent catalog", ("peer",))
        a, b = self.opening.ref, neighbor.recording.ref
        played = a, b, a, b
        valid = PlayedHandoff(2, a, b)
        middle, last = PlayedHandoff(3, b, a), PlayedHandoff(4, a, b)
        mismatched = PlayedHandoff(2, a, ("other-provider", b[1]))
        options = {"as_of": NOW, "seed_artist_ids": (SEED_ID,),
                   "artist_radios": (self.radio(SEED_ID, "Seed", ("peer", "Neighbor")),)}
        for first in ((), (mismatched,), (valid, valid), (mismatched, valid)):
            with self.subTest(first=first):
                report = evaluate_played_affinity(played, (*first, middle, last), (self.seed, neighbor), **options)
                self.assertIsNone(report["all_followups_related"])
                self.assertEqual([row["affinity"] for row in report["followups"]], ["unknown", "related", "related"])

    def test_positioned_and_legacy_receipts_cannot_be_combined(self):
        neighbor = RecordingAffinityEvidence(song("neighbor", "Neighbor"), "independent catalog", ("peer",))
        a, b = self.opening.ref, neighbor.recording.ref
        with self.assertRaisesRegex(ValueError, "same evidence format"):
            self.evaluate(neighbor, handoffs=(PlayedHandoff(2, a, b), (a, b)))


if __name__ == "__main__":
    unittest.main()
