"""Fake-curses TUI tests for the two-tab layout and Accounts-tab advice board.

Covers:
- Actions tab removed: only Accounts/Settings tabs, Settings hosts account-ops
  and system/service rows, `3` no longer switches tabs.
- Advice overview: availability chips, switch advice, expired/marked/shelved
  hints, exhausted-pool recovery, healthy state, narrow + English rendering.
- Per-account unflag (`u`) removed from the Accounts tab: key does nothing and
  no longer appears in the key bar.
- `G` batch re-login of all expired accounts (`--auto --all`), and its
  no-expired message.
"""
import importlib.machinery
import importlib.util
import json
import os
import re
import sys
import tempfile
import time
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_tmp = Path(tempfile.mkdtemp(prefix="cas-tui-dashboard-test-"))
os.environ["CODEX_AUTO_SWITCH_STATE_DIR"] = str(_tmp / "state")
os.environ["CODEX_AUTO_SWITCH_CONFIG"] = str(_tmp / "config.json")

loader = importlib.machinery.SourceFileLoader("cas_dash", str(ROOT / "codex-auto-switch"))
spec = importlib.util.spec_from_loader("cas_dash", loader)
cas = importlib.util.module_from_spec(spec)
loader.exec_module(cas)
cas.log = lambda *a, **k: None
cas.DRY_RUN = False
cas.CC_DB = _tmp / "missing-cc-switch.db"
cas._is_slot_backend = lambda *a, **k: False

PROVIDERS = [("a1", "One"), ("a2", "Two"), ("a3", "Three"),
             ("a4", "Four"), ("a5", "Five"), ("a6", "Six")]
EMAILS = {"a1": "one@example.com", "a2": "two@example.com",
          "a3": "three@example.com", "a4": "four@example.com",
          "a5": "five@example.com", "a6": "six@example.com"}
CURRENT = {"pid": "a1"}
cas.official_providers = lambda: list(PROVIDERS)
cas.account_email = lambda pid, name="": EMAILS.get(pid, name or pid)
cas.account_profile = lambda pid, name="": {
    "email": EMAILS.get(pid, ""), "plan": "plus", "login_at": None, "providers": 1}
cas.current_provider_id = lambda: CURRENT["pid"]

fake_script = _tmp / "fake-relogin.py"
fake_script.write_text("# fake\n", encoding="utf-8")
cas._relogin_script_path = lambda: fake_script
cas._script_schema = lambda script: None
cas._script_config_args = lambda sch, cfg: []

relogin_calls = []
def fake_run_streaming(holder, argv, input_text=None, timeout=1800, env=None, pass_fds=()):
    relogin_calls.append(list(argv))
    holder["lines"] = ["✓ 已重新登录 expired@example.com"]
    holder["stage"] = "✓ 已重新登录 expired@example.com"
    holder["rc"] = 0
    return 0
cas._run_streaming = fake_run_streaming

single_quota_calls = []
def fake_single_quota_worker(holder, provider_id):
    single_quota_calls.append(provider_id)
    holder["result"] = {"id": provider_id, "name": "", "ok": True,
                        "five": 10.0, "seven": 20.0, "resets5": None,
                        "resets7": None, "queried_at": time.time()}
cas._single_quota_worker = fake_single_quota_worker

CFG = Path(os.environ["CODEX_AUTO_SWITCH_CONFIG"])
STATE = Path(os.environ["CODEX_AUTO_SWITCH_STATE_DIR"])
STATE.mkdir(parents=True, exist_ok=True)
now0 = time.time()
# Acct a4 carries an auto-disable mark; a5 is shelved.
BASE_ACCOUNTS = {
    "a4": {"enabled": False, "disabled_reason": "degraded", "disabled_at": now0 - 600},
    "a5": {"shelved": True, "shelved_at": now0 - 1200},
}


