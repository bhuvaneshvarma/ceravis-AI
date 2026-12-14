#!/usr/bin/env bash
# =============================================================
# CERAVIS one-shot upgrade of a development clone
# =============================================================
# Pulls latest code, purges stale caches, repairs dependencies
# (scipy/matplotlib via apt), builds any missing AI engine, and restarts the
# service. Idempotent — safe to re-run.
#
# Run:  bash setup/upgrade.sh
#
# After its pull it starts again on the NEW copy of itself, so steps the pull
# brings run on this upgrade. A device whose copy predates that runs its OLD
# steps on the upgrade that brings it: run `bash setup/upgrade.sh` once more
# there.
set -euo pipefail

SETUP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(dirname "$SETUP_DIR")"
EDGE_DIR="$REPO_DIR/edge"
cd "$EDGE_DIR"

# bash goes on reading the copy of this file it started with — the pull must
# not leave the rest of the upgrade running the old steps. Once (env guard).
if [ -z "${CERAVIS_UPGRADE_PULLED:-}" ]; then
    echo "== [1/6] latest code =="
    git -C "$REPO_DIR" pull --ff-only || echo "  (pull skipped — resolve manually if needed)"
    CERAVIS_UPGRADE_PULLED=1 exec bash "$SETUP_DIR/upgrade.sh" "$@"
fi

# The device's layout file — a clone set up before it existed gets it now.
# shellcheck source=setup/lib.sh
. "$SETUP_DIR/lib.sh"
write_layout

echo "== [2/6] purge stale caches =="
rm -rf /tmp/ceravis-export-venv          # rebuilt clean by export_engines.sh
pip3 cache purge 2>/dev/null || true
find "$EDGE_DIR" -type d -name __pycache__ -prune -exec rm -rf {} + 2>/dev/null || true
sudo apt-get autoremove -y >/dev/null 2>&1 || true
echo "  cleaned."

echo "== [3/6] dependencies (scipy/matplotlib via apt fixes 'No module scipy') =="
bash "$SETUP_DIR/install_native.sh"

echo "== [4/6] AI models (any ONNX or engine still missing) =="
bash "$SETUP_DIR/export_engines.sh"

echo "== [5/6] restart service =="
# The app-server API key lives in the root-only /etc/ceravis/credstore, not in
# the public repo: asked for once (a stored key is kept, an older secrets.env
# key is moved there), then the unit is re-installed so it hands the key over —
# both before the restart that has to pick it up.
bash "$SETUP_DIR/install_api_key.sh"
bash "$SETUP_DIR/install_service.sh"
sudo systemctl restart ceravis
# The fleet agent is no longer part of CERAVIS: a leftover one is removed; the
# edge_id hand-over stays (setup/lib.sh).
remove_fleet_agent
setup_edge_id
# The tunnel (installed by setup.sh): its unit and edge_id helper follow the code,
# and its config - it holds the tunnel token - is made private now.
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
