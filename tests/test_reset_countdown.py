"""Tests: reset countdowns tick against the wall clock, not query time.

Regression: rows carry *_rel_sec frozen at quota-query time and the TUI /
detail / CLI renderers derived the relative countdown from queried_at, so
the displayed countdown only moved after a manual refresh.
"""
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import tempfile
import time
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_tmp = tempfile.mkdtemp(prefix="cas-countdown-test-")
os.environ["CODEX_AUTO_SWITCH_STATE_DIR"] = os.path.join(_tmp, "state")
os.environ["CODEX_AUTO_SWITCH_CONFIG"] = os.path.join(_tmp, "config.json")

loader = importlib.machinery.SourceFileLoader("cas", os.path.join(ROOT, "codex-auto-switch"))
spec = importlib.util.spec_from_loader("cas", loader)
cas = importlib.util.module_from_spec(spec)
loader.exec_module(cas)
cas.log = lambda *a, **k: None
cas.DRY_RUN = False

CFG = {"language": "zh", "accounts": {}}
now = time.time()
queried_old = now - 7200  # quota was queried 2 hours ago
reset_ts = now + 7290     # reset in 2h01m30s (frozen rel would say 4h01m)
reset_iso = datetime.fromtimestamp(reset_ts, tz=timezone.utc).isoformat().replace("+00:00", "Z")
frozen_rel = int(reset_ts - queried_old)  # ~14490s

q = {"id": "acct-1", "name": "one", "ok": True,
     "resets5": reset_iso, "resets7": reset_iso,
     "resets5_rel_sec": frozen_rel, "resets7_rel_sec": frozen_rel,
     "queried_at": queried_old}

# _q_rel_sec ignores the frozen stored value and derives from the clock
live = cas._q_rel_sec(q, "resets5_rel_sec", "resets5")
assert live is not None and 7200 < live <= 7290, live

# fmt_reset renders the live countdown (+2h01m), not the frozen (+4h01m)
rendered = cas.fmt_reset(reset_iso, rel_sec=live)
assert "+2h01m" in rendered and "+4h01m" not in rendered, rendered

# reset_countdown ignores queried_at (TUI cards + waiting banner paths)
assert cas.reset_countdown(reset_iso, queried_old, CFG) == "2h01m"
assert cas.reset_countdown(reset_iso, None, CFG) == "2h01m"

# detail reset labels follow the live clock too
_abs, rel = cas._detail_reset(reset_iso, queried_old, CFG)
assert rel == "2h01m", ( _abs, rel)

# a reset that has already passed reports 已过去 rather than a frozen future
past_iso = datetime.fromtimestamp(now - 60, tz=timezone.utc).isoformat().replace("+00:00", "Z")
q_past = dict(q, resets5=past_iso, resets5_rel_sec=3600)
assert cas._q_rel_sec(q_past, "resets5_rel_sec", "resets5") <= 0
assert "已过去" in cas.fmt_reset(past_iso, rel_sec=cas._q_rel_sec(q_past, "resets5_rel_sec", "resets5"))
assert cas.reset_countdown(past_iso, queried_old, CFG) == cas.s("reset_past", CFG)

# CLI status (text) renders the live countdown from a stale snapshot row
row = {"id": "acct-1", "name": "one", "email": "one@example.com", "ok": True,
       "five": 10.0, "seven": 20.0, "resets5": reset_iso, "resets7": reset_iso,
       "resets5_rel_sec": frozen_rel, "resets7_rel_sec": frozen_rel,
       "queried_at": queried_old, "current": True, "snap_state": "st_current"}
cas.scan_candidates_cached = lambda cfg, force=False: ([dict(row)], [], True)
cas._SNAP_META.update({"saved_at": queried_old, "valid_until": now + 3600,
                       "queried_at_max": queried_old, "cfg_snapshot": None})
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    cas.print_status(dict(CFG), json_only=False)
out = buf.getvalue()
assert "+2h01m" in out and "+4h01m" not in out, out

# CLI status --json refreshes the rel_sec fields to live values
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    cas.print_status(dict(CFG), json_only=True)
data = json.loads(buf.getvalue())
rel5 = data["results"][0]["resets5_rel_sec"]
assert rel5 is not None and 7200 < rel5 <= 7290, rel5

print("ALL RESET COUNTDOWN TESTS PASSED")
