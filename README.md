# codex-auto-switch

[English](README.md) | [简体中文](README.zh-CN.md)

Automatic Codex account onboarding and verification, automatic account
switching with session resume on usage limits or degradation, automatic
re-login when a login expires, optional isolated slots so each account runs
independently in its own isolated environment, and account shelving.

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
  against a luna control; connectivity reuses fingerprint responses without
  extra requests). Flagged accounts are annotated, auto-disabled and
  excluded from selection.
- **Automatic switch & resume** — switches to the healthiest account,
  restarts the app-server daemon, dismisses the limit dialog and sends
  `continue` to Herdr panes (headless `codex exec resume` without Herdr).
  When every account is exhausted it notifies once and switches as soon as
  any quota frees up. Cross-account sessions can be migrated/merged so the
  native picker shows all history again.
- **Auto re-login & shelving** — expired logins are renewed via the browser
  profile (`g` one / `G` all expired). `z` shelves an account: web sign-out +
  server-side refresh-token revocation, card kept, excluded from candidates;
  unshelving re-logs it in automatically.
- **Quota overview, audit report & TUI** — `status` shows every account's
  5h/7d remaining quota and reset times; `pool report` (TUI Report tab) audits
  dead accounts (including archived and shelved), groups them by isolation /
  egress / plan, and flags accounts marked within the same 30-minute window
  as collateral suspicion; the two-tab TUI (account cards + overview table /
  Settings) manages the pool, policies, checks and account ops.

## Dependencies and why

