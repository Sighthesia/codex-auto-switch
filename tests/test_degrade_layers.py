"""Tests for selectable degrade-check layers (audio as primary layer)."""
import importlib.machinery
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_tmp = Path(tempfile.mkdtemp(prefix="cas-layers-test-"))
os.environ["CODEX_AUTO_SWITCH_STATE_DIR"] = str(_tmp / "state")
os.environ["CODEX_AUTO_SWITCH_CONFIG"] = str(_tmp / "config.json")


def _load(name, path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


deg = _load("deg_layers", ROOT / "tools" / "degrade-check.py")
cas = _load("cas_layers", ROOT / "codex-auto-switch")
cas.log = lambda *a, **k: None

# ---- 1. describe schema + TUI rows: four layer checkboxes, audio first ----
schema = deg.describe()
lp = next(p for p in schema["params"] if p["key"] == "degrade_check_layers")
assert lp["type"] == "multi"
assert lp["options"] == ["audio", "latency", "fingerprint", "capability"]
assert lp["default"] == lp["options"]
assert lp["labels"]["audio"]["zh"] == "音频输入"
assert "persistent" not in lp["labels"]

rows = cas._schema_rows(schema, {"degrade_check_layers": list(deg.DEGRADE_LAYERS)},
                        "zh", catalog_fn=lambda: ["gpt-6.3-astra"])
layer_rows = [r for r in rows if r.get("param_key") == "degrade_check_layers"]
assert len(layer_rows) == 4, layer_rows
assert [r["model"] for r in layer_rows] == lp["options"]
assert "音频输入" in layer_rows[0]["label"], layer_rows[0]
assert all("gpt-6.3-astra" not in r["label"] for r in layer_rows), layer_rows
model_rows = [r for r in rows if r.get("param_key") == "degrade_check_models"]
assert [r["model"] for r in model_rows] == ["gpt-6.3-astra"], model_rows

# ---- 2. layer normalization / resolution ----
assert deg._canonical_layers("latency,audio") == ["audio", "latency"]
assert deg._canonical_layers(["capability", "audio", "audio"]) == ["audio", "capability"]
assert deg._canonical_layers("bogus") is None
assert deg._resolve_layers("full") == deg.DEGRADE_LAYERS
assert deg._resolve_layers("full", ["latency"]) == ("latency",)
assert deg._resolve_layers("audio+capability") == ("audio", "capability")
assert deg._resolve_layers("capability,latency") == ("latency", "capability")

# ---- 3. helper config: explicit layers win; legacy preset migrates ----
cfg_path = _tmp / "helper-config.json"
cfg_path.write_text(json.dumps({"degrade_check_level": "audio"}), encoding="utf-8")
assert deg._load_config(str(cfg_path))["degrade_check_layers"] == ["audio"]
cfg_path.write_text(json.dumps({
    "degrade_check_level": "audio",
    "degrade_check_layers": ["capability", "latency"],
}), encoding="utf-8")
assert deg._load_config(str(cfg_path))["degrade_check_layers"] == ["latency", "capability"]
cfg_path.write_text(json.dumps({
    "degrade_check_level": "audio",
    "degrade_check_layers": ["audio", "persistent"],
}), encoding="utf-8")
assert deg._load_config(str(cfg_path))["degrade_check_layers"] == ["audio"]
cfg_path.write_text(json.dumps({"degrade_check_layers": ["bogus"]}), encoding="utf-8")
assert deg._load_config(str(cfg_path))["degrade_check_layers"] == list(deg.DEGRADE_LAYERS)
cfg_path.write_text("{}", encoding="utf-8")
assert deg._load_config(str(cfg_path))["degrade_check_layers"] == list(deg.DEGRADE_LAYERS)

# ---- 4. main config migration / labels / argv mapping ----
cas.CONFIG_FILE = _tmp / "main-config.json"
cas.CONFIG_FILE.write_text(json.dumps({"degrade_check_level": "fingerprint"}), encoding="utf-8")
assert cas.load_config()["degrade_check_layers"] == ["fingerprint"]
cas.CONFIG_FILE.write_text(json.dumps({
    "degrade_check_level": "latency",
    "degrade_check_layers": ["persistent", "audio"],
}), encoding="utf-8")
assert cas.load_config()["degrade_check_layers"] == ["audio"]
cas.CONFIG_FILE.write_text(json.dumps({"degrade_check_layers": []}), encoding="utf-8")
assert cas.load_config()["degrade_check_layers"] == list(cas.DEGRADE_LAYERS)
assert cas._degrade_kind_for_layers(["latency", "audio"]) == "audio+latency"
assert cas._degrade_kind_for_layers(cas.DEGRADE_LAYERS) == "full"
assert cas._degrade_kind_for_layers(["fingerprint"]) == "fingerprint"
assert cas._degrade_layers_from_cfg({"degrade_check_level": "audio"}) == ["audio"]
assert cas._degrade_layer_args("audio+latency") == ["--layers", "audio,latency"]
assert cas._degrade_layer_args("audio") == ["--level", "audio"]
assert cas._degrade_layer_args("full") == ["--level", "full"]
assert cas._kind_label("audio+capability", True) == "音频层+能力层"
assert cas._kind_label("audio+capability", False) == "audio+capability"

# ---- 5. audio is attached as input_audio in the probe request ----
captured = {}


class _Resp:
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def __iter__(self):
        yield b'data: {"type":"response.output_text.delta","delta":"ok"}\n'
        yield b'data: {"type":"response.completed","response":{"model":"gpt-6.3-astra","usage":{}}}\n'


class _Opener:
    def open(self, req, timeout=0):
        captured["body"] = json.loads(req.data.decode())
        return _Resp()


deg._PROBE_MIN_INTERVAL = 0
probe_row = deg._codex_probe(_Opener(), "tok", "acct", "codex_cli_rs",
                             "gpt-6.3-astra", "hi", audio_url=deg._audio_data_url())
assert probe_row["status"] == 200 and probe_row.get("model_resp") == "gpt-6.3-astra"
parts = captured["body"]["input"][0]["content"]
assert [p["type"] for p in parts] == ["input_text", "input_audio"], parts
assert parts[1]["audio_url"] == deg._audio_data_url()
assert deg._audio_outcome(probe_row) == "ok"

# ---- 5b. capability layer probes Astra >= 6.3 at the persistent effort ----
assert deg.CAPABILITY_EFFORT == "disabled"
assert deg._supports_persistent_effort("gpt-6.3-astra") is True
assert deg._supports_persistent_effort("gpt-6.2-astra") is False
assert deg._capability_effort("gpt-6.3-astra") == "disabled"
assert deg._capability_effort("gpt-5.6-luna") == "medium"
assert deg._capability_outcome({"status": 200}) == "ok"
assert deg._capability_outcome({
    "status": 400,
    "error_body": '{"error":{"type":"invalid_request_error","code":"unsupported_value",'
                  '"message":"Unsupported value: \'disabled\' is not supported with this model."}}',
}) == "unsupported"
assert deg._capability_outcome({"status": 400, "error_body": "server_is_overloaded"}) == "capacity"
assert deg._capability_outcome({"status": 401, "error_body": "token_revoked"}) == "inconclusive"

_orig_questions = deg.CAPABILITY_QUESTIONS
_cap_seen = []


class _CapResp:
    def __init__(self, status=200):
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def __iter__(self):
        if self.status == 200:
            yield b'data: {"type":"response.output_text.delta","delta":"100283"}\n'
            yield b'data: {"type":"response.completed","response":{"model":"gpt-6.3-astra","usage":{}}}\n'


class _CapOpener:
    def __init__(self, status=200, body="", fail_on=None):
        self.status, self.body, self.fail_on = status, body, fail_on
        self.n = 0

    def open(self, req, timeout=0):
        self.n += 1
        data = json.loads(req.data.decode())
        _cap_seen.append((data["model"], data["reasoning"]["effort"]))
        if self.fail_on is not None and self.n == self.fail_on:
            raise urllib.error.HTTPError(req.full_url, self.status, "err", {},
                                         io.BytesIO(self.body.encode()))
        return _CapResp(self.status if self.fail_on is None else 200)


import io
import urllib.error
try:
    _cap_seen.clear()
    cap_out = deg._check_capability(_CapOpener(), "tok", "acct", "pi",
                                    ["gpt-6.3-astra", "gpt-5.6-luna"])
    assert [e for m, e in _cap_seen if m == "gpt-6.3-astra"] == ["disabled"] * 6, _cap_seen
    assert [e for m, e in _cap_seen if m == "gpt-5.6-luna"] == ["medium"] * 6, _cap_seen
    assert cap_out["gpt-6.3-astra"]["outcome"] == "ok"
    assert cap_out["gpt-6.3-astra"]["effort"] == "disabled"
    assert cap_out["gpt-5.6-luna"]["effort"] == "medium"

    # rejected persistent effort -> immediate stop, single probe, degraded
    _cap_seen.clear()
    body = json.dumps({"error": {"type": "invalid_request_error", "code": "unsupported_value",
                                 "param": "reasoning.effort",
                                 "message": "Unsupported value: 'disabled' is not supported with this model."}})
    cap_bad = deg._check_capability(_CapOpener(status=400, body=body, fail_on=1), "tok",
                                    "acct", "pi", ["gpt-6.3-astra"])
    assert cap_bad["gpt-6.3-astra"]["outcome"] == "unsupported", cap_bad
    assert len(_cap_seen) == 1, _cap_seen
    matched, cbad, notes = deg._capability_match(cap_bad, "gpt-5.6-luna")
    assert not matched and cbad == {"gpt-6.3-astra"}, (matched, cbad)
    assert any("persistent 强度" in n and "判降智" in n for n in notes), notes
finally:
    deg.CAPABILITY_QUESTIONS = _orig_questions

# ---- 6. orchestration over arbitrary layer subsets ----
_mock_names = ("_check_credentials", "_check_opener", "_check_models", "_check_account_email",
               "_check_audio", "_check_latency", "_check_fingerprint", "_check_capability",
               "_fingerprint_verdict", "_capability_match")
_orig = {k: getattr(deg, k) for k in _mock_names}
_calls = []


def _mark(name, value):
    def fn(*a, **k):
        _calls.append(name)
        return value
    return fn


def install(audio_rows, *, fp_verdict=None, cap_match=None):
    deg._check_credentials = lambda *a, **k: ("tok", "acct-123456", "pi")
    deg._check_opener = lambda *a, **k: object()
    deg._check_models = lambda: ["gpt-6.3-astra", "gpt-5.6-luna"]
    deg._check_account_email = lambda *a, **k: "test@example.com"
    deg._check_audio = _mark("audio", audio_rows)
    deg._check_latency = _mark("latency", [{"model_req": "gpt-6.3-astra", "status": 200,
                                            "ms": 1500, "ttft_ms": 300,
                                            "model_resp": "gpt-6.3-astra"}])
    deg._check_fingerprint = _mark("fingerprint", {
        "samples": [{"run": 1, "status": 200, "ms": 12000,
                     "ttft_ms": 300, "n": 250}]})
    deg._check_capability = _mark("capability", {})
    deg._fingerprint_verdict = lambda *a, **k: fp_verdict or (set(), [], None)
    deg._capability_match = lambda *a, **k: cap_match or (set(), set(), [])
    _calls.clear()


_cfg = {"degrade_check_request_interval_sec": 0}
try:
    # 6a. audio selected (even listed last) runs first and early-stops on rejection
    install([{"model": "gpt-6.3-astra", "status": 400,
              "error_body": "Audio input is not supported by this model.",
              "outcome": "unsupported"}])
    ev, _ = deg.run_degrade_check("full", cfg=_cfg, save=False, layers=["latency", "audio"])
    assert ev["verdict"] == "degraded", ev
    assert ev["kind"] == "audio+latency", ev["kind"]
    assert ev["layers_selected"] == ["audio", "latency"]
    assert ev.get("skipped_after_audio") is True
    assert set(ev["layers"]) == {"audio"}, ev["layers"]
    assert _calls == ["audio"], _calls

    # 6b. audio ok -> only the other selected layer runs; unselected layers skipped
    install([{"model": "gpt-6.3-astra", "status": 200, "outcome": "ok"}])
    ev, _ = deg.run_degrade_check("full", cfg=_cfg, save=False, layers=["audio", "latency"])
    assert ev["verdict"] == "healthy", ev
    assert _calls == ["audio", "latency"], _calls
    assert set(ev["layers"]) == {"audio", "latency"}, ev["layers"]
    assert "skipped_after_audio" not in ev

    # 6c. fingerprint + capability only: canonical order, mutual corroboration
    install([], fp_verdict=({"gpt-6.3-astra"}, ["指纹 gpt-6.3-astra: prediction=gpt-5.6-luna"], True),
            cap_match=({"gpt-6.3-astra"}, set(), ["能力层: 与 luna 同题同错"]))
    ev, _ = deg.run_degrade_check("full", cfg=_cfg, save=False,
                                  layers=["capability", "fingerprint"])
    assert ev["kind"] == "fingerprint+capability", ev["kind"]
    assert _calls.count("fingerprint") == 2 and _calls.count("capability") == 1, _calls
    assert _calls.index("fingerprint") < _calls.index("capability"), _calls
    assert "audio" not in _calls and "latency" not in _calls
    assert set(ev["layers"]) == {"fingerprint", "capability"}, ev["layers"]
    assert ev["verdict"] == "degraded", ev
    assert any("互相印证" in r for r in ev["reasons"]), ev["reasons"]

    # 6d. capability alone never escalates to degraded (at most suspicious)
    install([], cap_match=({"gpt-6.3-astra"}, set(), ["能力层: 与 luna 同题同错"]))
    ev, _ = deg.run_degrade_check("full", cfg=_cfg, save=False, layers=["capability"])
    assert _calls == ["capability"], _calls
    assert set(ev["layers"]) == {"capability"}, ev["layers"]
    assert ev["verdict"] == "suspicious", ev

    # 6e. audio as sole layer without an audio-capable model is a prerequisite error
    install([])
    try:
        deg.run_degrade_check("full", models=["gpt-5.6-luna"], cfg=_cfg, save=False,
                              layers=["audio"])
        raise AssertionError("audio-only without Astra >= 6.3 should fail")
    except deg._CheckUnavailable as e:
        assert "audio" in str(e), e

    # 6f. audio in a combo without an audio-capable model is skipped, others continue
    install([])
    ev, _ = deg.run_degrade_check("full", models=["gpt-5.6-luna"], cfg=_cfg, save=False,
                                  layers=["audio", "latency"])
    assert _calls == ["latency"], _calls
    assert set(ev["layers"]) == {"latency"}, ev["layers"]
    assert any("跳过音频输入检测" in r for r in ev["reasons"]), ev["reasons"]

    # 6g. capability layer rejection of the persistent effort is decisive
    install([], cap_match=(set(), {"gpt-6.3-astra"},
                           ["能力层 gpt-6.3-astra: reasoning.effort=disabled 被拒绝"]))
    ev, _ = deg.run_degrade_check("full", cfg=_cfg, save=False, layers=["capability"])
    assert _calls == ["capability"], _calls
    assert set(ev["layers"]) == {"capability"}, ev["layers"]
    assert ev["kind"] == "capability"
    assert ev["verdict"] == "degraded", ev
    assert any("persistent 强度" in r for r in ev["reasons"]), ev["reasons"]

    # 6h. retired persistent layer is no longer a layer expression
    assert deg._canonical_layers("persistent") is None
    assert deg._resolve_layers("persistent") == deg.DEGRADE_LAYERS
finally:
    for k, fn in _orig.items():
        setattr(deg, k, fn)

# ---- 7. CLI accepts --layers and combination tokens ----
r = subprocess.run([sys.executable, str(ROOT / "tools" / "degrade-check.py"), "--help"],
                   capture_output=True, text=True, timeout=20)
assert r.returncode == 0, (r.stdout, r.stderr)
assert "--layers" in r.stdout and "audio" in r.stdout
assert "persistent|full" not in r.stdout and "capability,persistent" not in r.stdout
r = subprocess.run([sys.executable, str(ROOT / "tools" / "degrade-check.py"),
                    "--layers", "bogus", "--config", str(cfg_path)],
                   capture_output=True, text=True, timeout=20)
assert r.returncode == 2 and "--layers" in r.stderr, (r.returncode, r.stdout, r.stderr)

print("ALL DEGRADE LAYER TESTS PASSED")
