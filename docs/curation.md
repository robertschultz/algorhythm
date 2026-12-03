# Set planning and evaluation

Use `--artist-id` when you already know the MusicBrainz identity. Pass `--catalog` with a JSON array of `Recording` fields to infer a direction from the artist's distinct catalog tracks. Set `--genre` or `--target-bpm` to give explicit musical direction. The response includes the inferred genres, tempo, and source references. If genre evidence is inconclusive, the plan stays with the requested artist and reports any unfilled time.

Playback consumers can constrain the opener with `--prepared-openers`. The file contains `schema_version: 1` and an `openers` array. Each entry supplies `source`, `recording_id`, and `lead_seconds`. The lead window applies to the first selection. The remaining proposal follows the set brief.

The scorecard uses the evaluator's expected genres and reports missing genre and tempo evidence alongside variety, duration coverage, and adjacent tempo changes. It distinguishes adjacent pairs with measured BPMs from steps between known BPMs across one or more unmeasured tracks. Use `--baseline` to score two proposals for the same brief side by side. These checks cover the proposal's metadata and timeline.

Playback consumers can supply measured pairwise overlap data with `--transition-evidence`. Version 1 accepts a `pairs` array. Each row has `outgoing` and `incoming` provider references, and `stems` containing `source`, `vocal_overlap`, `low_end_overlap`, and `drums_to_bass_gap`. The playback engine still verifies the final cue pair.

## Contributor credits

Use `--contributor-evidence credits.json` to give Curator exact producer and remixer credits. This example uses the remixer credit on the 2022 Beatport edition of “Coma Cat.” [Beatport track](https://www.beatport.com/track/coma-cat/16924339) · [Beatport artist profile](https://www.beatport.com/artist/purple-disco-machine/130259)

```json
{
  "schema_version": 1,
  "credits": [{
    "source": "beatport",
    "recording_id": "16924339",
    "source_url": "https://www.beatport.com/track/coma-cat/16924339",
    "role": "remixer",
    "credit_field": "remixers",
    "contributor_id": "130259",
    "profile_url": "https://www.beatport.com/artist/purple-disco-machine/130259"
  }]
}
```

Supply explicit credits observed for that edition. V1 accepts Beatport track and profile links with matching IDs, and roles `remixer` from `remixers` or `producer` from `producers`. Curator reads the local file without fetching source pages. It ignores incomplete or mismatched credits and counts repeated copies of the same credit once.

Curator lightly discounts candidates when a known contributor has already appeared in the same role in the set. Producer and remixer credits are tracked separately from each other and from the performing artists used for explicit requests. For a rolling checkpoint, supply the evidence file again when resuming so Curator can apply it to the full saved prefix.

## Rolling queue

`hyphy-curator plan "play Forrest Frank" --catalog catalog.json --rolling` builds a set in small batches. Playback consumers can call `RollingCurator.top_up` on a background worker after each track start. By default it refills when two upcoming tracks remain and aims for six. It preserves the supplied played and queued selections and uses them all for duplicate prevention, artist exposure, and catalog expansion. When direct artist searches run thin, it can follow co-credits on recordings in the set's genres. Search receipts include the shared credit and source recording. Search providers implement `CatalogSearchSource`. The included iTunes adapter returns metadata leads with provider IDs for the playback consumer to resolve and prepare.

Pass `--checkpoint session.json` to save a rolling run after each refill. Run the same brief with the same checkpoint to resume its proposed queue, catalog cache, and search position. ListenBrainz genre pages resume from the original recording snapshot. A playback consumer can also save and restore the count of tracks it has started. Store checkpoints locally with your catalog data.

`FederatedCatalog` accepts multiple catalog adapters, merges their bounded results, and retains both the provider IDs and the outcome of each lookup. The rolling planner can use results from one provider while another is unavailable. Providers that implement `GenreSearchSource` can also supply paged leads in the current musical direction when the artist network runs thin.

The default rolling catalog combines iTunes artist searches with ListenBrainz genre expansion. Each paged ListenBrainz snapshot uses recording or release-group tags and carries the popularity percentile and observation timestamp. When its pages run out, the curator can request another snapshot and keep the same played and queued history. Refreshes for each genre are spaced at least two minutes apart. The suggestions still need playback-provider resolution.

The included chart adapters support Apple's general, Dance, and Christian & Gospel charts. ListenBrainz supplies artist radio. Pass `--chart itunes-christian` to add those chart leads to a compatible plan. Chart-only leads without tempo evidence follow catalog candidates with known tempo when the plan has a tempo reference. Beatport and Traxsource chart adapters can use the same catalog contracts. Provider responses and listening evidence are gathered separately.

## Set programming and playback

Curator compares candidate sequences up to three tracks ahead and proposes the order. It favors filling that window while accounting for artist exposure, catalog and chart evidence, tempo, key, and measured pair evidence when supplied. An artist request anchors the opener. Choices after the opener develop the set using compatible related artists and avoid adjacent shared credits. For same-pool comparisons, pass `sequence_horizon=1` to `curate` to run its one-track baseline.

The live integration currently uses Curator for background leads. [The integration work](https://github.com/robertschultz/hyphy-curator/issues/11) will give it the opener and continuation decisions through one revisioned set intent. Store the seed, requested track or artist, direction, hard boundaries, and whether the set should end. Add energy and pacing targets as the evidence for them becomes available. A request such as “play Dom Dolla” anchors the beginning. The remaining set can move through artists, releases and labels that support the direction. A later request can change direction for the uncommitted portion.

Curator builds an evidence-backed pool from artist radio, recording and label relationships, timely chart observations, and the playback provider’s resolvable catalog. Recordings and versions carry stable references. A ranking model can help interpret requests and re-rank supported paths. Availability, exact identity, and measured transition fit come from provider and engine observations. A local cache can speed up those checks.

Afterhours resolves the opener while Curator develops the next few tracks. The playing and cued pair stays protected. Later proposals can move as exact versions resolve, preparation succeeds, or a candidate fails. Afterhours owns cue analysis and deck execution, and returns outcomes to Curator under the current set revision. Curator uses the full played history and remaining verified runway to plan ahead, prioritize replacements, and avoid searching a failed candidate again under the same conditions. DAWT uses the resulting playback and queue status.

Evaluate both same-pool sequencing and end-to-end curation. Compare plans on held-out briefs covering an artist scene, genre steering, unavailable versions, a provider outage, and a long set. Measure playable runway, adherence to intent, artist exposure, and energy progression. Score the live render separately using confirmed play, entry timing, measured beat alignment, and audible continuity. A proposal, a resolved candidate, a prepared transition, and an audible handoff each give different evidence.
