"""Retroactive, resumable, stage-only backfill of old chats (v0.8.10).

``dream-cycle backfill --since 2026-08-01`` walks every user message from that
day forward, **oldest first**, in day-sized chunks (at most ``chunk_rows`` each),
and keeps the newest value of every slot it meets. At the end of a run it plans
the winners against today's memory files (newest evidence wins; an old chat never
overwrites a newer fact already on file) and stages them as proposals. Nothing is
ever applied here, and no model is called.

Safety rails:
  * never runs inside the quiet window (default 01:30-03:30 local), and stops
    cleanly (resumable) if the window opens mid-run;
  * when configured, never runs while a local inference server is busy
    (``/slots`` is processing) or a user-supplied process pattern matches;
    checked before every chunk;
  * ``nice`` 19 and idle I/O class, a pause between chunks;
  * resumable: ``backfill-state.json`` records the (timestamp, id) position, so a
    killed run continues where it stopped. ``--restart`` starts over.
"""
from __future__ import annotations

import json
import os
import re
import signal
import sqlite3
import subprocess
import time
from dataclasses import asdict
from datetime import date, datetime, time as dtime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

from .config import default_config, validate_config
from .nosave import STRETCH_GAP_S, first_user_ids, scan_messages
from .paths import acquire_lock, data_root, release_lock
from .review import (append_event, carry_prior_decisions, effective_decisions, iter_stage_dirs,
                     proposal_id as _pid, undecided as _undecided)
from .supersede import newest_per_slot
from .user_facts import UserFact, _is_skippable_user_text, extract_user_facts

STATE_FILE = "backfill-state.json"
_LONG_AGO = date(2000, 1, 1)  # extraction keeps past events; planning marks them expired
_DECIDED = {"accept", "reject", "defer", "applied", "revert"}


# --- guards -----------------------------------------------------------------

def in_quiet_window(now: datetime, start: str, end: str) -> bool:
    """True when ``now`` is inside [start, end] local time (HH:MM, same-day or wrapping)."""
    def _t(x: str) -> dtime:
        h, m = x.split(":")
        return dtime(int(h), int(m))
    s, e, n = _t(start), _t(end), now.time().replace(second=0, microsecond=0)
    return (s <= n <= e) if s <= e else (n >= s or n <= e)


def _llama_busy(url: str) -> Optional[str]:
    from urllib.request import urlopen
    try:
        with urlopen(url.rstrip("/") + "/slots", timeout=3) as r:  # loopback only (validated in config)
            slots = json.loads(r.read().decode("utf-8", "replace"))
    except Exception:
        return None  # not reachable / slots endpoint off: nothing to wait for
    if isinstance(slots, list) and any(isinstance(s, dict) and s.get("is_processing") for s in slots):
        return "local inference server is processing a request"
    return None


def _process_busy(patterns: Sequence[str]) -> Optional[str]:
    try:
        out = subprocess.run(["ps", "-eo", "args="], capture_output=True, text=True, timeout=5).stdout
    except Exception:
        return None
    me = str(os.getpid())
    for line in out.splitlines():
        if "dream-cycle" in line or "backfill" in line or me in line.split()[:1]:
            continue
        for pat in patterns:
            if re.search(pat, line):
                return f"a render job is running ({pat})"
    return None


def guard_reason(cfg: Dict[str, Any], *, now: Optional[datetime] = None,
                 llama_probe: Callable[[str], Optional[str]] = _llama_busy,
                 process_probe: Callable[[Sequence[str]], Optional[str]] = _process_busy) -> Optional[str]:
    """Why a chunk must not run right now, or None when it may."""
    bf = cfg["backfill"]
    now = now or datetime.now()
    if in_quiet_window(now, bf["quiet_start"], bf["quiet_end"]):
        return f"quiet window {bf['quiet_start']}-{bf['quiet_end']} (nightly jobs)"
    if bf.get("check_busy", True):
        if bf.get("llama_url"):
            reason = llama_probe(bf["llama_url"])
            if reason:
                return reason
        return process_probe(bf["busy_process_patterns"])
    return None


