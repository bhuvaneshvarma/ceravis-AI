from __future__ import annotations

import base64
import hashlib
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response

from api.control_auth import (ACCESS_NOTE, FLEET_EDGE_KEY, authorize, effective_edge_id,
                              refusal_logged, signed_reply)
from common import clock
from config.settings import settings
from config.camera_config import CameraConfig
from recording import index as recording_index
from recording.playback_sessions import hide_key, sessions
from recording import snapshot as recording_snapshot
from recording.snapshot import SnapshotError
from livestream.mediamtx_client import record_path_name


router = APIRouter(prefix="/api/v1/recordings", tags=["Recordings"])


def _controller(request: Request):
    rc = getattr(request.app.state, "recording_controller", None)
    if rc is None:
        raise HTTPException(503, "recording not available (MediaMTX not running)")
    return rc


def _resolve_camera(camera: str):
    cfg = CameraConfig()
    cam = cfg.get_by_id(camera) or cfg.get_by_label(camera)
    if cam is None:
        raise HTTPException(404, f"no camera for '{camera}'")
    return cam


@router.get("/state")
def recording_state(request: Request):
    rc = getattr(request.app.state, "recording_controller", None)
    if rc is None:
        return {"available": False, "enabled": False, "recording": []}
    return {"available": True, "enabled": rc.is_enabled(),
            "recording": rc.recording_now()}


@router.get("/status")
def recording_status(request: Request, edge_id: str | None = None):
    authorize(request.scope, "status", edge_id)
    return {"cameras": _controller(request).status()}


@router.post("/toggle")
def recording_toggle(request: Request):
    rc = _controller(request)
    return {"enabled": rc.set_enabled(not rc.is_enabled())}


def _window() -> tuple[datetime, datetime]:
    now = clock.now()
    return now, now - timedelta(hours=settings.record_retention_hours)


def _camera_timeline(cam, window_start: datetime) -> dict:
    try:
        segs = []
        for start, end in recording_index.ranges(record_path_name(cam)):
            if end <= window_start:
                continue
            start = max(start, window_start)
            segs.append({"start": start.isoformat(), "end": end.isoformat(),
                         "seconds": round((end - start).total_seconds(), 1)})
    except OSError as exc:
        return {"camera_id": cam.camera_id, "label": cam.camera_name,
                "recorded_seconds": 0.0, "segments": [], "error": str(exc)}
    return {"camera_id": cam.camera_id, "label": cam.camera_name,
            "recorded_seconds": round(sum(s["seconds"] for s in segs), 1),
            "segments": segs}


@router.get("/timeline")
def recording_timeline_all(request: Request, edge_id: str | None = None):
    authorize(request.scope, "timeline", edge_id, once=True)
    now, window_start = _window()
    cameras = [_camera_timeline(cam, window_start)
               for cam in sorted(CameraConfig().get_all(),
                                 key=lambda c: c.camera_id)]
    return {
        "now": now.isoformat(),
        "window_start": window_start.isoformat(),
        "retention_hours": settings.record_retention_hours,
        "camera_count": len(cameras),
        "recorded_seconds": round(sum(c["recorded_seconds"] for c in cameras), 1),
        "cameras": cameras,
    }


@router.get("/{camera}/timeline")
def recording_timeline(camera: str, request: Request, edge_id: str | None = None):
    authorize(request.scope, "timeline", edge_id, camera, once=True)
    cam = _resolve_camera(camera)
    now, window_start = _window()
    return {
        "now": now.isoformat(),
        "window_start": window_start.isoformat(),
        "retention_hours": settings.record_retention_hours,
        **_camera_timeline(cam, window_start),
    }


def _if_none_match(header: str | None, etag: str) -> bool:
    if not header:
        return False
    return any(t.strip().lstrip("W/").strip() == etag.strip('"')
               for t in header.replace('"', "").split(","))


