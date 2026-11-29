"""Acquire artist relation context outside the playback-critical path."""

from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from http.client import HTTPException
import json
from math import isfinite
from threading import Lock
from time import monotonic
from typing import Literal
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from hyphy_curator.catalog import ArtistRadio, normalized
from hyphy_curator.musicbrainz import MusicBrainzDeferred, PROCESS_PACER, resolve_artist
from hyphy_curator.sources import LISTENBRAINZ, MBID


MAX_RESPONSE_BYTES = 1_000_000
MAX_RELATIONS = 16
MAX_CACHE_RECHECK_SECONDS = 3600


def public_artist_radio(artist: str, musicbrainz_artist_id: str | None, observed_at: datetime, *, timeout=8.0,
                        opener=urlopen, now_monotonic=monotonic, pacer=PROCESS_PACER) -> ArtistRadio:
    """Resolve an artist name or reuse a caller-verified MusicBrainz ID binding.

    HTTP operations share a best-effort budget. The caller schedules this work
    outside playback because platform DNS and body reads can outlast it.
    """
    if type(timeout) not in (int, float) or not isfinite(timeout) or timeout <= 0:
        raise ValueError("Artist radio needs a positive finite timeout.")
    if musicbrainz_artist_id is not None and (
            not isinstance(musicbrainz_artist_id, str) or not MBID.fullmatch(musicbrainz_artist_id)):
        raise ValueError("Supply a valid MusicBrainz artist ID for public artist relations.")
    deadline = now_monotonic() + timeout

    def fetch(url):
        remaining = deadline - now_monotonic()
        if remaining <= 0:
            raise TimeoutError("Artist relation lookup exceeded its deadline.")
        request = Request(url, headers={
            "User-Agent": "hyphy-curator/0.1 (https://github.com/robertschultz/hyphy-curator)",
            "Accept": "application/json",
        })
        with opener(request, timeout=remaining) as response:
            data = response.read(MAX_RESPONSE_BYTES + 1)
        if now_monotonic() >= deadline:
            raise TimeoutError("Artist relation lookup exceeded its deadline.")
        if len(data) > MAX_RESPONSE_BYTES:
            raise ValueError("Artist relation response exceeded one megabyte.")
        document = json.loads(data)
        if not isinstance(document, dict):
            raise ValueError("Artist relation response must be a JSON object.")
        return document

    identity = musicbrainz_artist_id or resolve_artist(artist, fetch, pacer=pacer)
    query = urlencode({
        "mode": "easy", "max_similar_artists": MAX_RELATIONS, "max_recordings_per_artist": 1,
        "pop_begin": 55, "pop_end": 100,
    })
    url = f"{LISTENBRAINZ}lb-radio/artist/{identity}?{query}"
    rows = fetch(url)
    related = []
    for group in rows.values():
        if not isinstance(group, list):
            continue
        for row in group:
            if not isinstance(row, dict):
                continue
            neighbor = row.get("similar_artist_mbid")
            if isinstance(neighbor, str) and MBID.fullmatch(neighbor):
                related.append((neighbor, row.get("similar_artist_name")))
    neighbors = _related_artists(related, artist, identity)
    return ArtistRadio(identity, artist, observed_at, url, (), neighbors, ())


@dataclass(frozen=True)
class ArtistRelationSnapshot:
    status: Literal["missing", "refreshing", "busy", "ready", "empty", "backoff"]
    radio: ArtistRadio | None = None
    retry_at: datetime | None = None
    error_type: str | None = None


def _related_artists(related, artist, artist_id):
    names, ids = {normalized(artist)}, {artist_id}
    neighbors = []
    for identity, name in related:
        if not isinstance(identity, str) or not identity.strip() or not isinstance(name, str):
            continue
        key = normalized(name)
        if not key or key in names or identity in ids:
            continue
        neighbors.append((identity, name))
        names.add(key)
        ids.add(identity)
        if len(neighbors) >= MAX_RELATIONS:
            break
    return tuple(neighbors)


def _relation_only(radio, artist, artist_id, completed_at, ttl):
    if (not isinstance(radio, ArtistRadio) or normalized(radio.artist) != normalized(artist)
            or not isinstance(radio.artist_id, str) or not radio.artist_id.strip()
            or (artist_id is not None and radio.artist_id != artist_id)
            or not isinstance(radio.source_url, str) or not radio.source_url.strip()
            or not isinstance(radio.observed_at, datetime) or radio.observed_at.utcoffset() is None
            or not timedelta(0) <= completed_at - radio.observed_at < ttl):
        raise ValueError("Artist relations need exact seed identity, fresh observations and source provenance.")

    neighbors = _related_artists(radio.related_artists, artist, radio.artist_id)
    return replace(radio, recordings=(), related_artists=neighbors, listen_counts=())


