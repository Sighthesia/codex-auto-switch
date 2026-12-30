"""Concurrency status + historical peak tracking across main/helper gates and UIs."""
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_tmp = Path(tempfile.mkdtemp(prefix="cas-conc-status-test-"))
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


cas = _load("cas_cs", ROOT / "codex-auto-switch")
deg = _load("deg_cs", ROOT / "tools" / "degrade-check.py")
cas.log = lambda *a, **k: None
cas.DRY_RUN = False

cfg = {"degrade_check_min_interval_sec": 0,
       "degrade_check_max_concurrent": 3, "language": "zh"}
_cfg_file = Path(os.environ["CODEX_AUTO_SWITCH_CONFIG"])
_cfg_file.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")

# ---- 1. initial state: nothing running, no peak -------------------------
st = cas._degrade_concurrency_status(cfg)
assert st["limit"] == 3 and st["current"] == 0 and st["active"] == [], st
assert st["peak"] == 0, st

# ---- 2. main gate acquire registers active check + updates peak ---------
g1, skip = cas._degrade_gate_acquire(cfg, "manual", key="slot-01")
assert g1 and not skip, skip
st = cas._degrade_concurrency_status(cfg)
assert st["current"] == 1 and st["peak"] == 1, st
assert st["active"][0]["key"] == "slot-01", st
assert st["active"][0]["trigger"] == "manual", st
assert st["active"][0]["started_at"] > 0 and st["active"][0]["pid"] > 0, st
assert st["peak_keys"] == ["slot-01"], st

# helper gate on a second slot increments active/peak and sees the same state
h2, skip2 = deg._check_gate_acquire({**deg.DEGRADE_DEFAULTS, **cfg}, "cli-batch",
                                    key="slot-02")
assert h2 and not skip2, skip2
st = cas._degrade_concurrency_status(cfg)
assert st["current"] == 2 and st["peak"] == 2, st
assert [a["key"] for a in st["active"]] == ["slot-01", "slot-02"], st
assert set(st["peak_keys"]) == {"slot-01", "slot-02"}, st
hst = deg._degrade_concurrency_status(cfg)
assert hst["current"] == 2 and hst["peak"] == 2, hst

# third concurrent check updates peak to 3; fourth is rejected by the cap
g3, skip3 = cas._degrade_gate_acquire(cfg, "tui-manual", key="slot-03")
assert g3 and not skip3, skip3
g4, skip4 = cas._degrade_gate_acquire(cfg, "manual", key="slot-04")
assert g4 is None and "上限" in skip4, skip4
st = cas._degrade_concurrency_status(cfg)
assert st["current"] == 3 and st["peak"] == 3, st
assert st["active"][2]["key"] == "slot-03", st
assert st["active"][2]["trigger"] == "tui-manual", st

# ---- 3. human-readable formats -------------------------------------------
txt = cas._degrade_concurrency_text(st, cfg)
assert "当前 3/3" in txt and "历史最高 3" in txt, txt
assert "运行中" in txt and "slot-01·手动" in txt and "slot-02·批量并发" in txt, txt
compact = cas._degrade_concurrency_text(st, cfg, compact=True)
assert compact.startswith("当前 3/3 · 历史最高 3"), compact
assert "运行: slot-01, slot-02, slot-03" in compact, compact
en = cas._degrade_concurrency_text(st, cfg, zh=False, compact=True)
assert "current 3/3" in en and "peak 3" in en and "running:" in en, en
# TUI panel compact pair: current/concurrency limit (peak shown separately)
assert cas._degrade_concurrency_pair(st) == "3/3", cas._degrade_concurrency_pair(st)
st_pair = {"current": 0, "peak": 2, "limit": 3}
assert cas._degrade_concurrency_pair(st_pair) == "0/3", cas._degrade_concurrency_pair(st_pair)
assert cas._degrade_concurrency_pair({"current": 1, "peak": 2}) == "1/1"
assert cas._degrade_concurrency_pair(None) == "0/1"
# dash_conc renders current/limit plus the historical peak (zh + en)
zh_conc = cas._STR["zh"]["dash_conc"].format(
    pair=cas._degrade_concurrency_pair(st_pair), peak=st_pair["peak"])
assert zh_conc == "并发数 0/3（峰值 2）", zh_conc
en_conc = cas._STR["en"]["dash_conc"].format(
    pair=cas._degrade_concurrency_pair(st_pair), peak=st_pair["peak"])
