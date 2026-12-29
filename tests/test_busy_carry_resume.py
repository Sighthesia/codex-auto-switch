"""A busy TUI interrupted by a switch (another pane hit the limit) must be
continued afterwards: a dangling turn (task_started, no terminal event —
daemon killed before flushing turn_aborted) counts as interrupted for
allow-listed sids, a wedged 'working' pane is settled with Escape when the
rollout proves the turn is over, and a continue that still cannot be sent
is persisted (pending_continue) and retried by later cycles instead of
being silently dropped. A cleanly finished turn is never continued."""
import importlib.machinery
import importlib.util
import json
import os
import tempfile
import time
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_tmp = tempfile.mkdtemp(prefix="cas-busy-carry-test-")
os.environ["CODEX_AUTO_SWITCH_STATE_DIR"] = os.path.join(_tmp, "state")
os.environ["CODEX_AUTO_SWITCH_CONFIG"] = os.path.join(_tmp, "config.json")

loader = importlib.machinery.SourceFileLoader("cas", os.path.join(ROOT, "codex-auto-switch"))
spec = importlib.util.spec_from_loader("cas", loader)
cas = importlib.util.module_from_spec(spec)
loader.exec_module(cas)
cas.log = lambda *a, **k: None
cas.DRY_RUN = False
cas.account_email = lambda pid, name="": "a@example.com"
cas.current_provider_id = lambda: "acc1"
cas.official_providers = lambda: [("acc1", "Cur"), ("acc2", "Next")]

NOW_ISO = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def ev(payload):
    return json.dumps({"timestamp": NOW_ISO, "type": "event_msg", "payload": payload})


def write_rollout(name, payloads):
    p = os.path.join(_tmp, name)
    with open(p, "w", encoding="utf-8") as f:
        for pl in payloads:
            f.write(ev(pl) + "\n")
    return p


OK = {"type": "task_complete"}
ABORT = {"type": "turn_aborted", "reason": "interrupted"}
STARTED = {"type": "task_started"}
LIMIT = {"type": "task_complete", "error": {"codex_error_info": "usage_limit_exceeded", "message": "limit"}}

dangling = write_rollout("dangling.jsonl", [STARTED, OK, STARTED])       # killed mid-turn, no abort flushed
aborted = write_rollout("aborted.jsonl", [STARTED, OK, STARTED, ABORT])  # abort flushed
ok_done = write_rollout("ok.jsonl", [STARTED, OK])                       # cleanly finished

assert cas._rollout_turn_active(dangling) is True
assert cas._rollout_turn_active(ok_done) is False
assert cas._last_completion_code(dangling) == ""  # previous turn's ok is the last terminal seen


class _R:
    def __init__(self, rc=0, out=""):
        self.returncode = rc
        self.stdout = out
        self.stderr = ""


class Harness:
    """Stubs run/pane_status/sleep; status can flip to idle once an
    'escape' send-keys lands (wedged-pane settle)."""

    def __init__(self, status="idle", settle_on_escape=False):
        self.cmds = []
        self.status = status
        self.settle = settle_on_escape
        self.escaped = False

    def run(self, cmd, timeout=60, **k):
        self.cmds.append(list(cmd))
        if "escape" in cmd:
            self.escaped = True
        return _R()

    def pane_status(self, pane):
        st = "idle" if (self.settle and self.escaped) else self.status
        return {"agent_status": st}

    def prompts(self):
        return [c for c in self.cmds if c[:3] == ["herdr", "agent", "prompt"]]

    def escapes(self):
        return [c for c in self.cmds if "send-keys" in c and "escape" in c]


orig = {k: getattr(cas, k) for k in ("run", "pane_status", "thread_info")}
orig_sleep = cas.time.sleep
CFG = {"continue_prompt": "continue", "auto_continue": True, "resume_backend": "auto"}
CAND = {"id": "acc2", "name": "Next"}


