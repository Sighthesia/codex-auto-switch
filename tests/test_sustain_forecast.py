"""Sustained-use forecast, usage ledger, trend series and KM survival."""
import importlib.machinery
import importlib.util
import os
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_tmp = Path(tempfile.mkdtemp(prefix="cas-sustain-test-"))
os.environ["CODEX_AUTO_SWITCH_STATE_DIR"] = str(_tmp / "state")
os.environ["CODEX_AUTO_SWITCH_CONFIG"] = str(_tmp / "config.json")
loader = importlib.machinery.SourceFileLoader("cas_sustain", str(ROOT / "codex-auto-switch"))
spec = importlib.util.spec_from_loader("cas_sustain", loader)
cas = importlib.util.module_from_spec(spec)
loader.exec_module(cas)

now = 1_800_000_000.0


def acct(i, u5=0.0, u7=0.0, r5=None, r7=None):
    return {"id": f"a{i}", "u5": u5, "u7": u7, "r5": r5, "r7": r7}


# ---- simulation: 5h-window supply -----------------------------------------
# One window per 5h is the max an account can give -> 0.2 windows/h needs 1.
one = [acct(1)]
r = cas._sustain_simulate(one, 0.19, None, now)
assert r["stall_frac"] < 0.02, r
r = cas._sustain_simulate(one, 0.4, None, now)
assert r["stall_frac"] > 0.3 and r["first_stall_h"] is not None, r
two = [acct(1), acct(2)]
assert cas._sustain_simulate(two, 0.38, None, now)["stall_frac"] < 0.02
assert cas._sustain_simulate(one, 0.4, None, now, extra=1)["stall_frac"] < 0.02

# weekly price: 1 window = 50% of a week -> an account yields only 2 windows
# per week, so 0.2 windows/h (33.6/wk) needs ~17 accounts even though 5h would
# allow a single one.
r = cas._sustain_simulate(one, 0.19, 0.5, now)
assert r["stall_frac"] > 0.9, r
assert cas._sustain_simulate(one, 0.19, 0.5, now, extra=20)["stall_frac"] < 0.05

# exhausted pool: wait equals time to the first reset
dry = [acct(1, u5=1.0, r5=now + 3 * 3600)]
r = cas._sustain_simulate(dry, 0.1, None, now)
assert r["first_stall_h"] == 0.0 and abs(r["wait_h"] - 3.0) < 1e-6, r

# ---- ledger ---------------------------------------------------------------
q = {"id": "x", "ok": True, "five": 10.0, "seven": 20.0, "queried_at": now - 7200,
     "resets5": "2026-12-23T20:00:00Z", "resets7": "2026-12-29T20:00:00Z"}
cas._usage_ledger_update([q], now=now - 7000)
q2 = dict(q, five=50.0, seven=24.0, queried_at=now - 3600)
cas._usage_ledger_update([q2], now=now - 3500)
cas._usage_ledger_update([q2], now=now - 3400)  # duplicate reading ignored
q3 = dict(q2, five=5.0, seven=25.0, queried_at=now - 1800,
          resets5="2026-12-24T01:00:00Z")  # window reset, 5% used since
cas._usage_ledger_update([q3], now=now - 1700)
samples = cas._usage_samples_load()
assert samples, samples
s5, s7 = samples[-1][1], samples[-1][2]
assert abs(s5 - (0.40 + 0.05)) < 1e-3, samples
assert abs(s7 - 0.05) < 1e-3, samples

# rate from active intervals only
sm = [[now - 5400, 0.0, 0.0], [now - 3600, 0.3, 0.02], [now - 3000, 0.3, 0.02],
      [now - 1800, 0.9, 0.05]]
rate, active, cons = cas._burn_from_ledger(sm, now)
assert rate is not None and 0.5 < rate < 1.5, (rate, active, cons)
assert cas._burn_from_ledger([[now - 600, 0, 0], [now, 0, 0]], now)[0] is None
assert abs(cas._k7_from_ledger([[now - 86400, 0, 0], [now, 4.0, 0.6]], now) - 0.15) < 1e-9

# ---- forecast end to end ----------------------------------------------------
cas._usage_samples_path().write_text(
    '{"samples": [[%f, 0.0, 0.0], [%f, 1.0, 0.1], [%f, 2.0, 0.2]]}' % (
        now - 7200, now - 3600, now), encoding="utf-8")
res = [{"id": f"a{i}", "ok": True, "five": 0.0, "seven": 0.0, "queried_at": now}
       for i in range(3)]
fc = cas._sustain_forecast(res, {}, {"switch_history": []}, now)
assert fc["ok"] and fc["rate"] > 0.9 and fc["rate_src"] == "ledger", fc
assert fc["k7"] and abs(fc["k7"] - 0.1) < 1e-6, fc
assert fc["extra"] is not None and fc["need_total"] >= 4, fc
assert fc["need_total"] == fc["pool_n"] + fc["extra"], fc
lines = cas._sustain_lines(fc, True)
assert [x[0] for x in lines][:2] == ["速度", "周限"], lines
assert any("需要" in x[1] for x in lines), lines
assert cas._sustain_cells(fc, True), fc
empty = cas._sustain_forecast([], {}, {"switch_history": []}, now)
assert not empty["ok"] and cas._sustain_lines(empty, True)

# ---- sparkline / trend / KM -----------------------------------------------
assert cas._spark([0, 1, 2, 3, 4, 5, 6, 7], 0, 7) == "▁▂▃▄▅▆▇█"
assert cas._spark([0, 0]) == "▁▁" and cas._frac_bar(0.5, 8) == "████░░░░"
d0 = cas._local_day0(now)
cnt = cas._daily_counts([now, now - 60, d0 - 3600, d0 - 86400 * 5 - 1, d0 - 86400 * 40],
                        now, 28)
assert len(cnt) == 28 and cnt[-1] == 2 and cnt[-2] == 1 and cnt[-7] == 1 and sum(cnt) == 4, cnt
assert cas._fmt_dur_h(0.5) == "30m" and cas._fmt_dur_h(2.25) == "2h15m" and cas._fmt_dur_h(72) == "3.0d"

rows = [{"created_at": 1, "lifespan_sec": 86400 * d, "lifespan_state": st}
        for d, st in ((1, "dead"), (2, "dead"), (5, "dead"), (9, "alive"), (12, "alive"), (3, "alive"))]
km = cas._km_survival(rows)
assert km and km["n"] == 6 and km["events"] == 3, km
assert abs(km["points"]["1"] - 5 / 6) < 1e-3, km
assert km["daily"][0] == 1.0 and km["daily"][-1] <= km["daily"][3]
assert cas._km_survival(rows[:2]) is None

print("ALL SUSTAIN FORECAST TESTS PASSED")
