# Reconnect recovery & post-reconnect continue

## Problem

When a slot daemon restarts (switch / failed switch rollback / daemon death),
Codex TUIs lose the app server and show one of several reconnect screens:

- `Couldn't reconnect to the app server` + `1. Try again / 2. Exit`
- `Automatic reconnect failed` / `Automatic reconnect timed out`
- `Automatic reconnect could not restore this session`
- `• Reconnecting to server… (Ns)` (auto-retry that can hang while Herdr
  still reports the pane as `working`)

The watcher's reconnect sweep only matched two legacy phrases on
`--source detection` text and only for idle/done/blocked panes, so panes on
the new screen wording or with status `working` were never retried. Even
when Ctrl+R restored the connection, no continuation was dispatched, so a
session whose last turn ended on a usage limit/capacity error (or a turn
interrupted by the daemon stop) stayed idle.

## Hard constraints

- Only use the visible screen (`--source visible`) for reconnect detection so
  old scrollback never triggers Ctrl+R on a working pane.
- Retry Ctrl+R for every pane stuck on reconnect failure/progress, including
  `working` panes and panes showing the new 0.180 screen.
- After a pane recovers, auto-continue only when `auto_continue` is enabled
  with a non-empty prompt and a resume backend, the session is not in
  `waiting`, no resume watch exists for it, and its rollout proves a
  resumable last completion (usage limit/capacity), an in-flight turn cut by
  the daemon stop, or a parked `pending_continue` entry.
- Never auto-continue a cleanly completed or manually interrupted session.
- Do not auto-continue while a pane is still on a reconnect screen; defer
  `pending_continue` dispatch instead of blocking 90 s on a wedged pane.
- Slot runtime release staging must preserve symlinks (the daemon installer
  compares release contents; dereferenced `codex -> bin/codex` links made a
  fresh slot fail to start and roll back every switch, restarting the daemon
  and disconnecting every pane).

## Acceptance criteria

- **AC-1**: visible-screen reconnect matchers recognize all listed failure
  and in-progress wordings.
- **AC-2**: a pane on any reconnect screen (including `working`) receives
  Ctrl+R; failed send retries later; recovery clears state.
- **AC-3**: a recovered pane whose rollout last completion is a usage
  limit/capacity error is continued once with the configured prompt.
- **AC-4**: a recovered pane with a dangling in-flight turn or parked
  `pending_continue` is continued; a cleanly finished or `turn_aborted`
  session and a `waiting` session are not.
- **AC-5**: `retry_pending_continues` defers panes currently showing a
  reconnect screen without waiting 65–90 s.
- **AC-6**: `_smart_copy_tree` preserves symlinks; `_seed_runtime_repo_from_host`
  and `_provision_runtime_releases` repair already-dereferenced symlinks, so
  the post-fix runtime release layout matches the CLI installer layout.
- **AC-7**: a focused regression test script exercises AC-1..AC-6 and passes;
  existing tests still pass.
- **AC-8**: when the visible screen shows the agents Command Center or an
  open Codex side conversation, no Herdr continue/resend prompt is sent
  into that pane; a non-fresh main-thread continue is queued by thread id
  through the app server (`codex queue --resume`) instead, resume watches
  queue once and pause pane-status handling, and fresh `/new` handoffs
  still park until the panel closes.
- **AC-9**: a limit re-hit deferred for main-cycle recovery does not alert
  at 90 s while a pending_continue/reconnect/waiting entry for the session
  is still in flight, nor after the user finishes the turn ok; transient
  parked continues (pane busy, prompt send rc/exception) do not pop a
  resume-failed notice.
- **AC-10**: a cleanly completed turn is never continued merely because a
  stale usage-limit banner remains visible in the transcript; only a live
  limit dialog (header + enter-select/esc-back footer) may override the
  rollout final gate.
- **AC-11**: a plain `codex` launch (argv names no session) still busy-carries
  via its Herdr agent binding (argv sid wins when present), and a turn
  aborted inside a recorded switch window is resumed after reconnect
  instead of being stranded as a manual interrupt.
