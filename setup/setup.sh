#!/usr/bin/env bash
set -euo pipefail

SCRIPTS_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(dirname "$SCRIPTS_DIR")"
# shellcheck source=setup/lib.sh
. "$SCRIPTS_DIR/lib.sh"
write_layout
export_layout

stage() { echo; echo "============ [$1] $2 ============"; }
skip()  { echo "  [skip] $1"; }

stage "1/6" "dependencies"
bash "$SCRIPTS_DIR/install_native.sh"
bash "$SCRIPTS_DIR/install_mediamtx.sh"
bash "$SCRIPTS_DIR/install_hotspot.sh"

stage "2/6" "TensorRT engines (YOLO26m detect + pose)"
bash "$SCRIPTS_DIR/export_engines.sh"

stage "3/6" "fleet tunnel (frpc)"
bash "$REPO_DIR/cloud/install_frpc.sh"

stage "4/6" "systemd services"
bash "$SCRIPTS_DIR/install_api_key.sh"
bash "$SCRIPTS_DIR/install_service.sh"
bash "$SCRIPTS_DIR/install_reboot_timer.sh"
remove_fleet_agent
setup_edge_id
sudo systemctl restart ceravis

stage "5/6" "manual-reboot password"
if sudo -n test -f "$(data_dir)/reboot_auth.json" 2>/dev/null \
   || [ -f "$(data_dir)/reboot_auth.json" ]; then
    skip "already set (re-run setup/set_reboot_password.py to change it)"
elif [ -t 0 ]; then
    python3 "$SCRIPTS_DIR/set_reboot_password.py" || \
        echo "  (skipped — set it later with setup/set_reboot_password.py)"
else
    skip "non-interactive shell — run setup/set_reboot_password.py later"
fi

bash "$SCRIPTS_DIR/record_versions.sh" >/dev/null || echo "  (the versions file was not written)"

stage "6/6" "verification"
bash "$SCRIPTS_DIR/check_jetson.sh" || {
    echo "Doctor reported failures — fix the [FAIL] lines and re-run setup.sh"
    exit 1
}

echo
echo "============================================================"
echo "  CERAVIS is up."
IP=$(hostname -I 2>/dev/null | awk '{print $1}')
echo "  Live Wall:   http://${IP:-<jetson-ip>}:8000/"
echo "  Setup:       http://${IP:-<jetson-ip>}:8000/ui/setup.html"
echo "  AI Monitor:  http://${IP:-<jetson-ip>}:8000/ui/monitor.html"
echo "  Logs:        journalctl -u ceravis -f"
echo
echo "  NEXT: register the account at /ui/setup.html. The edge_id comes from"
echo "  the fleet (FMS) enrollment above; the device keys cloud/frpc.toml to it"
echo "  and restarts the tunnel itself — no manual step."
echo "============================================================"
