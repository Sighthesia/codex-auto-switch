#!/usr/bin/env python3
"""Render docs/tui-demo.png: a screenshot of the real TUI on fake accounts.

Builds a throwaway HOME with a fake CC Switch database + OAuth store and a
stub `cc-switch` CLI returning canned quotas, then runs the actual program's
TUI under a pty at a fixed terminal size and renders the captured screen
cells (characters + attributes) to PNG with PIL. Rendering the real TUI —
instead of hand-mirroring its layout — keeps the image from drifting out of
sync with the UI. No real accounts, tokens, or network quota calls are
involved (the stub answers locally).

Requires: pillow, pyte   (pip install pillow pyte)
Usage: python3 tools/render_demo.py
"""
import base64, fcntl, glob, json, os, pty, select, sqlite3, struct, subprocess, sys, tempfile, termios, time, unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "codex-auto-switch"
OUT = ROOT / "docs" / "tui-demo.png"
COLS, ROWS = 150, 32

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
        # Point the degrade helper at the repo copy so its script date shows.
        "CODEX_AUTO_SWITCH_DEGRADE": str(ROOT / "tools" / "degrade-check.py"),
    }
    return env


def capture_screen(env):
    """Run the real TUI under a pty; return the settled pyte screen."""
    import pyte
    master, slave = pty.openpty()
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", ROWS, COLS, 0, 0))
    proc = subprocess.Popen(
        [sys.executable, str(SCRIPT), "tui"],
        stdin=slave, stdout=slave, stderr=slave, env=env, close_fds=True)
    os.close(slave)
    screen = pyte.Screen(COLS, ROWS)
    stream = pyte.ByteStream(screen)
    last_text, stable_since = "", time.time()
    try:
        deadline = time.time() + 30
        while time.time() < deadline:
            r, _, _ = select.select([master], [], [], 0.2)
            if r:
                try:
                    data = os.read(master, 65536)
                except OSError:
                    break
                if not data:
                    break
                stream.feed(data)
            text = "\n".join(screen.display)
            if text == last_text:
                # Settled: all demo accounts rendered and screen unchanged
                # for 3 s (background version/SMS probes have filled in).
                if ("alice@example.com" in text and "frank@example.com" in text
                        and time.time() - stable_since > 3.0):
                    break
            else:
                last_text, stable_since = text, time.time()
            if proc.poll() is not None:
                break
        text = "\n".join(screen.display)
        if "alice@example.com" not in text or "frank@example.com" not in text:
            raise SystemExit("TUI capture never rendered the demo accounts; "
                             "check the stub/environment")
        return screen
    finally:
        try:
            os.write(master, b"q")
            proc.wait(timeout=5)
        except Exception:
            proc.kill()
        os.close(master)


BG = (13, 17, 23)
DEFAULT_FG = (201, 209, 217)
ANSI16 = {
    "black": (72, 79, 88), "red": (229, 83, 83), "green": (63, 185, 80),
    "yellow": (224, 174, 76), "blue": (88, 166, 255), "magenta": (188, 140, 255),
    "cyan": (57, 197, 207), "white": (201, 209, 217),
    "brightblack": (110, 118, 129), "brightred": (255, 123, 114),
    "brightgreen": (86, 211, 100), "brightyellow": (240, 199, 94),
    "brightblue": (121, 192, 255), "brightmagenta": (211, 139, 247),
    "brightcyan": (86, 211, 222), "brightwhite": (240, 246, 252),
}


def _resolve(color, is_fg):
    """pyte color (name / '#rrggbb' / 'default') -> RGB tuple."""
    if color in (None, "default"):
        return DEFAULT_FG if is_fg else BG
    if isinstance(color, str) and color.startswith("#"):
        return tuple(int(color[i:i + 2], 16) for i in (1, 3, 5))
    if color in ANSI16:
        return ANSI16[color]
    return DEFAULT_FG if is_fg else BG


