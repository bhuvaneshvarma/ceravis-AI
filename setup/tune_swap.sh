#!/usr/bin/env bash
# =============================================================
# Swap for a CERAVIS appliance: two tiers, the one in RAM first. Idempotent.
#
# The CPU and the GPU share the 8 GB. When memory runs out, the kernel moves
# memory nobody is using to swap — or, with no swap left, kills a process
# (the OOM killer). Swap keeps a short spike (an engine build, an upgrade
# beside the running AI, a leak) from becoming a killed service.
#
#   tier 1  zram, in RAM, compressed   NVIDIA's own nvzramconfig, as NVIDIA
#           ships it: half the RAM (3.8 GB on an 8 GB Orin Nano), one device
#           per core, priority 5. This script only makes sure it is enabled.
#           A page comes back in microseconds; nothing touches the disk;
#           nothing survives a power-off.
#   tier 2  a swap file on the SSD     SWAP_FILE_MB (16384) at priority 1: the
#           kernel fills zram first and reaches this file only once zram is
#           full, so the device slows down instead of losing a service.
#           Smaller when the disk is short, down to SWAP_MIN_MB (10240),
#           whole GB; never under it (then zram alone). Made only on an
#           NVMe / SSD with ext4 and KEEP_FREE_GB (20) still
#           free after it for recordings — never on an SD card or eMMC (flash
#           wear, slow), never beside another swap already set up. Its pages
#           are this device's memory, as private as the credentials on the
#           same disk (/etc/ceravis/credstore); seal.sh empties it (--wipe)
#           before a master image is copied.
#   kernel  vm.page-cluster = 0        a swapped page comes back alone, not
#           with the 7 after it: on zram each page is a decompression, and
#           read-ahead decompresses pages nobody asked for.
#
# Left as they are: vm.swappiness (the kernel's 60) and NVIDIA's zram itself.
#
# Run:  sudo bash setup/tune_swap.sh           apply (also step 8 of tune_os.sh)
#       bash setup/tune_swap.sh --status       what is set now (no root needed)
#       bash setup/tune_swap.sh --dry-run      what apply would do (changes nothing)
#       sudo bash setup/tune_swap.sh --undo    remove tier 2 and the kernel setting
#       sudo bash setup/tune_swap.sh --wipe    empty tier 2 for a master image
# SWAP_FILE_MB=0 applies "no disk swap": the file this script made is removed.
# =============================================================
set -euo pipefail

SWAP_FILE="${SWAP_FILE:-/swapfile}"
SWAP_FILE_MB="${SWAP_FILE_MB:-16384}"
SWAP_MIN_MB="${SWAP_MIN_MB:-10240}"
KEEP_FREE_GB="${KEEP_FREE_GB:-20}"
FILE_PRIO=1                       # below NVIDIA's zram (5): zram is always used first
ZRAM_PRIO=5
FSTAB="${FSTAB:-/etc/fstab}"
PROC_SWAPS="${PROC_SWAPS:-/proc/swaps}"
PROC_VM="${PROC_VM:-/proc/sys/vm}"
SYS_BLOCK="${SYS_BLOCK:-/sys/block}"
SYSCTL_FILE="${SYSCTL_FILE:-/etc/sysctl.d/90-ceravis-swap.conf}"
TAG="# CERAVIS: swap backstop, made by setup/tune_swap.sh (undo: sudo bash setup/tune_swap.sh --undo)"
LINE="$SWAP_FILE none swap sw,pri=$FILE_PRIO,nofail 0 0"

DRY=0
say() { echo "   $*"; }
run() { if [ "$DRY" = 1 ]; then say "would run: $*"; else "$@"; fi; }
need_root() {
    [ "$DRY" = 1 ] || [ "$(id -u)" = 0 ] \
        || { echo "run as root: sudo bash setup/tune_swap.sh ${1:-}" >&2; exit 1; }
}

# ---- what is there ---------------------------------------------------------
# Active swap from the kernel, one line each: name, size KB, used KB, priority.
swaps() { awk 'NR > 1 {print $1, $3, $4, $5}' "$PROC_SWAPS" 2>/dev/null || true; }
zram_kb() { swaps | awk '$1 ~ /^\/dev\/zram/ {s += $2} END {print s + 0}'; }
is_active() { swaps | awk -v f="$SWAP_FILE" '$1 == f {found = 1} END {exit !found}'; }
# Ours = our exact line is in fstab (written BEFORE the file is made, so a file
# left half-made by an interrupted run is still ours next time, and made again).
ours() { grep -qxF "$LINE" "$FSTAB" 2>/dev/null; }

