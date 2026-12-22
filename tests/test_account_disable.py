"""Isolated tests for detection -> annotate + auto-disable, and manual re-enable."""
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_tmp = tempfile.mkdtemp(prefix="cas-disable-test-")
os.environ["CODEX_AUTO_SWITCH_STATE_DIR"] = os.path.join(_tmp, "state")
os.environ["CODEX_AUTO_SWITCH_CONFIG"] = os.path.join(_tmp, "config.json")

loader = importlib.machinery.SourceFileLoader("cas", os.path.join(ROOT, "codex-auto-switch"))
spec = importlib.util.spec_from_loader("cas", loader)
cas = importlib.util.module_from_spec(spec)
loader.exec_module(cas)
cas.log = lambda *a, **k: None
cas.DRY_RUN = False

PROVIDERS = [("acct-1", "one"), ("acct-2", "two")]
EMAILS = {"acct-1": "one@example.com", "acct-2": "two@example.com"}
cas.official_providers = lambda: list(PROVIDERS)
cas.account_email = lambda pid, name="": EMAILS.get(pid, name or pid)
cas.account_profile = lambda pid, name="": {
    "email": EMAILS.get(pid, ""), "plan": "plus", "login_at": None, "providers": 1}
cas.current_provider_id = lambda: "acct-1"


def write_config(data):
    cas.CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
    cas.CONFIG_FILE.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def read_raw():
    if not cas.CONFIG_FILE.exists():
        return {}
    return json.loads(cas.CONFIG_FILE.read_text(encoding="utf-8"))


def merged_acfg(pid="acct-1", name="one"):
    return cas.account_cfg_for({"id": pid, "name": name}, cas.load_config())


def reset():
    for p in (cas.STATE_FILE, cas.CONFIG_FILE, cas.QUOTA_CACHE_FILE,
              cas.DEGRADE_LAST_FILE):
        try:
            p.unlink()
        except FileNotFoundError:
            pass
    cas._FLAGGED_SIGNAL.clear()


# 1. canonical reason + disabled annotation matching id and email keys
assert cas._canonical_flag_reason("Selected model is at capacity") == "capacity"
assert cas._canonical_flag_reason("server_overloaded") == "capacity"
assert cas._canonical_flag_reason("degrade-check") == "degraded"
assert cas._canonical_flag_reason("manual") == "degraded"
assert cas._canonical_flag_reason("") == "flagged"

reset()
write_config({"accounts": {"one@example.com": {"enabled": True, "priority": 2}}})
assert cas._auto_disable_account("acct-1", "capacity") is True
entry = read_raw()["accounts"]["one@example.com"]
assert entry["enabled"] is False and entry["disabled_reason"] == "capacity"
assert isinstance(entry["disabled_at"], (int, float))
q1 = {"id": "acct-1", "name": "one"}
acfg = cas.account_cfg_for(q1, cas.load_config())
assert cas._disabled_mark_key(acfg) == "disabled_mark_capacity"
assert cas._disabled_mark_key(acfg, short=True) == "mark_capacity"
assert cas.s(cas._disabled_mark_key(acfg), {"language": "zh"}) == "已停用·capacity标记"
assert cas.s(cas._disabled_mark_key(acfg), {"language": "en"}) == "Disabled·capacity"
assert cas._auto_disable_account("acct-1", "capacity") is False  # already annotated

reset()
write_config({"accounts": {"acct-2": {"enabled": True},
                           "two@example.com": {"enabled": True, "priority": 1}}})
assert cas._auto_disable_account("acct-2", "degraded") is True
accs = read_raw()["accounts"]
for key in ("acct-2", "two@example.com"):
    assert accs[key]["enabled"] is False and accs[key]["disabled_reason"] == "degraded"
assert cas._disabled_mark_key(cas.account_cfg_for(
    {"id": "acct-2", "name": "two"}, cas.load_config())) == "disabled_mark_degraded"

# 2. handle_flagged annotates + disables even when auto-switch-on-capacity is off
reset()
cas._resume_dispatch = lambda affected, cfg_: ([], [])
cas._notify_exhausted = lambda st, body, **k: False
st = {}
ok = cas.handle_flagged(st, {}, {"auto_switch_on_capacity": False}, reason="capacity")
assert ok is False
assert "acct-1" in cas._flagged_active(st)
entry = merged_acfg()
assert entry["enabled"] is False and entry["disabled_reason"] == "capacity"
assert isinstance(entry["disabled_at"], (int, float))

# 3. manual check: degraded verdict annotates + auto-disables; --source pi skips
reset()
cas._degrade_script_path = lambda: os.path.join(_tmp, "fake-degrade.py")

class _R:
    returncode = 1

