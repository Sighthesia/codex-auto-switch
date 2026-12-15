# codex-auto-switch

Automatically switch Codex (ChatGPT OAuth) accounts in [CC Switch](https://github.com/farion1231/cc-switch)
when the current account hits its usage limit, restart the Codex app-server
daemon, and resume the interrupted session(s) — including the case where no
account has quota left yet.

**Auto-switching is the point.** The all-accounts quota view (`status`) is a
supporting feature so you can see why a switch happened (and to whom).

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
  [Herdr](https://github.com/herdrdev/herdr) pane.
- **No-account waiting** — if every account is exhausted, it notifies once
  (desktop notification) and re-checks every 2 minutes; as soon as any
  account's quota frees up it switches and resumes automatically.
- **Quota overview** — `codex-auto-switch status` prints every official
  account's 5-hour and 7-day utilization with reset times (local time +
  countdown). `--watch` refreshes it in place; `--json` is machine-readable.
  (The CC Switch CLI only offers per-provider quota queries; this fills the
  aggregate-view gap.)
- **Guards** — single-instance lock, per-pane trigger cooldown, max
  3 switches/hour, dry-run mode.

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

- Linux with Python 3.10+ (standard library only)
- [CC Switch](https://github.com/farion1231/cc-switch) CLI on `PATH`
  (developed and tested against 5.13.0; accounts managed in its 授权中心 /
  Accounts store)
- Codex CLI (official, ChatGPT login) on `PATH`
- Optional: [Herdr](https://herdr.dev) for pane-level auto-continue,
  `notify-send` (libnotify) for desktop alerts

## Install

```bash
git clone https://github.com/Sighthesia/codex-auto-switch.git
cd codex-auto-switch
./install.sh        # copies the script + systemd user unit, enables the service
```

Or run it without installing: `./codex-auto-switch status`

## Usage

```bash
codex-auto-switch status            # all official accounts: 5h/7d usage + reset times
codex-auto-switch status --watch    # refresh every 30s in place
codex-auto-switch status --json     # machine-readable
codex-auto-switch --once --dry-run  # single detection cycle, no actions taken
codex-auto-switch                   # watch loop (normally run by systemd)
```

Manage the service:

```bash
systemctl --user status codex-auto-switch
journalctl --user -u codex-auto-switch -f
systemctl --user disable --now codex-auto-switch   # stop
```

State and logs live in `~/.local/state/codex-auto-switch/`.

### Herdr pane registration

Auto-continue targets panes that Herdr knows as Codex agents with a bound
session. If a pane's session is not bound, register it once after resuming:

```bash
herdr pane report-agent-session $HERDR_PANE_ID \
  --source herdr:codex --agent codex --agent-session-id <session-uuid>
```

Without Herdr the watcher still switches accounts and restarts the daemon;
only the automatic `continue` is skipped.

## Configuration

Environment variables: `CC_SWITCH_DB`, `CODEX_STATE_DB`,
`CC_SWITCH_OAUTH_JSON` (paths), `CODEX_WATCH_DRYRUN=1` (preview mode).
Timing/limits are constants at the top of the script (`POLL_SEC`,
`WAIT_POLL_SEC`, `MAX_SWITCHES_PER_HOUR`, ...).

## Limitations

- Best-effort detection: events are read from rollout files written by your
  local Codex; if a session never wrote a completion record, the pane-marker
  and quota-confirm paths still apply.
- Designed for CC Switch **direct** mode. Routing/aggregation mode changes
  how requests are served and is untested with this watcher.
- One machine, your own accounts. Switching between your own ChatGPT
  accounts is your responsibility under OpenAI's terms.

## License

MIT
