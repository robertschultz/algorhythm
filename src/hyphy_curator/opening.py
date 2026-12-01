"""Recommend concrete recordings for a DJ opener from bounded catalog evidence."""

from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from itertools import islice
import json
from math import isfinite
import re
from threading import Lock
from time import monotonic
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from hyphy_curator.catalog import CatalogSearchResult, Recording, normalized
from hyphy_curator.curation import GENRE_FAMILIES, genre_label, mixed_cut, valid_bpm
from hyphy_curator.musicbrainz import PROCESS_PACER
from hyphy_curator.sources import AppleMostPlayed, ItunesSearch, ListenBrainzGenres


MAX_LEADS = 3
MAX_CATALOG_RESULTS = 30
MAX_EVIDENCE = 128
MIN_TRACK_SECONDS = 45
MAX_TRACK_SECONDS = 20 * 60
CATALOG_TIMEOUT_SECONDS = 2.5
HISTORICAL_CACHE_SIZE = 24
HISTORICAL_CACHE_SECONDS = 6 * 60 * 60
MUSICBRAINZ_RECORDINGS = "https://musicbrainz.org/ws/2/recording"
MBID = re.compile(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}")
EDITION_MARKER = re.compile(r"\b(?:mix|remix|edit|version|dub|remaster(?:ed)?|rework|live)\b", re.I)
EDITION_SUFFIX = re.compile(r"^(?P<title>.+?)\s+(?:\((?P<paren>[^)]+)\)|\[(?P<bracket>[^\]]+)\])$")
EDITION_YEAR = re.compile(r"(?<![0-9])(?:19|20)[0-9]{2}(?![0-9])")
DANCE_STYLES = (
    "dance", "dance pop", "eurodance", "indie dance", "house", "deep house",
    "tech house", "progressive house", "techno", "trance", "breakbeat", "garage", "uk garage",
)


@dataclass(frozen=True)
class OpeningBrief:
    artist: str | None = None
    title: str | None = None
    genres: tuple[str, ...] = ()
    start_year: int | None = None
    end_year: int | None = None

    def __post_init__(self):
        for field in ("artist", "title"):
            value = getattr(self, field)
            if value is not None:
                if not _valid_label(value, 120):
                    raise ValueError("An opening artist or title needs a bounded catalog name.")
                object.__setattr__(self, field, value.strip())
        if (not isinstance(self.genres, tuple) or len(self.genres) > 4
                or any(not _valid_label(genre, 60) for genre in self.genres)):
            raise ValueError("Supply up to four bounded genre names.")
        object.__setattr__(self, "genres", tuple(dict.fromkeys(genre_label(genre) for genre in self.genres)))
        for year in (self.start_year, self.end_year):
            if year is not None and (type(year) is not int or not 1900 <= year <= 2100):
                raise ValueError("Opening years must be between 1900 and 2100.")
        if self.start_year is not None and self.end_year is not None and self.start_year > self.end_year:
            raise ValueError("Opening years must be in chronological order.")


@dataclass(frozen=True)
class ReleaseEvidence:
    """The first release of the identified catalog recording."""

    recording_reference: tuple[str, str]
    first_released_on: date
    source_url: str
    precision: str
    edition: str | None = None


@dataclass(frozen=True)
class DatedRecording(Recording):
    release_evidence: ReleaseEvidence | None = None


@dataclass(frozen=True)
class OpeningLead:
    title: str
    artists: tuple[str, ...]
    version: str | None
    reference: tuple[str, str]
    genres: tuple[str, ...]
    released_on: date | None
    source_url: str
    reasons: tuple[str, ...]
    duration_seconds: float | None = None
    release_evidence: ReleaseEvidence | None = None


def _valid_label(value, maximum):
    return (isinstance(value, str) and 0 < len(value.strip()) <= maximum
            and all(character.isprintable() for character in value)
            and ";" not in value and bool(normalized(value)))


def _genre_options(genres):
    options = []
    for genre in genres:
        options.append(genre)
        options.extend(DANCE_STYLES if genre == "dance" else GENRE_FAMILIES.get(genre, ()))
    return tuple(dict.fromkeys(options))