def request_facts(request: Request, note: dict | None = None) -> dict:
    scope = request.scope
    path = hide_key(request.url.path)
    mine = effective_edge_id()
    if mine:
        path = path.replace(f"/{mine}", "")
    origin = "".join(ch for ch in (request.headers.get("origin") or "") if ch.isprintable())[:100]
    sent = request.query_params.get("edge_id")
    facts = {"method": request.method, "path": path,
             "via": "tunnel" if scope.get(FLEET_EDGE_KEY) else "home network or this device",
             "origin": origin or None,
             "query": sorted(k for k in request.query_params.keys()) or None,
             "edge_id": ("…" + sent[-6:]) if sent else None}
    if request.headers.get("range"):
        facts["range"] = request.headers.get("range")[:60]
    if note:
        facts["ticket_in"] = {"header": "Authorization: Bearer", "link": "?access_token="}.get(
            note.get("in"), "none sent")
        facts["ticket_says"] = note.get("token")
    return {k: v for k, v in facts.items() if v is not None}


@router.get("/{camera}/playback.m3u8")
def recording_playlist(camera: str, request: Request, edge_id: str | None = None,
                       ts: str | None = None):
    try:
        how = authorize(request.scope, "playback", edge_id, camera, once=True)
        note = request.scope.get(ACCESS_NOTE) or {}
        viewer = ((note.get("token") or {}).get("sub") if how == "token" else "console")
        try:
            cam = _resolve_camera(camera)
        except HTTPException as exc:
            exc.viewer = viewer
            raise
        window_start = clock.now() - timedelta(hours=settings.record_retention_hours)
        bandwidth = recording_index.peak_bandwidth(record_path_name(cam), window_start)
        if bandwidth is None:
            exc = HTTPException(404, "no footage recorded for this camera in the "
                                     "retention window yet")
            exc.viewer = viewer
            raise exc
    except HTTPException as exc:
        note = request.scope.get(ACCESS_NOTE) or {}
        refused = exc.status_code == 401
        sessions.refused(camera, (note.get("why") if refused else None) or str(exc.detail),
                         getattr(exc, "viewer", None),
                         request=request_facts(request, note),
                         response={"status": exc.status_code, "body": {"detail": exc.detail}},
                         event="refused" if refused else "failed")
        raise
    response = {"status": 200, "type": "application/vnd.apple.mpegurl",
                "body": f"pointer playlist: BANDWIDTH={bandwidth}, session/(key hidden)/playback.m3u8"}
    key = sessions.open(cam.camera_id, camera, viewer, how,
                        request=request_facts(request, note), response=response)
    body = ("#EXTM3U\n"
            "#EXT-X-VERSION:3\n"
            f"#EXT-X-STREAM-INF:BANDWIDTH={bandwidth}\n"
            f"session/{key}/playback.m3u8\n")
    return Response(content=body, media_type="application/vnd.apple.mpegurl",
                    headers={"Cache-Control": "no-store"})


PLAYBACK_CLOSED = "playback session not open"


def _open_session(camera: str, key: str, request: Request):
    try:
        cam = _resolve_camera(camera)
    except HTTPException:
        cam = None
    session = sessions.find(key, cam.camera_id) if cam else None
    if session is None:
        why = "no open playback session (ended, or never opened)"
        refusal_logged("playback", why, f"{request.method} {hide_key(request.url.path)}")
        sessions.refused(camera, why, stage="session", request=request_facts(request),
                         response={"status": 401, "body": {"detail": PLAYBACK_CLOSED}})
        raise HTTPException(401, PLAYBACK_CLOSED)
    return cam, session


@router.get("/{camera}/session/{key}/playback.m3u8")
def session_playlist(camera: str, key: str, request: Request):
    cam, session = _open_session(camera, key, request)
    sessions.read(session)
    window_start = clock.now() - timedelta(hours=settings.record_retention_hours)
    body = recording_index.playlist(record_path_name(cam), window_start)
    if not body:
        raise HTTPException(404, "no footage recorded for this camera in the "
                                 "retention window yet")
    etag = '"' + hashlib.sha1(body.encode("utf-8")).hexdigest()[:20] + '"'
    headers = {"ETag": etag, "Cache-Control": "no-cache"}
    if _if_none_match(request.headers.get("if-none-match"), etag):
        return Response(status_code=304, headers=headers)
    return Response(content=body, media_type="application/vnd.apple.mpegurl",
                    headers=headers)