assert en_conc == "concurrency 0/3 (peak 2)", en_conc
# TUI idle redraw signature reacts to live permit/peak/limit changes
sig_active = cas._degrade_concurrency_signature(st)
assert sig_active == cas._degrade_concurrency_signature(cas._degrade_concurrency_status(cfg))
assert sig_active[0] == 3 and len(sig_active[1]) == 3

# ---- 4. release clears active entries but keeps historical peak ---------
for gate in (g3, h2, g1):
    if isinstance(gate, cas._DegradeGate):
        cas._degrade_gate_release(gate)
    else:
        deg._check_gate_release(gate)
st = cas._degrade_concurrency_status(cfg)
assert st["current"] == 0 and st["active"] == [], st
assert st["peak"] == 3 and st["peak_at"] > 0, st
assert set(st["peak_keys"]) == {"slot-01", "slot-02", "slot-03"}, st
active_files = list(cas.STATE_DIR.glob("degrade-check-active-*.json"))
assert active_files == [], active_files

# lower concurrency later must not lower the historical peak
g5, skip5 = cas._degrade_gate_acquire(cfg, "manual", key="slot-05")
assert g5 and not skip5, skip5
st = cas._degrade_concurrency_status(cfg)
assert st["current"] == 1 and st["peak"] == 3, st
cas._degrade_gate_release(g5)
assert cas._degrade_concurrency_status(cfg)["current"] == 0
sig_idle = cas._degrade_concurrency_signature(cas._degrade_concurrency_status(cfg))
assert sig_idle[0] == 0 and sig_idle[1] == () and sig_idle[2] == 3
g6_sig, skip6s = cas._degrade_gate_acquire(cfg, "manual", key="slot-06")
assert g6_sig and not skip6s, skip6s
sig_busy = cas._degrade_concurrency_signature(cas._degrade_concurrency_status(cfg))
assert sig_busy != sig_idle and sig_busy[0] == 1, (sig_idle, sig_busy)
assert sig_busy[1][0][1] == "slot-06", sig_busy
cas._degrade_gate_release(g6_sig)
assert cas._degrade_concurrency_signature(cas._degrade_concurrency_status(cfg)) == sig_idle
# limit changes and peak updates also move the signature
assert cas._degrade_concurrency_signature({**st, "limit": 4}) != sig_active
assert cas._degrade_concurrency_signature({**st, "peak": 4, "peak_at": 1.0}) != sig_active

# ---- 5. `check --concurrency` text + JSON --------------------------------
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    assert cas.cmd_check(["--concurrency"]) == 0
out = buf.getvalue()
assert "降智检测并发: 当前 0/3" in out, out
assert "历史最高 3" in out and "历史最高: 3 并发" in out, out
assert "当前没有运行中的检测" in out, out
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    assert cas.cmd_check(["--concurrency", "--json"]) == 0
j = json.loads(buf.getvalue())
assert j["current"] == 0 and j["limit"] == 3 and j["peak"] == 3, j
assert j["peak_at"] > 0 and set(j["peak_keys"]) == {"slot-01", "slot-02", "slot-03"}, j
# displays a live active check and its trigger/account
g6, skip6 = cas._degrade_gate_acquire(cfg, "manual", key="slot-06")
assert g6 and not skip6, skip6
try:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        assert cas.cmd_check(["--concurrency"]) == 0
    out = buf.getvalue()
    assert "当前 1/3" in out and "运行中: slot-06" in out, out
    assert "触发=手动" in out, out
finally:
    cas._degrade_gate_release(g6)

# ---- 6. status text + JSON include concurrency ---------------------------
cas.scan_candidates_cached = lambda c, force=False: ([], [], False)
cas._SNAP_META.update({"saved_at": 0, "valid_until": 0, "queried_at_max": 0,
                       "cfg_snapshot": None})
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    cas.print_status(cfg)
sout = buf.getvalue()
assert "降智并发: 当前 0/3 · 历史最高 3" in sout, sout
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    cas.print_status(cfg, json_only=True)
sj = json.loads(buf.getvalue())
dc = sj["degrade_concurrency"]
assert dc["limit"] == 3 and dc["current"] == 0 and dc["peak"] == 3, dc

# ---- 7. TUI strings / row wiring -----------------------------------------
assert cas._STR["zh"]["row_degrade_concurrency"] == "并发"
assert cas._STR["en"]["row_degrade_concurrency"] == "Concurrency"
assert cas._STR["zh"]["degrade_conc_running"] == "检测中"

print("ALL DEGRADE CONCURRENCY STATUS TESTS PASSED")