# Set by SIGTERM (e.g. `timeout` at a window boundary): finish the chunk, save, stage, exit.
STOP = {"flag": False}


def _install_term_handler() -> None:
    try:
        signal.signal(signal.SIGTERM, lambda _s, _f: STOP.update(flag=True))
    except ValueError:  # not the main thread
        pass


def _go_gentle(nice: int) -> None:
    try:
        if nice:
            os.nice(nice)
    except OSError:
        pass
    try:
        subprocess.run(["ionice", "-c3", "-p", str(os.getpid())], capture_output=True, timeout=5)
    except Exception:
        pass


# --- state ------------------------------------------------------------------

def _state_path(home: Path) -> Path:
    return data_root(home) / STATE_FILE


def load_state(home: Path) -> Optional[Dict[str, Any]]:
    try:
        return json.loads(_state_path(home).read_text())
    except (OSError, ValueError):
        return None


def _save_state(home: Path, st: Dict[str, Any]) -> None:
    p = _state_path(home)
    p.parent.mkdir(parents=True, exist_ok=True)
    st["updated"] = datetime.now().astimezone().isoformat(timespec="seconds")
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(st, indent=1, ensure_ascii=False) + "\n")
    os.replace(tmp, p)


def _new_state(since: date, until: date) -> Dict[str, Any]:
    lo = datetime.combine(since, dtime(0, 0)).timestamp()
    return {"version": 1, "since": since.isoformat(), "until": until.isoformat(),
            "pos": {"ts": lo - 0.001, "id": 0}, "done": False, "chunks": 0,
            "messages_scanned": 0, "user_messages": 0, "nosave_skipped": 0, "facts_seen": 0,
            "sessions": {}, "slots": {}, "superseded_in_walk": [],
            "started": datetime.now().astimezone().isoformat(timespec="seconds")}


# --- reading state.db -------------------------------------------------------

def _connect(home: Path):
    con = sqlite3.connect(f"file:{Path(home) / 'state.db'}?mode=ro", uri=True)
    try:
        con.execute("PRAGMA query_only=ON")
    except sqlite3.Error:
        pass
    return con


def _next_chunk(con, pos: Dict[str, Any], hi_ts: float, limit: int) -> List[tuple]:
    """Raw user rows after ``pos`` (oldest first), cut at the end of the first row's day."""
    rows = con.execute(
        "SELECT id, session_id, content, timestamp FROM messages WHERE role = 'user' "
        "AND (timestamp > ? OR (timestamp = ? AND id > ?)) AND timestamp <= ? "
        "ORDER BY timestamp, id LIMIT ?",
        (pos["ts"], pos["ts"], pos["id"], hi_ts, int(limit))).fetchall()
    if not rows:
        return []
    day0 = datetime.fromtimestamp(rows[0][3]).date()
    return [r for r in rows if datetime.fromtimestamp(r[3]).date() == day0]


def _context(con, session_ids: Sequence[str], lo: float, hi: float) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    sids = list(session_ids)
    for i in range(0, len(sids), 50):
        part = sids[i:i + 50]
        q = ",".join("?" for _ in part)
        for mid, sid, role, content, ts in con.execute(
                f"SELECT id, session_id, role, content, timestamp FROM messages WHERE session_id IN ({q}) "
                "AND timestamp >= ? AND timestamp <= ? AND role IN ('user','assistant','tool') "
                "AND content IS NOT NULL AND TRIM(content) != '' ORDER BY timestamp, id", (*part, lo, hi)):
            out.append({"message_id": mid, "session_id": sid, "role": role, "content": content or "",
                        "timestamp": ts, "line_sha256": _sha(content or "")})
    return out


def _sha(s: str) -> str:
    import hashlib
    return hashlib.sha256(s.encode("utf-8", errors="replace")).hexdigest()


# --- the walk ----------------------------------------------------------------

