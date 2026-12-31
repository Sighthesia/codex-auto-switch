"""Storage-relief tests: backup pruning, smart_copy, runtime releases
register/provision, and on-demand materialization (slot sync --thread /
slot list --all) incl. share=false rejection.

Run directly: python3 tests/test_storage_relief.py
"""
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import sqlite3
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_tmp = Path(tempfile.mkdtemp(prefix="cas-storage-test-"))
os.environ["CODEX_AUTO_SWITCH_STATE_DIR"] = str(_tmp / "state")
os.environ["CODEX_AUTO_SWITCH_CONFIG"] = str(_tmp / "config.json")
os.environ["CODEX_SLOTS_DIR"] = str(_tmp / "slots")


def _load(name, path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


cas = _load("cas_storage", ROOT / "codex-auto-switch")
cas.log = lambda *a, **k: None
ROOT_TMP = _tmp


def write_cfg(data):
    cas.CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
    cas.CONFIG_FILE.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    cas.CFG = cas.load_config()


def jl(obj):
    return (json.dumps(obj, ensure_ascii=False) + "\n").encode()


# Pre-seed an (empty-ish) runtime repo so slot_init provisioning never clones
# the developer's real host packages into the test state dir.
_seed = cas.STATE_DIR / "runtime" / "releases" / "0.0.0-testseed"
_seed.mkdir(parents=True, exist_ok=True)
(_seed / "placeholder").write_text("seed", encoding="utf-8")
import atexit
import shutil
atexit.register(lambda: shutil.rmtree(_tmp, ignore_errors=True))

write_cfg({"account_backend": "slot"})

# ---- smart_copy: content, append isolation, failure cleanup ----
work = ROOT_TMP / "work"
work.mkdir(parents=True, exist_ok=True)
src_f = work / "src.bin"
src_f.write_bytes(b"A" * (2 * 1024 * 1024))
dst_f = work / "dst.bin"
assert cas.smart_copy(src_f, dst_f) is True
assert dst_f.read_bytes() == src_f.read_bytes()
with dst_f.open("ab") as fh:
    fh.write(b"TAIL")
assert src_f.stat().st_size == 2 * 1024 * 1024, "append leaked into source"
try:
    cas.smart_copy(work / "missing.bin", work / "out.bin")
    raise AssertionError("missing src should raise")
except OSError:
    pass
assert not (work / "out.bin").exists()
assert not list(work.glob(".*.tmp*")), list(work.glob(".*.tmp*"))
# read-only source mode (0555 release files): fsync must happen before chmod
ro_src = work / "ro.bin"
ro_src.write_bytes(b"R" * 1024)
os.chmod(ro_src, 0o555)
ro_dst = work / "ro-dst.bin"
assert cas.smart_copy(ro_src, ro_dst) is True
assert ro_dst.read_bytes() == ro_src.read_bytes()
assert (ro_dst.stat().st_mode & 0o777) == 0o555
print("smart_copy OK")

# ---- _prune_backups: age + cap + keep-batch floor, *-repair untouched ----
broot = cas.STATE_DIR / "backups"
broot.mkdir(parents=True, exist_ok=True)
now = time.time()
def _mkbackup(name, age_days, data=b"x" * 100):
    d = broot / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "f.bin").write_bytes(data)
    ts = now - age_days * 86400
    os.utime(d, (ts, ts))
    return d
mig = [_mkbackup(f"slot-migrate-2026010{i}-000000", age) for i, age in [(1, 0), (2, 1), (3, 2), (4, 20), (5, 21), (6, 22), (7, 23)]]
ded_old = _mkbackup("rollout-dedupe-20260101-000000", 20)
ded_new = _mkbackup("rollout-dedupe-20260109-000000", 0)
repair = _mkbackup("music-repair-20260101-000000", 60)
cfg_prune = {"backup_keep_days": 14, "backup_dedupe_max_gb": 2,
             "backup_migrate_max_gb": 1, "backup_migrate_keep_batches": 5}
