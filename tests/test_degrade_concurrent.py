"""Tests for concurrent degrade checks: per-slot gates, global cap, batch CLI."""
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_tmp = Path(tempfile.mkdtemp(prefix="cas-concurrent-test-"))
os.environ["CODEX_AUTO_SWITCH_STATE_DIR"] = str(_tmp / "state")
os.environ["CODEX_AUTO_SWITCH_CONFIG"] = str(_tmp / "config.json")
os.environ["CODEX_SLOTS_DIR"] = str(_tmp / "slots")
os.environ.pop("CODEX_AUTO_SWITCH_DEGRADE_LOCKED", None)


def _load(name, path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


cas = _load("cas_conc", ROOT / "codex-auto-switch")
deg = _load("deg_conc", ROOT / "tools" / "degrade-check.py")
cas.log = lambda *a, **k: None
cas.DRY_RUN = False

# Keep slot_init from copying multi-GB host runtime releases into /tmp tmpfs.
import atexit
import shutil
_seed_rt = cas.STATE_DIR / "runtime" / "releases" / "0.0.0-testseed"
_seed_rt.mkdir(parents=True, exist_ok=True)
(_seed_rt / "placeholder").write_text("seed", encoding="utf-8")
atexit.register(lambda: shutil.rmtree(_tmp, ignore_errors=True))

# ---- 1. main gate: different slots concurrent, same slot single-flight ----
cfg = {"degrade_check_min_interval_sec": 0, "degrade_check_max_concurrent": 2}
g1, skip1 = cas._degrade_gate_acquire(cfg, "t1", key="slot-01")
g2, skip2 = cas._degrade_gate_acquire(cfg, "t2", key="slot-02")
assert g1 is not None and not skip1, skip1
assert g2 is not None and not skip2, skip2
# same slot is rejected
gsame, skips = cas._degrade_gate_acquire(cfg, "t3", key="slot-01")
assert gsame is None and "正在进行" in skips, skips
# global concurrent cap (2) reached
g3, skip3 = cas._degrade_gate_acquire(cfg, "t4", key="slot-03")
assert g3 is None and "上限" in skip3 and "同时" in skip3, skip3
cas._degrade_gate_release(g1)
g3, skip3 = cas._degrade_gate_acquire(cfg, "t5", key="slot-03")
assert g3 is not None and not skip3, skip3
cas._degrade_gate_release(g2)
cas._degrade_gate_release(g3)

# ---- 2. per-account minimum interval does not block other accounts ----
for _k in ("slot-01", "slot-02", "slot-03"):
    cas._degrade_gate_paths(_k)[1].unlink(missing_ok=True)
c900 = {"degrade_check_min_interval_sec": 900,
        "degrade_check_max_concurrent": 4}
ga, skipa = cas._degrade_gate_acquire(c900, "i1", key="slot-01")
assert ga is not None and not skipa, skipa
cas._degrade_gate_release(ga)
ga2, skipa2 = cas._degrade_gate_acquire(c900, "i2", key="slot-01")
assert ga2 is None and "过近" in skipa2, skipa2
# slot-02 has its own timestamp and is allowed immediately
gb, skipb = cas._degrade_gate_acquire(c900, "i3", key="slot-02")
assert gb is not None and not skipb, skipb
cas._degrade_gate_release(gb)

# ---- 3. helper gate API: same per-account + cap semantics ----
dcfg = {**deg.DEGRADE_DEFAULTS, "degrade_check_min_interval_sec": 0,
        "degrade_check_max_concurrent": 2}
h1, s1 = deg._check_gate_acquire(dcfg, "h1", key="slot-01")
h2, s2 = deg._check_gate_acquire(dcfg, "h2", key="slot-02")
assert h1 is not None and not s1, s1
assert h2 is not None and not s2, s2
h3, s3 = deg._check_gate_acquire(dcfg, "h3", key="slot-03")
assert h3 is None and "上限" in s3, s3
h1b, s1b = deg._check_gate_acquire(dcfg, "h1b", key="slot-01")
assert h1b is None and "正在进行" in s1b, s1b
# inherited fds cover both per-account lock and permit
assert len(h1.fds()) == 2
deg._check_gate_release(h1)
deg._check_gate_release(h2)
h4, s4 = deg._check_gate_acquire(dcfg, "h4", key="slot-03")
assert h4 is not None and not s4, s4
deg._check_gate_release(h4)

# ---- 4. batch CLI check --all-slots schedules concurrently with cap ----
cas.slot_init("slot-01", email="s1@example.test", account_id="a1",
              proxy_mode="direct")
cas.slot_init("slot-02", email="s2@example.test", account_id="a2",
              proxy_mode="direct")
cas.slot_init("slot-03", email="s3@example.test", account_id="a3",
              proxy_mode="direct")
cas.slot_init("slot-04", email="s4@example.test", account_id="a4",
              proxy_mode="direct", enabled=False)
cas.slot_init("slot-05", email="s5@example.test", account_id="a5",
              proxy_mode="direct")
for sid in ("slot-01", "slot-02", "slot-03"):
    cas._slot_auth_path(sid).write_text(json.dumps(
        {"tokens": {"access_token": "tok", "refresh_token": "r",
                    "account_id": "acct"}}), encoding="utf-8")
# slot-05 stays tokenless -> skipped
cfg_path = Path(os.environ["CODEX_AUTO_SWITCH_CONFIG"])
cfg_path.write_text(json.dumps({
    "account_backend": "slot",
    "degrade_check_layers": ["audio", "latency"],
    "degrade_check_max_concurrent": 2,
    "degrade_check_min_interval_sec": 0,
}), encoding="utf-8")

seen = []
active = {"n": 0, "max": 0}
lock = threading.Lock()


class _R:
    def __init__(self, rc, out="", err=""):
        self.returncode, self.stdout, self.stderr = rc, out, err


def fake_run(argv, **kwargs):
    sid = argv[argv.index("--slot") + 1]
    with lock:
        active["n"] += 1
        active["max"] = max(active["max"], active["n"])
        seen.append((sid, list(argv), kwargs.get("env")))
    time.sleep(0.08)
    with lock:
        active["n"] -= 1
    if sid == "slot-02":
        ev = {"verdict": "degraded", "account_email": "s2@example.test",
              "reasons": ["server_is_overloaded: Selected model is at capacity"],
              "_evidence_path": "/tmp/check-slot-02.json"}
        return _R(1, json.dumps(ev, ensure_ascii=False), "")
    ev = {"verdict": "healthy", "account_email": f"{sid}@example.test",
          "reasons": [], "_evidence_path": f"/tmp/check-{sid}.json"}
    return _R(0, json.dumps(ev, ensure_ascii=False), "")


orig_run = cas.subprocess.run
flags = []
cas._record_account_flag = lambda pid, reason, cfg=None: flags.append((pid, reason)) or True
cas.subprocess.run = fake_run
buf = io.StringIO()
try:
    with contextlib.redirect_stdout(buf):
        rc = cas.cmd_check(["--all-slots"])
finally:
    cas.subprocess.run = orig_run
out = buf.getvalue()
assert rc == 1, (rc, out)
assert active["max"] <= 2 and active["max"] >= 2, active
called = [s for s, _a, _e in seen]
assert sorted(called) == ["slot-01", "slot-02", "slot-03"], called
assert flags == [("slot-02", "capacity")], flags
# each helper runs its own gate (parent must not set LOCKED)
for _sid, argv, env in seen:
    assert "--json" in argv and "--plan" in argv, argv
    assert "--layers" in argv and "audio,latency" in argv, argv
    assert env is not None and "CODEX_AUTO_SWITCH_DEGRADE_LOCKED" not in env
assert "slot-04" in out and "已停用" in out, out
assert "slot-05" in out and "缺少登录令牌" in out, out
assert "判降智" in out and "slot-02" in out, out
# degraded slot does not abort others: summary includes all results
assert "slot-01" in out and "正常" in out and "slot-03" in out, out
# batch output reports configured limit, live/peak concurrency and this run's max
assert "并发上限 2" in out and "历史最高并发" in out, out
assert "本次实际最高并发 2" in out, out

# --all-slots rejected in non-slot backend
with contextlib.redirect_stderr(io.StringIO()):
    cas.CONFIG_FILE = cfg_path
    orig_scripts = cas._degrade_script_path
    cas._degrade_script_path = lambda: "/tmp/fake-degrade.py"
    orig_load = cas.load_config
    cas.load_config = lambda: {**orig_load(), "account_backend": "cc-switch"}
    try:
        rc2 = cas.cmd_check(["--all-slots"])
    finally:
        cas.load_config = orig_load
        cas._degrade_script_path = orig_scripts
assert rc2 == 2, rc2

print("PASS test_degrade_concurrent")
