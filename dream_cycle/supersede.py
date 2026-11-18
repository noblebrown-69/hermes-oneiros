"""Newest evidence wins (v0.8.10): supersede, dedupe, expiry and memory trims.

Pure functions, no model calls. Everything here only *plans*; nothing writes a
memory file. A plan becomes a staged proposal that a person accepts, and the
gated ``apply`` writes it with a snapshot and a receipt.

A user fact has a *slot* (what it is about: ``person:alex``, ``event:trip to
reno``, ``status:job-search``, ``measure:weight``) and a *value*. For one slot:

  * same value already in the file            -> duplicate, dropped
  * different value, the chat is newer        -> ``replace`` the old line
  * different value, the chat is older        -> dropped (an old chat never
                                                 overwrites a newer fact)
  * existing line has no date we can trust    -> dropped, counted for review
  * the fact's own date has already passed    -> expired, dropped
  * several values in one batch               -> the newest message wins
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from .user_facts import UserFact, already_in_text, slot_and_value

_HEADER = re.compile(r"^#\s*dream-cycle\s+(?:append|replace)\s+(\d{4}-\d{2}-\d{2})\b.*?\[([0-9a-f]{8,16})\]\s*$")
_PERSON = re.compile(r"^(?:-\s*)?PERSON:\s*(.+?)\s+—\s+(.+?)\s*$")
_EVENT = re.compile(
    r"^(?:-\s*)?STATUS:\s*(?P<what>.+?)\s+on\s+(?P<day>\d{4}-\d{2}-\d{2})"
    r"\s*\(revisit after (?P<exp>\d{4}-\d{2}-\d{2})\)\s*$"
)
_MEASURE = re.compile(r"^(?:-\s*)?MEASURE:\s*weight\s+(.+?)\s*$")
_STATUS = re.compile(r"^(?:-\s*)?STATUS:\s*(.+?)\s*$")
_ANY_DATE = re.compile(r"\b(20\d{2}-\d{2}-\d{2})\b")
_REVISIT = re.compile(r"\(revisit after (\d{4}-\d{2}-\d{2})\)")


def _d(s: Optional[str]) -> Optional[date]:
    try:
        return date.fromisoformat(s[:10]) if s else None
    except ValueError:
        return None


@dataclass
class Existing:
    line_no: int
    line: str
    slot: str = ""
    value: str = ""
    as_of: Optional[date] = None
    as_of_kind: str = ""  # "asserted" (a chat date) | "applied" (the day we appended it) | ""
    expires: Optional[date] = None
    pid: Optional[str] = None
    header_no: Optional[int] = None  # the "# dream-cycle append …" line above, if any


def proposal_index(proposals_root: Path) -> Dict[str, Dict[str, Any]]:
    """pid -> {slot, value, asserted_at} for every staged user-fact proposal."""
    out: Dict[str, Dict[str, Any]] = {}
    root = Path(proposals_root)
    if not root.is_dir():
        return out
    for stage in sorted(p for p in root.iterdir() if p.is_dir()):
        try:
            summ = json.loads((stage / "summary.json").read_text())
        except (OSError, ValueError):
            continue
        for p in summ.get("proposals", []):
            if p.get("kind") != "user_fact" or not p.get("proposal_id"):
                continue
            ev = (p.get("session_evidence") or [{}])[0] or {}
            slot, value = p.get("slot") or "", p.get("value") or ""
            if not slot:
                slot, value = slot_and_value(str(p.get("category") or ""), "", str((p.get("values") or [""])[0]))
            out[p["proposal_id"]] = {"slot": slot, "value": value,
                                     "asserted_at": p.get("asserted_at") or ev.get("ts") or ""}
    return out


def parse_existing(text: str, index: Optional[Dict[str, Dict[str, Any]]] = None) -> List[Existing]:
    """Every line of a memory file that we can tie to a slot."""
    index = index or {}
    lines = text.splitlines()
    out: List[Existing] = []
    for i, raw in enumerate(lines):
        line = raw.strip()
        if not line or line.startswith("#") or line == "§":
            continue
        ex = Existing(line_no=i + 1, line=raw)
        if i > 0:
            hm = _HEADER.match(lines[i - 1].strip())
            if hm:
                ex.pid, ex.header_no = hm.group(2), i  # header is line i (1-based)
                ex.as_of, ex.as_of_kind = _d(hm.group(1)), "applied"
        m = _PERSON.match(line)
        e = _EVENT.match(line)
        w = _MEASURE.match(line)
        if m:
            ex.slot, ex.value = f"person:{m.group(1).lower()}", m.group(2).lower()
        elif e:
            ex.slot, ex.value = f"event:{e.group('what').lower().strip()}", e.group("day")
            ex.expires = _d(e.group("exp"))
        elif w:
            ex.slot, ex.value = "measure:weight", f"weight {w.group(1)}"
        else:
            sm = _STATUS.match(line)
            lm = re.match(r"(?i)^(lives in|works at)\s+(.+)$", sm.group(1)) if sm else None
            if lm:
                ex.slot = "status:location" if lm.group(1).lower().startswith("lives") else "status:employer"
                ex.value = lm.group(2)
            elif sm and re.search(r"(?i)\bsearching\b", sm.group(1)):
                ex.slot, ex.value = "status:job-search", sm.group(1)
            elif ex.pid and ex.pid in index and index[ex.pid].get("slot"):
                ex.slot, ex.value = index[ex.pid]["slot"], index[ex.pid].get("value") or ""
        if ex.pid and ex.pid in index:
            when = _d(index[ex.pid].get("asserted_at"))
            if when:
                ex.as_of, ex.as_of_kind = when, "asserted"
        if not ex.expires:
            rm = _REVISIT.search(line)
            ex.expires = _d(rm.group(1)) if rm else None
        if ex.slot or ex.expires or ex.pid:
            out.append(ex)
    return out


def _same(a: str, b: str) -> bool:
    return re.sub(r"\W+", " ", a or "").strip().lower() == re.sub(r"\W+", " ", b or "").strip().lower()


@dataclass
class Plan:
    appends: List[UserFact] = field(default_factory=list)
    replaces: List[Tuple[UserFact, Existing, str]] = field(default_factory=list)  # (fact, old line, reason)
    skipped: List[Tuple[UserFact, str]] = field(default_factory=list)  # (fact, reason code)

    def counts(self) -> Dict[str, int]:
        out = {"append": len(self.appends), "replace": len(self.replaces)}
        for _f, why in self.skipped:
            out[why] = out.get(why, 0) + 1
        return out


def newest_per_slot(facts: Sequence[UserFact]) -> Tuple[List[UserFact], List[Tuple[UserFact, str]]]:
    """Within one batch the newest message wins a slot; older different values are dropped."""
    keep: Dict[str, UserFact] = {}
    out: List[UserFact] = []
    dropped: List[Tuple[UserFact, str]] = []
    for f in sorted(facts, key=lambda x: (x.sort_ts or 0.0, x.message_id or 0)):
        if not f.slot:
            out.append(f)
            continue
        prev = keep.get(f.slot)
        if prev is not None:
            dropped.append((prev, "superseded_in_batch" if not _same(prev.value, f.value) else "duplicate_in_batch"))
            out.remove(prev)
        keep[f.slot] = f
        out.append(f)
    return out, dropped


def plan_facts(facts: Sequence[UserFact], text: str, *, today: date,
               index: Optional[Dict[str, Dict[str, Any]]] = None,
               supersede: bool = True) -> Plan:
    """Decide, per fact, append / replace / drop against the target file's text."""
    plan = Plan()
    winners, dropped = newest_per_slot(facts)
    plan.skipped.extend(dropped)
    existing = parse_existing(text, index)
    by_slot: Dict[str, List[Existing]] = {}
    for ex in existing:
        if ex.slot:
            by_slot.setdefault(ex.slot, []).append(ex)
    claimed: set = set()
    for f in winners:
        if f.expires and _d(f.expires) and _d(f.expires) < today:
            plan.skipped.append((f, "expired"))
            continue
        olds = [e for e in by_slot.get(f.slot, [])] if f.slot else []
        if any(_same(e.value, f.value) for e in olds):
            plan.skipped.append((f, "duplicate"))
            continue
        if olds and supersede:
            old = max(olds, key=lambda e: (e.as_of or date.min, e.line_no))
            if old.line_no in claimed:
                plan.skipped.append((f, "slot_already_replaced"))
                continue
            new_day = _d(f.asserted_day)
            if old.as_of is None or new_day is None:
                plan.skipped.append((f, "existing_undated"))
                continue
            newer = new_day > old.as_of if old.as_of_kind == "applied" else new_day >= old.as_of
            if not newer:
                plan.skipped.append((f, "older_than_existing"))
                continue
            claimed.add(old.line_no)
            plan.replaces.append((f, old, "newer"))
            continue
        if olds and not supersede:
            plan.skipped.append((f, "conflict_not_superseded"))
            continue
        if already_in_text(f, text):
            plan.skipped.append((f, "duplicate"))
            continue
        plan.appends.append(f)
    return plan


