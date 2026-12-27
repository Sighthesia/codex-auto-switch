"""Tests for duplicate base-rollout cleanup and lineage candidate selection.

Codex resolves `session_meta.history_base.thread_id` by scanning rollout
filenames for the rollout id. A flattened base rollout shares the thread's
rollout id with its original base file (and each later flatten pass adds
another), so resume could resolve the stale/small copy and fail with
"cutoff byte offset is past the source rollout". These tests cover migration
picking the copy that covers the referenced byte cutoff, and flatten/migrate
quarantining duplicate base rollout files.
"""
import importlib.machinery
import importlib.util
import json
import os
import sqlite3
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_tmp = Path(tempfile.mkdtemp(prefix="cas-lineage-test-"))
os.environ["CODEX_AUTO_SWITCH_STATE_DIR"] = str(_tmp / "state")
os.environ["CODEX_AUTO_SWITCH_CONFIG"] = str(_tmp / "config.json")
os.environ["CODEX_SLOTS_DIR"] = str(_tmp / "slots")


def _load(name, path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


cas = _load("cas_lineage", ROOT / "codex-auto-switch")
cas.log = lambda *a, **k: None
cas.DRY_RUN = False

# Keep slot_init from copying multi-GB host runtime releases into /tmp tmpfs.
import atexit
import shutil
_seed_rt = cas.STATE_DIR / "runtime" / "releases" / "0.0.0-testseed"
_seed_rt.mkdir(parents=True, exist_ok=True)
(_seed_rt / "placeholder").write_text("seed", encoding="utf-8")
atexit.register(lambda: shutil.rmtree(_tmp, ignore_errors=True))
cas.CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
cas.CONFIG_FILE.write_text(json.dumps({"account_backend": "slot",
                                     "slot_global_session_store": False}), encoding="utf-8")
cas.CFG = cas.load_config()


def make_state_db(path, rows):
    con = sqlite3.connect(str(path))
    con.execute("""CREATE TABLE threads (
        id TEXT PRIMARY KEY, rollout_path TEXT NOT NULL, created_at INTEGER NOT NULL,
        updated_at INTEGER NOT NULL, source TEXT NOT NULL, model_provider TEXT NOT NULL,
        cwd TEXT NOT NULL, title TEXT NOT NULL, sandbox_policy TEXT NOT NULL,
        approval_mode TEXT NOT NULL, tokens_used INTEGER NOT NULL DEFAULT 0,
        has_user_event INTEGER NOT NULL DEFAULT 0, archived INTEGER NOT NULL DEFAULT 0,
        cli_version TEXT NOT NULL DEFAULT '', first_user_message TEXT NOT NULL DEFAULT '',
        preview TEXT NOT NULL DEFAULT '', creator_user_id TEXT, creator_account_id TEXT)""")
    con.execute("""CREATE TABLE _sqlx_migrations (
        version BIGINT PRIMARY KEY, description TEXT NOT NULL, installed_on TEXT NOT NULL,
        success BOOLEAN NOT NULL, checksum BLOB NOT NULL, execution_time BIGINT NOT NULL)""")
    con.execute("INSERT INTO _sqlx_migrations VALUES (1, 'threads', '2026-12-19', 1, x'aa', 1)")
    for r in rows:
        cols = ",".join(r.keys())
        con.execute(f"INSERT INTO threads ({cols}) VALUES ({','.join('?'*len(r))})",
                    list(r.values()))
    con.commit()
    con.close()


def meta_line(payload):
    return (json.dumps({"type": "session_meta", "payload": payload},
                       ensure_ascii=False, separators=(",", ":")) + "\n").encode()


def event_line(i):
    return (json.dumps({"type": "event_msg", "ordinal": i,
                        "payload": {"type": "task_started", "i": i}},
                       separators=(",", ":")) + "\n").encode()


TID = "11111111-1111-7111-8111-111111111111"
PAGE_ID = "22222222-2222-7222-8222-222222222222"
BASE_NAME_OLD = f"rollout-2026-12-16T10-00-00-{TID}.jsonl"
BASE_NAME_NEW = f"rollout-2026-12-17T10-00-00-{TID}.jsonl"
PAGE_NAME = f"rollout-2026-12-18T10-00-00-{TID}_{PAGE_ID}.jsonl"

cas.slot_init("slot-31", email="a@example.test")
cas.slot_init("slot-32", email="b@example.test")
src_home = cas._slot_home("slot-31")
dst_home = cas._slot_home("slot-32")

old_base = src_home / "sessions" / "2026" / "12" / "16" / BASE_NAME_OLD
new_base = src_home / "sessions" / "2026" / "12" / "17" / BASE_NAME_NEW
page = src_home / "sessions" / "2026" / "12" / "18" / PAGE_NAME
for p in (old_base, new_base, page):
    p.parent.mkdir(parents=True, exist_ok=True)

old_base.write_bytes(meta_line({"id": TID, "cwd": "/tmp/x"}) + event_line(0))
new_raw = meta_line({"id": TID, "cwd": "/tmp/x"}) + b"".join(event_line(i) for i in range(1, 6))
new_base.write_bytes(new_raw)
cutoff = len(new_raw)  # valid line boundary at EOF of the new base
page_raw = meta_line({
    "id": TID, "cwd": "/tmp/x",
    "history_base": {"thread_id": TID, "end_ordinal_exclusive": 5,
                     "end_byte_offset": cutoff}}) + event_line(6)
page.write_bytes(page_raw)
make_state_db(src_home / "state_5.sqlite", [{
    "id": TID, "rollout_path": str(page), "created_at": 1, "updated_at": 2,
    "source": "cli", "model_provider": "openai", "cwd": "/tmp/x", "title": "t",
    "sandbox_policy": "x", "approval_mode": "never"}])

# Dest already holds an obsolete duplicate base copy (same rollout id).
dst_old = dst_home / "sessions" / "2026" / "12" / "16" / BASE_NAME_OLD
dst_old.parent.mkdir(parents=True, exist_ok=True)
dst_old.write_bytes(meta_line({"id": TID, "cwd": "/tmp/x"}) + event_line(0))

assert cas._rollout_covers_offset(new_base, cutoff)
assert not cas._rollout_covers_offset(old_base, cutoff)
assert cas._pick_rollout_candidate([old_base, new_base], cutoff=cutoff) == new_base
assert cas._pick_rollout_candidate([old_base, new_base]) == new_base

res = cas.slot_migrate_session("slot-31", "slot-32", TID)
assert res["ok"], res
base_files = sorted(p for p in (dst_home / "sessions").glob("**/rollout-*.jsonl")
                    if cas._rollout_file_ids(p)[1] == TID)
assert len(base_files) == 1, base_files
flat = Path(res["flattened"][TID])
assert base_files[0] == flat and flat.exists(), (base_files, flat)
assert not dst_old.exists(), "obsolete duplicate base rollout was not quarantined"
# The flattened rollout must cover the page's history cutoff.
assert cas._rollout_covers_offset(flat, len(new_raw)), flat.stat().st_size
con = sqlite3.connect(str(dst_home / "state_5.sqlite"))
row = con.execute("SELECT rollout_path FROM threads WHERE id=?", (TID,)).fetchone()
con.close()
assert row and Path(row[0]) == flat, row

# ---- direct dedupe helper: keeps the candidate covering the cutoff ----
cas.slot_init("slot-33", email="c@example.test")
h33 = cas._slot_home("slot-33")
d16 = h33 / "sessions" / "2026" / "12" / "16" / BASE_NAME_OLD
d17 = h33 / "sessions" / "2026" / "12" / "17" / BASE_NAME_NEW
d18 = h33 / "sessions" / "2026" / "12" / "18" / PAGE_NAME
for p in (d16, d17, d18):
    p.parent.mkdir(parents=True, exist_ok=True)
d16.write_bytes(meta_line({"id": TID, "cwd": "/tmp/x"}) + event_line(0))
d17.write_bytes(new_raw)
d18.write_bytes(page_raw)
make_state_db(h33 / "state_5.sqlite", [{
    "id": TID, "rollout_path": str(d18), "created_at": 1, "updated_at": 2,
    "source": "cli", "model_provider": "openai", "cwd": "/tmp/x", "title": "t",
    "sandbox_policy": "x", "approval_mode": "never"}])
kept, moved = cas._slot_quarantine_duplicate_rollouts(h33, TID)
assert Path(kept) == d17, (kept, moved)
assert moved == [str(d16)], moved
assert not d16.exists() and d17.exists() and d18.exists()
assert cas._rollout_file_ids(d18)[1] == PAGE_ID  # paginated pages untouched

# ---- flatten on a plain base leaf also quarantines stale base duplicates ----
# Row points at the surviving base (plain, no history_base); a stale duplicate
# with the same rollout id must still be quarantined.
con = sqlite3.connect(str(h33 / "state_5.sqlite"))
con.execute("UPDATE threads SET rollout_path=? WHERE id=?", (str(d17), TID))
con.commit()
con.close()
d16b = h33 / "sessions" / "2026" / "12" / "16" / BASE_NAME_OLD
d16b.write_bytes(meta_line({"id": TID, "cwd": "/tmp/x"}) + event_line(0))
ok, flat2, err = cas._slot_flatten_fork_rollout(h33, TID)
assert ok and flat2 is None, (ok, flat2, err)
left = [p for p in (h33 / "sessions").glob("**/rollout-*.jsonl")
        if cas._rollout_file_ids(p)[1] == TID]
assert left == [d17], left
assert not d16b.exists()

print("ALL LINEAGE DEDUPE TESTS PASSED")
