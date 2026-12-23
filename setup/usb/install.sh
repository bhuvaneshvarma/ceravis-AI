#!/usr/bin/env bash
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
[ "$(id -u)" = 0 ] || exec sudo bash "$0" "$@"

UNIT=ceravis-install
LOG=/var/log/ceravis-install.log
RESULT=/var/log/ceravis-install.result
WORK=/var/tmp/ceravis-install
OPENED=/run/ceravis-secrets.env
CIPHER=(-aes-256-cbc -pbkdf2 -iter 200000 -md sha256)

secrets_file() {
    if [ -f "$HERE/ceravis-secrets.env" ]; then echo "$HERE/ceravis-secrets.env"
    elif [ -s "$OPENED" ]; then echo "$OPENED"
    fi
}

say() { echo "== $*"; }

status() {
    if systemctl is-active --quiet "$UNIT"; then
        say "installing now — follow it:  sudo bash $HERE/install.sh --follow"
    elif [ -s "$RESULT" ]; then
        say "last install: $(cat "$RESULT")   (log: $LOG)"
    else
        say "no install has run on this device yet"
    fi
}

follow() {
    if ! systemctl is-active --quiet "$UNIT"; then
        status
        say "nothing is installing now. To install the release in this folder:  sudo bash $HERE/install.sh"
        grep -q '^ok' "$RESULT" 2>/dev/null
        return
    fi
    say "following the install (Ctrl+C stops only the showing — it keeps running)"
    tail -n 40 -F "$LOG" 2>/dev/null &
    local tailer=$!
    trap 'kill "$tailer" 2>/dev/null; echo; status; exit 0' INT
    while systemctl is-active --quiet "$UNIT"; do sleep 2; done
    sleep 1; kill "$tailer" 2>/dev/null || true
    echo; status
    grep -q '^ok' "$RESULT" 2>/dev/null
}

on_device_disk() {
    case "$HERE" in /media/*|/mnt/*|/run/media/*) return 1 ;; esac
    case "$(findmnt -n -o FSTYPE -T "$HERE" 2>/dev/null)" in
        vfat|exfat|ntfs|ntfs3|fuseblk) return 1 ;;
    esac
    return 0
}

run() {
    local bundle top secrets rc=0 args=()
    trap 'echo "failed $(date -Is)" > "$RESULT"' ERR
    trap 'shred -u "$OPENED" 2>/dev/null || rm -f "$OPENED"' EXIT
    bundle="$(ls -1t "$HERE"/ceravis-edge-*.tar.gz | head -1)" || bundle=""
    rm -rf "$WORK" && mkdir -p "$WORK"
    tar -xzf "$bundle" -C "$WORK"
    top="$(find "$WORK" -mindepth 1 -maxdepth 1 -type d | head -1)" || top=""
    if [ -d "$HERE/patch" ]; then
        (cd "$HERE/patch" && find . -type f) | while IFS= read -r f; do
            install -D -m 0644 "$HERE/patch/$f" "$top/$f"
            echo "PATCHED from patch/: ${f#./}" | tee -a "$LOG"
        done
    fi
    secrets="$(secrets_file)"
    [ -n "$secrets" ] && args+=(--secrets "$secrets")
    [ -f "$HERE/authorized_keys" ] && args+=(--admin-keys "$HERE/authorized_keys")
    bash "$top/install.sh" ${args[@]+"${args[@]}"} "$@" || rc=$?
    rm -rf "$WORK"
    if [ "$rc" != 0 ]; then
        echo "failed (exit $rc) $(date -Is)" > "$RESULT"
        echo "INSTALL FAILED (exit $rc) — fix what the log says and run the same command again." | tee -a "$LOG"
        return "$rc"
    fi
    echo "ok $(date -Is)" > "$RESULT"
    if on_device_disk; then
        [ -f "$HERE/ceravis-secrets.env" ] && shred -u "$HERE/ceravis-secrets.env" 2>/dev/null
        rm -rf "$HERE"
        echo "the delivered folder $HERE (and the keys in it) deleted" | tee -a "$LOG"
    fi
}

case "${1:-}" in
    --status) status; exit 0 ;;
    --follow) follow; exit $? ;;
    --run) shift; run "$@"; exit $? ;;
esac

if systemctl is-active --quiet "$UNIT"; then
    say "an install is already running"
    follow; exit $?
fi

BUNDLE="$(ls -1t "$HERE"/ceravis-edge-*.tar.gz 2>/dev/null | head -1)" || BUNDLE=""
[ -n "$BUNDLE" ] || { echo "no ceravis-edge-*.tar.gz in $HERE" >&2; exit 1; }
say "checking $(basename "$BUNDLE")"
if ! (cd "$HERE" && sha256sum -c --quiet "$(basename "$BUNDLE").sha256"); then
    on_device_disk && rm -f "$BUNDLE"
    echo "the release file is incomplete or damaged — copy it again" >&2
    exit 1
fi
if [ ! -f "$HERE/ceravis-secrets.env" ] && [ -f "$HERE/ceravis-secrets.env.enc" ]; then
    say "the keys are encrypted — type the passphrase you were given"
    rm -f "$OPENED"
    note=""
    for try in 1 2 3; do
        if command -v whiptail >/dev/null 2>&1 && [ -t 0 ] && [ -t 1 ]; then
            PASSPHRASE="$(whiptail --title "CERAVIS install" --passwordbox \
                "${note}Type the install passphrase you were given (by phone)." 10 64 3>&1 1>&2 2>&3)" \
                || { echo "cancelled — nothing was installed" >&2; exit 1; }
        else
            read -r -s -p "Passphrase: " PASSPHRASE || PASSPHRASE=""; echo
        fi
        (umask 077 && printf '%s\n' "$PASSPHRASE" | openssl enc -d "${CIPHER[@]}" -pass stdin \
            -in "$HERE/ceravis-secrets.env.enc" -out "$OPENED" 2>/dev/null) \
            && grep -qaE '^[[:space:]]*CERAVIS_API_KEY[[:space:]]*=' "$OPENED" && break
        rm -f "$OPENED"
        note="That passphrase did not open the keys - try again. "
        [ "$try" -lt 3 ] && say "that passphrase did not open them — try again"
    done
    unset PASSPHRASE
    [ -s "$OPENED" ] || { echo "the keys could not be opened — nothing was installed" >&2; exit 1; }
    say "keys opened (kept in memory only)"
fi
[ -n "$(secrets_file)" ] || say "no ceravis-secrets.env here — the installer uses the keys already on the device"

rm -f "$RESULT"
[ -s "$LOG" ] && mv -f "$LOG" "$LOG.1"
ADMIN_ARGS=()
[ -n "${SUDO_USER:-}" ] && ADMIN_ARGS=(--admin "$SUDO_USER")
systemd-run --unit="$UNIT" --collect --description="CERAVIS install" \
    --property=KillMode=mixed --property=TimeoutStopSec=60 \
    /bin/bash "$HERE/install.sh" --run ${ADMIN_ARGS[@]+"${ADMIN_ARGS[@]}"} "$@" >/dev/null \
    || { rm -f "$OPENED"; echo "the install service could not start" >&2; exit 1; }
say "install started in the background (service $UNIT)"
follow
