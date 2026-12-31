#!/usr/bin/env python3
"""Re-login expired Codex accounts through CC Switch browser login + Moltskin profiles.

CC Switch's browser login flow owns OAuth PKCE, the localhost:1455 callback,
token exchange and provider-binding preservation. This script supplies the
browser side: it waits for the authorize link copied by CC Switch, opens it in
the matching Moltskin profile, picks the account + Team workspace, and lets the
redirect hit CC Switch's callback listener. It never writes the CC Switch OAuth
store; it only polls it read-only to confirm the account's token generation
advanced.

Usage:
  tools/relogin-moltskin.py --list
  tools/relogin-moltskin.py --account user@example.com
  tools/relogin-moltskin.py --all

Re-login (both modes) first ensures the profile's ChatGPT *web* login:
when the browser session has expired it fills the password/TOTP Moltskin
has stored for the profile and clicks Continue (phone-SMS / email-code /
CAPTCHA steps wait for the user in the visible window), then drives the
OAuth authorize -> callback -> CC Switch commit flow.

In CC Switch: Auth Center -> turn off "open browser on login" (or use the
pending login's "Copy link" button) -> click Re-login on the printed account.
The link is copied to the clipboard; this script consumes it automatically.
Requires `wl-paste`/`xclip` for clipboard access and a running CC Switch GUI.
"""
from __future__ import annotations

import argparse
import base64
import contextlib
import hashlib
import hmac
import http.server
import struct
import uuid
import json
import os
import re
import secrets
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import http.cookiejar
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

try:
    import fcntl
except ImportError:
    fcntl = None

DEFAULT_OAUTH = Path(os.environ.get(
    "CC_SWITCH_OAUTH_JSON", Path.home() / ".cc-switch/codex_oauth_auth.json"))
DEFAULT_CC_DB = Path(os.environ.get(
    "CC_SWITCH_DB", Path.home() / ".cc-switch/cc-switch.db"))
DEFAULT_QUOTA_CACHE = Path(os.environ.get(
    "CODEX_AUTO_SWITCH_STATE_DIR", Path.home() / ".local/state/codex-auto-switch")) / "quota-cache.json"
DEFAULT_MOLTSKIN_DATA = Path(os.environ.get(
    "MOLTSKIN_DATA_DIR", Path.home() / ".local/share/Moltskin"))

AUTHORIZE_HOST = "auth.openai.com"
TOKEN_URL = "https://auth.openai.com/oauth/token"
REVOKE_URL = "https://auth.openai.com/oauth/revoke"
CODEX_CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"
CALLBACK_URI = "http://localhost:1455/auth/callback"
CALLBACK_PORT = 1455
CODEX_SCOPE = ("openid profile email offline_access "
               "api.connectors.read api.connectors.invoke")


def log(msg):
    print(msg, flush=True)


class ReloginError(RuntimeError):
    pass


# ---------------- CC Switch read-only state ----------------

def _jwt_claims(token):
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        d = json.loads(base64.urlsafe_b64decode(payload))
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def load_oauth_store(path):
    try:
        d = json.loads(Path(path).read_text(encoding="utf-8"))
        accounts = d.get("accounts") or {}
        return accounts if isinstance(accounts, dict) else {}
    except Exception as e:
        raise ReloginError(f"读取 CC Switch OAuth 存储失败: {e}")


def account_meta(acct):
    claims = _jwt_claims(acct.get("id_token") or "")
    auth = claims.get("https://api.openai.com/auth") or {}
    return {
        "id": acct.get("account_id") or "",
        "email": (acct.get("email") or claims.get("email") or "").strip(),
        "chatgpt_account_id": acct.get("chatgpt_account_id") or auth.get("chatgpt_account_id") or "",
        "plan_type": auth.get("chatgpt_plan_type") or "",
        "token_updated_at_ms": int(acct.get("token_updated_at_ms") or 0),
        "id_token": acct.get("id_token") or "",
        "refresh_token": acct.get("refresh_token") or "",
    }


def provider_account_map(cc_db):
    """provider_id -> local account_id from CC Switch DB (read-only)."""
    out = {}
    try:
        con = sqlite3.connect(f"file:{cc_db}?mode=ro", uri=True)
        rows = con.execute(
            "SELECT id, meta FROM providers WHERE app_type='codex' AND category='official'").fetchall()
        con.close()
    except Exception:
        return out
    for pid, meta_raw in rows:
        try:
            meta = json.loads(meta_raw or "{}")
            aid = (meta.get("authBinding") or {}).get("accountId")
            if pid and aid:
                out[pid] = aid
        except Exception:
            continue
    return out


def dead_accounts(oauth_path, cc_db, quota_cache):
    accounts = load_oauth_store(oauth_path)
    by_email = {account_meta(a)["email"].lower(): account_meta(a)
                for a in accounts.values() if account_meta(a)["email"]}
    try:
        q = json.loads(Path(quota_cache).read_text(encoding="utf-8"))
        rows = q.get("results") or []
    except Exception:
        rows = []
    pmap = provider_account_map(cc_db)
    dead, seen = [], set()
    for row in rows:
        email = (row.get("email") or "").strip().lower()
        ok = bool(row.get("ok"))
        if ok:
            continue
        # Only accounts whose token itself is dead need an interactive re-login.
        text = " ".join(str(row.get(k) or "") for k in ("error", "snap_state")).lower()
        if not any(key in text for key in ("token", "refresh", "登录失效", "unavailable", "失效", "过期")):
            continue
        meta = by_email.get(email)
        if not meta:
            aid = pmap.get(row.get("id") or "")
            if aid and aid in accounts:
                meta = account_meta(accounts[aid])
        if not meta or meta["email"].lower() in seen:
            continue
        seen.add(meta["email"].lower())
        meta = dict(meta)
        meta["provider_id"] = row.get("id") or ""
        dead.append(meta)
    return dead


def find_account(oauth_path, selector):
    accounts = load_oauth_store(oauth_path)
    sel = (selector or "").strip().lower()
    for aid, acct in accounts.items():
        meta = account_meta(acct)
        if sel in (aid.lower(), meta["email"].lower(), meta["chatgpt_account_id"].lower()):
            provider_id = ""
            return aid, meta, provider_id
    # email substring fallback
    matches = [(aid, account_meta(acct)) for aid, acct in accounts.items()
               if sel and sel in account_meta(acct)["email"].lower()]
    if len(matches) == 1:
        return matches[0][0], matches[0][1], ""
    raise ReloginError(f"找不到账号: {selector}")


# ---------------- clipboard ----------------

def read_clipboard():
    for cmd in (["wl-paste", "--no-newline"], ["xclip", "-o", "-selection", "clipboard"]):
        if not shutil.which(cmd[0]):
            continue
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=3)
            if r.returncode == 0:
                return r.stdout.strip()
        except Exception:
            continue
    return ""


def is_login_link(text):
    if not text:
        return False
    try:
        from urllib.parse import urlsplit, parse_qs
        u = urlsplit(text.strip())
        if u.scheme != "https" or u.netloc != AUTHORIZE_HOST or u.path != "/oauth/authorize":
            return False
        qs = parse_qs(u.query)
        redirect = (qs.get("redirect_uri") or [""])[0]
        return "localhost:1455/auth/callback" in redirect or "127.0.0.1:1455/auth/callback" in redirect
    except Exception:
        return False


def wait_login_link(explicit_link, timeout, seen_links):
    if explicit_link:
        if not is_login_link(explicit_link):
            raise ReloginError("提供的链接不是 CC Switch Codex 浏览器登录链接")
        return explicit_link.strip()
    log("  等待 CC Switch 复制登录链接到剪贴板…")
    deadline = time.time() + timeout
    while time.time() < deadline:
        text = read_clipboard()
        if is_login_link(text) and text not in seen_links:
            return text
        time.sleep(0.4)
    raise ReloginError("等待登录链接超时；请确认 CC Switch 授权中心已点击“重新登录”且关闭了“自动打开浏览器”，或手动点“复制链接”。")


