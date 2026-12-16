#!/usr/bin/env python3
"""Render docs/tui-demo.png: the TUI layout on fake accounts (dev tool).

Builds a throwaway HOME with a fake CC Switch database + OAuth store and a
stub `cc-switch` CLI returning canned quotas, loads the real program as a
module (same state/format helpers the TUI uses), composes the screen lines
for the main view, and renders them to PNG with PIL. No real accounts,
tokens, or network quota calls are involved (the stub answers locally).

Requires: pillow   (pip install pillow)
Usage: python3 tools/render_demo.py
"""
import base64, json, os, sqlite3, sys, tempfile, time, unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "codex-auto-switch"
OUT = ROOT / "docs" / "tui-demo.png"
COLS = 124

ACCOUNTS = [
    # email, five_used, seven_used, five_reset_h, seven_reset_d, stub_status, is_current, plan
    ("alice@example.com", 13, 47, 3.2, 5.1, "ok", True, "team"),
    ("bob@example.com", 100, 78, 1.5, 4.2, "ok", False, "team"),
    ("carol@example.com", 0, 99, 4.9, 3.8, "ok", False, "plus"),
    ("dave@example.com", None, None, 0, 0, "login_expired", False, "plus"),
    ("erin@example.com", 42, 10, 2.4, 6.3, "ok", False, "self_serve_business_prolite"),
    ("frank@example.com", 5, 20, 4.0, 5.6, "ok", False, "pro"),
]


def _fake_id_token(plan):
    payload = base64.urlsafe_b64encode(json.dumps(
        {"https://api.openai.com/auth": {"chatgpt_plan_type": plan}}).encode()).decode().rstrip("=")
    return f"fake.{payload}.token"


def build_fixture(base: Path):
    home = base / "home"
    (home / ".cc-switch").mkdir(parents=True)
    (home / ".codex").mkdir(parents=True)
    (home / ".config/codex-auto-switch").mkdir(parents=True)
    bindir = base / "bin"
    bindir.mkdir()
    now = datetime.now(timezone.utc)
    providers, oauth_accounts, canned = [], {}, {}
    for i, (email, five, seven, fh, sd, status, is_cur, plan) in enumerate(ACCOUNTS):
        pid = f"demo-official-{i}"
        acct_id = f"00000000-0000-4000-8000-{i:012d}"
        meta = {
            "commonConfigEnabled": True,
            "endpointAutoSelect": True,
            "authBinding": {"source": "managed_account", "authProvider": "codex_oauth",
                            "accountId": acct_id},
            "providerType": "codex_oauth",
        }
        providers.append((pid, f"OpenAI Official ({email})", json.dumps(meta), 1 if is_cur else 0))
        oauth_accounts[acct_id] = {
            "account_id": acct_id,
            "chatgpt_account_id": f"11111111-1111-4111-8111-{i:012d}",
            "email": email,
            "refresh_token": "" if status != "ok" else f"fake-refresh-{i}",
            "id_token": _fake_id_token(plan),
            "authenticated_at": int(now.timestamp()) - 86400,
            "token_updated_at_ms": int(now.timestamp() * 1000),
        }
        if status == "ok":
            canned[pid] = {
                "status": "ok", "available": True,
                "providerName": f"OpenAI Official ({email})",
                "queriedAt": int((now - timedelta(seconds=8 + i * 97)).timestamp() * 1000),
                "result": {"type": "subscription", "quota": {"tiers": [
                    {"name": "five_hour", "utilization": five,
                     "resetsAt": (now + timedelta(hours=fh)).isoformat()},
                    {"name": "seven_day", "utilization": seven,
                     "resetsAt": (now + timedelta(days=sd)).isoformat()},
                ]}},
            }
        else:
            canned[pid] = {
                "status": "login_expired", "available": False,
                "providerName": f"OpenAI Official ({email})",
                "queriedAt": int(now.timestamp() * 1000),
                "result": {"type": "subscription", "quota": {
                    "credentialStatus": "expired", "success": False,
                    "error": "Codex OAuth token unavailable: Refresh Token 失效或已过期",
                    "tiers": []}},
            }
    db = sqlite3.connect(str(home / ".cc-switch" / "cc-switch.db"))
    db.execute("CREATE TABLE providers (id TEXT, app_type TEXT, name TEXT, category TEXT, meta TEXT, is_current INTEGER)")
    db.executemany("INSERT INTO providers VALUES (?, 'codex', ?, 'official', ?, ?)", providers)
    db.commit(); db.close()
    codex_db = sqlite3.connect(str(home / ".codex" / "state_5.sqlite"))
    codex_db.execute("CREATE TABLE threads (id TEXT, rollout_path TEXT)")
    codex_db.commit(); codex_db.close()
    (home / ".cc-switch" / "codex_oauth_auth.json").write_text(
        json.dumps({"version": 2, "accounts": oauth_accounts}, indent=1), encoding="utf-8")
    demo_config = {
        "language": "zh",
        "merge_sessions_on_switch": True,
        "min_weekly_remaining": 5,
        "continue_prompt": "continue",
        "accounts": {providers[5][0]: {"enabled": False}},  # frank: disabled in pool
    }
    (home / ".config" / "codex-auto-switch" / "config.json").write_text(
        json.dumps(demo_config, indent=1), encoding="utf-8")
    stub = bindir / "cc-switch"
    stub.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        f"DATA = {canned!r}\n"
        "args = sys.argv[1:]\n"
        "if 'quota' in args:\n"
        "    pid = args[args.index('quota') + 1]\n"
        "    print(json.dumps(DATA.get(pid, {'status': 'not_available', 'available': False})))\n"
        "elif '--version' in args or '-V' in args:\n"
        "    print('cc-switch 5.13.0 (demo stub)')\n"
        "else:\n"
        "    print('demo stub: unsupported command', file=sys.stderr); sys.exit(1)\n",
        encoding="utf-8")
    stub.chmod(0o755)
    env = {
        "HOME": str(home),
        "PATH": f"{bindir}:/usr/local/bin:/usr/bin:/bin",
        "TERM": "xterm-256color",
        "LANG": "zh_CN.UTF-8",
        "CC_SWITCH_DB": str(home / ".cc-switch" / "cc-switch.db"),
        "CC_SWITCH_OAUTH_JSON": str(home / ".cc-switch" / "codex_oauth_auth.json"),
        "CODEX_STATE_DB": str(home / ".codex" / "state_5.sqlite"),
        "CODEX_AUTO_SWITCH_CONFIG": str(home / ".config" / "codex-auto-switch" / "config.json"),
        "CODEX_AUTO_SWITCH_STATE_DIR": str(base / "state"),
    }
    return env


