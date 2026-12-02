"""Recommend concrete recordings for a DJ opener from bounded catalog evidence."""

from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, replace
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
from hyphy_curator.musicbrainz import MusicBrainzDeferred, PROCESS_PACER
from hyphy_curator.opening_context import OpeningContexts, SeasonalContext, seasonal_tags
from hyphy_curator.sources import AppleMostPlayed, ItunesSearch, ListenBrainzGenres, credits


MAX_LEADS = 3
MAX_CATALOG_RESULTS = 30
MAX_HISTORICAL_PAGES = 4
MAX_EVIDENCE = 128
MAX_HISTORICAL_HINTS = 6
MAX_CONTEXT_RECORDINGS = 6
HISTORICAL_DURATION_TOLERANCE = 2.0
MIN_TRACK_SECONDS = 45
MAX_TRACK_SECONDS = 20 * 60
CATALOG_TIMEOUT_SECONDS = 2.5
OPENING_CONTEXT_WAIT_SECONDS = 4
HISTORICAL_CACHE_SIZE = 24
HISTORICAL_CACHE_SECONDS = 6 * 60 * 60
MUSICBRAINZ_RECORDINGS = "https://musicbrainz.org/ws/2/recording"
MBID = re.compile(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}")
EDITION_MARKER = re.compile(r"\b(?:mix|remix|edit|version|dub|remaster(?:ed)?|rework|live)\b", re.I)
EDITION_SUFFIX = re.compile(r"^(?P<title>.+?)\s+(?:\((?P<paren>[^)]+)\)|\[(?P<bracket>[^\]]+)\])$")
EDITION_YEAR = re.compile(r"(?<![0-9])(?:19|20)[0-9]{2}(?![0-9])")
HOUSE_TAGS = ("acid house", "chicago house", "garage house", "funky house", "vocal house", "tribal house")
HOUSE_GENRE_EVIDENCE = frozenset((*GENRE_FAMILIES["house"], "progressive house", *HOUSE_TAGS))
DANCE_STYLES = (
    "dance", "dance pop", "eurodance", "indie dance", "house", "deep house",
    "tech house", "progressive house", "techno", "trance", "breakbeat", "garage", "uk garage",
    *HOUSE_TAGS,
)
ERA_OPEN_STYLES = (
    "pop", "rock", "hip hop", "r and b", "rnb", "soul", "dance", "disco",
    "alternative rock", "indie rock",
)
ORIGINAL_EDITIONS = frozenset(("", "original", "original mix"))
NATIVE_PROVIDERS = frozenset(("beatport", "apple-music"))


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
    native_reference: tuple[str, str] | None = None
    genre_tag_votes: int = 0
    recording_tag_votes: tuple[tuple[str, int], ...] = ()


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
    native_reference: tuple[str, str] | None = None


def _valid_label(value, maximum):
    return (isinstance(value, str) and 0 < len(value.strip()) <= maximum
            and all(character.isprintable() for character in value)
            and ";" not in value and bool(normalized(value)))


def _genre_options(genres):
    options = []
    for genre in genres:
        options.append(genre)
        if genre == "dance":
            options.extend(DANCE_STYLES)
        else:
            options.extend(GENRE_FAMILIES.get(genre, ()))
            if genre == "house":
                options.extend(HOUSE_TAGS)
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


def _historical(brief):
    return brief.start_year is not None or brief.end_year is not None


