#!/usr/bin/env bash
set -euo pipefail

POWER_MODE="${POWER_MODE:-15W}"
HEADLESS="${HEADLESS:-1}"

echo "== [1/8] boot target =="
if [ "$HEADLESS" = "1" ]; then
    sudo systemctl set-default multi-user.target >/dev/null
    echo "   boots without the desktop (next boot). A monitor shows a text login."
else
    echo "   desktop kept (HEADLESS=0)"
fi

echo "== [2/8] power mode: $POWER_MODE =="
if command -v nvpmodel >/dev/null 2>&1 && [ -f /etc/nvpmodel.conf ]; then
    ID="$(grep -oE "POWER_MODEL ID=[0-9]+ NAME=$POWER_MODE( |>)" /etc/nvpmodel.conf \
          | grep -oE 'ID=[0-9]+' | cut -d= -f2 | head -1)" || ID=""
    if [ -n "$ID" ]; then
        yes no 2>/dev/null | sudo nvpmodel -m "$ID" >/dev/null 2>&1 || true
        echo "   mode $ID ($POWER_MODE) set"
    else
        echo "   WARNING: no power mode named $POWER_MODE here. Available:"
        grep -oE 'POWER_MODEL ID=[0-9]+ NAME=[^ >]+' /etc/nvpmodel.conf | sed 's/^/     /'
    fi
else
    echo "   nvpmodel not found — not a Jetson? (skipped)"
fi

echo "== [3/8] fan profile: cool =="
if [ -f /etc/nvfancontrol.conf ]; then
    if grep -q 'FAN_DEFAULT_PROFILE[[:space:]]\+cool' /etc/nvfancontrol.conf; then
        echo "   already cool"
    else
        sudo sed -i 's/^\([[:space:]]*FAN_DEFAULT_PROFILE[[:space:]]\+\)[a-z]\+/\1cool/' /etc/nvfancontrol.conf
        sudo systemctl stop nvfancontrol 2>/dev/null || true
        sudo rm -f /var/lib/nvfancontrol/status
        sudo systemctl start nvfancontrol 2>/dev/null || true
        echo "   set to cool"
    fi
else
    echo "   /etc/nvfancontrol.conf not found (skipped)"
fi

echo "== [4/8] hold the NVIDIA stack =="
mapfile -t PKGS < <(dpkg-query -W -f='${db:Status-Abbrev} ${Package}\n' \
    'nvidia-l4t-*' 'tensorrt*' 'libnvinfer*' 'libcudnn*' 2>/dev/null \
    | awk 'substr($1, 2, 1) == "i" {print $2}' | sort -u)
if [ "${#PKGS[@]}" -gt 0 ]; then
    sudo apt-mark hold "${PKGS[@]}" >/dev/null \
        || echo "   WARNING: apt-mark could not hold them all (the install goes on)"
    echo "   ${#PKGS[@]} packages held (list: apt-mark showhold)"
else
    echo "   no NVIDIA packages found (skipped)"
fi

echo "== [5/8] logs: persistent, capped at 500 MB =="
sudo mkdir -p /etc/systemd/journald.conf.d /var/log/journal
printf '[Journal]\nStorage=persistent\nSystemMaxUse=500M\n' \
    | sudo tee /etc/systemd/journald.conf.d/ceravis.conf >/dev/null
sudo systemctl restart systemd-journald 2>/dev/null || true
echo "   done"

echo "== [6/8] background services an appliance does not need: off =="
NOT_NEEDED=(
    cups.service cups.socket cups.path cups-browsed.service
    bluetooth.service
    ModemManager.service
    snapd.service snapd.socket snapd.seeded.service
    whoopsie.service apport.service kerneloops.service
    packagekit.service
    fwupd.service fwupd-refresh.timer
    motd-news.timer ua-timer.timer ubuntu-advantage.service
    nvargus-daemon.service
    docker.service docker.socket containerd.service
)
OFF=()
for u in "${NOT_NEEDED[@]}"; do
    systemctl list-unit-files --no-legend "$u" 2>/dev/null | grep -q . || continue
    sudo systemctl disable --now "$u" >/dev/null 2>&1 || true
    sudo systemctl mask "$u" >/dev/null 2>&1 && OFF+=("${u%.*}")
done
echo "   off: ${OFF[*]:-nothing to turn off}"
PK_HOOK=/etc/apt/apt.conf.d/20packagekit
if [ -f "$PK_HOOK" ] && [ "$(systemctl is-enabled packagekit.service 2>/dev/null)" = masked ]; then
    sudo dpkg-divert --local --rename --divert "$PK_HOOK.disabled" --add "$PK_HOOK" >/dev/null \
        && echo "   packagekit's apt hook set aside"
fi

echo "== [7/8] OS security updates in the night window =="
if systemctl list-unit-files --no-legend apt-daily-upgrade.timer 2>/dev/null | grep -q .; then
    for t in apt-daily:01:30 apt-daily-upgrade:02:00; do
        sudo mkdir -p "/etc/systemd/system/${t%%:*}.timer.d"
        printf '[Timer]\nOnCalendar=\nOnCalendar=*-*-* %s\nRandomizedDelaySec=30m\nPersistent=false\n' \
            "${t#*:}" | sudo tee "/etc/systemd/system/${t%%:*}.timer.d/ceravis.conf" >/dev/null
    done
    sudo systemctl daemon-reload
    echo "   download 01:30, install 02:00 (+ up to 30 min); the reboot window follows"
else
    echo "   no apt timers (skipped)"
fi

echo "== [8/8] swap: zram in RAM first, a file on the SSD as the backstop =="
sudo bash "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/tune_swap.sh" \
    || echo "   WARNING: swap not finished (the install goes on): sudo bash setup/tune_swap.sh"

echo
echo "tune_os: done. Desktop and power-mode changes apply at the next reboot."
