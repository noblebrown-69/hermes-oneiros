"""Profile resolution: default is the Hermes root, including with no profiles/ dir."""
from __future__ import annotations

import os
import sys
import types
from pathlib import Path

import pytest

from dream_cycle.profile_home import (
    DEFAULT_PROFILE,
    InvalidProfileName,
    UnknownProfile,
    active_hermes_home,
    hermes_root,
    listed_profile_names,
    profile_name_of,
    resolve_profile_home,
)
from dream_cycle.remind import profile_name as remind_profile_name


def _stub_constants(monkeypatch, root: Path, active: Path | None = None):
    """Minimal hermes_constants: root + active home, matching get_default_hermes_root."""
    hc = types.ModuleType("hermes_constants")

    def get_hermes_home():
        return Path(os.environ.get("HERMES_HOME") or (active or root))

    def get_default_hermes_root(*, home=None):
        env = str(home).strip() if home is not None else os.environ.get("HERMES_HOME", "").strip()
        path = Path(env) if env else root
        return path.parent.parent if path.parent.name == "profiles" else path

    def profile_name_for_home(path):
        path = Path(path)
        base = get_default_hermes_root()
        try:
            if path.resolve() == base.resolve():
                return "default"
        except OSError:
            if path == base:
                return "default"
        if path.parent.name == "profiles":
            return path.name
        return None

    hc.get_hermes_home = get_hermes_home
    hc.get_default_hermes_root = get_default_hermes_root
    hc.profile_name_for_home = profile_name_for_home
    monkeypatch.setitem(sys.modules, "hermes_constants", hc)
    return hc


def _stock_root(tmp_path: Path) -> Path:
    """Stock single-profile Hermes home: config/state at the root, no profiles/."""
    home = tmp_path / "hermes"
    home.mkdir()
    (home / "config.yaml").write_text("model: {}\n")
    (home / "state.db").write_bytes(b"")
    (home / "plugin-data" / "dream-cycle").mkdir(parents=True)
    (home / "plugin-data" / "dream-cycle" / "config.yaml").write_text("apply_enabled: true\n")
    assert not (home / "profiles").exists()
    return home


def test_default_resolves_to_root_when_profiles_dir_is_missing(tmp_path, monkeypatch):
    home = _stock_root(tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(home))
    _stub_constants(monkeypatch, home)
    assert resolve_profile_home("default") == home.resolve()
    assert resolve_profile_home("DEFAULT") == home.resolve()
    assert hermes_root() == home
    assert listed_profile_names() == {"default"}
    assert profile_name_of(home) == "default"
    assert remind_profile_name(home) == "default"


def test_named_profile_still_resolves_under_profiles(tmp_path, monkeypatch):
    root = tmp_path / "hermes"
    alpha = root / "profiles" / "alpha"
    alpha.mkdir(parents=True)
    (root / "config.yaml").write_text("model: {}\n")
    monkeypatch.setenv("HERMES_HOME", str(root))
    _stub_constants(monkeypatch, root)
    assert resolve_profile_home("alpha") == alpha.resolve()
    assert profile_name_of(alpha) == "alpha"
    assert remind_profile_name(alpha) == "alpha"
    assert "alpha" in listed_profile_names()
    assert "default" in listed_profile_names()
    # default is still the root, not a missing profiles/default
    assert resolve_profile_home("default") == root.resolve()
    with pytest.raises(UnknownProfile) as exc:
        resolve_profile_home("no-such")
    assert exc.value.name == "no-such"
    with pytest.raises(InvalidProfileName):
        resolve_profile_home("../etc")
    with pytest.raises(InvalidProfileName):
        resolve_profile_home("bad name")


def test_default_ignores_a_profiles_default_directory(tmp_path, monkeypatch):
    root = tmp_path / "hermes"
    decoy = root / "profiles" / "default"
    decoy.mkdir(parents=True)
    (decoy / "DECOY").write_text("not the default profile")
    (root / "config.yaml").write_text("model: {}\n")
    (root / "REAL").write_text("root")
    monkeypatch.setenv("HERMES_HOME", str(root))
    _stub_constants(monkeypatch, root)
    got = resolve_profile_home("default")
    assert got == root.resolve()
    assert (got / "REAL").is_file()
    assert not (got / "DECOY").exists()


def test_empty_name_uses_active_home(tmp_path, monkeypatch):
    root = tmp_path / "hermes"
    alpha = root / "profiles" / "alpha"
    alpha.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(alpha))
    _stub_constants(monkeypatch, root, active=alpha)
    assert resolve_profile_home(None) == alpha
    assert resolve_profile_home("") == alpha
    assert resolve_profile_home("   ") == alpha
    assert active_hermes_home() == alpha


def test_fallback_without_hermes_constants(tmp_path, monkeypatch):
    home = _stock_root(tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setitem(sys.modules, "hermes_constants", types.ModuleType("hermes_constants"))
    # Import of get_default_hermes_root will fail; env fallback must still work.
    assert resolve_profile_home("default") == home.resolve()


def test_current_alias_uses_active_home(tmp_path, monkeypatch):
    root = tmp_path / "hermes"
    alpha = root / "profiles" / "alpha"
    alpha.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(alpha))
    _stub_constants(monkeypatch, root, active=alpha)
    assert resolve_profile_home("current") == alpha
    assert resolve_profile_home("CURRENT") == alpha


def test_default_falls_back_to_active_home_when_root_is_missing(tmp_path, monkeypatch):
    """Docker/custom HERMES_HOME can be a context override; the platform root may not exist."""
    live = tmp_path / "opt-data"
    live.mkdir()
    (live / "config.yaml").write_text("model: {}\n")
    missing_root = tmp_path / "does-not-exist"
    assert not missing_root.exists()
    monkeypatch.setenv("HERMES_HOME", str(live))
    hc = _stub_constants(monkeypatch, live)
    def _root(*, home=None):
        return missing_root
    hc.get_default_hermes_root = _root
    assert resolve_profile_home("default") == live.resolve()


def test_aliases_never_raise_unknown_profile(tmp_path, monkeypatch):
    """None/''/current/default must not 404 even when no home directory exists."""
    missing = tmp_path / "no-such-home"
    assert not missing.exists()
    monkeypatch.setenv("HERMES_HOME", str(missing))
    hc = _stub_constants(monkeypatch, missing)
    hc.get_default_hermes_root = lambda **_: missing
    for name in (None, "", "current", "CURRENT", "default", "DEFAULT"):
        got = resolve_profile_home(name)
        assert got == missing or got == missing.resolve()
