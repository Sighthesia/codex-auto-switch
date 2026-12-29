"""Isolated tests for the slot-isolation backend (Phases 1-4 core)."""
import importlib.machinery
import importlib.util
import json
import os
import socket
import sqlite3
import stat
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_tmp = Path(tempfile.mkdtemp(prefix="cas-slot-test-"))
os.environ["CODEX_AUTO_SWITCH_STATE_DIR"] = str(_tmp / "state")
os.environ["CODEX_AUTO_SWITCH_CONFIG"] = str(_tmp / "config.json")
os.environ["CODEX_SLOTS_DIR"] = str(_tmp / "slots")


def _load(name, path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


cas = _load("cas_slot", ROOT / "codex-auto-switch")
deg = _load("deg_slot", ROOT / "tools" / "degrade-check.py")
rel = _load("rel_slot", ROOT / "tools" / "relogin-moltskin.py")
gw = _load("gw_slot", ROOT / "tools" / "slot-gateway.py")
cas.log = lambda *a, **k: None
cas.DRY_RUN = False

# Keep slot_init from copying multi-GB host runtime releases into /tmp tmpfs.
import atexit
import shutil
_seed_rt = cas.STATE_DIR / "runtime" / "releases" / "0.0.0-testseed"
_seed_rt.mkdir(parents=True, exist_ok=True)
(_seed_rt / "placeholder").write_text("seed", encoding="utf-8")
atexit.register(lambda: shutil.rmtree(_tmp, ignore_errors=True))


def write_cfg(data):
    # Legacy per-slot lineage copy / offset assertions run on isolated homes.
    data = {"slot_global_session_store": False, **data}
    cas.CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
    cas.CONFIG_FILE.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    cas.CFG = cas.load_config()


def jwts(email):
    import base64
    payload = base64.urlsafe_b64encode(json.dumps({"email": email}).encode()).decode().rstrip("=")
    return "eyJhbGciOiJub25lIn0." + payload + "."


# ---- 1. slot init / contract / verify isolation (AC-01) ----
write_cfg({"account_backend": "cc-switch"})
m1 = cas.slot_init("slot-01", email="a@example.test", account_id="acct-a", proxy_mode="direct")
m2 = cas.slot_init("slot-02", email="b@example.test", account_id="acct-b",
                   tz="Asia/Tokyo", lang="ja_JP.UTF-8", proxy_mode="direct")
assert m1["schema_version"] == 1 and m1["proxy_mode"] == "direct" and m1["enabled"] is True
assert (cas._slot_dir("slot-01").stat().st_mode & 0o777) == 0o700
for p in (cas._slot_meta_path("slot-01"), cas._slot_dir("slot-01") / "machine-id",
          cas._slot_dir("slot-01") / "dbus" / "machine-id",
          cas._slot_home("slot-01") / "installation_id"):
    assert (p.stat().st_mode & 0o777) == 0o600, p
mid1 = (cas._slot_dir("slot-01") / "machine-id").read_text().strip()
mid2 = (cas._slot_dir("slot-02") / "machine-id").read_text().strip()
assert len(mid1) == 32 and mid1 != mid2
iid1 = (cas._slot_home("slot-01") / "installation_id").read_text().strip()
iid2 = (cas._slot_home("slot-02") / "installation_id").read_text().strip()
assert iid1 != iid2 and len(iid1) == 36
assert (cas._slots_root() / "shared" / "base-config.toml").exists()
assert (cas._slot_home("slot-01") / "config.toml").exists()
assert cas._slot_ids() == ["slot-01", "slot-02"]

# ---- 1b. base-config [mcp_servers] propagates from host on sync ----
_fake_home = _tmp / "fakehome"
(_fake_home / ".codex").mkdir(parents=True, exist_ok=True)
(_fake_home / ".codex" / "config.toml").write_text(
    'model_provider = "host-only-must-not-propagate"\n\n'
    '[mcp_servers.github]\nurl = "https://api.githubcopilot.com/mcp/"\n\n'
    '[mcp_servers.github.http_headers]\nAuthorization = "Bearer github_pat_NEWTOKEN"\n\n'
    '[mcp_servers.lcsc-agent]\nurl = "https://agent.szlcsc.com/mcp"\n\n'
    '[mcp_servers.node_repl]\ncommand = "/nonexistent/node_repl"\n', encoding="utf-8")
_old_home = os.environ.get("HOME")
os.environ["HOME"] = str(_fake_home)
try:
    cas._slot_sync_config("slot-01")
finally:
    if _old_home is None:
        os.environ.pop("HOME", None)
    else:
        os.environ["HOME"] = _old_home
_base_text = (cas._slots_root() / "shared" / "base-config.toml").read_text(encoding="utf-8")
_slot_text = (cas._slot_home("slot-01") / "config.toml").read_text(encoding="utf-8")
assert "github_pat_NEWTOKEN" in _base_text and "github_pat_NEWTOKEN" in _slot_text
assert "[mcp_servers.lcsc-agent]" in _slot_text
assert "node_repl" not in _slot_text, "desktop-internal server must not propagate"
assert "host-only-must-not-propagate" not in _base_text, "non-MCP host keys must not propagate"
import tomllib as _tomllib
_tomllib.loads(_slot_text)

v1 = cas._slot_verify_isolation("slot-01")
v2 = cas._slot_verify_isolation("slot-02")
assert v1["ok"] and v2["ok"], (v1, v2)
assert v1["observed"]["machine_etc"] == mid1
assert v1["observed"]["machine_dbus"] == mid1
assert v2["observed"]["machine_etc"] == mid2
assert v2["observed"]["hostname"] == "ws-slot-02"
assert v2["observed"]["tz"] == "Asia/Tokyo" and v2["observed"]["lang"] == "ja_JP.UTF-8"
assert iid1 not in (mid1, mid2)

# Mount masking: slot-01 cannot read sibling slot data, CC Switch DB/OAuth
# store, or host ~/.codex auth/cache.
_secret = "slot-02-secret@example.test"
(_slot_home_02 := cas._slot_home("slot-02")).mkdir(parents=True, exist_ok=True)
(_slot_home_02 / "auth.json").write_text(json.dumps({"tokens": {"access_token": _secret}}))
_probe = cas._slot_run(
    "slot-01",
    ["bash", "-c",
     "for p in \"$HOME/.cc-switch/cc-switch.db\" \"$HOME/.cc-switch/codex_oauth_auth.json\"; do "
     "  if [ -e \"$p\" ]; then echo \"VISIBLE:$p\"; else echo \"HIDDEN:$p\"; fi; done; "
     "if [ -e \"$HOME/.codex/auth.json\" ]; then "
     "  echo \"AUTH_BYTES:$(stat -Lc%s \"$HOME/.codex/auth.json\" 2>&1)\"; "
     "else echo AUTH_HIDDEN; fi; "
     "echo \"SESSIONS_COUNT:$(ls -A \"$HOME/.codex/sessions\" 2>/dev/null | wc -l)\"; "
     "echo SIBLING; cat " + str(_slot_home_02 / "auth.json") + " 2>&1 || true"],
    cfg={}, timeout=30)
_out = (_probe.stdout or "") + "\n" + (_probe.stderr or "")
assert "VISIBLE:" not in _out, _out
# Host auth.json symlinked at the active slot (published by the watcher)
# cannot be /dev/null-masked (bwrap refuses symlink destinations), so its
# bytes are visible by design; a regular host auth file must stay hidden.
_host_auth_link = (Path.home() / ".codex" / "auth.json").is_symlink()
assert "AUTH_BYTES:0" in _out or "AUTH_HIDDEN" in _out or _host_auth_link, _out
assert "SESSIONS_COUNT:0" in _out, _out
assert _secret not in _out, _out
assert _probe.returncode == 0, _out

# Fixed control-socket publish: host ~/.codex symlink follows the active slot.
_fake_sock = _tmp / "daemon-test.sock"
_fake_sock.write_text("")
_ctrl_dir = cas._slot_home("slot-01") / "app-server-control"
_ctrl_dir.mkdir(parents=True, exist_ok=True)
(_ctrl_dir / "app-server-control.sock").symlink_to(str(_fake_sock))
_host_home = _tmp / "host-home"
assert cas._slot_publish_host_control("slot-01", host_home=_host_home) is True
_host_link = _host_home / ".codex" / "app-server-control" / "app-server-control.sock"
assert _host_link.is_symlink() and os.readlink(_host_link) == str(_fake_sock)
# Missing slot link fails closed without changing the published host link.
(_ctrl_dir / "app-server-control.sock").unlink()
assert cas._slot_publish_host_control("slot-01", host_home=_host_home) is False
assert os.readlink(_host_link) == str(_fake_sock)
# Unpublish (relay pause): removes the host link only when it targets a slot.
(_ctrl_dir / "app-server-control.sock").symlink_to(str(_fake_sock))
assert cas._slot_unpublish_host_control(host_home=_host_home) is True
assert not _host_link.exists() and not _host_link.is_symlink()
# A host-daemon-owned link (foreign target) is left untouched.
_host_link.parent.mkdir(parents=True, exist_ok=True)
_host_link.symlink_to(str(_tmp / "host-daemon.sock"))
assert cas._slot_unpublish_host_control(host_home=_host_home) is False
assert _host_link.is_symlink()
_host_link.unlink()
_host_link.write_text("")  # non-symlink: never unlinked
assert cas._slot_unpublish_host_control(host_home=_host_home) is False
assert _host_link.exists()
# Auth link mirrors the socket link (fresh clients check local auth first).
_auth_file = cas._slot_auth_path("slot-01")
_auth_file.parent.mkdir(parents=True, exist_ok=True)
_auth_file.write_text(json.dumps({"auth_mode": "chatgpt"}))
assert cas._slot_publish_host_control("slot-01", host_home=_host_home) is True
_host_auth = _host_home / ".codex" / "auth.json"
assert _host_auth.is_symlink() and os.readlink(_host_auth) == str(_auth_file)
assert cas._slot_ensure_host_links("slot-01", host_home=_host_home) is True
assert cas._slot_unpublish_host_control(host_home=_host_home) is True
assert not _host_auth.is_symlink() and not _host_link.exists()

# contract validation errors
assert cas._slot_validate_meta("slot-01", {**m1, "slot_id": "slot-99"})
assert cas._slot_validate_meta("slot-01", {**m1, "proxy_mode": "bogus"})
assert cas._slot_validate_meta("slot-01", {**m1, "proxy_mode": "slot_gateway",
                                            "gateway_port": None})
try:
    cas.slot_init("bad-id", email="x@example.test")
    raise AssertionError("bad slot id accepted")
except ValueError:
    pass

# ---- 2. proxy policy fail-closed (AC-09 foundation) ----
write_cfg({"account_backend": "slot"})
try:
    cas._slot_proxy_url("slot-01", {"slot_shared_proxy_url": None})
    raise AssertionError("direct should be None")
except Exception:
    pass
# shared requires configured URL
m3 = cas.slot_init("slot-03", email="c@example.test", account_id="acct-c",
                   proxy_mode="shared")
try:
    cas.slot_env("slot-03", {"slot_shared_proxy_url": None})
    raise AssertionError("shared without url accepted")
except RuntimeError:
    pass
env_shared = cas.slot_env("slot-03", {"slot_shared_proxy_url": "http://127.0.0.1:8888"})
assert env_shared["HTTPS_PROXY"] == "http://127.0.0.1:8888"
assert env_shared["NO_PROXY"] == "127.0.0.1,localhost,::1"
# slot_gateway requires healthy local port
m4 = cas.slot_init("slot-04", email="d@example.test", account_id="acct-d",
                   proxy_mode="slot_gateway", gateway_port=28197)
try:
    cas.slot_env("slot-04", {})
    raise AssertionError("unhealthy gateway accepted")
except RuntimeError:
    pass
# duplicate port rejected
try:
    cas.slot_init("slot-05", email="e@example.test", account_id="acct-e",
                  proxy_mode="slot_gateway", gateway_port=28197)
    raise AssertionError("duplicate gateway port accepted")
except ValueError:
    pass
srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
srv.bind(("127.0.0.1", 28197))
srv.listen(1)
try:
    env_gw = cas.slot_env("slot-04", {})
    assert env_gw["HTTPS_PROXY"] == "http://127.0.0.1:28197"
    argv = cas._slot_bwrap_argv("slot-04", ["codex", "app-server", "daemon", "version"], {})
    assert "--ro-bind" in argv and "/etc/machine-id" in argv and "/var/lib/dbus" in argv
    assert "--unshare-uts" in argv and "ws-slot-04" in argv and "CODEX_HOME" in argv
    assert "HTTP_PROXY" in argv and "http://127.0.0.1:28197" in argv
    # direct mode unsets proxy vars
    argv_direct = cas._slot_bwrap_argv("slot-01", ["true"], {})
    assert "--unsetenv" in argv_direct and "HTTPS_PROXY" in argv_direct
finally:
    srv.close()

# ---- 3. backend dispatch + slot.json enabled authority ----
write_cfg({"account_backend": "slot"})
cas._slot_set_active("slot-01")
provs = cas.official_providers()
assert [p[0] for p in provs] == ["slot-01", "slot-02", "slot-03", "slot-04"]
assert cas.current_provider_id() == "slot-01"
prof = cas.account_profile("slot-02")
assert prof["email"] == "b@example.test" and prof["providers"] == 1
assert cas.account_email("slot-02", "ignored") == "b@example.test"
cfg = cas.load_config()
assert cas.account_cfg_for({"id": "slot-02", "name": "slot-02"}, cfg)["enabled"] is True
cas._slot_set_enabled("slot-02", False, "degraded")
cfg = cas.load_config()
acfg = cas.account_cfg_for({"id": "slot-02", "name": "slot-02"}, cfg)
assert acfg["enabled"] is False and acfg["disabled_reason"] == "degraded"
assert cas._is_slot_backend({"account_backend": "cc-switch"}) is False
# slot list verify via CLI parser path (no daemon)
assert cas.cmd_slot(["list", "--json"]) == 0

# ---- 4. cross-slot single-session migration (AC-06 core) ----
def make_state_db(path, rows):
    con = sqlite3.connect(str(path))
    con.execute("""CREATE TABLE threads (
        id TEXT PRIMARY KEY, rollout_path TEXT NOT NULL, created_at INTEGER NOT NULL,
        updated_at INTEGER NOT NULL, source TEXT NOT NULL, model_provider TEXT NOT NULL,
        cwd TEXT NOT NULL, title TEXT NOT NULL, sandbox_policy TEXT NOT NULL,
        approval_mode TEXT NOT NULL, tokens_used INTEGER NOT NULL DEFAULT 0,
        has_user_event INTEGER NOT NULL DEFAULT 0, archived INTEGER NOT NULL DEFAULT 0,
        cli_version TEXT NOT NULL DEFAULT '', first_user_message TEXT NOT NULL DEFAULT '',
        preview TEXT NOT NULL DEFAULT '', creator_user_id TEXT, creator_account_id TEXT)""")
    con.execute("""CREATE TABLE _sqlx_migrations (
        version BIGINT PRIMARY KEY, description TEXT NOT NULL, installed_on TEXT NOT NULL,
        success BOOLEAN NOT NULL, checksum BLOB NOT NULL, execution_time BIGINT NOT NULL)""")
    con.execute("INSERT INTO _sqlx_migrations VALUES (1, 'threads', '2026-12-19', 1, x'aa', 1)")
    con.execute("INSERT INTO _sqlx_migrations VALUES (2, 'preview', '2026-12-19', 1, x'bb', 2)")
    for r in rows:
        cols = ",".join(r.keys())
        con.execute(f"INSERT INTO threads ({cols}) VALUES ({','.join('?'*len(r))})", list(r.values()))
    con.commit(); con.close()

sess_dir = cas._slot_home("slot-01") / "sessions" / "2026" / "12" / "19"
sess_dir.mkdir(parents=True, exist_ok=True)
parent_meta = {"type": "session_meta", "payload": {
    "id": "sess-parent", "cwd": "/tmp/p", "creator_account_id": "acct-a",
    "creator_user_id": "user-a", "account_scoped": True}}
parent_rollout = sess_dir / "parent.jsonl"
parent_raw = (json.dumps(parent_meta, ensure_ascii=False, separators=(",", ":")) + "\n").encode()
parent_raw += b'{"type":"response_item","payload":{"role":"user","content":"hi"}}\n'
parent_rollout.write_bytes(parent_raw)
# strip removes creator_* keys -> compute expected delta by test logic
stripped_parent = json.dumps({"type": "session_meta", "payload": {
    "id": "sess-parent", "cwd": "/tmp/p"}}, ensure_ascii=False, separators=(",", ":")).encode() + b"\n"
parent_delta = len(parent_meta and (json.dumps(parent_meta, ensure_ascii=False, separators=(",", ":")) + "\n").encode()) - len(stripped_parent)
child_meta = {"type": "session_meta", "payload": {
    "id": "sess-child", "cwd": "/tmp/p", "creator_account_id": "acct-a",
    "history_base": {"thread_id": "sess-parent", "end_byte_offset": len(parent_raw)}}}
child_rollout = sess_dir / "child.jsonl"
child_raw = (json.dumps(child_meta, ensure_ascii=False, separators=(",", ":")) + "\n").encode()
child_raw += b'{"type":"response_item","payload":{"role":"user","content":"fork"}}\n'
child_rollout.write_bytes(child_raw)
make_state_db(cas._slot_home("slot-01") / "state_5.sqlite", [
    {"id": "sess-parent", "rollout_path": str(parent_rollout), "created_at": 1,
     "updated_at": 1, "source": "cli", "model_provider": "openai", "cwd": "/tmp/p",
     "title": "p", "sandbox_policy": "x", "approval_mode": "never",
     "creator_account_id": "acct-a", "creator_user_id": "user-a"},
    {"id": "sess-child", "rollout_path": str(child_rollout), "created_at": 2,
     "updated_at": 2, "source": "cli", "model_provider": "openai", "cwd": "/tmp/p",
     "title": "c", "sandbox_policy": "x", "approval_mode": "never",
     "creator_account_id": "acct-a", "creator_user_id": "user-a"},
])
# slot-02 keeps its own installation_id and no logs db
iid2_before = (cas._slot_home("slot-02") / "installation_id").read_text()
res = cas.slot_migrate_session("slot-01", "slot-02", "sess-child")
assert res["ok"], res
assert set(res["migrated_ids"]) == {"sess-parent", "sess-child"}
assert res["creator_lines_cleaned"] >= 2
assert res["backup_dir"] and Path(res["backup_dir"]).exists()
dst_parent = Path(res["backup_dir"])  # silence unused
dst_parent_file = cas._slot_home("slot-02") / "sessions" / "2026" / "12" / "19" / "parent.jsonl"
dst_child_file = cas._slot_home("slot-02") / "sessions" / "2026" / "12" / "19" / "child.jsonl"
p_obj = json.loads(dst_parent_file.read_text().splitlines()[0])
c_obj = json.loads(dst_child_file.read_text().splitlines()[0])
assert "creator_account_id" not in p_obj["payload"]
assert "creator_account_id" not in c_obj["payload"]
assert c_obj["payload"]["history_base"]["end_byte_offset"] == len(parent_raw) - parent_delta
con = sqlite3.connect(str(cas._slot_home("slot-02") / "state_5.sqlite"))
con.row_factory = sqlite3.Row
row = con.execute("SELECT * FROM threads WHERE id='sess-child'").fetchone()
assert row["creator_account_id"] is None and row["creator_user_id"] is None
assert Path(row["rollout_path"]).exists()
assert con.execute("SELECT COUNT(*) FROM threads").fetchone()[0] == 2
# Migration ledger must be carried over; otherwise the app-server replays
# CREATE TABLE threads and aborts with "threads already exists".
migs = con.execute("SELECT version, description, success FROM _sqlx_migrations ORDER BY version").fetchall()
assert [tuple(m) for m in migs] == [(1, "threads", 1), (2, "preview", 1)], migs
con.close()
# Pre-existing destination tables without migration rows (the broken-slot
# case) get the ledger filled in by a follow-up schema ensure.
_broken_dst = _tmp / "broken-state.sqlite"
_bc = sqlite3.connect(str(_broken_dst))
_bc.execute("CREATE TABLE threads (id TEXT PRIMARY KEY)")
_bc.commit(); _bc.close()
cas._slot_ensure_state_schema(cas._slot_home("slot-01") / "state_5.sqlite", _broken_dst)
_bc = sqlite3.connect(str(_broken_dst))
assert _bc.execute("SELECT COUNT(*) FROM _sqlx_migrations").fetchone()[0] == 2
_bc.close()
assert (cas._slot_home("slot-02") / "installation_id").read_text() == iid2_before
assert not (cas._slot_home("slot-02") / "logs_2.sqlite").exists()

# ---- 5. gateway renderer fail-closed + domain split (AC-09/AC-10 config) ----
groot = _tmp / "gw-slots"
groot.mkdir()
def mk_gw_slot(sid, port, secret=True):
    d = groot / sid
    (d / "codex-home").mkdir(parents=True)
    meta = {"schema_version": 1, "slot_id": sid, "label": sid, "account_email": "x@example.test",
            "account_id": "a", "moltskin_profile_id": None, "hostname": "h", "tz": "UTC",
            "lang": "en_US.UTF-8", "proxy_mode": "slot_gateway", "gateway_port": port,
            "enabled": True, "created_at": "t", "updated_at": "t"}
    (d / "slot.json").write_text(json.dumps(meta))
    if secret:
        (d / "proxy.secret.json").write_text(json.dumps({
            "schema_version": 1, "type": "http", "host": "proxy.invalid",
            "port": 8080, "username": "u", "password": "p"}))
    return d
mk_gw_slot("slot-01", 28101)
(groot / "slots.json").write_text(json.dumps({"schema_version": 1, "active_slot": None,
                                              "slots": ["slot-01"]}))
out = gw.cmd_render(type("A", (), {"slots_dir": str(groot), "check": False})())
assert out == 0
cfg_gw = json.loads((groot / "gateway" / "sing-box.json").read_text())
assert cfg_gw["route"]["final"] == "direct"
assert any(r.get("outbound") == "up-slot-01" and "openai.com" in r.get("domain_suffix", [])
           for r in cfg_gw["route"]["rules"])
assert all(r.get("outbound") != "direct" for r in cfg_gw["route"]["rules"])
assert any(o["tag"] == "up-slot-01" and o["server"] == "proxy.invalid"
           for o in cfg_gw["outbounds"])
assert (groot / "gateway" / "sing-box.json").stat().st_mode & 0o777 == 0o600
# missing secret -> fail closed
mk_gw_slot("slot-02", 28102, secret=False)
(groot / "slots.json").write_text(json.dumps({"schema_version": 1, "active_slot": None,
                                              "slots": ["slot-01", "slot-02"]}))
assert gw.cmd_render(type("A", (), {"slots_dir": str(groot), "check": False})()) == 1
# duplicate port -> fail closed
mk_gw_slot("slot-03", 28101)
(groot / "slots.json").write_text(json.dumps({"schema_version": 1, "active_slot": None,
                                              "slots": ["slot-01", "slot-03"]}))
assert gw.cmd_render(type("A", (), {"slots_dir": str(groot), "check": False})()) == 1
# check fails when ports are not listening
assert gw.cmd_check(type("A", (), {"slots_dir": str(groot), "json": True})()) == 1

# ---- 6. degrade-check per-slot target resolution fail-closed ----
os.environ["CODEX_SLOTS_DIR"] = str(cas._slots_root())
(cas._slot_home("slot-01") / "auth.json").write_text(json.dumps(
    {"tokens": {"access_token": "t", "account_id": "acct-a"}}))
(cas._slot_home("slot-03") / "auth.json").write_text(json.dumps(
    {"tokens": {"access_token": "t3", "account_id": "acct-c"}}))
auth_path, proxy, email = deg.resolve_slot_target("slot-01", {"slot_shared_proxy_url": None})
assert str(auth_path).endswith("slot-01/codex-home/auth.json") and proxy is None
try:
    deg.resolve_slot_target("slot-04", {})
    raise AssertionError("unhealthy gateway accepted by degrade-check")
except deg._CheckUnavailable:
    pass
try:
    deg.resolve_slot_target("slot-03", {"slot_shared_proxy_url": None})
    raise AssertionError("missing shared proxy accepted by degrade-check")
except deg._CheckUnavailable:
    pass
auth_path, proxy, email = deg.resolve_slot_target("slot-03", {"slot_shared_proxy_url": "http://127.0.0.1:8889"})
assert proxy == "http://127.0.0.1:8889"
# deg._load_config must carry the slot proxy keys the resolver needs
_deg_cfg_file = _tmp / "deg-cfg.json"
_deg_cfg_file.write_text(json.dumps({
    "slot_shared_proxy_url": "http://127.0.0.1:10808",
    "slot_gateway_health_timeout_sec": 3,
    "degrade_check_min_interval_sec": 0}))
_deg_cfg = deg._load_config(_deg_cfg_file)
assert _deg_cfg.get("slot_shared_proxy_url") == "http://127.0.0.1:10808", _deg_cfg
assert _deg_cfg.get("slot_gateway_health_timeout_sec") == 3, _deg_cfg
assert _deg_cfg.get("degrade_check_min_interval_sec") == 0, _deg_cfg
# auth_file override works without touching host ~/.codex
af = _tmp / "auth-override.json"
af.write_text(json.dumps({"tokens": {"access_token": "tok", "account_id": "acc"}}))
assert deg._check_credentials("codex", auth_file=af)[:2] == ("tok", "acc")
# CLI --slot missing slot exits 2 (fail-closed before probes)
import subprocess
env_cli = dict(os.environ)
env_cli["CODEX_SLOTS_DIR"] = str(_tmp / "slots")
env_cli["CODEX_AUTO_SWITCH_STATE_DIR"] = str(_tmp / "state")
r = subprocess.run([sys.executable, str(ROOT / "tools" / "degrade-check.py"),
                    "--slot", "slot-99", "--no-save"], env=env_cli,
                   capture_output=True, text=True, timeout=30)
assert r.returncode == 2, (r.returncode, r.stderr)

# ---- 7. relogin slot commit writes auth.json + slot.json only ----
from types import SimpleNamespace
fake_args = SimpleNamespace(moltskin_data=str(_tmp / "moltskin"),
                            oauth_store=str(_tmp / "none-cc-oauth.json"),
                            cc_db=str(_tmp / "none-cc.db"))
fake_tokens = {"access_token": "new-access", "refresh_token": "new-refresh",
               "id_token": jwts("a@example.test")}
meta_after = rel.commit_slot_oauth_login(fake_args, "slot-01", fake_tokens, profile_id="prof-1")
assert meta_after["moltskin_profile_id"] == "prof-1"
auth_doc = json.loads((cas._slot_home("slot-01") / "auth.json").read_text())
assert auth_doc["tokens"]["access_token"] == "new-access"
assert (cas._slot_home("slot-01") / "auth.json").stat().st_mode & 0o777 == 0o600
assert not (_tmp / "none-cc-oauth.json").exists() and not (_tmp / "none-cc.db").exists()
# mismatched email rejected
wrong = {"access_token": "x", "refresh_token": "y", "id_token": jwts("other@example.test")}
try:
    rel.commit_slot_oauth_login(fake_args, "slot-01", wrong)
    raise AssertionError("email mismatch accepted")
except rel.ReloginError:
    pass

# Moltskin proxy binding for slot_gateway
mk_db = _tmp / "moltskin"
mk_db.mkdir()
con = sqlite3.connect(str(mk_db / "moltskin.db"))
con.execute("CREATE TABLE proxies (id TEXT PRIMARY KEY, name TEXT NOT NULL, protocol TEXT NOT NULL, host TEXT NOT NULL, port INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'unchecked', created_at TEXT NOT NULL, updated_at TEXT NOT NULL)")
con.execute("CREATE TABLE profiles (id TEXT PRIMARY KEY, name TEXT NOT NULL, proxy_id TEXT, webrtc_policy TEXT)")
con.execute("INSERT INTO profiles (id, name) VALUES ('prof-4', 'd')")
con.commit(); con.close()
ok_bind = rel._sync_slot_moltskin_proxy(
    "slot-04", {"proxy_mode": "slot_gateway", "gateway_port": 28197},
    str(mk_db), profile_id="prof-4")
assert ok_bind is True
con = sqlite3.connect(str(mk_db / "moltskin.db"))
row = con.execute("SELECT p.host, p.port, pf.proxy_id, pf.webrtc_policy FROM profiles pf JOIN proxies p ON p.id=pf.proxy_id WHERE pf.id='prof-4'").fetchone()
con.close()
assert row == ("127.0.0.1", 28197, row[2], "proxy_only")

# ---- 8. safe cross-slot handoff (no raw session/state copy) ----
# Build a closed old-slot session with a rollout containing plain messages
# and an obvious secret shape; the safe handoff must only produce a bounded,
# redacted text summary and never copy the rollout/state row to the new slot.
safe_dir = cas._slot_home("slot-01") / "sessions" / "2026" / "12" / "20"
safe_dir.mkdir(parents=True, exist_ok=True)
safe_rollout = safe_dir / "safe-rollout.jsonl"
safe_lines = [
    {"type": "session_meta", "payload": {"id": "sess-safe", "cwd": "/tmp/safe-proj"}},
    {"type": "response_item", "payload": {"type": "message", "role": "user",
                                          "content": [{"type": "input_text", "text": "Please fix the widget layout"}]}},
    {"type": "response_item", "payload": {"type": "message", "role": "assistant",
                                          "content": [{"type": "output_text", "text": "I updated widget.py; next step is running the tests. Key sk-supersecret12345"}]}},
    {"type": "event_msg", "payload": {"type": "user_message",
                                       "message": "Also check the header spacing"}},
]
safe_rollout.write_text("\n".join(json.dumps(x) for x in safe_lines) + "\n", encoding="utf-8")
con = sqlite3.connect(str(cas._slot_home("slot-01") / "state_5.sqlite"))
con.execute("INSERT OR REPLACE INTO threads (id, rollout_path, created_at, updated_at, source, model_provider, cwd, title, sandbox_policy, approval_mode, first_user_message) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            ("sess-safe", str(safe_rollout), 3, 3, "cli", "openai", "/tmp/safe-proj",
             "Fix widget layout", "x", "never", "Please fix the widget layout"))
