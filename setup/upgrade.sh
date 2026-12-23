#!/usr/bin/env bash
set -euo pipefail

SETUP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(dirname "$SETUP_DIR")"
EDGE_DIR="$REPO_DIR/edge"
cd "$EDGE_DIR"

if [ -z "${CERAVIS_UPGRADE_PULLED:-}" ]; then
    echo "== [1/6] latest code =="
    git -C "$REPO_DIR" pull --ff-only || echo "  (pull skipped — resolve manually if needed)"
    CERAVIS_UPGRADE_PULLED=1 exec bash "$SETUP_DIR/upgrade.sh" "$@"
fi

# shellcheck source=setup/lib.sh
. "$SETUP_DIR/lib.sh"
write_layout

echo "== [2/6] purge stale caches =="
rm -rf /tmp/ceravis-export-venv
pip3 cache purge 2>/dev/null || true
find "$EDGE_DIR" -type d -name __pycache__ -prune -exec rm -rf {} + 2>/dev/null || true
sudo apt-get autoremove -y >/dev/null 2>&1 || true
echo "  cleaned."

echo "== [3/6] dependencies (scipy/matplotlib via apt fixes 'No module scipy') =="
bash "$SETUP_DIR/install_native.sh"

echo "== [4/6] AI models (any ONNX or engine still missing) =="
bash "$SETUP_DIR/export_engines.sh"

echo "== [5/6] restart service =="
bash "$SETUP_DIR/install_api_key.sh"
bash "$SETUP_DIR/install_service.sh"
sudo systemctl restart ceravis
remove_fleet_agent
setup_edge_id
if [ -f /etc/frp/frpc.toml ]; then
    frpc_private_config /etc/frp/frpc.toml
    install_unit "$REPO_DIR/cloud/systemd/frpc.service"
    sudo install -m0755 "$REPO_DIR/cloud/apply_edge_id.sh" /usr/local/bin/ceravis-apply-edge-id
    sudo systemctl daemon-reload
fi
bash "$SETUP_DIR/record_versions.sh" >/dev/null || echo "  (the versions file was not written)"
sleep 6

echo "== [6/6] verify =="
bash "$SETUP_DIR/check_jetson.sh" || true
echo "-- live service status --"
(cd "$EDGE_DIR" && python3 -m tools.status) || echo "  (service status reported an issue — see above)"
IP=$(hostname -I 2>/dev/null | awk '{print $1}')
echo
echo "============================================================"
echo "  Upgrade complete."
echo "  UI:     http://${IP:-<jetson-ip>}:8000/ui/setup.html"
echo "  Status:  cd $EDGE_DIR && python3 -m tools.status"
echo "  Logs:   journalctl -u ceravis -f"
echo "============================================================"