orig_run = cas.subprocess.run
cas.subprocess.run = lambda argv, **k: _R()
try:
    with contextlib.redirect_stderr(io.StringIO()):
        assert cas.cmd_check([]) == 1
    entry = merged_acfg()
    assert entry["enabled"] is False and entry["disabled_reason"] == "degraded"
    assert "acct-1" in cas._flagged_active(cas.load_state())

    reset()
    with contextlib.redirect_stderr(io.StringIO()):
        assert cas.cmd_check(["--source", "pi", "--level", "capability"]) == 1
    assert not read_raw().get("accounts")
    assert not cas._flagged_active(cas.load_state())

    reset()
    cas.current_provider_id = lambda: "acct-2"
    with contextlib.redirect_stderr(io.StringIO()):
        assert cas.cmd_check(["--source=pi"]) == 1
    assert not read_raw().get("accounts")
finally:
    cas.subprocess.run = orig_run
    cas.current_provider_id = lambda: "acct-1"

# 4. _auto_degrade_check: direct apply vs watcher signal + reason classification
reset()
def _fake_plan(cfg, kind, trigger):
    return {"verdict": "degraded", "reasons": ["持久化模式: Selected model is at capacity"],
            "check_models": ["gpt-6.3-astra"], "control_model": "gpt-5.6-luna",
            "account_email": "one@example.com", "account_suffix": "x"}, None
cas._invoke_degrade_plan = _fake_plan
cas.notify = lambda *a, **k: None
assert cas._auto_degrade_check({"degrade_check_level": "full"}, apply_direct=True)["verdict"] == "degraded"
entry = merged_acfg()
assert entry["enabled"] is False and entry["disabled_reason"] == "capacity"
assert "acct-1" in cas._flagged_active(cas.load_state())

reset()
signal_ev = {"verdict": "degraded", "reasons": ["指纹判 luna"],
             "check_models": ["gpt-6.3-astra"], "control_model": "gpt-5.6-luna",
             "account_email": "one@example.com", "account_suffix": "x"}
cas._invoke_degrade_plan = lambda cfg, kind, trigger: (signal_ev, None)
cas._auto_degrade_check({"degrade_check_level": "full"}, apply_direct=False)
pend = cas._FLAGGED_SIGNAL.get("pending")
assert pend and pend["account"] == "acct-1" and pend["reason"] == "degraded", pend
assert not read_raw().get("accounts")

# cycle consumes the signal: disables the account and forwards the reason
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
seen_handled = []
cas.handle_flagged = lambda st_, affected, cfg_, reason="capacity": seen_handled.append((dict(affected), reason)) or True
cfg_cycle = {"resume_backend": "auto", "trigger_cooldown_sec": 600,
             "exec_resume_window_sec": 600, "quota_periodic_sec": 10 ** 12}
cas._FLAGGED_SIGNAL["pending"] = {"account": "acct-1", "ts": time.time(),
                                  "reasons": ["x"], "reason": "capacity"}
stc = {}
cas.cycle(stc, cfg_cycle)
assert seen_handled and seen_handled[0] == ({}, "capacity"), seen_handled
entry = merged_acfg()
assert entry["enabled"] is False and entry["disabled_reason"] == "capacity"

# 5. TUI manual worker: degraded verdict annotates + disables
reset()
write_config({})
fake_script = os.path.join(_tmp, "fake-degrade.py")
with open(fake_script, "w", encoding="utf-8") as f:
    f.write("#!/usr/bin/env python3\n")
cas._degrade_script_path = lambda: fake_script

def _fake_stream(holder, argv, timeout=None, env=None, pass_fds=()):
    out_path = argv[argv.index("--out") + 1]
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump({"verdict": "degraded", "account_email": "one@example.com",
                   "account_suffix": "x"}, f)
    return 1

cas._run_streaming = _fake_stream
holder = {}
cas._degrade_check_worker(holder)
assert holder["result"][0] == "ok", holder
assert holder["flagged"] == "acct-1", holder
assert cas.s("degrade_auto_disabled", cas.load_config()) in holder["result"][1], holder
entry = merged_acfg()
assert entry["enabled"] is False and entry["disabled_reason"] == "degraded"
assert "acct-1" in cas._flagged_active(cas.load_state())

# 6. status --json / status / pool show the annotation
cfg_now = cas.load_config()
qrow = {"id": "acct-1", "name": "one", "email": "one@example.com", "ok": True,
        "five": 10, "seven": 20, "resets5": None, "resets7": None,
        "queried_at": time.time(), "current": True, "snap_state": "st_disabled",
        "resets5_rel_sec": None, "resets7_rel_sec": None}
