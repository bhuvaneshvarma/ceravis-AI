from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Awaitable, Callable

from common.clock import now_iso
from config.settings import settings
from config.camera_config import CameraConfig

from . import audit, credentials
from .lines import camera_host, code_for, lines
from .mpegts import FRAME_BYTES, SAMPLE_RATE

logger = logging.getLogger("talkback.sessions")

GAP_SECS = 1.0
IDLE_CLOSE_SECS = 60.0
_TICK = 0.25
_FRAME_SECS = FRAME_BYTES / SAMPLE_RATE
_SILENCE = b"\xd5\x55"


def is_speech(frame: bytes) -> bool:
    return bool(frame.strip(_SILENCE))


@dataclass(eq=False)
class Talker:
    camera_id: str
    client_id: str
    name: str
    user_id: str
    holder: str
    end: Callable[[str, str], Awaitable[None]]
    close: Callable[[int, str], Awaitable[None]]
    priority: int = 0
    last_speech: float = field(default_factory=time.monotonic)
    closing: bool = False


@dataclass(eq=False)
class Floor:
    camera_id: str
    talker: Talker
    speaking: bool = True
    started_at: str = field(default_factory=now_iso)
    since: float = field(default_factory=time.monotonic)
    last_speech: float = field(default_factory=time.monotonic)
    hold_until: float = 0.0
    speech_frames: int = 0


