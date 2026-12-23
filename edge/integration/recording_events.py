from __future__ import annotations

import logging
import queue
import threading

from integration.ceravis_api import CeravisApiError, is_configured, send_recording_event


logger = logging.getLogger("integration")

_MAX_PENDING = 32


class RecordingEventReporter:
    def __init__(self) -> None:
        self._q: queue.Queue = queue.Queue(maxsize=_MAX_PENDING)
        self._thread: threading.Thread | None = None
        self._running = False
        self._dropped = 0

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name="recording-events")
        self._thread.start()
        logger.info("recording-event reporter on (best-effort, no retry; "
                    "/recordings/status is the source of truth)")

    def stop(self) -> None:
        self._running = False
        try:
            self._q.put_nowait(None)
        except queue.Full:
            pass

    def join(self, timeout: float | None = None) -> None:
        if self._thread:
            self._thread.join(timeout)

    def queue_recording_event(self, camera_id: str, status: str, start: str,
                              *, end: str | None = None,
                              seconds: float | None = None) -> None:
        payload = {"camera_id": camera_id, "status": status,
                   "segment": {"start": start, "end": end, "seconds": seconds}}
        try:
            self._q.put_nowait(payload)
        except queue.Full:
            try:
                self._q.get_nowait()
                self._q.put_nowait(payload)
            except (queue.Empty, queue.Full):
                pass
            self._dropped += 1
            if self._dropped in (1, 10, 100) or self._dropped % 500 == 0:
                logger.warning("recording-event queue full — %d dropped so far "
                               "(harmless: /recordings/status still answers)",
                               self._dropped)

    def _run(self) -> None:
        while self._running:
            try:
                payload = self._q.get(timeout=1.0)
            except queue.Empty:
                continue
            if payload is None:
                break
            if not is_configured():
                continue
            try:
                send_recording_event(payload)
            except CeravisApiError as exc:
                logger.info("recordingEvent %s %s not delivered: %s",
                            payload.get("camera_id"), payload.get("status"), exc)
            except Exception:                  # noqa: BLE001
                logger.exception("recordingEvent reporter error")

    def stats(self) -> dict:
        return {"pending": self._q.qsize(), "dropped": self._dropped,
                "max_pending": _MAX_PENDING}
