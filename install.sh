#!/bin/sh
set -eu
cd "$(dirname "$0")"
install -m 0755 codex-quota-watch "$HOME/.local/bin/codex-quota-watch"
mkdir -p "$HOME/.config/systemd/user"
install -m 0644 codex-quota-watch.service "$HOME/.config/systemd/user/codex-quota-watch.service"
systemctl --user daemon-reload
systemctl --user enable --now codex-quota-watch.service
echo "codex-quota-watch installed and started."
echo "Check quota overview with: codex-quota-watch status"
echo "Logs: journalctl --user -u codex-quota-watch -f"
