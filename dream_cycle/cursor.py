"""Per-session read cursor (v0.8.10): a long chat is read once, not every night.

``cursors.json`` under the plugin data root maps ``session_id`` to the last
message id already read for user facts. Message ids only grow, so "new" means
``id > cursor``. The cursor moves only after the night's stage is written, so a
crash re-reads rather than skips. Delete the file (or run with
``user_facts.use_cursor: false``) to re-read everything.
"""
from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List

FILENAME = "cursors.json"


def _path(root: Path) -> Path:
    return Path(root) / FILENAME


def load(root: Path) -> Dict[str, Dict[str, Any]]:
    try:
        data = json.loads(_path(root).read_text())
    except (OSError, ValueError):
        return {}
    sess = data.get("sessions") if isinstance(data, dict) else None
    return sess if isinstance(sess, dict) else {}


def save(root: Path, sessions: Dict[str, Dict[str, Any]]) -> None:
    p = _path(root)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps({"version": 1, "updated": datetime.now().astimezone().isoformat(timespec="seconds"),
                               "sessions": sessions}, indent=1, sort_keys=True) + "\n")
    os.replace(tmp, p)


def only_new(messages: Iterable[Dict[str, Any]], cursors: Dict[str, Dict[str, Any]]) -> List[Dict[str, Any]]:
    out = []
    for m in messages:
        cur = cursors.get(str(m.get("session_id")))
        if cur and m.get("message_id") is not None and int(m["message_id"]) <= int(cur.get("last_message_id") or 0):
            continue
        out.append(m)
    return out


def advance(cursors: Dict[str, Dict[str, Any]], messages: Iterable[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """New cursor dict: every session moves to its highest message id seen."""
    out = {k: dict(v) for k, v in cursors.items()}
    for m in messages:
        sid, mid = str(m.get("session_id") or ""), m.get("message_id")
        if not sid or mid is None:
            continue
        cur = out.setdefault(sid, {"last_message_id": 0})
        if int(mid) > int(cur.get("last_message_id") or 0):
            cur["last_message_id"] = int(mid)
            ts = m.get("timestamp")
            if isinstance(ts, (int, float)) and ts > 0:
                cur["last_ts"] = datetime.fromtimestamp(ts).isoformat(timespec="seconds")
    return out
