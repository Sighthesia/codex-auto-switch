"""Quota snapshot cache: transient failures must not poison the long TTL,
last-good rows survive a failed retry, and concurrent refresh triggers do not
roll back newer data or reuse a mismatched recent-cache key."""
import concurrent.futures
import importlib.machinery
import importlib.util
import json
import os
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_tmp = Path(tempfile.mkdtemp(prefix="cas-quota-cache-test-"))
os.environ["CODEX_AUTO_SWITCH_STATE_DIR"] = str(_tmp / "state")
os.environ["CODEX_AUTO_SWITCH_CONFIG"] = str(_tmp / "config.json")
os.environ["CODEX_SLOTS_DIR"] = str(_tmp / "slots")

loader = importlib.machinery.SourceFileLoader(
    "cas_quota_cache", str(ROOT / "codex-auto-switch"))
spec = importlib.util.spec_from_loader("cas_quota_cache", loader)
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

cas.CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
cas.CONFIG_FILE.write_text(json.dumps({
    "account_backend": "slot",
    "quota_cache_ttl_sec": 120,
    "slot_shared_proxy_url": "http://127.0.0.1:10808",
    "language": "zh",
}, ensure_ascii=False), encoding="utf-8")
cfg = cas.load_config()
cas.CFG = cfg

for sid, email in (("slot-01", "one@example.test"),
                   ("slot-02", "two@example.test"),
                   ("slot-03", "three@example.test"),
                   ("slot-04", "four@example.test")):
    cas.slot_init(sid, email=email, account_id=f"acct-{sid}",
                  proxy_mode="shared")
    if sid != "slot-04":
        cas._slot_write_auth(sid, {"tokens": {
            "access_token": f"tok-{sid}", "refresh_token": f"ref-{sid}",
            "account_id": f"acct-{sid}"}})

# slot-03 archived, slot-04 remains an incomplete half-created slot (no auth)
m3 = cas._load_slot_meta("slot-03")
m3["archived"] = True
m3["archived_at"] = time.time()
m3["archive_reason"] = "tui-x"
cas._save_slot_meta("slot-03", m3)

now = time.time()
iso = lambda ts: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def row(pid, ok=True, five=10.0, seven=20.0, resets_in=4 * 3600,
        queried_at=None):
    return {"id": pid, "name": pid, "ok": ok, "five": five if ok else None,
            "seven": seven if ok else None,
            "resets5": iso(now + resets_in) if ok else None,
            "resets7": iso(now + 3 * 86400) if ok else None,
            "queried_at": now if queried_at is None else queried_at,
            "current": pid == "slot-01", "error": None if ok else "URLError: SSL EOF",
            "snap_state": "st_current" if pid == "slot-01" else "st_usable"}


# ---- 1. active transient failure caps the snapshot TTL at fallback_ttl ----
ok1 = row("slot-01")
fail2 = row("slot-02", ok=False)
arch_fail = row("slot-03", ok=False)
inc_fail = row("slot-04", ok=False)
inc_fail["error"] = "slot auth.json missing access_token/account_id"
inc_fail["snap_state"] = "st_incomplete"
assert cas._snapshot_row_retryable(fail2, cfg)
assert not cas._snapshot_row_retryable(arch_fail, cfg)
assert not cas._snapshot_row_retryable(inc_fail, cfg)
assert cas._snapshot_retryable_ids([ok1, fail2, arch_fail, inc_fail], cfg) == ["slot-02"]
vu = cas._snapshot_valid_until([ok1, fail2], now, 120, cfg=cfg)
assert abs(vu - (now + 120)) < 1, vu
# terminal failures do not shorten the reset-anchored TTL
vu_t = cas._snapshot_valid_until([ok1, arch_fail, inc_fail], now, 120, cfg=cfg)
assert vu_t > now + 3600, vu_t

# ---- 2. an old snapshot stored with the buggy long valid_until is re-derived ----
cas._write_quota_snapshot_payload({
    "saved_at": now, "valid_until": now + 4 * 3600,
    "queried_at_max": now, "candidates": ["slot-01"],
    "results": [dict(ok1), dict(fail2), dict(arch_fail), dict(inc_fail)],
})
snap = cas._load_quota_snapshot(fallback_ttl=120, cfg=cfg)
assert snap is not None
assert snap[3] <= now + 121, snap[3]

# ---- 3. failed refresh preserves last-good row but keeps TTL short ----
cas._write_quota_snapshot_payload({"saved_at": 0, "results": []})
cas._save_quota_snapshot(
    [dict(ok1), row("slot-02", five=30.0, seven=40.0),
     dict(arch_fail), dict(inc_fail)],
    [dict(ok1)], fallback_ttl=120, cfg=cfg)
fail_again = row("slot-02", ok=False)
fail_again["queried_at"] = None
cas._save_quota_snapshot(
    [dict(ok1), fail_again, dict(arch_fail), dict(inc_fail)],
    [dict(ok1)], fallback_ttl=120, cfg=cfg)
snap = cas._load_quota_snapshot(fallback_ttl=120, cfg=cfg)
by = {q["id"]: q for q in snap[1]}
p2 = by["slot-02"]
assert p2["ok"] is True and p2["five"] == 30.0 and p2["seven"] == 40.0, p2
assert p2.get("fetch_error") and p2.get("fetch_error_at")
assert snap[3] <= time.time() + 121, snap[3]

# ---- 4. newer on-disk row from another trigger is not rolled back ----
fresh = row("slot-01", five=11.0, queried_at=now + 20)
cas._save_quota_snapshot(
    [fresh, row("slot-02", five=30.0), dict(arch_fail), dict(inc_fail)],
    [fresh], fallback_ttl=120, cfg=cfg)