def write_cfg(lang="zh", accounts=None, backend="cc-switch"):
    CFG.write_text(json.dumps({
        "language": lang, "quota_cache_ttl_sec": 3600,
        "account_backend": backend,
        "accounts": BASE_ACCOUNTS if accounts is None else accounts,
    }, ensure_ascii=False), encoding="utf-8")
    cas._OVERVIEW_EXT = {
        "ts": time.time(), "thread": None,
        "data": {"moltskin": {"ok": True, "version": "1.0.8"},
                 "deps": {"cc-switch": "5.13.0", "codex": "0.179.0",
                          "herdr": "0.9.5", "bwrap": "0.13.1", "moltskin": True},
                 "sms": {"ok": True, "configured": True,
                         "balance_fen": 928, "price_fen": 109}}}


def mk_row(pid, cur, ok, five, seven, error=None, resets5=None, resets7=None):
    return {"id": pid, "name": pid, "email": EMAILS[pid], "plan": "Plus",
            "login_at": None, "providers": 1, "current": cur, "ok": ok,
            "five": five, "seven": seven, "resets5": resets5, "resets7": resets7,
            "error": error, "queried_at": now0 - 60}


def write_snapshot(results, candidates):
    snap = {"saved_at": time.time(), "valid_until": time.time() + 3600,
            "queried_at_max": time.time() - 60, "candidates": candidates,
            "results": results}
    cas.QUOTA_CACHE_FILE.write_text(json.dumps(snap, ensure_ascii=False), encoding="utf-8")


_mix_r5 = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now0 + 2 * 3600))
_mix_r7 = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now0 + 3 * 86400))
MIXED = [
    mk_row("a1", True, True, 88.0, 40.0, resets5=_mix_r5, resets7=_mix_r7),
    mk_row("a2", False, True, 20.0, 30.0),
    mk_row("a3", False, False, None, None, "Refresh Token 失效或已过期"),
    mk_row("a4", False, True, 10.0, 10.0),
    mk_row("a5", False, True, 5.0, 5.0),
    mk_row("a6", False, True, 30.0, 30.0),
]
HEALTHY = [mk_row("a1", True, True, 10.0, 20.0)]
_future_reset = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(time.time() + 3600))
EXHAUSTED = [
    mk_row("a1", True, True, 100.0, 50.0, resets5=_future_reset),
    mk_row("a2", False, True, 100.0, 50.0, resets5=_future_reset),
]

KEYS = {"KEY_DOWN": 258, "KEY_UP": 259, "KEY_LEFT": 260, "KEY_RIGHT": 261,
        "KEY_HOME": 262, "KEY_BACKSPACE": 263, "KEY_DC": 264, "KEY_NPAGE": 266,
        "KEY_PPAGE": 267, "KEY_END": 360, "KEY_ENTER": 343, "KEY_MOUSE": 341,
        "KEY_RESIZE": 410}


class FakeScr:
    def __init__(self, w, h, script):
        self.W, self.H = w, h
        self._script = list(script)
        self._wait_until = None
        self.cells = [[" "] * w for _ in range(h)]

    def getmaxyx(self):
        return self.H, self.W

    def erase(self):
        self.cells = [[" "] * self.W for _ in range(self.H)]

    def clearok(self, flag=True):
        pass

    def move(self, y, x):
        pass

    def addstr(self, y, x, text, attr=0):
        if y < 0 or y >= self.H:
            return
        col = x
        for ch in str(text):
            if col >= self.W:
                break
            self.cells[y][col] = ch
            cw = 2 if ord(ch) > 0x2E7F else 1
            if cw == 2 and col + 1 < self.W:
                self.cells[y][col + 1] = ""
            col += cw

    def refresh(self):
        SNAPSHOTS.append([list(r) for r in self.cells])

    def timeout(self, ms):
        pass

    def get_wch(self):
        return self.getch()

    def getch(self):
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


SNAPSHOTS = []
fake = types.ModuleType("curses")
for _k, _v in KEYS.items():
    setattr(fake, _k, _v)
fake.ALL_MOUSE_EVENTS = 0
for _nm in ("BUTTON1_CLICKED", "BUTTON1_PRESSED", "BUTTON4_PRESSED", "BUTTON5_PRESSED"):
    setattr(fake, _nm, 0)
