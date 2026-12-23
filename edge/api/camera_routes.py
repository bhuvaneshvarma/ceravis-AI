from __future__ import annotations

import logging
import os
import time
from dataclasses import asdict

import cv2
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response

from api import ptz_control
from api.control_auth import authorize, canon, field
from common.rtsp import normalize_rtsp_url, without_login
from config.camera_config import CameraConfig
from ingestion.camera_manager import CameraManager
from integration import call_log
from livestream import mediamtx_client
from livestream.mediamtx_client import MediaMTXError
from schemas.cameras import Camera


router = APIRouter(
    prefix="/api/v1/cameras",
    tags=["Cameras"],
)

camera_config = CameraConfig()
logger = logging.getLogger("cameras")


def _mgr(request: Request) -> CameraManager:
    return request.app.state.camera_manager


def _mtx_sync(request: Request, camera: Camera) -> None:
    if not getattr(request.app.state, "mediamtx_active", False):
        return
    try:
        mediamtx_client.sync_camera(camera)
    except MediaMTXError as exc:
        logger.warning("MediaMTX path sync failed for %s: %s",
                       camera.camera_id, exc)


def _mtx_remove(request: Request, camera_id: str) -> None:
    if not getattr(request.app.state, "mediamtx_active", False):
        return
    try:
        mediamtx_client.remove_camera(camera_id)
    except MediaMTXError as exc:
        logger.warning("MediaMTX path remove failed for %s: %s", camera_id, exc)


@router.get("")
def list_cameras():
    return [cam.model_copy(update={
                "rtsp_url": without_login(cam.rtsp_url),
                "ai_rtsp_url": without_login(cam.ai_rtsp_url),
                "onvif_username": None, "onvif_password": None})
            for cam in camera_config.get_all()]


def _normalize_urls(camera: Camera) -> None:
    camera.rtsp_url = normalize_rtsp_url(camera.rtsp_url)
    if camera.ai_rtsp_url:
        camera.ai_rtsp_url = normalize_rtsp_url(camera.ai_rtsp_url)


_DEVICE_FIELDS = {
    "manufacturer": "manufacturer",
    "model": "model",
    "serial": "serial",
    "firmware": "firmware",
    "hardware_id": "hardware",
}


def _enrich_device_info(camera: Camera) -> None:
    if not camera.onvif_xaddr:
        return
    if all(getattr(camera, field) for field in _DEVICE_FIELDS):
        return
    try:
        from onvif.client import OnvifCamera
        info = OnvifCamera(camera.onvif_xaddr, camera.onvif_username or "",
                           camera.onvif_password or "").device_info()
        for field, key in _DEVICE_FIELDS.items():
            if not getattr(camera, field):
                setattr(camera, field, info.get(key, ""))
        logger.info("device-info enriched %s: %s make=%r model=%r serial=%r "
                    "firmware=%r", camera.camera_id, camera.device_label or "-",
                    camera.manufacturer, camera.model, camera.serial,
                    camera.firmware)
    except Exception as exc:                      # noqa: BLE001
        logger.info("device-info enrich skipped for %s: %s",
                    camera.camera_id, exc)


def _set_links(request: Request, camera: Camera) -> None:
    base = mediamtx_client.stream_base(request.headers.get("host") or "localhost")
    camera.webrtc_url = mediamtx_client.webrtc_url(camera.camera_id, base)
    camera.hls_url = camera.hls_url or ""


@router.post("")
def create_camera(camera: Camera, request: Request):
    if camera_config.get_by_id(camera.camera_id):
        raise HTTPException(
            409, f"This room already has a camera ({camera.camera_id}).")
    _normalize_urls(camera)
    _enrich_device_info(camera)
    _set_links(request, camera)
    camera_config.add(camera)
    _mtx_sync(request, camera)
    return {"status": "created", "camera_id": camera.camera_id}


@router.get("/status")
def all_camera_status(request: Request):
    return {
        cid: asdict(s)
        for cid, s in _mgr(request).get_status().items()
    }


_PTZ_ACTIONS = ("move", "revert")


def _camera_by_label(label: str) -> Camera | None:
    return camera_config.get_by_label(label)


def _ptz_camera(label: str) -> Camera:
    cam = _camera_by_label(label)
    if cam is None:
        ptz_control.log(False, label, "rejected: no camera for label", 404)
        raise HTTPException(404, f"no camera for label '{label}'")
    if not ptz_control.has_ptz(cam):
        ptz_control.log(False, label, "rejected: camera has no PTZ", 400)
        raise HTTPException(400, f"camera '{label}' has no PTZ")
    return cam


