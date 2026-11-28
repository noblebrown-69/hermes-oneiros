"""Dashboard URL builder: omit profile for default/empty/current; keep named profiles."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
INDEX = ROOT / "dashboard" / "dist" / "index.js"
NODE = shutil.which("node")

SCRIPT = r"""
const fs = require("fs");
const src = fs.readFileSync(process.argv[1], "utf8");
const start = src.indexOf("// --- page query helpers");
const end = src.indexOf("// --- end page query helpers ---");
if (start < 0 || end < 0 || end <= start) {
  throw new Error("page query helper markers missing from dashboard/dist/index.js");
}
eval(src.slice(start, end + "// --- end page query helpers ---".length));
const API = "/api/plugins/dream-cycle";
const cases = [
  ["withProfile omits empty", withProfile(API + "/overview", ""), API + "/overview"],
  ["withProfile omits default", withProfile(API + "/overview", "?profile=default"), API + "/overview"],
  ["withProfile omits current", withProfile(API + "/receipts", "?profile=current"), API + "/receipts"],
  ["withProfile keeps named", withProfile(API + "/overview", "?profile=alpha"), API + "/overview?profile=alpha"],
  ["withPageQuery omits empty", withPageQuery(API + "/overview", ""), API + "/overview"],
  ["withPageQuery omits default", withPageQuery(API + "/overview", "?profile=default"), API + "/overview"],
  ["withPageQuery omits DEFAULT", withPageQuery(API + "/overview", "?profile=DEFAULT"), API + "/overview"],
  ["withPageQuery omits current", withPageQuery(API + "/reminder", "?profile=current"), API + "/reminder"],
  ["withPageQuery omits default but keeps day", withPageQuery(API + "/proposals", "?profile=default&day=2026-11-24"), API + "/proposals?day=2026-11-24"],
  ["withPageQuery keeps named", withPageQuery(API + "/overview", "?profile=alpha"), API + "/overview?profile=alpha"],
  ["withPageQuery keeps named and day", withPageQuery(API + "/proposals", "?profile=se7ana&day=2026-11-24"), API + "/proposals?profile=se7ana&day=2026-11-24"],
  ["isNamedProfile default is false", isNamedProfile("default"), false],
  ["isNamedProfile current is false", isNamedProfile("current"), false],
  ["isNamedProfile empty is false", isNamedProfile(""), false],
  ["isNamedProfile alpha is true", isNamedProfile("alpha"), true],
];
const failures = [];
for (const [name, got, want] of cases) {
  if (JSON.stringify(got) !== JSON.stringify(want)) {
    failures.push({name, got, want});
  }
}
if (failures.length) {
  console.error(JSON.stringify(failures, null, 2));
  process.exit(1);
}
console.log(JSON.stringify({ok: true, n: cases.length}));
"""


@pytest.mark.skipif(not NODE, reason="node is required to execute the dashboard URL helpers")
def test_page_query_omits_default_empty_current_and_keeps_named():
    assert INDEX.is_file()
    src = INDEX.read_text(encoding="utf-8")
    assert "// --- page query helpers" in src
    assert "function withProfile" in src
    assert "function pluginApiUrl" not in src
    assert "profile=current" not in src
    proc = subprocess.run(
        [NODE, "-e", SCRIPT, "--", str(INDEX)],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    body = json.loads(proc.stdout.strip().splitlines()[-1])
    assert body["ok"] is True
    assert body["n"] == 15


def test_fetch_sites_match_membrane_fetchjson_with_profile():
    src = INDEX.read_text(encoding="utf-8")
    assert "fetchJSON(withPageQuery(" in src
    assert "fetchJSON(pluginApiUrl(" not in src
    assert "isNamedProfile(pg.profile)" in src
    # Membrane's shape: SDK.fetchJSON + withProfile, no current stamp.
    assert "var fetchJSON = SDK.fetchJSON;" in src
    assert "function withProfile(path" in src
