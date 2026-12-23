from __future__ import annotations

import shutil
import socket
import time
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import APIRouter, Request

from api.auth import signed_in as browser_signed_in
from api.control_auth import FLEET_EDGE_KEY
from common import hotspot
from common.device_identity import identity
from common.net import home_ipv4s, wired_uplink
from config.account_config import signed_in
from config.settings import settings

router = APIRouter(prefix="/api/v1/setup", tags=["setup"])

_MIN_FREE_GB = 10.0
_internet: tuple[float, bool, float | None] = (0.0, False, None)


def commissioned() -> bool:
    return signed_in()


def _reachable() -> bool:
    global _internet
    if time.monotonic() - _internet[0] < 30:
        return _internet[1]
    u = urlsplit(settings.ceravis_api_base_url)
    ok, latency = False, None
    if u.hostname:
        t0 = time.perf_counter()
        try:
            with socket.create_connection((u.hostname, u.port or 443), timeout=2):
                ok, latency = True, round((time.perf_counter() - t0) * 1000, 1)
        except OSError:
            ok = False
    _internet = (time.monotonic(), ok, latency)
    return ok


def internet_latency_ms() -> float | None:
    _reachable()
    return _internet[2]


def internet_problem() -> str | None:
    if _reachable():
        return None
    host = urlsplit(settings.ceravis_api_base_url).hostname or "the app server"
    port = wired_uplink()
    if port.cable is False:
        return ("No internet: connect an Ethernet cable from the home router to this "
                "device. Its Wi-Fi runs the camera hotspot, so the internet comes by cable.")
    if port.cable and not port.ip:
        return ("Ethernet cable connected, but the router gave this device no address — "
                "plug the cable into a LAN port of the router (not WAN) and check the "
                "router hands out addresses (DHCP).")
    if port.cable:
        return (f"Connected to the router ({port.ip}), but {host} cannot be reached — "
                "check the router's own internet connection.")
    return f"{host} cannot be reached — check this device's internet connection."


def _check(cid: str, label: str, ok: bool | None, level: str, detail: str = "") -> dict:
    return {"id": cid, "label": label, "ok": ok, "level": level, "detail": detail}


def _checks(request: Request, hs_ssid: str, hs_on: bool) -> list[dict]:
    from integration.ceravis_api import api_key_problem, is_configured
    from integration.edge_provision import helper_installed
    from livestream.mediamtx_client import is_up
    from maintenance.reboot import clock_synchronized

    st = request.app.state
    engines = {"person detection": settings.detection_model_path,
               "pose": settings.pose_model_path}
    missing = [n for n, p in engines.items() if not Path(p).is_file()]
    free_gb = None
    try:
        free_gb = shutil.disk_usage(settings.data_dir).free / 1e9
    except OSError:
        pass
    key_problem = api_key_problem() if is_configured() else "app server not configured"
    no_internet = internet_problem()
    port = wired_uplink()
    mon = getattr(st, "system_monitor", None)
    heat = mon.problems() if mon is not None and hasattr(mon, "problems") else []

    checks = [
        _check("service", "CERAVIS service running", True, "required"),
        _check("models", "AI models built", not missing, "required",
               "missing: " + ", ".join(missing) if missing else ""),
        _check("media", "Video server (MediaMTX) running", is_up(), "required"),
        _check("pipeline", "Camera pipeline running",
               getattr(st, "camera_manager", None) is not None, "required"),
        _check("disk", "Enough free storage", free_gb is not None and free_gb >= _MIN_FREE_GB,
               "required", f"{free_gb:.0f} GB free" if free_gb is not None else ""),
        _check("internet", "Internet (Ethernet cable to the router)", no_internet is None,
               "required", no_internet or (f"{port.iface} {port.ip}" if port.ip else "")),
        _check("app_key", "App server key installed", key_problem is None, "required",
               key_problem or ""),
        _check("clock", "Clock synchronised", clock_synchronized(), "recommended"),
        _check("tunnel", "Remote access tunnel installed", helper_installed(),
               "recommended"),
        _check("hotspot", "Camera hotspot on", hs_on, "required", hs_ssid),
        _check("temperature", "Temperature and power normal", not heat, "recommended",
               "; ".join(heat)),
    ]
    return checks


@router.get("/state")
def setup_state(request: Request) -> dict:
    done = commissioned()
    if done and not browser_signed_in(request):
        return {"commissioned": True}
    ident = identity()
    hs_ssid = hotspot.configured_ssid()
    hs_on = hotspot.is_active() if hs_ssid else False
    checks = _checks(request, hs_ssid, hs_on)
    ready = all(c["ok"] for c in checks if c["level"] == "required")
    from serve import lan_url as base
    out = {
        "commissioned": done,
        "ready": ready,
        "device": {"name": ident.name, "code": ident.code, "source": ident.source,
                   "version": settings.app_version},
        "checks": checks,
        "access": {"lan": [base(ip) for ip in home_ipv4s((hotspot.ADDRESS,))],
                   "local_name": base(f"{ident.name}.local"),
                   "hotspot": base(hotspot.ADDRESS)},
        "hotspot": {"ssid": hs_ssid, "active": hs_on},
    }
    if not done and FLEET_EDGE_KEY not in request.scope:
        saved = hotspot.saved_credentials()
        if saved.get("ssid") and saved.get("ssid") == hs_ssid:
            out["hotspot"]["password"] = saved.get("password", "")
    return out
