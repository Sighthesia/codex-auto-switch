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
import http.server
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

    def ensure_profile(self, pid):
        st = self.profile_status(pid)
        if st.get("status") == "running":
            return False
        self.call(f"/profiles/{pid}/launch", "POST", {"background": True}, timeout=60)
        deadline = time.time() + 45
        while time.time() < deadline:
            st = self.profile_status(pid)
            if st.get("status") == "running":
                return True
            time.sleep(0.5)
        raise ReloginError(f"Moltskin 配置 {pid} 启动超时: {st}")

    def stop_profile(self, pid):
        try:
            self.call(f"/profiles/{pid}/stop", "POST", {}, timeout=30)
        except Exception:
            pass

    def new_page(self, pid, url):
        d = self.call(f"/profiles/{pid}/pages", "POST", {"url": url, "background": True}, timeout=30)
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
        d = self.call(f"/profiles/{pid}/pages/evaluate", "POST",
                      {"expression": expr, "target_id": tid}, timeout=30)
        return (d.get("data") or {}).get("result")


# ---------------- Browser flow driver ----------------

def _page_state(mk, pid, tid):
    res = mk.js(pid, tid, "JSON.stringify({url:location.href,title:document.title,text:(document.body?document.body.innerText:'')})")
    try:
        d = json.loads(res or "{}")
        return d.get("url") or "", d.get("text") or ""
    except Exception:
        return "", ""


def _click_account(mk, pid, tid, email):
    expr = ("(()=>{const bs=[...document.querySelectorAll('button')];"
            f"const b=bs.find(x=>(x.innerText||'').toLowerCase().includes({json.dumps(email.lower())}));"
            "if(b){b.click();return 'ok';}return 'none';})()")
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


def drive_browser_login(mk, pid, url, email, expected_ws, plan_type, timeout=90):
    tid = mk.new_page(pid, url)
    deadline = time.time() + timeout
    last_sig = ""
    last_action_at = 0.0
    last_action_url = ""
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
                elif "use another account" in low or "使用其他账户" in text:
                    raise ReloginError(f"Moltskin 配置未登录 {email}（出现“使用其他账户”）")
            time.sleep(0.8)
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
    try:
        tid, _ = drive_browser_login(mk, pid, url, email,
                                     meta.get("chatgpt_account_id") or "",
                                     meta.get("plan_type") or "", timeout=args.login_timeout)
        if args.auto:
            log("  浏览器侧已到达回调，交换 OAuth token 并写入 CC Switch…")
            code = cb.wait(15)
            tokens = exchange_code(code, verifier)
            new_meta = commit_oauth_login(args, meta["id"], meta, tokens)
            new_email = (new_meta.get("email") or "").lower()
            if new_email and new_email != email.lower():
                raise ReloginError(f"登录的账号变成了 {new_email}，与目标 {email} 不一致")
            log(f"  ✓ 已自动重新登录 {email}（token_updated_at_ms {before_ms} -> {new_meta['token_updated_at_ms']}）")
            return True
        log("  浏览器侧已到达 localhost:1455 回调，等待 CC Switch 完成 token 交换…")
        new_meta = wait_store_commit(args.oauth_store, meta["id"], before_ms, before_id)
        new_email = (new_meta.get("email") or "").lower()
        if new_email and new_email != email.lower():
            raise ReloginError(f"登录的账号变成了 {new_email}，与目标 {email} 不一致")
        log(f"  ✓ 已重新登录 {email}（token_updated_at_ms {before_ms} -> {new_meta['token_updated_at_ms']}）")
        return True
    finally:
        if cb is not None:
            cb.stop()
        if tid:
            mk.close_page(pid, tid)
        if started and not args.keep_profile:
            mk.stop_profile(pid)


def main(argv=None):
    ap = argparse.ArgumentParser(description="用 CC Switch 浏览器登录链接 + Moltskin 配置重新登录失效 Codex 账号")
    ap.add_argument("--account", help="账号邮箱 / 本地 account_id / workspace id")
    ap.add_argument("--all", action="store_true", help="依次处理所有 token 失效账号")
    ap.add_argument("--list", action="store_true", help="仅列出疑似 token 失效的账号")
    ap.add_argument("--link", help="直接指定 CC Switch 浏览器登录链接（不读剪贴板）")
    ap.add_argument("--auto", action="store_true", help="全自动：脚本自行生成 CC Switch 同款 OAuth 浏览器登录链接、完成回调并写入 CC Switch（无需 GUI 点击，需临时重启运行中的 CC Switch GUI）")
    ap.add_argument("--no-restart-gui", action="store_true", help="--auto 写入时若 CC Switch GUI 在运行则拒绝写入（不临时关闭/重启 GUI）")
    ap.add_argument("--timeout", type=int, default=180, help="等待剪贴板登录链接的秒数")
    ap.add_argument("--login-timeout", type=int, default=90, help="浏览器内完成授权的超时秒数")
    ap.add_argument("--keep-profile", action="store_true", help="结束后不停止脚本启动的 Moltskin 配置")
    ap.add_argument("--moltskin-data", default=str(DEFAULT_MOLTSKIN_DATA))
    ap.add_argument("--oauth-store", default=str(DEFAULT_OAUTH))
    ap.add_argument("--cc-db", default=str(DEFAULT_CC_DB))
    ap.add_argument("--quota-cache", default=str(DEFAULT_QUOTA_CACHE))
    args = ap.parse_args(argv)
    args.seen_links = set()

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
