"""A manually interrupted session (last turn ended turn_aborted) must never
be auto-continued: not after an account switch, not on (re)load/resume, and
not by exec-resume or resume-watch resends. A turn_aborted ending supersedes
any earlier usage-limit/capacity task_complete."""
import importlib.machinery
import importlib.util
import json
import os
import tempfile
import time
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_tmp = tempfile.mkdtemp(prefix="cas-interrupt-test-")
os.environ["CODEX_AUTO_SWITCH_STATE_DIR"] = os.path.join(_tmp, "state")
os.environ["CODEX_AUTO_SWITCH_CONFIG"] = os.path.join(_tmp, "config.json")

loader = importlib.machinery.SourceFileLoader("cas", os.path.join(ROOT, "codex-auto-switch"))
spec = importlib.util.spec_from_loader("cas", loader)
cas = importlib.util.module_from_spec(spec)
loader.exec_module(cas)
cas.log = lambda *a, **k: None
cas.DRY_RUN = False

NOW_ISO = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def ev(payload):
    return json.dumps({"timestamp": NOW_ISO, "type": "event_msg", "payload": payload})


def write_rollout(name, payloads):
    p = os.path.join(_tmp, name)
    with open(p, "w", encoding="utf-8") as f:
        for pl in payloads:
            f.write(ev(pl) + "\n")
    return p


LIMIT = {"type": "task_complete", "error": {"codex_error_info": "usage_limit_exceeded", "message": "hit your usage limit"}}
CAPACITY = {"type": "task_complete", "error": {"codex_error_info": "server_is_overloaded", "message": "Selected model is at capacity"}}
OK = {"type": "task_complete"}
ABORT = {"type": "turn_aborted", "reason": "interrupted"}
STARTED = {"type": "task_started"}

# ---- 1. last-terminal gates ----
limit_last = write_rollout("limit.jsonl", [STARTED, LIMIT])
assert cas._last_completion_resumable(limit_last) is True
assert cas._last_completion_code(limit_last) == "usage_limit_exceeded"

aborted = write_rollout("aborted.jsonl", [STARTED, LIMIT, STARTED, ABORT])
assert cas._last_completion_resumable(aborted) is False, "abort must supersede the limit"
assert cas._last_completion_code(aborted) == "interrupted"
assert cas._last_completion_error(aborted) == (True, {})

abort_only = write_rollout("abort-only.jsonl", [STARTED, ABORT])
assert cas._last_completion_resumable(abort_only) is False, "abort-only must not fail open (None)"
assert cas._last_completion_code(abort_only) == "interrupted"

cap_aborted = write_rollout("cap-aborted.jsonl", [CAPACITY, STARTED, ABORT])
assert cas._last_completion_resumable(cap_aborted) is False

clean = write_rollout("clean.jsonl", [OK])
assert cas._last_completion_resumable(clean) is False
assert cas._last_completion_code(clean) == ""

assert cas._last_completion_resumable(os.path.join(_tmp, "missing.jsonl")) is None
assert cas._last_completion_code(os.path.join(_tmp, "missing.jsonl")) is None

re_limited = write_rollout("re-limited.jsonl", [LIMIT, STARTED, ABORT, STARTED, LIMIT])
assert cas._last_completion_resumable(re_limited) is True, "a fresh limit after the abort resumes again"

# ---- 2. fresh-event scans (load/resume detection) ----
since = time.time() - 3600
assert cas._tail_has_fresh_limit_event(limit_last, since) is True
assert cas._tail_has_fresh_limit_event(aborted, since) is False
assert cas._tail_has_fresh_capacity_event(cap_aborted, since) is False
assert cas._tail_has_fresh_capacity_event(write_rollout("cap.jsonl", [CAPACITY]), since) is True

# ---- 3. scan_rollouts supersession within one chunk ----
cas.rollout_paths = lambda ids: {sid: aborted for sid in ids}
st = {"rollout_offsets": {"sid1": 0}}
hit, flagged = cas.scan_rollouts(st, ["sid1"])
assert not hit and not flagged, (hit, flagged)

cas.rollout_paths = lambda ids: {sid: re_limited for sid in ids}
st = {"rollout_offsets": {"sid1": 0}}
hit, flagged = cas.scan_rollouts(st, ["sid1"])
assert hit == {"sid1"}, hit

# ---- 4. rollout-tail-since used by the resume watch ----
# The watch offset is captured when the prompt is sent, so the first ending
# event after it is the resumed turn's own: an abort there reads as {}
# (ended, not resumable) instead of None (still running).
assert cas._rollout_completion_error_since(abort_only, 0) == {}
assert cas._rollout_completion_error_since(abort_only, os.path.getsize(abort_only)) is None

# ---- 5. pane prompt gate: interrupted pane gets no continue ----
class _R:
    def __init__(self, rc=0, out=""):
        self.returncode = rc
        self.stdout = out
        self.stderr = ""