con.commit(); con.close()
summary = cas._slot_session_handoff_summary("slot-01", "sess-safe")
assert summary["title"] == "Fix widget layout" and summary["cwd"] == "/tmp/safe-proj"
assert "widget layout" in summary["summary"] and "header spacing" in summary["summary"]
assert "sk-supersecret12345" not in summary["summary"] and "<redacted>" in summary["summary"]
assert len(summary["summary"]) <= 4000
assert not (cas._slot_home("slot-02") / "sessions" / "2026" / "12" / "20" / "safe-rollout.jsonl").exists()
con = sqlite3.connect(str(cas._slot_home("slot-02") / "state_5.sqlite"))
assert con.execute("SELECT COUNT(*) FROM threads WHERE id='sess-safe'").fetchone()[0] == 0
con.close()
composed = cas._safe_handoff_prompt("continue", summary)
assert composed.startswith("continue") and "Account-switch handoff" in composed
assert "Fix widget layout" in composed and "widget.py" in composed

# 8a. Herdr pane safe handoff sends /new, then the summary prompt, and watches
# the fresh session by pane activity.
_orig = {k: getattr(cas, k) for k in ("run", "pane_status", "_notify_resume_failed")}
_orig_sleep = cas.time.sleep
calls = []
prompt_sent = {"v": False}
class _R:
    returncode = 0
    stdout = ""
