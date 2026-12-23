# shellcheck shell=bash

LIB_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CERAVIS_LAYOUT_FILE="${CERAVIS_LAYOUT_FILE:-/etc/ceravis/layout.env}"
LAYOUT_KEYS=(CERAVIS_ROOT CERAVIS_USER CERAVIS_PYTHON CERAVIS_DATA_DIR CERAVIS_MODELS_DIR CERAVIS_CREDSTORE)
if [ -r "$CERAVIS_LAYOUT_FILE" ]; then
    while IFS='=' read -r _k _v || [ -n "$_k" ]; do
        case " ${LAYOUT_KEYS[*]} " in
            *" $_k "*) [ -n "${!_k+set}" ] || printf -v "$_k" '%s' "${_v%$'\r'}" ;;
        esac
    done < "$CERAVIS_LAYOUT_FILE"
    unset _k _v
fi
CERAVIS_ROOT="${CERAVIS_ROOT:-$(dirname "$LIB_DIR")}"
CERAVIS_USER="${CERAVIS_USER:-${SUDO_USER:-${USER:-$(id -un)}}}"
CERAVIS_PYTHON="${CERAVIS_PYTHON:-/usr/bin/python3}"
CERAVIS_DATA_DIR="${CERAVIS_DATA_DIR-}"
CERAVIS_MODELS_DIR="${CERAVIS_MODELS_DIR-}"
CERAVIS_CREDSTORE="${CERAVIS_CREDSTORE-/etc/ceravis/credstore}"
EDGE_DIR="$CERAVIS_ROOT/edge"

CREDENTIALS=(ceravis_api_key edge_id camera_username camera_password tapo_password fms_hmac_secret)

remove_fleet_agent() {
    local found=0 root="${CERAVIS_SYS_ROOT:-}"
    if [ -e "$root/etc/systemd/system/ceravis-fleet-agent.service" ]; then
        sudo systemctl disable --now ceravis-fleet-agent >/dev/null 2>&1 || true
        sudo rm -f "$root/etc/systemd/system/ceravis-fleet-agent.service"
        sudo systemctl daemon-reload
        found=1
    fi
    if [ -e "$root/etc/sudoers.d/ceravis-fleet" ] || [ -e "$root/etc/ceravis-fleet-agent" ]; then
        sudo rm -rf "$root/etc/sudoers.d/ceravis-fleet" "$root/etc/ceravis-fleet-agent"
        found=1
    fi
    if [ "$found" = 1 ]; then
        echo "Fleet agent: removed (it is no longer part of CERAVIS) - the edge_id is kept."
    fi
    return 0
}

EDGE_ID_SETTLED="${CERAVIS_EDGE_ID_SETTLED:-/etc/ceravis/edge_id.settled}"
CENTRAL_AGENT_STARTED="${CERAVIS_CENTRAL_AGENT_STARTED:-/etc/ceravis/.central-agent-started}"

edge_id_watch() {
    sudo rm -f "$EDGE_ID_SETTLED" "$CENTRAL_AGENT_STARTED"
    sudo systemctl enable ceravis-edge-id.service >/dev/null 2>&1 || true
    sudo systemctl enable --now ceravis-edge-id.path >/dev/null 2>&1 || true
}