st = cas._prune_backups(cfg_prune, dry_run=True)
assert st["would_delete"] == 3 and st["deleted"] == 0, st  # 2 migrate + 1 dedupe
st = cas._prune_backups(cfg_prune)
assert st["deleted"] == 3, st
assert not mig[5].exists() and not mig[6].exists() and mig[3].exists()  # newest 5 kept
assert not ded_old.exists() and ded_new.exists() and repair.exists()
print("prune_backups OK")

# ---- runtime releases register/provision ----
cas.slot_init("slot-01", email="a@example.test")
cas.slot_init("slot-02", email="b@example.test")
cas.slot_init("slot-03", email="c@example.test")
cas._slot_update_meta("slot-03", {"share_sessions": False})
cas._slot_unlink_global_sessions("slot-03")
h1 = cas._slot_home("slot-01")
rel_bin = h1 / "packages" / "app-server-daemon" / "releases" / "9.9.9-test" / "bin" / "codex"
rel_bin.parent.mkdir(parents=True, exist_ok=True)
rel_bin.write_bytes(b"FAKEBINARY" * 1000)
reg = cas._register_runtime_releases(h1)
assert "9.9.9-test" in reg, reg
repo_bin = cas.STATE_DIR / "runtime" / "releases" / "9.9.9-test" / "bin" / "codex"
assert repo_bin.read_bytes() == rel_bin.read_bytes()
h2 = cas._slot_home("slot-02")
prov = cas._provision_runtime_releases(h2)
assert "9.9.9-test" in prov, prov
clone_bin = h2 / "packages" / "app-server-daemon" / "releases" / "9.9.9-test" / "bin" / "codex"
assert clone_bin.read_bytes() == rel_bin.read_bytes()
with clone_bin.open("ab") as fh:
    fh.write(b"X")
assert repo_bin.stat().st_size == rel_bin.stat().st_size
# hidden staging dirs (e.g. interrupted installer .*.tmp) are never registered/provisioned
_stage = h1 / "packages" / "app-server-daemon" / "releases" / ".9.9.9-test.1234.tmp"
_stage.mkdir(parents=True, exist_ok=True)
(_stage / "partial").write_bytes(b"PARTIAL")
assert cas._register_runtime_releases(h1) == []
assert not (cas.STATE_DIR / "runtime" / "releases" / _stage.name).exists()
assert cas._provision_runtime_releases(h2) == []
assert not (cas._slot_releases_root(h2) / _stage.name).exists()
print("runtime releases OK")

# ---- fabricate fork chain + subagent + private + orphan threads ----
def _db_backup(src, dst):
    dst.parent.mkdir(parents=True, exist_ok=True)
    s = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
    d = sqlite3.connect(str(dst))
    s.backup(d); d.close(); s.close()

_real_db = Path.home() / "codex-slots" / "slot-10" / "codex-home" / "state_5.sqlite"
for _h in (h1, h2, cas._slot_home("slot-03")):
    if _real_db.exists():
        _dst_db = _h / "state_5.sqlite"
        _db_backup(_real_db, _dst_db)
        # Strip real user threads from the schema donor so pre-existing rows
        # pointing at real rollout files cannot short-circuit slot sync.
        _c = sqlite3.connect(str(_dst_db))
        _first_id = _c.execute("SELECT id FROM threads LIMIT 1").fetchone()[0]
        _c.execute("UPDATE threads SET rollout_path='', title='template' WHERE id=?", (_first_id,))
        _c.execute("DELETE FROM threads WHERE id<>?", (_first_id,))
        for _tbl in ("thread_spawn_edges", "thread_dynamic_tools", "session_model_ids"):
            _c.execute(f"DELETE FROM {_tbl}")
        _c.commit()
        _c.close()

