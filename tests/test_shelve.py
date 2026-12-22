"""Tests for shelved accounts: candidate exclusion, state label, CLI shelve/unshelve."""
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_tmp = tempfile.mkdtemp(prefix="cas-shelve-test-")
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
cas.official_providers = lambda: list(PROVIDERS)
cas.account_email = lambda pid, name="": EMAILS.get(pid, name or pid)
cas.account_profile = lambda pid, name="": {
    "email": EMAILS.get(pid, ""), "plan": "plus", "login_at": None, "providers": 1}
cas.current_provider_id = lambda: "acct-1"


def write_config(data):
    cas.CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
    cas.CONFIG_FILE.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def merged(pid, name):
    return cas.account_cfg_for({"id": pid, "name": name}, cas.load_config())


# ---- 1. shelved accounts are never usable candidates --------------------
q_ok = {"id": "acct-2", "name": "two", "ok": True, "five": 10.0, "seven": 10.0,
        "resets5": None, "resets7": None}
assert cas.usable(q_ok, {"accounts": {}}) is True
assert cas.usable(q_ok, {"accounts": {"acct-2": {"shelved": True}}}) is False

# ---- 2. frozen snap state is st_shelved (even when token-dead) ----------
cfg_sh = {"accounts": {"acct-2": {"shelved": True, "shelved_at": 123.0}}}
assert cas._snap_state_key(dict(q_ok, current=True), cfg_sh, set()) == "st_shelved"
q_dead = dict(q_ok, ok=False, five=None, seven=None, error="Refresh Token 失效或已过期")
assert cas._snap_state_key(q_dead, cfg_sh, set()) == "st_shelved"

# ---- 3. pool shelve: refuses current, marks + helper on success ---------
write_config({"language": "zh", "accounts": {}})
fake_script = os.path.join(_tmp, "fake-relogin.py")
cas._relogin_script_path = lambda: fake_script
cas._script_schema = lambda script: None
cas._script_config_args = lambda sch, cfg: []

calls = []


class _R:
    def __init__(self, rc):
        self.returncode = rc


orig_run = cas.subprocess.run
try:
    assert cas.cmd_pool(["shelve", "acct-1"]) == 1  # current account: refuse
    assert not merged("acct-1", "one").get("shelved")

    cas.subprocess.run = lambda argv, **k: (calls.append(list(argv)), _R(0))[1]
    assert cas.cmd_pool(["shelve", "two@example.com"]) == 0
    assert calls and "--shelve" in calls[-1] and "two@example.com" in calls[-1], calls
    entry = merged("acct-2", "two")
    assert entry.get("shelved") is True and isinstance(entry.get("shelved_at"), (int, float)), entry

    # already shelved: idempotent, helper not called again
    n_calls = len(calls)
    assert cas.cmd_pool(["shelve", "two@example.com"]) == 0
    assert len(calls) == n_calls

    # helper failure rolls the mark back
    cas.subprocess.run = lambda argv, **k: _R(3)
    assert cas.cmd_pool(["shelve", "acct-1"]) == 1  # still refused (current)
    write_config({"language": "zh", "accounts": {}})
    assert cas.cmd_pool(["shelve", "two@example.com"]) == 1
    assert not merged("acct-2", "two").get("shelved"), merged("acct-2", "two")

    # ---- 4. pool unshelve: re-login success clears shelve, keeps the mark --
    write_config({"language": "zh",
                  "accounts": {"acct-2": {"shelved": True, "shelved_at": 100.0,
                                          "enabled": False,
                                          "disabled_reason": "capacity",
                                          "disabled_at": 90.0}}})
    cas.subprocess.run = lambda argv, **k: (calls.append(list(argv)), _R(0))[1]
    assert cas.cmd_pool(["unshelve", "two@example.com"]) == 0
    assert "--auto" in calls[-1] and "--account" in calls[-1], calls[-1]
    entry = merged("acct-2", "two")
    assert entry.get("enabled", True) is True and not entry.get("shelved"), entry
    assert entry.get("disabled_reason") == "capacity", entry
    assert entry.get("disabled_at") == 90.0, entry

    # unshelve failure keeps the shelve
    write_config({"language": "zh",
                  "accounts": {"acct-2": {"shelved": True, "shelved_at": 100.0}}})
    cas.subprocess.run = lambda argv, **k: _R(1)
    assert cas.cmd_pool(["unshelve", "two@example.com"]) == 1
    assert merged("acct-2", "two").get("shelved") is True
finally:
    cas.subprocess.run = orig_run

# ---- 5. status renders 静置 for a shelved (token-dead) row ---------------
write_config({"language": "zh",
              "accounts": {"acct-2": {"shelved": True, "shelved_at": 100.0}}})
row = {"id": "acct-2", "name": "two", "email": "two@example.com", "ok": False,
       "five": None, "seven": None, "resets5": None, "resets7": None,
       "error": "Refresh Token 失效或已过期", "queried_at": time.time(),
       "current": False, "snap_state": "st_shelved",
       "resets5_rel_sec": None, "resets7_rel_sec": None}
cas.scan_candidates_cached = lambda cfg, force=False: ([dict(row)], [], False)
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    cas.print_status(cas.load_config())
out = buf.getvalue()
assert "静置" in out, out

# ---- 6. pool list shows the shelved mark --------------------------------
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    assert cas.cmd_pool([]) == 0
assert "静置" in buf.getvalue(), buf.getvalue()

# ---- 7. detail data/rows surface the shelved state -----------------------
_dd = cas._account_detail_data(row, cas.load_config())
assert _dd["state_key"] == "st_shelved" and _dd["shelved"] is True, _dd
_rows = cas._account_detail_rows(_dd, cas.load_config())
assert any(r.get("kind") == "kv" and r.get("label") == "静置" for r in _rows), _rows

print("ALL SHELVE TESTS PASSED")