def _musicbrainz_query(brief, hints):
    parts = []
    if brief.title:
        parts.append("recording:" + _quoted(brief.title))
    if brief.artist:
        parts.append("artistname:" + _quoted(brief.artist))
    styles = brief.genres
    if _historical(brief) and not (styles or brief.title or brief.artist):
        styles = ERA_OPEN_STYLES
    if styles:
        parts.append("(" + " OR ".join("tag:" + _quoted(genre) for genre in _genre_options(styles)) + ")")
    if _historical(brief):
        first = f"{brief.start_year}-01-01" if brief.start_year is not None else "*"
        last = f"{brief.end_year}-12-31" if brief.end_year is not None else "*"
        parts.append(f"firstreleasedate:[{first} TO {last}]")
    broad = " AND ".join(parts)
    if not hints:
        return broad
    # Exact name/credit hints look outside the date window to expose conflicting
    # recordings. Only verified matching editions inside the window rank.
    tolerance_ms = round(HISTORICAL_DURATION_TOLERANCE * 1000)
    exact = [
        f"(recording:{_quoted(title)} AND artistname:{_quoted(artist)} "
        f"AND dur:[{milliseconds - tolerance_ms} TO {milliseconds + tolerance_ms}])^4"
        for title, artist, milliseconds in hints
    ]
    return "((" + " OR ".join(exact) + ") OR (" + broad + "))"


def _musicbrainz_recordings(brief, *, hints=(), offset=0, fetch=_bounded_json, pacer=PROCESS_PACER):
    parameters = {
        "query": _musicbrainz_query(brief, hints), "fmt": "json", "limit": MAX_CATALOG_RESULTS,
    }
    if offset:
        parameters["offset"] = offset
    url = MUSICBRAINZ_RECORDINGS + "?" + urlencode(parameters)
    document = pacer.fetch(fetch, url, wait_for_background=OPENING_CONTEXT_WAIT_SECONDS)
    return _recording_rows(document.get("recordings") if isinstance(document, dict) else None)


def _recording_rows(rows):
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
        raw_tags = row.get("tags")
        tags = _names(raw_tags, 60)
        tag_votes = tuple((genre_label(tag["name"]), tag["count"])
                          for tag in (raw_tags if isinstance(raw_tags, list) else ())
                          if isinstance(tag, dict) and _valid_label(tag.get("name"), 60)
                          and type(tag.get("count")) is int and 0 < tag["count"] <= 100_000)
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
            genre_tag_votes=sum(count for _, count in tag_votes), recording_tag_votes=tag_votes,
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

    def search(self, brief, lookup, *, hints=(), offset=0):
        key = brief, hints, offset
        with self.lock:
            existing = self.pages.get(key)
            if existing and self.clock() - existing[0] < HISTORICAL_CACHE_SECONDS:
                self.pages.move_to_end(key)
                return existing[1]
            self.pages.pop(key, None)
        rows = tuple(row for row in islice(lookup(brief), MAX_CATALOG_RESULTS) if _verified_release(row))
        if rows:
            with self.lock:
                self.pages[key] = self.clock(), rows
                self.pages.move_to_end(key)
                if len(self.pages) > HISTORICAL_CACHE_SIZE:
                    self.pages.popitem(last=False)
        return rows


_HISTORICAL_CATALOG = _HistoricalCatalog()


def _native_reference(track):
    if (track.source in NATIVE_PROVIDERS and isinstance(track.recording_id, str)
            and re.fullmatch(r"[1-9][0-9]{0,17}", track.recording_id)):
        return track.ref
    return None


def _edition_key(edition):
    value = normalized(edition or "")
    return "" if value in ORIGINAL_EDITIONS else value


def _credits(track):
    return frozenset(normalized(name) for label in track.artists for name in credits(label))


def _recording_identity(track):
    title, parsed = _edition(track.title, track.version)
    if not title:
        return None
    edition = _edition_key(parsed or track.version)
    return normalized(f"{title} {edition}"), _credits(track)


def _duration_known(track):
    value = track.duration_seconds
    return type(value) in (int, float) and isfinite(value) and MIN_TRACK_SECONDS <= value <= MAX_TRACK_SECONDS


def _context_key(track):
    if not (_native_reference(track) and _duration_known(track)):
        return None
    identity = _recording_identity(track)
    if identity:
        return track.ref, identity, round(track.duration_seconds * 1000)


