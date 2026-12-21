"""TUI follows backend active-account changes without reopening.

The TUI may be open before the watcher/CLI auto-switches accounts. Its cached
quota rows carry `current`/`snap_state` frozen at scan time, so after a
backend switch the old account stayed highlighted until reopening. The TUI
loop now watches `current_provider_id()` and calls `rebuild_quota_view()`,
which must move `current`, `snap_state` and the candidate list atomically.
"""
import importlib.machinery
import importlib.util
import os
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_tmp = tempfile.mkdtemp(prefix="cas-tui-active-test-")
os.environ["CODEX_AUTO_SWITCH_STATE_DIR"] = os.path.join(_tmp, "state")
os.environ["CODEX_AUTO_SWITCH_CONFIG"] = os.path.join(_tmp, "config.json")

loader = importlib.machinery.SourceFileLoader("cas", os.path.join(ROOT, "codex-auto-switch"))
spec = importlib.util.spec_from_loader("cas", loader)
cas = importlib.util.module_from_spec(spec)
loader.exec_module(cas)
cas.log = lambda *a, **k: None

CUR = {"pid": "slot-06"}
cas.current_provider_id = lambda: CUR["pid"]
cfg = dict(cas.DEFAULT_CONFIG)

now = time.time()


def row(pid, five, current=False):
    return {"id": pid, "name": pid, "ok": True, "five": five, "seven": 10.0,
            "resets5": "2026-12-21T16:00:00Z", "resets7": "2026-12-27T16:00:00Z",
            "queried_at": now, "email": f"{pid}@example.test", "plan": "Plus",
            "login_at": 1, "providers": 1, "current": current}


rows = [row("slot-06", 100.0, True), row("slot-01", 0.0), row("slot-07", 0.0)]
cands = cas.rebuild_quota_view(rows, cfg)
assert [q["id"] for q in rows if q.get("current")] == ["slot-06"]
assert [c["id"] for c in cands] == ["slot-01", "slot-07"], cands
assert rows[0]["snap_state"] != "st_current"  # exhausted current is not usable

# Backend switches to slot-07: TUI refresh must move the marker immediately.
CUR["pid"] = "slot-07"
cands = cas.rebuild_quota_view(rows, cfg)
assert [q["id"] for q in rows if q.get("current")] == ["slot-07"]
assert rows[2]["snap_state"] == "st_current", rows[2].get("snap_state")
assert rows[0]["snap_state"] != "st_current", rows[0].get("snap_state")
assert [c["id"] for c in cands] == ["slot-01"], [c["id"] for c in cands]

# Switching to an account absent from cached rows yields no current row (the
# TUI then schedules a reload so the new row appears).
CUR["pid"] = "slot-99"
cands = cas.rebuild_quota_view(rows, cfg)
assert not any(q.get("current") for q in rows)

print("TUI active sync tests OK")
