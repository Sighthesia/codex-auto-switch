"""slot import-legacy: legacy CC Switch accounts -> archived slot shells + stats."""
import importlib.machinery
import importlib.util
import json
import os
import sqlite3
import tempfile
import time
from pathlib import Path

_tmp = Path(tempfile.mkdtemp(prefix="cas-legacy-import-test-"))
os.environ["CODEX_AUTO_SWITCH_STATE_DIR"] = str(_tmp / "state")
os.environ["CODEX_AUTO_SWITCH_CONFIG"] = str(_tmp / "config.json")
os.environ["CODEX_SLOTS_DIR"] = str(_tmp / "slots")
os.environ["CC_SWITCH_DB"] = str(_tmp / "cc.db")
os.environ["CC_SWITCH_OAUTH_JSON"] = str(_tmp / "oauth.json")

ROOT = Path(__file__).resolve().parent.parent
loader = importlib.machinery.SourceFileLoader("cas_legacy", str(ROOT / "codex-auto-switch"))
spec = importlib.util.spec_from_loader("cas_legacy", loader)
cas = importlib.util.module_from_spec(spec)
loader.exec_module(cas)
cas.log = lambda *a, **k: None

# Keep slot_init from copying multi-GB host runtime releases into /tmp tmpfs.
import atexit
import shutil
_seed_rt = cas.STATE_DIR / "runtime" / "releases" / "0.0.0-testseed"
_seed_rt.mkdir(parents=True, exist_ok=True)
(_seed_rt / "placeholder").write_text("seed", encoding="utf-8")
atexit.register(lambda: shutil.rmtree(_tmp, ignore_errors=True))

now = time.time()
CFG = Path(os.environ["CODEX_AUTO_SWITCH_CONFIG"])
CFG.write_text(json.dumps({
    "language": "zh", "account_backend": "slot",
    "slot_proxy_mode_default": "shared",
    "slot_shared_proxy_url": "http://127.0.0.1:10808",
    "accounts": {"old-prov-1": {
        "archived": True, "archived_at": now - 500,
        "disabled_reason": "capacity", "disabled_at": now - 700,
        "shelved": True, "shelved_at": now - 650}},
}, ensure_ascii=False), encoding="utf-8")

# legacy CC DB + OAuth store
con = sqlite3.connect(str(_tmp / "cc.db"))
con.execute("CREATE TABLE providers (id TEXT, app_type TEXT, name TEXT, meta TEXT, "
            "category TEXT, created_at INTEGER)")
rows = [
    ("old-prov-1", "codex", "OpenAI Official (alice@example.com)",
     json.dumps({"authBinding": {"accountId": "aid1"}}), "official",
     int((now - 600) * 1000)),
    ("old-prov-1b", "codex", "OpenAI Official (alice@example.com)",
     json.dumps({"authBinding": {"accountId": "aid1"}}), "official",
     int((now - 86400 * 40) * 1000)),
    ("old-prov-2", "codex", "OpenAI Official (bob@example.com)",
     json.dumps({"usage_script": {}}), "official",
     int((now - 86400 * 40) * 1000)),
    ("old-prov-3", "codex", "OpenAI Official (existing@example.com)",
     json.dumps({"authBinding": {"accountId": "aid3"}}), "official",
     int(now * 1000)),
]
con.executemany("INSERT INTO providers VALUES (?,?,?,?,?,?)", rows)
con.commit()
con.close()
Path(os.environ["CC_SWITCH_OAUTH_JSON"]).write_text(json.dumps({
    "version": 1,
    "accounts": {
        "aid1": {"account_id": "aid1", "email": "alice@example.com",
                 "chatgpt_account_id": "chatgpt-alice"},
        "aid2": {"account_id": "aid2", "email": "carol@example.com",
                 "chatgpt_account_id": "chatgpt-carol",
                 "authenticated_at": now - 86400 * 20},
        "aid3": {"account_id": "aid3", "email": "existing@example.com",
                 "chatgpt_account_id": "chatgpt-existing"},
    },
}), encoding="utf-8")

cas.CFG = cas.load_config()
cas.slot_init("slot-01", email="existing@example.com", account_id="chatgpt-existing")

# old state: counters + histories keyed by legacy provider id
STATE = Path(os.environ["CODEX_AUTO_SWITCH_STATE_DIR"])
STATE.mkdir(parents=True, exist_ok=True)
cas.STATE_FILE.write_text(json.dumps({
    "account_events": {"old-prov-1": {
        "switches_to": 3, "degraded_marks": 2, "last_mark_at": now - 60,
        "last_mark_reason": "degraded"}},
    "switch_history": [[now - 60, "auto", "old-prov-1"]],
    "mark_history": [[now - 60, "old-prov-1", "degraded"]],
}), encoding="utf-8")
# old degrade-check evidence matched by email
CHECKS = STATE / "checks"
CHECKS.mkdir(parents=True, exist_ok=True)
(CHECKS / "check-old-alice.json").write_text(json.dumps({
    "verdict": "healthy", "layers": {}, "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ"),
    "account_email": "alice@example.com", "account_suffix": "1234",
}), encoding="utf-8")

