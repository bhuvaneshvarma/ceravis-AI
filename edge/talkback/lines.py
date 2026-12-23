from __future__ import annotations

import asyncio
import collections
import hashlib
import logging
import time
from urllib.parse import urlparse

from common.clock import now_iso
from config.settings import settings
from config.camera_config import CameraConfig

from . import credentials, guard
from .advice import REFUSED_SHORT
from .protocol import TalkbackError, TapoTalkSession, attempt

logger = logging.getLogger("talkback.lines")

_BOOT_DELAY = 10.0
_RECONCILE = 15.0
_RETRY_MIN, _RETRY_MAX = 2.0, 120.0
_REFUSED_WITHIN = 5.0
_SILENCE = b"\xd5" * 160

_SAY = {
    "ready": "Ready.",
    "connecting": "Connecting to the camera's speaker…",
    "needs_password": "Talk-back needs this home's TP-Link account password.",
    "rejected": REFUSED_SHORT,
    "paused": "Paused after repeated refused logins, so the camera cannot lock the account.",
    "unreachable": "The camera's speaker is not answering right now.",
    "in_use": ("The camera's speaker is in use from the Tapo app, or switched off "
               "in it."),
    "unsupported": "This camera does not offer talk-back.",
}

_ON_FAILURE = {
    "unauthorized": ("rejected", 3600.0),
    "refused": ("in_use", 30.0),
    "protocol": ("unsupported", 3600.0),
    "no_credential": ("needs_password", None),
}
_CODE = {"rejected": "unauthorized", "needs_password": "no_credential",
         "unreachable": "unreachable", "in_use": "refused",
         "unsupported": "protocol", "paused": "cooldown", "connecting": "timeout"}


def code_for(state: str) -> str:
    return _CODE.get(state, "unreachable")


def camera_host(camera) -> str:
    for url in (getattr(camera, "rtsp_url", ""), getattr(camera, "onvif_xaddr", "") or ""):
        host = urlparse(url).hostname if "://" in (url or "") else ""
        if host:
            return host
    return ""


class Line:
    def __init__(self, camera_id: str, name: str) -> None:
        self.camera_id = camera_id
        self.name = name
        self.session: TapoTalkSession | None = None
        self.state = "connecting"
        self.detail = ""
        self.checked_at: str | None = None
        self.connect_ms: int | None = None
        self.opened_at = 0.0
        self.last_frame = 0.0
        self.opens = 0
        self.drops = 0
        self.history: collections.deque = collections.deque(maxlen=20)
        self.retry = _RETRY_MIN
        self.stream_tried = False
        self.wake = asyncio.Event()
        self.task: asyncio.Task | None = None

    @property
    def open(self) -> bool:
        return self.session is not None and self.session.alive

    def note(self, event: str, **fields) -> None:
        self.history.append({"at": now_iso(), "event": event, **fields})


