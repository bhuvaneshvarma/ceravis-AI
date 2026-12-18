from __future__ import annotations

"""
Camera onboarding: find the CERAVIS cameras on the device's own hotspot and
connect them with the device's camera login — nothing typed, nothing shown.

    GET  /api/v1/discovery/scan               -> every camera that answered;
         ?deep=1  also sweeps the local subnet on the ONVIF ports (for a Wi-Fi
                  that blocks multicast between clients — "AP isolation").
         A camera on the hotspot is signed in to here, with the device's camera
         login (camera_username / camera_password, from the install's
         secrets): "ready" when it accepted it, with its model and PTZ.
    GET  /api/v1/discovery/{ip}/preview.jpg   -> one fresh still from a ready
         camera, for the setup screen's preview.
    POST /api/v1/discovery/{ip}/add {room_name} -> the ready camera saved in that
         room and started on the device (camera_routes.create_camera).

The login, the stream addresses and the ONVIF address never leave the device:
the scan keeps them in memory (_READY, by IP) and the browser names a camera by
its IP only. Preview and add accept nothing but a camera the last scan made
ready, so the login is never sent to an address a browser chose. A camera on
another network (the home Wi-Fi) is listed, not connected: CERAVIS cameras join
the device's hotspot. The chosen stream is READ-ONLY: nothing on the camera is
reconfigured — the largest H.264 profile at or below CAMERA_PREFERRED_HEIGHT
feeds the live links, the tiles and the recorder; a bigger HEVC one, when there
is one, feeds the AI alone (onvif.client.recommend_streams).
"""

import ipaddress
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import cv2
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel

from common import hotspot, net
from common.rtsp import grab_one_frame, host_of
from config.settings import settings
from onvif.client import probe, with_credentials
from onvif.discovery import discover
from onvif.soap import OnvifError
from schemas.cameras import Camera


router = APIRouter(prefix="/api/v1/discovery", tags=["Discovery"])
logger = logging.getLogger("onvif")

_READY: dict[str, dict] = {}       # ip -> what saving needs (login included); device only
_LOCK = threading.Lock()
_READY_TTL_SECS = 15 * 60          # a scan's result is good for this long
_PREVIEW_MAX_PX = 960


class AddRequest(BaseModel):
    room_name: str


def device_login() -> tuple[str, str] | None:
    """The fleet's camera login (settings.camera_username / camera_password,
    from the install's secrets), or None when the device has none."""
    user, password = settings.camera_username.strip(), settings.camera_password
    return (user, password) if user and password else None


def _on_hotspot(ip: str) -> bool:
    try:
        return ipaddress.ip_address(ip) in ipaddress.ip_network(f"{hotspot.ADDRESS}/24",
                                                                 strict=False)
    except ValueError:
        return False


def _added_ips() -> set[str]:
    from api.camera_routes import camera_config
    return {host_of(url) for cam in camera_config.get_all()
            for url in (cam.onvif_xaddr or "", cam.rtsp_url or "") if host_of(url)}


def _viewable(reply: dict) -> dict | None:
    """The H.264 profile every viewer gets: the recommended one, else the largest."""
    h264 = [p for p in reply.get("profiles") or []
            if p.get("uri") and (p.get("codec") or p.get("encoding") or "").upper() == "H264"]
    if not h264:
        return None
    token = (reply.get("recommended") or {}).get("token")
    return next((p for p in h264 if p.get("token") == token),
                max(h264, key=lambda p: (p.get("width") or 0) * (p.get("height") or 0)))


