"""Connectivity (latency) layer reuses fingerprint layer probe responses.

Covers:
- fingerprint samples record ttft_ms / sse_error / model_resp;
- connectivity rows derived from fingerprint entries exclude the luna control;
- verdict thresholds apply to TTFT (not the long-generation total ms), and
  capacity / overload markers in SSE errors still classify as degraded;
- full mode never sends standalone connectivity probes when fingerprint
  responses are available (audio -> fingerprint -> capability only);
- fallback to the lightweight probe when latency is selected alone or when the
  fingerprint layer yields no reusable rows.
"""
import importlib.machinery
import importlib.util
import json
import os
import tempfile
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_tmp = Path(tempfile.mkdtemp(prefix="cas-latency-reuse-test-"))
os.environ["CODEX_AUTO_SWITCH_STATE_DIR"] = str(_tmp / "state")
os.environ["CODEX_AUTO_SWITCH_CONFIG"] = str(_tmp / "config.json")

loader = importlib.machinery.SourceFileLoader("deg_reuse", str(ROOT / "tools" / "degrade-check.py"))
spec = importlib.util.spec_from_loader("deg_reuse", loader)
deg = importlib.util.module_from_spec(spec)
loader.exec_module(deg)
deg._PROBE_MIN_INTERVAL = 0

# ---- 1. derived connectivity rows exclude the luna control ------------------
entries = {
    "gpt-6.3-astra": {"samples": [
        {"run": 1, "status": 200, "ms": 40000, "ttft_ms": 320, "n": 250},
        {"run": 2, "status": 200, "ms": 41000, "ttft_ms": 480, "n": 250,
         "model_resp": "gpt-6.3-astra"},
    ]},
    "gpt-5.6-luna": {"samples": [
        {"run": 1, "status": 200, "ms": 20000, "ttft_ms": 9000, "n": 250},
    ]},
}
rows = deg._connectivity_rows_from_fingerprint(entries, "gpt-5.6-luna")
assert len(rows) == 2, rows
assert {r["model_req"] for r in rows} == {"gpt-6.3-astra"}, rows
assert [r["ttft_ms"] for r in rows] == [320, 480], rows

# ---- 2. verdict uses TTFT, not long-generation total ms ---------------------
assert deg._latency_verdict([{"status": 200, "ms": 60000, "ttft_ms": 500}])[0] == "healthy"
assert deg._latency_verdict([{"status": 200, "ms": 1000, "ttft_ms": 4500}])[0] == "suspicious"
assert deg._latency_verdict([{"status": 200, "ttft_ms": 6000}] * 2)[0] == "suspicious"
assert deg._latency_verdict([{"status": 200, "ttft_ms": 6000}] * 3)[0] == "degraded"
# fallback to total ms when a legacy/probe row has no ttft_ms
assert deg._latency_verdict([{"status": 200, "ms": 4500}])[0] == "suspicious"

# capacity marker carried in SSE error still flags the account as degraded
_v, _notes = deg._latency_verdict([
    {"status": 200, "ttft_ms": 300,
     "sse_error": '{"error":{"message":"Selected model is at capacity"}}'}])
assert _v == "degraded" and any("过载体" in n for n in _notes), (_v, _notes)
_v, _notes = deg._latency_verdict([{"status": 502, "ttft_ms": None,
                                    "sse_error": "upstream_unavailable"}])
assert _v == "degraded", (_v, _notes)
_v, _notes = deg._latency_verdict([
    {"status": 502, "ttft_ms": None, "sse_error": "bad gateway"}])
assert _v == "error", (_v, _notes)

# ---- 3. fingerprint samples capture ttft_ms / sse_error / model_resp --------
class _FpResp:
    status = 200

    def __init__(self, lines):
        self._lines = lines

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def __iter__(self):
        for line in self._lines:
            yield line.encode("utf-8")


class _FpOpener:
    def __init__(self, lines):
        self._lines = lines

    def open(self, req, timeout=0):
        return _FpResp(self._lines)


