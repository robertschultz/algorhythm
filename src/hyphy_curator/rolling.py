"""Incremental queue curation with bounded, replaceable catalog searches."""

from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta

from hyphy_curator._vendor.hyphy_providers.catalog import ArtistRadio, CatalogSearchResult, CatalogSearchSource, Chart, Recording, normalized
from hyphy_curator.contributor_evidence import ContributorEvidence
from hyphy_curator.curation import RELEASE_TAG_FALLBACK, SetBrief, SetProposal, curate, genre_label, mixed_cut
from hyphy_curator.transition_evidence import PlaybackFeedback, StemFit, TransitionRef

GENRE_REFRESH_INTERVAL = timedelta(minutes=2)
CATALOG_RETRY_INTERVAL = timedelta(seconds=30)


@dataclass
class RollingCurator:
    brief: SetBrief
    radio: ArtistRadio
    search: CatalogSearchSource
    charts: tuple[Chart, ...] = ()
    catalog: dict[tuple[str, str], Recording] = field(default_factory=dict)
    searched_artists: set[str] = field(default_factory=set)
    stem_evidence: dict[TransitionRef, StemFit] = field(default_factory=dict)
    genre_pages: dict[str, int | None] = field(default_factory=dict)
    genre_refresh_after: dict[str, datetime] = field(default_factory=dict)
    lookup_retry_after: dict[str, datetime] = field(default_factory=dict)

    def top_up(self, as_of: datetime, *, prefix: SetProposal | None = None, started_tracks: int = 0,
               refill_when_queued: int = 2, target_queued: int = 6, search_budget: int = 3,
               prepared_openers: dict[tuple[str, str], int] | None = None,
               contributor_evidence: ContributorEvidence | None = None,
               playback_feedback: PlaybackFeedback | None = None):
        """Refill when the consumer's upcoming queue reaches its low watermark."""
        planned = len(prefix.selections) if prefix else 0
        if (type(started_tracks) is not int or not 0 <= started_tracks <= planned
                or type(refill_when_queued) is not int or type(target_queued) is not int
                or not 0 <= refill_when_queued < target_queued):
            raise ValueError("Supply a valid consumption count and queue watermarks.")
        upcoming = planned - started_tracks
        if prefix and (not prefix.unfilled_seconds or upcoming > refill_when_queued):
            return prefix, ()
        return self.refill(as_of, prefix=prefix, max_new_tracks=target_queued - upcoming,
                           search_budget=search_budget, prepared_openers=prepared_openers,
                           contributor_evidence=contributor_evidence,
                           playback_feedback=playback_feedback)

    def refill(self, as_of: datetime, *, prefix: SetProposal | None = None,
               max_new_tracks: int = 4, search_budget: int = 3, results_per_search: int = 20,
               prepared_openers: dict[tuple[str, str], int] | None = None,
               excluded_queries: frozenset[str] = frozenset(),
               contributor_evidence: ContributorEvidence | None = None,
               playback_feedback: PlaybackFeedback | None = None):
        """Fill new slots. The consumer supplies only the prefix it will preserve."""
        if not 0 <= search_budget <= 10 or not 1 <= results_per_search <= 30:
            raise ValueError("Catalog search needs a bounded budget and result size.")

        def plan():
            records = tuple(track for track in self.catalog.values()
                            if normalized(" ".join((*track.artists, track.title))) not in excluded_queries)
            return curate(self.brief, as_of=as_of, radio=self.radio, charts=self.charts,
                          candidates=records, prefix=prefix,
                          max_new_tracks=max_new_tracks, prepared_openers=prepared_openers,
                          stem_evidence=self.stem_evidence, contributor_evidence=contributor_evidence,
                          playback_feedback=playback_feedback)

        draft = plan()
        existing = len(prefix.selections) if prefix else 0
        def filled_with_supported_leads(proposal):
            suffix = proposal.selections[existing:]
            return ((proposal.unfilled_seconds == 0 or len(suffix) >= max_new_tracks)
                    and all(RELEASE_TAG_FALLBACK not in row.reasons for row in suffix))

        if filled_with_supported_leads(draft):
            return draft, ()

        history = prefix.selections if prefix else ()
        exposure = Counter(name for row in history for name in row.recording.credits)
        connected_names = {}
        for row in reversed(history):
            for name in row.recording.artists:
                connected_names.setdefault(normalized(name), name)
        radio_is_fresh = timedelta(0) <= as_of - self.radio.observed_at <= timedelta(days=7)
        if radio_is_fresh:
            for _, name in self.radio.related_artists:
                connected_names.setdefault(normalized(name), name)
        seed_key = normalized(self.brief.artist)
        connected_names.setdefault(seed_key, self.brief.artist)
        collaborations = {}
        set_genres = {genre_label(name) for name in draft.direction.genres}
        if history and set_genres and search_budget:
            anchors = set(connected_names)
            recordings = dict(self.catalog)
            if radio_is_fresh:
                recordings.update((track.ref, track) for track in self.radio.recordings)
            for track in recordings.values():
                shared = anchors & track.credits
                if (not shared or not track.credits - anchors or mixed_cut(track)
                        or (track.released_on and track.released_on > as_of.date())
                        or not set_genres.intersection(genre_label(name) for name in track.genres)):
                    continue
                anchor = min(shared, key=lambda name: (-exposure[name], name))
                for name in track.artists:
                    key = normalized(name)
                    if key and key not in anchors:
                        connected_names.setdefault(key, name)
                        collaborations.setdefault(key, {
                            "co_credit": connected_names[anchor],
                            "source": track.source,
                            "recording_id": track.recording_id,
                        })
        needles = sorted(connected_names, key=lambda name: (
            f"artist:{name}" in self.lookup_retry_after,
            bool(history) if name == seed_key else not bool(history),
            name in collaborations,
            exposure[name],
        ))
        attempts = []
        genre_search = getattr(self.search, "search_genre", None)
        genre_refresh = getattr(self.search, "refresh_genre", None)
        if not getattr(self.search, "supports_genre_refresh", True):
            genre_refresh = None
        genres = [
            genre for genre in draft.direction.genres
            if as_of >= self.lookup_retry_after.get(f"genre:{genre}", as_of)
            and (self.genre_pages.get(genre, 0) is not None
                 or (genre_refresh and as_of >= self.genre_refresh_after.get(genre, as_of)))
        ] if genre_search else []
        artist_budget = search_budget - bool(genres and search_budget > 1 and history)

        def retrieve(query, operation, term, **kwargs):
            try:
                found = operation(term, limit=results_per_search, **kwargs)
            except (OSError, ValueError, KeyError) as exc:
                attempts.append({**query, "status":"provider-error", "error":type(exc).__name__})
                return None
            evidence = {}
            if isinstance(found, CatalogSearchResult):
                evidence = {"providers":[asdict(row) for row in found.receipts]}
                if all(row.status != "searched" for row in found.receipts):
                    status = "unsupported" if all(row.status == "unsupported" for row in found.receipts) else "provider-error"
                    attempts.append({**query, "status":status, **evidence})
                    return () if status == "unsupported" else None
                incomplete = any(row.status == "unavailable" for row in found.receipts)
                found = found.recordings
                if not found and incomplete and "genre" in query:
                    attempts.append({**query, "status":"provider-error", **evidence})
                    return None
            for track in found:
                self.catalog.setdefault(track.ref, track)
            attempts.append({**query, "status":"searched", "candidates":len(found), **evidence})
            return found

        for key in needles:
            if len(attempts) >= artist_budget:
                break
            retry_key = f"artist:{key}"
            if not key or key in self.searched_artists or as_of < self.lookup_retry_after.get(retry_key, as_of):
                continue
            artist = connected_names[key]
            query = {"artist": artist}
            if key in collaborations:
                query["relationship"] = collaborations[key]
            if retrieve(query, self.search.search_artist, artist) is None:
                self.lookup_retry_after[retry_key] = as_of + CATALOG_RETRY_INTERVAL
                continue
            self.lookup_retry_after.pop(retry_key, None)
            self.searched_artists.add(key)
            draft = plan()
            if filled_with_supported_leads(draft):
                return draft, tuple(attempts)

        for genre in sorted(genres, key=lambda name: (
            f"genre:{name}" in self.lookup_retry_after,
            self.genre_pages.get(name, 0) is None, self.genre_pages.get(name, 0) or 0,
        )):
            if len(attempts) >= search_budget:
                break
            page = self.genre_pages.get(genre, 0)
            if page is None:
                found = retrieve({"genre":genre,"page":0,"refresh":True}, genre_refresh, genre)
                if found is not None:
                    self.genre_refresh_after[genre] = as_of + GENRE_REFRESH_INTERVAL
                page = 0
            else:
                found = retrieve({"genre":genre,"page":page}, genre_search, genre, page=page)
            retry_key = f"genre:{genre}"
            if found is None:
                self.lookup_retry_after[retry_key] = as_of + CATALOG_RETRY_INTERVAL
                continue
            self.lookup_retry_after.pop(retry_key, None)
            self.genre_pages[genre] = page + 1 if found else None
            draft = plan()
            if filled_with_supported_leads(draft):
                break
        return draft, tuple(attempts)