# Synthetic UUIDs that do not exist in any real slot DB/rollout so cross-slot
# source lookup cannot accidentally match real on-disk sessions.
PARENT = "019c1101-0000-7000-8000-000000000001"
CHILD = "019c1102-0000-7000-8000-000000000002"
SUBAG = "019c1103-0000-7000-8000-000000000003"
PRIVATE = "019c1104-0000-7000-8000-000000000004"
ORPHAN = "019c1105-0000-7000-8000-000000000005"
sess1 = h1 / "sessions" / "2026" / "01" / "02"
sess1.mkdir(parents=True, exist_ok=True)
base_lines = [
    {"type": "session_meta", "payload": {"id": PARENT, "session_id": PARENT, "cwd": "/tmp/proj"}},
    {"type": "event_msg", "payload": {"type": "task_started"}},
    {"type": "response_item", "payload": {"type": "message", "role": "user", "content": "base"}},
]
base_bytes = b"".join(jl(x) for x in base_lines)
prefix_len = len(base_bytes)
(sess1 / f"rollout-2026-01-02T00-00-00-{PARENT}.jsonl").write_bytes(base_bytes)
fork_lines = [
    {"type": "session_meta", "payload": {"id": CHILD, "session_id": PARENT, "cwd": "/tmp/proj",
        "history_base": {"thread_id": PARENT, "end_byte_offset": prefix_len, "end_ordinal_exclusive": 3}}},
    {"type": "event_msg", "payload": {"type": "thread_settings_applied"}},
    {"type": "response_item", "payload": {"type": "message", "role": "user", "content": "child"}},
]
fork_path = sess1 / f"rollout-2026-01-02T01-00-00-{CHILD}_019c1109-0000-7000-8000-000000000009.jsonl"
fork_path.write_bytes(b"".join(jl(x) for x in fork_lines))
sub_path = sess1 / f"rollout-2026-01-02T02-00-00-{SUBAG}.jsonl"
sub_path.write_bytes(jl({"type": "session_meta", "payload": {"id": SUBAG, "session_id": PARENT, "cwd": "/tmp/proj"}}))
orphan_path = sess1 / f"rollout-2026-01-02T03-00-00-{ORPHAN}.jsonl"
orphan_path.write_bytes(jl({"type": "session_meta", "payload": {"id": ORPHAN, "cwd": "/tmp/proj"}}))

