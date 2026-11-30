"""Regression: loading Oneiros must never shadow Hermes core or stdlib modules.

A plugin that puts its folder on ``sys.path`` (or ships generic top-level
modules) makes those names importable for the rest of a long-lived Hermes
process. In a sibling plugin that bound Hermes' lazy ``import cli`` to a plugin
file and broke Desktop ``file.attach``. These tests load the
plugin exactly the way the gateway (package by path) and the dashboard (lone
``plugin_api.py`` by path) do, in a fresh interpreter, then check what the core
names resolve to.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# Hermes core top-level modules plus generic names a plugin folder could plausibly ship.
# Every importable name at the plugin root counts too, so a new folder cannot slip through.
CORE_NAMES = tuple(sorted(set((
    "cli", "config", "client", "utils", "tools", "store", "hooks", "scanner", "bridge",
    "plugin_tools", "plugin_schemas", "dashboard", "tests", "scripts", "skills",
    "hermes_constants", "run_agent", "model_tools", "toolsets", "gateway", "agent", "plugins",
)) | {p.stem if p.suffix == ".py" else p.name for p in ROOT.iterdir()
      if p.name != "__init__.py" and (p.is_dir() or p.suffix == ".py") and
      (p.stem if p.suffix == ".py" else p.name).isidentifier()}))

_CHILD = r'''
import importlib, importlib.util, json, sys
from pathlib import Path

root = Path(sys.argv[1])
names = json.loads(sys.argv[2])
before = list(sys.path)

def load(name, path, package_dir=None):
    kw = {"submodule_search_locations": [str(package_dir)]} if package_dir else {}
    spec = importlib.util.spec_from_file_location(name, path, **kw)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod

# 1. The gateway: the plugin folder as a package, by path.
load("hermes_plugins_dream_cycle_probe", root / "__init__.py", package_dir=root)
# 2. The dashboard: dashboard/plugin_api.py alone, by path (what import_user_code does).
dash_error = None
if (root / "dashboard" / "plugin_api.py").is_file():
    try:
        load("hermes_dashboard_plugin_dream_cycle", root / "dashboard" / "plugin_api.py")
    except ModuleNotFoundError as exc:  # no FastAPI in this interpreter
        dash_error = str(exc)

def locations(name):
    sys.modules.pop(name, None) if name not in ("tests",) else None
    try:
        spec = importlib.util.find_spec(name)
    except (ImportError, ValueError):
        return []
    if spec is None:
        return []
    return [p for p in [spec.origin, *(spec.submodule_search_locations or [])] if p]

after_loads = list(sys.path)  # before importing Hermes' own cli, whose bootstrap edits sys.path itself
resolved = {n: locations(n) for n in names}
cli_file = None
core = importlib.util.find_spec("hermes_constants")
if core is not None and core.origin:
    cli_file = getattr(importlib.import_module("cli"), "__file__", None)
print(json.dumps({
    "added_paths": [p for p in after_loads if p not in before],
    "path_changed": after_loads != before,
    "resolved": resolved,
    "core_root": str(Path(core.origin).parent) if core is not None and core.origin else None,
    "cli_file": cli_file,
    "dash_error": dash_error,
}))
'''


def _inside(path: str, root: Path) -> bool:
    try:
        Path(path).resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def _probe() -> dict:
    # Same interpreter and site-packages as this run (some launchers re-exec a bare runtime),
    # minus anything inside the plugin folder, so the child starts the way Hermes does.
    inherited = [p for p in sys.path if p and not _inside(p, ROOT)]
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(inherited)}
    with tempfile.TemporaryDirectory() as cwd:  # cwd is sys.path[0] for -c: keep it empty
        r = subprocess.run([sys.executable, "-c", _CHILD, str(ROOT), json.dumps(CORE_NAMES)],
                           cwd=cwd, env=env, capture_output=True, text=True, timeout=180)
    if r.returncode != 0:
        raise AssertionError(f"probe failed:\n{r.stderr[-3000:]}")
    return json.loads(r.stdout.strip().splitlines()[-1])


class NoShadowing(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.result = _probe()

    def test_sys_path_untouched_by_gateway_and_dashboard_loads(self):
        self.assertEqual(self.result["added_paths"], [])
        self.assertFalse(self.result["path_changed"])

    def test_core_names_never_resolve_into_the_plugin(self):
        leaks = {name: locs for name, locs in self.result["resolved"].items()
                 if any(_inside(p, ROOT) for p in locs)}
        self.assertEqual(leaks, {})

    def test_import_cli_is_hermes_core(self):
        if self.result["core_root"] is None:
            self.skipTest("Hermes core not importable in this interpreter")
        self.assertIsNotNone(self.result["cli_file"])
        self.assertEqual(Path(self.result["cli_file"]).resolve(),
                         (Path(self.result["core_root"]) / "cli.py").resolve())

    def test_dashboard_api_loaded(self):
        if self.result["dash_error"] and "fastapi" in self.result["dash_error"]:
            self.skipTest("FastAPI not installed (the Hermes dashboard venv has it)")
        self.assertIsNone(self.result["dash_error"])


class ShippedLayout(unittest.TestCase):
    """Static guards so the pattern cannot come back."""

    def test_no_importable_top_level_module_but_init(self):
        importable = sorted(p.name for p in ROOT.glob("*.py")
                            if p.name != "__init__.py" and p.stem.isidentifier())
        self.assertEqual(importable, [])

    def test_no_sys_path_edits_in_shipped_code(self):
        offenders = []
        for py in ROOT.rglob("*.py"):
            rel = py.relative_to(ROOT)
            if rel.parts[0] in {"tests", ".git"}:
                continue
            if re.search(r"sys\.path\.(insert|append|extend)|sys\.path\s*(\[|=|\+=)", py.read_text()):
                offenders.append(str(rel))
        self.assertEqual(offenders, [])


if __name__ == "__main__":
    unittest.main()
