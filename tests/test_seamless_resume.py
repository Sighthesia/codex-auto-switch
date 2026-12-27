"""Seamless `codex resume` across official-slot and relay-pause modes."""
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_tmp = Path(tempfile.mkdtemp(prefix="cas-resume-test-"))
os.environ["HOME"] = str(_tmp / "home")
os.environ["CODEX_AUTO_SWITCH_STATE_DIR"] = str(_tmp / "state")
os.environ["CODEX_AUTO_SWITCH_CONFIG"] = str(_tmp / "config.json")
os.environ["CODEX_SLOTS_DIR"] = str(_tmp / "slots")
os.environ.pop("CODEX_HOME", None)


def _load(name, path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


cas = _load("cas_resume", ROOT / "codex-auto-switch")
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
    # This script verifies divergent per-slot copy mtime/size selection, so keep
    # fixture slots on isolated legacy homes rather than the global store.
    data = {"slot_global_session_store": False, **data}
    cas.CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
    cas.CONFIG_FILE.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    cas.CFG = cas.load_config()


def write_cc_db(current_id):
    db = _tmp / "cc-switch.db"
    con = sqlite3.connect(str(db))
    con.execute("CREATE TABLE IF NOT EXISTS providers (id TEXT, app_type TEXT, name TEXT, "
                "category TEXT, is_current INTEGER)")
    con.execute("DELETE FROM providers")
    con.execute("INSERT INTO providers VALUES (?,?,?,?,?)",
                ("codex-official", "codex", "OpenAI Official", "official", 0))
    con.execute("INSERT INTO providers VALUES (?,?,?,?,?)",
                ("tntapi-stable", "codex", "tntapi-codex (Astra)", "custom", 0))
    con.execute("UPDATE providers SET is_current=1 WHERE id=?", (current_id,))
    con.commit()
    con.close()
    cas.CC_DB = db


def add_thread(slot_id, sid, size, mtime):
    home = cas._slot_home(slot_id)
    (home / "sessions").mkdir(parents=True, exist_ok=True)
    rollout = home / "sessions" / f"rollout-{sid}.jsonl"
    meta = json.dumps({"type": "session_meta",
                       "payload": {"id": sid, "model_provider": "openai", "cwd": "/tmp"}}) + "\n"
    pad = max(0, size - len(meta) - 32)
    body = meta + json.dumps({"type": "response_item", "payload": {"pad": "x" * pad}}) + "\n"
    rollout.write_text(body, encoding="utf-8")
    os.utime(rollout, (mtime, mtime))
    db = home / "state_5.sqlite"
    con = sqlite3.connect(str(db))
    con.execute("CREATE TABLE IF NOT EXISTS threads (id TEXT PRIMARY KEY, title TEXT, cwd TEXT, "
                "model_provider TEXT, creator_account_id TEXT, updated_at_ms INTEGER, "
                "updated_at INTEGER, archived INTEGER, rollout_path TEXT)")
    con.execute("DELETE FROM threads")
    con.execute("INSERT INTO threads VALUES (?,?,?,?,?,?,?,?,?)",
                (sid, "Test thread", "/tmp", "openai", None, int(mtime * 1000), int(mtime), 0, str(rollout)))
    con.commit()
    con.close()
    return rollout


# ---- fixture ----
write_cfg({"account_backend": "slot", "pause_on_non_official": True})
cas.slot_init("slot-01", email="a@example.test", account_id="acct-a", proxy_mode="direct")
cas.slot_init("slot-02", email="b@example.test", account_id="acct-b", proxy_mode="direct")
sid = "01a26edd-fb61-7412-b01d-bc6e1d7b2d1f"
now = time.time()
# slot-01 has a slightly newer copy, slot-02 has a much larger copy so it wins
# _slot_pick_newest_copy's size filter.
add_thread("slot-01", sid, 400, now - 10)
add_thread("slot-02", sid, 2000, now - 20)

# ---- 1. official mode: plain `codex resume`, no CODEX_HOME / --no-daemon ----
write_cc_db("codex-official")
env, argv, origin = cas._codex_resume_launch(sid, cas.load_config())
assert env == {}, env
assert argv == ["codex", "resume", sid], argv
assert origin == cas._slot_active()

# ---- 2. relay pause default: materialize into host and bind relay provider ----
write_cc_db("tntapi-stable")
host_home = Path.home() / ".codex"
host_home.mkdir(parents=True, exist_ok=True)
(host_home / "config.toml").write_text('model_provider = "tntapi"\n', encoding="utf-8")
# Pre-existing stale host row pointing to a deleted rollout path (real-world failure).
con = sqlite3.connect(str(host_home / "state_5.sqlite"))
con.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, title TEXT, cwd TEXT, "
            "model_provider TEXT, creator_account_id TEXT, updated_at_ms INTEGER, "
            "updated_at INTEGER, archived INTEGER, rollout_path TEXT)")
con.execute("INSERT INTO threads VALUES (?,?,?,?,?,?,?,?,?)",
            (sid, "stale", "/tmp", "openai", None, 1, 1, 0, str(host_home / "sessions/gone.jsonl")))
con.commit()
con.close()

