"""YAML reads go through hermes_yaml, which Hermes ships. PyYAML does not."""
from __future__ import annotations

import pytest

import sys
import types
from pathlib import Path

from dream_cycle.apply import _char_limit
from dream_cycle.config import default_config
from dream_cycle.user_facts import char_limits_from_home


def test_runtime_sources_do_not_import_pyyaml():
    root = Path(__file__).resolve().parents[1]
    for path in root.rglob("*.py"):
        if any(part in path.parts for part in ("tests", ".git", ".venv", "site-packages", "__pycache__")):
            continue
        text = path.read_text(encoding="utf-8")
        assert "import yaml" not in text, path
        assert "yaml.safe_load" not in text, path


def test_char_limits_and_dashboard_version_use_hermes_yaml(tmp_path, monkeypatch):
    seen = []
    mod = types.ModuleType("hermes_yaml")

    class YAMLError(Exception):
        pass

    def safe_load(text):
        seen.append(text)
        if "memory_char_limit" in text:
            return {"memory": {"memory_char_limit": 1234, "user_char_limit": 4321}}
        if "version:" in text:
            return {"name": "dream-cycle", "version": "9.9.9"}
        return {}

    mod.safe_load = safe_load
    mod.YAMLError = YAMLError
    monkeypatch.setitem(sys.modules, "hermes_yaml", mod)

    home = tmp_path / "home"
    home.mkdir()
    (home / "config.yaml").write_text(
        "memory:\n  memory_char_limit: 1234\n  user_char_limit: 4321\n"
    )
    cfg = default_config()
    assert _char_limit(home, cfg, home / "MEMORY.md") == 1234
    limits = char_limits_from_home(home, cfg)
    assert limits["MEMORY.md"] == 1234
    assert limits["USER.md"] == 4321

    from dashboard import plugin_api
    assert plugin_api._version() == "9.9.9"
    assert any("memory_char_limit" in text for text in seen)
    assert any("version:" in text for text in seen)


def test_yaml_load_does_not_import_private_yamlerror():
    path = Path(__file__).resolve().parents[1] / "dream_cycle" / "yaml_load.py"
    src = path.read_text(encoding="utf-8")
    assert "from hermes_yaml import YAMLError" not in src
    assert "hermes_yaml.YAMLError" not in src


def test_yaml_load_wraps_parser_error_by_class_name(monkeypatch):
    """A YAMLError-named exception is wrapped without importing the private symbol."""
    import dream_cycle.yaml_load as yaml_load

    class YAMLError(Exception):
        pass

    def boom(_text):
        raise YAMLError("bad indent")

    mod = types.ModuleType("hermes_yaml")
    mod.safe_load = boom
    monkeypatch.setitem(sys.modules, "hermes_yaml", mod)
    with pytest.raises(yaml_load.YamlReadError) as exc:
        yaml_load.safe_load("x: [")
    assert str(exc.value) == "YAMLError"


def test_yaml_load_does_not_swallow_other_errors(monkeypatch):
    import dream_cycle.yaml_load as yaml_load

    def boom(_text):
        raise RuntimeError("disk")

    mod = types.ModuleType("hermes_yaml")
    mod.safe_load = boom
    monkeypatch.setitem(sys.modules, "hermes_yaml", mod)
    with pytest.raises(RuntimeError, match="disk"):
        yaml_load.safe_load("a: 1")
