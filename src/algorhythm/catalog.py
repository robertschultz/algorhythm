"""Catalog references, observations, and independent source contracts."""

from dataclasses import dataclass
from datetime import date, datetime
from typing import Protocol
import re
import unicodedata


def normalized(value: str) -> str:
    return " ".join(re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", value).casefold()))


@dataclass(frozen=True)
class Recording:
    source: str
    recording_id: str
    title: str
    artists: tuple[str, ...]
    source_url: str
    genres: tuple[str, ...] = ()
    bpm: float | None = None
    energy: float | None = None
    version: str | None = None
    released_on: date | None = None
    duration_seconds: float | None = None
    camelot: str | None = None
    genre_evidence: str | None = None
    popularity_percentile: float | None = None
    popularity_observed_at: str | None = None

    @property
    def ref(self) -> tuple[str, str]:
        return self.source, self.recording_id

    @property
    def credits(self) -> frozenset[str]:
        return frozenset(normalized(name) for name in self.artists)


def recording_from_json(row):
    return Recording(**{
        **row,
        "artists": tuple(row["artists"]),
        "genres": tuple(row.get("genres", ())),
        "released_on": date.fromisoformat(row["released_on"]) if row.get("released_on") else None,
    })


@dataclass(frozen=True)
class ChartEntry:
    rank: int
    recording: Recording


@dataclass(frozen=True)
class Chart:
    source: str
    name: str
    genre: str
    market: str
    observed_at: datetime
    source_url: str
    entries: tuple[ChartEntry, ...]
    published_at: datetime | None = None


@dataclass(frozen=True)
class ArtistRadio:
    artist_id: str
    artist: str
    observed_at: datetime
    source_url: str
    recordings: tuple[Recording, ...]
    related_artists: tuple[tuple[str, str], ...]
    listen_counts: tuple[tuple[str, int], ...] = ()


@dataclass(frozen=True)
class CatalogSearchReceipt:
    provider: str
    status: str
    candidates: int


@dataclass(frozen=True)
class CatalogSearchResult:
    recordings: tuple[Recording, ...]
    receipts: tuple[CatalogSearchReceipt, ...]


class ChartSource(Protocol):
    def chart(self, observed_at: datetime) -> Chart: ...


class ArtistDiscoverySource(Protocol):
    def radio(self, artist_id: str, artist: str, observed_at: datetime) -> ArtistRadio: ...


class CatalogSearchSource(Protocol):
    def search_artist(self, artist: str, *, limit: int) -> tuple[Recording, ...] | CatalogSearchResult: ...


class GenreSearchSource(Protocol):
    def search_genre(self, genre: str, *, limit: int, page: int) -> tuple[Recording, ...] | CatalogSearchResult: ...


class RefreshableGenreSource(GenreSearchSource, Protocol):
    def refresh_genre(self, genre: str, *, limit: int) -> tuple[Recording, ...] | CatalogSearchResult: ...