def _recording_work_links(recording, identifier, normalized_edition, milliseconds, tolerance):
    title, annotation = recording.get("title"), recording.get("disambiguation")
    length, relations = recording.get("length"), recording.get("relations")
    if (recording.get("id") != identifier or recording.get("video") is not False
            or not _valid_label(title, 180) or (annotation is not None and not isinstance(annotation, str))
            or type(length) is not int or abs(length - milliseconds) > tolerance
            or not isinstance(relations, list)):
        return None
    title, edition = _edition(title, annotation)
    if title is None or normalized(f"{title} {_edition_key(edition)}") != normalized_edition:
        return None
    links = set()
    for relation in relations:
        if not isinstance(relation, dict) or not isinstance(relation.get("type"), str):
            return None
        if relation["type"] != "performance":
            continue
        work = relation.get("work")
        if (relation.get("target-type") != "work" or not isinstance(work, dict)
                or not MBID.fullmatch(str(work.get("id", "")))):
            return None
        links.add(work["id"])
    return links


def _lookup_opening_context(track, get_json):
    title, _ = _edition(track.title, track.version)
    identity = _recording_identity(track)
    milliseconds = round(track.duration_seconds * 1000)
    tolerance = round(HISTORICAL_DURATION_TOLERANCE * 1000)
    artist = credits(track.artists[0])[0]
    query = (f"recording:{_quoted(title)} AND artistname:{_quoted(artist)} "
             f"AND dur:[{milliseconds - tolerance} TO {milliseconds + tolerance}]")
    document = get_json(MUSICBRAINZ_RECORDINGS + "?" + urlencode({
        "query": query, "limit": MAX_CATALOG_RESULTS, "fmt": "json",
    }))
    rows = document.get("recordings")
    count = document.get("count")
    if not isinstance(rows, list) or type(count) is not int or count != len(rows) or count > MAX_CATALOG_RESULTS:
        return None
    identifiers = tuple(dict.fromkeys(
        row.recording_id for row in _recording_rows(rows)
        if _recording_identity(row) == identity and _duration_known(row)
        and abs(round(row.duration_seconds * 1000) - milliseconds) <= tolerance
    ))
    if not 1 <= len(identifiers) <= MAX_CONTEXT_RECORDINGS:
        return None
    work_id, affirming = None, []
    for identifier in identifiers:
        recording = get_json(f"{MUSICBRAINZ_RECORDINGS}/{identifier}?inc=work-rels&fmt=json")
        links = _recording_work_links(recording, identifier, identity[0], milliseconds, tolerance)
        if links is None or len(links) > 1:
            return None
        if links:
            observed_work, = links
            if work_id is not None and observed_work != work_id:
                return None
            work_id = observed_work
            affirming.append(identifier)
    # A verified empty relation list can abstain. Ambiguous recordings still
    # need two affirmative links, and any conflicting link rules out evidence.
    if len(affirming) < min(2, len(identifiers)):
        return None
    source = f"https://musicbrainz.org/work/{work_id}"
    work = get_json(f"https://musicbrainz.org/ws/2/work/{work_id}?inc=tags&fmt=json")
    if work.get("id") != work_id:
        return None
    raw_tags = work.get("tags")
    if not isinstance(raw_tags, list):
        return None
    tags = seasonal_tags(tag["name"] for tag in raw_tags if isinstance(tag, dict)
                         and type(tag.get("count")) is int and tag["count"] > 0
                         and isinstance(tag.get("name"), str))
    return SeasonalContext(source, tuple(affirming), tags) if tags else None


_OPENING_CONTEXTS = OpeningContexts(_lookup_opening_context, _bounded_json)


