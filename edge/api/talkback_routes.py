from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid

from fastapi import (APIRouter, Body, HTTPException, Query, Request, WebSocket,
                     WebSocketDisconnect)

from api.control_auth import ACCESS_NOTE, TOKEN_REFUSED, TOKEN_REQUIRED, authorize, field
from config.settings import settings
from talkback import audit, credentials, guard
from talkback.lines import lines
from talkback.mpegts import FRAME_BYTES, SAMPLE_RATE
from talkback.protocol import TalkbackError
from talkback.sessions import IDLE_CLOSE_SECS, Talker, hub, is_speech

logger = logging.getLogger("talkback.api")

router = APIRouter(prefix="/api/v1/talkback", tags=["Talkback"])

WS_UNAUTHORIZED = 4401
WS_BUSY = 4409
WS_COOLDOWN = 4429
WS_FAILED = 4500
WS_UNAVAILABLE = 4503

_REASON_BYTES = 120
_MAX_CHUNK_BYTES = FRAME_BYTES * 50
_MAX_TEXT_BYTES = 2048


def _reason(code: str, message: str) -> str:
    raw = f"{code}: {message}".encode("utf-8")[:_REASON_BYTES]
    return raw.decode("utf-8", "ignore")


def _http(exc: TalkbackError) -> HTTPException:
    status = {
        "no_camera": 404,
        "no_credential": 428,
        "unauthorized": 424,
        "cooldown": 429,
        "unreachable": 502,
        "refused": 502,
        "protocol": 502,
        "timeout": 504,
    }.get(exc.code, 500)
    headers = {"Retry-After": "900"} if exc.code == "cooldown" else None
    return HTTPException(status, detail={"code": exc.code, "message": str(exc)},
                         headers=headers)


def _require_enabled() -> None:
    if not settings.talkback_enabled:
        raise HTTPException(
            503, detail={"code": "disabled",
                         "message": "Talk-back is switched off on this device "
                                    "(TALKBACK_ENABLED)."})


def _camera_rows() -> list[dict]:
    return [{**c, "busy": hub.busy(c["camera_id"]),
             "floor": hub.floor(c["camera_id"]),
             "readiness": lines.readiness(c["camera_id"])}
            for c in hub.cameras()]


@router.get("")
@router.get("/")
@router.get("/cameras")
def list_cameras(request: Request, edge_id: str | None = Query(None)) -> dict:
    authorize(request.scope, "talk", edge_id)
    return {
        "enabled": settings.talkback_enabled,
        "home_configured": credentials.home_configured(),
        "cameras": _camera_rows(),
    }


@router.get("/log")
def talk_log(request: Request, edge_id: str | None = Query(None),
             camera: str | None = Query(None), event: str = Query("talk,refused"),
             limit: int = Query(100, ge=1, le=1000)) -> dict:
    authorize(request.scope, "talk-setup", edge_id)
    kinds = None if event.strip() == "all" else {e.strip() for e in event.split(",") if e.strip()}
    return {"entries": audit.recent(hub.canonical(camera) if camera else None, limit, kinds)}


@router.get("/health")
def health(request: Request, edge_id: str | None = Query(None)) -> dict:
    authorize(request.scope, "talk", edge_id)
    return {
        "enabled": settings.talkback_enabled,
        "home_configured": credentials.home_configured(),
        "settings": {
            "line_always": settings.talkback_line_always,
            "line_keepalive_secs": settings.talkback_line_keepalive_secs,
            "floor_hold_secs": settings.talkback_floor_hold_secs,
            "codec": "alaw", "sample_rate": SAMPLE_RATE, "frame_bytes": FRAME_BYTES,
        },
        "lines": lines.health(),
        **hub.status(),
        "guard": guard.snapshot(),
    }


_CHECK_WAIT_SECS = 30.0


async def _verdicts() -> dict:
    try:
        return await asyncio.wait_for(lines.check_now(), _CHECK_WAIT_SECS)
    except asyncio.TimeoutError:
        return lines.all()


def _summary(verdicts: dict) -> dict:
    states = [v.get("state") for v in verdicts.values()]
    return {"ready": states.count("ready"), "total": len(states),
            "all_ready": bool(states) and all(s == "ready" for s in states)}


@router.post("/check")
async def check_all(request: Request, body: dict = Body(default={})) -> dict:
    _require_enabled()
    authorize(request.scope, "talk-setup", field(body, "edgeId", "edge_id"))
    verdicts = await _verdicts()
    return {"cameras": verdicts, **_summary(verdicts)}


@router.post("/{camera_id}/test")
async def test_camera(camera_id: str, request: Request,
                      body: dict = Body(default={})) -> dict:
    _require_enabled()
    authorize(request.scope, "talk-setup", field(body, "edgeId", "edge_id"), camera_id)
    force = str(field(body, "force", default="")).lower() in ("1", "true", "yes")
    try:
        return await lines.test(hub.canonical(camera_id), force=force)
    except TalkbackError as exc:
        raise _http(exc)


def _identity(value: str | None, limit: int) -> str:
    return "".join(ch for ch in (value or "") if ch.isprintable())[:limit].strip()