def _connect(cam: dict, login: tuple[str, str]) -> dict:
    """Sign in to one camera with the device's login; on success keep what
    saving it needs (device only) and answer what the screen may show."""
    user, password = login
    try:
        reply = probe(cam["xaddr"], user, password,
                      preferred_height=settings.camera_preferred_height)
    except OnvifError as exc:
        text = str(exc).lower()
        unreachable = any(w in text for w in ("timed out", "timeout", "refused",
                                              "unreachable", "no route", "cannot reach"))
        logger.info("camera %s not connected: %s", cam.get("ip"), exc)
        return {"ready": False,
                "reason": "unreachable" if unreachable else "login refused"}
    view = _viewable(reply)
    if not view:
        return {"ready": False, "reason": "no H.264 stream"}
    ai = reply.get("ai") or {}
    wants_ai = bool(ai.get("uri") and ai.get("token") and ai.get("token") != view.get("token"))
    device = reply.get("device") or {}
    with _LOCK:
        _READY[cam["ip"]] = {
            "at": time.monotonic(), "xaddr": cam["xaddr"],
            "rtsp_url": with_credentials(view["uri"], user, password),
            "profile_token": view.get("token"),
            "ai_rtsp_url": with_credentials(ai["uri"], user, password) if wants_ai else "",
            "ai_profile_token": ai.get("token") if wants_ai else None,
            "ptz": bool(reply.get("ptz")), "login": login,
        }
    return {"ready": True, "reason": "",
            "model": " ".join(x for x in (device.get("manufacturer"), device.get("model")) if x),
            "ptz": bool(reply.get("ptz"))}


def _ready(ip: str) -> dict:
    with _LOCK:
        entry = _READY.get(ip)
    if not entry or time.monotonic() - entry["at"] > _READY_TTL_SECS:
        raise HTTPException(404, "Scan again: this camera is not connected.")
    return entry


@router.get("/scan")
def scan(deep: bool = False):
    """Find cameras (multicast WS-Discovery, a bounded subnet sweep when that is
    silent or on a deep scan) and connect every new one on the hotspot."""
    cameras = discover(timeout=settings.onvif_discovery_secs, deep=deep,
                       fallback=settings.onvif_unicast_fallback)
    login = device_login()
    added = _added_ips()
    with _LOCK:
        _READY.clear()
    todo = [c for c in cameras if login and _on_hotspot(c["ip"]) and c["ip"] not in added]
    with ThreadPoolExecutor(max_workers=max(1, min(8, len(todo)))) as pool:
        results = dict(zip((c["ip"] for c in todo), pool.map(lambda c: _connect(c, login), todo)))
    out = []
    for cam in cameras:
        ip = cam["ip"]
        row = {"ip": ip, "name": cam.get("name") or cam.get("hardware")
               or cam.get("manufacturer") or "Camera",
               "via": cam.get("via"), "added": ip in added,
               "on_hotspot": _on_hotspot(ip), "ready": False, "reason": "",
               "model": "", "ptz": False}
        if row["added"]:
            pass
        elif not row["on_hotspot"]:
            row["reason"] = "not on the camera hotspot"
        elif not login:
            row["reason"] = "this device has no camera login"
        else:
            row.update(results.get(ip) or {})
        out.append(row)
    return {"cameras": out, "login": login is not None,
            "subnets": [str(n) for n in net.local_ipv4_networks()], "deep": deep}


@router.get("/{ip}/preview.jpg")
def preview(ip: str):
    """One fresh still from a camera the last scan connected."""
    frame = grab_one_frame(_ready(ip)["rtsp_url"], timeout_secs=6.0)
    if frame is None:
        raise HTTPException(504, "The camera sent no picture.")
    h, w = frame.shape[:2]
    if max(h, w) > _PREVIEW_MAX_PX:
        k = _PREVIEW_MAX_PX / max(h, w)
        frame = cv2.resize(frame, (int(w * k), int(h * k)), interpolation=cv2.INTER_AREA)
    ok, jpg = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 80])
    if not ok:
        raise HTTPException(500, "The picture could not be encoded.")
    return Response(jpg.tobytes(), media_type="image/jpeg",
                    headers={"Cache-Control": "no-store"})


@router.post("/{ip}/add")
def add(ip: str, req: AddRequest, request: Request):
    """Save a connected camera in a room, with the device's login, and start it."""
    from api.camera_routes import create_camera
    entry = _ready(ip)
    room = req.room_name.strip()
    if not room:
        raise HTTPException(400, "Pick a room for this camera.")
    user, password = entry["login"]
    cam = Camera(room_name=room, rtsp_url=entry["rtsp_url"], is_enabled=True,
                 onvif_xaddr=entry["xaddr"], onvif_username=user, onvif_password=password,
                 onvif_profile_token=entry["profile_token"],
                 ai_rtsp_url=entry["ai_rtsp_url"], ai_profile_token=entry["ai_profile_token"],
                 ptz_supported=entry["ptz"])
    result = create_camera(cam, request)
    with _LOCK:
        _READY.pop(ip, None)
    return result
