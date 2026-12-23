"""Extended report tests: overview metrics, operations records, cohort
survival analysis, and dependency/script before-vs-after comparisons."""
import importlib.machinery
import importlib.util
import json
import os
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_tmp = Path(tempfile.mkdtemp(prefix="cas-report-test-"))
os.environ["CODEX_AUTO_SWITCH_STATE_DIR"] = str(_tmp / "state")
os.environ["CODEX_AUTO_SWITCH_CONFIG"] = str(_tmp / "config.json")
os.environ["CODEX_SLOTS_DIR"] = str(_tmp / "slots")

loader = importlib.machinery.SourceFileLoader("cas_report", str(ROOT / "codex-auto-switch"))
spec = importlib.util.spec_from_loader("cas_report", loader)
cas = importlib.util.module_from_spec(spec)
loader.exec_module(cas)
cas.log = lambda *a, **k: None
now = time.time()
STATE = Path(os.environ["CODEX_AUTO_SWITCH_STATE_DIR"])
STATE.mkdir(parents=True, exist_ok=True)

cfg_path = Path(os.environ["CODEX_AUTO_SWITCH_CONFIG"])
cfg_path.write_text(json.dumps({
    "account_backend": "cc-switch",
    "language": "zh",
    "accounts": {
        "acct-1": {"archived": True, "archived_at": now - 3600, "archive_reason": "test"},
        "acct-2": {"enabled": True},
        "acct-3": {"enabled": False, "disabled_reason": "degraded", "disabled_at": now - 10 * 86400},
    },
}, ensure_ascii=False), encoding="utf-8")
cas.CFG = cas.load_config()

results = [
    {"id": "acct-1", "name": "one", "email": "one@example.com", "plan": "Plus",
     "current": True, "ok": True, "five": 80.0, "seven": 20.0,
     "login_at": now - 3600, "queried_at": now - 60},
    {"id": "acct-2", "name": "two", "email": "two@example.com", "plan": "Plus",
     "current": False, "ok": True, "five": 10.0, "seven": 10.0,
     "login_at": now - 2 * 86400, "queried_at": now - 60},
    {"id": "acct-3", "name": "three", "email": "three@example.com", "plan": "Plus",
     "current": False, "ok": True, "five": 50.0, "seven": 50.0,
     "login_at": now - 20 * 86400, "queried_at": now - 60},
]
cas.scan_candidates_cached = lambda cfg: (results, [], False)
cas.account_email = lambda pid, name="": {"acct-1": "one@example.com", "acct-2": "two@example.com",
                                           "acct-3": "three@example.com"}.get(pid, name or pid)
cas._overview_dep_flags = lambda: {"codex": "9.9.9", "cc-switch": "5.13.0", "herdr": "0.9.5",
                                   "bwrap": "0.13.1", "moltskin": True}
# scripts with old mtimes (compare estimates)
t_old = now - 3 * 86400
_dg = _tmp / "degrade-check.py"
_dg.write_text("# fake\n", encoding="utf-8")
os.utime(_dg, (t_old, t_old))
_ops = _tmp / "relogin-moltskin.py"
_ops.write_text("# fake\n", encoding="utf-8")
os.utime(_ops, (t_old, t_old))
cas._degrade_script_path = lambda: _dg
cas._relogin_script_path = lambda: _ops

state = {
    "switch_history": [[now - 7200, "auto", "acct-2"], [now - 3600, "manual", "acct-3"]],
    "mark_history": [[t_old - 3600, "acct-1", "degraded"], [t_old + 3600, "acct-3", "degraded"],
                     [now - 1800, "acct-1", "degraded"]],
    "account_events": {"acct-1": {"degraded_marks": 1, "switches_to": 1}},
}
(STATE / "state.json").write_text(json.dumps(state), encoding="utf-8")
(STATE / "checks").mkdir(parents=True, exist_ok=True)
(STATE / "checks" / "check-20261223-140000-test.json").write_text(json.dumps({
    "ts": "20261223-140000", "kind": "full", "layers": {}, "verdict": "healthy",
    "trigger": "manual", "account_email": "two@example.com",
}), encoding="utf-8")

d = cas._pool_report_data(cas.CFG, days=30)
# survival fields + cohorts
by_id = {r["id"]: r for r in d["rows"]}
assert by_id["acct-2"]["lifespan_state"] == "alive" and by_id["acct-2"]["lifespan_sec"] > 86400
assert by_id["acct-1"]["lifespan_state"] == "dead" and by_id["acct-1"]["lifespan_sec"] is not None
cohorts = {c["label"]: c for c in d["survival"]["cohorts"]}
assert cohorts["全部"]["n"] == 3 and cohorts["全部"]["dead"] >= 2, cohorts
# overview: capacity, usage, concurrency, records, advice
assert d["overview"]["capacity"]["five"] > 0
assert d["overview"]["today_usage_multiple"] >= 1.0
assert "use_ratio" in d["overview"]
assert d["overview"]["archived_status"] == {
    "degraded": 1, "marked": 0, "plain": 0}, d["overview"]["archived_status"]
assert d["long_stats"]["archived_status"] == d["overview"]["archived_status"]
_adv = d["overview"].get("advice") or []
assert any(a.get("kind") == "marked" and a.get("n") == 1 for a in _adv), _adv
assert d["recent_checks"] and d["recent_checks"][0]["email"] == "two@example.com"
assert d["recent_switches"] and d["recent_switches"][0]["kind"] == "manual"
# env snapshot recorded + comparisons with before/after counts
assert d["env"]["now"]["sig"]["deps"]["codex"] == "9.9.9"
assert d["env"]["changes"], d["env"]
assert any("before" in c and "after" in c for c in d["env"]["changes"])
after_state = json.loads((STATE / "state.json").read_text(encoding="utf-8"))
assert after_state.get("env_history"), "env_history not persisted"
lines = cas._pool_report_lines(cas.CFG, days=30)
text = "\n".join(x["text"] for x in lines)
for needle in ("概览", "用量", "操作记录", "降级检测记录".replace("降级", "降智"),
               "归档状态", "降智 1", "依赖/脚本更新前后对比", "加号存活分析",
               "加入", "存活", "†"):
    assert needle in text, f"missing report section/marker: {needle}\n{text[:1200]}"
print("report extended tests OK")
