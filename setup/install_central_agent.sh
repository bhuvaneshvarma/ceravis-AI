#!/usr/bin/env bash
# =============================================================
# Join this device to the central FMS server: run the FMS's own install
# command, once, as root. The command (with the FMS API link in it) comes from
# ceravis-secrets.env as CENTRAL_AGENT_CMD; the install keeps it in the
# root-only credential /etc/ceravis/credstore/central_agent_cmd and runs this
# script at its end, once CERAVIS itself is up.
#
#   sudo bash setup/install_central_agent.sh            run it if not run yet
#   sudo bash setup/install_central_agent.sh --force    run it again
#   sudo bash setup/install_central_agent.sh --status   done / failed / not set
#
# The command runs with CERAVIS_DEVICE_ID (this device's deviceId) and
# CERAVIS_EDGE_ID (its routing address) in its environment. It is never
# printed: its output goes to the root-only log /var/log/ceravis-central-agent.log.
# Done once per command: a changed CENTRAL_AGENT_CMD runs again by itself.
# Just before it runs, /etc/ceravis/.central-agent-started is touched: the
# identity the agent writes after that settles the edge_id for good
# (setup/sync_edge_id.sh) — once settled, a later run changes nothing.
# A failure is reported, never fatal to the CERAVIS install.
# =============================================================
set -euo pipefail
[ "$(id -u)" = 0 ] || exec sudo bash "$0" "$@"
# shellcheck source=setup/lib.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib.sh"

CMD_FILE="$CERAVIS_CREDSTORE/central_agent_cmd"
DONE=/etc/ceravis/.central-agent-done
LOG=/var/log/ceravis-central-agent.log

fingerprint() { sha256sum "$CMD_FILE" | cut -d' ' -f1; }

case "${1:-}" in
    --status)
        if [ ! -s "$CMD_FILE" ]; then echo "central agent: no command set (CENTRAL_AGENT_CMD)"
        elif [ -s "$DONE" ] && [ "$(cut -d' ' -f1 "$DONE")" = "$(fingerprint)" ]; then
            echo "central agent: installed $(cut -d' ' -f2- "$DONE")"
        else echo "central agent: not installed yet (log: $LOG)"; fi
        exit 0 ;;
    --force) rm -f "$DONE" ;;
    "") ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
esac

if [ ! -s "$CMD_FILE" ]; then
    echo "  central agent: no CENTRAL_AGENT_CMD in the secrets - skipped"
    exit 0
fi
if [ -s "$DONE" ] && [ "$(cut -d' ' -f1 "$DONE")" = "$(fingerprint)" ]; then
    echo "  central agent: already installed (again: --force)"
    exit 0
fi

DEVICE_ID="$(device_name 2>/dev/null || true)"
EDGE_ID="$(cat "$CERAVIS_CREDSTORE/edge_id" 2>/dev/null || true)"
touch "$LOG" && chmod 0600 "$LOG"
install -d -m 0755 "$(dirname "$CENTRAL_AGENT_STARTED")"
touch "$CENTRAL_AGENT_STARTED"
echo "==== $(date -Is) central agent install (device $DEVICE_ID)" >> "$LOG"
echo "  central agent: running the FMS install command (log: $LOG)"
rc=0
CERAVIS_DEVICE_ID="$DEVICE_ID" CERAVIS_EDGE_ID="$EDGE_ID" \
    timeout 900 bash -c "$(cat "$CMD_FILE")" >> "$LOG" 2>&1 </dev/null || rc=$?
if [ "$rc" = 0 ]; then
    echo "$(fingerprint) $(date -Is)" > "$DONE"
    echo "  central agent: installed"
else
    echo "  WARNING: the central agent install failed (exit $rc) - see $LOG;" \
         "run again: sudo bash $CERAVIS_ROOT/setup/install_central_agent.sh"
    exit "$rc"
fi