def replace_note(f: UserFact, old: Existing) -> str:
    was = old.line.strip().lstrip("- ").strip()
    when_old = old.as_of.isoformat() if old.as_of else "undated"
    return (f"supersedes «{was}» (as of {when_old}) with «{f.proposed_line.lstrip('- ').strip()}» "
            f"(said {f.asserted_day or 'unknown'}) — newest evidence wins"
            + (f" — «{f.quote}»" if f.quote else ""))


def replace_meta(f: UserFact, old: Existing) -> Dict[str, Any]:
    return {"line_no": old.line_no, "line": old.line, "header_no": old.header_no,
            "old_value": old.value, "old_as_of": old.as_of.isoformat() if old.as_of else None,
            "new_value": f.value, "new_asserted_at": f.asserted_at, "slot": f.slot}


# --- memory trims (propose only) -------------------------------------------

def trim_candidates(text: str, *, today: date, index: Optional[Dict[str, Dict[str, Any]]] = None) -> List[Dict[str, Any]]:
    """Safe, mechanical trims: expired dated lines and exact duplicate lines.

    Each candidate: {"reason", "lines": [{"line_no","line"}], "chars": n}. Judgment
    calls (what is stale prose?) are left to the person; nothing is deleted here.
    """
    lines = text.splitlines()
    cands: List[Dict[str, Any]] = []
    taken: set = set()

    def _entry(i: int, with_header: bool = True) -> List[int]:
        idxs = [i]
        if with_header and i > 0 and _HEADER.match(lines[i - 1].strip()):
            idxs.insert(0, i - 1)
        # a one-line entry between § separators drops one separator with it
        before = i - 1 if not (with_header and i > 0 and _HEADER.match(lines[i - 1].strip())) else i - 2
        after = i + 1
        if after < len(lines) and lines[after].strip() == "§" and (before < 0 or lines[before].strip() in ("§", "")):
            idxs.append(after)
        elif before >= 0 and lines[before].strip() == "§" and (after >= len(lines) or not lines[after].strip()):
            idxs.insert(0, before)
        return idxs

    def _cand(reason: str, idxs: List[int]) -> None:
        idxs = [k for k in idxs if k not in taken]
        if not idxs:
            return
        taken.update(idxs)
        chars = sum(len(lines[k]) + 1 for k in idxs)
        cands.append({"reason": reason, "chars": chars,
                      "lines": [{"line_no": k + 1, "line": lines[k]} for k in sorted(idxs)]})

    for ex in parse_existing(text, index):
        if ex.expires and ex.expires < today:
            _cand(f"expired {ex.expires.isoformat()}: {ex.line.strip()[:70]}", _entry(ex.line_no - 1))
    seen: Dict[str, int] = {}
    for i, raw in enumerate(lines):
        key = raw.strip()
        if len(key) < 24 or key.startswith("#") or key == "§":
            continue
        if key in seen:
            _cand(f"duplicate of line {seen[key] + 1}: {key[:70]}", _entry(i, with_header=False))
        else:
            seen[key] = i
    return cands
