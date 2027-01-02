# codex-auto-switch

Auto-switch Codex ChatGPT accounts (via CC Switch CLI) when a session hits a
usage limit, restart the Codex app-server daemon, and resume Herdr panes.

## Layout

- `codex-auto-switch` — single-file Python 3 program (stdlib only):
  watch loop, `status` quota view, `tui` (four tabs: scrollable
  CC-Switch-style account cards with a pinned advice overview board,
  Sessions catalog with on-demand pull/resume, Report audit, and Settings),
  `config`/`pool`/`switch` commands.
- `codex-auto-switch.service` — systemd user unit (`%h/.local/bin/...`,
  runs `watch`). Bare command on a TTY opens the TUI; non-TTY runs the loop.
- `codex-auto-switch.timer` + `-ensure.service` — on-demand startup: the
  timer runs `--ensure` minutely, which starts the service only while a
  Codex client exists; the watcher exits when idle (`exit_when_idle`).
- `install.sh` — installs everything (including
  `~/.local/bin/codex-auto-switch-relogin` and
  `~/.local/bin/codex-auto-switch-degrade`), enables the timer (not the
  service), and seeds `exit_when_idle: true` config if absent.
- `tools/relogin-moltskin.py` — Moltskin helper: `--auto` re-login (first
  ensures the profile's ChatGPT web login with its stored password/TOTP
  when the browser session expired, then browser OAuth + atomic OAuth
  store commit + GUI restart), `--shelve` (Moltskin web sign-out +
  server-side refresh-token revocation, tokens blanked, card kept;
  current account refused; in slot backend `--slot <slot-id>` revokes and
  blanks that slot's own `codex-home/auth.json` under `auth.lock` with a
  backup instead of the CC Switch OAuth store, and the revoke request
  follows the slot proxy policy with region-403 retries; `--shelve <email>`
  also auto-detects a matching slot; `--slot <slot-id> --auto` re-logs in
  to restore it), `--add
  email---password---2FA` one-command profile creation + ChatGPT login +
  browser OAuth + atomic OAuth store commit + GUI restart + provider-card
  sync/`meta.providerType` repair; never uses device-code login. Clipboard
  mode consumes the CC Switch GUI authorize link. Exposed on the TUI
  Accounts tab: `a`/bottom add row (add), `g` (selected account re-login),
  `G` (all expired accounts re-login) — the keybar shows them merged as one
  keycap `g/G 重登录`; its configurable params are
  published via `--describe` and rendered/passed generically by the TUI
  (Settings → Account Ops).
