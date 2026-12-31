"""Tests for reboot recovery: dangling host control link, desktop detection,
and active-slot daemon startup without switching."""
import importlib.machinery
import importlib.util
import json
import os
import socket
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_tmp = Path(tempfile.mkdtemp(prefix="cas-boot-test-"))
os.environ["CODEX_AUTO_SWITCH_STATE_DIR"] = str(_tmp / "state")
os.environ["CODEX_AUTO_SWITCH_CONFIG"] = str(_tmp / "config.json")
os.environ["CODEX_SLOTS_DIR"] = str(_tmp / "slots")


def _load(name, path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


cas = _load("cas_boot", ROOT / "codex-auto-switch")

# Keep slot_init from copying multi-GB host runtime releases into /tmp tmpfs.
import atexit
import shutil
_seed_rt = cas.STATE_DIR / "runtime" / "releases" / "0.0.0-testseed"
_seed_rt.mkdir(parents=True, exist_ok=True)
(_seed_rt / "placeholder").write_text("seed", encoding="utf-8")
atexit.register(lambda: shutil.rmtree(_tmp, ignore_errors=True))

# ---- 1. stale host control symlink cleanup ----
cas.slot_init("slot-01", email="a@example.test", account_id="acct-a",
              proxy_mode="direct")
cas.slot_init("slot-02", email="b@example.test", account_id="acct-b",
              proxy_mode="direct")
cas._slot_set_active("slot-01")

host_home = _tmp / "host-home"
host_codex = host_home / ".codex"
ctrl = host_codex / "app-server-control"
ctrl.mkdir(parents=True, exist_ok=True)
host_link = ctrl / "app-server-control.sock"

dead_target = f"/tmp/codex-daemon-{os.getuid()}/deadbeef"
host_link.symlink_to(dead_target)
assert cas._slot_cleanup_stale_host_link(host_home=host_home) is True
assert not host_link.is_symlink() and not host_link.exists()

# Foreign host link target is never removed.
host_link.symlink_to("/tmp/someone-else-daemon.sock")
assert cas._slot_cleanup_stale_host_link(host_home=host_home) is False
assert host_link.is_symlink()
host_link.unlink()

# A live bound slot-daemon socket is kept.
live_path = f"/tmp/cas-boot-live-{os.getpid()}.sock"
try:
    os.unlink(live_path)
except OSError:
    pass
srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
srv.bind(live_path)
srv.listen(1)
try:
    slot_ctrl = cas._slot_home("slot-01") / "app-server-control"
    slot_ctrl.mkdir(parents=True, exist_ok=True)
    (slot_ctrl / "app-server-control.sock").symlink_to(live_path)
    host_link.symlink_to(live_path)
    assert cas._slot_cleanup_stale_host_link(host_home=host_home) is False
    assert host_link.is_symlink()
    host_link.unlink()
finally:
    srv.close()
    try:
        os.unlink(live_path)
    except OSError:
        pass

# ---- 2. desktop ChatGPT/Codex client detection ----
_orig_cmdlines = cas._codex_cmdlines
try:
    cas._codex_cmdlines = lambda: ["/usr/lib/chatgpt/ChatGPT --type=renderer"]
    assert cas.codex_client_present() is True
    cas._codex_cmdlines = lambda: ["/usr/lib/chatgpt/resources/codex app-server --stdio"]
    assert cas.codex_client_present() is True
    cas._codex_cmdlines = lambda: ["/opt/openai-codex/bin/codex app-server --managed-daemon"]
    assert cas.codex_client_present() is False
    cas._codex_cmdlines = lambda: ["/usr/bin/codex"]
    assert cas.codex_client_present() is True
    cas._codex_cmdlines = lambda: ["/bin/fish"]
    assert cas.codex_client_present() is False
finally:
    cas._codex_cmdlines = _orig_cmdlines

# ---- 3. active slot daemon ensure/restart ----
cfg = {"account_backend": "slot"}
calls = []
_orig = {
    "slot_daemon_running": cas.slot_daemon_running,
    "slot_activate": cas.slot_activate,
    "slot_ensure_host_links": cas._slot_ensure_host_links,
    "_non_official_pause_active": cas._non_official_pause_active,
    "_active_unix_socket_paths": cas._active_unix_socket_paths,
}
try:
    cas._non_official_pause_active = lambda c: False
    cas._active_unix_socket_paths = lambda: set()
    cas._slot_ensure_host_links = lambda sid, host_home=None: True

    def fake_activate(sid, cfg=None, st=None, migrate_sessions=(), **kwargs):
        calls.append(sid)
        return True, "ok"

    cas.slot_daemon_running = lambda sid, cfg=None: False
    cas.slot_activate = fake_activate
    cas._SLOT_DAEMON_PROBE["ts"] = 0.0
    assert cas._slot_ensure_active_daemon(cfg, host_home=host_home) is True
    assert calls == ["slot-01"], calls

    # Non-official relay pause must not start the slot daemon.
    calls.clear()
    cas._non_official_pause_active = lambda c: True
    cas._SLOT_DAEMON_PROBE["ts"] = 0.0
    assert cas._slot_ensure_active_daemon(cfg, host_home=host_home) is False
    assert calls == []

    # Throttle: a second probe within 10s does not spawn bwrap again.
    cas._non_official_pause_active = lambda c: False
    probe_n = {"n": 0}

    def counting_running(sid, cfg=None):
        probe_n["n"] += 1
        return False

    cas.slot_daemon_running = counting_running
    cas._SLOT_DAEMON_PROBE["ts"] = 0.0
    assert cas._slot_ensure_active_daemon(cfg, host_home=host_home) is True
    assert probe_n["n"] == 1
    assert cas._slot_ensure_active_daemon(cfg, host_home=host_home) is False
    assert probe_n["n"] == 1
finally:
    for k, v in _orig.items():
        setattr(cas, k, v)

# ---- 4. live host link path only repairs links (no daemon probe) ----
try:
    live_set = {os.path.realpath(live_path)}
    cas._active_unix_socket_paths = lambda: live_set
    cas._slot_ensure_host_links = lambda sid, host_home=None: True
    host_link.symlink_to(live_path)
    calls.clear()
    cas.slot_activate = lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not activate"))
    assert cas._slot_ensure_active_daemon(cfg, host_home=host_home) is True
    host_link.unlink()
finally:
    for k, v in _orig.items():
        setattr(cas, k, v)
    cas._non_official_pause_active = _orig["_non_official_pause_active"]

# ---- 5. ensure must not revert a manual switch that won the lock race ----
cas._slot_set_active("slot-02")
_inner = []
_orig_inner = cas._slot_activate_inner
_orig_stop = cas.slot_stop
try:
    cas._slot_activate_inner = lambda sid, **k: (_inner.append(sid), (True, "ok"))[1]
    ok, detail = cas.slot_activate("slot-01", only_if_active="slot-01")
    assert ok is True and "changed" in detail, (ok, detail)
    assert _inner == [], _inner

    stopped = []
    cas.slot_stop = lambda sid, cfg=None: (stopped.append(sid), True)[1]
    cas._slot_stop_stray_daemons("slot-01", {"account_backend": "slot"}, force=True)
    assert stopped == [], stopped
finally:
    cas._slot_activate_inner = _orig_inner
    cas.slot_stop = _orig_stop
    cas._slot_set_active("slot-01")

print("PASS test_slot_boot_recovery")
