#!/usr/bin/env bash
set -euo pipefail

# shellcheck source=setup/lib.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib.sh"

install_unit "$EDGE_DIR/infra/systemd/ceravis.service"

sudo systemctl daemon-reload
sudo systemctl enable --now ceravis

echo
systemctl status ceravis --no-pager || true
echo
echo "Logs:    journalctl -u ceravis -f"
echo "Stop:    sudo systemctl stop ceravis"
echo "Restart: sudo systemctl restart ceravis"