prune_releases() {
    local keep dir rels="${CERAVIS_RELEASES_DIR:-/opt/ceravis/releases}"
    keep="$(readlink -f "$1" 2>/dev/null || true)"
    [ -n "$keep" ] && [ -d "$keep" ] \
        && [ "$(readlink -f "$(dirname "$rels")/current" 2>/dev/null || true)" = "$keep" ] \
        || { echo "  older releases kept: $1 is not the release in use"; return 0; }
    for dir in "$rels"/* "$rels"/.[!.]*; do
        [ -e "$dir" ] || continue
        [ "$(readlink -f "$dir")" = "$keep" ] && continue
        sudo rm -rf --one-file-system "$dir"
        echo "  removed the older release $(basename "$dir") (code, software, AI models)"
    done
    sudo rm -rf "$(dirname "$rels")/current.new" /tmp/ceravis-export-venv 2>/dev/null || true
}

release_app_server() {
    local d="${CERAVIS_UNIT_DIR:-/etc/systemd/system}/ceravis.service.d" f changed=0
    for f in "$d"/*.conf; do
        [ -f "$f" ] && grep -q 'CERAVIS_API_BASE_URL' "$f" || continue
        sudo sed -i '/CERAVIS_API_BASE_URL/d' "$f"
        grep -qE '^[[:space:]]*[A-Za-z]+[[:space:]]*=' "$f" || sudo rm -f "$f"
        echo "  app server: $(basename "$f") no longer overrides it - the release's own is used"
        changed=1
    done
    [ "$changed" = 0 ] || sudo systemctl daemon-reload
}

release_healthy() {
    local until=$((SECONDS + ${1:-240})) body
    while [ "$SECONDS" -lt "$until" ]; do
        if body="$(curl -fs --max-time 5 http://127.0.0.1:8000/health 2>/dev/null)" \
           && echo "$body" | grep -q '"status": *"ok"' \
           && echo "$body" | grep -q '"media_backbone": *true'; then
            tunnel_ready
            return
        fi
        sleep 5
    done
    return 1
}

setup_edge_id() {
    install_unit "$EDGE_DIR/infra/systemd/ceravis-edge-id.service"
    install_unit "$EDGE_DIR/infra/systemd/ceravis-edge-id.path"
    sudo systemctl daemon-reload
    edge_id_watch
    sudo bash "$CERAVIS_ROOT/setup/sync_edge_id.sh" --migrate         || echo "WARNING: the edge_id was not handed to the app - see the line above"
}

data_dir()   { if [ -n "$CERAVIS_DATA_DIR" ];   then echo "$CERAVIS_DATA_DIR";   else echo "$EDGE_DIR/data";   fi; }
models_dir() { if [ -n "$CERAVIS_MODELS_DIR" ]; then echo "$CERAVIS_MODELS_DIR"; else echo "$EDGE_DIR/models"; fi; }

export_layout() {
    export CERAVIS_LAYOUT_FILE "${LAYOUT_KEYS[@]}"
    [ -n "$CERAVIS_DATA_DIR" ] && export DATA_DIR="$CERAVIS_DATA_DIR"
    [ -n "$CERAVIS_MODELS_DIR" ] && export MODELS_DIR="$CERAVIS_MODELS_DIR"
    return 0
}

write_layout() {
    local k tmp
    tmp="$(mktemp)"
    {
        echo "# The CERAVIS layout of this device — written by the installer"
        echo "# (setup/lib.sh write_layout), read by every setup script and the app."
        for k in "${LAYOUT_KEYS[@]}"; do printf '%s=%s\n' "$k" "${!k}"; done
    } > "$tmp"
    sudo install -d -m 0755 -o root -g root "$(dirname "$CERAVIS_LAYOUT_FILE")"
    sudo install -m 0644 -o root -g root "$tmp" "$CERAVIS_LAYOUT_FILE"
    rm -f "$tmp"
}

install_unit() {
    local src="$1" name="${2:-$(basename "$1")}" extra=""
    [ -n "$CERAVIS_DATA_DIR" ]   && extra+="Environment=DATA_DIR=$CERAVIS_DATA_DIR\n"
    [ -n "$CERAVIS_MODELS_DIR" ] && extra+="Environment=MODELS_DIR=$CERAVIS_MODELS_DIR\n"
    if [ "$name" = "ceravis.service" ]; then
        local c
        for c in "${CREDENTIALS[@]}"; do
            sudo test -s "$CERAVIS_CREDSTORE/$c" \
                && extra+="LoadCredential=$c:$CERAVIS_CREDSTORE/$c\n"
        done
    fi
    sed -e "s|/home/ceravis/ceravis2|$CERAVIS_ROOT|g" \
        -e "s|^User=.*|User=$CERAVIS_USER|" \
        -e "s|/usr/bin/python3|$CERAVIS_PYTHON|g" \
        "$src" \
    | awk -v extra="$extra" '{ print } /^\[Service\]/ && extra != "" { printf "%s", extra }' \
    | sudo tee "/etc/systemd/system/$name" >/dev/null
}

lock_release() {
    local grp
    grp="$(id -gn "$CERAVIS_USER")"
    sudo chown -R "root:$grp" "$1"
    sudo chmod -R u=rwX,g=rX,o= "$1"
    if [ -d "$1/models" ]; then sudo chown -R "$CERAVIS_USER:$grp" "$1/models"; fi
    sudo chown "root:$grp" "$(dirname "$1")"
    sudo chmod 0750 "$(dirname "$1")"
}

install_sudoers() {
    local tmp
    tmp="$(mktemp)"
    printf '%s\n' "$2" > "$tmp"
    if sudo visudo -cf "$tmp" >/dev/null; then
        sudo install -m 0440 -o root -g root "$tmp" "/etc/sudoers.d/$1"
    else
        echo "REFUSED: sudoers rule for $1 failed validation — not installed" >&2
        rm -f "$tmp"; return 1
    fi
    rm -f "$tmp"
}

frpc_private_config() {
    local conf="${1:-/etc/frp/frpc.toml}"
    sudo test -f "$conf" || return 0
    sudo chown "root:$(id -gn "$CERAVIS_USER")" "$conf" && sudo chmod 0640 "$conf"
}

tunnel_ready() {
    local conf="${FRPC_TOML:-/etc/frp/frpc.toml}" u g have
    systemctl cat frpc.service >/dev/null 2>&1 && sudo test -f "$conf" || return 0
    sudo grep -Ev '^[[:space:]]*#' "$conf" \
        | grep -Eq 'EC2_PUBLIC_IP_OR_DOMAIN|CHANGE_ME_TO_A|/EDGE_ID' && return 0
    u="$(systemctl show -p User --value frpc 2>/dev/null || true)"
    g="$(id -gn "$u" 2>/dev/null || true)"
    [ -n "$u" ] && [ -n "$g" ] || { echo "  tunnel: frpc.service names no user that exists"; return 1; }
    have="$(sudo stat -c '%U:%G %a' "$conf")"
    [ "$have" = "root:$g 640" ] \
        || { echo "  tunnel: $conf is $have - frpc ($u) needs root:$g 640"; return 1; }
    sudo -u "$u" test -r "$conf" \
        || { echo "  tunnel: frpc ($u) cannot read $conf"; return 1; }
}

frpc_set_user() {
    local file="$1" name="$2"
    [[ "$name" =~ ^[a-z0-9-]{3,63}$ ]] || { echo "refusing frp user '$name'" >&2; return 2; }
    if sudo grep -q '# ceravis:device-name' "$file"; then
        sudo sed -i "s|^user[[:space:]]*=.*# ceravis:device-name|user = \"$name\"   # ceravis:device-name|" "$file"
    else
        sudo sed -i "0,/^serverAddr/s||user = \"$name\"   # ceravis:device-name\n&|" "$file"
    fi
}

frpc_reset_routes() {
    sudo sed -i \
        -e 's|^locations = \["/[^"/]*"\].*# ceravis:edge-id|locations = ["/EDGE_ID"]  # ceravis:edge-id|' \
        -e 's|^locations = \["/[^"/]*/api", "/[^"/]*/ui"\].*# ceravis:edge-id|locations = ["/EDGE_ID/api", "/EDGE_ID/ui"]  # ceravis:edge-id|' \
        -e 's|^customDomains = \["[^"]*"\].*# ceravis:ssh-edge-id|customDomains = ["EDGE_ID"]  # ceravis:ssh-edge-id|' \
        -e 's|^user[[:space:]]*=.*# ceravis:device-name|user = "DEVICE_NAME"   # ceravis:device-name|' \
        "$1"
}

host_python() {
    local p
    for p in python3 python; do
        "$p" -c "import sys" >/dev/null 2>&1 && { echo "$p"; return 0; }
    done
    echo "no working python3 on PATH" >&2
    return 1
}

apt_get() { sudo apt-get -o DPkg::Lock::Timeout=900 "$@"; }

device_name() { (cd "$EDGE_DIR" && "$CERAVIS_PYTHON" -m common.device_identity name); }