def opening_genre_matches(genres: tuple[str, ...], candidate_genres: tuple[str, ...]) -> bool:
    """Compare requested styles to the supplied recording's own genre labels."""
    if not genres:
        return True
    normalized_genres = tuple(genre_label(value) for value in genres if isinstance(value, str))
    options = set(_genre_options(normalized_genres)) - {""}
    return any(isinstance(value, str) and genre_label(value) in options for value in candidate_genres)


def _bounded_json(url):
    request = Request(url, headers={
        "Accept": "application/json",
        "User-Agent": "hyphy-curator/0.1 (https://github.com/robertschultz/hyphy-curator)",
    })
    with urlopen(request, timeout=CATALOG_TIMEOUT_SECONDS) as response:
        raw = response.read(1_000_001)
    if len(raw) > 1_000_000:
        raise ValueError("Opening catalog response exceeded one megabyte.")
    return json.loads(raw)


def _quoted(value):
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _musicbrainz_recordings(brief, *, fetch=_bounded_json, pacer=PROCESS_PACER):
    # The index queries the earliest release of the recording. A different
    # edition is still subject to independent verification by the player.
    parts = []
    if brief.title:
        parts.append("recording:" + _quoted(brief.title))
    if brief.artist:
        parts.append("artistname:" + _quoted(brief.artist))
    if brief.genres:
        parts.append("(" + " OR ".join("tag:" + _quoted(genre) for genre in _genre_options(brief.genres)) + ")")
    if brief.start_year is not None or brief.end_year is not None:
        first = f"{brief.start_year}-01-01" if brief.start_year is not None else "*"
        last = f"{brief.end_year}-12-31" if brief.end_year is not None else "*"
        parts.append(f"firstreleasedate:[{first} TO {last}]")
    url = MUSICBRAINZ_RECORDINGS + "?" + urlencode({
        "query": " AND ".join(parts), "fmt": "json", "limit": MAX_CATALOG_RESULTS,
    })
    document = pacer.fetch(fetch, url)
    rows = document.get("recordings") if isinstance(document, dict) else None
    if not isinstance(rows, list):
        return ()
    records = []
    for row in rows[:MAX_CATALOG_RESULTS]:
        if not isinstance(row, dict) or not MBID.fullmatch(str(row.get("id", ""))) or row.get("video") is True:
            continue
        title = row.get("title")
        artists = _names(row.get("artist-credit"), 120)
        if not _valid_label(title, 180) or not artists:
            continue
        title, edition = _edition(title, row.get("disambiguation"))
        if title is None:
            continue
        tags = _names(row.get("tags"), 60)
        raw_date = row.get("first-release-date")
        release = _release_date_lower_bound(raw_date)
        duration = row.get("length")
        identifier = row["id"]
        link = "https://musicbrainz.org/recording/" + identifier
        date_evidence = None
        if release is not None:
            precision = ("year", "month", "day")[raw_date.count("-")]
            date_evidence = ReleaseEvidence(("musicbrainz", identifier), release, link, precision, edition)
        records.append(DatedRecording(
            "musicbrainz", identifier, title, artists, link, tags, version=edition,
            released_on=release, duration_seconds=duration / 1000 if type(duration) is int else None,
            genre_evidence="musicbrainz:recording-tag" if tags else None, release_evidence=date_evidence,
        ))
    return tuple(records)


def _release_date_lower_bound(value):
    """Use partial MusicBrainz dates for year evidence without assuming date precision."""
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}(?:-[0-9]{2}){0,2}", value):
        return None
    parts = [int(part) for part in value.split("-")]
    parts.extend([1] * (3 - len(parts)))
    try:
        return date(*parts)
    except ValueError:
        return None


def _names(rows, maximum):
    if not isinstance(rows, list):
        return ()
    return tuple(row["name"] for row in rows
                 if isinstance(row, dict) and _valid_label(row.get("name"), maximum))