# Any swap other than zram and our file: active now, or set up in fstab.
other_swap() {
    { swaps | awk -v f="$SWAP_FILE" '$1 !~ /^\/dev\/zram/ && $1 != f {print $1}'
      awk -v f="$SWAP_FILE" '$1 !~ /^#/ && $3 == "swap" && $1 != f {print $1}' "$FSTAB" 2>/dev/null || true
    } | sort -u | tr '\n' ' ' | sed 's/ $//'
}

# What the file's folder sits on: nvme | ssd | sd-emmc | hdd | unknown.
disk_kind() {
    local src disk=""
    src="$(findmnt -no SOURCE --target "$(dirname "$SWAP_FILE")" 2>/dev/null || true)"
    # lsblk with no device would list every disk: ask only about a real source.
    [ -z "$src" ] || disk="$(lsblk -no PKNAME "$src" 2>/dev/null | head -1 || true)"
    [ -n "$disk" ] || disk="$(basename "${src:-unknown}")"
    case "$disk" in
        nvme*)   echo nvme ;;
        mmcblk*) echo sd-emmc ;;
        unknown) echo unknown ;;
        *) if [ "$(cat "$SYS_BLOCK/$disk/queue/rotational" 2>/dev/null || echo 1)" = 0 ]; then
               echo ssd; else echo hdd; fi ;;
    esac
}

zram_line() {
    swaps | awk '$1 ~ /^\/dev\/zram/ {n++; s += $2; u += $3; p = $4}
        END {if (n) printf "%d MB, %d MB used, %d devices, priority %s", s / 1024, u / 1024, n, p}'
}

status() {
    local nvz z f other
    nvz="$(systemctl is-enabled nvzramconfig 2>/dev/null)" || nvz="${nvz:-not installed}"
    z="$(zram_line)"
    echo "== swap now =="
    say "tier 1  zram in RAM:    ${z:-none} (nvzramconfig: $nvz)"
    if is_active && ours; then
        f="$(swaps | awk -v f="$SWAP_FILE" '$1 == f {printf "%s, %d MB, %d MB used, priority %s", $1, $2 / 1024, $3 / 1024, $4}' || true)"
    elif ours; then
        f="$SWAP_FILE made but not on — sudo swapon -a, or the next boot"
    else
        f="none — sudo bash setup/tune_swap.sh"
    fi
    say "tier 2  file on disk:   $f"
    other="$(other_swap)"
    say "other swap:             ${other:-none}"
    say "vm.page-cluster:        $(cat "$PROC_VM/page-cluster" 2>/dev/null || echo '?') (0 = a page comes back alone; the kernel's default is 3)"
    say "vm.swappiness:          $(cat "$PROC_VM/swappiness" 2>/dev/null || echo '?')"
}

# ---- tier 1: NVIDIA's zram -------------------------------------------------
tier1() {
    echo "== tier 1: zram in RAM (NVIDIA's nvzramconfig) =="
    if ! systemctl list-unit-files --no-legend nvzramconfig.service 2>/dev/null | grep -q .; then
        say "WARNING: this image has no nvzramconfig, so no swap in RAM (JetPack's own"
        say "         image has it). The disk file below still stops a spike killing a service."
        return 0
    fi
    if [ "$(systemctl is-enabled nvzramconfig 2>/dev/null || true)" != enabled ]; then
        run systemctl -q enable nvzramconfig
        [ "$DRY" = 1 ] || say "enabled: it starts the zram swap at every boot"
    fi
    local kb
    kb="$(zram_kb)"
    if [ "$kb" -gt 0 ]; then
        say "on: $((kb / 1024)) MB, priority $ZRAM_PRIO"
    elif [ ! -e "$SYS_BLOCK/zram0" ]; then
        run systemctl start nvzramconfig
        [ "$DRY" = 1 ] || say "started"
    else
        say "zram is set up but not swapping now: it starts at the next boot"
    fi
}

