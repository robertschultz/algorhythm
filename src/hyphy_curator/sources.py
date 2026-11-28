"""Public Apple chart and ListenBrainz artist-radio adapters."""

from dataclasses import asdict
from datetime import date, datetime, timezone
import json
from math import isfinite
import re
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from hyphy_curator.catalog import ArtistRadio, Chart, ChartEntry, Recording, normalized, recording_from_json
from hyphy_curator.federation import FederatedCatalog

ITUNES_DANCE = "https://itunes.apple.com/us/rss/topsongs/limit=50/genre=17/json"
ITUNES_CHRISTIAN = "https://itunes.apple.com/us/rss/topsongs/limit=50/genre=22/json"
APPLE_TOP = "https://rss.marketingtools.apple.com/api/v2/us/music/most-played/25/songs.json"
LISTENBRAINZ = "https://api.listenbrainz.org/1/"
MUSICBRAINZ_ARTISTS = "https://musicbrainz.org/ws/2/artist"
MBID = re.compile(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}")


def get_json(url):
    req = Request(url, headers={"User-Agent": "hyphy-curator/0.1 (https://github.com/robertschultz/hyphy-curator)",
                                "Accept": "application/json"})
    with urlopen(req, timeout=10) as response:
        data = response.read(1_000_001)
    if len(data) > 1_000_000:
        raise ValueError("Metadata response exceeded one megabyte.")
    return json.loads(data)


def credits(value):
    return tuple(name.strip() for name in re.split(r",|\s+(?:&|feat\.?|ft\.?)\s+", value, flags=re.I)
                 if name.strip())


def release_date(value):
    return date.fromisoformat(value[:10]) if value else None


def resolve_artist(name, fetch=get_json):
    escaped = name.replace("\\", "\\\\").replace('"', '\\"')
    url = MUSICBRAINZ_ARTISTS + "?" + urlencode({"query": f'artist:"{escaped}"', "fmt":"json", "limit":10})
    ids = {row.get("id") for row in fetch(url).get("artists", [])
           if normalized(row.get("name") or "") == normalized(name)}
    if len(ids) != 1 or not MBID.fullmatch(str(next(iter(ids)))):
        raise ValueError("Artist name is ambiguous or unknown. Supply an exact MusicBrainz artist ID.")
    return ids.pop()


class ItunesSearch:
    """Resolve fresh song metadata for exact artist credits in the US store."""

    def __init__(self, fetch=get_json):
        self.fetch = fetch

    def search_artist(self, artist, *, limit=20):
        if not isinstance(artist, str) or not normalized(artist) or len(artist) > 120 or not 1 <= limit <= 30:
            raise ValueError("Supply a bounded catalog artist search.")
        url = "https://itunes.apple.com/search?" + urlencode({
            "term": artist, "country": "US", "media": "music", "entity": "song", "limit": limit,
        })
        data = self.fetch(url)
        results = []
        wanted = normalized(artist)
        for row in data["results"][:limit]:
            if row.get("kind") != "song" or type(row.get("trackId")) is not int:
                continue
            names = credits(row.get("artistName", ""))
            if not any(normalized(name) == wanted for name in names):
                continue
            title, genre, source_url = row.get("trackName"), row.get("primaryGenreName"), row.get("trackViewUrl")
            if not title or not genre or not source_url:
                continue
            length = row.get("trackTimeMillis")
            results.append(Recording(
                "itunes-store", str(row["trackId"]), title, names, source_url, (genre,),
                released_on=release_date(row.get("releaseDate")),
                duration_seconds=length / 1000 if type(length) is int and length > 0 else None,
            ))
        return tuple(results)


class ItunesDance:
    source_url = ITUNES_DANCE
    name = "Top Dance Songs"
    genre = "dance"

    def __init__(self, fetch=get_json):
        self.fetch = fetch

    def chart(self, observed_at):
        feed = self.fetch(self.source_url)["feed"]
        entries = tuple(ChartEntry(rank, Recording(
            "itunes-store", row["id"]["attributes"]["im:id"], row["im:name"]["label"],
            credits(row["im:artist"]["label"]), row["id"]["label"], (self.genre,),
            released_on=release_date(row.get("im:releaseDate", {}).get("label")),
        )) for rank, row in enumerate(feed["entry"][:50], 1))
        published = datetime.fromisoformat(feed["updated"]["label"])
        return Chart("itunes-store", self.name, self.genre, "US", observed_at, self.source_url, entries, published)


class ItunesChristianGospel(ItunesDance):
    source_url = ITUNES_CHRISTIAN
    name = "Top Christian & Gospel Songs"
    genre = "christian and gospel"


class AppleMostPlayed:
    def __init__(self, fetch=get_json):
        self.fetch = fetch

    def chart(self, observed_at):
        feed = self.fetch(APPLE_TOP)["feed"]
        entries = tuple(ChartEntry(rank, Recording(
            "apple-music", row["id"], row["name"], credits(row["artistName"]), row["url"],
            tuple(item["name"] for item in row.get("genres", [])),
            released_on=release_date(row.get("releaseDate")),
        )) for rank, row in enumerate(feed["results"][:25], 1))
        published = datetime.fromisoformat(feed["updated"].replace("Z", "+00:00"))
        return Chart("apple-music", "Most Played Songs", "all", "US", observed_at, APPLE_TOP, entries, published)