fake.COLOR_GREEN, fake.COLOR_RED, fake.COLOR_YELLOW, fake.COLOR_CYAN = 1, 2, 3, 4
fake.A_BOLD, fake.A_DIM, fake.A_REVERSE = 1, 2, 4
fake.error = Exception
fake.use_default_colors = lambda: None
fake.init_pair = lambda pair, fg=None, bg=None: pair << 8
fake.color_pair = lambda n: n << 8
fake.curs_set = lambda n: None
fake.mousemask = lambda m: 0
fake.getmouse = lambda: (0, 0, 0, 0, 0)
sys.modules["curses"] = fake


class _TTYProxy:
    def __init__(self, real):
        self._real = real

    def isatty(self):
        return True

    def __getattr__(self, name):
        return getattr(self._real, name)


def run_session(w, h, script):
    """Run one TUI session; returns the last rendered frame's text rows."""
    SNAPSHOTS.clear()
    scr = FakeScr(w, h, script)
    fake.wrapper = lambda fn, _scr=scr: fn(_scr)
    real_out, real_in = sys.stdout, sys.stdin
    sys.stdout = _TTYProxy(real_out)
    sys.stdin = _TTYProxy(real_in)
    try:
        rc = cas.run_tui()
    finally:
        sys.stdout, sys.stdin = real_out, real_in
    assert rc == 0, rc
    assert SNAPSHOTS, "no TUI frame captured"
    frame = SNAPSHOTS[-1]
    return ["".join(row).rstrip() for row in frame]


def find_row(rows, needle):
    for i, r in enumerate(rows):
        if needle in r:
            return i, r
    raise AssertionError(f"row containing {needle!r} not found in:\n" + "\n".join(rows))


# ---- 1. mixed pool: dashboard, removed Actions tab, removed unflag key ----
write_cfg("zh")
write_snapshot(MIXED, ["a2", "a6"])
rows = run_session(150, 28, [("WAIT", 0.35), (ord("q"), 0.0)])
header = rows[0]
assert "账号" in header and "设置" in header, header
assert "操作" not in header, header
# dashboard rows sit right under the tab bar: title / status / usage / advice / ops / env
title_row, status_row, adv_row = rows[2], rows[3], rows[5]
check_row, env_row = rows[6], rows[7]
assert "总览" in title_row, title_row
for piece in ("可用 3/6", "废号数 1/2（本周/总；失效 1·降智停用 1）",
              "加号数 0/6（本周/总）", "静置 1"):
    assert piece in status_row, (piece, status_row)
usage_row = rows[4]
assert "使用/恢复比" in usage_row and "5h" in usage_row and "周" in usage_row, usage_row
assert "×" in usage_row and "░" not in usage_row, usage_row
assert "建议切换到 two@example.com" in adv_row, adv_row
assert "当前 5h 剩 12%" in adv_row and "对方 80%" in adv_row, adv_row
assert "1 个账号登录失效" in adv_row and "G 全部" in adv_row, adv_row
assert "操作" in check_row and "方式 音频→指纹+连接→能力" in check_row, check_row
assert re.search(r"降智检测 \d{2}-\d{2}", check_row), check_row
assert re.search(r"账号管理 \d{2}-\d{2}", check_row), check_row
assert "环境隔离 无（CC Switch）·对话共享" in check_row, check_row
assert "接码 ¥9.28" in check_row, check_row
assert "codex-auto-switch" not in check_row, check_row
assert "环境" in env_row, env_row
assert re.search(r"codex-auto-switch v\d+\.\d+\.\d+·\d{2}-\d{2}", env_row), env_row
assert "cc-switch 5.13.0" in env_row and "codex 0.179.0" in env_row, env_row
assert "续跑(herdr) 0.9.5" in env_row and "浏览器(Moltskin) 1.0.8" in env_row, env_row
assert "bwrap" not in env_row and "接码" not in env_row, env_row
_, sec_row = find_row(rows, "下选 two@example.com")
assert "账号" in sec_row, sec_row
keybar = rows[-1]
assert "a 新增" in keybar and "g/G 重登录" in keybar, keybar
assert "G 全部重登" not in keybar, keybar
assert "取消标记" not in keybar and " u " not in keybar, keybar

