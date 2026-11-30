"""v0.8.10: off-the-record skips only what was marked (never a whole long chat),
per-session cursors, newest-evidence-wins supersede, memory trims, and the
resumable stage-only backfill.

Synthetic data only: no real memory text, names or ledgers.
"""
from __future__ import annotations

import json
import sqlite3
import time
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

from dream_cycle import cursor as cur
from dream_cycle.apply import apply_accepted, rollback, sha256
from dream_cycle.backfill import guard_reason, in_quiet_window, load_state, run_backfill
from dream_cycle.config import ConfigError, default_config, validate_config
from dream_cycle.nosave import detect_nosave, is_resume, scan_messages, typed_text
from dream_cycle.propose import propose
from dream_cycle.review import append_review
from dream_cycle.supersede import plan_facts, trim_candidates
from dream_cycle.user_facts import extract_from_text

TODAY = date(2026, 11, 18)


def _ts(y, m, d, h=12, mi=0):
    return time.mktime(datetime(y, m, d, h, mi).timetuple())


def _cfg(**uf):
    cfg = default_config()
    cfg["apply_enabled"] = True
    cfg["memory_globs"] = ["MEMORY.md"]
    cfg["backfill"]["pause_s"] = 0
    cfg["backfill"]["check_busy"] = False
    cfg["backfill"]["quiet_start"] = cfg["backfill"]["quiet_end"] = "03:00"  # a one-minute window
    cfg["user_facts"].update(uf)
    return cfg


def _db(home: Path, rows):
    con = sqlite3.connect(home / "state.db")
    con.execute("CREATE TABLE IF NOT EXISTS messages (id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, "
                "content TEXT, timestamp REAL)")
    for sid, role, content, ts in rows:
        con.execute("INSERT INTO messages (session_id, role, content, timestamp) VALUES (?,?,?,?)",
                    (sid, role, content, ts))
    con.commit()
    con.close()


def _mem(home: Path, name: str, text: str) -> Path:
    p = home / "memories" / name
    p.write_text(text)
    return p


def _noon():  # a time of day outside the one-minute quiet window
    return datetime(2026, 11, 18, 12, 0)


# ------------------------------------------------------------ off the record


def test_pasted_attachment_is_not_a_directive():
    pasted = "@url: \n\n--- Attached Context ---\n\nA README that says: don't save this whole conversation.\n"
    assert detect_nosave(pasted) is None
    assert "README" not in typed_text(pasted)


def test_long_paste_middle_is_ignored_but_head_and_tail_count():
    body = "x " * 2000
    assert detect_nosave("Summarise this.\n" + body + "\nDon't save this whole conversation.\n" + body + "tail") is None
    assert detect_nosave("Don't save this.\n" + body) is not None
    assert detect_nosave(body + "\nPlease don't save this.") is not None


def test_directive_in_one_sitting_does_not_skip_the_months_later_sitting():
    h = 3600
    msgs = [
        {"session_id": "s", "message_id": 1, "role": "user", "content": "Hello, a normal opening.", "timestamp": 1000},
        {"session_id": "s", "message_id": 2, "role": "user", "content": "Don't save this whole conversation.", "timestamp": 1000 + h},
        {"session_id": "s", "message_id": 3, "role": "assistant", "content": "ok", "timestamp": 1000 + h + 5},
        # nine days later, the same long-lived session
        {"session_id": "s", "message_id": 4, "role": "user", "content": "Riley is my sister.", "timestamp": 1000 + 9 * 86400},
        {"session_id": "s", "message_id": 5, "role": "assistant", "content": "noted", "timestamp": 1000 + 9 * 86400 + 5},
    ]
    idx = scan_messages(msgs)
    assert [idx.is_skipped("s", m["message_id"]) for m in msgs] == [True, True, True, False, False]
    assert idx.counts()["sessions_skipped"] == 1


