from __future__ import annotations

"""
Playback API for the person-triggered recordings.

The recordings ARE the playback segments. MediaMTX writes self-contained MPEG-TS
segments named with their own start time; recording.index reads that
directory and this API hands the frontend a playlist that points straight at
those files. Nothing is re-cut, re-encoded or duplicated for playback.

    GET /api/v1/recordings/timeline               -> where footage exists over the
                                                     retention window, for EVERY
                                                     camera in one call
    GET /api/v1/recordings/{camera}/timeline      -> the same, for ONE camera
    GET /api/v1/recordings/{camera}/playback.m3u8 -> opens a PLAYBACK SESSION
        ?access_token=<ticket>                       (a ticket, always, used
                                                     once) and answers a one-line
                                                     pointer to the session's
                                                     playlist:
    GET …/{camera}/session/{key}/playback.m3u8    -> ONE seekable HLS playlist
                                                     over the STORED segments;
                                                     stays open, so the player
                                                     keeps it current by itself
    GET …/{camera}/session/{key}/segment/{file}   -> one stored segment, as-is
    GET /api/v1/recordings/{camera}/snapshot      -> ONE still (base64 JSON, or
        ?ts=<ISO8601>&quality=&format=jpeg           ?format=jpeg) — live now, or
                                                     a frame-accurate still at a
                                                     past instant (photo twin of
                                                     the playlist)

Plus the per-camera recording state for the app server, and the monitor's
recording on/off switch:

    GET  /api/v1/recordings/status   -> per camera: recording now? since when?
    GET  /api/v1/recordings/state
    POST /api/v1/recordings/toggle

Each request carries this device's edgeId, verified against the provisioned one,
and an access token (api/control_auth.authorize) — like PTZ. The timeline, the
snapshot and playback take theirs always and use it once; the snapshot's
answer is signed (control_auth.signed_reply). A playback is many requests, so
its ticket opens a session whose key rides in the PATH of every later one
(recording.playback_sessions) — no link carries the edge_id or a token. The
{camera} slot accepts
EITHER the camera_id OR the same CameraName label PTZ takes (KITCHEN, LIVING_ROOM,
…) — one addressing rule everywhere. A timestamp is read exactly as sent; a naive
value is edge-local time (common.clock).
"""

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
    """camera_id first (exact), then the PTZ-style label (KITCHEN, …)."""
    cfg = CameraConfig()
    cam = cfg.get_by_id(camera) or cfg.get_by_label(camera)
    if cam is None:
        raise HTTPException(404, f"no camera for '{camera}'")
    return cam


# ---- recording on/off (monitor button) ------------------------------

@router.get("/state")
def recording_state(request: Request):
    """Runtime recording switch + which cameras are recording right now."""
    rc = getattr(request.app.state, "recording_controller", None)
    if rc is None:
        return {"available": False, "enabled": False, "recording": []}
    return {"available": True, "enabled": rc.is_enabled(),
            "recording": rc.recording_now()}


@router.get("/status")
def recording_status(request: Request, edge_id: str | None = None):
    """Per-camera recording state for the app server: which cameras are
    recording RIGHT NOW, and since when that has been true.

        GET /api/v1/recordings/status?edge_id=<id>
        -> { "cameras": [ {camera_id, recording: bool, since: ISO-8601|null} ] }

    `since` is when the CURRENT state began — the start of the open stretch when
    recording is true, the moment it stopped when false — on the same edge clock
    every other timestamp here uses, so it lines up with /timeline and the
    recordings/event push. It is null only for a camera that has not changed
    state since this device booted (we do not know, and a guessed timestamp is
    worse than none).

    EVERY configured camera is listed, so one call is the complete picture. This
    is the pull twin of the recordings/event push: the events say when it
    CHANGED, this says what is true NOW — the way to resync after an outage.

    503 while the recorder is not running (MediaMTX down): "unknown" is the
    honest answer, and better than reporting every camera as not recording.

    Its own action, `status`: it follows ACCESS_TOKENS (no footage in it) —
    playback's always-a-ticket rule is for the footage."""
    authorize(request.scope, "status", edge_id)
    return {"cameras": _controller(request).status()}


@router.post("/toggle")
def recording_toggle(request: Request):
    """Flip person-triggered recording on/off (persisted; OFF also stops any
    active recordings immediately — nothing is saved until turned back on)."""
    rc = _controller(request)
    return {"enabled": rc.set_enabled(not rc.is_enabled())}


# ---- timeline (availability for the scrub bar) ----------------------

def _window() -> tuple[datetime, datetime]:
    """(now, window_start) on the ONE edge clock every timestamp here shares —
    read once per request so every camera in a multi-camera answer is measured
    against the SAME instant."""
    now = clock.now()
    return now, now - timedelta(hours=settings.record_retention_hours)