- `tools/degrade-check.py` — standalone degrade detector (installed as
  `codex-auto-switch-degrade`): all probe/verdict/evidence logic (audio,
  latency, fingerprint, capability layers, luna control, model selection
  from `degrade_check_models` (empty = auto newest flagship + luna control)).
  Connectivity (`latency`) reuses the fingerprint layer's probe responses
  whenever both layers are selected: TTFT-based median verdict, luna control
  excluded, overload markers from `sse_error` still flag capacity, evidence
  records `source: "fingerprint"` — so full checks send no standalone
  connectivity probes (saving quota); selecting `latency` alone, or a
  fingerprint layer with no reusable samples, falls back to the lightweight
  standalone probe (`source: "probe"`).
  Capability probes astra >= 6.3 at `reasoning.effort=disabled` (GPT-6.3
  Astra's persistent effort; the luna control stays at `medium`): a
  `unsupported_value` rejection on that effort proves
  the account was routed to the luna pool / flagged -> degraded; a capacity
  overload counts only when no question at that effort has been answered
  yet (one retry first) — an overload after successful answers is pool
  congestion mid-run and only makes that model's outcome inconclusive
  (2026-12-29 slot-16 false positive: 5/6 answered at `disabled`, then
  `server_is_overloaded` on the last probe during a global TTFT spike).
  (The
  standalone persistent layer was removed; its strength now lives in the
  capability layer.) `server_is_overloaded`
  ("Selected model is at capacity") also means the account is flagged:
  the detector marks it degraded, and the watcher reacts to capacity events
  in rollout `task_complete` errors / pane markers (including the explicit
  capacity retry banner on a working pane) / a degraded after-switch
  check (`_FLAGGED_SIGNAL`) by flagging the account in state
  (`flagged_accounts`, 6h TTL via `FLAGGED_ACCOUNT_TTL_SEC`), annotating and
  auto-disabling it in config (`enabled:false`, `disabled_reason`
  `degraded`/`capacity`, `disabled_at`; shown as e.g. "已停用·降智" in
  status/TUI/pool), excluding it from candidate selection, and switching to
  the best unflagged account and resuming affected sessions (`handle_flagged`)
  only when the per-reason policy allows: `auto_switch_on_degraded` (default
  `false` — a plain degraded verdict marks + auto-disables but does not
  switch; capacity-derived verdicts follow `auto_switch_on_capacity`, default
  `true`), while usage-limit/quota exhaustion switches per
  `auto_switch_on_limit` (default `true`, also gating the proactive periodic
  switch). Slot-backend auto switches probe the TARGET slot before
  activating it (`degrade_check_pre_switch`, default `true`; helper
  `--slot <target>` reads the destination's own `codex-home/auth.json`, so
  no activation is needed): a degraded target is flagged/auto-disabled and
  skipped in `switch_and_resume` (trigger `pre-switch`, sync, 600s timeout,
  skip/unavailable still switches and falls back to the after-switch check;
  a conclusive pre-check also replaces the immediate after-switch check,
  which the same per-account min-interval would throttle anyway). Non-slot
  backend has no way to probe a non-active account (the helper reads
  `~/.codex/auth.json`) and keeps the after-switch check. When the current provider is not an official card (e.g. a
  third-party relay switched in CC Switch), `pause_on_non_official`
  (default `true`) pauses the cycle entirely after external-switch
  bookkeeping (waiting sessions still resume on the manual switch): no
  quota queries, marking, detection or switching, and rollout offsets are
  drained so relay-era completions cannot fire stale triggers later;
  resume gates accept both usage-limit and capacity/flag completion errors
  (`_error_is_resumable`). Manual checks (TUI/CLI) apply the same annotation
  + auto-disable on a degraded verdict. Manual re-enable (`pool enable` / TUI
  Space) clears the annotation and mark; the CLI `pool unflag` cancels only
  the mark (re-enabling an auto-disabled account, keeping a plain manual
  disable). There is no per-account unflag key in the TUI. Both clear paths
  leave an explicit clear tombstone (`flagged_cleared`) and
  drop related trigger cooldowns, so a stale writer cannot revive the old
  mark while a fresh detection re-marks the account immediately.
  `save_state` unions on-disk `flagged_accounts` with the in-memory copy so a
  stale watcher process cannot clear a fresh flag. `mark_history`
  (`[ts, pid, reason]`, long-term 3650 d, appended by `_mark_flagged` and the
  auto-disable path, union-merged in `save_state`) is the audit timeline used
  by `pool report` correlation waves and per-account month/total mark stats —
  a stale writer cannot erase it either. Stdlib-only, CLI +
  `--json`/`--plan`/`--describe`. The main script only
  persists config, invokes it via `_invoke_degrade_plan`, notifies, and
  renders results (`format_check_evidence_rich`, `_verdict_ui`); TUI
  settings rows come from the helper's `--describe` schema. Edit detection
  methods/params here without touching the watcher/TUI; override the path
  with `CODEX_AUTO_SWITCH_DEGRADE`. Checks use per-account locks/timestamps
  (`degrade-check-<slot>.lock` / `-last.json`, default legacy files for
  non-slot) and per-account `degrade_check_min_interval_sec` (default 900 s,
  skipped for manual triggers `manual`/`tui-manual`/`cli-batch`; manual
  checks still take the single-flight lock, concurrency permit and refresh
  the timestamp)
  plus a global permit pool capped by `degrade_check_max_concurrent` (default
  2), so different slots check concurrently while the same slot stays
  single-flight; enforced by the main gate and by the helper when run
  directly. Probe starts are paced globally across processes by
  `degrade_check_request_interval_sec` (default 2 s), and skipped checks make
  no requests (helper exit code 3). `check --all-slots` runs all enabled,
  token-ready slots concurrently and prints current/peak concurrency. Each
  permit holder writes `degrade-check-active-<n>.json` (key/trigger/start/pid)
  and `_degrade_update_peak` keeps the legacy check-level peak in
  `degrade-check-peak.json`. The primary concurrency metric is **in-flight
  HTTP probe requests**: `_codex_probe` registers
  `degrade-check-inflight-<pid>-<seq>.json` (key/trigger/model/start/pid)
  around the whole `opener.open` + SSE read window and removes it in `finally`;
  `_degrade_update_inflight_peak` persists the monotonic `inflight_peak`
  (+ time/keys/limit) in `degrade-check-peak.json`, and dead/stale markers are
  pruned. `_degrade_concurrency_status` reports `current`/`inflight`/`active`
  for in-flight requests, `checks`/`check_rows` for running check permits,
  `limit` (check cap = max possible in-flight requests), `peak` (in-flight
  peak) and `check_peak` (legacy check peak). Shown in the TUI Accounts-tab
  advice overview board as a compact `在途 {current}/{limit}（峰值 {peak}）`
  chip (`在途 0/2（峰值 2）`) and as `⏳ 检测中` on checking account cards
  (driven by `check_rows`); `_ui_stamp()` includes
  `_degrade_concurrency_signature()` so external requests/permits
  (watcher/CLI/batch) trigger a redraw within the 1 s idle poll, not just own
  TUI workers. `status` text/JSON
  (`degrade_concurrency`), `check --concurrency [--json]` (full detail), and
  batch headers/summaries. Every completed check
  (healthy included) leaves a per-account latest check mark with timestamp
  derived from evidence (`latest_check_marks`, slot/email/suffix lookup),
  shown on TUI account cards, `pool` mark column, `status` (text/JSON) and
  account detail (`last_check`); healthy marks never disable/flag accounts.
- `packaging/macos/*.plist`, `packaging/windows/install.ps1` — macOS
  launchd and Windows Task Scheduler equivalents of the on-demand setup.
  Platform differences (locking, client-process detection, notifications,
  service start) live behind helpers: `acquire_singleton_lock`,
  `codex_client_present`, `ensure_service_started`, `notify`.

- `tools/slot-gateway.py` (Phase 4, installed as
  `codex-auto-switch-slot-gateway`) — renders `~/codex-slots/gateway/sing-box.json`
  + `compose.yaml` from each enabled `proxy_mode=slot_gateway` slot's
  `slot.json` + `proxy.secret.json` (fail-closed: missing credentials,
  duplicate/out-of-range ports or an unhealthy `127.0.0.1:<port>` refuse to
  render/check). OpenAI/ChatGPT/Codex domains route only to that slot's
  upstream (no `direct` fallback, IPv6 blocked); everything else uses the
  host default route (`final: direct`).
- `tools/slot-probe.py` — isolated Phase 0 probes P0-1..P0-4 (bwrap dual
  machine-id/hostname/CODEX_HOME isolation, env-proxy injection + fail-closed,
  single-active daemon hot switch, synthetic fork-lineage session migration).
  Runs only under a temp `CODEX_SLOTS_DIR`/state/config; never touches
  production daemons or CC Switch state.

### Slot isolation backend (`account_backend: "slot"`)

Design: `.specs/slot-isolation.md`; baseline/handoff:
`HANDOFF-slot-isolation.md`. `~/codex-slots/` holds `slots.json`,
`slots.lock`, `shared/base-config.toml`, `gateway/`, and per-slot
`slot-XX/{slot.json,machine-id,dbus/machine-id,auth.lock,codex-home/}`.
The base is seeded from the host `~/.codex/config.toml` once at first
`slot_init`, but its `[mcp_servers.*]` tables are re-merged from the host
config on every `_slot_sync_config` (`_slot_refresh_base_mcp_from_host`:
desktop-internal `node_repl`/`cua_repl`/`codex_app` excluded, all other
host keys stay out, invalid TOML keeps the old base) — otherwise host-side
MCP additions and token rotations never reach slots (2026-12-28: a rotated
GitHub PAT and a new lcsc-agent entry stayed host-only while slots kept a
revoked token and prompted for authentication).
`CODEX_SLOTS_DIR` overrides the root for tests. Invariants:

- Single-active: at most one slot has a running `codex app-server` daemon.
  `slot_activate` stops+verifies the old slot (daemon stop plus lingering
  `app-server` helper cleanup), optionally migrates active sessions, then
  starts the new slot inside bwrap and verifies `daemon version`. On success
  the active slot's control-socket target is published to
  `~/.codex/app-server-control/app-server-control.sock` (atomic symlink
  replace), so existing CLI/TUI clients reconnect to the new slot; host
  `~/.codex/auth.json` is likewise symlinked at the active slot's auth file
  (fresh clients check local auth before daemon discovery and would
  otherwise prompt for login), the watcher repairs both links each cycle
  (`_slot_ensure_host_links`), and relay-pause unpublish removes only
  slot-targeted links; runtime
  session monitoring reads the active slot's `codex-home/state_5.sqlite`
  (host DB in cc-switch mode). After reboot /tmp sockets vanish: `--ensure`
  (timer also fires `OnBootSec=10s`) unlinks a dangling slot-targeted host
  control symlink and starts the service when the active slot daemon is not
  running; the watcher startup/cycle ensures the active slot daemon is
  alive (`_slot_ensure_active_daemon`, restarting via `slot_activate`) and
  counts the ChatGPT/Codex desktop app as a client (`codex_client_present`).
- Every surface that lists accounts shows isolation method + environment
  location: TUI account cards (`_isolation_card_line`), `pool`, `status`,
  `pool detail`/TUI `i` (`_account_isolation` section), and `slot list`
  (`iso=bwrap home=... host=...`; `--json` adds an `isolation` object).
  Slot accounts report bwrap sandbox + proxy mode + `<slots>/slot-XX/codex-home`
  (plus slot dir/hostname/machine-id in detail); cc-switch accounts report
  shared `~/.codex` with no isolation; missing paths are flagged.
- `SlotRunner` (bwrap): `--ro-bind / /`, writable `$HOME` and `/tmp`, slot
  `codex-home` bind, `--ro-bind <slot>/machine-id /etc/machine-id`,
  `--ro-bind <slot>/dbus /var/lib/dbus` (host `/var/lib/dbus/machine-id` is a
  symlink; bind the directory, not the symlink), `--unshare-uts --hostname`,
  `TZ`/`LANG`, `CODEX_HOME`, `SLOT_ID`; host `~/.codex` is mounted read-only.
  After the writable `$HOME` bind, slot processes additionally see empty
  read-only masks over `~/.cc-switch`, all sibling slot directories,
  `~/codex-slots/gateway`, and host `~/.codex/{sessions,app-server-control,
  app-server-daemon}` plus host `auth.json`/state DB/log/history files mounted
  over `/dev/null`; host hooks/themes and project workspaces stay readable.
- Proxy modes are fail-closed: `direct` (unset proxy vars), `shared` (needs
  valid `slot_shared_proxy_url`), `slot_gateway` (needs healthy
  `127.0.0.1:<gateway_port>` in 28101–28199); any gap raises and no request
  is sent. `slot_env`, `slot_proxy_url`, `degrade-check` and gateway render
  all enforce the same rule.
- Slot auth lives only in `<slot>/codex-home/auth.json`; quota uses native
  `GET https://chatgpt.com/backend-api/wham/usage` and refreshes via
  `auth.openai.com/oauth/token` under `<slot>/auth.lock` with atomic 0600
  writes. This path never reads/writes CC Switch DB or
  `codex_oauth_auth.json`. `relogin-moltskin.py --slot` writes the same
  `auth.json`/`slot.json` and maintains MoltSkin's `proxies`/`profiles` for
  gateway slots without touching CC Switch/GUI. Adding a brand-new account
  is one command (`slot add email---password---2FA`, credential also via
  stdin `-`): `_slot_allocate_for_email` reuses the slot already bound to
  that email or inits the lowest free `slot-NN`, then runs
  `relogin --slot <id> --add` into it; the TUI Accounts-tab add dispatches
  the same way in slot mode (never into the CC Switch OAuth store).
  A half-created slot (profile bound, no `auth.json` yet) shows as
  未完成加号 (`st_incomplete`): resume it with `slot resume <id>` or
  Enter/`g` on its TUI row (slot re-login reusing the live web session).
  Pre-slot host sessions are bulk-imported with `slot import-host`
  (`slot_import_host_sessions`: host threads rows -> destination slot via
  `slot_migrate_session("host", ...)`, skipping destination-existing ids
  (use `--repair` to re-migrate them and refresh lineage/offsets) and
  rollouts modified within 10 min; `--dry-run` previews; the active slot
  daemon is stopped/re-activated around a real import). Pre-slot CC Switch
  official accounts are brought into slot statistics with
  `slot import-legacy [--dry-run] [--json]` (`_legacy_cc_accounts` /
  `_slot_import_legacy`): each legacy email (OAuth store + official cards,
  deduped, skipping emails already bound to a slot) gets a metadata-only
  slot shell (no auth, `enabled=false`) with `created_at` from the oldest
  card (or OAuth `authenticated_at` for OAuth-only accounts), then is marked
  archived (`archived_at` from old config if set, else the import time;
  `archive_reason: "legacy-import"`) so it stays hidden from the TUI list
  yet counts in reports/stats (加号数/废号数, report rows). Old config
  disable marks (`disabled_reason`/`disabled_at`) and shelve timestamps
  (`shelved`/`shelved_at`) are carried into the slot meta/config; re-running
  also backfills missing fields (and created_at auth fallback) into existing
  `legacy-import` shells. Legacy `account_events` counters are merged into
  the new slot id, switch/mark history entries keyed by old provider ids are
  copied to the slot id, and old degrade-check evidence matches by email
  automatically; existing non-legacy slots and old config keys are untouched,
  config/state/slots index are backed up to
  `STATE_DIR/backups/legacy-import-*`, and re-running is idempotent.
  Archived accounts report `st_archived` ("已归档") + a 归档 row in
  `pool detail`/TUI detail. When shelved or archived accounts exist, the
  Accounts tab bottom has an inactive placeholder row
  (`未激活账号 N（静置 s · 归档 a）`, above the add-account row) — Enter or
  click opens the “未激活账号” overlay (`_inactive_accounts_data`,
  `draw_inactive_overlay`) with two pages: 静置 (shelved, non-archived:
  account/added/shelved date/idle duration) and 归档 (archived:
  account/added/archived date/archived age/colored reason only — archived
  rows never fall back to shelved_at or show 静置/已静置);
  Tab/←→/1/2 switch pages, ↑↓/jk/PgUp/PgDn/Home/End move the selected row,
  scroll keys + Esc/q close. On the 归档 page Enter prompts
  (`confirm_unarchive`) and y/Y restores the selected account via
  `_unarchive_account` (same as `pool unarchive`: clears only the archive
  fields, keeps its enabled state and all data, refreshes the overlay and
  local candidate view); the 静置 page is read-only here (unshelve via z on
  the Accounts tab or `pool unshelve`). Degraded and archive
  are kept separate there (no status-class column); the archived-at-archive
  classification 降智/标记/普通 (`_archive_class_counts`: degraded marks or
  a pre-archive degraded check; any capacity/flagged mark; no mark
  history) is aggregated into `overview.archived_status` /
  `long_stats.archived_status` and shown in the Accounts overview status
  row (`归档状态 …`, last optional cell) and the Report 长期统计 row
  `归档状态` (+ CLI overview status).
- `account_backend: "slot"` dispatches `official_providers`,
  `current_provider_id`, `cc_quota`/`_live_quota_raw`, `account_email`/
  `account_profile`, `account_cfg_for` (slot.json `enabled`/disabled marks),
  switch paths (`switch_and_resume`, `cmd_switch`, TUI worker, degrade-check
  worker, `_invoke_degrade_plan`/`cmd_check`) to the slot backend. Slot
  `enabled=false`/degraded marks are written to `slot.json` and mirrored into
  config annotations. `pause_on_non_official` in slot mode pauses when CC
  Switch's current card is non-official (D4): on entering the pause it
  unpublishes the host control link and stops the active slot daemon (host
  Codex then uses the relay config CC Switch wrote), and on switching back
  to an official card it re-activates the active slot and resumes the cycle.
  The CC card read is the only remaining CC Switch runtime coupling in slot
  mode (mode signal only; auth/quota/switching are slot-native), and the
  migrated official cards stay in the CC Switch DB as that mode selector.
- Cross-slot session handoff defaults to copying only the requested closed
  session's rollout and `threads` row (plus lineage) into the destination slot
  (`slot_migrate_sessions_on_switch=true`): `session_meta.history_base.thread_id`
  is a rollout id (the `_<rollout_id>` filename suffix, or the thread id for
  base rollouts), so ancestors are resolved against `sessions/` +
  `archived_sessions/` rollout filenames and copied file-only (no `threads`
  row), recursing the chain; a ref naming a parent thread row (legacy fork)
  still migrates that row. Strip `creator_*`/`account_scoped` meta keys from
  leading `session_meta` lines, propagate the parent's stripped-size delta to
  the child's `history_base.end_byte_offset` (only the first `session_meta`
  header, which is what Codex reads), create missing schema from source DDL
  and copy its `_sqlx_migrations` ledger rows (without the ledger the
  app-server replays `CREATE TABLE threads` and fails with "threads already
  exists"), update `rollout_path`, back up both state DBs under
  `STATE_DIR/backups/slot-migrate-*` with a ledger. Setting
  `slot_migrate_sessions_on_switch=false` enables the safe handoff: before the
  switch, extract a bounded, redacted plain-text summary from the old slot
  rollout; after the switch, Herdr panes get `/new` plus the summary prompt and
  headless exec sessions spawn a fresh `codex exec` (never `resume` the old
  id), without copying raw rollout/state or terminating the old TUI holder.
  Never share `sessions/`, `state_5.sqlite`, `logs_2.sqlite` or
  `installation_id` between slots.
- Global single session store (`slot_global_session_store`, default true):
  slots with effective `share_sessions` link `codex-home/sessions` and
  `archived_sessions` to `~/codex-slots/shared/{sessions,archived_sessions}`
  (bwrap sandboxes can resolve these symlinks because `~/codex-slots/shared`
  is not masked). `slot_migrate_session` into a linked slot
  (`_slot_uses_global_store`) takes `_slot_migrate_session_global`: plain
  clean rollouts are reused in place; `history_base` fork chains are written
  once per thread as one self-contained canonical rollout (creator_* and
  `history_base` stripped from head). `_slot_global_quarantine_stale_rollouts`
  (run before daemon start in `slot_start`, and in `slot_init`) moves every
  non-canonical page/old-duplicate `.jsonl` for an indexed thread out of
  `shared/sessions` into `shared/quarantine-rollouts/<ts>/` (manifest kept,
  unindexed threads/side chats untouched), and `_slot_reconcile_global_rows`
  repoints stale slot `threads` rows at the canonical path using the newest
  healthy row metadata from another slot, resetting projections — Codex's
  state DB backfill otherwise picks a truncated page/old copy and
  `codex resume` shows only partial history. The canonical copy also sets
  `threads` creator columns NULL and resets the projection under `canon.lock`
  + manifest cache. Never run the legacy per-slot
  quarantine/flatten/copy mutators on a shared-symlink home, and never
  recurse-remove or `sorted(os.walk(...))` cleanups on one. Private slots
  (`share_sessions=False`, auto-unlinked via `_slot_update_meta`) and host
  `~/.codex/sessions` stay real directories (host keeps legacy copy
  materialization). Bulk-convert existing slots via `slot global-sessions`
  (dry-run) / `slot global-sessions --apply` (DB backups first, stops running
  daemons and restarts only those previously running). Tests: legacy
  multi-copy dedupe tests must pin `slot_global_session_store=False`; cover
  shared behavior in `tests/test_global_session_store.py`.
- Per-slot conversation sharing gates all of the above: slot.json
  `share_sessions` (new slots default from `slot_share_sessions_default`,
  true; toggle with `slot update <id> --share-sessions|--no-share-sessions`
  or `slot init --no-share-sessions`; shown by `slot list`). Migration on
  switch runs only when both sides share (host source counts as sharing);
  switching to/from a non-sharing slot copies nothing and carries no
  summary — panes/exec start fresh separate conversations there. Sharing
  switches also sync closed threads: the union over host + all sharing
  slots, newest copy per thread (`slot_activate(migrate_closed=True)` from
  every user-visible switch path; `slot_migrate_closed_on_switch`,
  `slot_migrate_closed_window_days` with 0=all; archived skipped,
  destination-newer copies win, source copies always kept). The same union
  sync runs without switching via `slot sync [--slot <id>] [--all]
  [--dry-run]` (stops watcher+daemon while the active slot is the target). Every migrated
  thread's fork chain is flattened into a single rollout file in the
  destination (`_slot_flatten_fork_rollout`; failure keeps the copied
  lineage and only warns) and its `thread_history` projection is reset, so
  the first resume rebuilds the full history instead of stopping at the
  fork point. Rowless rollouts (a brand-new TUI thread whose rollout was
  flushed on daemon stop but whose `threads` row was never materialized)
  are part of the same closed-session union by rollout-file mtime and are
  migrated by copying the rollout file only (`_slot_copy_orphan_rollout`);
  Codex materializes the row on first `thread/read` or `thread/resume`.
  Interactive TUI sessions are resolved from each Herdr pane's foreground
  process (`_herdr_tui_panes`, `_codex_tui_sid_from_argv`), never from
  Herdr's possibly stale/missing `agent_session` binding: db-scan hits map
  to the hosting pane so the TUI is prompted instead of routed to headless
  exec; `exec_resume_session` never terminates a live interactive TUI holder
  (it skips and lets the TUI reconnect to the new slot daemon); busy TUIs
  with an in-flight turn (`_rollout_turn_active`, `_busy_tui_pane_sessions`;
  foreground argv sid wins, Herdr binding is the fallback for plain `codex`
  launches whose argv names no session)
  join the post-switch continue set with `allow_interrupted_sids` (on every
  auto-switch path incl. `handle_flagged`); a turn aborted inside a recorded
  switch window (`_interrupted_by_switch`) is likewise resumed after
  reconnect / parked by `check_resume_watch` instead of stranded as a
  manual interrupt; a dangling turn (`task_started`
  with no terminal event — daemon killed before flushing `turn_aborted`)
  counts as interrupted for allow-listed sids, a pane wedged on "working"
  is settled with Escape when the rollout proves the turn is over, and a
  continue that still cannot be sent is persisted in `pending_continue`
  and retried by `retry_pending_continues` each cycle (45 s throttle, 4 h
  expiry, dropped when a later turn completes ok); `retry_pending_continues`
  and `_resume_herdr_panes` defer panes currently showing a Codex reconnect
  screen instead of waiting on them; and
  `_resume_herdr_panes` falls back to `herdr pane run` / `pane send-keys`
  when a pane has no Herdr agent registration. `reconnect_sweep` (called
  each cycle) reads only the visible screen (`--source visible`), matches
  every reconnect wording ("Couldn't reconnect to the app server", legacy
  "automatic reconnect failed/timed out/could not restore", and
  in-progress "Reconnecting to server…"), tracks `reconnect_watch` per pane
  regardless of Herdr `agent_status`, retries Ctrl+R until recovery, then
  auto-continues only evidenced resumable work (recent usage-limit/capacity
  completion, dangling in-flight turn, or parked `pending_continue`) and
  never a cleanly finished, manually interrupted, or `waiting` session
  (`_reconnect_continue_after`); the prompt final gate's limit-dialog
  exception is strict (`pane_limit_dialog`: header + enter-select/esc-back
  footer only), so a stale usage-limit banner in scrollback can never
  resurrect a cleanly finished session. When a pane's visible screen shows the
  agents Command Center (`_pane_blocked_composer_phase`) or an open side
  conversation (`_pane_side_chat_open`: "Ask a follow-up question" /
  side-conversation notices / full-height split divider), Herdr prompts
  are never sent into the pane (they would land in the panel/preview/side
  composer): non-fresh continues are queued onto the main thread by id via
  `codex queue --thread <sid> --message <text> --resume`
  (`_queue_thread_message`, slot-aware through `_slot_run`), pane-status
  settle/dialog handling is bypassed for the backend path, fresh `/new`
  handoffs still park pending, and `check_resume_watch` queues once and
  pauses pane resend/idle settle until the panel closes. Sub-agent threads
  (`thread_source=subagent`) are never resume targets: collect/dispatch
  remaps them to their root parent (`_slot_resumable_target` via spawn
  edges), because Codex refuses to resume an unloaded multi-agent v2
  sub-agent standalone. Herdr restores pane layout/shells after reboot but
  not dead TUI processes; sessions themselves survive in the slot DBs.
  App-server runtime releases are shared via a local immutable repo
  (`STATE_DIR/runtime/releases/<version>/`): `slot_start`/`slot_init`
  register slot-local versions into it and clone missing versions into the
  slot with `smart_copy` (reflink where supported), preserving symlinks
  (`_smart_copy_tree` / `_mirror_tree_symlinks`, e.g. `codex -> bin/codex`;
  existing dereferenced copies are repaired on seed/provision so the CLI
  daemon installer accepts the release contents on a fresh slot's first
  start); only
  `packages/app-server-daemon/releases/` is shared — the daemon root files
  (`install.lock`, `auto-update-version`, `selection-history`) stay
  per-slot writable. `slot dedupe` offline-replaces identical rollout/
  release files across homes with reflink clones of one canonical copy.
  `slot list --all` shows the cross-slot resumable catalog from the same
  live union scan (no extra index DB; non-sharing sources filtered out),
  and `slot sync --days <N>` / `--thread <id>` materialize on demand (a
  sub-agent id also pulls its root parent; ids found only in non-sharing
  slots are refused). Migration backups are per-switch-batch
  (`backup_dir` shared through `slot_migrate_session`) and rolled off by
  `_prune_backups` (age + size caps with a newest-batch floor, called on
  activate/sync and via `slot prune-backups`).
  New slots likewise default `proxy_mode` from
  `slot_proxy_mode_default` (`shared`): direct egress times out on Codex
  workspace-routing discovery (`account/read` -32603) in this network, so
  new slots must not silently fall back to `direct`.
- Keep `account_backend: "cc-switch"` as the default rollout-compatible
  backend; reverting must not modify slot data.

## Invariants

- CC Switch is the single source of truth for accounts and quotas. Drive it
  through its CLI (`provider quota/switch`); read its DB read-only only in
  the watcher/status paths. Never write OAuth tokens or the CC Switch DB from
  the watcher; the explicit relogin helper (`--auto`/`--add`/`--ensure-cards`)
  may atomically update the OAuth store under `quota.lock` +
  `state-mutation.lock` with a backup + GUI restart, and create/repair the
  bound official provider card in SQLite while the GUI is stopped (CC Switch
  4.0.56 no longer auto-creates cards from OAuth-store writes; `--add` reuses
  an existing same-email OAuth account when its card is missing).
- Helper scripts are the source of truth for their own parameters:
  `--describe` prints a JSON param schema (bool/enum/int/text/multi),
  `_script_schema()` caches it by path+mtime, `_schema_rows()` renders it
  as TUI rows (both Settings → Degrade Check and Settings → Account Ops),
  and `_script_config_args()` turns `flag`-annotated values into CLI args.
  Add/rename a parameter in the script only. A helper that resolves slot
  proxies must carry the slot keys in its own config whitelist
  (`degrade-check.py` `DEGRADE_DEFAULTS`/`_load_config` include
  `slot_shared_proxy_url` and `slot_gateway_health_timeout_sec`), or slot
  mode fail-closes even though the main config file has them.
- `main()` seeds the global `CFG = load_config()` for every subcommand, not
  just `status`/`run_tui`: TUI actions and CLI paths call helpers that
  default to `CFG` (e.g. `query_one_live` → `_slot_quota_cli`), so an
  unseeded `CFG` fail-closes every quota query in slot mode (`pool detail` /
  `pool report` then render every account as 无数据).
- Live quota scans are serialized with `quota.lock` because every
  `cc-switch provider quota` call may rotate the account's refresh token.
  Decision path defaults to `quota_refresh_mode=smart`: rank candidates from
  the cached `quota_ledger` in `state.json`, live-verify only the chosen
  account (`cc_quota(max_age=10)`) before switching, wake per-account at
  the reset of the window that actually blocks it (5h vs weekly/floor),
  and fall back to a full live scan when the ledger is missing/invalid/
  older than `quota_decision_ttl_sec` or all cached candidates fail
  verification. `quota_refresh_mode=live` restores full scans per decision
  (with `quota_rescan_min_sec` burst reuse). The watch service forces
  exactly one live check on startup and seeds the ledger from it. The
  display snapshot (`quota-cache.json`) is invalidated on every successful
  account switch (`_invalidate_quota_snapshot`) so `status` never keeps the
  old account's `current` marker until the reset-anchored TTL expires.
  `_load_quota_snapshot` validates its row ids against the CURRENT backend
  (slot ids via `_slot_providers`, cc-switch provider table otherwise;
  `cfg` passed through from every caller): comparing slot ids to the CC
  Switch provider table rejected every snapshot in slot mode, so reopening
  the TUI re-queried live every time. Snapshot validity is capped by the
  short `quota_cache_ttl_sec` fallback whenever any enabled non-archived/
  non-shelved row failed transiently or a cached window rolled over
  (terminal archived/shelved/disabled/incomplete/expired rows do not); a
  failed refresh preserves the last-good row with `fetch_error` until a
  newer success arrives, and the TUI retries only failed rows in the
  background after the short TTL instead of freezing a partially failed
  snapshot until the next quota reset. Snapshot writes/invalidation use
  `quota-cache.lock` + unique temp files and merge newer on-disk rows so
  TUI/watcher/status triggers cannot roll each other back; quota scan/auth
  locks fail closed on timeout instead of querying/refreshing unlocked.
  Full quota scans skip archived/shelved/disabled/incomplete accounts (they
  return `skipped_inactive` placeholder rows with no network call and keep
  their last known display row; active-only queries remain the same). On a
  successful switch the cached snapshot's current marker/row is patched
  (`_patch_quota_snapshot_current`) and config-only changes re-freeze it
  (`_revalidate_quota_snapshot`) instead of deleting the cache and forcing
  the next TUI open to re-query every card; an open TUI follows an external
  switch by live-refreshing only the new active account. Trigger handling
  issues one fresh live query per cycle instead of a cached query followed
  by an immediate unlocked retry on failure.
  When every other account's quota query fails (`ok=false`, e.g. transient
  proxy/network error), the watcher must NOT report "所有账号额度已用完":
  it notifies a quota-query failure and retries; scan logs include each
  row's `error`.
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
- Rollout lineage ids must stay unique per Codex home: Codex resolves
  `history_base.thread_id` by scanning rollout filenames and takes the first
  file whose rollout id matches, so a thread's base rollout id (= its thread
  id) must have exactly one file. Flattening/repointing writes a base file
  beside the original base (and repeated passes add one per page); stale
  duplicates make resume resolve the wrong small file and fail with "cutoff
  byte offset is past the source rollout". `_slot_quarantine_duplicate_rollouts`
  keeps the candidate covering the referencing pages' byte cutoffs (newest on
  ties), moves the rest into a backup dir and repoints a threads row that
  pointed at a moved file; flatten/migrate/sync repair pass all call it, and
  lineage parent selection (`_pick_rollout_candidate`,
  `slot_migrate_session._pick_parent_file`) prefers the candidate covering the
  child's `end_byte_offset` over the newest timestamp.
