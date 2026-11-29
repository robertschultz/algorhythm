from dataclasses import replace
from datetime import timedelta
from email.utils import format_datetime
from functools import partial
from http.client import IncompleteRead
import json
from threading import Event, Thread
import unittest
from urllib.parse import parse_qs, urlparse
from urllib.error import HTTPError

from catalog_fixtures import NOW, SEED_ID, song
from hyphy_curator.artist_relations import ArtistRelationCache, public_artist_radio
from hyphy_curator.catalog import ArtistRadio
from hyphy_curator.curation import SetBrief, curate
from hyphy_curator.musicbrainz import MusicBrainzPacer, resolve_artist


NEIGHBOR = "00000000-0000-0000-0000-000000000009"


def snapshot(artist, artist_id, now):
    return ArtistRadio(artist_id or SEED_ID, artist, now, "https://fixture.invalid/relations",
                       (song("suggestion", "Neighbor"),),
                       ((NEIGHBOR, "Neighbor"), ("other-id", "NEIGHBOR"), (artist_id or SEED_ID, artist)),
                       (("suggestion", 25),))


class Response:
    def __init__(self, value):
        self.body = json.dumps(value).encode()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def read(self, limit):
        return self.body[:limit]


class ArtistRelationTests(unittest.TestCase):
    def test_cached_reads_do_not_fetch_and_lookups_are_keyed_and_expire(self):
        now = [NOW]
        calls = []

        def lookup(artist, artist_id, at):
            calls.append((artist, artist_id))
            return snapshot(artist, artist_id, at)

        cache = ArtistRelationCache(lookup=lookup, clock=lambda: now[0], ttl=timedelta(seconds=10))
        self.assertEqual(cache.get("Seed").status, "missing")
        self.assertEqual(calls, [])
        first = cache.refresh("Seed")
        self.assertEqual(first.status, "ready")
        self.assertEqual(cache.get("SEED"), first)
        self.assertEqual(first.radio.source_url, "https://fixture.invalid/relations")
        self.assertEqual(first.radio.observed_at, NOW)
        self.assertEqual(first.radio.related_artists, ((NEIGHBOR, "Neighbor"),))
        self.assertEqual(first.radio.recordings, ())
        self.assertEqual(first.radio.listen_counts, ())
        self.assertEqual(cache.get("Seed", artist_id=NEIGHBOR).status, "missing")
        self.assertEqual(cache.refresh("Seed", artist_id=NEIGHBOR).radio.artist_id, NEIGHBOR)
        now[0] += timedelta(seconds=10)
        self.assertEqual(cache.get("Seed").status, "missing")
        self.assertIsNone(cache.get("Seed").radio)
        self.assertEqual(cache.refresh("Seed").radio.observed_at, now[0])
        self.assertEqual(calls, [("Seed", None), ("Seed", NEIGHBOR), ("Seed", None)])

    def test_timeout_has_backoff_and_does_not_publish_stale_or_mismatched_data(self):
        now = [NOW]
        calls = []

        def lookup(artist, artist_id, at):
            calls.append(artist)
            if len(calls) == 1:
                raise TimeoutError()
            if len(calls) == 2:
                return snapshot("Wrong artist", artist_id, at)
            return snapshot(artist, artist_id, at)

        cache = ArtistRelationCache(lookup=lookup, clock=lambda: now[0], retry_delay=timedelta(seconds=20))
        failed = cache.refresh("Seed")
        self.assertEqual((failed.status, failed.error_type), ("backoff", "TimeoutError"))
        self.assertEqual(failed.retry_at, NOW + timedelta(seconds=20))
        self.assertIsNone(failed.radio)
        self.assertEqual(cache.refresh("Seed"), failed)
        self.assertEqual(calls, ["Seed"])

        now[0] += timedelta(seconds=20)
        self.assertEqual(cache.refresh("Seed").error_type, "ValueError")
        now[0] += timedelta(seconds=20)
        self.assertEqual(cache.refresh("Seed").status, "ready")

    def test_same_key_coalesces_refresh_while_worker_holds_no_read_lock(self):
        began, release = Event(), Event()
        results = []

        def lookup(artist, artist_id, at):
            began.set()
            if not release.wait(2):
                raise TimeoutError()
            return snapshot(artist, artist_id, at)

        cache = ArtistRelationCache(lookup=lookup, clock=lambda: NOW)
        thread = Thread(target=lambda: results.append(cache.refresh("Seed")), daemon=True)
        thread.start()
        try:
            self.assertTrue(began.wait(1))
            self.assertEqual(cache.get("Seed").status, "refreshing")
            self.assertEqual(cache.refresh("SEED").status, "refreshing")
        finally:
            release.set()
            thread.join(2)
        self.assertEqual([row.status for row in results], ["ready"])

    def test_incomplete_provider_body_respects_backoff(self):
        calls = []

        def lookup(artist, artist_id, now):
            calls.append(artist)
            raise IncompleteRead(b"partial")

        cache = ArtistRelationCache(lookup=lookup, clock=lambda: NOW)
        failure = cache.refresh("Seed")
        self.assertEqual((failure.status, failure.error_type), ("backoff", "IncompleteRead"))
        self.assertEqual(cache.refresh("Seed"), failure)
        self.assertEqual(calls, ["Seed"])

    def test_distinct_refreshes_share_a_separate_in_flight_limit(self):
        began, release = Event(), Event()
        calls, results = [], []

        def lookup(artist, artist_id, at):
            calls.append((artist, artist_id))
            if artist == "Seed":
                began.set()
                if not release.wait(2):
                    raise TimeoutError()
            return snapshot(artist, artist_id, at)

        cache = ArtistRelationCache(lookup=lookup, clock=lambda: NOW, capacity=3, max_in_flight=1)
        thread = Thread(target=lambda: results.append(cache.refresh("Seed")), daemon=True)
        thread.start()
        try:
            self.assertTrue(began.wait(1))
            self.assertEqual(cache.refresh("SEED").status, "refreshing")
            self.assertEqual(cache.refresh("Other", artist_id="provider:other").status, "busy")
            self.assertEqual(cache.get("Other", artist_id="provider:other").status, "missing")
            self.assertEqual(calls, [("Seed", None)])
        finally:
            release.set()
            thread.join(2)
        self.assertEqual([row.status for row in results], ["ready"])
        self.assertEqual(cache.refresh("Other", artist_id="provider:other").radio.artist_id, "provider:other")
        self.assertEqual(cache.get("Seed").status, "ready")
        self.assertEqual(calls, [("Seed", None), ("Other", "provider:other")])

    def test_public_lookup_fetches_only_relationships_under_a_shared_budget(self):
        elapsed = [0.0]
        requests = []

        def open_fixture(request, *, timeout):
            requests.append((request.full_url, timeout))
            elapsed[0] += 1
            if "musicbrainz.org/ws/2/artist" in request.full_url:
                return Response({"artists": [{"id": SEED_ID, "name": "Seed"}]})
            if "lb-radio/artist/" in request.full_url:
                return Response({"near": [None, {"similar_artist_mbid": SEED_ID, "similar_artist_name": "Seed"},
                                           {"similar_artist_mbid": NEIGHBOR, "similar_artist_name": "Neighbor"}],
                                 "other": [{"similar_artist_mbid": NEIGHBOR, "similar_artist_name": "Duplicate"}]})
            self.fail(f"Unexpected artist relationship request {request.full_url}")

        pacer = MusicBrainzPacer(clock=lambda: elapsed[0])
        provider = partial(public_artist_radio, timeout=4, opener=open_fixture, now_monotonic=lambda: elapsed[0], pacer=pacer)
        cache = ArtistRelationCache(lookup=provider, clock=lambda: NOW)
        first = cache.refresh("Seed")
        self.assertEqual([remaining for _, remaining in requests], [4, 3])
        self.assertEqual(first.radio.artist_id, SEED_ID)
        self.assertEqual(first.radio.related_artists, ((NEIGHBOR, "Neighbor"),))
        self.assertIn("api.listenbrainz.org", first.radio.source_url)
        self.assertEqual(parse_qs(urlparse(first.radio.source_url).query)["max_recordings_per_artist"], ["1"])
        self.assertEqual(first.radio.recordings, ())
        self.assertEqual(first.radio.listen_counts, ())

        requests.clear()
        elapsed[0] = 0
        cache.refresh("Seed", artist_id=SEED_ID)
        self.assertEqual(requests, [(first.radio.source_url, 4)])

        requests.clear()
        with self.assertRaisesRegex(ValueError, "MusicBrainz artist ID"):
            provider("Seed", "provider:other", NOW)
        self.assertEqual(requests, [])

        elapsed[0] = 0
        with self.assertRaises(TimeoutError):
            public_artist_radio("Seed", None, NOW, timeout=1.5,
                                opener=open_fixture, now_monotonic=lambda: elapsed[0],
                                pacer=MusicBrainzPacer(clock=lambda: elapsed[0]))
        self.assertEqual([remaining for _, remaining in requests], [1.5, 0.5])

    def test_musicbrainz_gate_never_waits_or_sends_concurrent_name_resolutions(self):
        entered, release = Event(), Event()
        elapsed = [0.0]
        pacer = MusicBrainzPacer(clock=lambda: elapsed[0])
        requests = []

        def open_fixture(request, *, timeout):
            url = urlparse(request.full_url)
            requests.append(url.hostname)
            if url.hostname == 'musicbrainz.org':
                entered.set()
                if not release.wait(2):raise TimeoutError('Fixture MusicBrainz request did not finish.')
                return Response({'artists':[{'id':SEED_ID,'name':'Seed'}]})
            return Response({})

        provider=partial(public_artist_radio,opener=open_fixture,now_monotonic=lambda:elapsed[0],pacer=pacer)
        cache_a=ArtistRelationCache(lookup=provider,clock=lambda:NOW+timedelta(seconds=elapsed[0]))
        cache_b=ArtistRelationCache(lookup=provider,clock=lambda:NOW+timedelta(seconds=elapsed[0]))
        worker=Thread(target=lambda:cache_a.refresh('Seed'),daemon=True)
        worker.start()
        try:
            self.assertTrue(entered.wait(1))
            deferred=cache_b.refresh('Other')
            self.assertEqual((deferred.status,deferred.retry_at),('backoff',NOW+timedelta(seconds=1)))
            self.assertEqual(requests,['musicbrainz.org'])
            self.assertEqual(cache_b.refresh('Other',artist_id=NEIGHBOR).status,'empty')
            self.assertEqual(requests,['musicbrainz.org','api.listenbrainz.org'])
        finally:
            release.set()
            worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertEqual(cache_a.get('Seed').status,'empty')
        elapsed[0]=.999
        self.assertEqual(cache_b.refresh('Other'),deferred)
        elapsed[0]=1
        self.assertEqual(resolve_artist('Other',lambda url:{'artists':[{'id':NEIGHBOR,'name':'Other'}]},pacer=pacer),NEIGHBOR)

    def test_provider_retry_after_defers_other_names_and_allows_exact_id_radio(self):
        cases=((429,'17',17),(503,format_datetime(NOW+timedelta(seconds=51),usegmt=True),51),
               (503,None,60),(429,'7200',7200),(503,'invalid',60))
        for status, header, seconds in cases:
            with self.subTest(status=status,header=header):
                elapsed=[0.0]
                now=lambda: NOW+timedelta(seconds=elapsed[0])
                pacer=MusicBrainzPacer(clock=lambda:elapsed[0],wall_clock=now)
                requests=[]

                def open_fixture(request, *, timeout):
                    url=urlparse(request.full_url)
                    requests.append(url.hostname)
                    if url.hostname=='musicbrainz.org':
                        raise HTTPError(request.full_url,status,'busy',{'Retry-After':header} if header is not None else None,None)
                    return Response({})

                provider=partial(public_artist_radio,opener=open_fixture,now_monotonic=lambda:elapsed[0],pacer=pacer)
                cache=ArtistRelationCache(lookup=provider,clock=now)
                first=cache.refresh('First artist')
                cache_seconds=min(seconds,3600)
                self.assertEqual((first.status,first.error_type,first.retry_at),
                                 ('backoff','MusicBrainzDeferred',NOW+timedelta(seconds=cache_seconds)))
                self.assertEqual(cache.refresh('Second artist').retry_at,first.retry_at)
                self.assertEqual(cache.refresh('First artist'),first)
                self.assertEqual(requests,['musicbrainz.org'])
                self.assertEqual(cache.refresh('Second artist',artist_id=NEIGHBOR).status,'empty')
                self.assertEqual(requests,['musicbrainz.org','api.listenbrainz.org'])
                if cache_seconds<seconds:
                    elapsed[0]=cache_seconds
                    self.assertEqual(cache.refresh('First artist').retry_at,NOW+timedelta(seconds=seconds))
                    self.assertEqual(requests,['musicbrainz.org','api.listenbrainz.org'])
                elapsed[0]=seconds
                cache.refresh('Second artist')
                self.assertEqual(requests,['musicbrainz.org','api.listenbrainz.org','musicbrainz.org'])

    def test_relationships_do_not_replace_genre_or_tempo_evidence(self):
        radio = ArtistRelationCache(lookup=snapshot, clock=lambda: NOW).refresh("Seed").radio
        opener = song("opener", "Seed", "House", 124)
        outside = song("wrong-style", "Neighbor", "Pop", 124)
        missing_tempo = song("unknown-pulse", "Neighbor", "House", None)
        usable = song("known-pulse", "Other Artist", "House", 124)
        brief = SetBrief("Seed", 300, 150, ("House",), 124)
        prefix = curate(brief, as_of=NOW, radio=radio, candidates=(opener,), max_new_tracks=1)

        plan = curate(brief, as_of=NOW, radio=radio, candidates=(outside, missing_tempo, usable),
                      prefix=prefix, max_new_tracks=1)
        self.assertEqual(plan.selections[-1].recording, usable)
        eligible_neighbor = replace(missing_tempo, bpm=124)
        related = curate(brief, as_of=NOW, radio=radio, candidates=(eligible_neighbor, usable),
                         prefix=prefix, max_new_tracks=1)
        self.assertEqual(related.selections[-1].recording, eligible_neighbor)
        self.assertIn("related artist in the sourced radio snapshot", related.selections[-1].reasons)


if __name__ == "__main__":
    unittest.main()
