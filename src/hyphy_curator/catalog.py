"""Compatibility import for the shared Hyphy Providers catalog module."""

import sys
from ._vendor.hyphy_providers import catalog

sys.modules[__name__] = catalog
