#!/bin/sh
set -eu
cd "$(dirname "$0")"
install -m 0755 codex-auto-switch "$HOME/.local/bin/codex-auto-switch"
mkdir -p "$HOME/.config/systemd/user"
install -m 0644 codex-auto-switch.service "$HOME/.config/systemd/user/codex-auto-switch.service"
systemctl --user daemon-reload
systemctl --user enable --now codex-auto-switch.service
echo "codex-auto-switch installed and started."
echo "Check quota overview with: codex-auto-switch status"
echo "Logs: journalctl --user -u codex-auto-switch -f"
