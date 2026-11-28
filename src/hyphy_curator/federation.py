"""Merge bounded catalog searches while retaining exact provider identities."""

from concurrent.futures import ThreadPoolExecutor
from itertools import zip_longest

from hyphy_curator.catalog import CatalogSearchReceipt, CatalogSearchResult


class FederatedCatalog:
    def __init__(self, providers):
        self.providers = tuple(providers.items())
        if not 1 <= len(self.providers) <= 4:
            raise ValueError("Choose between one and four catalog search providers.")

    def search_artist(self, artist, *, limit):
        return self._search("search_artist", artist, limit=limit)

    def search_genre(self, genre, *, limit, page):
        return self._search("search_genre", genre, limit=limit, page=page)

    @property
    def supports_genre_refresh(self):
        return any(callable(getattr(adapter, "refresh_genre", None)) for _, adapter in self.providers)

    def refresh_genre(self, genre, *, limit):
        return self._search("refresh_genre", genre, limit=limit)

    def checkpoint_state(self):
        snapshots = {}
        for name, adapter in self.providers:
            save = getattr(adapter, "checkpoint_state", None)
            if save:
                snapshots[name] = save()
        return snapshots

    def restore_checkpoint_state(self, snapshots):
        for name, adapter in self.providers:
            restore = getattr(adapter, "restore_checkpoint_state", None)
            if restore and name in snapshots:
                restore(snapshots[name])

    def _search(self, method, term, *, limit, **options):
        if type(limit) is not int or not 1 <= limit <= 30:
            raise ValueError("Choose a catalog result limit between 1 and 30.")

        def search(item):
            name, adapter = item
            operation = getattr(adapter, method, None)
            if operation is None:
                return (), CatalogSearchReceipt(name, "unsupported", 0)
            try:
                results = operation(term, limit=limit, **options)
            except (OSError, ValueError, KeyError):
                return (), CatalogSearchReceipt(name, "unavailable", 0)
            if isinstance(results, CatalogSearchResult):
                if all(receipt.status == "unavailable" for receipt in results.receipts):
                    return (), CatalogSearchReceipt(name, "unavailable", 0)
                results = results.recordings
            bounded = results[:limit]
            return bounded, CatalogSearchReceipt(name, "searched", len(bounded))

        with ThreadPoolExecutor(max_workers=len(self.providers)) as pool:
            results, receipts = zip(*pool.map(search, self.providers))
        merged = {}
        for group in zip_longest(*results):
            for track in group:
                if track is not None:
                    merged.setdefault(track.ref, track)
            if len(merged) >= limit:
                break
        return CatalogSearchResult(tuple(merged.values())[:limit], receipts)
