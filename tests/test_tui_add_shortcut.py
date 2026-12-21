"""Tests for the bottom add-account placeholder row and the `a` shortcut.

The Accounts tab now always has a final "addslot" row. Enter on it (or the
`a` key) opens the inline email---password---2FA credential editor and starts
the add worker.
"""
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
_tmp = tempfile.mkdtemp(prefix="cas-tui-add-shortcut-test-")
os.environ["CODEX_AUTO_SWITCH_STATE_DIR"] = os.path.join(_tmp, "state")
os.environ["CODEX_AUTO_SWITCH_CONFIG"] = os.path.join(_tmp, "config.json")

loader = importlib.machinery.SourceFileLoader("cas", os.path.join(ROOT, "codex-auto-switch"))
spec = importlib.util.spec_from_loader("cas", loader)
cas = importlib.util.module_from_spec(spec)
loader.exec_module(cas)
cas.log = lambda *a, **k: None
cas.DRY_RUN = False

PROVIDERS = [("acct-1", "One")]
EMAILS = {"acct-1": "one@example.com"}
cas.official_providers = lambda: list(PROVIDERS)
cas.account_email = lambda pid, name="": EMAILS.get(pid, name or pid)
cas.account_profile = lambda pid, name="": {
    "email": EMAILS.get(pid, ""), "plan": "plus", "login_at": None, "providers": 1}
cas.current_provider_id = lambda: "acct-1"
cas.CC_DB = Path(_tmp) / "missing-cc-switch.db"

cfg_path = Path(os.environ["CODEX_AUTO_SWITCH_CONFIG"])
cfg_path.parent.mkdir(parents=True, exist_ok=True)
cfg_path.write_text(json.dumps({"language": "zh", "quota_cache_ttl_sec": 3600},
                               ensure_ascii=False), encoding="utf-8")

state_dir = Path(os.environ["CODEX_AUTO_SWITCH_STATE_DIR"])
state_dir.mkdir(parents=True, exist_ok=True)
now = time.time()
snapshot = {
    "saved_at": now, "valid_until": now + 3600, "queried_at_max": now - 60,
    "candidates": [],
    "results": [
        {"id": "acct-1", "name": "One", "email": "one@example.com", "plan": "plus",
         "login_at": None, "providers": 1, "current": True, "ok": True,
         "five": 10.0, "seven": 20.0, "resets5": None, "resets7": None,
         "queried_at": now - 60, "snap_state": "st_current"},
    ],
}
cas.QUOTA_CACHE_FILE.write_text(json.dumps(snapshot, ensure_ascii=False), encoding="utf-8")

add_calls = []
def fake_run_streaming(holder, argv, input_text=None, timeout=1800, env=None, pass_fds=()):
    add_calls.append((list(argv), input_text))
    holder["lines"] = ["✓ 已新增账号 two@example.com"]
    holder["stage"] = "✓ 已新增账号 two@example.com"
    holder["rc"] = 0
    return 0
cas._run_streaming = fake_run_streaming

fake_script = Path(_tmp) / "fake-relogin.py"
fake_script.write_text("# fake\n", encoding="utf-8")
cas._relogin_script_path = lambda: fake_script
cas._script_schema = lambda script: None
cas._script_config_args = lambda sch, cfg: []
# Avoid touching real slot dirs when checking backend in the add worker.
cas._is_slot_backend = lambda *a, **k: False

CRED = "two@example.com---pw---2FASECRET"

KEYS = {"KEY_DOWN": 258, "KEY_UP": 259, "KEY_LEFT": 260, "KEY_RIGHT": 261,
        "KEY_HOME": 262, "KEY_BACKSPACE": 263, "KEY_DC": 264, "KEY_NPAGE": 266,
        "KEY_PPAGE": 267, "KEY_END": 360, "KEY_ENTER": 343, "KEY_MOUSE": 341,
        "KEY_RESIZE": 410}
W, H = 100, 24
grid = [[" "] * W for _ in range(H)]
snapshots = []
editor_keys = []


class FakeScr:
    def __init__(self):
        self._script = None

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
            col += 2 if ord(ch) > 0x2E7F else 1

    def refresh(self):
        snapshots.append(["".join(c for c in row).rstrip() for row in grid])

    def timeout(self, ms):
        pass

    def get_wch(self):
        # Inline editor reads via get_wch; feed the credential chars.
        if editor_keys:
            return editor_keys.pop(0)
        return self.getch()

    def getch(self):
        if self._script is None:
            # Scroll to bottom (addslot), press Enter, feed credential, then quit.
            self._script = [
                (curses.KEY_END, 0.35),
                (curses.KEY_ENTER, 0.0),
                ("WAIT", 0.1),
                (ord("q"), 0.6),
            ]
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
        # Once Enter is consumed, the editor wants credential chars.
        key = item[0]
        if key == curses.KEY_ENTER:
            self._script.pop(0)
            editor_keys.extend(list(CRED) + [10])
            return key
        self._script.pop(0)
        return key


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

curses = fake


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

joined = "\n".join("\n".join(s) for s in snapshots)
compact = joined.replace(" ", "")
assert rc == 0, rc
assert "新增账号" in compact, joined[-2500:]
assert len(add_calls) == 1, add_calls
argv, input_text = add_calls[0]
assert "--add" in argv and "-" in argv, argv
assert (input_text or "").strip() == CRED, input_text

# ---- scenario 2: `a` key shortcut triggers the same add flow --------------
class FakeScr2(FakeScr):
    def getch(self):
        if self._script is None:
            self._script = [(ord("a"), 0.35), ("WAIT", 0.1), (ord("q"), 0.6)]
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
        key = item[0]
        if key == ord("a"):
            self._script.pop(0)
            editor_keys.extend(list(CRED) + [10])
        else:
            self._script.pop(0)
        return key


fake.wrapper = lambda fn: fn(FakeScr2())
snapshots.clear()
add_calls.clear()
real_out, real_in = sys.stdout, sys.stdin
sys.stdout = _TTYProxy(real_out)
sys.stdin = _TTYProxy(real_in)
try:
    rc = cas.run_tui()
finally:
    sys.stdout, sys.stdin = real_out, real_in
assert rc == 0, rc
assert len(add_calls) == 1, add_calls
argv, input_text = add_calls[0]
assert "--add" in argv and "-" in argv, argv
assert (input_text or "").strip() == CRED, input_text
print("ALL TUI ADD SHORTCUT TESTS PASSED")
