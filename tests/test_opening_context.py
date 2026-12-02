from dataclasses import replace
from datetime import datetime, timezone
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from hyphy_curator.catalog import Recording
from hyphy_curator.musicbrainz import MusicBrainzDeferred, MusicBrainzPacer
from hyphy_curator.opening import (
    OpeningBrief, _context_key, _lookup_opening_context, recommend_opening,
)
from hyphy_curator.opening_context import OpeningContexts


OBSERVED = datetime(2026, 12, 2, tzinfo=timezone.utc)
WORK = "2fdd5d54-b316-3ffc-b39a-f005f347ba7d"
MATCHES = "dbf441c6-5fd4-495d-b6c1-9a22305ea3f1", "15e5d970-6097-4f1e-8c9f-72da4cf3a278"
LONG_EDIT = "3174946f-d18b-4d65-9646-1e19ae4e3f72"


def candidates():
    tagged = Recording(
        "apple-music", "1", "Mary's Boy Child / Oh My Lord", ("Boney M.",),
        "https://example.test/track/1", ("Disco",), duration_seconds=243.4, bpm=112.414,
        popularity_percentile=94, popularity_observed_at=OBSERVED.isoformat(),
    )
    companion = replace(tagged, recording_id="2", title="Ordinary Disco", artists=("Fixture Artist",),
                        popularity_percentile=61)
    return tagged, companion


class MusicBrainzFixture:
    def __init__(self, track, *, conflict=None, truncated=False):
        self.track = track
        self.conflict = conflict
        self.truncated = truncated
        self.paths = []

    def __call__(self, url):
        request = urlsplit(url)
        self.paths.append(request.path)
        if request.path == "/ws/2/recording":
            self.query = parse_qs(request.query)["query"][0]
            rows = [
                {"id": recording_id, "title": self.track.title, "length": milliseconds,
                 "artist-credit": [{"name": self.track.artists[0]}]}
                for recording_id, milliseconds in zip((*MATCHES, LONG_EDIT), (243_000, 243_070, 310_000))
            ]
            return {"count": 31 if self.truncated else len(rows), "recordings": rows}
        recording_id = request.path.removeprefix("/ws/2/recording/")
        if recording_id in MATCHES:
            work = self.conflict if recording_id == MATCHES[1] and self.conflict else WORK
            return {"id": recording_id, "relations": [
                {"type": "performance", "target-type": "work", "work": {"id": work}},
            ]}
        if request.path == f"/ws/2/work/{WORK}":
            return {"id": WORK, "tags": [{"name": "christmas music", "count": 1},
                                        {"name": "disco", "count": 2}]}
        raise AssertionError(f"Unexpected MusicBrainz lookup {request.path}")


class ImmediatePacer:
    def fetch(self, operation, url, *, background=False):
        if not background:
            raise AssertionError("Work lookups must yield to foreground catalog requests")
        return operation(url)


class OpeningContextTests(unittest.TestCase):
    def test_default_opener_warms_exact_work_and_cache_only_reorders_later_opening(self):
        tagged, companion = candidates()
        browser = MusicBrainzFixture(tagged)
        jobs = []
        contexts = OpeningContexts(_lookup_opening_context, browser, pacer=ImmediatePacer(), launch=jobs.append)
        brief = OpeningBrief(genres=("Disco",))
        with patch("hyphy_curator.opening._OPENING_CONTEXTS", contexts):
            first, = recommend_opening(brief, evidence=(tagged, companion), limit=1, as_of=OBSERVED)
            self.assertEqual(first.reference, tagged.ref)
            self.assertEqual(browser.paths, [])
            self.assertEqual(len(jobs), 1)
            jobs.pop()()
            proof = contexts.get(_context_key(tagged))
            self.assertEqual(proof.work_url, f"https://musicbrainz.org/work/{WORK}")
            self.assertEqual(proof.recording_ids, MATCHES)
            self.assertEqual(proof.tags, {"christmas music"})
            self.assertIn("dur:[241400 TO 245400]", browser.query)
            leads = recommend_opening(brief, evidence=(tagged, companion), limit=2, discover=None, as_of=OBSERVED)
            self.assertEqual([lead.reference for lead in leads], [companion.ref, tagged.ref])
            # A separate edit or a different provider has its own independent evidence.
            edit = replace(tagged, duration_seconds=310)
            self.assertIsNone(contexts.get(_context_key(edit)))
            self.assertIsNone(contexts.get(_context_key(replace(tagged, source="beatport"))))
            self.assertEqual(len(browser.paths), 4)
            self.assertEqual(jobs, [])

            for explicit in (OpeningBrief(title=tagged.title), OpeningBrief(artist="Boney M."),
                             OpeningBrief(genres=("Disco", "Christmas Music"))):
                chosen, = recommend_opening(
                    explicit, evidence=(tagged, companion), limit=1, discover=None, as_of=OBSERVED,
                )
                self.assertEqual(chosen.reference, tagged.ref)
            only, = recommend_opening(brief, evidence=(tagged,), limit=1, discover=None, as_of=OBSERVED)
            self.assertEqual(only.reference, tagged.ref)
            self.assertEqual(len(browser.paths), 4)

    def test_conflicting_works_and_incomplete_recording_search_do_not_confer_tags(self):
        tagged, _ = candidates()
        unsafe = MusicBrainzFixture(tagged, conflict="3174946f-d18b-4d65-9646-1e19ae4e3f72")
        self.assertIsNone(_lookup_opening_context(tagged, unsafe))
        self.assertFalse(any("/work/" in path for path in unsafe.paths))
        incomplete = MusicBrainzFixture(tagged, truncated=True)
        self.assertIsNone(_lookup_opening_context(tagged, incomplete))
        self.assertEqual(incomplete.paths, ["/ws/2/recording"])

    def test_single_background_slot_and_bounded_missing_result(self):
        tagged, companion = candidates()
        time = [10.0]
        jobs = []
        contexts = OpeningContexts(lambda *_: None, object(), clock=lambda: time[0], launch=jobs.append)
        missing, next_candidate = _context_key(tagged), _context_key(companion)
        contexts.observe(missing, tagged)
        contexts.observe(next_candidate, companion)
        self.assertEqual(len(jobs), 1)
        jobs.pop()()
        self.assertIsNone(contexts.get(missing))
        contexts.observe(missing, tagged)
        self.assertEqual(jobs, [])
        contexts.observe(next_candidate, companion)
        self.assertEqual(len(jobs), 1)
        jobs.pop()()
        time[0] += 3601
        contexts.observe(missing, tagged)
        self.assertEqual(len(jobs), 1)

    def test_background_worker_leaves_foreground_lookups_first_claim_on_shared_pacing(self):
        time = [0.0]
        pacer = MusicBrainzPacer(clock=lambda: time[0])
        requests = []
        pacer.fetch(requests.append, "foreground")
        time[0] += 1.1
        with self.assertRaises(MusicBrainzDeferred):
            pacer.fetch(requests.append, "background", background=True)
        pacer.fetch(requests.append, "foreground again")
        time[0] += 3.1
        pacer.fetch(requests.append, "background", background=True)
        self.assertEqual(requests, ["foreground", "foreground again", "background"])


if __name__ == "__main__":
    unittest.main()