- Daemon handling: never unlink live app-server/updater sockets (protect symlink targets + /proc/net/unix paths), verify every restart with `daemon version` (a non-zero `daemon restart` is failure even if an older server still answers `version`; fall back to stop/start and, for an "unmanaged" server, terminate only the `app-server --managed-daemon` process owning the control socket before starting fresh), and keep the systemd unit `KillMode=process` so watcher lifecycle never kills the Codex daemon. If the current account appears in `flagged_accounts` (e.g. written by a manual CLI/TUI check), the watcher cycle switches away from it and preserves its annotated `disabled_reason`.
- Degrade result panel (`v` / after manual check): record list with pinned
  aligned header (时间/结论/账号/决定性依据/触发) and decisive basis per row
  (`_decisive_check_summary`: degraded audio/capacity/persistent-effort, suspect
  latency, healthy all-passed); expanded detail comes from
  `format_check_evidence_rich(ev, lang, width, masked)` — width-wrapped
  display text (no clipping), collapsed pass reasons, aligned layer tables
  with headers (audio error body shown wrapped), per-model fingerprint
  details/sample tables, wrong-answer-only capability rows. Overlay keys:
  `y` copy current record (`_clipboard_copy`, OSC52 fallback, follows mask),
  `m` toggle masking (`_mask_check_text`: emails/suffix/Bearer/JWT/sk-/
  token JSON/home paths), `o` open containing folder
  (`_open_containing_folder`). Resize re-wraps entries.