def resume(h, path, allow=None, st=None):
    cas.run, cas.pane_status = h.run, h.pane_status
    cas.thread_info = lambda sid: (path, "/tmp/proj")
    cas.time.sleep = lambda s: None
    try:
        cas._resume_herdr_panes(["pane1"], CAND, "", CFG, st=st if st is not None else {},
                                pane_sessions={"pane1": "sid1"}, allow_interrupted=allow)
    finally:
        cas.run, cas.pane_status, cas.thread_info = orig["run"], orig["pane_status"], orig["thread_info"]
        cas.time.sleep = orig_sleep


# ---- 1. dangling turn + allow-listed (busy carry) -> prompted ----
h = Harness()
resume(h, dangling, allow={"sid1"})
assert h.prompts(), h.cmds

# ---- 2. dangling turn without allow -> not prompted (control) ----
h = Harness()
resume(h, dangling)
assert not h.prompts(), h.cmds

# ---- 3. cleanly finished turn + allow -> never prompted ----
h = Harness()
resume(h, ok_done, allow={"sid1"})
assert not h.prompts(), h.cmds

# ---- 4. wedged 'working' pane, rollout aborted -> escape settles, prompted ----
h = Harness(status="working", settle_on_escape=True)
resume(h, aborted, allow={"sid1"})
assert h.escapes(), h.cmds
assert h.prompts(), h.cmds

# ---- 5. wedged forever + allow -> no prompt, but persisted for retry ----
# Transient parking must not pop a "resume failed" notice: the pending
# retry usually succeeds on a later cycle.
_notify_calls = []
_orig_notify_failed = cas._notify_resume_failed
cas._notify_resume_failed = lambda st_, body: _notify_calls.append(body)
try:
    h = Harness(status="working")
    st = {}
    resume(h, aborted, allow={"sid1"}, st=st)
finally:
    cas._notify_resume_failed = _orig_notify_failed
assert not h.prompts(), h.cmds
assert _notify_calls == [], _notify_calls
assert "pane1" in (st.get("pending_continue") or {}), st
assert st["pending_continue"]["pane1"]["sid"] == "sid1"

# ---- 6. cycle retry dispatches a pending continue once the pane settles ----
def retry(h, path, st):
    cas.run, cas.pane_status = h.run, h.pane_status
    cas.thread_info = lambda sid: (path, "/tmp/proj")
    cas.time.sleep = lambda s: None
    try:
        cas.retry_pending_continues(st, CFG)
    finally:
        cas.run, cas.pane_status, cas.thread_info = orig["run"], orig["pane_status"], orig["thread_info"]
        cas.time.sleep = orig_sleep


st = {"pending_continue": {"pane1": {"sid": "sid1", "created": time.time() - 200,
                                     "last_try": time.time() - 200,
                                     "rollout_path": dangling,
                                     "rollout_size": os.path.getsize(dangling)}}}
h = Harness()
retry(h, dangling, st)
assert h.prompts(), h.cmds
assert "pane1" not in (st.get("pending_continue") or {}), st

# ---- 7. retry drops the entry when a later turn completed ok (user handled it) ----
st = {"pending_continue": {"pane1": {"sid": "sid1", "created": time.time() - 200,
                                     "last_try": time.time() - 200,
                                     "rollout_path": ok_done,
                                     "rollout_size": os.path.getsize(ok_done)}}}
h = Harness()
retry(h, ok_done, st)
assert not h.prompts(), h.cmds
assert "pane1" not in (st.get("pending_continue") or {}), st

# ---- 7b. plain `codex` launch (argv sid empty) still busy-carries via the
# Herdr binding; an argv sid wins over a stale binding ----
_orig_tui_panes = cas._herdr_tui_panes
try:
    cas.thread_info = lambda sid: {"sid1": (dangling, "/tmp/proj"),
                                   "sid-other": (ok_done, "/tmp/proj")}.get(sid)
    cas._herdr_tui_panes = lambda: {"pane1": {"sid": "", "agent_session": "sid1"}}
    assert cas._busy_tui_pane_sessions() == {"pane1": "sid1"}
    cas._herdr_tui_panes = lambda: {"pane1": {"sid": "sid-other", "agent_session": "sid1"}}
    assert cas._busy_tui_pane_sessions() == {}, "argv sid (finished) must win over stale binding"
