# Shared-store rollout hygiene

## Problem

The shared global session store accumulated multiple rollout files for the
same thread id (history_base continuation pages plus older canonical-named
copies). Codex daemon startup/repair state DB backfill scans `sessions/` and
picks one file per thread id; when it picks a page or old copy, the slot's
`threads` row points at a truncated rollout and `codex resume <id>` shows a
missing/incomplete conversation (observed for TPFSBB `01a26f62…` and
`01a27eb1…` in slot-24).

## Invariants

- For every thread id in `shared/canonical-index.json`, only its canonical
  self-contained rollout may remain under `shared/{sessions,archived_sessions}`.
- Non-canonical page/old-duplicate files are moved (never deleted) to
  `shared/quarantine-rollouts/<ts>/` with a manifest; unindexed threads
  (active side chats) and their files stay untouched.
- Slot `threads` rows pointing anywhere other than the canonical file are
  reconciled to the slot-view canonical path, preferring metadata from the
  newest healthy row in another slot DB, and resetting paginated-history
  projections.

## Acceptance criteria

- **AC-1**: `_slot_global_quarantine_stale_rollouts` moves page and old-copy
  files for indexed threads, keeps canonical and unindexed side-chat files.
- **AC-2**: `_slot_reconcile_global_rows` repairs a stale slot row's path and
  metadata from another slot's healthy canonical row.
- **AC-3**: both helpers are idempotent and run before daemon start in
  `slot_start` (and cleanup on `slot_init`).
- **AC-4**: `tests/test_slot_rollout_hygiene.py` and the existing global
  session store tests pass.