@router.get("/{camera}/session/{key}/segment/{filename}")
def session_segment(camera: str, key: str, filename: str, request: Request):
    cam, session = _open_session(camera, key, request)
    path = recording_index.segment_file(record_path_name(cam), filename)
    if path is None:
        sessions.missed(session)
        raise HTTPException(404, "segment not found (expired or bad name)")
    try:
        sessions.served(session, path.stat().st_size)
    except OSError:
        pass
    return FileResponse(str(path), media_type="video/mp2t",
                        headers={"Cache-Control": "private, max-age=3600, immutable"})


def _parse_ts(ts: str) -> datetime:
    ts = (ts or "").strip()
    if not ts:
        raise HTTPException(400, "ts is empty")
    if ts.lstrip("+-").isdigit():
        n = int(ts)
        secs = n / 1000.0 if abs(n) >= 1_000_000_000_000 else float(n)
        return datetime.fromtimestamp(secs, tz=timezone.utc).astimezone()
    iso = ts[:-1] + "+00:00" if ts[-1] in "Zz" else ts
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError:
        raise HTTPException(
            400, "bad ts — send ISO-8601 like 2026-08-05T12:15:30+05:30 "
                 f"(a trailing Z or a Unix epoch is fine too): {ts!r}")
    return dt if dt.tzinfo else dt.astimezone()


@router.get("/{camera}/snapshot")
@signed_reply
def recording_snapshot_endpoint(camera: str, request: Request,
                                edge_id: str | None = None,
                                ts: str | None = None, quality: int = 80,
                                format: str = "base64"):
    authorize(request.scope, "snapshot", edge_id, camera, once=True)
    cam = _resolve_camera(camera)
    quality = max(1, min(100, int(quality)))

    want = _parse_ts(ts) if ts else None
    now = clock.now()
    live = want is None or want >= now - timedelta(seconds=settings.frame_stale_secs)

    def _live():
        return recording_snapshot.live_snapshot(
            cam, getattr(request.app.state, "camera_manager", None)
            and request.app.state.camera_manager.frame_buffer,
            mediamtx_active=getattr(request.app.state, "mediamtx_active", False),
            quality=quality)

    try:
        if live:
            snap = _live()
        else:
            try:
                snap = recording_snapshot.archive_snapshot(cam, want, quality=quality)
            except SnapshotError:
                if (now - want) > timedelta(seconds=2 * settings.record_segment_secs):
                    raise
                snap = _live()
                live = True
    except SnapshotError as exc:
        raise HTTPException(404 if not live else 503, str(exc))

    delta_ms = (None if want is None
                else round(abs((snap.time - want).total_seconds()) * 1000))

    if format.lower() == "jpeg":
        headers = {"X-Snapshot-Time": snap.time.isoformat(),
                   "X-Snapshot-Source": snap.source,
                   "Cache-Control": "no-store"}
        if want is not None:
            headers["X-Requested-Time"] = want.isoformat()
            headers["X-Snapshot-Delta-Ms"] = str(delta_ms)
        return Response(content=snap.jpeg, media_type="image/jpeg", headers=headers)

    b64 = base64.b64encode(snap.jpeg).decode("ascii")
    return JSONResponse({
        "cameraId": cam.camera_id,
        "label": cam.camera_name,
        "source": snap.source,
        "timestamp": snap.time.isoformat(),
        "requestedTimestamp": want.isoformat() if want is not None else None,
        "deltaMs": delta_ms,
        "format": "jpeg",
        "width": snap.width,
        "height": snap.height,
        "bytes": len(snap.jpeg),
        "image": f"data:image/jpeg;base64,{b64}",
    }, headers={"Cache-Control": "no-store"})
