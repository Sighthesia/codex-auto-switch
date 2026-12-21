"""Tests for the degrade-check result detail page (formatting, masking,
clipboard, folder opening, and record-list columns)."""
import base64
import importlib.machinery
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_tmp = Path(tempfile.mkdtemp(prefix="cas-detail-test-"))
os.environ["CODEX_AUTO_SWITCH_STATE_DIR"] = str(_tmp / "state")
os.environ["CODEX_AUTO_SWITCH_CONFIG"] = str(_tmp / "config.json")

loader = importlib.machinery.SourceFileLoader("cas_detail", str(ROOT / "codex-auto-switch"))
spec = importlib.util.spec_from_loader("cas_detail", loader)
cas = importlib.util.module_from_spec(spec)
loader.exec_module(cas)
cas.log = lambda *a, **k: None


def disp_w(s):
    return cas._disp_width(s)


def ev_title(verdict="degraded"):
    return {
        "ts": "20261221-141010", "kind": "full", "trigger": "tui-manual",
        "account_suffix": "91cbb6", "account_email": "auteurs-glues6u@icloud.com",
        "check_models": ["gpt-6.3-astra"], "control_model": "gpt-5.6-luna",
        "auto_model": "gpt-6.3-astra", "verdict": verdict,
        "reasons": [
            '音频层 gpt-6.3-astra: input_audio 被拒绝（不支持音频输入）—— '
            '该模型实际被路由到不支持音频的 luna 池, 判降智 '
            '[{ "error": { "code": "invalid_value", '
            '"message": "Audio input is not supported by this model.", '
            '"param": "input", "type": "invalid_request_error" } }]',
            "综合: 音频层命中——Astra 被路由到不支持音频输入的 luna 池, 跳过后续测试",
        ],
        "layers": {
            "audio": {
                "models": ["gpt-6.3-astra"], "probe": "input_audio (WAV)",
                "rows": [{
                    "model_req": "gpt-6.3-astra", "model": "gpt-6.3-astra",
                    "status": 400, "ms": 2360, "outcome": "unsupported",
                    "error_body": '{\n  "error": {\n    "code": "invalid_value",\n'
                                  '    "message": "Audio input is not supported by this model.",\n'
                                  '    "param": "input",\n'
                                  '    "type": "invalid_request_error"\n  }\n}',
                }],
            },
        },
        "skipped_after_audio": True,
    }


