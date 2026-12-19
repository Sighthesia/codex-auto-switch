#!/usr/bin/env python3
"""Phase 0 isolation probes for the slot-isolation design (P0-1 .. P0-4).

Runs entirely in an isolated temp directory (CODEX_SLOTS_DIR /
CODEX_AUTO_SWITCH_STATE_DIR / CODEX_AUTO_SWITCH_CONFIG) and never touches the
production ~/.codex, CC Switch DB, real daemons or running sessions.

Usage:
  tools/slot-probe.py [--workdir DIR] [--json]
  tools/slot-probe.py --keep   # keep the temp workdir for inspection
"""
from __future__ import annotations

import argparse
import importlib.machinery
import importlib.util
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load_main():
    loader = importlib.machinery.SourceFileLoader("cas_probe", str(ROOT / "codex-auto-switch"))
    spec = importlib.util.spec_from_loader("cas_probe", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    mod.log = lambda *a, **k: None
    return mod


def probe_p01(cas, work):
    """bwrap dual machine-id, hostname, CODEX_HOME/installation_id isolation."""
    a = cas.slot_init("slot-01", email="probe-a@example.test", account_id="probe-a",
                      auth_file=str(work / "probe-auth.json"))
    b = cas.slot_init("slot-02", email="probe-b@example.test", account_id="probe-b")
    va = cas._slot_verify_isolation("slot-01")
    vb = cas._slot_verify_isolation("slot-02")
    r = cas._slot_run("slot-01", ["codex", "--version"], timeout=30)
    hosts_iid = ""
    try:
        hosts_iid = (Path.home() / ".codex" / "installation_id").read_text().strip()
    except OSError:
        pass
    obs_a, obs_b = va.get("observed", {}), vb.get("observed", {})
    checks = {
        "slot_a_isolated": va.get("ok", False),
        "slot_b_isolated": vb.get("ok", False),
        "machine_ids_distinct": obs_a.get("machine_etc") != obs_b.get("machine_etc")
                               and bool(obs_a.get("machine_etc")),
        "installation_ids_distinct": obs_a.get("installation_id") != obs_b.get("installation_id")
                                     and obs_a.get("installation_id") != hosts_iid,
        "codex_version_rc0": r.returncode == 0,
        "codex_version": (r.stdout or "").strip().splitlines()[-1] if r.stdout else "",
        # Local toolchain/view inside the sandbox: git + shared AGENTS.md path
        "host_toolchain_visible": cas._slot_run(
            "slot-01", ["bash", "-c", "command -v git >/dev/null && test -r /etc/machine-id"], timeout=20
        ).returncode == 0,
    }
    return {"name": "P0-1", "ok": all(v for k, v in checks.items()
                                      if k not in ("machine_ids_distinct", "installation_ids_distinct", "codex_version")
                                      or v) and all(checks[k] for k in checks)
            , "checks": checks,
            "slot_a": obs_a, "slot_b": obs_b}


def probe_p02(cas, work):
    """Codex proxy env references + bwrap proxy injection (static/env probe).

    A full live leak test needs a real account and is run manually with
    `codex` + a logging proxy (see .specs/slot-isolation.md P0-2).
    """
    codex_bin = shutil.which("codex") or "/usr/bin/codex"
    names = ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
             "NO_PROXY", "CODEX_NETWORK_PROXY")
    found = {}
    try:
        raw = Path(codex_bin).read_bytes()
        for n in names:
            found[n] = n.encode() in raw
    except OSError as e:
        found = {"error": str(e)}
    # Inject shared proxy URL and verify the bwrap environment carries it.
    os.environ["CODEX_SLOTS_DIR"] = str(cas._slots_root())
    try:
        cas._slot_update_meta("slot-01", {"proxy_mode": "shared"})
        r = cas._slot_run("slot-01", ["bash", "-c", "printf '%s' \"$HTTPS_PROXY|$NO_PROXY\""],
                          cfg={"slot_shared_proxy_url": "http://127.0.0.1:28999"}, timeout=20)
        env_val = (r.stdout or "").strip()
        cas._slot_update_meta("slot-01", {"proxy_mode": "direct"})
    except Exception as e:
        env_val = f"ERR:{e}"
    # Fail-closed check: shared without url must refuse to start a process.
    cas._slot_update_meta("slot-01", {"proxy_mode": "shared"})
    try:
        cas.slot_env("slot-01", {"slot_shared_proxy_url": None})
        fail_closed = False
    except RuntimeError:
        fail_closed = True
    cas._slot_update_meta("slot-01", {"proxy_mode": "direct"})
    checks = {
        "proxy_env_strings_present": all(found.get(n) for n in
                                         ("http_proxy", "https_proxy", "all_proxy", "NO_PROXY")),
        "env_injection_ok": env_val == "http://127.0.0.1:28999|127.0.0.1,localhost,::1",
        "shared_missing_fail_closed": fail_closed,
        "live_leak_test": "manual (requires credential)",
    }
    return {"name": "P0-2", "ok": checks["proxy_env_strings_present"] and checks["env_injection_ok"]
            and fail_closed, "checks": checks, "observed": {"proxy_strings": found,
                                                             "injected": env_val}}


