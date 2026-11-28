"""Resolve Hermes profile names the same way core does.

The default profile is the Hermes root itself (``get_default_hermes_root()``),
not ``<root>/profiles/default``. Named profiles live under
``<root>/profiles/<name>``. A stock single-profile install has no
``profiles/`` directory at all; ``default`` must still resolve.

Public helpers from ``hermes_constants`` are used when the host provides them
(``get_hermes_home``, ``get_default_hermes_root``, ``profile_name_for_home``).
This module is the single profile-path helper for the dashboard API, CLI, and
dream cycle.
"""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Optional

DEFAULT_PROFILE = "default"
# Keep the dashboard's existing name grammar; do not tighten to core's
# lowercase-only PROFILE_ID_RE, which would reject already-allowed names.
_SAFE_PROFILE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


class InvalidProfileName(ValueError):
    """The name is empty after strip or fails the profile-name grammar."""

    def __init__(self, name: str) -> None:
        self.name = name
        super().__init__(f"invalid profile {name!r}")


class UnknownProfile(ValueError):
    """The name is well-formed but does not resolve to a profile home."""

    def __init__(self, name: str) -> None:
        self.name = name
        super().__init__(f"unknown profile {name}")


def active_hermes_home() -> Path:
    """The process's current profile home (context-local override, then env)."""
    try:
        from hermes_constants import get_hermes_home
        return Path(get_hermes_home())
    except Exception:
        return Path(os.environ.get("HERMES_HOME") or (Path.home() / ".hermes"))


def hermes_root() -> Path:
    """Installation root: the default profile's home, never a named profile dir."""
    try:
        from hermes_constants import get_default_hermes_root
        return Path(get_default_hermes_root())
    except Exception:
        env = os.environ.get("HERMES_HOME", "").strip()
        if env:
            path = Path(env)
            return path.parent.parent if path.parent.name == "profiles" else path
        return Path.home() / ".hermes"


def resolve_profile_home(profile: Optional[str] = None) -> Path:
    """Resolve a profile name or the active home.

    ``None`` / empty / ``current`` (the dashboard host's alias for the
    process's own profile) — the active ``HERMES_HOME`` (``get_hermes_home()``).
    ``default`` (any case) — the Hermes root, even when ``profiles/`` is
    missing and even if a ``profiles/default`` directory happens to exist.
    If that root is not a directory, fall back to the active home (a Docker
    custom ``HERMES_HOME`` can be bound only as a context override, so
    ``get_default_hermes_root()`` may point at a missing ``~/.hermes``).
    Any other well-formed name — ``<root>/profiles/<name>`` when that
    directory exists. Path traversal is rejected.
    """
    name = (profile or "").strip()
    if not name or name.casefold() == "current":
        return active_hermes_home()
    if not _SAFE_PROFILE.match(name):
        raise InvalidProfileName(name)
    root = hermes_root()
    if name.casefold() == DEFAULT_PROFILE:
        resolved = root.resolve()
        if resolved.is_dir():
            return resolved
        active = active_hermes_home()
        if Path(active).is_dir():
            return Path(active).resolve()
        raise UnknownProfile(DEFAULT_PROFILE)
    profiles = (root / "profiles").resolve()
    home = (root / "profiles" / name).resolve()
    if home.parent != profiles or not home.is_dir():
        raise UnknownProfile(name)
    return home


def profile_name_of(home: Path) -> str:
    """Canonical profile id for a home path. The root is always ``default``."""
    home = Path(home)
    try:
        from hermes_constants import profile_name_for_home
        name = profile_name_for_home(home)
        if name:
            return name
    except Exception:
        pass
    if home.parent.name == "profiles":
        return home.name
    return DEFAULT_PROFILE


def listed_profile_names() -> set[str]:
    """``default`` plus directory names under ``profiles/``, if that dir exists."""
    names = {DEFAULT_PROFILE}
    root = hermes_root() / "profiles"
    if not root.is_dir():
        return names
    names.update(
        p.name for p in root.iterdir() if p.is_dir() and not p.name.startswith(".")
    )
    return names
