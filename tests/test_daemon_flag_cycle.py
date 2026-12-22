"""Tests for daemon restart recovery and switching away from externally-flagged accounts."""
import importlib.machinery
import importlib.util
import json
import os
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_tmp = tempfile.mkdtemp(prefix="cas-daemon-test-")
os.environ["CODEX_AUTO_SWITCH_STATE_DIR"] = os.path.join(_tmp, "state")
os.environ["CODEX_AUTO_SWITCH_CONFIG"] = os.path.join(_tmp, "config.json")

loader = importlib.machinery.SourceFileLoader("cas", os.path.join(ROOT, "codex-auto-switch"))
spec = importlib.util.spec_from_loader("cas", loader)
cas = importlib.util.module_from_spec(spec)
loader.exec_module(cas)
cas.log = lambda *a, **k: None
cas.DRY_RUN = False

PROVIDERS = [("cur", "Current"), ("next", "Next")]
EMAILS = {"cur": "cur@example.com", "next": "next@example.com"}
cas.official_providers = lambda: list(PROVIDERS)
cas.account_email = lambda pid, name="": EMAILS.get(pid, name or pid)
cas.account_profile = lambda pid, name="": {
    "email": EMAILS.get(pid, ""), "plan": "plus", "login_at": None, "providers": 1}
cas.current_provider_id = lambda: "cur"

# ---- 1. restart_daemon_verified recovers an unmanaged running app server ----
class _R:
    def __init__(self, rc, out="", err=""):
        self.returncode = rc
        self.stdout = out
        self.stderr = err


orig_run = cas.run
orig_wait = cas.wait_daemon_ready
orig_term = cas._terminate_unmanaged_app_server
orig_clean = cas.cleanup_stale_daemon_sockets
try:
    calls = []
    seq = [
        _R(1, "", "Error: app server is running but is not managed by codex app-server daemon"),
        _R(1, "", "Error: app server is running but is not managed by codex app-server daemon"),
        _R(1, "", "Error: app server is running but is not managed by codex app-server daemon"),
        _R(0, '{"status":"started"}'),
    ]
    def fake_run(argv, timeout=60):
        calls.append(" ".join(argv[-2:]))
        return seq.pop(0)
    terminates = []
    cas.run = fake_run
    cas.wait_daemon_ready = lambda timeout=60: True
    cas._terminate_unmanaged_app_server = lambda: terminates.append(1) or True
    cas.cleanup_stale_daemon_sockets = lambda *a, **k: 0
    assert cas.restart_daemon_verified() is True
    assert terminates == [1], terminates
    assert calls == ["daemon restart", "daemon stop", "daemon start", "daemon start"], calls

    # restart rc=0 but not ready -> stop/start fallback, no terminate needed
    calls.clear()
    seq.extend([_R(0), _R(0, '{"status":"restarted"}'), _R(0), _R(0, '{"status":"started"}')])
    waits = [False, True]
    def fake_wait(timeout=60):
        return waits.pop(0) if waits else True
    cas.wait_daemon_ready = fake_wait
    cas._terminate_unmanaged_app_server = lambda: terminates.append(2) or True
    cas.cleanup_stale_daemon_sockets = lambda *a, **k: 0
    assert cas.restart_daemon_verified() is True
    assert terminates == [1], terminates
    assert calls == ["daemon restart", "daemon stop", "daemon start"], calls

    # everything fails -> False, and terminate helper was attempted (not found)
    calls.clear()
    seq.extend([_R(1), _R(1), _R(1)])
    cas.wait_daemon_ready = lambda timeout=60: False
    term_called = []
    cas._terminate_unmanaged_app_server = lambda: term_called.append(1) or False
    cas.cleanup_stale_daemon_sockets = lambda *a, **k: 0
    assert cas.restart_daemon_verified() is False
    assert term_called == [1]
finally:
    cas.run = orig_run
    cas.wait_daemon_ready = orig_wait
    cas._terminate_unmanaged_app_server = orig_term
    cas.cleanup_stale_daemon_sockets = orig_clean

# ---- 2. cycle switches away when the current account was flagged externally ----
def write_config(data):
    cas.CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
    cas.CONFIG_FILE.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def reset():
    for p in (cas.STATE_FILE, cas.CONFIG_FILE, cas.QUOTA_CACHE_FILE):
        try:
            p.unlink()
        except FileNotFoundError:
            pass
    cas._FLAGGED_SIGNAL.clear()


reset()
write_config({})
cas._record_account_flag("cur", "capacity", cfg=cas.load_config())
st = cas.load_state()
assert "cur" in cas._flagged_active(st)
raw = json.loads(cas.CONFIG_FILE.read_text(encoding="utf-8"))
acct = cas.account_cfg_for({"id": "cur", "name": "Current"}, cas.load_config())
assert acct["enabled"] is False and acct["disabled_reason"] == "capacity"