def test_back_on_the_record_ends_the_skip():
    assert is_resume("OK, we're back on the record.")
    assert not is_resume("What does 'back on the record' mean?")
    msgs = [
        {"session_id": "s", "message_id": 1, "role": "user", "content": "Off the record: this whole conversation.", "timestamp": 10},
        {"session_id": "s", "message_id": 2, "role": "user", "content": "Secret thing happened.", "timestamp": 20},
        {"session_id": "s", "message_id": 3, "role": "user", "content": "Back on the record now.", "timestamp": 30},
        {"session_id": "s", "message_id": 4, "role": "user", "content": "Riley is my sister.", "timestamp": 40},
    ]
    idx = scan_messages(msgs)
    assert [idx.is_skipped("s", m["message_id"]) for m in msgs] == [True, True, False, False]


def test_first_message_directive_only_counts_for_the_real_first_message():
    msgs = [{"session_id": "s", "message_id": 50, "role": "user",
             "content": "Don't save this. Riley is my sister.", "timestamp": 10},
            {"session_id": "s", "message_id": 51, "role": "user", "content": "Cam is my brother.", "timestamp": 20}]
    # the window starts mid-session: message 50 is not the chat's opening line, so only its exchange is skipped
    idx = scan_messages(msgs, first_ids={"s": 1})
    assert idx.is_skipped("s", 50) and not idx.is_skipped("s", 51)
    assert idx.counts()["exchanges_skipped"] == 1 and idx.counts()["sessions_skipped"] == 0
    # when it really is the opening line, the opening sitting is skipped
    idx = scan_messages(msgs, first_ids={"s": 50})
    assert idx.is_skipped("s", 50) and idx.is_skipped("s", 51)


def test_a_real_exchange_directive_still_skips_just_that_exchange():
    msgs = [{"session_id": "s", "message_id": 1, "role": "user", "content": "Hi there.", "timestamp": 10},
            {"session_id": "s", "message_id": 2, "role": "user", "content": "Don't save this. Riley is my sister.", "timestamp": 20},
            {"session_id": "s", "message_id": 3, "role": "assistant", "content": "ok", "timestamp": 21},
            {"session_id": "s", "message_id": 4, "role": "user", "content": "Cam is my brother.", "timestamp": 30}]
    idx = scan_messages(msgs)
    assert [idx.is_skipped("s", m["message_id"]) for m in msgs] == [False, True, True, False]


# ------------------------------------------------------------------- cursor


def test_cursor_only_new_and_advance(tmp_path):
    msgs = [{"session_id": "a", "message_id": 5, "timestamp": 1.0}, {"session_id": "a", "message_id": 9, "timestamp": 2.0},
            {"session_id": "b", "message_id": 7, "timestamp": 3.0}]
    c = cur.advance({}, msgs)
    assert c["a"]["last_message_id"] == 9 and c["b"]["last_message_id"] == 7
    cur.save(tmp_path, c)
    again = cur.load(tmp_path)
    new = [{"session_id": "a", "message_id": 9}, {"session_id": "a", "message_id": 10}, {"session_id": "c", "message_id": 1}]
    assert [m["message_id"] for m in cur.only_new(new, again)] == [10, 1]


def test_second_nightly_run_reads_only_new_messages(home):
    _mem(home, "USER.md", "# user\n")
    _db(home, [("s", "user", "Riley is my sister.", _ts(2026, 11, 9))])
    cfg = _cfg()
    r1 = propose(home, config=cfg, run_date=date(2026, 11, 10))
    s1 = json.loads((Path(r1.stage_path) / "summary.json").read_text())
    assert "1 new user msg(s) of 1" in s1["user_fact_detail"]
    assert (home / "plugin-data" / "dream-cycle" / "cursors.json").is_file()
    _db(home, [("s", "user", "Cam is my brother.", _ts(2026, 11, 10))])
    r2 = propose(home, config=cfg, run_date=date(2026, 11, 11))
    s2 = json.loads((Path(r2.stage_path) / "summary.json").read_text())
    assert "1 new user msg(s) of 2" in s2["user_fact_detail"]
    assert [p["values"][0] for p in s2["proposals"] if p.get("kind") == "user_fact"] == ["Cam (brother)"]