| Dependency | When needed | Role / why this choice |
|---|---|---|
| Python 3.10+ (stdlib only) | always | Single file, zero dependencies: easy to audit, port, and fork |
| [Codex CLI](https://github.com/openai/codex) (ChatGPT login) | always | The actual client: it owns the daemon and session rollouts |
| [CC Switch](https://github.com/farion1231/cc-switch) CLI/GUI | depends on backend (below) | Official accounts never join its failover queue, so the cc-switch backend must switch/query through its CLI and it owns token rotation; the slot backend only reads it for the relay-pause signal and legacy statistics |
| [Moltskin](https://github.com/yushui2022/Moltskin-Browser) | onboarding/re-login/shelving | One browser profile per account enables automatic web login (password+TOTP) + browser OAuth; device-code login is unavailable for Team accounts, so it is never used |
| [Herdr](https://herdr.dev) | optional | Enables in-pane resume; without it, headless `codex exec resume` is used |
| `bwrap` | required for slot backend (Linux) | Namespace isolation: private `CODEX_HOME` / machine-id / hostname |
| `sing-box` | optional (slot `slot_gateway` egress mode only) | Per-slot egress gateway; the `shared` egress mode does not need it |
| Bun + `lmfpd` | optional (fingerprint layer) | Official Dubias fingerprint CLI via `bunx lmfpd@latest`; missing it only affects that layer |

### The role of CC Switch and choosing a backend

- `account_backend: "cc-switch"` (default): **core dependency**. Accounts, quotas, switching, the OAuth store and token rotation all use CC Switch as the single source of truth, driven through `cc-switch provider quota/switch`.
- `account_backend: "slot"`: accounts, quotas, switching, re-login and tokens are native to each slot (slot `auth.json` + `wham/usage` + `slot_activate`), never through the CC Switch CLI; CC Switch is still **read-only** in two places:
  1. **Relay-pause signal**: `pause_on_non_official` reads CC Switch's current provider card to detect a non-official provider.
  2. **Legacy statistics**: `slot import-legacy`, `pool report` and `pool detail` read pre-slot accounts/history from the CC Switch DB/OAuth store.
- Both backends always need Python and the Codex CLI; onboarding/re-login/shelving also need Moltskin.

### What happens when CC Switch is switched to a relay?

No conflict — the watcher pauses itself (`pause_on_non_official: true` by default):

- When CC Switch's current card is non-official (relay/custom), the whole cycle pauses: no quota queries, degrade checks, marking or automatic switching, and rollout offsets advance so relay-era events cannot fire stale triggers after switching back; it resumes automatically once an official card is current again. Manual switches (TUI confirm / `switch`) still work.
- During the pause you can run plain `codex resume <id>` directly (a lightweight `~/.local/bin/codex` shim; all other subcommands and `--last` pass straight through to `/usr/bin/codex`, and `CODEX_AUTO_SWITCH_CODEX_SHIM=0` disables it):
  - Default `resume_on_relay_via: "relay"`: copies the freshest complete thread lineage into host `~/.codex` (never deletes slot files; backs up the DB first), repairs a stale `threads.rollout_path`, and binds that row's `model_provider` to the current relay provider (Codex itself refuses cross-provider resume and would otherwise try official auth), then resumes natively on the relay without consuming GPT account quota. Falls back to the slot path automatically if host materialization fails.
  - To resume with a slot's official GPT account instead: pass `--via slot` (e.g. `codex resume <id> --via slot`) or run `codex-auto-switch config set resume_on_relay_via slot` (also in TUI Settings). Slot mode launches with that slot's `CODEX_HOME` + `--no-daemon` and its `auth.json`.
  - On an official card it uses the normal daemon and materializes the thread into the active slot on demand.
  - Equivalent entries: `codex-auto-switch resume <id or title> [--via relay|slot]` (alias of `sessions resume`, supports prefixes/titles) and Enter in the TUI Sessions tab.
- The `slot` backend additionally unpublishes the host control socket/`auth.json` symlinks and stops the active slot daemon so host Codex uses the relay config CC Switch wrote; the `cc-switch` backend only stops automatic actions (daemon/`~/.codex` config are owned by CC Switch/Codex anyway).
- With `false`, automatic switching could overwrite the relay config back to an official card, so keep it enabled.

## Platform support and install

Core logic (quota queries, switching, rollout parsing, TUI) is
cross-platform; only service management, client detection, locking and
notifications differ, behind platform helpers:

| Platform | Service management | Client detection | Verified |
|---|---|---|---|
| Linux | systemd user units (`install.sh`) | `/proc` scan | reference platform, tested |
| macOS | launchd templates in [`packaging/macos/`](packaging/macos/) | `pgrep`/`ps` | code paths reviewed, not run on real hardware |
| Windows | Task Scheduler ([`packaging/windows/install.ps1`](packaging/windows/install.ps1)) | PowerShell CIM query | code paths reviewed, not run on real hardware |

```bash
# Linux
git clone https://github.com/Sighthesia/codex-auto-switch.git
cd codex-auto-switch && ./install.sh   # installs the main script + 3 tools + units, enables the on-demand timer only
./codex-auto-switch status             # or just run it without installing (also on macOS/Windows)
# macOS: bootstrap the two launchd units per packaging/macos/*.plist
# Windows: powershell -ExecutionPolicy Bypass -File packaging\windows\install.ps1
```

On-demand by default: a minutely timer starts the watchdog only while a
Codex client runs, and it exits after an idle grace period instead of
residing permanently. For always-on instead, run
`systemctl --user enable --now codex-auto-switch.service` (Linux) and set
`exit_when_idle: false` in the config.

## Common commands

```bash
codex-auto-switch                  # bare: TUI on a TTY, watchdog loop otherwise
codex-auto-switch status [--watch|--json]
codex-auto-switch check [--all-slots]        # degrade check (per layer: check audio|latency|...)
codex-auto-switch pool list|detail|pin|enable|disable|unflag|shelve|unshelve|archive
codex-auto-switch pool report [--days 30] [--json]   # audit: dead accounts (incl. archived), egress + collateral-mark correlation
codex-auto-switch switch <account>
codex resume <id> [--via relay|slot]           # native resume via ~/.local/bin/codex shim (defaults to current relay)
codex-auto-switch resume <id or title> [--via relay|slot] [--dry-run]  # equivalent entry (alias of sessions resume)
codex-auto-switch sessions [--search term]   # cross-account sessions: resume <id>|merge
codex-auto-switch slot init|add|list|verify|activate|sync|import-host|import-legacy
codex-auto-switch config show|set <key> <value>
codex-auto-switch-relogin --auto --all       # re-login all expired accounts
codex-auto-switch-relogin --add 'email---password---2FA'
systemctl --user status codex-auto-switch    # service status (Linux)
```

Full keybindings: the TUI Settings tab. State and logs live in
`~/.local/state/codex-auto-switch/` (slot root overridable via
`CODEX_SLOTS_DIR`).

## How it works

```
rollout shows usage_limit_exceeded / capacity ─┐
                                                ├─► confirm quota ─► pick healthiest account
                                                │        ├─ found ─► switch + daemon restart + resume
                                                │        └─ none ─► notify once, wait for recovery
post-switch degrade check ─ degraded ─► annotate + disable ──┘
```

## Isolation (slot backend, optional)

The trade-off between the two backends:

| | `cc-switch` (default) | `slot` (optional, Linux) |
|---|---|---|
| Isolation | none: shared `~/.codex`, `auth.json`, state DB | private `codex-home` + sandbox per account, mutually invisible |
| Account/quota source | CC Switch CLI and its token store | slot-local `auth.json` + `wham/usage` (CC Switch read-only for relay-pause signal + legacy stats) |
| Switching | `provider switch` + daemon restart | stop old slot, start new one, atomically republish host symlinks |
| Fit | simple, fully coexists with CC Switch | many accounts without cross-talk, or per-account proxy egress needed |

Switching back to `cc-switch` never touches slot data; slots are Linux-only
(`bwrap`), so other platforms should use the default backend. With
`"account_backend": "slot"`, each account gets its own slot under
`~/codex-slots/slot-XX/`:

- **Environment isolation**: inside a `bwrap` sandbox, a private
  `codex-home/` (auth, sessions, state DB), dual machine-ids (system +
  dbus), its own hostname and `TZ`/`LANG`; the host `~/.codex` and sibling
  slots are masked read-only, so slots cannot leak into each other.
- **Network isolation (fail-closed)**: per-slot proxy modes — `direct`
  (proxy vars unset), `shared` (shared egress URL, i.e. shared proxy), `slot_gateway` (local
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
- **Global single session store** (`slot_global_session_store`, default on):
  sharing slots symlink `codex-home/sessions` and `archived_sessions` into
  one shared directory (`~/codex-slots/shared/sessions`), while each slot
  keeps its own `auth.json`, daemon, state DB and proxy. Plain rollouts are
  referenced in place (zero copy); fork chains are flattened once into a
  single self-contained canonical rollout in the shared store, and slots only
  register local `threads` index rows. Switching accounts no longer
  duplicates tens of GB of rollout copies per slot. Private slots
  (`--no-share-sessions`) and host `~/.codex/sessions` stay separate
  directories; setting `--no-share-sessions` on a linked slot detaches it to
  a fresh empty private directory without touching shared data. Inspect or
  convert existing slots with `codex-auto-switch slot global-sessions`
  (dry-run) and `codex-auto-switch slot global-sessions --apply` (stops and
  restarts running slot daemons; backs up slot DBs first).
- **Native token handling**: slot auth lives only in the slot's
  `codex-home/auth.json`; quota uses `wham/usage` and refresh uses locked
  atomic writes — the CC Switch DB is never touched on this path (only
  two read-only uses remain: relay-pause signal and legacy statistics).

```bash
codex-auto-switch slot add 'email---password---2FA'   # one shot: allocate slot + login + card
codex-auto-switch slot list                          # iso=bwrap · home=...
codex-auto-switch slot verify|activate|sync slot-01
codex-auto-switch slot import-host --dry-run         # preview importing host sessions
codex-auto-switch slot import-legacy --dry-run       # preview importing pre-slot accounts (with check history) as archived for stats
```

## Configuration in brief

Config file: `~/.config/codex-auto-switch/config.json` on Linux/macOS,
`%APPDATA%\codex-auto-switch\config.json` on Windows (override with
`CODEX_AUTO_SWITCH_CONFIG`). The watcher hot-reloads it every cycle, so no
restart is needed. No file = built-in defaults; `config show` prints the
effective values. Only the most-used groups are summarized here (full keys
and defaults: `config show` or the TUI Settings tab):

| Group | Key keys | What they control |
|---|---|---|
| Switching policy | `auto_switch_on_limit` (on), `auto_switch_on_capacity` (on), `auto_switch_on_degraded` (off: annotate + disable only, no switch), `selection`, `min_five_hour_remaining` / `min_weekly_remaining` floors, `pinned_account` | when to switch and to whom |
| Resume | `auto_continue`, `continue_prompt`, `merge_sessions_on_switch`, `resume_backend` (`auto/herdr/exec/none`) | how sessions reconnect after a switch |
| Detection | `degrade_check_on_switch`, `degrade_check_layers`, `degrade_check_max_concurrent` (default 2), `degrade_check_min_interval_sec` (900 s) | strength and throttling of post-switch degrade checks |
| Account pool | `accounts.<account>.enabled/priority/…`, `pool enable/disable/pin` | per-account enable, priority and floor overrides |
| Backend/isolation | `account_backend` (`cc-switch`/`slot`), `slot_proxy_mode_default`, `slot_shared_proxy_url`, `slot_share_sessions_default`, `slot_global_session_store` | slot mode only; see the isolation section |
| UI | `notify`, `language` (`zh`/`en`/auto), `tui_live_refresh_sec` | notifications and TUI language/refresh |

Onboarding/re-login and degrade-check parameters are not hardcoded in the
main config: each helper publishes them via `--describe` and the TUI renders
them in Settings (see Development below).

```json
{
  "continue_prompt": "Continue the previous work, report progress first",
  "selection": "combined",
  "min_five_hour_remaining": 20,
  "accounts": { "you@example.com": { "enabled": true, "priority": 1 } }
}
```

## Development and forking

- **Layout**: the main program is the single stdlib-only file
  `codex-auto-switch` in the repo root; `tools/` holds standalone helpers —
  `relogin-moltskin.py` (onboarding/re-login/shelving),
  `degrade-check.py` (degrade detection), `slot-gateway.py` (sing-box
  gateway rendering), `slot-probe.py` (isolation probes). `install.sh`
  installs them as same-named commands; the main program can override their
  paths via env vars such as `CODEX_AUTO_SWITCH_DEGRADE`.
- **Parameters live in the helpers**: each helper publishes a JSON schema
  via `--describe`, cached by the main program and rendered into the TUI
  Settings. Add/rename a parameter in the helper script only — never keep a
  second copy in the main program. A helper that resolves slot proxies must
  carry the slot proxy keys in its own config whitelist, or slot mode
  fail-closes.
- **Invariants not to break** (read [`AGENTS.md`](AGENTS.md) before changing
  behavior): in the default backend CC Switch is the single source of truth
  for accounts/quotas — the watcher never writes its DB or rotates tokens
  (only the re-login helper may, under locks + backup); quota queries are
  serialized under a cross-process lock; sessions/state are never shared
  between slots; daemon restarts are verified and live sockets are never
  unlinked; no real account IDs, emails, tokens or local paths in the repo.
- **Verify before committing**: at least
  `python3 -m py_compile codex-auto-switch && ./codex-auto-switch status`
  plus `CODEX_AUTO_SWITCH_CONFIG=/tmp/test.json ./codex-auto-switch --once --dry-run`;
  after editing the main script, re-run `./install.sh` and restart the
  service for it to take effect.
- Everything else — dev conventions, subcommand details, the slot directory
  contract and acceptance criteria — is in the repo-root
  [`AGENTS.md`](AGENTS.md); slot design detail in `.specs/slot-isolation.md`.

## UI terminology

- **Moltskin** = the browser profile manager (used for onboarding/re-login/shelving).
- **Resume** = in-pane resume via Herdr (`resume_backend=herdr`); without Herdr, headless `codex exec resume` is used.
- **Shared egress** = the shared network proxy of slot proxy mode `shared` — not conversation sharing, which is controlled by `share_sessions`.

## Notes

- Quotas go through the CC Switch CLI under a cross-process lock; every query
  may rotate the refresh token, so queries are cached/throttled internally —
  avoid hammering them concurrently yourself.
- Onboarding/re-login never uses device-code login; verification challenges
  pause for a manual step (timeout configurable).
- This tool manages only your own accounts; compliance is your responsibility.

## License

MIT
