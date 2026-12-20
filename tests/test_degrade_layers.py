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

# ---- 1. describe schema + TUI rows: five layer checkboxes, audio first ----
schema = deg.describe()
lp = next(p for p in schema["params"] if p["key"] == "degrade_check_layers")
assert lp["type"] == "multi"
assert lp["options"] == ["audio", "latency", "fingerprint", "capability", "persistent"]
assert lp["default"] == lp["options"]
assert lp["labels"]["audio"]["zh"] == "音频输入"
assert lp["labels"]["persistent"]["zh"] == "持久化模式"

rows = cas._schema_rows(schema, {"degrade_check_layers": list(deg.DEGRADE_LAYERS)},
                        "zh", catalog_fn=lambda: ["gpt-6.3-astra"])
layer_rows = [r for r in rows if r.get("param_key") == "degrade_check_layers"]
assert len(layer_rows) == 5, layer_rows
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
assert cas.load_config()["degrade_check_layers"] == ["audio", "persistent"]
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

# ---- 6. orchestration over arbitrary layer subsets ----
_mock_names = ("_check_credentials", "_check_opener", "_check_models", "_check_account_email",
               "_check_audio", "_check_latency", "_check_fingerprint", "_check_capability",
               "_check_persistent", "_persistent_verdict", "_fingerprint_verdict",
               "_capability_match")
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
    deg._check_fingerprint = _mark("fingerprint", {})
    deg._check_capability = _mark("capability", {})
    deg._check_persistent = _mark("persistent", [])
    deg._fingerprint_verdict = lambda *a, **k: fp_verdict or (set(), [], None)
    deg._capability_match = lambda *a, **k: cap_match or (set(), [])
    deg._persistent_verdict = lambda *a, **k: (set(), [])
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
            cap_match=({"gpt-6.3-astra"}, ["能力层: 与 luna 同题同错"]))
    ev, _ = deg.run_degrade_check("full", cfg=_cfg, save=False,
                                  layers=["capability", "fingerprint"])
    assert ev["kind"] == "fingerprint+capability", ev["kind"]
    assert _calls.count("fingerprint") == 2 and _calls.count("capability") == 1, _calls
    assert _calls.index("fingerprint") < _calls.index("capability"), _calls
    assert "audio" not in _calls and "latency" not in _calls and "persistent" not in _calls
    assert set(ev["layers"]) == {"fingerprint", "capability"}, ev["layers"]
    assert ev["verdict"] == "degraded", ev
    assert any("互相印证" in r for r in ev["reasons"]), ev["reasons"]

    # 6d. capability alone never escalates to degraded (at most suspicious)
    install([], cap_match=({"gpt-6.3-astra"}, ["能力层: 与 luna 同题同错"]))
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

    # 6g. persistent can run alone and reports its own layer
    install([])
    ev, _ = deg.run_degrade_check("persistent", cfg=_cfg, save=False)
    assert _calls == ["persistent"], _calls
    assert set(ev["layers"]) == {"persistent"}, ev["layers"]
    assert ev["kind"] == "persistent"
finally:
    for k, fn in _orig.items():
        setattr(deg, k, fn)

# ---- 7. CLI accepts --layers and combination tokens ----
r = subprocess.run([sys.executable, str(ROOT / "tools" / "degrade-check.py"), "--help"],
                   capture_output=True, text=True, timeout=20)
assert r.returncode == 0, (r.stdout, r.stderr)
assert "--layers" in r.stdout and "audio" in r.stdout
r = subprocess.run([sys.executable, str(ROOT / "tools" / "degrade-check.py"),
                    "--layers", "bogus", "--config", str(cfg_path)],
                   capture_output=True, text=True, timeout=20)
assert r.returncode == 2 and "--layers" in r.stderr, (r.returncode, r.stdout, r.stderr)

print("ALL DEGRADE LAYER TESTS PASSED")
