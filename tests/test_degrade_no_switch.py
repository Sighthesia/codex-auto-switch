"""Tests for directly checking another slot without switching the active account."""
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_tmp = Path(tempfile.mkdtemp(prefix="cas-noswitch-test-"))
os.environ["CODEX_AUTO_SWITCH_STATE_DIR"] = str(_tmp / "state")
os.environ["CODEX_AUTO_SWITCH_CONFIG"] = str(_tmp / "config.json")
CONFIG = Path(os.environ["CODEX_AUTO_SWITCH_CONFIG"])
CONFIG.write_text(json.dumps({
    "account_backend": "slot",
    "degrade_check_min_interval_sec": 0,
    "degrade_check_layers": ["audio"],
}), encoding="utf-8")


def _load(name, path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


cas = _load("cas_noswitch", ROOT / "codex-auto-switch")
deg = _load("deg_noswitch", ROOT / "tools" / "degrade-check.py")
cas.log = lambda *a, **k: None

# ---- 1. helper parses a layer token even when options precede it ----
assert deg._extract_kind(["--slot", "slot-01", "audio"]) == ("audio", ["--slot", "slot-01"])
assert deg._extract_kind(["--slot=slot-01", "audio+latency", "gpt-6.3-astra"]) == (
    "audio+latency", ["--slot=slot-01", "gpt-6.3-astra"])
assert deg._extract_kind(["--layers", "audio,latency", "gpt-6.3-astra"])[0] == "full"
assert deg._extract_kind(["gpt-6.3-astra", "full"]) == ("full", ["gpt-6.3-astra", "full"])

# ---- 2. CLI cmd_check on another slot: no switch, flag the checked slot ----
cas.CONFIG_FILE = CONFIG
cas.current_provider_id = lambda: "slot-06"
cas._degrade_script_path = lambda: "/tmp/fake-degrade.py"
cas._degrade_gate_acquire = lambda cfg, trg, key=None: (None, None)
cas._degrade_gate_release = lambda lf: None
recorded = []
cas._record_account_flag = lambda pid, reason, cfg=None: recorded.append((pid, reason)) or True

runs = []


class _R:
    returncode = 1
    stdout = ""
    stderr = ""


def _fake_run(argv, **kw):
    runs.append(argv)
    return _R()


cas.subprocess.run = _fake_run
switch_calls = []


def _forbid_switch(*a, **k):
    switch_calls.append(a)
    return (True, "unexpected")


cas.slot_activate = _forbid_switch

with contextlib.redirect_stderr(io.StringIO()):
    rc = cas.cmd_check(["--slot", "slot-01", "full"])
assert rc == 1
assert len(runs) == 1
argv = runs[0]
assert argv[argv.index("--slot") + 1] == "slot-01", argv
assert "slot-06" not in argv, argv
assert recorded == [("slot-01", "degraded")], recorded
assert switch_calls == [], switch_calls

# default (no --slot): still checks the active slot and flags it
runs.clear()
recorded.clear()
with contextlib.redirect_stderr(io.StringIO()):
    rc = cas.cmd_check(["full"])
assert rc == 1
assert "slot-06" in runs[0] and "slot-01" not in runs[0], runs[0]
assert recorded == [("slot-06", "degraded")], recorded

# ---- 3. TUI worker checks a target slot without switching ----
recorded.clear()
switch_calls.clear()
switch_events = []
cas._record_switch_event = lambda pid: switch_events.append(pid)
stream_calls = []


def _fake_stream(holder, argv, timeout=None, env=None, pass_fds=()):
    stream_calls.append(argv)
    out_path = argv[argv.index("--out") + 1]
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump({"verdict": "degraded", "account_email": "a@example.com",
                   "account_suffix": "x"}, f)
    return 1


cas._run_streaming = _fake_stream
holder = {}
cas._degrade_check_worker(holder, target_pid="slot-01", target_email="a@example.com")
assert switch_calls == [], switch_calls
assert switch_events == [], switch_events
assert len(stream_calls) == 1
argv = stream_calls[0]
assert argv[argv.index("--slot") + 1] == "slot-01", argv
assert "slot-06" not in argv, argv
assert holder.get("switched_to") is None, holder
assert holder["flagged"] == "slot-01", holder
assert holder["result"][0] == "ok", holder
assert recorded == [("slot-01", "degraded")], recorded
assert cas._CHECK_STATE["running"] is False

print("ALL DEGRADE NO-SWITCH TESTS PASSED")
