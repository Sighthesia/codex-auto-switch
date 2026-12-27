"""Isolation location/method display across pool, status, detail, slot list, TUI helpers."""
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_tmp = tempfile.mkdtemp(prefix="cas-isolation-display-test-")
os.environ["CODEX_AUTO_SWITCH_STATE_DIR"] = os.path.join(_tmp, "state")
os.environ["CODEX_AUTO_SWITCH_CONFIG"] = os.path.join(_tmp, "config.json")
os.environ["CODEX_SLOTS_DIR"] = os.path.join(_tmp, "slots")

loader = importlib.machinery.SourceFileLoader("cas", os.path.join(ROOT, "codex-auto-switch"))
spec = importlib.util.spec_from_loader("cas", loader)
cas = importlib.util.module_from_spec(spec)
loader.exec_module(cas)
cas.log = lambda *a, **k: None
cas.DRY_RUN = False

# Keep slot_init from copying multi-GB host runtime releases into /tmp tmpfs.
import atexit
import shutil
from pathlib import Path
_seed_rt = Path(cas.STATE_DIR) / "runtime" / "releases" / "0.0.0-testseed"
_seed_rt.mkdir(parents=True, exist_ok=True)
(_seed_rt / "placeholder").write_text("seed", encoding="utf-8")
atexit.register(lambda: shutil.rmtree(_tmp, ignore_errors=True))

TMP = tmp = _tmp
cas.CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)

cas.slot_init("slot-01", email="a@example.com", account_id="chatgpt-a1",
              proxy_mode="shared")
cas.slot_init("slot-02", email="b@example.com", account_id="chatgpt-a2",
              proxy_mode="direct", enabled=False)
cas._slot_set_active("slot-01")
cas.CONFIG_FILE.write_text(json.dumps({
    "account_backend": "slot",
    "language": "zh",
    "slot_shared_proxy_url": "http://127.0.0.1:10808",
    "accounts": {},
}, ensure_ascii=False), encoding="utf-8")
cfg = cas.load_config()

# ---- 1. slot isolation info + card line --------------------------------
iso1 = cas._account_isolation({"id": "slot-01"}, cfg)
assert iso1["backend"] == "slot" and iso1["slot_id"] == "slot-01", iso1
assert "bwrap 沙箱" in iso1["method"] and "代理=共享出口" in iso1["method"], iso1
assert iso1["method_short"] == "bwrap/共享出口", iso1
assert iso1["location_abs"] == os.path.join(tmp, "slots", "slot-01", "codex-home"), iso1
assert iso1["location"].endswith("slots/slot-01/codex-home"), iso1
assert iso1["exists"] is True
assert iso1["hostname"] == "ws-slot-01" and len(iso1["machine_id"]) >= 32, iso1
assert iso1["proxy_label"].startswith("共享出口 (http://127.0.0.1:10808)"), iso1

card1 = cas._isolation_card_line(iso1, cfg)
assert card1 == "slot-01 · " + iso1["location"] + " · bwrap/共享出口", card1

iso2 = cas._account_isolation({"id": "slot-02"}, cfg)
assert iso2["proxy_label"] == "直连" and iso2["method_short"] == "bwrap/直连", iso2
line1 = cas._isolation_line(iso1, cfg)
assert "隔离方式" in line1 and "环境位置" in line1 and iso1["location"] in line1, line1

# missing slot reports missing path/method
iso_missing = cas._slot_isolation_info("slot-99", cfg)
assert iso_missing["exists"] is False and "槽位缺失" in iso_missing["method"], iso_missing
assert "路径缺失" in cas._isolation_line(iso_missing, cfg)
assert "缺失" in cas._isolation_card_line(iso_missing, cfg)

