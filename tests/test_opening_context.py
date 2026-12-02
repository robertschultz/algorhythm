from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timezone
from threading import Condition, Event
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from hyphy_curator.catalog import Recording
from hyphy_curator.musicbrainz import MusicBrainzDeferred, MusicBrainzPacer
from hyphy_curator.opening import (
    OpeningBrief, _HistoricalCatalog, _context_key, _lookup_opening_context,
    _musicbrainz_recordings, recommend_opening,
)
from hyphy_curator.opening_context import OpeningContexts


OBSERVED = datetime(2026, 12, 2, tzinfo=timezone.utc)
WORK = "2fdd5d54-b316-3ffc-b39a-f005f347ba7d"
MATCHES = "dbf441c6-5fd4-495d-b6c1-9a22305ea3f1", "15e5d970-6097-4f1e-8c9f-72da4cf3a278"
LONG_EDIT = "3174946f-d18b-4d65-9646-1e19ae4e3f72"
ABSTENTIONS = ("d7f3e0c6-921a-489c-947b-f927aa2c2bff", "9a2b955f-cf1e-43ce-80fc-f46f290e3a93")
OUTSIDE_WINDOW = "a30c6687-24eb-4997-8815-b4c70c689a86"
CATALOG_LENGTHS = {
    MATCHES[0]: 242_973, ABSTENTIONS[0]: 242_040, ABSTENTIONS[1]: 243_000,
    OUTSIDE_WINDOW: 241_000, MATCHES[1]: 242_906,
}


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
    def __init__(self, track, *, lengths=CATALOG_LENGTHS, links=None, truncated=False, failed=None,
                 invalid=None):
        self.track = track
        self.lengths = lengths
        self.links = {identifier: (WORK,) for identifier in MATCHES} if links is None else links
        self.truncated = truncated
        self.failed = failed
        self.invalid = invalid
        self.paths = []

    def __call__(self, url):
        request = urlsplit(url)
        self.paths.append(request.path)
        if request.path == "/ws/2/recording":
            self.query = parse_qs(request.query)["query"][0]
            rows = [
                {"id": recording_id, "title": self._title(recording_id), "length": milliseconds,
                 "artist-credit": [{"name": self.track.artists[0]}]}
                for recording_id, milliseconds in self.lengths.items()
            ]
            return {"count": 31 if self.truncated else len(rows), "recordings": rows}
        recording_id = request.path.removeprefix("/ws/2/recording/")
        if recording_id == self.failed:
            raise OSError("Transient MusicBrainz failure")
        if recording_id in self.lengths:
            returned_length = 310_000 if recording_id == self.invalid else self.lengths[recording_id]
            return {"id": recording_id, "title": self._title(recording_id), "length": returned_length,
                    "video": False, "disambiguation": "", "relations": [
                {"type": "performance", "target-type": "work", "work": {"id": work}}
                for work in self.links.get(recording_id, ())
            ]}
        if request.path == f"/ws/2/work/{WORK}":
            return {"id": WORK, "tags": [{"name": "christmas music", "count": 1},
                                        {"name": "disco", "count": 2}]}
        raise AssertionError(f"Unexpected MusicBrainz lookup {request.path}")

    def _title(self, identifier):
        return self.track.title.replace("'", "’") if identifier in MATCHES else self.track.title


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
            self.assertNotIn(f"/ws/2/recording/{OUTSIDE_WINDOW}", browser.paths)
            leads = recommend_opening(brief, evidence=(tagged, companion), limit=2, discover=None, as_of=OBSERVED)
            self.assertEqual([lead.reference for lead in leads], [companion.ref, tagged.ref])
            # A separate edit or a different provider has its own independent evidence.
            edit = replace(tagged, duration_seconds=310)
            self.assertIsNone(contexts.get(_context_key(edit)))
            self.assertIsNone(contexts.get(_context_key(replace(tagged, source="beatport"))))
            self.assertEqual(len(browser.paths), 6)
            self.assertEqual(jobs, [])

            for explicit in (OpeningBrief(title=tagged.title), OpeningBrief(artist="Boney M."),
                             OpeningBrief(genres=("Disco", "Christmas Music"))):
                chosen, = recommend_opening(
                    explicit, evidence=(tagged, companion), limit=1, discover=None, as_of=OBSERVED,
                )
                self.assertEqual(chosen.reference, tagged.ref)
            only, = recommend_opening(brief, evidence=(tagged,), limit=1, discover=None, as_of=OBSERVED)
            self.assertEqual(only.reference, tagged.ref)
            self.assertEqual(len(browser.paths), 6)

    def test_conflicting_works_and_incomplete_recording_search_do_not_confer_tags(self):
        tagged, _ = candidates()
        another_work = "55555555-5555-5555-5555-555555555555"
        for links in ({MATCHES[0]: (WORK,), MATCHES[1]: (another_work,)},
                      {MATCHES[0]: (WORK, another_work), MATCHES[1]: (WORK,)},
                      {MATCHES[0]: (WORK,), ABSTENTIONS[0]: ("unparseable",), MATCHES[1]: (WORK,)}):
            with self.subTest(links=links):
                unsafe = MusicBrainzFixture(tagged, links=links)
                self.assertIsNone(_lookup_opening_context(tagged, unsafe))
                self.assertFalse(any("/work/" in path for path in unsafe.paths))
        incomplete = MusicBrainzFixture(tagged, truncated=True)
        self.assertIsNone(_lookup_opening_context(tagged, incomplete))
        self.assertEqual(incomplete.paths, ["/ws/2/recording"])

    def test_duplicates_require_two_links_and_never_ignore_unavailable_details(self):
        tagged, _ = candidates()
        no_agreement = MusicBrainzFixture(tagged, links={MATCHES[0]: (WORK,)})
        self.assertIsNone(_lookup_opening_context(tagged, no_agreement))
        invalid = MusicBrainzFixture(tagged, invalid=ABSTENTIONS[0])
        self.assertIsNone(_lookup_opening_context(tagged, invalid))
        unavailable = MusicBrainzFixture(tagged, failed=ABSTENTIONS[0])
        with self.assertRaises(OSError):
            _lookup_opening_context(tagged, unavailable)
        for fixture in (no_agreement, invalid, unavailable):
            self.assertFalse(any("/work/" in path for path in fixture.paths))

        unique = MusicBrainzFixture(tagged, lengths={MATCHES[0]: 242_973, LONG_EDIT: 310_000})
        proof = _lookup_opening_context(tagged, unique)
        self.assertEqual(proof.recording_ids, (MATCHES[0],))
        self.assertNotIn(f"/ws/2/recording/{LONG_EDIT}", unique.paths)

        oversized = MusicBrainzFixture(tagged, lengths={
            **CATALOG_LENGTHS,
            **{f"55555555-5555-5555-5555-55555555555{index}": 243_000 for index in range(3)},
        })
        self.assertIsNone(_lookup_opening_context(tagged, oversized))
        self.assertEqual(oversized.paths, ["/ws/2/recording"])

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

    def test_cold_named_and_historical_openings_wait_for_active_background_and_cooldown(self):
        for brief in (OpeningBrief(title="One Disco Recording"),
                      OpeningBrief(genres=("Disco",), start_year=1978, end_year=1978)):
            with self.subTest(brief=brief):
                self._assert_opening_gets_foreground_slot(brief)

    def _assert_opening_gets_foreground_slot(self, brief):
        pacer = MusicBrainzPacer()
        started, release, active_wait, cooldown_wait = (Event() for _ in range(4))
        requests = []

        class ObservedGate(Condition):
            def wait(self, timeout=None):
                (active_wait if pacer._active else cooldown_wait).set()
                return super().wait(timeout)

        pacer._gate = ObservedGate()

        def background(url):
            requests.append(url)
            started.set()
            self.assertTrue(release.wait(5))

        def search(url):
            requests.append(url)
            return {"recordings": [{
                "id": MATCHES[0], "title": "One Disco Recording", "length": 243_000,
                "artist-credit": [{"name": "Fixture Artist"}], "first-release-date": "1978",
                "tags": [{"name": "Disco", "count": 1}],
            }]}

        def provider(direction, **options):
            return _musicbrainz_recordings(direction, fetch=search, pacer=pacer, **options)

        with (ThreadPoolExecutor(max_workers=2) as pool,
              patch("hyphy_curator.opening._musicbrainz_recordings", side_effect=provider),
              patch("hyphy_curator.opening._HISTORICAL_CATALOG", _HistoricalCatalog())):
            enrichment = pool.submit(pacer.fetch, background, "background", background=True)
            try:
                self.assertTrue(started.wait(2))
                opener = pool.submit(recommend_opening, brief, limit=1, as_of=OBSERVED)
                self.assertTrue(active_wait.wait(2))
                self.assertEqual(recommend_opening(brief, discover=None, as_of=OBSERVED), ())
                self.assertEqual(requests, ["background"])
                release.set()
                self.assertTrue(cooldown_wait.wait(2))
                with self.assertRaises(MusicBrainzDeferred):
                    pacer.fetch(self.fail, "Unexpected second background lookup", background=True)
                self.assertEqual(requests, ["background"])
                lead, = opener.result(timeout=3)
                self.assertEqual(lead.reference, ("musicbrainz", MATCHES[0]))
                self.assertEqual(len(requests), 2)
            finally:
                release.set()
            enrichment.result(timeout=2)

    def test_exhausted_background_wait_remains_distinct_from_catalog_no_match(self):
        pacer = MusicBrainzPacer()
        started, release = Event(), Event()

        def background(_):
            started.set()
            self.assertTrue(release.wait(4))

        def provider(brief, *, as_of):
            return _musicbrainz_recordings(brief, fetch=self.fail, pacer=pacer)

        with (ThreadPoolExecutor(max_workers=1) as pool,
              patch("hyphy_curator.opening.OPENING_CONTEXT_WAIT_SECONDS", .02)):
            enrichment = pool.submit(pacer.fetch, background, "background", background=True)
            try:
                self.assertTrue(started.wait(2))
                with self.assertRaises(MusicBrainzDeferred) as deferred:
                    recommend_opening(OpeningBrief(title="One Disco Recording"),
                                      discover=provider, as_of=OBSERVED)
                self.assertTrue(deferred.exception.background_conflict)
            finally:
                release.set()
            enrichment.result(timeout=2)


if __name__ == "__main__":
    unittest.main()