- TUI layout: four tabs — Accounts / Sessions / Report / Settings
  (`Tab`/`Shift+Tab`/`1`-`4`; `S` jumps to Sessions; no `e` shortcut to the
  Report tab). Sessions tab shows `_slot_session_catalog` (cross-slot union
  allowed into the active slot): marks `当前` vs source slot, lists subagent
  parent ids. `/` starts incremental search over title/first message/cwd/id/
  source slot/parent/subagent (`r` refreshes); Enter while editing confirms,
  a second Enter calls `_slot_materialize_thread` (invisible sessions from
  other slots are pulled on demand, subagent ids resolve to their root
  parent) then execs `codex resume <resumable_id>`. Report tab renders
  `_pool_report_data` as a compact 3-row KPI card dashboard (可用/废号/切号/池余量
  with composition bar; 4 across on wide terminals, 2×2 on narrow), an overview
  strip mirroring the Accounts 总览 (状态 row: 加号数/并发数/无数据/静置;
  用量 row with numeric `使用/恢复比` 5h/周 + 正常/偏快/过快 verdict, no bar;
  操作 and 环境 rows), horizontally packed/wrapped advice, followed
  by aligned, width-adaptive tables with sticky header/scroll position (`r` refresh):
  long-term stats, added-cohort
  survival analysis (`survival.cohorts` from created_at→dead_at or alive
  age; `†` marks dead lifespan), operation records (degrade-check evidence
  list + recent switches), dependency/script before-vs-after comparison
  (`env_history` snapshots union-merged in `save_state`; ±48h marks /
  switches / dead counts, also estimated from binary/script file mtimes),
  isolation/egress/plan groups, correlated marks, hints, per-account table
  with added/life columns. The old overlay exits remain for Events/Result/
  Detail; `_slot_materialize_thread` uses `slot_migrate_session` so creator
  strip/flatten/projection reset apply. The Accounts tab pins a six-line
  table-style overview board above the
  account list (`总览`: title line, then fixed-label rows `状态` / `用量` /
  `建议` / `操作` / `环境` with cells joined by ` │ `; cells that do not fit the width are
  dropped whole). `操作`: degrade-check script update date + configured
  detection method label (e.g. `降智检测 12-22 │ 方式 音频→指纹+连接→能力`;
  latency without fingerprint shows `连接(探针)`) + account-ops (relogin)
  script update date + isolation method with conversation sharing
  (`环境隔离 bwrap/<proxy label>·对话共享/对话隔离`, via
  `_overview_share_status` over enabled slots' effective `share_sessions`;
  mixed shows `对话共享 n/total`; cc-switch backend is 对话共享 since it
  shares ~/.codex) + SMS balance (`接码 ¥x.00` via smszaoci `/api/session`
  login, warns when below price_fen). `环境`: starts with
  `codex-auto-switch vX.Y.Z·MM-DD` (first cell so width truncation never
  hides the version), then dependency versions instead of online/offline
  status: installed tools show their version, never a ✓ (`cc-switch 5.13.0`,
  `codex 0.179.0`, `续跑(herdr) 0.9.5`, `隔离(bwrap) 0.13.1`,
  `浏览器(Moltskin) 1.0.8` — functional label + product name in parens,
  like 续跑(herdr)); a missing REQUIRED dep shows `{name} ✗` (cc-switch,
  codex, 隔离(bwrap) when slot backend); a missing OPTIONAL dep is hidden
  (续跑(herdr), 浏览器(Moltskin)). `_overview_dep_flags` runs
  `<cmd> --version` (2 s timeout, daemon probe thread) and extracts the
  version token; Moltskin uses the manager `/api/v1/health` version
  (localhost manager-port, never starts the service) or
  `浏览器(Moltskin) ✓` when installed without a version (binary on PATH or
  non-empty data dir). Slot proxy mode `shared` is "共享出口" (shared
  egress, NOT shared conversation — sessions are controlled by
  `share_sessions`); Moltskin display name is `浏览器(Moltskin)`, herdr is
  `续跑(herdr)`, bwrap is `隔离(bwrap)`. The Accounts
  section header row (`账号 ───`) is pinned at `content_top`; rows scroll
  below it (`list_top = content_top + 1`) so the divider stays visible when
  scrolling. Dynamic Moltskin/SMS data is refreshed in a daemon
  thread with a 60 s TTL (`_overview_external_status`, included in TUI busy
  state so completion redraws; placeholders while loading, failure keeps
  last good data). `状态`: `可用 n/总数`, always-visible `废号数
  {week}/{total}（本周/总；detail）` via `_overview_dead_stats` (expired +
  auto-disabled + archived; archived counts as dead; detail parts `失效 n`,
  `降智停用 n`, `归档 n` omit any zero part; week counts deaths with
  timestamp archived_at/disabled_at/last mark in the current local week —
  expired logins carry no timestamp and count only in total), `加号数 {week}/{total}
  （本周/总）` (accounts added since local Monday 00:00 via
  `_overview_add_stats` — returns week/month/total; overview shows week/total
  only; slot.json `created_at` for slots, token `login_at` proxy for
  cc-switch; total = all accounts incl. archived), then
  no-data/shelved/pending when non-zero and `在途 {now}/{limit}
  （峰值 {peak}）` (in-flight probe requests). `用量`: `切号次数 {today}/{week}（今日/本周）` (since
  local midnight / Monday 00:00, from state `switch_history`) — long-term
  (3650 d) `[ts, kind, pid]` history appended by
  `switch_and_resume` (auto), `_record_switch_event` (manual) and the
  watcher's external-switch detection (manual, de-duped within 120 s),
  union-merged in `save_state` (pid = target account); the overview keeps
  only today/week (no month/total): month and total are shown in the
  detail views instead — `pool detail` / TUI `i` adds `切号统计 今日/本周/本月/总`
  and `标记统计 本周/本月/总` via `_account_window_stats` (history plus
  legacy `account_events` totals as lower bound), and `pool report` / TUI
  Report tab (`_pool_report_data` `long_stats`, JSON included) prints a
  `长期统计（月/总）` block with switches, adds and dead counts
  (week/month/total + expired/auto-off/archived breakdown).
  `今日用量 ≈N×` = today's switches + current
  account's consumed 5h fraction (estimate: each limit switch spent one
  window); pool capacity (`总余量`) in full-window units (sum of remaining
  %/100 over enabled healthy accounts, 5h and 7d); `使用/恢复比` shown early
  in the 用量 row as 5h/周 numbers (+ 偏快/过快 verdict, no bar) =
  Σused_fraction / Σelapsed_fraction over enabled healthy accounts for the
  5h and weekly rolling windows, where elapsed_fraction
  (clamped 0.02–1) = (now − (reset − window_len)) / window_len is the
  linear recovery progress; ratio ≥1.5 appends `·偏快` (warn), ≥3 `·过快`
  (err); earliest recovery.
  `建议`: prioritized advice such as the switch target, earliest recovery,
  expired re-login hints, or all-clear — the disabled/shelved advice items
  carry no keyboard-shortcut hints.
  The audit Report tab / `pool report` (`_pool_report_data`, CLI lines via
  `_pool_report_lines`): totals (dead =
  expired + degraded/capacity/flagged-off + **archived**; shelved and manual
  disables are not dead), groups by isolation backend / egress label / plan
  (n, dead, marked, degraded; marked includes capacity/degraded/flagged
  status), mark waves (≥2 distinct accounts
  marked within `MARK_WAVE_GAP_SEC` = 30 min, flagged "same egress" when they
  share one), observed correlation hints (shared un-isolated group dead-rate
  worse than isolated; an egress whose accounts are all dead), and a
  per-account table covering shelved/archived accounts the pool list hides.
  Same data as `pool report [--days N] [--json]` (`_pool_report_data`).
  Body clipped
  above the tip/message/footer lines with automatic scrolling so the
  selected row stays visible; the 3-line account cards mirror CC Switch
  (plan/login date/provider count + remaining bars/percent/reset/relative
  update). Settings hosts policy, Degrade Check, Account Ops and
  System & Service rows.