# ---- dry run ---------------------------------------------------------------
dry = cas._slot_import_legacy(cas.CFG, dry_run=True)
assert dry["accounts"] == 4, dry
assert len(dry["imported"]) == 3 and dry["dry_run"], dry
assert [s["email"] for s in dry["skipped"]] == ["existing@example.com"], dry
assert not (Path(os.environ["CODEX_SLOTS_DIR"]) / "slot-02").exists()

# ---- real import -----------------------------------------------------------
res = cas._slot_import_legacy(cas.CFG, dry_run=False)
assert res["accounts"] == 4 and len(res["imported"]) == 3, res
assert res["backup"] and Path(res["backup"], "config.json").exists(), res
by_email = {it["email"]: it["slot_id"] for it in res["imported"]}
assert set(by_email) == {"alice@example.com", "bob@example.com", "carol@example.com"}, by_email
alice_sid = by_email["alice@example.com"]
raw = json.loads(CFG.read_text(encoding="utf-8"))
acfg = cas.account_cfg_for({"id": alice_sid, "name": alice_sid}, cas.load_config())
assert acfg.get("archived") is True and acfg.get("archive_reason") == "legacy-import", acfg
assert abs(float(acfg.get("archived_at") or 0) - (now - 500)) < 2, acfg
assert acfg.get("disabled_reason") == "capacity", acfg
assert abs(float(acfg.get("disabled_at") or 0) - (now - 700)) < 2, acfg
assert acfg.get("shelved") is True, acfg
assert abs(float(acfg.get("shelved_at") or 0) - (now - 650)) < 2, acfg
meta = cas._load_slot_meta(alice_sid)
assert meta.get("disabled_reason") == "capacity", meta
assert abs(float(meta.get("shelved_at") or 0) - (now - 650)) < 2, meta
assert meta["account_email"] == "alice@example.com"
assert meta["account_id"] == "chatgpt-alice", meta
assert meta["enabled"] is False
# created_at from the OLDEST card (deduped across duplicate cards)
assert meta["created_at"].startswith(time.strftime("%Y-%m-%d", time.gmtime(now - 86400 * 40))), meta
# other imports keep existing keys untouched
assert raw["accounts"].get("old-prov-1", {}).get("archived") is True

# OAuth-only legacy account (no provider card) falls back to auth timestamp
carol_sid = by_email["carol@example.com"]
carol_meta = cas._load_slot_meta(carol_sid)
assert carol_meta["created_at"].startswith(
    time.strftime("%Y-%m-%d", time.gmtime(now - 86400 * 20))), carol_meta
# archived page data helper exposes restored legacy fields
arc_rows = cas._archived_accounts_data(
    cas.load_config(), st=json.loads(cas.STATE_FILE.read_text(encoding="utf-8")),
    now=now)
arc_alice = next(r for r in arc_rows if r["id"] == alice_sid)
assert arc_alice["kind"] == "degraded", arc_alice
assert arc_alice["shelved_at"] is not None and arc_alice["created_at"] is not None
assert arc_alice["quiet_at"] == arc_alice["archive_display_at"], arc_alice
assert arc_alice["idle_sec"] is not None and arc_alice["idle_sec"] > 0
arc_carol = next(r for r in arc_rows if r["id"] == carol_sid)
assert arc_carol["kind"] == "plain", arc_carol

# counters + histories migrated to the new slot id
st = json.loads(cas.STATE_FILE.read_text(encoding="utf-8"))
ev = (st.get("account_events") or {}).get(alice_sid) or {}
assert ev.get("switches_to") == 3 and ev.get("degraded_marks") == 2, ev
assert any(e[2] == alice_sid for e in st.get("switch_history") or []), st.get("switch_history")
assert any(e[1] == alice_sid for e in st.get("mark_history") or []), st.get("mark_history")
assert cas.switch_history_stats(st, now)["total"] >= 1

# old detection evidence is matched by email on the imported account
res_all, _cands, _fc = cas.scan_candidates_cached(cas.load_config())
row = next((q for q in res_all if q.get("id") == alice_sid), {"id": alice_sid, "name": alice_sid})
detail = cas._account_detail_data(row, cas.load_config(), st=st)
assert detail["state_key"] == "st_archived", detail.get("state_key")
assert detail.get("archived") is True
checks = cas._account_checks_for(detail["email"], "")
assert len(checks) == 1 and checks[0].get("verdict") == "healthy", checks
rows = cas._account_detail_rows(detail, cas.load_config())
kvs = {r["label"]: r["value"] for r in rows if r.get("kind") == "kv"}
assert kvs.get("归档") and "legacy-import" in kvs["归档"], kvs
assert any(r.get("kind") == "section" and r.get("title") == "检测" for r in rows)

# idempotent: a second run skips all legacy accounts
res2 = cas._slot_import_legacy(cas.load_config(), dry_run=False)
assert len(res2["imported"]) == 0 and len(res2["skipped"]) == 4, res2

# report includes imported archived accounts in totals
from importlib import reload as _reload  # noqa: F401
rep = cas._pool_report_data(cas.load_config(), st=st, days=30, now=now)
assert rep["totals"]["all"] == 4 and rep["totals"]["archived"] == 3, rep["totals"]
assert rep["long_stats"]["adds"]["total"] == 4, rep["long_stats"]
print("ALL SLOT LEGACY IMPORT TESTS PASSED")
