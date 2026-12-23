from __future__ import annotations

import logging
from dataclasses import dataclass
from urllib.parse import quote, urlparse, urlunparse
from xml.etree import ElementTree

from common.rtsp import observe_stream
from onvif.soap import OnvifError, call


logger = logging.getLogger("onvif")

_MEDIA_NS = "http://www.onvif.org/ver10/media/wsdl"
_PTZ_NS = "http://www.onvif.org/ver20/ptz/wsdl"
_IMAGING_NS = "http://www.onvif.org/ver20/imaging/wsdl"
_SCHEMA_NS = "http://www.onvif.org/ver10/schema"


@dataclass
class Profile:
    token: str
    name: str
    encoding: str
    width: int
    height: int
    fps: float
    encoder_token: str
    has_ptz: bool
    observed_codec: str = ""
    observed_width: int = 0
    observed_height: int = 0

    @property
    def codec(self) -> str:
        raw = (self.observed_codec or self.encoding or "").upper()
        return "H265" if raw in ("HEVC", "H265") else raw


def with_credentials(rtsp_url: str, username: str, password: str) -> str:
    if not username:
        return rtsp_url
    p = urlparse(rtsp_url)
    host = p.hostname or ""
    if p.port:
        host += f":{p.port}"
    cred = f"{quote(username, safe='')}:{quote(password or '', safe='')}"
    return urlunparse(p._replace(netloc=f"{cred}@{host}"))