def _edition(title, annotation):
    labeled = EDITION_SUFFIX.fullmatch(title)
    suffix = (labeled["paren"] or labeled["bracket"]).strip() if labeled else None
    title_edition = suffix if _valid_label(suffix, 120) and EDITION_MARKER.search(suffix) else None
    annotated_edition = annotation.strip() if _valid_label(annotation, 120) and EDITION_MARKER.search(annotation) else None
    if title_edition and annotated_edition and normalized(title_edition) != normalized(annotated_edition):
        return None, None
    return (labeled["title"].strip() if title_edition else title), (title_edition or annotated_edition)


def _verified_release(track):
    fact = track.release_evidence if isinstance(track, DatedRecording) else None
    if not isinstance(fact, ReleaseEvidence) or fact.recording_reference != track.ref:
        return None
    source, identifier = fact.recording_reference
    if (source != "musicbrainz" or not isinstance(identifier, str) or not MBID.fullmatch(identifier)
            or fact.source_url != track.source_url
            or fact.source_url != "https://musicbrainz.org/recording/" + identifier
            or type(fact.first_released_on) is not date or fact.first_released_on != track.released_on
            or fact.precision not in ("year", "month", "day") or fact.edition != track.version):
        return None
    release = fact.first_released_on
    if (fact.precision == "year" and (release.month != 1 or release.day != 1)
            or fact.precision == "month" and release.day != 1):
        return None
    if fact.edition and any(int(year) > release.year for year in EDITION_YEAR.findall(fact.edition)):
        return None
    return fact


class _HistoricalCatalog:
    """Share a bounded dated page between opening and rolling lookups."""

    def __init__(self, *, clock=monotonic):
        self.clock = clock
        self.pages = OrderedDict()
        self.lock = Lock()

    def search(self, brief, lookup):
        with self.lock:
            existing = self.pages.get(brief)
            if existing and self.clock() - existing[0] < HISTORICAL_CACHE_SECONDS:
                self.pages.move_to_end(brief)
                return existing[1]
            self.pages.pop(brief, None)
        rows = tuple(row for row in islice(lookup(brief), MAX_CATALOG_RESULTS) if _verified_release(row))
        if rows:
            with self.lock:
                self.pages[brief] = self.clock(), rows
                self.pages.move_to_end(brief)
                if len(self.pages) > HISTORICAL_CACHE_SIZE:
                    self.pages.popitem(last=False)
        return rows


_HISTORICAL_CATALOG = _HistoricalCatalog()


def _discover(brief, *, as_of):
    if brief.start_year is not None or brief.end_year is not None:
        return _HISTORICAL_CATALOG.search(brief, _musicbrainz_recordings)
    if brief.title:
        return _musicbrainz_recordings(brief)
    if brief.artist:
        return ItunesSearch(fetch=_bounded_json).search_artist(brief.artist, limit=MAX_CATALOG_RESULTS)
    if brief.genres:
        return ListenBrainzGenres(fetch=_bounded_json).search_genre(
            brief.genres[0], limit=MAX_CATALOG_RESULTS, page=0,
        )
    return tuple(row.recording for row in AppleMostPlayed(fetch=_bounded_json).chart(as_of).entries)


def _fits(brief, track, as_of):
    if (not isinstance(track, Recording) or not _valid_label(track.title, 180) or not track.artists
            or len(track.artists) > 8 or any(not _valid_label(artist, 120) for artist in track.artists)
            or not all(isinstance(value, str) and value.strip() for value in track.ref)
            or (track.version is not None and not _valid_label(track.version, 120))
            or mixed_cut(track)):
        return False
    if track.duration_seconds is not None and (
            type(track.duration_seconds) not in (int, float) or not isfinite(track.duration_seconds)
            or not MIN_TRACK_SECONDS <= track.duration_seconds <= MAX_TRACK_SECONDS):
        return False
    if brief.title:
        title = normalized(brief.title)
        aliases = {normalized(track.title)}
        if track.version:
            aliases.add(normalized(f"{track.title} {track.version}"))
        if title not in aliases:
            return False
    if brief.artist and normalized(brief.artist) not in track.credits | {normalized(", ".join(track.artists))}:
        return False
    if not opening_genre_matches(brief.genres, track.genres):
        return False
    release = track.released_on
    if release is not None and (type(release) is not date or release > as_of.date()):
        return False
    if brief.start_year is not None or brief.end_year is not None:
        fact = _verified_release(track)
        if not fact:
            return False
        year = fact.first_released_on.year
        if ((brief.start_year is not None and year < brief.start_year)
                or (brief.end_year is not None and year > brief.end_year)):
            return False
    return True