# ---- tier 2: the file on the SSD -------------------------------------------
# Off and deleted if there, then made again: the fstab line first (see ours()).
# "full" writes every byte (dd): for --wipe, so no old page stays on the disk,
# and when the kernel refuses a quickly allocated file.
make_file() {
    if ! ours; then
        if [ "$DRY" = 1 ]; then
            say "would add to $FSTAB: $LINE"
        else
            [ -e "$FSTAB.before-ceravis" ] || cp -p "$FSTAB" "$FSTAB.before-ceravis"
            [ -z "$(tail -c 1 "$FSTAB")" ] || echo >> "$FSTAB"
            printf '%s\n%s\n' "$TAG" "$LINE" >> "$FSTAB"
        fi
    fi
    if is_active; then
        run swapoff "$SWAP_FILE" \
            || { echo "swapoff refused: not enough free memory to take its pages back — try again when the device is quieter" >&2; exit 1; }
    fi
    [ ! -e "$SWAP_FILE" ] || run rm -f "$SWAP_FILE"
    if [ "$DRY" = 1 ]; then
        say "would make $SWAP_FILE: $SWAP_FILE_MB MB, root-only (600), mkswap"
        return 0
    fi
    # fallocate is instant on ext4 (Ubuntu makes its own /swap.img that way).
    if [ "${1:-}" = full ] || ! fallocate -l "${SWAP_FILE_MB}M" "$SWAP_FILE" 2>/dev/null; then
        dd if=/dev/zero of="$SWAP_FILE" bs=1M count="$SWAP_FILE_MB" status=none
    fi
    chmod 600 "$SWAP_FILE"
    mkswap -L ceravis-swap "$SWAP_FILE" >/dev/null
}

remove_file() {
    if ! ours; then
        say "no swap file made by this script: nothing to remove"
        return 0
    fi
    if is_active; then
        run swapoff "$SWAP_FILE" \
            || { echo "swapoff refused: not enough free memory to take its pages back — try again when the device is quieter" >&2; exit 1; }
    fi
    run rm -f "$SWAP_FILE"
    if [ "$DRY" = 1 ]; then
        say "would remove its two lines from $FSTAB"
    else
        local tmp
        tmp="$(mktemp)"
        grep -vxF -e "$TAG" -e "$LINE" "$FSTAB" > "$tmp" || true
        cat "$tmp" > "$FSTAB"            # cat, not mv: fstab keeps its owner and mode
        rm -f "$tmp"
    fi
    [ "$DRY" = 1 ] || say "removed: $SWAP_FILE"
}

tier2() {
    echo "== tier 2: a swap file on the SSD, used only once zram is full =="
    if [ "$SWAP_FILE_MB" = 0 ]; then
        say "SWAP_FILE_MB=0: no disk swap on this device"
        remove_file
        return 0
    fi
    local other kind fs avail fit want=$SWAP_FILE_MB floor=$SWAP_MIN_MB have=0
    other="$(other_swap)"
    if [ -n "$other" ]; then
        say "another swap is already set up here ($other): left as it is, no second one"
        return 0
    fi
    if [ -e "$SWAP_FILE" ] && ! ours; then
        say "$SWAP_FILE is there but this script did not make it: left as it is"
        return 0
    fi
    kind="$(disk_kind)"
    case "$kind" in
        nvme|ssd) ;;
        *) say "not made: $(dirname "$SWAP_FILE") is on $kind storage, not an SSD (flash wear, slow) — zram alone"
           return 0 ;;
    esac
    fs="$(findmnt -no FSTYPE --target "$(dirname "$SWAP_FILE")" 2>/dev/null || true)"
    if [ "$fs" != ext4 ]; then
        say "not made: the file system is ${fs:-unknown}, not ext4 — zram alone"
        return 0
    fi
    # The size: SWAP_FILE_MB, or what fits with KEEP_FREE_GB left (our own file's
    # space counts as free), in whole GB, never under SWAP_MIN_MB.
    ours && [ -f "$SWAP_FILE" ] && have=$(($(stat -c %s "$SWAP_FILE") / 1024))
    avail="$(df -Pk "$(dirname "$SWAP_FILE")" 2>/dev/null | awk 'NR == 2 {print $4}' || true)"
    fit=$(( (${avail:-0} + have - KEEP_FREE_GB * 1024 * 1024) / 1024 / 1024 * 1024 ))
    [ "$floor" -le "$want" ] || floor=$want
    if [ "$fit" -lt "$want" ]; then
        if [ "$fit" -lt "$floor" ]; then
            say "not made: $((${avail:-0} / 1024 / 1024)) GB free; at least $floor MB is needed and $KEEP_FREE_GB GB must stay free for recordings — zram alone"
            return 0
        fi
        say "the disk is short: $fit MB instead of $want MB ($KEEP_FREE_GB GB stays free for recordings)"
        want=$fit
    fi
    SWAP_FILE_MB=$want
    if ours && [ -f "$SWAP_FILE" ] && [ "$(stat -c %s "$SWAP_FILE")" = "$((want * 1024 * 1024))" ]; then
        if is_active; then
            say "on already: $SWAP_FILE, $want MB, priority $FILE_PRIO"
            return 0
        fi
        if [ "$DRY" = 1 ]; then
            say "would run: swapon -p $FILE_PRIO $SWAP_FILE"
            return 0
        fi
        if swapon -p "$FILE_PRIO" "$SWAP_FILE" 2>/dev/null; then
            say "on again: $SWAP_FILE, $want MB, priority $FILE_PRIO"
            return 0
        fi
        say "$SWAP_FILE would not go on: made again"
    fi
    # Another size of our own file, in use: its pages must come back first. When
    # memory is too tight for that now, the file stays as it is (no failure).
    if [ "$DRY" = 0 ] && is_active && ! swapoff "$SWAP_FILE" 2>/dev/null; then
        say "kept as it is for now ($((have / 1024)) MB): too busy to take its pages back — the next run resizes it"
        return 0
    fi
    make_file
    if [ "$DRY" = 1 ]; then
        say "would run: swapon -p $FILE_PRIO $SWAP_FILE"
        return 0
    fi
    if ! swapon -p "$FILE_PRIO" "$SWAP_FILE" 2>/dev/null; then
        say "the kernel refused the quickly allocated file: written out in full instead"
        make_file full
        swapon -p "$FILE_PRIO" "$SWAP_FILE"
    fi
    say "on: $SWAP_FILE, $SWAP_FILE_MB MB, priority $FILE_PRIO (zram is $ZRAM_PRIO: zram first)"
}

