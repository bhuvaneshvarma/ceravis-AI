#!/usr/bin/env bash
set -euo pipefail

# shellcheck source=setup/lib.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib.sh"

MIGRATE=0; STORE_ONLY=0
for a in "$@"; do
    case "$a" in
        --migrate) MIGRATE=1 ;;
        --store-only) STORE_ONLY=1 ;;
        *) echo "usage: sudo bash $0 [--migrate] [--store-only]" >&2; exit 2 ;;
    esac
done
IDENTITY="${FMS_IDENTITY_FILE:-/var/lib/ceravis-fleet-agent/identity.json}"
TARGET="$CERAVIS_CREDSTORE/edge_id"
UNIT="${CERAVIS_UNIT_DIR:-/etc/systemd/system}/ceravis.service"

[ "$(id -u)" = 0 ] || { echo "run as root: sudo bash $0" >&2; exit 1; }
exec 9>"${CERAVIS_SYNC_LOCK:-/run/ceravis-edge-id.lock}"
flock 9

json_value() {
    "$CERAVIS_PYTHON" -I -c '
import json, sys
try:
    data = json.load(open(sys.argv[1], encoding="utf-8"))
    value = data.get(sys.argv[2]) if isinstance(data, dict) else ""
    print(value if isinstance(value, str) else "")
except (OSError, ValueError):
    print("")' "$1" "$2"
}
routable() { [[ "$1" =~ ^[A-Za-z0-9_-]{3,128}$ ]]; }

EID=""; FROM=""; STATUS=0
if [ -s "$IDENTITY" ]; then
    EID="$(json_value "$IDENTITY" edge_id)"; FROM="the central server (its agent's identity)"
elif [ "$MIGRATE" = 1 ] && [ ! -s "$TARGET" ] && [ -s "$(data_dir)/account.json" ]; then
    EID="$(json_value "$(data_dir)/account.json" edgeId)"
    FROM="this home's app-server edge_id, kept until the FMS confirms it"
fi

CHANGED=0
if [ -z "$FROM" ]; then
    echo "edge_id: not enrolled with the fleet yet — nothing to hand over"
elif [ -z "$EID" ] && [ ! -s "$IDENTITY" ]; then
    echo "edge_id: not enrolled with the fleet yet, and no earlier edge_id to keep"
elif ! routable "$EID"; then
    echo "edge_id: $FROM gives no usable edge_id ('$EID') — nothing changed" >&2
    STATUS=2
elif [ "$(cat "$TARGET" 2>/dev/null || true)" != "$EID" ]; then
    install -d -m 0700 -o root -g root "$CERAVIS_CREDSTORE"
    (umask 077 && printf '%s' "$EID" > "$TARGET.new" && mv -f "$TARGET.new" "$TARGET")
    echo "edge_id: $EID ($FROM) stored in $TARGET (root only)"
    CHANGED=1
fi

if [ "$STORE_ONLY" = 0 ]; then
    if [ -f "$UNIT" ]; then
        loads=0; exists=0
        grep -q '^LoadCredential=edge_id:' "$UNIT" && loads=1
        [ -s "$TARGET" ] && exists=1
        if [ "$loads" != "$exists" ]; then
            install_unit "$EDGE_DIR/infra/systemd/ceravis.service"
            systemctl daemon-reload
            CHANGED=1
        fi
    fi
    if [ "$CHANGED" = 1 ]; then
        systemctl --no-block try-restart ceravis
        echo "edge_id: ceravis restart requested"
    fi
fi
exit "$STATUS"