def _fake_run(cmd, **kw):
    calls.append(list(cmd))
    if cmd[:3] == ["herdr", "agent", "prompt"] and cmd[4] != "/new":
        prompt_sent["v"] = True
    return _R()
def _fake_status(pane):
    return {"agent_status": "working" if prompt_sent["v"] else "idle"}
try:
    cas.run = _fake_run
    cas.pane_status = _fake_status
    cas._notify_resume_failed = lambda *a, **k: None
    cas.time.sleep = lambda s: None
    st_safe = {}
    cas._resume_herdr_panes(["pane-safe"], {"id": "slot-02", "name": "slot-02"}, "",
                            {"continue_prompt": "continue"}, st=st_safe,
                            pane_sessions={"pane-safe": "sess-safe"},
                            handoffs={"sess-safe": summary})
    prompts = [c for c in calls if c[:3] == ["herdr", "agent", "prompt"]]
    assert prompts[0][4] == "/new", prompts
    assert prompts[1][4].startswith("continue") and "Account-switch handoff" in prompts[1][4]
    assert "widget layout" in prompts[1][4]
    wkey = "herdr:sess-safe"
    assert st_safe["resume_watch"][wkey]["fresh"] is True
    cas.check_resume_watch(st_safe, {"continue_prompt": "continue"})
    assert st_safe["resume_watch"][wkey]["seen_busy"] is True
    prompt_sent["v"] = False
    cas.check_resume_watch(st_safe, {"continue_prompt": "continue"})
    assert wkey not in st_safe.get("resume_watch", {})