def test_cursor_can_be_turned_off(home):
    _mem(home, "USER.md", "# user\n")
    _db(home, [("s", "user", "Riley is my sister.", _ts(2026, 11, 9))])
    cfg = _cfg(use_cursor=False)
    propose(home, config=cfg, run_date=date(2026, 11, 10))
    assert not (home / "plugin-data" / "dream-cycle" / "cursors.json").exists()


def test_every_staged_fact_carries_its_message_time(home):
    _mem(home, "USER.md", "# user\n")
    _db(home, [("s", "user", "Riley is my sister.", _ts(2026, 11, 9, 14, 30))])
    r = propose(home, config=_cfg(), run_date=date(2026, 11, 10))
    p = json.loads((Path(r.stage_path) / "summary.json").read_text())["proposals"][0]
    assert p["asserted_at"] == "2026-11-09T14:30:00"
    assert p["session_evidence"][0]["ts"] == "2026-11-09T14:30:00"


# --------------------------------------------------------------- supersede


def _fact(text, when, **kw):
    fs = extract_from_text(text, ref_date=date(2000, 1, 1), timestamp=when, **kw)
    assert fs, text
    return fs[0]


def test_newer_value_replaces_older_line_and_names_both_dates():
    text = "# user\n# dream-cycle append 2026-10-01 [aaaaaaaaaaaa]\n- PERSON: Alex — sibling\n"
    f = _fact("Alex is my brother.", _ts(2026, 11, 5))
    plan = plan_facts([f], text, today=TODAY)
    assert len(plan.replaces) == 1 and not plan.appends
    fact, old, _ = plan.replaces[0]
    assert old.value == "sibling" and old.as_of == date(2026, 10, 1)
    assert "2026-10-01" in __import__("dream_cycle.supersede", fromlist=["x"]).replace_note(fact, old)


def test_an_old_chat_never_overwrites_a_newer_line():
    text = "# user\n# dream-cycle append 2026-11-10 [aaaaaaaaaaaa]\n- PERSON: Alex — brother\n"
    f = _fact("Alex is my sibling.", _ts(2026, 9, 1))
    plan = plan_facts([f], text, today=TODAY)
    assert not plan.replaces and not plan.appends
    assert plan.counts()["older_than_existing"] == 1


def test_duplicate_expired_and_undated_are_dropped():
    text = "# user\n- PERSON: Alex — brother\n- MEASURE: weight 180 lb\n"
    dup = _fact("Alex is my brother.", _ts(2026, 11, 5))
    past = _fact("I'm taking a trip to Harbor City on Oct 5, 2026.", _ts(2026, 9, 20))
    undated = _fact("My weight is 176 lb.", _ts(2026, 11, 5))
    plan = plan_facts([dup, past, undated], text, today=TODAY)
    assert plan.counts() == {"append": 0, "replace": 0, "duplicate": 1, "expired": 1, "existing_undated": 1}


def test_within_a_batch_the_newest_message_wins_a_slot():
    old = _fact("Alex is my sibling.", _ts(2026, 10, 1))
    new = _fact("Alex is my brother.", _ts(2026, 11, 1))
    plan = plan_facts([new, old], "# user\n", today=TODAY)
    assert [f.value for f in plan.appends] == ["brother"]
    assert plan.counts()["superseded_in_batch"] == 1


def test_a_changed_trip_date_replaces_the_old_trip_line():
    text = ("# dream-cycle append 2026-11-01 [bbbbbbbbbbbb]\n"
            "STATUS: trip to Harbor City on 2026-12-05 (revisit after 2026-12-06)\n")
    f = _fact("I'm taking a trip to Harbor City on Dec 12, 2026.", _ts(2026, 11, 10))
    plan = plan_facts([f], text, today=TODAY)
    assert len(plan.replaces) == 1 and plan.replaces[0][1].value == "2026-12-05"


