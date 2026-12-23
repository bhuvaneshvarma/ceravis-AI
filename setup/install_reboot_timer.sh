#!/usr/bin/env bash
set -euo pipefail

# shellcheck source=setup/lib.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib.sh"

for unit in ceravis-reboot.service ceravis-reboot.timer; do
    install_unit "$EDGE_DIR/infra/systemd/$unit"
done

install_sudoers ceravis-reboot "$CERAVIS_USER ALL=(root) NOPASSWD: /bin/systemctl reboot"
echo "sudoers rule installed for '$CERAVIS_USER' (/etc/sudoers.d/ceravis-reboot)"

sudo systemctl enable --now systemd-timesyncd 2>/dev/null \
    && echo "systemd-timesyncd enabled (network time + persistent clock)" \
    || echo "note: systemd-timesyncd not available — ensure SOME NTP client runs"
sudo systemctl enable systemd-time-wait-sync 2>/dev/null \
    && echo "systemd-time-wait-sync enabled (time-sync.target now means synced)" \
    || echo "note: systemd-time-wait-sync not available — the in-script clock guard still applies"

if [ ! -d /var/log/journal ]; then
    if sudo mkdir -p /var/log/journal; then
        sudo systemd-tmpfiles --create --prefix /var/log/journal 2>/dev/null || true
        sudo journalctl --flush 2>/dev/null || true
        echo "persistent journal enabled (/var/log/journal) — reboot history now survives"
    else
        echo "note: could not enable a persistent journal — decisions still land in data/cloud_calls.jsonl"
    fi
else
    echo "persistent journal already on (/var/log/journal)"
fi

sudo systemctl daemon-reload
sudo systemctl enable --now --no-block ceravis-reboot.timer

echo
systemctl list-timers ceravis-reboot.timer --no-pager || true
echo
echo "Next run above is the REAL schedule (03:00 + up to 1h random)."
echo
echo "Set the manual-reboot password:  python3 setup/set_reboot_password.py"
echo "Check status:                    curl -s localhost:8000/api/v1/system/reboot"
echo "Dry-run tonight's logic now:     sudo systemctl start ceravis-reboot.service"
echo "                                 (this REALLY reboots if the safety check passes)"
echo "Disable:                         sudo systemctl disable --now ceravis-reboot.timer"