def _font_candidates(size):
    from PIL import ImageFont

    def mono_path(bold):
        names = (["JetBrainsMono-Bold.ttf", "JetBrainsMapleMono-Bold.ttf",
                  "DejaVuSansMono-Bold.ttf"] if bold else
                 ["JetBrainsMono-Regular.ttf", "JetBrainsMapleMono-Regular.ttf",
                  "DejaVuSansMono.ttf"])
        for pat in ("/usr/share/fonts/TTF/", "/usr/local/share/fonts/JetBrainsMapleMono-NF-XX-XX-XX/",
                    "/usr/share/fonts/truetype/dejavu/"):
            for n in names:
                p = pat + n
                if os.path.exists(p):
                    return ImageFont.truetype(p, size)
        return None

    def cjk_font(bold):
        # Pick the SC face out of the Noto CJK collection (index 0 is JP).
        want = "Bold" if bold else "Regular"
        for p in sorted(glob.glob("/usr/share/fonts/noto-cjk/NotoSansCJK-*.ttc")
                        + glob.glob("/usr/share/fonts/opentype/noto/NotoSansCJK-*.ttc")):
            for idx in range(8):
                try:
                    f = ImageFont.truetype(p, size, index=idx)
                except Exception:
                    break
                fam, style = f.getname()
                if fam.endswith("SC") and style == want:
                    return f
        for p in ("/usr/local/share/fonts/JetBrainsMapleMono-NF-XX-XX-XX/JetBrainsMapleMono-Regular.ttf",):
            if os.path.exists(p):
                return ImageFont.truetype(p, size)
        return None

    return {"mono": mono_path(False), "mono_bold": mono_path(True),
            "cjk": cjk_font(False), "cjk_bold": cjk_font(True)}


def _cells_of_line(line):
    """Yield (x, Char) for a pyte buffer line (dict- or list-backed)."""
    if isinstance(line, dict):
        for x in sorted(line):
            yield x, line[x]
    else:
        for x, ch in enumerate(line):
            yield x, ch


def render(screen, out_path):
    from PIL import Image, ImageDraw
    size = 20
    fonts = _font_candidates(size)
    if fonts["mono"] is None:
        raise SystemExit("no monospace font found; install JetBrains Mono / DejaVu Sans Mono")
    cell_w = int(round(fonts["mono"].getlength("M")))
    cell_h = 28
    title_h, pad_x, pad_y = 38, 26, 14
    width = pad_x * 2 + COLS * cell_w
    height = title_h + pad_y * 2 + ROWS * cell_h
    img = Image.new("RGB", (width, height), BG)
    draw = ImageDraw.Draw(img)
    draw.rectangle([0, 0, width, title_h], fill=(28, 35, 46))
    for i, color in enumerate([(255, 95, 86), (255, 189, 46), (39, 201, 63)]):
        cx = 22 + i * 22
        draw.ellipse([cx, title_h // 2 - 6, cx + 12, title_h // 2 + 6], fill=color)
    draw.text((pad_x + 70, title_h // 2 - 9), "codex-auto-switch — TUI (demo data)",
              font=fonts["mono"], fill=(160, 175, 195))

    def font_for(ch, bold):
        # Box/block-drawing glyphs (rails, bars) come from the intended
        # monospace face; the CJK font's full-block forms would swamp cells.
        if ord(ch) > 0xFF and not (0x2500 <= ord(ch) <= 0x259F) and fonts["cjk"] is not None:
            return fonts["cjk_bold"] if (bold and fonts["cjk_bold"] is not None) else fonts["cjk"]
        if bold and fonts["mono_bold"] is not None:
            return fonts["mono_bold"]
        return fonts["mono"]

    buffer = screen.buffer
    rows = [buffer[y] for y in sorted(buffer)] if isinstance(buffer, dict) else buffer
    for row_i, line in enumerate(rows[:ROWS]):
        y0 = title_h + pad_y + row_i * cell_h
        for x, ch in _cells_of_line(line):
            text = ch.data
            if text in ("", "\x00"):
                continue  # second half of a wide char
            adv = cell_w * (2 if unicodedata.east_asian_width(text[0]) in "WF" else 1)
            px = pad_x + x * cell_w
            fg = _resolve(getattr(ch, "fg", "default"), True)
            bg = _resolve(getattr(ch, "bg", "default"), False)
            if getattr(ch, "reverse", False):
                fg, bg = bg, fg
            if bg != BG:
                draw.rectangle([px, y0, px + adv, y0 + cell_h], fill=bg)
            if text == " ":
                continue
            if text == "▌":
                # Selection rail: draw as a thin rule, not the font's block.
                draw.rectangle([px, y0, px + max(2, cell_w // 3), y0 + cell_h], fill=fg)
                continue
            fnt = font_for(text[0], getattr(ch, "bold", False))
            try:
                gw = fnt.getlength(text)
            except Exception:
                gw = adv
            draw.text((px + max(0, (adv - gw) // 2), y0 + 3), text, font=fnt, fill=fg)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(out_path)
    print(f"wrote {out_path} ({img.width}x{img.height})")


def main():
    with tempfile.TemporaryDirectory(prefix="cas-demo-") as td:
        env = build_fixture(Path(td))
        screen = capture_screen(env)
        render(screen, OUT)


if __name__ == "__main__":
    main()
