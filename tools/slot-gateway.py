#!/usr/bin/env python3
"""Slot-isolation pluggable proxy gateway renderer/validator (Phase 4).

Renders `~/codex-slots/gateway/sing-box.json` (and a compose.yaml template)
from each slot's `slot.json` + `proxy.secret.json`, enforcing the
fail-closed domain split:

- OpenAI / ChatGPT / Codex domains for a slot's inbound are routed ONLY to
  that slot's upstream proxy outbound (no direct fallback).
- All other traffic goes to the host default route (`direct`).
- Missing proxy credentials, duplicate/out-of-range ports, or an unhealthy
  local gateway are hard errors (exit 1); nothing falls back to direct.

Usage:
  tools/slot-gateway.py render [--slots-dir DIR] [--check]
  tools/slot-gateway.py check  [--slots-dir DIR] [--json]
  tools/slot-gateway.py --describe
"""
from __future__ import annotations

import argparse
import json
import os
import re
import socket
import sys
import time
from pathlib import Path

SLOT_ID_RE = re.compile(r"^slot-[0-9]{2,}$")
PORT_RANGE = (28101, 28199)
OPENAI_DOMAIN_SUFFIXES = [
    "openai.com", "chatgpt.com", "oaistatic.com", "oaiusercontent.com",
    "openai.org", "chatgpt.livekit.cloud", "ai.com", "sora.com",
    "openai.com.cdn.cloudflare.net",
]
OPENAI_EXACT_DOMAINS = [
    "api.openai.com", "auth.openai.com", "auth0.openai.com",
    "chatgpt.com", "chat.openai.com", "cdn.oaistatic.com",
    "ab.chatgpt.com", "ws.chatgpt.com", "telemetry.openai.com",
]

def _slots_root(arg=None):
    if arg:
        return Path(arg)
    env = os.environ.get("CODEX_SLOTS_DIR")
    return Path(env) if env else (Path.home() / "codex-slots")


def _load_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _atomic_write(path, text, mode=0o600):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    try:
        os.chmod(tmp, mode)
    except OSError:
        pass
    os.replace(tmp, path)
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def _validate_secret(secret):
    if not isinstance(secret, dict):
        return "proxy.secret.json is not an object"
    if secret.get("schema_version") not in (None, 1):
        return "proxy.secret.json schema_version must be 1"
    host = secret.get("host")
    port = secret.get("port")
    if not isinstance(host, str) or not host.strip():
        return "proxy.secret.json host missing"
    if not isinstance(port, int) or isinstance(port, bool) or not (1 <= port <= 65535):
        return "proxy.secret.json port invalid"
    if secret.get("type", "http") not in ("http", "https", "socks5", "socks5h"):
        return "proxy.secret.json type unsupported"
    return None


def _collect(slots_root):
    """Return (entries, errors); entries contain slot_id/meta/secret."""
    idx_path = Path(slots_root) / "slots.json"
    errors = []
    entries = []
    if not idx_path.exists():
        return entries, [f"slots index missing: {idx_path}"]
    try:
        idx = _load_json(idx_path)
    except Exception as e:
        return entries, [f"slots index unreadable: {e}"]
    ids = idx.get("slots") if isinstance(idx.get("slots"), list) else []
    ports = {}
    for sid in ids:
        if not isinstance(sid, str) or not SLOT_ID_RE.match(sid):
            errors.append(f"invalid slot id in index: {sid!r}")
            continue
        sdir = Path(slots_root) / sid
        try:
            meta = _load_json(sdir / "slot.json")
        except Exception as e:
            errors.append(f"{sid}: slot.json unreadable: {e}")
            continue
        if meta.get("proxy_mode") != "slot_gateway":
            continue
        if not meta.get("enabled", True):
            continue
        port = meta.get("gateway_port")
        if not isinstance(port, int) or isinstance(port, bool) or not (PORT_RANGE[0] <= port <= PORT_RANGE[1]):
            errors.append(f"{sid}: gateway_port invalid/out of range")
            continue
        if port in ports:
            errors.append(f"{sid}: gateway_port {port} duplicates {ports[port]}")
            continue
        ports[port] = sid
        spath = sdir / "proxy.secret.json"
        if not spath.exists():
            errors.append(f"{sid}: proxy.secret.json missing (fail-closed)")
            continue
        try:
            secret = _load_json(spath)
        except Exception as e:
            errors.append(f"{sid}: proxy.secret.json unreadable: {e}")
            continue
        err = _validate_secret(secret)
        if err:
            errors.append(f"{sid}: {err}")
            continue
        entries.append({"slot_id": sid, "meta": meta, "secret": secret,
                        "port": port})
    return entries, errors


