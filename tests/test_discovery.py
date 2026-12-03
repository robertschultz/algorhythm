from datetime import date, timedelta
from dataclasses import asdict, replace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from hyphy_curator.catalog import ArtistRadio, Chart, ChartEntry, Recording
from hyphy_curator.checkpoint import read_checkpoint, write_checkpoint
from hyphy_curator.curation import Selection, SetBrief, SetDirection, SetProposal, curate, harmonic_fit, infer_direction, song_key, tempo_fit
from hyphy_curator.federation import FederatedCatalog
from hyphy_curator.rolling import CATALOG_RETRY_INTERVAL, GENRE_REFRESH_INTERVAL, RollingCurator
from hyphy_curator.sources import ItunesDance, ItunesSearch, ListenBrainzGenres, resolve_artist
from hyphy_curator.transition_evidence import PlaybackFeedback, StemFit, read_stem_evidence

from catalog_fixtures import NOW, SEED_ID, song


class DiscoveryTests(unittest.TestCase):
    def test_refill_prefers_a_new_credit_over_an_artist_concentrated_earlier_in_the_set(self):
        genre, bpm = "disco", 125
        repeated = "Familiar Artist"
        played = tuple(song(f"played-{index}", repeated if index in (1, 3, 5, 7) else f"Artist {index}",
                            genre, bpm, camelot="4A") for index in range(14))
        popular = song("popular", repeated, genre, bpm, camelot="4A")
        fresh = song("fresh", "New Credit", genre, bpm)
        brief = SetBrief(played[0].artists[0], (len(played) + 1) * 150, 150, (genre,), bpm)
        radio = ArtistRadio(SEED_ID, brief.artist, NOW, "", (popular,), (("frequent", repeated),),
                            ((popular.recording_id, 10_000_000),))
        curator = RollingCurator(brief, radio, None, catalog={fresh.ref: fresh})
        prefix = SetProposal(brief, tuple(Selection(track, index * 150, 150, ()) for index, track in enumerate(played)),
                             150, SetDirection("requested", (genre,), bpm))

        recent_only = replace(prefix, selections=prefix.selections[-4:])
        recent_plan, _ = curator.refill(NOW, prefix=recent_only, max_new_tracks=1, search_budget=0)
        self.assertEqual(recent_plan.selections[-1].recording, popular)

        plan, attempts = curator.refill(NOW, prefix=prefix, max_new_tracks=1, search_budget=0)
        self.assertEqual(plan.selections[:-1], prefix.selections)
        self.assertEqual(plan.selections[-1].recording, fresh)
        self.assertEqual(attempts, ())

        curator.catalog.clear()
        fallback, attempts = curator.refill(NOW, prefix=prefix, max_new_tracks=1, search_budget=0)
        self.assertEqual(fallback.selections[-1].recording, popular)
        self.assertIn("artist is already prominent across this set", fallback.selections[-1].reasons)
        self.assertEqual(attempts, ())

    def test_sequence_lookahead_avoids_a_chart_lead_that_strands_the_set(self):
        opener = song("opener", "Seed")
        popular = Recording("fixture", "popular", "Popular collaboration",
                            ("North", "South"), "", ("house",), 124)
        north = song("north", "North")
        south = song("south", "South")
        radio = ArtistRadio(SEED_ID, "Seed", NOW, "", (opener,), ())
        brief = SetBrief("Seed", 450, 150, ("house",), 124)
        chart = Chart("fixture", "House chart", "house", "US", NOW, "",
                      (ChartEntry(1, popular),))
        prefix = curate(brief, as_of=NOW, radio=radio, max_new_tracks=1)

        for pool in ((north, south), (south, north)):
            kwargs = dict(as_of=NOW, radio=radio, candidates=pool, charts=(chart,), prefix=prefix)
            greedy = curate(brief, **kwargs, sequence_horizon=1)
            programmed = curate(brief, **kwargs)
            self.assertEqual(greedy.selections[-1].recording, popular)
            self.assertEqual(greedy.unfilled_seconds, 150)
            self.assertEqual(programmed.selections[:1], prefix.selections)
            self.assertEqual({row.recording for row in programmed.selections[1:]}, {north, south})
            self.assertEqual(programmed.unfilled_seconds, 0)
            top_up = curate(brief, **kwargs, max_new_tracks=1)
            self.assertIn(top_up.selections[-1].recording, (north, south))

    def test_sequence_lookahead_accounts_for_the_following_vocal_and_bass_overlap(self):
        opener = song("anchor", "Seed")
        chart_lead = song("chart", "Artist A")
        bridge = song("bridge", "Artist B")
        radio = ArtistRadio(SEED_ID, "Seed", NOW, "", (opener,), ())
        chart = Chart("fixture", "House chart", "house", "US", NOW, "", (ChartEntry(1, chart_lead),))
        brief = SetBrief("Seed", 450, 150, ("house",), 124)
        clear = StemFit("fixture", .1, .1, .05)
        clash = StemFit("fixture", .95, .9, .7)
        pairs = {(opener.ref, chart_lead.ref): clear, (opener.ref, bridge.ref): clear,
                 (chart_lead.ref, bridge.ref): clash, (bridge.ref, chart_lead.ref): clear}
        kwargs = dict(as_of=NOW, radio=radio, charts=(chart,), candidates=(bridge,), stem_evidence=pairs)

        greedy = curate(brief, **kwargs, sequence_horizon=1)
        programmed = curate(brief, **kwargs)
        self.assertEqual([row.recording for row in greedy.selections], [opener, chart_lead, bridge])
        self.assertEqual([row.recording for row in programmed.selections], [opener, bridge, chart_lead])
        self.assertLess(sum(row.stems.vocal_overlap for row in programmed.selections[1:]),
                        sum(row.stems.vocal_overlap for row in greedy.selections[1:]))

    def test_recording_tag_or_sourced_neighbor_precedes_release_only_popularity(self):
        for family, genre in (("Christian & Gospel", "Christian & Gospel"), ("house", "house")):
            with self.subTest(family=family):
                seed = song("opening", "Seed", genre)
                weak = song("weak", "Distant artist", genre, genre_evidence="listenbrainz:release-group",
                            popularity_percentile=99, popularity_observed_at=NOW.isoformat())
                tagged = song("recording", "Recording artist", genre, bpm=124,
                              genre_evidence="listenbrainz:recording")
                related = song("peer", "Adjacent artist", genre, bpm=124,
                               genre_evidence="listenbrainz:release-group")
                radio = ArtistRadio(SEED_ID,"Seed",NOW,"https://example.com/radio",(),
                                    (("peer-id","Adjacent artist"),))
                brief = SetBrief("Seed",300,150,(family,),124)
                for stronger, reason in ((tagged,"ListenBrainz recording genre matches brief"),
                                         (related,"related artist in the sourced radio snapshot")):
                    plan = curate(brief,as_of=NOW,radio=radio,candidates=(seed,weak,stronger))
                    self.assertEqual([row.recording.ref for row in plan.selections],[seed.ref,stronger.ref])
                    self.assertIn(reason,plan.selections[-1].reasons)
                    self.assertEqual(plan.selections[-1].recording.source_url,stronger.source_url)

    def test_release_tag_fallback_waits_for_budgeted_search_and_refills_without_search(self):
        seed = song("opening","Seed","gospel")
        weak = song("weak","Distant artist","gospel",genre_evidence="listenbrainz:release-group")
        second_weak = replace(weak, recording_id="weak2", title="Another",artists=("Unconnected",))
        matched = song("connected","Neighbor","gospel")
        radio = ArtistRadio(SEED_ID,"Seed",NOW,"https://example.com/graph",(),(("peer","Neighbor"),))
        brief = SetBrief("Seed",450,150,("gospel",))
        prefix = curate(brief,as_of=NOW,radio=radio,candidates=(seed,),max_new_tracks=1)

        class Catalog:
            def search_artist(self, artist, *, limit):
                self.calls.append(artist)
                return (matched,) if self.match else ()

        for match in (True,False):
            search = Catalog()
            search.calls,search.match = [],match
            runner = RollingCurator(brief,radio,search,catalog={weak.ref:weak,second_weak.ref:second_weak})
            plan,attempts = runner.refill(NOW,prefix=prefix,search_budget=1,max_new_tracks=1)
            self.assertEqual(search.calls,["Neighbor"])
            self.assertEqual(len(attempts),1)
            self.assertEqual(plan.selections[:1],prefix.selections)
            if match:
                self.assertEqual(plan.selections[1].recording,matched)
            else:
                self.assertIn(plan.selections[1].recording,(weak,second_weak))
                self.assertIn("genre supported only by a ListenBrainz release-group tag",plan.selections[1].reasons)
                later,attempts = runner.refill(NOW,prefix=plan,search_budget=0)
                self.assertEqual(later.selections[:2],plan.selections)
                self.assertEqual({row.recording for row in later.selections[1:]},{weak,second_weak})
                self.assertEqual((later.unfilled_seconds,attempts),(0,()))

    def test_sparse_house_release_tags_can_supply_two_hours(self):
        opening = song("opener","Seed")
        tracks = tuple(song(str(i),f"Artist {i}",genre_evidence="listenbrainz:release-group") for i in range(47))
        radio = ArtistRadio(SEED_ID,"Seed",NOW,"",(opening,),())
        brief = SetBrief("Seed",7200,150,("house",),124)
        plan = curate(brief,as_of=NOW,radio=radio,candidates=tracks)
        self.assertEqual(plan.selections[0].recording,opening)
        self.assertEqual(plan.unfilled_seconds,0)
        self.assertEqual({row.recording.ref for row in plan.selections[1:]},{t.ref for t in tracks})

    def test_release_tag_can_bridge_into_recording_with_a_rejected_reverse_edge(self):
        opening = song("opener","Seed")
        bridge = song("bridge","Bridge artist",genre_evidence="listenbrainz:release-group")
        strong = song("strong","Strong artist",genre_evidence="listenbrainz:recording")
        feedback = PlaybackFeedback(rejected_edges=frozenset({(strong.ref,bridge.ref)}))
        radio = ArtistRadio(SEED_ID,"Seed",NOW,"",(opening,),())
        plan = curate(SetBrief("Seed",450,150,("house",),124),as_of=NOW,radio=radio,
                      candidates=(strong,bridge),playback_feedback=feedback)
        self.assertEqual([row.recording for row in plan.selections],[opening,bridge,strong])
        self.assertEqual(plan.unfilled_seconds,0)

    def test_weak_cross_provider_bridge_survives_eight_stronger_dead_ends(self):
        opening = replace(song("opening","Seed"),source="beatport")
        bridge = replace(song("bridge","Bridge",genre_evidence="listenbrainz:release-group",
                              popularity_percentile=100,popularity_observed_at=NOW.isoformat()),source="apple")
        ends = tuple(song(f"end-{i}",f"Artist {i}",bpm=128,genre_evidence="listenbrainz:recording")
                     for i in range(8))
        blocked = frozenset((left.ref,right.ref) for left in ends for right in (*ends,bridge) if left!=right)
        for bpm in (128,124):
            options = tuple(replace(track,bpm=bpm) for track in ends)
            plan = curate(SetBrief("Seed",450,150,("house",),124),as_of=NOW,
                          radio=ArtistRadio(SEED_ID,"Seed",NOW,"",(opening,),()), candidates=(*options,bridge),
                          playback_feedback=PlaybackFeedback(rejected_edges=blocked))
            self.assertEqual(plan.unfilled_seconds,0)
            self.assertEqual([row.recording.ref for row in plan.selections[:2]],[opening.ref,bridge.ref])
            self.assertIn(plan.selections[-1].recording,options)

    def test_solo_credit_bridge_survives_eight_higher_ranked_collaborations(self):
        opening = song("opening", "Seed")
        collaborations = tuple(replace(song(f"collab-{i}", "North"), artists=("North", "South"))
                               for i in range(8))
        solos = tuple(song(f"solo-{i}", artist, bpm=126)
                      for i, artist in enumerate(("North", "South", "North", "South")))
        brief = SetBrief("Seed", 750, 150, ("house",), 124)
        radio = ArtistRadio(SEED_ID, "Seed", NOW, "", (opening, *collaborations), ())
        prefix = curate(brief, as_of=NOW, radio=radio, max_new_tracks=1)
        kwargs = dict(as_of=NOW, radio=radio, prefix=prefix, max_new_tracks=4)

        plan = curate(brief, candidates=solos, **kwargs)
        self.assertEqual(plan.selections[:1], prefix.selections)
        self.assertEqual(plan.unfilled_seconds, 0)
        self.assertEqual({row.recording for row in plan.selections[1:]}, set(solos))
        self.assertTrue(all(a.recording.credits.isdisjoint(b.recording.credits)
                            for a, b in zip(plan.selections, plan.selections[1:])))

        partial = curate(brief, **kwargs)
        self.assertIn(partial.selections[-1].recording, collaborations)
        self.assertEqual(partial.unfilled_seconds, 450)

        tail_brief = replace(brief, duration_seconds=300)
        tail_prefix = replace(prefix, brief=tail_brief, unfilled_seconds=150)
        completed = curate(tail_brief, as_of=NOW, radio=radio, candidates=solos, prefix=tail_prefix)
        self.assertIn(completed.selections[-1].recording, collaborations)
        self.assertEqual(completed.unfilled_seconds, 0)

    def test_clean_measured_stems_outweigh_release_tag_uncertainty(self):
        opening = song("opening","Seed")
        clean = song("clean","Artist B",genre_evidence="listenbrainz:release-group")
        clash = song("clash","Artist A",genre_evidence="listenbrainz:recording")
        stems = {(opening.ref,clash.ref):StemFit("fixture",1,1,1),
                 (opening.ref,clean.ref):StemFit("fixture",0,0,0)}
        for bpm in (124,None):
            plan = curate(SetBrief("Seed",300,150,("house",),124),as_of=NOW,
                          radio=ArtistRadio(SEED_ID,"Seed",NOW,"",(opening,),()),
                          candidates=(replace(clash,bpm=bpm),clean),stem_evidence=stems)
            self.assertEqual(plan.selections[-1].recording,clean)
            self.assertEqual(plan.selections[-1].stems.adjustment,-1.25)

    def test_release_group_recording_with_independent_genre_chart_remains_selectable(self):
        opening = song("opening","Seed")
        lead = song("lead","Artist",genre_evidence="listenbrainz:release-group")
        chart = Chart("independent","Current house","house","US",NOW,"https://example.com/chart",
                      (ChartEntry(1,lead),))
        radio = ArtistRadio(SEED_ID,"Seed",NOW,"",(),())
        plan = curate(SetBrief("Seed",300,150,("house",)),as_of=NOW,radio=radio,
                      candidates=(opening,lead),charts=(chart,))
        self.assertEqual(plan.selections[-1].recording,lead)
        self.assertIn("rank 1 on Current house",plan.selections[-1].reasons)
        self.assertNotIn("genre supported only by a ListenBrainz release-group tag",plan.selections[-1].reasons)

    def test_genre_adapter_uses_stable_pages_and_ignores_artist_only_tags(self):
        ids = [f"0000000{i}-0000-0000-0000-00000000000{i}" for i in range(1,4)]
        rows = [{"source":kind,"recording_mbid":identifier,"percent":rank}
                for identifier, kind, rank in zip(ids, ("recording","artist","release-group"), (80,100,70))]
        metadata = {rid:{"recording":{"name":f"Track {i}"},"artist":{"name":"An Artist"}}
                    for i,rid in enumerate(ids, 1)}
        requests = []

        def fetch(url):
            requests.append(url)
            return rows if "lb-radio/tags?" in url else metadata

        adapter = ListenBrainzGenres(fetch)
        first = adapter.search_genre("Deep House", limit=1, page=0)
        second = adapter.search_genre("deep house", limit=1, page=1)
        self.assertEqual([r.recording_id for r in first + second], [ids[0],ids[2]])
        self.assertEqual(second[0].genre_evidence, "listenbrainz:release-group")
        self.assertEqual(second[0].popularity_percentile, 70)
        self.assertTrue(first[0].popularity_observed_at)
        self.assertEqual(len(requests), 2)

    def test_refill_uses_genre_pages_when_the_artist_frontier_is_exhausted(self):
        opener = song("opener", "Seed")
        next_track = song("next", "New artist")
        calls = []

        class Search:
            def search_artist(self, *_args, **_kwargs):
                raise AssertionError("The artist was already searched.")

            def search_genre(self, genre, *, limit, page):
                calls.append((genre, page))
                return (next_track,) if page == 0 else ()

        brief = SetBrief("Seed", 450, 150, ("house",))
        radio = ArtistRadio(SEED_ID, "Seed", NOW, "https://example.com/radio", (opener,), ())
        first = curate(brief, as_of=NOW, radio=radio, max_new_tracks=1)
        runner = RollingCurator(brief, radio, Search(), searched_artists={"seed"})
        second, trace = runner.refill(NOW, prefix=first, max_new_tracks=1, search_budget=1)
        self.assertEqual(second.selections[1].recording, next_track)
        self.assertEqual(trace[0]["page"], 0)
        self.assertEqual(runner.genre_pages, {"house":1})
        runner.searched_artists.add("new artist")
        final, _ = runner.refill(NOW, prefix=second, max_new_tracks=1, search_budget=1)
        self.assertEqual(final.selections, second.selections)
        self.assertEqual(calls, [("house",0), ("house",1)])
        self.assertEqual(runner.genre_pages, {"house":None})

    def test_checkpoint_resumes_the_same_provider_snapshot_without_refetching(self):
        ids = [f"0000000{i}-0000-0000-0000-00000000000{i}" for i in range(1,3)]
        rows = [{"source": "recording", "recording_mbid": identifier, "percent": rank}
                for identifier, rank in zip(ids, (80,70))]
        metadata = {identifier: {"recording": {"name": f"Track {index}"}, "artist": {"name": f"Artist {index}"}}
                    for index, identifier in enumerate(ids, 1)}

        def fetch(url):
            return rows if "lb-radio/tags?" in url else metadata

        def unexpected_fetch(_url):
            raise AssertionError("The original provider snapshot should be restored.")

        opening = song("opening", "Seed")
        radio = ArtistRadio(SEED_ID, "Seed", NOW, "https://example.com/radio", (opening,), ())
        brief = SetBrief("Seed", 450, 150, ("house",))
        opener = curate(brief, as_of=NOW, radio=radio, max_new_tracks=1)
        first_search = FederatedCatalog({"listenbrainz-tags": ListenBrainzGenres(fetch)})
        runner = RollingCurator(brief, radio, first_search, searched_artists={"seed"})
        prefix, searches = runner.refill(NOW, prefix=opener, max_new_tracks=1, search_budget=1, results_per_search=1)
        self.assertEqual(runner.genre_pages, {"house": 1})
        self.assertEqual(prefix.selections[-1].recording.recording_id, ids[0])
        runner.searched_artists.add("artist 1")

        with TemporaryDirectory() as directory:
            path = Path(directory) / "queue.json"
            write_checkpoint(path, runner, prefix, started_tracks=1, searches=searches)
            new_search = FederatedCatalog({"listenbrainz-tags": ListenBrainzGenres(unexpected_fetch)})
            resumed, saved, started, previous_searches = read_checkpoint(path, new_search)
            self.assertEqual((saved, started, tuple(previous_searches)), (prefix, 1, searches))
            actual = resumed.refill(NOW, prefix=saved, max_new_tracks=1, search_budget=1, results_per_search=1)
            expected = runner.refill(NOW, prefix=prefix, max_new_tracks=1, search_budget=1, results_per_search=1)
            self.assertEqual(actual, expected)
            self.assertEqual(actual[0].selections[-1].recording.recording_id, ids[1])

    def test_federation_keeps_provider_namespaces_and_continues_during_one_outage(self):
        left = Recording("beatport", "123", "Song A", ("Seed",), "", ("house",))
        right = Recording("apple-music", "123", "Song B", ("Seed",), "", ("house",))

        class Search:
            def __init__(self, track):
                self.track = track

            def search_artist(self, *_args, **_kwargs):
                if self.track is None:
                    raise OSError("simulated outage")
                return (self.track,)

        left_source = Search(left)
        search = FederatedCatalog({"beatport":left_source,"apple-music":Search(right)})
        result = search.search_artist("Seed", limit=2)
        self.assertEqual([track.ref for track in result.recordings], [left.ref, right.ref])
        left_source.track = None
        result = search.search_artist("Seed", limit=2)
        self.assertEqual(result.recordings, (right,))
        self.assertEqual([row.status for row in result.receipts], ["unavailable", "searched"])

    def test_genre_outage_does_not_block_other_genres_or_advance_failed_page(self):
        calls = []
        opening = song("opening", "Seed")
        deep_house = song("deep", "Neighbor", genre="deep house")
        house = song("house", "Neighbor Two")

        class Search:
            def search_genre(self, genre, *, limit, page):
                calls.append((genre, page))
                if genre == "house" and calls.count((genre, page)) == 1:
                    raise OSError("Catalog timeout")
                return (house,) if genre == "house" else (deep_house,) if page == 0 else ()

        brief = SetBrief("Seed", 450, 150, ("house", "deep house"))
        radio = ArtistRadio(SEED_ID, "Seed", NOW, "", (opening,), ())
        opener = curate(brief, as_of=NOW, radio=radio, max_new_tracks=1)
        runner = RollingCurator(brief, radio, Search(), searched_artists={"seed", "neighbor"})
        held, failed = runner.refill(NOW, prefix=opener, max_new_tracks=1, search_budget=1)
        self.assertEqual(held, opener)
        self.assertEqual(failed[0]["status"], "provider-error")
        self.assertNotIn("house", runner.genre_pages)

        with TemporaryDirectory() as directory:
            path = Path(directory) / "queue.json"
            write_checkpoint(path, runner, held, started_tracks=1)
            resumed, prefix, _, _ = read_checkpoint(path, Search())
            second, fallback = resumed.refill(NOW, prefix=prefix, max_new_tracks=1, search_budget=1)
            self.assertEqual(fallback[0]["genre"], "deep house")
            self.assertEqual(second.selections[-1].recording, deep_house)
            later = NOW + CATALOG_RETRY_INTERVAL
            still_second, _ = resumed.refill(later, prefix=second, max_new_tracks=1, search_budget=1)
            self.assertEqual(still_second, second)
            final, recovery = resumed.refill(later, prefix=second, max_new_tracks=1, search_budget=1)
        self.assertEqual(calls, [("house", 0), ("deep house", 0), ("deep house", 1), ("house", 0)])
        self.assertEqual(recovery[0]["status"], "searched")
        self.assertEqual(final.selections[:2], second.selections)
        self.assertEqual(final.selections[-1].recording, house)
        self.assertEqual(final.unfilled_seconds, 0)

    def test_exhausted_genre_resamples_and_preserves_all_previously_selected_tracks(self):
        ids = [f"0000000{i}-0000-0000-0000-00000000000{i}" for i in range(1, 4)]
        snapshots = iter((ids[:1], ids[:2], ids[1:]))
        requests = []
        metadata = {identifier: {"recording": {"name": f"Track {index}"}, "artist": {"name": f"Artist {index}"}}
                    for index, identifier in enumerate(ids, 1)}

        def fetch(url):
            if "lb-radio/tags?" in url:
                requests.append(url)
                return [{"source": "recording", "recording_mbid": identifier, "percent": 80 - i}
                        for i, identifier in enumerate(next(snapshots))]
            return metadata

        opening = song("opening", "Seed")
        radio = ArtistRadio(SEED_ID, "Seed", NOW, "", (opening,), ())
        brief = SetBrief("Seed", 600, 150, ("house",))
        opener = curate(brief, as_of=NOW, radio=radio, max_new_tracks=1)
        search = FederatedCatalog({"listenbrainz-tags": ListenBrainzGenres(fetch)})
        runner = RollingCurator(brief, radio, search, searched_artists={"seed", "artist 1", "artist 2"})

        def refill(curator, prefix, at=NOW):
            return curator.refill(at, prefix=prefix, max_new_tracks=1, search_budget=1, results_per_search=2)

        first, _ = refill(runner, opener)
        self.assertEqual(first.selections[-1].recording.recording_id, ids[0])
        self.assertEqual(refill(runner, first)[0], first)
        second, discovery = refill(runner, first)
        self.assertTrue(discovery[0]["refresh"])
        self.assertEqual(second.selections[-1].recording.recording_id, ids[1])
        self.assertEqual(refill(runner, second)[0], second)
        self.assertEqual(len(requests), 2)

        with TemporaryDirectory() as directory:
            path = Path(directory) / "queue.json"
            write_checkpoint(path, runner, second, started_tracks=1)
            new_search = FederatedCatalog({"listenbrainz-tags": ListenBrainzGenres(fetch)})
            resumed, saved, _, _ = read_checkpoint(path, new_search)
            self.assertEqual(refill(resumed, saved), (second, ()))
            final, _ = refill(resumed, saved, at=NOW + GENRE_REFRESH_INTERVAL)
            self.assertEqual(final.selections[:len(second.selections)], second.selections)
            self.assertEqual(final.selections[-1].recording.recording_id, ids[2])
            self.assertEqual(final.unfilled_seconds, 0)
        self.assertEqual(len(requests), 3)

    def test_rolling_checkpoint_preserves_queue_and_catalog_search_memory(self):
        first = song("first", "Seed", released_on=date(2026, 11, 1))
        later = song("second", "Other")
        radio = ArtistRadio(SEED_ID, "Seed", NOW, "https://example.com/radio", (first,), ())
        brief = SetBrief("Seed", 300, 150, ("house",))

        class Search:
            def search_artist(self, *_args, **_kwargs):
                raise AssertionError("An already covered queue should use local checkpoint evidence.")

        plan = curate(brief, as_of=NOW, radio=radio, max_new_tracks=1)
        runner = RollingCurator(brief, radio, Search(), catalog={later.ref:later},
                                searched_artists={"other"})
        with TemporaryDirectory() as directory:
            path = Path(directory) / "queue.json"
            receipt = [{"artist":"Other","status":"searched","candidates":1}]
            write_checkpoint(path, runner, plan, started_tracks=1, searches=receipt)
            resumed, saved, started, searches = read_checkpoint(path, Search())
            self.assertEqual(saved, plan)
            self.assertEqual((started, searches), (1, receipt))
            self.assertEqual(resumed.searched_artists, {"other"})
            self.assertEqual(resumed.catalog, runner.catalog)
            complete, attempts = resumed.top_up(NOW, prefix=saved, started_tracks=started)
            self.assertEqual(complete.selections[:1], plan.selections)
            self.assertEqual(complete.selections[1].recording, later)
            self.assertFalse(attempts)

    def test_stem_evidence_can_prefer_the_lower_overlap_track(self):
        opening = song("opening", "Seed")
        clash = song("a", "Other")
        cleaner = song("z", "Neighbor")
        radio = ArtistRadio(SEED_ID, "Seed", NOW, "https://example.com/radio", (opening,), ())
        brief = SetBrief("Seed", 300, 150, ("house",))
        kwargs = {"as_of": NOW, "radio": radio, "candidates": (clash, cleaner)}
        self.assertEqual(curate(brief, **kwargs).selections[1].recording.ref, clash.ref)
        pairs = {(opening.ref, clash.ref):StemFit("fixture", .8, .7, .4),
                 (opening.ref, cleaner.ref):StemFit("fixture", .1, .3, .2)}
        picked = curate(brief, **kwargs, stem_evidence=pairs).selections[1]
        self.assertEqual(picked.recording.ref, cleaner.ref)
        self.assertEqual(picked.stems.vocal_overlap, .1)
        self.assertEqual(read_stem_evidence({"schema_version":1,"pairs":[{
            "outgoing":{"source":"fixture","recording_id":"opening"},
            "incoming":{"source":"fixture","recording_id":"z"},
            "stems":asdict(pairs[(opening.ref,cleaner.ref)]),
        }]}), {(opening.ref,cleaner.ref):pairs[(opening.ref,cleaner.ref)]})
        self.assertIsNone(curate(brief, **kwargs).selections[1].stems)
        with self.assertRaisesRegex(ValueError, "normalized"):
            StemFit("fixture", 1.2, .1, .4)

    def test_catalog_key_breaks_a_tie_and_handles_wheel_wraparound(self):
        opening = song("opening", "Seed", camelot="12A")
        incompatible = song("a", "Other", camelot="10B")
        adjacent = song("z", "Neighbor", camelot="1A")
        radio = ArtistRadio(SEED_ID, "Seed", NOW, "https://example.com/radio", (opening,), ())
        plan = curate(SetBrief("Seed", 300, 150, ("house",)), as_of=NOW, radio=radio,
                      candidates=(incompatible, adjacent))
        self.assertEqual(plan.selections[1].recording.ref, adjacent.ref)
        self.assertEqual(harmonic_fit("8a", "8B"), "relative-key")
        self.assertEqual(harmonic_fit("12A", "1A"), "adjacent-key")
        self.assertIsNone(harmonic_fit("Unknown", "1A"))

    def test_refill_uses_all_committed_tracks_and_finds_new_catalog_candidates(self):
        opening = song("first", "Seed", "Christian", 120)
        early = [song(str(i), f"Artist {i}", "Christian", 120) for i in range(10)]
        later = song("next", "Neighbor", "Christian Pop", 120)
        wrong = song("wrong", "Neighbor", "Deep House", 120)
        radio = ArtistRadio(SEED_ID, "Seed", NOW, "https://example.com/radio", (opening,), (("next", "Neighbor"),))
        brief = SetBrief("Seed", 2000, 150, ("Christian", "Christian Pop"))
        pool = (opening, *early)
        first = curate(brief, as_of=NOW, radio=radio, candidates=pool, max_new_tracks=10)
        calls = []

        class Search:
            def search_artist(self, name, *, limit):
                calls.append((name, limit))
                return later, wrong, opening

        runner = RollingCurator(brief, radio, Search(), catalog={track.ref:track for track in pool})
        second, attempts = runner.refill(NOW, prefix=first, max_new_tracks=2, search_budget=1)
        self.assertEqual(second.selections[:10], first.selections)
        self.assertIn(later.ref, {row.recording.ref for row in second.selections[10:]})
        self.assertEqual(len(second.selections), 12)
        self.assertEqual(calls, [("Neighbor", 20)])
        self.assertEqual(attempts[0]["candidates"], 3)
        following, attempts = runner.refill(NOW, prefix=second, search_budget=0)
        self.assertEqual(following.selections, second.selections)
        self.assertFalse(attempts)

        untouched, attempts = runner.top_up(NOW, prefix=second, started_tracks=8, refill_when_queued=2)
        self.assertIs(untouched, second)
        self.assertFalse(attempts)
        self.assertEqual(calls, [("Neighbor", 20)])
        with self.assertRaisesRegex(ValueError, "watermarks"):
            runner.top_up(NOW, prefix=second, started_tracks=13)

    def test_refill_expands_to_new_co_credits_discovered_in_catalog_searches(self):
        opening = song("opening", "Seed")
        first_link = Recording("fixture", "link1", "Link One", ("Seed", "Collaborator"), "", ("house",))
        second_link = Recording("fixture", "link2", "Link Two", ("Collaborator", "Another Artist"), "", ("house",))
        off_brief = Recording("fixture", "pop", "Pop", ("Seed", "Unrelated"), "", ("pop",))
        first_pick = song("found1", "Collaborator")
        second_pick = song("found2", "Another Artist")
        searches = []

        class Search:
            def search_artist(self, name, *, limit):
                searches.append(name)
                return {
                    "Seed": (first_link, off_brief),
                    "Collaborator": (first_pick, second_link),
                    "Another Artist": (second_pick,),
                }[name]

        brief = SetBrief("Seed", 450, 150, ("house",))
        radio = ArtistRadio(SEED_ID, "Seed", NOW, "", (opening,), ())
        first = curate(brief, as_of=NOW, radio=radio, max_new_tracks=1)
        runner = RollingCurator(brief, radio, Search())
        exclusions = frozenset(("seed collaborator link one", "collaborator another artist link two"))

        def refill(prefix):
            return runner.refill(NOW, prefix=prefix, max_new_tracks=1, search_budget=1,
                                 excluded_queries=exclusions)

        held, _ = refill(first)
        self.assertEqual(held.selections, first.selections)
        second, trace = refill(held)
        self.assertEqual(second.selections[-1].recording, first_pick)
        self.assertEqual(trace[0]["relationship"], {
            "co_credit": "Seed", "source": "fixture", "recording_id": "link1",
        })
        final, trace = refill(second)
        self.assertEqual(final.selections[:2], second.selections)
        self.assertEqual(final.selections[-1].recording, second_pick)
        self.assertEqual(trace[0]["relationship"]["recording_id"], "link2")
        self.assertEqual(searches, ["Seed", "Collaborator", "Another Artist"])
        self.assertEqual(final.unfilled_seconds, 0)

    def test_itunes_search_uses_exact_credits_and_ignores_preview_metadata(self):
        sample = {"kind":"song", "trackId":12, "artistName":"Seed & Guest", "trackName":"New",
                  "primaryGenreName":"Christian & Gospel", "trackViewUrl":"https://example.com/song",
                  "trackTimeMillis":182000, "releaseDate":"2026-11-23T00:00:00Z",
                  "previewUrl":"https://example.com/preview"}
        source = ItunesSearch(lambda _: {"results":[sample, {**sample, "trackId":13, "artistName":"Seedier"}]})
        tracks = source.search_artist("Seed", limit=2)
        self.assertEqual(len(tracks), 1)
        self.assertEqual(tracks[0].ref, ("itunes-store", "12"))
        self.assertEqual(tracks[0].duration_seconds, 182)
        self.assertIsNone(tracks[0].bpm)

    def test_chart_duplicate_does_not_hide_the_tracks_catalog_tempo(self):
        a = song("a", "Seed", "Christian", 120)
        b = song("b", "Seed", "Christian", 122)
        chart_copy = Recording("itunes-store", "other-id", a.title, a.artists, a.source_url,
                               ("Christian & Gospel",))
        direction = infer_direction(SetBrief("Seed"), (chart_copy, a, b))
        self.assertEqual(direction.target_bpm, 121)
        self.assertEqual(set(direction.genre_evidence), {a.ref, b.ref})

    def test_chart_only_leads_extend_the_queue_after_catalog_candidates_with_tempo(self):
        opening = song("opening", "Seed", "Christian", 120)
        known = song("known", "Other", "Christian", 122)
        chart_only = song("chart", "Neighbor", "Christian & Gospel", None)
        radio = ArtistRadio(SEED_ID, "Seed", NOW, "https://example.com/radio", (opening, known), ())
        chart = Chart("fixture", "Christian", "christian", "US", NOW, "https://example.com/chart",
                      (ChartEntry(1, chart_only),), NOW)
        brief = SetBrief("Seed", 450, 150, ("Christian", "Christian & Gospel"), 120)
        plan = curate(brief, as_of=NOW, radio=radio, charts=(chart,))
        self.assertEqual([row.recording.ref for row in plan.selections], [opening.ref, known.ref, chart_only.ref])
        self.assertIn("tempo evidence unavailable", plan.selections[-1].reasons)

    def test_christian_genre_inference_groups_aliases_without_house_or_christmas(self):
        a = song("a", "Seed", "Christian", 120)
        b = song("b", "Seed", "Christian Pop", 120)
        gospel = song("gospel", "Other", "Christian & Gospel", 120)
        house = song("house", "Other", "House", 120)
        holiday = song("holiday", "Seed", "Christmas", 120)
        radio = ArtistRadio(SEED_ID, "Seed", NOW, "https://example.com/radio", (a, b, gospel, house, holiday), ())
        plan = curate(SetBrief("Seed", 450, 150), as_of=NOW, radio=radio)
        self.assertEqual(plan.direction.basis, "artist-catalog")
        self.assertEqual({row.recording.ref for row in plan.selections}, {a.ref, b.ref, gospel.ref})
        self.assertEqual(plan.unfilled_seconds, 0)

    def test_tempo_fit_labels_half_or_double_pulse_without_claiming_alignment(self):
        raw, adjusted, factor = tempo_fit(152, 78)
        self.assertGreater(raw, 90)
        self.assertLess(adjusted, 3)
        self.assertEqual(factor, 2)
        self.assertEqual(tempo_fit(120, 122)[2], 1)
        self.assertIsNone(tempo_fit(None, 122))

    def test_full_set_tempo_prevents_stepwise_drift_even_with_half_time_tracks(self):
        earlier = (song("one", "Seed", bpm=120), song("two", "Other", bpm=60))
        tail = song("tail", "Third", bpm=128)
        steady = song("steady", "Fourth", bpm=122)
        faster = song("faster", "Fifth", bpm=132)
        brief = SetBrief("Seed", 600, 150, ("house",))
        direction = SetDirection("requested", brief.genres, None)
        radio = ArtistRadio(SEED_ID, "Seed", NOW, "", (), ())
        short = SetProposal(brief, (Selection(tail, 0, 150, ()),), 450, direction)
        history = tuple(Selection(track, index * 150, 150, ()) for index, track in enumerate((*earlier, tail)))
        full = SetProposal(brief, history, 150, direction)

        def next_track(prefix):
            return curate(brief, as_of=NOW, radio=radio, candidates=(steady, faster), prefix=prefix,
                          max_new_tracks=1).selections[-1].recording

        self.assertEqual(next_track(short), faster)
        self.assertEqual(next_track(full), steady)

    def test_last_known_tempo_survives_an_unknown_outgoing_track(self):
        opening = song("opening", "Seed", bpm=124)
        unknown = song("unknown", "Neighbor", bpm=None)
        off_tempo = song("a", "Other", bpm=96)
        close = song("z", "Fourth", bpm=125)
        brief = SetBrief("Seed", 450, 150, ("house",))
        radio = ArtistRadio(SEED_ID, "Seed", NOW, "", (opening, unknown), ())
        prefix = curate(brief, as_of=NOW, radio=radio, max_new_tracks=2)
        final = curate(brief, as_of=NOW, radio=radio, candidates=(off_tempo, close), prefix=prefix)
        self.assertEqual(final.selections[:2], prefix.selections)
        self.assertEqual(final.selections[-1].recording, close)
        self.assertTrue(any("outgoing BPM unavailable" in reason for reason in final.selections[-1].reasons))

    def test_fresh_artist_relationships_work_without_radio_recordings(self):
        opening = song("opening", "Seed")
        unrelated = song("a", "Unknown")
        neighbor = song("z", "Neighbor")
        brief = SetBrief("Seed", 300, 150, ("house",))
        radio = ArtistRadio(SEED_ID, "Seed", NOW, "", (), (("neighbor-id", "Neighbor"),))
        candidates = opening, unrelated, neighbor
        fresh = curate(brief, as_of=NOW, radio=radio, candidates=candidates)
        stale = curate(brief, as_of=NOW + timedelta(days=8), radio=radio, candidates=candidates)
        self.assertEqual(fresh.selections[-1].recording, neighbor)
        self.assertEqual(stale.selections[-1].recording, unrelated)

    def test_consumer_opening_constraint_adjusts_only_first_lead(self):
        preferred, prepared, neighbor = song("preferred", "Seed"), song("prepared", "Seed"), song("neighbor", "Other")
        radio = ArtistRadio(SEED_ID, "Seed", NOW, "https://example.com/radio",
                           (preferred, prepared, neighbor), (("other-id", "Other"),),
                           (("preferred", 200_000),))
        brief = SetBrief("Seed", 200, 150, ("house",))
        plan = curate(brief, as_of=NOW, radio=radio, prepared_openers={prepared.ref: 30})
        self.assertEqual(plan.opening_policy, "consumer-prepared")
        self.assertEqual(plan.selections[0].recording.ref, prepared.ref)
        self.assertEqual([row.proposed_lead_seconds for row in plan.selections], [30, 150, 20])
        self.assertEqual(plan.selections[2].recording.ref, preferred.ref)
        no_match = curate(brief, as_of=NOW, radio=radio, prepared_openers={neighbor.ref: 30})
        self.assertEqual(no_match.selections, ())
        self.assertEqual(no_match.unfilled_seconds, 200)

    def test_plain_artist_request_infers_direction_and_ignores_broad_and_mixed_tags(self):
        house = song("house", "Seed", bpm=122)
        deep = song("deep", "Seed", "deep house", 126)
        broad = song("broad", "Seed", "Dance")
        cut = song("cut", "Seed", "Pop", version="Mixed")
        related = song("related", "Neighbor", "tech house")
        pop = song("pop", "Neighbor", "Pop")
        radio = ArtistRadio(SEED_ID, "Seed", NOW, "https://example.com/radio",
                           (broad, pop), (("neighbor-id", "Neighbor"),))
        plan = curate(SetBrief("Seed", 300, 150), as_of=NOW, radio=radio,
                      candidates=(house, deep, broad, cut, related, pop))
        self.assertEqual(plan.direction.basis, "artist-catalog")
        self.assertEqual(plan.direction.genres, ("house", "deep house", "tech house"))
        self.assertEqual(plan.direction.target_bpm, 124)
        self.assertEqual(set(plan.direction.genre_evidence), {house.ref, deep.ref})
        self.assertEqual(plan.selections[1].recording.ref, related.ref)
        self.assertEqual(plan.unfilled_seconds, 0)

    def test_unresolved_style_keeps_related_pop_out_of_the_proposal(self):
        seed = song("seed", "Seed", "Dance")
        related = song("related", "Neighbor", "Pop")
        radio = ArtistRadio(SEED_ID, "Seed", NOW, "https://example.com/radio",
                           (seed, related), (("neighbor-id", "Neighbor"),))
        plan = curate(SetBrief("Seed", 300, 150), as_of=NOW, radio=radio)
        self.assertEqual(plan.direction.basis, "unresolved")
        self.assertEqual([row.recording.ref for row in plan.selections], [seed.ref])
        self.assertEqual(plan.unfilled_seconds, 150)

    def test_alternate_mix_is_distinct_catalog_metadata_but_same_set_song(self):
        a = song("a", "Seed")
        b = Recording(a.source, "b", a.title + " (Extended Mix)", a.artists, a.source_url,
                      a.genres, a.bpm, version="Extended Mix")
        self.assertNotEqual(a.ref, b.ref)
        self.assertEqual(song_key(a), song_key(b))

    def test_artist_opening_and_diverse_related_queue(self):
        low = song("low", "Seed")
        popular = song("popular", "Seed")
        neighbor = song("neighbor", "Other")
        prerelease = song("future", "Other", released_on=date(2026, 12, 1))
        mismatch = song("mismatch", "Other", "rock")
        radio = ArtistRadio(SEED_ID, "Seed", NOW, "https://example.com/radio",
                           (low, popular, neighbor, prerelease, mismatch), (("other-id", "Other"),),
                           (("popular", 200_000), ("low", 30)))
        brief = SetBrief("Seed", 400, 150, ("house",), 124)
        plan = curate(brief, as_of=NOW, radio=radio)
        self.assertEqual([item.recording.recording_id for item in plan.selections], ["popular", "neighbor", "low"])
        self.assertEqual([item.offset_seconds for item in plan.selections], [0, 150, 300])
        self.assertEqual(plan.unfilled_seconds, 0)

    def test_shared_collaboration_credit_cannot_follow_an_automatic_opening(self):
        opening = song("opener", "Dom Dolla")
        repeated = song("popular-follow-up", "Dom Dolla")
        alternative = song("different-artist", "Neighbor")
        brief = SetBrief("Dom Dolla", 450, 150, ("house",))
        collab = replace(opening, artists=("Dom Dolla", "Go Freek"))
        radio = ArtistRadio(SEED_ID, brief.artist, NOW, "https://example.com/radio",
                           (collab, repeated, alternative), (),
                           ((repeated.recording_id, 500_000),))
        chart = Chart("fixture", "House", "house", "US", NOW, "https://example.com/chart",
                      (ChartEntry(1, repeated),))
        plan = curate(brief, as_of=NOW, radio=radio, charts=(chart,), prepared_openers={collab.ref: 150})
        self.assertEqual([pick.recording for pick in plan.selections], [collab, alternative, repeated])
        self.assertEqual(plan.unfilled_seconds, 0)

    def test_rolling_refill_keeps_manual_prefix_and_abstains_without_another_credit(self):
        opening = song("opening", "Dom Dolla")
        collab = song("second", "Go Freek & DOM DOLLA")
        repeat = song("repeat", "Go Freek")
        unrelated_credit = song("next", "Neighbor")
        brief = SetBrief("Dom Dolla", 450, 150, ("house",))
        radio = ArtistRadio(SEED_ID, brief.artist, NOW, "https://example.com/radio", (), ())
        manual = (Selection(opening, 0, 150, ("operator",)), Selection(collab, 150, 150, ("operator",)))
        prefix = SetProposal(brief, manual, 150, SetDirection("requested", ("house",), None))
        curator = RollingCurator(brief, radio, object(), catalog={repeat.ref: repeat})
        held, searches = curator.refill(NOW, prefix=prefix, search_budget=0)
        self.assertEqual(held.selections, manual)
        self.assertEqual(held.unfilled_seconds, 150)
        self.assertEqual(searches, ())

        curator.catalog[unrelated_credit.ref] = unrelated_credit
        filled, _ = curator.refill(NOW, prefix=held, search_budget=0)
        self.assertEqual(filled.selections[:2], manual)
        self.assertEqual(filled.selections[-1].recording, unrelated_credit)
        self.assertEqual(filled.unfilled_seconds, 0)

    def test_stale_chart_does_not_supply_popularity_or_candidates(self):
        opening = song("opening", "Seed")
        neighbor = song("neighbor", "Other")
        radio = ArtistRadio(SEED_ID, "Seed", NOW, "https://example.com/radio", (opening,), ())
        stale = Chart("fixture", "House", "house", "US", NOW, "https://example.com/chart",
                      (ChartEntry(1, neighbor),), NOW - timedelta(days=20))
        brief = SetBrief("Seed", 300, 150, ("house",))
        plan = curate(brief, as_of=NOW, radio=radio, charts=(stale,))
        self.assertEqual([item.recording.recording_id for item in plan.selections], ["opening"])
        self.assertEqual(plan.unfilled_seconds, 150)

    def test_itunes_keeps_exact_reference_and_published_date(self):
        chart = ItunesDance(lambda _: {"feed": {
            "updated": {"label": "2026-11-28T09:04:39-07:00"},
            "entry": [{
                "im:name": {"label": "Sample"}, "im:artist": {"label": "A, B"},
                "id": {"label": "https://example.com/song", "attributes":{"im:id": "42"}},
                "im:releaseDate": {"label": "2026-11-01T09:00:00-07:00"},
            }],
        }}).chart(NOW)
        self.assertEqual(chart.entries[0].recording.ref, ("itunes-store", "42"))
        self.assertEqual(chart.entries[0].recording.artists, ("A", "B"))
        self.assertEqual(chart.published_at.hour, 9)
        self.assertEqual(chart.observed_at, NOW)

    def test_name_lookup_requires_an_unambiguous_exact_artist(self):
        exact = {"id": SEED_ID, "name": "Dom Dolla"}
        self.assertEqual(resolve_artist("dom dolla", lambda _: {"artists":[exact]}), SEED_ID)
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            resolve_artist("Dom Dolla", lambda _: {"artists":[exact, {**exact, "id":"different"}]})
