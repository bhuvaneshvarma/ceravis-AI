from __future__ import annotations

import logging
import re
import shutil
import threading
import time
from urllib.parse import quote

import requests

from common.rtsp import normalize_rtsp_url, observe_stream
from config.settings import resolve_path, settings


logger = logging.getLogger("media")

_TIMEOUT = 3.0


class MediaMTXError(Exception):
    pass


def path_name(camera_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9_\-]+", "-", (camera_id or "").strip()) or "cam"


def edge_prefix() -> str:
    from config.account_config import effective_edge_id
    eid = effective_edge_id()
    return f"{eid}/" if eid else ""


def stream_path(camera_id: str) -> str:
    return f"{edge_prefix()}{path_name(camera_id)}"


_FFMPEG_OK: bool | None = None


def ffmpeg_available() -> bool:
    global _FFMPEG_OK
    if _FFMPEG_OK is None:
        _FFMPEG_OK = shutil.which(settings.ffmpeg_binary) is not None
        if not _FFMPEG_OK:
            logger.warning(
                "ffmpeg not found ('%s') — recordings fall back to VIDEO-ONLY "
                "(no AAC audio). Install ffmpeg on the device.",
                settings.ffmpeg_binary)
    return _FFMPEG_OK


def audio_transcode_active() -> bool:
    return bool(settings.record_audio) and ffmpeg_available()


def aac_republish_cmd(src_path: str, out_path: str) -> str:
    port = settings.mediamtx_rtsp_port
    return (f"{settings.ffmpeg_binary} -hide_banner -loglevel error "
            f"-rtsp_transport tcp -i rtsp://127.0.0.1:{port}/{src_path} "
            f"-map 0:v:0 -map 0:a:0? -c:v copy "
            f"-c:a aac -ar 16000 -ac 1 -b:a 32k "
            f"-f rtsp -rtsp_transport tcp rtsp://127.0.0.1:{port}/{out_path}")


def ai_path_name(camera) -> str:
    if getattr(camera, "ai_rtsp_url", ""):
        return f"{path_name(camera.camera_id)}-ai"
    return stream_path(camera.camera_id)


def ai_local_rtsp_url(camera) -> str:
    return f"rtsp://127.0.0.1:{settings.mediamtx_rtsp_port}/{ai_path_name(camera)}"


def record_source_name(camera) -> str:
    return stream_path(camera.camera_id)


def record_path_name(camera) -> str:
    if audio_transcode_active():
        return f"{path_name(camera.camera_id)}-aac"
    return record_source_name(camera)


def recorded_path_names(camera) -> set[str]:
    return {record_path_name(camera), record_source_name(camera)}


def local_rtsp_url(camera_id: str) -> str:
    return f"rtsp://127.0.0.1:{settings.mediamtx_rtsp_port}/{stream_path(camera_id)}"


def tls_enabled() -> bool:
    if settings.device_stream_base.strip():
        return False
    cert_dir = resolve_path(settings.mediamtx_cert_dir)
    return (cert_dir / "server.crt").is_file() and (cert_dir / "server.key").is_file()


def stream_base(host: str) -> str:
    override = settings.device_stream_base.strip()
    if override:
        return (override.rstrip("/")
                .replace("wss://", "https://").replace("ws://", "http://"))
    host = (host or "localhost").rsplit(":", 1)[0]
    return f"{'https' if tls_enabled() else 'http'}://{host}"


def webrtc_url(camera_id: str, public_base: str) -> str:
    base = public_base.rstrip("/")
    path = stream_path(camera_id)
    if settings.device_stream_base.strip():
        return f"{base}/{path}"
    scheme, _, host = base.partition("://")
    scheme = scheme or "http"
    host = (host or base).rsplit(":", 1)[0]
    return f"{scheme}://{host}:{settings.mediamtx_webrtc_port}/{path}"


def _api(path: str) -> str:
    return f"http://127.0.0.1:{settings.mediamtx_api_port}/v3{path}"


def _enc(name: str) -> str:
    return quote(name, safe="")


def is_up() -> bool:
    try:
        return requests.get(_api("/config/global/get"), timeout=1.0).ok
    except requests.RequestException:
        return False


def _path_config(source_url: str) -> dict:
    return {
        "source": normalize_rtsp_url(source_url),
        "sourceOnDemand": False,
        "record": False,
        "rtspTransport": "tcp",
    }


def _sync_path_config(name: str, cfg: dict, desc: str = "") -> None:
    try:
        r = requests.post(_api(f"/config/paths/add/{_enc(name)}"), json=cfg,
                          timeout=_TIMEOUT)
        if r.status_code == 400 and "already" in r.text.lower():
            r = requests.patch(_api(f"/config/paths/patch/{_enc(name)}"), json=cfg,
                               timeout=_TIMEOUT)
        if not r.ok:
            raise MediaMTXError(f"sync path {name}: HTTP {r.status_code} {r.text[:200]}")
    except requests.RequestException as exc:
        raise MediaMTXError(f"sync path {name}: {exc}") from exc
    logger.info("MediaMTX path synced: %s %s", name, desc)


def _sync_named_path(name: str, source_url: str) -> None:
    _sync_path_config(name, _path_config(source_url), f"<- {source_url}")


def _aac_path_config(src_path: str, out_path: str) -> dict:
    return {
        "runOnInit": aac_republish_cmd(src_path, out_path),
        "runOnInitRestart": True,
        "record": False,
    }


