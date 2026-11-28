#!/usr/bin/env python3
"""Write a build id (<plugin version>+<short git sha>) into the two places that report it.

    python3 scripts/stamp_build.py [--sha SHA]   # default: `git rev-parse --short=7 HEAD`
    python3 scripts/stamp_build.py --check       # exit 1 if the stamped files disagree with each other / plugin.yaml

Files: dream_cycle/build_info.py (BUILD_SHA) and dashboard/dist/index.js (var BUILD = "..."). The SHA
names the commit the code was built from, so stamp right after committing code; the stamp itself is a
separate follow-up commit that touches only these two lines.
"""
from __future__ import annotations

import argparse, re, subprocess, sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PY = ROOT / "dream_cycle" / "build_info.py"
JS = ROOT / "dashboard" / "dist" / "index.js"
PY_SHA = re.compile(r'^BUILD_SHA = "([^"]*)"$', re.M)
PY_VER = re.compile(r'^BUILD_VERSION = "([^"]*)"$', re.M)
JS_BUILD = re.compile(r'^(\s*var BUILD = ")([^"]*)(";)$', re.M)


def plugin_version() -> str:
    m = re.search(r'^version:\s*"?([0-9][^"\s]*)"?\s*$', (ROOT / "plugin.yaml").read_text(), re.M)
    if not m:
        raise SystemExit("plugin.yaml has no version")
    return m.group(1)


def read_state() -> tuple[str, str, str]:
    py, js = PY.read_text(), JS.read_text()
    return PY_VER.search(py).group(1), PY_SHA.search(py).group(1), JS_BUILD.search(js).group(2)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sha")
    ap.add_argument("--check", action="store_true")
    args = ap.parse_args()
    version = plugin_version()
    if args.check:
        pv, sha, jsb = read_state()
        ok = pv == version and jsb == f"{version}+{sha}"
        print(f"plugin.yaml={version} build_info={pv}+{sha} index.js={jsb} -> {'ok' if ok else 'MISMATCH'}")
        return 0 if ok else 1
    sha = args.sha or subprocess.check_output(
        ["git", "-C", str(ROOT), "rev-parse", "--short=7", "HEAD"], text=True).strip()
    if not re.fullmatch(r"[0-9a-f]{7,40}|unstamped", sha):
        raise SystemExit(f"not a sha: {sha!r}")
    py = PY_VER.sub(f'BUILD_VERSION = "{version}"', PY.read_text())
    PY.write_text(PY_SHA.sub(f'BUILD_SHA = "{sha}"', py))
    JS.write_text(JS_BUILD.sub(lambda m: f"{m.group(1)}{version}+{sha}{m.group(3)}", JS.read_text()))
    print(f"stamped {version}+{sha}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