def _velocity(body: dict, key: str) -> float:
    try:
        return max(-1.0, min(1.0, float(field(body, key, default=0) or 0)))
    except (TypeError, ValueError):
        raise HTTPException(400, f"'{key}' must be a number between -1 and 1")


def _duration_ms(body: dict) -> int:
    try:
        return int(float(field(body, "durationMs", "duration_ms", default=0) or 0))
    except (TypeError, ValueError):
        raise HTTPException(400, "'durationMs' must be a number of milliseconds")


@router.post("/ptz")
def ptz_by_label(body: dict, request: Request):
    body = body or {}
    req_id = str(field(body, "edgeId", "edge_id", default="")).strip()
    label = str(field(body, "cameraLabel", "camera_label", "cameraNumber",
                      default=""))
    try:
        authorize(request.scope, "ptz", req_id, label)
    except HTTPException as exc:
        ptz_control.log(False, label, f"rejected: {exc.detail}", exc.status_code)
        raise

    action = str(field(body, "action", default="move") or "move").strip().lower()
    if action not in _PTZ_ACTIONS:
        detail = "action must be 'move' or 'revert'"
        if action == "stop":
            detail += " — a move stops itself, so there is no stop to send"
        ptz_control.log(False, label, f"rejected: {detail}", 400)
        raise HTTPException(400, detail)

    cam = _ptz_camera(label)
    from onvif.soap import OnvifError

    if action == "revert":
        try:
            reverted = ptz_control.revert(cam)
        except OnvifError as exc:
            ptz_control.log(False, label, f"revert failed: {exc}", 502)
            raise HTTPException(502, f"PTZ revert failed: {exc}")
        ptz_control.log(True, label,
                        "revert" if reverted else "revert: already at its "
                                                  "original framing", 200)
        return {"status": "reverted" if reverted else "unchanged",
                "reverted": reverted, "camera_id": cam.camera_id,
                "label": canon(label)}

    try:
        pan, tilt = _velocity(body, "pan"), _velocity(body, "tilt")
        if not (pan or tilt):
            raise HTTPException(400, "a move needs a non-zero pan or tilt")
        duration_ms = _duration_ms(body)
    except HTTPException as exc:
        ptz_control.log(False, label, f"rejected: {exc.detail}", 400)
        raise
    try:
        used_ms = ptz_control.move(cam, pan, tilt, duration_ms=duration_ms)
    except OnvifError as exc:
        ptz_control.log(False, label, f"camera error: {exc}", 502)
        raise HTTPException(502, f"PTZ failed: {exc}")
    ptz_control.log(True, label,
                    f"move pan={pan:+.2f} tilt={tilt:+.2f} {used_ms}ms", 200)
    return {"status": "moving", "camera_id": cam.camera_id, "label": canon(label),
            "pan": pan, "tilt": tilt, "auto_stop_ms": used_ms}


@router.delete("/{camera_id}")
def delete_camera(camera_id: str, request: Request):
    cam = camera_config.get_by_id(camera_id)
    if not camera_config.delete(camera_id):
        raise HTTPException(404, "Camera not found")
    _mtx_remove(request, camera_id)
    ptz_control.forget_home(camera_id)
    _cloud_forget_camera(cam)
    return {"status": "deleted", "camera_id": camera_id}


def _cloud_forget_camera(cam) -> None:
    if not cam:
        return
    try:
        from config.account_config import signed_in
        from integration.ceravis_api import (
            delete_camera as cloud_delete, is_configured, room_to_enum,
        )
        if not is_configured() or not signed_in():
            return
        cloud_delete(room_to_enum(cam.room_name))
    except Exception as exc:                    # noqa: BLE001
        logging.getLogger("cameras").warning(
            "cloud camera delete failed (local delete kept): %s", exc)


def _mtx_safe(fn, backbone: bool, what: str) -> None:
    if not backbone:
        return
    try:
        fn()
    except MediaMTXError as exc:
        logger.warning("camera-control: MediaMTX %s failed: %s", what, exc)


def _apply_camera_action(request: Request, cam, action: str) -> bool:
    backbone = mediamtx_client.is_up()
    mgr = _mgr(request)
    if action == "start":
        _mtx_safe(lambda: mediamtx_client.sync_live_path(cam), backbone,
                  f"sync {cam.camera_id}")
        return mgr.start_camera(cam.camera_id)
    if action == "stop":
        ok = mgr.stop_camera(cam.camera_id)
        _mtx_safe(lambda: mediamtx_client.remove_live_path(cam.camera_id), backbone,
                  f"remove {cam.camera_id}")
        return ok

    def _repull() -> None:
        mediamtx_client.remove_live_path(cam.camera_id)
        mediamtx_client.sync_live_path(cam)
    _mtx_safe(_repull, backbone, f"re-pull {cam.camera_id}")
    return mgr.restart_camera(cam.camera_id)


