"""Tests for the helper's shelve flow: Moltskin web sign-out, refresh-token
revocation request, token blanking under lock with backup, abort on failure.
"""
import importlib.machinery
import importlib.util
import json
import os
import tempfile
import types
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_tmp = tempfile.mkdtemp(prefix="cas-shelve-helper-test-")
loader = importlib.machinery.SourceFileLoader(
    "relogin_mod", os.path.join(ROOT, "tools", "relogin-moltskin.py"))
spec = importlib.util.spec_from_loader("relogin_mod", loader)
mod = importlib.util.module_from_spec(spec)
loader.exec_module(mod)


class FakeMK:
    """Moltskin stand-in with a tiny ChatGPT-page state machine."""

    def __init__(self, logged_in=True):
        self.logged_in = logged_in
        self.login_btn = not logged_in
        self.profile_clicks = 0
        self.logout_clicks = 0
        self.stopped = []
        self.cookie_clears = 0
        self.closed = []

    def _discover(self):
        pass

    def ensure_service(self):
        pass

    def find_profile_optional(self, name):
        return ("pf1", name)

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
        if "login_btn" in expr and "code_val" in expr:  # _wait_js_state
            return json.dumps({
                "url": "https://chatgpt.com/" if self.logged_in else "https://chatgpt.com/auth/login",
                "path": "/" if self.logged_in else "/auth/login",
                "title": "ChatGPT", "text": "New chat" if self.logged_in else "Log in",
                "login_btn": self.login_btn, "email": False, "password": False,
                "code_input": False, "code_val": "", "tel_val": "",
                "logged_in": self.logged_in,
            })
        if "log out|sign out" in expr:  # logout menu/confirm click
            self.logout_clicks += 1
            self.logged_in = False
            self.login_btn = True
            return "Log out"
        if "accounts-profile-button" in expr:
            self.profile_clicks += 1
            return "ok"
        return "none"


# ---- 1. web sign-out drives profile menu -> Log out and verifies --------
mk = FakeMK(logged_in=True)
assert mod.logout_chatgpt_web(mk, "pf1", "two@example.com") is True
assert mk.logged_in is False and mk.logout_clicks >= 1, mk.__dict__

mk_out = FakeMK(logged_in=False)
assert mod.logout_chatgpt_web(mk_out, "pf1", "two@example.com") is True
assert mk_out.logout_clicks == 0

# ---- 2. revoke request shape (no token in logs; empty token is a no-op) --
seen = {}


class _Resp:
    status = 200

    def read(self):
        return b"{}"

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


orig_open = mod.urllib.request.urlopen


def fake_open(req, timeout=30):
    seen["url"] = req.full_url
    seen["body"] = json.loads(req.data.decode())
    return _Resp()


mod.urllib.request.urlopen = fake_open
try:
    assert mod.revoke_refresh_token("") is True
    assert "url" not in seen
    assert mod.revoke_refresh_token("RT-SECRET") is True
    assert seen["url"] == mod.REVOKE_URL
    assert seen["body"] == {"token": "RT-SECRET",
                             "token_type_hint": "refresh_token",
                             "client_id": mod.CODEX_CLIENT_ID}
finally:
    mod.urllib.request.urlopen = orig_open

# ---- 3. full shelve flow: web logout + revoke + blank tokens + backup ---
store_dir = Path(_tmp) / "ccswitch"
store_dir.mkdir(parents=True)
store_path = store_dir / "codex_oauth_auth.json"
store_path.write_text(json.dumps({
    "version": 2,
    "accounts": {"aid1": {"account_id": "aid1", "chatgpt_account_id": "ws1",
                          "email": "two@example.com", "refresh_token": "RT-SECRET",
                          "id_token": "IT-SECRET", "authenticated_at": 111,
                          "token_updated_at_ms": 222}},
}, ensure_ascii=False), encoding="utf-8")

fake_mk = FakeMK(logged_in=True)
mod.Moltskin = lambda data_dir: fake_mk
revoked = []
mod.revoke_refresh_token = lambda tok: (revoked.append(tok), True)[1]

args = types.SimpleNamespace(
    oauth_store=str(store_path), cc_db=str(Path(_tmp) / "missing.db"),
    moltskin_data=str(Path(_tmp) / "moltskin"), no_restart_gui=False)
mod.shelve_account_flow(args, "two@example.com")

assert revoked == ["RT-SECRET"], revoked
assert fake_mk.logged_in is False
assert fake_mk.stopped == ["pf1"]
saved = json.loads(store_path.read_text(encoding="utf-8"))
acct = saved["accounts"]["aid1"]
assert acct["refresh_token"] == "" and acct["id_token"] == "", acct
assert acct["email"] == "two@example.com" and acct["chatgpt_account_id"] == "ws1"
backups = list((store_dir / "backups").glob("codex_oauth_auth.pre-shelve-*.json"))
assert len(backups) == 1, backups
assert oct(backups[0].stat().st_mode)[-3:] == "600"

# ---- 4. revoke failure aborts before blanking local tokens --------------
store_path.write_text(json.dumps({
    "version": 2,
    "accounts": {"aid1": {"account_id": "aid1", "chatgpt_account_id": "ws1",
                          "email": "two@example.com", "refresh_token": "RT2",
                          "id_token": "IT2", "authenticated_at": 111,
                          "token_updated_at_ms": 222}},
}, ensure_ascii=False), encoding="utf-8")
fake_mk2 = FakeMK(logged_in=True)
mod.Moltskin = lambda data_dir: fake_mk2


def failing_revoke(tok):
    raise mod.ReloginError("HTTP 503")


mod.revoke_refresh_token = failing_revoke
try:
    mod.shelve_account_flow(args, "two@example.com")
    raise AssertionError("expected ReloginError")
except mod.ReloginError:
    pass
acct2 = json.loads(store_path.read_text(encoding="utf-8"))["accounts"]["aid1"]
assert acct2["refresh_token"] == "RT2" and acct2["id_token"] == "IT2", acct2

print("ALL SHELVE HELPER TESTS PASSED")
