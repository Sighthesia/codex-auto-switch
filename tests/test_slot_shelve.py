"""Tests for slot-isolated shelve/unshelve: helper revokes+blanks the slot's
own auth.json (not the CC Switch OAuth store), and the main tool passes
--slot so both CLI and TUI shelve/unshelve target the right slot."""
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import tempfile
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_tmp = Path(tempfile.mkdtemp(prefix="cas-slot-shelve-test-"))
os.environ["CODEX_AUTO_SWITCH_STATE_DIR"] = str(_tmp / "state")
os.environ["CODEX_AUTO_SWITCH_CONFIG"] = str(_tmp / "config.json")
os.environ["CODEX_SLOTS_DIR"] = str(_tmp / "slots")


def _load(name, path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


helper = _load("relogin_slot_shelve", ROOT / "tools" / "relogin-moltskin.py")
cas = _load("cas_slot_shelve", ROOT / "codex-auto-switch")
cas.log = lambda *a, **k: None
cas.DRY_RUN = False

SLOTS = Path(os.environ["CODEX_SLOTS_DIR"])


def make_slot(sid, email, active=False, profile_id="pf_slot"):
    d = SLOTS / sid
    (d / "codex-home").mkdir(parents=True, exist_ok=True)
    meta = {
        "schema_version": 1, "slot_id": sid, "label": f"{email}-{sid}",
        "account_email": email, "account_id": f"acct-{sid}",
        "moltskin_profile_id": profile_id, "proxy_mode": "direct",
        "enabled": False, "disabled_reason": "degraded", "disabled_at": 100.0,
    }
    (d / "slot.json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    auth = {
        "OPENAI_API_KEY": None, "auth_mode": "chatgpt",
        "last_refresh": "2026-12-21T00:00:00Z",
        "tokens": {"access_token": "AT-SECRET", "refresh_token": "RT-SECRET",
                   "id_token": "IT-SECRET", "account_id": f"acct-{sid}"},
    }
    (d / "codex-home" / "auth.json").write_text(
        json.dumps(auth, ensure_ascii=False), encoding="utf-8")
    return d


make_slot("slot-01", "other@example.com")
slot2 = make_slot("slot-02", "auteurs-glues6u@icloud.com")
SLOTS.joinpath("slots.json").write_text(json.dumps({
    "schema_version": 1, "active_slot": "slot-01",
    "slots": ["slot-01", "slot-02"],
}), encoding="utf-8")


class FakeMK:
    def __init__(self):
        self.logged_in = True
        self.login_btn = False
        self.stopped = []
        self.cookie_clears = 0
        self.closed = []

    def _discover(self):
        pass

    def ensure_service(self):
        pass

    def get_profile(self, pid):
        return {"id": pid, "name": "auteurs-glues6u@icloud.com"}

    def find_profile_optional(self, name):
        return ("pf_slot", name)

    def ensure_profile(self, pid, background=True):
        return True

    def stop_profile(self, pid):
        self.stopped.append(pid)

    def new_page(self, pid, url, background=True):
        return "t1"

    def close_page(self, pid, tid):
        self.closed.append(tid)

    def call(self, path, method="GET", body=None, timeout=30, retry=True):
        if method == "DELETE" and path.endswith("/cookies"):
            self.cookie_clears += 1
        return {}

    def js(self, pid, tid, expr):
        expr = str(expr or "")
        if "login_btn" in expr and "code_val" in expr:
            return json.dumps({
                "url": "https://chatgpt.com/" if self.logged_in else "https://chatgpt.com/auth/login",
                "path": "/" if self.logged_in else "/auth/login",
                "title": "ChatGPT", "text": "New chat" if self.logged_in else "Log in",
                "login_btn": self.login_btn, "email": False, "password": False,
                "code_input": False, "code_val": "", "tel_val": "",
                "logged_in": self.logged_in,
            })
        if "log out|sign out" in expr:
            self.logged_in = False
            self.login_btn = True
            return "Log out"
        if "accounts-profile-button" in expr:
            return "ok"
        return "none"


fake_mk = FakeMK()
helper.Moltskin = lambda data_dir: fake_mk
revoked = []
revoke_proxies = []
helper.revoke_refresh_token = lambda tok, proxy=None: (
    revoked.append(tok), revoke_proxies.append(proxy), True)[2]

args = types.SimpleNamespace(
    oauth_store=str(_tmp / "missing-oauth.json"),
    cc_db=str(_tmp / "missing.db"),
    moltskin_data=str(_tmp / "moltskin"),
    no_restart_gui=False, slot="slot-02")

# ---- 1. active slot is refused without touching anything -----------------
try:
    helper.shelve_account_flow(types.SimpleNamespace(
        oauth_store=args.oauth_store, cc_db=args.cc_db,
        moltskin_data=args.moltskin_data, no_restart_gui=False, slot="slot-01"),
        "other@example.com")
    raise AssertionError("active slot must be refused")
except helper.ReloginError as e:
    assert "活跃" in str(e), e
auth1 = json.loads((SLOTS / "slot-01/codex-home/auth.json").read_text(encoding="utf-8"))
assert auth1["tokens"]["refresh_token"] == "RT-SECRET"

# ---- 2. slot shelve: revoke + blank slot auth.json + backup + Moltskin ---
aid = helper.shelve_account_flow(args, "auteurs-glues6u@icloud.com")
assert aid == "slot-02", aid
assert revoked == ["RT-SECRET"], revoked
assert revoke_proxies[-1] is None  # direct slot
assert fake_mk.logged_in is False and fake_mk.stopped == ["pf_slot"], fake_mk.__dict__
auth2_path = SLOTS / "slot-02/codex-home/auth.json"
saved = json.loads(auth2_path.read_text(encoding="utf-8"))
assert saved["tokens"]["refresh_token"] == ""
assert saved["tokens"]["id_token"] == ""
assert saved["tokens"]["access_token"] == ""
assert saved["tokens"]["account_id"] == "acct-slot-02"
assert saved["OPENAI_API_KEY"] is None and saved["auth_mode"] == "chatgpt"
backups = list((SLOTS / "slot-02/backups").glob("auth.pre-shelve-*.json"))
assert len(backups) == 1, backups
assert json.loads(backups[0].read_text(encoding="utf-8"))["tokens"]["refresh_token"] == "RT-SECRET"
assert oct(backups[0].stat().st_mode)[-3:] == "600"
assert oct(auth2_path.stat().st_mode)[-3:] == "600"
# slot metadata intact
meta2 = json.loads((SLOTS / "slot-02/slot.json").read_text(encoding="utf-8"))
assert meta2["account_email"] == "auteurs-glues6u@icloud.com"
assert meta2["moltskin_profile_id"] == "pf_slot"

# ---- 3. selector auto-detects the slot when the OAuth store has no match --
d3 = make_slot("slot-03", "auto@example.com")
_m3 = json.loads((d3 / "slot.json").read_text(encoding="utf-8"))
_m3["proxy_mode"] = "shared"
(d3 / "slot.json").write_text(json.dumps(_m3, ensure_ascii=False), encoding="utf-8")
cas.CONFIG_FILE.write_text(json.dumps({"slot_shared_proxy_url": "http://127.0.0.1:10808"}), encoding="utf-8")
idx = json.loads((SLOTS / "slots.json").read_text(encoding="utf-8"))
idx["slots"].append("slot-03")
SLOTS.joinpath("slots.json").write_text(json.dumps(idx), encoding="utf-8")
fake_mk.logged_in = True
revoked.clear()
args_noslot = types.SimpleNamespace(
    oauth_store=args.oauth_store, cc_db=args.cc_db,
    moltskin_data=args.moltskin_data, no_restart_gui=False, slot=None)
assert helper.shelve_account_flow(args_noslot, "auto@example.com") == "slot-03"
assert revoked[-1] == "RT-SECRET"
assert revoke_proxies[-1] == "http://127.0.0.1:10808", revoke_proxies
auth3 = json.loads((SLOTS / "slot-03/codex-home/auth.json").read_text(encoding="utf-8"))
assert auth3["tokens"]["refresh_token"] == ""

# ---- 4. revoke failure aborts before blanking local slot tokens ----------
make_slot("slot-04", "fail@example.com")
idx["slots"].append("slot-04")
SLOTS.joinpath("slots.json").write_text(json.dumps(idx), encoding="utf-8")


def failing_revoke(tok):
    raise helper.ReloginError("HTTP 503")


helper.revoke_refresh_token = failing_revoke
fake_mk.logged_in = True
try:
    helper.shelve_account_flow(types.SimpleNamespace(
        oauth_store=args.oauth_store, cc_db=args.cc_db,
        moltskin_data=args.moltskin_data, no_restart_gui=False, slot="slot-04"),
        "fail@example.com")
    raise AssertionError("expected ReloginError")
except helper.ReloginError as e:
    assert "503" in str(e)
auth4 = json.loads((SLOTS / "slot-04/codex-home/auth.json").read_text(encoding="utf-8"))
assert auth4["tokens"]["refresh_token"] == "RT-SECRET"
assert auth4["tokens"]["id_token"] == "IT-SECRET"

# ---- 5. main CLI passes --slot for shelve/unshelve -----------------------
cas.CONFIG_FILE.write_text(json.dumps({
    "language": "zh", "account_backend": "slot", "accounts": {},
}), encoding="utf-8")
fake_script = str(_tmp / "fake-relogin.py")
cas._relogin_script_path = lambda: fake_script
cas._script_schema = lambda script: None
cas._script_config_args = lambda sch, cfg: []

calls = []


class _R:
    def __init__(self, rc):
        self.returncode = rc


orig_run = cas.subprocess.run
try:
    cas.subprocess.run = lambda argv, **k: (calls.append(list(argv)), _R(0))[1]
    assert cas.cmd_pool(["shelve", "auteurs"]) == 0
    argv = calls[-1]
    assert "--slot" in argv and argv[argv.index("--slot") + 1] == "slot-02", argv
    assert "--shelve" in argv and "auteurs-glues6u@icloud.com" in argv, argv
    cfg = cas.load_config()
    acfg = cas.account_cfg_for({"id": "slot-02", "name": "auteurs-slot02"}, cfg)
    assert acfg.get("shelved") is True, acfg

    assert cas.cmd_pool(["unshelve", "auteurs"]) == 0
    argv = calls[-1]
    assert "--slot" in argv and argv[argv.index("--slot") + 1] == "slot-02", argv
    assert "--auto" in argv and "--account" not in argv, argv
    cfg = cas.load_config()
    acfg = cas.account_cfg_for({"id": "slot-02", "name": "auteurs-slot02"}, cfg)
    assert acfg.get("shelved") is None and acfg.get("enabled", True) is True, acfg
finally:
    cas.subprocess.run = orig_run

# ---- 6. TUI workers pass --slot when given a slot id ---------------------
seen = []
orig_stream = cas._run_streaming
cas._run_streaming = lambda holder, argv, **k: (seen.append(list(argv)), 0)[1]
try:
    cas._shelve_worker({}, fake_script, "auteurs-glues6u@icloud.com", [], "slot-02")
    a = seen[-1]
    assert a[:5] == [cas.sys.executable, fake_script, "--slot", "slot-02", "--shelve"], a
    cas._relogin_worker({}, fake_script, "auteurs-glues6u@icloud.com", [], "slot-02")
    a = seen[-1]
    assert a[:5] == [cas.sys.executable, fake_script, "--slot", "slot-02", "--auto"], a
    # non-slot keeps the legacy OAuth-store arguments
    cas._shelve_worker({}, fake_script, "two@example.com", [], None)
    assert "--slot" not in seen[-1] and "--shelve" in seen[-1], seen[-1]
    cas._relogin_worker({}, fake_script, "two@example.com", [], None)
    assert "--slot" not in seen[-1] and "--account" in seen[-1], seen[-1]
finally:
    cas._run_streaming = orig_stream

# ---- 7. helper CLI routes --slot + --shelve to the slot shelve flow ------
routed = []
orig_slot_shelve = helper.shelve_slot_flow
orig_main_args = helper.argparse.ArgumentParser.parse_args


def fake_parse(self, argv=None):
    ns = orig_main_args(self, argv)
    if ns.slot:
        ns.slot = ns.slot
    return ns


helper.shelve_slot_flow = lambda args, sid, selector="": (routed.append((sid, selector)), sid)[1]
try:
    assert helper.main(["--slot", "slot-02", "--shelve", "auteurs-glues6u@icloud.com"]) == 0
    assert routed == [("slot-02", "auteurs-glues6u@icloud.com")], routed
finally:
    helper.shelve_slot_flow = orig_slot_shelve

print("ALL SLOT SHELVE TESTS PASSED")
