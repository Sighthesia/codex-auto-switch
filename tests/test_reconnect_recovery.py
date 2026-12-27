"""Reconnect recovery: catch every Codex reconnect screen wording (including
working panes and in-progress banners), retry Ctrl+R per pane, continue
only evidenced resumable sessions once recovered, defer pending continues
while reconnecting, and preserve release symlinks when sharing runtimes."""
import importlib.machinery
import importlib.util
import json
import os
import shutil
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_tmp = Path(tempfile.mkdtemp(prefix="cas-reconnect-test-"))
os.environ["HOME"] = str(_tmp / "home")
os.environ["CODEX_AUTO_SWITCH_STATE_DIR"] = str(_tmp / "state")
os.environ["CODEX_AUTO_SWITCH_CONFIG"] = str(_tmp / "config.json")
os.environ.pop("CODEX_HOME", None)
os.environ.pop("CODEX_SLOTS_DIR", None)

loader = importlib.machinery.SourceFileLoader("cas_reconn", str(ROOT / "codex-auto-switch"))
spec = importlib.util.spec_from_loader("cas_reconn", loader)
cas = importlib.util.module_from_spec(spec)
loader.exec_module(cas)
cas.log = lambda *a, **k: None
cas.DRY_RUN = False
cas.save_state = lambda st: None
cas._non_official_pause_active = lambda cfg: False
cas._is_slot_backend = lambda cfg: False
cas.daemon_running = lambda: True
cas.cleanup_stale_daemon_sockets = lambda codex_home=None: 0
cas.current_provider_id = lambda: "acc1"
cas.official_providers = lambda: [("acc1", "Cur")]
cas.account_email = lambda pid, name="": "a@example.com"


class R:
    def __init__(self, rc=0, out=""):
        self.returncode = rc
        self.stdout = out
        self.stderr = ""


screen_map = {}
send_log = []
prompts = []
send_rc = 0


def fake_run(cmd, timeout=60, **k):
    if cmd[:2] == ["herdr", "pane"] and "read" in cmd:
        return R(0, screen_map.get(cmd[3], ""))
    if "send-keys" in cmd:
        send_log.append(list(cmd))
        return R(send_rc)
    if cmd[:3] == ["herdr", "agent", "prompt"]:
        prompts.append(list(cmd))
        return R(0)
    return R(0)


cas.run = fake_run
cas.pane_status = lambda pane: {"agent_status": "idle"}
cas._pane_tui_info = lambda pane: None
_orig_sleep = cas.time.sleep
cas.time.sleep = lambda s: None

# ---- 1. visible-screen markers ----
for txt in [
    "Couldn't reconnect to the app server\nCheck that the server is running.",
    "Automatic reconnect timed out while resuming the conversation.",
    "Automatic reconnect failed",
    "Automatic reconnect could not restore this session.",
    "Couldn't reconnect to the server",
    "Could not reconnect to the app server",
]:
    assert cas._pane_reconnect_phase_text(txt) == "failed", txt
for txt in [
    "• Reconnecting to server… (25s)",
    "• Reconnecting to server... (3s)",
    "Reconnecting...",
]:
    assert cas._pane_reconnect_phase_text(txt) == "reconnecting", txt
assert cas._pane_reconnect_phase_text("normal conversation text") == ""
print("markers OK")

