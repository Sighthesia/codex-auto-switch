#!/bin/sh
set -eu
cd "$(dirname "$0")"
install -m 0755 codex-auto-switch "$HOME/.local/bin/codex-auto-switch"
install -m 0755 tools/relogin-moltskin.py "$HOME/.local/bin/codex-auto-switch-relogin"
install -m 0755 tools/degrade-check.py "$HOME/.local/bin/codex-auto-switch-degrade"
install -m 0755 tools/slot-gateway.py "$HOME/.local/bin/codex-auto-switch-slot-gateway"
install -m 0755 tools/slot-probe.py "$HOME/.local/bin/codex-auto-switch-slot-probe"
install -m 0755 tools/usage-sync.py "$HOME/.local/bin/codex-auto-switch-usage-sync"
# Shim so plain `codex resume <id>` transparently routes relay vs slot accounts.
if [ -e "$HOME/.local/bin/codex" ] && ! grep -q "codex-auto-switch __codex-shim" "$HOME/.local/bin/codex" 2>/dev/null; then
  cp -p "$HOME/.local/bin/codex" "$HOME/.local/bin/codex.bak-codex-auto-switch"
fi
install -m 0755 tools/codex-shim.sh "$HOME/.local/bin/codex"
mkdir -p "$HOME/.config/systemd/user" "$HOME/.config/codex-auto-switch"
install -m 0644 codex-auto-switch.service "$HOME/.config/systemd/user/codex-auto-switch.service"
install -m 0644 codex-auto-switch.timer "$HOME/.config/systemd/user/codex-auto-switch.timer"
install -m 0644 codex-auto-switch-ensure.service "$HOME/.config/systemd/user/codex-auto-switch-ensure.service"
# On-demand by default: the watcher exits when no Codex client is running,
# and the minutely timer starts it again when Codex launches. The watch
# service itself is NOT enabled at login.
if [ ! -f "$HOME/.config/codex-auto-switch/config.json" ]; then
  printf '{\n "exit_when_idle": true\n}\n' > "$HOME/.config/codex-auto-switch/config.json"
fi
systemctl --user daemon-reload
systemctl --user enable --now codex-auto-switch.timer
echo "codex-auto-switch installed (on-demand)."
echo "It starts automatically within a minute of launching Codex, and exits when Codex is closed."
echo "Quota overview / TUI:  codex-auto-switch status   |   codex-auto-switch tui"
echo "Tip: enable Auto-merge sessions in the TUI to show all accounts' sessions in Codex's native picker after a switch."
echo "Always-on instead:     systemctl --user enable --now codex-auto-switch.service"
echo "Logs:                  journalctl --user -u codex-auto-switch -f"