def _remove_named_path(name: str) -> None:
    try:
        r = requests.delete(_api(f"/config/paths/delete/{_enc(name)}"), timeout=_TIMEOUT)
        if not r.ok and r.status_code != 404:
            raise MediaMTXError(f"remove path {name}: HTTP {r.status_code}")
    except requests.RequestException as exc:
        raise MediaMTXError(f"remove path {name}: {exc}") from exc
    logger.info("MediaMTX path removed: %s", name)


_LEGACY_SUFFIXES = ("-rec", "-rec-aac")


def _drop_quietly(name: str) -> None:
    try:
        _remove_named_path(name)
    except MediaMTXError:
        pass


def sync_camera(camera) -> None:
    _sync_named_path(stream_path(camera.camera_id), camera.rtsp_url)

    base = path_name(camera.camera_id)
    ai_url = getattr(camera, "ai_rtsp_url", "")
    if ai_url:
        _sync_named_path(f"{base}-ai", ai_url)
    else:
        _drop_quietly(f"{base}-ai")

    if audio_transcode_active():
        aac = record_path_name(camera)
        _sync_path_config(aac, _aac_path_config(record_source_name(camera), aac),
                          "(AAC republish)")
    else:
        _drop_quietly(f"{base}-aac")
    for suffix in _LEGACY_SUFFIXES:
        _drop_quietly(f"{base}{suffix}")


def remove_camera(camera_id: str) -> None:
    _remove_named_path(stream_path(camera_id))
    base = path_name(camera_id)
    for suffix in ("-aac", "-ai") + _LEGACY_SUFFIXES:
        _drop_quietly(f"{base}{suffix}")


def sync_live_path(camera) -> None:
    _sync_named_path(stream_path(camera.camera_id), camera.rtsp_url)


def remove_live_path(camera_id: str) -> None:
    _remove_named_path(stream_path(camera_id))


def set_record(path: str, on: bool) -> None:
    try:
        r = requests.patch(_api(f"/config/paths/patch/{_enc(path)}"),
                           json={"record": bool(on)}, timeout=_TIMEOUT)
        if not r.ok:
            raise MediaMTXError(f"record {path}: HTTP {r.status_code} {r.text[:200]}")
    except requests.RequestException as exc:
        raise MediaMTXError(f"record {path}: {exc}") from exc


def _get_path(name: str) -> dict | None:
    try:
        r = requests.get(_api(f"/paths/get/{_enc(name)}"), timeout=_TIMEOUT)
        return r.json() if r.ok else None
    except (requests.RequestException, ValueError):
        return None


def path_info(camera_id: str) -> dict | None:
    return _get_path(stream_path(camera_id))


def webrtc_sessions() -> dict[str, dict] | None:
    try:
        r = requests.get(_api("/webrtcsessions/list?itemsPerPage=1000"), timeout=_TIMEOUT)
        items = r.json().get("items") if r.ok else None
    except (requests.RequestException, ValueError, AttributeError):
        return None
    return None if items is None else {str(i.get("id")): i for i in items if isinstance(i, dict)}


def source_state(name: str) -> tuple[bool, str | None]:
    info = _get_path(name)
    if not info or not info.get("ready"):
        return False, None
    return True, _video_codec(info)


_WIRE_CACHE: dict[str, tuple[float, dict | None]] = {}
_WIRE_TTL = 60.0
_WIRE_LOCK = threading.Lock()
_WIRE_INFLIGHT: set[str] = set()

_VIDEO_CODECS = {"h264": "h264", "avc": "h264", "h265": "h265", "hevc": "h265",
                 "av1": "av1", "vp8": "vp8", "vp9": "vp9"}


def _codec_from_api(camera_id: str) -> str | None:
    return _video_codec(path_info(camera_id))


def _video_codec(info: dict | None) -> str | None:
    for track in (info or {}).get("tracks", []):
        if isinstance(track, dict):
            label = str(track.get("codec") or track.get("type") or "")
        else:
            label = str(track)
        hit = _VIDEO_CODECS.get(label.strip().lower().replace("-", "").replace(".", ""))
        if hit:
            return hit
    return None


def _probe_wire(camera_id: str) -> dict | None:
    seen = observe_stream(local_rtsp_url(camera_id), timeout_secs=6.0)
    if seen and seen.get("codec"):
        seen["codec"] = _VIDEO_CODECS.get(seen["codec"], seen["codec"])
    elif seen is None:
        label = _codec_from_api(camera_id)
        seen = {"codec": label} if label else None
    with _WIRE_LOCK:
        _WIRE_CACHE[camera_id] = (time.monotonic(), seen)
        _WIRE_INFLIGHT.discard(camera_id)
    return seen


def _wire_info(camera_id: str, blocking: bool) -> dict | None:
    now = time.monotonic()
    hit = _WIRE_CACHE.get(camera_id)
    if hit and (now - hit[0]) < _WIRE_TTL:
        return hit[1]
    if blocking:
        return _probe_wire(camera_id)
    with _WIRE_LOCK:
        if camera_id in _WIRE_INFLIGHT:
            return hit[1] if hit else None
        _WIRE_INFLIGHT.add(camera_id)
    threading.Thread(target=_probe_wire, args=(camera_id,), daemon=True,
                     name=f"wire-probe-{camera_id}").start()
    return hit[1] if hit else None


def path_codec(camera_id: str) -> str | None:
    return (_wire_info(camera_id, blocking=True) or {}).get("codec")


def record_source_codec(camera) -> str | None:
    src = record_source_name(camera)
    if src == stream_path(camera.camera_id):
        return path_codec(camera.camera_id)
    return source_state(src)[1]


def path_stream_info(camera_id: str) -> dict | None:
    return _wire_info(camera_id, blocking=False)
