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
import tempfile
from pathlib import Path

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

    def __init__(self, password="stored-pw", totp_code="654321",
                 chrome_first=False, pages=None, page_urls=None,
                 accounts_preset=None, ws_options=None, stages=None):
        self.stage = 0
        self.STAGES = stages or type(self).STAGES
        self.filled = {}
        self.clicks = 0
        self.tagged = None
        self.pages_listed = False
        self._password = password
        self._totp_code = totp_code
        self.totp_calls = 0
        self.chrome_first = chrome_first
        self._pages = pages
        self.page_urls = page_urls or {}
        self.navigate_calls = 0
        self.accounts_preset = accounts_preset
        self.ws_options = ws_options
        self.picked_values = []
        self.clicked_selectors = []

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
        if self._pages is not None:
            return list(self._pages)
        return [{"target_id": "t1", "url": "https://chatgpt.com/"}]

    def new_page(self, pid, url, background=True):
        return "t-new"

    def js(self, pid, tid, expr):
        expr = str(expr or "")
        if expr.strip() == "1+1":
            return "2"
        if "accounts/check" in expr:
            return json.dumps(self.accounts_preset or [])
        if "rs.find" in expr:
            m = re.search(r'x\.value===("(?:[^"\\]|\\.)*")', expr)
            self.picked_values.append(json.loads(m.group(1)) if m else "")
            return "Team Workspace"
        if "workspace_id" in expr and "input[type=radio]" in expr:
            return json.dumps(self.ws_options or [])
        if "title:document.title" in expr and "code_val" not in expr:
            # _page_state probe: report this tab's real document URL.
            return json.dumps({"url": self.page_urls.get(tid, "https://chatgpt.com/"),
                               "title": "t", "text": ""})
        if self.chrome_first and "login_btn" in expr and "code_val" in expr:
            return json.dumps({
                "url": "chrome-error://chromewebdata/", "path": "", "title": "err",
                "text": "", "login_btn": False, "email": False, "password": False,
                "code_input": False, "code_val": "", "tel_val": "",
                "logged_in": False})
        if "new RegExp" in expr:  # _click_continue
            self.clicks += 1
            self.stage = min(self.stage + 1, len(self.STAGES) - 1)
            return "Continue"
        if "data-cas-fill" in expr:  # _fill_input tagging step
            m = re.search(r'const sel=("(?:[^"\\]|\\.)*")', expr)
            self.tagged = json.loads(m.group(1)) if m else ""
            return "ok"
        if "data-cas-pick" in expr:
            return "ok"
        if "login_btn" in expr and "code_val" in expr:  # _wait_js_state
            return json.dumps(self.STAGES[self.stage])
        return "none"

    def call(self, path, method="GET", body=None, timeout=30, retry=True):
        if path.endswith("/pages/click"):
            self.clicked_selectors.append((body or {}).get("selector"))
            return {}
        if path.endswith("/pages/navigate"):
            self.navigate_calls += 1
            self.chrome_first = False
            return {}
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

# ---- 6. logged-out homepage must not pass the logged-in check ------------
import inspect
_src = inspect.getsource(mod._wait_js_state)
assert "!loginBtn" in _src, "loggedIn detection lost its Log-in-button veto"

# ---- 7. chrome-error page recovers via navigate instead of JS reload ----
mk7 = FakeMK(password="stored-pw", totp_code="654321", chrome_first=True)
tid7 = mod.ensure_chatgpt_web_login(mk7, "pf1", "user@example.com", manual_timeout=60)
assert tid7 == "t1"
assert mk7.navigate_calls >= 1, mk7.navigate_calls
assert [v for k, v in mk7.filled.items() if "type=email" in k] == ["user@example.com"]

# ---- 8. reuse skips a dead (chrome-error) page for the healthy one -------
mk8 = FakeMK(password="stored-pw", totp_code="654321",
             pages=[{"target_id": "dead", "url": "https://auth.openai.com/log-in"},
                    {"target_id": "good", "url": "https://chatgpt.com/"}],
             page_urls={"dead": "chrome-error://chromewebdata/",
                        "good": "https://chatgpt.com/"})
tid8 = mod.ensure_chatgpt_web_login(mk8, "pf1", "user@example.com", manual_timeout=60)
assert tid8 == "good", tid8

# ---- 9. OAuth workspace targeting ---------------------------------------
_u1, _, _ = mod.build_authorize_url()
assert "current_workspace_id" not in _u1
_u2, _, _ = mod.build_authorize_url("ws-team-123")
assert "current_workspace_id=ws-team-123" in _u2

_pick = mod._pick_preferred_workspace
assert _pick([]) == ""
assert _pick([{"id": "f1", "plan": "free"}]) == ""
assert _pick([{"id": "t1", "plan": "self_serve_business_prolite",
               "deactivated": True},
              {"id": "f1", "plan": "free"}]) == ""
