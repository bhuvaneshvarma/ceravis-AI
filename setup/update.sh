#!/usr/bin/env bash
set -euo pipefail

usage() {
    cat <<'HELP'
CERAVIS: install a new release, switch to it, and switch back if it is not healthy.

  sudo bash /opt/ceravis/current/setup/update.sh <bundle.tar.gz | https://...> [--sha256 HEX]
  sudo bash /opt/ceravis/current/setup/update.sh --rollback
HELP
}

APP=/opt/ceravis
DATA=/var/lib/ceravis
CHECK_SECS="${CHECK_SECS:-240}"
[ "$(id -u)" = 0 ] || { echo "run as root: sudo bash $0 …" >&2; exit 1; }
[ -f /etc/ceravis/layout.env ] || { echo "not a production install (no /etc/ceravis/layout.env)" >&2; exit 1; }
exec 9>/run/ceravis-install.lock
flock -n 9 || { echo "another CERAVIS install or update is running" >&2; exit 1; }

SOURCE=""; SHA=""; ROLLBACK=0
while [ $# -gt 0 ]; do
    case "$1" in
        --sha256) SHA="$2"; shift 2 ;;
        --rollback) ROLLBACK=1; shift ;;
        -h|--help) usage; exit 0 ;;
        *) SOURCE="$1"; shift ;;
    esac
done

CURRENT="$(readlink -f "$APP/current")"
UNITS="ceravis.service ceravis-reboot.service ceravis-reboot.timer
       ceravis-firstboot.service ceravis-edge-id.service ceravis-edge-id.path"
OLD_VERSION="$(basename "$CURRENT")"
log() { echo "update: $*"; }
history() {
    printf '{"at":"%s","result":"%s","from":"%s","to":"%s","detail":"%s"}\n' \
        "$(date -Is)" "$1" "$OLD_VERSION" "$2" "${3//\"/\'}" >> "$DATA/update_history.jsonl"
}
switch_to() {
    ln -sfn "$1" "$APP/current.new" && mv -T "$APP/current.new" "$APP/current"
    systemctl daemon-reload
    systemctl restart ceravis
    if [ -f "$1/setup/record_versions.sh" ]; then
        local py="$1/venv/bin/python"; [ -x "$py" ] || py=/usr/bin/python3
        CERAVIS_ROOT="$1" CERAVIS_PYTHON="$py" bash "$1/setup/record_versions.sh" >/dev/null 2>&1 \
            || log "WARNING: versions file not written"
    fi
}
units_of() {
    local u
    for u in $UNITS; do
        if [ -f "$1/edge/infra/systemd/$u" ]; then
            install_unit "$1/edge/infra/systemd/$u"
        else
            systemctl disable --now "$u" >/dev/null 2>&1 || true
            rm -f "/etc/systemd/system/$u"
        fi
    done
}
healthy() {
    local until=$((SECONDS + CHECK_SECS)) body
    while [ "$SECONDS" -lt "$until" ]; do
        if body="$(curl -fs --max-time 5 http://127.0.0.1:8000/health 2>/dev/null)" \
           && echo "$body" | grep -q '"status": *"ok"' \
           && echo "$body" | grep -q '"media_backbone": *true'; then
            declare -F tunnel_ready >/dev/null || return 0
            tunnel_ready
            return
        fi
        sleep 5
    done
    return 1
}

if [ "$ROLLBACK" = 1 ]; then
    PREV="$(ls -1dt "$APP"/releases/*/ | grep -v "^$CURRENT/\?$" | grep -v '\.failed/$' | head -1)" || PREV=""
    [ -n "$PREV" ] || { log "no previous release to go back to"; exit 1; }
    PREV="${PREV%/}"
    log "rolling back $OLD_VERSION -> $(basename "$PREV")"
    # shellcheck source=setup/lib.sh
    . "$PREV/setup/lib.sh"
    units_of "$PREV"
    switch_to "$PREV"
    if healthy; then history rolled-back "$(basename "$PREV")" "on request"; log "done"; exit 0; fi
    history rollback-unhealthy "$(basename "$PREV")" "previous release also unhealthy"
    log "the previous release is not healthy either — see journalctl -u ceravis"; exit 1
fi

[ -n "$SOURCE" ] || { echo "usage: sudo bash $0 <bundle.tar.gz | https://…> [--sha256 HEX]" >&2; exit 2; }

WORK="$(mktemp -d /var/tmp/ceravis-update.XXXXXX)"
trap 'rm -rf "$WORK"' EXIT
case "$SOURCE" in
    https://*)
        curl -fL --retry 3 -o "$WORK/bundle.tar.gz" "$SOURCE"
        [ -n "$SHA" ] || SHA="$(curl -fsL "$SOURCE.sha256" 2>/dev/null | awk '{print $1}')" ;;
    http://*) log "refusing plain http — use https"; exit 2 ;;
    *)  cp "$SOURCE" "$WORK/bundle.tar.gz"
        [ -n "$SHA" ] || { [ -f "$SOURCE.sha256" ] && SHA="$(awk '{print $1}' "$SOURCE.sha256")"; } ;;