finally:
    for k, v in _orig.items():
        setattr(cas, k, v)
    cas.time.sleep = _orig_sleep

# 8b. Exec safe handoff spawns a fresh `codex exec` (no resume old id) and
# does not terminate the old session's TUI holder.
_orig = {k: getattr(cas, k) for k in ("thread_info", "_try_spawn_exec",
                                       "_session_tui_pids", "_notify_resume_failed")}
spawned = []
tui_called = []
try:
    cas.thread_info = lambda sid: None
    cas._try_spawn_exec = lambda sid, st: (spawned.append(sid) or True)
    cas._session_tui_pids = lambda sid, cwd="": (tui_called.append(sid) or [])
    cas._notify_resume_failed = lambda *a, **k: None
    st_exec = {}
    ok_exec = cas.exec_resume_session("sess-safe", {"id": "slot-02", "name": "slot-02"},
                                      "", st_exec, {"continue_prompt": "continue"},
                                      handoff=summary)
    assert ok_exec and spawned == ["sess-safe"] and tui_called == []
    entry = st_exec["exec_pending"]["sess-safe"]
    assert entry["fresh"] is True and entry["cwd"] == "/tmp/safe-proj"
    assert "Account-switch handoff" in entry["prompt"] and "widget layout" in entry["prompt"]
    cmd_fresh = cas._exec_resume_cmd("sess-safe", entry)
    assert cmd_fresh[1] == "exec" and "resume" not in cmd_fresh and cmd_fresh[-1] == entry["prompt"]
    cmd_old = cas._exec_resume_cmd("sess-old", {"prompt": "continue"})
    assert "resume" in cmd_old and "sess-old" in cmd_old
