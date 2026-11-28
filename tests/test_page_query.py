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


def test_every_api_call_goes_through_request_helper():
    src = INDEX.read_text(encoding="utf-8")
    assert "request(withPageQuery(" in src
    # No call site may reach the SDK helper directly: it would re-stamp profile=<scope>.
    assert "fetchJSON(withPageQuery(" not in src
    assert "fetchJSON(API" not in src
    assert "fetchJSON(pluginApiUrl(" not in src
    assert "isNamedProfile(pg.profile)" in src
    assert "function withProfile(path" in src


# Emulates hermes web/src/lib/api.ts withManagementProfile (+ api-request-scope.ts) with the
# management scope a stock single-profile host injects (window.__HERMES_DASHBOARD_PROFILE__ = "default").
REQUEST_SCRIPT = r"""
const fs = require("fs");
const src = fs.readFileSync(process.argv[1], "utf8");
const a = src.indexOf("// --- request helpers");
const b = src.indexOf("// --- end request helpers ---");
if (a < 0 || b < 0 || b <= a) throw new Error("request helper markers missing");
const p0 = src.indexOf("// --- page query helpers");
const p1 = src.indexOf("// --- end page query helpers ---");

const SCOPE = "default";
const sdkCalls = [], netCalls = [];
function sdkFetchJSON(url, init) {            // what SDK.fetchJSON does to the URL
  let u = url;
  if (!u.includes("profile=") && u.split("?")[0].startsWith("/api/plugins/")) {
    u += (u.includes("?") ? "&" : "?") + "profile=" + encodeURIComponent(SCOPE);
  }
  sdkCalls.push({ url: u, asked: url });
  return Promise.resolve({ via: "sdk", url: u });
}
let nextResponse = () => ({ ok: true, status: 200, json: async () => ({ via: "plain" }), text: async () => "{}" });
globalThis.window = {
  __HERMES_SESSION_TOKEN__: "tok-123",
  __HERMES_BASE_PATH__: "",
  fetch: (url, opts) => { netCalls.push({ url, opts }); return Promise.resolve(nextResponse()); },
};
const fetchJSON = sdkFetchJSON;
eval(src.slice(p0, p1) + src.slice(a, b));

const API = "/api/plugins/dream-cycle";
const fails = [];
const check = (name, got, want) => { if (JSON.stringify(got) !== JSON.stringify(want)) fails.push({ name, got, want }); };

(async () => {
  // Premise: the SDK helper stamps the scope on a profile-free plugin URL.
  await fetchJSON(API + "/overview");
  check("premise: SDK stamps profile=default", sdkCalls.pop().url, API + "/overview?profile=default");

  // Root profile, whichever way the page spells it: no profile on the wire, SDK untouched.
  for (const search of ["", "?profile=default", "?profile=DEFAULT", "?profile=current", "?profile="]) {
    for (const ep of ["/overview", "/receipts", "/reminder", "/proposals"]) {
      netCalls.length = 0; sdkCalls.length = 0;
      const out = await request(withPageQuery(API + ep, search));
      check(`root ${search || "(none)"} ${ep} via plain fetch`, out, { via: "plain" });
      check(`root ${search || "(none)"} ${ep} wire url`, netCalls.map(c => c.url), [API + ep]);
      check(`root ${search || "(none)"} ${ep} SDK not used`, sdkCalls.length, 0);
    }
  }

  // Same auth the SDK attaches.
  netCalls.length = 0;
  await request(withPageQuery(API + "/overview", "?profile=default"));
  const o = netCalls[0].opts;
  check("session header", o.headers.get("X-Hermes-Session-Token"), "tok-123");
  check("credentials", o.credentials, "include");
  check("mode", o.mode, "same-origin");

  // POST keeps method/body/content-type; an explicit session header is not overwritten.
  netCalls.length = 0;
  await request(withPageQuery(API + "/review", "?profile=default&day=2026-11-24"), {
    method: "POST", headers: { "Content-Type": "application/json", "X-Hermes-Session-Token": "mine" }, body: "{}" });
  check("POST wire url keeps day, no profile", netCalls[0].url, API + "/review?day=2026-11-24");
  check("POST method", netCalls[0].opts.method, "POST");
  check("POST body", netCalls[0].opts.body, "{}");
  check("POST content-type", netCalls[0].opts.headers.get("Content-Type"), "application/json");
  check("POST explicit session header wins", netCalls[0].opts.headers.get("X-Hermes-Session-Token"), "mine");

  // Named profile: SDK path with the explicit profile; plain fetch untouched.
  netCalls.length = 0; sdkCalls.length = 0;
  const named = await request(withPageQuery(API + "/proposals", "?profile=alpha&day=2026-11-24"));
  check("named goes through SDK", named.via, "sdk");
  check("named sdk url", sdkCalls.map(c => c.url), [API + "/proposals?profile=alpha&day=2026-11-24"]);
  check("named: plain fetch unused", netCalls.length, 0);

  // Dashboard served under a URL prefix.
  window.__HERMES_BASE_PATH__ = "hermes/";
  netCalls.length = 0;
  await request(withPageQuery(API + "/overview", "?profile=default"));
  check("base path prefix", netCalls[0].url, "/hermes" + API + "/overview");
  window.__HERMES_BASE_PATH__ = "";

  // 401: handed to the SDK (login redirect / stale-token reload live there).
  nextResponse = () => ({ ok: false, status: 401, text: async () => "{}", json: async () => ({}) });
  sdkCalls.length = 0;
  const again = await request(withPageQuery(API + "/overview", "?profile=default"));
  check("401 falls back to SDK", again.via, "sdk");
  check("401 fallback asked for the same profile-free url", sdkCalls[0].asked, API + "/overview");

  // Error bodies surface the server's detail.
  nextResponse = () => ({ ok: false, status: 404, statusText: "Not Found",
    text: async () => JSON.stringify({ detail: "unknown profile zed" }), json: async () => ({}) });
  let msg = null;
  try { await request(withPageQuery(API + "/overview", "?profile=default")); } catch (e) { msg = e.message; }
  check("error message", msg, "404: unknown profile zed");

  // No window.fetch (older host / test harness): SDK fallback, never a crash.
  delete window.fetch;
  sdkCalls.length = 0;
  const fb = await request(withPageQuery(API + "/overview", ""));
  check("no window.fetch -> SDK", fb.via, "sdk");

  if (fails.length) { console.error(JSON.stringify(fails, null, 2)); process.exit(1); }
  console.log(JSON.stringify({ ok: true }));
})().catch(e => { console.error(e); process.exit(1); });
"""


@pytest.mark.skipif(not NODE, reason="node is required to execute the dashboard request helpers")
def test_root_profile_calls_bypass_sdk_profile_stamp_and_named_keep_it():
    proc = subprocess.run(
        [NODE, "-e", REQUEST_SCRIPT, "--", str(INDEX)],
        cwd=str(ROOT), capture_output=True, text=True, check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert json.loads(proc.stdout.strip().splitlines()[-1]) == {"ok": True}
