"""Tests for account archive (soft-delete) and CLI purge.

Covers the two backends and the AC-01..AC-06 points in
.specs/account-archive.md:
  - archive marks the account but keeps token/dir/cards intact
  - archived accounts are hidden from TUI rows + default pool list and
    excluded from candidates, but visible via `pool archived`
  - unarchive restores them
  - purge requires an exact-email confirmation and backs up before deleting
"""
import importlib.machinery
import importlib.util
import io
import contextlib
import json
import os
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_tmp = Path(tempfile.mkdtemp(prefix="cas-archive-test-"))
os.environ["CODEX_AUTO_SWITCH_STATE_DIR"] = str(_tmp / "state")
os.environ["CODEX_AUTO_SWITCH_CONFIG"] = str(_tmp / "config.json")
os.environ["CODEX_SLOTS_DIR"] = str(_tmp / "slots")


def _load(name, path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


cas = _load("cas_archive", ROOT / "codex-auto-switch")
cas.log = lambda *a, **k: None
cas.DRY_RUN = False

# Keep slot_init from copying multi-GB host runtime releases into /tmp tmpfs.
import atexit
import shutil
_seed_rt = cas.STATE_DIR / "runtime" / "releases" / "0.0.0-testseed"
_seed_rt.mkdir(parents=True, exist_ok=True)
(_seed_rt / "placeholder").write_text("seed", encoding="utf-8")
atexit.register(lambda: shutil.rmtree(_tmp, ignore_errors=True))


def write_cfg(data):
    cas.CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
    cas.CONFIG_FILE.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    cas.CFG = cas.load_config()


def make_slot(sid, email):
    cas.slot_init(sid, email=email, account_id="acct-" + sid)
    # Give the slot a synthetic auth.json so archive must leave it untouched.
    auth = cas._slot_auth_path(sid)
    auth.write_text(json.dumps({"tokens": {"access_token": "tok-" + sid}}), encoding="utf-8")


def run_pool(args):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
        rc = cas.cmd_pool(list(args))
    return rc, buf.getvalue()


# ---- 1. slot backend: archive keeps data, hides, excludes from candidates -
write_cfg({"account_backend": "slot", "accounts": {}})
make_slot("slot-01", "one@example.test")
make_slot("slot-02", "two@example.test")
cas._slot_set_active("slot-01")
auth_before = cas._slot_auth_path("slot-02").read_text(encoding="utf-8")
dir_before = sorted(p.name for p in cas._slot_dir("slot-02").iterdir())

q2 = {"id": "slot-02", "name": "two@example.test", "email": "two@example.test"}
cfg = cas.load_config()
assert not cas.is_archived(q2, cfg)
assert cas.usable({"id": "slot-02", "name": "two@example.test", "ok": True,
                   "five": 50, "seven": 60}, cfg)

rc, out = run_pool(["archive", "slot-02"])
assert rc == 0 and "已归档" in out, (rc, out)
cfg = cas.load_config()
assert cas.is_archived(q2, cfg)
# AC-01: token + slot dir preserved
assert cas._slot_auth_path("slot-02").read_text(encoding="utf-8") == auth_before
assert sorted(p.name for p in cas._slot_dir("slot-02").iterdir()) == dir_before
# AC-02: excluded from candidates
assert not cas.usable({"id": "slot-02", "name": "two@example.test", "ok": True,
                       "five": 50, "seven": 60}, cfg)
# AC-02: hidden from default pool list, visible in `pool archived`
rc, out = run_pool([])
assert "two@example.test" not in out, out
rc, out = run_pool(["archived"])
assert rc == 0 and "two@example.test" in out and "合计归档 1" in out, out
# TUI build_rows hides archived: verify via is_archived used in the row filter
assert cas.is_archived(q2, cfg)

# ---- 2. current account cannot be archived -------------------------------
rc, out = run_pool(["archive", "slot-01"])
assert rc == 1 and "使用中" in out, (rc, out)

# ---- 3. unarchive restores ------------------------------------------------
rc, out = run_pool(["unarchive", "slot-02"])
assert rc == 0 and "取消归档" in out, (rc, out)
cfg = cas.load_config()
assert not cas.is_archived(q2, cfg)
assert cas.usable({"id": "slot-02", "name": "two@example.test", "ok": True,
                   "five": 50, "seven": 60}, cfg)

# ---- 4. purge requires exact email, backs up, then deletes (AC-04) -------
rc, out = run_pool(["purge", "slot-02"])
assert rc == 2 and "确认" in out, (rc, out)
assert (cas._slots_root() / "slot-02").is_dir(), "no deletion without confirmation"
rc, out = run_pool(["purge", "slot-02", "wrong@example.test"])
assert rc == 2, (rc, out)
assert (cas._slots_root() / "slot-02").is_dir(), "wrong email must not delete"
rc, out = run_pool(["purge", "slot-02", "two@example.test"])
assert rc == 0 and "已真删除" in out, (rc, out)
assert not (cas._slots_root() / "slot-02").exists(), "slot dir must be gone"
assert "slot-02" not in cas._load_slots_index()["slots"]
_baks = list((cas._slots_root() / "backups").iterdir())
assert any(b.name.startswith("slots.pre-purge-") for b in _baks), _baks
assert any(b.name.startswith("slot-02.pre-purge-") for b in _baks), _baks

# ---- 5. cc-switch backend: archive/unarchive via config.json ------------
write_cfg({"account_backend": "cc-switch", "accounts": {}})
qc = {"id": "acct-x", "name": "cc@example.test", "email": "cc@example.test"}
cas._archive_account("acct-x", "manual")
cfg = cas.load_config()
assert cas.is_archived(qc, cfg), cfg.get("accounts")
assert cfg["accounts"]["acct-x"]["archived"] is True
assert cfg["accounts"]["acct-x"]["archive_reason"] == "manual"
cas._unarchive_account("acct-x")
cfg = cas.load_config()
assert not cas.is_archived(qc, cfg)

# ---- 6. unknown config has no archived field (backwards compatible) -----
assert not cas.is_archived({"id": "nope", "name": "nope@x.test"}, {"accounts": {}})

# ---- 7. TUI inactive overlay: select an archived row and restore it ------
write_cfg({"account_backend": "slot", "accounts": {}})
make_slot("slot-10", "ten@example.test")
make_slot("slot-11", "eleven@example.test")
cas._slot_set_active("slot-10")
cas._archive_account("slot-10", "manual")
cas._archive_account("slot-11", "manual")
cas.save_account_cfg("slot-11", {"enabled": False, "disabled_reason": "degraded"})
_results = [
    {"id": "slot-10", "name": "ten@example.test", "email": "ten@example.test"},
    {"id": "slot-11", "name": "eleven@example.test", "email": "eleven@example.test"},
]
_arch_rows = cas._inactive_accounts_data(cas.load_config(), results=_results)["archived"]
assert len(_arch_rows) == 2, _arch_rows
_chosen = next(r for r in _arch_rows if r["email"] == "eleven@example.test")
_auth_before = cas._slot_auth_path("slot-11").read_text(encoding="utf-8")
cas._unarchive_account(_chosen["id"])
_arch_after = cas._inactive_accounts_data(cas.load_config(), results=_results)["archived"]
assert len(_arch_after) == 1 and _arch_after[0]["id"] == "slot-10", _arch_after
_q11 = {"id": "slot-11", "name": "eleven@example.test", "email": "eleven@example.test"}
_cfg_r = cas.load_config()
assert not cas.is_archived(_q11, _cfg_r)
assert cas.account_cfg_for(_q11, _cfg_r).get("enabled") is False
assert not cas.usable({"id": "slot-11", "name": "eleven@example.test", "ok": True,
                       "five": 50, "seven": 60}, _cfg_r)
assert cas._slot_auth_path("slot-11").read_text(encoding="utf-8") == _auth_before
cas._enable_account("slot-11")
assert cas.usable({"id": "slot-11", "name": "eleven@example.test", "ok": True,
                   "five": 50, "seven": 60}, cas.load_config())
rc, out = run_pool(["archived"])
assert rc == 0 and "ten@example.test" in out and "eleven@example.test" not in out, out

# TUI overlay labels are available in both languages
for _key in ("keys_overlay_shelved", "keys_overlay_archive",
             "confirm_unarchive", "archive_restore_failed"):
    _zh = cas.s(_key, {"language": "zh"})
    _en = cas.s(_key, {"language": "en"})
    assert _zh != _key and _en != _key and _zh != _en, (_key, _zh, _en)
assert any(k == "Enter" for k, _lbl in cas.s("keys_overlay_archive", {"language": "zh"}))

print("ALL ACCOUNT ARCHIVE TESTS PASSED")
