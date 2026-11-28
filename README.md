# Algorhythm

Algorhythm discovers music and curates DJ sets. Give it an artist or musical brief and it proposes an opener and a sequence of related recordings, with the evidence behind each selection.

- **Catalog adapters** return stable provider references, exact version metadata when available, and source links.
- **Charts** retain their own genre, market, observation date, and rank. Apple Music's most-played chart and the iTunes Store Dance chart are separate signals.
- **Relationships** carry listening-based suggestions from ListenBrainz. Documented credits, remix links, and audio similarity can be added as separate evidence.
- **Curation** uses artist relevance, genre, chart rank, available tempo and key, and repeat penalties. It compares candidates against the outgoing tempo and the explicit or inferred set tempo. Without a target, it uses the known BPMs across the set weighted by how long each track plays. The reference planner reports how much of the requested duration it can propose.

The versioned JSON proposal carries each provider and recording ID for catalog resolution in [Afterhours](https://github.com/robertschultz/afterhours). Proposal offsets are estimates. Tracks still require playback eligibility, timing, and transition verification.

## Quick start

Python 3.11 or later is required.

```sh
python -m pip install .
algorhythm chart itunes-dance
algorhythm chart itunes-christian
algorhythm artist-radio "Dom Dolla" --artist-id 9b8548a9-5991-42a9-ba96-fe83bd238b7a
algorhythm plan "play Dom Dolla" --hours 2 --rolling > proposal.json
algorhythm evaluate proposal.json --expect-genre House --expect-genre "Tech House"
```

## Verification

After installing the package, run `python -m unittest discover -s tests -v`. The tests use catalog fixtures and injected provider responses.

## Documentation

See [set planning and evaluation](docs/curation.md) for rolling queue refills, checkpoints, catalog expansion, measured transition evidence and proposal comparisons.