def _keep_newest(state: Dict[str, Any], facts: Sequence[UserFact]) -> None:
    slots = state["slots"]
    for f in facts:
        key = f.slot or f.key
        d = asdict(f)
        prev = slots.get(key)
        if prev is None:
            slots[key] = d
            continue
        if (f.sort_ts, f.message_id or 0) < (prev.get("sort_ts") or 0.0, prev.get("message_id") or 0):
            continue  # cannot happen oldest-first, but never let an older fact win
        if (prev.get("value") or "").strip().lower() != (f.value or "").strip().lower():
            note = {"slot": key, "old_value": prev.get("value"), "old_day": _day(prev.get("sort_ts")),
                    "new_value": f.value, "new_day": _day(f.sort_ts)}
            state["superseded_in_walk"] = (state["superseded_in_walk"] + [note])[-200:]
        slots[key] = d


def _day(ts: Any) -> str:
    try:
        return datetime.fromtimestamp(float(ts)).date().isoformat() if ts else ""
    except (TypeError, ValueError, OSError):
        return ""


def _process_chunk(home: Path, con, rows: List[tuple], state: Dict[str, Any], honor_nosave: bool) -> None:
    sids = sorted({r[1] for r in rows if r[1]})
    lo = min(r[3] for r in rows) - 4 * STRETCH_GAP_S
    hi = max(r[3] for r in rows) + 4 * STRETCH_GAP_S
    idx = None
    if honor_nosave:
        conv = _context(con, sids, lo, hi)
        idx = scan_messages(conv, first_ids=first_user_ids(home, sids) or None)
    msgs, seen = [], set()
    for mid, sid, content, ts in rows:
        if not content or _is_skippable_user_text(content):
            continue
        dk = (sid, round(float(ts), 3), _sha(content))
        if dk in seen:
            continue
        seen.add(dk)
        m = {"message_id": mid, "session_id": sid, "content": content, "timestamp": ts, "role": "user",
             "line_sha256": dk[2]}
        if idx is not None and idx.is_skipped(sid, mid, m["line_sha256"]):
            state["nosave_skipped"] += 1
            continue
        msgs.append(m)
        s = state["sessions"].setdefault(str(sid), {"messages": 0})
        s["messages"] += 1
        s["last_message_id"] = max(int(s.get("last_message_id") or 0), int(mid))
    state["user_messages"] += len(msgs)
    facts = extract_user_facts(sorted(msgs, key=lambda m: (m["timestamp"], m["message_id"])), ref_date=_LONG_AGO)
    state["facts_seen"] += len(facts)
    _keep_newest(state, facts)


def _facts_from_state(state: Dict[str, Any]) -> List[UserFact]:
    out = []
    for d in state["slots"].values():
        try:
            out.append(UserFact(**d))
        except TypeError:
            continue
    return out