# ---- 2. sweep retries every pane, including working-status panes ----
screen_map.clear()
send_log.clear()
now = 1_800_000_000.0
screen_map["p1"] = "Couldn't reconnect to the app server\n1. Try again"
screen_map["p2"] = "• Reconnecting to server… (23s)"
panes = [
    {"pane": "p1", "session": "sid1", "status": "working"},
    {"pane": "p2", "session": "sid2", "status": "idle"},
]
st = {}
cas.reconnect_sweep(st, {"trigger_cooldown_sec": 600}, panes, {}, now=now)
assert any("p1" in c and "ctrl+r" in c for c in send_log), send_log
assert not any("p2" in c for c in send_log), send_log  # grace period first
assert "p1" in st.get("reconnect_watch", {}) and "p2" in st.get("reconnect_watch", {}), st
send_log.clear()
cas.reconnect_sweep(st, {"trigger_cooldown_sec": 600}, panes, {}, now=now + 20)
assert any("p2" in c and "ctrl+r" in c for c in send_log), send_log
assert not any("p1" in c for c in send_log), send_log  # p1 within retry cooldown
assert st["reconnect_watch"]["p2"]["attempts"] == 1, st["reconnect_watch"]
assert st["reconnect_watch"]["p1"]["attempts"] == 1, st["reconnect_watch"]
send_log.clear()
cas.reconnect_sweep(st, {"trigger_cooldown_sec": 600}, panes, {}, now=now + 70)
assert any("p1" in c and "ctrl+r" in c for c in send_log), send_log
assert st["reconnect_watch"]["p1"]["attempts"] == 2, st["reconnect_watch"]

# failed send still records attempt and retries after cooldown
screen_map.clear(); screen_map["p3"] = "Automatic reconnect failed"
send_log.clear(); send_rc = 1
st3 = {}
cas.reconnect_sweep(st3, {"trigger_cooldown_sec": 600},
                     [{"pane": "p3", "session": "sid3", "status": "idle"}], {}, now=now)
assert any("p3" in c for c in send_log), send_log
assert st3["reconnect_watch"]["p3"]["attempts"] == 1
send_log.clear()
cas.reconnect_sweep(st3, {"trigger_cooldown_sec": 600},
                     [{"pane": "p3", "session": "sid3", "status": "idle"}], {}, now=now + 5)
assert not send_log, send_log  # within cooldown
cas.reconnect_sweep(st3, {"trigger_cooldown_sec": 600},
                     [{"pane": "p3", "session": "sid3", "status": "idle"}], {}, now=now + 70)
assert any("p3" in c for c in send_log), send_log
assert st3["reconnect_watch"]["p3"]["attempts"] == 2
send_rc = 0
print("retry sweep OK")

# ---- rollout fixtures ----
NOW_ISO = "2026-12-27T00:00:00Z"


def write_rollout(name, payloads):
    p = _tmp / name
    with open(p, "w", encoding="utf-8") as f:
        for pl in payloads:
            f.write(json.dumps({"timestamp": NOW_ISO, "type": "event_msg", "payload": pl}) + "\n")
    os.utime(p, None)
    return str(p)


STARTED = {"type": "task_started"}
OK = {"type": "task_complete"}
LIMIT = {"type": "task_complete", "error": {"codex_error_info": "usage_limit_exceeded", "message": "limit"}}
ABORT = {"type": "turn_aborted", "reason": "interrupted"}
limit_r = write_rollout("limit.jsonl", [STARTED, LIMIT])
active_r = write_rollout("active.jsonl", [OK, STARTED])
abort_r = write_rollout("abort.jsonl", [STARTED, LIMIT, STARTED, ABORT])
clean_r = write_rollout("clean.jsonl", [STARTED, OK])

paths = {"sid-limit": limit_r, "sid-active": active_r,
         "sid-abort": abort_r, "sid-clean": clean_r}
cas.thread_info = lambda sid: (paths.get(sid), "/tmp")
resume_calls = []
_orig_resume_herdr_panes = cas._resume_herdr_panes
cas._resume_herdr_panes = lambda pane_ids, candidate, prev, cfg, st=None, **kw: resume_calls.append(
    (list(pane_ids), dict(kw.get("pane_sessions") or {}), kw.get("allow_interrupted")))


def recover_case(sid, shared_st=None, pane="pane1"):
    resume_calls.clear()
    screen_map.clear()
    screen_map[pane] = "normal conversation"
    st_ = shared_st if shared_st is not None else {
        "reconnect_watch": {pane: {"sid": sid, "first_seen": now - 50,
                                   "last_try": now - 40, "attempts": 1, "phase": "failed"}}
    }
    cas.reconnect_sweep(st_, {"auto_continue": True, "continue_prompt": "continue",
                              "resume_backend": "auto", "trigger_cooldown_sec": 600},
                        [{"pane": pane, "session": sid, "status": "idle"}], {}, now=now)
    return list(resume_calls), st_


