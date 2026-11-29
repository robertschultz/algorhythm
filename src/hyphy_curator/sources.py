"""Compatibility import for the shared Hyphy Providers sources module."""

import sys
from ._vendor.hyphy_providers import sources

sys.modules[__name__] = sources