finally:
    for k, v in _orig.items():
        setattr(cas, k, v)

# 8c. switch_and_resume chooses migration (default) vs safe handoff and
# never calls slot_migrate_session in safe mode.
_orig = {k: getattr(cas, k) for k in ("slot_activate", "slot_daemon_running",
                                       "_resume_herdr_panes", "exec_resume_session",
                                       "notify_switch", "_schedule_degrade_check",
                                       "_invalidate_quota_snapshot", "_bump_account_event",
                                       "slot_migrate_session", "codex_panes",
                                       "_herdr_tui_panes", "_interactive_tui_sids")}
act_calls = []
handoff_calls = []
exec_calls = []
try:
    def _fake_activate(sid, cfg, st, migrate_sessions=(), migrate_closed=False):
        act_calls.append(list(migrate_sessions))
        return True, "ok"
    cas.slot_activate = _fake_activate
    cas.slot_daemon_running = lambda sid, cfg: True
    cas._resume_herdr_panes = lambda *a, **k: handoff_calls.append(k.get("handoffs"))
    cas.exec_resume_session = lambda *a, **k: exec_calls.append(k.get("handoff"))
    cas.notify_switch = lambda *a, **k: None
    cas._schedule_degrade_check = lambda *a, **k: None
    cas._invalidate_quota_snapshot = lambda *a, **k: None
    cas._bump_account_event = lambda *a, **k: None
    cas.slot_migrate_session = lambda *a, **k: (_ for _ in ()).throw(AssertionError("raw migration called in safe mode"))
    cas.codex_panes = lambda: [{"pane": "pane-open", "session": "sess-open"},
                               {"pane": "pane-idle", "session": None}]
    cas._herdr_tui_panes = lambda: {}
    cas._interactive_tui_sids = lambda: []
    base_cfg = {"account_backend": "slot", "continue_prompt": "continue",
                "auto_continue": True, "resume_backend": "auto",
                "max_switches_per_hour": 0, "restart_daemon": True}
    cand = {"id": "slot-02", "name": "slot-02", "five": 10, "seven": 10}
    ok_safe = cas.switch_and_resume(cand, ["pane-safe"], {}, {**base_cfg, "slot_migrate_sessions_on_switch": False},
                                    pane_sessions={"pane-safe": "sess-safe"})
    assert ok_safe and act_calls[-1] == []
    assert handoff_calls[-1] and "widget layout" in handoff_calls[-1]["sess-safe"]["summary"]
    ok_mig = cas.switch_and_resume(cand, ["pane-safe"], {}, {**base_cfg, "slot_migrate_sessions_on_switch": True},
                                   pane_sessions={"pane-safe": "sess-safe"})
    # Non-affected open pane sessions migrate too, or `codex resume` in the
    # destination slot fails with "No saved session found".
    assert ok_mig and act_calls[-1] == ["sess-safe", "sess-open"], act_calls[-1]
    _st_collect = {"waiting": {"sessions": {"pane-w": "sess-wait"}},
                   "exec_pending": {"sess-exec": {}}, "exec_running": {"sess-run": {}},
                   "resume_watch": {"k": {"sid": "sess-watch"}}}
    assert cas._slot_collect_open_sessions(_st_collect) == [
        "sess-wait", "sess-exec", "sess-run", "sess-watch", "sess-open"]
    assert handoff_calls[-1] == {}
