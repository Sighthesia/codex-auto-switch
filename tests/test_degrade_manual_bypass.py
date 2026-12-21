"""Manual degrade checks bypass the min-interval throttle.

Manual triggers (CLI `check`, TUI check, `check --all-slots`) must still
obey per-account single-flight and the global concurrency cap, but must not
be rejected as "too soon" after an automatic or manual check.
"""
import importlib.machinery
import importlib.util
import os
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_tmp = Path(tempfile.mkdtemp(prefix="cas-manual-bypass-test-"))
os.environ["CODEX_AUTO_SWITCH_STATE_DIR"] = str(_tmp / "state")
os.environ["CODEX_AUTO_SWITCH_CONFIG"] = str(_tmp / "config.json")
os.environ.pop("CODEX_AUTO_SWITCH_DEGRADE_LOCKED", None)


def _load(name, path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


cas = _load("cas_manual", ROOT / "codex-auto-switch")
deg = _load("deg_manual", ROOT / "tools" / "degrade-check.py")
cas.log = lambda *a, **k: None

# ---- trigger classification ----
for trig in ("manual", "tui-manual", "cli-batch"):
    assert cas._is_manual_check_trigger(trig) is True, trig
    assert deg._is_manual_check_trigger(trig) is True, trig
for trig in ("after-switch", "manual-switch", "periodic", "t1", "", None):
    assert cas._is_manual_check_trigger(trig) is False, trig
    assert deg._is_manual_check_trigger(trig) is False, trig

# ---- main gate: manual/tui/batch bypass interval, auto still throttled ----
cfg = {"degrade_check_min_interval_sec": 900,
       "degrade_check_max_concurrent": 2}
for _k in ("slot-01", "slot-02"):
    cas._degrade_gate_paths(_k)[1].unlink(missing_ok=True)

# First automatic check writes the timestamp
g, skip = cas._degrade_gate_acquire(cfg, "after-switch", key="slot-01")
assert g is not None and not skip, skip
cas._degrade_gate_release(g)

# Immediate manual checks are allowed despite the 900s interval
for trig in ("manual", "tui-manual", "cli-batch"):
    gm, skipm = cas._degrade_gate_acquire(cfg, trig, key="slot-01")
    assert gm is not None and not skipm, (trig, skipm)
    # while held, single-flight still rejects another manual check
    gdup, skipdup = cas._degrade_gate_acquire(cfg, trig, key="slot-01")
    assert gdup is None and "正在进行" in skipdup, (trig, skipdup)
    cas._degrade_gate_release(gm)

# Automatic check immediately after manual is still throttled
ga, skipa = cas._degrade_gate_acquire(cfg, "after-switch", key="slot-01")
assert ga is None and "过近" in skipa, skipa
# manual-switch (auto check after a manual switch) stays throttled too
gas, skips = cas._degrade_gate_acquire(cfg, "manual-switch", key="slot-01")
assert gas is None and "过近" in skips, skips

# Other account unaffected; its manual check also allowed right away
gb, skipb = cas._degrade_gate_acquire(cfg, "manual", key="slot-02")
assert gb is not None and not skipb, skipb
cas._degrade_gate_release(gb)

# ---- helper gate: same semantics ----
dcfg = {**deg.DEGRADE_DEFAULTS, "degrade_check_min_interval_sec": 900,
        "degrade_check_max_concurrent": 2}
for _k in ("slot-01", "slot-02"):
    deg._gate_paths(_k)[1].unlink(missing_ok=True)
h0, skip0 = deg._check_gate_acquire(dcfg, "after-switch", key="slot-01")
assert h0 is not None and not skip0, skip0
deg._check_gate_release(h0)
for trig in ("manual", "tui-manual", "cli-batch"):
    hm, skipm = deg._check_gate_acquire(dcfg, trig, key="slot-01")
    assert hm is not None and not skipm, (trig, skipm)
    hdup, skipdup = deg._check_gate_acquire(dcfg, trig, key="slot-01")
    assert hdup is None and "正在进行" in skipdup, (trig, skipdup)
    deg._check_gate_release(hm)
ha, skipa = deg._check_gate_acquire(dcfg, "after-switch", key="slot-01")
assert ha is None and "过近" in skipa, skipa

# Manual bypass still respects the global concurrency cap
hm1, skipm1 = deg._check_gate_acquire(dcfg, "manual", key="slot-01")
hm2, skipm2 = deg._check_gate_acquire(dcfg, "tui-manual", key="slot-02")
assert hm1 is not None and hm2 is not None, (skipm1, skipm2)
for _k in ("slot-03",):
    deg._gate_paths(_k)[1].unlink(missing_ok=True)
h3, skip3 = deg._check_gate_acquire(dcfg, "manual", key="slot-03")
assert h3 is None and "上限" in skip3, skip3
deg._check_gate_release(hm1)
deg._check_gate_release(hm2)

print("DEGRADE MANUAL BYPASS TESTS PASSED")
