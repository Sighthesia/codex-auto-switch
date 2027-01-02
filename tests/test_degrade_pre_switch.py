"""Tests for the pre-switch target degrade check (slot backend).

The watcher must probe the destination slot's own auth.json via the helper
`--slot <target>` BEFORE activating it: a degraded target is flagged and
skipped (no switch), and a conclusive pre-check replaces the immediate
after-switch auto check (which the per-account min-interval would skip)."""
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_tmp = Path(tempfile.mkdtemp(prefix="cas-preswitch-test-"))
os.environ["CODEX_AUTO_SWITCH_STATE_DIR"] = str(_tmp / "state")
os.environ["CODEX_AUTO_SWITCH_CONFIG"] = str(_tmp / "config.json")
CONFIG = Path(os.environ["CODEX_AUTO_SWITCH_CONFIG"])
CONFIG.write_text(json.dumps({
    "account_backend": "slot",
    "degrade_check_min_interval_sec": 0,
    "degrade_check_layers": ["audio"],
}), encoding="utf-8")


def _load(name, path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


cas = _load("cas_preswitch", ROOT / "codex-auto-switch")
cas.log = lambda *a, **k: None
cas.DRY_RUN = False
cas.CONFIG_FILE = CONFIG
CAS_CFG = cas.load_config()
assert cas._is_slot_backend(CAS_CFG)
_REAL_PLAN = cas._invoke_degrade_plan


def _ev(verdict="healthy", reasons=None, email="t@example.com"):
    return {"verdict": verdict, "reasons": reasons or [],
            "account_email": email, "account_suffix": "xx",
            "check_models": ["gpt-6.3-astra"], "auto_model": "gpt-6.3-astra",
            "control_model": "gpt-luna-control"}


def _plan(verdict="healthy", reasons=None):
    def f(cfg, kind, trigger, timeout=1800, slot_id=None):
        return (_ev(verdict, reasons=reasons), "/tmp/ev.json")
    return f


def _throw_plan(exc):
    def f(cfg, kind, trigger, timeout=1800, slot_id=None):
        raise exc
    return f


# ---- 1. degraded target: blocked + flagged, healthy/suspicious: allowed ----
flags = []
notifies = []
cas._record_account_flag = lambda pid, reason, cfg=None: flags.append((pid, reason)) or True
cas.notify = lambda *a, **k: notifies.append(a) or True

cas._invoke_degrade_plan = _plan("degraded")
ok, pre_checked = cas._pre_switch_degrade_check(CAS_CFG, "slot-01")
assert (ok, pre_checked) == (False, True), (ok, pre_checked)
assert flags == [("slot-01", "degraded")], flags
assert len(notifies) == 1 and "判降智" in notifies[0][0], notifies

# capacity-derived reasons flag as capacity
flags.clear()
cas._invoke_degrade_plan = _plan("degraded",
                                 reasons=["server_is_overloaded / at capacity"])
ok, _ = cas._pre_switch_degrade_check(CAS_CFG, "slot-01")
assert ok is False
assert flags == [("slot-01", "capacity")], flags

# healthy: allowed and conclusive (after-switch check may be skipped)
flags.clear()
notifies.clear()
cas._invoke_degrade_plan = _plan("healthy")
ok, pre_checked = cas._pre_switch_degrade_check(CAS_CFG, "slot-01")
assert (ok, pre_checked) == (True, True), (ok, pre_checked)
assert flags == [], flags
assert notifies == [], notifies

# suspicious: allowed (notify only), still counts as checked
cas._invoke_degrade_plan = _plan("suspicious", reasons=["指纹判 luna"])
ok, pre_checked = cas._pre_switch_degrade_check(CAS_CFG, "slot-01")
assert (ok, pre_checked) == (True, True), (ok, pre_checked)
assert len(notifies) == 1, notifies

# skipped (min-interval/concurrency): allow the switch, not conclusive
cas._invoke_degrade_plan = _throw_plan(cas._CheckSkipped("距上次降智检测过近"))
ok, pre_checked = cas._pre_switch_degrade_check(CAS_CFG, "slot-01")
assert (ok, pre_checked) == (True, False), (ok, pre_checked)

# helper unavailable/timeout: allow the switch (fall back to after-switch)
cas._invoke_degrade_plan = _throw_plan(cas._CheckUnavailable("降智检测超时"))
ok, pre_checked = cas._pre_switch_degrade_check(CAS_CFG, "slot-01")
assert (ok, pre_checked) == (True, False), (ok, pre_checked)

# feature off / non-slot backend / dry-run: pass-through without probing
CFG_OFF = dict(CAS_CFG, degrade_check_pre_switch=False)
probes = []
cas._invoke_degrade_plan = _plan("degraded")
_orig_plan = cas._invoke_degrade_plan


def _probe_recorder(cfg, kind, trigger, timeout=1800, slot_id=None):
    probes.append(slot_id)
    return (_ev("degraded"), "/tmp/ev.json")


cas._invoke_degrade_plan = _probe_recorder
ok, pre_checked = cas._pre_switch_degrade_check(CFG_OFF, "slot-01")
assert (ok, pre_checked) == (True, False)
ok, pre_checked = cas._pre_switch_degrade_check(dict(CAS_CFG, account_backend="cc-switch"), "slot-01")
assert (ok, pre_checked) == (True, False)
cas.DRY_RUN = True
ok, pre_checked = cas._pre_switch_degrade_check(CAS_CFG, "slot-01")
assert (ok, pre_checked) == (True, False)
cas.DRY_RUN = False
assert probes == [], probes

# ---- 2. _invoke_degrade_plan explicit slot_id overrides the active slot ----
cas._invoke_degrade_plan = _REAL_PLAN
runs = []


class _R:
    returncode = 0

    def __init__(self, stdout="{}"):
        self.stdout = stdout
        self.stderr = ""


def _fake_run(argv, **kw):
    runs.append(argv)
    return _R(json.dumps(_ev("healthy")))


cas.subprocess.run = _fake_run
cas._degrade_script_path = lambda: "/tmp/fake-degrade.py"
cas._degrade_gate_acquire = lambda cfg, trg, key=None: (None, None)
cas._degrade_gate_release = lambda g: None

ev, _p = cas._invoke_degrade_plan(CAS_CFG, "audio", "pre-switch", slot_id="slot-01")
argv = runs[-1]
assert argv[argv.index("--slot") + 1] == "slot-01", argv

# default: still probes the currently active slot
cas.current_provider_id = lambda: "slot-06"
cas._invoke_degrade_plan(CAS_CFG, "audio", "after-switch")
argv = runs[-1]
assert argv[argv.index("--slot") + 1] == "slot-06", argv

# ---- 3. switch_and_resume integration ----
activate_calls = []
scheduled = []
cas.slot_activate = lambda *a, **k: activate_calls.append(a) or (True, "ok")
cas._slot_active = lambda: "slot-06"
cas._slot_migration_allowed = lambda src, dst, cfg=None: True
cas._slot_collect_open_sessions = lambda st=None: []
cas._record_switch_history = lambda *a, **k: None
cas._bump_account_event = lambda *a, **k: None
cas._patch_quota_snapshot_current = lambda *a, **k: None
cas.notify_switch = lambda *a, **k: None
cas.slot_daemon_running = lambda *a, **k: True
cas._resume_herdr_panes = lambda *a, **k: None
cas._schedule_degrade_check = lambda cfg, apply_direct=False: scheduled.append(1)
cas.current_provider_id = lambda: "slot-06"
cand = {"id": "slot-01", "name": "target", "five": 10, "seven": 5}
st = {}


def _run_switch():
    activate_calls.clear()
    scheduled.clear()
    flags.clear()
    with contextlib.redirect_stderr(io.StringIO()):
        ok = cas.switch_and_resume(cand, [], st, CAS_CFG, "prev@example.com")
    return ok


# 3a. degraded target: no activation, no after-switch scheduling, flagged
cas._invoke_degrade_plan = _plan("degraded")
assert _run_switch() is False
assert activate_calls == [], activate_calls
assert scheduled == [], scheduled
assert flags == [("slot-01", "degraded")], flags

# 3b. healthy target: switch proceeds, after-switch check skipped (covered)
cas._invoke_degrade_plan = _plan("healthy")
assert _run_switch() is True
assert len(activate_calls) == 1, activate_calls
assert activate_calls[0][0] == "slot-01", activate_calls
assert scheduled == [], scheduled

# 3c. pre-check skipped (recently checked): switch proceeds, after-switch
# check is still scheduled as the fallback
cas._invoke_degrade_plan = _throw_plan(cas._CheckSkipped("距上次降智检测过近"))
assert _run_switch() is True
assert len(activate_calls) == 1, activate_calls
assert scheduled == [1], scheduled

print("ALL PRE-SWITCH DEGRADE CHECK TESTS PASSED")