def probe_p03(cas, work):
    """Fixed control socket / single-active daemon hot switch."""
    def _managed():
        raw = subprocess.run(
            ["ps", "-eo", "pid,args"], capture_output=True, text=True).stdout
        return [ln for ln in raw.splitlines()
                if str(work / "slots") in ln and "/bin/codex" in ln
                and "app-server" in ln and "--managed-daemon" in ln]
    ok1 = cas.slot_start("slot-01", cas.load_config())
    cas._slot_set_active("slot-01")
    time.sleep(1)
    managed1 = _managed()
    ok2 = cas.slot_activate("slot-02", cas.load_config(), None, migrate_sessions=[])[0]
    time.sleep(1)
    managed2 = _managed()
    stopped1 = not cas.slot_daemon_running("slot-01", cas.load_config())
    running2 = cas.slot_daemon_running("slot-02", cas.load_config())
    cas.slot_stop("slot-02", cas.load_config())
    checks = {
        "slot_01_started": ok1,
        "slot_02_activated": ok2,
        "single_active_process": len(managed1) == 1 and len(managed2) == 1
                                 and any("slot-02" in ln for ln in managed2),
        "old_slot_stopped": stopped1,
        "new_slot_running": running2,
    }
    return {"name": "P0-3", "ok": all(checks.values()), "checks": checks}