# ---- 2. `u` no longer unflags the selected marked account ----------------
write_snapshot(MIXED, ["a2", "a6"])
rows = run_session(100, 24, [("WAIT", 0.25),
                             (KEYS["KEY_DOWN"], 0.0), (KEYS["KEY_DOWN"], 0.0),
                             (KEYS["KEY_DOWN"], 0.0), (ord("u"), 0.05),
                             ("WAIT", 0.1), (ord("q"), 0.0)])
_, focus_row = find_row(rows, "four@example.com")
assert focus_row.startswith("▌"), focus_row
cfg_after = json.loads(CFG.read_text(encoding="utf-8"))
a4 = cfg_after["accounts"]["a4"]
assert a4.get("enabled") is False and a4.get("disabled_reason") == "degraded", a4
assert "已启用" not in "\n".join(rows), "\n".join(rows[-4:])

# ---- 3. Settings tab hosts account-ops + system/service rows -------------
write_cfg("zh")
rows = run_session(110, 34, [("WAIT", 0.3), (ord("4"), 0.05), ("WAIT", 0.1),
                             (KEYS["KEY_END"], 0.05), ("WAIT", 0.15),
                             (ord("q"), 0.0)])
header = rows[0]
assert "账号" in header and "设置" in header and "操作" not in header, header
text = "\n".join(rows)
for piece in ("账号维护", "账号脚本", "系统与服务", "服务启停", "自启动方案",
              "检查更新", "配置路径"):
    assert piece in text, (piece, text)
assert "fake-relogin.py" in text, text
# an unbound digit keeps Settings open
rows = run_session(110, 24, [("WAIT", 0.3), (ord("4"), 0.05), ("WAIT", 0.05),
                             (ord("5"), 0.05), ("WAIT", 0.1), (ord("q"), 0.0)])
assert "系统与服务" in "\n".join(rows) or "切号与续跑" in "\n".join(rows), rows[0]

# ---- 4. Narrow + English dashboard rendering ------------------------------
write_snapshot(MIXED, ["a2", "a6"])
rows = run_session(80, 24, [("WAIT", 0.35), (ord("q"), 0.0)])
assert "使用/恢复比" in rows[4] and "░" not in rows[4], rows[4]
adv_row = rows[5]
assert "建议切换到 two@example.com" in adv_row, adv_row
assert "…" not in adv_row, adv_row  # width-aware packing, no clipped half-phrase
assert "操作" in rows[6] and "指纹+连接" in rows[6], rows[6]
assert "环境" in rows[7] and "codex-auto-switch v" in rows[7], rows[7]

write_cfg("en")
rows = run_session(150, 28, [("WAIT", 0.35), (ord("q"), 0.0)])
assert "status" in rows[3] and "avail 3/6" in rows[3], rows[3]
assert "dead 1/2 (week/total; expired 1·auto-off 1)" in rows[3], rows[3]
assert "added 0/6 (week/total)" in rows[3], rows[3]
assert "Switch to two@example.com" in rows[5], rows[5]
assert "ops" in rows[6] and "method" in rows[6], rows[6]
assert "Audio→Fingerprint+Link→Capability" in rows[6], rows[6]
assert re.search(r"degrade \d{2}-\d{2}", rows[6]), rows[6]
assert re.search(r"account mgmt \d{2}-\d{2}", rows[6]), rows[6]
assert "isolation none (CC Switch)·sessions shared" in rows[6], rows[6]
assert "SMS ¥9.28" in rows[6], rows[6]
assert "browser(Moltskin) 1.0.8" in rows[7], rows[7]
assert "cc-switch 5.13.0" in rows[7] and "resume(herdr) 0.9.5" in rows[7], rows[7]

