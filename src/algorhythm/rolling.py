"""Incremental queue curation with bounded, replaceable catalog searches."""

from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime

from algorhythm.catalog import ArtistRadio, CatalogSearchSource, Chart, Recording, normalized
from algorhythm.curation import SetBrief, SetProposal, curate
from algorhythm.transition_evidence import StemFit


@dataclass
class RollingCurator:
    brief: SetBrief
    radio: ArtistRadio
    search: CatalogSearchSource
    charts: tuple[Chart, ...] = ()
    catalog: dict[tuple[str, str], Recording] = field(default_factory=dict)
    searched_artists: set[str] = field(default_factory=set)
    stem_evidence: dict[tuple[tuple[str, str], tuple[str, str]], StemFit] = field(default_factory=dict)

    def top_up(self, as_of: datetime, *, prefix: SetProposal | None = None, started_tracks: int = 0,
               refill_when_queued: int = 2, target_queued: int = 6, search_budget: int = 3,
               prepared_openers: dict[tuple[str, str], int] | None = None):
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
                           search_budget=search_budget, prepared_openers=prepared_openers)

    def refill(self, as_of: datetime, *, prefix: SetProposal | None = None,
               max_new_tracks: int = 4, search_budget: int = 3, results_per_search: int = 20,
               prepared_openers: dict[tuple[str, str], int] | None = None,
               excluded_queries: frozenset[str] = frozenset()):
        if not 0 <= search_budget <= 10 or not 1 <= results_per_search <= 30:
            raise ValueError("Catalog search needs a bounded budget and result size.")

        def plan():
            records = tuple(track for track in self.catalog.values()
                            if normalized(" ".join((*track.artists, track.title))) not in excluded_queries)
            return curate(self.brief, as_of=as_of, radio=self.radio, charts=self.charts,
                          candidates=records, prefix=prefix,
                          max_new_tracks=max_new_tracks, prepared_openers=prepared_openers,
                          stem_evidence=self.stem_evidence)

        draft = plan()
        existing = len(prefix.selections) if prefix else 0
        if draft.unfilled_seconds == 0 or len(draft.selections) - existing == max_new_tracks:
            return draft, ()

        history = prefix.selections if prefix else ()
        exposure = Counter(name for row in history for name in row.recording.credits)
        connected_names = {}
        for row in reversed(history):
            for name in row.recording.artists:
                connected_names.setdefault(normalized(name), name)
        for _, name in self.radio.related_artists:
            connected_names.setdefault(normalized(name), name)
        seed_key = normalized(self.brief.artist)
        connected_names.setdefault(seed_key, self.brief.artist)
        needles = sorted(connected_names, key=lambda name: (
            bool(history) if name == seed_key else not bool(history),
            exposure[name],
        ))
        attempts = []
        for key in needles:
            if len(attempts) >= search_budget:
                break
            if not key or key in self.searched_artists:
                continue
            artist = connected_names[key]
            try:
                found = self.search.search_artist(artist, limit=results_per_search)
            except (OSError, ValueError, KeyError) as exc:
                attempts.append({"artist":artist, "status":"provider-error", "error":type(exc).__name__})
                continue
            self.searched_artists.add(key)
            for track in found:
                self.catalog.setdefault(track.ref, track)
            attempts.append({"artist":artist, "status":"searched", "candidates":len(found)})
            draft = plan()
            if draft.unfilled_seconds == 0 or len(draft.selections) - existing >= max_new_tracks:
                break
        return draft, tuple(attempts)
