#!/usr/bin/env bash
set -euo pipefail

usage() {
    cat <<'HELP'
CERAVIS: send dist/CERAVIS to a device over the network and install it.

  bash setup/send_to_device.sh ceravis@<device-ip>

  --key FILE    the admin SSH key to use (default ~/.ssh/ceravis_admin)
  --follow      only show the progress of an install already running
  --status      only say whether the last install finished, failed or runs
  --no-install  copy the folder, do not start the install
  --start       start the install of the folder already on the device
  --code [REF]  testing: send only the committed code of REF and install again
HELP
}

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PC="${CERAVIS_PC_DIR:-$HOME/.ceravis}"
OUT="${CERAVIS_DIST:-$REPO/dist}/CERAVIS"
MAX_TRIES=20
TARGET=""; KEY=""; MODE=install; REF=prod_ceravis2.0
while [ $# -gt 0 ]; do
    case "$1" in
        --key) KEY="$2"; shift 2 ;;
        --follow) MODE=follow; shift ;;
        --status) MODE=status; shift ;;
        --no-install) MODE=copy; shift ;;
        --start) MODE=start; shift ;;
        --code) MODE=code
                if [ $# -gt 1 ] && [[ "$2" != -* && "$2" != *@* ]]; then REF="$2"; shift; fi
                shift ;;
        -h|--help) usage; exit 0 ;;
        -*) echo "unknown option: $1 (see --help)" >&2; exit 2 ;;
        *) TARGET="$1"; shift ;;
    esac
done
[ -n "$TARGET" ] || { echo "usage: bash setup/send_to_device.sh <admin>@<device-ip>" >&2; exit 2; }
[ -n "$KEY" ] || { [ -f "$HOME/.ssh/ceravis_admin" ] && KEY="$HOME/.ssh/ceravis_admin"; } || true
SSH_OPTS=(-o ConnectTimeout=10 -o ServerAliveInterval=5 -o ServerAliveCountMax=3)
[ -n "$KEY" ] && SSH_OPTS+=(-i "$KEY")
HOST="${TARGET#*@}"
on() { ssh "${SSH_OPTS[@]}" -t "$TARGET" "$@"; }

usb_link_advice() {
    [ "$HOST" = 192.168.55.1 ] && command -v powershell.exe >/dev/null 2>&1 || return 0
    local found rndis ncm
    echo "== checking this PC's USB-C network driver (a few seconds)"
    found="$(timeout 30 powershell.exe -NoProfile -NonInteractive -Command \
        "\$r = (Get-NetAdapter | Where-Object { \$_.InterfaceDescription -like '*Remote NDIS*' -and \$_.Status -eq 'Up' }).Name; \$n = (Get-NetAdapter | Where-Object { \$_.InterfaceDescription -like '*UsbNcm*' }).Name; \"\$r|\$n\"" \
        </dev/null 2>/dev/null | tr -d '\r')" || return 0
    rndis="${found%%|*}"; ncm="${found#*|}"
    [ -n "$rndis" ] && [ -n "$ncm" ] || return 0
    echo "note: the USB-C link runs on Windows' RNDIS driver ('$rndis'), which drops every few"
    echo "      minutes. Steadier: its NCM adapter ('$ncm'). In PowerShell as Administrator:"
    echo "        for (\$i = 0; \$i -lt 60 -and -not (Get-NetAdapter | Where-Object InterfaceDescription -like '*Remote NDIS*')); \$i++) { Start-Sleep 1 }"
    echo "        Get-NetAdapter | Where-Object InterfaceDescription -like '*UsbNcm*' | Enable-NetAdapter -Confirm:\$false"
    echo "        Get-NetAdapter | Where-Object InterfaceDescription -like '*Remote NDIS*' | Disable-NetAdapter -Confirm:\$false"
    echo "      (the copy below resumes after any drop either way)"
}

wait_for_device() {
    local i
    for i in $(seq 60); do
        timeout 3 bash -c "exec 3<>/dev/tcp/$HOST/22" 2>/dev/null && return 0
        [ "$i" = 1 ] && echo "   waiting for the device to answer again…"
        sleep 3
    done
    echo "the device did not answer for 3 minutes — check the cable or network, then run the same command again (the copy resumes)" >&2
    return 1
}

again() {
    local try
    for try in $(seq "$MAX_TRIES"); do
        "$@" && return 0
        [ "$try" -lt "$MAX_TRIES" ] || break
        echo "   the connection dropped — again (${try}/${MAX_TRIES})"
        wait_for_device || return 1
    done
    echo "gave up after $MAX_TRIES tries — run the same command again: the copy resumes where it stopped" >&2
    return 1
}
usb_link_advice

case "$MODE" in
    follow) on "sudo bash ~/CERAVIS/install.sh --follow || sudo tail -n 60 /var/log/ceravis-install.log"; exit ;;
    status) on "sudo cat /var/log/ceravis-install.result 2>/dev/null || echo 'no install has run yet'"; exit ;;
    start) on "sudo bash ~/CERAVIS/install.sh"; exit ;;
    code)
        git -C "$REPO" rev-parse -q --verify "$REF^{commit}" >/dev/null \
            || { echo "no such branch or commit: $REF" >&2; exit 2; }
        STAGE="$(mktemp -d)"; trap 'rm -rf "$STAGE"' EXIT
        mkdir -p "$STAGE/patch"
        git -C "$REPO" archive --worktree-attributes --format=tar "$REF" edge setup cloud \
            | tar -x -C "$STAGE/patch"
        git -C "$REPO" show "$REF:setup/usb/install.sh" > "$STAGE/install.sh"
        echo "== the code of $REF ($(git -C "$REPO" rev-parse --short "$REF"), $(du -sh "$STAGE/patch" | cut -f1)) -> ~/CERAVIS/patch"
        tar -C "$STAGE" -cf - patch install.sh | ssh "${SSH_OPTS[@]}" "$TARGET" \
            'ls ~/CERAVIS/ceravis-edge-*.tar.gz >/dev/null 2>&1 || { echo "no release in ~/CERAVIS on the device: send the full release first (without --code)" >&2; exit 3; }
             rm -rf ~/CERAVIS/patch && tar -xf - -C ~/CERAVIS'
        echo "== installing again (the device keeps going if this window closes)"
        on "sudo bash ~/CERAVIS/install.sh"
        exit ;;