# 3. resumable limit session -> continued once (no allow_interrupted needed)
calls, st_out = recover_case("sid-limit")
assert len(calls) == 1 and calls[0][0] == ["pane1"], calls
assert calls[0][1] == {"pane1": "sid-limit"}, calls
assert calls[0][2] is None, calls
assert "reconnect_watch" not in st_out, st_out

# 4. dangling in-flight turn -> continued with allow_interrupted
calls, _ = recover_case("sid-active")
assert len(calls) == 1 and calls[0][2] == {"sid-active"}, calls

# 5. manually interrupted / cleanly finished -> never continued
calls, _ = recover_case("sid-abort")
assert calls == [], calls
calls, _ = recover_case("sid-clean")
assert calls == [], calls

# 6. waiting session -> not continued here
st_wait = {
    "reconnect_watch": {"pane1": {"sid": "sid-limit", "first_seen": now - 50,
                                  "last_try": now - 40, "attempts": 1, "phase": "failed"}},
    "waiting": {"sessions": {"pane1": "sid-limit"}},
}
calls, _ = recover_case("sid-limit", shared_st=st_wait)
assert calls == [], calls

# 7. parked pending_continue on a dirty/interrupted entry continues with allow
st_pend = {
    "reconnect_watch": {"pane1": {"sid": "sid-active", "first_seen": now - 50,
                                  "last_try": now - 40, "attempts": 1, "phase": "failed"}},
    "pending_continue": {"pane1": {"sid": "sid-active", "created": now - 60,
                                   "last_try": now - 50}},
}
calls, _ = recover_case("sid-active", shared_st=st_pend)
assert len(calls) == 1 and calls[0][2] == {"sid-active"}, calls

# 8. existing resume watch suppresses a duplicate continue
st_watched = {
    "reconnect_watch": {"pane1": {"sid": "sid-limit", "first_seen": now - 50,
                                  "last_try": now - 40, "attempts": 1, "phase": "failed"}},
    "resume_watch": {"herdr:sid-limit": {"kind": "herdr", "pane": "pane1", "sid": "sid-limit"}},
}
calls, _ = recover_case("sid-limit", shared_st=st_watched)
assert calls == [], calls

# 9. affected pane recovery defers continuation to the trigger path
resume_calls.clear()
screen_map.clear(); screen_map["pane1"] = "normal"
st_aff = {"reconnect_watch": {"pane1": {"sid": "sid-limit", "first_seen": now - 50,
                                        "last_try": now - 40, "attempts": 1, "phase": "failed"}}}
cas.reconnect_sweep(st_aff, {"auto_continue": True, "continue_prompt": "continue",
                             "resume_backend": "auto", "trigger_cooldown_sec": 600},
                    [{"pane": "pane1", "session": "sid-limit", "status": "idle"}],
                    {"pane1": "sid-limit"}, now=now)
assert resume_calls == [], resume_calls
print("post-reconnect continue OK")

# ---- 10. retry_pending_continues defers panes on a reconnect screen ----
resume_calls.clear()
screen_map.clear(); screen_map["pane1"] = "Couldn't reconnect to the app server"
st_p = {"pending_continue": {"pane1": {"sid": "sid-limit", "created": time.time() - 200,
                                      "last_try": time.time() - 200,
                                      "rollout_path": limit_r,
                                      "rollout_size": os.path.getsize(limit_r)}}}
cas.retry_pending_continues(st_p, {"auto_continue": True, "continue_prompt": "continue",
                                   "resume_backend": "auto"})
assert resume_calls == [], resume_calls
assert "pane1" in st_p["pending_continue"], st_p