assert _pick([{"id": "p1", "plan": "plus"},
              {"id": "t1", "plan": "team"}]) == "t1"
assert _pick([{"id": "t1", "plan": "team", "is_deactivated": True},
              {"id": "p1", "plan": "plus"}]) == "p1"

mk9 = FakeMK(accounts_preset=[
    {"id": "free1", "plan": "free", "deactivated": False},
    {"id": "team1", "plan": "self_serve_business_prolite", "deactivated": False}])
assert mod.discover_preferred_workspace(mk9, "pf1", "t1") == "team1"

# ---- 10. button-style workspace picker (auth.openai.com/workspace) -------
mk10 = FakeMK(ws_options=[
    {"id": "", "value": "team-ws-id", "checked": False, "label": "Team Workspace"},
    {"id": "", "value": "personal-ws-id", "checked": False,
     "label": "VM 个人账户 Vincent Martinez"}])
res10 = mod._select_workspace_and_continue(mk10, "pf1", "t1", "team-ws-id", "")
assert res10 and res10["value"] == "team-ws-id", res10
assert mk10.picked_values == ["team-ws-id"], mk10.picked_values

mk10b = FakeMK(ws_options=[
    {"id": "", "value": "team-ws-id", "checked": False, "label": "Team Workspace"},
    {"id": "", "value": "personal-ws-id", "checked": False,
     "label": "VM 个人账户 Vincent Martinez"}])
res10b = mod._select_workspace_and_continue(mk10b, "pf1", "t1", "", "")
assert res10b and res10b["value"] == "team-ws-id", res10b  # label heuristic

# ---- 11. auth error page ("Operation timed out") auto-clicks Retry -------
ERR_STAGE = {"url": "https://auth.openai.com/log-in/password",
             "path": "/log-in/password", "title": "Error",
             "text": "糟糕，出错了！ Operation timed out",
             "login_btn": False, "email": False, "password": False,
             "code_input": False, "code_val": "", "tel_val": "",
             "logged_in": False}
mk11 = FakeMK(password="stored-pw", totp_code="654321",
              stages=[ERR_STAGE] + list(FakeMK.STAGES))
tid11 = mod.ensure_chatgpt_web_login(mk11, "pf1", "user@example.com", manual_timeout=60)
assert tid11 == "t1"
assert [v for k, v in mk11.filled.items() if "type=email" in k] == ["user@example.com"], mk11.filled
assert [v for k, v in mk11.filled.items() if "type=password" in k] == ["stored-pw"]

# ---- 12. logged-out homepage: Log in button branch drives the login ------
HOME_STAGE = {"url": "https://chatgpt.com/", "path": "/", "title": "ChatGPT",
              "text": "Log in Sign up for free New chat",
              "login_btn": True, "email": False, "password": False,
              "code_input": False, "code_val": "", "tel_val": "",
              "logged_in": False}
mk12 = FakeMK(password="stored-pw", totp_code="654321",
              stages=[HOME_STAGE] + list(FakeMK.STAGES))
tid12 = mod.ensure_chatgpt_web_login(mk12, "pf1", "user@example.com", manual_timeout=60)
assert tid12 == "t1"
assert [v for k, v in mk12.filled.items() if "type=email" in k] == ["user@example.com"]

# ---- 16. Introduce-yourself onboarding is skipped straight to OAuth -----
INTRODUCE_STAGE = {"url": "https://chatgpt.com/onboarding", "path": "/onboarding",
                   "title": "Welcome", "text": "Introduce yourself Add a name and "
                   "photo your teammates will recognize. Your name Profile handle "
                   "Your role Choose your role Continue",
                   "login_btn": False, "email": False, "password": False,
                   "code_input": False, "code_val": "", "tel_val": "",
                   "logged_in": False}
mk16 = FakeMK(password="stored-pw", stages=[INTRODUCE_STAGE])
tid16 = mod.ensure_chatgpt_web_login(mk16, "pf1", "user@example.com", manual_timeout=60)
assert tid16 == "t1"
assert mk16.filled == {}, mk16.filled  # returned immediately, no fill attempts

# ---- 17. click matching is case-insensitive (Continue vs continue) -------
import inspect as _inspect
assert "RegExp(p, 'i')" in _inspect.getsource(mod._click_continue)

# ---- 18. token exchange retries transport failures, not HTTP errors -----
_calls18 = []


class _TokResp:
    def read(self):
        return json.dumps({"refresh_token": "r", "id_token": "i"}).encode()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _flaky_open(req, timeout=30):
    _calls18.append(1)
    if len(_calls18) < 3:
        raise mod.urllib.error.URLError("Connection reset by peer")
    return _TokResp()