FG = (201, 209, 217)
BG = (13, 17, 23)
CYAN = (57, 197, 207)
GREEN = (63, 185, 80)
RED = (229, 83, 83)
YELLOW = (224, 174, 76)
DIM = (110, 118, 129)
SELECT_BG = (201, 209, 217)
SELECT_FG = (13, 17, 23)


def build_lines(mod, cfg, results, cands):
    """Compose screen lines as (segments) mirroring run_tui().draw() layout.

    Each line: list of (text, fg, bg_or_None, start_col_or_None).
    """
    s = lambda k: mod.s(k, cfg)
    cand_ids = {c["id"] for c in cands}
    cur = mod.current_provider_id()
    cur_email = ""
    queried = []
    for q in results:
        if q.get("queried_at"):
            queried.append(q["queried_at"])
        if q["id"] == cur:
            cur_email = q.get("email") or mod.account_email(q["id"], q.get("name", ""))
    when = datetime.fromtimestamp(max(queried)).strftime("%H:%M:%S") if queried else "--:--:--"
    lines = []
    lines.append([(s("tui_title").format(ver=mod.VERSION, cur=cur_email or cur or "?") + f" · {when}", CYAN, None, None)])
    lines.append([])  # blank

    def section(label_key):
        label = s(label_key)
        txt = f"── {label} "
        lines.append([(txt + "─" * max(0, COLS - 1 - mod._disp_width(txt)), CYAN, None, None)])

    section("sec_accounts")

    def flatten(segs):
        out = ""
        for text, _fg, _bg, sc in segs:
            if sc is not None:
                cur = mod._disp_width(out)
                if cur < sc:
                    out += " " * (sc - cur)
            out += text
        cur = mod._disp_width(out)
        if cur < COLS:
            out += " " * (COLS - cur)
        return out

    def sel_segs(segs, selected):
        if selected:
            return [(flatten(segs), SELECT_FG, SELECT_BG, 0)]
        return segs

    for idx, q in enumerate(results):
        acfg = mod.account_cfg_for(q, cfg)
        en = acfg.get("enabled", True)
        prio = acfg.get("priority", 0)
        email = q.get("email") or mod.account_email(q["id"], q.get("name", ""))
        plan = q.get("plan") or mod.account_plan(q["id"])
        if not q.get("ok"):
            state, color = mod._unavail_label(q, cfg), RED
        elif not en:
            state, color = s("st_disabled"), YELLOW
        elif q["id"] == cur and mod.usable(q, cfg):
            state, color = s("st_current"), YELLOW
        elif q["id"] in cand_ids:
            pinned = cfg.get("pinned_account") and mod.matches_selector(q, cfg.get("pinned_account"))
            state, color = (s("st_pinned") if pinned else s("st_usable")), GREEN
        else:
            state, color = mod._ineligible_reason(q, cfg), RED
        cursor = "› " if idx == 0 else "  "
        avatar = f"({(email[:1] or '?').upper()})"
        login_date = mod._fmt_login_date(q.get("login_at"), cfg)
        sub2 = " · ".join(x for x in (plan, login_date) if x)
        sub3 = mod._providers_text(q.get("providers"), cfg)
        age = mod._fmt_rel_age(q.get("queried_at"), cfg)
        right_start = max(34, COLS - 62)
        left_w = right_start - 2
        left1 = f"{cursor}{avatar} {mod.trunc_disp(email, max(12, left_w - 8))}"
        left2 = f"      {mod.trunc_disp(sub2, max(12, left_w - 6))}"
        left3 = f"      {mod.trunc_disp(sub3, max(12, left_w - 6))}"

        def bar_segs(rem, color):
            width = 10
            filled = int(round(max(0.0, min(100.0, rem)) / 100.0 * width))
            return [("━" * filled, color, None, right_start + 7),
                    ("─" * (width - filled), DIM, None, right_start + 7 + filled)]

        segs1 = [(left1, FG, None, None)]
        if q.get("ok"):
            rem5 = max(0, 100 - (q.get("five") or 0))
            segs1 += [
                (mod.pad_disp(s("col_five_label"), 6), DIM, None, right_start),
            ] + bar_segs(rem5, CYAN) + [
                ("  " + s("left_remaining").format(pct=f"{rem5:.0f}%"), FG, None, right_start + 18),
                ("   " + age, DIM, None, right_start + 34),
            ]
        else:
            segs1 += [
                (s("col_five_label"), DIM, None, right_start),
                ("  —", FG, None, right_start + 7),
            ]
        lines.append(sel_segs(segs1, idx == 0))

        segs2 = [(left2, FG, None, None)]
        if q.get("ok") and q.get("seven") is not None:
            rem7 = max(0, 100 - q["seven"])
            _dt = mod.parse_iso(q.get("resets7") or "")
            sec7 = 3 * 86400 + 2 * 3600
            if _dt is not None:
                sec7 = int(_dt.timestamp() - q.get("queried_at", time.time()))
            if sec7 <= 0:
                rst = s("reset_past")
            elif sec7 >= 86400:
                rst = f"{sec7 // 86400}d{(sec7 % 86400) // 3600:02d}h"
            else:
                rst = f"{sec7 // 3600}h{(sec7 % 3600) // 60:02d}m"
            bar_color = GREEN if rem7 > 20 else (YELLOW if rem7 > 5 else RED)
            segs2 += [
                (mod.pad_disp(s("col_seven_label"), 6), DIM, None, right_start),
            ] + bar_segs(rem7, bar_color) + [
                ("  " + s("left_remaining").format(pct=f"{rem7:.0f}%"), FG, None, right_start + 18),
                ("   " + rst, DIM, None, right_start + 34),
            ]
        elif not q.get("ok"):
            segs2 += [
                (s("col_seven_label"), DIM, None, right_start),
                ("  —", FG, None, right_start + 7),
            ]
        lines.append(sel_segs(segs2, idx == 0))

        segs3 = [(left3, FG, None, None)]
        status_x = mod._disp_width(left3) + 2
        segs3.append((f"{state} p{prio}", color, None, status_x))
        lines.append(sel_segs(segs3, idx == 0))

    def prow(label, value, dim=False):
        lines.append([(f"  {mod.pad_disp(label, 14)} {value}", DIM if dim else FG, None, None)])

    section("sec_actions")
    prow(s("row_check_update"), s("check_now"), dim=True)
    prow(s("row_service_toggle"), s("running"))
    prow(s("row_relogin"), s("relogin_hint"), dim=True)
    prow(s("row_add_account"), s("add_hint"), dim=True)
    section("sec_info")
    prow(s("row_version"), f"v{mod.VERSION}", dim=True)
    prow(s("row_autostart"), s("scheme_ondemand"))
    section("sec_settings")
    bool_items = [("auto_switch", "pol_auto_switch"), ("auto_continue", "pol_auto_continue"),
                  ("restart_daemon", "pol_restart_daemon"),
                  ("merge_sessions_on_switch", "pol_merge_sessions"), ("notify", "pol_notify")]
    cellw = COLS // 2
    for r in range(0, len(bool_items), 2):
        segs = []
        for ci, (key, lkey) in enumerate(bool_items[r:r + 2]):
            val = s("on") if cfg.get(key) else s("off")
            segs.append((f"  {mod.pad_disp(s(lkey), 14)} {val}", FG, None, ci * cellw))
        lines.append(segs)
    prow(s("pol_selection"), str(cfg.get("selection")))
    prow(s("pol_resume_backend"), str(cfg.get("resume_backend")))
    prow(s("pol_five_floor"), mod.fmt_floor(cfg.get("min_five_hour_remaining"), cfg))
    prow(s("pol_weekly_floor"), mod.fmt_floor(cfg.get("min_weekly_remaining"), cfg))
    prow(s("pol_continue_prompt"), repr(cfg.get("continue_prompt")))
    prow(s("pol_language"), s("lang_auto") if cfg.get("language") is None else str(cfg.get("language")).upper())
    lines.append([])
    lines.append([(s("loaded"), FG, None, None)])
    lines.append([(s("footer_help"), FG, None, None)])
    return lines