stale = row("slot-01", five=99.0, queried_at=now + 5)
cas._save_quota_snapshot(
    [stale, row("slot-02", five=30.0), dict(arch_fail), dict(inc_fail)],
    [], fallback_ttl=120, cfg=cfg)
snap = cas._load_quota_snapshot(fallback_ttl=120, cfg=cfg)
assert {q["id"]: q for q in snap[1]}["slot-01"]["five"] == 11.0

# ---- 5. concurrent snapshot writers leave valid JSON and no lost rows ----
base = [row("slot-01", five=10.0), row("slot-02", five=20.0),
        dict(arch_fail), dict(inc_fail)]
cas._save_quota_snapshot(base, [], fallback_ttl=120, cfg=cfg)
def _writer(i):
    rows = [row("slot-01", five=float(i), queried_at=now + 100 + i),
            row("slot-02", five=20.0), dict(arch_fail), dict(inc_fail)]
    cas._save_quota_snapshot(rows, [], fallback_ttl=120, cfg=cfg)
with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
    list(ex.map(_writer, range(1, 25)))
snap = cas._load_quota_snapshot(fallback_ttl=120, cfg=cfg)
assert snap and {q["id"] for q in snap[1]} == {
    "slot-01", "slot-02", "slot-03", "slot-04"}

# ---- 6. slot recent-quota cache key matches what _slot_quota reads ----
cas._QUOTA_RECENT.clear()
calls = []
def fake_slot_cli(pid, cfg=None):
    calls.append(pid)
    return dict(row(pid, five=42.0))
orig_cli = cas._slot_quota_cli
cas._slot_quota_cli = fake_slot_cli
try:
    q1 = cas.query_one_live("slot-01")
    assert q1["five"] == 42.0 and calls == ["slot-01"]
    q2 = cas.cc_quota("slot-01", max_age=60, cfg=cfg)
    assert q2["five"] == 42.0 and calls == ["slot-01"], calls
    # _live_quota_raw reuses a successful recent slot row within the window
    cas.official_providers = lambda: [("slot-01", "slot-01")]
    raw = cas._live_quota_raw()
    assert raw and raw[0]["five"] == 42.0 and calls == ["slot-01"], calls
finally:
    cas._slot_quota_cli = orig_cli

# ---- 7. inactive accounts are skipped without network requests ----
def _slot_mode_set(sid, **patch):
    meta = cas._load_slot_meta(sid)
    meta.update(patch)
    cas._save_slot_meta(sid, meta)

# slot-03 archived, slot-04 incomplete; make slot-02 shelved
_slot_mode_set("slot-02", shelved=True, shelved_at=time.time())
cas.official_providers = lambda: [
    ("slot-01", "slot-01"), ("slot-02", "slot-02"),
    ("slot-03", "slot-03"), ("slot-04", "slot-04")]
net_calls = []
def fake_cli2(pid, cfg=None):
    net_calls.append(pid)
    return dict(row(pid, five=33.0))
cas._QUOTA_RECENT.clear()
orig_cli2 = cas._slot_quota_cli
cas._slot_quota_cli = fake_cli2
try:
    raw = cas._live_quota_raw(cfg)
    assert net_calls == ["slot-01"], net_calls
    by_raw = {q["id"]: q for q in raw}
    assert by_raw["slot-01"]["ok"] is True
    assert by_raw["slot-02"]["skipped_inactive"] == "shelved"
    assert by_raw["slot-03"]["skipped_inactive"] == "archived"
    assert by_raw["slot-04"]["skipped_inactive"] == "incomplete"
finally:
    cas._slot_quota_cli = orig_cli2
    _slot_mode_set("slot-02", shelved=None, shelved_at=None)

# ---- 8. switching patches snapshot marker instead of deleting/full rescan ----
cas._QUOTA_RECENT.clear()
cas._slot_quota_cli = lambda pid, cfg=None: dict(row(pid, five=7.0))
try:
    snap_rows = [row("slot-01", five=10.0, queried_at=now + 1000),
                 row("slot-02", five=20.0, queried_at=now + 1000),
                 dict(arch_fail), dict(inc_fail)]
    cas._save_quota_snapshot(snap_rows, [dict(snap_rows[1])],
                             fallback_ttl=120, cfg=cfg)
    cand2 = row("slot-02", five=25.0, queried_at=now + 1100)
    assert cas._patch_quota_snapshot_current("slot-02", cand2, cfg)
    snap = cas._load_quota_snapshot(fallback_ttl=120, cfg=cfg)
    by = {q["id"]: q for q in snap[1]}
    assert by["slot-02"]["current"] is True and by["slot-01"]["current"] is False
    assert by["slot-02"]["five"] == 25.0
    assert set(by) == {"slot-01", "slot-02", "slot-03", "slot-04"}
    assert by["slot-01"]["five"] == 10.0  # other rows kept

    # ---- 9. config-only changes re-freeze snapshot without network ----
    _slot_mode_set("slot-02", enabled=False, disabled_reason="degraded")
    before_calls = len(net_calls)
    assert cas._revalidate_quota_snapshot(cfg)
    snap = cas._load_quota_snapshot(fallback_ttl=120, cfg=cfg)
    by = {q["id"]: q for q in snap[1]}
    assert by["slot-02"]["snap_state"] == "st_disabled_mark", by["slot-02"].get("snap_state")
    assert len(net_calls) == before_calls
finally:
    _slot_mode_set("slot-02", enabled=True, disabled_reason=None)
    cas._slot_quota_cli = orig_cli2

print("QUOTA CACHE RETRY TESTS PASSED")