def test_weight_is_opt_in_and_supersedes():
    assert "MEASURE" not in default_config()["user_facts"]["categories"]
    validate_config({**default_config(), "user_facts": {**default_config()["user_facts"], "categories": ["MEASURE"]}})
    text = "# user\n# dream-cycle append 2026-10-01 [cccccccccccc]\n- MEASURE: weight 190 lb\n"
    f = _fact("I weigh 184 lbs these days.", _ts(2026, 11, 5))
    plan = plan_facts([f], text, today=TODAY)
    assert len(plan.replaces) == 1


def _stage_replace(home, text, fact_text, when, pid="d1d1d1d1d1d1"):
    from dream_cycle.propose import user_fact_proposals, _with_freshness
    target = _mem(home, "USER.md", text)
    props, _ = user_fact_proposals(home, _cfg(), [_fact(fact_text, when)], today=TODAY)
    assert [p.action for p in props] == ["replace"]
    d = _with_freshness(props[0])
    stage = home / "plugin-data" / "dream-cycle" / "dream-proposals" / "2026-11-18"
    stage.mkdir(parents=True)
    (stage / "summary.json").write_text(json.dumps({"date": "2026-11-18", "proposals": [d]}))
    append_review(stage, d["proposal_id"], "accept", "tester", keep=d["values"][0])
    return target, d


def test_replace_applies_with_a_note_and_rolls_back(home):
    text = "# user\n\n# dream-cycle append 2026-10-01 [aaaaaaaaaaaa]\n- PERSON: Alex — sibling\n- other line\n"
    target, d = _stage_replace(home, text, "Alex is my brother.", _ts(2026, 11, 5))
    dry = apply_accepted(home, config=_cfg(), dry_run=True)
    assert dry[0]["ok"] and target.read_text() == text
    out = apply_accepted(home, config=_cfg())
    assert out[0]["status"] == "applied", out
    new = target.read_text()
    assert "- PERSON: Alex — brother" in new and "- PERSON: Alex — sibling" not in new
    assert "was sibling (2026-10-01)" in new and "- other line" in new
    rb = rollback(home, out[0]["receipt_id"], actor="tester")
    assert rb.ok and target.read_text() == text


def test_replace_is_refused_when_the_old_line_changed(home):
    text = "# user\n# dream-cycle append 2026-10-01 [aaaaaaaaaaaa]\n- PERSON: Alex — sibling\n"
    target, d = _stage_replace(home, text, "Alex is my brother.", _ts(2026, 11, 5))
    target.write_text("# user\n# dream-cycle append 2026-10-01 [aaaaaaaaaaaa]\n- PERSON: Alex — cousin\n")
    out = apply_accepted(home, config=_cfg())
    assert out[0]["status"] == "refused" and "gone or changed" in out[0]["message"]


def test_replace_drops_the_note_when_it_would_blow_the_limit(home):
    text = "# user\n\n# dream-cycle append 2026-10-01 [aaaaaaaaaaaa]\n- PERSON: Alex — sibling\n"
    target, d = _stage_replace(home, text, "Alex is my grandmother.", _ts(2026, 11, 5))
    cfg = _cfg()
    cfg["apply_max_chars"] = len(text) + 2  # room for the longer word, not for a note
    out = apply_accepted(home, config=cfg)
    assert out[0]["status"] == "applied", out
    assert "dream-cycle replace" not in target.read_text()


# ------------------------------------------------------------------- trims

OVER = ("## Oneiros rules\n§\nkeep this long hand-written entry about the stack\n§\n"
        "SUPERSEDED 2026-11-04: aaa → bbb, because live process\n"
        "\n# dream-cycle append 2026-11-10 [c68891000e32]\nSTATUS: Harbor interview on 2026-11-10 (revisit after 2026-11-11)\n"
        "§\nSUPERSEDED 2026-11-04: aaa → bbb, because live process\n")


def test_trim_candidates_find_expired_and_duplicate_lines():
    cands = trim_candidates(OVER, today=TODAY)
    reasons = " | ".join(c["reason"] for c in cands)
    assert "expired 2026-11-11" in reasons and "duplicate of line" in reasons
    # the expired candidate takes its header with it
    exp = next(c for c in cands if c["reason"].startswith("expired"))
    assert any(w["line"].startswith("# dream-cycle append") for w in exp["lines"])


