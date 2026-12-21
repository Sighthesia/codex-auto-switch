"""Regression: quota-query failures must not be reported as all accounts exhausted.

Observed 2026-12-21 12:30: current slot-06 hit 5h limit; every live quota
query failed transiently (network/proxy hiccup), so all rows had ok=False and
the watcher notified "所有账号额度已用完" although other accounts were full.
"""
import importlib.machinery
import importlib.util
import os
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_tmp = tempfile.mkdtemp(prefix="cas-quota-fail-test-")
os.environ["CODEX_AUTO_SWITCH_STATE_DIR"] = os.path.join(_tmp, "state")
os.environ["CODEX_AUTO_SWITCH_CONFIG"] = os.path.join(_tmp, "config.json")

loader = importlib.machinery.SourceFileLoader("cas", os.path.join(ROOT, "codex-auto-switch"))
spec = importlib.util.spec_from_loader("cas", loader)
cas = importlib.util.module_from_spec(spec)
loader.exec_module(cas)
cas.log = lambda *a, **k: None
cas.DRY_RUN = False

PROVIDERS = [("slot-06", "cur"), ("slot-01", "one"), ("slot-07", "seven")]
EMAILS = {"slot-06": "sighthesia@qq.com", "slot-01": "one@example.com",
          "slot-07": "seven@example.com"}
CASES = {"results": []}
cas.official_providers = lambda: list(PROVIDERS)
cas.current_provider_id = lambda: "slot-06"
cas.account_email = lambda pid, name="": EMAILS.get(pid, name or pid)
cas.account_profile = lambda pid, name="": {
    "email": EMAILS.get(pid, ""), "plan": "plus", "login_at": None, "providers": 1}
cas.save_state = lambda st: None
cas._maybe_notify_low_pool = lambda *a, **k: None
cas._resume_dispatch = lambda affected, cfg: ([], [])
cas._smart_select_candidates = lambda st, cfg, on_full_scan=None, exclude=None: (
    [dict(q) for q in CASES["results"]], [])

notified = []


def fake_notify(title, body, urgency="normal", category=None, cfg=None):
    notified.append((title, body))
    return True


cas.notify = fake_notify

CFG = {"auto_switch": True, "auto_switch_on_limit": True,
       "quota_refresh_mode": "smart", "language": "zh", "wait_poll_sec": 120,
       "min_weekly_remaining": 5}


def _row(pid, ok=True, five=0.0, seven=10.0, error=None):
    return {"id": pid, "name": pid, "ok": ok, "five": five, "seven": seven,
            "resets5": "2026-12-21T08:38:04Z" if ok else None,
            "resets7": "2026-12-27T13:02:02Z" if ok else None,
            "current": pid == "slot-06", "error": error}


# ---- 1. all quota queries failed -> query-failure notice, not exhausted ----
CASES["results"] = [
    _row("slot-06", five=100.0, seven=28.0),
    _row("slot-01", ok=False, error="HTTP 503"),
    _row("slot-07", ok=False, error="HTTP 503"),
]
notified.clear()
st = {}
assert cas.handle_exhausted(st, {"p1": "sess-1"}, dict(CFG)) is False
assert notified, "expected a waiting notice"
title, body = notified[0]
assert "查询失败" in title, (title, body)
assert "所有账号额度已用完" not in body, body
assert "HTTP 503" in body, body
assert "s1" in st or "sess-1" in str(st.get("waiting", {})), st.get("waiting")
assert "p1" in (st.get("waiting") or {}).get("sessions", {})

# ---- 2. other accounts genuinely exhausted -> original exhausted notice ----
CASES["results"] = [
    _row("slot-06", five=100.0, seven=28.0),
    _row("slot-01", five=100.0, seven=50.0),
    _row("slot-07", five=100.0, seven=100.0),
]
notified.clear()
st = {}
assert cas.handle_exhausted(st, {"p1": "sess-1"}, dict(CFG)) is False
assert notified, "expected a waiting notice"
title, body = notified[0]
assert "所有账号额度已用完" in body, (title, body)
assert "查询失败" not in title, title

# ---- 3. mixed: one exhausted + one failed -> exhausted wording + failure note ----
CASES["results"] = [
    _row("slot-06", five=100.0, seven=28.0),
    _row("slot-01", five=100.0, seven=50.0),
    _row("slot-07", ok=False, error="HTTP 503"),
]
notified.clear()
st = {}
assert cas.handle_exhausted(st, {"p1": "sess-1"}, dict(CFG)) is False
title, body = notified[0]
assert "所有账号额度已用完" in body, (title, body)
assert "查询失败" in body, body

print("quota failure waiting tests OK")