def _popularity(track, as_of):
    value = track.popularity_percentile
    if type(value) not in (int, float) or not isfinite(value) or not 0 <= value <= 100:
        return -1.0
    try:
        observed = datetime.fromisoformat(track.popularity_observed_at)
        return value if timedelta(0) <= as_of - observed <= timedelta(days=7) else -1.0
    except (TypeError, ValueError):
        return -1.0


def _matching_evidence(brief, tracks, as_of, eligible):
    return tuple(track for track in tracks
                 if _fits(brief, track, as_of) and (eligible is None or eligible(track)))


def _shortlist(brief, tracks, as_of, limit):
    wanted = frozenset(brief.genres)
    ranked = []
    for position, track in enumerate(tracks):
        matching_genres = wanted.intersection(genre_label(value) for value in track.genres)
        popularity = _popularity(track, as_of)
        rank = (-bool(matching_genres), -popularity, track.duration_seconds is None,
                not valid_bpm(track.bpm), position)
        ranked.append((rank, track, popularity))
    choices = []
    seen = set()
    for _, track, popularity in sorted(ranked, key=lambda row: row[0]):
        identity = normalized(track.title), track.credits, normalized(track.version or "")
        if identity in seen:
            continue
        seen.add(identity)
        reasons = ["exact catalog recording"]
        if brief.artist:
            reasons.append("matches requested artist")
        if brief.genres:
            reasons.append("genre evidence matches request")
        if brief.start_year is not None or brief.end_year is not None:
            reasons.append("verified recording first release matches requested years")
        if popularity >= 0:
            reasons.append("recent popularity evidence")
        choices.append(OpeningLead(track.title, track.artists, track.version, track.ref,
                                   track.genres, track.released_on, track.source_url, tuple(reasons),
                                   track.duration_seconds, _verified_release(track)))
        if len(choices) == limit:
            break
    return tuple(choices)


def recommend_opening(brief, *, evidence=(), limit=MAX_LEADS, discover=_discover, as_of=None,
                      eligible: Callable[[Recording], bool] | None = None):
    """Return ranked alternatives for the first track, with playback unverified.

    A cached recording with first-release evidence can satisfy an era request.
    A cold lookup is bounded and transport-free. Eligibility screens matching rows
    from both sources before ranking and deduplication. An empty result means
    the available evidence could not support the supplied brief.
    """
    if not isinstance(brief, OpeningBrief) or type(limit) is not int or not 1 <= limit <= MAX_LEADS:
        raise ValueError("Supply an opening brief and a limit between one and three.")
    as_of = datetime.now(timezone.utc) if as_of is None else as_of
    if not isinstance(as_of, datetime) or as_of.utcoffset() is None:
        raise ValueError("Opening evidence needs an aware observation time.")
    cached = _matching_evidence(brief, islice(evidence, MAX_EVIDENCE), as_of, eligible)
    ranked = _shortlist(brief, cached, as_of, limit)
    if len(ranked) == limit or discover is None:
        return ranked
    try:
        discovered = discover(brief, as_of=as_of)
        if isinstance(discovered, CatalogSearchResult):
            discovered = discovered.recordings
        fresh = tuple(islice(discovered, MAX_CATALOG_RESULTS))
    except (OSError, KeyError, TypeError, ValueError):
        return ranked
    matches = _matching_evidence(brief, fresh, as_of, eligible)
    return _shortlist(brief, (*cached, *matches), as_of, limit)