class ArtistRelationCache:
    """Keep per-consumer public relation context.

    Read with `get` on the planning path. Schedule `refresh` on a consumer-owned
    worker. The cache opens no connection unless that worker asks for a refresh.
    `artist_id` belongs to the configured lookup's source. With the public
    lookup, supply a MusicBrainz ID only if its binding to this artist was
    already verified. An over-capacity refresh returns `busy`, so the worker
    can retry later without waiting or starting another lookup.
    """

    def __init__(self, *, lookup: Callable[[str, str | None, datetime], ArtistRadio] = public_artist_radio,
                 clock=lambda: datetime.now(timezone.utc),
                 ttl=timedelta(hours=6), retry_delay=timedelta(minutes=1), capacity=64, max_in_flight=2):
        if type(capacity) is not int or capacity < 1 or not timedelta(0) < ttl <= timedelta(days=7):
            raise ValueError("Artist relation cache needs positive capacity and freshness of at most seven days.")
        if retry_delay <= timedelta(0):
            raise ValueError("Artist relation retry needs a positive interval.")
        if type(max_in_flight) is not int or max_in_flight < 1:
            raise ValueError("Artist relation refresh concurrency must be a positive integer.")
        self._lookup = lookup
        self._clock = clock
        self._ttl = ttl
        self._retry_delay = retry_delay
        self._capacity = capacity
        self._max_in_flight = max_in_flight
        self._entries = OrderedDict()
        self._pending = set()
        self._lock = Lock()

    @staticmethod
    def _key(artist, artist_id):
        name = normalized(artist) if isinstance(artist, str) and len(artist) <= 120 else ""
        if not name or (artist_id is not None and (
                not isinstance(artist_id, str) or not artist_id.strip() or len(artist_id) > 120)):
            raise ValueError("Supply a bounded artist name and, when available, its exact source ID.")
        return name, artist_id

    def _snapshot(self, key, now):
        entry = self._entries.get(key)
        if entry and now < entry[0]:
            self._entries.move_to_end(key)
            return entry[1]
        return ArtistRelationSnapshot("refreshing" if key in self._pending else "missing")

    def get(self, artist: str, *, artist_id: str | None = None) -> ArtistRelationSnapshot:
        key = self._key(artist, artist_id)
        with self._lock:
            return self._snapshot(key, self._clock())

    def refresh(self, artist: str, *, artist_id: str | None = None) -> ArtistRelationSnapshot:
        key = self._key(artist, artist_id)
        with self._lock:
            now = self._clock()
            snapshot = self._snapshot(key, now)
            if snapshot.status != "missing":
                return snapshot
            if len(self._pending) >= self._max_in_flight:
                return ArtistRelationSnapshot("busy")
            self._pending.add(key)

        try:
            try:
                radio = self._lookup(artist, artist_id, now)
                radio = _relation_only(radio, artist, artist_id, self._clock(), self._ttl)
                expires_at = radio.observed_at + self._ttl
                snapshot = ArtistRelationSnapshot("ready" if radio.related_artists else "empty", radio)
            except MusicBrainzDeferred as error:
                # Recheck local cache state periodically. The shared resolver
                # still honors the full provider delay before making a request.
                seconds = min(MAX_CACHE_RECHECK_SECONDS, error.retry_after_seconds)
                expires_at = self._clock() + timedelta(seconds=seconds)
                snapshot = ArtistRelationSnapshot("backoff", retry_at=expires_at, error_type=type(error).__name__)
            except (OSError, HTTPException, ValueError, TypeError, KeyError, AttributeError) as error:
                expires_at = self._clock() + self._retry_delay
                snapshot = ArtistRelationSnapshot("backoff", retry_at=expires_at, error_type=type(error).__name__)
            with self._lock:
                self._entries[key] = (expires_at, snapshot)
                self._entries.move_to_end(key)
                while len(self._entries) > self._capacity:
                    self._entries.popitem(last=False)
            return snapshot
        finally:
            with self._lock:
                self._pending.discard(key)
