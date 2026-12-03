import contextlib
from dataclasses import asdict, replace
from datetime import datetime, timezone
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from hyphy_curator.catalog import ArtistRadio, Chart, ChartEntry, Recording
from hyphy_curator.cli import main
from hyphy_curator.contributor_evidence import has_contributor_diversity, read_contributor_evidence
from hyphy_curator.curation import (CONTRIBUTOR_EDGE_DIVERSE, CONTRIBUTOR_EDGE_REPEAT, Selection, SetBrief,
                                   SetDirection, SetProposal, curate)
from hyphy_curator.rolling import RollingCurator
from hyphy_curator.transition_evidence import PlaybackFeedback, StemFit


NOW = datetime(2026, 12, 3, tzinfo=timezone.utc)
PUBLIC_TRACK = {
    "source": "beatport",
    "recording_id": "16924339",
    "source_url": "https://www.beatport.com/track/coma-cat/16924339",
    "role": "remixer",
    "credit_field": "remixers",
    "contributor_id": "130259",
    "profile_url": "https://www.beatport.com/artist/purple-disco-machine/130259",
}
COMA_CAT = Recording("beatport", "16924339", "Coma Cat", ("Tensnake",), PUBLIC_TRACK["source_url"],
                     ("Nu Disco / Disco",), bpm=122, version="Purple Disco Machine Extended Re-Work",
                     duration_seconds=309, camelot="7A")


def evidence(*credits):
    return {"schema_version": 1, "credits": list(credits)}


def track(recording_id):
    return Recording("beatport", recording_id, f"Fixture {recording_id}", (f"Artist {recording_id}",), "",
                     COMA_CAT.genres, bpm=122, duration_seconds=300, camelot="7A")


def fixture_credit(recording_id, role="remixer"):
    return {**PUBLIC_TRACK, "recording_id": recording_id,
            "source_url": f"https://www.beatport.com/track/fixture/{recording_id}",
            "role": role, "credit_field": role + "s"}


def sourced_role(recording, profile, role="remixer"):
    return {**fixture_credit(recording.recording_id, role), "contributor_id":profile,
            "profile_url":f"https://www.beatport.com/artist/fixture-profile/{profile}"}


class NoCatalogSearch:
    def search(self, *_args, **_kwargs):
        raise AssertionError("Contribution evidence must work without a catalog lookup.")