# ---- kernel ----------------------------------------------------------------
kernel() {
    echo "== kernel: a swapped page comes back alone (vm.page-cluster = 0) =="
    local want
    want="# CERAVIS (setup/tune_swap.sh): a swapped page comes back alone. On zram each
# page is a decompression; the kernel's default (3) brings back 8 for every 1 asked for.
vm.page-cluster = 0"
    if [ -f "$SYSCTL_FILE" ] && [ "$(cat "$SYSCTL_FILE")" = "$want" ]; then
        say "kept at every boot by $SYSCTL_FILE"
    elif [ "$DRY" = 1 ]; then
        say "would write $SYSCTL_FILE (kept at every boot)"
    else
        printf '%s\n' "$want" > "$SYSCTL_FILE"
        say "written: $SYSCTL_FILE (kept at every boot)"
    fi
    if [ "$(cat "$PROC_VM/page-cluster" 2>/dev/null || true)" != 0 ]; then
        run sysctl -q -w vm.page-cluster=0
        [ "$DRY" = 1 ] || say "set now"
    fi
}

# ---- actions ---------------------------------------------------------------
apply() {
    need_root
    if [ "$DRY" = 1 ]; then status; echo; echo "-- dry run: nothing is changed --"; fi
    tier1
    tier2
    kernel
    if [ "$DRY" = 0 ]; then echo; status; fi
}

undo() {
    need_root --undo
    echo "== undo: the disk swap file and the kernel setting (NVIDIA's zram stays) =="
    remove_file
    if [ -f "$SYSCTL_FILE" ]; then run rm -f "$SYSCTL_FILE"; fi
    run sysctl -q -w vm.page-cluster=3
    say "vm.page-cluster back to the kernel's 3"
}

wipe() {
    need_root --wipe
    echo "== wipe: the disk swap file emptied for a master image =="
    if ! ours || [ ! -f "$SWAP_FILE" ]; then
        say "no swap file made by this script: nothing to empty"
        return 0
    fi
    make_file full
    say "emptied: $SWAP_FILE (every byte written as zero; it goes on again at the next boot)"
}

main() {
    case "${1:-}" in
        "")        apply ;;
        --dry-run) DRY=1; apply ;;
        --status)  status ;;
        --undo)    undo ;;
        --wipe)    wipe ;;
        *) echo "usage: sudo bash setup/tune_swap.sh [--status | --dry-run | --undo | --wipe]" >&2
           exit 2 ;;
    esac
}

# Sourced by the tests (the functions only); run, it does its work.
if [ "${BASH_SOURCE[0]}" = "$0" ]; then main "$@"; fi
