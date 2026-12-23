#!/usr/bin/env bash
set -uo pipefail

# shellcheck source=setup/lib.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib.sh"
export_layout
MARKER=/etc/ceravis/.firstboot-done

say() { echo "firstboot: $*"; }

NAME="$(device_name 2>/dev/null || true)"
[ -n "$NAME" ] || say "could not work out the device name — identity steps skipped"

if [ ! -s /etc/machine-id ]; then
    systemd-machine-id-setup >/dev/null 2>&1 && say "new machine-id"
fi

if ! ls /etc/ssh/ssh_host_*_key >/dev/null 2>&1; then
    ssh-keygen -A >/dev/null 2>&1 && say "new SSH host keys"
fi

if [ -n "$NAME" ] && [ "$(hostname)" != "$NAME" ]; then
    hostnamectl set-hostname "$NAME" 2>/dev/null || echo "$NAME" > /etc/hostname
    if grep -q '^127\.0\.1\.1' /etc/hosts; then
        sed -i "s/^127\.0\.1\.1.*/127.0.1.1\t$NAME/" /etc/hosts
    else
        printf '127.0.1.1\t%s\n' "$NAME" >> /etc/hosts
    fi
    say "hostname $NAME"
fi

bash "$CERAVIS_ROOT/setup/install_mediamtx.sh" >/dev/null 2>&1 \
    && say "media server certificate ready" || say "certificate step failed (LAN HTTPS off)"

if [ -n "$NAME" ] && [ -f /etc/frp/frpc.toml ]; then
    frpc_set_user /etc/frp/frpc.toml "$NAME" && say "tunnel prefix $NAME"
fi

DATA="$(data_dir)"
mkdir -p "$DATA"
if [ "${CERAVIS_DEFER_HOTSPOT:-0}" = 1 ]; then
    say "camera hotspot: left to the end of the install"
elif (cd "$EDGE_DIR" && "$CERAVIS_PYTHON" -m common.hotspot ensure) >/dev/null 2>&1; then
    say "camera hotspot ready"
else
    say "hotspot not started (no Wi-Fi adapter, or NetworkManager not ready) — set it up from the Hotspot page"
fi
chown -R "$CERAVIS_USER" "$DATA" 2>/dev/null || true

if [ -n "$NAME" ]; then
    printf 'CERAVIS edge device %s\nOpen  http://\\4:8000  in a browser on the same network.\n\n' "$NAME" > /etc/issue
fi

mkdir -p "$(dirname "$MARKER")"
date -Is > "$MARKER"
say "done"
