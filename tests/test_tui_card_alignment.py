"""Fake-curses TUI test: account card columns align and selected card is fully reversed."""
import importlib.machinery
import importlib.util
import json
import os
import sys
import tempfile
import time
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_tmp = Path(tempfile.mkdtemp(prefix="cas-card-align-test-"))
os.environ["CODEX_AUTO_SWITCH_STATE_DIR"] = str(_tmp / "state")
os.environ["CODEX_AUTO_SWITCH_CONFIG"] = str(_tmp / "config.json")

loader = importlib.machinery.SourceFileLoader("cas_align", str(ROOT / "codex-auto-switch"))
spec = importlib.util.spec_from_loader("cas_align", loader)
cas = importlib.util.module_from_spec(spec)
loader.exec_module(cas)
cas.log = lambda *a, **k: None
cas.DRY_RUN = False

PROVIDERS = [("acct-1", "one"), ("acct-2", "two"), ("acct-3", "three")]
EMAILS = {"acct-1": "one@example.com", "acct-2": "two@example.com",
          "acct-3": "three@example.com"}
cas.official_providers = lambda: list(PROVIDERS)
cas.account_email = lambda pid, name="": EMAILS.get(pid, name or pid)
cas.account_profile = lambda pid, name="": {
    "email": EMAILS.get(pid, ""), "plan": "plus", "login_at": "2026-12-19", "providers": 1}
cas.current_provider_id = lambda: "acct-1"
cas.CC_DB = _tmp / "missing-cc-switch.db"

cfg_path = Path(os.environ["CODEX_AUTO_SWITCH_CONFIG"])
cfg_path.parent.mkdir(parents=True, exist_ok=True)
cfg_path.write_text(json.dumps({
    "language": "zh", "quota_cache_ttl_sec": 3600,
    "account_backend": "cc-switch",
    "accounts": {
        "acct-2": {"enabled": False, "disabled_reason": "degraded",
                   "disabled_at": time.time() - 60},
        "acct-3": {"enabled": True},
    },
}, ensure_ascii=False), encoding="utf-8")

state_dir = Path(os.environ["CODEX_AUTO_SWITCH_STATE_DIR"])
state_dir.mkdir(parents=True, exist_ok=True)
now = time.time()
snapshot = {
    "saved_at": now, "valid_until": now + 3600, "queried_at_max": now - 60,
    "candidates": ["acct-3"],
    "results": [
        {"id": "acct-1", "name": "one", "email": "one@example.com",
         "plan": "Plus", "login_at": "2026-12-19T10:00:00Z", "providers": 1,
         "current": True, "ok": True, "five": 10.0, "seven": 20.0,
         "resets5": None, "resets7": None, "queried_at": now - 60,
         "snap_state": "st_current"},
        {"id": "acct-2", "name": "two", "email": "two@example.com",
         "plan": "Pro", "login_at": None, "providers": 12,
         "current": False, "ok": True, "five": 30.0, "seven": 40.0,
         "resets5": None, "resets7": None, "queried_at": now - 60,
         "snap_state": "st_disabled"},
        {"id": "acct-3", "name": "three", "email": "three@example.com",
         "plan": "Enterprise", "login_at": "2026-12-01T10:00:00Z", "providers": 3,
         "current": False, "ok": True, "five": 50.0, "seven": 60.0,
         "resets5": None, "resets7": None, "queried_at": now - 60,
         "snap_state": "st_usable"},
    ],
}
cas.QUOTA_CACHE_FILE.write_text(json.dumps(snapshot, ensure_ascii=False), encoding="utf-8")

# check marks: healthy on acct-1, degraded on acct-3, none on acct-2
_marks = {"by_slot": {}, "by_email": {}, "latest": None, "count": 2}
for pid, em, verdict, ts in (("acct-1", "one@example.com", "healthy", now - 300),
                             ("acct-3", "three@example.com", "degraded", now - 600)):
    info = {"ts": ts, "verdict": verdict, "kind": "full", "trigger": "manual",
            "account_email": em, "slot_id": pid, "account_suffix": "",
            "evidence": "check-test.json", "reasons": []}
    _marks["by_slot"][pid] = info
    _marks["by_email"][em] = info
cas.latest_check_marks = lambda: _marks