# ---- 11. _resume_herdr_panes parks a reconnecting pane without prompting ----
screen_map.clear(); screen_map["pane1"] = "• Reconnecting to server… (5s)"
prompts.clear()
st_r = {}
try:
    _orig_resume_herdr_panes(["pane1"], {"id": "acc1", "name": "Cur"}, "",
                             {"continue_prompt": "continue"}, st=st_r,
                             pane_sessions={"pane1": "sid-limit"})
finally:
    cas._resume_herdr_panes = lambda pane_ids, candidate, prev, cfg, st=None, **kw: resume_calls.append(
        (list(pane_ids), dict(kw.get("pane_sessions") or {}), kw.get("allow_interrupted")))
assert prompts == [], prompts
assert "pane1" in (st_r.get("pending_continue") or {}), st_r
print("defer while reconnecting OK")

# ---- 12. idle settle parks a dangling cut-off turn instead of dropping ----
first_line_len = len((Path(active_r).read_text(encoding="utf-8").splitlines(True)[0]))
st_idle = {"resume_watch": {"herdr:sid-active": {
    "kind": "herdr", "pane": "pane1", "sid": "sid-active", "email": "a@example.com",
    "started": time.time() - 100, "seen_busy": True, "seen_activity": True,
    "rollout_path": active_r, "rollout_offset": first_line_len,
    "prompt": "continue", "fresh": False, "last_size": os.path.getsize(active_r),
    "last_grow_ts": time.time() - 30, "idle_since": time.time() - 20,
    "queued_behind_busy": True, "limit_visible": False,
}}}
screen_map.clear()
cas.check_resume_watch(st_idle, {"auto_continue": True, "continue_prompt": "continue",
                                 "resume_backend": "auto"})
assert "herdr:sid-active" not in (st_idle.get("resume_watch") or {}), st_idle
assert st_idle.get("pending_continue", {}).get("pane1", {}).get("sid") == "sid-active", st_idle
print("idle settle dangling park OK")

# ---- 13. agents panel / side chat: queue onto main thread by id ----
assert cas._pane_side_chat_open_text("› Ask a follow-up question\nsome text") is True
assert cas._pane_side_chat_open_text(
    "Editing previous prompts is unavailable in side conversations.") is True
assert cas._pane_side_chat_open_text("You are in a side conversation, not the main thread.") is True
_split = "\n".join([("x" * 50) + "│" + ("y" * 20) for _ in range(12)])
assert cas._pane_side_chat_open_text(_split) is True
assert cas._pane_side_chat_open_text("\n".join(["normal row"] * 40)) is False
_agents_screen = (
    "  Command Center  by Project  ^g    │ › preview\n"
    "   All 14   Needs you 0          ›  │   text\n"
    "  ~/0_Files/…/TPFSBB  2             │\n"
    "    ● 检查电源布局并生成装配模型    │\n"
)
assert cas._pane_agents_panel_open_text(_agents_screen) is True
assert cas._pane_blocked_composer_phase_text(_agents_screen) == "agents"
assert cas._pane_blocked_composer_phase_text("› Ask a follow-up question") == "side"

queue_calls = []
_orig_queue = cas._queue_thread_message
cas._queue_thread_message = lambda sid, text, cfg=None: (
    queue_calls.append((sid, text)), R(0))[1]

# _resume_herdr_panes queues onto the main thread instead of prompting the
# panel/preview composer (status comes from the panel, so it is bypassed).
screen_map.clear(); screen_map["pane1"] = _agents_screen
prompts.clear(); queue_calls.clear()
st_side = {}
cas._resume_herdr_panes = _orig_resume_herdr_panes
try:
    cas._resume_herdr_panes(["pane1"], {"id": "acc1", "name": "Cur"}, "",
                            {"continue_prompt": "continue"}, st=st_side,
                            pane_sessions={"pane1": "sid-limit"})
finally:
    cas._resume_herdr_panes = lambda pane_ids, candidate, prev, cfg, st=None, **kw: resume_calls.append(
        (list(pane_ids), dict(kw.get("pane_sessions") or {}), kw.get("allow_interrupted")))
