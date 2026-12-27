"""Shared-store rollout hygiene: non-canonical duplicate/page files for an
indexed thread must be quarantined out of sessions/, and stale slot DB rows
must be repointed to the canonical rollout with healthy metadata restored."""
import importlib.machinery
import importlib.util
import json
import os
import shutil
import sqlite3
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_tmp = Path(tempfile.mkdtemp(prefix="cas-hygiene-test-"))
os.environ["HOME"] = str(_tmp / "home")
os.environ["CODEX_AUTO_SWITCH_STATE_DIR"] = str(_tmp / "state")
os.environ["CODEX_AUTO_SWITCH_CONFIG"] = str(_tmp / "config.json")
os.environ["CODEX_SLOTS_DIR"] = str(_tmp / "slots")
os.environ.pop("CODEX_HOME", None)

loader = importlib.machinery.SourceFileLoader("cas_hyg", str(ROOT / "codex-auto-switch"))
spec = importlib.util.spec_from_loader("cas_hyg", loader)
cas = importlib.util.module_from_spec(spec)
loader.exec_module(cas)
cas.log = lambda *a, **k: None
cas.DRY_RUN = False

# avoid slot_init copying real host runtime releases
_seed = cas.STATE_DIR / "runtime" / "releases" / "0.0.0-testseed"
_seed.mkdir(parents=True, exist_ok=True)
(_seed / "placeholder").write_text("seed", encoding="utf-8")
import atexit
atexit.register(lambda: shutil.rmtree(_tmp, ignore_errors=True))

cas.CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
cas.CONFIG_FILE.write_text(json.dumps({
    "account_backend": "slot",
    "slot_global_session_store": True,
    "slot_share_sessions_default": True,
}), encoding="utf-8")
cas.CFG = cas.load_config()
cfg = cas.CFG

cas.slot_init("slot-01", email="a@example.test", account_id="acct-a", proxy_mode="direct")
cas.slot_init("slot-02", email="b@example.test", account_id="acct-b", proxy_mode="direct")

tid = "01a26f62-f9af-7933-8e8f-95ad2bae4f28"
other = "01a2b357-b598-7c43-ab0c-f2050310ded4"
shared = cas._shared_sessions_dir()
rel_dir = Path("2026/12/26")
canon_rel = rel_dir / f"rollout-2026-12-26T18-11-51-{tid}.jsonl"
canon = shared / canon_rel
canon.parent.mkdir(parents=True, exist_ok=True)


def rollout(path, sid, extra=None):
    obj = {"timestamp": "2026-12-26T18:11:51Z", "type": "session_meta",
           "payload": {"id": sid, "session_id": sid, "cwd": "/tmp/p"}}
    if extra:
        obj["payload"].update(extra)
    path.write_text(json.dumps(obj) + "\n", encoding="utf-8")


rollout(canon, tid)
stale_page = shared / rel_dir / f"rollout-2026-12-26T18-11-51-{tid}_01a2b1d5-da3d-7493-95be-28651f95b217.jsonl"
rollout(stale_page, tid, {"history_base": {"thread_id": tid, "end_ordinal_exclusive": 80871}})
old_canon = shared / rel_dir / f"rollout-2026-12-22T05-20-20-{tid}.jsonl"
rollout(old_canon, tid)
side_chat = shared / rel_dir / f"rollout-2026-12-26T17-13-19-{other}.jsonl"
rollout(side_chat, other, {"history_base": {"thread_id": tid}})

cas._slot_global_canon_index_save({tid: {
    "key": f"sessions:{canon_rel.as_posix()}",
    "src_real": str(canon), "src_size": canon.stat().st_size,
    "src_mtime_ns": canon.stat().st_mtime_ns,
    "canon_size": canon.stat().st_size, "updated_at": int(time.time()),
}})


def mkdb(slot, row):
    home = cas._slot_home(slot)
    con = sqlite3.connect(str(home / "state_5.sqlite"))
    con.execute("CREATE TABLE IF NOT EXISTS threads (id TEXT PRIMARY KEY, title TEXT, "
                "cwd TEXT, model_provider TEXT, updated_at_ms INTEGER, updated_at INTEGER, "
                "archived INTEGER, rollout_path TEXT, first_user_message TEXT, "
                "creator_account_id TEXT, creator_user_id TEXT, account_scoped INTEGER)")
    if row:
        con.execute("INSERT OR REPLACE INTO threads VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", row)
    con.commit()
    con.close()
    return home


h1 = mkdb("slot-01", (tid, "continue", "/tmp/p", "openai", 1000, 1, 0,
                     str(stale_page), "continue", "creator", "user", 1))
h2 = mkdb("slot-02", (tid, "完整标题", "/tmp/p", "openai", 2000, 2, 0,
                     str(cas._slot_home("slot-02") / "sessions" / canon_rel),
                     "我的完整问题", None, None, None))

# reconcile points slot-01 at canonical and restores healthy metadata
n = cas._slot_reconcile_global_rows("slot-01", cfg)
assert n == 1, n
con = sqlite3.connect(str(h1 / "state_5.sqlite"))
row = con.execute("SELECT title, updated_at_ms, rollout_path, first_user_message, creator_account_id "
                  "FROM threads WHERE id=?", (tid,)).fetchone()
con.close()
assert row[0] == "完整标题" and row[1] == 2000, row
assert Path(row[2]).resolve() == canon.resolve(), row
assert row[3] == "我的完整问题" and row[4] is None, row
assert cas._slot_reconcile_global_rows("slot-01", cfg) == 0

# quarantine moves page + older duplicate, keeps canonical and unindexed side chat
m = cas._slot_global_quarantine_stale_rollouts(cfg)
assert m == 2, m
assert canon.exists() and not stale_page.exists() and not old_canon.exists()
assert side_chat.exists(), "unindexed thread rollout must be kept"
qs = list((cas._slots_root() / "shared" / "quarantine-rollouts").glob("*/manifest.json"))
assert len(qs) == 1 and len(json.loads(qs[0].read_text())) == 2
assert cas._slot_global_quarantine_stale_rollouts(cfg) == 0

print("slot rollout hygiene OK")
