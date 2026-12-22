"""After an account switch continued a session onto the new account, a
degraded verdict on that account must: interrupt the continued turn BEFORE
switching away, then continue it only after the healthy account is active.
No candidate (or no resume configured, or the user already interrupted the
turn) means no interrupt and no carry."""
import importlib.machinery
import importlib.util
import json
import os
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_tmp = tempfile.mkdtemp(prefix="cas-degrade-carry-test-")
os.environ["CODEX_AUTO_SWITCH_STATE_DIR"] = os.path.join(_tmp, "state")
os.environ["CODEX_AUTO_SWITCH_CONFIG"] = os.path.join(_tmp, "config.json")

loader = importlib.machinery.SourceFileLoader("cas", os.path.join(ROOT, "codex-auto-switch"))
spec = importlib.util.spec_from_loader("cas", loader)
cas = importlib.util.module_from_spec(spec)
loader.exec_module(cas)
cas.log = lambda *a, **k: None
cas.DRY_RUN = False

LIMIT = {"type": "task_complete", "last_agent_message": None,
         "error": {"codex_error_info": "usage_limit_exceeded", "message": "hit your usage limit"}}
ABORT = {"type": "turn_aborted", "reason": "interrupted"}
STARTED = {"type": "task_started"}


def write_rollout(name, payloads):
    p = os.path.join(_tmp, name)
    with open(p, "w", encoding="utf-8") as f:
        for pl in payloads:
            f.write(json.dumps({"type": "event_msg", "payload": pl}) + "\n")
    return p


def append_abort(path):
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps({"type": "event_msg", "payload": ABORT}) + "\n")


calls = []
terminated = []
spawned = []
state = {"esc_done": False, "rollouts": {}}


class _R:
    def __init__(self, rc=0, out=""):
        self.returncode = rc
        self.stdout = out
        self.stderr = ""


def fake_run(cmd, timeout=60, **kw):
    calls.append(list(cmd))
    if cmd[:3] == ["herdr", "agent", "send-keys"] and "esc" in cmd:
        state["esc_done"] = True
        append_abort(state["rollouts"]["sid-pane"])
    return _R()


def fake_pane_status(pane):
    return {"agent_status": "working" if not state["esc_done"] else "idle"}


_orig_sleep = cas.time.sleep
cas.time.sleep = lambda s: None
cas.run = fake_run
cas.pane_status = fake_pane_status
cas.official_providers = lambda: [("cur", "Current"), ("next", "Next")]
cas.account_email = lambda pid, name="": {"cur": "cur@x.test", "next": "next@x.test"}.get(pid, name or pid)
cas.current_provider_id = lambda: "cur"
cas._auto_disable_account = lambda *a, **k: None
cas._notify_exhausted = lambda *a, **k: True
cas._flagged_active = lambda *a, **k: {}
cas._switch_guard_tripped = lambda st_, cfg_: False
cas.run_merge_after_switch = lambda cfg_: None
cas.restart_daemon_verified = lambda: True
cas.notify_switch = lambda *a, **k: None
cas._schedule_degrade_check = lambda *a, **k: None
cas._invalidate_quota_snapshot = lambda: None
cas._bump_account_event = lambda *a, **k: None
cas._session_tui_pids = lambda sid, cwd="": []
cas._terminate_pids = lambda pids: terminated.extend(pids)
cas._try_spawn_exec = lambda sid, st_: spawned.append(sid) or True
cas._is_subagent_thread = lambda sid: False
cas._session_title = lambda sid: "T"


def reset(pane_payloads, tag):
    calls.clear(); terminated.clear(); spawned.clear()
    state["esc_done"] = False
    pane_r = write_rollout(f"pane-{tag}.jsonl", pane_payloads)
    exec_r = write_rollout(f"exec-{tag}.jsonl", [LIMIT])
    state["rollouts"] = {"sid-pane": pane_r, "sid-exec": exec_r}
    cas.thread_info = lambda sid: (state["rollouts"].get(sid), "/tmp/proj") if sid in state["rollouts"] else None


