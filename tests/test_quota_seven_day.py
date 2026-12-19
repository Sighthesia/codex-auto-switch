"""Tests: seven_day-only quota tier (Business Premium prolite) parses as data."""
import importlib.machinery
import importlib.util
import json
import os
import tempfile
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_tmp = tempfile.mkdtemp(prefix="cas-quota7-test-")
os.environ["CODEX_AUTO_SWITCH_STATE_DIR"] = os.path.join(_tmp, "state")
os.environ["CODEX_AUTO_SWITCH_CONFIG"] = os.path.join(_tmp, "config.json")

loader = importlib.machinery.SourceFileLoader("cas", os.path.join(ROOT, "codex-auto-switch"))
spec = importlib.util.spec_from_loader("cas", loader)
cas = importlib.util.module_from_spec(spec)
loader.exec_module(cas)
cas.log = lambda *a, **k: None
cas.DRY_RUN = False


def _resp(tiers):
    return types.SimpleNamespace(returncode=0, stdout=json.dumps({
        "status": "ok", "available": True, "providerName": "P",
        "queriedAt": 1797674955000,
        "result": {"quota": {"tiers": tiers}},
    }))


RESET = "2026-12-26T10:09:17+00:00"

# seven_day only (Business Premium): treated like 30_day-only, not 无数据
cas.run = lambda argv, timeout=90: _resp([
    {"name": "seven_day", "utilization": 12.5, "resetsAt": RESET}])
q = cas._cc_quota_cli("acct-x")
assert q["ok"] is True and q["five"] == 0.0 and q["seven"] == 12.5, q
assert q["resets5"] == RESET and q["resets7"] == RESET
assert q.get("quota_window") == "seven_day_only"
assert cas.usable(q, {"accounts": {}}) is True

# five_hour present: unchanged mapping
cas.run = lambda argv, timeout=90: _resp([
    {"name": "five_hour", "utilization": 40.0, "resetsAt": "2026-12-19T20:00:00+00:00"},
    {"name": "seven_day", "utilization": 12.5, "resetsAt": RESET}])
q2 = cas._cc_quota_cli("acct-x")
assert q2["ok"] is True and q2["five"] == 40.0 and q2["seven"] == 12.5, q2

# no usable tier at all: still an explicit error
cas.run = lambda argv, timeout=90: _resp([])
q3 = cas._cc_quota_cli("acct-x")
assert q3["ok"] is False and "seven_day" in q3["error"], q3

print("ALL QUOTA SEVEN-DAY TESTS PASSED")
