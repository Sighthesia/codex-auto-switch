"""Fake-curses TUI test: Sessions and Report are separate tabs; sessions
tab lists cross-slot sessions and Enter materializes + resumes them."""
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
_tmp = Path(tempfile.mkdtemp(prefix="cas-tabs-test-"))
os.environ["CODEX_AUTO_SWITCH_STATE_DIR"] = str(_tmp / "state")
os.environ["CODEX_AUTO_SWITCH_CONFIG"] = str(_tmp / "config.json")
os.environ["CODEX_SLOTS_DIR"] = str(_tmp / "slots")

loader = importlib.machinery.SourceFileLoader("cas_tabs", str(ROOT / "codex-auto-switch"))
spec = importlib.util.spec_from_loader("cas_tabs", loader)
cas = importlib.util.module_from_spec(spec)
loader.exec_module(cas)
cas.log = lambda *a, **k: None
cas.DRY_RUN = False
cas.CFG = cas.load_config()

# Keep slot_init from copying multi-GB host runtime releases into /tmp tmpfs.
import atexit
import shutil
_seed_rt = cas.STATE_DIR / "runtime" / "releases" / "0.0.0-testseed"
_seed_rt.mkdir(parents=True, exist_ok=True)
(_seed_rt / "placeholder").write_text("seed", encoding="utf-8")
atexit.register(lambda: shutil.rmtree(_tmp, ignore_errors=True))

cas.slot_init("slot-01", email="a@example.test")
cas.slot_init("slot-02", email="b@example.test")
cas.slot_init("slot-03", email="c@example.test")
cas._slot_set_active("slot-01")

EMAILS = {"slot-01": "a@example.test", "slot-02": "b@example.test",
          "slot-03": "c@example.test"}
cas.official_providers = lambda: [("slot-01", "slot-01"), ("slot-02", "slot-02"),
                                 ("slot-03", "slot-03")]
cas.account_email = lambda pid, name="": EMAILS.get(pid, name or pid)
cas.account_profile = lambda pid, name="": {
    "email": EMAILS.get(pid, ""), "plan": "plus", "login_at": "2026-12-19", "providers": 1}
cas.current_provider_id = lambda: "slot-01"
cas.CC_DB = _tmp / "missing-cc-switch.db"
cas._slot_isolation_info = lambda sid, cfg=None: {
    "backend": "slot", "location": f"~/codex-slots/{sid}/codex-home",
    "hostname": f"ws-{sid}", "proxy_mode": "shared"}

cfg_path = Path(os.environ["CODEX_AUTO_SWITCH_CONFIG"])
cfg_path.parent.mkdir(parents=True, exist_ok=True)
cfg_path.write_text(json.dumps({
    "language": "zh", "quota_cache_ttl_sec": 3600,
    "account_backend": "slot", "accounts": {
        "slot-02": {"enabled": False, "archived": True,
                    "archived_at": time.time() - 3600,
                    "archive_reason": "tui-x"},
        "slot-03": {"shelved": True, "shelved_at": time.time() - 7200},
    },
}, ensure_ascii=False), encoding="utf-8")

state_dir = Path(os.environ["CODEX_AUTO_SWITCH_STATE_DIR"])
state_dir.mkdir(parents=True, exist_ok=True)
now = time.time()
cas.STATE_FILE.write_text(json.dumps({
    "account_events": {"slot-02": {
        "degraded_marks": 1, "last_mark_at": now - 4100,
        "last_mark_reason": "degraded", "switches_to": 1}},
}, ensure_ascii=False), encoding="utf-8")
snapshot = {
    "saved_at": now, "valid_until": now + 3600, "queried_at_max": now - 60,
    "candidates": [], "results": [
        {"id": "slot-01", "name": "slot-01", "email": "a@example.test",
         "plan": "Plus", "login_at": "2026-12-19T10:00:00Z", "providers": 1,
         "current": True, "ok": True, "five": 10.0, "seven": 20.0,
         "resets5": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now + 2 * 3600)),
         "resets7": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now + 3 * 86400)),
         "queried_at": now - 60,
         "snap_state": "st_current"},
        {"id": "slot-02", "name": "slot-02", "email": "b@example.test",
         "plan": "Plus", "login_at": "2026-12-18T00:00:00Z", "providers": 1,
         "current": False, "ok": True, "five": 50.0, "seven": 50.0,
         "resets5": None, "resets7": None, "queried_at": now - 60,
         "snap_state": "st_archived"},
        {"id": "slot-03", "name": "slot-03", "email": "c@example.test",
         "plan": "Plus", "login_at": "2026-12-19T00:00:00Z", "providers": 1,
         "current": False, "ok": True, "five": 70.0, "seven": 70.0,
         "resets5": None, "resets7": None, "queried_at": now - 60,
         "snap_state": "st_shelved"}],
}
cas.QUOTA_CACHE_FILE.write_text(json.dumps(snapshot, ensure_ascii=False), encoding="utf-8")
cas.latest_check_marks = lambda: {"by_slot": {}, "by_email": {}, "latest": None, "count": 0}