def test_trim_is_proposed_when_over_limit_and_never_written_by_propose(home):
    mem = _mem(home, "MEMORY.md", OVER)
    cfg = _cfg()
    cfg["apply_max_chars"] = len(OVER) - 40
    cfg["user_facts"]["enabled"] = True
    r = propose(home, config=cfg, run_date=date(2026, 11, 18))
    props = json.loads((Path(r.stage_path) / "summary.json").read_text())["proposals"]
    trims = [p for p in props if p.get("action") == "trim"]
    assert trims and all(p["kind"] == "memory_trim" for p in trims)
    assert mem.read_text() == OVER  # proposing never edits MEMORY.md


def test_under_the_limit_only_our_own_expired_lines_are_proposed(home):
    _mem(home, "MEMORY.md", OVER)
    cfg = _cfg()
    cfg["apply_max_chars"] = len(OVER) + 100
    r = propose(home, config=cfg, run_date=date(2026, 11, 18))
    props = json.loads((Path(r.stage_path) / "summary.json").read_text())["proposals"]
    trims = [p for p in props if p.get("action") == "trim"]
    assert len(trims) == 1 and trims[0]["trim"]["kind"] == "expired"  # the duplicate stays: nothing is over limit


def test_accepted_trim_shrinks_the_file_and_rolls_back(home):
    mem = _mem(home, "MEMORY.md", OVER)
    cfg = _cfg()
    cfg["apply_max_chars"] = len(OVER) - 40
    r = propose(home, config=cfg, run_date=date(2026, 11, 18))
    stage = Path(r.stage_path)
    props = [p for p in json.loads((stage / "summary.json").read_text())["proposals"] if p.get("action") == "trim"]
    for p in props:
        append_review(stage, p["proposal_id"], "accept", "tester", keep=p["values"][0])
    out = apply_accepted(home, config=cfg)
    assert all(o["status"] == "applied" for o in out), out
    new = mem.read_text()
    assert len(new) < len(OVER) and "keep this long hand-written entry" in new
    assert "Harbor interview" not in new and new.count("SUPERSEDED 2026-11-04: aaa → bbb") == 1
    for o in reversed(out):
        assert rollback(home, o["receipt_id"], actor="tester").ok
    assert mem.read_text() == OVER


# ---------------------------------------------------------------- backfill


def test_quiet_window_and_guards():
    assert in_quiet_window(datetime(2026, 11, 18, 2, 0), "01:30", "03:30")
    assert in_quiet_window(datetime(2026, 11, 18, 1, 30), "01:30", "03:30")
    assert not in_quiet_window(datetime(2026, 11, 18, 3, 31), "01:30", "03:30")
    assert in_quiet_window(datetime(2026, 11, 18, 23, 30), "23:00", "01:00")
    cfg = validate_config(default_config())
    assert "quiet window" in guard_reason(cfg, now=datetime(2026, 11, 18, 2, 0))
    assert guard_reason(cfg, now=_noon(), llama_probe=lambda u: None, process_probe=lambda p: None) is None
    cfg["backfill"]["llama_url"] = "http://127.0.0.1:8080"
    assert "local inference server" in guard_reason(cfg, now=_noon(), llama_probe=lambda u: "local inference server is processing a request",
                                       process_probe=lambda p: None)
    assert "render" in guard_reason(cfg, now=_noon(), llama_probe=lambda u: None,
                                    process_probe=lambda p: "a render job is running (x)")


def test_backfill_public_defaults_are_generic():
    bf = validate_config(default_config())["backfill"]
    assert bf["llama_url"] == ""
    assert bf["busy_process_patterns"] == []


def test_backfill_config_is_validated():
    for bad in ({"quiet_start": "25:00"}, {"llama_url": "http://example.com"}, {"busy_process_patterns": ["("]}):
        cfg = default_config()
        cfg["backfill"] = {**cfg["backfill"], **bad}
        with pytest.raises(ConfigError):
            validate_config(cfg)


