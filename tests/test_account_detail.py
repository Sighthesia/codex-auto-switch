"""Tests for per-account detail (pool detail / TUI i): marks, counts, resets, check history."""
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_tmp = tempfile.mkdtemp(prefix="cas-detail-test-")
os.environ["CODEX_AUTO_SWITCH_STATE_DIR"] = os.path.join(_tmp, "state")
os.environ["CODEX_AUTO_SWITCH_CONFIG"] = os.path.join(_tmp, "config.json")

loader = importlib.machinery.SourceFileLoader("cas", os.path.join(ROOT, "codex-auto-switch"))
spec = importlib.util.spec_from_loader("cas", loader)
cas = importlib.util.module_from_spec(spec)
loader.exec_module(cas)
cas.log = lambda *a, **k: None
cas.DRY_RUN = False

PROVIDERS = [("acct-1", "one"), ("acct-2", "two")]
EMAILS = {"acct-1": "one@example.com", "acct-2": "two@example.com"}
cas.official_providers = lambda: list(PROVIDERS)
cas.account_email = lambda pid, name="": EMAILS.get(pid, name or pid)
cas.account_profile = lambda pid, name="": {
    "email": EMAILS.get(pid, ""), "plan": "plus", "login_at": "2026-12-01", "providers": 2}
cas.current_provider_id = lambda: "acct-1"
cas._provider_chatgpt_account_id = lambda pid: "chatgpt-acct-123456"


def reset():
    for p in (cas.STATE_FILE, cas.CONFIG_FILE, cas.QUOTA_CACHE_FILE, cas.DEGRADE_LAST_FILE):
        try:
            p.unlink()
        except FileNotFoundError:
            pass
    cas.CHECKS_DIR.mkdir(parents=True, exist_ok=True)
    for p in cas.CHECKS_DIR.glob("check-*.json"):
        p.unlink()
    cas._FLAGGED_SIGNAL.clear()


def write_config(data):
    cas.CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
    cas.CONFIG_FILE.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def write_evidence(name, ev):
    p = cas.CHECKS_DIR / name
    p.write_text(json.dumps(ev, ensure_ascii=False), encoding="utf-8")
    return p


def base_ev(ts, verdict, reasons):
    return {"ts": ts, "kind": "full", "trigger": "after-switch", "source": "codex",
            "account_suffix": "123456", "account_email": "one@example.com",
            "layers": {}, "verdict": verdict, "reasons": reasons,
            "check_models": ["gpt-6.3-astra"], "control_model": "gpt-5.6-luna"}


reset()
mark_ts = time.time() - 3600
write_config({"accounts": {"acct-1": {"enabled": False, "disabled_reason": "capacity",
                                      "disabled_at": mark_ts}}})
st = {"flagged_accounts": {"acct-1": mark_ts},
      "account_events": {"acct-1": {"capacity_marks": 2, "degraded_marks": 1,
                                    "switches_to": 3, "last_mark_at": mark_ts,
                                    "last_mark_reason": "capacity",
                                    "last_switch_at": mark_ts + 60}}}
cas.save_state(st)

write_evidence("check-20261217-100000-123456.json",
               base_ev("20261217-100000", "degraded",
                       ["持久化模式: Selected model is at capacity (server_is_overloaded)"]))
write_evidence("check-20261217-110000-123456.json",
               base_ev("20261217-110000", "healthy", ["持久化模式: persistent 可用"]))
write_evidence("check-20261217-120000-123456.json",
               base_ev("20261217-120000", "suspicious", ["连接层: 中位耗时偏高"]))

q = {"id": "acct-1", "name": "one", "email": "one@example.com", "plan": "plus",
     "login_at": "2026-12-01", "providers": 2, "current": True, "ok": True,
     "five": 25.0, "seven": 40.0,
     "resets5": "2026-12-18T10:00:00Z", "resets7": "2026-12-24T10:00:00Z",
     "queried_at": time.time(), "snap_state": "st_disabled"}
data = cas._account_detail_data(q, cas.load_config())
assert data["email"] == "one@example.com"
assert data["disabled_reason"] == "capacity"
assert data["disabled_at"] == mark_ts
assert data["flagged_at"] == mark_ts
assert data["events"]["capacity_marks"] == 2
assert data["events"]["degraded_marks"] == 1
assert data["events"]["switches_to"] == 3
assert data["check_total"] == 3, data["check_total"]
assert data["check_counts"] == {"degraded": 1, "healthy": 1, "suspicious": 1}, data["check_counts"]
assert data["capacity_check_count"] == 1
assert data["recent_checks"][0]["ts"] == "20261217-120000"