cfg = cas.load_config()
assert cas._non_official_pause_active(cfg) is True
env, argv, origin = cas._codex_resume_launch(sid, cfg)
assert argv == ["codex", "resume", sid], argv
assert origin == "relay:tntapi", origin
assert env.get("CODEX_HOME") == str(host_home), env
con = sqlite3.connect(str(host_home / "state_5.sqlite"))
row = con.execute("SELECT rollout_path, model_provider FROM threads WHERE id=?", (sid,)).fetchone()
con.close()
assert row and Path(row[0]).exists(), row
assert Path(row[0]).stat().st_size >= 1000, row
assert row[1] == "tntapi", row

# ---- 2b. via="slot" or config resume_on_relay_via="slot": slot auth + --no-daemon ----
env, argv, origin = cas._codex_resume_launch(sid, cfg, via="slot")
assert argv == ["codex", "resume", "--no-daemon", sid], argv
assert origin == "slot:slot-02", origin
assert env.get("CODEX_HOME") == str(cas._slot_home("slot-02")), env

write_cfg({"account_backend": "slot", "pause_on_non_official": True,
           "resume_on_relay_via": "slot"})
env, argv, origin = cas._codex_resume_launch(sid, cas.load_config())
assert origin == "slot:slot-02" and "--no-daemon" in argv
write_cfg({"account_backend": "slot", "pause_on_non_official": True})

# Fallback to slot when relay materialization fails
orig_mat = cas._slot_materialize_host_thread
cas._slot_materialize_host_thread = lambda *a, **k: {"ok": False, "error": "simulated"}
try:
    env, argv, origin = cas._codex_resume_launch(sid, cas.load_config())
    assert origin == "slot:slot-02" and "--no-daemon" in argv, (env, argv, origin)
finally:
    cas._slot_materialize_host_thread = orig_mat

# ---- 3. pause_on_non_official=false: never pauses, plain resume ----
write_cfg({"account_backend": "slot", "pause_on_non_official": False})
env, argv, _ = cas._codex_resume_launch(sid, cas.load_config())
assert env == {} and argv == ["codex", "resume", sid], (env, argv)

# ---- 4. cc-switch backend: host owns sessions, no overrides ----
write_cfg({"account_backend": "cc-switch", "pause_on_non_official": True})
write_cc_db("tntapi-stable")
env, argv, _ = cas._codex_resume_launch(sid, cas.load_config())
assert env == {} and argv == ["codex", "resume", sid], (env, argv)

# ---- 5. CLI entry (`resume` alias + `sessions resume`) dry-run ----
write_cfg({"account_backend": "slot", "pause_on_non_official": True})
write_cc_db("tntapi-stable")
old_argv = sys.argv
try:
    out = io.StringIO()
    sys.argv = ["codex-auto-switch", "resume", sid[:8], "--dry-run"]
    with contextlib.redirect_stdout(out):
        rc = cas.main()
    assert rc == 0
    assert f"codex resume {sid}" in out.getvalue(), out.getvalue()
    assert "relay:tntapi" in out.getvalue(), out.getvalue()

    out = io.StringIO()
    sys.argv = ["codex-auto-switch", "sessions", "resume", sid[:8],
                "--via", "slot", "--dry-run"]
    with contextlib.redirect_stdout(out):
        rc = cas.main()
    assert rc == 0
    assert f"codex resume --no-daemon {sid}" in out.getvalue(), out.getvalue()
finally:
    sys.argv = old_argv

# ---- 6. codex shim routing (mock os.execve) ----
real_bin = cas._real_codex_binary()
assert real_bin and os.path.basename(real_bin) == "codex", real_bin
calls = []
orig_execve = os.execve
os.execve = lambda path, argv, env: calls.append((path, list(argv), dict(env)))
try:
    # non-resume commands pass straight through
    assert cas.cmd_codex_shim(["status"]) == 0
    assert calls[-1][1] == [real_bin, "status"], calls[-1]
    # --last passes through (no explicit id)
    assert cas.cmd_codex_shim(["resume", "--last"]) == 0
    assert calls[-1][1] == [real_bin, "resume", "--last"], calls[-1]
    # explicit session id routes to relay (default) and sets loop guard
    assert cas.cmd_codex_shim(["resume", sid]) == 0
    p, a, e = calls[-1]
    assert p == real_bin and a == [real_bin, "resume", sid], (p, a)
    assert e.get("CODEX_AUTO_SWITCH_SHIM_ACTIVE") == "1"
    assert e.get("CODEX_HOME") == str(host_home)
    # --via slot and trailing PROMPT are preserved
    assert cas.cmd_codex_shim(["resume", sid, "继续", "--via", "slot"]) == 0
    p, a, e = calls[-1]
    assert a == [real_bin, "resume", "--no-daemon", sid, "继续"], a
    assert e.get("CODEX_HOME") == str(cas._slot_home("slot-02"))
    # recursion guard passes straight through
    os.environ["CODEX_AUTO_SWITCH_SHIM_ACTIVE"] = "1"
    assert cas.cmd_codex_shim(["resume", sid]) == 0
    assert calls[-1][1] == [real_bin, "resume", sid]
finally:
    os.environ.pop("CODEX_AUTO_SWITCH_SHIM_ACTIVE", None)
    os.execve = orig_execve

print("seamless resume OK")