finally:
    for k, v in _orig.items():
        setattr(cas, k, v)

# ---- 8d. stranded-session source fallback: newest rollout wins ----
cas.slot_init("slot-21", email="i@example.test")
cas.slot_init("slot-22", email="j@example.test")
def _fake_thread(slot_id, sid_str, mtime):
    home = cas._slot_home(slot_id)
    rp = home / "sessions" / "2026" / "12" / "21" / f"rollout-x-{sid_str}.jsonl"
    rp.parent.mkdir(parents=True, exist_ok=True)
    rp.write_text("{}\n", encoding="utf-8")
    os.utime(rp, (mtime, mtime))
    con = sqlite3.connect(str(home / "state_5.sqlite"))
    con.execute("CREATE TABLE IF NOT EXISTS threads (id TEXT PRIMARY KEY, rollout_path TEXT)")
    con.execute("INSERT OR REPLACE INTO threads VALUES (?, ?)", (sid_str, str(rp)))
    con.commit(); con.close()
_fake_thread("slot-21", "sess-stranded", 1_700_000_100)
_fake_thread("slot-22", "sess-stranded", 1_700_000_200)  # dst copy ignored
_fake_thread("slot-21", "sess-preferred", 1_700_000_100)
_fake_thread("slot-22", "sess-preferred", 1_700_000_200)
assert cas._slot_find_migration_source("sess-stranded", "slot-22", preferred="slot-01") == "slot-21"
assert cas._slot_find_migration_source("sess-preferred", "slot-22", preferred="slot-21") == "slot-21"
assert cas._slot_find_migration_source("sess-absent", "slot-22", preferred="slot-01") == "slot-01"