- Resume watch lifecycle: `check_resume_watch` ends a Herdr `resume_watch`
  entry when the watched rollout shows a new turn-ending event, when the
  pane retires its fresh-session watch, OR (idle settle) once the pane has
  shown activity (`seen_busy`/`seen_activity`) and stayed idle for ≥8 s.
  Limit re-hit alerts are deferred while a `pending_continue` /
  `reconnect_watch` / `waiting` entry for the session is still in flight
  (switch+reconnect routinely exceeds 90 s) and suppressed when the user
  meanwhile finished the turn ok; transient parked continues (pane busy,
  prompt send rc/exception) log only and never pop a resume-failed notice.
  Without the idle fallback a watch whose completion event is unreadable
  (e.g. the transcript moved to a new rollout file after slot
  migrate/flatten) lingered up to 4 h and kept the TUI banner
  (`banner_resuming`) stuck on "N 个会话正在自动续跑" after the turns were
  already done. The banner counts only unconfirmed watches (no `seen_busy`/
  `seen_activity`) plus `exec_running`: once a pane is seen active the
  resumed turn is an ordinary in-progress conversation and must not be
  reported as still auto-resuming.
- TUI live quota: every `tui_live_refresh_sec` (default 15 s, `0` disables)
  the background silently refreshes ONLY the active account and merges it
  via `merge_live_quota_row` (no spinner/message; auto-mode failure keeps
  the last good row). `tui_live_refresh_source` (default `local`, TUI
  Settings enum) picks the reader: `local` calls `local_quota_for` which
  parses the newest usable `rate_limits` block from the account's Codex
  rollout JSONL (`sessions/YYYY/MM/DD/*.jsonl`, event_msg token_count,
  tail-scanned, rolled-over windows zeroed; no network request); `live`
  calls `query_one_live`. A local record older than the row's `queried_at`
  never replaces that row (e.g. fresh live values after a switch). Other
  rows refresh on account switch (`_sync_active_from_backend` restarts the
  timer + full forced live load) or manual `R`/`r`.