@router.websocket("/{camera_id}/stream")
async def talk_stream(websocket: WebSocket, camera_id: str) -> None:
    q = websocket.query_params
    edge_id = q.get("edge_id") or q.get("edgeId")
    client_id = _identity(q.get("client_id") or q.get("clientId"), 64) \
        or "srv-" + uuid.uuid4().hex[:12]
    forwarded = (websocket.headers.get("x-forwarded-for") or "").split(",")[0].strip()
    holder = forwarded or (websocket.client.host if websocket.client else "unknown")
    name = _identity(q.get("name") or q.get("userName"), 40)
    user_id = _identity(q.get("user_id") or q.get("userId"), 64)

    await websocket.accept()
    log = audit.Session(hub.canonical(camera_id), dict(q), holder=holder,
                        user_agent=websocket.headers.get("user-agent", ""),
                        name=name, user_id=user_id, client_id=client_id,
                        origin=websocket.headers.get("origin", ""))
    try:
        await _talk(websocket, log, camera_id, edge_id, client_id, name, user_id, holder)
    finally:
        log.finish()


async def _talk(websocket: WebSocket, log: audit.Session, camera_id: str,
                edge_id: str | None, client_id: str, name: str, user_id: str,
                holder: str) -> None:
    if not settings.talkback_enabled:
        return await _refuse(websocket, "disabled",
                             "Talk-back is switched off on this device.", log)
    try:
        try:
            authorize(websocket.scope, "talk", edge_id, camera_id, once=True)
        finally:
            log.access(websocket.scope.get(ACCESS_NOTE))
    except HTTPException as exc:
        if exc.detail == TOKEN_REQUIRED:
            return await _refuse(websocket, "token",
                                 "Talk-back needs an access token: send a talk token as "
                                 "?access_token= (or Authorization: Bearer).", log)
        if exc.detail == TOKEN_REFUSED:
            return await _refuse(websocket, "token",
                                 "This device did not accept the access token (expired, "
                                 "used already, or for another device or camera).", log)
        return await _refuse(websocket, "edge_id",
                             "This device did not accept the request (edge_id "
                             "missing or for another device).", log)

    async def close(code: int, reason: str) -> None:
        log.closed(code, "edge", reason)
        try:
            await websocket.close(code=code, reason=reason)
        except Exception:
            pass

    talker = Talker(
        camera_id=hub.canonical(camera_id), client_id=client_id, name=name,
        user_id=user_id, holder=holder,
        end=lambda code, message: _refuse(websocket, code, message, log), close=close)
    refusal = await hub.open(talker)
    if refusal is not None:
        return await _refuse(websocket, refusal["code"], refusal["message"], log)
    logger.info("talk %s open for %s (%s)", talker.camera_id, name or holder, client_id)
    last_stats = 0.0
    try:
        opened = {
            "type": "open", "camera_id": talker.camera_id, "client_id": client_id,
            "codec": "alaw", "sample_rate": SAMPLE_RATE, "frame_bytes": FRAME_BYTES,
            "mic_gain": settings.talkback_mic_gain,
            "hold_secs": IDLE_CLOSE_SECS,
            "floor_hold_secs": settings.talkback_floor_hold_secs,
            "max_turn_secs": 0,
            "frames_per_sec": SAMPLE_RATE // FRAME_BYTES,
        }
        await websocket.send_json(opened)
        log.answered(opened)
        while True:
            message = await websocket.receive()
            if message["type"] == "websocket.disconnect":
                log.closed(message.get("code"), "client")
                break
            chunk = message.get("bytes")
            if chunk is not None:
                if not 0 < len(chunk) <= _MAX_CHUNK_BYTES:
                    continue
                log.frame(len(chunk), is_speech(chunk))
                refusal = await hub.audio(talker, chunk)
                if refusal is not None:
                    await _refuse(websocket, refusal["code"], refusal["message"], log)
                    break
                now = time.monotonic()
                if now - last_stats >= 1.0 and hub.floor(talker.camera_id).get(
                        "client_id") == client_id:
                    last_stats = now
                    await websocket.send_json({"type": "stats",
                                               "received_hz": log.window_hz(),
                                               "expected_hz": SAMPLE_RATE,
                                               **lines.session_health(talker.camera_id)})
                continue
            text = message.get("text") or ""
            if len(text) > _MAX_TEXT_BYTES:
                continue
            try:
                command = json.loads(text)
            except ValueError:
                continue
            kind = command.get("type") if isinstance(command, dict) else None
            if kind == "release":
                log.released()
                hub.release(talker)
            elif kind == "stop":
                log.closed(1000, "client", "stop")
                break
    except (WebSocketDisconnect, OSError, RuntimeError):
        log.closed(None, "client", "connection lost")
    except Exception:
        logger.exception("talk stream crashed for %s", client_id)
        log.closed(1011, "edge", "crashed")
    finally:
        await hub.leave(talker)
        await close(1000, "")
        logger.info("talk %s closed for %s (%s)", talker.camera_id, name or holder, client_id)


_CLOSE_FOR = {"edge_id": WS_UNAUTHORIZED, "token": WS_UNAUTHORIZED, "disabled": WS_UNAVAILABLE,
              "busy": WS_BUSY, "taken": WS_BUSY, "cooldown": WS_COOLDOWN}


async def _refuse(websocket: WebSocket, code: str, message: str,
                  log: audit.Session) -> None:
    error = {"type": "error", "code": code, "message": message}
    close_code = _CLOSE_FOR.get(code, WS_FAILED)
    log.answered(error)
    log.closed(close_code, "edge", code)
    try:
        await websocket.send_json(error)
        await websocket.close(code=close_code, reason=_reason(code, message))
    except Exception:
        pass