_ok_lines = [
    'data: {"type":"response.output_text.delta","delta":"1 2 3"}\n',
    'data: {"type":"response.completed","response":{"model":"gpt-6.3-astra","usage":{}}}\n',
]
_orig_which = shutil.which
deg.shutil.which = lambda name: None  # skip bunx/lmfpd analysis after sampling
try:
    entry = deg._check_fingerprint(_FpOpener(_ok_lines), "tok", "acct", "pi",
                                   "gpt-6.3-astra", 1, 3, "20261222-120000",
                                   "gpt-5.6-luna")
    sm = entry["samples"][0]
    assert isinstance(sm.get("ttft_ms"), int), sm
    assert sm.get("model_resp") == "gpt-6.3-astra", sm
    assert sm.get("sse_error") is None and sm.get("error") is None, sm
    assert sm.get("n") == 3, sm

    _cap_lines = [
        'data: {"type":"error","error":{"message":"Selected model is at capacity"}}\n',
    ]
    entry_err = deg._check_fingerprint(_FpOpener(_cap_lines), "tok", "acct", "pi",
                                       "gpt-6.3-astra", 1, 3, "20261222-120001",
                                       "gpt-5.6-luna")
    sm_err = entry_err["samples"][0]
    assert "capacity" in (sm_err.get("sse_error") or ""), sm_err
    derived = deg._connectivity_rows_from_fingerprint(
        {"gpt-6.3-astra": entry_err}, "gpt-5.6-luna")
    assert deg._is_overloaded(derived[0])
finally:
    deg.shutil.which = _orig_which

# ---- 4. orchestration: full mode reuses fingerprint, no latency probe ------
_names = ("_check_credentials", "_check_opener", "_check_models", "_check_account_email",
          "_check_audio", "_check_latency", "_check_fingerprint", "_check_capability",
          "_fingerprint_verdict", "_capability_match")
_orig = {k: getattr(deg, k) for k in _names}
_calls = []


def _install(fp_factory, audio_rows=None):
    deg._check_credentials = lambda *a, **k: ("tok", "acct-123456", "pi")
    deg._check_opener = lambda *a, **k: object()
    deg._check_models = lambda: ["gpt-6.3-astra", "gpt-5.6-luna"]
    deg._check_account_email = lambda *a, **k: "test@example.com"
    deg._check_audio = lambda *a, **k: (_calls.append("audio") or
        (audio_rows if audio_rows is not None
         else [{"model": "gpt-6.3-astra", "status": 200, "outcome": "ok"}]))

    def _fp(opener, token, account, originator, model, *a, **k):
        _calls.append("fingerprint:" + model)
        return fp_factory(model)

    deg._check_fingerprint = _fp

    def _lat(*a, **k):
        _calls.append("latency")
        return [{"model_req": "gpt-6.3-astra", "status": 200, "ms": 1500,
                 "ttft_ms": 300, "model_resp": "gpt-6.3-astra"}]

    deg._check_latency = _lat
    deg._check_capability = lambda *a, **k: (_calls.append("capability") or {})
    deg._fingerprint_verdict = lambda *a, **k: (set(), ["指纹: 正常"], True)
    deg._capability_match = lambda *a, **k: (set(), set(), ["能力: 正常"])
    _calls.clear()


_cfg = {"degrade_check_request_interval_sec": 0}


def _fp_healthy(model):
    if model == "gpt-6.3-astra":
        return {"samples": [
            {"run": 1, "status": 200, "ms": 30000, "ttft_ms": 300, "n": 250},
            {"run": 2, "status": 200, "ms": 40000, "ttft_ms": 400, "n": 250},
        ]}
    # control pool is slow; must not pollute the connectivity median
    return {"samples": [{"run": 1, "status": 200, "ms": 20000, "ttft_ms": 9000,
                         "n": 250}]}