finally:
    cas._herdr_tui_panes = _orig_tui_panes
    cas.thread_info = orig["thread_info"]

# ---- 7c. plain `codex` launch with a lost Herdr agent_session is resolved
# by cwd and carried when its rollout has a fresh in-flight turn ----
_saved7c = {k: getattr(cas, k) for k in (
    "_herdr_tui_panes", "thread_info", "resolve_unregistered_session",
    "report_agent_session")}
try:
    reported7c = []
    cas._herdr_tui_panes = lambda: {
        "pane1": {"sid": "", "agent_session": "", "cwd": "/tmp/proj"},
        "pane2": {"sid": "sid-other", "agent_session": "", "cwd": "/tmp/proj"},
    }
    cas.thread_info = lambda sid: {"sid1": (dangling, "/tmp/proj"),
                                   "sid-other": (ok_done, "/tmp/proj")}.get(sid)
    seen_exclude = []
    def _resolve(cwd, exclude):
        seen_exclude.append(set(exclude))
        return "sid1" if cwd == "/tmp/proj" else None
    cas.resolve_unregistered_session = _resolve
    cas.report_agent_session = lambda pane, sid: reported7c.append((pane, sid)) or True
    assert cas._busy_tui_pane_sessions() == {"pane1": "sid1"}
    assert reported7c == [("pane1", "sid1")], reported7c
    assert "sid-other" in seen_exclude[0], seen_exclude

    # A stale dangling rollout (old mtime) must not be carried or rebound.
    _mtime = os.path.getmtime(dangling)
    try:
        os.utime(dangling, (time.time() - cas.UNBOUND_BUSY_MAX_AGE_SEC - 60,) * 2)
        reported7c.clear()
        assert cas._busy_tui_pane_sessions() == {}
        assert reported7c == [], reported7c
    finally:
        os.utime(dangling, (_mtime, _mtime))

    # Unresolvable pane stays out of the carry set.
    cas.resolve_unregistered_session = lambda cwd, exclude: None
    assert cas._busy_tui_pane_sessions() == {}
finally:
    for k, v in _saved7c.items():
        setattr(cas, k, v)

# ---- 8. handle_flagged carries other busy TUIs into the switch ----
saved = {k: getattr(cas, k) for k in (
    "_busy_tui_pane_sessions", "switch_and_resume", "_smart_select_candidates",
    "_resume_dispatch", "_collect_degrade_carry", "_auto_disable_account",
    "_flag_switch_policy", "_switch_guard_tripped", "save_state")}
try:
    cas._busy_tui_pane_sessions = lambda: {"pBusy": "sidBusy"}
    cas._smart_select_candidates = lambda st_, cfg_, on_full_scan=None, exclude=None: (
        [], [{"id": "next", "name": "Next", "five": 1, "seven": 1}])
    cas._resume_dispatch = lambda affected, cfg_: (["pHit"], [])
    cas._collect_degrade_carry = lambda st_: {}
    cas._auto_disable_account = lambda *a, **k: None
    cas._flag_switch_policy = lambda cfg_, reason: ("k", True, True)
    cas._switch_guard_tripped = lambda st_, cfg_: False
    cas.save_state = lambda st_: None
    cap = {}
    def fake_switch(cand, pane_ids, st_, cfg_, prev="", exec_sessions=(), pane_sessions=None,
                    allow_interrupted_sids=()):
        cap.update(pane_ids=list(pane_ids), pane_sessions=dict(pane_sessions or {}),
                   allow=set(allow_interrupted_sids or ()))
        return True
    cas.switch_and_resume = fake_switch
    ok = cas.handle_flagged({}, {"pHit": "sidHit"}, dict(CFG, quota_refresh_mode="smart"))
    assert ok is True
    assert "pBusy" in cap["pane_ids"], cap
    assert cap["pane_sessions"].get("pBusy") == "sidBusy", cap
    assert cap["allow"] == {"sidBusy"}, cap
finally:
    for k, v in saved.items():
        setattr(cas, k, v)

print("test_busy_carry_resume OK")
