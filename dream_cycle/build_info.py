"""Which Oneiros code is actually running.

``BUILD_VERSION`` mirrors ``plugin.yaml``; ``BUILD_SHA`` is the short git SHA of the commit the
code was built from, written by ``scripts/stamp_build.py`` (``unstamped`` in a dev tree). Both are
constants, so a plugin host that is still holding an old module reports the OLD build even after
the files on disk were replaced -- unlike ``overview.version``, which re-reads ``plugin.yaml`` on
every request. The dashboard page compares its own build with this one.
"""
from __future__ import annotations

BUILD_VERSION = "0.8.11"
BUILD_SHA = "unstamped"
BUILD = f"{BUILD_VERSION}+{BUILD_SHA}"