def make_st(pane_r):
    return {
        "resume_watch": {"herdr:sid-pane": {
            "kind": "herdr", "pane": "pane1", "sid": "sid-pane", "email": "cur@x.test",
            "started": time.time(), "seen_busy": True, "rollout_path": pane_r,
            "rollout_offset": 0, "prompt": "continue", "fresh": False}},
        "exec_running": {"sid-exec": {"pid": 424242, "started": time.time(), "log": "", "email": ""}},
        "exec_pending": {},
    }


def idx_of(pred):
    for i, c in enumerate(calls):
        if pred(c):
            return i
    return -1


BASE_CFG = {"auto_continue": True, "continue_prompt": "continue",
            "resume_backend": "auto", "auto_switch": True,
            "auto_switch_on_degraded": True, "max_switches_per_hour": 0,
            "quota_refresh_mode": "smart", "restart_daemon": True}
CAND = [{"id": "next", "name": "Next", "five": 10, "seven": 10}]

# ---- A. degraded verdict: interrupt BEFORE switch, continue AFTER ----
reset([STARTED, LIMIT], "a")
cas._smart_select_candidates = lambda st_, cfg_, exclude=None: ([], list(CAND))
st = make_st(state["rollouts"]["sid-pane"])
ok = cas.handle_flagged(st, {}, dict(BASE_CFG), reason="degraded")
assert ok is True
i_esc = idx_of(lambda c: c[:3] == ["herdr", "agent", "send-keys"] and "esc" in c)
i_switch = idx_of(lambda c: c[0] == "cc-switch")
i_prompt = idx_of(lambda c: c[:3] == ["herdr", "agent", "prompt"] and "continue" in c)
assert 0 <= i_esc < i_switch < i_prompt, calls
assert terminated == [424242], terminated
assert spawned == ["sid-exec"], spawned
assert st["exec_pending"]["sid-exec"]["force"] is True, st.get("exec_pending")
assert "sid-exec" not in st.get("exec_running", {}), st.get("exec_running")
assert not st.get("degrade_carry"), st.get("degrade_carry")

# ---- B. no candidate: no interrupt, no carry, watch untouched ----
reset([STARTED, LIMIT], "b")
cas._smart_select_candidates = lambda st_, cfg_, exclude=None: ([], [])
st = make_st(state["rollouts"]["sid-pane"])
ok = cas.handle_flagged(st, {}, dict(BASE_CFG), reason="degraded")
assert ok is False
assert idx_of(lambda c: "esc" in c) == -1, calls
assert terminated == [] and spawned == []
assert not st.get("degrade_carry")
assert "herdr:sid-pane" in st.get("resume_watch", {})

# ---- C. user already interrupted the continued turn: not carried ----
reset([LIMIT, STARTED, ABORT], "c")
cas._smart_select_candidates = lambda st_, cfg_, exclude=None: ([], list(CAND))
st = make_st(state["rollouts"]["sid-pane"])
st["exec_running"] = {}
ok = cas.handle_flagged(st, {}, dict(BASE_CFG), reason="degraded")
assert ok is True  # the switch itself still happens
assert idx_of(lambda c: "esc" in c) == -1, calls
assert idx_of(lambda c: c[:3] == ["herdr", "agent", "prompt"]) == -1, calls
assert not st.get("degrade_carry")

# ---- D. auto_continue off: switch happens, but nothing is interrupted ----
reset([STARTED, LIMIT], "d")
cas._smart_select_candidates = lambda st_, cfg_, exclude=None: ([], list(CAND))
st = make_st(state["rollouts"]["sid-pane"])
cfg_d = dict(BASE_CFG, auto_continue=False)
ok = cas.handle_flagged(st, {}, cfg_d, reason="degraded")
assert ok is True
assert idx_of(lambda c: c[0] == "cc-switch") >= 0, calls
assert idx_of(lambda c: "esc" in c) == -1, calls
assert terminated == [] and spawned == []
assert not st.get("degrade_carry")

cas.time.sleep = _orig_sleep
print("ALL DEGRADE-CARRY TESTS PASSED")
