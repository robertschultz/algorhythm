# Hyphy Curator

Hyphy Curator discovers music and curates DJ sets. Give it an artist or musical brief and it proposes an opener and a sequence of related recordings, with the evidence behind each selection.

- **Catalog adapters** return stable provider references, exact version metadata when available, and source links.
- **Charts** retain their own genre, market, observation date, and rank. Apple Music's most-played chart and the iTunes Store Dance chart are separate signals.
- **Relationships** carry listening-based suggestions from ListenBrainz. Documented credits, remix links, and audio similarity can be added as separate evidence.
- **Curation** uses artist relevance, genre, chart rank, available tempo and key, and repeat penalties. It compares candidates against the outgoing tempo and the explicit or inferred set tempo. Without a target, it uses the known BPMs across the set weighted by how long each track plays. The reference planner reports how much of the requested duration it can propose.

The versioned JSON proposal carries each provider and recording ID for catalog resolution in [Hyphy Engine](https://github.com/robertschultz/hyphy-engine). Proposal offsets are estimates. Tracks still require playback eligibility, timing, and transition verification.

## Quick start

Python 3.11 or later is required.

```sh
python -m pip install .
hyphy-curator chart itunes-dance
hyphy-curator chart itunes-christian
hyphy-curator artist-radio "Dom Dolla" --artist-id 9b8548a9-5991-42a9-ba96-fe83bd238b7a
hyphy-curator plan "play Dom Dolla" --hours 2 --rolling > proposal.json
hyphy-curator evaluate proposal.json --expect-genre House --expect-genre "Tech House"
```

## Upgrade an existing installation

In the virtual environment that runs the curator, install the renamed project from this checkout with `python -m pip install .`. Update scripts that call `algorhythm` to call `hyphy-curator`, and change Python imports from `algorhythm` to `hyphy_curator`. Once those callers have switched, remove the previous distribution with `python -m pip uninstall algorhythm-discovery`.

Saved proposals and rolling checkpoints use JSON schema version 1. Pass an existing proposal to `hyphy-curator evaluate`, or resume a checkpoint with `hyphy-curator plan` and the same brief, rolling options and checkpoint path. The checkpoint carries the queue, search history and cached catalog metadata.

## Catalog sources

Hyphy Providers maintains the catalog records, federation and discovery adapters used by Curator. The wheel includes the four MIT-licensed Python modules and their license. A public install needs no credentials for the source repository. The existing `hyphy_curator.catalog`, `hyphy_curator.federation` and `hyphy_curator.sources` imports resolve to those bundled modules. [Pinned revision and file digests](src/hyphy_curator/_vendor/PROVIDERS.json)

Maintainers can verify the checkout with `python -B scripts/verify_providers.py`. Use `--wheel path/to/file.whl` to compare a packed wheel and `--source /path/to/hyphy-providers` to compare the exact Git objects. Run the checkout check on a clean vendor directory before importing the sources.

## Verification

After installing the package, run `python -m unittest discover -s tests -v`. The tests use catalog fixtures and injected provider responses.

## Documentation

See [set planning and evaluation](docs/curation.md) for rolling queue refills, checkpoints, catalog expansion, measured transition evidence and proposal comparisons.