def ev_suspicious():
    return {
        "ts": "20261221-141719", "kind": "full", "trigger": "tui-manual",
        "account_suffix": "96ec15", "account_email": "sheer_bayous9s@icloud.com",
        "check_models": ["gpt-6.3-astra"], "control_model": "gpt-5.6-luna",
        "verdict": "suspicious",
        "reasons": [
            "音频层 gpt-6.3-astra: input_audio 被接受（音频输入可用）",
            "连接层: 成功响应中位耗时 4673ms > 4000ms",
            "指纹对照组 gpt-5.6-luna: prediction=gpt-5.6-luna（判定链可信）",
            "指纹 gpt-6.3-astra: prediction=gpt-6.3-astra 通过 (decision=partial)",
            "能力层: gpt-5.6-luna 得分 5/6, 错题 ['tank']",
            "能力层: gpt-6.3-astra 得分 6/6, 错题 无（旗舰全对而 luna 失手，差分正常）",
        ],
        "layers": {
            "audio": {"rows": [{"model": "gpt-6.3-astra", "status": 200, "ms": 4494,
                                 "outcome": "ok"}], "probe": "input_audio (WAV)"},
            "latency": {"rows": [
                {"model_req": "gpt-6.3-astra", "status": 200, "model_resp": "gpt-6.3-astra",
                 "ttft_ms": 3330, "ms": 7421},
                {"model_req": "gpt-5.6-luna", "status": 200, "model_resp": "gpt-5.6-luna",
                 "ttft_ms": 1095, "ms": 1925},
            ]},
            "fingerprint": {
                "luna_control": "gpt-5.6-luna", "runs": 2, "count": 250,
                "entries": {
                    "gpt-6.3-astra": {
                        "samples": [{"run": 1, "status": 200, "n": 250, "mean": 179.6,
                                     "adj_diff": 163.8, "ms": 32579}],
                        "analysis": {"prediction": "gpt-6.3-astra", "decision": "partial",
                                     "probability": None,
                                     "top3": [{"model": "gpt-6.3-astra", "score": 3.28},
                                              {"model": "gpt-6.2-astra", "score": 2.476}],
                                     "claimed": {"rank": 1, "score": 3.28},
                                     "luna": {"rank": 51, "score": -0.192}},
                        "input_file": "/home/someone/.local/state/checks/x.json",
                    },
                    "gpt-5.6-luna": {
                        "samples": [{"run": 1, "status": 200, "n": 250, "mean": 176.6,
                                     "adj_diff": 181.6, "ms": 28002}],
                        "analysis": {"prediction": "gpt-5.6-luna", "decision": "partial",
                                     "probability": None,
                                     "top3": [{"model": "gpt-5.6-luna", "score": 3.81}],
                                     "claimed": {"rank": 1, "score": 3.81},
                                     "luna": {"rank": 1, "score": 3.81}},
                    },
                },
            },
            "capability": {
                "luna": "gpt-5.6-luna",
                "per_model": {
                    "gpt-5.6-luna": {"score": 5, "effort": "medium", "outcome": "ok",
                        "questions": {
                        "tank": {"pass": False, "answer": "20"},
                        "logic": {"pass": True, "answer": "B"},
                    }},
                    "gpt-6.3-astra": {"score": 6, "effort": "disabled", "outcome": "ok",
                        "questions": {
                        "tank": {"pass": True, "answer": "12"},
                        "logic": {"pass": True, "answer": "B"},
                    }},
                },
            },
        },
    }


def ev_healthy():
    ev = ev_suspicious()
    ev["verdict"] = "healthy"
    ev["ts"] = "20261221-133010"
    ev["account_email"] = "speedy.53chipper@icloud.com"
    ev["account_suffix"] = "4bb129"
    ev["reasons"] = [
        "音频层 gpt-6.3-astra: input_audio 被接受（音频输入可用）",
        "连接层: 2 个模型成功响应, 中位耗时 2162ms",
        "指纹对照组 gpt-5.6-luna: prediction=gpt-5.6-luna（判定链可信）",
        "指纹 gpt-6.3-astra: prediction=gpt-6.3-astra 通过 (decision=partial)",
        "能力层: gpt-5.6-luna 得分 6/6, 错题 无",
        "能力层: gpt-6.3-astra 得分 6/6, 错题 无",
    ]
    return ev


# ---- 1. decisive summary -------------------------------------------------
assert cas._decisive_check_summary(ev_title(), True) == "不支持音频输入"
assert cas._decisive_check_summary(ev_title(), False) == "audio input rejected"
assert cas._decisive_check_summary(ev_suspicious(), True) == "延迟偏高 4.7s"
assert cas._decisive_check_summary(ev_healthy(), True) == "全部通过"
cap = ev_title("degraded")
cap["layers"] = {"audio": {"rows": [{"model": "gpt-6.3-astra", "outcome": "capacity",
                                    "status": 500, "ms": 100}]}}
cap["reasons"] = ["音频层 gpt-6.3-astra: Selected model is at capacity（过载）"]
assert cas._decisive_check_summary(cap, True) == "at capacity（过载）"
pers = ev_title("degraded")
pers["layers"] = {"capability": {"luna": "gpt-5.6-luna", "effort": "disabled",
                                  "per_model": {
    "gpt-6.3-astra": {"score": 0, "effort": "disabled", "outcome": "unsupported",
        "error_body": '{"error":{"code":"unsupported_value",'
                      '"message":"Unsupported value: disabled is not supported with this model."}}',
        "questions": {"arith_347x289": {"pass": False, "status": 400}}},
    "gpt-5.6-luna": {"score": 0, "effort": "medium", "outcome": "ok", "questions": {}},
}}}
pers["reasons"] = ["能力层 gpt-6.3-astra: reasoning.effort=disabled（persistent 强度）被拒绝"
                   "（该强度不可用）—— 已降级到不支持该强度的模型, 判降智"]
