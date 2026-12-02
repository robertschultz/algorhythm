"""Share one request budget for public MusicBrainz lookups."""

from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from threading import Condition
from time import monotonic
from urllib.error import HTTPError

from hyphy_curator._vendor.hyphy_providers.sources import get_json, resolve_artist as resolve_name


MIN_INTERVAL_SECONDS = 1
DEFAULT_BACKOFF_SECONDS = 60
BACKGROUND_IDLE_SECONDS = 3


class MusicBrainzDeferred(OSError):
    def __init__(self, retry_after_seconds, http_status=None, *, background_conflict=False):
        self.retry_after_seconds = retry_after_seconds
        self.http_status = http_status
        self.background_conflict = background_conflict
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
        self._gate = Condition()
        self._active = False
        self._background = False
        self._http_status = None
        self._next = float('-inf')
        self._last_foreground = float('-inf')
        self._foreground_waiters = 0

    def _claim(self, background, wait_for_background):
        deadline = self._clock() + wait_for_background
        pending = None
        with self._gate:
            while True:
                now = self._clock()
                if pending is not None and now >= deadline:
                    raise pending
                if not background:
                    self._last_foreground = now
                remaining = self._next - now
                if background:
                    remaining = max(remaining, self._last_foreground + BACKGROUND_IDLE_SECONDS - now)
                    if self._foreground_waiters:
                        remaining = max(remaining, MIN_INTERVAL_SECONDS)
                if not self._active and remaining <= 0:
                    self._active = True
                    self._background = background
                    self._http_status = None
                    return
                conflict = not background and self._background
                delay = MIN_INTERVAL_SECONDS if self._active else remaining
                pending = MusicBrainzDeferred(delay, self._http_status, background_conflict=conflict)
                budget = deadline - now
                if not conflict or self._http_status or budget <= 0 or (not self._active and delay >= budget):
                    raise pending
                self._foreground_waiters += 1
                try:
                    # Completion can shorten the active wait. The resulting provider cooldown still applies.
                    self._gate.wait(budget if self._active else delay)
                finally:
                    self._foreground_waiters -= 1

    def fetch(self, operation, url, *, background=False, wait_for_background=0):
        self._claim(background, wait_for_background)
        delay = MIN_INTERVAL_SECONDS
        status = None
        try:
            return operation(url)
        except HTTPError as error:
            if error.code not in (429, 503):
                raise
            status = error.code
            delay = _retry_after(error.headers.get('Retry-After') if error.headers else None, self._wall_clock())
            error.close()
            raise MusicBrainzDeferred(delay, status) from error
        finally:
            with self._gate:
                self._next = self._clock() + delay
                self._active = False
                self._http_status = status
                self._gate.notify_all()


PROCESS_PACER = MusicBrainzPacer()


def resolve_artist(name, fetch=get_json, *, pacer=PROCESS_PACER):
    """Resolve a unique name using the application's shared MusicBrainz budget."""
    return resolve_name(name, lambda url: pacer.fetch(fetch, url))
