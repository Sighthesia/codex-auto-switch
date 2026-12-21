"""TUI live refresh from local Codex rollout records (no network request)."""
import importlib.machinery
import importlib.util
import json
import os
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_tmp = Path(tempfile.mkdtemp(prefix="cas-local-quota-test-"))
os.environ["CODEX_AUTO_SWITCH_STATE_DIR"] = str(_tmp / "state")
os.environ["CODEX_AUTO_SWITCH_CONFIG"] = str(_tmp / "config.json")
os.environ["CODEX_SLOTS_DIR"] = str(_tmp / "slots")

loader = importlib.machinery.SourceFileLoader(
    "cas_local_quota", str(ROOT / "codex-auto-switch"))
spec = importlib.util.spec_from_loader("cas_local_quota", loader)
cas = importlib.util.module_from_spec(spec)
loader.exec_module(cas)
cas.log = lambda *a, **k: None

SLOT_CFG = {"account_backend": "slot", "language": "zh"}
now = time.time()

# ---- config knobs ----
assert cas.DEFAULT_CONFIG["tui_live_refresh_source"] == "local"
assert cas._valid_value("tui_live_refresh_source", "local")
assert cas._valid_value("tui_live_refresh_source", "live")
assert not cas._valid_value("tui_live_refresh_source", "api")
assert cas.TUI_LIVE_SOURCES == ("local", "live")


def token_line(pct5, pct7, reset5, reset7, ts="2026-12-21T08:11:04.243Z",
               w5=300, w7=10080):
    return json.dumps({
        "timestamp": ts, "type": "event_msg",
        "payload": {"type": "token_count", "info": {},
                    "rate_limits": {
                        "limit_id": "codex",
                        "primary": ({"used_percent": pct5, "window_minutes": w5,
                                     "resets_at": reset5} if pct5 is not None else None),
                        "secondary": ({"used_percent": pct7, "window_minutes": w7,
                                       "resets_at": reset7} if pct7 is not None else None),
                        "credits": {"has_credits": False},
                    }}})


def write_rollout(slot, name, lines, mtime=None):
    d = _tmp / "slots" / slot / "codex-home" / "sessions" / "2026" / "12" / "21"
    d.mkdir(parents=True, exist_ok=True)
    p = d / name
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    if mtime is not None:
        os.utime(p, (mtime, mtime))
    return p


def write_meta(slot, label, email):
    sdir = _tmp / "slots" / slot
    sdir.mkdir(parents=True, exist_ok=True)
    (sdir / "slot.json").write_text(json.dumps({
        "slot_id": slot, "label": label, "account_email": email,
        "proxy_mode": "direct", "enabled": True}), encoding="utf-8")


# ---- direct mapping: standard 5h + 7d windows ----
rl = {"primary": {"used_percent": 55.0, "window_minutes": 300,
                  "resets_at": now + 3600},
      "secondary": {"used_percent": 9.0, "window_minutes": 10080,
                    "resets_at": now + 7200}}
row = cas._quota_row_from_rate_limits("slot-01", rl, "2026-12-21T08:11:04.243Z",
                                      cfg=SLOT_CFG)
assert row["ok"] is True and row["source"] == "local"
assert row["five"] == 55.0 and row["seven"] == 9.0, row
assert row["resets5"].endswith("Z") and row["resets7"].endswith("Z")
assert abs(row["queried_at"] - 1797840664.243) < 0.01, row["queried_at"]
assert row["slot_id"] == "slot-01"

# ---- rolled-over window: past reset zeroes usage ----
rl_old = {"primary": {"used_percent": 85.0, "window_minutes": 300,
                      "resets_at": now - 60},
          "secondary": {"used_percent": 13.0, "window_minutes": 10080,
                        "resets_at": now + 7200}}
row_old = cas._quota_row_from_rate_limits("slot-01", rl_old, None, cfg=SLOT_CFG)
assert row_old["five"] == 0.0 and row_old["resets5"] is None, row_old
assert row_old["seven"] == 13.0 and row_old["resets7"] is not None

# ---- weekly-only workspace normalises five to 0 ----
rl_week = {"primary": None,
           "secondary": {"used_percent": 40.0, "window_minutes": 10080,
                         "resets_at": now + 7200}}
row_week = cas._quota_row_from_rate_limits("slot-01", rl_week, None, cfg=SLOT_CFG)
assert row_week["five"] == 0.0 and row_week["seven"] == 40.0, row_week
assert row_week["quota_window"] == "seven_day_only"

# ---- unusable block (all null windows, e.g. premium) -> None ----
rl_null = {"limit_id": "premium", "primary": None, "secondary": None}
assert cas._quota_row_from_rate_limits("slot-01", rl_null, None, cfg=SLOT_CFG) is None
assert cas._rollout_rate_limits_usable(rl_null) is False