def observe_opening_context(track: Recording) -> None:
    """Warm public work context for an exact recording without waiting or controlling playback."""
    if (not isinstance(track, Recording) or not _valid_label(track.title, 180) or not track.artists
            or any(not _valid_label(artist, 120) for artist in track.artists)
            or (track.version is not None and not _valid_label(track.version, 120))
            or not credits(track.artists[0]) or mixed_cut(track)):
        return
    key = _context_key(track)
    if key is not None:
        _OPENING_CONTEXTS.observe(key, track)


def _contextual_genre_brief(brief):
    return bool(brief.genres and not (brief.artist or brief.title or _historical(brief)
                                    or seasonal_tags(brief.genres)))


def _observe_opening_lead(brief, matches, ranked, discover):
    if discover is not _discover or not _contextual_genre_brief(brief):
        return
    by_ref = {track.ref: track for track in matches}
    for lead in ranked:
        track = by_ref.get(lead.reference)
        if track is not None:
            observe_opening_context(track)


def _native_hints(brief, evidence):
    selection = []
    seen = set()
    supported_sources = NATIVE_PROVIDERS | {"native-crate"}
    for track in evidence:
        if (not isinstance(track, Recording) or track.source not in supported_sources or not _duration_known(track)
                or mixed_cut(track) or not _valid_label(track.title, 120) or not track.artists
                or any(not _valid_label(name, 100) for name in track.artists)
                or (track.version is not None and not _valid_label(track.version, 120))
                or (brief.artist and normalized(brief.artist) not in _credits(track))
                or (brief.title and normalized(brief.title) not in (
                    normalized(track.title), normalized(f"{track.title} {track.version or ''}")))
                or not opening_genre_matches(brief.genres, track.genres)):
            continue
        value = _recording_identity(track)
        if value:
            selection.append((track, value))
    hints = []
    for track, value in sorted(selection, key=lambda row: _native_reference(row[0]) is None):
        if value in seen:
            continue
        seen.add(value)
        hints.append((track, value))
        if len(hints) >= MAX_HISTORICAL_HINTS:
            break
    return hints


def _date_in_brief(brief, year):
    return ((brief.start_year is None or year >= brief.start_year)
            and (brief.end_year is None or year <= brief.end_year))


def _discover_historical(brief, evidence, *, disputed=None):
    hints = _native_hints(brief, evidence)
    queries = tuple(dict.fromkeys(
        (_edition(track.title, track.version)[0], credits(track.artists[0])[0], round(track.duration_seconds * 1000))
        for track, _ in hints
    ))
    rows = _HISTORICAL_CATALOG.search(
        brief, lambda direction: _musicbrainz_recordings(direction, hints=queries), hints=queries,
    )
    identities = {}
    for row in rows:
        identities.setdefault(_recording_identity(row), []).append(row)
    ambiguous = set()
    for identity, editions in identities.items():
        outside = [row.duration_seconds for row in editions
                   if not _date_in_brief(brief, row.released_on.year) and _duration_known(row)]
        if disputed is not None and outside:
            disputed[identity] = outside
        for row in editions:
            if not (_date_in_brief(brief, row.released_on.year) and _duration_known(row)):
                continue
            if any(abs(row.duration_seconds - length) <= HISTORICAL_DURATION_TOLERANCE for length in outside):
                ambiguous.add(row.ref)
    bound = {}
    for track, identity in hints:
        matches = [row for row in identities.get(identity, ()) if _duration_known(row)
                   and abs(row.duration_seconds - track.duration_seconds) <= HISTORICAL_DURATION_TOLERANCE]
        if len(matches) != 1 or matches[0].ref in bound:
            continue
        row = matches[0]
        bound[row.ref] = replace(
            row, native_reference=_native_reference(track),
            genres=tuple(dict.fromkeys((*row.genres, *track.genres))),
            bpm=track.bpm, camelot=track.camelot,
            popularity_percentile=track.popularity_percentile,
            popularity_observed_at=track.popularity_observed_at,
        )
    return tuple(bound.get(row.ref, row) for row in rows if row.ref not in ambiguous)


