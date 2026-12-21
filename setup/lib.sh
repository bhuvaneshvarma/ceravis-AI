# shellcheck shell=bash
# =============================================================
# Shared by every setup script: ONE definition of where CERAVIS lives and who
# runs it, and ONE way to install a systemd unit.
#
# The layout is ONE file on the device, /etc/ceravis/layout.env, written by the
# installer (write_layout) — setup/setup.sh for a development clone,
# setup/install.sh for a production release — and read here by every script
# and by the app's own settings (edge/config/settings.py). So a script or tool
# run by hand later uses exactly the folders, account and interpreter the
# services use. A value already in the environment wins: an installer staging
# a NEW release points CERAVIS_ROOT etc. at it before sourcing this.
#
#   development (the git clone):
#       CERAVIS_ROOT=<the clone>, CERAVIS_USER=<who installed>, system python,
#       data and engines in the clone (edge/data, edge/models: DATA_DIR and
#       MODELS_DIR empty)
#
#   production (the release):
#       CERAVIS_ROOT=/opt/ceravis/current        the release in use (read-only)
#       CERAVIS_USER=ceravis-svc                 a service account, no login
#       CERAVIS_PYTHON=<release>/venv/bin/python its own virtualenv
#       CERAVIS_DATA_DIR=/var/lib/ceravis        everything the device writes
#       CERAVIS_MODELS_DIR=<release>/models      engines, built on this device
#
#   both:
#       CERAVIS_CREDSTORE=/etc/ceravis/credstore root-only secret files, handed
#                                                over as systemd credentials
# =============================================================

LIB_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CERAVIS_LAYOUT_FILE="${CERAVIS_LAYOUT_FILE:-/etc/ceravis/layout.env}"
LAYOUT_KEYS=(CERAVIS_ROOT CERAVIS_USER CERAVIS_PYTHON CERAVIS_DATA_DIR CERAVIS_MODELS_DIR CERAVIS_CREDSTORE)
if [ -r "$CERAVIS_LAYOUT_FILE" ]; then
    # KEY=value lines, read as data (never executed); only the layout keys.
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

# The secret files the app reads as systemd credentials (pydantic secrets_dir:
# the file name is the setting name). edge_id: the device's routing address,
# stored by setup/sync_edge_id.sh.
CREDENTIALS=(ceravis_api_key edge_id camera_username camera_password tapo_password fms_hmac_secret)

