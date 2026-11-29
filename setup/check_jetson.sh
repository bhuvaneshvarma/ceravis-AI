#!/usr/bin/env bash
# =============================================================
# CERAVIS Jetson doctor — verifies every dependency, with fixes.
# Read-only: changes nothing on the system.
#
# Run:  bash setup/check_jetson.sh
# Exit code 0 = ready to run CERAVIS; 1 = something needs fixing.
# =============================================================

PASS=0; FAIL=0; WARN=0

ok()   { echo "  [ OK ] $1"; PASS=$((PASS+1)); }
bad()  { echo "  [FAIL] $1"; [ -n "$2" ] && echo "         fix:  $2"; FAIL=$((FAIL+1)); }
warn() { echo "  [WARN] $1"; [ -n "$2" ] && echo "         note: $2"; WARN=$((WARN+1)); }

SETUP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=setup/lib.sh
. "$SETUP_DIR/lib.sh"      # EDGE_DIR, the service's python, data + models folders
export_layout
PY="$CERAVIS_PYTHON"
cd "$EDGE_DIR"

echo "================ CERAVIS Jetson doctor ================"

# ---- 1. Platform ------------------------------------------------
echo "-- platform"
if [ -f /etc/nv_tegra_release ]; then
    L4T="$(head -c 60 /etc/nv_tegra_release)"
    case "$L4T" in
        *R36*) ok "L4T R36.x / JetPack 6.x  ($(echo "$L4T" | grep -o 'R36[^,]*'))" ;;
        *)     warn "Unexpected L4T: $L4T" "CERAVIS targets JetPack 6.x (R36)" ;;
    esac
else
    bad "Not a Jetson? /etc/nv_tegra_release missing"
fi

# ---- 2. CUDA toolkit (nvcc — needed once, to compile pycuda) ----
echo "-- cuda"
NVCC=""
command -v nvcc >/dev/null 2>&1 && NVCC="nvcc"
[ -z "$NVCC" ] && [ -x /usr/local/cuda/bin/nvcc ] && NVCC="/usr/local/cuda/bin/nvcc"
if [ -n "$NVCC" ]; then
    ok "CUDA toolkit ($("$NVCC" --version | grep -o 'release [0-9.]*' | head -1))"
else
    bad "nvcc not found (SDK Components were likely skipped in SDK Manager)" \
        "sudo apt update && sudo apt install -y cuda-toolkit-12-6"
fi

# ---- 3. TensorRT ------------------------------------------------
echo "-- tensorrt"
TRT_VER="$("$PY" -c 'import tensorrt; print(tensorrt.__version__)' 2>/dev/null)"
if [ -n "$TRT_VER" ]; then
    case "$TRT_VER" in
        10.*) ok "TensorRT python $TRT_VER (TRT10 — app uses execute_async_v3)" ;;
        8.*)  ok "TensorRT python $TRT_VER (TRT8 — app falls back to v2 API)" ;;
        *)    warn "TensorRT python $TRT_VER (untested major version)" ;;
    esac
else
    bad "python3 cannot import tensorrt" \
        "sudo apt update && sudo apt install -y python3-libnvinfer"
fi
if command -v trtexec >/dev/null 2>&1 || [ -x /usr/src/tensorrt/bin/trtexec ]; then
    ok "trtexec present (builds the FP16 engines)"
else
    bad "trtexec not found" \
        "sudo apt update && sudo apt install -y libnvinfer-bin   (or: sudo apt install -y nvidia-jetpack)"
fi

# ---- 4. OpenCV + numpy ------------------------------------------
echo "-- opencv / numpy"
CV="$("$PY" - 2>/dev/null <<'PY'
import cv2
gst = "GStreamer:                   YES" in cv2.getBuildInformation()
print(cv2.__version__, "gst" if gst else "nogst")
PY
)"
if [ -n "$CV" ]; then
    case "$CV" in
        *gst)   ok "OpenCV ${CV% *} with GStreamer" ;;
        *nogst) warn "OpenCV ${CV% *} WITHOUT GStreamer" \
                     "hardware decode path unavailable; FFmpeg fallback will be used" ;;
    esac
else
    # Most common cause: a pip numpy 2.x in ~/.local shadowing JetPack's
    # numpy 1.x — apt-opencv is built against the 1.x ABI.
    bad "python3 cannot import cv2" \
        "pip3 install --user 'numpy<2' && sudo apt install -y python3-opencv"
fi
NP="$("$PY" -c 'import numpy; print(numpy.__version__)' 2>/dev/null)"
[ -n "$NP" ] && ok "numpy $NP" || bad "numpy missing" "sudo apt install -y python3-numpy"

# ---- 5. GStreamer elements --------------------------------------
echo "-- gstreamer"
if command -v gst-inspect-1.0 >/dev/null 2>&1; then
    gst-inspect-1.0 nvv4l2decoder >/dev/null 2>&1 \
        && ok "nvv4l2decoder (hardware decode)" \
        || warn "nvv4l2decoder missing" "software/FFmpeg fallback will be used"
    gst-inspect-1.0 avdec_h264 >/dev/null 2>&1 \
        && ok "avdec_h264 (software decode fallback)" \
        || bad "avdec_h264 missing" "sudo apt install -y gstreamer1.0-libav"