esac
[ -n "$SHA" ] || { log "no SHA-256 to check the bundle against (give --sha256)"; exit 2; }
echo "$SHA  $WORK/bundle.tar.gz" | sha256sum -c --quiet - || { log "SHA-256 mismatch — bundle rejected"; exit 3; }
log "bundle verified"

mkdir "$WORK/x" && tar -xzf "$WORK/bundle.tar.gz" -C "$WORK/x"
TOP="$(find "$WORK/x" -mindepth 1 -maxdepth 1 -type d | head -1)" || TOP=""
[ -f "$TOP/edge/VERSION" ] || { log "not a CERAVIS bundle (no edge/VERSION)"; exit 3; }
NEW_VERSION="$(tr -d '[:space:]' < "$TOP/edge/VERSION")"
NEW="$APP/releases/$NEW_VERSION"
[ "$NEW" != "$CURRENT" ] || { log "$NEW_VERSION is already running"; exit 0; }
rm -rf "$NEW" "$NEW.failed"
mv "$TOP" "$NEW"
log "staged $NEW_VERSION (running: $OLD_VERSION)"

export CERAVIS_ROOT="$NEW" CERAVIS_PYTHON="$NEW/venv/bin/python" CERAVIS_MODELS_DIR="$NEW/models"
# shellcheck source=setup/lib.sh
. "$NEW/setup/lib.sh"
export_layout
build() {
    CERAVIS_VENV="$NEW/venv" CERAVIS_WHEELHOUSE="$APP/wheels" CERAVIS_SKIP_APT=1 \
        bash "$NEW/setup/install_native.sh" >"$WORK/build.log" 2>&1 || return 1
    "$NEW/venv/bin/python" -m compileall -q "$NEW/edge" >/dev/null 2>&1 || true
    install -d -m 0755 -o "$CERAVIS_USER" -g "$CERAVIS_USER" "$NEW/models"
    if [ -d "$NEW/models-src" ]; then
        cp -a "$NEW/models-src/." "$NEW/models/" && rm -rf "$NEW/models-src"
    fi
    (cd "$CURRENT/models" 2>/dev/null && find . -type f -name '*.onnx') | while IFS= read -r f; do
        [ -e "$NEW/models/$f" ] || install -D -m 0644 "$CURRENT/models/$f" "$NEW/models/$f"
    done
    local reuse=(--reuse-from "$CURRENT/models")
    [ -d "$NEW/engines-src" ] && reuse+=(--reuse-from "$NEW/engines-src")
    "$NEW/venv/bin/python" "$NEW/setup/export_models.py" "${reuse[@]}" \
        >>"$WORK/build.log" 2>&1 || return 1
    rm -rf "$NEW/engines-src"
    lock_release "$NEW"
}
if ! build; then
    mv "$NEW" "$NEW.failed"
    history build-failed "$NEW_VERSION" "$(tail -3 "$WORK/build.log" | tr '\n' ' ')"
    log "build failed — still running $OLD_VERSION. Log:"; tail -20 "$WORK/build.log"
    exit 4
fi
log "built"

unset "${LAYOUT_KEYS[@]}"
. "$NEW/setup/lib.sh"
bash "$NEW/setup/sync_edge_id.sh" --migrate --store-only \
    || log "WARNING: the edge_id was not handed over — see the line above"
for u in $UNITS; do
    install_unit "$NEW/edge/infra/systemd/$u"
done
remove_fleet_agent
release_app_server
install_unit "$NEW/cloud/systemd/frpc.service"
frpc_private_config
log "switching to $NEW_VERSION"
switch_to "$NEW"
edge_id_watch

if healthy; then
    history ok "$NEW_VERSION" ""
    log "$NEW_VERSION is healthy — kept"
    prune_releases "$NEW"
    bash "$NEW/setup/tune_swap.sh" >/dev/null 2>&1 || log "WARNING: swap not set - sudo bash $NEW/setup/tune_swap.sh"
    exit 0
fi
log "$NEW_VERSION is NOT healthy within ${CHECK_SECS}s — rolling back to $OLD_VERSION"
journalctl -u ceravis -n 30 --no-pager > "$WORK/fail.log" 2>&1 || true
units_of "$CURRENT"
install_unit "$CURRENT/cloud/systemd/frpc.service"
switch_to "$CURRENT"
mv "$NEW" "$NEW.failed"
if healthy; then
    history rolled-back "$NEW_VERSION" "$(tail -3 "$WORK/fail.log" | tr '\n' ' ')"
    log "rolled back — $OLD_VERSION is running again"
else
    history rollback-unhealthy "$NEW_VERSION" "previous release unhealthy after rollback"
    log "rolled back, but $OLD_VERSION is not healthy either — see journalctl -u ceravis"
fi
tail -15 "$WORK/fail.log"
exit 5
