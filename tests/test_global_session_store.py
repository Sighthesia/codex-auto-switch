#!/usr/bin/env python3
"""Global shared session store tests (.specs/global-session-store.md AC-1..AC-6).

Run directly: python3 tests/test_global_session_store.py
"""
import atexit, contextlib, importlib.machinery, importlib.util, io, json, os, shutil, sqlite3, tempfile, time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_tmp = Path(tempfile.mkdtemp(prefix="cas-global-sess-test-", dir="/tmp"))
atexit.register(lambda: shutil.rmtree(_tmp, ignore_errors=True))
os.environ["HOME"] = str(_tmp / "home")
os.environ["CODEX_SLOTS_DIR"] = str(_tmp / "slots")
os.environ["CODEX_AUTO_SWITCH_STATE_DIR"] = str(_tmp / "state")
os.environ["CODEX_AUTO_SWITCH_CONFIG"] = str(_tmp / "config.json")
os.environ.pop("CODEX_HOME", None)


def _load(name, path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


cas = _load("cas_global_store", ROOT / "codex-auto-switch")
cas.log = lambda *a, **k: None
cas.DRY_RUN = False

_seed_rt = cas.STATE_DIR / "runtime" / "releases" / "0.0.0-testseed"
_seed_rt.mkdir(parents=True, exist_ok=True)
(_seed_rt / "placeholder").write_text("seed", encoding="utf-8")

CFG_DATA = {
    "account_backend": "slot",
    "slot_global_session_store": True,
    "slot_share_sessions_default": True,
}
cas.CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
cas.CONFIG_FILE.write_text(json.dumps(CFG_DATA), encoding="utf-8")
cas.CFG = cas.load_config()


def write_db(path, rows, state_donor=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    if state_donor and Path(state_donor).exists():
        s = sqlite3.connect(str(state_donor))
        d = sqlite3.connect(str(path))
        s.backup(d)
        s.close(); d.close()
    con = sqlite3.connect(str(path))
    con.execute(
        "CREATE TABLE IF NOT EXISTS threads ("
        "id TEXT PRIMARY KEY, title TEXT, cwd TEXT, model_provider TEXT, "
        "creator_account_id TEXT, creator_user_id TEXT, account_scoped INTEGER, "
        "created_at INTEGER, updated_at INTEGER, created_at_ms INTEGER, updated_at_ms INTEGER, "
        "archived INTEGER DEFAULT 0, rollout_path TEXT, source TEXT, thread_source TEXT)")
    for r in rows:
        rec = {"title": "t", "cwd": "/tmp/proj", "model_provider": "openai",
               "creator_account_id": "acct-x", "creator_user_id": "user-x", "account_scoped": 1,
               "created_at": 1, "updated_at": 2, "created_at_ms": 1000, "updated_at_ms": 2000,
               "archived": 0, "source": "cli", "thread_source": "user", **r}
        cols = list(rec.keys())
        con.execute(f"INSERT OR REPLACE INTO threads ({','.join(cols)}) VALUES ({','.join('?'*len(cols))})",
                    [rec[c] for c in cols])
    con.commit()
    con.close()


def make_history_db(home):
    con = sqlite3.connect(str(Path(home) / "thread_history_1.sqlite"))
    con.execute("CREATE TABLE IF NOT EXISTS thread_items (thread_id TEXT, item_id TEXT)")
    con.execute("CREATE TABLE IF NOT EXISTS thread_turns (thread_id TEXT, turn_id TEXT)")
    con.execute("CREATE TABLE IF NOT EXISTS thread_history_projection_state "
                "(thread_id TEXT PRIMARY KEY, a INTEGER, b INTEGER, c TEXT, d INTEGER)")
    con.execute("INSERT OR REPLACE INTO thread_history_projection_state VALUES (?,?,?,?,?)",
                ("proj-test", 1, 1, "", 0))
    con.commit()
    con.close()


T1 = "019d0001-1111-7111-8111-000000000001"
T2 = "019d0002-2222-7222-8222-000000000002"
TP = "019d0003-3333-7333-8333-000000000003"
TF = "019d0004-4444-7444-8444-000000000004"
TPRIV = "019d0005-5555-7555-8555-000000000005"
BASE_NAME = f"rollout-2026-12-20T10-00-00-{TP}.jsonl"


def jl(obj):
    return (json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")


def meta(tid, **extra):
    pay = {"id": tid, "session_id": tid, "cwd": "/tmp/proj", "model_provider": "openai",
           "creator_account_id": "acct-1", "creator_user_id": "user-1"}
    pay.update(extra)
    return jl({"type": "session_meta", "payload": pay})


def item(tag):
    return jl({"type": "response_item", "payload": {"tag": tag}})


# ---------- AC-1: slot_init symlinks vs private ----------
for sid in ("slot-01", "slot-02"):
    cas.slot_init(sid, email=f"{sid}@example.test")
    shome = cas._slot_home(sid)
    assert shome.joinpath("sessions").is_symlink(), f"{sid} sessions not symlink"
    assert shome.joinpath("archived_sessions").is_symlink(), f"{sid} archived not symlink"
    assert cas._home_uses_shared_sessions(shome)
    assert shome.joinpath("sessions").resolve() == cas._shared_sessions_dir().resolve()
    make_history_db(shome)
    write_db(shome / "state_5.sqlite", [])

cas.slot_init("slot-03", email="private@example.test", share_sessions=False)
h3 = cas._slot_home("slot-03")
assert not h3.joinpath("sessions").is_symlink() and h3.joinpath("sessions").is_dir()
priv_roll = h3 / "sessions" / "2026" / "12" / "20" / f"rollout-2026-12-20T11-00-00-{TPRIV}.jsonl"
priv_roll.parent.mkdir(parents=True, exist_ok=True)
priv_roll.write_bytes(meta(TPRIV) + item("private"))
assert not list(cas._shared_sessions_dir().glob(f"**/*{TPRIV}*.jsonl")), "private leaked into shared store"
write_db(h3 / "state_5.sqlite", [{"id": TPRIV, "rollout_path": str(priv_roll)}])
print("AC-1 init links / private dir OK")

# Turning share_sessions off via _slot_update_meta auto-unlinks shared symlinks:
cas.slot_init("slot-04", email="toggle@example.test")
cas._slot_update_meta("slot-04", {"share_sessions": False})
assert not cas._slot_home("slot-04") / "sessions" or not (cas._slot_home("slot-04") / "sessions").is_symlink()
cas._slot_update_meta("slot-04", {"share_sessions": True})
cas._slot_auto_link_global_sessions("slot-04", cas.CFG)
assert (cas._slot_home("slot-04") / "sessions").is_symlink()

# ---------- AC-2: plain base session shared with zero copy ----------
h1, h2 = cas._slot_home("slot-01"), cas._slot_home("slot-02")
p1 = h1 / "sessions" / "2026" / "12" / "20" / f"rollout-2026-12-20T10-00-00-{T1}.jsonl"
p1.parent.mkdir(parents=True, exist_ok=True)
p1.write_bytes(meta(T1) + item("u1") + item("a1"))
write_db(h1 / "state_5.sqlite", [{"id": T1, "rollout_path": str(p1), "creator_account_id": "acct-1"}])
write_db(h2 / "state_5.sqlite", [])

res = cas.slot_migrate_session("slot-01", "slot-02", T1, cfg=cas.CFG)
assert res["ok"], res
assert res.get("global_store") is True
shared_files_t1 = [p for p in cas._shared_sessions_dir().glob(f"**/*{T1}*.jsonl")]
assert len(shared_files_t1) == 1, shared_files_t1
canon_inode = shared_files_t1[0].stat().st_ino

con = sqlite3.connect(str(h2 / "state_5.sqlite"))
row = con.execute("SELECT rollout_path, creator_account_id, creator_user_id, account_scoped FROM threads WHERE id=?", (T1,)).fetchone()
con.close()
assert row and row[1] is None and row[2] is None and row[3] is None, row
assert Path(row[0]).is_absolute() and os.path.realpath(row[0]).startswith(str(cas._shared_sessions_dir().resolve()))
assert os.path.realpath(row[0]).endswith(".jsonl")
assert os.stat(row[0]).st_ino == canon_inode
# Converged source slot row (it also had a row for T1):
con = sqlite3.connect(str(h1 / "state_5.sqlite"))
r1 = con.execute("SELECT rollout_path FROM threads WHERE id=?", (T1,)).fetchone()[0]
con.close()
assert os.stat(r1).st_ino == canon_inode

# Idempotent repeat migrate: no duplicate canonical files, same inode.
res2 = cas.slot_migrate_session("slot-01", "slot-02", T1, cfg=cas.CFG)
assert res2["ok"], res2
assert len(list(cas._shared_sessions_dir().glob(f"**/*{T1}*.jsonl"))) == 1
assert cas._shared_dir_for_sub("sessions") and Path(row[0]).exists()
print("AC-2 plain base zero-copy + idempotent OK")

# ---------- AC-3: fork chain canonicalized once, converged, HC-4 no-op guards ----------
# Build base segment + fork tail for thread TF.
ts_base = f"rollout-2026-12-20T12-00-00-{TF}"
base_seg = h1 / "sessions" / "2026" / "12" / "20" / f"{ts_base}.jsonl"
base_lines = [meta(TF, creator_account_id="acct-1"), item("b0"), item("b1")]
base_seg.write_bytes(b"".join(base_lines))
ebo = sum(len(x) for x in base_lines)
e_ord = len(base_lines)

tail_name = f"rollout-2026-12-20T13-00-00-{TF}_019d9999-0000-7000-8000-0000000000aa.jsonl"
tail_seg = h1 / "sessions" / "2026" / "12" / "20" / tail_name
tail_seg.write_bytes(
    meta(TF, creator_account_id="acct-1",
         history_base={"thread_id": TF, "end_byte_offset": ebo, "end_ordinal_exclusive": e_ord})
    + item("f0") + item("f1"))

# Give slot-01 a threads row pointing to the tail, and slot-02 a stale row to tail too.
for hh in (h1, h2):
    write_db(hh / "state_5.sqlite",
             [{"id": TF, "rollout_path": str(tail_seg if hh == h1 else hh / "sessions" / "2026" / "12" / "20" / tail_name)}])

res_f = cas.slot_migrate_session("slot-01", "slot-02", TF, cfg=cas.CFG)
assert res_f["ok"], res_f
# Converged canonical path comes from the slots' DB rows and must live in shared store.
con = sqlite3.connect(str(h1 / "state_5.sqlite"))
con.close()
rp_rows = []
for hh in (h1, h2):
    c = sqlite3.connect(str(hh / "state_5.sqlite"))
    r = c.execute("SELECT rollout_path, creator_account_id FROM threads WHERE id=?", (TF,)).fetchone()
    c.close()
    assert r and Path(r[0]).exists(), r
    assert Path(r[0]).resolve().is_relative_to(cas._shared_sessions_dir().resolve()), r[0]
    assert r[1] is None, r
    rp_rows.append(Path(r[0]).resolve())
assert rp_rows[0] == rp_rows[1], rp_rows
flat_canon = rp_rows[0]
lines = flat_canon.read_bytes().splitlines()
head = json.loads(lines[0])["payload"]
assert head["id"] == TF, head
assert "history_base" not in head, head
for k in cas.SLOT_CREATOR_KEYS:
    assert k not in head, (k, head)
assert len(lines) == e_ord + 2, len(lines)  # base (meta+b0+b1) + tail minus dup meta (f0+f1)

# Idempotent repeat migrate of the fork: same single file, no duplicates.
cas.slot_migrate_session("slot-02", "slot-01", TF, cfg=cas.CFG)
c1 = sqlite3.connect(str(h1 / "state_5.sqlite"))
rp_again = c1.execute("SELECT rollout_path FROM threads WHERE id=?", (TF,)).fetchone()[0]
c1.close()
assert Path(rp_again).resolve() == rp_rows[0], (rp_again, rp_rows[0])

# HC-4: legacy mutators are no-ops on shared-symlink homes.
before_bytes = flat_canon.read_bytes()
kept, moved = cas._slot_quarantine_duplicate_rollouts(h1, TF)
assert kept is None and moved == [], (kept, moved)
ok_fl, flat_p, err_fl = cas._slot_flatten_fork_rollout(h1, TF)
assert ok_fl and flat_p is None, (ok_fl, flat_p, err_fl)
ok_rp, chg_rp, _ = cas._slot_repair_flat_meta_id(h1, TF)
assert ok_rp and chg_rp is False
assert flat_canon.read_bytes() == before_bytes, "canonical file modified by legacy helper"

# HC-4: strip_creator on same real file must not truncate it.
slot_view = h1 / "sessions" / "2026" / "12" / "20" / f"{ts_base}.jsonl"
c_ch, d_ch = cas._slot_strip_creator_rollout(flat_canon, slot_view)
assert (c_ch, d_ch) == (0, 0) and flat_canon.read_bytes() == before_bytes
print("AC-3 fork canonicalization + convergence + HC-4 guards OK")

# ---------- AC-5: bulk global-sessions migration with conflicts + daemon restore ----------
# Convert slots 05 and 06 from legacy real dirs.
for sid in ("slot-05", "slot-06"):
    cas.slot_init(sid, email=f"{sid}@example.test")
    cas._slot_unlink_global_sessions(sid)
    make_history_db(cas._slot_home(sid))

T5 = "019d0005-0000-7000-8000-000000000051"
T6 = "019d0006-0000-7000-8000-000000000061"
TC = "019d0007-0000-7000-8000-000000000071"
s5 = cas._slot_home("slot-05") / "sessions" / "2026" / "12" / "21"
s6 = cas._slot_home("slot-06") / "sessions" / "2026" / "12" / "21"
s5.mkdir(parents=True, exist_ok=True)
s6.mkdir(parents=True, exist_ok=True)
f5 = s5 / f"rollout-2026-12-21T08-00-00-{T5}.jsonl"
f5.write_bytes(meta(T5) + item("slot5"))
# Same relative filename different content in slot-06 -> conflict preserved, not overwritten.
conflict_rel = f"2026/12/21/rollout-2026-12-21T08-00-00-{T5}.jsonl"
cf5 = s5 / f"rollout-2026-12-21T08-00-00-{T5}.jsonl"
cf6 = cas._slot_home("slot-06") / "sessions" / conflict_rel
cf6.parent.mkdir(parents=True, exist_ok=True)
# Make slot-05 have TWO files: its main thread T5 and a colliding segment name.
coll_a = cas._slot_home("slot-05") / "sessions" / "2026" / "12" / "21" / f"rollout-2026-12-21T09-00-00-{TP}.jsonl"
coll_b = cas._slot_home("slot-06") / "sessions" / "2026" / "12" / "21" / f"rollout-2026-12-21T09-00-00-{TP}.jsonl"
coll_a.write_bytes(meta(TP) + item("from-5"))
coll_b.write_bytes(meta(TP) + item("from-6-different-content"))
f6 = s6 / f"rollout-2026-12-21T10-00-00-{T6}.jsonl"
f6.write_bytes(meta(T6) + item("slot6"))

write_db(cas._slot_home("slot-05") / "state_5.sqlite", [{"id": T5, "rollout_path": str(f5)}])
write_db(cas._slot_home("slot-06") / "state_5.sqlite", [{"id": T6, "rollout_path": str(f6)}])

# Mock daemon state: slot-05 is "running" before migration -> must be stopped & restarted.
stopped, started = [], []
cas.slot_daemon_running = lambda s, cfg=None: s == "slot-05" and s not in stopped
cas._slot_proc_pids = lambda s: [999999] if (s == "slot-05" and s not in stopped) else []
cas.slot_stop = lambda s, cfg=None, timeout=45: (stopped.append(s), True)[1]
def _fake_start(s, cfg=None, timeout=60):
    started.append(s)
    if s in stopped:
        # keep mock running state via marker list mutation not needed; return True
        pass
    return True
cas.slot_start = _fake_start

dry_plan = cas.slot_global_sessions_plan(cas.CFG)
assert "slot-05" in dry_plan["unlinked_slots"] and "slot-06" in dry_plan["unlinked_slots"], dry_plan
summary = cas.slot_enable_global_sessions(cas.CFG, slot_filter=["slot-05", "slot-06"])
assert summary["ok"] or summary["converted"], summary
assert set(summary["converted"]) == {"slot-05", "slot-06"}, summary
assert stopped == ["slot-05"] and started == ["slot-05"], (stopped, started)
for sid in ("slot-05", "slot-06"):
    hh = cas._slot_home(sid)
    assert hh.joinpath("sessions").is_symlink() and cas._home_uses_shared_sessions(hh), (
        sid, summary, os.path.lexists(str(hh / "sessions")),
        list(os.walk(str(hh / "sessions"))))
    con = sqlite3.connect(str(hh / "state_5.sqlite"))
    rps = [r[0] for r in con.execute("SELECT rollout_path FROM threads").fetchall()]
    con.close()
    assert rps and all(Path(p).exists() for p in rps), rps
# Conflicting file preserved under dedupe-conflicts (both contents survive somewhere):
all_bytes = [p.read_bytes() for p in cas._shared_sessions_root().glob("**/rollout-*.jsonl")]
assert any(b"from-5" in b for b in all_bytes)
assert any(b"from-6-different-content" in b for b in all_bytes)
print("AC-5 bulk conversion + conflicts + daemon restore OK")

# ---------- AC-6: host destination keeps legacy independent copy ----------
host_home = Path.home() / ".codex"
host_home.mkdir(parents=True, exist_ok=True)
src_state = cas._slot_home("slot-01") / "state_5.sqlite"
shutil.copy2(src_state, host_home / "state_5.sqlite")
# Remove host thread T1 row so legacy migration creates it fresh; host sessions is a real dir.
hc = sqlite3.connect(str(host_home / "state_5.sqlite"))
hc.execute("DELETE FROM threads")
hc.commit(); hc.close()
(host_home / "sessions").mkdir(exist_ok=True)
res_h = cas.slot_migrate_session("slot-01", "host", T1, cfg=cas.CFG)
assert res_h["ok"], res_h
assert not (host_home / "sessions").is_symlink(), "host sessions must never become a symlink"
hc = sqlite3.connect(str(host_home / "state_5.sqlite"))
hrp = hc.execute("SELECT rollout_path FROM threads WHERE id=?", (T1,)).fetchone()[0]
hc.close()
assert str(hrp).startswith(str(host_home)), hrp
assert Path(hrp).exists() and not os.path.islink(Path(hrp).parent)
print("AC-6 host legacy materialization OK")

print("ALL GLOBAL SESSION STORE TESTS PASSED")