def _bf(home, **kw):
    kw.setdefault("config", _cfg())
    kw.setdefault("today", TODAY)
    kw.setdefault("now_fn", _noon)
    kw.setdefault("sleep", lambda s: None)
    kw.setdefault("gentle", False)
    kw.setdefault("llama_probe", lambda u: None)
    kw.setdefault("process_probe", lambda p: None)
    return run_backfill(home, **kw)


def test_backfill_will_not_run_in_the_quiet_window_or_while_busy(home):
    _mem(home, "USER.md", "# user\n")
    _db(home, [("s", "user", "Alex is my sibling.", _ts(2026, 10, 1))])
    cfg = _cfg()
    cfg["backfill"]["quiet_start"], cfg["backfill"]["quiet_end"] = "01:30", "03:30"
    r = _bf(home, since=date(2026, 9, 1), config=cfg, now_fn=lambda: datetime(2026, 11, 18, 2, 0))
    assert r["status"] == "paused" and "quiet window" in r["paused_because"] and r["chunks"] == 0
    cfg["backfill"]["check_busy"] = True
    cfg["backfill"]["llama_url"] = "http://127.0.0.1:8080"
    r = _bf(home, since=date(2026, 9, 1), config=cfg, llama_probe=lambda u: "local inference server is processing a request")
    assert r["status"] == "paused" and "local inference server" in r["paused_because"] and r["chunks"] == 0
    r = _bf(home, since=date(2026, 9, 1), config=cfg)
    assert r["status"] == "complete" and r["chunks"] == 1


def test_backfill_walks_oldest_first_and_never_lets_an_old_chat_beat_a_newer_fact(home):
    user = _mem(home, "USER.md", "# user\n# dream-cycle append 2026-11-10 [aaaaaaaaaaaa]\n- PERSON: Alex — brother\n")
    before = user.read_text()
    _db(home, [
        ("old", "user", "Alex is my sibling.", _ts(2026, 9, 1)),            # older than the line on file: dropped
        ("old", "user", "Riley is my sister.", _ts(2026, 9, 2)),
        ("new", "user", "Riley is my cousin.", _ts(2026, 10, 20)),          # newer chat: wins the Riley slot
        ("new", "user", "Cam is my brother.", _ts(2026, 10, 21)),
    ])
    r = _bf(home, since=date(2026, 8, 1))
    assert r["status"] == "complete" and r["applied"] == 0
    assert user.read_text() == before  # staged only
    assert r["superseded_in_walk"][0]["old_value"] == "sister" and r["superseded_in_walk"][0]["new_value"] == "cousin"
    stage = Path(home / "plugin-data/dream-cycle/dream-proposals/2026-11-18/summary.json")
    props = json.loads(stage.read_text())["proposals"]
    lines = sorted(p["proposed_line"] for p in props)
    assert lines == ["- PERSON: Cam — brother", "- PERSON: Riley — cousin"]
    assert all(p["source"] == "backfill" and p["asserted_at"] for p in props)


def test_backfill_proposes_a_replace_for_a_stale_line(home):
    _mem(home, "USER.md", "# user\n# dream-cycle append 2026-09-30 [aaaaaaaaaaaa]\n- PERSON: Alex — sibling\n")
    _db(home, [("s", "user", "Alex is my brother.", _ts(2026, 10, 15))])
    r = _bf(home, since=date(2026, 10, 1))
    assert r["stage"]["replace"] == 1
    p = json.loads((home / "plugin-data/dream-cycle/dream-proposals/2026-11-18/summary.json").read_text())["proposals"][0]
    assert p["action"] == "replace" and p["replaces"]["old_value"] == "sibling" and p["replaces"]["old_as_of"] == "2026-09-30"
    assert "2026-10-15" in p["note"] and "2026-09-30" in p["note"]


