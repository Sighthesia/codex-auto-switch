"""Tests for timestamped check marks on all verdicts (including healthy)."""
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_tmp = Path(tempfile.mkdtemp(prefix="cas-marks-test-"))
os.environ["CODEX_AUTO_SWITCH_STATE_DIR"] = str(_tmp / "state")
os.environ["CODEX_AUTO_SWITCH_CONFIG"] = str(_tmp / "config.json")

loader = importlib.machinery.SourceFileLoader("cas_marks", str(ROOT / "codex-auto-switch"))
spec = importlib.util.spec_from_loader("cas_marks", loader)
cas = importlib.util.module_from_spec(spec)
loader.exec_module(cas)
cas.log = lambda *a, **k: None
cas.DRY_RUN = False

cas.CHECKS_DIR.mkdir(parents=True, exist_ok=True)


def write_ev(name, ts, verdict, email, slot="", suffix="", mtime=0.0):
    p = cas.CHECKS_DIR / name
    ev = {"ts": ts, "kind": "full", "trigger": "manual", "source": "codex",
          "account_suffix": suffix, "account_email": email,
          "layers": {}, "verdict": verdict, "reasons": []}
    if slot:
        ev["slot_id"] = slot
    p.write_text(json.dumps(ev, ensure_ascii=False), encoding="utf-8")
    if mtime:
        os.utime(p, (mtime, mtime))
    return p


write_ev("check-20261221-120300-a.json", "20261221-120300", "healthy",
         "one@example.com", slot="slot-01", suffix="111111", mtime=1000.0)
write_ev("check-20261221-120500-b.json", "20261221-120500", "degraded",
         "two@example.com", slot="slot-02", suffix="222222", mtime=2000.0)

marks = cas.latest_check_marks()
assert marks["count"] == 2, marks["count"]
assert marks["latest"]["verdict"] == "degraded"
m1 = cas._latest_check_mark_for({"id": "slot-01", "email": "one@example.com"}, marks)
m2 = cas._latest_check_mark_for({"id": "slot-02", "email": "two@example.com"}, marks)
assert m1 and m1["verdict"] == "healthy" and m1["slot_id"] == "slot-01"
assert m2 and m2["verdict"] == "degraded"
assert cas._check_mark_tag(m1, True) == "正常@12-21 12:03", cas._check_mark_tag(m1, True)
assert cas._check_mark_tag(m1, False) == "OK@12-21 12:03"
assert cas._check_mark_tag(m2, True) == "降智@12-21 12:05"
# lookup by email alone also finds the healthy mark
assert cas._latest_check_mark_for({"id": "other", "email": "one@example.com"}, marks)["verdict"] == "healthy"

# cache refreshes when a new evidence file appears
write_ev("check-20261221-121000-c.json", "20261221-121000", "suspicious",
         "one@example.com", slot="slot-01", suffix="111111", mtime=3000.0)
marks2 = cas.latest_check_marks()
assert cas._latest_check_mark_for({"id": "slot-01"}, marks2)["verdict"] == "suspicious"

# ---- account detail marks: healthy check shows a mark + time ----
(cas.CHECKS_DIR / "check-20261221-121000-c.json").unlink()
write_ev("check-20261221-120300-a.json", "20261221-120300", "healthy",
         "one@example.com", slot="slot-01", suffix="111111", mtime=1000.0)
cas.official_providers = lambda: [("slot-01", "one"), ("slot-02", "two")]
cas.current_provider_id = lambda: "slot-01"
cas.account_email = lambda pid, name="": {
    "slot-01": "one@example.com", "slot-02": "two@example.com"}.get(pid, name)

q1 = {"id": "slot-01", "name": "one", "email": "one@example.com", "ok": True,
      "current": True, "five": 10.0, "seven": 20.0,
      "resets5": None, "resets7": None, "queried_at": time.time(),
      "snap_state": "st_current"}
d1 = cas._account_detail_data(q1, cas.load_config())
assert d1["last_check"]["verdict"] == "healthy"
rows = cas._account_detail_rows(d1, cas.load_config())
mark_rows = [r for r in rows if r.get("kind") == "kv" and r.get("label") == "当前标记"]
assert mark_rows and "正常 · 12-21 12:03" in mark_rows[0]["value"], mark_rows
text = "\n".join(cas._format_account_detail(d1, cas.load_config()))
assert "正常 · 12-21 12:03" in text, text
assert "无标记" not in text, text

# ---- pool list marks include normal verdict with timestamp ----
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    assert cas.cmd_pool([]) == 0
pout = buf.getvalue()
assert "正常@12-21 12:03" in pout, pout
assert "降智@12-21 12:05" in pout, pout

# ---- status text + json include per-account last check mark with time ----
cas.scan_candidates_cached = lambda cfg, force=False: ([dict(q1)], [dict(q1)], False)
cas._SNAP_META.update({"saved_at": 0, "valid_until": 0, "queried_at_max": 0,
                       "cfg_snapshot": None})
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    cas.print_status({"language": "zh"}, json_only=False)
sout = buf.getvalue()
assert "正常@12-21 12:03" in sout, sout
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    cas.print_status({"language": "zh"}, json_only=True)
jdata = json.loads(buf.getvalue())
lc = jdata["results"][0]["last_check"]
assert lc["verdict"] == "healthy" and lc["evidence"] == "check-20261221-120300-a.json", lc

# ---- healthy mark does not disable/flag the account ----
cfg = cas.load_config()
assert cas.account_cfg_for(q1, cfg).get("enabled", True) is True
assert cas._disabled_mark_kind(cas.account_cfg_for(q1, cfg)) is None

print("PASS test_check_marks")
