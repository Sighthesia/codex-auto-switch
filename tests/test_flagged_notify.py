"""Tests: per-account flagged notifications + frozen state of flagged rows.

Regression coverage for 2026-12-18: the current account hit capacity
minutes after another account had been flagged, its status snapshot still
froze it as 当前·可用, and the shared 30-minute notification throttle
silently swallowed the new account's notification.
"""
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_tmp = tempfile.mkdtemp(prefix="cas-flagged-notify-test-")
os.environ["CODEX_AUTO_SWITCH_STATE_DIR"] = os.path.join(_tmp, "state")
os.environ["CODEX_AUTO_SWITCH_CONFIG"] = os.path.join(_tmp, "config.json")

loader = importlib.machinery.SourceFileLoader("cas", os.path.join(ROOT, "codex-auto-switch"))
spec = importlib.util.spec_from_loader("cas", loader)
cas = importlib.util.module_from_spec(spec)
loader.exec_module(cas)
cas.log = lambda *a, **k: None
cas.DRY_RUN = False

PROVIDERS = [("acct-1", "one"), ("acct-2", "two")]
EMAILS = {"acct-1": "one@example.com", "acct-2": "two@example.com"}
CUR = {"pid": "acct-1"}
cas.official_providers = lambda: list(PROVIDERS)
cas.account_email = lambda pid, name="": EMAILS.get(pid, name or pid)
cas.account_profile = lambda pid, name="": {
    "email": EMAILS.get(pid, ""), "plan": "plus", "login_at": None, "providers": 1}
cas.current_provider_id = lambda: CUR["pid"]
cas.save_state = lambda st: None
cas._resume_dispatch = lambda affected, cfg_: ([], [])
cas._auto_disable_account = lambda pid, reason, cfg=None: True
cas._switch_guard_tripped = lambda st, cfg: False
cas._smart_select_candidates = lambda st, cfg, exclude=None: ([], [])


def _mark_flagged(st, pid):
    st.setdefault("flagged_accounts", {})[pid] = time.time()


cas._mark_flagged = _mark_flagged

notified = []


def fake_notify(title, body, urgency="normal", category=None, cfg=None):
    notified.append((title, body))
    return True


cas.notify = fake_notify

cfg_path = cas.CONFIG_FILE
cfg_path.parent.mkdir(parents=True, exist_ok=True)

CFG = {"auto_switch": True, "auto_switch_on_capacity": True,
       "quota_refresh_mode": "smart", "language": "zh"}

# ---- 1. a second flagged account still notifies within the throttle ----
st = {}
CUR["pid"] = "acct-1"
assert cas.handle_flagged(st, {}, dict(CFG), reason="capacity") is False
assert len(notified) == 1, notified
assert "one@example.com" in notified[0][1]
assert f"last_flagged_warn:acct-1" in st, sorted(st)

CUR["pid"] = "acct-2"
assert cas.handle_flagged(st, {}, dict(CFG), reason="capacity") is False
assert len(notified) == 2, notified  # was silently suppressed before the fix
assert "two@example.com" in notified[1][1]
assert f"last_flagged_warn:acct-2" in st, sorted(st)

# same account again inside 30 minutes: still throttled
assert cas.handle_flagged(st, {}, dict(CFG), reason="capacity") is False
assert len(notified) == 2, notified

# ---- 2. frozen snapshot state for a marked current account -------------
cfg_marked = {"accounts": {"acct-1": {"enabled": False,
                                       "disabled_reason": "capacity",
                                       "disabled_at": 123.0}}}
q_cur = {"id": "acct-1", "name": "one", "ok": True, "current": True,
         "five": 1.0, "seven": 1.0}
assert cas._snap_state_key(q_cur, cfg_marked, set()) == "st_disabled_mark"
cfg_plain_disabled = {"accounts": {"acct-1": {"enabled": False}}}
assert cas._snap_state_key(q_cur, cfg_plain_disabled, set()) == "st_disabled"

# ---- 3. print_status refreshes annotations changed during the scan -----
cfg_path.write_text(json.dumps(
    {"language": "zh",
     "accounts": {"acct-1": {"enabled": False, "disabled_reason": "capacity",
                             "disabled_at": 123.0}}}, ensure_ascii=False),
    encoding="utf-8")
row = {"id": "acct-1", "name": "one", "email": "one@example.com", "ok": True,
       "five": 10.0, "seven": 20.0, "resets5": None, "resets7": None,
       "queried_at": time.time(), "current": True, "snap_state": "st_current",
       "resets5_rel_sec": None, "resets7_rel_sec": None}
cas.scan_candidates_cached = lambda cfg, force=False: ([dict(row)], [], False)
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    cas.print_status({"language": "zh"})  # stale cfg: no accounts at all
out = buf.getvalue()
assert "已停用·capacity标记" in out, out
assert "当前·可用" not in out, out

# ---- 4. snapshot save re-freezes snap_state against on-disk accounts ---
cas.QUOTA_CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
save_row = dict(row)
cas._save_quota_snapshot([save_row], [], cfg={})
saved = json.loads(cas.QUOTA_CACHE_FILE.read_text(encoding="utf-8"))
saved_row = saved["results"][0]
assert saved_row["snap_state"] == "st_disabled_mark", saved_row

# ---- 5. notification reason is visible before the 45-col clipping ----
notified.clear()
CUR["pid"] = "acct-2"
st2 = {}
cas_official = cas.official_providers
cas.official_providers = lambda: list(PROVIDERS)
_cfg_deg = {"auto_switch": True, "auto_switch_on_degraded": False, "language": "zh"}
assert cas.handle_flagged(st2, {}, dict(_cfg_deg), reason="degraded") is False
assert len(notified) == 1, notified
title, body = notified[0]
compact = cas._notify_compact_body(body)
assert title == "Codex 账号判降智并停用", title
assert compact.splitlines()[0].startswith("降智检测判降智："), compact
assert "降智" in compact.splitlines()[0], compact
assert "已被标记（降" not in compact, compact

notified.clear()
st3 = {}
assert cas.handle_flagged(st3, {}, dict(_cfg_deg, auto_switch_on_degraded=True),
                          reason="degraded") is False
assert len(notified) == 1
assert notified[0][0] == "Codex 账号判降智并停用，暂无可用账号", notified[0][0]
assert cas._notify_compact_body(notified[0][1]).startswith("降智检测判降智：")

assert cas._degrade_reason_short(
    ["音频层 gpt-6.3-astra: input_audio 被拒绝（不支持音频输入）—— 该模型实际被路由到 "
     "不支持音频的 luna 池, 判降智 [{...}]"]) == "音频输入被拒绝（路由到 luna 池）"
assert cas._degrade_reason_short(
    ["Selected model is at capacity / 过载"]) == "at capacity / 过载"
assert cas._degrade_reason_short(
    ["指纹 gpt-6.3-astra: prediction=gpt-5.6-luna —— 降智证据",
     "能力层: 与 luna 同题同错 —— 与指纹互相印证"]) == "指纹判 luna（能力同错印证）"

print("ALL FLAGGED NOTIFY TESTS PASSED")