class Lines:
    def __init__(self) -> None:
        self._lines: dict[str, Line] = {}
        self._clients = 0
        self._task: asyncio.Task | None = None

    def readiness(self, camera_id: str) -> dict:
        line = self._lines.get(camera_id)
        if line is None:
            return {"state": "connecting", "message": _SAY["connecting"],
                    "detail": "", "checked_at": None, "elapsed_ms": None,
                    "line": "closed"}
        return {
            "state": line.state,
            "message": _SAY.get(line.state, ""),
            "detail": line.detail,
            "checked_at": line.checked_at,
            "elapsed_ms": line.connect_ms,
            "line": "open" if line.open else "closed",
        }

    def all(self) -> dict[str, dict]:
        return {cid: self.readiness(cid) for cid in self._lines}

    def health(self) -> dict[str, dict]:
        now = time.monotonic()
        out = {}
        for cid, line in self._lines.items():
            row = self.readiness(cid)
            row.update({
                "open_secs": round(now - line.opened_at, 1) if line.open else None,
                "opens": line.opens,
                "drops": line.drops,
                "idle_secs": (round(now - line.last_frame, 1)
                              if line.open and line.last_frame else None),
                "history": list(line.history),
            })
            if line.open:
                row.update(line.session.health())
            out[cid] = row
        return out

    def session_health(self, camera_id: str) -> dict:
        line = self._lines.get(camera_id)
        return line.session.health() if line is not None and line.open else {}

    def start(self) -> None:
        if self._task is not None or not settings.talkback_enabled:
            return
        self._task = asyncio.create_task(self._manage(), name="talkback-lines")
        logger.info("talk-back lines: %s", "kept open from boot"
                    if settings.talkback_line_always else "opened while carers are connected")

    async def stop(self) -> None:
        tasks = [t for t in [self._task] + [l.task for l in self._lines.values()] if t]
        for t in tasks:
            t.cancel()
        for t in tasks:
            try:
                await t
            except (asyncio.CancelledError, Exception):
                pass
        for line in self._lines.values():
            await self._close(line)
        self._task = None

    def set_clients(self, count: int) -> None:
        before, self._clients = self._clients, count
        if not settings.talkback_line_always and (before == 0) != (count == 0):
            self.kick()

    def kick(self, camera_id: str | None = None) -> None:
        for cid, line in self._lines.items():
            if camera_id is None or cid == camera_id:
                line.retry = _RETRY_MIN
                line.wake.set()

    async def send(self, camera_id: str, frame: bytes) -> bool:
        line = self._lines.get(camera_id)
        if line is None or not line.open:
            return False
        try:
            await line.session.send(frame)
        except TalkbackError as exc:
            logger.warning("talk line %s: %s", camera_id, exc)
            await line.session.close()
            return False
        line.last_frame = time.monotonic()
        return True

    async def ensure_open(self, camera_id: str, timeout: float) -> tuple[bool, str]:
        line = self._lines.get(camera_id)
        if line is None:
            return False, "connecting"
        if line.open:
            return True, line.state
        line.wake.set()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if line.open:
                return True, line.state
            if line.state not in ("connecting", "ready"):
                return False, line.state
            await asyncio.sleep(0.05)
        return line.open, line.state

    async def check_now(self, timeout: float = 25.0) -> dict[str, dict]:
        for line in self._lines.values():
            if not line.open:
                line.state = "connecting"
        self.kick()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if all(l.state != "connecting" for l in self._lines.values()):
                break
            await asyncio.sleep(0.1)
        return self.all()

    async def test(self, camera_id: str, force: bool = False) -> dict:
        line = self._lines.get(camera_id)
        if line is None:
            raise TalkbackError("no_camera", f"No camera called '{camera_id}'.")
        if force:
            guard.reset([camera_id])
        if not line.open:
            line.state = "connecting"
        ok, state = await self.ensure_open(camera_id, settings.talkback_timeout_secs * 2)
        if not ok:
            raise TalkbackError(code_for(state),
                                line.detail or _SAY.get(state, state))
        return {"ok": True, "camera_id": camera_id, "host": line.session.host,
                "line": "open", "connect_ms": line.connect_ms,
                "open_secs": round(time.monotonic() - line.opened_at, 1),
                "auth": "sha256" if 'encrypt_type="3"' in line.session.challenge else "md5"}

    async def _manage(self) -> None:
        try:
            await asyncio.sleep(_BOOT_DELAY)
            seen = credentials.stamp()
            while True:
                stamp = credentials.stamp()
                if stamp != seen:
                    seen = stamp
                    self.kick()
                try:
                    cams = {c.camera_id: c for c in CameraConfig().get_all() if c.is_enabled}
                    for cid, cam in cams.items():
                        if cid not in self._lines:
                            line = Line(cid, cam.camera_name)
                            self._lines[cid] = line
                            line.task = asyncio.create_task(self._run(line),
                                                            name=f"talkback-line-{cid}")
                    for cid in [c for c in self._lines if c not in cams]:
                        line = self._lines.pop(cid)
                        if line.task:
                            line.task.cancel()
                        await self._close(line)
                except Exception:
                    logger.warning("talk-back line reconcile failed", exc_info=True)
                await asyncio.sleep(_RECONCILE)
        except asyncio.CancelledError:
            return

    def _wanted(self) -> bool:
        return settings.talkback_line_always or self._clients > 0

    async def _run(self, line: Line) -> None:
        try:
            while True:
                if line.open:
                    await self._hold(line)
                elif self._wanted() or line.state == "connecting":
                    ok, delay = await self._connect(line)
                    if not ok:
                        await self._sleep(line, delay)
                    elif not self._wanted():
                        await self._close(line)
                else:
                    await self._sleep(line, None)
        except asyncio.CancelledError:
            return

    async def _hold(self, line: Line) -> None:
        ka = settings.talkback_line_keepalive_secs
        timeout = None
        if ka > 0:
            timeout = max(0.5, ka - (time.monotonic() - (line.last_frame or line.opened_at)))
        gone = asyncio.ensure_future(line.session.gone.wait())
        woke = asyncio.ensure_future(line.wake.wait())
        done, pending = await asyncio.wait({gone, woke}, timeout=timeout,
                                           return_when=asyncio.FIRST_COMPLETED)
        for p in pending:
            p.cancel()
        line.wake.clear()
        if not line.session.alive:
            held = time.monotonic() - line.opened_at
            line.drops += 1
            line.note("dropped", after_secs=round(held, 1))
            logger.warning("talk line %s: the camera ended it after %.0fs", line.camera_id, held)
            await self._close(line)
            quick = held <= _REFUSED_WITHIN
            line.retry = min(line.retry * 2, _RETRY_MAX) if quick else _RETRY_MIN
            self._set(line, "connecting", "")
            await self._sleep(line, line.retry if quick else 0.5)
        elif not self._wanted():
            await self._close(line)
            self._set(line, line.state, line.detail)
        elif ka > 0 and not done:
            await self.send(line.camera_id, _SILENCE)

    async def _connect(self, line: Line) -> tuple[bool, float | None]:
        cam = CameraConfig().get_by_id(line.camera_id)
        host = camera_host(cam) if cam is not None else ""
        if not host:
            self._set(line, "unreachable", f"{line.name} has no usable address on file.")
            return False, _RETRY_MAX
        cred = credentials.get(line.camera_id)
        if cred is None and not line.stream_tried:
            line.stream_tried = True
            if await self._try_stream_password(line, cam, host):
                cred = credentials.get(line.camera_id)
        if cred is None:
            self._set(line, "needs_password", "")
            return False, None
        until = guard.paused_until(line.camera_id, cred)
        if until:
            self._set(line, "paused", _paused_detail(line, cred))
            return False, max(60.0, until - time.time())

        session = TapoTalkSession(host, cred, port=settings.talkback_port,
                                  timeout=settings.talkback_timeout_secs,
                                  mode=settings.talkback_mode)
        t0 = time.monotonic()
        try:
            await session.open()
            await session.start_audio()
        except TalkbackError as exc:
            await session.close()
            if exc.code == "unauthorized":
                guard.refused(line.camera_id, cred)
            state, delay = _ON_FAILURE.get(exc.code, ("unreachable", None))
            if delay is None and state == "unreachable":
                delay = line.retry
                line.retry = min(line.retry * 2, _RETRY_MAX)
            line.note("failed", code=exc.code)
            self._set(line, state, str(exc))
            return False, delay
        except Exception as exc:
            await session.close()
            logger.warning("talk line %s: connect crashed", line.camera_id, exc_info=True)
            self._set(line, "unreachable", str(exc))
            return False, _RETRY_MAX
        guard.accepted(line.camera_id)
        line.session = session
        line.opened_at = line.last_frame = time.monotonic()
        line.connect_ms = round((line.opened_at - t0) * 1000)
        line.opens += 1
        line.retry = _RETRY_MIN
        line.note("open", connect_ms=line.connect_ms)
        self._set(line, "ready", "")
        return True, 0

    async def _try_stream_password(self, line: Line, cam, host: str) -> bool:
        pw = (getattr(cam, "onvif_password", "") or "").strip()
        if not pw:
            pw = urlparse(getattr(cam, "rtsp_url", "") or "").password or ""
        if not pw:
            return False
        try:
            _, challenge = await attempt(host, settings.talkback_port,
                                         timeout=settings.talkback_timeout_secs)
            if not challenge.startswith("Digest"):
                return False
            raw = pw.encode("utf-8")
            secret = (hashlib.sha256(raw) if 'encrypt_type="3"' in challenge
                      else hashlib.md5(raw)).hexdigest().upper()
            status, _ = await attempt(host, settings.talkback_port, "admin", secret,
                                      timeout=settings.talkback_timeout_secs)
        except TalkbackError:
            return False
        if " 200" not in status:
            return False
        credentials.set_password(line.camera_id, pw, source="stream")
        logger.info("talk-back: %s accepted its own stream password — "
                    "commissioned with no input", line.camera_id)
        return True

    async def _sleep(self, line: Line, seconds: float | None) -> None:
        try:
            await asyncio.wait_for(line.wake.wait(), seconds)
        except asyncio.TimeoutError:
            pass
        line.wake.clear()

    async def _close(self, line: Line) -> None:
        session, line.session = line.session, None
        if session is not None:
            await session.close()

    def _set(self, line: Line, state: str, detail: str) -> None:
        before = (line.state, line.detail, line.open)
        line.state, line.detail, line.checked_at = state, detail, now_iso()
        if before == (state, detail, line.open):
            return
        if state != before[0]:
            (logger.info if state in ("ready", "connecting") else logger.warning)(
                "talk line %s: %s -> %s%s", line.camera_id, before[0], state,
                f" ({detail})" if detail else "")


def _paused_detail(line: Line, cred) -> str:
    try:
        guard.check(line.camera_id, cred, line.name)
    except TalkbackError as exc:
        return str(exc)
    return ""


lines = Lines()

__all__ = ["lines", "Lines", "Line", "camera_host", "code_for"]