# cc-switch backend: shared ~/.codex, no isolation
cc_cfg = {"account_backend": "cc-switch", "language": "zh"}
iso_cc = cas._account_isolation({"id": "acct-1"}, cc_cfg)
assert iso_cc["backend"] == "cc-switch" and iso_cc["location"] == "~/.codex", iso_cc
assert "无隔离" in iso_cc["method"], iso_cc
assert cas._isolation_card_line(iso_cc, cc_cfg) == "cc-switch · ~/.codex · 无隔离"
assert "隔离方式" in cas._isolation_line(iso_cc, cc_cfg)

# ---- 2. slot list ------------------------------------------------------
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    assert cas.cmd_slot(["list"]) == 0
out = buf.getvalue()
assert "iso=bwrap" in out and "home=" in out and "slot-01/codex-home" in out, out
assert "host=ws-slot-01" in out, out
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    assert cas.cmd_slot(["list", "--json"]) == 0
rows = json.loads(buf.getvalue())
assert rows[0]["isolation"]["backend"] == "slot", rows
assert rows[0]["isolation"]["location_abs"].endswith("slot-01/codex-home"), rows

# ---- 3. pool list ------------------------------------------------------
cas.account_email = lambda pid, name="": {
    "slot-01": "a@example.com", "slot-02": "b@example.com"}.get(pid, name or pid)
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    assert cas.cmd_pool([]) == 0
pout = buf.getvalue()
assert "隔离方式: bwrap 沙箱" in pout, pout
assert pout.count("环境位置: ") == 2, pout
assert "slot-01/codex-home" in pout and "slot-02/codex-home" in pout, pout

# ---- 4. account detail (shared by pool detail + TUI i) -----------------
q = {"id": "slot-01", "name": "slot-01", "email": "a@example.com",
     "ok": True, "current": True, "five": 25.0, "seven": 40.0,
     "resets5": None, "resets7": None, "queried_at": time.time(),
     "snap_state": "st_current", "plan": "plus", "providers": 1,
     "login_at": None}
data = cas._account_detail_data(q, cfg)
assert data["isolation"]["slot_id"] == "slot-01", data.get("isolation")
rows = cas._account_detail_rows(data, cfg)
kvs = {r["label"]: r["value"] for r in rows if r.get("kind") == "kv"}
assert "bwrap 沙箱" in kvs["隔离方式"], kvs
assert kvs["环境位置"].endswith("slot-01/codex-home"), kvs
assert "slot-01" in kvs["槽位目录"] and "共享出口" in kvs["代理"], kvs
assert "ws-slot-01" in kvs["主机身份"] and "machine-id" in kvs["主机身份"], kvs
assert any(r.get("kind") == "section" and r.get("title") == "隔离" for r in rows)
text = "\n".join(cas._format_account_detail(data, cfg))
assert "── 隔离" in text and "bwrap 沙箱" in text and "slot-01/codex-home" in text, text

# cc-switch detail reports the shared host directory
dcc = dict(data)
dcc["isolation"] = iso_cc
rows_cc = cas._account_detail_rows(dcc, cc_cfg)
kvs_cc = {r["label"]: r["value"] for r in rows_cc if r.get("kind") == "kv"}
assert "无隔离" in kvs_cc["隔离方式"] and kvs_cc["环境位置"] == "~/.codex", kvs_cc
assert "槽位目录" not in kvs_cc

# ---- 5. status text + json --------------------------------------------
cas.current_provider_id = lambda: "slot-01"
cas.scan_candidates_cached = lambda c, force=False: ([dict(q)], [], False)
cas._SNAP_META.update({"saved_at": 0, "valid_until": 0, "queried_at_max": 0,
                       "cfg_snapshot": None})
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    cas.print_status(cfg)
sout = buf.getvalue()
assert "隔离方式: bwrap 沙箱" in sout and "slot-01/codex-home" in sout, sout
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    cas.print_status(cfg, json_only=True)
jdata = json.loads(buf.getvalue())
jiso = jdata["results"][0]["isolation"]
assert jiso["backend"] == "slot" and jiso["location_abs"].endswith("slot-01/codex-home"), jiso

print("ALL ISOLATION DISPLAY TESTS PASSED")