- Runtime state/logs: `~/.local/state/codex-auto-switch/`; user config:
  `~/.config/codex-auto-switch/config.json` (hot-reloaded each cycle).

## Verify before committing

Most files in `tests/` are standalone scripts (top-level assertions, no `test_*`
functions): run them directly with `python3 tests/test_<name>.py` rather than
`pytest`. Any test calling `slot_init` must pre-seed a tiny
`cas.STATE_DIR / "runtime" / "releases" / "0.0.0-testseed"` directory before the
first `slot_init` and register `atexit` cleanup of its temp dir. Without the seed,
`slot_init` copies ~1GB per slot of real host runtime releases into `/tmp` (an
8GB tmpfs that cannot CoW-clone from btrfs) and can fill RAM/swap. Also avoid
hardcoding real session UUIDs in fixtures — cross-slot lookup scans real slots.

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

- TUI account cards are two lines: line 1 email + 5h quota, line 2 plan/login date/state/check mark + 7d quota. Isolation (`⚠ <method>`) is shown only when it deviates from the pool majority, `p0`/single-provider/fresh query age are hidden, and healthy dependency versions are muted.

- Sustained-use forecast: every fresh quota reading feeds `usage-samples.json` (cumulative consumed 5h windows / weekly fractions, `_usage_ledger_update`); burn rate = windows per active hour (fallbacks: current-quota snapshot, switch history), weekly price of a window from the same ledger. `_sustain_forecast` simulates the pool (5h/7d resets, lowest-5h-first) to give runway, wait after exhaustion and the stall-free account count; shown in the Accounts overview usage row, the Report tab "持续使用测算" section, `pool report` and `d["sustain"]`. Report also carries 28-day trend sparklines (switches/adds/dead), dead-rate bars in group/cohort tables, and a Kaplan–Meier survival curve (`survival.km`).
