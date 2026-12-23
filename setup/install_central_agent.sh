#!/usr/bin/env bash
set -euo pipefail
[ "$(id -u)" = 0 ] || exec sudo bash "$0" "$@"
# shellcheck source=setup/lib.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib.sh"

CMD_FILE="$CERAVIS_CREDSTORE/central_agent_cmd"
DONE="${CENTRAL_AGENT_DONE:-/etc/ceravis/.central-agent-done}"
LOG="${CENTRAL_AGENT_LOG:-/var/log/ceravis-central-agent.log}"

AGENT_UNIT="${CENTRAL_AGENT_UNIT:-ceravis-agent.service}"
fingerprint() { sha256sum "$CMD_FILE" | cut -d' ' -f1; }
agent_present() { systemctl list-unit-files --no-legend "$AGENT_UNIT" 2>/dev/null | grep -q .; }

case "${1:-}" in
    --status)
        if [ ! -s "$CMD_FILE" ]; then echo "central agent: no command set (CENTRAL_AGENT_CMD)"
        elif [ -s "$DONE" ] && [ "$(cut -d' ' -f1 "$DONE")" = "$(fingerprint)" ]; then
            echo "central agent: installed $(cut -d' ' -f2- "$DONE")"
        elif agent_present; then
            echo "central agent: installed (${AGENT_UNIT%.service} $(systemctl is-active "$AGENT_UNIT" 2>/dev/null || true))"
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
if [ "${1:-}" != --force ] && agent_present; then
    echo "$(fingerprint) $(date -Is) found installed" > "$DONE"
    echo "  central agent: already installed (${AGENT_UNIT%.service}) - not installed again"
    exit 0
fi

DEVICE_ID="$(device_name 2>/dev/null || true)"
EDGE_ID="$(cat "$CERAVIS_CREDSTORE/edge_id" 2>/dev/null || true)"
touch "$LOG" && chmod 0600 "$LOG"
echo "==== $(date -Is) central agent install (device $DEVICE_ID)" >> "$LOG"
echo "  central agent: running the FMS install command (log: $LOG)"
rc=0
HOME="${HOME:-/root}" USER="${USER:-root}" CERAVIS_DEVICE_ID="$DEVICE_ID" CERAVIS_EDGE_ID="$EDGE_ID" \
    timeout 900 bash -c "$(cat "$CMD_FILE")" >> "$LOG" 2>&1 </dev/null || rc=$?
if [ "$rc" = 0 ]; then
    echo "$(fingerprint) $(date -Is)" > "$DONE"
    echo "  central agent: installed"
else
    echo "  WARNING: the central agent install failed (exit $rc) - see $LOG;" \
         "run again: sudo bash $CERAVIS_ROOT/setup/install_central_agent.sh"
    exit "$rc"
fi