def _without_disputed_editions(rows, disputed):
    for row in rows:
        lengths = disputed.get(_recording_identity(row), ())
        if not lengths or (_duration_known(row) and all(
                abs(row.duration_seconds - length) > HISTORICAL_DURATION_TOLERANCE for length in lengths)):
            yield row


def _apple_named_opening(brief, as_of):
    try:
        rows = ItunesSearch(fetch=_bounded_json).search_artist(brief.artist, limit=MAX_CATALOG_RESULTS)
    except (OSError, KeyError, TypeError, ValueError):
        return ()
    return _matching_evidence(brief, rows, as_of, None)


def _discover_named_opening(brief, as_of):
    try:
        rows = _musicbrainz_recordings(brief)
    except (OSError, KeyError, TypeError, ValueError):
        if brief.artist:
            fallback = _apple_named_opening(brief, as_of)
            if fallback:
                return fallback
        raise
    if brief.artist and not any(_fits(brief, row, as_of) for row in rows):
        return _apple_named_opening(brief, as_of)
    return rows


def _discover(brief, *, as_of):
    if _historical(brief):
        return _discover_historical(brief, ())
    if brief.title:
        return _discover_named_opening(brief, as_of)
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
    styles = brief.genres
    if _historical(brief) and not (styles or brief.artist or brief.title):
        styles = ERA_OPEN_STYLES
    if not opening_genre_matches(styles, track.genres):
        return False
    release = track.released_on
    if release is not None and (type(release) is not date or release > as_of.date()):
        return False
    if _historical(brief):
        fact = _verified_release(track)
        if not fact:
            return False
        if not _date_in_brief(brief, fact.first_released_on.year):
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


def _historical_variety(ranked):
    distinct, same_artist = [], []
    works, artists = set(), set()
    for row in ranked:
        track = row[1]
        names = _credits(track)
        work = normalized(track.title), names
        if work in works:
            continue
        works.add(work)
        if artists.intersection(names):
            same_artist.append(row)
        else:
            artists.update(names)
            distinct.append(row)
    return distinct + same_artist


def _shortlist(brief, tracks, as_of, limit):
    wanted = frozenset(brief.genres)
    acceptable = frozenset(_genre_options(brief.genres))
    house_companions = HOUSE_GENRE_EVIDENCE - wanted if HOUSE_GENRE_EVIDENCE & wanted else frozenset()
    contextual = _contextual_genre_brief(brief)
    ranked = []
    for position, track in enumerate(tracks):
        track_genres = {genre_label(value) for value in track.genres}
        matching_genres = wanted & track_genres
        popularity = _popularity(track, as_of)
        work = _OPENING_CONTEXTS.get(_context_key(track)) if contextual else None
        rank = (-bool(matching_genres), work is not None, -popularity, track.duration_seconds is None,
                not valid_bpm(track.bpm), position)
        if _historical(brief):
            # Unrelated tags must not make a weak genre match look popular.
            votes = getattr(track, "genre_tag_votes", 0) if not wanted else sum(
                count for tag, count in getattr(track, "recording_tag_votes", ())
                if tag in acceptable
            )
            rank = (
                getattr(track, "native_reference", None) is None,
                -bool(matching_genres),
                -bool(matching_genres and track_genres & house_companions),
                bool(_edition_key(track.version)),
                -popularity,
                -votes,
                *rank,
            )
        ranked.append((rank, track, popularity))
    ranked.sort(key=lambda row: row[0])
    if _historical(brief) and not (brief.artist or brief.title):
        ranked = _historical_variety(ranked)
    choices = []
    seen = set()
    for _, track, popularity in ranked:
        identity = normalized(track.title), track.credits, normalized(track.version or "")
        if identity in seen:
            continue
        seen.add(identity)
        reasons = ["exact catalog recording"]
        if brief.artist:
            reasons.append("matches requested artist")
        if brief.genres:
            reasons.append("genre evidence matches request")
        if _historical(brief):
            reasons.append("verified recording first release matches requested years")
        native_reference = getattr(track, "native_reference", None)
        if native_reference:
            reasons.append("matched exact native catalog edition and duration")
        if popularity >= 0:
            reasons.append("recent popularity evidence")
        choices.append(OpeningLead(track.title, track.artists, track.version, track.ref,
                                   track.genres, track.released_on, track.source_url, tuple(reasons),
                                   track.duration_seconds, _verified_release(track), native_reference))
        if len(choices) == limit:
            break
    return tuple(choices)


