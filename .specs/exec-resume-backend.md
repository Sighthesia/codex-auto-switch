# Spec: exec-resume backend (Herdr-less headless continuation)

## Goal
When account switching triggers a resume, support a backend that does not
need Herdr key injection: terminate the TUI process holding the session,
then run `codex exec resume <session-id> <prompt>` headless in the
background. Also decouple detection from Herdr so the backend can trigger
on machines without Herdr panes.

## Hard constraints
- Never kill the app-server daemon or any `app-server` process (cmdline
  filter); only processes holding the session's rollout file.
- DRY_RUN spawns and kills nothing.
- Quota-confirmation gate (current account five/seven >= 100) still applies
  to DB-scan triggers.
- DB-scan detection only fires for limit events inside
  `exec_resume_window_sec` (default 600) and per-session cooldown
  (`trigger_cooldown_sec`, key `sess:<id>`).
- One exec-resume per session at a time (`exec_running` registry in state).
- Windows: no process-kill path; exec spawn attempted, failure logged.

## Config
- `resume_backend`: `auto` (default) | `herdr` | `exec` | `none`
  - auto: Herdr panes use dismiss+prompt; pane-less sessions use exec.
  - herdr: never exec (legacy behavior).
  - exec: all affected sessions use exec (their TUIs are terminated);
    pane-less sessions included.
  - none: switch account only, no resume attempt.
- `exec_resume_window_sec`: int, default 600, range 60..86400.

## Acceptance criteria
- AC-1: `resume_backend` validates against auto/herdr/exec/none; invalid
  value falls back to auto with a WARN (existing config machinery).
- AC-2: DB-scan finds a fresh usage-limit completion in a session with no
  Herdr pane and adds it as affected `sess:<id>`; stale events (outside
  window) do not fire; registered sessions are excluded (offset scan owns
  them).
- AC-3: exec path kills the holder TUI pid (discovered via
  `codex resume <sid>` cmdline, else unambiguous plain-codex cwd match;
  daemon excluded), spawns detached
  `codex exec resume --skip-git-repo-check`, rollout gains a new
  task_complete with zero bad-JSON lines afterwards.
- AC-4: backend=herdr never spawns exec; backend=exec skips the Herdr
  continue loop and execs pane sessions too; backend=none does neither.
- AC-5: a session already in `exec_running` with a live pid is skipped;
  dead entries are pruned at cycle start with a completion log.
- AC-6: app-server/daemon pids are never terminated; DRY_RUN is inert.
- AC-7: installed service runs the new code cleanly for >= 2 cycles and
  `status` output is unchanged in shape.
- AC-8 (multi-pane race): a trigger whose event predates a recent switch
  (<1800s) resumes its panes in place on the current account instead of
  being discarded as a false marker; DRY_RUN sends no keys.
- AC-9: exec spawn uses a pending-retry queue (daemon holds the
  active-writer registration ~1-2 min after TUI death): fast-conflict
  failures retry every 20s up to 12 attempts/600s; an attempt alive
  >20s is promoted to exec_running.

## Verification (2026-12-15)
- AC-1: invalid resume_backend falls back to auto with WARN; valid exec accepted.
- AC-2: scan_recent_limit_sessions with 86400s window finds same-day limit
  sessions; 60s window finds none. Registered sessions excluded by caller.
- AC-3/AC-9: e2e vs real TUI session — holder pid found via cmdline,
  SIGTERM kills TUI, attempts 1-3 conflict (daemon writer held ~80s),
  attempt 4 executed a real turn (rejected only by the then-exhausted
  account quota, which the limit-give-up path now handles); rollout
  bad-JSON = 0; real state.json untouched (STATE_FILE also redirected).
- AC-4: _resume_dispatch unit-checked for auto/herdr/exec/none.
- AC-5: duplicate queue/run skipped; promotion after >20s alive and
  conflict-retry scheduling unit-checked; limit-hit log drops pending.
- AC-6: app-server pids excluded by cmdline filter (live-verified list);
  DRY_RUN spawns/kills nothing (dry-run cycle entered WAITING only).
- AC-8: handle_resume_only DRY_RUN logs dispatch, sends no keys;
  WAITING union merge unit-checked with two panes + one sess: entry.
- AC-7: service restarted on new code; clean startup, state keys intact.

## Out of scope
- Reopening the TUI after exec completes (user runs `codex resume`).
- Interactive approval handling in headless turns (documented caveat).
- macOS/Windows holder-pid discovery beyond lsof where available.
