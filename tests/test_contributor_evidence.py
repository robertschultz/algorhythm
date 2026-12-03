import contextlib
from dataclasses import asdict
from datetime import datetime, timezone
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from hyphy_curator.catalog import ArtistRadio, Chart, ChartEntry, Recording
from hyphy_curator.cli import main
from hyphy_curator.contributor_evidence import read_contributor_evidence
from hyphy_curator.curation import Selection, SetBrief, SetDirection, SetProposal, curate
from hyphy_curator.rolling import RollingCurator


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


class NoCatalogSearch:
    def search(self, *_args, **_kwargs):
        raise AssertionError("Contribution evidence must work without a catalog lookup.")


class ContributorEvidenceTests(unittest.TestCase):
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
