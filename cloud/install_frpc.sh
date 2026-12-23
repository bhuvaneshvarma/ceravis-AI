#!/usr/bin/env bash
set -euo pipefail

FRP_VERSION="${FRP_VERSION:-0.61.1}"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=setup/lib.sh
. "$HERE/../setup/lib.sh"
CONF=/etc/frp/frpc.toml

case "$(uname -m)" in
    aarch64) FA=arm64 ;;
    x86_64)  FA=amd64 ;;
    *) echo "unsupported arch: $(uname -m)"; exit 1 ;;
esac

if command -v frpc >/dev/null 2>&1 && frpc --version 2>/dev/null | grep -qx "$FRP_VERSION"; then
    echo "frpc v$FRP_VERSION already installed."
else
    echo "Installing frpc v$FRP_VERSION ($FA)…"
    TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
    LOCAL="$CERAVIS_ROOT/vendor/frp_${FRP_VERSION}_linux_${FA}.tar.gz"
    if [ -s "$LOCAL" ]; then
        cp "$LOCAL" "$TMP/frp.tgz"
    else
        curl -fL --retry 3 -o "$TMP/frp.tgz" \
            "https://github.com/fatedier/frp/releases/download/v${FRP_VERSION}/frp_${FRP_VERSION}_linux_${FA}.tar.gz"
    fi
    tar -xzf "$TMP/frp.tgz" -C "$TMP"
    sudo install -m0755 "$TMP/frp_${FRP_VERSION}_linux_${FA}/frpc" /usr/local/bin/frpc
fi

sudo mkdir -p /etc/frp
same_server() {
    sudo grep -qF "serverAddr = \"$FRP_SERVER_ADDR\"" "$CONF" 2>/dev/null \
        && sudo grep -qF "auth.token = \"$FRP_TOKEN\"" "$CONF" 2>/dev/null
}
if [ -f "$HERE/frpc.toml" ]; then
    sudo cp "$HERE/frpc.toml" "$CONF"
    echo "config: cloud/frpc.toml"
elif [ -n "${FRP_SERVER_ADDR:-}" ] && [ -n "${FRP_TOKEN:-}" ] && same_server; then
    echo "config: keeping $CONF (same server and token)"
elif [ -n "${FRP_SERVER_ADDR:-}" ] && [ -n "${FRP_TOKEN:-}" ]; then
    case "$FRP_SERVER_ADDR$FRP_TOKEN" in
        *[!A-Za-z0-9._:~+/=-]*) echo "refusing: unexpected characters in FRP_SERVER_ADDR/FRP_TOKEN" >&2; exit 2 ;;
    esac
    sed -e "s|\"EC2_PUBLIC_IP_OR_DOMAIN\"|\"$FRP_SERVER_ADDR\"|" \
        -e "s|\"CHANGE_ME_TO_A_LONG_RANDOM_SECRET\"|\"$FRP_TOKEN\"|" \
        "$HERE/frpc.toml.example" | sudo tee "$CONF" >/dev/null
    echo "config: built from the template for $FRP_SERVER_ADDR"
elif [ -f "$CONF" ]; then
    echo "config: keeping $CONF"
else
    sudo cp "$HERE/frpc.toml.example" "$CONF"
    echo "config: template only — the tunnel stays OFF until a server and token are set"
    echo "        (re-run with FRP_SERVER_ADDR=<addr> FRP_TOKEN=<token>, or edit $CONF)"
fi
frpc_private_config "$CONF"
NAME="$(device_name)"
frpc_set_user "$CONF" "$NAME"
echo "proxies prefixed with this device's name: $NAME"

install_unit "$HERE/systemd/frpc.service"
sudo systemctl daemon-reload
sudo systemctl enable frpc >/dev/null
sudo systemctl restart frpc || true

sudo install -m0755 "$HERE/apply_edge_id.sh" /usr/local/bin/ceravis-apply-edge-id
install_sudoers ceravis-frpc "$CERAVIS_USER ALL=(root) NOPASSWD: /usr/local/bin/ceravis-apply-edge-id" \
    || echo "WARNING: the tunnel will not follow the account's edge_id automatically"

echo
echo "frpc: $(systemctl is-active frpc 2>/dev/null || true)  (inactive = waiting for a server or an account)"
echo "Check:  sudo systemctl status frpc   |   journalctl -u frpc -f"
echo "edge_id is applied AUTOMATICALLY at account verification: the app runs"
echo "ceravis-apply-edge-id, which keys every proxy to it and starts the tunnel."
echo "Helper runs as: $CERAVIS_USER"
