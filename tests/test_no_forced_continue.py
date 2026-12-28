"""No forced continue: parked retries, live dialogs and resume watches must
never overwrite a composer the user is typing in, resume a manually
interrupted turn, or continue a session that already completed cleanly."""
import importlib.machinery
import importlib.util
import json
import os
import tempfile
import time
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_tmp = tempfile.mkdtemp(prefix="cas-no-force-test-")
os.environ["CODEX_AUTO_SWITCH_STATE_DIR"] = os.path.join(_tmp, "state")
os.environ["CODEX_AUTO_SWITCH_CONFIG"] = os.path.join(_tmp, "config.json")

loader = importlib.machinery.SourceFileLoader("cas", os.path.join(ROOT, "codex-auto-switch"))
spec = importlib.util.spec_from_loader("cas", loader)
cas = importlib.util.module_from_spec(spec)
loader.exec_module(cas)
cas.log = lambda *a, **k: None
cas.DRY_RUN = False
cas.save_state = lambda st: None
cas._is_slot_backend = lambda cfg=None: False
cas._non_official_pause_active = lambda cfg: False
cas.current_provider_id = lambda: "acc1"
cas.official_providers = lambda: [("acc1", "Cur")]
cas.account_email = lambda pid, name="": "a@example.com"
cas._pane_tui_info = lambda pane: None
cas.pane_status = lambda pane: {"agent_status": "idle"}
cas.time.sleep = lambda s: None

NOW = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
CFG = {"auto_continue": True, "continue_prompt": "continue", "resume_backend": "auto"}
CAND = {"id": "acc2", "name": "Next"}
STARTED = {"type": "task_started"}
OK = {"type": "task_complete"}
ABORT = {"type": "turn_aborted", "reason": "interrupted"}
LIMIT = {"type": "task_complete",
         "error": {"codex_error_info": "usage_limit_exceeded", "message": "hit limit"}}


def ev(payload):
    return json.dumps({"timestamp": NOW, "type": "event_msg", "payload": payload}) + "\n"


def write_rollout(name, payloads):
    p = os.path.join(_tmp, name)
    with open(p, "w", encoding="utf-8") as f:
        for pl in payloads:
            f.write(ev(pl))
    return p


def append_event(path, payload):
    with open(path, "a", encoding="utf-8") as f:
        f.write(ev(payload))


limit_r = write_rollout("limit.jsonl", [STARTED, LIMIT])
ok_r = write_rollout("ok.jsonl", [STARTED, OK])
abort_r = write_rollout("abort.jsonl", [STARTED, LIMIT, STARTED, ABORT])
no_term_r = write_rollout("no-term.jsonl", [STARTED])

screen = {"pane1": ""}
live_session = {"pane1": "sid1"}
calls = []


class R:
    def __init__(self, rc=0, out=""):
        self.returncode = rc
        self.stdout = out
        self.stderr = ""


def fake_run(cmd, timeout=60, **k):
    calls.append(list(cmd))
    return R(0, "")


cas.run = fake_run
cas._pane_visible_text = lambda pane: screen.get(pane, "")
cas._pane_screen_text = lambda pane: screen.get(pane, "")
cas._pane_live_session = lambda pane: live_session.get(pane, "")
cas.thread_info = lambda sid: {
    "sid1": (limit_r, "/tmp"),
    "sid-ok": (ok_r, "/tmp"),
    "sid-abort": (abort_r, "/tmp"),
    "sid-now": (no_term_r, "/tmp"),
}.get(sid)


def prompts():
    return [c for c in calls if c[:3] == ["herdr", "agent", "prompt"]]


def sends():
    return [c for c in calls if "send-keys" in c]


# ---- 1. composer input detection ----
_FOOTER = "  GPT-6.3 Astra medium · Context 32% left\n  ← for agents · ? for shortcuts"
assert cas._pane_composer_has_input("pane1") is False
screen["pane1"] = "› Ask Codex to do anything\n\n" + _FOOTER
assert cas._pane_composer_has_input("pane1") is False
screen["pane1"] = "› 帮我检查这段电路图\n" + _FOOTER
assert cas._pane_composer_has_input("pane1") is True
# Live limit dialog selection rows use the same `›` prefix but no composer footer.
screen["pane1"] = ("  Usage limit reached\n  Request a limit increase from your owner to continue using codex.\n"
                   "  1. Yes (y)\n› 2. No (default) (n)\n\n  enter select · esc back")
