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

In CC Switch: Auth Center -> turn off "open browser on login" (or use the
pending login's "Copy link" button) -> click Re-login on the printed account.
The link is copied to the clipboard; this script consumes it automatically.
Requires `wl-paste`/`xclip` for clipboard access and a running CC Switch GUI.
"""
from __future__ import annotations

import argparse
import base64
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


def build_authorize_url():
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    state = secrets.token_urlsafe(32)
    q = urllib.parse.urlencode({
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
    })
    return f"https://{AUTHORIZE_HOST}/oauth/authorize?{q}", verifier, state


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
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            d = json.loads(r.read())
    except urllib.error.HTTPError as e:
        try:
            body = e.read().decode("utf-8", "replace")[:300]
        except Exception:
            body = ""
        raise ReloginError(f"OAuth token 交换失败 HTTP {e.code}: {body}")
    except Exception as e:
        raise ReloginError(f"OAuth token 交换失败: {e}")
    if not isinstance(d, dict) or not d.get("refresh_token") or not d.get("id_token"):
        raise ReloginError("OAuth token 响应缺少 refresh_token/id_token")
    return d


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
    return account_meta(updated)


# ---------------- Moltskin API ----------------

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
        self.call(f"/profiles/{pid}/launch", "POST", {"background": bool(background)}, timeout=60)
        deadline = time.time() + 45
        while time.time() < deadline:
            st = self.profile_status(pid)
            if st.get("status") == "running" and self._pid_alive(st.get("pid")):
                return True
            time.sleep(0.5)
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

    def create_or_update_profile(self, name, email, password, totp_secret, email_profile_id=None):
        body = {
            "name": name,
            # Moltskin 所属模块：ai_web（界面显示“AI 网页”）
            "module": "ai_web",
            "startup_page": "custom",
            "startup_urls": ["https://chatgpt.com/"],
            "account_username": email,
            "account_password": password,
            "totp_secret": totp_secret,
        }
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

def _page_state(mk, pid, tid):
    try:
        res = mk.js(pid, tid, "JSON.stringify({url:location.href,title:document.title,text:(document.body?document.body.innerText:'')})")
    except Exception:
        return "", ""
    try:
        d = json.loads(res or "{}")
        return d.get("url") or "", d.get("text") or ""
    except Exception:
        return "", ""


def _click_account(mk, pid, tid, email):
    # The account row is an <li> wrapping the real <button> (which also
    # contains the email text); clicking the <li> itself does nothing, so
    # prefer a descendant button whose text includes the email.
    expr = ("(()=>{const els=[...document.querySelectorAll('button,[role=button],a,li')];"
            f"const b=els.find(x=>(x.innerText||'').toLowerCase().includes({json.dumps(email.lower())}));"
            "if(!b)return 'none';"
            f"const inner=[...b.querySelectorAll('button,[role=button],a')].find(x=>(x.innerText||'').toLowerCase().includes({json.dumps(email.lower())}));"
            "const t=inner||b.closest('button,[role=button],a')||b.querySelector('button,[role=button],a')||b;"
            "t.click();return 'ok';})()")
    return mk.js(pid, tid, expr)


def _select_workspace_and_continue(mk, pid, tid, expected_ws, plan_type):
    expr = """JSON.stringify([...document.querySelectorAll('input[type=radio]')].map(r=>({
      id:r.id, value:r.value, checked:r.checked,
      label:((r.closest('label')?.innerText||document.querySelector(`label[for="${r.id}"]`)?.innerText||'')).replace(/\\s+/g,' ').trim().slice(0,120)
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
    pick_expr = ("(()=>{const rs=[...document.querySelectorAll('input[type=radio]')];"
                 f"let r=rs.find(x=>x.value==={json.dumps(val)});"
                 "if(!r)return 'none';r.click();"
                 "return (r.closest('label')?.innerText||'').replace(/\\s+/g,' ').trim().slice(0,100);})()")
    picked = mk.js(pid, tid, pick_expr)
    time.sleep(0.25)
    click_expr = ("(()=>{const bs=[...document.querySelectorAll('button[type=submit],button')];"
                  "const b=bs.find(x=>/continue|继续|allow|授权|authorize/i.test(x.innerText||'')&&!x.disabled);"
                  "if(b){b.click();return b.innerText.trim();}return 'none';})()")
    clicked = mk.js(pid, tid, click_expr)
    return {"value": val, "label": chosen.get("label") or "", "picked": picked, "clicked": clicked}


def drive_browser_login(mk, pid, url, email, expected_ws, plan_type, timeout=90, manual_timeout=600):
    tid = mk.new_page(pid, url)
    deadline = time.time() + timeout
    last_sig = ""
    last_action_at = 0.0
    last_action_url = ""
    choose_misses = 0
    phone_deadline = None
    phone_clicked_val = ""
    while time.time() < deadline:
        u, text = _page_state(mk, pid, tid)
        low = text.lower()
        sig = f"{u}\n{text[:300]}"
        if sig != last_sig:
            last_sig = sig
        # Do not repeat a click while the SPA is still navigating to the next step.
        def _act_throttled():
            return (u == last_action_url and time.time() - last_action_at < 2.0)
        def _mark_action():
            nonlocal last_action_at, last_action_url
            last_action_at = time.time()
            last_action_url = u
        if u.startswith(f"http://localhost:{CALLBACK_PORT}/auth/callback"):
            if "authorization received" in low or "授权" in text:
                return tid, "callback"
            # CC Switch GUI listener answered? fallback check text
            return tid, "callback"
        if "unsupported_country_region_territory" in low or "not supported" in low and "region" in low:
            raise ReloginError("OpenAI 返回地区不支持（unsupported_country_region_territory）；请检查 Moltskin/Clash 代理。")
        if "automatic" in low and "error" in low and "json" in low:
            raise ReloginError(f"登录页返回错误: {text[:300]}")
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
        if "add-phone" in u or "phone-verification" in u or "add your phone number" in low:
            # Phone-number / SMS step: only the user can supply these in
            # the visible window. Wait here (keeping the OAuth callback
            # listener alive) and auto-click Continue once a number/code
            # has been entered; the flow resumes by itself afterwards.
            if phone_deadline is None:
                phone_deadline = time.time() + manual_timeout
                deadline = max(deadline, phone_deadline)
                log(f"  ⚠ 需要你在 Moltskin 浏览器窗口完成手机验证（填手机号并输入短信验证码）。"
                    f"完成后脚本会自动继续（最多等待 {manual_timeout}s，页面会保留）。")
            if time.time() > phone_deadline:
                raise ManualVerificationRequired(
                    f"等待人工完成手机验证超时（{manual_timeout}s），已在 Moltskin 窗口中保留页面。完成后重新运行同一命令即可继续。")
            try:
                _raw = mk.js(pid, tid, "JSON.stringify({tel:(document.querySelector('input[type=tel]')?.value||''),code:([...document.querySelectorAll('input')].find(e=>e.maxLength===6)?.value||'')})")
                _vals = json.loads(_raw or "{}")
            except Exception:
                _vals = {}
            _tel, _code = _vals.get("tel") or "", _vals.get("code") or ""
            _entered = _code if len(_code) >= 6 else (_tel if len(_tel) >= 7 else "")
            if _entered and _entered != phone_clicked_val:
                phone_clicked_val = _entered
                try:
                    _clicked = _click_continue(mk, pid, tid)
                    log(f"  检测到手机验证信息已输入，自动点击继续: {_clicked!r}")
                except Exception as e:
                    log(f"  WARN 自动点击继续失败（下一轮重试）: {e}")
                    phone_clicked_val = ""
            time.sleep(1.0)
            continue
        if "log-in" in u or "log-in-or-create-account" in u or "type=\"password\"" in text:
            raise ReloginError(f"Moltskin 配置 {email} 的 ChatGPT 登录已失效，需要先手动登录该浏览器配置一次")
        if "/consent" in u or "select a workspace" in low or "选择工作区" in text:
            if not _act_throttled():
                res = _select_workspace_and_continue(mk, pid, tid, expected_ws, plan_type)
                if res is not None:
                    _mark_action()
                else:
                    # Maybe a plain consent page with an Allow/Continue button.
                    clicked = mk.js(pid, tid, "(()=>{const bs=[...document.querySelectorAll('button[type=submit],button')];const b=bs.find(x=>/continue|继续|allow|授权|authorize/i.test(x.innerText||'')&&!x.disabled);if(b){b.click();return b.innerText.trim();}return 'none';})()")
                    if clicked != "none":
                        _mark_action()
            time.sleep(0.8)
            continue
        # Generic consent/authorize page
        if "sign-in-with-chatgpt" in u or "authorize" in low or "授权" in text:
            clicked = mk.js(pid, tid, "(()=>{const bs=[...document.querySelectorAll('button[type=submit],button')];const b=bs.find(x=>/continue|继续|allow|授权|authorize/i.test(x.innerText||'')&&!x.disabled);if(b){b.click();return b.innerText.trim();}return 'none';})()")
            if clicked != "none":
                time.sleep(0.8)
                continue
        time.sleep(0.4)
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


def _wait_js_state(mk, pid, tid, timeout=25, poll=0.5, exc_out=None):
    """Wait until the page has a stable DOM; returns (url, text, state)."""
    deadline = time.time() + timeout
    url, text = "", ""
    while time.time() < deadline:
        try:
            raw = mk.js(pid, tid, """JSON.stringify({url:location.href,
              text:(document.body?document.body.innerText:'').slice(0,12000),
              login_btn:[...document.querySelectorAll('button,a')].some(b=>b.offsetParent!==null && /^Log in$|^登录$/i.test((b.innerText||'').trim())),
              email:!![...document.querySelectorAll('input[type=email]')].find(e=>e.offsetParent!==null),
              password:!![...document.querySelectorAll('input[type=password]')].find(e=>e.offsetParent!==null),
              code_input:!![...document.querySelectorAll('input')].find(e=>(e.offsetParent!==null)&&(e.maxLength===6||/code|验证码/i.test((e.placeholder||'')+(e.getAttribute('aria-label')||'')))),
              code_val:([...document.querySelectorAll('input')].find(e=>(e.offsetParent!==null)&&(e.maxLength===6||/code|验证码/i.test((e.placeholder||'')+(e.getAttribute('aria-label')||''))))?.value||'')
            })""")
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
    expr = """(()=>{const el=document.querySelector(%s); if(!el) return 'no-input';
      const proto = el instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
      Object.getOwnPropertyDescriptor(proto,'value').set.call(el,%s);
      el.dispatchEvent(new Event('input',{bubbles:true}));
      el.dispatchEvent(new Event('change',{bubbles:true}));
      el.focus(); return 'ok';})()""" % (json.dumps(selector), json.dumps(value))
    return mk.js(pid, tid, expr)


def _click_continue(mk, pid, tid, patterns="^Continue$|^继续$|^Verify$|^验证$"):
    # NOTE: the default must NOT include ^Log in$: on the chatgpt.com home
    # page the header Log in buttons precede the login modal in DOM order,
    # so a combined pattern clicks the wrong button after the email fill.
    expr = """(()=>{const re = new RegExp(%s);
      const bs=[...document.querySelectorAll('button,[role=button],input[type=submit]')].filter(b=>b.offsetParent!==null && !b.disabled);
      const b=bs.find(x=>re.test((x.innerText||x.value||'').trim()));
      if(b){b.click();return (b.innerText||b.value||'').trim();} return 'none';})()""" % json.dumps(patterns)
    return mk.js(pid, tid, expr)


def login_chatgpt_web(mk, pid, email, password, totp_secret, manual_timeout=600, email_profile_id=None):
    """Drive chatgpt.com email -> password -> TOTP login. CAPTCHA/SMS/email
    verification pauses for the user in the visible Moltskin window and resumes
    automatically when the page moves on. Raises ManualVerificationRequired on
    timeout while leaving the page open."""
    # Reuse an existing ChatGPT page on resume instead of piling up a new
    # tab every attempt (pause-on-error keeps the previous page open).
    tid = None
    _pages = mk.list_pages(pid)
    # Prefer an in-progress LOGIN-step auth page (password/MFA) over a
    # home page: resuming mid-flow beats restarting from the home screen.
    # OAuth-stage pages (add-phone, oauth/authorize) are NOT login pages:
    # reusing one here traps the login loop in the wrong flow, so skip
    # them entirely and let the drive stage create its own OAuth page.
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
                tid = _cand
                log("  复用已有的登录页面继续登录")
                break
            except Exception:
                continue
    if not tid:
        tid = mk.new_page(pid, "https://chatgpt.com/", background=False)
    deadline = time.time() + 180
    manual_prompted = False
    manual_deadline = None
    last_action = 0.0
    last_url = ""
    _exc = {}
    _CODE_SEL = ("input[autocomplete='one-time-code'], input[maxlength='6'], "
                 "input[placeholder='Code'], input[type='tel'], input[type='text']")
    invalid_attempts = 0
    last_manual_clicked = ""
    last_submitted_code = ""
    last_submit_ts = 0.0

    def _click_submit_poll():
        # The submit button often enables only after React processes the
        # filled value; poll briefly instead of clicking once too early.
        for _ in range(6):
            if _click_continue(mk, pid, tid) != "none":
                return True
            time.sleep(0.5)
        return False
    while time.time() < deadline:
        url, text, st = _wait_js_state(mk, pid, tid, timeout=15, exc_out=_exc)
        low = text.lower()
        if not url:
            _err = _exc.get("error") or ""
            if any(x in _err for x in ("409", "422", "404", "NOT_RUNNING")):
                raise ReloginError(
                    f"Moltskin 浏览器未运行或页面不可用（{_err}），已暂停。"
                    "重新运行同一命令将重新拉起浏览器后继续。")
            time.sleep(0.5)
            continue
        if url.startswith("chrome-error://"):
            # Dead-connection error page (proxy reset etc.): reload and
            # let the next poll re-read the recovered page.
            log("  WARN 页面连接失败（chrome-error），重新加载…")
            try:
                mk.js(pid, tid, "location.reload()")
            except Exception:
                pass
            time.sleep(2.0)
            continue
        # Already logged in: on chatgpt.com, no login/email/password prompt.
        if (url.startswith("https://chatgpt.com") and not st.get("login_btn")
                and not st.get("email") and not st.get("password") and not st.get("code_input")
                and time.time() - last_action > 1.5):
            # Wait a moment to ensure the SPA is not still booting.
            time.sleep(1.0)
            url2, text2, st2 = _wait_js_state(mk, pid, tid, timeout=10)
            if (url2.startswith("https://chatgpt.com") and not st2.get("login_btn")
                    and not st2.get("email") and not st2.get("password")):
                log(f"  ChatGPT 已登录: {email}")
                return tid
        # Manual verification / CAPTCHA states: keep page open and wait.
        need_manual = False
        reason = ""
        # NOTE: authenticator (TOTP) pages also say "6-digit code" — they
        # are NOT manual phone steps; the MFA branch below fills/submits
        # them automatically. Exclude them from phone detection.
        if ("authenticator" not in low and "mfa-challenge" not in url) and (
                "phone-verification" in url or any(x in low for x in (
                    "check your phone", "verification code we just sent", "verify your phone",
                    "whatsapp", "sent to +", "6-digit code", "enter the code we sent"))):
            if "email" not in low or "phone" in low or "whatsapp" in low or "check your phone" in low:
                need_manual = True
                m = re.search(r"sent to ([+0-9() -]{6,})", text, re.I)
                reason = f"手机验证码验证（{m.group(1).strip() if m else '手机/WhatsApp/短信'}）"
        if not need_manual and any(x in low for x in (
                "verify you are human", "confirm you are human", "captcha", "cloudflare",
                "verify your identity", "security verification")):
            need_manual = True
            reason = "人机/安全验证"
        if not need_manual and st.get("code_input") and not ("authenticator" in low or "mfa-challenge" in url):
            # Email OTP page.
            if email_profile_id:
                try:
                    mk.call(f"/profiles/{pid}/autofill-email-otp", "POST",
                            {"target_id": tid, "submit": True, "timeout_sec": 15}, timeout=25)
                    time.sleep(2)
                    continue
                except Exception as e:
                    log(f"  WARN 邮箱验证码自动填充失败: {e}")
            need_manual = True
            reason = "邮箱验证码"
        if need_manual:
            if not manual_prompted:
                log(f"  ⚠ 需要你在 Moltskin 浏览器窗口完成：{reason}。完成后脚本会自动继续（最多等待 {manual_timeout}s）。")
                manual_prompted = True
                manual_deadline = time.time() + manual_timeout
                deadline = max(deadline, manual_deadline)
            if manual_deadline is not None and time.time() > manual_deadline:
                raise ManualVerificationRequired(
                    f"等待人工完成「{reason}」超时（{manual_timeout}s），已在 Moltskin 窗口中保留页面。完成后重新运行同一命令即可继续。")
            _cv = st.get("code_val") or ""
            if len(_cv) >= 6 and _cv != last_manual_clicked:
                # User typed the code manually: click Continue/Verify for
                # them instead of waiting for a submit that never comes.
                last_manual_clicked = _cv
                try:
                    _clicked = _click_continue(mk, pid, tid)
                    log(f"  检测到验证码已输入，自动点击继续: {_clicked!r}")
                except Exception as e:
                    log(f"  WARN 自动点击继续失败（下一轮重试）: {e}")
                    last_manual_clicked = ""
            time.sleep(1.0)
            continue
        manual_prompted = False
        manual_deadline = None
        # State transitions; throttle repeat clicks on the same URL.
        if time.time() - last_action < 1.2 and url == last_url:
            time.sleep(0.4)
            continue
        acted = False
        try:
            # Visible email/password/code steps take precedence over the
            # home-page Log in button (which stays in the DOM behind the
            # login modal): otherwise we'd re-click Log in forever and
            # never fill the modal. _wait_js_state now reports only
            # *visible* inputs.
            if "wrong password" in low or "密码错误" in text:
                raise ReloginError(f"ChatGPT 登录失败（密码错误）: {text[:200]}")
            elif any(x in low for x in ("invalid code", "incorrect", "wrong code",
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
                    _fill_input(mk, pid, tid, _CODE_SEL, "")
                    time.sleep(0.25)
                    _nc = _fresh_totp(totp_secret)
                    _fill_input(mk, pid, tid, _CODE_SEL, _nc)
                    time.sleep(0.25)
                    _click_submit_poll()
                    last_submitted_code = _nc
                    last_submit_ts = time.time()
                    acted = True
            elif st.get("email"):
                _fill_input(mk, pid, tid, "input[type=email][name=login_hint], input[type=email]", email)
                time.sleep(0.25)
                _click_submit_poll()
                acted = True
            elif st.get("password") or "/log-in/password" in url:
                _fill_input(mk, pid, tid, "input[type=password]", password)
                time.sleep(0.25)
                _click_submit_poll()
                acted = True
            elif "mfa-challenge" in url or "authenticator" in low or st.get("code_input"):
                _code_now = st.get("code_val") or ""
                if not _code_now:
                    _code_now = _fresh_totp(totp_secret)
                    _fill_input(mk, pid, tid, _CODE_SEL, _code_now)
                    time.sleep(0.25)
                _click_submit_poll()
                last_submitted_code = _code_now
                last_submit_ts = time.time()
                acted = True
            elif st.get("login_btn"):
                _click_continue(mk, pid, tid, "^Log in$|^登录$")
                acted = True
            else:
                # Try a "use password" link if shown, otherwise wait for SPA navigation.
                clicked = mk.js(pid, tid, """(()=>{const bs=[...document.querySelectorAll('a,button')].filter(b=>b.offsetParent!==null);const b=bs.find(x=>/password|密码/i.test((x.innerText||'').trim()));if(b){b.click();return 'ok';}return 'none';})()""")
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


def commit_new_account(args, email, tokens):
    oauth_path = Path(args.oauth_store)
    claims = _claims(tokens["id_token"])
    auth = claims.get("https://api.openai.com/auth") or {}
    got_email = (claims.get("email") or "").strip()
    ws = auth.get("chatgpt_account_id") or ""
    plan = auth.get("chatgpt_plan_type") or ""
    if not got_email or got_email.lower() != email.lower():
        raise ReloginError(f"登录账号 {got_email or '?'} 与目标邮箱 {email} 不一致")
    accounts = load_oauth_store(oauth_path)
    sub = claims.get("sub")
    for aid, a in accounts.items():
        c = _claims(a.get("id_token") or "")
        if (a.get("email") or c.get("email") or "").strip().lower() == email.lower():
            raise ReloginError(f"账号已存在: {aid}（如需修复请用 --account 重新登录）")
        if sub and c.get("sub") == sub:
            raise ReloginError(f"同一 ChatGPT 用户已绑定到账号 {aid}")
    new_id = str(uuid.uuid4())
    now_s, now_ms = int(time.time()), int(time.time() * 1000)
    rec = {
        "account_id": new_id, "chatgpt_account_id": ws, "email": got_email,
        "refresh_token": tokens["refresh_token"], "authenticated_at": now_s,
        "id_token": tokens["id_token"], "token_updated_at_ms": now_ms,
    }
    is_real = oauth_path.resolve() == DEFAULT_OAUTH.resolve()
    gui_was = _stop_gui_for_write() if is_real else False
    quota_lock = (Path.home() / ".local/state/codex-auto-switch/quota.lock"
                  if is_real else oauth_path.with_suffix(".quota.lock"))
    state_lock = oauth_path.parent / "state-mutation.lock"
    try:
        with FileLock(quota_lock), FileLock(state_lock):
            store = json.loads(oauth_path.read_text(encoding="utf-8"))
            backup_dir = oauth_path.parent / "backups"
            backup_dir.mkdir(parents=True, exist_ok=True)
            backup = backup_dir / f"codex_oauth_auth.pre-add-{time.strftime('%Y%m%d-%H%M%S')}.json"
            backup.write_text(oauth_path.read_text(encoding="utf-8"), encoding="utf-8")
            try:
                os.chmod(backup, 0o600)
            except OSError:
                pass
            store.setdefault("accounts", {})[new_id] = rec
            store["version"] = store.get("version") or 2
            tmp = oauth_path.with_suffix(".json.add.tmp")
            tmp.write_text(json.dumps(store, ensure_ascii=False, indent=2), encoding="utf-8")
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, oauth_path)
    finally:
        if is_real and (gui_was or _gui_pids()):
            _start_gui()
    log(f"  已写入 CC Switch OAuth 存储: {new_id} ({got_email}, {plan or '-'}, workspace={ws[:8]})")
    if is_real:
        card = _wait_provider_card(new_id, timeout=40)
        if card:
            cid, name, meta = card
            if meta.get("providerType") != "codex_oauth":
                log("  补齐新官方卡的 meta.providerType（CC Switch 4.0.54 自动建卡缺少该字段）…")
                _stop_gui_for_write()
                try:
                    fixed = _fix_card_provider_type(cid)
                finally:
                    _start_gui()
                if fixed:
                    log(f"  已修正卡片 {cid} 的 providerType=codex_oauth")
            log(f"  ✓ 已创建官方卡片: {name} ({cid})")
        else:
            log("  WARN 等待自动创建官方卡片超时；重启 CC Switch 或刷新供应商页后会补齐")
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


def add_account_flow(args, raw):
    # Separator is a run of 3+ dashes: accepting 4+ prevents a stray '-'
    # from being glued onto the front of the password (and the TOTP field).
    parts = re.split(r"-{3,}", str(raw or "").strip(), maxsplit=2)
    if len(parts) != 3:
        raise ReloginError("凭据格式应为 email---password---2FA密钥")
    email, password, totp_secret = parts[0].strip(), parts[1].strip(), parts[2].strip()
    if "@" not in email or not password or not totp_secret:
        raise ReloginError("凭据格式应为 email---password---2FA密钥")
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
        email, email, password, totp_secret, email_profile_id=email_profile_id)
    log(f"  Moltskin 配置{'已创建' if created else '已存在，已更新凭据'}: {name} ({pid})")
    started = mk.ensure_profile(pid, background=False)
    login_tid = None
    succeeded = False
    try:
        login_tid = login_chatgpt_web(mk, pid, email, password, totp_secret,
                                      manual_timeout=args.manual_timeout,
                                      email_profile_id=email_profile_id)
        # Now logged in: run the same browser OAuth flow as re-login.
        if port_open(CALLBACK_PORT):
            raise ReloginError(f"localhost:{CALLBACK_PORT} 已被占用，请先完成或取消其他登录流程")
        url, verifier, state = build_authorize_url()
        cb = CallbackServer(state)
        cb.start()
        oauth_tid = None
        oauth_done = False
        try:
            oauth_tid, _ = drive_browser_login(mk, pid, url, email, "", "", timeout=90,
                                               manual_timeout=args.manual_timeout)
            code = cb.wait(15)
            tokens = exchange_code(code, verifier)
            oauth_done = True
        finally:
            cb.stop()
            if oauth_done and oauth_tid:
                mk.close_page(pid, oauth_tid)
        new_id, ws, plan = commit_new_account(args, email, tokens)
        log(f"  ✓ 新账号已添加到 CC Switch: {email} ({plan or '-'}, workspace={ws[:8]})")
        succeeded = True
    finally:
        if succeeded:
            if login_tid:
                mk.close_page(pid, login_tid)
            if started and not args.keep_profile:
                mk.stop_profile(pid)
        elif started:
            # Pause, don't close: leave the browser window and page open
            # for inspection (phone/CAPTCHA verification, wrong step...).
            # The TUI placeholder (or --add-resume) continues from here.
            log("  ⏸ 已暂停：保留 Moltskin 浏览器窗口与页面供检查（未关闭）。"
                "在 TUI 账号列表选中该占位账号回车，或运行 --add-resume <邮箱> 继续。")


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
        url, verifier, state = build_authorize_url()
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
    log("  启动 Moltskin 浏览器并完成授权…")
    started = mk.ensure_profile(pid)
    before_id = meta.get("id_token") or ""
    before_ms = meta.get("token_updated_at_ms") or 0
    tid = None
    succeeded = False
    try:
        tid, _ = drive_browser_login(mk, pid, url, email,
                                     meta.get("chatgpt_account_id") or "",
                                     meta.get("plan_type") or "", timeout=args.login_timeout,
                                     manual_timeout=args.manual_timeout)
        if args.auto:
            log("  浏览器侧已到达回调，交换 OAuth token 并写入 CC Switch…")
            code = cb.wait(15)
            tokens = exchange_code(code, verifier)
            new_meta = commit_oauth_login(args, meta["id"], meta, tokens)
            new_email = (new_meta.get("email") or "").lower()
            if new_email and new_email != email.lower():
                raise ReloginError(f"登录的账号变成了 {new_email}，与目标 {email} 不一致")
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
            if started and not args.keep_profile:
                mk.stop_profile(pid)
        elif started:
            log("  ⏸ 已暂停：保留 Moltskin 浏览器窗口与页面供检查（未关闭）。")


def main(argv=None):
    ap = argparse.ArgumentParser(description="用 CC Switch 浏览器登录链接 + Moltskin 配置重新登录失效 Codex 账号")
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
    ap.add_argument("--email-profile", help="Moltskin 接码邮箱配置 id/名称（自动填充邮箱验证码）")
    ap.add_argument("--manual-timeout", type=int, default=600, help="—add 遇到手机/邮箱/人机验证时等待人工完成的秒数")
    ap.add_argument("--timeout", type=int, default=180, help="等待剪贴板登录链接的秒数")
    ap.add_argument("--login-timeout", type=int, default=90, help="浏览器内完成授权的超时秒数")
    ap.add_argument("--keep-profile", action="store_true", help="结束后不停止脚本启动的 Moltskin 配置")
    ap.add_argument("--moltskin-data", default=str(DEFAULT_MOLTSKIN_DATA))
    ap.add_argument("--oauth-store", default=str(DEFAULT_OAUTH))
    ap.add_argument("--cc-db", default=str(DEFAULT_CC_DB))
    ap.add_argument("--quota-cache", default=str(DEFAULT_QUOTA_CACHE))
    args = ap.parse_args(argv)
    args.seen_links = set()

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
        aid, meta, _ = find_account(args.oauth_store, args.account)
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
