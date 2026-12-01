from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
import unittest
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

from hyphy_curator.catalog import CatalogSearchResult, Recording
from hyphy_curator.opening import OpeningBrief, _musicbrainz_recordings, opening_genre_matches, recommend_opening


NOW = datetime(2026, 11, 30, tzinfo=timezone.utc)


def record(number, *, title=None, artists=("Fixture Artist",), genres=("Dance",), year=1995, **kwargs):
    return Recording(
        "fixture", str(number), title or f"Fixture {number}", artists,
        f"https://example.test/recording/{number}", genres=genres,
        released_on=date(year, 6, 1) if year else None, **kwargs,
    )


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

        leads = recommend_opening(brief, evidence=records, as_of=NOW, discover=discover)

        self.assertEqual([lead.reference for lead in leads], [("fixture", "1"), ("fixture", "2"), ("fixture", "6")])
        self.assertIn("recent popularity evidence", leads[0].reasons)
        self.assertNotIn("recent popularity evidence", leads[1].reasons)
        self.assertTrue(all("release year matches request" in lead.reasons for lead in leads))
        discover.assert_not_called()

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
        warm = (record(1, title="Same Recording"), record(2), record(3))
        cold = (record(4), record(5, title="Same Recording"), record(6))
        exhausted = {warm[0].ref, warm[1].ref, cold[0].ref}
        discover = Mock(return_value=CatalogSearchResult(cold, ()))

        leads = recommend_opening(brief, evidence=warm, discover=discover, as_of=NOW,
                                  eligible=lambda track: track.ref not in exhausted)

        self.assertEqual([lead.reference for lead in leads], [warm[2].ref, cold[1].ref, cold[2].ref])
        discover.assert_called_once_with(brief, as_of=NOW)

    def test_invalid_bounds(self):
        for years in ((True, None), (2000, 1999), (1890, 1900)):
            with self.subTest(years=years), self.assertRaises(ValueError):
                OpeningBrief(start_year=years[0], end_year=years[1])
        with self.assertRaises(ValueError):
            recommend_opening(OpeningBrief(), limit=4)

    def test_cold_era_queries_recording_tag_and_first_release_date(self):
        accepted = {
            "id": "87654321-1234-1234-1234-123456abcdef", "title": "Cold candidate",
            "artist-credit": [{"name": "DJ Example"}], "first-release-date": "1993-06-03",
            "tags": [{"name": "Eurodance"}], "length": 264_000,
        }
        fetch = Mock(return_value={"recordings": [
            dict(accepted, id="87654321-1234-1234-1234-123456abcdec", **{"artist-credit":None}),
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
        pacer.fetch.side_effect = lambda request, url: request(url)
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

    def test_cold_artist_query_preserves_quotes_inside_the_catalog_field(self):
        fetch = Mock(return_value={"recordings": []})
        pacer = Mock()
        pacer.fetch.side_effect = lambda request, url: request(url)
        brief = OpeningBrief(artist='DJ "Example"', title="Cold candidate")

        self.assertEqual(_musicbrainz_recordings(brief, fetch=fetch, pacer=pacer), ())
        query = parse_qs(urlsplit(fetch.call_args.args[0]).query)["query"][0]
        self.assertEqual(query, 'recording:"Cold candidate" AND artistname:"DJ \\"Example\\""')


if __name__ == "__main__":
    unittest.main()