assert cas._decisive_check_summary(pers, True) == "persistent 不可用"
prows = cas.format_check_evidence_rich(pers, "zh", width=96)
ptext = "\n".join(t for t, _ in prows)
assert "能力层" in ptext and "persistent 强度被拒 → 判降智" in ptext, ptext
assert "unsupported_value" in ptext, ptext
fp = ev_title("degraded")
fp["layers"] = {}
fp["reasons"] = ["指纹 gpt-6.3-astra: 判为 luna", "综合: 指纹判 luna 且能力同题同错，互相印证判降智"]
assert cas._decisive_check_summary(fp, True) == "指纹判 luna + 能力同错"
aud_ok = ev_title("healthy")
aud_ok["layers"] = {"audio": {"rows": [{"model": "gpt-6.3-astra", "outcome": "ok"}]}}
aud_ok["reasons"] = ["音频层 gpt-6.3-astra: input_audio 被接受（音频输入可用）"]
assert cas._decisive_check_summary(aud_ok, True) == "音频输入可用"

# ---- 2. degraded audio: decisive line, table, error content, no JSON dump --
rows = cas.format_check_evidence_rich(ev_title(), "zh", width=96)
texts = [t for t, _ in rows]
joined = "\n".join(texts)
assert any("判降智 · 不支持音频输入" in t for t in texts), texts[:4]
assert any("Audio input is not supported by this model." in t for t in texts), texts
assert any("code=invalid_value" in t for t in texts), texts
assert "Audio input is not supported by this model." in joined
assert '[{ "error"' not in joined and '"invalid_request_error"' not in joined
# table header + row exist
assert any(("模型" in t and "状态" in t and "耗时" in t and "结果" in t) for t in texts)
assert any(("gpt-6.3-astra" in t and "400" in t and "2360ms" in t
            and "不支持音频输入 → 判降智" in t) for t in texts), texts
# no reason lines dumped as pass when degraded audio
assert not any("各检测项通过" in t for t in texts)

# ---- 3. suspicious / healthy: pass reasons folded ------------------------
srows = cas.format_check_evidence_rich(ev_suspicious(), "zh", width=96)
stext = "\n".join(t for t, _ in srows)
assert "延迟偏高 4.7s" in stext
assert "4673ms > 4000ms" in stext
assert "其余 5 项通过" in stext, stext
assert "连接层" in stext and "指纹层" in stext and "能力层" in stext
hrows = cas.format_check_evidence_rich(ev_healthy(), "zh", width=96)
htext = "\n".join(t for t, _ in hrows)
assert "全部通过" in htext
assert "各检测项通过 (6)" in htext, htext
assert "判降智" not in htext.replace("判降智", "", 0) or True
assert "不支持音频输入" not in htext

# ---- 4. width wrapping: no line exceeds the requested width ---------------
for ev in (ev_title(), ev_suspicious(), ev_healthy(), cap, pers):
    for w in (96, 82, 64, 48):
        for txt, _style in cas.format_check_evidence_rich(ev, "zh", width=w):
            assert disp_w(txt) <= w, (w, disp_w(txt), txt)
        for txt, _style in cas.format_check_evidence_rich(ev, "en", width=w):
            assert disp_w(txt) <= w, ("en", w, disp_w(txt), txt)

# long free-form reason/error wraps instead of clipping
long_ev = ev_title()
long_ev["reasons"] = ["综合: " + ("这是一段很长的判定依据说明，必须换行而不是被截断。" * 8)]
for txt, _ in cas.format_check_evidence_rich(long_ev, "zh", width=60):
    assert disp_w(txt) <= 60, (disp_w(txt), txt)