KEYS = {"KEY_DOWN": 258, "KEY_UP": 259, "KEY_LEFT": 260, "KEY_RIGHT": 261,
        "KEY_HOME": 262, "KEY_BACKSPACE": 263, "KEY_DC": 264, "KEY_NPAGE": 266,
        "KEY_PPAGE": 267, "KEY_END": 360, "KEY_ENTER": 343, "KEY_MOUSE": 341,
        "KEY_RESIZE": 410}
W, H = 110, 24
snapshots = []


class FakeScr:
    def __init__(self):
        self.cells = [[(" ", 0) for _ in range(W)] for _ in range(H)]

    def getmaxyx(self):
        return H, W

    def erase(self):
        self.cells = [[(" ", 0) for _ in range(W)] for _ in range(H)]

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
            self.cells[y][col] = (ch, attr)
            w = 2 if ord(ch) > 0x2E7F else 1
            if w == 2 and col + 1 < W:
                self.cells[y][col + 1] = ("", attr)
            col += w

    def refresh(self):
        snapshots.append([list(r) for r in self.cells])

    def timeout(self, ms):
        pass

    def get_wch(self):
        return self.getch()

    def getch(self):
        if not hasattr(self, "_script"):
            self._script = [("WAIT", 0.4), (ord("q"), 0.0)]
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
assert snapshots, "no TUI frame captured"
# pick the last frame that contains all three accounts
frame = None
for snap in reversed(snapshots):
    txt = "\n".join("".join(ch for ch, _a in row) for row in snap)
    if "one@example.com" in txt and "two@example.com" in txt and "three@example.com" in txt:
        frame = snap
        break
assert frame is not None, "accounts not rendered"


def row_text(y):
    return "".join(ch for ch, _a in frame[y])


def col_of(y, needle):
    """Display-cell start column of needle in a row (handles wide cells)."""
    cells = frame[y]
    chars = []
    cols = []
    for x, (ch, _a) in enumerate(cells):
        if ch == "":
            continue
        chars.append(ch)
        cols.append(x)
    txt = "".join(chars)
    idx = txt.find(needle)
    assert idx >= 0, (needle, txt)
    return cols[idx]


# locate the three account cards (email line) and their line-3 y
card_y = {}
for y in range(H):
    rt = row_text(y)
    for em in ("one@example.com", "two@example.com", "three@example.com"):
        if em in rt:
            card_y[em] = y
assert len(card_y) == 3, card_y
ys = [card_y[em] for em in ("one@example.com", "two@example.com", "three@example.com")]
y1 = ys[0]
assert ys[1] == y1 + 2 and ys[2] == y1 + 4, ys

# ---- 1. selected first account: all three lines are reverse-highlighted ----
for yy in (y1, y1 + 1):
    for x, (ch, attr) in enumerate(frame[yy]):
        if ch.strip():
            assert attr & fake.A_REVERSE, (yy, x, ch, attr)
        else:
            # full-width highlight also covers blank cells (spaces are written reversed)
            assert attr & fake.A_REVERSE, (yy, x, attr)
# non-selected account cards are not reverse-highlighted
for yy in (y1 + 2, y1 + 3):
    for ch, attr in frame[yy]:
        assert not (attr & fake.A_REVERSE), (yy, ch, attr)

# ---- 2. line-3 columns align across all three account cards ---------------
# states: 当前·可用 / 已停用·降智 / 可用 (depending on candidate rebuild)
line3 = [y + 1 for y in ys]
state_word = {y1 + 1: "当前·可用", y1 + 3: "已停用·降智", y1 + 5: "可用"}
state_x = [col_of(y, w) for y, w in state_word.items()]
assert len(set(state_x)) == 1, (state_word, state_x)
# default priority (p0) is hidden; no isolation/provider noise on cards
for y in line3:
    assert "p0" not in row_text(y) and "bwrap" not in row_text(y), row_text(y)
p_x = [state_x[0] + 1]
# check mark columns align (正常 on card 1, 降智 on card 3)
m1 = col_of(line3[0], "正常")
m3 = col_of(line3[2], "降智")
assert m1 == m3, (m1, m3)
assert m1 > state_x[0] and p_x[0] > state_x[0], (state_x, p_x, m1)
# plan/meta column starts at the same x too
assert col_of(line3[0], "Plus") == col_of(line3[1], "Pro"), (line3,)

print("ALL TUI CARD ALIGNMENT TESTS PASSED")
