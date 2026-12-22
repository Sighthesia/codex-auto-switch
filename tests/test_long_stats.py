"""Long-term stats: retention, switch/add/dead month & total counts, detail windows."""
import importlib.machinery
import importlib.util
import json
import os
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_tmp = Path(tempfile.mkdtemp(prefix="cas-long-stats-test-"))
os.environ["CODEX_AUTO_SWITCH_STATE_DIR"] = str(_tmp / "state")
os.environ["CODEX_AUTO_SWITCH_CONFIG"] = str(_tmp / "config.json")
os.environ["CC_SWITCH_DB"] = str(_tmp / "missing-cc.db")

loader = importlib.machinery.SourceFileLoader("cas_ls", str(ROOT / "codex-auto-switch"))
spec = importlib.util.spec_from_loader("cas_ls", loader)
cas = importlib.util.module_from_spec(spec)
loader.exec_module(cas)

now = time.time()
lt = time.localtime(now)
day0 = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))
week0 = day0 - lt.tm_wday * 86400
month0 = time.mktime((lt.tm_year, lt.tm_mon, 1, 0, 0, 0, 0, 0, -1))

# Retention is long-term (>= 10 years), not a 90-day ring.
assert cas.SWITCH_HISTORY_RETENTION_SEC >= 3650 * 86400
assert cas.MARK_HISTORY_RETENTION_SEC >= 3650 * 86400

# ---- switch_history: [ts, kind, pid], month/total, per-account windows -----
st = {}
cas._record_switch_history(st, "auto", now - 60, pid="a1")
cas._record_switch_history(st, "manual", now - 3 * 86400, pid="a2")
old_ts = now - 120 * 86400
st["switch_history"].append([old_ts, "manual", "a1"])  # older than 90 days must survive
hist = cas._switch_history_normalize(st.get("switch_history"), now)
assert len(hist) == 3 and hist[0][2] == "a1", hist

stats = cas.switch_history_stats(st, now)
assert stats["today"] == 1 and stats["week"] == sum(1 for t in (now - 60, now - 3 * 86400) if t >= week0), stats
assert stats["total"] == 3, stats
assert stats["month"] == sum(1 for t in (now - 60, now - 3 * 86400, old_ts) if t >= month0), stats
assert stats["today_auto"] == 1 and stats["today_manual"] == 0, stats

w = cas._account_window_stats({"switch_history": st["switch_history"],
                               "mark_history": [[now - 60, "a1", "degraded"]],
                               "account_events": {"a1": {"switches_to": 5}}},
                              "a1", now)
assert w["switches"]["today"] == 1 and w["switches"]["total"] == 5, w
assert w["marks"]["week"] == 1 and w["marks"]["month"] == 1 and w["marks"]["total"] == 1, w

# save_state union keeps pid and does not drop history written by another process
cas.STATE_DIR.mkdir(parents=True, exist_ok=True)
cas.STATE_FILE.write_text(json.dumps({
    "switch_history": [[now - 30, "manual", "a2"]],
    "switch_times": [now - 30],
}), encoding="utf-8")
cas.save_state({"switch_history": [[now - 60, "auto", "a1"]],
                "switch_times": [now - 60]})
disk = json.loads(cas.STATE_FILE.read_text(encoding="utf-8"))
got = {(round(t, 0), k, p) for t, k, p in disk["switch_history"]}
assert (round(now - 60, 0), "auto", "a1") in got, disk
assert (round(now - 30, 0), "manual", "a2") in got, disk

# ---- _overview_add_stats (cc-switch login_at proxy + slot created_at) -----
cfg_cc = {"account_backend": "cc-switch"}
res_add = [{"id": "a1", "login_at": now - 60},
           {"id": "a2", "login_at": now - 40 * 86400}]
ad = cas._overview_add_stats(cfg_cc, now, res_add)
assert ad == {"week": 1, "month": 1, "total": 2}, ad

_orig_slot = (cas._is_slot_backend, cas._slot_ids, cas._load_slot_meta, cas._slot_share_sessions)
try:
    cas._is_slot_backend = lambda cfg=None: True
    iso = lambda ts: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))
    metas = {"slot-01": {"created_at": iso(now - 60)},
             "slot-02": {"created_at": iso(month0 - 86400) if False else "2020-01-01T00:00:00Z"}}
    cas._slot_ids = lambda: list(metas)
    cas._load_slot_meta = lambda sid: metas.get(sid)
    cas._slot_share_sessions = lambda sid, cfg=None: True
    ad2 = cas._overview_add_stats({"account_backend": "slot"}, now, [])
    assert ad2["total"] == 2 and ad2["week"] == 1, ad2
finally:
    cas._is_slot_backend, cas._slot_ids, cas._load_slot_meta, cas._slot_share_sessions = _orig_slot

# ---- _overview_dead_stats: archived + marked + expired; week/month/total ---
cfg = {"accounts": {
    "ar": {"archived": True, "archived_at": now - 60},
    "mk": {"enabled": False, "disabled_reason": "degraded", "disabled_at": now - 3 * 86400},
    "sh": {"shelved": True, "shelved_at": now - 60},
}}
res = [
    {"id": "ar", "ok": True, "five": 10},
    {"id": "mk", "ok": True, "five": 10},
    {"id": "ex", "ok": False, "error": "Refresh Token 失效或已过期"},
    {"id": "sh", "ok": True, "five": 10},
]
ds = cas._overview_dead_stats(cfg, res, now)
assert ds["total"] == 3, ds
assert ds["archived"] == 1 and ds["marked"] == 1 and ds["expired"] == 1, ds
assert ds["week"] == sum(1 for t in (now - 60, now - 3 * 86400) if t >= week0), ds
assert ds["month"] == sum(1 for t in (now - 60, now - 3 * 86400) if t >= month0), ds  # expired has no timestamp

print("ALL LONG STATS TESTS PASSED")
