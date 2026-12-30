"""In-flight request concurrency + running checks + historical peak across main/helper UIs."""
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
       "degrade_check_max_concurrent": 3,
       "degrade_check_request_interval_sec": 0,
       "language": "zh"}
_cfg_file = Path(os.environ["CODEX_AUTO_SWITCH_CONFIG"])
_cfg_file.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")

# ---- 1. initial state: nothing running, no peak -------------------------
st = cas._degrade_concurrency_status(cfg)
assert st["limit"] == 3 and st["current"] == 0 and st["active"] == [], st
assert st["checks"] == 0 and st["check_rows"] == [], st
assert st["peak"] == 0 and st["check_peak"] == 0, st

# ---- 2. gate acquire counts running checks, NOT in-flight requests ------
g1, skip = cas._degrade_gate_acquire(cfg, "manual", key="slot-01")
assert g1 and not skip, skip
st = cas._degrade_concurrency_status(cfg)
assert st["checks"] == 1 and st["check_rows"][0]["key"] == "slot-01", st
assert st["current"] == 0 and st["inflight"] == 0 and st["active"] == [], st

h2, skip2 = deg._check_gate_acquire({**deg.DEGRADE_DEFAULTS, **cfg}, "cli-batch",
                                    key="slot-02")
assert h2 and not skip2, skip2
st = cas._degrade_concurrency_status(cfg)
assert st["checks"] == 2 and st["current"] == 0, st
assert [a["key"] for a in st["check_rows"]] == ["slot-01", "slot-02"], st
hst = deg._degrade_concurrency_status(cfg)
assert hst["checks"] == 2 and hst["current"] == 0, hst

g3, skip3 = cas._degrade_gate_acquire(cfg, "tui-manual", key="slot-03")
assert g3 and not skip3, skip3
g4, skip4 = cas._degrade_gate_acquire(cfg, "manual", key="slot-04")
assert g4 is None and "上限" in skip4, skip4
assert cas._degrade_concurrency_status(cfg)["checks"] == 3

# ---- 3. in-flight probe requests are the primary concurrency metric -----
deg._INFLIGHT_CTX.update({"key": "slot-01", "trigger": "manual", "limit": 3})
p1 = deg._inflight_begin("gpt-6.3-astra")
assert p1 and p1.exists(), p1
deg._INFLIGHT_CTX.update({"key": "slot-02", "trigger": "cli-batch", "limit": 3})
p2 = deg._inflight_begin("gpt-6.3-astra")
assert p2 and p2.exists(), p2
st = cas._degrade_concurrency_status(cfg)
assert st["current"] == 2 and st["inflight"] == 2 and st["peak"] == 2, st
assert st["checks"] == 3, st
assert [a["key"] for a in st["active"]] == ["slot-01", "slot-02"], st
assert st["active"][0]["model"] == "gpt-6.3-astra" and st["active"][0]["pid"] > 0, st
assert set(st["peak_keys"]) == {"slot-01", "slot-02"}, st
assert cas._degrade_concurrency_status(cfg)["peak"] == deg._degrade_concurrency_status(cfg)["peak"]
# dead/stale in-flight markers are pruned and ignored
dead = cas.STATE_DIR / "degrade-check-inflight-999999-1.json"
dead.write_text(json.dumps({"id": "999999-1", "pid": 999999, "key": "ghost",
                            "started_at": time.time()}), encoding="utf-8")
old = cas.STATE_DIR / "degrade-check-inflight-1-99.json"
old.write_text(json.dumps({"id": "1-99", "pid": os.getpid(), "key": "old",
                            "started_at": time.time() - 3600}), encoding="utf-8")
assert cas._degrade_concurrency_status(cfg)["current"] == 2
assert not dead.exists() and not old.exists()

# ---- 4. human-readable formats + TUI chip -------------------------------
txt = cas._degrade_concurrency_text(st, cfg)
assert "在途请求 2/3 · 历史最高 2" in txt, txt
assert "运行中检测 3" in txt and "在途请求: slot-01·手动" in txt, txt
compact = cas._degrade_concurrency_text(st, cfg, compact=True)
assert compact.startswith("在途请求 2/3 · 历史最高 2"), compact
assert "在途: slot-01, slot-02" in compact and "运行中检测 3" in compact, compact
en = cas._degrade_concurrency_text(st, cfg, zh=False, compact=True)
assert "in-flight requests 2/3" in en and "peak 2" in en, en
assert "running checks 3" in en and "in-flight: slot-01, slot-02" in en, en
# TUI panel compact pair: in-flight requests / limit (peak shown separately)
assert cas._degrade_concurrency_pair(st) == "2/3", cas._degrade_concurrency_pair(st)
st_pair = {"current": 0, "peak": 2, "limit": 3}
assert cas._degrade_concurrency_pair(st_pair) == "0/3", cas._degrade_concurrency_pair(st_pair)
assert cas._degrade_concurrency_pair({"current": 1, "peak": 2}) == "1/1"
assert cas._degrade_concurrency_pair(None) == "0/1"
zh_conc = cas._STR["zh"]["dash_conc"].format(
    pair=cas._degrade_concurrency_pair(st_pair), peak=st_pair["peak"])
assert zh_conc == "在途 0/3（峰值 2）", zh_conc
en_conc = cas._STR["en"]["dash_conc"].format(
    pair=cas._degrade_concurrency_pair(st_pair), peak=st_pair["peak"])