else
    bad "gst-inspect-1.0 missing" "sudo apt install -y gstreamer1.0-tools"
fi

# ---- 6. Python runtime deps -------------------------------------
echo "-- python runtime deps (pip)"
for mod in fastapi uvicorn pydantic pydantic_settings websockets \
           requests faiss scipy pycuda; do
    if "$PY" -c "import $mod" 2>/dev/null; then
        ok "$mod"
    else
        case "$mod" in
            pycuda) F="bash setup/install_native.sh   (compiles pycuda)" ;;
            scipy)  F="sudo apt-get install -y python3-scipy" ;;
            *)      F="pip3 install --user -r requirements.txt" ;;
        esac
        bad "python module '$mod' missing" "$F"
    fi
done

# ---- 7. Models ----------------------------------------------------
echo "-- models"
MODELS="$(models_dir)"
for m in detection/yolo26m pose/yolo26m-pose; do
    if [ -s "$MODELS/$m.engine" ]; then
        ok "$m.engine ($(du -h "$MODELS/$m.engine" | cut -f1))"
    elif [ -s "$MODELS/$m.onnx" ]; then
        warn "$m.onnx present but engine not built" "python3 setup/export_models.py"
    else
        warn "$m not exported yet" "bash setup/export_engines.sh"
    fi
done

# ---- 8. System health ---------------------------------------------
echo "-- system"
command -v tegrastats >/dev/null 2>&1 && ok "tegrastats (dashboard metrics)" \
    || warn "tegrastats missing" "system metrics card will be empty"
SWAP_MB=$(free -m | awk '/^Swap:/{print $2}')
if [ "${SWAP_MB:-0}" -ge 3000 ]; then ok "swap ${SWAP_MB} MB (zram default is fine)"
else warn "swap is ${SWAP_MB:-0} MB" "only matters if a build gets OOM-killed; then add a swapfile"; fi
DISK=$(df -h / | awk 'NR==2{print $4}')
ok "free disk on /: $DISK"
if command -v nvpmodel >/dev/null 2>&1; then
    MODE="$(sudo -n nvpmodel -q 2>/dev/null | head -1 || nvpmodel -q 2>/dev/null | head -1)"
    [ -n "$MODE" ] && ok "power mode: $MODE" || warn "couldn't query nvpmodel" "sudo nvpmodel -q"
fi
# Board health: the hottest thermal zone, and over-current events since boot.
HOT=$(cat /sys/class/thermal/thermal_zone*/temp 2>/dev/null | sort -n | tail -1)
if [ -n "${HOT:-}" ]; then
    HOT_C=$((HOT / 1000))
    if [ "$HOT_C" -ge 85 ]; then warn "hottest sensor ${HOT_C} °C" "check the fan and airflow, or lower the power mode"
    else ok "hottest sensor ${HOT_C} °C"; fi
fi
OC=$(cat /sys/class/hwmon/hwmon*/oc*_event_cnt 2>/dev/null | awk '{s+=$1} END {print s+0}')
if [ "${OC:-0}" -gt 0 ]; then
    warn "$OC over-current events since boot" "the board slowed itself: check the 19 V adapter; set the 15W mode: sudo bash setup/tune_os.sh"
else
    ok "no over-current events since boot"
fi
TARGET="$(systemctl get-default 2>/dev/null)"
[ "$TARGET" = "multi-user.target" ] && ok "boots without the desktop (more memory for the AI)" \
    || warn "boots into the desktop ($TARGET)" "sudo systemctl set-default multi-user.target"
HELD=$(apt-mark showhold 2>/dev/null | grep -c '^nvidia-l4t-core$' || true)
[ "${HELD:-0}" -ge 1 ] && ok "NVIDIA packages held (an apt upgrade cannot break the AI engines)" \
    || warn "NVIDIA packages not held" "sudo bash setup/tune_os.sh"
NAME="$(device_name 2>/dev/null)"
[ -n "$NAME" ] && ok "device name $NAME (hostname $(hostname))"

# ---- 9. Service ----------------------------------------------------
echo "-- service"
if systemctl list-unit-files 2>/dev/null | grep -q '^ceravis.service'; then
    STATE="$(systemctl is-active ceravis 2>/dev/null)"
    [ "$STATE" = "active" ] && ok "ceravis.service active" \
        || warn "ceravis.service installed but $STATE" "sudo systemctl restart ceravis && journalctl -u ceravis -n 30"
else
    warn "ceravis.service not installed" "bash setup/install_service.sh"
fi
if ! fleet_agent_enabled; then
    # Off on purpose (jetson.env): the device keeps the edge_id it was issued.
    if systemctl list-unit-files 2>/dev/null | grep -q '^ceravis-fleet-agent.service'; then
        warn "fleet agent is switched off but still installed" "bash setup/install_fleet_agent.sh"
    else
        ok "fleet agent off (FLEET_AGENT_ENABLED=false) - the edge_id it issued is kept"
    fi