_orig_open18 = mod.urllib.request.urlopen
mod.urllib.request.urlopen = _flaky_open
try:
    _tok = mod.exchange_code("code18", "verifier18")
    assert _tok["refresh_token"] == "r" and len(_calls18) == 3, _calls18
finally:
    mod.urllib.request.urlopen = _orig_open18

# region-rejected token exchange retries the same code on a fresh connection
_calls18b = []


class _RegionErr(mod.urllib.error.HTTPError):
    def __init__(self):
        super().__init__("https://auth.openai.com/oauth/token", 403,
                         "Forbidden", hdrs=None, fp=None)

    def read(self):
        return b'{"error":{"code":"unsupported_country_region_territory"}}'


def _region_then_ok(req, timeout=30):
    _calls18b.append(1)
    if len(_calls18b) < 3:
        raise _RegionErr()
    return _TokResp()


mod.urllib.request.urlopen = _region_then_ok
try:
    _tok2 = mod.exchange_code("code18b", "verifier18b")
    assert _tok2["refresh_token"] == "r" and len(_calls18b) == 3, _calls18b
finally:
    mod.urllib.request.urlopen = _orig_open18

# ---- 19. choose-account uses CDP click on the tagged row -----------------
mk19 = FakeMK()
assert mod._click_account(mk19, "pf1", "t1", "user@example.com") == "ok"
assert mk19.clicked_selectors == ["[data-cas-pick]"], mk19.clicked_selectors

# ---- 20. quota snapshot invalidation helper ------------------------------
_qc = Path(tempfile.mkdtemp(prefix="cas-qc-")) / "quota-cache.json"
_qc.write_text("{}", encoding="utf-8")
_orig_qc = mod.DEFAULT_QUOTA_CACHE
mod.DEFAULT_QUOTA_CACHE = _qc
try:
    mod._invalidate_quota_cache()
    assert not _qc.exists()
finally:
    mod.DEFAULT_QUOTA_CACHE = _orig_qc

# ---- 13. region-unsupported error page fails fast with a clear message ---
REGION_STAGE = {"url": "https://auth.openai.com/oauth/authorize?client_id=x",
                "path": "/oauth/authorize", "title": "Error",
                "text": '{"error":{"code":"unsupported_country_region_territory"}}',
                "login_btn": False, "email": False, "password": False,
                "code_input": False, "code_val": "", "tel_val": "",
                "logged_in": False}
mk13 = FakeMK(password="stored-pw", stages=[REGION_STAGE])
try:
    mod.ensure_chatgpt_web_login(mk13, "pf1", "user@example.com", manual_timeout=60)
    raise AssertionError("expected ReloginError")
except mod.ReloginError as e:
    assert "地区不支持" in str(e), e

# ---- 14. workspace picker during web login selects Team automatically ---
PICKER_STAGE = {"url": "https://auth.openai.com/workspace?auth_page=x",
                "path": "/workspace", "title": "Choose a workspace",
                "text": "Choose a workspace Team Workspace Personal account",
                "login_btn": False, "email": False, "password": False,
                "code_input": False, "code_val": "", "tel_val": "",
                "logged_in": False}
mk14 = FakeMK(password="stored-pw", totp_code="654321",
              stages=[PICKER_STAGE] + list(FakeMK.STAGES),
              ws_options=[
                  {"id": "", "value": "team-ws-id", "checked": False,
                   "label": "Team Workspace"},
                  {"id": "", "value": "personal-ws-id", "checked": False,
                   "label": "VM Personal account Vincent Martinez"}])
tid14 = mod.ensure_chatgpt_web_login(mk14, "pf1", "user@example.com", manual_timeout=60)
assert tid14 == "t1"
assert mk14.picked_values == ["team-ws-id"], mk14.picked_values

# ---- 15. new-workspace onboarding: Get started is auto-clicked ----------
ONBOARD_STAGE = {"url": "https://chatgpt.com/onboarding", "path": "/onboarding",
                 "title": "Welcome", "text": "You've been added to a new workspace "
                 "Team Workspace Get started",
                 "login_btn": False, "email": False, "password": False,
                 "code_input": False, "code_val": "", "tel_val": "",
                 "logged_in": False}
mk15 = FakeMK(password="stored-pw", totp_code="654321",
              stages=[ONBOARD_STAGE] + list(FakeMK.STAGES))
tid15 = mod.ensure_chatgpt_web_login(mk15, "pf1", "user@example.com", manual_timeout=60)
assert tid15 == "t1"
assert [v for k, v in mk15.filled.items() if "type=email" in k] == ["user@example.com"]

