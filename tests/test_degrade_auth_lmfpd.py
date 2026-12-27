"""Regression tests: 401/403 auth failures must never look like degradation,
and lmfpd/bunx dependency progress must not be mistaken for a verdict error."""
import importlib.machinery
import importlib.util
import io
import json
import os
import tempfile
import urllib.error
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_tmp = Path(tempfile.mkdtemp(prefix="cas-auth-test-"))
os.environ["CODEX_AUTO_SWITCH_STATE_DIR"] = str(_tmp / "state")
os.environ["CODEX_AUTO_SWITCH_CONFIG"] = str(_tmp / "config.json")


def _load(name, path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


deg = _load("deg_auth", ROOT / "tools" / "degrade-check.py")
cas = _load("cas_auth", ROOT / "codex-auto-switch")
cas.log = lambda *a, **k: None

AUTH_BODY = json.dumps({
    "error": {"message": "Encountered invalidated oauth token for user, failing request",
              "type": None, "code": "token_revoked", "param": None},
    "status": 401,
})


# ---- 1. auth failure classification ----
assert deg._is_auth_failure({"status": 401, "error_body": AUTH_BODY})
assert deg._is_auth_failure({"status": 403, "error_body": "unsupported_country_region_territory"})
assert deg._is_auth_failure({"status": 200, "error_body": "token_revoked"})
assert not deg._is_auth_failure({"status": 200})
assert not deg._is_auth_failure({"status": 400, "error_body": "server_is_overloaded"})
assert deg._capability_outcome({"status": 401, "error_body": AUTH_BODY}) == "auth"
assert deg._capability_outcome({"status": 403, "error_body": "region"}) == "auth"
assert deg._capability_outcome({"status": 400, "error_body": "server_is_overloaded"}) == "capacity"


# ---- 2. capability probes short-circuit on the first 401 ----
seen = []


class _AuthResp:
    status = 401

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def __iter__(self):
        return iter(())


class _AuthOpener:
    def open(self, req, timeout=0):
        data = json.loads(req.data.decode())
        seen.append((data["model"], data["reasoning"]["effort"]))
        raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {},
                                     io.BytesIO(AUTH_BODY.encode()))


deg._PROBE_MIN_INTERVAL = 0
cap = deg._check_capability(_AuthOpener(), "tok", "acct", "pi",
                            ["gpt-6.3-astra", "gpt-5.6-luna"])
assert seen == [("gpt-6.3-astra", "disabled"), ("gpt-5.6-luna", "medium")], seen
for m, e in cap.items():
    assert e["outcome"] == "auth", (m, e)
    assert e["score"] == 0
    assert "token_revoked" in e["error_body"]
    assert all(v["pass"] is None for v in e["questions"].values()), (m, e)
    assert all(v.get("error") for v in e["questions"].values())

# ---- 3. capability match never treats auth failures as "same wrong as luna" ----
matched, bad, notes = deg._capability_match(cap, "gpt-5.6-luna")
assert not matched and not bad, (matched, bad)
assert any("鉴权失效" in n and "不计入" in n for n in notes), notes
assert any("差分无效" in n for n in notes), notes
assert not any("同题同错" in n for n in notes), notes

# luna answered (all wrong), astra hit 401: still no corroboration
cap_mixed = {
    "gpt-5.6-luna": {"outcome": "ok", "score": 0, "questions": {
        q: {"pass": False} for q, *_ in deg.CAPABILITY_QUESTIONS}},
    "gpt-6.3-astra": cap["gpt-6.3-astra"],
}
matched, bad, notes = deg._capability_match(cap_mixed, "gpt-5.6-luna")
assert not matched and not bad, (matched, bad)
assert not any("同题同错" in n for n in notes), notes

# ---- 4. full check with 401 everywhere -> error, never suspicious/degraded ----
_orig = {k: getattr(deg, k) for k in
         ("_check_credentials", "_check_opener", "_check_models",
          "_check_account_email", "_codex_probe", "run")}
try:
    deg._check_credentials = lambda *a, **k: ("tok", "acct-123456", "pi")
    deg._check_opener = lambda *a, **k: object()
    deg._check_models = lambda: ["gpt-6.3-astra", "gpt-5.6-luna"]
    deg._check_account_email = lambda *a, **k: "revoked@example.com"
    deg._codex_probe = lambda *a, **k: {
        "status": 401, "error_body": AUTH_BODY, "ms": 1100, "ttft_ms": None,
        "model_resp": None, "error": None, "sse_error": None, "text": ""}
    deg.run = lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("lmfpd must not run on all-401 samples"))
    ev, _ = deg.run_degrade_check("full", cfg={"degrade_check_request_interval_sec": 0},
                                  save=False, trigger="tui-manual")
    assert ev["verdict"] == "error", ev["verdict"]
    joined = " ".join(ev["reasons"])
    assert "鉴权失效" in joined, ev["reasons"]
    assert "同题同错" not in joined and "互相印证" not in joined, ev["reasons"]
    assert cap["gpt-6.3-astra"]["outcome"] == "auth"
    assert "跳过指纹判定" in " ".join(
        (e.get("analysis_error") or "")
        for e in ev["layers"]["fingerprint"]["entries"].values())
finally:
    for k, fn in _orig.items():
        setattr(deg, k, fn)