def recommend_opening(brief, *, evidence=(), limit=MAX_LEADS, discover=_discover, as_of=None, historical_pages=1,
                      eligible: Callable[[Recording], bool] | None = None):
    """Return ranked alternatives for the first track, with playback unverified.

    A cached recording with first-release evidence can satisfy an era request.
    A cold lookup is bounded and transport-free. Rolling callers can request
    additional historical pages when earlier recordings have been exhausted.
    Eligibility screens matching rows before ranking and deduplication.
    """
    if not isinstance(brief, OpeningBrief) or type(limit) is not int or not 1 <= limit <= MAX_LEADS:
        raise ValueError("Supply an opening brief and a limit between one and three.")
    if (type(historical_pages) is not int or not 1 <= historical_pages <= MAX_HISTORICAL_PAGES
            or historical_pages != 1 and not _historical(brief)):
        raise ValueError("Choose up to four pages for a historical request.")
    as_of = datetime.now(timezone.utc) if as_of is None else as_of
    if not isinstance(as_of, datetime) or as_of.utcoffset() is None:
        raise ValueError("Opening evidence needs an aware observation time.")
    observed = tuple(islice(evidence, MAX_EVIDENCE))
    cached = _matching_evidence(brief, observed, as_of, eligible)
    ranked = _shortlist(brief, cached, as_of, limit)
    if len(ranked) == limit or discover is None:
        _observe_opening_lead(brief, cached, ranked, discover)
        return ranked
    disputed = {}
    try:
        if discover is _discover and _historical(brief):
            discovered = _discover_historical(brief, observed, disputed=disputed)
        else:
            discovered = discover(brief, as_of=as_of)
        if isinstance(discovered, CatalogSearchResult):
            discovered = discovered.recordings
        cap = MAX_CATALOG_RESULTS * (historical_pages if discover is not _discover else 1)
        fresh = tuple(islice(discovered, cap))
    except MusicBrainzDeferred as error:
        if not ranked and (error.background_conflict or error.http_status):
            raise
        fresh = ()
    except (OSError, KeyError, TypeError, ValueError):
        fresh = ()
    matches = [*cached, *_matching_evidence(brief, fresh, as_of, eligible)]
    ranked = _shortlist(brief, matches, as_of, limit)
    if discover is _discover and len(ranked) < limit and historical_pages > 1:
        # Score provider-native bindings only on the original exact-hint
        # query. Other pages contribute public release evidence.
        first_offset = 0 if _native_hints(brief, observed) else MAX_CATALOG_RESULTS
        for page in range(historical_pages - 1):
            offset = first_offset + page * MAX_CATALOG_RESULTS
            try:
                rows = _HISTORICAL_CATALOG.search(
                    brief, lambda direction: _musicbrainz_recordings(direction, offset=offset), offset=offset,
                )
            except MusicBrainzDeferred as error:
                if not ranked and (error.background_conflict or error.http_status):
                    raise
                break
            except (OSError, KeyError, TypeError, ValueError):
                break
            public = _without_disputed_editions(rows, disputed)
            matches.extend(_matching_evidence(brief, public, as_of, eligible))
            ranked = _shortlist(brief, matches, as_of, limit)
            if len(ranked) == limit:
                break
    _observe_opening_lead(brief, matches, ranked, discover)
    return ranked
