from dataclasses import FrozenInstanceError, replace
import unittest

from catalog_fixtures import NOW, SEED_ID, song
from hyphy_curator.catalog import ArtistRadio, Chart, ChartEntry
from hyphy_curator.curation import SetBrief, curate
from hyphy_curator.rolling import RollingCurator
from hyphy_curator.transition_evidence import PlaybackFeedback


class PlaybackFeedbackTests(unittest.TestCase):
    def test_feedback_copies_input_sets_and_requires_exact_references(self):
        outgoing = ("fixture", "outgoing")
        incoming = ("fixture", "incoming")
        unavailable = {incoming}
        edges = {(outgoing, incoming)}
        feedback = PlaybackFeedback(unavailable, edges)
        unavailable.clear()
        edges.clear()
        self.assertEqual(feedback.unavailable_recordings, frozenset({incoming}))
        self.assertEqual(feedback.rejected_edges, frozenset({(outgoing, incoming)}))
        with self.assertRaises(FrozenInstanceError):
            feedback.rejected_edges = frozenset()
        with self.assertRaisesRegex(ValueError, "exact"):
            PlaybackFeedback(unavailable_recordings={("fixture", "")})
        with self.assertRaisesRegex(ValueError, "exact"):
            PlaybackFeedback(rejected_edges={incoming})
        with self.assertRaisesRegex(ValueError, "exact"):
            PlaybackFeedback(unavailable_recordings="")

    def test_unavailable_references_are_excluded_from_radio_chart_and_catalog(self):
        opener = song("opener", "Seed")
        radio_track = song("radio", "Radio Artist")
        chart_track = song("chart", "Chart Artist")
        cached = replace(song("cached", "Other Artist"), source="provider-a")
        alternate = replace(cached, source="provider-b")
        brief = SetBrief("Seed", 750, 150, ("house",), 124)
        radio = ArtistRadio(SEED_ID, brief.artist, NOW, "", (opener, radio_track), ())
        chart = Chart("fixture", "House chart", "house", "US", NOW, "", (ChartEntry(1, chart_track),))
        feedback = PlaybackFeedback(frozenset(track.ref for track in (radio_track, chart_track, cached)))

        plan = curate(brief, as_of=NOW, radio=radio, charts=(chart,),
                      candidates=(cached, alternate), playback_feedback=feedback)

        self.assertEqual([row.recording.ref for row in plan.selections], [opener.ref, alternate.ref])

    def test_unavailable_exact_opener_does_not_bypass_the_prepared_opener_gate(self):
        opener = song("opener", "Seed")
        unprepared = song("second", "Seed")
        brief = SetBrief("Seed", 450, 150, ("house",), 124)
        radio = ArtistRadio(SEED_ID, brief.artist, NOW, "", (opener, unprepared), ())
        feedback = PlaybackFeedback(unavailable_recordings=frozenset({opener.ref}))

        plan = curate(brief, as_of=NOW, radio=radio, prepared_openers={opener.ref: 150},
                      playback_feedback=feedback)

        self.assertEqual(plan.selections, ())
        self.assertEqual(plan.unfilled_seconds, brief.duration_seconds)

    def test_rolling_refill_keeps_the_prefix_and_can_reach_a_rejected_incoming_by_another_edge(self):
        opener = song("opener", "Seed")
        bridge = song("bridge", "Bridge Artist")
        incoming = song("incoming", "Incoming Artist")
        brief = SetBrief("Seed", 450, 150, ("house",), 124)
        radio = ArtistRadio(SEED_ID, brief.artist, NOW, "", (opener,), ())
        prefix = curate(brief, as_of=NOW, radio=radio, max_new_tracks=1)
        runner = RollingCurator(brief, radio, object(), catalog={track.ref: track for track in (bridge, incoming)})
        feedback = PlaybackFeedback(unavailable_recordings=frozenset({opener.ref}),
                                    rejected_edges=frozenset({(opener.ref, incoming.ref)}))

        plan, attempts = runner.refill(NOW, prefix=prefix, search_budget=0, playback_feedback=feedback)

        self.assertEqual(plan.selections[:1], prefix.selections)
        self.assertEqual([row.recording.ref for row in plan.selections[1:]], [bridge.ref, incoming.ref])
        self.assertEqual(plan.unfilled_seconds, 0)
        self.assertEqual(attempts, ())

    def test_top_up_returns_unfilled_without_a_legal_edge_and_does_not_remember_the_rejection(self):
        opener = song("opener", "Seed")
        incoming = song("incoming", "Incoming Artist")
        brief = SetBrief("Seed", 300, 150, ("house",), 124)
        radio = ArtistRadio(SEED_ID, brief.artist, NOW, "", (opener,), ())
        prefix = curate(brief, as_of=NOW, radio=radio, max_new_tracks=1)
        runner = RollingCurator(brief, radio, object(), catalog={incoming.ref: incoming})
        feedback = PlaybackFeedback(rejected_edges=frozenset({(opener.ref, incoming.ref)}))
        kwargs = dict(prefix=prefix, started_tracks=1, search_budget=0)

        held, _ = runner.top_up(NOW, **kwargs, playback_feedback=feedback)
        recovered, _ = runner.top_up(NOW, **kwargs)

        self.assertEqual(held, prefix)
        self.assertEqual(held.unfilled_seconds, 150)
        self.assertEqual(recovered.selections[-1].recording.ref, incoming.ref)
        self.assertEqual(recovered.unfilled_seconds, 0)


if __name__ == "__main__":
    unittest.main()