class ContributorEvidenceTests(unittest.TestCase):
    def adjacent_options(self, *, duration=300):
        outgoing, repeated, diverse = (track(str(i)) for i in (55001,55002,55003))
        brief = SetBrief(outgoing.artists[0],duration,150,outgoing.genres,122)
        prefix = SetProposal(brief,(Selection(outgoing,0,150,()),),duration-150,
                             SetDirection("requested",brief.genres,122))
        radio = ArtistRadio("fixture",brief.artist,NOW,"",(),())
        chart = Chart("fixture","Rotation",brief.genres[0],"US",NOW,"",(ChartEntry(70,repeated),))
        rows = (sourced_role(outgoing,"61001"),sourced_role(repeated,"61001"),sourced_role(diverse,"61002"))
        return outgoing,repeated,diverse,rows,dict(brief=brief,as_of=NOW,radio=radio,charts=(chart,),
                                                  candidates=(repeated,diverse),prefix=prefix)

    def test_adjacent_preference_requires_exact_corroboration_for_the_overlapping_role(self):
        outgoing,repeated,diverse,credits,options = self.adjacent_options()
        for alternative,expected in (
            (credits[-1],diverse),
            (sourced_role(diverse,"61002",role="producer"),repeated),
            (sourced_role(track("55004"),"61002"),repeated),
            (sourced_role(diverse,"61001"),repeated),
        ):
            with self.subTest(alternative=alternative):
                observed = read_contributor_evidence(evidence(*credits[:2],alternative))
                for horizon in (1,3):
                    actual = curate(**options,contributor_evidence=observed,sequence_horizon=horizon).selections[-1]
                    self.assertEqual(actual.recording,expected)
                    reason = CONTRIBUTOR_EDGE_DIVERSE if expected is diverse else CONTRIBUTOR_EDGE_REPEAT
                    self.assertIn(reason,actual.reasons)
                self.assertEqual(has_contributor_diversity(observed,outgoing.ref,repeated.ref,diverse.ref),
                                 expected is diverse)

        baseline = curate(**options).selections[-1]
        self.assertEqual(baseline.recording,repeated)
        self.assertNotIn(CONTRIBUTOR_EDGE_REPEAT,baseline.reasons)
        self.assertFalse(has_contributor_diversity(read_contributor_evidence(evidence(*credits)),outgoing.ref,
                                                    repeated.ref,("itunes-store",diverse.recording_id)))

    def test_adjacent_preference_keeps_better_music_evidence_and_bounded_score(self):
        outgoing,repeated,diverse,credits,options = self.adjacent_options()
        observed = read_contributor_evidence(evidence(*credits))
        stronger_chart = replace(options['charts'][0],entries=(ChartEntry(1,repeated),))
        stronger = curate(**{**options,'charts':(stronger_chart,)},contributor_evidence=observed)
        self.assertEqual(stronger.selections[-1].recording,repeated)
        for weaker in (replace(diverse,bpm=126),replace(diverse,camelot="2B"),replace(diverse,camelot=None),
                       replace(diverse,duration_seconds=30)):
            with self.subTest(weaker=weaker):
                plan = curate(**{**options,'candidates':(repeated,weaker)},contributor_evidence=observed,
                              sequence_horizon=1)
                self.assertEqual(plan.selections[-1].recording,repeated)
        repeated_fit = StemFit("fixture",.10,.10,.10)
        stem_evidence = {(outgoing.ref,repeated.ref):repeated_fit}
        for candidate_fit in (None,StemFit("different-source",.10,.10,.10),
                              StemFit("fixture",.14,.10,.10),StemFit("fixture",.10,.08,.11)):
            with self.subTest(candidate_fit=candidate_fit):
                pairs = {**stem_evidence,(outgoing.ref,diverse.ref):candidate_fit} if candidate_fit else stem_evidence
                plan = curate(**options,contributor_evidence=observed,stem_evidence=pairs)
                self.assertEqual(plan.selections[-1].recording,repeated)
                self.assertEqual(plan.selections[-1].stems,repeated_fit)
        even_stems = {**stem_evidence,(outgoing.ref,diverse.ref):repeated_fit}
        plan = curate(**options,contributor_evidence=observed,stem_evidence=even_stems)
        self.assertEqual(plan.selections[-1].recording,diverse)

    def test_adjacent_preference_keeps_a_viable_repeat_beyond_the_diverse_frontier(self):
        outgoing,repeated,first,credits,options = self.adjacent_options(duration=450)
        diverse = (first,*(track(str(i)) for i in range(55004,55023)))
        observed = read_contributor_evidence(evidence(*credits,*(sourced_role(row,"61002") for row in diverse)))
        rejected = frozenset((row.ref,next_row.ref) for row in diverse for next_row in (repeated,*diverse))
        plan = curate(**{**options,'candidates':(repeated,*diverse)},contributor_evidence=observed,
                      playback_feedback=PlaybackFeedback(rejected_edges=rejected))
        self.assertEqual(plan.unfilled_seconds,0)
        self.assertEqual(tuple(row.recording for row in plan.selections[:2]),(outgoing,repeated))
        self.assertIn(CONTRIBUTOR_EDGE_REPEAT,plan.selections[1].reasons)
        self.assertIn(plan.selections[2].recording,diverse)

    def test_adjacent_preference_preserves_the_ordinary_ninth_ranked_continuation(self):
        outgoing,repeated,first,credits,options = self.adjacent_options(duration=450)
        duplicates = (repeated,*(track(str(i)) for i in range(55100,55108)))
        diverse = (first,*(track(str(i)) for i in range(55200,55223)))
        candidates = (*duplicates,*diverse)
        survivor = duplicates[-1]
        chart = replace(options['charts'][0],entries=tuple(ChartEntry(70,row) for row in duplicates))
        dead_ends = (*duplicates[:-1],*diverse)
        rejected = frozenset((row.ref,next_row.ref) for row in dead_ends for next_row in candidates)
        observed = read_contributor_evidence(evidence(*credits,
            *(sourced_role(row,"61001") for row in duplicates),*(sourced_role(row,"61002") for row in diverse)))
        plan = curate(**{**options,'candidates':candidates,'charts':(chart,)},contributor_evidence=observed,
                      playback_feedback=PlaybackFeedback(rejected_edges=rejected))
        self.assertEqual(plan.unfilled_seconds,0)
        self.assertEqual(tuple(row.recording for row in plan.selections[:2]),(outgoing,survivor))
        self.assertTrue(all(CONTRIBUTOR_EDGE_DIVERSE not in row.reasons for row in plan.selections))

    def test_one_step_preference_keeps_the_only_recording_with_a_playable_successor(self):
        outgoing,repeated,diverse,credits,options = self.adjacent_options(duration=450)
        feedback = PlaybackFeedback(rejected_edges=frozenset({(diverse.ref,repeated.ref)}))
        plan = curate(**options,contributor_evidence=read_contributor_evidence(evidence(*credits)),
                      sequence_horizon=1,playback_feedback=feedback)
        self.assertEqual(tuple(row.recording for row in plan.selections),(outgoing,repeated,diverse))
        self.assertEqual(plan.unfilled_seconds,0)

    def test_lower_repeat_cannot_promote_an_unmeasured_edge_past_the_ordinary_winner(self):
        outgoing,repeated,diverse,credits,options = self.adjacent_options()
        winner = track("55099")
        stem_fit = StemFit("fixture",.10,.10,.10)
        evidence_with_winner = read_contributor_evidence(evidence(*credits,sourced_role(winner,"61003")))
        for horizon in (1,3):
            with self.subTest(horizon=horizon):
                plan = curate(**{**options,'candidates':(repeated,diverse,winner)},
                              contributor_evidence=evidence_with_winner,sequence_horizon=horizon,
                              stem_evidence={(outgoing.ref,winner.ref):stem_fit})
                row = plan.selections[-1]
                self.assertEqual(row.recording,winner)
                self.assertEqual(row.stems,stem_fit)
                self.assertNotIn(CONTRIBUTOR_EDGE_DIVERSE,row.reasons)

    def test_adjacent_preference_selects_a_diverse_viable_sequence_with_an_exact_opening(self):
        outgoing,repeated,diverse,credits,options = self.adjacent_options(duration=450)
        same_performer_other_edition = replace(outgoing,recording_id="55090",version="Alternate Edition")
        after = track("55091")
        for sequence_horizon in (1,3):
            with self.subTest(horizon=sequence_horizon):
                inputs = {**options,'prefix':None,'candidates':(outgoing,same_performer_other_edition,repeated,diverse,after)}
                plan = curate(**inputs,prepared_openers={outgoing.ref:150},sequence_horizon=sequence_horizon,
                              contributor_evidence=read_contributor_evidence(evidence(*credits)))
                self.assertEqual(tuple(row.recording for row in plan.selections[:2]),(outgoing,diverse))
                self.assertIn(CONTRIBUTOR_EDGE_DIVERSE,plan.selections[1].reasons)
                self.assertEqual(plan.unfilled_seconds,0)

    def test_adjacent_preference_keeps_an_existing_requested_artist_choice(self):
        outgoing,repeated,diverse,credits,options = self.adjacent_options(duration=450)
        named = replace(track("55101"),artists=outgoing.artists)
        prior = track("55102")
        prefix = replace(options['prefix'],selections=(Selection(outgoing,0,150,()),Selection(prior,150,150,())),
                         unfilled_seconds=150)
        nearby = (sourced_role(prior,"61001"),sourced_role(named,"61001"),*credits[1:])
        # There are two exact conflicts and a role-diverse candidate. The
        # existing top requested-artist pick keeps its place.
        chart = options['charts'][0]
        ranked = replace(chart,entries=(*chart.entries,ChartEntry(90,named)))
        inputs = {**options,'prefix':prefix,'charts':(ranked,),'candidates':(named,repeated,diverse)}
        self.assertEqual(curate(**inputs).selections[-1].recording,named)
        result = curate(**inputs,
                        contributor_evidence=read_contributor_evidence(evidence(*nearby)))
        self.assertEqual(result.selections[:2],prefix.selections)
        self.assertEqual(result.selections[-1].recording,named)
        self.assertIn("requested artist",result.selections[-1].reasons)

    def test_exact_beatport_version_has_a_distinct_remixer_credit(self):
        self.assertEqual(COMA_CAT.artists, ("Tensnake",))
        expected = {COMA_CAT.ref: frozenset({("beatport", "130259", "remixer")})}
        self.assertEqual(read_contributor_evidence(evidence(PUBLIC_TRACK, PUBLIC_TRACK)), expected)
        for mismatched_credit in (
            {"recording_id": "23962155"},
            {"source": "other-catalog"},
            {"contributor_id": "009999"},
            {"profile_url": ""},
            {"role": "producer"},
            {"role": "performer", "credit_field": "artists"},
            {"role": ["producer", "remixer"]},
            {"source_url": PUBLIC_TRACK["source_url"].replace("www.beatport.com", "beatport.com.example")},
            {"source_url": PUBLIC_TRACK["source_url"].replace("/track/", "/release/")},
        ):
            with self.subTest(mismatched_credit=mismatched_credit):
                self.assertEqual(read_contributor_evidence(evidence({**PUBLIC_TRACK, **mismatched_credit})), {})
        with self.assertRaisesRegex(ValueError, "schema version"):
            read_contributor_evidence({"schema_version": True, "credits": [PUBLIC_TRACK]})

    def test_rolling_fit_counts_early_history_and_is_neutral_when_the_role_differs(self):
        history = tuple(track(str(100 + i)) for i in range(10))
        alternative = track("19999999")
        artist = history[0].artists[0]
        radio = ArtistRadio("seed", artist, NOW, "", (), ())
        brief = SetBrief(artist, 1650, 150, COMA_CAT.genres, 122)
        prefix = SetProposal(brief, tuple(Selection(row, i * 150, 150, ()) for i, row in enumerate(history)),
                             150, SetDirection("requested", brief.genres, brief.target_bpm))
        runner = RollingCurator(brief, radio, NoCatalogSearch(), catalog={row.ref: row for row in (COMA_CAT, alternative)})
        early = tuple(fixture_credit(row.recording_id) for row in history[:3])
        alternate_edition = {**PUBLIC_TRACK, "recording_id": "23962155",
                             "source_url": "https://www.beatport.com/track/coma-cat/23962155"}
        for credits, expected in (
            ((), COMA_CAT), ((*early, PUBLIC_TRACK), alternative),
            ((*early, early[0], PUBLIC_TRACK), alternative),
            ((*early, alternate_edition), COMA_CAT),
            ((*(fixture_credit(row.recording_id, role="producer") for row in history[:3]), PUBLIC_TRACK), COMA_CAT),
        ):
            with self.subTest(credits=credits):
                planned, attempts = runner.top_up(NOW, prefix=prefix, started_tracks=len(history),
                    contributor_evidence=read_contributor_evidence(evidence(*credits)), search_budget=0)
                self.assertEqual(planned.selections[:10], prefix.selections)
                self.assertEqual(planned.selections[-1].recording, expected)
                self.assertFalse(attempts)

        # No soft credit treatment may eliminate the only playable candidate.
        producer_rows = [fixture_credit(row.recording_id, role="producer") for row in history]
        producer = fixture_credit(alternative.recording_id, role="producer")
        producer_evidence = read_contributor_evidence(evidence(*producer_rows, producer))
        planned = curate(brief, as_of=NOW, radio=radio, candidates=(alternative,), prefix=prefix,
                         contributor_evidence=producer_evidence)
        self.assertEqual(planned.selections[:-1], prefix.selections)
        self.assertEqual(planned.selections[-1].recording, alternative)
        self.assertIn("sourced producer or remixer already appears in this set", planned.selections[-1].reasons)

        other = track("20000000")
        options = dict(as_of=NOW, radio=radio, candidates=(alternative, other), prefix=prefix)
        self.assertEqual(curate(brief, **options).selections[-1].recording, alternative)
        self.assertEqual(curate(brief, **options, contributor_evidence=producer_evidence).selections[-1].recording, other)
        # Even ten repeated credits cannot override a stronger catalog signal.
        chart = Chart("fixture", "Disco", brief.genres[0], "US", NOW, "", (ChartEntry(1, alternative),))
        ranked = curate(brief, **options, charts=(chart,), contributor_evidence=producer_evidence)
        self.assertEqual(ranked.selections[-1].recording, alternative)

    def test_a_remixer_credit_cannot_qualify_a_recording_as_an_explicit_artist_opener(self):
        artist = "Purple Disco Machine"
        performer = Recording("beatport", "18900001", "Fixture performer", (artist,), "",
                              COMA_CAT.genres, bpm=122, camelot="7A", duration_seconds=300)
        proposal = curate(SetBrief(artist, 150, 150, COMA_CAT.genres, 122), as_of=NOW,
                          radio=ArtistRadio("pdm", artist, NOW, "", (), ()), candidates=(COMA_CAT, performer),
                          contributor_evidence=read_contributor_evidence(evidence(PUBLIC_TRACK)))
        self.assertEqual(proposal.selections[0].recording, performer)

    def test_cli_applies_local_contributor_evidence_for_both_planning_paths(self):
        opener, alternative = track("100"), track("19999999")
        artist = opener.artists[0]
        radio = ArtistRadio("seed", artist, NOW, "", (), ())
        with tempfile.TemporaryDirectory() as directory:
            catalog = Path(directory) / "catalog.json"
            catalog.write_text(json.dumps([asdict(row) for row in (opener, COMA_CAT, alternative)]))
            credits = Path(directory) / "credits.json"
            credits.write_text(json.dumps(evidence(fixture_credit(opener.recording_id), PUBLIC_TRACK)))
            args = ["hyphy-curator", "plan", artist, "--artist-id", "seed", "--hours", ".08333333333333333",
                    "--genre", "Nu Disco / Disco", "--catalog", str(catalog)]
            for mode in ([], ["--rolling", "--max-search-requests", "0"]):
                for source_args, expected in (([], COMA_CAT), (["--contributor-evidence", str(credits)], alternative)):
                    with (self.subTest(mode=mode, evidence=bool(source_args)),
                          patch("sys.argv", args + mode + source_args),
                          patch("hyphy_curator.cli.ListenBrainzRadio") as service,
                          patch("hyphy_curator.cli.public_catalog_search", return_value=NoCatalogSearch()),
                          contextlib.redirect_stdout(io.StringIO()) as stdout):
                        service.return_value.radio.return_value = radio
                        main()
                        score = json.loads(stdout.getvalue())
                        self.assertEqual([row["recording"]["recording_id"] for row in score["selections"]],
                                         [opener.recording_id, expected.recording_id])