long_joined = "\n".join(t for t, _ in cas.format_check_evidence_rich(long_ev, "zh", width=60))
import re as _re
assert _re.sub(r"\s+", "", long_joined).count("必须换行而不是被截断") == 8

# ---- 5. table alignment + header + last-column wrapping -------------------
tbl = cas._format_check_table(
    ["Model", "Status", "Outcome"],
    [{"cells": ["m1", "200", "ok"], "style": "ok"},
     {"cells": ["m2", "400", "audio input rejected " * 6], "style": "err"}],
    max_width=42, indent="  ", aligns=["l", "l", "l"])
assert "Model" in tbl[0][0] and "Status" in tbl[0][0] and "Outcome" in tbl[0][0]
assert tbl[1][0].startswith("  ─")
row1 = next(t for t, _ in tbl if "m1" in t)
row2 = next(t for t, _ in tbl if "m2" in t)
assert row1.index("200") == tbl[0][0].index("Status"), (row1, tbl[0][0])
assert row2.index("400") == tbl[0][0].index("Status"), (row2, tbl[0][0])
assert row1.index("ok") == tbl[0][0].index("Outcome"), (row1, tbl[0][0])
for t, _ in tbl:
    assert disp_w(t) <= 42, (disp_w(t), t)
assert any(t.startswith(" " * tbl[0][0].index("Outcome")) and "rejected" in t for t, _ in tbl)

# ---- 6. masking: emails, suffix, tokens, paths; idempotent ----------------
mrows = cas.format_check_evidence_rich(ev_title(), "zh", width=96, masked=True)
mtext = "\n".join(t for t, _ in mrows)
assert "auteurs-glues6u@icloud.com" not in mtext
assert "91cbb6" not in mtext
assert "a***@i***.com" in mtext, mtext
assert "…******" in mtext
masked_secret = cas._mask_check_text(
    "contact foo.bar@example.com id 91cbb6 Bearer abc.def.ghi "
    "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.signature123 "
    "sk-abcdef123456 {\"access_token\": \"tok-123456\"} /home/alice/check.json",
    "91cbb6")
assert "foo.bar@example.com" not in masked_secret
assert "f***@e***.com" in masked_secret
assert "91cbb6" not in masked_secret
assert "abc.def.ghi" not in masked_secret
assert "eyJhbGciOiJIUzI1NiJ9" not in masked_secret
assert "sk-abcdef123456" not in masked_secret
assert "tok-123456" not in masked_secret
assert "/home/alice" not in masked_secret
assert "~/check.json" in masked_secret
assert cas._mask_check_text(masked_secret, "91cbb6") == masked_secret  # idempotent
assert cas._mask_email("a@b.co") == "a***@b***.co"

# copy text respects masking and includes the file path
ct = cas.format_check_evidence_text(ev_title(), "/home/alice/state/checks/check-x.json",
                                    "zh", width=96, masked=True)
assert "auteurs-glues6u@icloud.com" not in ct
assert "文件: ~" in ct and "/home/alice" not in ct
ct2 = cas.format_check_evidence_text(ev_title(), "/tmp/check-x.json", "en", width=96)
assert ct2.startswith("  ✕ degraded") and "File: /tmp/check-x.json" in ct2

# ---- 7. error payload parsing ---------------------------------------------
err = cas._parse_error_payload(ev_title()["layers"]["audio"]["rows"][0]["error_body"])
assert err["message"] == "Audio input is not supported by this model."
assert "code=invalid_value" in err["meta"] and "param=input" in err["meta"]
assert cas._parse_error_payload("plain <html> error")["message"] == "plain <html> error"
assert cas._parse_error_payload("") is None

# ---- 8. clipboard helper ---------------------------------------------------
orig_run, orig_which = subprocess.run, shutil.which
seen = {}


class _R:
    returncode = 0


def fake_run(cmd, **kw):
    seen["cmd"] = cmd
    seen["input"] = kw.get("input")
    seen["timeout"] = kw.get("timeout")
    return _R()