# ---- local_quota_for: newest rollout with usable data wins ----
write_meta("slot-21", "Acct A", "a@example.test")
write_rollout("slot-21", "rollout-old.jsonl", [
    json.dumps({"timestamp": "2026-12-21T07:00:00Z", "type": "session_meta",
                "payload": {"id": "x"}}),
    token_line(85.0, 13.0, now + 3600, now + 7200, ts="2026-12-21T07:10:00.000Z"),
    token_line(55.0, 9.0, now + 3600, now + 7200, ts="2026-12-21T08:11:04.243Z"),
], mtime=now - 600)
got = cas.local_quota_for("slot-21", cfg=SLOT_CFG)
assert got and got["name"] == "Acct A" and got["id"] == "slot-21", got
assert got["five"] == 55.0 and got["seven"] == 9.0, got
assert abs(got["queried_at"] - 1797840664.243) < 0.01

# newest file has only unusable rate_limits -> falls back to older usable file
write_rollout("slot-21", "rollout-new.jsonl", [
    json.dumps({"timestamp": "2026-12-21T09:00:00Z", "type": "event_msg",
                "payload": {"type": "token_count", "info": {},
                            "rate_limits": rl_null}}),
], mtime=now - 10)
got2 = cas.local_quota_for("slot-21", cfg=SLOT_CFG)
assert got2 and got2["five"] == 55.0, got2

# newest usable event > 1 MiB from EOF still found by tail expansion
big = [token_line(42.0, 8.0, now + 3600, now + 7200, ts="2026-12-21T10:00:00.000Z")]
big += [json.dumps({"type": "response_item", "payload": {"text": "x" * 200}})
        for _ in range(7000)]
p_big = write_rollout("slot-21", "rollout-big.jsonl", big, mtime=now - 5)
assert p_big.stat().st_size > 1024 * 1024
got3 = cas.local_quota_for("slot-21", cfg=SLOT_CFG)
assert got3 and got3["five"] == 42.0, got3

# ---- missing slot / no sessions -> None (no exception, no request) ----
assert cas.local_quota_for("slot-22", cfg=SLOT_CFG) is None
write_meta("slot-23", "Empty", "e@example.test")
assert cas.local_quota_for("slot-23", cfg=SLOT_CFG) is None

# ---- merge helper skips identical local readings (no snapshot churn) ----
cas.account_profile = lambda pid, name="": {
    "email": f"{pid}@example.test", "plan": "plus",
    "login_at": 11, "providers": 1}
base = {"id": "slot-21", "name": "Acct A", "ok": True, "five": 55.0, "seven": 9.0,
        "resets5": got["resets5"], "resets7": got["resets7"],
        "queried_at": got["queried_at"], "source": "local", "current": True}
rows = [dict(base)]
m, changed = cas.merge_live_quota_row(rows, dict(got), auto=True)
assert changed is False and m is rows[0], (changed, m)
newer = dict(got, five=60.0)
m2, changed2 = cas.merge_live_quota_row(rows, newer, auto=True)
assert changed2 is True and rows[0]["five"] == 60.0

# older local record never rolls back a newer live row (post-switch scan)
live_row = {"id": "slot-21", "name": "Acct A", "ok": True, "five": 10.0, "seven": 5.0,
            "resets5": got["resets5"], "resets7": got["resets7"],
            "queried_at": time.time(), "source": "slot", "current": True}
rows2 = [dict(live_row)]
stale_local = dict(got, queried_at=got["queried_at"] - 3600, five=99.0)
m3, changed3 = cas.merge_live_quota_row(rows2, stale_local, auto=True)
assert changed3 is False and rows2[0]["five"] == 10.0 and rows2[0]["source"] == "slot"
# newer local record (turn happened after live scan) does replace it
fresh_local = dict(got, queried_at=time.time() + 5, five=44.0)
m4, changed4 = cas.merge_live_quota_row(rows2, fresh_local, auto=True)
assert changed4 is True and rows2[0]["five"] == 44.0 and rows2[0]["source"] == "local"

# ---- worker stores result, never raises ----
cas.CONFIG_FILE.write_text(json.dumps({"account_backend": "slot"}), encoding="utf-8")
holder = {}
cas._local_quota_worker(holder, "slot-21")
assert holder["result"]["five"] == 42.0, holder
assert holder["result"]["name"] == "Acct A", holder
holder2 = {}
cas._local_quota_worker(holder2, "slot-22")
assert holder2["result"] is None and not holder2.get("error")

print("LOCAL QUOTA TESTS PASSED")
