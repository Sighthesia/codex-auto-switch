"""Regression tests for re-login of slot-isolated accounts.

Bug: the TUI account-ops action passes only an account email to the re-login
worker. In slot backend the helper's --account path searches the CC Switch
OAuth store (which has no slot accounts) and fails with "找不到账号". Fixes:
  * main tool resolves the email to a slot id and passes --slot;
  * helper --account falls back to slot lookup when the email is not in the
    OAuth store.
"""
import importlib.machinery
import importlib.util
import json
import os
import tempfile
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_tmp = Path(tempfile.mkdtemp(prefix="cas-slot-relogin-test-"))
os.environ["CODEX_AUTO_SWITCH_STATE_DIR"] = str(_tmp / "state")
os.environ["CODEX_AUTO_SWITCH_CONFIG"] = str(_tmp / "config.json")
os.environ["CODEX_SLOTS_DIR"] = str(_tmp / "slots")


def _load(name, path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


helper = _load("relogin_slot_relogin", ROOT / "tools" / "relogin-moltskin.py")
cas = _load("cas_slot_relogin", ROOT / "codex-auto-switch")
cas.log = lambda *a, **k: None
cas.DRY_RUN = False

SLOTS = Path(os.environ["CODEX_SLOTS_DIR"])
SLOPS_EMAIL = "slops.foxfire_4q+3uqm8w38w@icloud.com"
SLOPS_ID = "6d5eb73b-8037-452a-95ba-f5f3ce14ad35"
slot_dir = SLOTS / "slot-13"
(slot_dir / "codex-home").mkdir(parents=True, exist_ok=True)
(slot_dir / "slot.json").write_text(json.dumps({
    "schema_version": 1, "slot_id": "slot-13", "label": "slot-13",
    "account_email": SLOPS_EMAIL, "account_id": SLOPS_ID,
    "moltskin_profile_id": "pf_slops", "proxy_mode": "shared",
    "enabled": True,
}, ensure_ascii=False), encoding="utf-8")
(slot_dir / "codex-home" / "auth.json").write_text(json.dumps({
    "OPENAI_API_KEY": None, "auth_mode": "chatgpt",
    "last_refresh": "2026-12-21T09:05:19Z",
    "tokens": {"access_token": "AT", "refresh_token": "RT", "id_token": "IT",
               "account_id": SLOPS_ID},
}, ensure_ascii=False), encoding="utf-8")
SLOTS.joinpath("slots.json").write_text(json.dumps({
    "schema_version": 1, "active_slot": "slot-13",
    "slots": ["slot-13"],
}, ensure_ascii=False), encoding="utf-8")

cfg_path = Path(os.environ["CODEX_AUTO_SWITCH_CONFIG"])
cfg_path.write_text(json.dumps({"account_backend": "slot", "accounts": {}},
                               ensure_ascii=False), encoding="utf-8")

# ---- 1. main tool: _relogin_worker resolves email -> slot in slot backend --
seen = []
orig_stream = cas._run_streaming
cas._run_streaming = lambda holder, argv, **k: (seen.append(list(argv)), 0)[1]
try:
    cas._relogin_worker({}, "fake-relogin.py", SLOPS_EMAIL, [], None)
    argv = seen[-1]
    assert "--slot" in argv and argv[argv.index("--slot") + 1] == "slot-13", argv
    assert "--auto" in argv and "--account" not in argv, argv
    # non-slot email with no matching slot keeps the legacy --account path
    cfg_path.write_text(json.dumps({"account_backend": "cc-switch", "accounts": {}},
                                   ensure_ascii=False), encoding="utf-8")
    cas._relogin_worker({}, "fake-relogin.py", "two@example.com", [], None)
    argv = seen[-1]
    assert "--slot" not in argv and "--account" in argv, argv
finally:
    cas._run_streaming = orig_stream
    cfg_path.write_text(json.dumps({"account_backend": "slot", "accounts": {}},
                                   ensure_ascii=False), encoding="utf-8")

# ---- 2. main tool: slot id passed explicitly is preserved ----------------
seen.clear()
cas._run_streaming = lambda holder, argv, **k: (seen.append(list(argv)), 0)[1]
try:
    cas._relogin_worker({}, "fake-relogin.py", SLOPS_EMAIL, [], "slot-13")
    argv = seen[-1]
    assert argv[argv.index("--slot") + 1] == "slot-13", argv
finally:
    cas._run_streaming = orig_stream

# ---- 3. helper: --account with slot-only email routes to slot_relogin_one --
helper.CONFIG_FILE = Path(os.environ["CODEX_AUTO_SWITCH_CONFIG"])
helper.DEFAULT_OAUTH = _tmp / "oauth.json"
# OAuth store exists but does not contain the slops account (only unrelated)
helper.DEFAULT_OAUTH.write_text(json.dumps({"accounts": {
    "aaa": {"email": "unrelated@example.com", "chatgpt_account_id": "x"},
}}, ensure_ascii=False), encoding="utf-8")

routed = []
def fake_slot_relogin(args, slot_id, email_override=""):
    routed.append(slot_id)
    return True


def fake_slot_for_selector(selector):
    if str(selector or "").lower() == SLOPS_EMAIL.lower():
        return ("slot-13", {"account_email": SLOPS_EMAIL})
    return None


orig = (helper.slot_relogin_one, helper._slot_for_selector)
helper.slot_relogin_one = fake_slot_relogin
helper._slot_for_selector = fake_slot_for_selector
try:
    rc = helper.main(["--account", SLOPS_EMAIL, "--auto",
                      "--oauth-store", str(helper.DEFAULT_OAUTH)])
    assert rc == 0, rc
    assert routed == ["slot-13"], routed
finally:
    helper.slot_relogin_one, helper._slot_for_selector = orig

# ---- 4. helper: unknown email still raises 找不到账号 -----------------------
try:
    helper.main(["--account", "nobody@example.com", "--auto",
                 "--oauth-store", str(helper.DEFAULT_OAUTH)])
    raise AssertionError("expected ReloginError for unknown account")
except helper.ReloginError as e:
    assert "找不到账号" in str(e), str(e)

print("ALL SLOT RELOGIN TESTS PASSED")