# ---- 16. deleted/deactivated account: fail fast, not spin on MFA --------
FATAL_TEXT = ("Authentication Error\nYou do not have an account because it has "
              "been deleted or deactivated. If you believe this was an error, "
              "please contact us through our help center at help.openai.com.")
assert mod._fatal_auth_error(FATAL_TEXT) == "账号已被删除或停用"
assert mod._fatal_auth_error("Enter the code from your authenticator app") == ""
FATAL_STAGES = [
    {"url": "https://auth.openai.com/log-in", "path": "/log-in",
     "title": "Log in", "text": "Log in to ChatGPT", "login_btn": False,
     "email": True, "password": False, "code_input": False,
     "code_val": "", "tel_val": "", "logged_in": False},
    {"url": "https://auth.openai.com/log-in/password", "path": "/log-in/password",
     "title": "Log in", "text": "Enter your password", "login_btn": False,
     "email": False, "password": True, "code_input": False,
     "code_val": "", "tel_val": "", "logged_in": False},
    {"url": "https://auth.openai.com/mfa-challenge/abc", "path": "/mfa-challenge/abc",
     "title": "Authentication Error", "text": FATAL_TEXT, "login_btn": False,
     "email": False, "password": False, "code_input": False,
     "code_val": "", "tel_val": "", "logged_in": False},
]
mk_fatal = FakeMK(password="stored-pw", totp_code="654321", stages=FATAL_STAGES)
try:
    mod.login_chatgpt_web(mk_fatal, "pf1", "gone@example.com", "stored-pw",
                          "JBSWY3DPEHPK3PXP", manual_timeout=5)
    raise AssertionError("fatal account error must raise ReloginError")
except mod.ReloginError as e:
    assert "删除或停用" in str(e) and "gone@example.com" in str(e), str(e)

# Same fatal page on the OAuth authorize tab must fail fast too.
class FatalOAuthMK(FakeMK):
    def js(self, pid, tid, expr):
        if "title:document.title" in expr and "code_val" not in expr:
            return json.dumps({"url": "https://auth.openai.com/mfa-challenge/abc",
                               "title": "Authentication Error", "text": FATAL_TEXT})
        return super().js(pid, tid, expr)

try:
    mod.drive_browser_login(FatalOAuthMK(), "pf1",
                            "https://auth.openai.com/oauth/authorize",
                            "gone@example.com", "", "")
    raise AssertionError("fatal account error on OAuth page must raise ReloginError")
except mod.ReloginError as e:
    assert "删除或停用" in str(e), str(e)

# ---- 17. expired chatgpt.com tab must not count as "already logged in" ---
STALE_STAGE = {"url": "https://chatgpt.com/", "path": "/", "title": "ChatGPT",
               "text": "QV Plus New chat We couldn’t load your account\n"
                       "Your session has expired\nPlease log in again to continue\nLog in",
               "login_btn": True, "email": False, "password": False,
               "code_input": False, "code_val": "", "tel_val": "",
               "logged_in": True}
mk_stale = FakeMK(password="stored-pw", totp_code="654321",
                  stages=[STALE_STAGE] + list(FakeMK.STAGES))
tid_stale = mod.ensure_chatgpt_web_login(mk_stale, "pf1", "user@example.com",
                                         manual_timeout=60)
assert tid_stale == "t1", tid_stale
assert [v for k, v in mk_stale.filled.items() if "type=email" in k] == ["user@example.com"], mk_stale.filled
assert [v for k, v in mk_stale.filled.items() if "type=password" in k] == ["stored-pw"], mk_stale.filled

# ---- 18. "Session ended" page: click Try again (anchor) and resume ------
SESSION_ENDED_STAGE = {
    "url": "https://auth.openai.com/log-in", "path": "/log-in",
    "title": "Session ended",
    "text": "Session ended\nYour sign-in session is no longer valid. "
            "Please start over to continue.\nTry again\nDiagnostics",
    "login_btn": False, "email": False, "password": False,
    "code_input": False, "code_val": "", "tel_val": "", "logged_in": False}
mk_se = FakeMK(password="stored-pw", totp_code="654321",
               stages=[SESSION_ENDED_STAGE] + list(FakeMK.STAGES))
tid_se = mod.ensure_chatgpt_web_login(mk_se, "pf1", "user@example.com",
                                      manual_timeout=60)
assert tid_se == "t1", tid_se
assert [v for k, v in mk_se.filled.items() if "type=email" in k] == ["user@example.com"], mk_se.filled
# The retry click must also consider <a> (the Try again control is an anchor).
import inspect as _inspect2
_src_click = _inspect2.getsource(mod._click_continue)
assert "include_links" in _src_click and ",a" in _src_click, _src_click[:300]

print("ALL RELOGIN WEB LOGIN TESTS PASSED")