esac

ls "$OUT"/ceravis-edge-*.tar.gz >/dev/null 2>&1 \
    || { echo "no release in $OUT — build it first: bash setup/make_release.sh" >&2; exit 1; }
[ -s "$PC/ceravis-secrets.env" ] \
    || echo "note: no $PC/ceravis-secrets.env — the device uses the keys it already has"

NAME="$(cd "$OUT" && ls ceravis-edge-*.tar.gz | head -1)"
BUNDLE="$OUT/$NAME"
SIZE="$(wc -c < "$BUNDLE" | tr -d ' ')"

PREPARE='set -e; umask 077
if systemctl is-active --quiet ceravis-install 2>/dev/null; then echo BUSY; exit 0; fi
mkdir -p ~/CERAVIS ~/.ssh; chmod 700 ~/CERAVIS; cd ~/CERAVIS
rm -rf .new; mkdir .new; tar -xf - -C .new
for p in .new/*.pub; do
    [ -f "$p" ] || continue
    k="$(cat "$p")"; rm -f "$p"
    grep -qxF "$k" ~/.ssh/authorized_keys 2>/dev/null || echo "$k" >> ~/.ssh/authorized_keys
done
s="$(cd .new && echo ceravis-edge-*.tar.gz.sha256)"; b="${s%.sha256}"
keep=.new; [ -f "$b" ] && cmp -s "$s" ".new/$s" && keep="$b"
find . -mindepth 1 -maxdepth 1 ! -name .new ! -name "$keep" -exec rm -rf {} +
find .new -mindepth 1 -maxdepth 1 -exec mv -f {} . \;
rmdir .new
stat -c %s "$b" 2>/dev/null || echo 0'

SMALL=(-C "$OUT" install.sh README.txt "$NAME.sha256")
WITH=()
for f in ceravis-secrets.env authorized_keys; do [ -s "$PC/$f" ] && WITH+=("$f"); done
[ ${#WITH[@]} -gt 0 ] && SMALL+=(-C "$PC" "${WITH[@]}")
if [ -n "$KEY" ] && [ -f "$KEY.pub" ]; then
    SMALL+=(-C "$(dirname "$KEY")" "$(basename "$KEY").pub")
else
    echo "note: no --key / ~/.ssh/ceravis_admin — ssh's default keys are used"
fi

HAVE=0
prepare() {
    local out
    out="$(tar -cf - "${SMALL[@]}" | ssh "${SSH_OPTS[@]}" "$TARGET" "$PREPARE")" || return 1
    if [ "$out" = BUSY ]; then
        echo "an install is running on the device — wait for it to end (--follow), then send again" >&2
        exit 3
    fi
    [[ "$out" =~ ^[0-9]+$ ]] || { echo "unexpected answer from the device: $out" >&2; return 1; }
    HAVE="$out"
}
size_there() {
    local out
    out="$(ssh "${SSH_OPTS[@]}" "$TARGET" "stat -c %s ~/CERAVIS/$NAME 2>/dev/null || echo 0")" || return 1
    [[ "$out" =~ ^[0-9]+$ ]] && HAVE="$out"
}
send_rest() {
    local into='>>'
    [ "$HAVE" -le "$SIZE" ] || HAVE=0
    [ "$HAVE" -gt 0 ] || into='>'
    [ "$HAVE" -eq 0 ] || echo "   resuming at $((HAVE / 1048576)) of $((SIZE / 1048576)) MB"
    dd if="$BUNDLE" bs=1M iflag=skip_bytes skip="$HAVE" status=progress \
        | ssh "${SSH_OPTS[@]}" "$TARGET" "cat $into ~/CERAVIS/$NAME"
}
copy_release() {
    local try
    for try in $(seq "$MAX_TRIES"); do
        [ "$HAVE" != "$SIZE" ] || return 0
        send_rest && return 0
        [ "$try" -lt "$MAX_TRIES" ] || break
        echo "   the link dropped — the copy resumes (${try}/${MAX_TRIES})"
        wait_for_device && again size_there || return 1
    done
    echo "gave up after $MAX_TRIES tries — run the same command again: the copy resumes where it stopped" >&2
    return 1
}

echo "== 1/3 the small files, the secrets and the admin SSH key → ~/CERAVIS"
again prepare
echo "== 2/3 the release ($((SIZE / 1048576)) MB) → ~/CERAVIS/$NAME"
if [ "$HAVE" = "$SIZE" ]; then
    echo "   already on the device (this same build) — not sent again"
else
    copy_release
fi
echo "   copied$([ ${#WITH[@]} -gt 0 ] && echo ", with the secrets and SSH keys")"

[ "$MODE" = copy ] && { echo "Install on the device:  sudo bash ~/CERAVIS/install.sh"; exit 0; }
echo "== 3/3 installing (the device keeps going if this window closes)"
on "sudo bash ~/CERAVIS/install.sh" || {
    rc=$?
    [ "$rc" = 255 ] && echo "the connection closed — start (or watch) the install:  bash setup/send_to_device.sh $TARGET --start" >&2
    exit "$rc"
}