def test_backfill_is_resumable_by_position(home):
    _mem(home, "USER.md", "# user\n")
    _db(home, [("s", "user", "Alex is my sibling.", _ts(2026, 10, 1)),
               ("s", "user", "Alex is my brother.", _ts(2026, 10, 5)),
               ("s", "user", "Riley is my sister.", _ts(2026, 10, 9))])
    r1 = _bf(home, since=date(2026, 9, 1), max_chunks=1)
    assert r1["status"] == "paused" and r1["chunks"] == 1 and not r1["done"]
    assert load_state(home)["pos"]["ts"] == _ts(2026, 10, 1)
    r2 = _bf(home, since=date(2026, 9, 1))  # same --since resumes
    assert r2["status"] == "complete" and r2["done"] and r2["chunks"] == 3
    r3 = _bf(home)  # no flags: nothing left, still fine
    assert r3["chunks_this_run"] == 0
    r4 = _bf(home, since=date(2026, 9, 1), restart=True)
    assert r4["chunks"] == 3


def test_backfill_honors_off_the_record_only_for_the_marked_sitting(home):
    _mem(home, "USER.md", "# user\n")
    d = 86400
    t = _ts(2026, 10, 1)
    _db(home, [("s", "user", "Please don't save this whole conversation.", t),
               ("s", "user", "Alex is my sibling.", t + 600),                       # same sitting: skipped
               ("s", "user", "Riley is my sister.", t + 20 * d)])                   # three weeks later: read
    r = _bf(home, since=date(2026, 9, 1))
    assert r["nosave_skipped"] >= 2
    lines = [p["proposed_line"] for p in json.loads(
        (home / "plugin-data/dream-cycle/dream-proposals/2026-11-18/summary.json").read_text())["proposals"]]
    assert lines == ["- PERSON: Riley — sister"]


def test_backfill_reads_duplicate_rows_once_and_dry_run_writes_nothing(home):
    _mem(home, "USER.md", "# user\n")
    ts = _ts(2026, 10, 1)
    _db(home, [("s", "user", "Alex is my sibling.", ts), ("s", "user", "Alex is my sibling.", ts)])
    r = _bf(home, since=date(2026, 9, 1), dry_run=True)
    assert r["user_messages_read"] == 1 and r["stage"]["append"] == 1 and not r["stage"]["staged"]
    assert load_state(home) is None
    assert not (home / "plugin-data/dream-cycle/dream-proposals").exists()


def test_a_rerun_replaces_undecided_backfill_proposals_that_lost_to_newer_evidence(home):
    _mem(home, "USER.md", "# user\n")
    _db(home, [("s", "user", "Alex is my sibling.", _ts(2026, 10, 1))])
    _bf(home, since=date(2026, 9, 1))
    sp = home / "plugin-data/dream-cycle/dream-proposals/2026-11-18/summary.json"
    assert [p["proposed_line"] for p in json.loads(sp.read_text())["proposals"]] == ["- PERSON: Alex — sibling"]
    _db(home, [("s", "user", "Alex is my brother.", _ts(2026, 10, 20))])
    _bf(home, since=date(2026, 9, 1), restart=True)
    assert [p["proposed_line"] for p in json.loads(sp.read_text())["proposals"]] == ["- PERSON: Alex — brother"]


def test_same_day_nightly_rerun_keeps_backfill_proposals(home):
    _mem(home, "USER.md", "# user\n")
    _db(home, [("s", "user", "Alex is my sibling.", _ts(2026, 10, 1))])
    _bf(home, since=date(2026, 9, 1))
    r = propose(home, config=_cfg(), run_date=TODAY)
    props = json.loads((Path(r.stage_path) / "summary.json").read_text())["proposals"]
    assert any(p.get("source") == "backfill" for p in props)


def test_cli_exposes_backfill_but_the_chat_tools_do_not():
    import argparse
    import importlib.util
    spec = importlib.util.spec_from_file_location("dc_plugin_init", Path(__file__).resolve().parents[1] / "__init__.py",
                                                  submodule_search_locations=[str(Path(__file__).resolve().parents[1])])
    import sys
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    parser = argparse.ArgumentParser()
    mod._setup_cli(parser)
    ns = parser.parse_args(["backfill", "--since", "2026-08-01", "--dry-run", "--max-chunks", "2"])
    assert ns.dc_cmd == "backfill" and ns.dry_run and ns.max_chunks == 2
    assert "backfill" not in (Path(__file__).resolve().parents[1] / "plugin.yaml").read_text().split("provides_tools:")[1].split("provides_hooks:")[0]