rows = run_session(150, 28, [("WAIT", 0.35), (ord("q"), 0.0)])
assert re.search(r"codex-auto-switch v\d+\.\d+\.\d+·\d{2}-\d{2}", rows[7]), rows[7]


# ---- 5. healthy and exhausted pool advice ---------------------------------
write_cfg("zh")
write_snapshot(HEALTHY, [])
rows = run_session(100, 24, [("WAIT", 0.35), (ord("q"), 0.0)])
assert "总览" in rows[2] and "可用 1/1" in rows[3], rows[3]
assert "当前账号可用，无需操作" in rows[5], rows[5]

write_snapshot(EXHAUSTED, [])
rows = run_session(100, 24, [("WAIT", 0.35), (ord("q"), 0.0)])
assert "可用 0/2" in rows[3], rows[3]
assert "池内暂无可用账号" in rows[5] and "恢复" in rows[5], rows[5]

# ---- 5b. overview detection row: script update date + method label ---------
for layers, zh, en in (
    (["audio", "latency", "fingerprint", "capability"],
     "音频→指纹+连接→能力", "Audio→Fingerprint+Link→Capability"),
    (["latency"], "连接(探针)", "Link(probe)"),
    (["audio", "latency"], "音频→连接(探针)", "Audio→Link(probe)"),
    (["fingerprint", "capability"], "指纹→能力", "Fingerprint→Capability"),
):
    cfg_t = {"degrade_check_layers": layers}
    assert cas._degrade_method_text(cfg_t, True) == zh, (layers, cas._degrade_method_text(cfg_t, True))
    assert cas._degrade_method_text(cfg_t, False) == en, (layers, cas._degrade_method_text(cfg_t, False))
_fake_dg = _tmp / "fake-degrade.py"
_fake_dg.write_text("# fake\n", encoding="utf-8")
_t = time.mktime((2026, 12, 1, 12, 0, 0, 0, 0, -1))
os.utime(_fake_dg, (_t, _t))
assert cas._degrade_script_update_date(_fake_dg) == "12-01"
assert cas._degrade_script_update_date(_tmp / "missing-degrade.py") is None
assert re.fullmatch(r"v\d+\.\d+\.\d+·\d{2}-\d{2}", cas._app_version_label())
assert cas._isolation_overview_method({
    "account_backend": "cc-switch", "language": "zh"}) == "无（CC Switch）"
assert cas._isolation_overview_method({
    "account_backend": "cc-switch", "language": "en"}) == "none (CC Switch)"
_orig_slot_backend = cas._is_slot_backend
cas._is_slot_backend = lambda cfg=None: (cfg or {}).get("account_backend") == "slot"
try:
    assert cas._isolation_overview_method({
        "account_backend": "slot", "language": "zh",
        "slot_proxy_mode_default": "shared"}) == "bwrap/共享出口"
    assert cas._isolation_overview_method({
        "account_backend": "slot", "language": "en",
        "slot_proxy_mode_default": "direct"}) == "bwrap/direct"
finally:
    cas._is_slot_backend = _orig_slot_backend

# ---- 6. `G` re-logs in all expired accounts; no-op message when none ------
write_cfg("zh")
write_snapshot(MIXED, ["a2", "a6"])
relogin_calls.clear()
rows = run_session(100, 24, [("WAIT", 0.3), (ord("G"), 0.05),
                             ("WAIT", 0.35), (ord("q"), 0.0)])
assert len(relogin_calls) == 1, relogin_calls
argv = relogin_calls[0]
assert "--auto" in argv and "--all" in argv and "--account" not in argv, argv
write_snapshot(HEALTHY, [])
relogin_calls.clear()
rows = run_session(100, 24, [("WAIT", 0.3), (ord("G"), 0.05),
                             ("WAIT", 0.15), (ord("q"), 0.0)])
assert not relogin_calls, relogin_calls
assert "没有失效账号" in "\n".join(rows), "\n".join(rows[-4:])

print("ALL TUI ADVICE DASHBOARD TESTS PASSED")