elif systemctl list-unit-files 2>/dev/null | grep -q '^ceravis-fleet-agent.service'; then
    [ "$(systemctl is-active ceravis-fleet-agent 2>/dev/null)" = "active" ]         && ok "ceravis-fleet-agent.service active"         || warn "fleet agent installed but not running" "journalctl -u ceravis-fleet-agent -n 30"
    [ -e /var/lib/ceravis-fleet-agent/identity.json ]         && ok "enrolled with the Fleet Management Server"         || warn "not enrolled with the fleet yet" "journalctl -u ceravis-fleet-agent -n 20 says why"
    # Kept after enrolling: re-enrolling (after a Reset key) needs it. A unit from
    # before enroll.env never loads it — the upgrade that brings this file runs
    # the old upgrade.sh. Whether it is the RIGHT key, the fleet console shows.
    if ! grep -q 'enroll.env' /etc/systemd/system/ceravis-fleet-agent.service 2>/dev/null; then
        warn "fleet agent unit predates the enrollment-key file" "bash setup/install_fleet_agent.sh"
    elif sudo -n test -s /etc/ceravis-fleet-agent/enroll.env 2>/dev/null; then
        ok "fleet enrollment key in place (root-only enroll.env)"
    elif sudo -n true 2>/dev/null; then
        warn "no fleet enrollment key - after a Reset key this device can't re-enroll" "FMS_ENROLL_KEY=<key> bash setup/install_fleet_agent.sh"
    fi
else
    warn "fleet agent not installed" "bash setup/install_fleet_agent.sh"
fi

# ---- 10. Fleet tunnel + hotspot ------------------------------------
echo "-- tunnel + hotspot"
if systemctl list-unit-files 2>/dev/null | grep -q "^frpc.service"; then
    TSTATE="$(systemctl is-active frpc 2>/dev/null)"
    if [ "$TSTATE" = "active" ]; then
        ok "frpc.service active"
    else
        warn "frpc.service installed but $TSTATE" "sudo systemctl restart frpc && journalctl -u frpc -n 30"
    fi
    # A tunnel that lost its edge_id routing looks healthy from here right up
    # until every live link is dead, so check what the config actually carries.
    # The edge_id the FMS issued: root's credential file, else a bench's pin.
    EID="$(sudo -n cat "$CERAVIS_CREDSTORE/edge_id" 2>/dev/null \
           || "$PY" -c 'from config.account_config import effective_edge_id; print(effective_edge_id())' 2>/dev/null)"
    if [ -n "${EID:-}" ]; then
        if sudo -n grep -q "\"/$EID\"" /etc/frp/frpc.toml 2>/dev/null; then
            ok "frpc routes /$EID"
        else
            warn "frpc.toml does not route /$EID - live links will be dead" "sudo /usr/local/bin/ceravis-apply-edge-id $EID"
        fi
    else
        ok "no edge_id yet (LAN-only until the fleet agent enrolls this device)"
    fi
else
    ok "frpc not installed (LAN-only device)"
fi

# Ask NM what this user may actually do rather than trust a file path: polkit
# has two rule formats (rules.d vs .pkla) and either could be the live one, so
# the grant — not the filename — is what matters. A rule with the wrong user
# parses fine and never matches, which only shows up as a "no"/"auth" here.
if nmcli -t -f PERMISSION,VALUE general permissions 2>/dev/null \
        | grep -q "settings.modify.system:yes"; then
    ok "hotspot: $(id -un) may drive NetworkManager (AP grant active)"
elif [ -f /etc/polkit-1/rules.d/50-ceravis-network.rules ] \
     || [ -f /etc/polkit-1/localauthority/50-local.d/50-ceravis-network.pkla ]; then
    warn "hotspot rule present but the grant is not active" \
         "bash setup/install_hotspot.sh   (then: sudo systemctl restart ceravis)"
else
    warn "hotspot not enabled (cameras must use the house WiFi)" "bash setup/install_hotspot.sh"
fi
# The camera radio must never doze or share its antenna (see install_hotspot.sh).
if nmcli -t -f NAME connection show 2>/dev/null | grep -qx "ceravis-hotspot"; then
    if [ "$(nmcli -g 802-11-wireless.powersave connection show ceravis-hotspot 2>/dev/null)" = "disable" ]; then
        ok "hotspot power saving off"
    else
        warn "hotspot power saving is not off - camera streams will lag" "bash setup/install_hotspot.sh"
    fi
fi
if rfkill list bluetooth 2>/dev/null | grep -q "Soft blocked: no"; then
    warn "Bluetooth is on - it shares the antenna with the camera hotspot" "bash setup/install_hotspot.sh"
else
    ok "Bluetooth off (antenna is the hotspot's alone)"
fi

# ---- summary -------------------------------------------------------
echo "======================================================="
echo "  $PASS ok · $WARN warnings · $FAIL failures"
if [ "$FAIL" -gt 0 ]; then
    echo "  Fix the [FAIL] items above, then re-run this script."
    exit 1
fi
echo "  System is ready."
