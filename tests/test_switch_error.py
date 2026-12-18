"""Tests for surfacing cc-switch failure reasons on manual account switch."""
import argparse
import importlib.machinery
import importlib.util
import io
import json
import os
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_tmp = tempfile.mkdtemp(prefix="cas-switch-err-test-")
os.environ["CODEX_AUTO_SWITCH_STATE_DIR"] = os.path.join(_tmp, "state")
os.environ["CODEX_AUTO_SWITCH_CONFIG"] = os.path.join(_tmp, "config.json")

loader = importlib.machinery.SourceFileLoader("cas", os.path.join(ROOT, "codex-auto-switch"))
spec = importlib.util.spec_from_loader("cas", loader)
cas = importlib.util.module_from_spec(spec)
loader.exec_module(cas)
cas.log = lambda *a, **k: None
cas.DRY_RUN = False


class FakeResult:
    def __init__(self, rc, stdout="", stderr=""):
        self.returncode = rc
        self.stdout = stdout
        self.stderr = stderr


def reset():
    for p in (cas.STATE_FILE, cas.CONFIG_FILE, cas.QUOTA_CACHE_FILE):
        try:
            p.unlink()
        except FileNotFoundError:
            pass


# extract reason from stderr, strip ANSI / Error: prefix
r = FakeResult(1, "", "\x1b[31mError: Refresh Token 失效或已过期\x1b[0m\n")
assert cas._cc_switch_error_text(r) == "Refresh Token 失效或已过期"
assert cas._is_login_expired_error("Refresh Token 失效或已过期")
assert not cas._is_login_expired_error("Provider 'x' not found")
assert cas._switch_error_detail(r, {"language": "zh"}) == (
    "1 · Refresh Token 失效或已过期 · 需先重登录该账号（账号维护）")
assert cas._switch_error_detail(r, {"language": "en"}) == (
    "1 · Refresh Token 失效或已过期 · re-login this account first (Account ops)")

# non-expired error: reason without relogin hint
r2 = FakeResult(1, "", "Error: Provider 'x' not found\n")
assert cas._switch_error_detail(r2, {"language": "zh"}) == "1 · Provider 'x' not found"
# no output at all falls back to bare rc
assert cas._switch_error_detail(FakeResult(1), {}) == "1"

# TUI worker returns detailed reason and records raw error
reset()
holder = {"error": None}
orig_run = cas.run
cas.run = lambda cmd, timeout=60: r
try:
    cas._tui_switch_worker(holder, "acct-x", "x@example.com")
finally:
    cas.run = orig_run
assert holder["result"][0] == "err"
assert "Refresh Token 失效或已过期" in holder["result"][1]
assert holder["result"][1].startswith("1 · ")
assert holder["error"] == "Refresh Token 失效或已过期"

# failed login marks the in-memory row and persisted snapshot as unavailable
results = [
    {"id": "acct-x", "name": "X", "ok": True, "five": 100.0, "seven": 100.0,
     "current": False},
    {"id": "acct-y", "name": "Y", "ok": True, "five": 50.0, "seven": 50.0,
     "current": True},
]
assert cas._apply_switch_failure_to_row(results, "acct-x", holder["error"])
assert results[0]["ok"] is False and results[0]["five"] is None
assert results[0]["error"] == "Refresh Token 失效或已过期"
assert results[1]["ok"] is True
assert not cas._apply_switch_failure_to_row(results, "acct-y", "other error")

snap = {"saved_at": 123, "valid_until": 456,
        "results": [dict(results[0], ok=True, five=80.0, seven=70.0), results[1]],
        "candidates": ["acct-x"]}
cas.QUOTA_CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
cas.QUOTA_CACHE_FILE.write_text(json.dumps(snap), encoding="utf-8")
assert cas._mark_quota_snapshot_expired("acct-x", holder["error"])
saved = json.loads(cas.QUOTA_CACHE_FILE.read_text(encoding="utf-8"))
assert saved["saved_at"] == 123 and saved["valid_until"] == 456
assert saved["candidates"] == []
row = next(q for q in saved["results"] if q["id"] == "acct-x")
assert row["ok"] is False and row["five"] is None
assert row["snap_state"] == "st_unavail_expired"
assert "resets5_rel_sec" not in row
assert next(q for q in saved["results"] if q["id"] == "acct-y")["ok"] is True

# CLI `switch` prints the reason and updates the snapshot row
reset()
cas.QUOTA_CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
cas.QUOTA_CACHE_FILE.write_text(json.dumps(snap), encoding="utf-8")
cas.resolve_account = lambda sel: ("acct-x", "X")
orig_run = cas.run
cas.run = lambda cmd, timeout=60: r
err = io.StringIO()
orig_stderr = cas.sys.stderr
cas.sys.stderr = err
try:
    rc = cas.cmd_switch(["acct-x", "--no-restart"])
finally:
    cas.sys.stderr = orig_stderr
    cas.run = orig_run
assert rc == 1
out = err.getvalue()
assert "切换失败 rc=1 · Refresh Token 失效或已过期" in out, out
assert "重登录" in out
saved = json.loads(cas.QUOTA_CACHE_FILE.read_text(encoding="utf-8"))
assert all(q["id"] != "acct-x" for q in saved["candidates"])
assert next(q for q in saved["results"] if q["id"] == "acct-x")["ok"] is False

print("ALL SWITCH ERROR TESTS PASSED")
