"""Cache verified work themes without adding lookups to an opening deadline."""

from collections import OrderedDict
from dataclasses import dataclass
from threading import Lock, Thread
from time import monotonic, sleep

from hyphy_curator.curation import genre_label
from hyphy_curator.musicbrainz import MusicBrainzDeferred, PROCESS_PACER


SEASONAL_TAGS = frozenset((
    "christmas", "christmas music", "holiday", "holiday music", "xmas", "halloween", "halloween music",
    "new year", "new year music",
))
CACHE_SIZE = 128
POSITIVE_SECONDS = 24 * 60 * 60
NO_EVIDENCE_SECONDS = 60 * 60
FAILURE_SECONDS = 60
LOOKUP_SECONDS = 25


@dataclass(frozen=True)
class SeasonalContext:
    work_url: str
    recording_ids: tuple[str, ...]
    tags: frozenset[str]


def seasonal_tags(tags):
    return frozenset(genre_label(tag) for tag in tags) & SEASONAL_TAGS


class OpeningContexts:
    """Keep at most one background lookup active, with no waiting queue."""

    def __init__(self, lookup, fetch, *, pacer=PROCESS_PACER, clock=monotonic, launch=None):
        self._lookup = lookup
        self._fetch = fetch
        self._pacer = pacer
        self._clock = clock
        self._launch = launch or self._start
        self._lock = Lock()
        self._cache = OrderedDict()
        self._active = False

    @staticmethod
    def _start(job):
        Thread(target=job, name="curator-opening-context", daemon=True).start()

    def get(self, key):
        if key is None:
            return None
        with self._lock:
            cached = self._cache.get(key)
            return cached[1] if cached and cached[0] > self._clock() else None

    def observe(self, key, track):
        with self._lock:
            cached = self._cache.get(key)
            if self._active or (cached and cached[0] > self._clock()):
                return
            self._active = True
        try:
            self._launch(lambda: self._warm(key, track))
        except RuntimeError:
            with self._lock:
                self._active = False

    def _warm(self, key, track):
        proof, ttl = None, FAILURE_SECONDS
        deadline = self._clock() + LOOKUP_SECONDS

        def get_json(url):
            while self._clock() < deadline:
                try:
                    document = self._pacer.fetch(self._fetch, url, background=True)
                    if not isinstance(document, dict):
                        raise ValueError("MusicBrainz returned an invalid document.")
                    return document
                except MusicBrainzDeferred as error:
                    if error.http_status or self._clock() + error.retry_after_seconds >= deadline:
                        raise
                    sleep(error.retry_after_seconds)
            raise TimeoutError("Opening context lookup expired.")

        try:
            proof = self._lookup(track, get_json)
            ttl = POSITIVE_SECONDS if proof else NO_EVIDENCE_SECONDS
        except (OSError, KeyError, TypeError, ValueError):
            pass
        finally:
            with self._lock:
                self._cache[key] = self._clock() + ttl, proof
                self._cache.move_to_end(key)
                if len(self._cache) > CACHE_SIZE:
                    self._cache.popitem(last=False)
                self._active = False