# The fleet agent this repository used to ship (enroll + heartbeat) is REMOVED
# (owner, 2026-11-23; another agent comes from the devops team). A device that
# still has it: stop it, and remove its unit, its sudoers rule and its FMS
# enrollment key (a secret nothing reads any more). Its identity
# (/var/lib/ceravis-fleet-agent) stays: it is where the device's edge_id came
# from, and setup/sync_edge_id.sh still reads it. Idempotent; silent when
# there is nothing left.
remove_fleet_agent() {
    local found=0 root="${CERAVIS_SYS_ROOT:-}"      # a test points this at a scratch folder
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

# The central server's agent may change the edge_id at any time (owner,
# 2026-12-14): its identity always wins, and the hand-over units stay on. The
# marks 2.0.0 left to make its first edge_id final are removed.
EDGE_ID_SETTLED="${CERAVIS_EDGE_ID_SETTLED:-/etc/ceravis/edge_id.settled}"
CENTRAL_AGENT_STARTED="${CERAVIS_CENTRAL_AGENT_STARTED:-/etc/ceravis/.central-agent-started}"

# The hand-over units on: at boot, and whenever the agent's identity changes.
# Idempotent.
edge_id_watch() {
    sudo rm -f "$EDGE_ID_SETTLED" "$CENTRAL_AGENT_STARTED"
    sudo systemctl enable ceravis-edge-id.service >/dev/null 2>&1 || true
    sudo systemctl enable --now ceravis-edge-id.path >/dev/null 2>&1 || true
}

# A production device keeps ONE release on disk (owner, 2026-12-14): once the
# release in use is healthy, every other one goes — its code, its virtualenv and
# its AI models (a 1.x release's ReID and face models with it) — and so do the
# leftovers of earlier runs. Nothing is removed unless /opt/ceravis/current is
# the release named here.   prune_releases <release dir in use>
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

# Every release talks to the pilot app server (owner, 2026-12-14): a ceravis
# drop-in that points it elsewhere loses that line (one left with no setting
# goes); the release's own jetson.env decides. A dev clone never runs this.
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

# The release in use is healthy: the app answers /health "ok" with its media
# server up, within <seconds> (default 240), and the tunnel can start
# (tunnel_ready) - a device must never drop its rollback while its remote
# access is broken.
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

# The edge_id hand-over (setup/sync_edge_id.sh): the root-only credential the
# app reads, kept in step with ceravis.service at every boot (and with the
# agent's identity, where one exists). Installs its units, switches them on,
# then stores what there is to store. Never clears a stored edge_id.
setup_edge_id() {
    install_unit "$EDGE_DIR/infra/systemd/ceravis-edge-id.service"
    install_unit "$EDGE_DIR/infra/systemd/ceravis-edge-id.path"
    sudo systemctl daemon-reload
    edge_id_watch
    sudo bash "$CERAVIS_ROOT/setup/sync_edge_id.sh" --migrate         || echo "WARNING: the edge_id was not handed to the app - see the line above"
}

data_dir()   { if [ -n "$CERAVIS_DATA_DIR" ];   then echo "$CERAVIS_DATA_DIR";   else echo "$EDGE_DIR/data";   fi; }
models_dir() { if [ -n "$CERAVIS_MODELS_DIR" ]; then echo "$CERAVIS_MODELS_DIR"; else echo "$EDGE_DIR/models"; fi; }

# Export the layout so child scripts and the app's own settings agree on it.
export_layout() {
    export CERAVIS_LAYOUT_FILE "${LAYOUT_KEYS[@]}"
    [ -n "$CERAVIS_DATA_DIR" ] && export DATA_DIR="$CERAVIS_DATA_DIR"
    [ -n "$CERAVIS_MODELS_DIR" ] && export MODELS_DIR="$CERAVIS_MODELS_DIR"
    return 0
}

# Record the current layout as the device's layout file (the installers call
# this once their layout is decided). World-readable: it holds no secret.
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

# Install a unit template for this layout. Templates are written for the
# development clone (/home/ceravis/ceravis2, User=ceravis, /usr/bin/python3);
# this swaps in the real root, account and interpreter, and adds the data and
# models folders and the credentials right after [Service].
#   install_unit <template> [unit name]
install_unit() {
    local src="$1" name="${2:-$(basename "$1")}" extra=""
    [ -n "$CERAVIS_DATA_DIR" ]   && extra+="Environment=DATA_DIR=$CERAVIS_DATA_DIR\n"
    [ -n "$CERAVIS_MODELS_DIR" ] && extra+="Environment=MODELS_DIR=$CERAVIS_MODELS_DIR\n"
    if [ "$name" = "ceravis.service" ]; then
        # Only credentials that exist: systemd refuses to start a unit whose
        # LoadCredential file is missing. install_api_key.sh re-renders this
        # unit when it adds one.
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

# A production release's code is not readable by anyone who logs in: root owns
# it, the service's group may read and run it, everyone else sees nothing (the
# developers read it with sudo). The engines stay the service's own — its
# start-up self-heal may build a missing one.   lock_release <release dir>
lock_release() {
    local grp
    grp="$(id -gn "$CERAVIS_USER")"
    sudo chown -R "root:$grp" "$1"
    sudo chmod -R u=rwX,g=rX,o= "$1"
    if [ -d "$1/models" ]; then sudo chown -R "$CERAVIS_USER:$grp" "$1/models"; fi
    sudo chown "root:$grp" "$(dirname "$1")"
    sudo chmod 0750 "$(dirname "$1")"
}

# Install a sudoers drop-in only if visudo accepts it — a malformed file locks
# everyone out of sudo.   install_sudoers <name> <rule line>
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

# The tunnel config holds the fleet tunnel token: root-owned, readable by the
# service's group only (frpc runs as $CERAVIS_USER), nobody else. frpc.service
# does the same before every start.   frpc_private_config [<frpc.toml>]
frpc_private_config() {
    local conf="${1:-/etc/frp/frpc.toml}"
    sudo test -f "$conf" || return 0
    sudo chown "root:$(id -gn "$CERAVIS_USER")" "$conf" && sudo chmod 0640 "$conf"
}

# The tunnel can start: its config is root:<frpc's group> 0640 and frpc's own
# user (User= of frpc.service) can read it. Nothing to check while frpc is not
# installed or its config is still a template (its ExecCondition keeps it off).
# No network: a cloud server that is down is not a broken release.
#   tunnel_ready   (FRPC_TOML for another file)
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

# frp proxy names must be unique on the server: prefix them with this device's
# own name (frpc's `user`).   frpc_set_user <frpc.toml> <name>
frpc_set_user() {
    local file="$1" name="$2"
    [[ "$name" =~ ^[a-z0-9-]{3,63}$ ]] || { echo "refusing frp user '$name'" >&2; return 2; }
    if sudo grep -q '# ceravis:device-name' "$file"; then
        sudo sed -i "s|^user[[:space:]]*=.*# ceravis:device-name|user = \"$name\"   # ceravis:device-name|" "$file"
    else
        sudo sed -i "0,/^serverAddr/s||user = \"$name\"   # ceravis:device-name\n&|" "$file"
    fi
}

# Put a tunnel config back to its placeholders (seal.sh): no edge_id routes, no
# device prefix — the server address and token are kept.
#   frpc_reset_routes <frpc.toml>
frpc_reset_routes() {
    sudo sed -i \
        -e 's|^locations = \["/[^"/]*"\].*# ceravis:edge-id|locations = ["/EDGE_ID"]  # ceravis:edge-id|' \
        -e 's|^locations = \["/[^"/]*/api", "/[^"/]*/ui"\].*# ceravis:edge-id|locations = ["/EDGE_ID/api", "/EDGE_ID/ui"]  # ceravis:edge-id|' \
        -e 's|^customDomains = \["[^"]*"\].*# ceravis:ssh-edge-id|customDomains = ["EDGE_ID"]  # ceravis:ssh-edge-id|' \
        -e 's|^user[[:space:]]*=.*# ceravis:device-name|user = "DEVICE_NAME"   # ceravis:device-name|' \
        "$1"
}

# The first Python that really runs (on a Windows PC `python3` can be a stub
# that only opens the Store).   host_python
host_python() {
    local p
    for p in python3 python; do
        "$p" -c "import sys" >/dev/null 2>&1 && { echo "$p"; return 0; }
    done
    echo "no working python3 on PATH" >&2
    return 1
}

# apt-get that waits for another apt run instead of failing at once: a freshly
# flashed system with internet runs its daily update for minutes after boot.
apt_get() { sudo apt-get -o DPkg::Lock::Timeout=900 "$@"; }

# This device's name (ceravis-<code>) from the app's own identity module.
device_name() { (cd "$EDGE_DIR" && "$CERAVIS_PYTHON" -m common.device_identity name); }
