#!/bin/sh
# codex-auto-switch shim: routes `codex resume <id>` across relay / slot modes.
# Disable temporarily with CODEX_AUTO_SWITCH_CODEX_SHIM=0.
exec codex-auto-switch __codex-shim "$@"
