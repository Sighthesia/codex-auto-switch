# codex-auto-switch

Auto-switch Codex ChatGPT accounts (via CC Switch CLI) when a session hits a
usage limit, restart the Codex app-server daemon, and resume Herdr panes.

## Layout

- `codex-auto-switch` — single-file Python 3 program (stdlib only):
  watch loop, `status` quota view, `tui` (scrollable CC-Switch-style account
  cards, Actions/Info/Settings sections), `config`/`pool`/`switch` commands.
- `codex-auto-switch.service` — systemd user unit (`%h/.local/bin/...`,
  runs `watch`). Bare command on a TTY opens the TUI; non-TTY runs the loop.
- `codex-auto-switch.timer` + `-ensure.service` — on-demand startup: the
  timer runs `--ensure` minutely, which starts the service only while a
  Codex client exists; the watcher exits when idle (`exit_when_idle`).
- `install.sh` — installs everything (including
  `~/.local/bin/codex-auto-switch-relogin`), enables the timer (not the
  service), and seeds `exit_when_idle: true` config if absent.
- `tools/relogin-moltskin.py` — Moltskin helper: `--auto` re-login, `--add
  email---password---2FA` one-command profile creation + ChatGPT login +
  browser OAuth + atomic OAuth store commit + GUI restart + provider-card
  sync/`meta.providerType` repair; never uses device-code login. Clipboard
  mode consumes the CC Switch GUI authorize link. Exposed in TUI Actions as
  Re-login expired / Add account.
- `packaging/macos/*.plist`, `packaging/windows/install.ps1` — macOS
  launchd and Windows Task Scheduler equivalents of the on-demand setup.
  Platform differences (locking, client-process detection, notifications,
  service start) live behind helpers: `acquire_singleton_lock`,
  `codex_client_present`, `ensure_service_started`, `notify`.

## Invariants

- CC Switch is the single source of truth for accounts and quotas. Drive it
  through its CLI (`provider quota/switch`); read its DB read-only only in
  the watcher/status paths. Never write OAuth tokens or the CC Switch DB from
  the watcher; the explicit relogin helper (`--auto`/`--add`) may atomically
  update the OAuth store under `quota.lock` + `state-mutation.lock` with a
  backup + GUI restart, and repair a new card's missing `meta.providerType`
  via SQLite while the GUI is stopped.
- Live quota scans are serialized with `quota.lock` because every
  `cc-switch provider quota` call may rotate the account's refresh token;
  decision scans reuse the last live scan within `quota_rescan_min_sec`,
  and the watch service forces exactly one live check on startup.
- No account-specific IDs, emails, tokens, or local paths in the repo.
  Provider IDs are discovered from the CC Switch DB at runtime.
- Detection is event-first: rollout `task_complete` errors with
  `codex_error_info=usage_limit_exceeded`, corroborated by pane markers and
  quota confirmation. `logs_2.sqlite` carries no such events — don't use it.
- UI strings (status/TUI) go through `_STR`/`s()`/`ui_lang()` with the
  `language` config (`zh`/`en`/`null`=locale auto); logs and desktop
  notifications intentionally remain Chinese.
- Session merge touches only creator tags (rollout meta lines +
  `threads.creator_*`), skips open/locked/recently-modified sessions,
  backs up state DB + original meta lines before writing, and rollback
  requires no Codex clients. Never merge a file an open TUI is writing.
  Shortening a meta line shifts later byte offsets, so cleaning a fork
  parent must propagate the delta to closed children's
  `history_base.end_byte_offset` and the parent's thread-history offsets
  (or skip the parent while a child is open) — otherwise the child fails
  `thread/resume` with "cutoff byte offset is past the source rollout".
  Auto-merge on switch is opt-in (default off); while off, TUI/status
  show the guidance tip (`tip_merge_off`).
- Daemon handling: never unlink live app-server/updater sockets (protect symlink targets + /proc/net/unix paths), verify every restart with `daemon version`, and keep the systemd unit `KillMode=process` so watcher lifecycle never kills the Codex daemon.
- TUI layout: body clipped above the tip/message/footer lines with automatic
  scrolling so the selected row stays visible; the 3-line account cards
  mirror CC Switch (plan/login date/provider count + remaining bars/percent/
  reset/relative update).
- Runtime state/logs: `~/.local/state/codex-auto-switch/`; user config:
  `~/.config/codex-auto-switch/config.json` (hot-reloaded each cycle).

## Verify before committing

```bash
python3 -m py_compile codex-auto-switch
./codex-auto-switch status
CODEX_AUTO_SWITCH_CONFIG=/tmp/test-config.json ./codex-auto-switch config show
CODEX_AUTO_SWITCH_CONFIG=/tmp/test-config.json ./codex-auto-switch --once --dry-run
```

After changing the script, sync the installed copy and restart the service:

```bash
install -m 0755 codex-auto-switch ~/.local/bin/codex-auto-switch
install -m 0644 codex-auto-switch.service ~/.config/systemd/user/codex-auto-switch.service
systemctl --user daemon-reload
systemctl --user restart codex-auto-switch.service
```