class OnvifCamera:
    def __init__(self, xaddr: str, username: str = "", password: str = "") -> None:
        self.xaddr = xaddr
        self.username = username
        self.password = password
        self._media_url: str | None = None
        self._ptz_url: str | None = None
        self._imaging_url: str | None = None
        self._ptz_advertised = False
        self._resolved = False

    def _call(self, url: str, body: str) -> ElementTree.Element:
        return call(url, body, self.username, self.password)

    def _services(self) -> None:
        if self._resolved:
            return
        self._resolved = True
        try:
            body = self._call(
                self.xaddr,
                '<GetServices xmlns="http://www.onvif.org/ver10/device/wsdl">'
                "<IncludeCapability>false</IncludeCapability></GetServices>")
            for svc in body.findall(".//Service"):
                ns = svc.findtext("Namespace") or ""
                url = svc.findtext("XAddr") or ""
                if not url:
                    continue
                if _MEDIA_NS in ns:
                    self._media_url = url
                elif _PTZ_NS in ns:
                    self._ptz_url = url
                    self._ptz_advertised = True
                elif _IMAGING_NS in ns:
                    self._imaging_url = url
        except OnvifError as exc:
            logger.info("GetServices failed (%s) — trying GetCapabilities", exc)
        if not (self._media_url and self._ptz_advertised):
            self._capabilities_fallback()
        self._media_url = self._media_url or self.xaddr
        self._ptz_url = self._ptz_url or self._media_url
        self._imaging_url = self._imaging_url or self._media_url

    def _capabilities_fallback(self) -> None:
        try:
            body = self._call(
                self.xaddr,
                '<GetCapabilities xmlns="http://www.onvif.org/ver10/device/wsdl">'
                "<Category>All</Category></GetCapabilities>")
        except OnvifError as exc:
            logger.info("GetCapabilities failed: %s", exc)
            return
        media = body.find(".//Media/XAddr")
        ptz = body.find(".//PTZ/XAddr")
        imaging = body.find(".//Imaging/XAddr")
        if imaging is not None and imaging.text and not self._imaging_url:
            self._imaging_url = imaging.text
        if media is not None and media.text and not self._media_url:
            self._media_url = media.text
        if ptz is not None and ptz.text:
            self._ptz_url = self._ptz_url or ptz.text
            self._ptz_advertised = True
        elif body.find(".//PTZ") is not None:
            self._ptz_advertised = True

    def has_ptz_service(self) -> bool:
        self._services()
        return self._ptz_advertised

    def device_info(self) -> dict:
        body = self._call(
            self.xaddr,
            '<GetDeviceInformation xmlns="http://www.onvif.org/ver10/device/wsdl"/>')
        return {
            "manufacturer": body.findtext(".//Manufacturer") or "",
            "model": body.findtext(".//Model") or "",
            "firmware": body.findtext(".//FirmwareVersion") or "",
            "serial": body.findtext(".//SerialNumber") or "",
            "hardware": body.findtext(".//HardwareId") or "",
        }

    def system_reboot(self) -> str:
        body = self._call(
            self.xaddr,
            '<SystemReboot xmlns="http://www.onvif.org/ver10/device/wsdl"/>')
        return body.findtext(".//Message") or ""

    def ir_cut_filter(self) -> str | None:
        self._services()
        body = self._call(self._media_url,
                          f'<GetVideoSources xmlns="{_MEDIA_NS}"/>')
        src = body.find(".//VideoSources")
        token = src.get("token") if src is not None else None
        if not token:
            return None
        try:
            body = self._call(
                self._imaging_url,
                f'<GetImagingSettings xmlns="{_IMAGING_NS}">'
                f"<VideoSourceToken>{token}</VideoSourceToken>"
                "</GetImagingSettings>")
        except OnvifError as exc:
            if str(exc).startswith("SOAP fault"):
                return None
            raise
        mode = (body.findtext(".//IrCutFilter") or "").strip().upper()
        return mode if mode in ("ON", "OFF", "AUTO") else None

    def profiles(self) -> list[Profile]:
        self._services()
        body = self._call(self._media_url,
                          f'<GetProfiles xmlns="{_MEDIA_NS}"/>')
        out: list[Profile] = []
        for p in body.findall(".//Profiles"):
            enc = p.find(".//VideoEncoderConfiguration")
            if enc is None:
                continue
            res = enc.find("Resolution")
            rate = enc.find("RateControl")
            out.append(Profile(
                token=p.get("token") or "",
                name=p.findtext("Name") or "",
                encoding=(enc.findtext("Encoding") or "").upper(),
                width=int((res.findtext("Width") if res is not None else 0) or 0),
                height=int((res.findtext("Height") if res is not None else 0) or 0),
                fps=float((rate.findtext("FrameRateLimit")
                           if rate is not None else 0) or 0),
                encoder_token=enc.get("token") or "",
                has_ptz=p.find(".//PTZConfiguration") is not None,
            ))
        return out

    def stream_uri(self, profile_token: str) -> str:
        self._services()
        body = self._call(self._media_url, f"""
<GetStreamUri xmlns="{_MEDIA_NS}">
  <StreamSetup>
    <Stream xmlns="{_SCHEMA_NS}">RTP-Unicast</Stream>
    <Transport xmlns="{_SCHEMA_NS}"><Protocol>RTSP</Protocol></Transport>
  </StreamSetup>
  <ProfileToken>{profile_token}</ProfileToken>
</GetStreamUri>""")
        uri = body.findtext(".//Uri") or ""
        if not uri:
            raise OnvifError("camera returned no stream URI")
        return with_credentials(uri, self.username, self.password)

    def ptz_move(self, profile_token: str,
                 pan: float = 0.0, tilt: float = 0.0, zoom: float = 0.0) -> None:
        self._services()
        if not self._ptz_url:
            raise OnvifError("camera reports no PTZ service")
        self._call(self._ptz_url, f"""
<ContinuousMove xmlns="{_PTZ_NS}">
  <ProfileToken>{profile_token}</ProfileToken>
  <Velocity>
    <PanTilt x="{pan}" y="{tilt}" xmlns="{_SCHEMA_NS}"/>
    <Zoom x="{zoom}" xmlns="{_SCHEMA_NS}"/>
  </Velocity>
</ContinuousMove>""")

    def ptz_stop(self, profile_token: str) -> None:
        self._services()
        if not self._ptz_url:
            raise OnvifError("camera reports no PTZ service")
        self._call(self._ptz_url, f"""
<Stop xmlns="{_PTZ_NS}">
  <ProfileToken>{profile_token}</ProfileToken>
  <PanTilt>true</PanTilt><Zoom>true</Zoom>
</Stop>""")

    def ptz_status(self, profile_token: str) -> tuple[float, float, float] | None:
        self._services()
        if not self._ptz_url:
            return None
        try:
            body = self._call(self._ptz_url,
                              f'<GetStatus xmlns="{_PTZ_NS}">'
                              f'<ProfileToken>{profile_token}</ProfileToken></GetStatus>')
        except OnvifError:
            return None
        pos = body.find(".//Position")
        if pos is None:
            return None
        pt, zoom_el = pos.find("PanTilt"), pos.find("Zoom")
        try:
            pan = float(pt.get("x")) if pt is not None else 0.0
            tilt = float(pt.get("y")) if pt is not None else 0.0
            zoom = float(zoom_el.get("x")) if zoom_el is not None else 0.0
        except (TypeError, ValueError):
            return None
        return (pan, tilt, zoom)

    def ptz_absolute_move(self, profile_token: str,
                          pan: float, tilt: float, zoom: float) -> None:
        self._services()
        if not self._ptz_url:
            raise OnvifError("camera reports no PTZ service")
        self._call(self._ptz_url, f"""
<AbsoluteMove xmlns="{_PTZ_NS}">
  <ProfileToken>{profile_token}</ProfileToken>
  <Position>
    <PanTilt x="{pan}" y="{tilt}" xmlns="{_SCHEMA_NS}"/>
    <Zoom x="{zoom}" xmlns="{_SCHEMA_NS}"/>
  </Position>
</AbsoluteMove>""")


