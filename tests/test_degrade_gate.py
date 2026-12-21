"""Tests for cross-process degrade-check single-flight/rate limiting and probe pacing."""
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_tmp = Path(tempfile.mkdtemp(prefix="cas-gate-test-"))
os.environ["CODEX_AUTO_SWITCH_STATE_DIR"] = str(_tmp / "state")
os.environ["CODEX_AUTO_SWITCH_CONFIG"] = str(_tmp / "config.json")
os.environ.pop("CODEX_AUTO_SWITCH_DEGRADE_LOCKED", None)


def _load(name, path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


cas = _load("cas_gate", ROOT / "codex-auto-switch")
deg = _load("deg_gate", ROOT / "tools" / "degrade-check.py")
cas.log = lambda *a, **k: None
cas.DRY_RUN = False


def write_cfg(data):
    cas.CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
    cas.CONFIG_FILE.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def reset_last():
    for p in (cas.DEGRADE_LAST_FILE, deg.DEGRADE_LAST_FILE):
        try:
            p.unlink()
        except FileNotFoundError:
            pass


# ---- 1. main-process gate: in-flight + cooldown ----
reset_last()
write_cfg({"degrade_check_min_interval_sec": 900})
cfg = cas.load_config()
gate, skip = cas._degrade_gate_acquire(cfg, "t1")
assert gate is not None and not skip
gate2, skip2 = cas._degrade_gate_acquire(cfg, "t2")
assert gate2 is None and "正在进行" in skip2, skip2
cas._degrade_gate_release(gate)
gate3, skip3 = cas._degrade_gate_acquire(cfg, "t3")
assert gate3 is None and "过近" in skip3, skip3
assert cas._degrade_last_started_at() > 0

# interval 0 disables the frequency guard (still single-flight)
reset_last()
cfg0 = {**cfg, "degrade_check_min_interval_sec": 0}
write_cfg(cfg0)
gate, skip = cas._degrade_gate_acquire(cfg0, "t4")
assert gate is not None and not skip
cas._degrade_gate_release(gate)
gate, skip = cas._degrade_gate_acquire(cfg0, "t5")
assert gate is not None and not skip
cas._degrade_gate_release(gate)

# ---- 2. cross-process helper: busy lock and cooldown exit 3 before probes ----
write_cfg({"degrade_check_min_interval_sec": 0, "degrade_check_request_interval_sec": 0})
child_env = dict(os.environ)
child_env["CODEX_AUTO_SWITCH_STATE_DIR"] = str(_tmp / "state")
child_env["CODEX_AUTO_SWITCH_CONFIG"] = str(cas.CONFIG_FILE)
child_env.pop("CODEX_AUTO_SWITCH_DEGRADE_LOCKED", None)
gate, skip = cas._degrade_gate_acquire(cas.load_config(), "parent")
assert gate is not None
r = subprocess.run([sys.executable, str(ROOT / "tools" / "degrade-check.py"),
                    "--level", "capability", "--config", str(cas.CONFIG_FILE)],
                   capture_output=True, text=True, env=child_env, timeout=20)
assert r.returncode == 3, (r.returncode, r.stdout, r.stderr)
assert "正在进行" in r.stderr, r.stderr
cas._degrade_gate_release(gate)

write_cfg({"degrade_check_min_interval_sec": 900, "degrade_check_request_interval_sec": 0})
reset_last()
cas.DEGRADE_LAST_FILE.write_text(json.dumps({"started_at": time.time() - 10}), encoding="utf-8")
r = subprocess.run([sys.executable, str(ROOT / "tools" / "degrade-check.py"),
                    "--level", "capability", "--trigger", "after-switch",
                    "--config", str(cas.CONFIG_FILE)],
                   capture_output=True, text=True, env=child_env, timeout=20)
assert r.returncode == 3, (r.returncode, r.stdout, r.stderr)
assert "过近" in r.stderr, r.stderr

# ---- 3. helper gate API (used when invoked directly) ----
os.environ.pop("CODEX_AUTO_SWITCH_DEGRADE_LOCKED", None)
reset_last()
dcfg = dict(deg.DEGRADE_DEFAULTS)
dcfg["degrade_check_min_interval_sec"] = 900
fh, skip = deg._check_gate_acquire(dcfg, "d1")
assert fh is not None and not skip
fh2, skip2 = deg._check_gate_acquire(dcfg, "d2")
assert fh2 is None and "正在进行" in skip2, skip2
deg._check_gate_release(fh)
fh3, skip3 = deg._check_gate_acquire(dcfg, "d3")
assert fh3 is None and "过近" in skip3, skip3
# parent-owned lock env bypasses the child-side gate
os.environ[deg.DEGRADE_ENV_LOCKED] = "1"
try:
    fh4, skip4 = deg._check_gate_acquire(dcfg, "d4")
finally:
    os.environ.pop(deg.DEGRADE_ENV_LOCKED, None)
assert fh4 is None and skip4 is None

# ---- 4. probe pacing: local + cross-process global spacing ----
orig_sleep, orig_time = deg.time.sleep, deg.time.time
try:
    slept = []
    now = [50.0]
    deg._PROBE_MIN_INTERVAL = 2.0
    deg._PROBE_LAST_FINISHED = 0.0
    deg._PROBE_PACE_FILE.unlink(missing_ok=True)
    deg.time.sleep = lambda sec: slept.append(sec)
    deg.time.time = lambda: now[0]
    deg._pace_probe_before()
    assert slept == [], slept
    assert json.loads(deg._PROBE_PACE_FILE.read_text())["next_at"] == 52.0
    deg._pace_probe_after()
    assert deg._PROBE_LAST_FINISHED == 50.0
    # local finish-to-next spacing: earliest 52.0 == global reservation
    now[0] = 50.5
    slept.clear()
    deg._pace_probe_before()
    assert len(slept) == 1 and abs(slept[0] - 1.5) < 1e-6, slept
    assert json.loads(deg._PROBE_PACE_FILE.read_text())["next_at"] == 54.0
    deg._pace_probe_after()
    # explicit finish time far in the past -> no sleep needed once global slot free
    deg._PROBE_LAST_FINISHED = 0.0
    now[0] = 60.0
    slept.clear()
    deg._pace_probe_before()
    assert slept == [], slept
    # cross-process pacing: another caller reserves at 60.0 (next_at=62),
    # a second start at 60.5 must wait 1.5s for the global slot
    deg._PROBE_LAST_FINISHED = 0.0
    now[0] = 60.5
    slept.clear()
    deg._pace_probe_before()
    assert len(slept) == 1 and abs(slept[0] - 1.5) < 1e-6, slept
finally:
    deg.time.sleep, deg.time.time = orig_sleep, orig_time
    deg._PROBE_PACE_FILE.unlink(missing_ok=True)

# ---- 5. _invoke_degrade_plan reserves gate and passes locked env ----
reset_last()
write_cfg({"degrade_check_min_interval_sec": 900})
cfg = cas.load_config()
fake_script = _tmp / "fake-degrade.py"
fake_script.write_text("# fake\n", encoding="utf-8")
orig_script = cas._degrade_script_path
orig_run = cas.subprocess.run


class _R:
    returncode = 0
    stdout = json.dumps({"verdict": "healthy", "layers": {}, "_evidence_path": ""})
    stderr = ""


runs = []
def fake_run(argv, **kwargs):
    runs.append((argv, kwargs))
    return _R()


cas._degrade_script_path = lambda: fake_script
cas.subprocess.run = fake_run
try:
    ev, _path = cas._invoke_degrade_plan(cfg, "full", "t1")
    assert ev["verdict"] == "healthy"
    assert len(runs) == 1
    kw = runs[0][1]
    assert kw["env"]["CODEX_AUTO_SWITCH_DEGRADE_LOCKED"] == "1"
    if os.name == "posix":
        assert len(kw["pass_fds"]) == 2, kw["pass_fds"]
    try:
        cas._invoke_degrade_plan(cfg, "full", "t2")
        raise AssertionError("second check should be rate-limited")
    except cas._CheckSkipped as e:
        assert "过近" in str(e)
    assert len(runs) == 1
finally:
    cas._degrade_script_path = orig_script
    cas.subprocess.run = orig_run

# ---- 6. TUI worker skips before switching target when gate is busy ----
reset_last()
write_cfg({"degrade_check_min_interval_sec": 0})
cas.current_provider_id = lambda: "cur"
gate, skip = cas._degrade_gate_acquire(cas.load_config(), "hold")
assert gate is not None
switch_calls = []
orig_cas_run = cas.run
cas.run = lambda *a, **k: switch_calls.append(a)
try:
    holder = {}
    cas._degrade_check_worker(holder, target_pid="other", target_email="other@x")
    assert holder["result"][0] == "skip", holder
    assert "正在进行" in holder["result"][1], holder
    assert switch_calls == [], switch_calls
    assert cas._CHECK_STATE["running"] is False
finally:
    cas.run = orig_cas_run
    cas._degrade_gate_release(gate)

# ---- 7. cmd_check skips (rc 3) without spawning the detector ----
reset_last()
write_cfg({"degrade_check_min_interval_sec": 0})
gate, skip = cas._degrade_gate_acquire(cas.load_config(), "hold2")
assert gate is not None
spawned = []
orig_run = cas.subprocess.run
cas.subprocess.run = lambda *a, **k: spawned.append(a)
try:
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        rc = cas.cmd_check([])
    assert rc == 3, rc
    assert spawned == []
    assert "正在进行" in err.getvalue()
finally:
    cas.subprocess.run = orig_run
    cas._degrade_gate_release(gate)

print("ALL DEGRADE GATE TESTS PASSED")