SESSIONS = [
    {"id": "01a26ec8-f768-7c73-9b69-de5a4fd298ee", "title": "parent-thread",
     "display_title": "parent-thread", "cwd": "/tmp/proj",
     "updated_at_ms": int(now * 1000), "updated_ms": int(now * 1000),
     "source_slot": "slot-01", "sources": ["slot-01"], "in_active": True,
     "resumable_id": "01a26ec8-f768-7c73-9b69-de5a4fd298ee", "parent_id": "",
     "thread_source": "user", "archived": 0},
    {"id": "01a29000-0000-7000-8000-000000000099", "title": "other-slot-session",
     "display_title": "other-slot-session", "cwd": "/tmp/proj2",
     "updated_at_ms": int((now - 60) * 1000), "updated_ms": int((now - 60) * 1000),
     "source_slot": "slot-02", "sources": ["slot-02"], "in_active": False,
     "resumable_id": "01a29000-0000-7000-8000-000000000099", "parent_id": "",
     "thread_source": "user", "archived": 0},
]
SESSIONS[0].pop("updated_ms"); SESSIONS[1].pop("updated_ms")
mat_calls = []
exec_calls = []
cas._slot_session_catalog = lambda dst=None, cfg=None: [dict(x) for x in SESSIONS]
def _fake_mat(dst, sid, cfg=None):
    mat_calls.append((dst, sid))
    return {"ok": True, "resumable_id": "01a29000-0000-7000-8000-000000000099"}
cas._slot_materialize_thread = _fake_mat
cas._env_snapshot_current = lambda cfg, now=None: {
    "ts": int(now or time.time()),
    "sig": {"deps": {"codex": "9.9.9", "cc-switch": "5.13.0"},
            "scripts": {}, "method": "audio", "app_version": "9.9.9"},
    "mtimes": {},
}
os.execvp = lambda f, args: exec_calls.append((f, list(args)))

KEYS = {"KEY_DOWN": 258, "KEY_UP": 259, "KEY_LEFT": 260, "KEY_RIGHT": 261,
        "KEY_HOME": 262, "KEY_BACKSPACE": 263, "KEY_DC": 264, "KEY_NPAGE": 266,
        "KEY_PPAGE": 267, "KEY_END": 360, "KEY_ENTER": 343, "KEY_MOUSE": 341,
        "KEY_RESIZE": 410, "KEY_BTAB": 353}
W, H = 110, 24
snapshots = []
SCRIPT = []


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
            self._script = list(SCRIPT)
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


def run_with(script):
    global SCRIPT, snapshots
    SCRIPT = script
    snapshots = []
    real_out, real_in = sys.stdout, sys.stdin
    sys.stdout = _TTYProxy(real_out)
    sys.stdin = _TTYProxy(real_in)
    try:
        rc = cas.run_tui()
    finally:
        sys.stdout, sys.stdin = real_out, real_in
    return rc


def frames_text():
    out = []
    for snap in snapshots:
        out.append("\n".join("".join(ch for ch, _a in row) for row in snap))
    return out


