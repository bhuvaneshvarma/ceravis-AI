from __future__ import annotations

import logging
import threading

from api.control_auth import canon
from config.settings import settings
from integration import call_log
from schemas.cameras import Camera


logger = logging.getLogger("cameras")

_lock = threading.RLock()
_stop_timers: dict[str, threading.Timer] = {}
_home: dict[str, tuple[float, float, float]] = {}


def token_for(camera: Camera) -> str:
    return camera.onvif_ptz_token or camera.onvif_profile_token or ""


def client(camera: Camera):
    from onvif.client import OnvifCamera
    return OnvifCamera(camera.onvif_xaddr, camera.onvif_username or "",
                       camera.onvif_password or "")


def has_ptz(camera: Camera) -> bool:
    return bool(camera.ptz_supported and camera.onvif_xaddr)


def log(ok: bool, label: str, detail: str, status: int) -> None:
    (logger.info if ok else logger.warning)("PTZ %s — %s", label or "?", detail)
    call_log.record("ptz", ok, status=status, direction="in",
                    label=f"{canon(label)} {detail}".strip()[:300])


def capture_home(camera: Camera, onvif_cam, token: str) -> None:
    with _lock:
        if camera.camera_id in _home:
            return
    pos = onvif_cam.ptz_status(token)
    if pos is None:
        return
    with _lock:
        _home.setdefault(camera.camera_id, pos)


def has_home(camera_id: str) -> bool:
    with _lock:
        return camera_id in _home


def forget_home(camera_id: str) -> None:
    with _lock:
        _home.pop(camera_id, None)


def _cancel_auto_stop(camera_id: str) -> None:
    with _lock:
        timer = _stop_timers.pop(camera_id, None)
    if timer is not None:
        timer.cancel()


def _arm_auto_stop(camera: Camera, onvif_cam, token: str, ms: int) -> int:
    from onvif.soap import OnvifError
    ms = max(1, min(int(ms), int(settings.ptz_max_move_ms)))

    def _fire() -> None:
        try:
            onvif_cam.ptz_stop(token)
        except OnvifError:
            pass
        with _lock:
            _stop_timers.pop(camera.camera_id, None)

    _cancel_auto_stop(camera.camera_id)
    timer = threading.Timer(ms / 1000.0, _fire)
    timer.daemon = True
    with _lock:
        _stop_timers[camera.camera_id] = timer
    timer.start()
    return ms


def move(camera: Camera, pan: float, tilt: float, zoom: float = 0.0,
         duration_ms: int | None = 0) -> int | None:
    onvif_cam, token = client(camera), token_for(camera)
    capture_home(camera, onvif_cam, token)
    onvif_cam.ptz_move(token, pan, tilt, zoom)
    used = None if duration_ms is None else _arm_auto_stop(
        camera, onvif_cam, token, duration_ms or settings.ptz_max_move_ms)
    return used


def revert(camera: Camera) -> bool:
    _cancel_auto_stop(camera.camera_id)
    with _lock:
        home = _home.pop(camera.camera_id, None)
    if home is None:
        return False
    try:
        client(camera).ptz_absolute_move(token_for(camera), *home)
    except Exception:
        with _lock:
            _home.setdefault(camera.camera_id, home)
        raise
    return True


def stop(camera: Camera) -> None:
    _cancel_auto_stop(camera.camera_id)
    client(camera).ptz_stop(token_for(camera))
