"""Tests for re-login's ChatGPT web-login stage (stored password + TOTP).

login_chatgpt_web already drove email -> password -> TOTP for --add; these
tests cover the re-login wiring: ensure_chatgpt_web_login fetching the
password/TOTP Moltskin stores, the provider-based TOTP path (no plaintext
secret), the no-password skip, and credential fallback to vault items.
"""
import importlib.machinery
import importlib.util
import json
import os
import re

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
loader = importlib.machinery.SourceFileLoader(
    "relogin_mod", os.path.join(ROOT, "tools", "relogin-moltskin.py"))
spec = importlib.util.spec_from_loader("relogin_mod", loader)
mod = importlib.util.module_from_spec(spec)
loader.exec_module(mod)


class FakeMK:
    """Minimal Moltskin stand-in walking email -> password -> mfa -> logged-in."""

    STAGES = [
        {"url": "https://auth.openai.com/log-in", "path": "/log-in",
         "title": "Log in", "text": "Log in to ChatGPT", "login_btn": False,
         "email": True, "password": False, "code_input": False,
         "code_val": "", "tel_val": "", "logged_in": False},
        {"url": "https://auth.openai.com/log-in/password", "path": "/log-in/password",
         "title": "Log in", "text": "Enter your password", "login_btn": False,
         "email": False, "password": True, "code_input": False,
         "code_val": "", "tel_val": "", "logged_in": False},
        {"url": "https://auth.openai.com/mfa-challenge", "path": "/mfa-challenge",
         "title": "Verify", "text": "Enter the code from your authenticator app",
         "login_btn": False, "email": False, "password": False, "code_input": True,
         "code_val": "", "tel_val": "", "logged_in": False},
        {"url": "https://chatgpt.com/", "path": "/",
         "title": "ChatGPT", "text": "New chat", "login_btn": False,
         "email": False, "password": False, "code_input": False,
         "code_val": "", "tel_val": "", "logged_in": True},
    ]

    def __init__(self, password="stored-pw", totp_code="654321"):
        self.stage = 0
        self.filled = {}
        self.clicks = 0
        self.tagged = None
        self.pages_listed = False
        self._password = password
        self._totp_code = totp_code
        self.totp_calls = 0

    # -- surface used by ensure_chatgpt_web_login ---------------------------
    def get_stored_password(self, pid):
        return self._password

    def get_profile_totp(self, pid):
        self.totp_calls += 1
        if not self._totp_code:
            return {}
        return {"code": self._totp_code, "remaining_seconds": 20}

    # -- surface used by login_chatgpt_web ----------------------------------
    def list_pages(self, pid):
        self.pages_listed = True
        return [{"target_id": "t1", "url": "https://chatgpt.com/"}]

    def new_page(self, pid, url, background=True):
        return "t-new"

    def js(self, pid, tid, expr):
        expr = str(expr or "")
        if expr.strip() == "1+1":
            return "2"
        if "new RegExp" in expr:  # _click_continue
            self.clicks += 1
            self.stage = min(self.stage + 1, len(self.STAGES) - 1)
            return "Continue"
        if "data-cas-fill" in expr:  # _fill_input tagging step
            m = re.search(r'const sel=("(?:[^"\\]|\\.)*")', expr)
            self.tagged = json.loads(m.group(1)) if m else ""
            return "ok"
        if "login_btn" in expr and "code_val" in expr:  # _wait_js_state
            return json.dumps(self.STAGES[self.stage])
        return "none"

    def call(self, path, method="GET", body=None, timeout=30, retry=True):
        if path.endswith("/pages/fill"):
            self.filled[self.tagged] = (body or {}).get("value", "")
            return {}
        return {}


# ---- 1. ensure_chatgpt_web_login drives stored password + TOTP ----------
mk = FakeMK(password="stored-pw", totp_code="654321")
tid = mod.ensure_chatgpt_web_login(mk, "pf1", "user@example.com", manual_timeout=60)
assert tid == "t1", tid
email_sel = [v for k, v in mk.filled.items() if "type=email" in k]
pass_sel = [v for k, v in mk.filled.items() if "type=password" in k]
code_sel = [v for k, v in mk.filled.items() if "one-time-code" in k]
assert email_sel == ["user@example.com"], mk.filled
assert pass_sel == ["stored-pw"], mk.filled
assert code_sel == ["654321"], mk.filled
assert mk.clicks >= 3, mk.clicks  # Continue after email, password, and TOTP

# ---- 2. no stored password -> skip web login entirely -------------------
mk2 = FakeMK(password="")
assert mod.ensure_chatgpt_web_login(mk2, "pf1", "user@example.com") is None
assert not mk2.pages_listed, "login page must not be opened without a password"

# ---- 3. plaintext-secret path (--add) still works ------------------------
mk3 = FakeMK()
secret = "JBSWY3DPEHPK3PXP"
tid3 = mod.login_chatgpt_web(mk3, "pf1", "user@example.com", "pw3", secret,
                             manual_timeout=60)
assert tid3 == "t1"
code3 = [v for k, v in mk3.filled.items() if "one-time-code" in k]
assert len(code3) == 1 and code3[0] in mod._recent_totp_codes(secret), mk3.filled

# ---- 4. Moltskin password lookup: credentials endpoint, then vault ------
real = mod.Moltskin.__new__(mod.Moltskin)


def creds_call(path, method="GET", body=None, timeout=10, retry=True):
    if path.endswith("/credentials"):
        return {"data": {"account_password": "direct-pw", "has_totp": True}}
    raise AssertionError(path)


real.call = creds_call
assert real.get_stored_password("pf1") == "direct-pw"


def vault_call(path, method="GET", body=None, timeout=10, retry=True):
    if path.endswith("/credentials"):
        return {"data": {"account_password": "", "has_totp": True}}
    if path.startswith("/vault?"):
        return {"data": [{"id": "v1", "has_password": True},
                         {"id": "v2", "has_password": False}]}
    if path == "/vault/v1/reveal":
        return {"data": {"password": "vault-pw", "totp_code": "111111"}}
    raise AssertionError(path)


real.call = vault_call
assert real.get_stored_password("pf1") == "vault-pw"


def empty_call(path, method="GET", body=None, timeout=10, retry=True):
    if path.endswith("/credentials"):
        return {"data": {"account_password": ""}}
    if path.startswith("/vault?"):
        return {"data": []}
    raise AssertionError(path)


real.call = empty_call
assert real.get_stored_password("pf1") == ""


def totp_call(path, method="GET", body=None, timeout=10, retry=True):
    assert path.endswith("/totp")
    return {"data": {"code": "222222", "remaining_seconds": 9}}


real.call = totp_call
assert real.get_profile_totp("pf1")["code"] == "222222"

# ---- 5. TOTP provider caches briefly -------------------------------------
mk5 = FakeMK(totp_code="999999")
provider = mod._profile_totp_provider(mk5, "pf1")
assert provider() == "999999"
assert provider() == "999999"
assert mk5.totp_calls == 1, mk5.totp_calls

print("ALL RELOGIN WEB LOGIN TESTS PASSED")