# 1) Sessions tab: lists active + other-slot sessions; / searches;
# Enter pulls and resumes the filtered selection.
rc = run_with([("WAIT", 0.4), (ord("2"), 0.0), ("WAIT", 0.6),
               (ord("/"), 0.0), (ord("o"), 0.0), (ord("t"), 0.0),
               (ord("h"), 0.0), (ord("e"), 0.0), (ord("r"), 0.0),
               (KEYS["KEY_ENTER"], 0.0), ("WAIT", 0.3),
               (KEYS["KEY_ENTER"], 0.0), ("WAIT", 0.3)])
assert rc == 0, rc
txts = frames_text()
hit_all = [t for t in txts if "other-slot-session" in t and "parent-thread" in t]
assert hit_all, "sessions tab did not render both sessions"
assert any("当前" in t and "slot-02" in t for t in hit_all), "sessions tab missing slot/state markers"
hit_search = [t for t in txts if "other-slot-session" in t and "parent-thread" not in t and "/other" in t]
assert hit_search, "sessions tab search did not filter to the matching session"
assert mat_calls and mat_calls[0][1] == "01a29000-0000-7000-8000-000000000099", mat_calls
assert exec_calls and exec_calls[0][1] == ["codex", "resume", "01a29000-0000-7000-8000-000000000099"], exec_calls
print("TUI sessions tab + search OK")

# 2) Report tab: structured KPI dashboard + scrollable audit sections
snapshots = []
rc = run_with([("WAIT", 0.4), (ord("3"), 0.0), ("WAIT", 0.6),
               (KEYS["KEY_END"], 0.0), ("WAIT", 0.4),
               (ord("q"), 0.0), ("WAIT", 0.2)])
assert rc == 0, rc
txts = frames_text()
assert any("账号体检报表" in t and "可用" in t and "废号" in t
           and "切号" in t and "池余量" in t and "建议" in t
           and "使用/恢复比" in t and "加号数" in t and "操作" in t
           and "环境" in t and "长期统计" in t for t in txts), \
    "report KPI dashboard / overview missing"
assert any("使用/恢复比" in t and "×" in t for t in txts), \
    "report use/recovery ratio row missing"
assert not any("▍ 使用/恢复比" in t for t in txts), \
    "ratio must be an overview row, not a section title"
assert any("a@example.test" in t and "逐账号" in t for t in txts), \
    "report per-account table missing after End"
print("TUI report tab OK")

# 3) `e` on Accounts no longer jumps to Report; stays on Accounts
snapshots = []
rc = run_with([("WAIT", 0.4), (ord("e"), 0.0), ("WAIT", 0.4),
               (ord("q"), 0.0), ("WAIT", 0.2)])
assert rc == 0, rc
txts = frames_text()
assert any("总览" in t for t in txts), "accounts tab did not render after e"
assert not any("账号体检报表" in t for t in txts), \
    "e shortcut still jumps from Accounts to Report"
print("TUI e-report shortcut removed OK")

# 4) bottom inactive placeholder opens two pages: shelved and archived
snapshots = []
rc = run_with([("WAIT", 0.4), (KEYS["KEY_END"], 0.0),
               (KEYS["KEY_UP"], 0.0), ("WAIT", 0.3),
               (KEYS["KEY_ENTER"], 0.0), ("WAIT", 0.4),
               (9, 0.0), ("WAIT", 0.4),
               (ord("q"), 0.0), ("WAIT", 0.2), (ord("q"), 0.0), ("WAIT", 0.2)])
assert rc == 0, rc
txts = frames_text()
assert any("未激活账号 2（静置 1 · 归档 1）" in t for t in txts), \
    "inactive placeholder missing"
assert any("未激活账号" in t and "c@example.test" in t
           and "静置 1" in t and "归档 1" in t
           and "添加" in t and "已静置" in t
           and "状态分类" not in t for t in txts), "shelved page missing fields"
assert any("未激活账号" in t and "b@example.test" in t
           and "归档 1" in t and "原因" in t and "手动归档" in t
           and "已归档" in t and "已静置" not in t
           and "状态分类" not in t for t in txts), "archived page missing fields"
print("TUI inactive pages OK")
print("TUI TAB TESTS PASSED")