def _camera_timeline(cam, window_start: datetime) -> dict:
    """One camera's availability block — the SAME computation behind both the
    all-cameras and the single-camera response, so the two can never drift.

    A stretch that began before the window is clipped to it, so `segments`
    describes exactly what is still on disk. A camera whose segment directory
    can't be read reports `error` rather than a silently empty timeline: on a
    multi-camera answer, one unreadable camera must not look like "nobody was
    home"."""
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
    """EVERY camera's availability in ONE call — no camera in the path.

    Same window, same segment shape and same auth as the per-camera form below;
    the app draws the whole review screen (one bar per camera) from a single
    request instead of one request per camera. Cameras with no footage are
    included with an empty `segments`, so this is also the complete "what can I
    review right now" answer.

    `label` on each entry is what you pass back as `cameraLabel` / `{camera}` to
    playback, snapshot and PTZ — one addressing rule everywhere."""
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
    """ONE camera's availability data for the scrub bar: which stretches of the
    last `retention_hours` actually have footage (i.e. someone was present) —
    read straight off the stored segments. The frontend draws a bar from
    window_start→now and shades these `segments`; a click on a shaded point
    becomes a seek in the already-loaded playlist. Re-fetch anytime to reflect
    the rolling window (oldest aged out, newest added).

    Drop the `{camera}` segment to get every camera in one response instead."""
    authorize(request.scope, "timeline", edge_id, camera, once=True)
    cam = _resolve_camera(camera)
    now, window_start = _window()
    return {
        "now": now.isoformat(),
        "window_start": window_start.isoformat(),
        "retention_hours": settings.record_retention_hours,
        **_camera_timeline(cam, window_start),
    }


# ---- HLS playback over the STORED segments --------------------------

def _if_none_match(header: str | None, etag: str) -> bool:
    """Whether the client already holds this exact playlist. Tolerant of the
    shapes proxies send: a list, and/or the weak `W/` prefix."""
    if not header:
        return False
    return any(t.strip().lstrip("W/").strip() == etag.strip('"')
               for t in header.replace('"', "").split(","))


def request_facts(request: Request, note: dict | None = None) -> dict:
    """A playback call as the device's own log keeps it (the monitor's
    "Playback viewers" card shows it): method, path — the session key hidden,
    no edge_id — where it came from, the caller's web origin, how a ticket came
    and what it asks for (act, cam, sub — read, not trusted; never the ticket),
    and whether an edge_id parameter was sent (its last 6 characters)."""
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
    """Opens a PLAYBACK SESSION and points the player to it.

    A playback ticket (act "playback", this camera, a minute, used ONCE) — or
    this device's own signed-in console — opens one session for one camera
    (recording.playback_sessions). The answer is a one-line HLS pointer
    ("multivariant") playlist:

        #EXTM3U
        #EXT-X-STREAM-INF:BANDWIDTH=<peak bits/s of the stored pieces>
        session/<key>/playback.m3u8

    Every HLS player (hls.js, AVPlayer, ExoPlayer, Safari) follows it by
    itself, and from then on the key is in the PATH of every request: the
    session's playlist, its re-reads and every piece. The ticket is used up
    here and travels no further; no link carries the edge_id.

    `ts` (RecordingPlaybackRequest) is the OPTIONAL alert/snapshot instant to
    jump to — the whole window is served regardless and the client seeks to it
    by date."""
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
    """The session a request's key names, for this camera; 401 otherwise (an
    unknown, ended or malformed key, another camera, an unknown camera — one
    answer for all, so a guess learns nothing). The key itself is never logged."""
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
    """The WHOLE retention window as ONE seekable HLS playlist: every recorded
    stretch of the last `record_retention_hours`, each tagged with its real
    wall-clock time (EXT-X-PROGRAM-DATE-TIME) and joined across the empty gaps
    (EXT-X-DISCONTINUITY). The client loads this ONCE and seeks to any instant
    by date — no per-moment request.

    It is a LIVE playlist and carries NO EXT-X-ENDLIST, ever. Every HLS player
    keeps re-fetching a playlist that has no ENDLIST, so the link STAYS CURRENT
    BY ITSELF: clips recorded minutes or hours after the app opened it appear in
    the player automatically, with no second call — and clips that age out of
    the retention window drop off the front (MEDIA-SEQUENCE /
    DISCONTINUITY-SEQUENCE tell the player exactly what was dropped). Each
    re-read keeps the session open.

    Those reloads are cheap: the body carries a strong ETag, so a poll that
    finds nothing new answers `304 Not Modified` with no body at all. Proxies
    must pass `If-None-Match` through and must NOT cache the response.

    Segment URIs are RELATIVE (`segment/<file>`, the HLS standard): the player
    resolves them against this playlist's own address, so they carry the
    session key in their path with nothing added — and no edge_id, no token."""
    cam, session = _open_session(camera, key, request)
    sessions.read(session)
    window_start = clock.now() - timedelta(hours=settings.record_retention_hours)
    body = recording_index.playlist(record_path_name(cam), window_start)
    if not body:
        raise HTTPException(404, "no footage recorded for this camera in the "
                                 "retention window yet")
    # The playlist changes only when a segment is added or ages out, but players
    # poll it every few seconds forever (that is what keeps it current). A strong
    # ETag turns every unchanged poll into an empty 304 — the difference between
    # a self-updating link and a permanent drip of manifest bytes down the tunnel.
    etag = '"' + hashlib.sha1(body.encode("utf-8")).hexdigest()[:20] + '"'
    headers = {"ETag": etag, "Cache-Control": "no-cache"}
    if _if_none_match(request.headers.get("if-none-match"), etag):
        return Response(status_code=304, headers=headers)
    return Response(content=body, media_type="application/vnd.apple.mpegurl",
                    headers=headers)


