"""Overview env row probes: SMS balance, Moltskin health, external cache."""
import importlib.machinery
import importlib.util
import json
import os
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_tmp = Path(tempfile.mkdtemp(prefix="cas-overview-env-test-"))
os.environ["CODEX_AUTO_SWITCH_STATE_DIR"] = str(_tmp / "state")
os.environ["CODEX_AUTO_SWITCH_CONFIG"] = str(_tmp / "config.json")

loader = importlib.machinery.SourceFileLoader("cas_env", str(ROOT / "codex-auto-switch"))
spec = importlib.util.spec_from_loader("cas_env", loader)
cas = importlib.util.module_from_spec(spec)
loader.exec_module(cas)


class _Resp:
    def __init__(self, data):
        self._raw = json.dumps(data).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        return self._raw


class _Opener:
    def __init__(self, responses):
        self._responses = list(responses)
        self.requests = []

    def open(self, req, timeout=0):
        data = json.loads(req.data.decode("utf-8")) if req.data else None
        self.requests.append((req.get_method(), req.full_url, data, timeout))
        nxt = self._responses.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return _Resp(nxt)


# ---- 1. SMS balance: unconfigured / signed in / login + balance / failure ---
_sms_old = os.environ.get("SMS_ZAOCI_CONFIG")
_build_old = cas.urllib.request.build_opener
try:
    os.environ["SMS_ZAOCI_CONFIG"] = str(_tmp / "missing-sms.json")
    assert cas._probe_sms_balance() == {"ok": False, "configured": False}

    sms_cfg = _tmp / "smszaoci.json"
    sms_cfg.write_text(json.dumps({
        "email": "sms@example.com", "password": "pw",
        "base_url": "http://sms.invalid", "price_fen": 109}), encoding="utf-8")
    os.environ["SMS_ZAOCI_CONFIG"] = str(sms_cfg)

    # logged-in session: single GET
    op = _Opener([{"signedIn": True, "balance": 928}])
    cas.urllib.request.build_opener = lambda *a, **k: op
    out = cas._probe_sms_balance()
    assert out == {"ok": True, "configured": True, "balance_fen": 928,
                   "price_fen": 109}, out
    assert len(op.requests) == 1 and op.requests[0][:2] == (
        "GET", "http://sms.invalid/api/session"), op.requests

    # expired session: login then re-read session
    op = _Opener([{"signedIn": False}, {"ok": True},
                  {"signedIn": True, "balance": 1200}])
    cas.urllib.request.build_opener = lambda *a, **k: op
    out = cas._probe_sms_balance(timeout=3)
    assert out["ok"] and out["balance_fen"] == 1200, out
    assert [r[:2] for r in op.requests] == [
        ("GET", "http://sms.invalid/api/session"),
        ("POST", "http://sms.invalid/api/account/login"),
        ("GET", "http://sms.invalid/api/session")], op.requests
    assert op.requests[1][2] == {"email": "sms@example.com", "password": "pw"}
    assert op.requests[0][3] == 3

    # network/API failure stays configured=True so TUI shows 查询失败
    op = _Opener([OSError("boom")])
    cas.urllib.request.build_opener = lambda *a, **k: op
    assert cas._probe_sms_balance() == {"ok": False, "configured": True}
finally:
    cas.urllib.request.build_opener = _build_old
    if _sms_old is None:
        os.environ.pop("SMS_ZAOCI_CONFIG", None)
    else:
        os.environ["SMS_ZAOCI_CONFIG"] = _sms_old

# ---- 2. Moltskin health probe -----------------------------------------------
_mk_old_env = os.environ.get("MOLTSKIN_DATA_DIR")
_urlopen_old = cas.urllib.request.urlopen
try:
    mk_dir = _tmp / "Moltskin"
    mk_dir.mkdir(parents=True)
    (mk_dir / "manager-port").write_text("9123\n", encoding="utf-8")
    (mk_dir / "api.token").write_text("secret-token\n", encoding="utf-8")
    os.environ["MOLTSKIN_DATA_DIR"] = str(mk_dir)
    seen = []

    def _fake_urlopen(req, timeout=0):
        seen.append((req.full_url, req.get_header("Authorization"), timeout))
        return _Resp({"status": "ok", "version": "1.0.8"})

    cas.urllib.request.urlopen = _fake_urlopen
    assert cas._probe_moltskin_status(timeout=0.4) == {"ok": True, "version": "1.0.8"}
    assert seen == [("http://127.0.0.1:9123/api/v1/health",
                     "Bearer secret-token", 0.4)], seen

    def _down(req, timeout=0):
        raise OSError("connection refused")

    cas.urllib.request.urlopen = _down
    assert cas._probe_moltskin_status() == {"ok": False}
finally:
    cas.urllib.request.urlopen = _urlopen_old
    if _mk_old_env is None:
        os.environ.pop("MOLTSKIN_DATA_DIR", None)
    else:
        os.environ["MOLTSKIN_DATA_DIR"] = _mk_old_env

# ---- 3. external status cache: fresh returns cached, stale refreshes async --
_old_ext = cas._OVERVIEW_EXT
_old_probe = cas._overview_external_probe
try:
    calls = []

    def _probe():
        calls.append(1)
        return {"moltskin": {"ok": True, "version": "2.0.0"},
                "sms": {"ok": True, "balance_fen": 500, "price_fen": 109}}

    cas._overview_external_probe = _probe
    cas._OVERVIEW_EXT = {"ts": time.time(), "thread": None, "data": {"cached": True}}
    assert cas._overview_external_status(ttl=60) == {"cached": True}
    assert not calls

    cas._OVERVIEW_EXT = {"ts": 0.0, "thread": None, "data": {"old": True}}
    out = cas._overview_external_status(ttl=60)
    deadline = time.time() + 2
    while calls == [] and time.time() < deadline:
        time.sleep(0.01)
    while cas._OVERVIEW_EXT.get("thread") is not None and time.time() < deadline:
        time.sleep(0.01)
    assert len(calls) == 1, calls
    assert cas._OVERVIEW_EXT["data"]["sms"]["balance_fen"] == 500
    assert out == {"old": True} or out["sms"]["balance_fen"] == 500
    # context probe exception keeps last good data
    def _bad_probe():
        raise RuntimeError("boom")
    cas._overview_external_probe = _bad_probe
    cas._OVERVIEW_EXT = {"ts": 0.0, "thread": None, "data": {"old": True}}
    cas._overview_external_status(ttl=60)
    deadline = time.time() + 2
    while cas._OVERVIEW_EXT.get("thread") is not None and time.time() < deadline:
        time.sleep(0.01)
    assert cas._OVERVIEW_EXT["data"] == {"old": True}
finally:
    cas._OVERVIEW_EXT = _old_ext
    cas._overview_external_probe = _old_probe

print("ALL OVERVIEW ENV TESTS PASSED")