def _font_candidates(size):
    from PIL import ImageFont
    mono = None
    for p in ("/usr/local/share/fonts/JetBrainsMapleMono-NF-XX-XX-XX/JetBrainsMapleMono-Regular.ttf",
              "/usr/share/fonts/TTF/JetBrainsMono-Regular.ttf",
              "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf"):
        if os.path.exists(p):
            mono = ImageFont.truetype(p, size)
            break
    cjk = None
    for p in ("/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc",
              "/usr/share/fonts/noto-cjk/NotoSansCJK-Bold.ttc",
              "/usr/local/share/fonts/JetBrainsMapleMono-NF-XX-XX-XX/JetBrainsMapleMono-Regular.ttf"):
        if os.path.exists(p):
            try:
                cjk = ImageFont.truetype(p, size)
                break
            except Exception:
                continue
    return mono, cjk


def render(lines, out_path):
    from PIL import Image, ImageDraw
    size = 20
    mono, cjk = _font_candidates(size)
    if mono is None:
        raise SystemExit("no monospace font found; install JetBrains Mono / DejaVu Sans Mono")
    cell_w = int(round(mono.getlength("M")))
    cell_h = 28
    title_h, pad_x, pad_y = 38, 26, 14
    width = pad_x * 2 + COLS * cell_w
    height = title_h + pad_y * 2 + len(lines) * cell_h
    img = Image.new("RGB", (width, height), BG)
    draw = ImageDraw.Draw(img)
    draw.rectangle([0, 0, width, title_h], fill=(28, 35, 46))
    for i, color in enumerate([(255, 95, 86), (255, 189, 46), (39, 201, 63)]):
        cx = 22 + i * 22
        draw.ellipse([cx, title_h // 2 - 6, cx + 12, title_h // 2 + 6], fill=color)
    draw.text((pad_x + 70, title_h // 2 - 9), "codex-auto-switch — TUI (demo data)",
              font=mono, fill=(160, 175, 195))

    def font_for(ch):
        return cjk if (cjk is not None and ord(ch) > 0xFF) else mono

    for row_i, segs in enumerate(lines):
        y0 = title_h + pad_y + row_i * cell_h
        x = pad_x
        for text, fg, bg, start_col in segs:
            if start_col is not None:
                x = pad_x + start_col * cell_w
            seg_start = x
            for ch in text:
                if ch == "":
                    continue
                adv = cell_w * (2 if unicodedata.east_asian_width(ch) in "WF" else 1)
                if bg is not None:
                    draw.rectangle([x, y0, x + adv, y0 + cell_h], fill=bg)
                fnt = font_for(ch)
                try:
                    gw = fnt.getlength(ch)
                except Exception:
                    gw = adv
                draw.text((x + max(0, (adv - gw) // 2), y0 + 3), ch, font=fnt, fill=fg)
                x += adv
            del seg_start
    out_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(out_path)
    print(f"wrote {out_path} ({img.width}x{img.height})")


def main():
    import importlib.machinery, importlib.util
    with tempfile.TemporaryDirectory(prefix="cas-demo-") as td:
        env = build_fixture(Path(td))
        os.environ.update(env)
        loader = importlib.machinery.SourceFileLoader("cas", str(SCRIPT))
        spec = importlib.util.spec_from_loader("cas", loader)
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)
        cfg = mod.load_config()
        results, cands = mod.scan_candidates(cfg)
        if not any(q.get("ok") for q in results):
            raise SystemExit("demo fixture produced no usable accounts; check stub")
        lines = build_lines(mod, cfg, results, cands)
        render(lines, OUT)


if __name__ == "__main__":
    main()