rows = cas._account_detail_rows(data, cas.load_config())
assert rows[0] == {"kind": "section", "title": "概要"}, rows[0]
quota_rows = [r for r in rows if r["kind"] == "quota"]
assert [r["label"] for r in quota_rows] == ["5h", "7d"]
assert quota_rows[0]["rem"] == 75.0 and quota_rows[1]["rem"] == 60.0, quota_rows
assert quota_rows[0]["window"] == "5h" and quota_rows[1]["window"] == "7d"
assert quota_rows[0]["reset"] != "—" and quota_rows[0]["rel"], quota_rows[0]
checks_rows = [r for r in rows if r["kind"] == "check"]
assert [r["label"] for r in checks_rows] == ["可疑", "正常", "降智"], checks_rows
assert [r["when"] for r in checks_rows][0] == "12-17 12:00", checks_rows[0]
assert checks_rows[0]["tone"] == "warn_bold" and checks_rows[1]["tone"] == "ok_bold"

lines = cas._format_account_detail(data, cas.load_config())
text = "\n".join(lines)
assert lines[0].startswith("one@example.com · 当前 · 已停用·capacity标记"), lines[0]
assert "── 概要" in text and "── 标记" in text and "── 额度" in text and "── 检测" in text, text
assert "capacity标记" in text, text
assert time.strftime("%Y-%m-%d %H:%M", time.localtime(mark_ts)) in text
assert "capacity标记 2 次" in text and "切换到此账号 3 次" in text, text
assert "75%" in text and "60%" in text, text
assert "共 3 次" in text and "降智 1（capacity 1）" in text, text
assert "12-17 12:00" in text and "20261217" not in text, text

# pool detail CLI (text + json) over a mocked cached scan
cas.scan_candidates_cached = lambda cfg, force=False: ([dict(q)], [], False)
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    assert cas.cmd_pool(["detail", "one@example.com"]) == 0
assert "已停用·capacity标记" in buf.getvalue(), buf.getvalue()
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    assert cas.cmd_pool(["detail", "acct-1", "--json"]) == 0
jdata = json.loads(buf.getvalue())
assert jdata["email"] == "one@example.com" and jdata["disabled_reason"] == "capacity"
assert jdata["events"]["switches_to"] == 3

# _auto_disable_account records mark counters (and not on a repeat)
reset()
write_config({})
assert cas._auto_disable_account("acct-1", "degraded") is True
ev = (cas.load_state().get("account_events") or {}).get("acct-1") or {}
assert ev.get("degraded_marks") == 1 and ev.get("last_mark_reason") == "degraded", ev
assert cas._auto_disable_account("acct-1", "degraded") is False
ev = (cas.load_state().get("account_events") or {}).get("acct-1") or {}
assert ev.get("degraded_marks") == 1, ev
assert cas._auto_disable_account("acct-1", "capacity") in (True, False)
ev = (cas.load_state().get("account_events") or {}).get("acct-1") or {}
assert ev.get("capacity_marks") == 1 and ev.get("last_mark_reason") == "capacity", ev

# a stale writer with an empty state cannot erase recorded counters
cas.save_state({})
ev = (cas.load_state().get("account_events") or {}).get("acct-1") or {}
assert ev.get("degraded_marks") == 1 and ev.get("capacity_marks") == 1, ev

assert cas._clean_provider_name("OpenAI Official (x@y.com)", "x@y.com") == "OpenAI Official"
assert cas._clean_provider_name("OpenAI Official (other@z.com)", "x@y.com") == "OpenAI Official"
assert cas._clean_provider_name("Plain", "") == "Plain"
assert cas._fmt_check_ts("20261217-120000") == "12-17 12:00"

# zero-check summary collapses to a single muted line
empty = dict(data, check_total=0, check_counts={}, recent_checks=[], capacity_check_count=0,
             enabled=True, disabled_reason=None, disabled_at=None, flagged_at=None,
             flagged_remaining_sec=None, state_key="st_current")
erows = cas._account_detail_rows(empty, cas.load_config())
assert not any(r["kind"] == "check" for r in erows)
assert any(r["kind"] == "chips" and "暂无检测记录" in " ".join(t for t, _ in r["items"])
           for r in erows), erows
etext = "\n".join(cas._format_account_detail(empty, cas.load_config()))
assert "one@example.com · 当前 · 当前·可用" in etext, etext

# manual switch recording helper
cas._record_switch_event("acct-1")
ev = (cas.load_state().get("account_events") or {}).get("acct-1") or {}
assert ev.get("switches_to") == 1 and ev.get("last_switch_at"), ev

print("ALL ACCOUNT DETAIL TESTS PASSED")
