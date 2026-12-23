#!/usr/bin/env bash
set -euo pipefail

EDGE_ID="${1:-}"
FRPC="${FRPC_TOML:-/etc/frp/frpc.toml}"

if ! [[ "$EDGE_ID" =~ ^[A-Za-z0-9_-]{3,128}$ ]]; then
    echo "refusing: invalid edge_id" >&2; exit 2
fi
[[ -f "$FRPC" ]] || { echo "not found: $FRPC" >&2; exit 3; }

TMP="$(mktemp)"; trap 'rm -f "$TMP"' EXIT

awk -v eid="$EDGE_ID" '
  function mtx() { return "locations = [\"/" eid "\"]  # ceravis:edge-id" }
  function api() { return "locations = [\"/" eid "/api\", \"/" eid "/ui\"]  # ceravis:edge-id" }
  function ssh() { return "customDomains = [\"" eid "\"]  # ceravis:ssh-edge-id" }
  function flush_block() {
      if (wrote) return
      if (tmtx) print mtx(); else if (tapi) print api(); else if (tssh) print ssh()
  }
  /^[[:space:]]*\[\[proxies\]\]/ { flush_block(); tmtx=0; tapi=0; tssh=0; print; next }
  /^[[:space:]]*name[[:space:]]*=/ {
      tmtx = ($0 ~ /"mediamtx-webrtc"/)
      tapi = ($0 ~ /"ceravis-api"/)
      tssh = ($0 ~ /"ceravis-ssh"/)
      if (tmtx || tapi || tssh) wrote=0
      print; next
  }
  ((tmtx || tapi) && /^[[:space:]]*locations[[:space:]]*=/) {
      print (tmtx ? mtx() : api()); wrote=1; next
  }
  (tssh && /^[[:space:]]*customDomains[[:space:]]*=/) { print ssh(); wrote=1; next }
  { print }
  END { flush_block() }
' "$FRPC" > "$TMP"

grep -Eq '^[[:space:]]*name[[:space:]]*=[[:space:]]*"mediamtx-webrtc"' "$TMP" || {
    echo "no 'mediamtx-webrtc' proxy in $FRPC — not touching it" >&2; exit 4; }

SVC_USER="$(systemctl show -p User --value frpc 2>/dev/null || true)"
GROUP=""
[ -n "$SVC_USER" ] && GROUP="$(id -gn "$SVC_USER" 2>/dev/null || true)"
[ -n "$GROUP" ] || GROUP="$(stat -c %g "$FRPC")"
make_private() { chown "root:$GROUP" "$FRPC" && chmod 0640 "$FRPC"; }

if cmp -s "$TMP" "$FRPC"; then
    make_private
    echo "frpc: every proxy already keyed to ${EDGE_ID} — no change"
    exit 0
fi

if command -v frpc >/dev/null 2>&1; then
    frpc verify -c "$TMP" >/dev/null 2>&1 || {
        echo "generated config failed 'frpc verify' — aborting" >&2; exit 5; }
fi

install -m 0640 "$TMP" "$FRPC"
make_private
if systemctl is-active --quiet frpc; then
    systemctl restart frpc
    STATE="restarted"
else
    systemctl enable --now frpc
    STATE="started (first run)"
fi
echo "frpc: proxies keyed to ${EDGE_ID} (live /${EDGE_ID}, api /${EDGE_ID}/api,"
echo "      ssh CONNECT host ${EDGE_ID} if enabled); ${STATE}"