class TalkbackHub:
    def __init__(self) -> None:
        self._talkers: list[Talker] = []
        self._floors: dict[str, Floor] = {}
        self._lock = asyncio.Lock()
        self._task: asyncio.Task | None = None

    @staticmethod
    def cameras() -> list[dict]:
        cams = CameraConfig().get_all()
        stored = credentials.resolve([c.camera_id for c in cams])
        out = []
        for cam in cams:
            entry = stored.get(cam.camera_id) or {}
            out.append({
                "camera_id": cam.camera_id,
                "camera_name": cam.camera_name,
                "room_name": cam.room_name,
                "host": camera_host(cam),
                "configured": entry.get("configured", False),
                "credential_scope": entry.get("scope") or None,
                "credential_updated_at": entry.get("updated_at"),
                "enabled": cam.is_enabled,
            })
        return out

    @staticmethod
    def canonical(camera_id: str) -> str:
        cam = (CameraConfig().get_by_id(camera_id)
               or CameraConfig().get_by_label(camera_id))
        return cam.camera_id if cam is not None else camera_id

    @staticmethod
    def _name_of(camera_id: str) -> str:
        cam = CameraConfig().get_by_id(camera_id)
        return cam.camera_name if cam is not None else camera_id

    def busy(self, camera_id: str) -> bool:
        return self.canonical(camera_id) in self._floors

    def floor(self, camera_id: str) -> dict:
        f = self._floors.get(camera_id)
        if f is None:
            return {"state": "free"}
        return {"state": "speaking" if f.speaking else "holding",
                "by": f.talker.name or "another carer",
                "client_id": f.talker.client_id}

    def status(self) -> dict:
        now = time.monotonic()
        return {
            "talkers": len(self._talkers),
            "floors": {cid: {**self.floor(cid), "user_id": f.talker.user_id,
                             "holder": f.talker.holder, "since": f.started_at,
                             "seconds": round(now - f.since, 1),
                             "talk_secs": round(f.speech_frames * _FRAME_SECS, 1)}
                       for cid, f in self._floors.items()},
        }

    def start(self) -> None:
        if self._task is None and settings.talkback_enabled:
            self._task = asyncio.create_task(self._tick(), name="talkback-floors")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
            self._task = None
        for f in list(self._floors.values()):
            self._end(f, "shutdown")

    async def open(self, t: Talker) -> dict | None:
        if CameraConfig().get_by_id(t.camera_id) is None:
            return self._refused(t, "no_camera", f"No camera called '{t.camera_id}'.")
        async with self._lock:
            refusal = self._take(t)
            if refusal is None:
                self._talkers.append(t)
        if refusal is not None:
            return refusal
        lines.set_clients(len(self._talkers))
        ok, state = await lines.ensure_open(t.camera_id, settings.talkback_timeout_secs)
        if ok:
            return None
        async with self._lock:
            f = self._floors.get(t.camera_id)
            if f is not None and f.talker is t:
                self._floors.pop(t.camera_id)
        await self.leave(t)
        r = lines.readiness(t.camera_id)
        return self._refused(t, code_for(state), r.get("detail") or r.get("message")
                             or "The camera's speaker is not available.")

    async def audio(self, t: Talker, frame: bytes) -> dict | None:
        speech = is_speech(frame)
        f = self._floors.get(t.camera_id)
        if f is None or f.talker is not t:
            if not speech:
                return None
            async with self._lock:
                refusal = self._take(t)
            if refusal is not None:
                return refusal
            f = self._floors[t.camera_id]
        now = time.monotonic()
        if speech:
            f.speaking = True
            f.last_speech = t.last_speech = now
            f.speech_frames += 1
        if not f.speaking:
            return None
        if await lines.send(t.camera_id, frame):
            return None
        state = lines.readiness(t.camera_id)["state"]
        if state in ("ready", "connecting"):
            return None
        self._end(f, "line_lost")
        return self._refused(t, code_for(state), lines.readiness(t.camera_id)["message"])

    def release(self, t: Talker) -> None:
        f = self._floors.get(t.camera_id)
        if f is not None and f.talker is t and f.speaking:
            f.speaking = False
            f.hold_until = time.monotonic() + settings.talkback_floor_hold_secs

    async def leave(self, t: Talker) -> None:
        async with self._lock:
            if t in self._talkers:
                self._talkers.remove(t)
        self.release(t)
        lines.set_clients(len(self._talkers))

    def _take(self, t: Talker) -> dict | None:
        cid, now = t.camera_id, time.monotonic()
        f = self._floors.get(cid)
        if f is not None and not f.speaking and f.hold_until <= now:
            self._end(f, "released")
            f = None
        if f is not None and f.talker is t:
            return None
        if f is not None and f.talker.client_id == t.client_id:
            old, f.talker = f.talker, t
            if old in self._talkers and not old.closing:
                old.closing = True
                asyncio.ensure_future(old.close(1000, "replaced by a newer connection"))
            return None
        if f is not None:
            if t.priority <= f.talker.priority:
                who, room = f.talker.name or "Another carer", self._name_of(cid)
                if f.speaking:
                    return self._refused(t, "busy", f"{who} is speaking to {room}.")
                wait = max(1, round(f.hold_until - now))
                return self._refused(t, "busy", f"{who} was just speaking to {room}; "
                                                f"it is free in {wait} s.")
            taken = f.talker
            self._end(f, "taken")
            asyncio.ensure_future(taken.end(
                "taken", f"{t.name or 'Another carer'} took over {self._name_of(cid)}."))
        self._floors[cid] = Floor(cid, t)
        return None

    def _end(self, f: Floor, how: str) -> None:
        if self._floors.get(f.camera_id) is f:
            self._floors.pop(f.camera_id)
        talk_secs = round(f.speech_frames * _FRAME_SECS, 1)
        t = f.talker
        logger.info("talk %s: %s spoke %.1fs (%s)", f.camera_id,
                    t.name or t.holder, talk_secs, how)
        audit.record({
            "event": "talk", "camera_id": f.camera_id,
            "camera_name": self._name_of(f.camera_id),
            "name": t.name, "user_id": t.user_id, "client_id": t.client_id,
            "holder": t.holder, "started_at": f.started_at, "ended_at": now_iso(),
            "talk_secs": talk_secs,
            "held_secs": round(f.last_speech - f.since, 1), "ended": how,
        })

    def _refused(self, t: Talker, code: str, message: str) -> dict:
        audit.record({
            "event": "refused", "camera_id": t.camera_id,
            "camera_name": self._name_of(t.camera_id),
            "name": t.name, "user_id": t.user_id, "client_id": t.client_id,
            "holder": t.holder, "at": now_iso(), "code": code, "message": message,
        })
        return {"code": code, "message": message}

    async def _tick(self) -> None:
        try:
            while True:
                await asyncio.sleep(_TICK)
                now = time.monotonic()
                for f in list(self._floors.values()):
                    if f.speaking and now - f.last_speech > GAP_SECS:
                        f.speaking = False
                        f.hold_until = f.last_speech + settings.talkback_floor_hold_secs
                    elif not f.speaking and f.hold_until <= now:
                        self._end(f, "released")
                held = {f.talker for f in self._floors.values()}
                for t in list(self._talkers):
                    if (not t.closing and t not in held
                            and now - t.last_speech > IDLE_CLOSE_SECS):
                        t.closing = True
                        asyncio.ensure_future(t.close(1000, "idle"))
        except asyncio.CancelledError:
            return


hub = TalkbackHub()

__all__ = ["hub", "TalkbackHub", "Talker", "Floor", "GAP_SECS", "IDLE_CLOSE_SECS",
           "camera_host"]