# ---- one-click add: slot allocation reuses the email-bound slot, else next free ----
assert cas._slot_allocate_for_email("A@Example.Test") == "slot-01"
_new_sid = cas._slot_allocate_for_email("new@example.test")
assert _new_sid == "slot-05", _new_sid  # slot-05 init above failed by design (dup port)
assert (cas._load_slot_meta(_new_sid) or {}).get("account_email") == "new@example.test"
assert cas._slot_allocate_for_email("new@example.test") == _new_sid
try:
    cas._slot_allocate_for_email("  ")
    raise AssertionError("empty email allocated a slot")
except ValueError:
    pass

# ---- 4b. paginated rollout lineage (history_base names a rollout id) ----
# base rollout (rollout id == thread id) <- segment <- leaf child, canonical names.
cas.slot_init("slot-07", email="g@example.test")
cas.slot_init("slot-08", email="h@example.test")
_lsrc = cas._slot_home("slot-07")
_ldir = _lsrc / "sessions" / "2026" / "12" / "20"
_ldir.mkdir(parents=True, exist_ok=True)
_base_tid = "aaaaaaaa-1111-2222-3333-444444444444"
_seg_rid = "bbbbbbbb-1111-2222-3333-444444444444"
_leaf_tid = "cccccccc-1111-2222-3333-444444444444"


def _rollout_bytes(meta, extra=b'{"type":"response_item","payload":{"role":"user","content":"x"}}\n'):
    return (json.dumps(meta, ensure_ascii=False, separators=(",", ":")) + "\n").encode() + extra


_base_meta = {"type": "session_meta", "payload": {
    "id": _base_tid, "cwd": "/tmp/b", "creator_account_id": "acct-x", "account_scoped": True}}
_base_path = _ldir / f"rollout-2026-12-20T10-00-00-{_base_tid}.jsonl"
_base_raw = _rollout_bytes(_base_meta)
_base_path.write_bytes(_base_raw)
_base_delta = len(_base_raw) - len(_rollout_bytes({"type": "session_meta", "payload": {
    "id": _base_tid, "cwd": "/tmp/b"}}))
_seg_meta = {"type": "session_meta", "payload": {
    "id": _base_tid, "cwd": "/tmp/b", "creator_account_id": "acct-x",
    "history_base": {"thread_id": _base_tid, "end_ordinal_exclusive": 5,
                     "end_byte_offset": len(_base_raw)}}}
_seg_path = _ldir / f"rollout-2026-12-20T11-00-00-{_base_tid}_{_seg_rid}.jsonl"
_seg_raw = _rollout_bytes(_seg_meta)
_seg_path.write_bytes(_seg_raw)
_seg_delta = len(_seg_raw) - len(_rollout_bytes({"type": "session_meta", "payload": {
    "id": _base_tid, "cwd": "/tmp/b",
    "history_base": {"thread_id": _base_tid, "end_ordinal_exclusive": 5,
                     "end_byte_offset": len(_base_raw) - _base_delta}}}))