@router.get("/{camera}/session/{key}/segment/{filename}")
def session_segment(camera: str, key: str, filename: str, request: Request):
    """One recorded segment, served straight from disk exactly as recorded — to
    an open playback session of this camera only."""
    cam, session = _open_session(camera, key, request)
    path = recording_index.segment_file(record_path_name(cam), filename)
    if path is None:
        sessions.missed(session)
        raise HTTPException(404, "segment not found (expired or bad name)")
    try:
        sessions.served(session, path.stat().st_size)
    except OSError:
        pass
    # A recorded segment never changes — its name IS its start instant — so let
    # the viewer's OWN browser keep it while the tab is open. Scrubbing back over
    # footage already watched then costs nothing on the tunnel. `private` keeps it
    # out of any shared proxy cache: this is somebody's home footage.
    return FileResponse(str(path), media_type="video/mp2t",
                        headers={"Cache-Control": "private, max-age=3600, immutable"})


# ---- still-frame snapshot (the photo twin of playback) --------------

def _parse_ts(ts: str) -> datetime:
    """Parse the requested instant, tolerant of the shapes a mobile client
    actually sends. Returns an aware datetime.

    Accepts:
      • ISO-8601 with an offset      2026-08-05T12:15:30+05:30
      • ISO-8601 with a 'Z' (UTC)    2026-08-05T12:15:30Z   (pre-3.11
                                     fromisoformat rejects 'Z' — normalized here)
      • ISO-8601 naive (no offset)   2026-08-05T12:15:30   -> read as edge-local
      • Unix epoch seconds or millis 1754397330 / 1754397330000
    A naive value is edge-local (common.clock) — the same rule the playlist uses,
    so a bare wall-clock read off the timeline lands on the frame it means."""
    ts = (ts or "").strip()
    if not ts:
        raise HTTPException(400, "ts is empty")
    # Unix epoch (seconds or milliseconds).
    if ts.lstrip("+-").isdigit():
        n = int(ts)
        secs = n / 1000.0 if abs(n) >= 1_000_000_000_000 else float(n)
        return datetime.fromtimestamp(secs, tz=timezone.utc).astimezone()
    # ISO-8601. Normalize a trailing Z (and a space used instead of 'T').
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
    """A single still of one camera, for the mobile / cloud live view that can't
    grab a frame from its WebRTC player.

        GET /api/v1/recordings/{camera}/snapshot?edge_id=<id>          -> now
        GET /api/v1/recordings/{camera}/snapshot?edge_id=<id>&ts=<ISO> -> that instant

    No `ts` (or a `ts` at ~now): the freshest LIVE frame — buffered when fresh
    (instant), else a one-shot grab off the backbone. A past `ts`: a frame-
    accurate still decoded from the recorded segment covering it — the returned
    `timestamp` IS the requested one (exact match within the retention window);
    where the file's video stops short of that instant, the nearest real frame
    (at most 2 s away) with its own `timestamp` and `deltaMs`. 404 "no footage
    recorded at that instant" where nothing was recorded, "no picture recorded
    at that instant" where no frame lies near it — fixed sentences, never
    ffmpeg's.

    `format` (default "base64") -> a JSON body with the image inline as a
    data-URI (what the mobile app consumes); `format=jpeg` -> the raw JPEG bytes
    with the same facts in X-Snapshot-* headers (lighter, for <img>/players).
    Either way the instant the frame represents is on the SAME device clock the
    camera OSD is disciplined to, so the reported time matches the pixels.

    Addressing (camera_id OR the PTZ-style label) is identical to playback and
    PTZ. Auth: the edgeId match and a `snapshot` token for this camera — now or
    an earlier instant — always, used once; the answer is signed
    (control_auth.signed_reply)."""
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
                # A very RECENT instant may have no FINALIZED segment yet (its
                # covering segment is still being written), so a just-fired event
                # would 404. Within that window fall back to the freshest live
                # frame so the app still gets a picture; an OLDER instant with no
                # footage stays a real 404 (nobody present / past retention).
                if (now - want) > timedelta(seconds=2 * settings.record_segment_secs):
                    raise
                snap = _live()
                live = True                    # headers + error-mapping now reflect live
    except SnapshotError as exc:
        # No footage at a past instant is a genuine 404; a live-capture failure
        # (camera unreachable right now) is a 503 the caller can retry.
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

    # Default: JSON with the image as a base64 data-URI. `timestamp` is the
    # instant the frame represents; for a past `ts` it equals `requestedTimestamp`
    # (deltaMs 0), or — in a hole in the file's video — the nearest frame's
    # instant, deltaMs saying how far.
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