def port_open(port):
    s = socket.socket()
    s.settimeout(1.0)
    try:
        s.connect(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        s.close()


# ---------------- Self-contained browser OAuth (auto mode) ----------------

class CallbackServer:
    """Ephemeral localhost:1455 callback listener (same redirect_uri as CC Switch)."""

    def __init__(self, expected_state):
        self.expected_state = expected_state
        self.result = {}
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                parsed = urllib.parse.urlsplit(self.path)
                if parsed.path != "/auth/callback":
                    self.send_response(404)
                    self.end_headers()
                    return
                qs = urllib.parse.parse_qs(parsed.query)
                state = (qs.get("state") or [None])[0]
                code = (qs.get("code") or [None])[0]
                err = (qs.get("error") or [None])[0]
                if state != outer.expected_state:
                    self.send_response(400)
                    self.end_headers()
                    self.wfile.write(b"Invalid login callback.")
                    return
                if not outer.result:
                    if code and not err:
                        outer.result = {"code": code}
                    else:
                        outer.result = {"error": err or "authorization_denied"}
                ok = "code" in outer.result
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                msg = ("Authorization received. You can return to the terminal."
                       if ok else "Authorization was denied.")
                self.wfile.write(f"<html><body>{msg}</body></html>".encode())

            def log_message(self, *args):
                pass

        try:
            self.server = http.server.ThreadingHTTPServer(("127.0.0.1", CALLBACK_PORT), Handler)
        except OSError as e:
            raise ReloginError(
                f"无法监听 localhost:{CALLBACK_PORT}（可能 CC Switch GUI 或 Codex 登录正在等待回调）: {e}")
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def start(self):
        self.thread.start()

    def stop(self):
        try:
            self.server.shutdown()
            self.server.server_close()
        except Exception:
            pass

    def wait(self, timeout):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.result:
                if "error" in self.result:
                    raise ReloginError(f"授权被拒绝: {self.result['error']}")
                return self.result["code"]
            time.sleep(0.2)
        raise ReloginError("等待 OAuth 回调超时")


def build_authorize_url(workspace_id=None):
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    state = secrets.token_urlsafe(32)
    q = {
        "response_type": "code",
        "client_id": CODEX_CLIENT_ID,
        "redirect_uri": CALLBACK_URI,
        "scope": CODEX_SCOPE,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": state,
        "id_token_add_organizations": "true",
        "codex_cli_simplified_flow": "true",
        "originator": "codex_cli_rs",
    }
    if workspace_id:
        # Codex's own workspace_login flow: preselect this workspace so the
        # issued token is for it instead of the browser session's default
        # (personal/free) workspace.
        q["current_workspace_id"] = str(workspace_id)
    return (f"https://{AUTHORIZE_HOST}/oauth/authorize?"
            + urllib.parse.urlencode(q)), verifier, state


def exchange_code(code, verifier):
    data = urllib.parse.urlencode({
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": CALLBACK_URI,
        "client_id": CODEX_CLIENT_ID,
        "code_verifier": verifier,
    }).encode()
    req = urllib.request.Request(
        TOKEN_URL, data=data,
        headers={"Content-Type": "application/x-www-form-urlencoded",
                 "Accept": "application/json",
                 "User-Agent": "codex_cli_rs"})
    # Transport-level failures (connection reset/timeout through a flaky
    # proxy node) are retried briefly. A region-rejection HTTP 403 happens
    # before the grant is redeemed, and pooled proxy exits rotate between
    # connections, so re-sending the same code (same verifier) can land on
    # a clean exit IP; other HTTP errors mean the code was rejected.
    d = None
    last_exc = None
    for _attempt in range(5):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                d = json.loads(r.read())
            last_exc = None
            break
        except urllib.error.HTTPError as e:
            try:
                body = e.read().decode("utf-8", "replace")[:300]
            except Exception:
                body = ""
            if (e.code == 403 and "unsupported_country" in body and _attempt < 4):
                time.sleep(3)
                continue
            raise ReloginError(f"OAuth token 交换失败 HTTP {e.code}: {body}")
        except Exception as e:
            last_exc = e
            if _attempt < 4:
                time.sleep(2)
    if last_exc is not None:
        raise ReloginError(f"OAuth token 交换失败: {last_exc}")
    if not isinstance(d, dict) or not d.get("refresh_token") or not d.get("id_token"):
        raise ReloginError("OAuth token 响应缺少 refresh_token/id_token")
    return d


def revoke_refresh_token(token, proxy=None):
    """Server-side sign-out: revoke one OAuth refresh token at
    auth.openai.com/oauth/revoke (same endpoint Codex logout uses).
    Empty token = already signed out. Raises ReloginError on transport/
    HTTP failure so callers can abort before mutating any local state.
    A region-rejection 403 (pooled proxy / egress rotation) is retried a few
    times. The token value is never logged."""
    tok = str(token or "").strip()
    if not tok:
        return True
    body = json.dumps({
        "token": tok,
        "token_type_hint": "refresh_token",
        "client_id": CODEX_CLIENT_ID,
    }).encode()
    req = urllib.request.Request(
        REVOKE_URL, data=body, method="POST",
        headers={"Content-Type": "application/json",
                 "Accept": "application/json",
                 "User-Agent": "codex_cli_rs"})
    open_fn = urllib.request.urlopen
    if proxy:
        open_fn = urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": proxy, "https": proxy})).open
    last_exc = None
    for attempt in range(5):
        try:
            with open_fn(req, timeout=30) as r:
                r.read()
                status = r.status
            if status not in (200, 204):
                raise ReloginError(f"吊销 refresh token 失败 HTTP {status}")
            return True
        except urllib.error.HTTPError as e:
            try:
                detail = e.read().decode("utf-8", "replace")[:200]
            except Exception:
                detail = ""
            if (e.code == 403 and "unsupported_country" in detail
                    and attempt < 4):
                time.sleep(3)
                continue
            raise ReloginError(f"吊销 refresh token 失败 HTTP {e.code}: {detail}")
        except ReloginError:
            raise
        except Exception as e:
            last_exc = e
            if attempt < 4:
                time.sleep(2)
    raise ReloginError(f"吊销 refresh token 失败: {last_exc}")


def _claims(token):
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return json.loads(base64.urlsafe_b64decode(payload))
    except Exception:
        return {}


def _user_identity(id_token):
    sub = _claims(id_token).get("sub")
    return f"sub:{sub}" if sub else None


def _now_rfc3339():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f000Z")


class FileLock:
    def __init__(self, path, timeout=180):
        self.path = Path(path)
        self.timeout = timeout
        self.f = None

    def __enter__(self):
        if fcntl is None:
            return self
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.f = open(self.path, "w")
        deadline = time.time() + self.timeout
        while True:
            try:
                fcntl.flock(self.f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self
            except OSError:
                if time.time() >= deadline:
                    self.f.close()
                    self.f = None
                    raise ReloginError(f"等待文件锁超时: {self.path}")
                time.sleep(0.2)

    def __exit__(self, *exc):
        if self.f is not None:
            try:
                fcntl.flock(self.f, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                self.f.close()
            except OSError:
                pass
            self.f = None


def _gui_pids():
    gui = "/usr/bin/cc-switch"
    pids = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            exe = os.readlink(entry / "exe")
        except OSError:
            continue
        if exe == gui or os.path.realpath(exe) == os.path.realpath(gui):
            pids.append(int(entry.name))
    return pids


def commit_oauth_login(args, account_id, old_meta, tokens):
    """Commit refreshed tokens into CC Switch's OAuth store safely.

    Holds codex-auto-switch's quota.lock and CC Switch's state-mutation.lock,
    temporarily closes the CC Switch GUI so its in-memory token cache cannot
    overwrite the new generation, performs an atomic CAS write + backup, then
    relaunches the GUI. Never logs token values.
    """
    oauth_path = Path(args.oauth_store)
    store = json.loads(oauth_path.read_text(encoding="utf-8"))
    accounts = store.get("accounts") or {}
    existing = accounts.get(account_id)
    if not isinstance(existing, dict):
        raise ReloginError(f"CC Switch 中已不存在账号 {account_id}")
    if existing.get("refresh_token") != old_meta.get("refresh_token"):
        raise ReloginError("登录期间 CC Switch OAuth 存储已变化，已取消写入以避免覆盖更新的 token，请重试")

    id_token = tokens["id_token"]
    claims = _claims(id_token)
    auth = claims.get("https://api.openai.com/auth") or {}
    new_workspace = auth.get("chatgpt_account_id") or existing.get("chatgpt_account_id") or ""
    old_workspace = existing.get("chatgpt_account_id") or ""
    old_sub = _claims(existing.get("id_token") or "").get("sub")
    new_sub = claims.get("sub")
    if old_sub and new_sub != old_sub:
        raise ReloginError("登录的 ChatGPT 用户与原账号不一致")
    old_email = (existing.get("email") or "").strip().lower()
    new_email_claim = (claims.get("email") or "").strip().lower()
    if old_email and new_email_claim and old_email != new_email_claim:
        raise ReloginError(f"登录的邮箱 ({new_email_claim}) 与原账号 ({old_email}) 不一致")
    if old_workspace and new_workspace != old_workspace:
        log(f"  INFO workspace 已从 {old_workspace} 变为 {new_workspace}（同一 ChatGPT 用户，更新绑定）")
    new_identity = _user_identity(id_token)
    if new_identity:
        for other_id, other in accounts.items():
            if other_id == account_id:
                continue
            if (other.get("chatgpt_account_id") == new_workspace and
                    _user_identity(other.get("id_token") or "") == new_identity):
                raise ReloginError(f"该 ChatGPT 用户已绑定到账号 {other_id}，拒绝重复写入")
    email = (claims.get("email") or existing.get("email") or old_meta.get("email") or "").strip()

    is_real_store = Path(oauth_path).resolve() == DEFAULT_OAUTH.resolve()
    gui_pids = _gui_pids() if is_real_store else []
    gui_exe = "/usr/bin/cc-switch"
    if gui_pids and args.no_restart_gui:
        raise ReloginError("CC Switch GUI 正在运行；为避免它用旧的内存 token 覆盖新登录，需要允许脚本临时重启 GUI（去掉 --no-restart-gui）或先手动关闭 GUI")
    if gui_pids:
        log("  临时关闭并将在写入后重启 CC Switch GUI，避免旧内存 token 覆盖新登录…")
        for pid in gui_pids:
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
        deadline = time.time() + 8
        while time.time() < deadline and _gui_pids():
            time.sleep(0.25)
        for pid in _gui_pids():
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        time.sleep(0.3)

    quota_lock = (Path.home() / ".local/state/codex-auto-switch/quota.lock"
                  if is_real_store else oauth_path.with_suffix(".quota.lock"))
    state_lock = oauth_path.parent / "state-mutation.lock"
    live_updated = False
    try:
        with FileLock(quota_lock), FileLock(state_lock):
            # Re-read under the locks and re-check CAS / GUI absence.
            store = json.loads(oauth_path.read_text(encoding="utf-8"))
            accounts = store.get("accounts") or {}
            existing = accounts.get(account_id)
            if not isinstance(existing, dict) or existing.get("refresh_token") != old_meta.get("refresh_token"):
                raise ReloginError("写入前 OAuth 存储再次变化，已取消写入")
            if is_real_store and _gui_pids():
                raise ReloginError("CC Switch GUI 未能关闭，已取消写入")
            backup_dir = oauth_path.parent / "backups"
            backup_dir.mkdir(parents=True, exist_ok=True)
            backup = backup_dir / f"codex_oauth_auth.pre-relogin-{time.strftime('%Y%m%d-%H%M%S')}.json"
            backup.write_text(oauth_path.read_text(encoding="utf-8"), encoding="utf-8")
            try:
                os.chmod(backup, 0o600)
            except OSError:
                pass
            now_s = int(time.time())
            now_ms = int(time.time() * 1000)
            updated = dict(existing)
            updated.update({
                "account_id": account_id,
                "chatgpt_account_id": new_workspace,
                "email": email,
                "refresh_token": tokens["refresh_token"],
                "authenticated_at": now_s,
                "id_token": id_token,
                "token_updated_at_ms": now_ms,
            })
            accounts[account_id] = updated
            store["version"] = store.get("version") or 2
            store["accounts"] = accounts
            tmp = oauth_path.with_suffix(".json.relogin.tmp")
            tmp.write_text(json.dumps(store, ensure_ascii=False, indent=2), encoding="utf-8")
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, oauth_path)

            # If the re-logged account is the live Codex login, refresh ~/.codex/auth.json too.
            marker_path = oauth_path.parent / "codex_managed_oauth_live_auth.json"
            live_updated = False
            try:
                if not marker_path.exists():
                    raise FileNotFoundError("no live-auth marker")
                marker = json.loads(marker_path.read_text(encoding="utf-8"))
                codex_auth_path = Path.home() / ".codex/auth.json"
                if (marker.get("account_id") == account_id and
                        marker.get("chatgpt_account_id") == new_workspace and
                        codex_auth_path.exists()):
                    auth_doc = json.loads(codex_auth_path.read_text(encoding="utf-8"))
                    toks = auth_doc.get("tokens") or {}
                    toks.update({
                        "id_token": id_token,
                        "access_token": tokens.get("access_token") or toks.get("access_token") or "",
                        "refresh_token": tokens["refresh_token"],
                        "account_id": new_workspace,
                    })
                    auth_doc["tokens"] = toks
                    auth_doc["last_refresh"] = _now_rfc3339()
                    tmp2 = codex_auth_path.with_suffix(".json.relogin.tmp")
                    tmp2.write_text(json.dumps(auth_doc, ensure_ascii=False, indent=2), encoding="utf-8")
                    try:
                        os.chmod(tmp2, 0o600)
                    except OSError:
                        pass
                    os.replace(tmp2, codex_auth_path)
                    live_updated = True
            except FileNotFoundError:
                pass
            except Exception as e:
                log(f"  WARN 同步当前 Codex live auth 失败（不影响 OAuth 存储）: {e}")
    finally:
        if gui_pids and not args.no_restart_gui:
            try:
                subprocess.Popen([gui_exe], stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                 start_new_session=True)
            except OSError as e:
                log(f"  WARN 重启 CC Switch GUI 失败: {e}")
    if live_updated:
        # Current account login changed: ask the daemon to pick it up (best effort).
        try:
            r = subprocess.run(["codex", "app-server", "daemon", "restart"],
                               capture_output=True, text=True, timeout=300)
            log(f"  当前账号 live auth 已同步；daemon restart rc={r.returncode}")
        except Exception as e:
            log(f"  WARN 同步 live auth 后重启 daemon 失败: {e}")
    _invalidate_quota_cache()
    return account_meta(updated)


def _invalidate_quota_cache():
    """Drop the main tool's display snapshot after a store commit so the
    next status/TUI render rescans instead of showing the pre-login row
    (e.g. 无数据/登录失效) until the reset-anchored TTL expires."""
    try:
        Path(DEFAULT_QUOTA_CACHE).unlink(missing_ok=True)
    except Exception:
        pass


# ---------------- Moltskin API ----------------

def _niri_focused_window_id():
    if not os.environ.get("WAYLAND_DISPLAY") or not shutil.which("niri"):
        return None
    try:
        out = subprocess.run(["niri", "msg", "focused-window"],
                             capture_output=True, text=True, timeout=5).stdout
    except Exception:
        return None
    m = re.search(r"Window ID (\d+)", out or "")
    return m.group(1) if m else None


def _niri_focus_window(wid):
    if not wid or not shutil.which("niri"):
        return
    try:
        subprocess.run(["niri", "msg", "action", "focus-window", "--id", str(wid)],
                       capture_output=True, timeout=5)
    except Exception:
        pass


class Moltskin:
    def __init__(self, data_dir):
        self.data_dir = Path(data_dir).expanduser()
        self.port = 8765
        self.token = ""
        self._base = ""

    def _discover(self):
        port_file = self.data_dir / "manager-port"
        tok_file = self.data_dir / "api.token"
        if not tok_file.is_file():
            raise ReloginError(f"找不到 Moltskin API token: {tok_file}")
        self.token = tok_file.read_text(encoding="utf-8").strip()
        if port_file.is_file():
            raw = port_file.read_text(encoding="utf-8").strip()
            if raw.isdigit():
                self.port = int(raw)
        self._base = f"http://127.0.0.1:{self.port}"

    def call(self, path, method="GET", body=None, timeout=30, retry=True):
        if not self._base:
            self._discover()
        req = urllib.request.Request(
            f"{self._base}/api/v1{path}", method=method,
            headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"},
            data=json.dumps(body).encode() if body is not None else None)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read()
                return json.loads(raw) if raw else {}
        except Exception as e:
            if retry:
                self.ensure_service()
                return self.call(path, method=method, body=body, timeout=timeout, retry=False)
            raise ReloginError(f"Moltskin API {method} {path} 失败: {e}")

    def ensure_service(self):
        self._discover()
        try:
            self._raw_get_profiles()
            return
        except Exception:
            pass
        exe = shutil.which("moltskin") or "/usr/bin/moltskin"
        if not Path(exe).exists():
            raise ReloginError("未找到 moltskin 命令，无法启动本地服务")
        log_dir = self.data_dir / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        log_path = log_dir / "relogin-serve.log"
        env = os.environ.copy()
        env["MOLTSKIN_DATA_DIR"] = str(self.data_dir)
        env["MOLTSKIN_PORT"] = str(self.port)
        with open(log_path, "ab") as lf:
            subprocess.Popen([exe, "--serve"], stdin=subprocess.DEVNULL,
                             stdout=lf, stderr=lf, env=env, start_new_session=True)
        deadline = time.time() + 20
        while time.time() < deadline:
            try:
                self._raw_get_profiles()
                return
            except Exception:
                time.sleep(0.5)
        raise ReloginError(f"Moltskin 本地服务未就绪（日志 {log_path}）")

    def _raw_get_profiles(self):
        port_file = self.data_dir / "manager-port"
        if port_file.is_file():
            raw = port_file.read_text(encoding="utf-8").strip()
            if raw.isdigit():
                self.port = int(raw)
        base = f"http://127.0.0.1:{self.port}"
        req = urllib.request.Request(
            f"{base}/api/v1/profiles",
            headers={"Authorization": f"Bearer {self.token}"})
        with urllib.request.urlopen(req, timeout=5) as r:
            return json.loads(r.read())

    def find_profile(self, email):
        d = self._raw_get_profiles()
        items = (d.get("data") or {}).get("items") or []
        want = email.strip().lower()
        for item in items:
            if str(item.get("name") or "").strip().lower() == want:
                return item["id"], item.get("name") or email
        raise ReloginError(f"Moltskin 中没有与账号邮箱同名的浏览器配置: {email}")

    def profile_status(self, pid):
        d = self.call(f"/profiles/{pid}/status")
        return d.get("data") or {}

    @staticmethod
    def _pid_alive(pid):
        if not pid:
            return True  # unknown pid: trust the manager status
        return Path(f"/proc/{pid}").exists() if Path("/proc").exists() else True

    def ensure_profile(self, pid, background=True):
        st = self.profile_status(pid)
        if st.get("status") == "running":
            if self._pid_alive(st.get("pid")):
                return False
            # Stale session: manager still reports running but the browser
            # process is gone (crash/network loss). Relaunch instead of
            # trusting the status, otherwise every page op fails later.
            log(f"  WARN Moltskin 配置 {pid} 状态 running 但浏览器进程 {st.get('pid')} 已不存在，重启该配置…")
            self.stop_profile(pid)
        # Chromium launch raises+focuses its window even with background=True
        # on Linux (verified on niri); snapshot focus and give it back after
        # launch so automated runs never steal the user's foreground window.
        prev_focus = _niri_focused_window_id()
        self.call(f"/profiles/{pid}/launch", "POST", {"background": bool(background)}, timeout=60)
        deadline = time.time() + 45
        while time.time() < deadline:
            st = self.profile_status(pid)
            if st.get("status") == "running" and self._pid_alive(st.get("pid")):
                # The window maps (and grabs focus) slightly after the
                # profile reports running; re-assert prev focus for a few
                # seconds so the late steal is undone too.
                for _ in range(8):
                    time.sleep(0.5)
                    if prev_focus and _niri_focused_window_id() != prev_focus:
                        _niri_focus_window(prev_focus)
                return True
            time.sleep(0.5)
        _niri_focus_window(prev_focus)
        raise ReloginError(f"Moltskin 配置 {pid} 启动超时: {st}")

    def find_profile_optional(self, name):
        try:
            d = self._raw_get_profiles()
        except Exception:
            self.ensure_service()
            d = self._raw_get_profiles()
        for item in (d.get("data") or {}).get("items") or []:
            if str(item.get("name") or "").strip().lower() == str(name).strip().lower():
                return item.get("id"), item.get("name")
        return None, None

    def create_or_update_profile(self, name, email, password, totp_secret, email_profile_id=None,
                                 store_credentials=True):
        body = {
            "name": name,
            # Moltskin 所属模块：ai_web（界面显示“AI 网页”）
            "module": "ai_web",
            "startup_page": "custom",
            "startup_urls": ["https://chatgpt.com/"],
        }
        if store_credentials:
            body["account_username"] = email
            body["account_password"] = password
            body["totp_secret"] = totp_secret
            if email_profile_id:
                body["email_profile_id"] = email_profile_id
        pid, existing_name = self.find_profile_optional(name)
        if pid:
            self.call(f"/profiles/{pid}", "PATCH", body, timeout=30)
            return pid, existing_name, False
        d = self.call("/profiles", "POST", body, timeout=30)
        data = d.get("data") or {}
        pid = data.get("id") or (data.get("profile") or {}).get("id")
        if not pid:
            raise ReloginError(f"Moltskin 创建配置失败: {d}")
        return pid, name, True

    def get_profile(self, pid):
        d = self.call(f"/profiles/{pid}", timeout=20)
        return d.get("data") or {}

    def get_profile_totp(self, pid):
        """Current TOTP data ({code, remaining_seconds, ...}) for a profile,
        or {} when the profile has no stored 2FA secret. Moltskin never
        exposes the secret itself; the code is generated server-side."""
        try:
            d = self.call(f"/profiles/{pid}/totp", timeout=10)
        except Exception:
            return {}
        data = d.get("data") if isinstance(d, dict) else None
        return data if isinstance(data, dict) else {}

    def get_stored_password(self, pid):
        """Plaintext password stored on the profile (or a bound vault item).

        Moltskin encrypts at rest and only returns the value through its
        local API. Used to drive the ChatGPT *web* login on re-login when
        the profile's browser session has expired. Returns "" when none
        is stored (callers then fall back to leaving the page for the user).
        """
        try:
            d = self.call(f"/profiles/{pid}/credentials", timeout=10)
            pw = str(((d.get("data") or {}).get("account_password") or ""))
        except Exception:
            pw = ""
        if pw:
            return pw
        try:
            d = self.call("/vault?profile_id=" + urllib.parse.quote(str(pid)), timeout=10)
            items = d.get("data") or []
        except Exception:
            return ""
        for item in items if isinstance(items, list) else []:
            if not isinstance(item, dict) or not item.get("has_password"):
                continue
            iid = item.get("id") or ""
            if not iid:
                continue
            try:
                r = self.call(f"/vault/{iid}/reveal", "POST", {}, timeout=10)
            except Exception:
                continue
            pw = str(((r.get("data") or {}).get("password") or ""))
            if pw:
                return pw
        return ""

    def clear_profile_autofill(self, pid):
        """Temporarily blank Moltskin auto-autofill credentials on the profile.

        Moltskin's launcher watcher auto-fills the profile's stored username /
        password / TOTP (and bound Email/SMS OTP) into whatever auth page is
        open. On OpenAI's add-phone / phone-verification steps that scribbles
        the email (as a stray digit) or the 2FA code into the phone/SMS box,
        so the automated flow must run without those stored fields.
        """
        self.call(f"/profiles/{pid}", "PATCH", {
            "account_username": "", "account_password": "", "totp_secret": "",
            "email_profile_id": None, "sms_phone": "",
        }, timeout=30)

    def clear_profile_partial_autofill(self, pid):
        """Like clear_profile_autofill but keeps the stored password/TOTP
        (used on re-login, where those values are not available in plaintext
        to restore afterwards); only blanks the username and OTP bindings."""
        self.call(f"/profiles/{pid}", "PATCH", {
            "account_username": "", "email_profile_id": None, "sms_phone": "",
        }, timeout=30)

    def restore_profile_partial_autofill(self, pid, username, email_profile_id="", sms_phone=""):
        self.call(f"/profiles/{pid}", "PATCH", {
            "account_username": username or "",
            "email_profile_id": (email_profile_id or None),
            "sms_phone": sms_phone or "",
        }, timeout=30)

    def restore_profile_autofill(self, pid, username, password, totp_secret,
                                 email_profile_id="", sms_phone=""):
        body = {
            "account_username": username or "",
            "account_password": password or "",
            "totp_secret": totp_secret or "",
            "email_profile_id": (email_profile_id or None),
            "sms_phone": sms_phone or "",
        }
        self.call(f"/profiles/{pid}", "PATCH", body, timeout=30)

    def set_email_binding(self, pid, email_profile_id):
        self.call(f"/profiles/{pid}", "PATCH", {"email_profile_id": email_profile_id or None}, timeout=30)

    def stop_profile(self, pid):
        try:
            self.call(f"/profiles/{pid}/stop", "POST", {}, timeout=30)
        except Exception:
            pass

    def list_pages(self, pid):
        try:
            d = self.call(f"/profiles/{pid}/pages", timeout=15)
            return (d.get("data") or {}).get("pages") or []
        except Exception:
            return []

    def new_page(self, pid, url, background=True):
        d = self.call(f"/profiles/{pid}/pages", "POST", {"url": url, "background": bool(background)}, timeout=30)
        data = d.get("data") or {}
        tid = data.get("target_id") or data.get("id")
        if not tid:
            raise ReloginError(f"创建页面失败: {d}")
        return tid

    def close_page(self, pid, tid):
        try:
            self.call(f"/profiles/{pid}/pages/{tid}", "DELETE", timeout=20)
        except Exception:
            pass

    def js(self, pid, tid, expr):
        # SPA navigations destroy the execution context mid-evaluate and
        # Moltskin surfaces that as 422 EVALUATE_ERROR; retry briefly
        # instead of aborting the whole login flow on a transient.
        last = None
        for attempt in range(3):
            try:
                d = self.call(f"/profiles/{pid}/pages/evaluate", "POST",
                              {"expression": expr, "target_id": tid}, timeout=30)
                return (d.get("data") or {}).get("result")
            except ReloginError as e:
                last = e
                if attempt == 2 or not any(x in str(e) for x in
                        ("422", "409", "404", "EVALUATE_ERROR", "Execution context")):
                    raise
                time.sleep(0.6)
        raise last


# ---------------- Browser flow driver ----------------

def _page_state(mk, pid, tid, exc_out=None):
    try:
        res = mk.js(pid, tid, "JSON.stringify({url:location.href,title:document.title,text:(document.body?document.body.innerText:'')})")
        if isinstance(exc_out, dict):
            exc_out["error"] = ""
    except Exception as e:
        if isinstance(exc_out, dict):
            exc_out["error"] = str(e)
        return "", ""
    try:
        d = json.loads(res or "{}")
        return d.get("url") or "", d.get("text") or ""
    except Exception:
        return "", ""


def _click_account(mk, pid, tid, email):
    # The account row is an <li> wrapping the real <button> (which also
    # contains the email text); clicking the <li> itself does nothing, so
    # prefer a descendant button whose text includes the email. The
    # choose-account button's handler needs real pointer events (a plain
    # JS .click() returns ok but never navigates), so tag the target and
    # click it through Moltskin's CDP click endpoint, JS-click fallback.
    tag_expr = ("(()=>{const els=[...document.querySelectorAll('button,[role=button],a,li')];"
                f"const b=els.find(x=>(x.innerText||'').toLowerCase().includes({json.dumps(email.lower())}));"
                "document.querySelectorAll('[data-cas-pick]').forEach(e=>e.removeAttribute('data-cas-pick'));"
                "if(!b)return 'none';"
                f"const inner=[...b.querySelectorAll('button,[role=button],a')].find(x=>(x.innerText||'').toLowerCase().includes({json.dumps(email.lower())}));"
                "const t=inner||b.closest('button,[role=button],a')||b.querySelector('button,[role=button],a')||b;"
                "t.setAttribute('data-cas-pick','1');return 'ok';})()")
    try:
        tagged = mk.js(pid, tid, tag_expr) == "ok"
    except Exception:
        tagged = False
    if tagged:
        try:
            mk.call(f"/profiles/{pid}/pages/click", "POST", {
                "selector": "[data-cas-pick]", "target_id": tid,
                "button": "left", "click_count": 1,
                "humanize": True, "speed": 1.0}, timeout=30)
            return "ok"
        except Exception:
            pass
    return mk.js(pid, tid, tag_expr.replace("t.setAttribute('data-cas-pick','1');", "t.click();"))


def _select_workspace_and_continue(mk, pid, tid, expected_ws, plan_type):
    # Two picker shapes exist: radio inputs (older consent page) and
    # full-button rows named workspace_id whose value is the workspace id
    # (auth.openai.com/workspace). Treat both as options with value+label;
    # clicking a button row submits the selection directly.
    expr = """JSON.stringify([...document.querySelectorAll('input[type=radio], button[name="workspace_id"]')].map(r=>({
      id:r.id, value:r.value, checked:!!r.checked,
      label:((r.closest('label')?.innerText||r.innerText||document.querySelector(`label[for="${r.id}"]`)?.innerText||r.getAttribute('aria-label')||'')).replace(/\\s+/g,' ').trim().slice(0,160)
    })))"""
    raw = mk.js(pid, tid, expr)
    try:
        radios = json.loads(raw or "[]")
    except Exception:
        radios = []
    if not radios:
        return None
    chosen = None
    if expected_ws:
        chosen = next((r for r in radios if r.get("value") == expected_ws), None)
    if not chosen:
        team = re.compile(r"team|business|enterprise|团队|企业", re.I)
        personal = re.compile(r"personal|个人", re.I)
        non_personal = [r for r in radios if not personal.search(r.get("label") or "")]
        personal_opts = [r for r in radios if personal.search(r.get("label") or "")]
        team_opts = [r for r in radios if team.search(r.get("label") or "")]
        if len(radios) == 1:
            chosen = radios[0]
        elif plan_type in ("team", "business", "enterprise", "self_serve_business_prolite", "self_serve_business"):
            chosen = (team_opts or non_personal or radios)[0]
        elif team_opts or (personal_opts and non_personal):
            # Unknown plan / new account: prefer the non-personal (Team/workspace) option.
            chosen = (team_opts or non_personal)[0]
        else:
            chosen = (personal_opts or radios)[0]
    val = chosen.get("value") or ""
    pick_expr = ("(()=>{const rs=[...document.querySelectorAll('input[type=radio], button[name=\"workspace_id\"]')];"
                 f"let r=rs.find(x=>x.value==={json.dumps(val)});"
                 "if(!r)return 'none';r.click();"
                 "return ((r.closest('label')?.innerText||r.innerText)||'').replace(/\\s+/g,' ').trim().slice(0,100);})()")
    picked = mk.js(pid, tid, pick_expr)
    time.sleep(0.25)
    clicked = _click_continue(mk, pid, tid, "continue|继续|allow|授权|authorize|get started|开始使用|开始设置")
    return {"value": val, "label": chosen.get("label") or "", "picked": picked, "clicked": clicked}


CODE_INPUT_SEL = ("input[autocomplete='one-time-code'], input[name='code'], "
                  "input[maxlength='6'], input[placeholder='Code'], input[placeholder='验证码']")


def _fatal_auth_error(text):
    """Return a short reason when an OpenAI auth page reports a permanent
    account-level failure (e.g. the /mfa-challenge page saying the account
    was deleted/deactivated). Such pages have no input to fill, so the login
    state machines would otherwise spin until their deadline and report a
    misleading "manual verification" timeout.
    """
    low = str(text or "").lower()
    if ("you do not have an account" in low
            and ("deleted" in low or "deactivated" in low)):
        return "账号已被删除或停用"
    if "account has been deleted" in low or "account has been deactivated" in low:
        return "账号已被删除或停用"
    return ""


def drive_browser_login(mk, pid, url, email, expected_ws, plan_type, timeout=90,
                        manual_timeout=600, totp_secret="", password="",
                        totp_code_fn=None):
    tid = mk.new_page(pid, url)
    deadline = time.time() + timeout
    last_action_at = 0.0
    last_action_url = ""
    choose_misses = 0
    manual_key = None
    manual_deadline = None
    login_page_deadline = None
    auto_relogin_tried = False
    phone_clicked_val = ""
    phone_tel_seen = ""
    phone_tel_since = 0.0
    totp_cache = {}
    _zaoci = _ZaociSmsFlow()
    _chrome_errs = 0
    _closed_errs = 0
    _exc = {}
    while time.time() < deadline:
        u, text = _page_state(mk, pid, tid, exc_out=_exc)
        low = text.lower()
        if not u:
            _err = _exc.get("error") or ""
            if any(x in _err for x in ("409", "422", "404", "NOT_RUNNING")):
                _closed_errs += 1
                if _closed_errs >= 2:
                    raise ReloginError(
                        f"Moltskin 浏览器已关闭或页面不可用（{_err}），重登录已中止")
            else:
                _closed_errs = 0
            time.sleep(0.5)
            continue
        _closed_errs = 0
        _fatal = _fatal_auth_error(text)
        if _fatal:
            raise ReloginError(f"授权页登录失败（{email}）：{_fatal}；"
                               "该账号无法自动重登录，请从账号池移除或换号")
        if u.startswith("chrome-error://"):
            _chrome_errs += 1
            if _chrome_errs > 3:
                raise ReloginError(
                    "浏览器授权页连接反复失败（chrome-error），请检查 Moltskin/Clash 代理后重新运行同一命令")
            log(f"  WARN 授权页连接失败（chrome-error，第{_chrome_errs}次），重新导航…")
            try:
                mk.call(f"/profiles/{pid}/pages/navigate", "POST",
                        {"url": url, "target_id": tid,
                         "wait_until": "load", "timeout": 30}, timeout=40)
            except Exception:
                pass
            time.sleep(1.5)
            continue
        _chrome_errs = 0
        # Do not repeat a click while the SPA is still navigating to the next step.
        def _act_throttled():
            return (u == last_action_url and time.time() - last_action_at < 2.0)
        def _mark_action():
            nonlocal last_action_at, last_action_url
            last_action_at = time.time()
            last_action_url = u
        if (("something went wrong" in low or "operation timed out" in low
                or "session ended" in low or "sign-in session is no longer valid" in low
                or "出错了" in text or "出了点问题" in text) and not _act_throttled()):
            try:
                _rc = _click_continue(mk, pid, tid, "^重试$|^Retry$|^Try again$|^再试一次$",
                                       include_links=True)
            except Exception:
                _rc = "none"
            if _rc != "none":
                log(f"  检测到授权错误页，自动点击重试: {_rc!r}")
                _mark_action()
                deadline = max(deadline, time.time() + 120)
                time.sleep(1.5)
                continue
        if u.startswith(f"http://localhost:{CALLBACK_PORT}/auth/callback"):
            if "authorization received" in low or "授权" in text:
                return tid, "callback"
            # CC Switch GUI listener answered? fallback check text
            return tid, "callback"
        if "unsupported_country_region_territory" in low or "not supported" in low and "region" in low:
            raise ReloginError("OpenAI 返回地区不支持（unsupported_country_region_territory）；请检查 Moltskin/Clash 代理。")
        if "automatic" in low and "error" in low and "json" in low:
            raise ReloginError(f"登录页返回错误: {text[:300]}")
        is_add_phone = ("add-phone" in u) or ("add your phone number" in low) or ("phone number required" in low)
        is_phone_otp = (("phone-verification" in u) or ("check your phone" in low)
                        or ("verification code we just sent" in low) or ("sent to +" in low)
                        or ("whatsapp" in low and "verification code" in low))
        if is_add_phone or is_phone_otp:
            # Phone-number / SMS step: only the user can supply these in
            # the visible window. Never fill anything ourselves; scrub any
            # stray Moltskin autofill (email digit / 2FA code) and then
            # auto-click Continue once a valid number/code is present.
            step = "add-phone" if is_add_phone else "phone-otp"
            if _zaoci.rate_limited(text):
                _zaoci.cancel_current("OpenAI 手机验证限流")
                raise ManualVerificationRequired(
                    "OpenAI 提示手机号验证请求过多（You've made too many phone verification requests），"
                    "已取消当前号码并停止自动接码；请冷却一段时间后重新运行同一命令继续（页面已保留，勿连续重试）。")
            if manual_key != step or manual_deadline is None:
                manual_key = step
                manual_deadline = time.time() + manual_timeout
                deadline = max(deadline, manual_deadline)
                phone_clicked_val = ""
                phone_tel_seen = ""
                phone_tel_since = 0.0
                _auto = (_zaoci.enabled and not _zaoci.acquire_blocked
                         and (step == "add-phone" or _zaoci.order is not None))
                if step == "add-phone":
                    if _auto:
                        log(f"  📱 已进入手机号验证，zaoci 自动接码中（租号→填入→提交），无需手动操作"
                            f"（最多等待 {manual_timeout}s，页面会保留）。")
                    else:
                        log(f"  ⚠ 需要你在 Moltskin 浏览器窗口填写手机号并点 Continue（脚本不会代填）；"
                            f"完成后脚本会自动继续（最多等待 {manual_timeout}s，页面会保留）。")
                else:
                    if _auto:
                        log(f"  📱 已进入短信验证，zaoci 自动收码填入中，无需手动输入验证码"
                            f"（最多等待 {manual_timeout}s，页面会保留）。")
                    else:
                        log(f"  ⚠ 需要你在 Moltskin 浏览器窗口输入短信验证码并点 Continue（脚本不会填 2FA 码）；"
                            f"完成后脚本会自动继续（最多等待 {manual_timeout}s，页面会保留）。")
            if time.time() > manual_deadline:
                if _zaoci.enabled and _zaoci.order is not None:
                    raise ManualVerificationRequired(
                        f"等待 zaoci 自动接码超时（{manual_timeout}s），已在 Moltskin 窗口中保留页面。"
                        "可重新运行同一命令重试，或在窗口中手动完成验证。")
                raise ManualVerificationRequired(
                    f"等待人工完成手机验证超时（{manual_timeout}s），已在 Moltskin 窗口中保留页面。"
                    "完成后重新运行同一命令即可继续。")
            try:
                _raw = mk.js(pid, tid, """(()=>{
                  const vis=(e)=>{if(!e)return false;try{const st=getComputedStyle(e);
                    if(!st||st.display==='none'||st.visibility==='hidden')return false;
                    const r=e.getBoundingClientRect();return r.width>0&&r.height>0;}catch(_){return false;}};
                  const telEl=[...document.querySelectorAll('input[type=tel]')].find(vis);
                  const codeEl=[...document.querySelectorAll('input')].filter(vis).find(e=>{
                    const ac=(e.getAttribute('autocomplete')||'').toLowerCase();
                    return ac==='one-time-code' || e.maxLength===6 ||
                      /^(code|验证码)$/i.test((e.getAttribute('placeholder')||'').trim());
                  });
                  return JSON.stringify({tel:telEl?String(telEl.value||''):'',
                                         code:codeEl?String(codeEl.value||''):''});
                })()""")
                _vals = json.loads(_raw or "{}")
            except Exception:
                _vals = {}
            _tel = str(_vals.get("tel") or "").strip()
            _code = str(_vals.get("code") or "").strip()
            if _zaoci.enabled:
                try:
                    if step == "add-phone":
                        _zaoci.handle_add_phone(mk, pid, tid, _tel, text)
                    else:
                        _zaoci.handle_phone_otp(mk, pid, tid, _code, text)
                    if _zaoci.consume_extension():
                        manual_deadline = max(manual_deadline or 0, time.time() + manual_timeout)
                        deadline = max(deadline, manual_deadline)
                        phone_clicked_val = ""
                        phone_tel_seen = ""
                except Exception as e:
                    log(f"  WARN zaoci 自动接码失败（本轮回退人工等待）: {e}")
            if step == "add-phone":
                _junk = _digits_only(email)
                if _tel and _junk and _tel == _junk:
                    log("  WARN 检测到手机号输入框被自动写入邮箱数字（Moltskin 自动填充），已清空，请手动填写手机号")
                    try:
                        _fill_input(mk, pid, tid, "input[type=tel]", "")
                    except Exception:
                        pass
                    phone_tel_seen = ""
                    phone_tel_since = 0.0
                else:
                    if _tel != phone_tel_seen:
                        phone_tel_seen = _tel
                        phone_tel_since = time.time()
                    if (len(_digits_only(_tel)) >= 7 and _tel != phone_clicked_val
                            and time.time() - phone_tel_since >= 1.2):
                        phone_clicked_val = _tel
                        try:
                            _clicked = _click_continue(mk, pid, tid)
                            if _clicked != "none":
                                log(f"  检测到手机号已输入，自动点击继续: {_clicked!r}")
                            else:
                                phone_clicked_val = ""
                        except Exception as e:
                            log(f"  WARN 自动点击继续失败（下一轮重试）: {e}")
                            phone_clicked_val = ""
            else:
                if len(_code) >= 6 and _is_totp_like(mk, pid, totp_secret, _code, totp_cache):
                    if _zaoci.awaiting_code:
                        log("  WARN 短信框误填 2FA 动态码，已清空（等待 zaoci 短信验证码）")
                    else:
                        log("  WARN 检测到短信验证码框被自动填入 2FA 动态码（Moltskin 自动填充），已清空，请手动输入短信验证码")
                    try:
                        _fill_input(mk, pid, tid, CODE_INPUT_SEL, "")
                    except Exception:
                        pass
                    phone_clicked_val = ""
                elif len(_code) >= 6 and _code != phone_clicked_val and not _zaoci.awaiting_code:
                    phone_clicked_val = _code
                    try:
                        _clicked = _click_continue(mk, pid, tid)
                        if _clicked != "none":
                            log(f"  检测到短信验证码已输入，自动点击继续: {_clicked!r}")
                        else:
                            phone_clicked_val = ""
                    except Exception as e:
                        log(f"  WARN 自动点击继续失败（下一轮重试）: {e}")
                        phone_clicked_val = ""
            time.sleep(0.8)
            continue
        manual_key = None
        manual_deadline = None
        if "choose-an-account" in u or "choose an account" in low or "选择账户" in text:
            if not _act_throttled():
                r = _click_account(mk, pid, tid, email)
                if r == "ok":
                    _mark_action()
                else:
                    choose_misses += 1
                    if choose_misses >= 6:
                        if email.lower() not in low:
                            raise ReloginError(f"Moltskin 配置未登录 {email}（出现“使用其他账户”）")
                        raise ReloginError(f"点击账号 {email} 失败（授权页未找到可点击的账号元素）")
            time.sleep(0.8)
            continue
        if "log-in" in u or "log-in-or-create-account" in u or "type=\"password\"" in text:
            if password and not auto_relogin_tried:
                auto_relogin_tried = True
                log("  授权页要求重新登录，自动使用已存密码与 2FA 登录并继续授权…")
                login_chatgpt_web(mk, pid, email, password, totp_secret,
                                  manual_timeout=manual_timeout,
                                  totp_code_fn=totp_code_fn,
                                  expected_workspace=expected_ws)
                tid = mk.new_page(pid, url)
                deadline = max(deadline, time.time() + timeout)
                time.sleep(0.8)
                continue
            # No stored password (email-code account) or stored credentials
            # expired: pause on the login page instead of failing immediately,
            # so the user can finish the login in the visible Moltskin window.
            if login_page_deadline is None:
                login_page_deadline = time.time() + manual_timeout
                log(f"  ⏸ 授权页停在 ChatGPT 登录页，请在 Moltskin 窗口手动完成邮箱验证码登录"
                    f"（脚本会自动继续，最多等待 {manual_timeout}s）")
            if time.time() >= login_page_deadline:
                raise ReloginError(f"等待人工在 Moltskin 窗口完成 ChatGPT 登录超时（{manual_timeout}s），"
                                   "页面已保留；登录成功后重新运行同一命令即可继续")
            deadline = max(deadline, login_page_deadline + 5)
            time.sleep(0.8)
            continue
        if "/consent" in u or "/workspace" in u or "select a workspace" in low or "选择工作区" in text or "选择一个工作空间" in text or "选择工作空间" in text:
            if not _act_throttled():
                res = _select_workspace_and_continue(mk, pid, tid, expected_ws, plan_type)
                if res is not None:
                    _mark_action()
                else:
                    # Maybe a plain consent page with an Allow/Continue button.
                    clicked = _click_continue(mk, pid, tid, "continue|继续|allow|授权|authorize|get started|开始使用|开始设置")
                    if clicked != "none":
                        _mark_action()
            time.sleep(0.8)
            continue
        # Generic consent/authorize page
        if "sign-in-with-chatgpt" in u or "authorize" in low or "授权" in text:
            clicked = _click_continue(mk, pid, tid, "continue|继续|allow|授权|authorize|get started|开始使用|开始设置")
            if clicked != "none":
                time.sleep(0.8)
                continue
        time.sleep(0.4)
    if manual_key == "add-phone":
        raise ManualVerificationRequired(
            f"等待人工填写手机号超时（{manual_timeout}s），已在 Moltskin 窗口中保留页面。完成后重新运行同一命令即可继续。")
    if manual_key == "phone-otp":
        raise ManualVerificationRequired(
            f"等待人工输入短信验证码超时（{manual_timeout}s），已在 Moltskin 窗口中保留页面。完成后重新运行同一命令即可继续。")
    u, text = _page_state(mk, pid, tid)
    raise ReloginError(f"浏览器登录超时（{u or '无 URL'}）: {text[:300]}")


def wait_store_commit(oauth_path, account_id, before_ms, before_id_token, timeout=30):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            accounts = load_oauth_store(oauth_path)
            acct = accounts.get(account_id) or {}
            now_ms = int(acct.get("token_updated_at_ms") or 0)
            id_token = acct.get("id_token") or ""
            last = (now_ms, bool(id_token and id_token != before_id_token))
            if now_ms > before_ms or (id_token and id_token != before_id_token):
                return account_meta(acct)
        except Exception:
            pass
        time.sleep(0.6)
    raise ReloginError(f"浏览器授权已完成，但等待 CC Switch 写入新登录超时（last={last}）；请确认 CC Switch 仍停留在该账号的“等待授权”状态。")


class ManualVerificationRequired(ReloginError):
    """A CAPTCHA / SMS / email verification step needs the user in the visible window."""


def totp_code(secret, at=None):
    sec = re.sub(r"[^A-Z2-7]", "", str(secret or "").upper())
    if not sec:
        raise ReloginError("2FA 密钥为空")
    key = base64.b32decode(sec + "=" * ((8 - len(sec) % 8) % 8))
    counter = int((at if at is not None else time.time()) // 30)
    digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    off = digest[-1] & 0x0F
    return str((struct.unpack(">I", digest[off:off + 4])[0] & 0x7FFFFFFF) % 1000000).zfill(6)


def _fresh_totp(secret):
    """Current TOTP code, waiting for the next 30s window when less than
    ~6s remain so the submit cannot straddle the window boundary."""
    remaining = 30 - (time.time() % 30)
    if remaining < 6:
        time.sleep(remaining + 0.3)
    return totp_code(secret)


_VIS_JS = ("const isVis=(e)=>{if(!e)return false;try{const st=getComputedStyle(e);"
           "if(!st||st.display==='none'||st.visibility==='hidden'||st.display==='hidden')return false;"
           "const r=e.getBoundingClientRect();return r.width>0&&r.height>0;}catch(_){return false;}};")


def _wait_js_state(mk, pid, tid, timeout=25, poll=0.5, exc_out=None):
    """Wait until the page has a readable DOM; returns (url, text, state)."""
    deadline = time.time() + timeout
    url, text = "", ""
    expr = r"""(()=>{
      const isVis=(e)=>{if(!e)return false;try{const st=getComputedStyle(e);
        if(!st||st.display==='none'||st.visibility==='hidden'||st.display==='hidden')return false;
        const r=e.getBoundingClientRect();return r.width>0&&r.height>0;}catch(_){return false;}};
      const norm=(s)=>(s||'').replace(/\s+/g,' ').trim();
      const codeEl=[...document.querySelectorAll('input')].filter(isVis).find(e=>{
        const ac=(e.getAttribute('autocomplete')||'').toLowerCase();
        const ph=(e.getAttribute('placeholder')||'').trim();
        const aria=(e.getAttribute('aria-label')||'').trim();
        return ac==='one-time-code' || e.maxLength===6 ||
          /^(code|verification code|验证码)$/i.test(ph) ||
          /(verification code|one-time code|验证码)/i.test(aria);
      })||null;
      const telEl=[...document.querySelectorAll('input[type=tel]')].find(isVis)||null;
      const btns=[...document.querySelectorAll('button,a,[role=button]')].filter(isVis);
      const loggedIn=(()=>{
        if(location.hostname!=='chatgpt.com') return false;
        const p=location.pathname||'';
        if(p.indexOf('/auth')===0 || p.indexOf('/auth/')>=0) return false;
        const loginBtn=btns.some(b=>/^(log in|sign in|登录)$/i.test(norm(b.innerText)));
        const newchat=btns.some(b=>/^(new chat|新聊天|新建聊天|new thread)$/i.test(norm(b.innerText)));
        const prof=btns.some(b=>b.getAttribute('data-testid')==='accounts-profile-button' ||
          /profile|account menu|个人|账户|账号菜单/i.test(b.getAttribute('aria-label')||''));
        // The logged-out landing page also shows a "New chat" link, so a
        // visible Log in button must veto the logged-in markers.
        return (newchat || prof) && !loginBtn;
      })();
      return JSON.stringify({
        url:location.href, path:location.pathname, title:document.title,
        text:(document.body?document.body.innerText:'').slice(0,12000),
        login_btn:btns.some(b=>/^(log in|sign in|登录)$/i.test(norm(b.innerText))),
        email:!![...document.querySelectorAll('input[type=email]')].find(isVis),
        password:!![...document.querySelectorAll('input[type=password]')].find(isVis),
        code_input:!!codeEl,
        code_val:codeEl ? String(codeEl.value||'') : '',
        tel_val:telEl ? String(telEl.value||'') : '',
        logged_in:loggedIn
      });
    })()"""
    while time.time() < deadline:
        try:
            raw = mk.js(pid, tid, expr)
            st = json.loads(raw or "{}")
            url, text = st.get("url") or "", st.get("text") or ""
            if url:
                return url, text, st
        except Exception as e:
            if exc_out is not None:
                exc_out["error"] = str(e)
        time.sleep(poll)
    return url, text, {}


def _fill_input(mk, pid, tid, selector, value):
    """Fill a visible input via Moltskin's trusted CDP fill (real input events
    so React enables the Continue button), falling back to a native setter."""
    value = str(value)
    tag_expr = ("""(()=>{""" + _VIS_JS + """
      const sel=%s;
      document.querySelectorAll('[data-cas-fill]').forEach(e=>e.removeAttribute('data-cas-fill'));
      const el=[...document.querySelectorAll(sel)].find(isVis);
      if(!el) return 'no-input';
      el.setAttribute('data-cas-fill','1');
      try{el.focus({preventScroll:true});}catch(_){try{el.focus();}catch(__){}}
      return 'ok';})()""") % json.dumps(selector)
    tagged = False
    try:
        tagged = mk.js(pid, tid, tag_expr) == "ok"
    except Exception:
        tagged = False
    if tagged:
        try:
            mk.call(f"/profiles/{pid}/pages/fill", "POST", {
                "selector": "[data-cas-fill]", "value": value, "clear": True,
                "submit": False, "target_id": tid, "input_mode": "fast",
            }, timeout=30)
            return "ok"
        except Exception:
            pass
    expr = ("""(()=>{""" + _VIS_JS + """
      const sel=%s;
      const el=[...document.querySelectorAll(sel)].find(isVis)||document.querySelector(sel);
      if(!el) return 'no-input';
      const proto = el instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
      Object.getOwnPropertyDescriptor(proto,'value').set.call(el,%s);
      el.dispatchEvent(new InputEvent('input',{bubbles:true,inputType:'insertText',data:%s}));
      el.dispatchEvent(new Event('change',{bubbles:true}));
      try{el.focus({preventScroll:true});}catch(_){try{el.focus();}catch(__){}}
      return 'ok';})()""") % (json.dumps(selector), json.dumps(value), json.dumps(value))
    return mk.js(pid, tid, expr)


def _click_continue(mk, pid, tid, patterns="^Continue$|^继续$|^Verify$|^验证$", include_links=False):
    # Visibility uses computed style + rect: offsetParent is null for buttons
    # inside fixed/sticky bottom bars, which used to make Continue unfindable.
    # Candidate ranking: a page-level "Log in" button earlier in the DOM must
    # not shadow the actual submit ("Continue") inside the login modal's
    # form/dialog, so prefer form/dialog submit buttons, then pattern order.
    # include_links also accepts <a> (OpenAI's "Try again" retry on the
    # "Session ended" page is an anchor, not a button).
    _sel = "button,[role=button],input[type=submit]" + (",a" if include_links else "")
    expr = ("""(()=>{""" + _VIS_JS + """
      const alts = %s.split('|').map(p=>new RegExp(p, 'i'));
      const norm=s=>(s||'').replace(/\\s+/g,' ').trim();
      const bs=[...document.querySelectorAll(%s)]
        .filter(b=>isVis(b) && !b.disabled && b.getAttribute('aria-disabled')!=='true');
      const main = bs.filter(b=>!b.closest('header,nav'));
      const pool = main.length ? main : bs;
      const cands = [];
      pool.forEach((x,i)=>{
        const t = norm(x.innerText||x.value||'');
        let ai = -1;
        for(let k=0;k<alts.length;k++){ if(alts[k].test(t)){ ai=k; break; } }
        if(ai<0) return;
        cands.push({el:x, i, ai,
          form: x.closest('form') ? 0 : 1,
          dlg: x.closest('[role=dialog],dialog') ? 0 : 1,
          sub: (x.getAttribute('type')||'').toLowerCase()==='submit' ? 0 : 1});
      });
      cands.sort((a,b)=>(a.form-b.form)||(a.dlg-b.dlg)||(a.sub-b.sub)||(a.ai-b.ai)||(a.i-b.i));
      const b = cands.length ? cands[0].el : null;
      if(b){b.click();return norm(b.innerText||b.value||'');}
      return 'none';})()""") % (json.dumps(patterns), json.dumps(_sel))
    return mk.js(pid, tid, expr)


def _press_enter(mk, pid, tid):
    try:
        mk.call(f"/profiles/{pid}/pages/press", "POST",
                {"key": "Enter", "target_id": tid, "input_mode": "fast"}, timeout=15)
        return True
    except Exception:
        return False


def _recent_totp_codes(secret, now=None):
    codes = set()
    if not secret:
        return codes
    now = time.time() if now is None else now
    for off in (-30, 0, 30):
        try:
            codes.add(totp_code(secret, now + off))
        except Exception:
            pass
    return codes


def _moltskin_totp_code(mk, pid, cache):
    now = time.time()
    if cache.get("pid") == pid and now - float(cache.get("at") or 0) < 2.5:
        return cache.get("code") or ""
    code = ""
    try:
        d = mk.call(f"/profiles/{pid}/totp", timeout=10)
        code = str(((d.get("data") or {}) or {}).get("code") or "")
    except Exception:
        code = ""
    cache.update(pid=pid, code=code, at=now)
    return code


def _is_totp_like(mk, pid, secret, value, cache):
    """True when `value` is (likely) the profile's 2FA TOTP code rather than a
    user-typed SMS code — used to scrub Moltskin's automatic TOTP fill on
    OpenAI phone-verification pages."""
    v = str(value or "").strip()
    if len(v) < 6 or not v.isdigit():
        return False
    if secret:
        return v in _recent_totp_codes(secret)
    code = _moltskin_totp_code(mk, pid, cache)
    return bool(code and v == code)


def _digits_only(value):
    return "".join(ch for ch in str(value or "") if ch.isdigit())


def _autofill_email_otp(mk, pid, tid, email_profile_id):
    """Temporarily bind the email profile for Moltskin's email-OTP API
    (bindings are cleared during automated login to stop its autofill watcher
    from scribbling OTPs into phone/SMS pages), then unbind again."""
    if not email_profile_id:
        return False
    bound = False
    try:
        mk.set_email_binding(pid, email_profile_id)
        bound = True
        mk.call(f"/profiles/{pid}/autofill-email-otp", "POST",
                {"target_id": tid, "submit": True, "timeout_sec": 15}, timeout=25)
        return True
    except Exception as e:
        log(f"  WARN 邮箱验证码自动填充失败: {e}")
        return False
    finally:
        if bound:
            try:
                mk.set_email_binding(pid, None)
            except Exception:
                pass


class ZaociError(Exception):
    pass


def _zaoci_config():
    """smszaoci 接码配置 ~/.config/codex-auto-switch/smszaoci.json（0600）:
    {email, password, base_url?, price_fen?, country_id?, service_id?}。
    平台 API(bearer) 只返回号码/收码状态、不返回验证码且订单需网页逐笔确认，
    故自动收码必须走网页登录会话（email+password）。"""
    path = os.environ.get("SMS_ZAOCI_CONFIG") or os.path.expanduser(
        "~/.config/codex-auto-switch/smszaoci.json")
    try:
        with open(path, encoding="utf-8") as fh:
            cfg = json.load(fh)
    except Exception:
        return None
    if not isinstance(cfg, dict) or not cfg.get("email") or not cfg.get("password"):
        return None
    return cfg


class ZaociSmsClient:
    """smszaoci 网页会话接口：下单 /api/orders、poll、next-code、cancel、done。"""

    def __init__(self, cfg):
        self.base = str(cfg.get("base_url") or "https://sms.gpt-zaoci.top").rstrip("/")
        self.email = str(cfg.get("email") or "")
        self.password = str(cfg.get("password") or "")
        self.price_fen = int(cfg.get("price_fen") or 109)
        self.country_id = str(cfg.get("country_id") or "187")  # 美国
        self.service_id = str(cfg.get("service_id") or "dr")  # OpenAI (ChatGPT)
        self._jar = http.cookiejar.CookieJar()
        self._opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self._jar))

    def _req(self, method, path, body=None, timeout=30):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method, headers={
            "Content-Type": "application/json", "Origin": self.base,
            "Referer": self.base + "/",
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/131 Safari/537.36"})
        try:
            with self._opener.open(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode() or "{}")
        except urllib.error.HTTPError as e:
            raw = e.read().decode(errors="replace")
            try:
                msg = (json.loads(raw or "{}") or {}).get("message")
            except Exception:
                msg = raw.strip()[:120] or None
            err = ZaociError(f"{path} HTTP {e.code}: {msg or 'request failed'}")
            err.status = e.code
            err.insufficient = bool(msg and "余额" in str(msg))
            try:
                err.retry_after = float(e.headers.get("Retry-After") or 0)
            except Exception:
                err.retry_after = 0.0
            raise err from e

    def ensure_login(self):
        sess = self._req("GET", "/api/session")
        if not sess.get("signedIn"):
            self._req("POST", "/api/account/login",
                      {"email": self.email, "password": self.password})
        return True

    def balance_fen(self):
        sess = self._req("GET", "/api/session")
        bal = sess.get("balance")
        try:
            return int(bal) if bal is not None else None
        except (TypeError, ValueError):
            return None

    def best_route(self):
        data = self._req("GET", f"/api/live/catalog?service={self.service_id}"
                                f"&country={self.country_id}", timeout=45)
        routes = [r for r in (data.get("routes") or [])
                  if int(r.get("price") or -1) == self.price_fen and int(r.get("stock") or 0) > 0]
        if not routes:
            raise ZaociError(f"无 {self.price_fen} 分报价的可用 OpenAI 路由（country={self.country_id}）")
        route = max(routes, key=lambda r: int(r.get("stock") or 0))
        return ([str(route["service"]), str(route["country"]), str(route["provider"])],
                (data.get("meta") or {}).get("version"))

    def poll(self, oid):
        out = self._req("POST", f"/api/orders/{oid}", {"action": "poll"})
        return out.get("order") or out

    def acquire_number(self, timeout=120):
        self.ensure_login()
        bal = self.balance_fen()
        if bal is not None and bal < self.price_fen:
            err = ZaociError(
                f"zaoci 余额不足：当前 ¥{bal / 100:.2f}，租一个号需要 ¥{self.price_fen / 100:.2f}，请充值后重试")
            err.insufficient = True
            raise err
        route, version = self.best_route()
        body = {"route": route, "expectedPrice": self.price_fen,
                "requestId": str(uuid.uuid4()), "confirmLive": True,
                "waitForNumber": True}
        if version:
            body["version"] = version
        out = self._req("POST", "/api/orders", body, timeout=45)
        order = out.get("order") or {}
        oid = order.get("id")
        if not oid:
            raise ZaociError(f"下单无订单编号: {str(out)[:200]}")
        deadline = time.time() + timeout
        warned = False
        while time.time() < deadline:
            try:
                order = self.poll(oid)
            except ZaociError as e:
                if getattr(e, "status", None) == 429 and not warned:
                    log(f"  WARN zaoci 取号轮询限流（429），退避重试: {e}")
                    warned = True
                time.sleep(max(5.0, float(getattr(e, "retry_after", 0) or 0)))
                continue
            address = str(order.get("address") or "").strip()
            if address:
                digits = _digits_only(address)
                dial, national = "1", digits
                if len(digits) == 11 and digits.startswith("1"):
                    national = digits[1:]
                return order, national, dial
            if str(order.get("status") or "") in ("cancelled", "rejected", "failed"):
                raise ZaociError(f"取号失败 status={order.get('status')} note={order.get('note') or ''}")
            time.sleep(5)
        raise ZaociError("等待分配号码超时")

    @staticmethod
    def codes_of(order):
        codes = order.get("codes") if isinstance(order.get("codes"), list) else None
        if codes:
            return [str(c).strip() for c in codes if str(c).strip()]
        code = str(order.get("code") or "").strip()
        return [code] if code else []

    def cancel(self, order):
        oid = (order or {}).get("id")
        if not oid:
            return None
        if order.get("canCancelLocal"):
            action = "cancel-unissued"
        elif order.get("canCancel"):
            action = "cancel"
        elif order.get("canRequestCancel"):
            action = "request-cancel"
        else:
            action = "cancel"
        out = self._req("POST", f"/api/orders/{oid}", {"action": action})
        return out.get("order") or out

    def done(self, oid):
        try:
            self._req("POST", f"/api/orders/{oid}", {"action": "done"})
        except Exception:
            pass


_BAD_NUMBER_HINTS = ("invalid phone", "not a valid phone", "could not send",
                     "unable to send", "try a different phone",
                     "use a different phone", "suspended", "号码无效", "无法发送",
                     "couldn't send a text message", "could not send a text message",
                     "switched to whatsapp", "verification code on whatsapp")
_WHATSAPP_SWITCH_HINTS = ("couldn't send a text message", "could not send a text message",
                          "switched to whatsapp", "verification code on whatsapp",
                          "continue to send a verification code on whatsapp")
# OpenAI rate-limits phone verification after too many requests: submitting
# more numbers/resends only extends the ban, so stop cleanly instead.
_RATE_LIMIT_HINTS = ("too many phone verification requests",
                     "too many verification requests",
                     "made too many requests. please try again later")


class _ZaociSmsFlow:
    """Phone-step automation: rent a zaoci number -> fill -> poll code ->
    30s 无码点 Resend -> 再 30s 无码/号码报错则取消订单换号重试。"""

    MAX_NUMBERS = 3

    def __init__(self):
        cfg = _zaoci_config()
        self.client = ZaociSmsClient(cfg) if cfg else None
        self.order = None
        self.national = ""
        self.dial = "1"
        self.acquired_at = 0.0
        self.window_start = 0.0  # first successful no-code poll of current 30s window
        self.resend_done = False
        self.next_poll_at = 0.0
        self.poll_failures = 0
        self.numbers = 0
        self.just_acquired = False
        self.codes_seen = False
        self._cleared_val = ""
        self.next_acquire_at = 0.0
        self.acquire_error = ""
        self._acquire_warned = False

    @property
    def enabled(self):
        return self.client is not None

    @property
    def awaiting_code(self):
        """True while zaoci owns the number and its SMS has not arrived yet:
        anything already sitting in the code box is Moltskin's stray TOTP
        autofill, never a submittable SMS code."""
        return self.order is not None and not self.codes_seen

    @property
    def acquire_blocked(self):
        return self.order is None and time.time() < self.next_acquire_at

    def _try_acquire(self):
        """Acquire with circuit-breaker backoff: warn once per failure
        episode (e.g. zaoci 余额不足 with the exact amounts), then retry
        silently after the backoff so a top-up resumes automation."""
        if time.time() < self.next_acquire_at:
            return False
        try:
            self._acquire()
        except ZaociError as e:
            self.acquire_error = str(e)
            delay = 60 if getattr(e, "insufficient", False) else 20
            self.next_acquire_at = time.time() + delay
            if not self._acquire_warned:
                self._acquire_warned = True
                log(f"  ⚠ zaoci 自动接码暂不可用：{e}（本轮回退人工等待，{delay}s 后自动重试）")
            return False
        self.acquire_error = ""
        self._acquire_warned = False
        self.next_acquire_at = 0.0
        return True

    def _acquire(self):
        if self.numbers >= self.MAX_NUMBERS:
            raise ZaociError(f"已换号 {self.numbers} 次仍失败，停止自动接码")
        order, national, dial = self.client.acquire_number()
        self.order, self.national, self.dial = order, national, dial
        self.numbers += 1
        self.acquired_at = time.time()
        self.window_start = 0.0
        self.resend_done = False
        self.next_poll_at = 0.0
        self.poll_failures = 0
        self.codes_seen = False
        self._cleared_val = ""
        self.just_acquired = True
        log(f"  ✓ zaoci 已取号 ***{national[-4:]}（第{self.numbers}个，¥{self.client.price_fen / 100:.2f}）")

    @staticmethod
    def rate_limited(text):
        low = str(text or "").lower()
        return any(h in low for h in _RATE_LIMIT_HINTS)

    def cancel_current(self, why):
        if self.order:
            try:
                cancelled = self.client.cancel(self.order)
                log(f"  zaoci 取消订单（{why}）: status={(cancelled or {}).get('status') or '?'}")
            except Exception as e:
                log(f"  WARN zaoci 取消订单失败（{why}）: {e}")
            self.order = None
            self.national = ""

    def _rotate(self, why):
        self.cancel_current(why)
        self._try_acquire()

    def _select_sms_channel(self, mk, pid, tid):
        """Select the Text message/SMS channel when the add-phone page offers
        one (never WhatsApp); no-op when absent. OpenAI disables the SMS
        radio entirely for WhatsApp-only numbers - then rotation, not
        clicking, is the fix. Verify the checked state actually flipped."""
        probe = """(()=>{const lab=[...document.querySelectorAll('label')].find(e=>{const t=(e.innerText||'').trim().toLowerCase();return (/text message/.test(t)||t==='sms')&&!/whatsapp/.test(t);});
          if(!lab)return JSON.stringify({found:false});
          const inp=lab.querySelector('input[type=radio]');
          return JSON.stringify({found:true,checked:inp?inp.checked:false,disabled:inp?inp.disabled:true});})()"""
        def _state():
            try:
                return json.loads(mk.js(pid, tid, probe) or "{}")
            except Exception:
                return {}
        st = _state()
        if not st.get("found"):
            return "none"
        if st.get("checked"):
            return "already"
        if st.get("disabled"):
            log("  ⚠ Text Message 渠道被禁用（号码为 WhatsApp-only），选不了短信渠道")
            return "disabled"
        try:
            mk.js(pid, tid, """(()=>{const lab=[...document.querySelectorAll('label')].find(e=>{const t=(e.innerText||'').trim().toLowerCase();return (/text message/.test(t)||t==='sms')&&!/whatsapp/.test(t);});
              const inp=lab&&lab.querySelector('input[type=radio]'); if(inp)inp.click(); return 'clicked';})()""")
        except Exception:
            pass
        time.sleep(0.5)
        if _state().get("checked"):
            log("  已选择短信渠道（非 WhatsApp）")
            return "selected"
        # JS click did not flip the controlled radio: trusted CDP click.
        try:
            mk.js(pid, tid, """(()=>{document.querySelectorAll('[data-cas-radio]').forEach(e=>e.removeAttribute('data-cas-radio'));
              const lab=[...document.querySelectorAll('label')].find(e=>{const t=(e.innerText||'').trim().toLowerCase();return (/text message/.test(t)||t==='sms')&&!/whatsapp/.test(t);});
              const inp=lab&&lab.querySelector('input[type=radio]'); if(inp)inp.setAttribute('data-cas-radio','1'); return inp?'tagged':'no-input';})()""")
            mk.call(f"/profiles/{pid}/pages/click", "POST",
                    {"selector": "[data-cas-radio]", "target_id": tid, "input_mode": "fast"}, timeout=30)
            time.sleep(0.5)
        except Exception as e:
            log(f"  WARN 选择短信渠道失败: {e}")
        if _state().get("checked"):
            log("  已选择短信渠道（非 WhatsApp）")
            return "selected"
        log("  WARN 短信渠道点击后未选中（可能被 OpenAI 锁定）")
        return "unselected"

    def _fill_tel(self, mk, pid, tid):
        r = self._select_sms_channel(mk, pid, tid)
        if r in ("disabled", "unselected"):
            # Clearing the number first resets OpenAI's channel lock
            # (WhatsApp-only state) back to SMS; then select + fill.
            _fill_input(mk, pid, tid, "input[type=tel]", "")
            time.sleep(0.8)
            self._select_sms_channel(mk, pid, tid)
        return _fill_input(mk, pid, tid, "input[type=tel]", self.national)

    def handle_add_phone(self, mk, pid, tid, tel, text):
        low = text.lower()
        if (self.order and self.national and _digits_only(tel) == _digits_only(self.national)
                and any(h in low for h in _BAD_NUMBER_HINTS)
                and time.time() - self.acquired_at > 4):
            log("  ⚠ 页面报错/号码不可用，取消订单换号")
            self._rotate("号码报错不可用")
            if self.order is None:
                return "acquire-blocked"
            self._fill_tel(mk, pid, tid)
            return "rotated+filled"
        if self.order is None:
            if not self._try_acquire():
                return "acquire-blocked"
            self._fill_tel(mk, pid, tid)
            return "acquired+filled"
        if _digits_only(tel) != _digits_only(self.national):
            self._fill_tel(mk, pid, tid)
            return "filled"
        return "waiting-submit"

    def handle_phone_otp(self, mk, pid, tid, code_val, text):
        if self.order is None:
            return "no-order"  # 号码是之前绑定的本机号，非本轮租号 -> 回退人工
        now = time.time()
        low = text.lower()
        if any(h in low for h in _WHATSAPP_SWITCH_HINTS):
            # OpenAI failed to SMS this number and switched the channel to
            # WhatsApp: never continue on WhatsApp - cancel, rent a new
            # number, go back and resubmit with the SMS channel selected.
            log("  ⚠ OpenAI 短信发送失败并切到 WhatsApp，取消该号换号重选短信渠道")
            self._rotate("OpenAI 切到 WhatsApp")
            self._try_back_to_add_phone(mk, pid, tid)
            return "rotated"
        if any(h in low for h in ("suspended", "account disabled", "try a different phone",
                                   "use a different phone")):
            log("  ⚠ OpenAI 报告号码/账号异常，取消订单换号")
            self._rotate("页面报告 suspended/不可用")
            self._try_back_to_add_phone(mk, pid, tid)
            return "rotated"
        # Moltskin's autofill watcher scribbles the profile TOTP into this
        # box; while our SMS has not arrived anything in it is junk - clear
        # on sight (once per distinct value) so no loop submits it as SMS.
        if self.awaiting_code:
            _cv = str(code_val or "").strip()
            if _cv and _cv != self._cleared_val:
                self._cleared_val = _cv
                try:
                    _fill_input(mk, pid, tid, CODE_INPUT_SEL, "")
                    log("  zaoci 等待短信中：已清除短信框里的误填码（非短信验证码）")
                except Exception:
                    pass
        # Poll at the web UI's own cadence (6.5s); on 429 back off and do NOT
        # count blind time toward the 30s no-code windows (window_start only
        # advances on a successful poll that confirms no code yet).
        if now >= self.next_poll_at:
            try:
                self.order = self.client.poll(self.order["id"]) or self.order
                codes = self.client.codes_of(self.order)
                if not codes and self.order.get("awaitingNextCode"):
                    try:
                        out = self.client._req("POST", f"/api/orders/{self.order['id']}",
                                               {"action": "next-code", "sequence": 0})
                        self.order = out.get("order") or self.order
                        codes = self.client.codes_of(self.order)
                    except Exception:
                        pass
                self.poll_failures = 0
                self.next_poll_at = now + 7
                if codes:
                    self.codes_seen = True
                    code = codes[-1]
                    if str(code_val or "").strip() != code:
                        _fill_input(mk, pid, tid, CODE_INPUT_SEL, code)
                        log("  ✓ zaoci 已收到短信验证码，已填入")
                        self.client.done(self.order["id"])
                        return "filled-code"
                    return "code-present"
                if self.window_start == 0.0:
                    self.window_start = now
            except ZaociError as e:
                self.poll_failures += 1
                if getattr(e, "status", None) == 429:
                    delay = max(float(getattr(e, "retry_after", 0) or 0),
                                min(45.0, 15.0 * 2 ** min(3, self.poll_failures - 1)))
                else:
                    delay = 10.0
                self.next_poll_at = now + delay
                if self.poll_failures <= 2 or self.poll_failures % 5 == 0:
                    log(f"  WARN zaoci 轮询失败退避 {delay:.0f}s（第{self.poll_failures}次）: {e}")
        if self.window_start and now - self.window_start >= 30 and not self.resend_done:
            clicked = _click_continue(mk, pid, tid, "resend|重新发送|send again|再次发送")
            self.resend_done = True
            self.window_start = 0.0
            log(f"  zaoci 确认 30s 无码，点 Resend: {clicked!r}，再等 30s")
            return "resent"
        if self.resend_done and self.window_start and now - self.window_start >= 30:
            log("  zaoci Resend 后确认再等 30s 仍无码，取消订单换号")
            self._rotate("Resend 后仍无码")
            self._try_back_to_add_phone(mk, pid, tid)
            return "rotated"
        return "waiting"

    def _try_back_to_add_phone(self, mk, pid, tid):
        try:
            clicked = _click_continue(mk, pid, tid,
                                      "^Back$|different phone|different number|use another|change number|try another|重新输入|返回上一步|上一步")
            if clicked != "none":
                log(f"  已尝试回到换号页面: {clicked!r}（新号将自动填入）")
                return
        except Exception:
            pass
        # The phone-verification page has no Back control (only Continue /
        # Resend): fall back to history.back(), which lands on choose-account
        # or add-phone - both handled by the caller's loop.
        try:
            mk.js(pid, tid, "(()=>{history.back();return 'back'})()")
            log("  已尝试浏览器返回（history.back）回到换号页（新号将自动填入）")
        except Exception:
            pass

    def consume_extension(self):
        ext = self.just_acquired
        self.just_acquired = False
        return ext


def login_chatgpt_web(mk, pid, email, password, totp_secret, manual_timeout=600, email_profile_id=None,
                      totp_code_fn=None, expected_workspace=""):
    """Drive chatgpt.com email -> password -> TOTP login. Phone number,
    phone-SMS code, CAPTCHA and email-code steps wait for the user in the
    visible Moltskin window and resume automatically afterwards. Raises
    ManualVerificationRequired on timeout while leaving the page open."""
    # Reuse an existing ChatGPT page on resume instead of piling up a new
    # tab every attempt (pause-on-error keeps the previous page open).
    tid = None
    _pages = mk.list_pages(pid)
    # Prefer an in-progress LOGIN-step auth page (password/MFA) over a
    # home page: resuming mid-flow beats restarting from the home screen.
    # OAuth-stage pages (add-phone, phone-verification, oauth/authorize) are
    # NOT login pages: reusing one traps the login loop in the wrong flow.
    def _reuse_rank(p):
        _u = str(p.get("url") or "")
        if "auth.openai.com" in _u and ("mfa-challenge" in _u or "log-in" in _u):
            return 0
        if _u.startswith("https://chatgpt.com"):
            return 1
        return 2
    _ordered = sorted(_pages, key=_reuse_rank)
    for _pg in _ordered:
        if _reuse_rank(_pg) >= 2:
            continue
        _cand = _pg.get("target_id") or ""
        _u = str(_pg.get("url") or "")
        if _cand and (_u.startswith("https://chatgpt.com") or "auth.openai.com" in _u):
            try:
                mk.js(pid, _cand, "1+1")
                # A dead error page also answers "1+1"; only reuse a page
                # whose real document loaded (list URL can be stale).
                _u2, _t2 = _page_state(mk, pid, _cand)
                if _u2.startswith("chrome-error://"):
                    continue
                tid = _cand
                log("  复用已有的登录页面继续登录")
                break
            except Exception:
                continue
    if not tid:
        tid = mk.new_page(pid, "https://chatgpt.com/")
    _seen_pages = {tid}
    try:
        for _pg in mk.list_pages(pid):
            _pt0 = _pg.get("target_id") or ""
            if _pt0:
                _seen_pages.add(_pt0)
    except Exception:
        pass
    deadline = time.time() + 180
    manual_key = None
    manual_deadline = None
    last_action = 0.0
    last_url = ""
    _exc = {}
    _EMAIL_SEL = "input[type=email][name=login_hint], input[type=email]"
    _PASS_SEL = "input[type=password]"
    _EMAIL_BTN = "^Continue$|^继续$|^Next$|^下一步$|^Log in$|^登录$"
    _PASS_BTN = "^Continue$|^继续$|^Log in$|^登录$|^Sign in$|^Next$|^下一步$"
    _CODE_BTN = "^Continue$|^继续$|^Verify$|^验证$|^Submit$|^提交$|^Log in$|^登录$"
    invalid_attempts = 0
    _chrome_errs = 0
    last_manual_clicked = ""
    last_submitted_code = ""
    last_submit_ts = 0.0
    totp_cache = {}
    _zaoci = _ZaociSmsFlow()

    # TOTP source: plaintext secret (--add flow) or a provider returning the
    # profile's current code (re-login flow, where Moltskin only exposes
    # generated codes, never the secret).
    def _fresh_code():
        if totp_secret:
            return _fresh_totp(totp_secret)
        if not totp_code_fn:
            return ""
        remaining = 30 - (time.time() % 30)
        if remaining < 6:
            time.sleep(remaining + 0.3)
        try:
            return str(totp_code_fn() or "").strip()
        except Exception:
            return ""

    def _code_is_current(value):
        v = str(value or "").strip()
        if not v:
            return False
        if totp_secret:
            return v in _recent_totp_codes(totp_secret)
        if totp_code_fn:
            try:
                return v == str(totp_code_fn() or "").strip()
            except Exception:
                return False
        return False

    def _has_totp_source():
        if totp_secret:
            return True
        if not totp_code_fn:
            return False
        try:
            return bool(str(totp_code_fn() or "").strip())
        except Exception:
            return False

    def _click_submit_poll(patterns, tries=14):
        # The submit button often enables only after React processes the
        # filled value; poll, then fall back to a real Enter key press.
        for i in range(tries):
            try:
                r = _click_continue(mk, pid, tid, patterns)
            except Exception:
                r = "none"
            if r != "none":
                return True
            if i == 6 and _press_enter(mk, pid, tid):
                return True
            time.sleep(0.4)
        return False

    while time.time() < deadline:
        url, text, st = _wait_js_state(mk, pid, tid, timeout=15, exc_out=_exc)
        low = text.lower()
        _fatal = _fatal_auth_error(text)
        if _fatal:
            raise ReloginError(f"ChatGPT 登录失败（{email}）：{_fatal}；"
                               "该账号无法自动重登录，请从账号池移除或换号")
        if not url:
            _err = _exc.get("error") or ""
            if any(x in _err for x in ("409", "422", "404", "NOT_RUNNING")):
                raise ReloginError(
                    f"Moltskin 浏览器未运行或页面不可用（{_err}），已暂停。"
                    "重新运行同一命令将重新拉起浏览器后继续。")
            time.sleep(0.5)
            continue
        if url.startswith("chrome-error://"):
            # Dead-connection error page (proxy reset etc.): JS reload is
            # a no-op on chrome-error documents, so recover via the
            # navigate API, and after repeated failures abandon the tab
            # and open a fresh login page.
            _chrome_errs += 1
            if _chrome_errs > 3:
                log("  WARN 页面连接反复失败（chrome-error），重新打开登录页面…")
                tid = mk.new_page(pid, "https://chatgpt.com/")
                last_action = 0.0
                last_url = ""
                manual_key = None
                manual_deadline = None
                _chrome_errs = 0
            else:
                log(f"  WARN 页面连接失败（chrome-error，第{_chrome_errs}次），重新导航…")
                try:
                    mk.call(f"/profiles/{pid}/pages/navigate", "POST",
                            {"url": "https://chatgpt.com/", "target_id": tid,
                             "wait_until": "load", "timeout": 30}, timeout=40)
                except Exception:
                    try:
                        mk.js(pid, tid, "location.reload()")
                    except Exception:
                        pass
            time.sleep(2.0)
            continue
        _chrome_errs = 0
        if "unsupported_country_region_territory" in low or ("not supported" in low and "region" in low):
            raise ReloginError("OpenAI 返回地区不支持（unsupported_country_region_territory）；请检查 Moltskin/Clash 代理。")
        path = str(st.get("path") or "")
        # A stale chatgpt.com tab still shows the account menu / "New chat"
        # while the body says the session expired. Those markers must not be
        # treated as a valid web login: the OAuth page would then bounce to
        # the login form and wait for a manual login.
        _expired = any(x in low for x in (
            "your session has expired", "we couldn", "please log in again to continue"))
        # Positive logged-in marker + stable double-check: the login SPA
        # briefly renders no inputs while navigating email -> password, which
        # previously looked like "already logged in" and abandoned login.
        if (st.get("logged_in") and not _expired and not st.get("email")
                and not st.get("password") and not st.get("code_input")
                and time.time() - last_action > 1.0):
            time.sleep(1.0)
            _url2, _text2, st2 = _wait_js_state(mk, pid, tid, timeout=10, exc_out=_exc)
            if (st2.get("logged_in") and not any(x in _text2.lower() for x in (
                    "your session has expired", "we couldn", "please log in again to continue"))
                    and not st2.get("email") and not st2.get("password")
                    and not st2.get("code_input")):
                log(f"  ChatGPT 已登录: {email}")
                return tid
            continue
        # New-workspace onboarding ("Introduce yourself" name/handle/role
        # form) only appears for an authenticated session that just joined
        # a workspace. Skip it entirely: the OAuth flow below does not need
        # the web profile form completed.
        if "introduce yourself" in low or ("自我介绍" in text and "你的名字" in text):
            log(f"  已进入新工作区欢迎页，跳过资料完善直接继续 OAuth: {email}")
            return tid
        # Page classification. Authenticator MFA pages also say "6-digit
        # code" — phone checks must be explicit before any TOTP logic.
        is_add_phone = (("/add-phone" in url) or ("add your phone number" in low)
                        or ("phone number required" in low))
        is_phone_otp = (("/phone-verification" in url) or ("check your phone" in low)
                        or ("verification code we just sent" in low) or ("sent to +" in low)
                        or ("whatsapp" in low and "verification code" in low))
        is_mfa = (("mfa-challenge" in url) or ("authenticator" in low)
                  or ("authentication app" in low)
                  or ("two-factor" in low and "code" in low))
        need_manual = False
        reason = ""
        mkey = ""
        if is_add_phone:
            need_manual = True
            reason = "手机号验证（填写手机号）"
            mkey = "add-phone:" + path
        elif is_phone_otp:
            need_manual = True
            m = re.search(r"sent to ([+0-9() -]{6,})", text, re.I)
            reason = f"手机短信验证码（{m.group(1).strip() if m else '短信/WhatsApp'}）"
            mkey = "phone-otp:" + path
        elif not is_mfa and st.get("code_input"):
            # Email OTP page (not authenticator, not phone): use the bound
            # mailbox helper when configured, otherwise wait for the user.
            if email_profile_id and _autofill_email_otp(mk, pid, tid, email_profile_id):
                time.sleep(2.0)
                continue
            need_manual = True
            reason = "邮箱验证码"
            mkey = "code:" + path
        elif not is_mfa and any(x in low for x in (
                "verify you are human", "confirm you are human", "captcha", "cloudflare",
                "verify your identity", "security verification")):
            need_manual = True
            reason = "人机/安全验证"
            mkey = "captcha:" + path
        elif is_mfa and not _has_totp_source():
            # No stored TOTP to auto-fill: wait for the user to type the
            # authenticator code in the visible window, then auto-continue.
            need_manual = True
            reason = "2FA 验证码（未配置可用的 TOTP 自动填充）"
            mkey = "mfa:" + path
        if need_manual:
            _auto_phone = (_zaoci.enabled and not _zaoci.acquire_blocked
                           and (mkey.startswith("add-phone")
                                or (mkey.startswith("phone-otp") and _zaoci.order is not None)))
            if (mkey.startswith("add-phone") or mkey.startswith("phone-otp")) and _zaoci.rate_limited(text):
                _zaoci.cancel_current("OpenAI 手机验证限流")
                raise ManualVerificationRequired(
                    "OpenAI 提示手机号验证请求过多（You've made too many phone verification requests），"
                    "已取消当前号码并停止自动接码；请冷却一段时间后重新运行同一命令继续（页面已保留，勿连续重试）。")
            if manual_key != mkey or manual_deadline is None:
                manual_key = mkey
                manual_deadline = time.time() + manual_timeout
                deadline = max(deadline, manual_deadline)
                if _auto_phone:
                    log(f"  📱 {reason}：zaoci 自动接码中，无需手动操作"
                        f"（最多等待 {manual_timeout}s，页面会保留）。")
                else:
                    log(f"  ⚠ 需要你在 Moltskin 浏览器窗口完成：{reason}。"
                        f"完成后脚本会自动继续（最多等待 {manual_timeout}s）。")
            if time.time() > manual_deadline:
                if _auto_phone:
                    raise ManualVerificationRequired(
                        f"等待 zaoci 自动接码超时（{manual_timeout}s），已在 Moltskin 窗口中保留页面。"
                        "可重新运行同一命令重试，或在窗口中手动完成验证。")
                raise ManualVerificationRequired(
                    f"等待人工完成「{reason}」超时（{manual_timeout}s），已在 Moltskin 窗口中保留页面。"
                    "完成后重新运行同一命令即可继续。")
            if mkey.startswith("add-phone"):
                _tel = str(st.get("tel_val") or "").strip()
                if _zaoci.enabled:
                    try:
                        _zaoci.handle_add_phone(mk, pid, tid, _tel, text)
                        if _zaoci.consume_extension():
                            manual_deadline = time.time() + manual_timeout
                            deadline = max(deadline, manual_deadline)
                    except Exception as e:
                        log(f"  WARN zaoci 自动接码失败（本轮回退人工等待）: {e}")
                _junk = _digits_only(email)
                if _tel and _junk and _tel == _junk and _digits_only(_tel) != _digits_only(_zaoci.national):
                    log("  WARN 检测到手机号输入框被自动写入邮箱数字（Moltskin 自动填充），"
                        "已清空，请手动填写手机号")
                    try:
                        _fill_input(mk, pid, tid, "input[type=tel]", "")
                    except Exception:
                        pass
                elif (_zaoci.order and _digits_only(_tel) == _digits_only(_zaoci.national)
                        and _tel != last_manual_clicked):
                    last_manual_clicked = _tel
                    try:
                        _clicked = _click_continue(mk, pid, tid)
                        log(f"  zaoci 号码已填，自动点击继续: {_clicked!r}")
                    except Exception as e:
                        log(f"  WARN 自动点击继续失败（下一轮重试）: {e}")
                        last_manual_clicked = ""
            elif mkey.startswith("phone-otp"):
                _cv = str(st.get("code_val") or "").strip()
                if _zaoci.enabled:
                    try:
                        _zaoci.handle_phone_otp(mk, pid, tid, _cv, text)
                        if _zaoci.consume_extension():
                            manual_deadline = time.time() + manual_timeout
                            deadline = max(deadline, manual_deadline)
                    except Exception as e:
                        log(f"  WARN zaoci 自动接码失败（本轮回退人工等待）: {e}")
                if len(_cv) >= 6 and _is_totp_like(mk, pid, totp_secret, _cv, totp_cache):
                    if _zaoci.awaiting_code:
                        log("  WARN 短信框误填 2FA 动态码，已清空（等待 zaoci 短信验证码）")
                    else:
                        log("  WARN 检测到短信验证码框被自动填入 2FA 动态码（Moltskin 自动填充），"
                            "已清空，请手动输入短信验证码")
                    try:
                        _fill_input(mk, pid, tid, CODE_INPUT_SEL, "")
                    except Exception:
                        pass
                    last_manual_clicked = ""
                elif len(_cv) >= 6 and _cv != last_manual_clicked and not _zaoci.awaiting_code:
                    # User typed the SMS code: click Continue/Verify for them.
                    last_manual_clicked = _cv
                    try:
                        _clicked = _click_continue(mk, pid, tid)
                        log(f"  检测到短信验证码已输入，自动点击继续: {_clicked!r}")
                    except Exception as e:
                        log(f"  WARN 自动点击继续失败（下一轮重试）: {e}")
                        last_manual_clicked = ""
            elif mkey.startswith("mfa:"):
                _cv = str(st.get("code_val") or "").strip()
                if len(_cv) >= 6 and _cv != last_manual_clicked:
                    # User typed the authenticator code manually (no stored
                    # TOTP source): click Continue for them.
                    last_manual_clicked = _cv
                    try:
                        _clicked = _click_continue(mk, pid, tid)
                        log(f"  检测到 2FA 验证码已输入，自动点击继续: {_clicked!r}")
                    except Exception as e:
                        log(f"  WARN 自动点击继续失败（下一轮重试）: {e}")
                        last_manual_clicked = ""
            time.sleep(0.8)
            continue
        manual_key = None
        manual_deadline = None
        # Auth backend error page ("Oops, something went wrong" /
        # "Operation timed out" with a Retry button): click Retry and
        # resume instead of polling a dead page until the deadline.
        if (("something went wrong" in low or "operation timed out" in low
                or "session ended" in low or "sign-in session is no longer valid" in low
                or "出错了" in text or "出了点问题" in text)
                and (time.time() - last_action >= 2.0 or url != last_url)):
            try:
                _rc = _click_continue(mk, pid, tid, "^重试$|^Retry$|^Try again$|^再试一次$",
                                       include_links=True)
            except Exception:
                _rc = "none"
            if _rc != "none":
                log(f"  检测到登录错误页，自动点击重试: {_rc!r}")
                deadline = max(deadline, time.time() + 120)
                last_action = time.time()
                last_url = url
                time.sleep(1.5)
                continue
        # Workspace picker during the web-login finalizer (multi-workspace
        # accounts): select via the shared picker logic (expected id first,
        # Team label preferred otherwise) instead of stalling on it.
        if ("/workspace" in url or "choose a workspace" in low
                or "选择一个工作空间" in text or "选择工作空间" in text):
            if time.time() - last_action >= 2.0 or url != last_url:
                try:
                    _sel = _select_workspace_and_continue(
                        mk, pid, tid, expected_workspace, "")
                except Exception:
                    _sel = None
                if _sel:
                    log(f"  已选择工作区: {_sel.get('label') or _sel.get('value')}")
                    deadline = max(deadline, time.time() + 120)
                    last_action = time.time()
                    last_url = url
                    time.sleep(1.5)
                    continue
        # New-workspace onboarding ("You've been added to a new workspace"):
        # click Get started; the Introduce-yourself form that follows is a
        # manual step (classified below) because it asks for the user's
        # own name/handle/role.
        if "/onboarding" in url and (time.time() - last_action >= 2.0 or url != last_url):
            try:
                _gs = _click_continue(mk, pid, tid, "^Get started$|^开始使用$|^开始设置$|^进入$|^不复制，继续$|^不复制,继续$")
            except Exception:
                _gs = "none"
            if _gs != "none":
                log(f"  已进入新工作区，自动点击 {_gs!r}")
                deadline = max(deadline, time.time() + 120)
                last_action = time.time()
                last_url = url
                time.sleep(1.5)
                continue
        # Throttle repeat clicks on the same URL while SPA navigates/verifies.
        if time.time() - last_action < 2.0 and url == last_url:
            time.sleep(0.4)
            continue
        acted = False
        try:
            if ("wrong password" in low or "密码错误" in text
                    or ("incorrect" in low and st.get("password"))):
                raise ReloginError(f"ChatGPT 登录失败（密码错误）: {text[:200]}")
            elif is_mfa and any(x in low for x in (
                    "invalid code", "incorrect", "wrong code",
                    "code expired", "expired code",
                    "verification failed", "invalid verification")):
                # A rejected TOTP is often just a 30s-window boundary
                # miss: clear, refill with the fresh code, resubmit.
                # Only give up after repeated rejections. The error banner
                # can linger after a submit, so don't count the same
                # submitted code twice within a few seconds.
                if ((st.get("code_val") or "") == last_submitted_code
                        and last_submitted_code
                        and time.time() - last_submit_ts < 5):
                    log("  验证码错误提示仍在（等待服务器确认本次提交）")
                else:
                    invalid_attempts += 1
                    if invalid_attempts > 3:
                        raise ReloginError(f"ChatGPT 登录失败（验证码错误，已重试3次）: {text[:200]}")
                    log(f"  WARN 验证码被拒绝（第{invalid_attempts}次），重新获取并输入新验证码后再次提交")
                    _fill_input(mk, pid, tid, CODE_INPUT_SEL, "")
                    time.sleep(0.25)
                    _nc = _fresh_code()
                    if not _nc:
                        raise ManualVerificationRequired(
                            "2FA 验证码被拒绝且无可用 TOTP 来源，已在 Moltskin 窗口中保留页面。"
                            "请手动输入验证码并点继续，完成后重新运行同一命令即可继续。")
                    _fill_input(mk, pid, tid, CODE_INPUT_SEL, _nc)
                    time.sleep(0.25)
                    _click_submit_poll(_CODE_BTN)
                    last_submitted_code = _nc
                    last_submit_ts = time.time()
                    acted = True
            elif st.get("password"):
                _fill_input(mk, pid, tid, _PASS_SEL, password)
                time.sleep(0.3)
                _click_submit_poll(_PASS_BTN)
                acted = True
            elif st.get("email"):
                _fill_input(mk, pid, tid, _EMAIL_SEL, email)
                time.sleep(0.3)
                _click_submit_poll(_EMAIL_BTN)
                acted = True
            elif is_mfa:
                if st.get("code_input"):
                    _code_now = str(st.get("code_val") or "").strip()
                    if not _code_is_current(_code_now):
                        _code_now = _fresh_code()
                        if not _code_now:
                            time.sleep(0.4)
                            continue
                        _fill_input(mk, pid, tid, CODE_INPUT_SEL, _code_now)
                        time.sleep(0.3)
                    _click_submit_poll(_CODE_BTN)
                    last_submitted_code = _code_now
                    last_submit_ts = time.time()
                    acted = True
                else:
                    time.sleep(0.4)
                    continue
            elif st.get("login_btn"):
                clicked = _click_continue(mk, pid, tid, "^Log in$|^登录$|^Sign in$")
                if clicked != "none":
                    acted = True
                    # The landing-page Log in button may open the auth flow
                    # in a NEW tab instead of navigating this one; adopt
                    # that tab so the loop drives the real login page.
                    try:
                        for _pg in mk.list_pages(pid):
                            _pt = _pg.get("target_id") or ""
                            if not _pt or _pt == tid or _pt in _seen_pages:
                                continue
                            _pu, _ptx = _page_state(mk, pid, _pt)
                            if _pu.startswith("chrome-error://"):
                                continue
                            if ("auth.openai.com/log-in" in _pu or "/oauth/authorize" in _pu
                                    or _pu.startswith("https://chatgpt.com/auth")):
                                tid = _pt
                                _seen_pages.add(_pt)
                                log("  复用新打开的登录页面继续登录")
                                break
                    except Exception:
                        pass
                else:
                    time.sleep(0.4)
            else:
                # Try a "use password" link if shown, otherwise wait for SPA navigation.
                clicked = mk.js(pid, tid, ("""(()=>{""" + _VIS_JS + """
                  const bs=[...document.querySelectorAll('a,button')].filter(isVis);
                  const b=bs.find(x=>/password|密码/i.test((x.innerText||'').trim()));
                  if(b){b.click();return 'ok';}return 'none';})()"""))
                if clicked == "ok":
                    acted = True
        except ReloginError as e:
            # Transient evaluate failures while the SPA navigates (context
            # destroyed / target busy) must not abort the whole login:
            # log and let the next poll retry the state machine.
            if any(x in str(e) for x in ("422", "409", "404", "EVALUATE_ERROR", "Execution context")):
                log(f"  WARN 登录动作瞬态失败，将重试下一轮: {e}")
                acted = False
            else:
                raise
        if acted:
            last_action = time.time()
            last_url = url
        time.sleep(0.5)
    raise ManualVerificationRequired(
        "登录流程需要人工处理（手机验证码/人机验证/邮箱验证码），已在 Moltskin 窗口中保留页面。完成后重新运行同一命令即可继续。")


def _profile_totp_provider(mk, pid):
    """Callable returning the profile's current TOTP code (short-cached),
    for login_chatgpt_web when no plaintext secret is available."""
    cache = {}

    def _provider():
        now = time.time()
        if cache.get("code") and now - float(cache.get("at") or 0) < 2.5:
            return cache["code"]
        data = mk.get_profile_totp(pid) or {}
        code = str(data.get("code") or "").strip()
        cache.update(code=code, at=now)
        return code

    return _provider


def ensure_chatgpt_web_login(mk, pid, email, manual_timeout=600, email_profile_id=None,
                             expected_workspace=""):
    """Make sure the Moltskin profile is logged in to ChatGPT *web*.

    Re-login's OAuth authorize page assumes an existing ChatGPT session;
    when it has expired the page lands on the login form. This drives the
    same email -> password -> TOTP -> Continue flow as --add, using the
    password/TOTP Moltskin has stored for the profile (the secret itself
    never leaves Moltskin; only generated codes are fetched). Already
    logged-in profiles return almost immediately. Returns the login tab
    id, or None when no password is stored (the OAuth driver then decides:
    proceed if the session is actually valid, otherwise pause on the
    login page for a manual login). Phone/email/CAPTCHA steps wait for
    the user in the visible window (manual_timeout) and then resume.
    """
    try:
        password = mk.get_stored_password(pid)
    except Exception:
        password = ""
    if not password:
        log("  ⊘ Moltskin 配置未保存密码，跳过 ChatGPT 网页自动登录"
            "（若该配置的浏览器会话已失效，授权页将停在登录页，请在窗口中手动登录一次）")
        return None
    log("  检查 ChatGPT 网页登录状态：会话失效时自动输入已存密码与 2FA 并继续…")
    return login_chatgpt_web(mk, pid, email, password, "", manual_timeout=manual_timeout,
                             email_profile_id=email_profile_id,
                             totp_code_fn=_profile_totp_provider(mk, pid),
                             expected_workspace=expected_workspace)


def _pick_preferred_workspace(accounts):
    """Choose the workspace an OAuth login should target from an
    accounts/check listing ({id, plan, deactivated} dicts): prefer an
    active Team/Business workspace, then any other active paid plan;
    deactivated and free/guest workspaces are never preferred."""
    def _rank(a):
        if not isinstance(a, dict) or not a.get("id"):
            return -1
        if a.get("deactivated") or a.get("is_deactivated"):
            return -1
        plan = str(a.get("plan") or "").strip().lower()
        if not plan or plan in ("free", "guest"):
            return -1
        if any(k in plan for k in ("team", "business", "enterprise", "prolite")):
            return 0
        if plan in ("plus", "pro"):
            return 1
        return 2

    best, best_rank = "", 99
    for a in accounts or []:
        r = _rank(a)
        if 0 <= r < best_rank:
            best, best_rank = str(a.get("id")), r
    return best


def discover_preferred_workspace(mk, pid, tid):
    """Enumerate the logged-in account's workspaces via the ChatGPT web
    accounts/check API (session access token) and return the preferred
    OAuth target workspace id, or "" when only free/deactivated ones exist."""
    expr = (
        "(async () => {"
        "const s = await (await fetch('/api/auth/session')).json().catch(() => ({}));"
        "const r = await fetch('/backend-api/accounts/check/v4-2023-04-27', "
        "{headers: {'Accept': 'application/json', 'Authorization': 'Bearer ' + (s.accessToken || '')}});"
        "const d = await r.json().catch(() => ({}));"
        "const accs = d.accounts || {};"
        "return JSON.stringify(Object.values(accs).map(v => { const a = v.account || {};"
        "return {id: a.account_id || '', plan: a.plan_type || '', deactivated: !!a.is_deactivated}; }));})()"
    )
    try:
        raw = mk.js(pid, tid, expr)
        accounts = json.loads(raw or "[]")
    except Exception as e:
        log(f"  WARN 工作区枚举失败（继续默认授权）: {e}")
        return ""
    ws = _pick_preferred_workspace(accounts if isinstance(accounts, list) else [])
    if ws:
        log(f"  发现可用 Team/付费工作区 {ws[:8]}…，OAuth 将登录该工作区")
    return ws


def logout_chatgpt_web(mk, pid, email):
    """Sign the Moltskin profile out of ChatGPT *web* (profile menu ->
    Log out, plus the confirmation dialog when shown) and verify the
    page no longer reports a logged-in session. Returns True when the
    profile is logged out (including when it already was); raises
    ReloginError otherwise so callers can fall back / abort."""
    tid = mk.new_page(pid, "https://chatgpt.com/")
    _PROFILE_CLICK = ("(()=>{" + _VIS_JS + """
      const bs=[...document.querySelectorAll('button,[role=button],a')].filter(isVis);
      const b=bs.find(x=>x.getAttribute('data-testid')==='accounts-profile-button'
        ||/profile|account menu|个人资料|账户|账号菜单/i.test(x.getAttribute('aria-label')||''));
      if(!b)return 'none';b.click();return 'ok';})()""")
    _LOGOUT_CLICK = ("(()=>{" + _VIS_JS + """
      const norm=s=>(s||'').replace(/\\s+/g,' ').trim();
      const els=[...document.querySelectorAll('button,a,[role=menuitem],[role=button]')].filter(isVis);
      const b=els.find(x=>/^(log out|sign out|退出登录|登出)$/i.test(norm(x.innerText||''))
        ||/^(log out|sign out)$/i.test(norm(x.getAttribute('aria-label')||'')));
      if(!b)return 'none';b.click();return norm(b.innerText||b.getAttribute('aria-label')||'ok');})()""")
    try:
        _exc = {}
        url, _text, st = _wait_js_state(mk, pid, tid, timeout=20, exc_out=_exc)
        if not st:
            raise ReloginError(
                f"Moltskin 配置 {email} 的 ChatGPT 页面不可读（{_exc.get('error') or 'timeout'}），"
                "无法退出网页登录")
        if not st.get("logged_in"):
            if (st.get("login_btn") or st.get("email") or st.get("password")
                    or "log-in" in url or "/auth/" in url):
                log(f"  ChatGPT 网页已登出: {email}")
                return True
            raise ReloginError(
                f"Moltskin 配置 {email} 的 ChatGPT 页面状态未知（url={url or '-'}），"
                "无法确认退出登录")
        for _attempt in range(4):
            r = mk.js(pid, tid, _LOGOUT_CLICK)
            if r == "none":
                # Menu not open yet: open the profile menu, then retry.
                if mk.js(pid, tid, _PROFILE_CLICK) != "ok":
                    break
                time.sleep(1.2)
                continue
            time.sleep(2.0)
            _url2, _text2, st2 = _wait_js_state(mk, pid, tid, timeout=15, exc_out=_exc)
            if st2 and not st2.get("logged_in"):
                log(f"  ChatGPT 网页已退出登录: {email}")
                return True
        raise ReloginError(
            f"Moltskin 配置 {email} 的 ChatGPT 网页退出未生效（仍显示已登录）")
    finally:
        try:
            mk.close_page(pid, tid)
        except Exception:
            pass


def _stop_gui_for_write():
    gui_pids = _gui_pids()
    if not gui_pids:
        return False
    for pid in gui_pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
    deadline = time.time() + 8
    while time.time() < deadline and _gui_pids():
        time.sleep(0.25)
    for pid in _gui_pids():
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
    time.sleep(0.3)
    return True


def _start_gui():
    try:
        subprocess.Popen(["/usr/bin/cc-switch"], stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
    except OSError as e:
        log(f"  WARN 重启 CC Switch GUI 失败: {e}")


def _wait_provider_card(account_id, timeout=40):
    cc_db = DEFAULT_CC_DB
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            con = sqlite3.connect(f"file:{cc_db}?mode=ro", uri=True)
            rows = con.execute(
                "SELECT id, name, meta FROM providers WHERE app_type='codex' AND category='official'").fetchall()
            con.close()
        except Exception:
            rows = []
        for cid, name, meta_raw in rows:
            try:
                meta = json.loads(meta_raw or "{}")
            except Exception:
                continue
            if (meta.get("authBinding") or {}).get("accountId") == account_id:
                return cid, name, meta
        time.sleep(0.5)
    return None


def _fix_card_provider_type(card_id):
    """CC Switch 4.0.54 auto-created cards omit meta.providerType, which makes
    `cc-switch provider quota` return not_available. Add it while GUI is stopped."""
    db_path = DEFAULT_CC_DB
    con = sqlite3.connect(str(db_path), timeout=15)
    try:
        row = con.execute("SELECT meta FROM providers WHERE id=? AND app_type='codex'", (card_id,)).fetchone()
        if not row:
            return False
        meta = json.loads(row[0] or "{}")
        if meta.get("providerType") == "codex_oauth":
            return False
        meta["providerType"] = "codex_oauth"
        meta.setdefault("endpointAutoSelect", True)
        con.execute("UPDATE providers SET meta=? WHERE id=? AND app_type='codex'",
                    (json.dumps(meta, ensure_ascii=False, separators=(",", ":")), card_id))
        con.commit()
        return True
    finally:
        con.close()


def _provider_card_id(account_id):
    return "codex-official-acct-" + hashlib.sha256(str(account_id).encode("utf-8")).hexdigest()[:16]


def _backup_cc_db(cc_db, backup_dir, ts, label="add-card"):
    """Consistent SQLite backup of the CC Switch DB before schema-row edits."""
    cc_db = Path(cc_db)
    if not cc_db.is_file():
        return None
    backup_dir = Path(backup_dir)
    backup_dir.mkdir(parents=True, exist_ok=True)
    dest = backup_dir / f"cc-switch.pre-{label}-{ts}.db"
    src = sqlite3.connect(f"file:{cc_db}?mode=ro", uri=True)
    dst = sqlite3.connect(str(dest))
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    return dest


def _insert_provider_card(cc_db, account_id, email):
    """Create (or repair) the official provider card bound to an OAuth account.

    CC Switch 4.0.56 no longer auto-creates the managed-account card when the
    account is written straight into codex_oauth_auth.json, so the card must
    exist in the providers table for the card to show up in CC Switch / quota
    tools.  Uses the same id/meta shape as CC Switch's own managed cards
    (sha256(account_id)[:16]); repairs a missing meta.providerType on an
    existing card.  Caller must stop the GUI and hold the mutation locks.
    Returns (card_id, created, fixed_card_ids).
    """
    cc_db = Path(cc_db)
    if not cc_db.is_file():
        return None, False, []
    con = sqlite3.connect(str(cc_db), timeout=15)
    fixed = []
    try:
        rows = con.execute(
            "SELECT id, meta FROM providers WHERE app_type='codex' AND category='official'").fetchall()
        for cid, meta_raw in rows:
            try:
                meta = json.loads(meta_raw or "{}")
            except Exception:
                continue
            if (meta.get("authBinding") or {}).get("accountId") != account_id:
                continue
            if meta.get("providerType") != "codex_oauth":
                meta["providerType"] = "codex_oauth"
                meta.setdefault("endpointAutoSelect", True)
                meta.setdefault("commonConfigEnabled", True)
                con.execute(
                    "UPDATE providers SET meta=? WHERE id=? AND app_type='codex'",
                    (json.dumps(meta, ensure_ascii=False, separators=(",", ":")), cid))
                con.commit()
                fixed.append(cid)
            return cid, False, fixed
        cid = _provider_card_id(account_id)
        if con.execute("SELECT 1 FROM providers WHERE id=? AND app_type='codex'",
                       (cid,)).fetchone():
            cid = f"{cid}-{uuid.uuid4().hex[:6]}"
        max_sort = con.execute(
            "SELECT MAX(sort_index) FROM providers WHERE app_type='codex'").fetchone()[0]
        sort_index = (int(max_sort) + 1) if max_sort is not None else 0
        meta = {
            "commonConfigEnabled": True,
            "authBinding": {
                "source": "managed_account", "authProvider": "codex_oauth",
                "accountId": account_id,
            },
            "providerType": "codex_oauth",
            "endpointAutoSelect": True,
        }
        con.execute(
            "INSERT INTO providers (id, app_type, name, settings_config, website_url, category, "
            "created_at, sort_index, notes, icon, icon_color, meta, is_current, in_failover_queue, "
            "cost_multiplier, limit_daily_usd, limit_monthly_usd, provider_type) "
            "VALUES (?, 'codex', ?, ?, 'https://chatgpt.com/codex', 'official', ?, ?, NULL, "
            "'openai', '#00A67E', ?, 0, 0, '1.0', NULL, NULL, NULL)",
            (cid, f"OpenAI Official ({email})", '{"auth":{},"config":""}',
             int(time.time() * 1000), sort_index,
             json.dumps(meta, ensure_ascii=False, separators=(",", ":"))))
        con.commit()
        return cid, True, fixed
    finally:
        con.close()


def ensure_provider_cards(args, only_emails=None):
    """Create missing official provider cards for orphan OAuth accounts."""
    oauth_path = Path(args.oauth_store)
    cc_db = Path(args.cc_db)
    accounts = load_oauth_store(oauth_path)
    missing = []
    for aid, acct in accounts.items():
        email = account_meta(acct)["email"].strip()
        if not email:
            continue
        if only_emails is not None and email.lower() not in only_emails:
            continue
        if not _provider_cards_for_account(cc_db, aid):
            missing.append((aid, email))
    if not missing:
        log("所有 OAuth 账号均已有官方卡片。")
        return 0
    log(f"发现 {len(missing)} 个缺少官方卡片的 OAuth 账号：")
    for aid, email in missing:
        log(f"  - {email} ({aid})")
    if not cc_db.is_file():
        raise ReloginError(f"找不到 CC Switch 数据库: {cc_db}")
    is_real = oauth_path.resolve() == DEFAULT_OAUTH.resolve()
    gui_was = _stop_gui_for_write() if is_real else False
    quota_lock = (Path.home() / ".local/state/codex-auto-switch/quota.lock"
                  if is_real else oauth_path.with_suffix(".quota.lock"))
    state_lock = oauth_path.parent / "state-mutation.lock"
    results = []
    try:
        with FileLock(quota_lock), FileLock(state_lock):
            if is_real and _gui_pids():
                raise ReloginError("CC Switch GUI 未能关闭，已取消写入")
            ts = time.strftime("%Y%m%d-%H%M%S")
            _backup_cc_db(cc_db, oauth_path.parent / "backups", ts, "ensure-cards")
            for aid, email in missing:
                cid, created, _fixed = _insert_provider_card(cc_db, aid, email)
                results.append((aid, email, cid, created))
    finally:
        if is_real and (gui_was or _gui_pids()):
            _start_gui()
    for aid, email, cid, created in results:
        log(f"  ✓ {'已补建' if created else '已有'}官方卡片: {email} ({cid})")
    return 0


def commit_new_account(args, email, tokens):
    oauth_path = Path(args.oauth_store)
    cc_db = Path(args.cc_db)
    claims = _claims(tokens["id_token"])
    auth = claims.get("https://api.openai.com/auth") or {}
    got_email = (claims.get("email") or "").strip()
    ws = auth.get("chatgpt_account_id") or ""
    plan = auth.get("chatgpt_plan_type") or ""
    if not got_email or got_email.lower() != email.lower():
        raise ReloginError(f"登录账号 {got_email or '?'} 与目标邮箱 {email} 不一致")
    accounts = load_oauth_store(oauth_path)
    sub = claims.get("sub")
    existing_id = None
    for aid, a in accounts.items():
        c = _claims(a.get("id_token") or "")
        if (a.get("email") or c.get("email") or "").strip().lower() == email.lower():
            existing_id = aid
            break
        if sub and c.get("sub") == sub:
            raise ReloginError(f"同一 ChatGPT 用户已绑定到账号 {aid}")
    is_real = oauth_path.resolve() == DEFAULT_OAUTH.resolve()
    if existing_id:
        cards = _provider_cards_for_account(cc_db, existing_id) if cc_db.is_file() else []
        if cards:
            raise ReloginError(f"账号已存在: {existing_id}（如需修复请用 --account 重新登录）")
        log(f"  OAuth 存储已有账号 {existing_id} 但缺少官方卡片，复用该账号并补建卡片")
    new_id = existing_id or str(uuid.uuid4())
    now_s, now_ms = int(time.time()), int(time.time() * 1000)
    rec = {
        "account_id": new_id, "chatgpt_account_id": ws, "email": got_email,
        "refresh_token": tokens["refresh_token"], "authenticated_at": now_s,
        "id_token": tokens["id_token"], "token_updated_at_ms": now_ms,
    }
    gui_was = _stop_gui_for_write() if is_real else False
    quota_lock = (Path.home() / ".local/state/codex-auto-switch/quota.lock"
                  if is_real else oauth_path.with_suffix(".quota.lock"))
    state_lock = oauth_path.parent / "state-mutation.lock"
    card_result = None
    try:
        with FileLock(quota_lock), FileLock(state_lock):
            if is_real and _gui_pids():
                raise ReloginError("CC Switch GUI 未能关闭，已取消写入")
            store = json.loads(oauth_path.read_text(encoding="utf-8"))
            store_accounts = store.setdefault("accounts", {})
            if existing_id:
                base = store_accounts.get(existing_id)
                if isinstance(base, dict):
                    merged = dict(base)
                    merged.update(rec)
                    rec = merged
            else:
                for aid2, a2 in store_accounts.items():
                    c2 = _claims(a2.get("id_token") or "")
                    if (a2.get("email") or c2.get("email") or "").strip().lower() == email.lower():
                        raise ReloginError(f"账号已存在: {aid2}（如需修复请用 --account 重新登录）")
                    if sub and c2.get("sub") == sub:
                        raise ReloginError(f"同一 ChatGPT 用户已绑定到账号 {aid2}")
            backup_dir = oauth_path.parent / "backups"
            backup_dir.mkdir(parents=True, exist_ok=True)
            ts = time.strftime("%Y%m%d-%H%M%S")
            backup = backup_dir / f"codex_oauth_auth.pre-add-{ts}.json"
            backup.write_text(oauth_path.read_text(encoding="utf-8"), encoding="utf-8")
            try:
                os.chmod(backup, 0o600)
            except OSError:
                pass
            store_accounts[new_id] = rec
            store["version"] = store.get("version") or 2
            store["accounts"] = store_accounts
            tmp = oauth_path.with_suffix(".json.add.tmp")
            tmp.write_text(json.dumps(store, ensure_ascii=False, indent=2), encoding="utf-8")
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, oauth_path)
            if cc_db.is_file():
                cards = _provider_cards_for_account(cc_db, new_id)
                if not cards:
                    _backup_cc_db(cc_db, backup_dir, ts, "add-card")
                cid, card_created, fixed_cards = _insert_provider_card(cc_db, new_id, got_email)
                card_result = (cid, card_created, fixed_cards)
    finally:
        if is_real and (gui_was or _gui_pids()):
            _start_gui()
    log(f"  已写入 CC Switch OAuth 存储: {new_id} ({got_email}, {plan or '-'}, workspace={ws[:8]})")
    if card_result:
        cid, card_created, fixed_cards = card_result
        if card_created:
            log(f"  ✓ 已创建官方卡片: OpenAI Official ({got_email}) ({cid})")
        else:
            log(f"  官方卡片已存在: {cid}")
        for fcid in fixed_cards:
            log(f"  已修正卡片 {fcid} 的 providerType=codex_oauth")
    _invalidate_quota_cache()
    return new_id, ws, plan


def _provider_cards_for_account(cc_db, account_id):
    """Official provider cards bound to an OAuth account (read-only)."""
    out = []
    try:
        con = sqlite3.connect(f"file:{cc_db}?mode=ro", uri=True)
        try:
            rows = con.execute(
                "SELECT id, name, is_current, meta FROM providers "
                "WHERE app_type='codex' AND category='official'").fetchall()
        finally:
            con.close()
    except Exception:
        return out
    for cid, name, is_current, meta_raw in rows:
        try:
            meta = json.loads(meta_raw or "{}")
        except Exception:
            continue
        if (meta.get("authBinding") or {}).get("accountId") == account_id:
            out.append((cid, name, bool(is_current)))
    return out


def delete_account_flow(args, selector):
    """Delete one CC Switch OAuth account + its official provider cards.

    Explicit, user-confirmed only (TUI `x` key). Same safety pattern as
    commit_new_account: stop GUI, quota+state locks, backups, atomic store
    write, then restart GUI. The Moltskin browser profile is kept.
    """
    oauth_path = Path(args.oauth_store)
    cc_db = Path(args.cc_db)
    aid, meta, _ = find_account(oauth_path, selector)
    email = (meta.get("email") or "").strip()
    log(f"== 删除账号 {email} ==")
    is_real = oauth_path.resolve() == DEFAULT_OAUTH.resolve()
    cards = _provider_cards_for_account(cc_db, aid) if is_real or cc_db.exists() else []
    if any(is_current for _cid, _name, is_current in cards):
        raise ReloginError("该账号的官方卡片正在使用中，请先切换到其他账号后再删除")
    log(f"  OAuth 账号 {aid[:8]}，绑定官方卡片 {len(cards)} 张")
    gui_was = _stop_gui_for_write() if is_real else False
    quota_lock = (Path.home() / ".local/state/codex-auto-switch/quota.lock"
                  if is_real else oauth_path.with_suffix(".quota.lock"))
    state_lock = oauth_path.parent / "state-mutation.lock"
    deleted_cards = 0
    try:
        with FileLock(quota_lock), FileLock(state_lock):
            store = json.loads(oauth_path.read_text(encoding="utf-8"))
            accounts = store.get("accounts") or {}
            if aid not in accounts:
                raise ReloginError("写入前 OAuth 存储中已不存在该账号，已取消删除")
            if is_real and _gui_pids():
                raise ReloginError("CC Switch GUI 未能关闭，已取消删除")
            backup_dir = oauth_path.parent / "backups"
            backup_dir.mkdir(parents=True, exist_ok=True)
            ts = time.strftime("%Y%m%d-%H%M%S")
            backup = backup_dir / f"codex_oauth_auth.pre-delete-{ts}.json"
            backup.write_text(oauth_path.read_text(encoding="utf-8"), encoding="utf-8")
            try:
                os.chmod(backup, 0o600)
            except OSError:
                pass
            if cc_db.is_file():
                db_backup = backup_dir / f"cc-switch.pre-delete-{ts}.db"
                src = sqlite3.connect(f"file:{cc_db}?mode=ro", uri=True)
                dst = sqlite3.connect(str(db_backup))
                try:
                    src.backup(dst)
                finally:
                    dst.close(); src.close()
            del accounts[aid]
            if store.get("default_account_id") == aid:
                remaining = list(accounts)
                if remaining:
                    store["default_account_id"] = remaining[0]
                else:
                    store.pop("default_account_id", None)
            store["accounts"] = accounts
            tmp = oauth_path.with_suffix(".json.delete.tmp")
            tmp.write_text(json.dumps(store, ensure_ascii=False, indent=2), encoding="utf-8")
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, oauth_path)
            # Delete bound official cards (and their endpoints/health rows).
            if cc_db.is_file() and cards:
                con = sqlite3.connect(str(cc_db), timeout=15)
                try:
                    for cid, _name, _cur in cards:
                        con.execute(
                            "DELETE FROM provider_endpoints WHERE provider_id=? AND app_type='codex'", (cid,))
                        con.execute(
                            "DELETE FROM provider_health WHERE provider_id=? AND app_type='codex'", (cid,))
                        deleted_cards += con.execute(
                            "DELETE FROM providers WHERE id=? AND app_type='codex'", (cid,)).rowcount
                    con.commit()
                finally:
                    con.close()
    finally:
        if is_real and (gui_was or _gui_pids()):
            _start_gui()
    if aid in load_oauth_store(oauth_path):
        raise ReloginError("删除后校验失败：OAuth 存储中仍有该账号")
    log(f"  ✓ 已删除账号 {email}（官方卡片 {deleted_cards} 张；Moltskin 配置保留）")
    return aid


def _moltskin_web_signout(args, email, profile_id=None, via="CC Switch"):
    """Sign the account out of its Moltskin ChatGPT web profile (best effort
    when no profile exists). Returns the Moltskin profile id or None."""
    mk = Moltskin(args.moltskin_data)
    mk._discover()
    mk.ensure_service()
    pid, prof_name = None, ""
    if profile_id:
        try:
            prof = mk.get_profile(profile_id)
            prof_name = str(prof.get("name") or "")
            pid = profile_id
        except Exception:
            pid = None
    if not pid:
        pid, prof_name = mk.find_profile_optional(email)
    if pid:
        log(f"  Moltskin 配置: {prof_name} ({pid})，退出 ChatGPT 网页登录…")
        started = mk.ensure_profile(pid)
        try:
            logout_chatgpt_web(mk, pid, email)
        except ReloginError:
            if not started:
                raise
            # Fallback for a profile we launched: stop it and clear
            # its cookies so no web session remains in the profile.
            mk.stop_profile(pid)
            started = False
            try:
                mk.call(f"/profiles/{pid}/cookies", "DELETE", timeout=30)
            except Exception as ce:
                raise ReloginError(f"网页退出登录失败且清 cookies 失败: {ce}")
            log("  网页 Log out 未生效，已回退清空该配置 cookies")
        finally:
            if started:
                mk.stop_profile(pid)
        return pid
    log(f"  ⊘ Moltskin 中没有 {email} 的同名配置，跳过网页退出（仅退出 {via} 登录）")
    return None


def _slot_active_id():
    try:
        idx = json.loads((_slots_root() / "slots.json").read_text(encoding="utf-8"))
        return idx.get("active_slot")
    except Exception:
        return None


def _slot_for_selector(selector):
    """Match a slot by id / account email / label / account_id."""
    sel = str(selector or "").strip().lower()
    if not sel:
        return None
    try:
        idx = json.loads((_slots_root() / "slots.json").read_text(encoding="utf-8"))
        ids = list(idx.get("slots") or [])
    except Exception:
        ids = [p.name for p in _slots_root().glob("slot-*") if p.is_dir()]
    matches = []
    for sid in ids:
        try:
            meta = _slot_load_meta(sid)
        except ReloginError:
            continue
        if sel == str(sid).lower():
            return sid, meta
        fields = (meta.get("account_email"), meta.get("label"), meta.get("account_id"))
        if any(str(f or "").strip().lower() == sel for f in fields):
            matches.append((sid, meta))
    return matches[0] if len(matches) == 1 else None


def _slot_revoke_proxy(meta):
    """Outbound proxy for the revoke request, mirroring the slot proxy policy
    (shared -> slot_shared_proxy_url, slot_gateway -> local gateway, direct ->
    no proxy)."""
    mode = str((meta or {}).get("proxy_mode") or "direct")
    if mode == "direct":
        return None
    if mode == "slot_gateway":
        port = (meta or {}).get("gateway_port")
        return f"http://127.0.0.1:{port}" if isinstance(port, int) else None
    if mode == "shared":
        try:
            p = Path(os.environ.get("CODEX_AUTO_SWITCH_CONFIG")
                     or (Path.home() / ".config/codex-auto-switch/config.json"))
            cfg = json.loads(p.read_text(encoding="utf-8"))
            v = cfg.get("slot_shared_proxy_url")
            if isinstance(v, str) and v.strip():
                return v.strip()
        except Exception:
            pass
    return None


def shelve_slot_flow(args, slot_id, selector=""):
    """Shelve a slot-isolated account: Moltskin web sign-out + server-side
    refresh-token revocation + slot auth.json tokens blanked (backup kept).
    Slot metadata stays intact so --slot relogin restores the same slot."""
    meta = _slot_load_meta(slot_id)
    email = str(meta.get("account_email") or "").strip()
    sel = str(selector or "").strip()
    if sel and "@" in sel and email and sel.lower() != email.lower():
        raise ReloginError(f"选择器 {selector} 与槽位 {slot_id} 的账号 {email} 不一致")
    label = email or str(meta.get("label") or slot_id)
    log(f"== 静置账号 {label} ({slot_id}) ==")
    if _slot_active_id() == slot_id:
        raise ReloginError("该账号是当前活跃槽位，请先切换到其他槽位后再静置")
    pid = _moltskin_web_signout(args, email, profile_id=meta.get("moltskin_profile_id"),
                                via=f"槽位 {slot_id}")
    revoke_proxy = _slot_revoke_proxy(meta)
    sdir = _slots_root() / slot_id
    auth_path = sdir / "codex-home" / "auth.json"
    with _slot_file_lock(sdir / "auth.lock"):
        if auth_path.exists():
            try:
                raw = auth_path.read_text(encoding="utf-8")
                store = json.loads(raw)
            except Exception as e:
                raise ReloginError(f"读取槽位 auth.json 失败: {e}")
            if not isinstance(store, dict):
                store = {}
            tokens = store.get("tokens") if isinstance(store.get("tokens"), dict) else {}
            token = str(tokens.get("refresh_token") or "")
            if token:
                log("  在服务端吊销 refresh token（退出该账号全部 Codex 登录）…")
                revoke_refresh_token(token, proxy=revoke_proxy) if revoke_proxy \
                    else revoke_refresh_token(token)
            backup_dir = sdir / "backups"
            backup_dir.mkdir(parents=True, exist_ok=True)
            ts = time.strftime("%Y%m%d-%H%M%S")
            backup = backup_dir / f"auth.pre-shelve-{ts}.json"
            backup.write_text(raw, encoding="utf-8")
            try:
                os.chmod(backup, 0o600)
            except OSError:
                pass
            tokens["refresh_token"] = ""
            tokens["id_token"] = ""
            tokens["access_token"] = ""
            if meta.get("account_id") and not tokens.get("account_id"):
                tokens["account_id"] = str(meta.get("account_id"))
            store["tokens"] = tokens
            store["OPENAI_API_KEY"] = None
            store["auth_mode"] = "chatgpt"
            store["last_refresh"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            _atomic_write_private(auth_path,
                                  json.dumps(store, ensure_ascii=False, indent=2) + "\n")
        else:
            log(f"  ⊘ 槽位 {slot_id} 没有 auth.json，跳过吊销与清空（仅退出网页登录）")
    web_note = "，Moltskin 网页已退出" if pid else "；无 Moltskin 配置，未退出网页"
    log(f"  ✓ 已静置 {label}（槽位 {slot_id} 登录已吊销{web_note}；槽位与记录保留，取消静置走重新登录）")
    return slot_id


def shelve_account_flow(args, selector):
    """Shelve one account: sign it out of CC Switch (server-side refresh
    token revocation; local tokens blanked, card + OAuth record kept so
    the usual --auto re-login restores it) and out of its Moltskin
    ChatGPT web profile. The GUI is stopped around the store write with
    backups + locks, like delete/commit.

    In slot backend (or with --slot) the slot's own auth.json is revoked and
    blanked instead of the CC Switch OAuth store."""
    slot_id = str(getattr(args, "slot", None) or "").strip()
    if slot_id:
        return shelve_slot_flow(args, slot_id, selector)
    oauth_path = Path(args.oauth_store)
    cc_db = Path(args.cc_db)
    try:
        aid, meta, _ = find_account(oauth_path, selector)
    except ReloginError:
        hit = _slot_for_selector(selector)
        if hit:
            return shelve_slot_flow(args, hit[0], selector)
        raise
    email = (meta.get("email") or "").strip()
    log(f"== 静置账号 {email} ==")
    is_real = oauth_path.resolve() == DEFAULT_OAUTH.resolve()
    try:
        marker = json.loads((oauth_path.parent
                             / "codex_managed_oauth_live_auth.json").read_text(encoding="utf-8"))
        if isinstance(marker, dict) and marker.get("account_id") == aid:
            raise ReloginError("该账号是当前 live 登录，请先切换到其他账号后再静置")
    except ReloginError:
        raise
    except Exception:
        pass
    cards = _provider_cards_for_account(cc_db, aid) if is_real or cc_db.exists() else []
    if any(_cur for _cid, _name, _cur in cards):
        raise ReloginError("该账号的官方卡片正在使用中，请先切换到其他账号后再静置")
    if is_real and _gui_pids() and getattr(args, "no_restart_gui", False):
        raise ReloginError("CC Switch GUI 正在运行；静置需临时关闭 GUI 以防内存 token 回写"
                           "（去掉 --no-restart-gui 或先手动关闭 GUI）")
    gui_was = False
    try:
        if is_real:
            gui_was = _stop_gui_for_write()
            if gui_was:
                log("  已临时关闭 CC Switch GUI…")
        pid = _moltskin_web_signout(args, email, via="CC Switch")
        quota_lock = (Path.home() / ".local/state/codex-auto-switch/quota.lock"
                      if is_real else oauth_path.with_suffix(".quota.lock"))
        state_lock = oauth_path.parent / "state-mutation.lock"
        with FileLock(quota_lock), FileLock(state_lock):
            store = json.loads(oauth_path.read_text(encoding="utf-8"))
            accounts = store.get("accounts") or {}
            acct = accounts.get(aid)
            if not isinstance(acct, dict):
                raise ReloginError("写入前 OAuth 存储中已不存在该账号，已取消静置")
            if is_real and _gui_pids():
                raise ReloginError("CC Switch GUI 未能关闭，已取消静置")
            backup_dir = oauth_path.parent / "backups"
            backup_dir.mkdir(parents=True, exist_ok=True)
            ts = time.strftime("%Y%m%d-%H%M%S")
            backup = backup_dir / f"codex_oauth_auth.pre-shelve-{ts}.json"
            backup.write_text(oauth_path.read_text(encoding="utf-8"), encoding="utf-8")
            try:
                os.chmod(backup, 0o600)
            except OSError:
                pass
            token = acct.get("refresh_token") or ""
            if token:
                log("  在服务端吊销 refresh token（退出该账号全部 Codex 登录）…")
                revoke_refresh_token(token)
            acct["refresh_token"] = ""
            acct["id_token"] = ""
            acct["token_updated_at_ms"] = int(time.time() * 1000)
            accounts[aid] = acct
            store["accounts"] = accounts
            tmp = oauth_path.with_suffix(".json.shelve.tmp")
            tmp.write_text(json.dumps(store, ensure_ascii=False, indent=2), encoding="utf-8")
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, oauth_path)
        web_note = "，Moltskin 网页已退出" if pid else "；无 Moltskin 配置，未退出网页"
        log(f"  ✓ 已静置 {email}（CC Switch 登录已吊销{web_note}；卡片与记录保留，取消静置走重新登录）")
        return aid
    finally:
        if gui_was:
            _start_gui()


def _pending_credential(email):
    """Credential saved by the TUI placeholder record (pending-adds.json,
    mode 0600, written when the credential was first entered). Moltskin's
    API only exposes has_account_password/has_totp, never the secrets."""
    state_dir = Path(os.environ.get(
        "CODEX_AUTO_SWITCH_STATE_DIR",
        Path.home() / ".local/state/codex-auto-switch"))
    try:
        d = json.loads((state_dir / "pending-adds.json").read_text(encoding="utf-8"))
        rec = d.get(str(email).strip().lower()) or {}
        return rec.get("credential") or ""
    except Exception:
        return ""


def _autofill_backup_path():
    state_dir = Path(os.environ.get(
        "CODEX_AUTO_SWITCH_STATE_DIR", Path.home() / ".local/state/codex-auto-switch"))
    return state_dir / "autofill-backup.json"


def _load_autofill_backup():
    try:
        d = json.loads(_autofill_backup_path().read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _save_autofill_backup(data):
    p = _autofill_backup_path()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, p)
    except Exception as e:
        log(f"  WARN 写入自动填充备份失败: {e}")


def _set_autofill_backup(pid, entry):
    d = _load_autofill_backup()
    d[str(pid)] = entry
    _save_autofill_backup(d)


def _drop_autofill_backup(pid):
    d = _load_autofill_backup()
    if d.pop(str(pid), None) is not None:
        _save_autofill_backup(d)


def _parse_credential(raw):
    # Separator is a run of 3+ dashes: accepting 4+ prevents a stray '-'
    # from being glued onto the front of the password (and the TOTP field).
    # An optional 4th field after the third separator (e.g. an email-code
    # URL) is ignored rather than glued onto the TOTP secret.
    parts = re.split(r"-{3,}", str(raw or "").strip(), maxsplit=3)
    if len(parts) not in (3, 4):
        raise ReloginError("凭据格式应为 email---password---2FA密钥")
    email, password, totp_secret = (p.strip() for p in parts[:3])
    if "@" not in email or not password or not totp_secret:
        raise ReloginError("凭据格式应为 email---password---2FA密钥")
    return email, password, totp_secret


def add_account_flow(args, raw):
    email, password, totp_secret = _parse_credential(raw)
    log(f"== 新增账号 {email} ==")
    mk = Moltskin(args.moltskin_data)
    mk._discover()
    mk.ensure_service()
    email_profile_id = None
    if args.email_profile:
        ep = (args.email_profile or "").strip()
        if ep in ("1", ""):
            email_profile_id = None
        else:
            # find by id or name
            d = mk._raw_get_profiles()
            for item in (d.get("data") or {}).get("items") or []:
                if ep in (str(item.get("id")), str(item.get("name"))):
                    email_profile_id = item.get("id")
                    break
            if not email_profile_id:
                raise ReloginError(f"未找到接码邮箱配置: {ep}")
    pid, name, created = mk.create_or_update_profile(
        email, email, password, totp_secret, email_profile_id=None,
        store_credentials=False)
    try:
        _prof = mk.get_profile(pid)
    except Exception:
        _prof = {}
    _bk = _load_autofill_backup().get(str(pid)) or {}
    saved_email_pid = str((_prof or {}).get("email_profile_id") or _bk.get("email_profile_id") or "")
    saved_sms_phone = str((_prof or {}).get("sms_phone") or _bk.get("sms_phone") or "")
    restore_email_pid = email_profile_id or saved_email_pid
    # Persist the original bindings so a paused attempt (--add-resume) can
    # still restore them after the profile fields were cleared below.
    _set_autofill_backup(str(pid), {
        "email": email,
        "account_username": email,
        "email_profile_id": restore_email_pid,
        "sms_phone": saved_sms_phone,
    })
    # Moltskin's launcher auto-fill watcher would otherwise type the profile's
    # saved username/password/TOTP (or Email/SMS OTP) into whatever auth page
    # is open — including the phone number / SMS code steps, where it scribbles
    # the email's digit or the 2FA code into the wrong box. Clear them for the
    # duration of the automated flow and restore once login succeeds.
    mk.clear_profile_autofill(pid)
    log(f"  Moltskin 配置{'已创建' if created else '已存在'}，登录成功后写入凭据: {name} ({pid})")
    log("  运行期间临时关闭 Moltskin 自动填充（清空已存凭据/接码绑定），避免误填手机号或验证码框。")
    started = False
    profile_running = False
    login_tid = None
    succeeded = False
    try:
        started = mk.ensure_profile(pid, background=False)
        profile_running = True
        login_tid = login_chatgpt_web(mk, pid, email, password, totp_secret,
                                      manual_timeout=args.manual_timeout,
                                      email_profile_id=email_profile_id)
        # Now logged in: run the same browser OAuth flow as re-login,
        # targeting the account's active Team workspace when it has one
        # (the default web workspace is usually Personal/Free).
        _pref_ws = discover_preferred_workspace(mk, pid, login_tid)
        if port_open(CALLBACK_PORT):
            raise ReloginError(f"localhost:{CALLBACK_PORT} 已被占用，请先完成或取消其他登录流程")
        url, verifier, state = build_authorize_url(_pref_ws or None)
        cb = CallbackServer(state)
        cb.start()
        oauth_tid = None
        oauth_done = False
        try:
            oauth_tid, _ = drive_browser_login(mk, pid, url, email, _pref_ws, "", timeout=90,
                                               manual_timeout=args.manual_timeout,
                                               totp_secret=totp_secret)
            code = cb.wait(15)
            tokens = exchange_code(code, verifier)
            oauth_done = True
        finally:
            cb.stop()
            if oauth_done and oauth_tid:
                mk.close_page(pid, oauth_tid)
        new_id, ws, plan = commit_new_account(args, email, tokens)
        log(f"  ✓ 新账号已添加到 CC Switch: {email} ({plan or '-'}, workspace={ws[:8]})")
        if _pref_ws and ws != _pref_ws:
            log(f"  WARN 服务器未签发目标 Team 工作区 token（目标 {_pref_ws[:8]}…，实际 "
                f"{plan or '-'}/{ws[:8]}…）；目标工作区可能已停用，请在 ChatGPT 网页确认其状态")
        succeeded = True
    finally:
        if succeeded:
            if login_tid:
                mk.close_page(pid, login_tid)
            # Close any stale auth/SMS tabs from earlier paused attempts so
            # restoring the profile credentials cannot trigger auto-fill there.
            try:
                for _pg in mk.list_pages(pid):
                    _u = str(_pg.get("url") or "")
                    _tid = _pg.get("target_id") or ""
                    if _tid and ("auth.openai.com" in _u or
                                 _u.startswith(f"http://localhost:{CALLBACK_PORT}/")):
                        mk.close_page(pid, _tid)
            except Exception:
                pass
            if started and not args.keep_profile:
                mk.stop_profile(pid)
                profile_running = False
            try:
                mk.restore_profile_autofill(pid, email, password, totp_secret,
                                            restore_email_pid, saved_sms_phone)
                _drop_autofill_backup(pid)
                log("  已恢复 Moltskin 配置凭据与自动填充。")
            except Exception as e:
                log(f"  WARN 恢复 Moltskin 配置凭据失败: {e}")
        elif profile_running:
            # Pause, don't close: leave the browser window and page open
            # for inspection (phone/CAPTCHA verification, wrong step...).
            # Credentials stay cleared while it runs so Moltskin's watcher
            # cannot scribble them into the phone/SMS page. The TUI
            # placeholder (or --add-resume) continues and restores them.
            log("  ⏸ 已暂停：保留 Moltskin 浏览器窗口与页面供检查（未关闭）。"
                "在 TUI 账号列表选中该占位账号回车，或运行 --add-resume <邮箱> 继续。")
            log("  说明：配置凭据在暂停期间保持清空以避免自动填充误写；续跑成功后会恢复。")
        else:
            # Launch failed before any browser page existed: restore safely.
            try:
                mk.restore_profile_autofill(pid, email, password, totp_secret,
                                            restore_email_pid, saved_sms_phone)
                _drop_autofill_backup(pid)
            except Exception:
                pass


# ---------------- Slot mode (isolated CODEX_HOME, no CC Switch writes) ----------------

def _slots_root():
    env = os.environ.get("CODEX_SLOTS_DIR")
    if env:
        return Path(env)
    return Path.home() / "codex-slots"


def _slot_meta_path(slot_id):
    return _slots_root() / str(slot_id) / "slot.json"


def _slot_load_meta(slot_id):
    if not re.match(r"^slot-[0-9]{2,}$", str(slot_id or "")):
        raise ReloginError(f"非法槽位 id: {slot_id!r}")
    try:
        d = json.loads(_slot_meta_path(slot_id).read_text(encoding="utf-8"))
        if not isinstance(d, dict):
            raise ValueError("not an object")
        return d
    except Exception as e:
        raise ReloginError(f"读取槽位元数据失败 {slot_id}: {e}")


@contextlib.contextmanager
def _slot_file_lock(path, timeout=60):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    lf = open(path, "a+")
    locked = False
    if fcntl is not None:
        deadline = time.time() + timeout
        while True:
            try:
                fcntl.flock(lf, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                break
            except OSError:
                if time.time() >= deadline:
                    break
                time.sleep(0.1)
    try:
        yield
    finally:
        if locked:
            try:
                fcntl.flock(lf, fcntl.LOCK_UN)
            except OSError:
                pass
        lf.close()


def _atomic_write_private(path, text):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        try:
            os.fsync(f.fileno())
        except OSError:
            pass
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _slot_update_meta(slot_id, patch):
    with _slot_file_lock(_slots_root() / "slots.lock"):
        meta = _slot_load_meta(slot_id)
        meta.update(patch)
        meta["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        _atomic_write_private(_slot_meta_path(slot_id),
                              json.dumps(meta, ensure_ascii=False, indent=2) + "\n")
        return meta


def commit_slot_oauth_login(args, slot_id, tokens, profile_id=None):
    """Write refreshed tokens to <slot>/codex-home/auth.json atomically under
    <slot>/auth.lock and update slot.json. Never touches CC Switch DB/store/GUI."""
    meta = _slot_load_meta(slot_id)
    id_token = tokens.get("id_token") or ""
    claims = _claims(id_token)
    auth = claims.get("https://api.openai.com/auth") or {}
    workspace = auth.get("chatgpt_account_id") or meta.get("account_id") or ""
    email = (claims.get("email") or meta.get("account_email") or "").strip()
    old_email = str(meta.get("account_email") or "").strip().lower()
    if old_email and email and old_email != email.lower():
        raise ReloginError(f"登录的邮箱 ({email}) 与槽位账号 ({meta.get('account_email')}) 不一致")
    sdir = _slots_root() / str(slot_id)
    home = sdir / "codex-home"
    home.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(sdir, 0o700); os.chmod(home, 0o700)
    except OSError:
        pass
    doc = {
        "OPENAI_API_KEY": None,
        "auth_mode": "chatgpt",
        "last_refresh": _now_rfc3339(),
        "tokens": {
            "access_token": tokens.get("access_token") or "",
            "refresh_token": tokens.get("refresh_token") or "",
            "id_token": id_token,
            "account_id": workspace,
        },
    }
    with _slot_file_lock(sdir / "auth.lock"):
        _atomic_write_private(home / "auth.json",
                              json.dumps(doc, ensure_ascii=False, indent=2) + "\n")
    patch = {"account_email": email or meta.get("account_email") or "",
             "account_id": workspace}
    if profile_id:
        patch["moltskin_profile_id"] = str(profile_id)
    meta = _slot_update_meta(slot_id, patch)
    _sync_slot_moltskin_proxy(slot_id, meta, getattr(args, "moltskin_data", DEFAULT_MOLTSKIN_DATA),
                              profile_id=profile_id)
    return meta


def _sync_slot_moltskin_proxy(slot_id, meta, moltskin_data, profile_id=None):
    """Phase 4: bind the slot's MoltSkin profile to 127.0.0.1:<gateway_port>.

    Only active in proxy_mode=slot_gateway; direct/shared profiles stay as-is.
    Writes moltskin.db (proxies row + profiles.proxy_id) with best effort.
    """
    if meta.get("proxy_mode") != "slot_gateway":
        return False
    port = meta.get("gateway_port")
    pid = profile_id or meta.get("moltskin_profile_id")
    if not pid or not isinstance(port, int):
        return False
    base = Path(moltskin_data)
    db = base if base.is_file() else (base / "moltskin.db")
    if not db.exists():
        return False
    try:
        con = sqlite3.connect(str(db), timeout=10)
        try:
            row = con.execute(
                "SELECT id FROM proxies WHERE host='127.0.0.1' AND port=?", (port,)).fetchone()
            now_s = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            if row:
                proxy_id = row[0]
            else:
                proxy_id = str(uuid.uuid4())
                con.execute(
                    "INSERT INTO proxies (id,name,protocol,host,port,status,created_at,updated_at) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    (proxy_id, f"slot-gateway-{slot_id}", "http", "127.0.0.1", port,
                     "unchecked", now_s, now_s))
            cols = {r[1] for r in con.execute("PRAGMA table_info(profiles)").fetchall()}
            if "webrtc_policy" in cols:
                con.execute("UPDATE profiles SET proxy_id=?, webrtc_policy='proxy_only' WHERE id=?",
                            (proxy_id, pid))
            else:
                con.execute("UPDATE profiles SET proxy_id=? WHERE id=?", (proxy_id, pid))
            con.commit()
        finally:
            con.close()
        log(f"  已绑定 Moltskin Profile {pid} -> 槽位网关 127.0.0.1:{port}")
        return True
    except Exception as e:
        log(f"  WARN 绑定 Moltskin 槽位网关失败（不影响 auth 写入）: {e}")
        return False


def slot_relogin_one(args, slot_id, email_override=""):
    """Auto relogin into one slot: Moltskin browser OAuth -> slot auth.json."""
    meta = _slot_load_meta(slot_id)
    email = (meta.get("account_email") or email_override or "").strip()
    if not email:
        raise ReloginError(f"槽位 {slot_id} 未记录账号邮箱；请先用 slot init --email 指定")
    log(f"\n== 槽位重新登录 {email} ({slot_id}) ==")
    mk = Moltskin(args.moltskin_data)
    mk._discover()
    mk.ensure_service()
    pid = meta.get("moltskin_profile_id")
    prof_name = ""
    if pid:
        try:
            prof = mk.get_profile(pid)
            prof_name = prof.get("name") or ""
        except Exception:
            pid = None
    if not pid:
        try:
            pid, prof_name = mk.find_profile(email)
        except ReloginError:
            pid = None
    if not pid:
        raise ReloginError(
            f"Moltskin 中没有该账号的配置 ({email})；请使用 --slot {slot_id} --add email---password---2FA密钥 创建/绑定配置")
    meta["moltskin_profile_id"] = pid
    log(f"  Moltskin 配置: {prof_name or email} ({pid})")
    if port_open(CALLBACK_PORT):
        raise ReloginError(f"localhost:{CALLBACK_PORT} 已被占用，请先完成或取消其他登录流程")
    url, verifier, state = build_authorize_url(meta.get("account_id") or None)
    cb = CallbackServer(state)
    cb.start()
    try:
        _prof = mk.get_profile(pid)
    except Exception:
        _prof = {}
    _bk = _load_autofill_backup().get(str(pid)) or {}
    orig_username = str((_prof or {}).get("account_username") or _bk.get("account_username") or "")
    orig_email_pid = str((_prof or {}).get("email_profile_id") or _bk.get("email_profile_id") or "")
    orig_sms_phone = str((_prof or {}).get("sms_phone") or _bk.get("sms_phone") or "")
    _set_autofill_backup(str(pid), {"email": email, "account_username": orig_username,
                                    "email_profile_id": orig_email_pid, "sms_phone": orig_sms_phone})
    mk.clear_profile_partial_autofill(pid)
    log("  启动 Moltskin 浏览器并完成登录与授权…")
    started = mk.ensure_profile(pid)
    tid = None
    succeeded = False
    try:
        _epid = orig_email_pid or None
        try:
            _stored_pw = mk.get_stored_password(pid)
        except Exception:
            _stored_pw = ""
        _totp_fn = _profile_totp_provider(mk, pid)
        ensure_chatgpt_web_login(mk, pid, email, manual_timeout=args.manual_timeout,
                                 email_profile_id=_epid,
                                 expected_workspace=meta.get("account_id") or "")
        tid, _ = drive_browser_login(mk, pid, url, email, meta.get("account_id") or "",
                                     "", timeout=args.login_timeout,
                                     manual_timeout=args.manual_timeout,
                                     password=_stored_pw,
                                     totp_code_fn=_totp_fn)
        code = cb.wait(15)
        tokens = exchange_code(code, verifier)
        new_meta = commit_slot_oauth_login(args, slot_id, tokens, profile_id=pid)
        log(f"  ✓ 已重新登录槽位 {slot_id}（{new_meta.get('account_email')}，auth.json 已原子写入，未触碰 CC Switch）")
        succeeded = True
        return True
    finally:
        cb.stop()
        if succeeded:
            if tid:
                mk.close_page(pid, tid)
            try:
                for _pg in mk.list_pages(pid):
                    _u = str(_pg.get("url") or "")
                    _tid = _pg.get("target_id") or ""
                    if _tid and ("auth.openai.com" in _u or
                                 _u.startswith(f"http://localhost:{CALLBACK_PORT}/")):
                        mk.close_page(pid, _tid)
            except Exception:
                pass
            if started and not args.keep_profile:
                mk.stop_profile(pid)
            try:
                mk.restore_profile_partial_autofill(pid, orig_username, orig_email_pid, orig_sms_phone)
                _drop_autofill_backup(pid)
            except Exception:
                pass


def relogin_one(args, meta):
    email = meta["email"]
    log(f"\n== 重新登录 {email} ==")
    mk = Moltskin(args.moltskin_data)
    mk._discover()
    mk.ensure_service()
    pid, prof_name = mk.find_profile(email)
    log(f"  Moltskin 配置: {prof_name} ({pid})")
    if args.auto:
        if args.link:
            raise ReloginError("--auto 与 --link 不能同时使用")
        if port_open(CALLBACK_PORT):
            raise ReloginError(f"localhost:{CALLBACK_PORT} 已被占用（可能有 CC Switch/Codex 登录正在等待回调），请先完成或取消它")
        url, verifier, state = build_authorize_url(meta.get("chatgpt_account_id") or None)
        cb = CallbackServer(state)
        cb.start()
    else:
        if not args.link:
            log(f"  请现在在 CC Switch 授权中心为 {email} 点击“重新登录”（浏览器登录）并保持等待授权。")
        link = wait_login_link(args.link, args.timeout, args.seen_links)
        args.seen_links.add(link)
        if not port_open(CALLBACK_PORT):
            raise ReloginError("CC Switch 浏览器登录回调未监听 localhost:1455；请确认 CC Switch 仍停留在该账号的“等待授权”状态（登录链接已被替换或流程已取消时需重新点击重新登录）。")
        cb = None
        url = link
    try:
        _prof = mk.get_profile(pid)
    except Exception:
        _prof = {}
    _bk = _load_autofill_backup().get(str(pid)) or {}
    orig_username = str((_prof or {}).get("account_username") or _bk.get("account_username") or "")
    orig_email_pid = str((_prof or {}).get("email_profile_id") or _bk.get("email_profile_id") or "")
    orig_sms_phone = str((_prof or {}).get("sms_phone") or _bk.get("sms_phone") or "")
    _set_autofill_backup(str(pid), {
        "email": email,
        "account_username": orig_username,
        "email_profile_id": orig_email_pid,
        "sms_phone": orig_sms_phone,
    })
    mk.clear_profile_partial_autofill(pid)
    log("  运行期间临时关闭 Moltskin 的账号名/接码自动填充（保留已存密码/2FA 密钥），避免误填手机号或短信验证码框。")
    log("  启动 Moltskin 浏览器并完成登录与授权…")
    try:
        started = mk.ensure_profile(pid)
    except Exception:
        try:
            mk.restore_profile_partial_autofill(pid, orig_username, orig_email_pid, orig_sms_phone)
            _drop_autofill_backup(pid)
        except Exception:
            pass
        raise
    before_id = meta.get("id_token") or ""
    before_ms = meta.get("token_updated_at_ms") or 0
    tid = None
    succeeded = False
    try:
        # Ensure the ChatGPT *web* session first: an expired browser session
        # would bounce the OAuth authorize page to the login form, where
        # drive_browser_login can only stop. With stored credentials this
        # auto-fills password + TOTP and clicks Continue; already-logged-in
        # profiles pass through in seconds.
        _epid = orig_email_pid or None
        _ep_arg = str(getattr(args, "email_profile", "") or "").strip()
        if _ep_arg and _ep_arg != "1":
            try:
                _items = (mk._raw_get_profiles().get("data") or {}).get("items") or []
                for _item in _items:
                    if _ep_arg in (str(_item.get("id") or ""), str(_item.get("name") or "")):
                        _epid = _item.get("id") or _epid
                        break
            except Exception:
                pass
        try:
            _stored_pw = mk.get_stored_password(pid)
        except Exception:
            _stored_pw = ""
        _totp_fn = _profile_totp_provider(mk, pid)
        ensure_chatgpt_web_login(mk, pid, email, manual_timeout=args.manual_timeout,
                                 email_profile_id=_epid,
                                 expected_workspace=meta.get("chatgpt_account_id") or "")
        tid, _ = drive_browser_login(mk, pid, url, email,
                                     meta.get("chatgpt_account_id") or "",
                                     meta.get("plan_type") or "", timeout=args.login_timeout,
                                     manual_timeout=args.manual_timeout,
                                     password=_stored_pw,
                                     totp_code_fn=_totp_fn)
        if args.auto:
            log("  浏览器侧已到达回调，交换 OAuth token 并写入 CC Switch…")
            code = cb.wait(15)
            tokens = exchange_code(code, verifier)
            new_meta = commit_oauth_login(args, meta["id"], meta, tokens)
            new_email = (new_meta.get("email") or "").lower()
            if new_email and new_email != email.lower():
                raise ReloginError(f"登录的账号变成了 {new_email}，与目标 {email} 不一致")
            if (meta.get("chatgpt_account_id") and new_meta.get("chatgpt_account_id")
                    and new_meta["chatgpt_account_id"] != meta["chatgpt_account_id"]):
                log(f"  WARN 重新登录的工作区与原记录不一致（原 {meta['chatgpt_account_id'][:8]}…，"
                    f"新 {new_meta['chatgpt_account_id'][:8]}…，plan={new_meta.get('plan_type') or '-'}）；"
                    "原工作区可能已停用，服务器改发了默认工作区 token")
            log(f"  ✓ 已自动重新登录 {email}（token_updated_at_ms {before_ms} -> {new_meta['token_updated_at_ms']}）")
            succeeded = True
            return True
        log("  浏览器侧已到达 localhost:1455 回调，等待 CC Switch 完成 token 交换…")
        new_meta = wait_store_commit(args.oauth_store, meta["id"], before_ms, before_id)
        new_email = (new_meta.get("email") or "").lower()
        if new_email and new_email != email.lower():
            raise ReloginError(f"登录的账号变成了 {new_email}，与目标 {email} 不一致")
        log(f"  ✓ 已重新登录 {email}（token_updated_at_ms {before_ms} -> {new_meta['token_updated_at_ms']}）")
        succeeded = True
        return True
    finally:
        if cb is not None:
            cb.stop()
        if succeeded:
            if tid:
                mk.close_page(pid, tid)
            try:
                for _pg in mk.list_pages(pid):
                    _u = str(_pg.get("url") or "")
                    _tid = _pg.get("target_id") or ""
                    if _tid and ("auth.openai.com" in _u or
                                 _u.startswith(f"http://localhost:{CALLBACK_PORT}/")):
                        mk.close_page(pid, _tid)
            except Exception:
                pass
            if started and not args.keep_profile:
                mk.stop_profile(pid)
            try:
                mk.restore_profile_partial_autofill(pid, orig_username, orig_email_pid, orig_sms_phone)
                _drop_autofill_backup(pid)
                log("  已恢复 Moltskin 配置的账号名/接码绑定。")
            except Exception as e:
                log(f"  WARN 恢复 Moltskin 配置自动填充字段失败: {e}")
        elif started:
            log("  ⏸ 已暂停：保留 Moltskin 浏览器窗口与页面供检查（未关闭）。")
            log("  说明：账号名/接码绑定在暂停期间保持清空以避免自动填充误写；续跑成功后会恢复。")


def describe():
    """Machine-readable parameter schema rendered by the TUI (`--describe`)."""
    return {
        "name": "relogin-moltskin",
        "title": {"zh": "账号维护", "en": "Account ops"},
        "params": [
            {"key": "relogin_manual_timeout", "type": "int", "min": 30, "max": 3600,
             "step": 30, "default": 600, "flag": "--manual-timeout", "suffix": "s",
             "label": {"zh": "人工验证等待", "en": "Manual verify wait"}},
            {"key": "relogin_email_profile", "type": "text", "nullable": True,
             "default": None, "flag": "--email-profile",
             "label": {"zh": "接码邮箱配置", "en": "Email OTP profile"}},
            {"key": "relogin_no_restart_gui", "type": "bool", "default": False,
             "flag": "--no-restart-gui",
             "label": {"zh": "写入时不重启 GUI", "en": "Refuse GUI restart"}},
        ],
    }


def main(argv=None):
    ap = argparse.ArgumentParser(description="用 CC Switch 浏览器登录链接 + Moltskin 配置重新登录失效 Codex 账号")
    ap.add_argument("--describe", action="store_true",
                    help="输出参数描述 JSON（供 TUI 渲染设置）并退出")
    ap.add_argument("--account", help="账号邮箱 / 本地 account_id / workspace id")
    ap.add_argument("--all", action="store_true", help="依次处理所有 token 失效账号")
    ap.add_argument("--list", action="store_true", help="仅列出疑似 token 失效的账号")
    ap.add_argument("--link", help="直接指定 CC Switch 浏览器登录链接（不读剪贴板）")
    ap.add_argument("--auto", action="store_true", help="全自动：脚本自行生成 CC Switch 同款 OAuth 浏览器登录链接、完成回调并写入 CC Switch（无需 GUI 点击，需临时重启运行中的 CC Switch GUI）")
    ap.add_argument("--no-restart-gui", action="store_true", help="--auto 写入时若 CC Switch GUI 在运行则拒绝写入（不临时关闭/重启 GUI）")
    ap.add_argument("--add", nargs="?", const="-", metavar="EMAIL---PASSWORD---TOTP",
                    help="一键创建 Moltskin 配置并登录新增账号；格式 email---password---2FA密钥；省略值或写 - 从 stdin 读取")
    ap.add_argument("--add-resume", metavar="EMAIL",
                    help="用 TUI 占位记录中保存的凭据继续新增该账号（出错暂停后手动续跑）")
    ap.add_argument("--delete", metavar="EMAIL_OR_ACCOUNT_ID",
                    help="删除该 CC Switch OAuth 账号及其绑定官方卡片（需备份+临时重启 GUI；Moltskin 配置保留；当前在用账号拒绝删除）")
    ap.add_argument("--shelve", metavar="EMAIL",
                    help="静置该账号：退出 Moltskin 网页登录并在服务端吊销 refresh token（保留卡片与记录，取消静置走 --auto 重登录；当前在用账号拒绝）")
    ap.add_argument("--ensure-cards", nargs="?", const="", metavar="EMAIL[,EMAIL]",
                    help="为 OAuth 存储中缺少官方卡片的账号补建 CC Switch 官方卡片（可指定邮箱，逗号分隔；省略则检查全部）")
    ap.add_argument("--slot", metavar="SLOT_ID",
                    help="槽位模式：登录并原子写入 <slot>/codex-home/auth.json 与 slot.json（不触碰 CC Switch DB/存储/GUI）")
    ap.add_argument("--email-profile", help="Moltskin 接码邮箱配置 id/名称（自动填充邮箱验证码）")
    ap.add_argument("--no-credentials", action="store_true",
                    help="创建 Moltskin 配置时不存密码/TOTP（邮箱验证码/无密码账号用；授权页停在登录页时请在窗口手动登录）")
    ap.add_argument("--manual-timeout", type=int, default=600, help="登录（含 --add 与重新登录的网页登录阶段）遇到手机/邮箱/人机验证时等待人工完成的秒数")
    ap.add_argument("--timeout", type=int, default=180, help="等待剪贴板登录链接的秒数")
    ap.add_argument("--login-timeout", type=int, default=90, help="浏览器内完成授权的超时秒数")
    ap.add_argument("--keep-profile", action="store_true", help="结束后不停止脚本启动的 Moltskin 配置")
    ap.add_argument("--moltskin-data", default=str(DEFAULT_MOLTSKIN_DATA))
    ap.add_argument("--oauth-store", default=str(DEFAULT_OAUTH))
    ap.add_argument("--cc-db", default=str(DEFAULT_CC_DB))
    ap.add_argument("--quota-cache", default=str(DEFAULT_QUOTA_CACHE))
    args = ap.parse_args(argv)
    if args.describe:
        print(json.dumps(describe(), ensure_ascii=False, indent=1))
        return 0
    args.seen_links = set()

    if args.slot:
        if args.shelve is not None:
            try:
                shelve_slot_flow(args, args.slot, args.shelve)
                return 0
            except ReloginError as e:
                log(f"  ✗ 槽位 {args.slot} 静置失败: {e}")
                return 1
        email_override = ""
        try:
            if args.add_resume is not None:
                cred = _pending_credential(args.add_resume)
                if not cred:
                    raise ReloginError(f"未找到 {args.add_resume} 的占位凭据记录")
                _parse_credential(cred)
                args.add = cred
            if args.add is not None:
                raw = args.add
                if raw in ("", "-"):
                    raw = sys.stdin.readline()
                email, password, totp_secret = _parse_credential(raw)
                email_override = email
                # Moltskin stores password/TOTP as encrypted blobs and tries to
                # decrypt on create; a placeholder like "x" fails with
                # 422 INVALID_SOCIAL_ACCOUNT / Incorrect padding. Treat common
                # placeholders (and --no-credentials) as "no stored secrets":
                # the OAuth driver then pauses on the login page for a manual
                # email-code login, which is the path for passwordless accounts.
                placeholders = {"x", "X", "-", "none", "None", "N/A", "n/a", "placeholder", "无"}
                use_creds = (not args.no_credentials and
                             password not in placeholders and totp_secret not in placeholders)
                mk = Moltskin(args.moltskin_data)
                mk._discover()
                mk.ensure_service()
                pid, _pname, _created = mk.create_or_update_profile(
                    email, email, password, totp_secret, store_credentials=use_creds)
                _slot_update_meta(args.slot, {"account_email": email,
                                              "moltskin_profile_id": str(pid)})
                log(f"  已创建/绑定 Moltskin 配置 {pid} 到槽位 {args.slot}")
                if not use_creds:
                    log("  ⊘ 未向 Moltskin 存储密码/TOTP（邮箱验证码账号）；"
                        "授权页若停在 ChatGPT 登录页，请在窗口手动输入邮箱验证码")
            slot_relogin_one(args, args.slot, email_override=email_override)
            return 0
        except ReloginError as e:
            log(f"  ✗ 槽位 {args.slot} 登录失败: {e}")
            return 1

    if args.add_resume is not None:
        cred = _pending_credential(args.add_resume)
        if not cred:
            raise ReloginError(f"未找到 {args.add_resume} 的占位凭据记录；请用 --add 重新输入 email---password---2FA密钥")
        add_account_flow(args, cred)
        return 0

    if args.add is not None:
        raw = args.add
        if raw in ("", "-"):
            raw = sys.stdin.readline()
        add_account_flow(args, raw)
        return 0

    if args.delete is not None:
        delete_account_flow(args, args.delete)
        return 0

    if args.shelve is not None:
        shelve_account_flow(args, args.shelve)
        return 0

    if args.ensure_cards is not None:
        raw_only = (args.ensure_cards or "").strip()
        only = None
        if raw_only:
            only = {e.strip().lower() for e in re.split(r"[,，]", raw_only) if e.strip()}
        return ensure_provider_cards(args, only)

    if args.list or (not args.account and not args.all):
        dead = dead_accounts(args.oauth_store, args.cc_db, args.quota_cache)
        if not dead:
            log("没有从额度快照发现 token 失效账号（可用 --account 指定账号）。")
        for m in dead:
            log(f"{m['email']}\taccount={m['id']}\tprovider={m.get('provider_id','')}\tplan={m.get('plan_type','')}\tworkspace={m.get('chatgpt_account_id','')}")
        if args.list:
            return 0
        if not dead:
            return 1
        if len(dead) == 1:
            args.account = dead[0]["email"]
        else:
            log("请用 --account <邮箱> 或 --all 指定要重新登录的账号。")
            return 2

    if args.all:
        targets = dead_accounts(args.oauth_store, args.cc_db, args.quota_cache)
        if not targets:
            raise ReloginError("额度快照中没有发现 token 失效账号")
    else:
        try:
            aid, meta, _ = find_account(args.oauth_store, args.account)
        except ReloginError:
            # Slot-isolated accounts live in their own auth.json, not in the
            # CC Switch OAuth store. Resolve the selector to a slot and run
            # the slot re-login flow (mirrors shelve_account_flow's fallback).
            hit = _slot_for_selector(args.account)
            if hit:
                return 0 if slot_relogin_one(args, hit[0]) else 1
            raise
        meta = dict(meta)
        meta["id"] = aid
        targets = [meta]

    ok = 0
    failed = 0
    for meta in targets:
        try:
            if relogin_one(args, meta):
                ok += 1
        except ReloginError as e:
            failed += 1
            log(f"  ✗ {meta.get('email','?')} 登录失败: {e}")
            if args.all:
                log("  继续下一个账号；请重新在 CC Switch 点击该账号的“重新登录”以生成新的登录链接。")
    log(f"\n完成：成功 {ok}，失败 {failed}")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except ReloginError as e:
        log(f"错误: {e}")
        sys.exit(1)
