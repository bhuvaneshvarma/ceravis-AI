#!/usr/bin/env bash
set -euo pipefail

# shellcheck source=setup/lib.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib.sh"
SVC_USER="$CERAVIS_USER"
JS_RULE=/etc/polkit-1/rules.d/50-ceravis-network.rules
PKLA_RULE=/etc/polkit-1/localauthority/50-local.d/50-ceravis-network.pkla

if [ "$SVC_USER" = "root" ]; then
    echo "REFUSED: could not resolve a non-root service user." >&2
    echo "  Run as the service user:  bash setup/install_hotspot.sh" >&2
    echo "  or pin it:                CERAVIS_USER=ceravis bash setup/install_hotspot.sh" >&2
    exit 1
fi

PK_VER="$(pkaction --version 2>/dev/null | grep -oE '[0-9]+(\.[0-9]+)?' | head -1 || true)"
use_pkla=0
case "$PK_VER" in
    0.0*|0.10[0-5]) use_pkla=1 ;;
    "")             use_pkla=1 ;;
esac

if [ "$use_pkla" -eq 1 ]; then
    sudo rm -f "$JS_RULE"
    sudo mkdir -p "$(dirname "$PKLA_RULE")"
    sudo tee "$PKLA_RULE" >/dev/null <<EOF
[Let the CERAVIS service user ($SVC_USER) manage NetworkManager]
Identity=unix-user:$SVC_USER
Action=org.freedesktop.NetworkManager.*
ResultAny=yes
ResultInactive=yes
ResultActive=yes
EOF
    RULE="$PKLA_RULE"
    echo "polkit ${PK_VER:-unknown}: using legacy .pkla backend"
else
    sudo rm -f "$PKLA_RULE"
    sudo mkdir -p "$(dirname "$JS_RULE")"
    sudo tee "$JS_RULE" >/dev/null <<EOF
// Allow the CERAVIS service user ($SVC_USER) to manage NetworkManager
// (needed for the device hotspot the WiFi cameras join).
polkit.addRule(function(action, subject) {
    if (action.id.indexOf("org.freedesktop.NetworkManager.") === 0 &&
        subject.user === "$SVC_USER") {
        return polkit.Result.YES;
    }
});
EOF
    RULE="$JS_RULE"
    echo "polkit $PK_VER: using JavaScript rules.d backend"
fi

sudo systemctl restart polkit 2>/dev/null || true

if command -v nmcli >/dev/null 2>&1; then
    PERMS="$(sudo -u "$SVC_USER" nmcli -t -f PERMISSION,VALUE general permissions 2>/dev/null || true)"
    if echo "$PERMS" | grep -q "settings.modify.system:yes"; then
        echo "Polkit rule installed: $RULE"
        echo "  verified: '$SVC_USER' may create/modify NetworkManager connections."
    else
        echo "Polkit rule written to $RULE, but '$SVC_USER' is still NOT" >&2
        echo "  authorised (settings.modify.system is not 'yes')." >&2
        echo "  polkit version seen: ${PK_VER:-unknown}" >&2
        echo "  Check:  journalctl -u polkit -n 20" >&2
        exit 1
    fi
    WIFI=$(nmcli -t -f DEVICE,TYPE device 2>/dev/null | awk -F: '$2=="wifi"{print $1; exit}')
    if [ -n "${WIFI:-}" ]; then
        echo "  WiFi radio found: $WIFI (the AP will run on this)."
    else
        echo "  NOTE: no WiFi device detected — a hotspot needs one." >&2
    fi
else
    echo "Polkit rule installed: $RULE (nmcli absent — cannot verify here)."
fi

if command -v rfkill >/dev/null 2>&1 && rfkill list bluetooth 2>/dev/null | grep -q .; then
    sudo systemctl disable --now bluetooth.service 2>/dev/null || true
    sudo systemctl mask bluetooth.service >/dev/null 2>&1 || true
    sudo rfkill block bluetooth
    if rfkill list bluetooth | grep -q "Soft blocked: no"; then
        echo "  WARNING: Bluetooth is still on (rfkill block did not take)." >&2
    else
        echo "  Bluetooth radio OFF and its service masked (the antenna is the hotspot's alone)."
    fi
fi
if command -v nmcli >/dev/null 2>&1 \
        && nmcli -t -f NAME connection show 2>/dev/null | grep -qx "ceravis-hotspot"; then
    sudo -u "$SVC_USER" nmcli connection modify ceravis-hotspot 802-11-wireless.powersave 2 \
        && echo "  Hotspot power saving OFF (applies at the hotspot's next start / reboot)."
fi

echo "Change it: run this script again with the new name and password."
