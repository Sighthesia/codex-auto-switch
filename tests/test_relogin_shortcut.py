"""Tests for the account-list re-login shortcut (g re-logins the selected account)."""
import importlib.machinery
import importlib.util
import json
import os
import sys
import tempfile
import time
import types
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_tmp = tempfile.mkdtemp(prefix="cas-relogin-shortcut-test-")
os.environ["CODEX_AUTO_SWITCH_STATE_DIR"] = os.path.join(_tmp, "state")
os.environ["CODEX_AUTO_SWITCH_CONFIG"] = os.path.join(_tmp, "config.json")

loader = importlib.machinery.SourceFileLoader("cas", os.path.join(ROOT, "codex-auto-switch"))
spec = importlib.util.spec_from_loader("cas", loader)
cas = importlib.util.module_from_spec(spec)
loader.exec_module(cas)
cas.log = lambda *a, **k: None
cas.DRY_RUN = False

# ---- 1. expired-login row classification ----
assert cas._account_login_expired(
    {"id": "x", "ok": False, "error": "Refresh Token 失效或已过期"})
assert cas._account_login_expired(
    {"id": "x", "ok": False, "error": "登录过期"})
assert cas._account_login_expired(
    {"id": "x", "ok": False, "error": "", "snap_state": "st_unavail_expired"})
assert not cas._account_login_expired(
    {"id": "x", "ok": False, "error": "no five_hour/30_day tier in quota response"})
assert not cas._account_login_expired({"id": "x", "ok": True, "five": 50.0})
assert not cas._account_login_expired({"id": "x", "_pending": True, "ok": False,
                                       "error": "expired"})
assert not cas._account_login_expired(None)

# ---- 2. TUI shortcut: g re-logs in the selected expired account ----
PROVIDERS = [("acct-expired", "Expired"), ("acct-ok", "OK")]
EMAILS = {"acct-expired": "expired@example.com", "acct-ok": "ok@example.com"}
cas.official_providers = lambda: list(PROVIDERS)
cas.account_email = lambda pid, name="": EMAILS.get(pid, name or pid)
cas.account_profile = lambda pid, name="": {
    "email": EMAILS.get(pid, ""), "plan": "plus", "login_at": None, "providers": 1}
cas.current_provider_id = lambda: "acct-ok"
cas.CC_DB = Path(_tmp) / "missing-cc-switch.db"

cfg_path = Path(os.environ["CODEX_AUTO_SWITCH_CONFIG"])
cfg_path.parent.mkdir(parents=True, exist_ok=True)
cfg_path.write_text(json.dumps({
    "language": "zh", "quota_cache_ttl_sec": 3600,
}, ensure_ascii=False), encoding="utf-8")

state_dir = Path(os.environ["CODEX_AUTO_SWITCH_STATE_DIR"])
state_dir.mkdir(parents=True, exist_ok=True)
now = time.time()
snapshot = {
    "saved_at": now, "valid_until": now + 3600, "queried_at_max": now - 60,
    "candidates": [],
    "results": [
        {"id": "acct-expired", "name": "Expired", "email": "expired@example.com",
         "plan": "plus", "login_at": None, "providers": 1, "current": False,
         "ok": False, "five": None, "seven": None, "resets5": None, "resets7": None,
         "error": "Refresh Token 失效或已过期", "queried_at": now - 60,
         "snap_state": "st_unavail_expired"},
        {"id": "acct-ok", "name": "OK", "email": "ok@example.com",
         "plan": "plus", "login_at": None, "providers": 1, "current": True,
         "ok": True, "five": 10.0, "seven": 20.0, "resets5": None, "resets7": None,
         "queried_at": now - 60, "snap_state": "st_current"},
    ],
}
cas.QUOTA_CACHE_FILE.write_text(json.dumps(snapshot, ensure_ascii=False), encoding="utf-8")

relogin_calls = []
def fake_run_streaming(holder, argv, input_text=None, timeout=1800, env=None, pass_fds=()):
    relogin_calls.append(list(argv))
    holder["lines"] = ["✓ 已重新登录 expired@example.com"]
    holder["stage"] = "✓ 已重新登录 expired@example.com"
    holder["rc"] = 0
    return 0

cas._run_streaming = fake_run_streaming
fake_script = Path(_tmp) / "fake-relogin.py"
fake_script.write_text("# fake\n", encoding="utf-8")
cas._relogin_script_path = lambda: fake_script
cas._script_schema = lambda script: None

quota_calls = []
def fake_single_quota_worker(holder, provider_id):
    quota_calls.append(provider_id)
    time.sleep(0.15)  # let the relogin_done message render before refresh finishes
    holder["result"] = {
        "id": provider_id, "name": "Expired", "ok": True,
        "five": 10.0, "seven": 20.0, "resets5": None, "resets7": None,
        "queried_at": time.time(),
    }

