"""Build marker: the running code must be identifiable (page console/meta line, overview.build,
X-Oneiros-Build header) and the stamped copies must agree with plugin.yaml."""
from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path

import pytest

from test_dashboard_api import _load_api, _stock_default_home

ROOT = Path(__file__).resolve().parents[1]
_SHA_OR_UNSTAMPED = re.compile(r"^(?:[0-9a-f]{7,40}|unstamped)$")


def _stamp_module():
    spec = importlib.util.spec_from_file_location("oneiros_stamp_build", ROOT / "scripts" / "stamp_build.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_stamped_files_agree_with_plugin_yaml():
    stamp = _stamp_module()
    version, sha, js_build = stamp.read_state()
    assert version == stamp.plugin_version()
    assert _SHA_OR_UNSTAMPED.match(sha), sha
    assert js_build == f"{version}+{sha}"
    manifest = (ROOT / "dashboard" / "manifest.json").read_text()
    assert f'"version": "{version}"' in manifest


def test_banner_and_meta_line_show_the_build():
    src = (ROOT / "dashboard" / "dist" / "index.js").read_text(encoding="utf-8")
    assert "[Oneiros] dashboard page build" in src
    assert "window.__ONEIROS_BUILD__" in src
    assert 'overview.build || "unknown (old backend)"' in src
    # A backend that is older than the page must say so, on screen and in the console.
    assert "restart the dashboard process" in src


def test_overview_reports_build_in_body_and_header(tmp_path, monkeypatch):
    home = _stock_default_home(tmp_path)
    mod, client = _load_api(monkeypatch, home)
    for q in ("", "?profile=default", "?profile=current"):
        got = client.get("/api/plugins/dream-cycle/overview" + q)
        assert got.status_code == 200, got.text
        assert got.json()["build"] == mod.BUILD
        assert got.headers["X-Oneiros-Build"] == mod.BUILD
    # Other routes carry the header too.
    assert client.get("/api/plugins/dream-cycle/health").headers["X-Oneiros-Build"] == mod.BUILD
    assert re.fullmatch(r"\d+\.\d+\.\d+\+(?:[0-9a-f]{7,40}|unstamped)", mod.BUILD)


def test_error_answers_carry_the_build_header(tmp_path, monkeypatch):
    home = _stock_default_home(tmp_path)
    mod, client = _load_api(monkeypatch, home)
    got = client.get("/api/plugins/dream-cycle/overview?profile=nosuch")
    assert got.status_code == 404
    assert got.headers["X-Oneiros-Build"] == mod.BUILD