def probe_p04(cas, work):
    """Synthetic single-session cross-slot migration with fork lineage."""
    st = work / "p04"
    st.mkdir(exist_ok=True)
    src_home = cas._slot_home("slot-01")
    db = src_home / "state_5.sqlite"
    if db.exists():
        db.unlink()
    con = sqlite3.connect(str(db))
    con.execute("""CREATE TABLE threads (
        id TEXT PRIMARY KEY, rollout_path TEXT NOT NULL, created_at INTEGER NOT NULL,
        updated_at INTEGER NOT NULL, source TEXT NOT NULL, model_provider TEXT NOT NULL,
        cwd TEXT NOT NULL, title TEXT NOT NULL, sandbox_policy TEXT NOT NULL,
        approval_mode TEXT NOT NULL, creator_user_id TEXT, creator_account_id TEXT)""")
    sdir = src_home / "sessions" / "probe"
    sdir.mkdir(parents=True, exist_ok=True)
    pmeta = {"type": "session_meta", "payload": {
        "id": "probe-parent", "cwd": "/tmp", "creator_account_id": "a", "creator_user_id": "u"}}
    pfile = sdir / "parent.jsonl"
    praw = (json.dumps(pmeta, ensure_ascii=False, separators=(",", ":")) + "\n").encode() + b'{"x":1}\n'
    pfile.write_bytes(praw)
    cmeta = {"type": "session_meta", "payload": {
        "id": "probe-child", "cwd": "/tmp", "creator_account_id": "a",
        "history_base": {"thread_id": "probe-parent", "end_byte_offset": len(praw)}}}
    cfile = sdir / "child.jsonl"
    craw = (json.dumps(cmeta, ensure_ascii=False, separators=(",", ":")) + "\n").encode() + b'{"x":2}\n'
    cfile.write_bytes(craw)
    con.executemany(
        "INSERT INTO threads (id,rollout_path,created_at,updated_at,source,model_provider,cwd,title,sandbox_policy,approval_mode,creator_user_id,creator_account_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        [("probe-parent", str(pfile), 1, 1, "cli", "openai", "/tmp", "p", "x", "never", "u", "a"),
         ("probe-child", str(cfile), 2, 2, "cli", "openai", "/tmp", "c", "x", "never", "u", "a")])
    con.commit(); con.close()
    res = cas.slot_migrate_session("slot-01", "slot-02", "probe-child")
    ok = bool(res.get("ok"))
    child_dst = None
    if ok:
        child_dst = cas._slot_home("slot-02") / "sessions" / "probe" / "child.jsonl"
    src_logs = cas._slot_home("slot-01") / "logs_2.sqlite"
    dst_logs = cas._slot_home("slot-02") / "logs_2.sqlite"
    logs_isolated = True
    try:
        if dst_logs.exists() and src_logs.exists():
            logs_isolated = not os.path.samefile(src_logs, dst_logs)
    except OSError:
        logs_isolated = True
    checks = {
        "migration_ok": ok,
        "fork_lineage_migrated": set(res.get("migrated_ids") or []) == {"probe-parent", "probe-child"},
        "creator_stripped": False,
        "offset_adjusted": False,
        "backup_written": bool(res.get("backup_dir") and Path(res["backup_dir"]).exists()),
        "logs_isolated": logs_isolated,
    }
    if child_dst and child_dst.exists():
        obj = json.loads(child_dst.read_text().splitlines()[0])
        pay = obj.get("payload", {})
        checks["creator_stripped"] = "creator_account_id" not in pay and "creator_user_id" not in pay
        off = (pay.get("history_base") or {}).get("end_byte_offset")
        checks["offset_adjusted"] = isinstance(off, int) and off < len(praw)
    return {"name": "P0-4", "ok": all(checks.values()), "checks": checks, "migration": res}


def main(argv=None):
    ap = argparse.ArgumentParser(description="Slot isolation Phase 0 probes")
    ap.add_argument("--workdir", default=None)
    ap.add_argument("--keep", action="store_true")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    work = Path(a.workdir) if a.workdir else Path(tempfile.mkdtemp(prefix="codex-slot-spike-"))
    work.mkdir(parents=True, exist_ok=True)
    os.environ["CODEX_SLOTS_DIR"] = str(work / "slots")
    os.environ["CODEX_AUTO_SWITCH_STATE_DIR"] = str(work / "state")
    os.environ["CODEX_AUTO_SWITCH_CONFIG"] = str(work / "config.json")
    (work / "config.json").write_text(json.dumps({"account_backend": "slot"}))
    # fake auth for slot-01 (no network, never printed)
    auth = work / "probe-auth.json"
    auth.write_text(json.dumps({"auth_mode": "chatgpt", "tokens": {
        "access_token": "probe-only", "refresh_token": "probe-only", "id_token": "", "account_id": "probe-a"}}))
    try:
        os.chmod(auth, 0o600)
    except OSError:
        pass
    cas = _load_main()
    results = []
    for fn in (probe_p01, probe_p02, probe_p03, probe_p04):
        try:
            r = fn(cas, work)
        except Exception as e:
            r = {"name": fn.__name__.split("_")[-1].upper(), "ok": False, "error": f"{type(e).__name__}: {e}"}
        results.append(r)
    out = {"workdir": str(work), "ok": all(r.get("ok") for r in results), "probes": results}
    if a.json:
        print(json.dumps(out, ensure_ascii=False, indent=1))
    else:
        for r in results:
            print(f"[{r.get('name')}] {'PASS' if r.get('ok') else 'FAIL'}")
            if r.get("checks"):
                for k, v in r["checks"].items():
                    print(f"  {k}: {v}")
            if r.get("error"):
                print(f"  error: {r['error']}")
        print(f"workdir: {work}  overall: {'PASS' if out['ok'] else 'FAIL'}")
    if not a.keep and a.workdir is None:
        shutil.rmtree(work, ignore_errors=True)
    return 0 if out["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