def usable_profiles(profiles: list[Profile]) -> list[Profile]:
    return sorted((p for p in profiles if p.codec != "JPEG"),
                  key=lambda p: p.width * p.height, reverse=True)


def recommend_profile(profiles: list[Profile],
                      preferred_height: int = 1080) -> tuple[Profile | None, str]:
    candidates = usable_profiles(profiles)
    if not candidates:
        return None, "camera exposes no video profile"

    h264 = [p for p in candidates if p.codec == "H264"]
    if not h264:
        best = candidates[0]
        return best, (f"no H.264 profile — {best.codec or 'this codec'} cannot "
                      f"play in a browser, so live view and recordings will not work")

    best = min(h264, key=lambda p: (abs(p.height - preferred_height),
                                    -(p.width * p.height)))
    if best.height == preferred_height:
        note = "the target exactly"
    elif best.height > preferred_height:
        note = f"the closest to {preferred_height}p (nothing smaller is usable)"
    else:
        note = f"the closest to {preferred_height}p"
    return best, f"{best.width}x{best.height} H.264 — {note}"


def recommend_streams(profiles: list[Profile], view_height: int = 1080
                      ) -> tuple[Profile | None, Profile | None, str]:
    view, reason = recommend_profile(profiles, view_height)
    if view is None:
        return None, None, reason
    candidates = usable_profiles(profiles)
    ai = candidates[0] if candidates else None
    if ai is None or ai.token == view.token or             (ai.width * ai.height) <= (view.width * view.height):
        return view, None, f"{reason}; one stream serves the AI too"
    return view, ai, (f"{reason}; the AI additionally reads {ai.width}x{ai.height} "
                      f"{ai.codec} — unplayable in a browser but more reach for "
                      f"tracking, and NVDEC decodes it")


def probe(xaddr: str, username: str, password: str,
          preferred_height: int = 1440) -> dict:
    cam = OnvifCamera(xaddr, username, password)
    info = cam.device_info()
    profs = cam.profiles()
    if not profs:
        raise OnvifError("camera exposes no media profiles")

    profs.sort(key=lambda p: p.width * p.height, reverse=True)

    uris: dict[str, str] = {}
    for p in profs:
        try:
            uris[p.token] = cam.stream_uri(p.token)
        except OnvifError:
            uris[p.token] = ""

    for p in profs:
        if not uris[p.token] or (p.encoding or "").upper() == "JPEG":
            continue
        seen = observe_stream(uris[p.token])
        if not seen:
            continue
        p.observed_codec = seen["codec"]
        p.observed_width, p.observed_height = seen["width"], seen["height"]
        if p.codec != (p.encoding or "").upper():
            logger.warning("profile %s: camera claims %s but streams %s",
                           p.token, p.encoding or "?", p.codec)

    profiles_out = [{**vars(p), "uri": uris[p.token], "codec": p.codec}
                    for p in profs]

    view, ai, reason = recommend_streams(profs, preferred_height)
    by_token = {p["token"]: p for p in profiles_out}
    chosen = by_token.get(view.token) if view else None
    ai_out = by_token.get(ai.token) if ai else None

    ptz = cam.has_ptz_service() or any(p.has_ptz for p in profs)
    ptz_token = next((p.token for p in profs if p.has_ptz),
                     view.token if view else profs[0].token)

    return {
        "device": info,
        "profiles": profiles_out,
        "recommended": {
            "token": chosen["token"] if chosen else "",
            "uri": chosen["uri"] if chosen else "",
            "resolution": f"{view.width}x{view.height}" if view else "",
            "encoding": view.codec if view else "",
            "reason": reason,
            "preferred_height": preferred_height,
        },
        "ai": {
            "token": ai_out["token"] if ai_out else "",
            "uri": ai_out["uri"] if ai_out else "",
            "resolution": f"{ai.width}x{ai.height}" if ai else "",
            "encoding": ai.codec if ai else "",
        },
        "ptz": ptz,
        "ptz_token": ptz_token,
    }
