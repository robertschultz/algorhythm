"""Pace public MusicBrainz name resolution without waiting on the caller."""

from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from threading import Lock
from time import monotonic
from urllib.error import HTTPError

from hyphy_curator._vendor.hyphy_providers.sources import get_json, resolve_artist as resolve_name


MIN_INTERVAL_SECONDS = 1
DEFAULT_BACKOFF_SECONDS = 60
BACKGROUND_IDLE_SECONDS = 3


class MusicBrainzDeferred(OSError):
    def __init__(self, retry_after_seconds, http_status=None):
        self.retry_after_seconds = retry_after_seconds
        self.http_status = http_status
        reason = f"MusicBrainz returned HTTP {http_status}." if http_status is not None else "MusicBrainz lookup is paced."
        super().__init__(f"{reason} Retry in {retry_after_seconds:g} seconds.")


def _retry_after(header, now):
    if not isinstance(header, str) or not header.strip():
        return DEFAULT_BACKOFF_SECONDS
    value = header.strip()
    if value.isascii() and value.isdecimal():
        seconds = float(value)
    else:
        try:
            target = parsedate_to_datetime(value)
            if target.tzinfo is None:
                target = target.replace(tzinfo=timezone.utc)
            seconds = (target - now).total_seconds()
        except (TypeError, ValueError, OverflowError):
            return DEFAULT_BACKOFF_SECONDS
    return max(MIN_INTERVAL_SECONDS, seconds)


class MusicBrainzPacer:
    """Allow one request at a time, followed by the response's cooldown."""

    def __init__(self, *, clock=monotonic, wall_clock=lambda: datetime.now(timezone.utc)):
        self._clock = clock
        self._wall_clock = wall_clock
        self._lock = Lock()
        self._active = False
        self._next = float('-inf')
        self._last_foreground = float('-inf')

    def fetch(self, operation, url, *, background=False):
        with self._lock:
            now = self._clock()
            if not background:
                self._last_foreground = now
            next_fetch = max(self._next, self._last_foreground + BACKGROUND_IDLE_SECONDS) if background else self._next
            remaining = next_fetch - now
            if self._active or remaining > 0:
                raise MusicBrainzDeferred(MIN_INTERVAL_SECONDS if self._active else remaining)
            self._active = True

        delay = MIN_INTERVAL_SECONDS
        try:
            return operation(url)
        except HTTPError as error:
            if error.code not in (429, 503):
                raise
            delay = _retry_after(error.headers.get('Retry-After') if error.headers else None, self._wall_clock())
            error.close()
            raise MusicBrainzDeferred(delay, error.code) from error
        finally:
            with self._lock:
                self._next = self._clock() + delay
                self._active = False


PROCESS_PACER = MusicBrainzPacer()


def resolve_artist(name, fetch=get_json, *, pacer=PROCESS_PACER):
    """Resolve a unique name using the application's shared MusicBrainz budget."""
    return resolve_name(name, lambda url: pacer.fetch(fetch, url))
