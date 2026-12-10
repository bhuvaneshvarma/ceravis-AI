from __future__ import annotations

"""
WiFi-camera onboarding: find ONVIF cameras on the network (household LAN or
the Jetson's own hotspot) and interrogate one for its streams.

    GET  /api/v1/discovery/scan          -> cameras answering discovery
         ?deep=1  also sweeps the local subnet on the ONVIF ports (use when the
                  WiFi AP blocks multicast between clients — "AP isolation")
    POST /api/v1/discovery/probe         -> {xaddr, username, password} ->
         device info + every media profile with its own URI + the one we
         RECOMMEND consuming (largest H.264 at or below CAMERA_PREFERRED_HEIGHT)
         with the reason why. The wizard pre-selects it and the operator can
         override. READ-ONLY: nothing on the camera is reconfigured — we choose
         among the profiles it already offers, and that one choice feeds the AI,
         the live links, the /ui tiles and the recorder alike.

The scan response also reports the interfaces/subnets it searched and how each
camera was found ("multicast" vs "unicast"), so a silent network is diagnosable
instead of just "nothing found".
"""

import logging
from urllib.parse import urlparse, urlunparse

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from common import net
from config.settings import settings
from onvif.client import probe
from onvif.discovery import discover
from onvif.soap import OnvifError


router = APIRouter(prefix="/api/v1/discovery", tags=["Discovery"])
logger = logging.getLogger("onvif")


class ProbeRequest(BaseModel):
    xaddr: str
    username: str = ""
    password: str = ""


def device_login() -> tuple[str, str] | None:
    """The fleet's camera login (settings.camera_username / camera_password,
    from the install's secrets), or None when the device has none."""
    user, password = settings.camera_username.strip(), settings.camera_password
    return (user, password) if user and password else None


def _is_tapo(cam: dict) -> bool:
    text = " ".join(str(cam.get(k) or "") for k in ("name", "hardware", "manufacturer")).lower()
    return "tapo" in text or "tp-link" in text or "tplink" in text


def _without_login(uri: str) -> str:
    """An RTSP URI with its user:password taken out (the browser never sees the
    device's camera login; create_camera puts it back)."""
    if not uri or "@" not in uri:
        return uri
    p = urlparse(uri)
    host = (p.hostname or "") + (f":{p.port}" if p.port else "")
    return urlunparse(p._replace(netloc=host))


def _strip_logins(node):
    if isinstance(node, dict):
        return {k: (_without_login(v) if k == "uri" and isinstance(v, str) else _strip_logins(v))
                for k, v in node.items()}
    if isinstance(node, list):
        return [_strip_logins(v) for v in node]
    return node


@router.get("/scan")
def scan(deep: bool = False):
    """Find ONVIF cameras. Multicast WS-Discovery first; falls back to a bounded
    subnet sweep when multicast is silent (or always, on a deep scan)."""
    cameras = discover(
        timeout=settings.onvif_discovery_secs,
        deep=deep,
        fallback=settings.onvif_unicast_fallback,
    )
    # "auto": a Tapo camera the device signs in to with its own camera login —
    # the setup screen asks only for its room.
    own = device_login() is not None
    for cam in cameras:
        cam["auto"] = own and _is_tapo(cam)
    return {
        "cameras": cameras,
        "interfaces": net.local_ipv4s(),
        "subnets": [str(n) for n in net.local_ipv4_networks()],
        "deep": deep,
    }


@router.post("/probe")
def probe_camera(req: ProbeRequest):
    """Full interrogation of one discovered camera (proves the credentials).
    No username / password given and the device has its own camera login: that
    login, and the reply's URIs come without it (device_login: true)."""
    login = None if (req.username or req.password) else device_login()
    user, password = login or (req.username, req.password)
    try:
        result = probe(req.xaddr, user, password,
                       preferred_height=settings.camera_preferred_height)
    except OnvifError as exc:
        raise HTTPException(400, str(exc))
    if login:
        result = _strip_logins(result)
        result["device_login"] = True
    return result