assert cas._pane_composer_has_input("pane1") is False
# Transcript user messages (`› continue`) are not the composer either.
screen["pane1"] = "› continue\n    ▸ Ran 2 commands\n› Ask Codex to do anything\n\n" + _FOOTER
assert cas._pane_composer_has_input("pane1") is False
_agents_screen = ("  Command Center  ^g    │ › preview\n"
                  "   All 14   Needs you 0  │   text\n")
screen["pane1"] = _agents_screen
assert cas._pane_composer_has_input("pane1") is False
screen["pane1"] = "› Ask a follow-up question"
assert cas._pane_composer_has_input("pane1") is False

# A user typing in the composer gets neither `n + enter` nor `continue`.
screen["pane1"] = ("Request a limit increase\nenter select · esc back\n"
                   "› 我正在输入新需求\n" + _FOOTER)
calls.clear()
st = {}
cas._resume_herdr_panes(["pane1"], CAND, "", CFG, st=st,
                        pane_sessions={"pane1": "sid1"})
assert prompts() == [] and sends() == [], calls
assert st.get("pending_continue", {}).get("pane1", {}).get("sid") == "sid1", st

# Resume watches pause while the user types (no silence resend / queue).
screen["pane1"] = "› 我在写一个新 prompt\n" + _FOOTER
calls.clear()
st_w = {"resume_watch": {"herdr:sid1": {
    "kind": "herdr", "pane": "pane1", "sid": "sid1", "email": "a@example.com",
    "started": time.time() - 200, "seen_busy": False, "seen_activity": False,
    "rollout_path": limit_r, "rollout_offset": 0, "prompt": "continue",
    "fresh": False, "last_size": os.path.getsize(limit_r),
    "last_grow_ts": time.time() - 30,
}}}
cas.check_resume_watch(st_w, CFG)
assert prompts() == [] and sends() == [], calls
assert "herdr:sid1" in st_w["resume_watch"], st_w
print("composer guard OK")


# ---- 2. live-dialog override must be strictly evidenced ----
LIVE_DIALOG = "Request a limit increase\nenter select · esc back"

# Stale detection buffer only: current visible screen has no dialog.
screen["pane1"] = "› Ask Codex to do anything"
cas._pane_screen_text = lambda pane: LIVE_DIALOG
assert cas._limit_dialog_overrides_rollout("pane1", "sid-ok", ok_r) is False
cas._pane_screen_text = lambda pane: screen.get(pane, "")

# Clean completion + live dialog + DB row matches the pane's live thread.
screen["pane1"] = LIVE_DIALOG
live_session["pane1"] = "sid-ok"
assert cas._limit_dialog_overrides_rollout("pane1", "sid-ok", ok_r) is False
calls.clear()
cas._resume_herdr_panes(["pane1"], CAND, "", CFG, st=None,
                        pane_sessions={"pane1": "sid-ok"})
assert prompts() == [] and sends() == [], calls

# Manual interrupt + live dialog + matching thread: still no continue.
_abort_ts = cas._last_abort_ts(abort_r)
assert _abort_ts is not None
live_session["pane1"] = "sid-abort"
cas.thread_info = lambda sid: {
    "sid1": (limit_r, "/tmp"), "sid-ok": (ok_r, "/tmp"),
    "sid-abort": (abort_r, "/tmp"), "sid-now": (no_term_r, "/tmp"),
}.get(sid)
assert cas._limit_dialog_overrides_rollout("pane1", "sid-abort", abort_r) is False

# Only a stale DB row (live pane thread differs) may override a clean tail.
live_session["pane1"] = "child-session"
assert cas._limit_dialog_overrides_rollout("pane1", "sid-ok", ok_r) is True
calls.clear()
cas._resume_herdr_panes(["pane1"], CAND, "", CFG, st=None,
                        pane_sessions={"pane1": "sid-ok"})