assert prompts == [], prompts
assert queue_calls == [("sid-limit", "continue")], queue_calls
assert "pane1" not in (st_side.get("pending_continue") or {}), st_side
_w = (st_side.get("resume_watch") or {}).get("herdr:sid-limit") or {}
assert _w.get("queued_via_backend") is True, _w

# fresh /new handoffs cannot be queued by thread id: still park pending.
screen_map.clear(); screen_map["pane1"] = _agents_screen
prompts.clear(); queue_calls.clear()
st_fresh = {}
cas._resume_herdr_panes = _orig_resume_herdr_panes
try:
    cas._resume_herdr_panes(["pane1"], {"id": "acc1", "name": "Cur"}, "",
                            {"continue_prompt": "continue"}, st=st_fresh,
                            pane_sessions={"pane1": "sid-limit"},
                            handoffs={"sid-limit": {"summary": "s"}})
finally:
    cas._resume_herdr_panes = lambda pane_ids, candidate, prev, cfg, st=None, **kw: resume_calls.append(
        (list(pane_ids), dict(kw.get("pane_sessions") or {}), kw.get("allow_interrupted")))
assert prompts == [] and queue_calls == [], (prompts, queue_calls)
assert st_fresh.get("pending_continue", {}).get("pane1", {}).get("sid") == "sid-limit", st_fresh

# retry_pending_continues dispatches (resume layer queues) while panel open
resume_calls.clear()
screen_map.clear(); screen_map["pane1"] = _agents_screen
st_side_p = {"pending_continue": {"pane1": {"sid": "sid-limit", "created": time.time() - 200,
                                          "last_try": time.time() - 200,
                                          "rollout_path": limit_r,
                                          "rollout_size": os.path.getsize(limit_r)}}}
cas.retry_pending_continues(st_side_p, {"auto_continue": True, "continue_prompt": "continue",
                                        "resume_backend": "auto"})
assert resume_calls and resume_calls[0][0] == ["pane1"], resume_calls

# resume watch: no Herdr resend while panel open; queue main thread once.
prompts.clear(); queue_calls.clear()
screen_map.clear(); screen_map["pane1"] = _agents_screen
st_side_w = {"resume_watch": {"herdr:sid-active": {
    "kind": "herdr", "pane": "pane1", "sid": "sid-active", "email": "a@example.com",
    "started": time.time() - 200, "seen_busy": False, "seen_activity": False,
    "rollout_path": active_r, "rollout_offset": first_line_len,
    "prompt": "continue", "fresh": False, "last_size": os.path.getsize(active_r),
    "last_grow_ts": time.time() - 30,
}}}
cas.check_resume_watch(st_side_w, {"auto_continue": True, "continue_prompt": "continue",
                                   "resume_backend": "auto"})
assert prompts == [], prompts
assert queue_calls == [("sid-active", "continue")], queue_calls
assert "herdr:sid-active" in st_side_w["resume_watch"], st_side_w
assert st_side_w["resume_watch"]["herdr:sid-active"].get("blocked_paused") is True
assert st_side_w["resume_watch"]["herdr:sid-active"].get("queued_via_backend") is True
cas._queue_thread_message = _orig_queue
print("agents panel backend queue OK")

# ---- 14. limit re-hit alert waits for in-flight resume to materialize ----
_notify_calls = []
_orig_notify_failed = cas._notify_resume_failed
cas._notify_resume_failed = lambda st_, body: _notify_calls.append(body)
screen_map.clear()
st_rehit = {
    "pending_continue": {"pane1": {"sid": "sid-active", "created": time.time() - 200,
                                   "last_try": time.time() - 200}},
    "resume_rehit_pending": {"sid-active": {"pane": "pane1", "sid": "sid-active",
                                            "code": "usage_limit_exceeded",
                                            "ts": time.time() - 200}},
}
cas.check_resume_watch(st_rehit, {"auto_continue": True, "continue_prompt": "continue",
                                  "resume_backend": "auto"})