class ListenBrainzRadio:
    def __init__(self, fetch=get_json):
        self.fetch = fetch

    def radio(self, artist_id, artist, observed_at, *, mode="easy", near_popularity=55):
        if not MBID.fullmatch(artist_id):
            raise ValueError("Supply a valid MusicBrainz artist ID.")
        url = LISTENBRAINZ + "lb-radio/artist/" + artist_id + "?" + urlencode({
            "mode": mode, "max_similar_artists": 16, "max_recordings_per_artist": 4,
            "pop_begin": near_popularity, "pop_end": 100,
        })
        result = self.fetch(url)
        edges = {}
        artists = {}
        counts = {}
        for group in result.values():
            if not isinstance(group, list):
                continue
            for row in group:
                track_id = row.get("recording_mbid", "")
                neighbor_id = row.get("similar_artist_mbid", "")
                name = row.get("similar_artist_name")
                if not MBID.fullmatch(track_id) or not MBID.fullmatch(neighbor_id):
                    continue
                edges.setdefault(track_id, neighbor_id)
                count = row.get("total_listen_count")
                if type(count) is int and count >= 0:
                    counts[track_id] = max(counts.get(track_id, 0), count)
                if neighbor_id != artist_id and name:
                    artists.setdefault(neighbor_id, name)
        ids = list(edges)[:64]
        metadata = self.fetch(LISTENBRAINZ + "metadata/recording/?" + urlencode({
            "recording_mbids": ",".join(ids), "inc": "artist release",
        })) if ids else {}
        recordings = []
        for track_id in ids:
            row = metadata.get(track_id) or {}
            title = (row.get("recording") or {}).get("name")
            name = (row.get("artist") or {}).get("name")
            if title and name:
                recordings.append(Recording(
                    "musicbrainz", track_id, title, credits(name),
                    "https://musicbrainz.org/recording/" + track_id,
                ))
        return ArtistRadio(artist_id, artist, observed_at, url, tuple(recordings), tuple(artists.items()),
                           tuple((track.recording_id, counts[track.recording_id])
                                 for track in recordings if track.recording_id in counts))


class ListenBrainzGenres:
    """Expose stable pages from one bounded, tagged recording snapshot per genre."""

    def __init__(self, fetch=get_json):
        self.fetch = fetch
        self.snapshots = {}

    def checkpoint_state(self):
        return {genre: [asdict(track) for track in tracks] for genre, tracks in self.snapshots.items()}

    def restore_checkpoint_state(self, snapshots):
        restored = {}
        for genre, rows in snapshots.items():
            if not genre or normalized(genre) != genre or len(genre) > 80 or len(rows) > 50:
                raise ValueError("Invalid saved ListenBrainz genre snapshot.")
            tracks = tuple(recording_from_json(row) for row in rows)
            if any(track.source != "musicbrainz" or not MBID.fullmatch(track.recording_id)
                   or track.genres != (genre,) for track in tracks):
                raise ValueError("Invalid recording in saved ListenBrainz genre snapshot.")
            restored[genre] = tracks
        self.snapshots = restored

    def search_genre(self, genre, *, limit, page):
        if type(page) is not int or page < 0 or type(limit) is not int or not 1 <= limit <= 30:
            raise ValueError("Supply valid genre pagination.")
        term = normalized(genre)
        if not term or len(term) > 80:
            raise ValueError("Supply a catalog genre.")
        if term not in self.snapshots:
            self.snapshots[term] = self.snapshot(term)
        start = page * limit
        return self.snapshots[term][start:start + limit]

    def refresh_genre(self, genre, *, limit):
        term = normalized(genre)
        if not term or len(term) > 80 or type(limit) is not int or not 1 <= limit <= 30:
            raise ValueError("Supply a valid catalog genre and result limit.")
        self.snapshots[term] = self.snapshot(term)
        return self.snapshots[term][:limit]

    def snapshot(self, genre):
        observed = datetime.now(timezone.utc).isoformat()
        url = LISTENBRAINZ + "lb-radio/tags?" + urlencode({
            "tag":genre, "pop_begin":35, "pop_end":100, "count":50,
        })
        suggestions = {}
        for row in self.fetch(url):
            track_id = row.get("recording_mbid")
            source, percentile = row.get("source"), row.get("percent")
            if (source in ("recording","release-group") and isinstance(track_id, str) and MBID.fullmatch(track_id)
                    and type(percentile) in (int, float) and isfinite(percentile) and 0 <= percentile <= 100):
                suggestions.setdefault(track_id, (source, percentile))
        ids = sorted(suggestions, key=lambda track_id:(-suggestions[track_id][1],track_id))[:50]
        metadata = self.fetch(LISTENBRAINZ + "metadata/recording/?" + urlencode({
            "recording_mbids":",".join(ids), "inc":"artist release",
        })) if ids else {}
        result = []
        for track_id in ids:
            record = metadata.get(track_id) or {}
            title = (record.get("recording") or {}).get("name")
            artist = (record.get("artist") or {}).get("name")
            if title and artist:
                source, percentile = suggestions[track_id]
                result.append(Recording("musicbrainz",track_id,title,credits(artist),
                    "https://musicbrainz.org/recording/" + track_id, (genre,),
                    genre_evidence=f"listenbrainz:{source}", popularity_percentile=percentile,
                    popularity_observed_at=observed))
        return tuple(result)


def public_catalog_search():
    return FederatedCatalog({"itunes-store":ItunesSearch(),"listenbrainz-tags":ListenBrainzGenres()})