switched = []
def fake_smart(st_, cfg_, on_full_scan=None, exclude=None):
    return [], [{"id": "next", "name": "Next", "five": 10, "seven": 10}]
def fake_switch(cand, pane_ids, st_, cfg_, prev_email="", exec_sessions=(), pane_sessions=None):
    switched.append(cand["id"])
    st_["_last_current_account"] = cand["id"]
    return True
cas._smart_select_candidates = fake_smart
cas.switch_and_resume = fake_switch
cas._switch_guard_tripped = lambda st_, cfg_: False
cas._resume_dispatch = lambda affected, cfg_: ([], [])
cas.cleanup_exec_running = lambda st_: None
cas.process_exec_pending = lambda st_, cfg_: None
cas.check_resume_watch = lambda st_, cfg_: None
cas.codex_panes = lambda: []
cas.scan_rollouts = lambda st_, ids, from_start=False: (set(), set())
cas.scan_recent_limit_sessions = lambda *a, **k: []
cas.scan_recent_capacity_sessions = lambda *a, **k: []
cas._pane_screen_text = lambda pane: ""
cas.pane_marker_hit = lambda pane: False
cas.pane_capacity_hit = lambda pane: False
cfg_cycle = {"resume_backend": "auto", "trigger_cooldown_sec": 600,
             "exec_resume_window_sec": 600, "quota_periodic_sec": 10 ** 12}
st_cycle = cas.load_state()
cas.cycle(st_cycle, cfg_cycle)
assert switched == ["next"], switched
assert "flaggedcur:cur" in (st_cycle.get("trigger_cooldown") or {})
acct = cas.account_cfg_for({"id": "cur", "name": "Current"}, cas.load_config())
assert acct["enabled"] is False and acct["disabled_reason"] == "capacity"
# Cooldown prevents a switch attempt every cycle while still on a flagged account.
cas.cycle(st_cycle, cfg_cycle)
assert switched == ["next"], switched

# ---- 3. active capacity retry banner on a working pane triggers flag+switch ----
reset()
write_config({})
switched.clear()
dispatch_calls = []
cas._resume_dispatch = lambda affected, cfg_: dispatch_calls.append(dict(affected)) or ([], [])
cas.codex_panes = lambda: [{"pane": "p1", "session": None, "status": "working",
                            "cwd": "/tmp/proj"}]
cas._pane_screen_text = lambda pane: (
    "• Reconnecting... 2/5\n"
    "  └ Selected model is at capacity. Please try a different model.\n")
cas.pane_marker_hit = lambda pane: False
cas.pane_capacity_hit = lambda pane: True
cas.resolve_unregistered_session = lambda cwd, exclude: "sid1"
reported = []
cas.report_agent_session = lambda pane, sid: reported.append((pane, sid)) or True
st_cap = {}
cas.cycle(st_cap, cfg_cycle)
assert dispatch_calls and dispatch_calls[0] == {"p1": "sid1"}, dispatch_calls
assert switched == ["next"], switched
assert reported == [("p1", "sid1")], reported
acct = cas.account_cfg_for({"id": "cur", "name": "Current"}, cas.load_config())
assert acct["enabled"] is False and acct["disabled_reason"] == "capacity"
assert "cur" in cas._flagged_active(st_cap)

# Manual cancel clears the cooldowns, so the same active banner re-marks
# and switches again on the next cycle.
assert cas._unflag_account("cur") is True
acct = cas.account_cfg_for({"id": "cur", "name": "Current"}, cas.load_config())
assert acct.get("enabled") is True and "disabled_reason" not in acct
st_cap = cas.load_state()
assert "cur" not in cas._flagged_active(st_cap)
cas.cycle(st_cap, cfg_cycle)
assert switched == ["next", "next"], switched
acct = cas.account_cfg_for({"id": "cur", "name": "Current"}, cas.load_config())
assert acct["enabled"] is False and acct["disabled_reason"] == "capacity"
assert "cur" in cas._flagged_active(st_cap)

# Re-enable marks the account active again but keeps the mark; the cycle must
# not re-disable it or switch away from it.
cas._enable_account("cur")
acct = cas.account_cfg_for({"id": "cur", "name": "Current"}, cas.load_config())
assert acct["enabled"] is True and acct["disabled_reason"] == "capacity"
st_cap = cas.load_state()
cas.cycle(st_cap, cfg_cycle)
assert switched == ["next", "next"], switched
acct = cas.account_cfg_for({"id": "cur", "name": "Current"}, cas.load_config())
assert acct["enabled"] is True and acct["disabled_reason"] == "capacity"
assert "cur" in cas._flagged_active(st_cap)
assert cas._flagged_blocked(cas.load_config(), st_cap) == set()

print("ALL DAEMON/RECONCILE TESTS PASSED")
