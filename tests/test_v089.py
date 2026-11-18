"""v0.8.9: apply honors the night and profile in view, append proposals only
refuse on a real conflict, a refused apply never flips an accept back to
pending, reminder count and link agree, and GET /proposals never writes.

Synthetic data only: no real memory text, names or ledgers.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from dream_cycle.apply import (accepted_nights, apply_accepted, apply_accepted_all_nights,
                               sha256, stale_reason)
from dream_cycle.config import default_config
from dream_cycle.remind import format_reminder, review_snapshot
from dream_cycle.review import (append_event, append_review, effective_across,
                                effective_decisions, read_reviews, undecided)

from test_dashboard_api import _load_api, profile  # noqa: F401  (fixture)

NOW = datetime(2026, 11, 18, 12, 0, tzinfo=timezone.utc)


def _cfg():
    cfg = default_config()
    cfg["apply_enabled"] = True
    cfg["user_facts"]["enabled"] = False
    cfg["memory_globs"] = ["MEMORY.md"]
    return cfg


def _data(home: Path) -> Path:
    d = home / "plugin-data" / "dream-cycle"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _prop(home: Path, pid: str, fact: str, *, name="USER.md", lines=None, text=None) -> dict:
    target = home / "memories" / name
    target.parent.mkdir(parents=True, exist_ok=True)
    if text is not None:
        target.write_text(text)
    elif not target.exists():
        target.write_text("# notes\n")
    return {
        "proposal_id": pid, "label": "person", "values": [fact], "file": str(target),
        "line_nos": [], "kind": "user_fact", "category": "PERSON", "action": "append",
        "proposed_line": f"- {fact}", "file_sha256": sha256(target.read_text()),
        "lines": lines or {},
    }


def _night(home: Path, day: str, props=(), rows=()) -> Path:
    stage = _data(home) / "dream-proposals" / day
    stage.mkdir(parents=True, exist_ok=True)
    (stage / "summary.json").write_text(json.dumps({"date": day, "proposals": list(props)}))
    ledger = stage / "review.jsonl"
    ledger.write_text("".join(json.dumps(r) + "\n" for r in rows))
    return stage


def _accept(pid: str, keep: str, ts="2026-11-18T08:00:00-07:00") -> dict:
    return {"proposal_id": pid, "decision": "accept", "actor": "dashboard:tester", "keep": keep,
            "evidence": "", "note": "", "ts": ts}


def _refused(pid: str, reason: str, ts="2026-11-18T08:01:00-07:00") -> dict:
    return {"proposal_id": pid, "decision": "apply-refused", "actor": "dashboard:tester",
            "evidence": reason, "reason": reason, "ts": ts}


# ---------------------------------------------------------------- gap 2


def test_append_is_not_stale_after_an_unrelated_edit(home):
    p = _prop(home, "aaaaaaaa0001", "example person A")
    _night(home, "2026-11-10", [p], [_accept("aaaaaaaa0001", "example person A")])
    # Something else edits the same file after propose.
    target = Path(p["file"])
    target.write_text(target.read_text() + "- an unrelated later line\n")
    assert sha256(target.read_text()) != p["file_sha256"]
    assert stale_reason(p, target.read_text()) is None

    out = apply_accepted(home, config=_cfg(), day="2026-11-10", actor="t")
    assert [r["status"] for r in out] == ["applied"], out
    text = target.read_text()
    assert "- example person A" in text and "- an unrelated later line" in text


def test_append_with_a_changed_anchor_line_is_still_refused(home):
    p = _prop(home, "aaaaaaaa0002", "example person B", text="anchor line one\nsecond\n",
              lines={"1": "anchor line one"})
    _night(home, "2026-11-10", [p], [_accept("aaaaaaaa0002", "example person B")])
    target = Path(p["file"])
    target.write_text("anchor line CHANGED\nsecond\n")
    before = target.read_text()
    out = apply_accepted(home, config=_cfg(), day="2026-11-10", actor="t")
    assert out[0]["status"] == "refused" and "line 1 changed" in out[0]["message"]
    assert target.read_text() == before


def test_append_duplicate_is_refused_and_logged(home):
    p = _prop(home, "aaaaaaaa0003", "example person C", text="# notes\n- example person C\n")
    stage = _night(home, "2026-11-10", [p], [_accept("aaaaaaaa0003", "example person C")])
    target = Path(p["file"])
    before = target.read_text()
    out = apply_accepted(home, config=_cfg(), day="2026-11-10", actor="t")
    assert out[0]["status"] == "refused" and "duplicate" in out[0]["message"]
    assert target.read_text() == before
    assert read_reviews(stage)[-1]["decision"] == "apply-refused"


def test_append_over_the_char_limit_is_refused(home):
    cfg = _cfg()
    cfg["apply_max_chars"] = 30
    p = _prop(home, "aaaaaaaa0004", "example person D that is long enough", text="# notes\n")
    _night(home, "2026-11-10", [p], [_accept("aaaaaaaa0004", "example person D that is long enough")])
    out = apply_accepted(home, config=cfg, day="2026-11-10", actor="t")
    assert out[0]["status"] == "refused" and "limit" in out[0]["message"]


# ---------------------------------------------------------------- gap 1 (library)


def _two_nights_and_an_empty_newest(home):
    a = _prop(home, "aaaaaaaa0011", "example person E", name="USER.md")
    b = _prop(home, "aaaaaaaa0012", "example person F", name="USER.md")
    sa = _night(home, "2026-11-09", [a], [_accept("aaaaaaaa0011", "example person E")])
    sb = _night(home, "2026-11-10", [b], [_accept("aaaaaaaa0012", "example person F")])
    sc = _night(home, "2026-11-18", [], [])
    return a, b, sa, sb, sc


def test_newest_night_alone_finds_nothing_but_all_nights_finds_both(home):
    a, b, *_ = _two_nights_and_an_empty_newest(home)
    assert apply_accepted(home, config=_cfg(), dry_run=True) == []  # old behaviour, newest night
    assert accepted_nights(home, _cfg()) == {"2026-11-09": ["aaaaaaaa0011"], "2026-11-10": ["aaaaaaaa0012"]}
    out = apply_accepted_all_nights(home, config=_cfg(), actor="t", dry_run=True)
    assert [(r["proposal_id"], r["day"], r["status"]) for r in out] == [
        ("aaaaaaaa0011", "2026-11-09", "dry-run"), ("aaaaaaaa0012", "2026-11-10", "dry-run")]


def test_dry_run_writes_nothing(home):
    _two_nights_and_an_empty_newest(home)
    def content():
        # The empty lock file is created by any locked read; it is not data.
        return {p: p.read_bytes() for p in sorted((home / "plugin-data").rglob("*"))
                if p.is_file() and p.suffix != ".lock"}
    before = content()
    mem = (home / "memories" / "USER.md").read_bytes()
    apply_accepted_all_nights(home, config=_cfg(), actor="t", dry_run=True)
    assert (home / "memories" / "USER.md").read_bytes() == mem
    assert content() == before


def test_real_apply_across_nights_writes_each_ledger_and_clears_the_queue(home):
    _, _, sa, sb, _ = _two_nights_and_an_empty_newest(home)
    out = apply_accepted_all_nights(home, config=_cfg(), actor="t")
    assert [r["status"] for r in out] == ["applied", "applied"], out
    text = (home / "memories" / "USER.md").read_text()
    assert "- example person E" in text and "- example person F" in text
    assert read_reviews(sa)[-1]["decision"] == "applied" and read_reviews(sb)[-1]["decision"] == "applied"
    assert accepted_nights(home, _cfg()) == {}
    assert apply_accepted_all_nights(home, config=_cfg(), actor="t", dry_run=True) == []


def test_a_later_reject_removes_an_old_accept_from_the_queue(home):
    a = _prop(home, "aaaaaaaa0013", "example person G")
    _night(home, "2026-11-09", [a], [_accept("aaaaaaaa0013", "example person G")])
    _night(home, "2026-11-10", [a], [{"proposal_id": "aaaaaaaa0013", "decision": "reject",
                                      "actor": "dashboard:tester", "evidence": "no", "ts": "2026-11-10T01:00:00-07:00"}])
    assert accepted_nights(home, _cfg()) == {}


def test_only_ids_limits_the_set(home):
    _two_nights_and_an_empty_newest(home)
    out = apply_accepted_all_nights(home, config=_cfg(), actor="t", dry_run=True, only_ids=["aaaaaaaa0012"])
    assert [r["proposal_id"] for r in out] == ["aaaaaaaa0012"]


# ---------------------------------------------------------------- gap 3


def test_apply_refused_keeps_the_accept_and_shows_the_reason(home):
    p = _prop(home, "aaaaaaaa0021", "example person H")
    stage = _night(home, "2026-11-10", [p], [_accept("aaaaaaaa0021", "example person H"),
                                             _refused("aaaaaaaa0021", "stale proposal: example reason")])
    eff = effective_decisions(stage)["aaaaaaaa0021"]
    assert eff["decision"] == "accept" and eff["blocked_reason"] == "stale proposal: example reason"
    assert effective_across(stage.parent)["aaaaaaaa0021"]["stage_day"] == "2026-11-10"
    assert undecided(stage, [p]) == []

    snap = review_snapshot(home, default_config(), NOW)
    assert snap["pending_review"] == 0
    assert snap["accepted_awaiting_apply"] == 1 and snap["accepted_blocked"] == 1


def test_a_newer_accept_clears_the_block_and_retry_applies(home):
    p = _prop(home, "aaaaaaaa0022", "example person I")
    stage = _night(home, "2026-11-10", [p], [_accept("aaaaaaaa0022", "example person I"),
                                             _refused("aaaaaaaa0022", "file changed since read")])
    out = apply_accepted(home, config=_cfg(), day="2026-11-10", actor="t")  # retry
    assert out[0]["status"] == "applied" and out[0]["previously_refused"] == "file changed since read"
    assert effective_decisions(stage)["aaaaaaaa0022"]["decision"] == "applied"


def test_same_refusal_twice_does_not_grow_the_ledger(home):
    p = _prop(home, "aaaaaaaa0023", "example person J", text="# notes\n- example person J\n")
    stage = _night(home, "2026-11-10", [p], [_accept("aaaaaaaa0023", "example person J")])
    apply_accepted(home, config=_cfg(), day="2026-11-10", actor="t")
    n = len(read_reviews(stage))
    apply_accepted(home, config=_cfg(), day="2026-11-10", actor="t")
    assert len(read_reviews(stage)) == n


def test_a_refusal_with_no_accept_is_not_an_accept(home):
    p = _prop(home, "aaaaaaaa0024", "example person K")
    stage = _night(home, "2026-11-10", [p], [_refused("aaaaaaaa0024", "needs evidence")])
    eff = effective_decisions(stage)["aaaaaaaa0024"]
    assert eff["decision"] == "apply-refused" and "blocked_reason" not in eff
    assert [x["proposal_id"] for x in undecided(stage, [p])] == ["aaaaaaaa0024"]


# ---------------------------------------------------------------- gap 4


def test_reminder_count_matches_the_night_the_link_opens(home):
    pa = [_prop(home, f"aaaaaaaa003{i}", f"example person L{i}") for i in range(3)]
    pb = [_prop(home, f"aaaaaaaa004{i}", f"example person M{i}") for i in range(2)]
    _night(home, "2026-11-01", pa)
    _night(home, "2026-11-05", pb)
    cfg = default_config()
    cfg["review_reminder"]["dashboard_base_url"] = "https://dash.example/hermes"
    snap = review_snapshot(home, cfg, NOW)
    assert snap["overdue_count"] == 5 and snap["link_day"] == "2026-11-01"
    assert snap["link_overdue_count"] == 3 and snap["other_nights_overdue"] == 2
    text = format_reminder(snap)
    assert "3 dreams from 2026-11-01 have been waiting 17 days" in text
    assert "2 more are waiting on other nights (2026-11-05)" in text
    assert "day=2026-11-01" in text and "8 dreams" not in text and "5 dreams" not in text


def test_reminder_single_night_text_is_unchanged(home):
    _night(home, "2026-11-01", [_prop(home, "aaaaaaaa0050", "example person N")])
    cfg = default_config()
    cfg["review_reminder"]["dashboard_base_url"] = "https://dash.example/hermes"
    text = format_reminder(review_snapshot(home, cfg, NOW))
    assert text.startswith("Oneiros: 1 dream has been waiting 17 days for a review.")
    assert "other nights" not in text and "day=2026-11-01" in text


def test_accepted_then_refused_is_not_nagged_as_pending(home):
    p = _prop(home, "aaaaaaaa0060", "example person O")
    _night(home, "2026-11-01", [p], [_accept("aaaaaaaa0060", "example person O"),
                                     _refused("aaaaaaaa0060", "stale proposal")])
    snap = review_snapshot(home, default_config(), NOW)
    assert snap["overdue_count"] == 0 and snap["pending_review"] == 0


# ---------------------------------------------------------------- API (gaps 1, 3, 8)


def _api_profile(profile, monkeypatch):
    mod, client = _load_api(monkeypatch, profile)
    return mod, client


def _tree(root: Path) -> dict:
    return {str(p): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


def test_get_proposals_never_writes_the_ledger(profile, monkeypatch):
    home = profile
    p = _prop(home, "aaaaaaaa0071", "example person P")
    _night(home, "2026-11-09", [p], [{"proposal_id": "aaaaaaaa0071", "decision": "defer",
                                      "actor": "dashboard:tester", "evidence": "", "note": "later",
                                      "ts": "2026-11-09T08:00:00-07:00"}])
    _night(home, "2026-11-10", [p], [])  # same proposal on a later night: the old carry would write here
    _mod, client = _api_profile(profile, monkeypatch)
    before = _tree(home / "plugin-data")
    for _ in range(2):
        r = client.get("/api/plugins/dream-cycle/proposals", params={"day": "2026-11-10"})
        assert r.status_code == 200
    row = r.json()["proposals"][0]
    assert row["last_decision"] == "defer" and row["carried_from"] == "2026-11-09"
    assert _tree(home / "plugin-data") == before


def test_proposals_show_refused_as_accepted_with_reason(profile, monkeypatch):
    home = profile
    p = _prop(home, "aaaaaaaa0072", "example person Q")
    _night(home, "2026-11-10", [p], [_accept("aaaaaaaa0072", "example person Q"),
                                     _refused("aaaaaaaa0072", "stale proposal: example")])
    _mod, client = _api_profile(profile, monkeypatch)
    r = client.get("/api/plugins/dream-cycle/proposals", params={"day": "2026-11-10"}).json()
    row = r["proposals"][0]
    assert row["last_decision"] == "accept" and row["blocked_reason"] == "stale proposal: example"
    assert row["is_undecided"] is False and r["undecided"] == []


def test_apply_route_reads_day_from_query_body_and_defaults_to_all_nights(profile, monkeypatch):
    home = profile
    _two_nights_and_an_empty_newest(home)
    _mod, client = _api_profile(profile, monkeypatch)
    url = "/api/plugins/dream-cycle/apply"
    # No day: every night with an accepted row, not the empty newest night.
    r = client.post(url, json={"accepted": True, "dry_run": True}).json()
    assert r["scope"] == "all-nights"
    assert [(x["day"], x["status"]) for x in r["results"]] == [("2026-11-09", "dry-run"), ("2026-11-10", "dry-run")]
    # Day in the query string only (what the page sends).
    r = client.post(url + "?day=2026-11-10", json={"accepted": True, "dry_run": True}).json()
    assert r["scope"] == "night" and [x["proposal_id"] for x in r["results"]] == ["aaaaaaaa0012"]
    # Day in the body.
    r = client.post(url, json={"accepted": True, "dry_run": True, "day": "2026-11-09"}).json()
    assert [x["proposal_id"] for x in r["results"]] == ["aaaaaaaa0011"]
    # all_nights wins over a day.
    r = client.post(url, json={"accepted": True, "dry_run": True, "day": "2026-11-09", "all_nights": True}).json()
    assert len(r["results"]) == 2
    # Retry one row.
    r = client.post(url, json={"accepted": True, "dry_run": True, "proposal_ids": ["aaaaaaaa0012"]}).json()
    assert [x["proposal_id"] for x in r["results"]] == ["aaaaaaaa0012"]
    assert client.post(url, json={"accepted": True, "dry_run": True, "day": "bad"}).status_code == 400
    assert client.post(url, json={"accepted": True, "proposal_ids": ["../x"]}).status_code == 400


def test_apply_route_real_apply_across_nights(profile, monkeypatch):
    home = profile
    _two_nights_and_an_empty_newest(home)
    _mod, client = _api_profile(profile, monkeypatch)
    r = client.post("/api/plugins/dream-cycle/apply", json={"accepted": True}).json()
    assert [x["status"] for x in r["results"]] == ["applied", "applied"]
    r = client.post("/api/plugins/dream-cycle/apply", json={"accepted": True, "dry_run": True}).json()
    assert r["results"] == []


def test_apply_route_reads_profile_from_query(profile, monkeypatch):
    alpha = profile
    beta = alpha.parent / "beta"
    (beta / "memories").mkdir(parents=True)
    (beta / "plugin-data" / "dream-cycle").mkdir(parents=True)
    (beta / "plugin-data" / "dream-cycle" / "config.yaml").write_text("apply_enabled: true\n")
    pb = _prop(beta, "aaaaaaaa0081", "example person R")
    _night(beta, "2026-11-10", [pb], [_accept("aaaaaaaa0081", "example person R")])
    _night(alpha, "2026-11-18", [], [])
    _mod, client = _api_profile(profile, monkeypatch)
    url = "/api/plugins/dream-cycle/apply"
    assert client.post(url, json={"accepted": True, "dry_run": True}).json()["results"] == []
    r = client.post(url + "?profile=beta", json={"accepted": True, "dry_run": True}).json()
    assert [x["proposal_id"] for x in r["results"]] == ["aaaaaaaa0081"]
    r = client.post(url, json={"accepted": True, "dry_run": True, "profile": "beta"}).json()
    assert [x["proposal_id"] for x in r["results"]] == ["aaaaaaaa0081"]
    r = client.post(url + "?profile=beta", json={"accepted": True}).json()
    assert r["results"][0]["status"] == "applied"
    assert "- example person R" in (beta / "memories" / "USER.md").read_text()
    assert not any("example person R" in f.read_text() for f in (alpha / "memories").glob("*"))


def test_review_posts_read_day_and_profile_from_query(profile, monkeypatch):
    home = profile
    p = _prop(home, "aaaaaaaa0091", "example person S")
    _night(home, "2026-11-10", [p], [])
    _night(home, "2026-11-18", [], [])
    _mod, client = _api_profile(profile, monkeypatch)
    r = client.post("/api/plugins/dream-cycle/review/accept-all?day=2026-11-10", json={})
    assert r.status_code == 200 and r.json()["count"] == 1 and r.json()["day"] == "2026-11-10"


def test_dashboard_script_sends_all_nights_and_offers_retry():
    src = (Path(__file__).resolve().parents[1] / "dashboard" / "dist" / "index.js").read_text()
    assert "all_nights = true" in src and "proposal_ids" in src
    assert "Retry apply" in src and 'return "refused"' in src
    assert "previewApplyAccepted," not in src  # never hand the click event in as the scope
