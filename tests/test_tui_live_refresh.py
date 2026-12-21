"""TUI live quota refresh: config knobs and silent row merge semantics."""
import importlib.machinery
import importlib.util
import json
import os
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_tmp = Path(tempfile.mkdtemp(prefix="cas-tui-live-test-"))
os.environ["CODEX_AUTO_SWITCH_STATE_DIR"] = str(_tmp / "state")
os.environ["CODEX_AUTO_SWITCH_CONFIG"] = str(_tmp / "config.json")

loader = importlib.machinery.SourceFileLoader(
    "cas_tui_live", str(ROOT / "codex-auto-switch"))
spec = importlib.util.spec_from_loader("cas_tui_live", loader)
cas = importlib.util.module_from_spec(spec)
loader.exec_module(cas)
cas.log = lambda *a, **k: None

# ---- config default/validation ----
assert cas.DEFAULT_CONFIG["tui_live_refresh_sec"] == 15
assert cas._valid_value("tui_live_refresh_sec", 15)
assert cas._valid_value("tui_live_refresh_sec", 0)
assert not cas._valid_value("tui_live_refresh_sec", -1)
assert not cas._valid_value("tui_live_refresh_sec", 3601)
assert not cas._valid_value("tui_live_refresh_sec", True)

assert cas.tui_live_refresh_interval({}) == 15
assert cas.tui_live_refresh_interval({"tui_live_refresh_sec": 0}) == 0
assert cas.tui_live_refresh_interval({"tui_live_refresh_sec": 45}) == 45
assert cas.tui_live_refresh_interval({"tui_live_refresh_sec": "bad"}) == 15
assert cas.tui_live_refresh_interval({"tui_live_refresh_sec": 99999}) == 3600

# ---- row merge helpers ----
cas.account_profile = lambda pid, name="": {
    "email": f"{pid}@example.test", "plan": "plus",
    "login_at": 11, "providers": 1}
cas.current_provider_id = lambda: "slot-01"
cfg = dict(cas.DEFAULT_CONFIG)
now = time.time()


def row(pid, ok=True, five=10.0, seven=20.0):
    return {"id": pid, "name": pid, "ok": ok, "five": five, "seven": seven,
            "resets5": "2026-12-21T16:00:00Z",
            "resets7": "2026-12-27T16:00:00Z",
            "queried_at": now, "current": False}


results = [row("slot-01", five=50.0), row("slot-02", five=20.0)]
before_other = dict(results[1])

# auto success replaces the active row and rebuilds view fields
raw_new = row("slot-01", five=40.0, seven=30.0)
merged, changed = cas.merge_live_quota_row(results, raw_new, auto=True)
assert changed and merged is results[0], (changed, merged)
assert results[0]["five"] == 40.0 and results[0]["seven"] == 30.0
assert results[0]["email"] == "slot-01@example.test"
assert "email" not in raw_new  # caller's dict not mutated
cands = cas.rebuild_quota_view(results, cfg)
assert results[0]["current"] is True and results[1]["current"] is False
assert len(cands) == 1 and cands[0]["id"] == "slot-02"
for _k in ("id", "five", "seven", "resets5", "resets7", "queried_at"):
    assert results[1][_k] == before_other[_k], (results[1], before_other)

# auto failure keeps the last good row (no flicker to error state)
old_good = results[0]
bad = {"id": "slot-01", "name": "slot-01", "ok": False, "five": None,
       "seven": None, "error": "HTTP 502"}
merged_fail, changed_fail = cas.merge_live_quota_row(results, bad, auto=True)
assert changed_fail is False, changed_fail
assert merged_fail is old_good and results[0]["five"] == 40.0
assert results[0].get("error") is None

# manual refresh does replace with the failure (explicit user feedback)
merged_manual, changed_manual = cas.merge_live_quota_row(results, bad, auto=False)
assert changed_manual is True, changed_manual
assert results[0]['ok'] is False and results[0]["error"] == "HTTP 502"
assert merged_manual["email"] == "slot-01@example.test"

# auto failure when there is no prior good row still reflects the error
merged_err, changed_err = cas.merge_live_quota_row(results, bad, auto=True)
assert changed_err is True
assert results[0]["ok"] is False

# unknown id is appended (same as the existing single-refresh path)
new_raw = row("slot-03", five=5.0)
merged_new, changed_new = cas.merge_live_quota_row(results, new_raw, auto=True)
assert changed_new and results[-1]["id"] == "slot-03"
assert results[-1]["email"] == "slot-03@example.test"

# empty/invalid result is ignored
for junk in (None, {}, {"ok": True}):
    assert cas.merge_live_quota_row(results, junk, auto=True) == (None, False)

# ---- config command accepts the new key ----
cfg_path = cas.CONFIG_FILE
cfg_path.write_text(json.dumps({"tui_live_refresh_sec": 15}), encoding="utf-8")
assert cas.cmd_config(["set", "tui_live_refresh_sec", "30"]) == 0
assert json.loads(cfg_path.read_text(encoding="utf-8"))["tui_live_refresh_sec"] == 30
assert cas.cmd_config(["set", "tui_live_refresh_sec", "-5"]) != 0
assert json.loads(cfg_path.read_text(encoding="utf-8"))["tui_live_refresh_sec"] == 30
assert cas.cmd_config(["set", "tui_live_refresh_sec", "0"]) == 0
assert json.loads(cfg_path.read_text(encoding="utf-8"))["tui_live_refresh_sec"] == 0

print("TUI LIVE REFRESH TESTS PASSED")