def test_dashboard_script_renders_replace_and_trim_cards():
    js = (Path(__file__).resolve().parents[1] / "dashboard" / "dist" / "index.js").read_text()
    assert 'p.action === "replace"' in js and 'p.action === "trim"' in js and "oneiros-supersede" in js
    assert "v0.8.11" in js.splitlines()[0]


def test_pasted_page_is_not_mined_for_facts():
    page = ("Please review this.\n\n--- Attached Context ---\n\nExample: Alex is my sibling. "
            "I live in Harbor City. I'm taking a trip to Reno on Dec 5, 2030.\n")
    assert extract_from_text(page, ref_date=date(2000, 1, 1), timestamp=_ts(2026, 11, 5)) == []
    long_paste = "Look: " + ("lorem ipsum " * 600) + "Alex is my sibling." + (" dolor sit" * 600)
    assert extract_from_text(long_paste, ref_date=date(2000, 1, 1), timestamp=_ts(2026, 11, 5)) == []
    typed = extract_from_text("Alex is my sibling.\n\n--- Attached Context ---\nCam is my brother.",
                              ref_date=date(2000, 1, 1), timestamp=_ts(2026, 11, 5))
    assert [f.slot for f in typed] == ["person:alex"]


def test_sigterm_flag_saves_progress_stages_and_stops(home):
    from dream_cycle import backfill as bf
    _mem(home, "USER.md", "# user\n")
    _db(home, [("s", "user", "Alex is my sibling.", _ts(2026, 10, 1)),
               ("s", "user", "Riley is my sister.", _ts(2026, 10, 9))])
    real = bf._next_chunk
    calls = {"n": 0}

    def once_then_term(*a, **k):
        calls["n"] += 1
        if calls["n"] == 1:
            bf.STOP["flag"] = True  # what the SIGTERM handler does
        return real(*a, **k)
    bf._next_chunk = once_then_term
    try:
        r = _bf(home, since=date(2026, 9, 1))
    finally:
        bf._next_chunk = real
        bf.STOP["flag"] = False
    assert r["status"] == "paused" and "terminated" in r["paused_because"] and r["chunks"] == 1
    assert r["stage"]["staged"] and r["stage"]["append"] == 1  # what was read is staged, not lost
    assert load_state(home)["pos"]["ts"] == _ts(2026, 10, 1)


@pytest.mark.parametrize("url", [
    "http://127.0.0.1:8080", "http://localhost:8080/v1", "http://127.0.0.2:9000", "http://[::1]:8080",
    "http://LOCALHOST:8080",
])
def test_llama_url_accepts_loopback_hosts(url):
    from dream_cycle.config import _is_loopback_http_url
    assert _is_loopback_http_url(url)


@pytest.mark.parametrize("url", [
    "http://localhost.evil.example:8080", "http://127.0.0.1.evil.example", "http://localhostx:8080",
    "http://user@localhost:8080", "https://localhost:8080", "http://example.com", "http://10.0.0.5:8080",
    "http://localhost:99999", "localhost:8080",
])
def test_llama_url_rejects_lookalike_hosts(url):
    from dream_cycle.config import _is_loopback_http_url
    assert not _is_loopback_http_url(url)


@pytest.mark.parametrize("url", ["http://localhost.evil.example:8080", "http://127.0.0.1.evil.example",
                                 "http://localhostx:8080", "http://user@localhost:8080"])
def test_backfill_llama_url_lookalike_hosts_are_refused(url):
    cfg = default_config()
    cfg["backfill"] = {**cfg["backfill"], "llama_url": url}
    with pytest.raises(ConfigError):
        validate_config(cfg)


def test_backfill_llama_url_loopback_is_kept():
    cfg = default_config()
    cfg["backfill"] = {**cfg["backfill"], "llama_url": "http://localhost:8080/v1"}
    assert validate_config(cfg)["backfill"]["llama_url"] == "http://localhost:8080/v1"