def stage_state(home: Path, cfg: Dict[str, Any], state: Dict[str, Any], *, today: date,
                dry_run: bool = False) -> Dict[str, Any]:
    """Plan the walk's winners against today's files and stage them. Returns a report."""
    from .propose import Proposal, _with_freshness, trim_proposals, user_fact_proposals
    allow = set((cfg.get("user_facts") or {}).get("categories") or ["PERSON", "EVENT", "PREFERENCE", "STATUS"])
    facts = [f for f in _facts_from_state(state) if f.category in allow]
    props, stats = user_fact_proposals(home, cfg, facts, today=today, source="backfill")
    # replaces first, then the newest appends
    props.sort(key=lambda p: (p.action != "replace", -(_ts(p.asserted_at))))
    cap = int(cfg["backfill"]["max_proposals"])
    capped = max(0, len(props) - cap)
    props = props[:cap]
    if (cfg.get("user_facts") or {}).get("propose_trims", True):
        props += trim_proposals(home, cfg, today=today, source="backfill")
    dicts = [_with_freshness(p) for p in props]
    report = {"proposals": len(dicts), "capped": capped, "stats": stats,
              "replace": sum(1 for p in props if p.action == "replace"),
              "append": sum(1 for p in props if p.action == "append"),
              "trim": sum(1 for p in props if p.action == "trim"), "staged": False, "samples": dicts}
    if dry_run or not dicts and not _has_backfill_pending(home, cfg):
        return report
    root = data_root(home)
    fd = acquire_lock(root / cfg.get("lock_filename", "dream-cycle.lock"))
    try:
        sub = root / cfg.get("stage_subdir", "dream-proposals")
        new_ids = {d["proposal_id"] for d in dicts}
        seen_elsewhere: Dict[str, str] = {}
        for stage in iter_stage_dirs(sub):  # drop stale, still-undecided backfill proposals
            sp = stage / "summary.json"
            try:
                summ = json.loads(sp.read_text())
            except (OSError, ValueError):
                continue
            dec = effective_decisions(stage)
            keep = []
            for q in summ.get("proposals", []):
                pid = q.get("proposal_id")
                if (q.get("source") == "backfill" and pid not in new_ids
                        and (dec.get(pid) or {}).get("decision") not in _DECIDED):
                    continue
                keep.append(q)
                seen_elsewhere[pid] = stage.name
            if len(keep) != len(summ.get("proposals", [])):
                summ["proposals"] = keep
                summ["undecided"] = [p["proposal_id"] for p in _undecided(stage, keep)]
                sp.write_text(json.dumps(summ, indent=2) + "\n")
        day = today.isoformat()
        stage = sub / day
        stage.mkdir(parents=True, exist_ok=True)
        sp = stage / "summary.json"
        try:
            summ = json.loads(sp.read_text())
        except (OSError, ValueError):
            summ = {"date": day, "generated_at": datetime.now().isoformat(timespec="seconds"),
                    "model_used": False, "proposals": [], "apply_enabled": bool(cfg.get("apply_enabled", False)),
                    "session_costs": {}, "tier_markers": {}, "scanned_files": 0, "overflow": 0,
                    "session_date": day, "session_status": "backfill", "session_detail": "staged by dream-cycle backfill",
                    "user_fact_status": "backfill", "user_fact_detail": "", "nosave": {"honored": True},
                    "review_ledger": "review.jsonl (append-only; decisions by a named actor only)",
                    "suite": "Oneiros Dream Cycle", "tagline": "Your agent sleeps on it."}
        have = {q.get("proposal_id") for q in summ.get("proposals", [])}
        added = [d for d in dicts if d["proposal_id"] not in have and d["proposal_id"] not in seen_elsewhere]
        summ["proposals"] = list(summ.get("proposals", [])) + added
        carried = carry_prior_decisions(stage, summ["proposals"])
        summ["carried_decisions"] = sorted({*summ.get("carried_decisions", []), *[c["proposal_id"] for c in carried]})
        summ["undecided"] = [p["proposal_id"] for p in _undecided(stage, summ["proposals"])]
        summ["backfill"] = {"since": state["since"], "pos_day": _day(state["pos"]["ts"]), "done": state["done"],
                            "staged_at": datetime.now().isoformat(timespec="seconds"), "added": len(added)}
        sp.write_text(json.dumps(summ, indent=2) + "\n")
        report.update(staged=True, stage=day, added=len(added))
    finally:
        release_lock(fd)
    return report


def _has_backfill_pending(home: Path, cfg: Dict[str, Any]) -> bool:
    sub = data_root(home) / cfg.get("stage_subdir", "dream-proposals")
    for stage in iter_stage_dirs(sub):
        try:
            if any(q.get("source") == "backfill" for q in json.loads((stage / "summary.json").read_text()).get("proposals", [])):
                return True
        except (OSError, ValueError):
            continue
    return False


def _ts(iso: Optional[str]) -> float:
    try:
        return datetime.fromisoformat(iso).timestamp() if iso else 0.0
    except ValueError:
        return 0.0


