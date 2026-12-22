"""Tests for the degrade-check audio-input layer."""
import base64
import contextlib
import importlib.machinery
import importlib.util
import io
import os
import subprocess
import sys
import tempfile
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_tmp = Path(tempfile.mkdtemp(prefix="cas-audio-test-"))
os.environ["CODEX_AUTO_SWITCH_STATE_DIR"] = str(_tmp / "state")
os.environ["CODEX_AUTO_SWITCH_CONFIG"] = str(_tmp / "config.json")


def _load(name, path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


deg = _load("deg_audio", ROOT / "tools" / "degrade-check.py")
cas = _load("cas_audio", ROOT / "codex-auto-switch")
cas.log = lambda *a, **k: None

# ---- 1. generated WAV data URL is a real parseable WAV ----
url = deg._audio_data_url()
assert url.startswith("data:audio/wav;base64,"), url[:40]
raw = base64.b64decode(url.split(",", 1)[1])
with wave.open(io.BytesIO(raw), "rb") as w:
    assert w.getnchannels() == 1
    assert w.getsampwidth() == 2
    assert w.getframerate() == 8000
    assert w.getnframes() == 8000
assert deg._audio_data_url() is url  # cached in-process

# ---- 2. only Astra >= 6.3 accepts input_audio ----
assert deg._supports_audio("gpt-6.3-astra") is True
for m in ("gpt-6.2-astra", "gpt-6.3-sol", "gpt-5.6-luna", "gpt-6.2-sol", "garbage"):
    assert deg._supports_audio(m) is False, m

# ---- 3. outcome classification (401 must NOT be "unsupported") ----
assert deg._audio_outcome({"status": 200}) == "ok"
assert deg._audio_outcome({"status": 200, "sse_error": "boom"}) != "ok"
assert deg._audio_outcome({"status": 400, "error_body":
                           "Audio input is not supported by this model."}) == "unsupported"
assert deg._audio_outcome({"status": 400, "error_body":
                           '{"code":"audio_input_unavailable"}'}) == "unsupported"
assert deg._audio_outcome({"status": 400, "error_body":
                           "Audio input is not available."}) == "unsupported"
assert deg._audio_outcome({"status": 400, "error_body":
                           "server_is_overloaded"}) == "capacity"
assert deg._audio_outcome({"status": 401, "error_body":
                           "token_revoked"}) == "inconclusive"

# ---- 4. level registration across main script / helper / describe schema ----
assert "audio" in cas.DEGRADE_LEVELS
assert cas._kind_label("audio", True) == "音频层"
assert "四层全量" == cas._kind_label("full", True)
level_param = next(p for p in deg.describe()["params"]
                   if p["key"] == "degrade_check_level")
assert "audio" in level_param["options"]
assert level_param["labels"]["audio"]["zh"] == "音频层"
assert level_param["labels"]["full"]["zh"] == "全量（四层）"

# ---- 5. orchestration: early stop / continue / standalone ----
names = ("_check_credentials", "_check_opener", "_check_models", "_check_account_email",
         "_check_audio", "_check_latency", "_check_fingerprint", "_check_capability",
         "_fingerprint_verdict", "_capability_match")
orig = {k: getattr(deg, k) for k in names}
calls = []


def _mark(name, value):
    def fn(*a, **k):
        calls.append(name)
        return value
    return fn


def install(audio_rows):
    deg._check_credentials = lambda *a, **k: ("tok", "acct-123456", "pi")
    deg._check_opener = lambda *a, **k: object()
    deg._check_models = lambda: ["gpt-6.3-astra", "gpt-5.6-luna"]
    deg._check_account_email = lambda *a, **k: "test@example.com"
    deg._check_audio = _mark("audio", audio_rows)
    deg._check_latency = _mark("latency", [{"model_req": "gpt-6.3-astra", "status": 200,
                                            "ms": 1500, "ttft_ms": 300,
                                            "model_resp": "gpt-6.3-astra"}])
    deg._check_fingerprint = _mark("fingerprint", {
        "samples": [{"run": 1, "status": 200, "ms": 42000,
                     "ttft_ms": 350, "n": 250}]})
    deg._check_capability = _mark("capability", {})
    deg._fingerprint_verdict = lambda *a, **k: (set(), [], None)
    deg._capability_match = lambda *a, **k: (set(), set(), [])
    calls.clear()


cfg = {"degrade_check_request_interval_sec": 0}
try:
    # 5a. unsupported -> degraded + immediate return, no later layer runs
    install([{"model": "gpt-6.3-astra", "status": 400,
              "error_body": "Audio input is not supported by this model.",
              "outcome": "unsupported"}])
    ev, _ = deg.run_degrade_check("full", cfg=cfg, save=False)
    assert ev["verdict"] == "degraded", ev
    assert ev.get("skipped_after_audio") is True
    assert set(ev["layers"]) == {"audio"}, ev["layers"]
    assert calls == ["audio"], calls

    # 5b. ok -> full check continues through every later layer
    install([{"model": "gpt-6.3-astra", "status": 200, "outcome": "ok"}])
    ev, _ = deg.run_degrade_check("full", cfg=cfg, save=False)
    assert ev["verdict"] == "healthy", ev
    assert calls[:1] == ["audio"] and calls.count("fingerprint") == 2 \
        and calls[-1] == "capability" and "latency" not in calls, calls
    assert "skipped_after_audio" not in ev
    assert "audio" in ev["layers"] and "latency" in ev["layers"]
    assert ev["layers"]["latency"]["source"] == "fingerprint"
    assert ev["layers"]["latency"]["rows"][0]["ttft_ms"] == 350

    # 5c. standalone audio level never runs later layers
    install([{"model": "gpt-6.3-astra", "status": 200, "outcome": "ok"}])
    ev, _ = deg.run_degrade_check("audio", cfg=cfg, save=False)
    assert ev["verdict"] == "healthy", ev
    assert calls == ["audio"], calls
    assert set(ev["layers"]) == {"audio"}, ev["layers"]
finally:
    for k, fn in orig.items():
        setattr(deg, k, fn)

# ---- 6. CLI accepts --level audio ----
r = subprocess.run([sys.executable, str(ROOT / "tools" / "degrade-check.py"), "--help"],
                   capture_output=True, text=True, timeout=20)
assert r.returncode == 0, (r.stdout, r.stderr)
assert "audio" in r.stdout
assert "audio" in r.stderr or "audio" in r.stdout

# ---- 7. human report renders the audio layer and early-stop note ----
ev = {"verdict": "degraded", "reasons": ["综合: 音频层命中——Astra 被路由到 luna 池, 跳过后续测试"],
      "layers": {"audio": {"rows": [{"model": "gpt-6.3-astra", "status": 400, "ms": 1200,
                                     "outcome": "unsupported",
                                     "error_body": "Audio input is not supported by this model."}]}},
      "skipped_after_audio": True, "ts": "20260101-000000", "kind": "full",
      "account_suffix": "123456", "source": "codex", "trigger": "manual",
      "check_models": []}
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    deg._print_check_report(ev, None)
out = buf.getvalue()
assert "音频层" in out
assert "input_audio 被拒绝" in out
assert "后续层级未执行" in out

print("ALL DEGRADE AUDIO TESTS PASSED")
