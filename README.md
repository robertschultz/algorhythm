# Algorhythm

Algorhythm discovers music and curates DJ sets. Give it an artist or musical brief and it proposes an opener and a sequence of related recordings, with the evidence behind each selection.

- **Catalog adapters** return stable provider references, exact version metadata when available, and source links.
- **Charts** retain their own genre, market, observation date, and rank. Apple Music's most-played chart and the iTunes Store Dance chart are separate signals.
- **Relationships** carry listening-based suggestions from ListenBrainz. Documented credits, remix links, and audio similarity can be added as separate evidence.
- **Curation** uses artist relevance, genre, chart rank, available tempo and key, and repeat penalties. It compares candidates against the outgoing tempo and the explicit or inferred set tempo. Without a target, it uses the known BPMs across the set weighted by how long each track plays. The reference planner reports how much of the requested duration it can propose.

The versioned JSON proposal carries each provider and recording ID for Afterhours catalog resolution. Proposal offsets are estimates. Tracks still require playback eligibility, timing, and transition verification.

## Run locally

Python 3.11 or later is required.

```sh
python -m pip install .
algorhythm chart itunes-dance
algorhythm chart itunes-christian
algorhythm artist-radio "Dom Dolla" --artist-id 9b8548a9-5991-42a9-ba96-fe83bd238b7a
algorhythm plan "play Dom Dolla" --hours 2
algorhythm evaluate proposal.json --expect-genre House --expect-genre "Tech House"
algorhythm evaluate candidate.json --baseline baseline.json --expect-genre House --expect-genre "Tech House"
python -m unittest discover -s tests -v
```

Use `--artist-id` when you already know the MusicBrainz identity. Pass `--catalog` with a JSON array of `Recording` fields to infer a direction from the artist's distinct catalog tracks. Set `--genre` or `--target-bpm` to give explicit musical direction. The response includes the inferred genres, tempo, and source references. If genre evidence is inconclusive, the plan stays with the requested artist and reports any unfilled time.

Playback consumers can constrain the opener with `--prepared-openers`. The file contains `schema_version: 1` and an `openers` array. Each entry supplies `source`, `recording_id`, and `lead_seconds`. The lead window applies to the first selection. The remaining proposal follows the set brief.

The scorecard uses the evaluator's expected genres and reports missing genre and tempo evidence alongside variety, duration coverage, and adjacent tempo changes. It distinguishes adjacent pairs with measured BPMs from steps between known BPMs across one or more unmeasured tracks. Use `--baseline` to score two proposals for the same brief side by side. These checks cover the proposal's metadata and timeline.

Playback consumers can supply measured pairwise overlap data with `--transition-evidence`. Version 1 accepts a `pairs` array. Each row has `outgoing` and `incoming` provider references, and `stems` containing `source`, `vocal_overlap`, `low_end_overlap`, and `drums_to_bass_gap`. The playback engine still verifies the final cue pair.

## Rolling queue

`algorhythm plan "play Forrest Frank" --catalog catalog.json --rolling` builds a set in small batches. Playback consumers can call `RollingCurator.top_up` on a background worker after each track start. By default it refills when two upcoming tracks remain and aims for six. It preserves the supplied played and queued selections and uses them all for duplicate prevention, artist exposure, and catalog expansion. When direct artist searches run thin, it can follow co-credits on recordings in the set's genres. Search receipts include the shared credit and source recording. Search providers implement `CatalogSearchSource`. The included iTunes adapter returns metadata leads with provider IDs for the playback consumer to resolve and prepare.

Pass `--checkpoint session.json` to save a rolling run after each refill. Run the same brief with the same checkpoint to resume its proposed queue, catalog cache, and search position. ListenBrainz genre pages resume from the original recording snapshot. A playback consumer can also save and restore the count of tracks it has started. Store checkpoints locally with your catalog data.

`FederatedCatalog` accepts multiple catalog adapters, merges their bounded results, and retains both the provider IDs and the outcome of each lookup. The rolling planner can use results from one provider while another is unavailable. Providers that implement `GenreSearchSource` can also supply paged leads in the current musical direction when the artist network runs thin.

The default rolling catalog combines iTunes artist searches with ListenBrainz genre expansion. Each paged ListenBrainz snapshot uses recording or release-group tags and carries the popularity percentile and observation timestamp. When its pages run out, the curator can request another snapshot and keep the same played and queued history. Refreshes for each genre are spaced at least two minutes apart. The suggestions still need playback-provider resolution.

The first version supports Apple's general, Dance, and Christian & Gospel charts and ListenBrainz artist radio. Pass `--chart itunes-christian` to add those chart leads to a compatible plan. Chart-only leads without tempo evidence follow catalog candidates with known tempo when the plan has a tempo reference. Beatport and Traxsource chart adapters can use the same catalog contracts. Provider responses and listening evidence are gathered separately.