def run_backfill(home: Path, *, since: Optional[date] = None, until: Optional[date] = None,
                 config: Optional[Dict[str, Any]] = None, max_chunks: Optional[int] = None,
                 dry_run: bool = False, restart: bool = False, today: Optional[date] = None,
                 now_fn: Callable[[], datetime] = datetime.now,
                 llama_probe: Callable[[str], Optional[str]] = _llama_busy,
                 process_probe: Callable[[Sequence[str]], Optional[str]] = _process_busy,
                 sleep: Callable[[float], None] = time.sleep, gentle: bool = True) -> Dict[str, Any]:
    """Walk old chats oldest-first, then stage. Returns a JSON-able report. Never applies."""
    home = Path(home)
    cfg = validate_config(config or default_config())
    bf = cfg["backfill"]
    today = today or date.today()
    if not (home / "state.db").is_file():
        return {"ok": False, "status": "no-state-db", "message": f"{home / 'state.db'} not found"}
    state = None if restart else load_state(home)
    if state is not None and since is not None and since.isoformat() != state.get("since"):
        state = None  # a different --since is a new job
    if state is None:
        if since is None:
            return {"ok": False, "status": "need-since", "message": "no backfill in progress; pass --since YYYY-MM-DD"}
        state = _new_state(since, until or today)
    elif until is not None:
        state["until"] = until.isoformat()
        state["done"] = False
    if gentle:
        _go_gentle(int(bf["nice"]))
        _install_term_handler()
    hi_ts = datetime.combine(date.fromisoformat(state["until"]), dtime(23, 59, 59)).timestamp()
    honor = bool(cfg.get("honor_nosave", True))
    status, why, done_chunks = "complete", "", 0
    con = _connect(home)
    try:
        while True:
            if max_chunks is not None and done_chunks >= max_chunks:
                status, why = "paused", f"stopped after {done_chunks} chunk(s) (--max-chunks)"
                break
            if STOP["flag"]:
                status, why = "paused", "terminated (SIGTERM); progress saved"
                break
            why = guard_reason(cfg, now=now_fn(), llama_probe=llama_probe, process_probe=process_probe) or ""
            if why:
                status = "paused"
                break
            rows = _next_chunk(con, state["pos"], hi_ts, int(bf["chunk_rows"]))
            if not rows:
                state["done"] = True
                break
            _process_chunk(home, con, rows, state, honor)
            last = rows[-1]
            state["pos"] = {"ts": last[3], "id": last[0]}
            state["chunks"] += 1
            state["messages_scanned"] += len(rows)
            done_chunks += 1
            if not dry_run:
                _save_state(home, state)
            if bf["pause_s"]:
                sleep(float(bf["pause_s"]))
    finally:
        con.close()
    if not dry_run:
        _save_state(home, state)
    stage = stage_state(home, cfg, state, today=today, dry_run=dry_run)
    return {"ok": True, "status": status, "paused_because": why, "dry_run": dry_run, "since": state["since"],
            "until": state["until"], "position_day": _day(state["pos"]["ts"]), "done": state["done"],
            "chunks": state["chunks"], "chunks_this_run": done_chunks,
            "messages_scanned": state["messages_scanned"], "user_messages_read": state["user_messages"],
            "nosave_skipped": state["nosave_skipped"], "facts_seen": state["facts_seen"],
            "slots_tracked": len(state["slots"]), "superseded_in_walk": state["superseded_in_walk"][-10:],
            "sessions_touched": len(state["sessions"]), "stage": stage, "model_used": False,
            "applied": 0}


def status_report(home: Path) -> Dict[str, Any]:
    st = load_state(home)
    if not st:
        return {"ok": True, "status": "none", "message": "no backfill has run on this profile"}
    return {"ok": True, "status": "complete" if st.get("done") else "in-progress", "since": st["since"],
            "until": st["until"], "position_day": _day(st["pos"]["ts"]), "chunks": st["chunks"],
            "user_messages_read": st["user_messages"], "nosave_skipped": st["nosave_skipped"],
            "slots_tracked": len(st["slots"]), "updated": st.get("updated")}