def render_config(entries):
    """Build the sing-box config dict: OpenAI domains fail-closed per slot."""
    inbounds = []
    outbounds = [{"type": "direct", "tag": "direct"}]
    rules = []
    for e in entries:
        sid = e["slot_id"]
        port = e["port"]
        sec = e["secret"]
        in_tag = f"in-{sid}"
        up_tag = f"up-{sid}"
        inbounds.append({
            "type": "mixed", "tag": in_tag,
            "listen": "127.0.0.1", "listen_port": port,
            "domain_strategy": "ipv4_only",
        })
        ob = {
            "type": "socks" if str(sec.get("type", "http")).startswith("socks") else "http",
            "tag": up_tag,
            "server": sec["host"],
            "server_port": int(sec["port"]),
            "domain_strategy": "ipv4_only",
        }
        if sec.get("username"):
            ob["username"] = str(sec["username"])
        if sec.get("password"):
            ob["password"] = str(sec["password"])
        outbounds.append(ob)
        # OpenAI/ChatGPT/Codex domains: ONLY the slot upstream (no fallback).
        rules.append({
            "inbound": [in_tag],
            "domain_suffix": list(OPENAI_DOMAIN_SUFFIXES),
            "outbound": up_tag,
        })
        rules.append({
            "inbound": [in_tag],
            "domain": list(OPENAI_EXACT_DOMAINS),
            "outbound": up_tag,
        })
        # IPv6 literal destinations are blocked on the fail-closed path.
        rules.append({
            "inbound": [in_tag],
            "ip_cidr": ["::/0"],
            "outbound": "block",
        })
    outbounds.append({"type": "block", "tag": "block"})
    return {
        "log": {"level": "warn"},
        "dns": {"servers": [{"tag": "local", "address": "local"}]},
        "inbounds": inbounds,
        "outbounds": outbounds,
        "route": {
            "auto_detect_interface": True,
            "final": "direct",
            "rules": rules,
        },
    }


COMPOSE_TEMPLATE = """# Slot gateway (Phase 4) - generated by tools/slot-gateway.py
# Rootless Podman: binds only 127.0.0.1 gateway ports; sing-box.json holds
# upstream credentials (0600, never commit). Non-OpenAI traffic exits via
# the host default route; OpenAI domains are fail-closed to slot upstreams.
services:
  codex-proxy-gateway:
    image: ghcr.io/sagernet/sing-box:latest
    container_name: codex-proxy-gateway
    restart: unless-stopped
    network_mode: host
    command: ["run", "-c", "/etc/sing-box/config.json"]
    volumes:
      - ./sing-box.json:/etc/sing-box/config.json:ro,Z
"""


def cmd_render(args):
    root = _slots_root(args.slots_dir)
    entries, errors = _collect(root)
    if errors:
        for e in errors:
            print(f"ERROR: {e}", file=sys.stderr)
        print("fail-closed: refusing to render gateway config", file=sys.stderr)
        return 1
    if not entries:
        print("no enabled slot_gateway slots; nothing to render")
        return 0
    cfg = render_config(entries)
    gdir = root / "gateway"
    gdir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(gdir, 0o700)
    except OSError:
        pass
    _atomic_write(gdir / "sing-box.json",
                  json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", 0o600)
    if not (gdir / "compose.yaml").exists():
        _atomic_write(gdir / "compose.yaml", COMPOSE_TEMPLATE, 0o644)
    print(f"rendered {gdir / 'sing-box.json'} for {len(entries)} slot(s): "
          + ", ".join(f"{e['slot_id']}:127.0.0.1:{e['port']}" for e in entries))
    if args.check:
        return cmd_check(args)
    return 0


def _listen_ok(port, timeout=1.0):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    except OSError:
        return False


def cmd_check(args):
    root = _slots_root(args.slots_dir)
    entries, errors = _collect(root)
    health = []
    for e in entries:
        ok = _listen_ok(e["port"])
        health.append({"slot_id": e["slot_id"], "port": e["port"], "listening": ok})
        if not ok:
            errors.append(f"{e['slot_id']}: gateway 127.0.0.1:{e['port']} not listening (fail-closed)")
    rendered = (root / "gateway" / "sing-box.json").exists()
    out = {"ok": not errors, "rendered": rendered, "slots": health, "errors": errors}
    if getattr(args, "json", False):
        print(json.dumps(out, ensure_ascii=False, indent=1))
    else:
        for e in errors:
            print(f"ERROR: {e}", file=sys.stderr)
        print(f"gateway check ok={out['ok']} rendered={rendered} slots={len(health)}")
    return 0 if out["ok"] else 1


def describe():
    return {
        "name": "slot-gateway",
        "title": {"zh": "槽位代理网关", "en": "Slot proxy gateway"},
        "params": [],
    }


def main(argv=None):
    ap = argparse.ArgumentParser(description="Render/validate slot-isolation sing-box gateway (Phase 4)")
    sub = ap.add_subparsers(dest="cmd")
    r = sub.add_parser("render")
    r.add_argument("--slots-dir", default=None)
    r.add_argument("--check", action="store_true")
    c = sub.add_parser("check")
    c.add_argument("--slots-dir", default=None)
    c.add_argument("--json", action="store_true")
    ap.add_argument("--describe", action="store_true")
    ap.add_argument("--slots-dir", dest="slots_dir_global", default=None)
    args = ap.parse_args(argv)
    if args.describe:
        print(json.dumps(describe(), ensure_ascii=False, indent=1))
        return 0
    if args.cmd == "render":
        if getattr(args, "slots_dir", None) is None:
            args.slots_dir = args.slots_dir_global
        return cmd_render(args)
    if args.cmd == "check":
        if getattr(args, "slots_dir", None) is None:
            args.slots_dir = args.slots_dir_global
        return cmd_check(args)
    ap.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