try:
    _install(_fp_healthy)
    ev, _ = deg.run_degrade_check("full", cfg=_cfg, save=False)
    assert ev["verdict"] == "healthy", ev
    assert _calls == ["audio", "fingerprint:gpt-6.3-astra",
                      "fingerprint:gpt-5.6-luna", "capability"], _calls
    assert "latency" not in _calls, _calls
    lat = ev["layers"]["latency"]
    assert lat["source"] == "fingerprint", lat
    assert lat["models"] == ["gpt-6.3-astra"], lat
    assert [r["ttft_ms"] for r in lat["rows"]] == [300, 400], lat["rows"]
    assert lat["rows"][0]["model_req"] == "gpt-6.3-astra"
    assert any("首 token 中位耗时 350ms" in r for r in ev["reasons"]), ev["reasons"]
    # reasons keep canonical order: latency before fingerprint
    ri_lat = next(i for i, r in enumerate(ev["reasons"]) if r.startswith("连接层:"))
    ri_fp = next(i for i, r in enumerate(ev["reasons"]) if r.startswith("指纹:"))
    assert ri_lat < ri_fp, ev["reasons"]

    # 4b. overload carried by reused fingerprint response -> degraded
    def _fp_overloaded(model):
        if model == "gpt-6.3-astra":
            return {"samples": [{"run": 1, "status": 200, "ms": 30000,
                                 "ttft_ms": 300,
                                 "sse_error": "Selected model is at capacity"}]}
        return {"samples": [{"run": 1, "status": 200, "ms": 20000,
                             "ttft_ms": 500, "n": 250}]}

    _install(_fp_overloaded)
    ev, _ = deg.run_degrade_check("full", cfg=_cfg, save=False)
    assert ev["verdict"] == "degraded", ev
    assert ev["layers"]["latency"]["source"] == "fingerprint", ev["layers"]
    assert "latency" not in _calls, _calls

    # 4c. slow reused TTFT (>4000ms) with 2 samples -> suspicious
    def _fp_slow(model):
        if model == "gpt-6.3-astra":
            return {"samples": [
                {"run": 1, "status": 200, "ms": 30000, "ttft_ms": 4300},
                {"run": 2, "status": 200, "ms": 30000, "ttft_ms": 4400},
            ]}
        return {"samples": [{"run": 1, "status": 200, "ms": 10000, "ttft_ms": 500}]}

    _install(_fp_slow)
    ev, _ = deg.run_degrade_check("full", cfg=_cfg, save=False)
    assert ev["verdict"] == "suspicious", ev
    assert ev["layers"]["latency"]["source"] == "fingerprint", ev["layers"]
    assert "latency" not in _calls, _calls

    # 4d. single-model mode also reuses fingerprint responses (no luna target)
    _install(_fp_healthy)
    ev, _ = deg.run_degrade_check("full", models=["gpt-6.3-astra"], single_model=True,
                                  cfg=_cfg, save=False, layers=["latency", "fingerprint"])
    assert ev["layers"]["latency"]["source"] == "fingerprint", ev["layers"]
    assert _calls == ["fingerprint:gpt-6.3-astra"], _calls
    assert ev["layers"]["latency"]["models"] == ["gpt-6.3-astra"]

    # 4e. latency alone (no fingerprint layer) keeps the lightweight probe
    _install(_fp_healthy)
    ev, _ = deg.run_degrade_check("full", cfg=_cfg, save=False, layers=["latency"])
    assert _calls == ["latency"], _calls
    assert ev["layers"]["latency"]["source"] == "probe", ev["layers"]
    assert ev["layers"]["latency"]["models"] == ["gpt-6.3-astra", "gpt-5.6-luna"]

    # 4f. fingerprint yields no reusable rows -> fallback probe, never left untested
    _install(lambda model: {})
    ev, _ = deg.run_degrade_check("full", cfg=_cfg, save=False)
    assert _calls == ["audio", "fingerprint:gpt-6.3-astra",
                      "fingerprint:gpt-5.6-luna", "latency", "capability"], _calls
    assert ev["layers"]["latency"]["source"] == "probe", ev["layers"]

    # 4g. audio early stop still short-circuits everything (no fingerprint/quota spend)
    _install(_fp_healthy, audio_rows=[{"model": "gpt-6.3-astra", "status": 400,
                                       "error_body": "Audio input is not supported",
                                       "outcome": "unsupported"}])
    ev, _ = deg.run_degrade_check("full", cfg=_cfg, save=False)
    assert ev["verdict"] == "degraded" and ev.get("skipped_after_audio") is True, ev
    assert _calls == ["audio"], _calls
finally:
    for k, fn in _orig.items():
        setattr(deg, k, fn)

print("ALL DEGRADE LATENCY REUSE TESTS PASSED")