cas._single_quota_worker = fake_single_quota_worker

KEYS = {"KEY_DOWN": 258, "KEY_UP": 259, "KEY_LEFT": 260, "KEY_RIGHT": 261,
        "KEY_HOME": 262, "KEY_BACKSPACE": 263, "KEY_DC": 264, "KEY_NPAGE": 266,
        "KEY_PPAGE": 267, "KEY_END": 360, "KEY_ENTER": 343, "KEY_MOUSE": 341,
        "KEY_RESIZE": 410}
W, H = 100, 24
grid = [[" "] * W for _ in range(H)]
snapshots = []


class FakeScr:
    def __init__(self):
        self.wait_until = None

    def getmaxyx(self):
        return H, W

    def erase(self):
        for y in range(H):
            for x in range(W):
                grid[y][x] = " "

    def clearok(self, flag=True):
        pass

    def move(self, y, x):
        pass

    def addstr(self, y, x, text, attr=0):
        if y < 0 or y >= H:
            return
        col = x
        for ch in str(text):
            if col >= W:
                break
            grid[y][col] = ch
            w = 2 if ord(ch) > 0x2E7F else 1
            if w == 2 and col + 1 < W:
                grid[y][col + 1] = ""
            col += w

    def refresh(self):
        snapshots.append(["".join(c for c in row).rstrip() for row in grid])

    def timeout(self, ms):
        pass

    def get_wch(self):
        return self.getch()

    def getch(self):
        # Wait across calls so background workers complete between inputs.
        if not hasattr(self, "_script"):
            self._script = [("WAIT", 0.35), (ord("g"), 0.0), ("WAIT", 0.7),
                            (ord("g"), 0.0), ("WAIT", 0.1), (ord("q"), 0.0)]
            self._wait_until = None
        if not self._script:
            return -1
        item = self._script[0]
        if item[0] == "WAIT":
            if self._wait_until is None:
                self._wait_until = time.time() + item[1]
            if time.time() < self._wait_until:
                time.sleep(0.02)
                return -1
            self._script.pop(0)
            self._wait_until = None
            return self.getch()
        self._script.pop(0)
        return item[0]


fake = types.ModuleType("curses")
for k, v in KEYS.items():
    setattr(fake, k, v)
fake.ALL_MOUSE_EVENTS = 0
for nm in ("BUTTON1_CLICKED", "BUTTON1_PRESSED", "BUTTON4_PRESSED", "BUTTON5_PRESSED"):
    setattr(fake, nm, 0)
fake.COLOR_GREEN, fake.COLOR_RED, fake.COLOR_YELLOW, fake.COLOR_CYAN = 1, 2, 3, 4
fake.A_BOLD, fake.A_DIM, fake.A_REVERSE = 1, 2, 4
fake.error = Exception
fake.use_default_colors = lambda: None
fake.init_pair = lambda pair, fg=None, bg=None: pair << 8
fake.color_pair = lambda n: n << 8
fake.curs_set = lambda n: None
fake.mousemask = lambda m: 0
fake.getmouse = lambda: (0, 0, 0, 0, 0)
fake.wrapper = lambda fn: fn(FakeScr())
sys.modules["curses"] = fake


class _TTYProxy:
    def __init__(self, real):
        self._real = real

    def isatty(self):
        return True

    def __getattr__(self, name):
        return getattr(self._real, name)


real_out, real_in = sys.stdout, sys.stdin
sys.stdout = _TTYProxy(real_out)
sys.stdin = _TTYProxy(real_in)
try:
    rc = cas.run_tui()
finally:
    sys.stdout, sys.stdin = real_out, real_in

assert rc == 0, rc
joined = "\n".join("\n".join(s) for s in snapshots)
# g is now a direct re-login shortcut: both presses re-login the selected
# account (no login-expired gate), so the second press on the now-healthy
# account also re-logins instead of showing "登录未失效".
assert len(relogin_calls) == 2, relogin_calls
for argv in relogin_calls:
    assert "--auto" in argv and "--account" in argv and "expired@example.com" in argv, argv
assert "g/G 重登录" in joined, joined[-2500:]
assert "重登录完成" in joined, joined[-2500:]
assert "登录未失效，无需重登录" not in joined, joined[-2500:]
assert quota_calls and all(c == "acct-expired" for c in quota_calls), quota_calls
assert "登录失效" not in "\n".join(snapshots[-1]), "\n".join(snapshots[-1])
saved = json.loads(cas.QUOTA_CACHE_FILE.read_text(encoding="utf-8"))
row = next(q for q in saved["results"] if q["id"] == "acct-expired")
assert row["ok"] is True and row["five"] == 10.0, row
assert "acct-expired" in saved["candidates"], saved["candidates"]
print("ALL RELOGIN SHORTCUT TESTS PASSED")
