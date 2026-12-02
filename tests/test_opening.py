from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from hyphy_curator.catalog import CatalogSearchResult, Recording
from hyphy_curator.opening import (
    DatedRecording, HISTORICAL_CACHE_SECONDS, OpeningBrief, ReleaseEvidence, _HistoricalCatalog,
    _musicbrainz_query, _musicbrainz_recordings, opening_genre_matches, recommend_opening,
)


NOW = datetime(2026, 11, 30, tzinfo=timezone.utc)


def record(number, *, title=None, artists=("Fixture Artist",), genres=("Dance",), year=1995, **kwargs):
    return Recording(
        "fixture", str(number), title or f"Fixture {number}", artists,
        f"https://example.test/recording/{number}", genres=genres,
        released_on=date(year, 6, 1) if year else None, **kwargs,
    )


def dated(track):
    identifier = f"87654321-1234-1234-1234-{int(track.recording_id):012x}"
    reference = "musicbrainz", identifier
    source_url = f"https://musicbrainz.org/recording/{identifier}"
    fact = ReleaseEvidence(reference, track.released_on, source_url, "day", track.version)
    return DatedRecording(**{**vars(track), "source": reference[0], "recording_id": identifier,
                             "source_url": source_url}, release_evidence=fact)


class OpeningRecommendations(unittest.TestCase):
    def test_genre_check_accepts_native_family_labels_and_requires_evidence(self):
        self.assertTrue(opening_genre_matches(("Dance",), ("Dance / Pop",)))
        self.assertTrue(opening_genre_matches(("House",), ("Deep House",)))
        self.assertFalse(opening_genre_matches(("Deep House",), ("House",)))
        self.assertFalse(opening_genre_matches(("Dance",), ("Alternative Rock",)))
        self.assertFalse(opening_genre_matches(("Dance",), ()))
        self.assertTrue(opening_genre_matches((), ()))
        self.assertFalse(opening_genre_matches((" ",), (" ",)))

    def test_warm_era_opening_prefers_verified_genre_and_popularity_without_network(self):
        brief = OpeningBrief(genres=("Dance",), start_year=1990, end_year=1999)
        discover = Mock(side_effect=AssertionError("Warm recommendations should not use a provider"))
        popular = record(1, popularity_percentile=93, popularity_observed_at=NOW.isoformat())
        old_popularity = record(2, popularity_percentile=99,
                                popularity_observed_at=(NOW - timedelta(days=30)).isoformat())
        records = (
            record(3, year=2002), record(4, year=None), record(5, genres=("Rock",)),
            record(6, genres=("UK Garage",)), old_popularity, popular,
            record(7, duration_seconds=29), record(8, title="Compilation (Continuous Mix)"),
        )

        leads = recommend_opening(brief, evidence=map(dated, records), as_of=NOW, discover=discover)

        self.assertEqual([lead.reference for lead in leads],
                         [dated(row).ref for row in (popular, old_popularity, records[3])])
        self.assertIn("recent popularity evidence", leads[0].reasons)
        self.assertNotIn("recent popularity evidence", leads[1].reasons)
        self.assertTrue(all("verified recording first release matches requested years" in lead.reasons
                            for lead in leads))
        discover.assert_not_called()

    def test_historical_subgenre_prioritizes_corroboration_over_unrelated_tag_votes(self):
        brief = OpeningBrief(genres=("Tribal House",), start_year=1990, end_year=1999)
        weak = replace(dated(record(1, genres=("Tribal House", "Trance", "Chillout"))),
                       genre_tag_votes=203, recording_tag_votes=(("tribal house", 1), ("trance", 200)))
        corroborated = replace(dated(record(2, genres=("Tribal House", "House"), version="Club Mix")),
                               genre_tag_votes=2, recording_tag_votes=(("tribal house", 1), ("house", 1)))
        fits = replace(dated(record(3, genres=("Tribal House",))),
                       genre_tag_votes=2, recording_tag_votes=(("tribal house", 2),))
        unsupported = dated(record(4, genres=("House",)))
        leads = recommend_opening(brief, evidence=(weak, corroborated, fits, unsupported),
                                  discover=None, as_of=NOW)
        self.assertEqual([lead.reference for lead in leads], [corroborated.ref, fits.ref, weak.ref])

    def test_candidate_refill_filters_misattributed_artists_and_collapses_provider_duplicates(self):
        brief = OpeningBrief(artist="Fixture Artist", title="Wanted")
        initial = record(1, title="Wanted", version="Extended Mix", duration_seconds=330)
        duplicate = replace(initial, source="alternative", recording_id="999")
        wanted = record(2, title="Wanted", version="Radio Edit")
        discover = Mock(return_value=CatalogSearchResult((
            record(3, title="Wanted", artists=("Fixture Artist Tribute",)),
            record(4, title="Wanted Again"), duplicate, wanted,
        ), ()))

        leads = recommend_opening(brief, evidence=(initial,), as_of=NOW, discover=discover)

        self.assertEqual([lead.reference for lead in leads], [("fixture", "1"), ("fixture", "2")])
        self.assertEqual(leads[0].version, "Extended Mix")
        self.assertEqual(leads[0].artists, ("Fixture Artist",))
        discover.assert_called_once_with(brief, as_of=NOW)

    def test_unavailable_public_source_keeps_partial_cache_and_does_not_invent_a_lead(self):
        brief = OpeningBrief(genres=("Techno",))
        matching = record(1, genres=("Techno",))
        timeout = Mock(side_effect=TimeoutError)
        self.assertEqual(len(recommend_opening(brief, evidence=(matching,), discover=timeout, as_of=NOW)), 1)
        timeout.assert_called_once()
        self.assertEqual(recommend_opening(brief, evidence=(), discover=None, as_of=NOW), ())

    def test_eligibility_screens_warm_and_cold_rows_before_ranking(self):
        brief = OpeningBrief(genres=("Dance",), start_year=1990, end_year=1999)
        warm = tuple(map(dated, (record(1, title="Same Recording"), record(2), record(3))))
        cold = tuple(map(dated, (record(4), record(5, title="Same Recording"), record(6))))
        exhausted = {warm[0].ref, warm[1].ref, cold[0].ref}
        discover = Mock(return_value=CatalogSearchResult(cold, ()))

        leads = recommend_opening(brief, evidence=warm, discover=discover, as_of=NOW,
                                  eligible=lambda track: track.ref not in exhausted)

        self.assertEqual([lead.reference for lead in leads], [warm[2].ref, cold[1].ref, cold[2].ref])
        discover.assert_called_once_with(brief, as_of=NOW)

    def test_exact_opening_uses_second_catalog_when_musicbrainz_is_unavailable(self):
        from hyphy_curator.musicbrainz import MusicBrainzDeferred

        brief = OpeningBrief(artist="Fixture Artist", title="Wanted")
        requested = replace(record(1, title="Wanted", duration_seconds=198), source="itunes-store")
        different_title = replace(requested, title="Wanted Tribute")
        different_artist = replace(requested, artists=("Fixture Artist Tribute",))
        preview = replace(requested, duration_seconds=30)

        with patch("hyphy_curator.opening._musicbrainz_recordings",
                   side_effect=MusicBrainzDeferred(60, 503)), patch(
                "hyphy_curator.opening.ItunesSearch") as apple:
            apple.return_value.search_artist.return_value = (different_title, different_artist, preview, requested)
            lead, = recommend_opening(brief, as_of=NOW)
        self.assertEqual(lead.reference, requested.ref)
        self.assertEqual(lead.duration_seconds, 198)
        self.assertIsNone(lead.native_reference)
        apple.return_value.search_artist.assert_called_once_with("Fixture Artist", limit=30)

    def test_exact_opening_preserves_provider_outage_when_fallback_has_no_match(self):
        from hyphy_curator.musicbrainz import MusicBrainzDeferred

        brief = OpeningBrief(artist="Fixture Artist", title="Wanted")
        error = MusicBrainzDeferred(60, 503)
        with patch("hyphy_curator.opening._musicbrainz_recordings", side_effect=error), patch(
                "hyphy_curator.opening.ItunesSearch") as apple:
            apple.return_value.search_artist.return_value = (record(1, title="Another"),)
            with self.assertRaises(MusicBrainzDeferred) as raised:
                recommend_opening(brief, as_of=NOW)
        self.assertIs(raised.exception, error)

    def test_exact_opening_skips_fallback_for_verified_primary_and_historical_requests(self):
        from hyphy_curator.musicbrainz import MusicBrainzDeferred

        brief = OpeningBrief(artist="Fixture Artist", title="Wanted")
        primary = dated(record(1, title="Wanted"))
        with patch("hyphy_curator.opening._musicbrainz_recordings", return_value=(primary,)), patch(
                "hyphy_curator.opening.ItunesSearch") as apple:
            lead, = recommend_opening(brief, as_of=NOW)
            self.assertEqual(lead.reference, primary.ref)
            apple.assert_not_called()
        with patch("hyphy_curator.opening._discover_historical",
                   side_effect=MusicBrainzDeferred(60, 503)), patch("hyphy_curator.opening.ItunesSearch") as apple:
            with self.assertRaises(MusicBrainzDeferred):
                recommend_opening(replace(brief, start_year=1990, end_year=1999), as_of=NOW)
            apple.assert_not_called()

    def test_native_year_cannot_block_historical_discovery_or_supply_era_proof(self):
        brief = OpeningBrief(genres=("Dance",), start_year=1990, end_year=1999)
        mislabeled = record(1, title="Tropical Soundclash", artists=("DJ Gregory",), year=1998)
        later_original = dated(replace(mislabeled, released_on=date(2002, 5, 27)))
        other_native = (record(2), record(3))
        corroborated = dated(record(4, duration_seconds=306))
        discover = Mock(return_value=(later_original, corroborated))

        lead, = recommend_opening(brief, evidence=(mislabeled, *other_native), discover=discover, as_of=NOW)

        self.assertEqual(lead.reference, corroborated.ref)
        self.assertEqual(lead.release_evidence, corroborated.release_evidence)
        self.assertEqual(lead.duration_seconds, 306)
        discover.assert_called_once_with(brief, as_of=NOW)
        timeout = Mock(side_effect=TimeoutError)
        self.assertEqual(recommend_opening(brief, evidence=(mislabeled,), discover=timeout, as_of=NOW), ())

    def test_date_evidence_cannot_be_reused_for_another_edition(self):
        brief = OpeningBrief(start_year=1990, end_year=1999)
        original = dated(record(1, version="Original Mix"))
        switched_id = replace(original, recording_id="12345678-1234-1234-1234-123456abcdef")
        switched_edition = replace(original, version="2020 Remix")
        misleading_date = dated(record(2, version="2020 Remix", year=1997))

        leads = recommend_opening(brief, evidence=(switched_id, switched_edition, misleading_date, original),
                                  discover=None, as_of=NOW)

        self.assertEqual([lead.release_evidence for lead in leads], [original.release_evidence])

    def test_historical_cache_reuses_full_dated_page_for_the_same_era(self):
        now = 10.0
        brief = OpeningBrief(genres=("Dance",), start_year=1990, end_year=1999)
        page = tuple(dated(record(number)) for number in range(1, 9))
        provider = Mock(return_value=page)
        cache = _HistoricalCatalog(clock=lambda: now)

        def discover(direction, **_):
            return cache.search(direction, provider)

        initial = recommend_opening(brief, discover=discover, as_of=NOW)
        used = {lead.reference for lead in initial}
        next_leads = recommend_opening(brief, discover=discover, as_of=NOW, eligible=lambda track: track.ref not in used)

        self.assertEqual([lead.reference for lead in next_leads], [song.ref for song in page[3:6]])
        provider.assert_called_once_with(brief)
        now += HISTORICAL_CACHE_SECONDS
        cache.search(brief, provider)
        self.assertEqual(provider.call_count, 2)

    def test_rolling_historical_search_reads_the_next_page_after_exhausting_the_first(self):
        brief = OpeningBrief(genres=("Dance",), start_year=1990, end_year=1999)
        old = tuple(dated(record(number)) for number in range(1, 31))
        fresh = tuple(dated(record(number)) for number in range(31, 37))
        used = {song.ref for song in old}
        eligible = lambda song: song.ref not in used
        cache = _HistoricalCatalog()
        def recordings(_brief, *, offset=0, **_kwargs):
            return {0: old, 30: fresh}.get(offset, ())

        with (patch("hyphy_curator.opening._HISTORICAL_CATALOG", cache),
              patch("hyphy_curator.opening._musicbrainz_recordings", side_effect=recordings) as provider):
            self.assertEqual(recommend_opening(brief, as_of=NOW, eligible=eligible), ())
            leads = recommend_opening(brief, as_of=NOW, eligible=eligible, historical_pages=4)
            self.assertEqual(len(leads), 3)
            self.assertTrue({lead.reference for lead in leads} <= {song.ref for song in fresh})
            self.assertEqual(provider.call_count, 2)
            self.assertEqual(provider.call_args.kwargs, {"offset": 30})
            self.assertEqual(recommend_opening(brief, as_of=NOW, eligible=eligible, historical_pages=4), leads)
            self.assertEqual(provider.call_count, 2)

    def test_invalid_bounds(self):
        for years in ((True, None), (2000, 1999), (1890, 1900)):
            with self.subTest(years=years), self.assertRaises(ValueError):
                OpeningBrief(start_year=years[0], end_year=years[1])
        with self.assertRaises(ValueError):
            recommend_opening(OpeningBrief(), limit=4)

    def test_historical_batch_prefer_exact_native_fit_and_use_raw_year_only_as_a_hint(self):
        brief = OpeningBrief(genres=("Dance",), start_year=1990, end_year=1999)
        hint = replace(record(17, title="Available Recording", year=2026, duration_seconds=301,
                              version="Original Mix", bpm=124), source="beatport")
        wrong_year = replace(record(18, title="Mislabeled Recording", year=1998, duration_seconds=301),
                             source="apple-music")
        wrong_length = replace(record(19, title="Different edit", duration_seconds=180),
                               source="apple-music")
        corroborated = dated(record(30, title=hint.title, year=1993, duration_seconds=300, genres=()))
        newer = dated(record(31, title=wrong_year.title, year=2002, duration_seconds=301))
        alternate = dated(record(32, title=wrong_length.title, duration_seconds=300, genres=()))
        credible = dated(record(33, title="Public fallback", artists=("Second Artist",), duration_seconds=290))

        with patch("hyphy_curator.opening._HISTORICAL_CATALOG", _HistoricalCatalog()), patch(
                "hyphy_curator.opening._musicbrainz_recordings", return_value=(newer, alternate, credible, corroborated),
        ) as provider:
            leads = recommend_opening(brief, evidence=(hint, wrong_year, wrong_length), as_of=NOW)
            reused = recommend_opening(brief, evidence=(hint, wrong_year, wrong_length), as_of=NOW)

        self.assertEqual([lead.reference for lead in leads], [corroborated.ref, credible.ref])
        self.assertEqual(reused, leads)
        self.assertEqual(leads[0].native_reference, hint.ref)
        self.assertEqual(leads[0].release_evidence.first_released_on.year, 1993)
        self.assertIsNone(leads[1].native_reference)
        provider.assert_called_once_with(brief, hints=(
            (hint.title, hint.artists[0], 301_000), (wrong_year.title, wrong_year.artists[0], 301_000),
            (wrong_length.title, wrong_length.artists[0], 180_000),
        ))

    def test_historical_batch_does_not_bind_ambiguous_out_of_era_equivalents(self):
        brief = OpeningBrief(genres=("Dance",), start_year=1990, end_year=1999)
        hint = replace(record(17, title="Two Recordings", duration_seconds=301), source="beatport")
        older = dated(record(30, title=hint.title, year=1993, duration_seconds=300))
        newer = dated(record(31, title=hint.title, year=2002, duration_seconds=302))
        with patch("hyphy_curator.opening._HISTORICAL_CATALOG", _HistoricalCatalog()), patch(
                "hyphy_curator.opening._musicbrainz_recordings", return_value=(older, newer)):
            self.assertEqual(recommend_opening(brief, evidence=(hint,), as_of=NOW), ())

    def test_later_pages_cannot_readmit_an_edition_with_conflicting_release_evidence(self):
        brief = OpeningBrief(genres=("Dance",), start_year=1990, end_year=1999)
        hint = replace(record(17, title="Two Recordings", duration_seconds=301), source="beatport")
        older = dated(record(30, title=hint.title, year=1993, duration_seconds=300))
        newer = dated(record(31, title=hint.title, year=2002, duration_seconds=302))
        equivalent = dated(record(32, title=hint.title, year=1993, duration_seconds=301))
        independent = dated(record(33, title="Unrelated Edition", duration_seconds=301))
        def recordings(_brief, *, hints=(), offset=0):
            if hints:
                return older, newer
            return (older, equivalent, independent) if offset == 0 else ()

        with (patch("hyphy_curator.opening._HISTORICAL_CATALOG", _HistoricalCatalog()),
              patch("hyphy_curator.opening._musicbrainz_recordings", side_effect=recordings)):
            leads = recommend_opening(brief, evidence=(hint,), as_of=NOW, historical_pages=4)
        self.assertEqual([lead.reference for lead in leads], [independent.ref])

    def test_historical_broad_fallback_uses_mainstream_styles_and_rotates_artist_and_work(self):
        brief = OpeningBrief(start_year=1990, end_year=1999)
        originals = (
            dated(record(1, title="Different title", artists=("Artist One",))),
            dated(record(2, title="One More Song", artists=("Artist One",))),
            dated(record(3, title="Same work", artists=("Artist Two",))),
            dated(record(4, title="Same work", artists=("Artist Two",), version="Radio Edit")),
            dated(record(5, title="Third work", artists=("Artist Three",))),
            dated(record(6, title="Carols", artists=("Choir",), genres=("Christmas",))),
        )
        leads = recommend_opening(brief, evidence=originals, as_of=NOW, discover=None)

        self.assertEqual([lead.reference for lead in leads], [originals[i].ref for i in (0, 2, 4)])
        general = _musicbrainz_query(brief, ())
        self.assertIn('tag:"pop"', general)
        self.assertIn('tag:"hip hop"', general)
        self.assertIn("firstreleasedate:[1990-01-01 TO 1999-12-31]", general)
        batch = _musicbrainz_query(brief, (("Recorded tune", "Artist Name", 301_000),))
        self.assertIn('recording:"Recorded tune" AND artistname:"Artist Name" AND dur:[299000 TO 303000]', batch)
        house = _musicbrainz_query(OpeningBrief(genres=("House",), start_year=1980, end_year=1989), ())
        for tag in ("acid house", "chicago house", "garage house"):
            self.assertIn(f'tag:"{tag}"', house)

    def test_cold_era_queries_recording_tag_and_first_release_date(self):
        accepted = {
            "id": "87654321-1234-1234-1234-123456abcdef", "title": "Cold candidate",
            "artist-credit": [{"name": "DJ Example"}], "first-release-date": "1993-06-03",
            "tags": [{"name": "Eurodance"}], "length": 264_000,
        }
        fetch = Mock(return_value={"recordings": [
            dict(accepted, id="87654321-1234-1234-1234-123456abcdec", **{"artist-credit":None}),
            dict(accepted, id="87654321-1234-1234-1234-123456abcdaa",
                 title="A DJ mix cut", disambiguation='part of a "DJ Example" DJ-mix'),
            accepted,
            dict(accepted, id="87654321-1234-1234-1234-123456abcdee",
                 title="Wrong year", **{"first-release-date": "2010-06-03"}),
            dict(accepted, id="87654321-1234-1234-1234-123456abcded", title="Untagged", tags=[]),
            dict(accepted, id="87654321-1234-1234-1234-123456abcd01",
                 title="Year precision", **{"first-release-date": "1994"}),
            dict(accepted, id="87654321-1234-1234-1234-123456abcd02",
                 title="Month precision", **{"first-release-date": "1995-12"}),
            dict(accepted, id="87654321-1234-1234-1234-123456abcd03",
                 title="Invalid month", **{"first-release-date": "1996-13"}),
        ]})
        pacer = Mock()
        pacer.fetch.side_effect = lambda request, url, **_: request(url)
        brief = OpeningBrief(genres=("Dance",), start_year=1990, end_year=1999)

        source = lambda request, **_: _musicbrainz_recordings(request, fetch=fetch, pacer=pacer)
        leads = recommend_opening(brief, discover=source, as_of=NOW)
        lead = leads[0]

        target = urlsplit(fetch.call_args.args[0])
        self.assertEqual((target.hostname, target.path), ("musicbrainz.org", "/ws/2/recording"))
        fields = parse_qs(target.query)
        self.assertEqual(fields["limit"], ["30"])
        self.assertIn('tag:"eurodance"', fields["query"][0])
        self.assertIn("firstreleasedate:[1990-01-01 TO 1999-12-31]", fields["query"][0])
        self.assertEqual(lead.reference, ("musicbrainz", accepted["id"]))
        self.assertEqual([entry.released_on for entry in leads],
                         [date(1993, 6, 3), date(1994, 1, 1), date(1995, 12, 1)])
        self.assertEqual(lead.genres, ("Eurodance",))
        self.assertEqual([entry.release_evidence.precision for entry in leads], ["day", "year", "month"])
        self.assertEqual(lead.release_evidence.source_url, lead.source_url)
        self.assertEqual(lead.duration_seconds, 264)

    def test_cold_catalog_keeps_explicit_edition_metadata(self):
        record_id = "87654321-1234-1234-1234-123456abcdef"
        source = {
            "id": record_id, "title": "Some Recording (Original Mix)", "disambiguation": "original mix",
            "artist-credit": [{"name": "DJ Example"}], "first-release-date": "1993-06-03",
            "tags": [{"name": "Eurodance"}], "length": 264_000,
        }
        fetch = Mock(return_value={"recordings": [
            dict(source, id="87654321-1234-1234-1234-123456abcdee", disambiguation="2015 Remix"),
            source,
        ]})
        pacer = Mock()
        pacer.fetch.side_effect = lambda request, url, **_: request(url)
        brief = OpeningBrief(title="Some Recording (Original Mix)", start_year=1990, end_year=1999)

        lead, = recommend_opening(brief, discover=lambda request, **_: _musicbrainz_recordings(
            request, fetch=fetch, pacer=pacer), as_of=NOW)

        self.assertEqual((lead.title, lead.version), ("Some Recording", "Original Mix"))
        self.assertEqual(lead.release_evidence.edition, "Original Mix")
        self.assertEqual(lead.release_evidence.recording_reference, ("musicbrainz", record_id))

    def test_cold_artist_query_preserves_quotes_inside_the_catalog_field(self):
        fetch = Mock(return_value={"recordings": []})
        pacer = Mock()
        pacer.fetch.side_effect = lambda request, url, **_: request(url)
        brief = OpeningBrief(artist='DJ "Example"', title="Cold candidate")

        self.assertEqual(_musicbrainz_recordings(brief, fetch=fetch, pacer=pacer), ())
        query = parse_qs(urlsplit(fetch.call_args.args[0]).query)["query"][0]
        self.assertEqual(query, 'recording:"Cold candidate" AND artistname:"DJ \\"Example\\""')


if __name__ == "__main__":
    unittest.main()