assert _notify_calls == [], _notify_calls
assert "sid-active" in st_rehit["resume_rehit_pending"], st_rehit

# Once the watch materializes, the re-hit is superseded silently.
st_rehit.pop("pending_continue")
st_rehit["resume_watch"] = {"herdr:sid-active": {
    "kind": "herdr", "pane": "pane1", "sid": "sid-active", "email": "a@example.com",
    "started": time.time(), "seen_busy": True, "seen_activity": True,
    "rollout_path": active_r, "rollout_offset": first_line_len,
    "prompt": "continue", "fresh": False, "last_size": os.path.getsize(active_r),
    "last_grow_ts": time.time(),
}}
cas.check_resume_watch(st_rehit, {"auto_continue": True, "continue_prompt": "continue",
                                  "resume_backend": "auto"})
assert _notify_calls == [], _notify_calls
assert "sid-active" not in st_rehit["resume_rehit_pending"], st_rehit

# No in-flight resume and turn not handled -> alert once.
st_rehit2 = {"resume_rehit_pending": {"sid-limit": {"pane": "pane1", "sid": "sid-limit",
                                                  "code": "usage_limit_exceeded",
                                                  "ts": time.time() - 200}}}
cas.check_resume_watch(st_rehit2, {"auto_continue": True, "continue_prompt": "continue",
                                   "resume_backend": "auto"})
assert len(_notify_calls) == 1 and "再次触发限额" in _notify_calls[0], _notify_calls
assert "sid-limit" not in st_rehit2["resume_rehit_pending"], st_rehit2

# User already finished the turn ok meanwhile -> superseded silently.
_notify_calls.clear()
st_rehit3 = {"resume_rehit_pending": {"sid-clean": {"pane": "pane1", "sid": "sid-clean",
                                                  "code": "usage_limit_exceeded",
                                                  "ts": time.time() - 200}}}
cas.check_resume_watch(st_rehit3, {"auto_continue": True, "continue_prompt": "continue",
                                   "resume_backend": "auto"})
assert _notify_calls == [], _notify_calls
assert "sid-clean" not in st_rehit3["resume_rehit_pending"], st_rehit3
cas._notify_resume_failed = _orig_notify_failed
print("rehit alert deferral OK")

# ---- 14b. switch-window aborts are resumed; manual aborts are not ----
_abort_ts = cas._last_abort_ts(abort_r)
assert _abort_ts is not None
assert cas._interrupted_by_switch(abort_r, {"switch_times": [_abort_ts - 10]}) is True
assert cas._interrupted_by_switch(abort_r, {"switch_times": []}) is False
assert cas._interrupted_by_switch(clean_r, {"switch_times": [_abort_ts - 10]}) is False

_CFG_R = {"auto_continue": True, "continue_prompt": "continue", "resume_backend": "auto"}
resume_calls.clear()
cas._reconnect_continue_after(
    {"switch_times": [_abort_ts - 10]}, _CFG_R, "pane1", "sid-abort")
assert len(resume_calls) == 1 and resume_calls[0][2] == {"sid-abort"}, resume_calls
resume_calls.clear()
cas._reconnect_continue_after(
    {"switch_times": []}, _CFG_R, "pane1", "sid-abort")
assert resume_calls == [], resume_calls

# A resume watch whose turn aborts inside a switch window parks pending
# instead of reporting done.
_notify_calls.clear()
cas._notify_resume_failed = lambda st_, body: _notify_calls.append(body)
abort_only_r = write_rollout("abort-only.jsonl", [STARTED, OK, STARTED, ABORT])
_off_ab = len((Path(abort_only_r).read_text(encoding="utf-8").splitlines(True)[0]))
st_ab = {
    "switch_times": [_abort_ts - 10],
    "resume_watch": {"herdr:sid-abort": {
        "kind": "herdr", "pane": "pane1", "sid": "sid-abort", "email": "a@example.com",
        "started": _abort_ts - 100, "seen_busy": True, "seen_activity": True,
        "rollout_path": abort_only_r, "rollout_offset": _off_ab,
        "prompt": "continue", "fresh": False, "last_size": os.path.getsize(abort_only_r),
        "last_grow_ts": _abort_ts - 50,
    }},
}
screen_map.clear(); screen_map["pane1"] = "normal conversation"
cas.check_resume_watch(st_ab, {"auto_continue": True, "continue_prompt": "continue",
                               "resume_backend": "auto"})
