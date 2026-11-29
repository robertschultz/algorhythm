"""Compatibility import for the shared Hyphy Providers federation module."""

import sys
from ._vendor.hyphy_providers import federation

sys.modules[__name__] = federation
