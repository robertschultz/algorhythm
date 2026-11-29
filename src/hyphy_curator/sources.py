"""Compatibility import for the shared Hyphy Providers sources module.

This path exposes the low-level provider adapters and preserves their
dependency injection and import identity. Curator's built-in artist-relation
lookups and CLI use the paced resolver in `hyphy_curator.musicbrainz`.
"""

import sys
from ._vendor.hyphy_providers import sources

sys.modules[__name__] = sources