# ---- 5. lmfpd pre-warm, progress hygiene and tolerant JSON parsing ----
assert deg._clean_lmfpd_err("Resolving dependencies\nResolved, downloaded and extracted [2]\n") == ""
assert "boom" in deg._clean_lmfpd_err("Resolving dependencies\nboom")
PROGRESS = "Resolving dependencies\nResolved, downloaded and extracted [2]\n"
ANALYSIS = {
    "prediction": "gpt-6.3-astra", "decision": "accept", "probability": 0.93,
    "results": [{"model": "gpt-6.3-astra", "score": 0.93},
                {"model": "gpt-5.6-luna", "score": 0.01}],
}
lmfpd_out = PROGRESS + json.dumps({"rounds": [{"analysis": ANALYSIS}]}) + "\n"


class _OkResp:
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def __iter__(self):
        yield ("data: " + json.dumps({
            "type": "response.output_text.delta",
            "delta": " ".join(str(i % 300 + 1) for i in range(250))}) + "\n").encode()
        yield b'data: {"type":"response.completed","response":{"model":"gpt-6.3-astra","usage":{}}}\n'


class _OkOpener:
    def open(self, req, timeout=0):
        return _OkResp()


class _Completed:
    def __init__(self, rc=0, stdout="", stderr=""):
        self.returncode, self.stdout, self.stderr = rc, stdout, stderr


run_calls = []
deg._LMFPD_WARMED = False
deg.run = lambda cmd, timeout=60: (
    run_calls.append(cmd) or _Completed(0, lmfpd_out if "--help" not in cmd else "", PROGRESS))
try:
    entry = deg._check_fingerprint(_OkOpener(), "tok", "acct", "pi",
                                   "gpt-6.3-astra", 2, 250, "test-auth-1",
                                   "gpt-5.6-luna")
    assert entry["analysis"] and entry["analysis"]["prediction"] == "gpt-6.3-astra", entry
    assert len(run_calls) == 2 and "--help" in run_calls[0], run_calls
    assert "--input" in run_calls[1], run_calls
    # second model reuses the warmed dependency, no extra --help call
    deg._check_fingerprint(_OkOpener(), "tok", "acct", "pi",
                           "gpt-6.3-astra", 2, 250, "test-auth-2", "gpt-5.6-luna")
    assert len(run_calls) == 3, run_calls
finally:
    deg.run = _orig["run"]

# lmfpd fails with only bunx progress on stderr -> clean error text
deg.run = lambda cmd, timeout=60: _Completed(1, "", PROGRESS)
try:
    bad_entry = deg._check_fingerprint(_OkOpener(), "tok", "acct", "pi",
                                       "gpt-6.3-astra", 2, 250, "test-auth-3",
                                       "gpt-5.6-luna")
    assert bad_entry["analysis"] is None
    assert "Resolving dependencies" not in (bad_entry["analysis_error"] or ""), bad_entry
    assert "lmfpd 输出无法解析 rc=1" in (bad_entry["analysis_error"] or ""), bad_entry
finally:
    deg.run = _orig["run"]


# ---- 6. TUI/CLI evidence rendering does not call 401 answers "wrong" ----
ev_old = {
    "layers": {"capability": {
        "luna": "gpt-5.6-luna", "effort": "disabled",
        "per_model": {
            "gpt-5.6-luna": {"outcome": "auth", "effort": "medium", "score": 0,
                             "error_body": AUTH_BODY,
                             "questions": {q: {"pass": None, "status": 401,
                                               "error": AUTH_BODY[:120]}
                                           for q, *_ in deg.CAPABILITY_QUESTIONS}},
            "gpt-6.3-astra": {"outcome": "auth", "effort": "disabled", "score": 0,
                              "error_body": AUTH_BODY,
                              "questions": {q: {"pass": None, "status": 401,
                                                "error": AUTH_BODY[:120]}
                                            for q, *_ in deg.CAPABILITY_QUESTIONS}},
        }}},
    "verdict": "error", "reasons": ["综合: 鉴权失效（401/403 token_revoked）"],
}
lines = [txt for txt, _ in cas.format_check_evidence_rich(ev_old, "zh")]
blob = "\n".join(lines)
assert "鉴权失效 · 不计入判定" in blob, blob
assert "同题同错" not in blob and "错题 " not in blob, blob
lines_en = [txt for txt, _ in cas.format_check_evidence_rich(ev_old, "en")]
assert "auth failure · ignored" in "\n".join(lines_en)

# ---- 7. mixed 200 + mass-401 report: auth failures must not fold into "passed" ----
ev_mixed = {
    "verdict": "inconclusive",
    "layers": {},
    "reasons": [
        "音频层 gpt-6.3-astra: input_audio 被接受（音频输入可用）",
        "连接层: 全部模型无成功响应 Encountered invalidated oauth token "
        "[code=token_revoked]",
        "指纹 gpt-6.3-astra: 无官方判定（全部采样鉴权失效（401/403 token_revoked），"
        "跳过指纹判定）",
        "能力层 gpt-6.3-astra: 鉴权失效（401/403 token_revoked），"
        "本次无有效回答，不计入降智判定",
        "能力层: 对照 gpt-5.6-luna 鉴权失效（401/403），差分无效",
    ],
}
assert cas._decisive_check_summary(ev_mixed, True) == "鉴权失效"
assert cas._decisive_check_summary(ev_mixed, False) == "auth revoked"
mixed_lines = [txt for txt, _ in cas.format_check_evidence_rich(ev_mixed, "zh")]
mixed_blob = "\n".join(mixed_lines)
assert "其余 1 项通过" in mixed_blob and "其余 3 项通过" not in mixed_blob, mixed_blob
assert "▲ 连接层: 全部模型无成功响应" in mixed_blob, mixed_blob
assert "▲ 能力层: 对照 gpt-5.6-luna 鉴权失效" in mixed_blob, mixed_blob

print("ALL DEGRADE AUTH/LMFPD TESTS PASSED")
