from __future__ import annotations

import logging
import os
import signal
import subprocess
import time

from config.settings import settings
from integration import call_log


logger = logging.getLogger("maintenance")

SERVICE_UNIT = "ceravis"


def restart_cameras() -> list[str]:
    from config.camera_config import CameraConfig
    from livestream.mediamtx_client import source_state, stream_path
    from onvif.client import OnvifCamera

    report: list[str] = []
    for cam in CameraConfig().get_all():
        if not getattr(cam, "enabled", True) or not cam.onvif_xaddr:
            report.append(f"{cam.camera_id}: skipped (no ONVIF address)")
            continue
        try:
            OnvifCamera(cam.onvif_xaddr, cam.onvif_username or "",
                        cam.onvif_password or "").system_reboot()
        except Exception as exc:
            report.append(f"{cam.camera_id}: reboot refused ({exc})")
            continue
        time.sleep(15)
        deadline = time.monotonic() + settings.refresh_camera_ready_timeout_secs
        back = False
        while time.monotonic() < deadline:
            try:
                if source_state(stream_path(cam.camera_id))[0]:
                    back = True
                    break
            except Exception:
                pass
            time.sleep(5)
        report.append(f"{cam.camera_id}: rebooted, "
                      + ("streaming again" if back else
                         f"NOT back within {settings.refresh_camera_ready_timeout_secs:.0f}s"))
    return report


def restart_service() -> bool:
    try:
        out = subprocess.run(
            ["systemctl", "show", SERVICE_UNIT, "-p", "MainPID", "--value"],
            capture_output=True, text=True, timeout=10).stdout.strip()
        pid = int(out or "0")
    except (OSError, subprocess.SubprocessError, ValueError):
        return False
    if pid <= 0:
        return False
    os.kill(pid, signal.SIGUSR1)
    return True


def perform(reason: str, actor: str) -> None:
    logger.warning("REFRESH (%s by %s): cameras one at a time, then the service",
                   reason, actor)
    call_log.record("event", True, label=f"INFO · Device refresh · {reason} ({actor})")
    lines = (restart_cameras() if settings.refresh_cameras
             else ["cameras: not restarted (REFRESH_CAMERAS=false)"])
    for line in lines:
        logger.info("refresh: %s", line)
    ok = restart_service()
    logger.info("refresh: edge service %s", "restarting" if ok
                else "NOT signalled (service not running)")