def _insert_row(home, tid, path, title="", source="vscode", tsource="user", upd_ms=None):
    db = home / "state_5.sqlite"
    con = sqlite3.connect(str(db)); con.row_factory = sqlite3.Row
    tmpl = dict(con.execute("SELECT * FROM threads LIMIT 1").fetchone())
    cols = list(tmpl.keys())
    rec = dict(tmpl)
    upd_ms = upd_ms or int(time.time() * 1000)
    rec.update({"id": tid, "rollout_path": str(path), "cwd": "/tmp/proj", "title": title,
                "source": source, "thread_source": tsource, "archived": 0,
                "created_at": upd_ms // 1000, "updated_at": upd_ms // 1000,
                "created_at_ms": upd_ms, "updated_at_ms": upd_ms})
    con.execute(f"INSERT OR REPLACE INTO threads ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                [rec[c] for c in cols])
    con.commit(); con.close()

_insert_row(h1, PARENT, sess1 / f"rollout-2026-01-02T00-00-00-{PARENT}.jsonl", title="parent-thread")
_insert_row(h1, CHILD, fork_path, title="child-thread")
_insert_row(h1, SUBAG, sub_path, title="",
            source=json.dumps({"subagent": {"thread_spawn": {"parent_thread_id": PARENT}}}),
            tsource="subagent")
h3 = cas._slot_home("slot-03")
sess3 = h3 / "sessions" / "2026" / "01" / "02"
sess3.mkdir(parents=True, exist_ok=True)
priv_path = sess3 / f"rollout-2026-01-02T04-00-00-{PRIVATE}.jsonl"
priv_path.write_bytes(jl({"type": "session_meta", "payload": {"id": PRIVATE, "cwd": "/tmp/proj"}}))
_insert_row(h3, PRIVATE, priv_path, title="private-thread")

def _cmd_slot(*args):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
        rc = cas.cmd_slot(list(args))
    return rc, buf.getvalue()

# slot list --all shows fabricated sessions, hides private (slot-03 share=false)
rc, out = _cmd_slot("list", "--all")
assert rc == 0, (rc, out[:500])
assert CHILD[:8] in out and PARENT[:8] in out and ORPHAN[:8] in out, out[:600]
assert PRIVATE[:8] not in out, out[:600]
assert "subagent->" in out, out[:600]
print("slot list --all OK")

# slot sync --thread <child> materializes into slot-02
rc, out = _cmd_slot("sync", "--slot", "slot-02", "--thread", CHILD)
assert rc == 0, (rc, out[:800])
con = sqlite3.connect(f"file:{h2}/state_5.sqlite?mode=ro", uri=True)
row = con.execute("SELECT rollout_path FROM threads WHERE id=?", (CHILD,)).fetchone()
con.close()
assert row and Path(row[0]).exists(), row
flat_lines = [json.loads(x) for x in Path(row[0]).read_bytes().splitlines()]
assert len(flat_lines) == 5 and flat_lines[0]["payload"]["id"] == CHILD, flat_lines[:1]
print("sync --thread fork OK")

# slot sync --thread <subagent> also materializes parent
rc, out = _cmd_slot("sync", "--slot", "slot-02", "--thread", SUBAG)
assert rc == 0, (rc, out[:800])
con = sqlite3.connect(f"file:{h2}/state_5.sqlite?mode=ro", uri=True)
ids2 = {r[0] for r in con.execute("SELECT id FROM threads WHERE id IN (?, ?)", (PARENT, SUBAG))}
con.close()
assert PARENT in ids2 and SUBAG in ids2, ids2
print("sync --thread subagent+parent OK")

# share=false thread is refused
rc, out = _cmd_slot("sync", "--slot", "slot-02", "--thread", PRIVATE)
assert rc != 0, (rc, out[:400])
con = sqlite3.connect(f"file:{h2}/state_5.sqlite?mode=ro", uri=True)
assert con.execute("SELECT 1 FROM threads WHERE id=?", (PRIVATE,)).fetchone() is None
con.close()
assert not (cas._slot_home("slot-02") / "sessions").rglob(f"*{PRIVATE}*") or \
    not list((cas._slot_home("slot-02") / "sessions").rglob(f"*{PRIVATE}*"))
print("sync --thread share=false refusal OK")

# --days validation
rc, out = _cmd_slot("sync", "--slot", "slot-02", "--days", "notanint")
assert rc == 2, (rc, out[:300])
print("sync --days validation OK")

# ---- catalog + on-demand materialization helpers (TUI/CLI shared) ----
ONLY = "01a29000-0000-7000-8000-000000000004"
only_path = sess1 / f"rollout-2026-01-02T05-00-00-{ONLY}.jsonl"
only_path.write_bytes(jl({"type": "session_meta", "payload": {"id": ONLY, "cwd": "/tmp/proj"}}))
_insert_row(h1, ONLY, only_path, title="only-in-slot01")
cat = cas._slot_session_catalog("slot-02", {})
by_id = {d["id"]: d for d in cat}
assert ONLY in by_id and by_id[ONLY]["in_active"] is False, by_id.get(ONLY)
assert PRIVATE not in by_id
assert CHILD in by_id and by_id[CHILD]["in_active"] is True
assert by_id[SUBAG]["resumable_id"] == PARENT, by_id[SUBAG]
res = cas._slot_materialize_thread("slot-02", ONLY, {})
assert res.get("ok") and res.get("resumable_id") == ONLY, res
assert list((cas._slot_home("slot-02") / "sessions").rglob(f"*{ONLY}*"))
cat2 = cas._slot_session_catalog("slot-02", {})
assert {d["id"]: d for d in cat2}[ONLY]["in_active"] is True
res_bad = cas._slot_materialize_thread("slot-02", PRIVATE, {})
assert not res_bad.get("ok"), res_bad
print("catalog + materialize helpers OK")

# ---- slot gc, quarantine prune, runtime prune, thread_history drop ----
cas._slot_set_active("slot-01")
# thread_history_1.sqlite on active slot-01 (kept) and non-active slot-02 (dropped)
(h1 / "thread_history_1.sqlite").write_bytes(b"H1" * 1024)
(h2 / "thread_history_1.sqlite").write_bytes(b"H2" * 1024)
(h2 / "thread_history_1.sqlite-wal").write_bytes(b"W2" * 512)
# quarantine rollouts
qdir = cas._shared_sessions_root() / "quarantine-rollouts" / "20260101-000000"
qdir.mkdir(parents=True, exist_ok=True)
(qdir / "dup.jsonl").write_bytes(b"Q" * 4096)
old_ts = time.time() - 10 * 86400
os.utime(qdir, (old_ts, old_ts))
# runtime releases: add older version + interrupted tmp
rt_old = cas.STATE_DIR / "runtime" / "releases" / "0.0.1-old"
rt_old.mkdir(parents=True, exist_ok=True)
(rt_old / "bin").write_bytes(b"OLD")
rt_tmp = cas.STATE_DIR / "runtime" / "releases" / ".9.9.9-test.9999.tmp"
rt_tmp.mkdir(parents=True, exist_ok=True)
(rt_tmp / "part").write_bytes(b"TMP")
# archived slot-03 with packages & logs
cas._slot_update_meta("slot-03", {"archived_at": int(time.time())})
(h3 / "packages" / "app-server-daemon").mkdir(parents=True, exist_ok=True)
(h3 / "packages" / "app-server-daemon" / "x").write_bytes(b"PKG")
(h3 / "logs_2.sqlite").write_bytes(b"LOG")
(h3 / "plugins" / "cache").mkdir(parents=True, exist_ok=True)
(h3 / "plugins" / "cache" / "p.bin").write_bytes(b"PLG")
# non-active slot-02 logs & plugins/cache; active slot-01 logs (kept)
(h1 / "logs_2.sqlite").write_bytes(b"ACTLOG")
(h2 / "logs_2.sqlite").write_bytes(b"IDLELOG" * 100)
(h2 / "plugins" / "cache" / "curated").mkdir(parents=True, exist_ok=True)
(h2 / "plugins" / "cache" / "curated" / "p.bin").write_bytes(b"PLUGIN" * 100)
# backups: keep config.pre-slot and legacy-import, clean repair
keep_b = broot / "legacy-import-20260101-000000"
keep_b.mkdir(parents=True, exist_ok=True)
(keep_b / "k").write_bytes(b"K")

rc, out = _cmd_slot("gc", "--dry-run", "--json")
assert rc == 0, (rc, out)
dry_res = json.loads(out)
assert dry_res["dry_run"] is True and dry_res["quarantine_removed"] >= 1
assert dry_res["thread_history_removed"] == 2
assert (h2 / "thread_history_1.sqlite").exists()

rc, out = _cmd_slot("gc", "--json")
assert rc == 0, (rc, out)
gc_res = json.loads(out)
assert gc_res["active_slot"] == "slot-01"
assert (h1 / "thread_history_1.sqlite").exists(), "active thread_history must be kept"
assert not (h2 / "thread_history_1.sqlite").exists(), "non-active thread_history must be dropped"
assert not qdir.exists(), "quarantine-rollouts should be cleaned"
assert not rt_old.exists() and not rt_tmp.exists(), "old/tmp runtime releases should be cleaned"
assert (cas.STATE_DIR / "runtime" / "releases" / "9.9.9-test").exists(), "newest runtime kept"
assert not (h3 / "packages").exists() and not (h3 / "logs_2.sqlite").exists(), "archived slot pkg/logs cleaned"
assert not (h3 / "plugins").exists(), "archived slot plugins cleaned"
assert (h1 / "logs_2.sqlite").exists() and not (h2 / "logs_2.sqlite").exists(), "idle logs cleaned, active kept"
assert (h2 / "plugins" / "cache" / "curated" / "p.bin").read_bytes() == b"PLUGIN" * 100
assert gc_res["plugins_reflinked"] >= 1
assert keep_b.exists() and not repair.exists(), "gc keeps legacy-import and cleans old repair backup"
print("slot gc OK")

print("storage relief tests OK")