_CAMERA_ACTIONS = {"start": "started", "stop": "stopped", "restart": "restarted"}


@router.post("/control")
def camera_control(body: dict, request: Request):
    body = body or {}
    req_id = str(field(body, "edgeId", "edge_id", default="")).strip()
    action = str(field(body, "action", default="")).strip().lower()
    label = str(field(body, "cameraLabel", "camera_label", "cameraNumber",
                      default=""))
    try:
        authorize(request.scope, "control", req_id, label, once=True)
    except HTTPException as exc:
        call_log.record("camera-control", False, direction="in", status=exc.status_code,
                        label=f"{canon(label)} {action or '?'} rejected: {exc.detail}")
        raise
    if action not in _CAMERA_ACTIONS:
        raise HTTPException(400, "action must be one of: start, stop, restart")
    cam = _camera_by_label(label)
    if cam is None:
        call_log.record("camera-control", False, direction="in", status=404,
                        label=f"{canon(label)} {action}: no such camera")
        raise HTTPException(404, f"no camera for label {label!r}")
    ok = _apply_camera_action(request, cam, action)
    call_log.record("camera-control", bool(ok), direction="in", status=200 if ok else 409,
                    label=f"{canon(label)} {action}")
    if not ok:
        raise HTTPException(409, f"camera {action} failed for {cam.camera_id}")
    return {"status": _CAMERA_ACTIONS[action], "action": action,
            "camera_id": cam.camera_id, "cameraLabel": canon(label)}


@router.get("/{camera_id}/snapshot")
def latest_snapshot(camera_id: str, request: Request, quality: int = 80):
    frame = _mgr(request).get_frame(camera_id)
    if frame is None:
        raise HTTPException(404, "No frame available")
    ok, buf = cv2.imencode(
        ".jpg", frame.frame, [cv2.IMWRITE_JPEG_QUALITY, int(quality)],
    )
    if not ok:
        raise HTTPException(500, "Encode failed")
    return Response(content=buf.tobytes(), media_type="image/jpeg")


@router.post("/{camera_id}/ptz")
def ptz(camera_id: str, body: dict):
    cam = camera_config.get_by_id(camera_id)
    if cam is None:
        raise HTTPException(404, "Camera not found")
    if not ptz_control.has_ptz(cam):
        raise HTTPException(400, "Camera has no PTZ (or was added manually — "
                                 "re-add it via discovery to enable PTZ)")
    from onvif.soap import OnvifError
    body = body or {}
    pan = float(body.get("pan", 0) or 0)
    tilt = float(body.get("tilt", 0) or 0)
    zoom = float(body.get("zoom", 0) or 0)
    halt = body.get("action") == "stop" or not (pan or tilt or zoom)
    try:
        if halt:
            ptz_control.stop(cam)
        else:
            ptz_control.move(cam, pan, tilt, zoom, duration_ms=None)
    except OnvifError as exc:
        raise HTTPException(502, f"PTZ failed: {exc}")
    return {"status": "stopped" if halt else "moving", "camera_id": camera_id}


@router.post("/probe")
def probe_rtsp(body: dict):
    url = normalize_rtsp_url((body or {}).get("rtsp_url", ""))
    if not url:
        raise HTTPException(400, "rtsp_url required")
    os.environ["OPENCV_FFMPEG_CAPTURE_OPTIONS"] = "rtsp_transport;tcp"
    cap = cv2.VideoCapture(url, cv2.CAP_FFMPEG)
    if not cap.isOpened():
        cap.release()
        return {"ok": False, "url": url,
                "reason": "could not open stream — check the URL, credentials, "
                          "and that the camera is reachable"}
    frame = None
    deadline = time.monotonic() + 8.0
    while time.monotonic() < deadline:
        ok, f = cap.read()
        if ok and f is not None:
            frame = f
            break
        time.sleep(0.05)
    cap.release()
    if frame is None:
        return {"ok": False, "url": url,
                "reason": "opened but no frame — a 4K/H.265 stream on a weak "
                          "link, or the wrong stream path (try the sub-stream)"}
    h, w = frame.shape[:2]
    return {"ok": True, "url": url, "width": int(w), "height": int(h)}