cas._notify_resume_failed = _orig_notify_failed
assert _notify_calls == [], _notify_calls
assert "herdr:sid-abort" not in (st_ab.get("resume_watch") or {}), st_ab
assert st_ab.get("pending_continue", {}).get("pane1", {}).get("sid") == "sid-abort", st_ab
print("switch-window abort resume OK")

# ---- 15. symlink preservation & repair for runtime releases ----
src_release = _tmp / "src-release"
(src_release / "bin").mkdir(parents=True)
(src_release / "bin" / "codex").write_bytes(b"BIN" * 100)
(src_release / "codex-package.json").write_text("{}", encoding="utf-8")
os.symlink("bin/codex", src_release / "codex")
dst_release = _tmp / "dst-release"
cas._smart_copy_tree(src_release, dst_release)
assert (dst_release / "codex").is_symlink(), "symlink dereferenced"
assert os.readlink(dst_release / "codex") == "bin/codex"
assert (dst_release / "bin" / "codex").read_bytes() == b"BIN" * 100

# repair a dereferenced copy
dst_bad = _tmp / "dst-bad"
(dst_bad / "bin").mkdir(parents=True)
(dst_bad / "bin" / "codex").write_bytes(b"BIN" * 100)
(dst_bad / "codex").write_bytes(b"BIN" * 100)
(dst_bad / "codex-package.json").write_text("{}", encoding="utf-8")
assert cas._mirror_tree_symlinks(src_release, dst_bad) == 1
assert (dst_bad / "codex").is_symlink() and os.readlink(dst_bad / "codex") == "bin/codex"
assert cas._mirror_tree_symlinks(src_release, dst_bad) == 0

# host -> runtime repo repair and runtime repo -> slot repair
host_rel = _slot_home = cas._slot_releases_root(_tmp / "home" / ".codex") / "0.180.0-test"
(host_rel / "bin").mkdir(parents=True)
(host_rel / "bin" / "codex").write_bytes(b"BIN" * 100)
(host_rel / "codex-package.json").write_text("{}", encoding="utf-8")
os.symlink("bin/codex", host_rel / "codex")
repo_rel = cas._runtime_releases_dir() / "0.180.0-test"
(repo_rel / "bin").mkdir(parents=True)
(repo_rel / "bin" / "codex").write_bytes(b"BIN" * 100)
(repo_rel / "codex-package.json").write_text("{}", encoding="utf-8")
(repo_rel / "codex").write_bytes(b"BIN" * 100)  # old dereferenced copy
cas._seed_runtime_repo_from_host()
assert (repo_rel / "codex").is_symlink() and os.readlink(repo_rel / "codex") == "bin/codex"
slot_home_fake = _tmp / "slot-home"
slot_rel = cas._slot_releases_root(slot_home_fake) / "0.180.0-test"
(slot_rel / "bin").mkdir(parents=True)
(slot_rel / "bin" / "codex").write_bytes(b"BIN" * 100)
(slot_rel / "codex-package.json").write_text("{}", encoding="utf-8")
(slot_rel / "codex").write_bytes(b"BIN" * 100)
cas._provision_runtime_releases(slot_home_fake)
assert (slot_rel / "codex").is_symlink() and os.readlink(slot_rel / "codex") == "bin/codex"
print("runtime release symlinks OK")

cas.time.sleep = _orig_sleep
shutil.rmtree(_tmp, ignore_errors=True)
print("ALL RECONNECT RECOVERY TESTS PASSED")
