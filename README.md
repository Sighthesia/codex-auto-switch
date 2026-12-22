# codex-auto-switch

[English](README.md) | [简体中文](README.zh-CN.md)

Automatically switch Codex (ChatGPT OAuth) accounts in [CC Switch](https://github.com/farion1231/cc-switch)
when the current account hits its usage limit, restart the Codex app-server
daemon, and resume the interrupted session(s) — including the case where no
account has quota left yet.

**Auto-switching is the point.** The all-accounts quota view (`status`) is a
supporting feature so you can see why a switch happened (and to whom).

![codex-auto-switch TUI with demo accounts](docs/tui-demo.png)

*TUI with demo (fake) accounts, rendered by `tools/render_demo.py`.*

> Why a separate tool? CC Switch has no native way to rotate official
> ChatGPT accounts: official accounts do not join the failover queue
> ([docs](https://github.com/farion1231/cc-switch/blob/main/docs/user-manual/en/4-proxy/4.3-failover.md),
> [issue #8077](https://github.com/farion1231/cc-switch/issues/8077) is still
> open), and its "quota protection"
> ([PR #8395](https://github.com/farion1231/cc-switch/commit/aa42a93d52b2b18d26e58e9b7872a3966738f6e2))
> only *pauses* official requests routed through its local proxy — it never
> switches accounts. This watcher drives CC Switch through its own CLI, so
> CC Switch stays the single source of truth for accounts and quotas.

## Features

- **Event-driven detection** — watches registered Codex sessions for a
  completed turn failing with `usage_limit_exceeded`
  (`event_msg` / `task_complete` in the rollout file), corroborated by the
  terminal pane's limit dialog and by CC Switch quota (current account at
  100%). No blind quota polling, no false triggers from chat text.
- **Automatic failover** — picks the healthiest official account
  (lowest 5-hour, then lowest 7-day utilization), switches with
  `cc-switch provider switch`, restarts `codex app-server daemon`, then
  dismisses the limit dialog and sends `continue` to each affected
  [Herdr](https://github.com/herdrdev/herdr) pane. Every successful switch
  (automatic or manual) also fires a desktop notification naming the new
  account and its quota, subject to the `notify` toggle.
- **No-account waiting** — if every account is exhausted, it notifies once
  (desktop notification) and re-checks every 2 minutes; as soon as any
  account's quota frees up it switches and resumes automatically.
- **Degrade check** — `codex-auto-switch check` (a thin wrapper around the
  standalone `codex-auto-switch-degrade` detector) probes the current account
  for model degradation in four layers: connectivity (per-model latency and
  overload errors), audio (a 1-second WAV `input_audio` sent to GPT-6.3 Astra; a
  "not supported by this model" 400 means the request was routed to the non-audio
  luna pool -> degraded, and the later layers are skipped), fingerprint (Dubias
  number sampling judged by the official
  `lmfpd` CLI, with a luna control), and capability (luna vs flagship on the
  same questions; Astra >= 6.3 is probed at `reasoning.effort=disabled` — the
  wire value of GPT-6.3 Astra's persistent effort — while the luna control
  stays at `medium`; a degraded account routed to the luna pool rejects
  `disabled` with `unsupported_value`, and a flagged account returns
  `server_is_overloaded`). "Selected model is at
  capacity" (Codex's wording for `server_is_overloaded`) means the account has
  been flagged: the detector marks it degraded, and the watcher
  detects that error in rollouts/panes (or a degraded after-switch check),
  records the account as flagged for 6 h, annotates and auto-disables it in
  the pool config (`enabled:false` with `disabled_reason`/`disabled_at`,
  displayed as e.g. `Disabled·degraded` / `已停用·降智` in status, TUI and
  pool), switches to the best unflagged usable account and resumes the
  affected sessions. A working pane showing the explicit capacity retry
  banner ("Reconnecting... · Selected model is at capacity") triggers the
  same flag immediately without waiting for `task_complete`. Manual `check`
  / TUI checks apply the same annotation and auto-disable on a degraded
  verdict; re-enabling the account (`pool enable` or TUI Space) restores it
  as a candidate but keeps the mark (`已标记·降智` / `Marked·degraded`), and
  only `pool unflag <account>` (CLI only) clears the mark and flag; a fresh
  detection re-marks it. Run the full check or a single layer manually; every probe is
  serial, checks are single-flight per account across watcher/TUI/CLI
  (per-account lock files and per-account `degrade_check_min_interval_sec`,
  default 900 s between check starts; manual CLI/TUI/batch checks bypass the
  interval but still share the per-account lock and concurrency cap), and
  different slots may run
  concurrently up to `degrade_check_max_concurrent` (default 2; global
  permit pool). Probe starts are paced globally across processes by
  `degrade_check_request_interval_sec` (default 2 s); a skipped check sends
  no requests. `check --all-slots` checks every enabled slot with a stored
  token concurrently and prints one summary. The TUI Accounts-tab advice
  board (`Concurrency` chip), `status`, `check --concurrency [--json]` and
  batch output show the
  current running count/limit, running accounts with trigger, and the
  persisted historical peak (with time and accounts); accounts being
  checked show `⏳ checking` on their TUI card. After each
  successful switch the configured plan (`auto` = newest astra/sol flagship,
  `manual` = ticked models) is auto-checked against the luna control (full
  five-layer check by default) in the background — notify + evidence under
  `~/.local/state/codex-auto-switch/checks/`; a degraded verdict is handed to
  the watcher, which flags the account and switches away. Probe tokens are read-only (current Codex account by default;
  `--source pi` uses pi's openai-codex token). Probe/verdict logic lives in
  its own stdlib-only script (`tools/degrade-check.py`, installed as
  `codex-auto-switch-degrade`) so detection methods can be edited and shipped
  independently of the watcher/TUI.
- **Resume notifications** — the switch notification lists the resumed
  session(s) (title + short id); a second notification fires only after a
  new rollout `task_complete` event for a Herdr pane (or when a headless
  `codex exec resume` process exits), with separate notices for repeated
  limit hits / clearly-not-started / timeout, so a long-running resume does
  not look broken and is not announced early.
- **Cross-account sessions** — Codex's native picker only shows sessions
  created by the current account. `codex-auto-switch sessions` lists and
  resumes sessions across all accounts, and `sessions merge` clears the
  creator tags (skipping open/recent sessions, with a backup ledger and
  rollback) so the native picker shows everything again. The watcher can
  do this automatically after every switch (`merge_sessions_on_switch`).
- **Quota overview** — `codex-auto-switch status` prints every official
  account's 5-hour and 7-day utilization with reset times (local time +
  countdown). `--watch` refreshes it in place; `--json` is machine-readable.
  (The CC Switch CLI only offers per-provider quota queries; this fills the
  aggregate-view gap.)
- **Automatic re-login** — the TUI Accounts-tab `G` shortcut (all expired) /
  `g` (selected account) or
  `tools/relogin-moltskin.py --auto --all` drives the Moltskin browser
  profile named after each account: it first completes the ChatGPT web
  login with the profile's stored password/TOTP when the session expired,
  then runs the same browser OAuth flow CC
  Switch uses (no device-code login; Team workspaces supported), validates
  identity, and atomically updates the CC Switch OAuth store with backup/CAS
  checks while temporarily restarting the CC Switch GUI. A clipboard mode
  consumes the authorize link copied by CC Switch GUI. `--add
  email---password---2FA` creates the Moltskin profile, performs the
  ChatGPT login (pause for manual SMS/email/CAPTCHA verification), and adds
  the account + official card to CC Switch. Since CC Switch 4.0.56 no longer
  auto-creates the card from OAuth-store changes, `--add` creates the card
  directly (GUI stopped, locks, DB backup) and reuses/repairs an existing
  OAuth-only account with the same email; `--ensure-cards` backfills missing
  cards. The TUI exposes both on the Accounts tab (`a` or the bottom add
  row for a new account, `g` to re-login the selected account, `G` for all
  expired accounts); the account helper
  publishes its configurable parameters via `--describe` and the TUI renders
  them directly in Settings → Account Ops.
- **Single-source quota and token safety** — quotas come only from
  `cc-switch provider quota`; live scans are serialized with a cross-process
  `quota.lock`, and the watch service forces one fresh check on every start
  and seeds the decision ledger from it. In the default `smart` refresh
  mode, switch decisions rank candidates from that cached ledger and live-
  verify only the chosen account before switching (one query instead of all
  cards); exhausted accounts wait for the reset of the window that blocks
  them (5h, weekly, or the configured floors) and only that account is
  re-queried when due. `live` mode restores full per-decision scans with
  `quota_rescan_min_sec` burst reuse. Quota-tier parsing handles 30-day-only
  business workspaces.
- **Daemon lifecycle** — every switch restart is verified with
  `daemon version` (stop/start fallback); a failed `daemon restart` is
  never masked by a pre-existing unmanaged app server: if the CLI reports
  "not managed", only the `app-server --managed-daemon` process owning the
  control socket is terminated and a fresh managed daemon is started. Live
  daemon/updater sockets are never unlinked; the systemd unit uses
  `KillMode=process` so watcher lifecycle cannot kill the Codex daemon;
  panes stuck on reconnect banners get the daemon ensured and Ctrl+R at
  most once a minute. A current account found in `flagged_accounts` (even
  when written by another process, e.g. a manual check) is switched away
  from on the next watcher cycle with its annotated reason preserved.
- **Guards** — single-instance lock, per-pane trigger cooldown, max
  3 switches/hour, dry-run mode.
- **On-demand** — by default the watcher is not resident at login: a
  minutely timer starts it when Codex launches, and it exits once no Codex
  client has been seen for a grace period.
- **Configurable** — account pool enable/disable and pinning, per-account
  quota floors, candidate selection strategy, custom resume prompt,
  daemon-restart and notification toggles. Config hot-reloads each cycle;
  no service restart needed to change policy. An interactive `tui` manages
  accounts and policy on one screen.

## How it works

```
rollout task_complete (usage_limit_exceeded) ─┐
pane shows usage-limit dialog ─────────────────┼─► confirm via
                                                │   cc-switch quota = 100%
                                                ▼
                              scan all official accounts
                               ├─ usable ─► switch ─► daemon restart
                               │                └─► dismiss dialog ─► "continue"
                               └─ none ─► notify ─► wait ─► recheck ─► (loop)
```

## Requirements

- Python 3.10+ (standard library only) on Linux, macOS, or Windows
- [CC Switch](https://github.com/farion1231/cc-switch)
  - CLI on `PATH` (developed/tested against 5.13.0): quota queries,
    switching, account/token store operations
  - Desktop GUI (tested 4.0.54): owns the account provider store and browser
    login flow; auto re-login restarts it if running so its in-memory token
    cache stays in sync
- Codex CLI (official, ChatGPT login) on `PATH` (tested 0.177.4 with the
  0.178.0 managed app-server daemon)
- For automatic re-login (TUI `g`/`G` shortcuts or `tools/relogin-moltskin.py`):
  [Moltskin](https://github.com/yushui2022/Moltskin-Browser) browser with one
  profile named exactly after each account email, and its local API service
  (started automatically via `moltskin --serve` when absent). Clipboard mode
  additionally needs `wl-paste` (wl-clipboard) or `xclip`. `--auto` needs no
  CC Switch GUI clicks; it reuses OAuth PKCE/callback on `localhost:1455`.
  Tested on Linux; on macOS/Windows auto mode does not restart a running
  CC Switch GUI, so close it first or use clipboard mode
- Linux service install uses systemd user units (`codex-auto-switch.service`
  with `KillMode=process`, `-ensure.service`, `.timer`). macOS uses launchd
  templates in `packaging/macos/`; Windows uses Task Scheduler
  (`packaging/windows/install.ps1`)
- Optional: [Herdr](https://herdr.dev) for seamless in-TUI auto-continue
  (without it, sessions are continued headlessly via `codex exec resume`);
  desktop notifications via `notify-send` (Linux), `osascript` (macOS), or
  a PowerShell toast (Windows), all best-effort

## Platform support

The core logic (CC Switch quota/switch via CLI, rollout-event parsing,
status/TUI) is platform-neutral. Only service management, client-process
detection, locking, and notifications differ:

| Platform | Service management | Client detection | Tested |
|---|---|---|---|
| Linux | systemd user units (`install.sh`) | `/proc` scan | ✅ this is the reference platform |
| macOS | launchd templates in `packaging/macos/` | `pgrep`/`ps` | Code paths reviewed, not run on real hardware |
| Windows | Task Scheduler (`packaging/windows/install.ps1`) + detached watcher process | PowerShell CIM process query | Code paths reviewed, not run on real hardware |

## Install

```bash
git clone https://github.com/Sighthesia/codex-auto-switch.git
cd codex-auto-switch
./install.sh        # installs script + units, enables the on-demand timer
```

Or run it without installing: `./codex-auto-switch status`

### macOS

```bash
cp codex-auto-switch ~/.local/bin/codex-auto-switch && chmod +x ~/.local/bin/codex-auto-switch
mkdir -p ~/.local/state/codex-auto-switch ~/Library/LaunchAgents
printf '{\n "exit_when_idle": true\n}\n' > ~/.config/codex-auto-switch/config.json  # mkdir -p its dir first
for f in packaging/macos/com.sighthesia.codex-auto-switch*.plist; do
  sed "s/REPLACE_ME/$USER/g" "$f" > ~/Library/LaunchAgents/"$(basename "$f")"
done
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.sighthesia.codex-auto-switch.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.sighthesia.codex-auto-switch-ensure.plist
```

(Adjust `/usr/bin/python3` in the plists if your Python lives elsewhere,
e.g. `/opt/homebrew/bin/python3`.)

### Windows

```powershell
powershell -ExecutionPolicy Bypass -File packaging\windows\install.ps1
```

This copies the script under `%LOCALAPPDATA%\Programs\codex-auto-switch\`,
seeds `%APPDATA%\codex-auto-switch\config.json` with `exit_when_idle: true`,
and registers a minutely scheduled task that runs `--ensure` (which spawns
the detached watcher only while Codex is running).

## Usage

```bash
codex-auto-switch status            # all official accounts: 5h/7d remaining + reset times
codex-auto-switch status --watch    # refresh every 30s in place
codex-auto-switch status --json     # machine-readable
codex-auto-switch check             # degrade check, all four layers (serial, manual)
codex-auto-switch-degrade --plan --level full --json   # detector directly (machine-readable)
codex-auto-switch-degrade full gpt-6.2-sol gpt-6.3-astra  # explicit models instead of the plan
codex-auto-switch check audio [model...]      # audio-input layer only (Astra >= 6.3, primary)
codex-auto-switch check full --slot slot-01   # check one other slot directly (no account switch)
codex-auto-switch check --all-slots           # check all enabled token-ready slots concurrently
codex-auto-switch check --concurrency         # current degrade concurrency + historical peak (--json too)
codex-auto-switch check audio+latency --all-slots  # batch with explicit layers
codex-auto-switch check audio+latency         # custom layer combo (audio always runs first)
codex-auto-switch check --layers audio,capability  # same, explicit comma list
codex-auto-switch check latency [model...]    # connectivity layer only
codex-auto-switch check fingerprint <model>   # number fingerprint + official Dubias verdict
codex-auto-switch check capability [model...] # capability differential (luna control; Astra >= 6.3 at persistent effort)
codex-auto-switch pool              # account pool: enabled/priority/thresholds + per-account isolation method/home
codex-auto-switch pool disable <account>   # exclude from auto-switch candidates
codex-auto-switch pool enable <account>    # re-enable as candidate (keeps detection mark)
codex-auto-switch pool unflag <account>    # manually cancel a degrade/capacity mark (re-detected marks reapply)
codex-auto-switch pool shelve <account>   # shelve: sign out of CC Switch (revoke token) + Moltskin web, keep card
codex-auto-switch pool unshelve <account> # unshelve: re-login via stored Moltskin credentials and re-enable
codex-auto-switch pool detail <account>   # per-account detail: isolation env, mark reason/times, counts, resets, check history (--json too)
codex-auto-switch pool pin <account>       # preferred target whenever usable
codex-auto-switch switch <account>         # manual activate now (+daemon restart)
codex-auto-switch config show       # effective configuration
codex-auto-switch config set <key> <value>
codex-auto-switch tui               # interactive TUI: accounts + policy on one screen (S = sessions)
codex-auto-switch sessions          # all Codex sessions across accounts (searchable)
codex-auto-switch sessions --search pixhawk
codex-auto-switch sessions resume <id-or-title>
codex-auto-switch sessions merge    # clear creator tags so the native picker shows all (backup + rollback)
codex-auto-switch                   # bare: TUI in a terminal, watch loop otherwise
codex-auto-switch watch             # watch loop (what the systemd service runs)
codex-auto-switch --once --dry-run  # single detection cycle, no actions taken
```

Manage the service:

```bash
systemctl --user status codex-auto-switch
journalctl --user -u codex-auto-switch -f
systemctl --user disable --now codex-auto-switch   # stop
```

State and logs live in `~/.local/state/codex-auto-switch/`.

### On-demand startup (default)

`install.sh` does **not** enable the watch service at login. Instead:

1. `codex-auto-switch.timer` fires every minute and runs `--ensure`.
2. `--ensure` starts `codex-auto-switch.service` only if a Codex client
   process (or a Herdr-registered Codex pane) is present.
3. The watcher exits itself (`exit_when_idle`, default on in the installed
   config) after `idle_grace_sec` (default 300s) with no Codex client.

So the watcher exists only while you actually use Codex — no always-on
daemon, nothing to start by hand. Prefer always-on instead?
`systemctl --user enable --now codex-auto-switch.service` and set
`"exit_when_idle": false`.

### Herdr pane registration

Auto-continue targets panes that Herdr knows as Codex agents with a bound
session. If a pane's session is not bound, register it once after resuming:

```bash
herdr pane report-agent-session $HERDR_PANE_ID \
  --source herdr:codex --agent codex --agent-session-id <session-uuid>
```

Without Herdr the watcher detects fresh limit events directly from recent
threads' rollouts and continues those sessions headlessly
(`resume_backend`: `auto`/`exec`): the TUI holding the session is
terminated and `codex exec resume` runs the turn in the background —
reopen with `codex resume <id>` to see it. Headless turns cannot answer
interactive approval prompts. If several panes hit the limit around the
same switch, later ones are resumed in place on the new account
(resume-only) instead of being discarded as false markers.

### Sessions across accounts

Codex tags each new session with its creator account and its native resume
picker only lists the current account's sessions. Three ways around it:

1. **Find/resume any session** — `codex-auto-switch sessions` lists all
   sessions with their owning account (`--search`, `--account`, `--json`
   supported); `sessions resume <id-or-title>` continues one directly.
   In the TUI, press `S` for the same list and Enter to resume there.
2. **Merge the picker** — `codex-auto-switch sessions merge` clears the
   creator tags in the session index and rollout headers (conversation
   bodies untouched), so the native picker shows every account's sessions.
   Sessions open in a pane, writer-locked, or modified in the last 2
   minutes are skipped; when a cleaned rollout is the fork parent of
   another session, the child's recorded byte cutoff and the parent's
   thread-history offsets are shifted by the same delta (or the parent
   is skipped while its child is open), so `thread/resume` lineage scans
   stay valid. A backup (state DB copy + original header ledger)
   is written first; `sessions rollback <backup-dir>` restores it (with
   all Codex clients closed).
3. **Make it automatic** — `"merge_sessions_on_switch": true` runs the
   safe merge pass after every automatic/manual switch, so closed
   sessions from the previous account reappear in the picker on their own.
   This is **off by default** (some users prefer strict per-account
   isolation) and toggleable in the TUI policy list; while it is off, the
   TUI and `status` show a one-line tip pointing here. Recommended for
   most multi-account users.

## Configuration

Optional JSON file at `~/.config/codex-auto-switch/config.json`
(override with `CODEX_AUTO_SWITCH_CONFIG`). Missing file = defaults below.
Edits apply on the next watcher cycle — no restart required.
Manage it with `codex-auto-switch config show|set <key> <value>|path` and
the `pool` commands; <account> selectors accept a provider id (or unique
prefix), account email, or provider name.

| Key | Default | Meaning |
|---|---|---|
| `auto_switch` | `true` | Master switch. Off = detect + notify only, never switch. |
| `auto_switch_on_limit` | `true` | Switch away when the usage limit / quota is exhausted. Off = detect + notify only for limit events. |
| `auto_switch_on_capacity` | `true` | Switch away when the account is flagged ("Selected model is at capacity"); flagged accounts are skipped for 6 h. |
| `auto_switch_on_degraded` | `false` | A degrade-check "degraded" verdict only annotates + auto-disables the account by default (no switch); set `true` to also switch away automatically. Capacity-derived degraded verdicts follow `auto_switch_on_capacity`. |
| `pause_on_non_official` | `true` | When the current provider is not an official ChatGPT card (e.g. a third-party relay switched in CC Switch), the watcher pauses entirely: no quota queries, marking, detection or switching (waiting sessions still resume on the manual switch). Set `false` to keep watching a non-official current provider. |
| `auto_continue` | `true` | Send the resume prompt to restored panes after a switch. |
| `continue_prompt` | `"continue"` | Prompt text sent after switching. Placeholders: `{account}`, `{previous_account}`, `{pane}`. Empty string disables prompting. |
| `restart_daemon` | `true` | Restart `codex app-server daemon` after switching. |
| `merge_sessions_on_switch` | `false` | After each switch, clear creator tags on closed sessions so Codex's native picker lists sessions across accounts (open sessions skipped; backup ledger kept). |
| `resume_backend` | `"auto"` | How restored sessions are continued: `auto` (Herdr panes in-TUI; pane-less sessions headless), `herdr` (in-TUI only), `exec` (terminate the session's TUI, then `codex exec resume` in the background with retries while the daemon releases its writer lock; reopen with `codex resume <id>`), `none` (switch only). |
| `exec_resume_window_sec` | `600` | Recency window for DB-scan detection of pane-less sessions (fresh limit events in threads updated within this window). |
| `quota_cache_ttl_sec` | `120` | Fallback TTL for the on-disk quota snapshot used by `status`/TUI display. The snapshot actually stays valid until the next quota reset (earliest upcoming 5h/7d reset at query time); this value only applies when no future reset is known. Reopening before that boundary performs no query (and no token rotation); the watcher forces one fresh check on every service start to update this snapshot, and its WAITING recheck fires at the reset boundary instead of polling. `0` = disable snapshot (always query live). |
| `quota_rescan_min_sec` | `60` | Reuse the last live quota scan for switch decisions within this window in `live` mode (and burst reuse), collapsing repeated limit-dialog triggers into one query. `0` = every decision re-queries all cards. |
| `quota_refresh_mode` | `"smart"` | `smart`: rank candidates from the cached quota ledger (seeded by the startup scan, updated on every live query), live-verify only the account about to be switched to, and re-query just the due account at its reset time while WAITING. `live`: full live scan of every card on each decision (old behaviour). |
| `quota_decision_ttl_sec` | `1800` | Max age of the ledger's last full scan before `smart` mode falls back to a full live scan when no cached candidate survives live verification (or the ledger is missing/invalid). Single-account updates do not extend this clock; invalidated immediately on config/account-set changes or a manual/external switch. |
| `notify` | `true` | Desktop notifications: `"all"` (everything), `"important"` (critical only: pool exhausted, switch failure, degraded verdict), or `"off"`. Legacy booleans still work (`true` → `all`, `false` → `off`). Bodies stay within 2 compact lines; Linux uses replace-in-place by category and a 5s timeout for non-critical toasts. |
| `selection` | `"lowest_five_hour"` | Candidate ranking: `lowest_five_hour`, `lowest_weekly`, `earliest_reset`, `combined` (0.7·5h+0.3·7d), `pool_order` (per-account `priority`, lower first). |
| `language` | `null` (auto) | UI language for `status`/TUI: `"zh"`, `"en"`, or `null` = auto-detect from locale (`en_*` → en, else zh). Switchable on the TUI Language row. Logs and desktop notifications remain Chinese. |
| `pinned_account` | `null` | Account (id/email/name) tried first whenever usable. Set via `pool pin` or `switch --pin`. |
| `min_five_hour_remaining` | `null` (off) | Candidates need at least this % of the 5h quota remaining (0–100); `null` = no floor. |
| `min_weekly_remaining` | `null` (off) | Candidates need at least this % of the 7-day quota remaining (0–100); `null` = no floor. |
| `max_switches_per_hour` | `0` | Anti-flap guard (`0` = disabled, default). |
| `poll_sec` / `wait_poll_sec` / `trigger_cooldown_sec` / `quota_periodic_sec` | 15 / 120 / 600 / 300 | Detection loop, no-account recheck, per-pane trigger cooldown, periodic quota warning. |
| `tui_live_refresh_sec` | `15` | Background refresh interval (seconds, TUI Settings → Live refresh) for the currently active/local account's quota, so usage changes appear without pressing `r`/`R`. `0` disables. A failed refresh keeps the last good row (no flicker); account switches and manual refresh still update all rows. |
| `tui_live_refresh_source` | `local` | Refresh source (TUI Settings → Live refresh source): `local` parses the `rate_limits` block Codex writes to its session rollout (`event_msg/token_count`); no network request, and windows past their reset time count as zero. `live` queries the quota API. A local record older than the row's last query never overwrites newer values. Manual `r`/`R`, first open with an expired snapshot and the full load after a switch still query live. |
| `exit_when_idle` | `false` in code, `true` in the installed default config | Exit the watch loop when no Codex client is present (paired with the timer for on-demand startup). |
| `idle_grace_sec` | `300` | How long to stay alive after the last Codex client disappears. |
| `degrade_check_on_switch` | `true` | Auto-run a degrade check after every successful switch (background, serial, never blocks the switch; skipped while one is running). |
| `degrade_check_layers` | `["audio","latency","fingerprint","capability"]` | Layer multi-select for auto checks and the TUI check action. Audio runs first and is the primary verdict: an `input_audio` attachment rejected with "Audio input is not supported by this model." directly marks the account degraded and skips all later layers. Any non-empty subset of `audio`, `latency`, `fingerprint`, `capability` is allowed (TUI checkboxes or `config set degrade_check_layers audio,latency`); explicit layers win over `degrade_check_level`, and a legacy `persistent` entry is ignored. |
| `degrade_check_level` | `"full"` | Legacy single-choice preset: `latency` / `audio` / `fingerprint` / `full` (full = all four layers, audio first). Used only when `degrade_check_layers` is absent; setting it clears the explicit layer selection. |
| `degrade_check_models` | `[]` | Target models to check (multi-select in the TUI, all compared against luna). Empty = the script picks the newest astra/sol flagship automatically. `degrade_check_model` remains as the legacy single-model key and is migrated on load. |
| `degrade_check_runs` | `2` | Fingerprint samples 1–3 (3 for confidence scores; 2 is a partial verdict). |
| `degrade_check_min_interval_sec` | `900` | Per-account minimum interval between automatic check starts (same slot is skipped; other accounts are unaffected; manual `check`/TUI/`--all-slots` bypass it; `0` disables). Skipped checks send no requests. |
| `degrade_check_max_concurrent` | `2` | Maximum number of accounts checked simultaneously (1–8). Batch/manual checks across different slots share a global permit pool; excess checks are skipped. |
| `degrade_check_request_interval_sec` | `2` | Global minimum gap between probe request starts across processes (`0` disables). |
| `degrade_check_proxy` | `null` | Proxy for probe requests, e.g. `"http://127.0.0.1:10808"` (the systemd service usually has no proxy env, so auto checks rely on it); an `https_proxy` env var wins; `null` with no env = direct. |
| `relogin_manual_timeout` | `600` | Seconds to wait for manual SMS/email/CAPTCHA verification during `--add` (TUI: Manual verify wait). |
| `relogin_email_profile` | `null` | Moltskin mail-profile id/name for email-OTP autofill (TUI: Email OTP profile). |
| `relogin_no_restart_gui` | `false` | Refuse to temporarily restart a running CC Switch GUI when writing (fails instead). |
| `accounts.<id-or-email>` | — | Per-account overrides: `enabled` (false = never an auto-switch candidate; manual `switch` still allowed), `priority`, `min_five_hour_remaining`, `min_weekly_remaining` (explicit `null` = no floor for that account, overriding the global). Auto-detection also writes `disabled_reason` (`degraded` / `capacity` / `flagged`) and `disabled_at`; the mark persists across re-enable and is cleared only by `pool unflag`. |

Example:

```json
{
  "continue_prompt": "继续刚才的工作，先汇报进度",
  "selection": "combined",
  "min_five_hour_remaining": 20,
  "min_weekly_remaining": 10,
  "accounts": {
    "you@example.com": { "enabled": true, "priority": 1 },
    "reserve@example.com": { "enabled": false }
  }
}
```

Environment variables: `CC_SWITCH_DB`, `CODEX_STATE_DB`,
`CC_SWITCH_OAUTH_JSON` (paths), `CODEX_AUTO_SWITCH_CONFIG` (config path),
`CODEX_WATCH_DRYRUN=1` (preview mode).

## TUI

`codex-auto-switch tui` opens a full-screen curses UI (requires an
interactive terminal) with two tabs, **Accounts** and **Settings**
(`Tab`/`Shift+Tab`/`1`-`2`). Accounts pins a two-line **advice overview**
above the account cards: a status chip row (`可用 n/total`,
`失效 n`, `已标记 n`, `静置 n`, `新增中 n`, `并发 当前/峰值`, non-zero
issues only) and a prioritized recommendation line (switch to the best
account when the current one is unusable or its 5h quota is ≤20%, earliest
recovery when no account is usable, re-login / enable / resume hints, or
all-clear). The body scrolls automatically to keep the selected
account/setting visible; the bottom tip/message/footer lines stay fixed and
never overwrite the last setting. The UI is bilingual (中文/English via the
`language` config or the Language row in the TUI; default follows your
locale). The TUI also shows the resolved paths (home collapsed to `~`):
**Settings → Degrade Check** has a **Degrade script** row followed by the
helper's parameters, **Settings → Account Ops** has the **Account script**
path and its parameters, and **Settings → System & Service** has the
service toggle, autostart, check-updates and **Config path** rows; press
Enter on a path row to view the full path in the message line. Helper
parameters are rendered from each script's `--describe` JSON, so
adding/renaming a script option only requires editing the script. Keys:

| Key | Action |
|---|---|
| `↑`/`↓` or `j`/`k` | select account or setting |
| `Space` | account: enable/disable (re-enabling keeps the detection mark, shown as `Marked·degraded` etc.; switch it off again or run `pool unflag` to clear) · bool setting: toggle |
| `Enter` | account: manual switch (with confirmation) · bottom add row: add account · bool: toggle · enum/int: cycle · prompt text: edit (blank = auto/none) · action rows (check updates / service) run |
| `a` | add a new account from the Accounts tab (focuses the bottom add row and opens the credential prompt) |
| `g` | re-login the selected account directly in the background (`--auto --account <email>`, or `--slot <id> --auto` in slot mode); stage logs stream on the message line and that account's quota refreshes on success |
| `G` | re-login all expired accounts on the Accounts tab (`--auto --all`); shows "没有失效账号" when none are expired |
| `z` | shelve/unshelve (refuses the current account): shelve signs out of the Moltskin web profile and revokes the refresh token server-side, excluding the account (card kept); unshelve re-logs in automatically and restores it |
| `r` | query the selected account (or current account when a non-account row is selected); spinner shows on that row |
| `R` | query all accounts (spinner on every row) |
| `p` | pin/unpin selected account |
| `x` | archive selected account (confirmation; soft-delete: keeps token/dir/cards/Moltskin, hides it from the list and candidates for history/statistics; refuses the in-use account). Restore with `codex-auto-switch pool unarchive <account>`; list with `pool archived`. Real deletion (removes the account from the table + slot dir, auto-backed-up) is `codex-auto-switch pool purge <account> <full-email>` with an exact-email confirmation. |
| `PgUp`/`PgDn`/`Home`/`End`, mouse wheel | page through rows (scrollbar shown when content overflows) |
| `←`/`→` or `h`/`l` | adjust priority (account) · cycle strategy · step quota floor (includes `off`) |
| `S` | open cross-account sessions list (Enter resumes there; `/` filters live by title/account/ID; Esc clears filter, then exits) |
| `i` | open the selected account's detail panel (mark reason/times, mark & switch counts, quota resets, check history) |
| `d` | run a degrade check now on the current account (flagship + luna control, four layers, background serial; opens the result panel on completion) |
| `v` | open the latest degrade-check result panel: aligned record list with a pinned header (time/verdict/account/decisive basis/trigger), ←→/Enter collapse-expand, `y` copy current record, `m` mask emails/suffix/tokens/paths, `o` open containing folder, ↑↓/PgUp/PgDn/Home/End/wheel scroll, Esc back |
| `L` | open the event log panel (latest 30 switch/resume/degrade/alert entries, collapsible accordion, Esc back) |
| `q` | quit |

Each account row follows CC Switch's layout in three compact lines: an
initial avatar + email, then `Plan · login date`, then provider count (with
status/priority); on the right are the 5-hour and weekly remaining bars,
remaining percentages, 5-hour/weekly reset countdowns and relative last-update time.
Sections separate **Accounts** (advice overview + account cards + bottom
add row) and **Settings** (policy, degrade-check settings: auto check after
switch, auto-check level, fingerprint samples, auto-check model, check
proxy; account-ops helper options; system/service rows). The `d` shortcut
runs a four-layer check on the current account (or the selected account in
slot mode) for the newest flagship + luna control (serial, live
stage in the message line); on completion a scrollable result panel opens with the
verdict, reasons, per-model audio-input/latency results, fingerprint
prediction/top3/luna rank/sample stats, per-question capability passes (wrong
answers shown), and per-model capability probe effort/outcome. The result list
is an accordion: each record has a verdict badge (● green healthy, ▲ amber
suspicious, ✕ red degraded/dead, ? muted inconclusive) and expands into a
colour-coded, icon-prefixed detail view — verdict/account header, numbered
judgement reasons (✓ support, ✕ degradation evidence, ▲ missing/unavailable),
and per-layer sections with one line per model/sample/question (`✓` pass, `✕`
fail or predicted luna, `▲` overloaded/mismatch, `•` control baseline). Press `v` any time to reopen the latest result; it shares the
single-flight flag with the after-switch auto check, so they never overlap.
Quota data loads asynchronously: the screen renders immediately, a braille
spinner marks every row being queried, and `r`/`R` never freeze input. All
changes write the config file immediately (the watcher hot-reloads it); a
manual switch from the TUI goes through `cc-switch provider switch` plus the
configured daemon restart. A failed switch shows the actual `cc-switch` error
(e.g. `Refresh Token 失效或已过期`) with a re-login hint; an expired login
also marks that row and the quota snapshot as unavailable and removes it from
the candidate list. Re-login runs from the Accounts tab: `g` on the selected
account (`--auto --account` / `--slot <id> --auto`) or `G` for all expired
accounts (`--auto --all`). Add is the bottom row or `a`; it
opens a semi-masked input line for `email---password---2FA`
(email stays plaintext; password and 2FA show `*`; Ctrl+U clears,
Ctrl+A/Ctrl+E jump to start/end), runs `--add` in the background, and resumes
automatically after any manual browser verification. Config-valued script
parameters (`--manual-timeout`, `--email-profile`, `--no-restart-gui`) are
passed on every invocation. While add/re-login runs,
the bottom message line streams the latest stage log (with elapsed time),
and a placeholder card (email + current stage) appears at the end of the
accounts section until the refreshed list replaces it on completion.

### One-command add a new account

```bash
codex-auto-switch-relogin --add 'email@example.com---PASSWORD---BASE32TOTPSECRET'
# or read the same three-part line from stdin (keeps secrets out of shell history)
codex-auto-switch-relogin --add < credentials.txt
```

The script parses `email---password---2FA secret`, creates (or updates) the
Moltskin profile named after the email (module set to AI Web) with encrypted
credentials, drives
ChatGPT email -> password -> TOTP login, waits in the visible window if SMS /
email / CAPTCHA verification is required, then runs the browser OAuth flow,
writes a new CC Switch account entry (backup + locks + GUI restart), creates
the official card directly while the GUI is stopped (CC Switch 4.0.56 no
longer auto-creates managed cards from OAuth-store writes), and sets
`meta.providerType=codex_oauth`. If the email already exists in the OAuth
store without a card, `--add` reuses that account, updates its tokens, and
adds the missing card. `--email-profile <Moltskin profile>` binds a webmail
profile for email-OTP autofill; `--manual-timeout` controls how long to wait
for manual verification.

Backfill missing official cards (e.g. an OAuth account CC Switch and this
tool do not show):

```bash
codex-auto-switch-relogin --ensure-cards
codex-auto-switch-relogin --ensure-cards 'email@example.com'
```

Lists OAuth accounts with no bound official card, backs up the CC Switch DB,
creates the cards with the GUI stopped under locks, and restarts the GUI.
Safe to run repeatedly.

Delete an existing account (the Moltskin profile is kept):

```bash
codex-auto-switch-relogin --delete 'email@example.com'
```

Backs up the OAuth store and CC Switch DB, then — under locks with the GUI
temporarily stopped — removes the account's login record and bound official
cards and restarts the GUI. Refuses to delete the account currently in use.

## Re-login expired accounts with Moltskin

`tools/relogin-moltskin.py` (installed as `codex-auto-switch-relogin`)
re-logins token-expired accounts using the Moltskin browser profile named
after each account email. It never uses device-code login. It selects the
workspace matching the card's stored workspace ID (Team workspace for Team
accounts) and works in two modes:

```bash
tools/relogin-moltskin.py --list
# fully automatic: own PKCE browser flow + localhost:1455 callback + token exchange + commit
tools/relogin-moltskin.py --auto --account user@example.com
tools/relogin-moltskin.py --auto --all
# clipboard mode: consume the link copied by CC Switch GUI instead of self-committing
tools/relogin-moltskin.py --account user@example.com
tools/relogin-moltskin.py --all
```

`--auto` needs no CC Switch GUI clicks: the script builds the same browser
authorize URL as CC Switch, opens it in the Moltskin profile named after the
account email, picks the account and workspace, receives the callback on
`localhost:1455`, exchanges the code for tokens, validates user/workspace
identity, atomically updates the CC Switch OAuth store (backup kept;
CAS-checked; holds `quota.lock` + `state-mutation.lock`), and temporarily
restarts any running CC Switch GUI so its in-memory token cache cannot
overwrite the new generation. `--no-restart-gui` refuses to write while the
GUI is running instead. If a workspace ID changed for the same ChatGPT user,
the binding is updated. Device-code login is never used (Team workspaces
disable it).

Both modes first ensure the profile's ChatGPT *web* login (the TUI `g`/`G`
shortcuts and Account Ops helper use this same `--auto` path): if the browser
session has expired, the script fills the stored password and TOTP code
for that profile and clicks Continue, then opens the authorize link for
the OAuth flow above; an already logged-in profile passes through in
seconds. Profiles without a stored password skip the web login (an
authorize page stuck on the login form then needs one manual login in
that window). Phone-SMS verification, CAPTCHAs, and email codes without a
bound mail profile still pause for the user in the visible window (up to
`--manual-timeout`, default 600 s) and then resume automatically; a bound
mail profile (`--email-profile`) auto-fills email codes.

To park an account completely for a while, **shelve** it: press `z` on the
account row (or `pool shelve <account>`) to sign out of its Moltskin web
profile, revoke its refresh token in CC Switch server-side, and mark it
shelved (card and OAuth record kept; never a switch candidate). Unshelve
with `z`/`g` or `pool unshelve <account>` to re-login automatically and
restore it. The current account cannot be shelved; switch away first.

Without `--auto`: keep the CC Switch GUI open, turn off "open browser on
login" in Auth Center (or use the pending login's "Copy link"), click
**Re-login** on that account, and leave it waiting; the script reads the
copied authorize link from the clipboard (`wl-paste`/`xclip`), drives the
Moltskin browser and waits for CC Switch to commit. Requires a running
Moltskin service (the script starts `moltskin --serve` if needed) and a
profile per account email.

## Slot isolation backend (optional)

Set `account_backend: "slot"` in config to run one official ChatGPT account per
isolated slot (`~/codex-slots/slot-XX/`) with its own `CODEX_HOME`,
`installation_id`, dual `machine-id` (via `bwrap`), `TZ`/`LANG`/hostname,
native `wham/usage` quota + locked OAuth refresh, and single-active daemon
switching with cross-slot session handoff. The default remains
`"cc-switch"` and can be switched back at any time without touching slot data.
`slot_migrate_sessions_on_switch` (default `true`) copies only the affected
closed session into the new slot; `false` instead keeps raw sessions/state in
place and seeds a fresh session from a bounded, redacted plain-text summary
(Herdr panes get `/new` plus the summary; headless exec starts a fresh
`codex exec`). Activating a slot republishes the host
`~/.codex/app-server-control/app-server-control.sock` symlink to that slot's
daemon and routes session/quota monitoring to the slot's `state_5.sqlite`.
TUI account cards, `pool`, `status`, `pool detail` and `slot list` show each
account's isolation method (`bwrap` sandbox + proxy mode, or shared cc-switch
with no isolation) and home location (`~/codex-slots/slot-XX/codex-home` or
`~/.codex`); the detail view also lists slot dir, hostname and machine-id and
flags a missing path.

```bash
codex-auto-switch slot init slot-01 --email user@example.com --account-id <uuid> --auth-file auth.json
codex-auto-switch slot verify slot-01
codex-auto-switch slot activate slot-01
codex-auto-switch-degrade --slot slot-01
codex-auto-switch-relogin --slot slot-01 --add 'email---password---2FA'
tools/slot-gateway.py render --check    # Phase 4 sing-box gateway (needs proxy.secret.json)
tools/slot-probe.py --json              # isolated Phase 0 probes
```

See `.specs/slot-isolation.md` for the full directory/`slot.json` contract,
fail-closed proxy rules (`direct` / `shared` / `slot_gateway`) and acceptance
criteria AC-01–AC-10.

## Limitations

- Daemon restarts are verified (`daemon version` must report running;
  fallback is stop + start). The watcher never unlinks live daemon/updater
  sockets, and the systemd unit uses `KillMode=process` so stopping or
  restarting the watcher cannot kill the Codex daemon it started (which
  otherwise leaves TUIs stuck on "Automatic reconnect failed / timed out"
  until Codex is reopened). Panes showing either reconnect banner get the
  daemon started first (already running is fine), then Ctrl+R, retried at
  most once a minute.
- Best-effort detection: events are read from rollout files written by your
  local Codex; if a session never wrote a completion record, the pane-marker
  and quota-confirm paths still apply.
- Designed for CC Switch **direct** mode. Routing/aggregation mode changes
  how requests are served and is untested with this watcher.
- Quota queries have a single source: `cc-switch provider quota --json`.
  The watcher/status path never exchanges refresh tokens, calls
  `backend-api/wham/usage` itself, or writes the CC Switch OAuth store —
  CC Switch owns token rotation, locking, and persistence there. The
  explicit `relogin-moltskin.py --auto/--add/--ensure-cards` helper is the
  sole exception: it atomically updates the OAuth store under `quota.lock` +
  `state-mutation.lock` with a backup and restarts the GUI, and creates or
  repairs the bound official provider cards in SQLite while the GUI is
  stopped (`--add` / `--ensure-cards`). A card missing `meta.providerType`
  still uses the unavailable path in the watcher until repaired.
  If the refresh token is expired, the account shows unavailable until
  re-login.
- Every `cc-switch provider quota` invocation may exchange and rotate the
  account's refresh token. Overlapping or frequent queries can therefore
  trip OpenAI's refresh-token reuse detection and invalidate logins.
  Live queries are serialized across processes with `quota.lock`, bursty
  trigger scans reuse the last live scan for `quota_rescan_min_sec` (in
  `live` mode), and the service forces exactly one fresh check on every
  start; after that the display snapshot and the decision ledger
  (`quota_refresh_mode=smart`) avoid repeat full scans: only the account
  chosen for switching is live-verified, and WAITING wakes at the blocking
  window's reset to query that single account. Account labels
  always resolve from the card's bound OAuth account, never the card's
  display name. Every view is stamped with the query time
  (`数据来源 … 更新于 HH:MM:SS` / title bar), so a GUI/tool divergence is
  immediately diagnosable as GUI in-memory cache vs live store state.
- One machine, your own accounts. Switching between your own ChatGPT
  accounts is your responsibility under OpenAI's terms.

## License

MIT