_leaf_meta = {"type": "session_meta", "payload": {
    "id": _leaf_tid, "cwd": "/tmp/b", "creator_account_id": "acct-x",
    "history_base": {"thread_id": _seg_rid, "end_ordinal_exclusive": 9,
                     "end_byte_offset": len(_seg_raw)}}}
_leaf_path = _ldir / f"rollout-2026-12-20T12-00-00-{_leaf_tid}.jsonl"
_leaf_path.write_bytes(_rollout_bytes(_leaf_meta))
make_state_db(_lsrc / "state_5.sqlite", [
    {"id": _leaf_tid, "rollout_path": str(_leaf_path), "created_at": 3, "updated_at": 3,
     "source": "cli", "model_provider": "openai", "cwd": "/tmp/b", "title": "leaf",
     "sandbox_policy": "x", "approval_mode": "never", "creator_account_id": "acct-x"}])
_res_lineage = cas.slot_migrate_session("slot-07", "slot-08", _leaf_tid)
assert _res_lineage["ok"], _res_lineage
assert _res_lineage["migrated_ids"] == [_leaf_tid], _res_lineage
assert set(_res_lineage["migrated_rollouts"]) == {_seg_rid, _base_tid}, _res_lineage
_dst_leaf = cas._slot_home("slot-08") / "sessions" / "2026" / "12" / "20" / _leaf_path.name
_dst_seg = cas._slot_home("slot-08") / "sessions" / "2026" / "12" / "20" / _seg_path.name
_dst_base = cas._slot_home("slot-08") / "sessions" / "2026" / "12" / "20" / _base_path.name
assert _dst_leaf.exists() and _dst_seg.exists() and _dst_base.exists()
for _p in (_dst_leaf, _dst_seg, _dst_base):
    assert "creator_account_id" not in json.loads(_p.read_text().splitlines()[0])["payload"], _p
_leaf_obj = json.loads(_dst_leaf.read_text().splitlines()[0])
_seg_obj = json.loads(_dst_seg.read_text().splitlines()[0])
assert _leaf_obj["payload"]["history_base"]["end_byte_offset"] == len(_seg_raw) - _seg_delta
assert _seg_obj["payload"]["history_base"]["end_byte_offset"] == len(_base_raw) - _base_delta
_con8 = sqlite3.connect(str(cas._slot_home("slot-08") / "state_5.sqlite"))
assert _con8.execute("SELECT COUNT(*) FROM threads").fetchone()[0] == 1
assert _con8.execute("SELECT COUNT(*) FROM threads WHERE id IN (?,?)", (_seg_rid, _base_tid)).fetchone()[0] == 0
_con8.close()
# A missing lineage rollout fails closed.
_orphan_meta = {"type": "session_meta", "payload": {
    "id": "dddddddd-1111-2222-3333-444444444444", "cwd": "/tmp/o",
    "history_base": {"thread_id": "eeeeeeee-1111-2222-3333-444444444444",
                     "end_ordinal_exclusive": 3, "end_byte_offset": 10}}}
cas.slot_init("slot-09", email="i@example.test")
cas.slot_init("slot-10", email="j@example.test")
_osrc = cas._slot_home("slot-09")
_odir = _osrc / "sessions" / "2026" / "12" / "20"
_odir.mkdir(parents=True, exist_ok=True)
_orphan_path = _odir / "rollout-2026-12-20T13-00-00-dddddddd-1111-2222-3333-444444444444.jsonl"
_orphan_path.write_bytes(_rollout_bytes(_orphan_meta))
make_state_db(_osrc / "state_5.sqlite", [
    {"id": "dddddddd-1111-2222-3333-444444444444", "rollout_path": str(_orphan_path),
     "created_at": 4, "updated_at": 4, "source": "cli", "model_provider": "openai",
     "cwd": "/tmp/o", "title": "o", "sandbox_policy": "x", "approval_mode": "never"}])
_res_orphan = cas.slot_migrate_session("slot-09", "slot-10", "dddddddd-1111-2222-3333-444444444444")
assert not _res_orphan["ok"] and "lineage rollout missing" in _res_orphan["error"], _res_orphan

# ---- host bulk import: pre-slot ~/.codex sessions into a slot ----
_old_home = os.environ.get("HOME")
try:
    _fh_codex = _tmp / "fakehome" / ".codex"
    _hsess = _fh_codex / "sessions" / "2026" / "01" / "01"
    _hsess.mkdir(parents=True, exist_ok=True)
    _hfile = _hsess / "host1.jsonl"
    _hfile.write_bytes((json.dumps({"type": "session_meta", "payload": {
        "id": "host-sess", "cwd": "/tmp/h", "creator_account_id": "acct-x",
        "account_scoped": True}}, separators=(",", ":")) + "\n").encode()
        + b'{"type":"response_item","payload":{"role":"user","content":"old"}}\n')
    _old = time.time() - 86400
    os.utime(_hfile, (_old, _old))
    make_state_db(_fh_codex / "state_5.sqlite", [
        {"id": "host-sess", "rollout_path": str(_hfile), "created_at": 1,
         "updated_at": 1, "source": "cli", "model_provider": "openai", "cwd": "/tmp/h",
         "title": "h", "sandbox_policy": "x", "approval_mode": "never",
         "creator_account_id": "acct-x"}])
    os.environ["HOME"] = str(_tmp / "fakehome")
    _dry = cas.slot_import_host_sessions("slot-02", {}, dry_run=True)
    assert _dry["total"] == 1 and _dry["migrated"] == ["host-sess"] and not _dry["failed"], _dry
    _imp = cas.slot_import_host_sessions("slot-02", {})
    assert _imp["migrated"] == ["host-sess"] and not _imp["failed"], _imp
    _dst_file = cas._slot_home("slot-02") / "sessions" / "2026" / "01" / "01" / "host1.jsonl"
    assert _dst_file.exists()
    _hobj = json.loads(_dst_file.read_text().splitlines()[0])
    assert "creator_account_id" not in _hobj["payload"]
    _imp2 = cas.slot_import_host_sessions("slot-02", {})
    assert _imp2["skipped_existing"] == 1 and _imp2["migrated"] == [], _imp2
finally:
    if _old_home is None:
        os.environ.pop("HOME", None)
    else:
        os.environ["HOME"] = _old_home

print("slot isolation tests OK")
