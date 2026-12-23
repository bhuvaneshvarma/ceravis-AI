#!/usr/bin/env bash
set -euo pipefail

# shellcheck source=setup/lib.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib.sh"

KEY_FILE="$CERAVIS_CREDSTORE/ceravis_api_key"
LEGACY=/etc/ceravis/secrets.env

KEY="${CERAVIS_API_KEY:-}"
if [ "${1:-}" = "--replace" ] && [ -z "$KEY" ]; then
    if [ -t 0 ]; then
        read -r -s -p "The NEW CERAVIS app-server API key (not shown): " KEY || KEY=""
        echo
    else
        read -r KEY || [ -n "$KEY" ] || KEY=""
    fi
    KEY="$(printf '%s' "$KEY" | tr -d '\r"'"'"' ' || true)"
    [ -n "$KEY" ] || { echo "refusing: no key given — the stored key is unchanged" >&2; exit 2; }
fi
if [ -z "$KEY" ] && ! sudo test -s "$KEY_FILE" && sudo test -s "$LEGACY"; then
    KEY="$(sudo sed -n 's/^[[:space:]]*CERAVIS_API_KEY[[:space:]]*=[[:space:]]*//p' "$LEGACY" \
           | tail -1 | tr -d '\r"'"'"' ')"
    [ -n "$KEY" ] && echo "Moving the API key from $LEGACY to $KEY_FILE."
fi
if [ -z "$KEY" ] && ! sudo test -s "$KEY_FILE" && [ -t 0 ]; then
    read -r -s -p "CERAVIS app-server API key (Enter to skip): " KEY || KEY=""
    echo
fi
if [ -n "$KEY" ]; then
    case "$KEY" in
        *[!A-Za-z0-9._~+/=-]*) echo "refusing: the key has unexpected characters" >&2; exit 2 ;;
    esac
    sudo install -d -m 700 -o root -g root "$(dirname "$KEY_FILE")"
    if sudo test -s "$KEY_FILE" && [ "$(sudo cat "$KEY_FILE")" = "$KEY" ]; then
        echo "The API key in $KEY_FILE is already this one."
    else
        printf '%s' "$KEY" \
            | sudo sh -c "umask 077 && cat > '$KEY_FILE.new' && mv -f '$KEY_FILE.new' '$KEY_FILE'"
        echo "API key saved to $KEY_FILE (root only)."
        if [ -f /etc/systemd/system/ceravis.service ]; then
            install_unit "$EDGE_DIR/infra/systemd/ceravis.service"
            sudo systemctl daemon-reload
            sudo systemctl try-restart ceravis && echo "ceravis restarted with the new key."
        fi
    fi
    if sudo test -f "$LEGACY" && ! sudo grep -qv '^[[:space:]]*\(#\|$\|CERAVIS_API_KEY[[:space:]]*=\)' "$LEGACY"; then
        sudo rm -f "$LEGACY"
    fi
elif sudo test -s "$KEY_FILE"; then
    echo "Keeping the API key in $KEY_FILE (to replace it: bash $0 --replace)."
else
    echo "NOTE: no API key given, and /api/v1/system/status will say so. Without a valid"
    echo "      key the app server refuses this device's calls (alerts stay queued, not"
    echo "      lost). Re-run this with the key."
fi
