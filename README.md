# codex-auto-switch

[English](README.md) | [简体中文](README.zh-CN.md)

A Codex multi-account watchdog: on usage limits or degradation it switches
accounts and resumes your session, re-logs-in expired accounts automatically,
and can run each account in an isolated slot so they never interfere.

![TUI demo](docs/tui-demo.png)

## Features

- **Fully automatic account onboarding** — one command,
  `email---password---2FA`: creates the Moltskin browser profile, auto-fills
  password + TOTP, completes browser OAuth, and creates the official account
  card (in slot mode, straight into an isolated slot). SMS/email codes and
  CAPTCHAs pause for one manual step, then continue automatically.
- **Isolated runtime** — optional slot backend: one `bwrap` sandbox slot per
  account (below), with its own `CODEX_HOME`, machine-id, hostname, timezone
  and proxy, single-active daemon switching.
- **Degrade / limit detection** — event-driven detection of
  `usage_limit_exceeded` and "Selected model is at capacity"; `check` runs
  four probe layers (audio / latency / fingerprint / capability differential
  against a luna control). Flagged accounts are annotated, auto-disabled and
  excluded from selection.
- **Automatic switch & resume** — switches to the healthiest account,
  restarts the app-server daemon, dismisses the limit dialog and sends
  `continue` to Herdr panes (headless `codex exec resume` without Herdr).
  When every account is exhausted it notifies once and switches as soon as
  any quota frees up. Cross-account sessions can be migrated/merged so the
  native picker shows all history again.
- **Auto re-login & shelving** — expired logins are renewed via the browser
  profile (`g` one / `G` all). `z` shelves an account: web sign-out +
  server-side refresh-token revocation, card kept, excluded from candidates;
  unshelving re-logs it in automatically.
- **Quota overview & TUI** — `status` shows every account's 5h/7d remaining
  quota and reset times; the two-tab TUI (account cards + advice board /
  Settings) manages the pool, policies, checks and account ops.

## Isolation (slot backend, optional)

The default backend is `cc-switch` (shared `~/.codex`, no isolation). With
`"account_backend": "slot"`, each account gets its own slot under
`~/codex-slots/slot-XX/`:

- **Environment isolation**: inside a `bwrap` sandbox, a private
  `codex-home/` (auth, sessions, state DB), dual machine-ids (system +
  dbus), its own hostname and `TZ`/`LANG`; the host `~/.codex` and sibling
  slots are masked read-only, so slots cannot leak into each other.
- **Network isolation (fail-closed)**: per-slot proxy modes — `direct`
  (proxy vars unset), `shared` (shared proxy URL), `slot_gateway` (local
  sing-box gateway; OpenAI domains go only through that slot's upstream, no
  IPv6, no direct fallback). Missing/invalid config refuses to send any
  request instead of silently going direct.
- **Single-active switching**: only one slot's app-server daemon runs at a
  time. Switching stops and verifies the old slot, starts the new one,
  verifies `daemon version`, then atomically republishes the host control
  socket and `auth.json` symlink so existing clients reconnect.
- **Controlled session handoff**: between `share_sessions` slots, allowed
  sessions migrate on switch (plus full closed-session sync via `slot sync`
  and bulk host import via `slot import-host`). Between non-sharing slots
  nothing is copied and no summary is carried — the new slot starts fresh.
- **Native token handling**: slot auth lives only in the slot's
  `codex-home/auth.json`; quota uses `wham/usage` and refresh uses locked
  atomic writes — the CC Switch DB is never touched on this path.

```bash
codex-auto-switch slot add 'email---password---2FA'   # one shot: allocate slot + login + card
codex-auto-switch slot list                          # iso=bwrap · home=...
codex-auto-switch slot verify|activate|sync slot-01
codex-auto-switch slot import-host --dry-run         # preview importing host sessions
```

## How it works

```
rollout shows usage_limit_exceeded / capacity ─┐
                                                ├─► confirm quota ─► pick healthiest account
                                                │        ├─ found ─► switch + daemon restart + resume
                                                │        └─ none ─► notify once, wait for recovery
post-switch degrade check ─ degraded ─► annotate + disable ──┘
```

## Install

Requires Python 3.10+ (stdlib only), the [Codex CLI](https://github.com/openai/codex)
(ChatGPT login), and the [CC Switch](https://github.com/farion1231/cc-switch)
CLI/GUI. Auto re-login/onboarding also needs
[Moltskin](https://github.com/yushui2022/Moltskin-Browser).
Linux is the reference platform (systemd user units); see
[`packaging/macos/`](packaging/macos/) and
[`packaging/windows/install.ps1`](packaging/windows/install.ps1) for macOS/Windows.

```bash
git clone https://github.com/Sighthesia/codex-auto-switch.git
cd codex-auto-switch && ./install.sh   # installs script + units, enables the on-demand timer only
./codex-auto-switch status             # or just run it without installing
```

On-demand by default: a minutely timer starts the watchdog only while a
Codex client runs, and it exits after an idle grace period.

## Common commands

```bash
codex-auto-switch                  # bare: TUI on a TTY, watchdog loop otherwise
codex-auto-switch status [--watch|--json]
codex-auto-switch check [--all-slots]        # degrade check (per layer: check audio|latency|...)
codex-auto-switch pool list|detail|pin|enable|disable|unflag|shelve|unshelve|archive
codex-auto-switch switch <account>
codex-auto-switch sessions [--search term]   # cross-account sessions: resume <id>|merge
codex-auto-switch slot init|add|list|verify|activate|sync|import-host
codex-auto-switch config show|set <key> <value>
codex-auto-switch-relogin --auto --all       # re-login all expired accounts
codex-auto-switch-relogin --add 'email---password---2FA'
systemctl --user status codex-auto-switch    # service status (Linux)
```

Full keybindings, config keys and check details: `codex-auto-switch config show`
and the TUI Settings tab. Config lives in
`~/.config/codex-auto-switch/config.json` (hot-reloaded each cycle); state and
logs in `~/.local/state/codex-auto-switch/`.

## Notes

- Quotas go through the CC Switch CLI under a cross-process lock; every query
  may rotate the refresh token, so queries are cached/throttled internally —
  avoid hammering them concurrently yourself.
- Onboarding/re-login never uses device-code login; verification challenges
  pause for a manual step (timeout configurable).
- This tool manages only your own accounts; compliance is your responsibility.

## License

MIT