prompts = []
orig_run, orig_status, orig_sleep = cas.run, cas.pane_status, cas.time.sleep
try:
    cas.run = lambda cmd, timeout=60, **k: (prompts.append(list(cmd)), _R())[1]
    cas.pane_status = lambda pane: {"agent_status": "idle"}
    cas.time.sleep = lambda s: None
    cas.thread_info = lambda sid: (aborted, "/tmp/proj")
    cas.account_email = lambda pid, name="": "a@example.com"
    cas._resume_herdr_panes(["pane1"], {"id": "acc2", "name": "Next"}, "",
                            {"continue_prompt": "continue"}, st={},
                            pane_sessions={"pane1": "sid1"})
    assert not [c for c in prompts if c[:3] == ["herdr", "agent", "prompt"]], prompts

    # Control: a session whose last turn really ended on the limit is prompted.
    prompts.clear()
    cas.thread_info = lambda sid: (limit_last, "/tmp/proj")
    cas._resume_herdr_panes(["pane1"], {"id": "acc2", "name": "Next"}, "",
                            {"continue_prompt": "continue"}, st=None,
                            pane_sessions={"pane1": "sid1"})
    assert [c for c in prompts if c[:3] == ["herdr", "agent", "prompt"]], prompts

    # A stale usage-limit banner in scrollback must not override a clean
    # completion; nor may a live dialog when the DB row describes the pane's
    # live thread (a clean completion or manual interrupt is authoritative).
    screen_text = ["You've hit your usage limit. Try again later.\nordinary transcript"]
    def _screen_run(cmd, timeout=60, **k):
        prompts.append(list(cmd))
        if cmd[:3] == ["herdr", "pane", "read"]:
            return _R(0, screen_text[0])
        return _R()
    cas.run = _screen_run
    prompts.clear()
    cas.thread_info = lambda sid: (clean, "/tmp/proj")
    cas._resume_herdr_panes(["pane1"], {"id": "acc2", "name": "Next"}, "",
                            {"continue_prompt": "continue"}, st=None,
                            pane_sessions={"pane1": "sid1"})
    assert not [c for c in prompts if c[:3] == ["herdr", "agent", "prompt"]], prompts

    screen_text[0] = ("Request a limit increase\n"
                      "enter select · esc back")
    prompts.clear()
    cas._resume_herdr_panes(["pane1"], {"id": "acc2", "name": "Next"}, "",
                            {"continue_prompt": "continue"}, st=None,
                            pane_sessions={"pane1": "sid1"})
    assert not [c for c in prompts if c[:3] == ["herdr", "agent", "prompt"]], prompts
    assert not [c for c in prompts if "send-keys" in c], prompts

    # A live dialog may only override when the DB row points at a stale
    # parent rollout (the pane's live thread is a different session).
    _orig_live = cas._pane_live_session
    cas._pane_live_session = lambda pane: "child-session"
    try:
        prompts.clear()
        cas._resume_herdr_panes(["pane1"], {"id": "acc2", "name": "Next"}, "",
                                {"continue_prompt": "continue"}, st=None,
                                pane_sessions={"pane1": "sid1"})
        assert [c for c in prompts if c[:3] == ["herdr", "agent", "prompt"]], prompts
    finally:
        cas._pane_live_session = _orig_live
finally:
    cas.run, cas.pane_status, cas.time.sleep = orig_run, orig_status, orig_sleep

# ---- 6. exec-resume gate ----
cas.thread_info = lambda sid: (aborted, "/tmp/proj")
st_exec = {}
assert cas.exec_resume_session("sid1", {"id": "acc2", "name": "Next"}, "", st_exec,
                               {"continue_prompt": "continue"}) is False
assert not st_exec.get("exec_pending"), st_exec

# ---- 7. switch_and_resume pre-filter covers slot safe-mode fresh handoffs ----
_orig = {k: getattr(cas, k) for k in (
    "slot_activate", "slot_daemon_running", "_resume_herdr_panes",
    "exec_resume_session", "notify_switch", "_schedule_degrade_check",
    "_invalidate_quota_snapshot", "_bump_account_event",
    "_slot_migration_allowed", "_slot_active", "thread_info")}
resume_calls = []
try:
    cas.slot_activate = lambda sid, cfg, st, migrate_sessions=(), migrate_closed=False: (True, "ok")
    cas.slot_daemon_running = lambda sid, cfg: True
    cas._resume_herdr_panes = lambda *a, **k: resume_calls.append(("pane", a[0] if a else k.get("pane_ids")))
    cas.exec_resume_session = lambda *a, **k: resume_calls.append(("exec", a[0] if a else k.get("sid")))
    cas.notify_switch = lambda *a, **k: None
    cas._schedule_degrade_check = lambda *a, **k: None
    cas._invalidate_quota_snapshot = lambda: None
    cas._bump_account_event = lambda *a, **k: None
    cas._slot_migration_allowed = lambda *a, **k: True
    cas._slot_active = lambda: "slot-01"
    cas.thread_info = lambda sid: (aborted, "/tmp/proj")
    cfg = {"account_backend": "slot", "continue_prompt": "continue",
           "auto_continue": True, "resume_backend": "auto",
           "max_switches_per_hour": 0, "slot_migrate_sessions_on_switch": False}
    ok = cas.switch_and_resume({"id": "slot-02", "name": "slot-02", "five": 10, "seven": 10},
                               ["pane1"], {}, cfg, exec_sessions=("sid1",),
                               pane_sessions={"pane1": "sid1"})
    assert ok is True
    # The interrupted pane/exec session are dropped before resume dispatch
    # (_resume_herdr_panes may still be invoked with an empty pane list).
    assert all(not panes for kind, panes in resume_calls if kind == "pane"), resume_calls
    assert not [c for c in resume_calls if c[0] == "exec"], resume_calls
finally:
    for k, v in _orig.items():
        setattr(cas, k, v)

print("ALL MANUAL-INTERRUPT TESTS PASSED")