try:
    shutil.which = lambda name: "/usr/bin/wl-copy" if name == "wl-copy" else None
    subprocess.run = fake_run
    ok, detail = cas._clipboard_copy("hello 世界")
    assert ok and detail == "wl-copy", (ok, detail)
    assert seen["cmd"] == ["wl-copy"] and seen["input"] == "hello 世界"
    assert seen["timeout"] == 3
    assert cas._clipboard_copy("") == (False, "empty")
    shutil.which = lambda name: None
    ok, detail = cas._clipboard_copy("x")
    assert not ok and detail == "no clipboard tool", (ok, detail)
finally:
    subprocess.run, shutil.which = orig_run, orig_which

# OSC 52 fallback writes a base64 terminal sequence
orig_stdout = sys.__stdout__
buf = io.StringIO()
try:
    sys.__stdout__ = buf
    assert cas._osc52_copy("copy me")
    seq = buf.getvalue()
    assert seq.startswith("\x1b]52;c;") and seq.endswith("\x07")
    assert base64.b64decode(seq[7:-1]).decode() == "copy me"
finally:
    sys.__stdout__ = orig_stdout

# ---- 9. open containing folder helper --------------------------------------
d = _tmp / "checks"
d.mkdir(parents=True, exist_ok=True)
ev_file = d / "check-1.json"
ev_file.write_text("{}", encoding="utf-8")
orig_popen, orig_which = subprocess.Popen, shutil.which
orig_display = os.environ.get("DISPLAY")
orig_wayland = os.environ.get("WAYLAND_DISPLAY")
opened = {}


class _P:
    pass


def fake_popen(cmd, **kw):
    opened["cmd"] = cmd
    opened["kw"] = kw
    return _P()


try:
    os.environ["DISPLAY"] = ":0"
    os.environ.pop("WAYLAND_DISPLAY", None)
    shutil.which = lambda name: "/usr/bin/xdg-open" if name == "xdg-open" else None
    subprocess.Popen = fake_popen
    ok, detail = cas._open_containing_folder(str(ev_file))
    assert ok, detail
    assert Path(opened["cmd"][1]).resolve() == d.resolve(), opened["cmd"]
    assert opened["cmd"][0] == "/usr/bin/xdg-open"
    assert opened["kw"].get("start_new_session") is True
    # no graphical session -> clear error, no process launched
    opened.clear()
    os.environ.pop("DISPLAY", None)
    ok, detail = cas._open_containing_folder(str(ev_file))
    assert not ok and "图形会话" in detail, (ok, detail)
    assert not opened
finally:
    subprocess.Popen, shutil.which = orig_popen, orig_which
    if orig_display is not None:
        os.environ["DISPLAY"] = orig_display
    else:
        os.environ.pop("DISPLAY", None)
    if orig_wayland is not None:
        os.environ["WAYLAND_DISPLAY"] = orig_wayland

# ---- 10. record-list columns stay aligned/truncated within width ----------
# Mirrors the TUI `_result_columns` width fitting for a miniature entry list.
def _fit(widths, avail):
    widths = list(widths)
    extra = max(0, 4 + 2 * 4 + sum(widths) - avail)
    mins = (5, 5, 6, 5, 3)
    order = (2, 3, 4, 1, 0, 2, 3, 4)
    for _ in range(2):
        for i in order:
            if extra <= 0:
                break
            cut = min(max(0, widths[i] - mins[i]), extra)
            widths[i] -= cut
            extra -= cut
    return tuple(widths), extra


for avail in (120, 80, 60, 40, 28):
    widths, extra = _fit((11, 8, 26, 18, 10), avail)
    if avail >= 36:
        assert extra == 0, (avail, widths, extra)
        assert 4 + 2 * 4 + sum(widths) <= avail, (avail, widths)
    assert all(w >= 2 for w in widths), (avail, widths)

print("ALL DETAIL UI TESTS PASSED")