assert en_conc == "in-flight 0/3 (peak 2)", en_conc
# TUI idle redraw signature reacts to in-flight check / peak / limit changes
sig_active = cas._degrade_concurrency_signature(st)
assert sig_active == cas._degrade_concurrency_signature(cas._degrade_concurrency_status(cfg))
assert sig_active[0] == 2 and sig_active[1] == 3 and len(sig_active[2]) == 2
assert cas._degrade_concurrency_signature({**st, "limit": 4}) != sig_active
assert cas._degrade_concurrency_signature({**st, "peak": 4, "peak_at": 1.0}) != sig_active

# ---- 5. release clears in-flight + checks but keeps historical peaks -----
deg._inflight_end(p2)
assert cas._degrade_concurrency_status(cfg)["current"] == 1
assert cas._degrade_concurrency_signature(cas._degrade_concurrency_status(cfg)) != sig_active
deg._inflight_end(p1)
for gate in (g3, h2, g1):
    if isinstance(gate, cas._DegradeGate):
        cas._degrade_gate_release(gate)
    else:
        deg._check_gate_release(gate)
st = cas._degrade_concurrency_status(cfg)
assert st["current"] == 0 and st["active"] == [] and st["checks"] == 0, st
assert st["peak"] == 2 and st["peak_at"] > 0 and st["check_peak"] == 3, st
assert set(st["peak_keys"]) == {"slot-01", "slot-02"}, st
assert list(cas.STATE_DIR.glob("degrade-check-inflight-*.json")) == []
assert list(cas.STATE_DIR.glob("degrade-check-active-*.json")) == []

# lower concurrency later must not lower either historical peak
g5, skip5 = cas._degrade_gate_acquire(cfg, "manual", key="slot-05")
assert g5 and not skip5, skip5
deg._INFLIGHT_CTX.update({"key": "slot-05", "trigger": "manual", "limit": 3})
p5 = deg._inflight_begin("gpt-6.3-astra")
st = cas._degrade_concurrency_status(cfg)
assert st["current"] == 1 and st["checks"] == 1 and st["peak"] == 2, st
deg._inflight_end(p5)
cas._degrade_gate_release(g5)
assert cas._degrade_concurrency_status(cfg)["current"] == 0
sig_idle = cas._degrade_concurrency_signature(cas._degrade_concurrency_status(cfg))
assert sig_idle[0] == 0 and sig_idle[1] == 0 and sig_idle[2] == () and sig_idle[3] == ()
g6_sig, skip6s = cas._degrade_gate_acquire(cfg, "manual", key="slot-06")
assert g6_sig and not skip6s, skip6s
sig_busy = cas._degrade_concurrency_signature(cas._degrade_concurrency_status(cfg))
assert sig_busy != sig_idle and sig_busy[3] != (), (sig_idle, sig_busy)
cas._degrade_gate_release(g6_sig)
assert cas._degrade_concurrency_signature(cas._degrade_concurrency_status(cfg)) == sig_idle

# ---- 6. `check --concurrency` text + JSON --------------------------------
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    assert cas.cmd_check(["--concurrency"]) == 0
out = buf.getvalue()
assert "降智在途请求: 在途请求 0/3 · 历史最高 2" in out, out
assert "当前没有在途请求" not in out or "历史最高: 2 并发" in out, out
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    assert cas.cmd_check(["--concurrency", "--json"]) == 0
j = json.loads(buf.getvalue())
assert j["current"] == 0 and j["inflight"] == 0 and j["checks"] == 0, j
assert j["limit"] == 3 and j["peak"] == 2 and j["check_peak"] == 3, j
assert j["peak_at"] > 0 and set(j["peak_keys"]) == {"slot-01", "slot-02"}, j
# displays a live in-flight request + its trigger/account/model
g7, skip7 = cas._degrade_gate_acquire(cfg, "manual", key="slot-07")
assert g7 and not skip7, skip7
deg._INFLIGHT_CTX.update({"key": "slot-07", "trigger": "manual", "limit": 3})
p7 = deg._inflight_begin("gpt-6.3-astra")
try:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        assert cas.cmd_check(["--concurrency"]) == 0
    out = buf.getvalue()
    assert "在途请求 1/3" in out and "slot-07·手动·gpt-6.3-astra" in out, out
    assert "运行中检测 1" in out, out
finally:
    deg._inflight_end(p7)
    cas._degrade_gate_release(g7)

# ---- 7. status text + JSON include in-flight concurrency ----------------
cas.scan_candidates_cached = lambda c, force=False: ([], [], False)
cas._SNAP_META.update({"saved_at": 0, "valid_until": 0, "queried_at_max": 0,
                       "cfg_snapshot": None})
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    cas.print_status(cfg)
sout = buf.getvalue()
assert "降智在途: 在途请求 0/3 · 历史最高 2" in sout, sout
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    cas.print_status(cfg, json_only=True)
sj = json.loads(buf.getvalue())
dc = sj["degrade_concurrency"]
assert dc["limit"] == 3 and dc["current"] == 0 and dc["peak"] == 2, dc
assert dc["checks"] == 0 and dc["check_peak"] == 3, dc

# ---- 8. TUI strings ------------------------------------------------------
assert cas._STR["zh"]["row_degrade_concurrency"] == "并发"
assert cas._STR["en"]["row_degrade_concurrency"] == "Concurrency"
assert cas._STR["zh"]["degrade_conc_running"] == "检测中"

print("ALL DEGRADE CONCURRENCY STATUS TESTS PASSED")