cas.scan_candidates_cached = lambda cfg, force=False: ([dict(qrow)], [], False)
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    cas.print_status(cfg_now, json_only=True)
data = json.loads(buf.getvalue())
row = data["results"][0]
assert row["disabled"] is True and row["disabled_reason"] == "degraded"
assert isinstance(row["disabled_at"], (int, float)), row
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    cas.print_status(cfg_now)
assert "已停用·降智" in buf.getvalue(), buf.getvalue()
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    cas.cmd_pool([])
assert "降智" in buf.getvalue() and "@" in buf.getvalue(), buf.getvalue()

# 7. manual re-enable keeps the mark (reason annotation + flag state) and
#    restores candidacy; only `pool unflag` clears the mark.
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    assert cas.cmd_pool(["enable", "one@example.com"]) == 0
assert "已启用自动切换候选（标记保留）" in buf.getvalue(), buf.getvalue()
entry = merged_acfg()
assert entry.get("enabled") is True
assert entry.get("disabled_reason") == "degraded"
assert isinstance(entry.get("disabled_at"), (int, float))
st_after = cas.load_state()
assert "acct-1" in cas._flagged_active(st_after)
assert "acct-1" not in (st_after.get("flagged_cleared") or {})
mk_on = cas._disabled_mark_key(cas.account_cfg_for(q1, cas.load_config()))
assert mk_on == "marked_degraded", mk_on
assert cas._disabled_mark_key(cas.account_cfg_for(q1, cas.load_config()), short=True) == "mark_degraded"
assert cas.s(mk_on, {"language": "zh"}) == "已标记·降智"
assert cas.s(mk_on, {"language": "en"}) == "Marked·degraded"
# re-enabled means selectable again (flag no longer blocks it)
assert "acct-1" not in cas._flagged_blocked(cas.load_config(), st_after)

# status text + JSON show the retained mark while enabled
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    cas.print_status(cfg_now)
assert "已标记·降智" in buf.getvalue(), buf.getvalue()
assert "已停用·降智" not in buf.getvalue(), buf.getvalue()
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    cas.print_status(cfg_now, json_only=True)
row_on = json.loads(buf.getvalue())["results"][0]
assert row_on.get("marked") is True and row_on.get("disabled_reason") == "degraded", row_on
assert row_on.get("disabled") is not True, row_on

# a fresh flag after re-enable updates the mark timestamp
fresh = cas.load_state()
cas._mark_flagged(fresh, "acct-1", now=time.time() + 1)
cas.save_state(fresh)
st_fresh = cas.load_state()
assert "acct-1" in cas._flagged_active(st_fresh), st_fresh
assert "acct-1" not in (st_fresh.get("flagged_cleared") or {})

# 8. manual unflag: clears mark+annotation, re-enables auto-disabled account,
#    keeps a plain manual disable, and a fresh detection re-marks it.
reset()
write_config({})
assert cas._record_account_flag("acct-1", "capacity", cfg=cas.load_config()) in (True, False)
st_m = cas.load_state()
st_m.setdefault("trigger_cooldown", {}).update(
    {"cap:p1": time.time(), "flaggedcur:acct-1": time.time()})
cas.save_state(st_m)
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    assert cas.cmd_pool(["unflag", "one@example.com"]) == 0
assert "已取消标记" in buf.getvalue(), buf.getvalue()
entry = merged_acfg()
assert entry.get("enabled") is True
assert "disabled_reason" not in entry and "disabled_at" not in entry
st_m = cas.load_state()
assert "acct-1" not in cas._flagged_active(st_m)
assert "acct-1" in (st_m.get("flagged_cleared") or {})
assert "cap:p1" not in (st_m.get("trigger_cooldown") or {})
assert "flaggedcur:acct-1" not in (st_m.get("trigger_cooldown") or {})

# stale watcher copy holding the older flag cannot revive it on save
old_ts = time.time() - 10
stale = {}
cas._mark_flagged(stale, "acct-1", now=old_ts)
cas.save_state(stale)
st_back = cas.load_state()
assert "acct-1" not in cas._flagged_active(st_back), st_back
assert "acct-1" in (st_back.get("flagged_cleared") or {})

# plain manual disable (no annotation) is preserved by unflag
write_config({"accounts": {"one@example.com": {"enabled": False}}})
assert cas._unflag_account("acct-1") is True
entry = merged_acfg()
assert entry.get("enabled") is False and "disabled_reason" not in entry

# re-detection after the manual cancel marks + auto-disables again
cas._record_account_flag("acct-1", "capacity", cfg=cas.load_config())
entry = merged_acfg()
assert entry["enabled"] is False and entry["disabled_reason"] == "capacity"
assert "acct-1" in cas._flagged_active(cas.load_state())
assert cas._disabled_mark_key(entry) == "disabled_mark_capacity"
assert cas.s(cas._disabled_mark_key(entry), {"language": "zh"}) == "已停用·capacity标记"
assert cas.s("mark_capacity", {"language": "zh"}) == "capacity标记"

print("ALL ACCOUNT DISABLE TESTS PASSED")