assert prompts(), calls

# No terminal event: live dialog is valid evidence.
assert cas._limit_dialog_overrides_rollout("pane1", "sid-now", no_term_r) is True
screen["pane1"] = ""
live_session["pane1"] = "sid1"
print("live-dialog override OK")


# ---- 3. allow_interrupted requires switch-window evidence ----
assert cas._interrupted_by_switch(abort_r, {"switch_times": [_abort_ts - 10]}) is True
assert cas._interrupted_by_switch(abort_r, {"switch_times": [_abort_ts - 200]}) is False
assert cas._interrupted_by_switch(abort_r, {"switch_times": []}) is False

# Parked pending whose session was manually interrupted afterwards: drop.
pending_abort = write_rollout("pending-abort.jsonl", [STARTED, LIMIT])
tail_code = cas._last_completion_code(pending_abort)
tail_size = os.path.getsize(pending_abort)
append_event(pending_abort, ABORT)  # user manually interrupted afterwards
cas.thread_info = lambda sid: (pending_abort, "/tmp")
calls.clear()
st_pa = {"switch_times": [], "pending_continue": {"pane1": {
    "sid": "sid-pa", "created": time.time() - 200, "last_try": time.time() - 200,
    "rollout_path": pending_abort, "rollout_size": tail_size,
    "tail_code": tail_code, "tail_size": tail_size,
}}}
cas.retry_pending_continues(st_pa, CFG)
assert "pane1" not in st_pa.get("pending_continue", {}), st_pa
assert prompts() == [] and sends() == [], calls

# Reconnect recovery no longer treats a bare interrupted tail as resumable.
calls.clear()
cas._reconnect_continue_after(
    {"switch_times": [], "pending_continue": {"pane1": {
        "sid": "sid-abort", "created": time.time() - 60,
        "last_try": time.time() - 60,
        "tail_code": "usage_limit_exceeded", "tail_size": 0}}},
    CFG, "pane1", "sid-abort")
assert prompts() == [], calls

# With recorded switch-window evidence, the abort is still resumed.
calls.clear()
cas.thread_info = lambda sid: (abort_r, "/tmp")
cas._reconnect_continue_after({"switch_times": [_abort_ts - 10]}, CFG,
                              "pane1", "sid-abort")
assert prompts(), calls
print("switch-window abort evidence OK")


# ---- 4. pending_continue tail fingerprint ----
pending_ok = write_rollout("pending-ok.jsonl", [STARTED, LIMIT])
cas.thread_info = lambda sid: (pending_ok, "/tmp")
st_add = {}
cas._pending_continue_add(st_add, "pane1", "sid-p")
ent = st_add["pending_continue"]["pane1"]
assert ent["tail_code"] == "usage_limit_exceeded", ent
assert ent["tail_size"] == os.path.getsize(pending_ok), ent

append_event(pending_ok, OK)
assert cas._pending_continue_superseded(ent, pending_ok) is True
calls.clear()
st_add["pending_continue"]["pane1"]["last_try"] = time.time() - 200
cas.retry_pending_continues(st_add, CFG)
assert "pane1" not in st_add.get("pending_continue", {}), st_add
assert prompts() == [] and sends() == [], calls

# A later manual interrupt also supersedes, unless inside a switch window.
pending_ab2 = write_rollout("pending-ab2.jsonl", [STARTED, LIMIT])
cas.thread_info = lambda sid: (pending_ab2, "/tmp")
st_ab2 = {}
cas._pending_continue_add(st_ab2, "pane1", "sid-p")
ent2 = st_ab2["pending_continue"]["pane1"]
append_event(pending_ab2, ABORT)
assert cas._pending_continue_superseded(ent2, pending_ab2, {"switch_times": []}) is True
assert cas._pending_continue_superseded(
    ent2, pending_ab2, {"switch_times": [cas._last_abort_ts(pending_ab2) - 5]}) is False
print("pending tail fingerprint OK")

print("ALL NO-FORCED-CONTINUE TESTS PASSED")
