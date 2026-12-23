from __future__ import annotations

import logging
import threading

from common import clock
from config.settings import settings
from config.account_config import effective_edge_id
from config.camera_config import CameraConfig
from integration import call_log
from integration.ceravis_api import room_to_enum, send_status
from livestream.mediamtx_client import path_info


logger = logging.getLogger("integration")

_WARMUP_SECS = 15.0


def build_payload() -> dict | None:
    edge_id = effective_edge_id()
    if not edge_id:
        return None
    cameras = []
    for cam in CameraConfig().get_all():
        ready = bool((path_info(cam.camera_id) or {}).get("ready"))
        cameras.append({
            "label": room_to_enum(getattr(cam, "room_name", "")),
            "status": "ON" if ready else "OFF",
        })
    return {
        "edgeId": edge_id,
        "serverStatus": "ON",
        "cameras": cameras,
        "timestamp": clock.now_iso(),
    }


class StatusReporter:
    def __init__(self) -> None:
        self._running = False
        self._thread: threading.Thread | None = None
        self._wake = threading.Event()
        self._interval = max(5.0, float(settings.status_heartbeat_interval_secs))
        self._offline = False
        self._sent_once = False
        self._idle = False

    def start(self) -> None:
        if self._running:
            return
        if not settings.status_heartbeat_url.strip():
            logger.info("status heartbeat disabled (no status_heartbeat_url)")
            return
        self._running = True
        self._thread = threading.Thread(
            target=self._run, daemon=True, name="status-heartbeat")
        self._thread.start()
        logger.info("status heartbeat on -> %s every %.0fs",
                    settings.status_heartbeat_url, self._interval)

    def stop(self) -> None:
        self._running = False
        self._wake.set()

    def join(self, timeout: float | None = None) -> None:
        if self._thread:
            self._thread.join(timeout)

    def _run(self) -> None:
        if self._wake.wait(min(_WARMUP_SECS, self._interval)):
            return
        while self._running:
            try:
                self._beat()
            except Exception:
                logger.exception("status heartbeat tick failed")
            if self._wake.wait(self._interval):
                return

    def _beat(self) -> None:
        payload = build_payload()
        if payload is None:
            self._mark_idle()
            return
        ok, _status, error = send_status(payload)
        if ok:
            self._mark_online(payload)
        else:
            self._mark_offline(error or "no response")

    def _mark_online(self, payload: dict) -> None:
        self._idle = False
        cams = payload["cameras"]
        on = sum(1 for c in cams if c["status"] == "ON")
        summary = f"device ON · {on}/{len(cams)} cameras ingesting"
        if self._offline or not self._sent_once:
            self._offline = False
            self._sent_once = True
            logger.info("status heartbeat: online — %s", summary)
            call_log.record("status", True, direction="out", label=summary)
        else:
            logger.debug("status heartbeat ok — %s", summary)

    def _mark_idle(self) -> None:
        if not self._idle:
            self._idle = True
            logger.info("status heartbeat: idle — no edge_id yet (account not "
                        "verified); beats will start once the device is verified")

    def _mark_offline(self, reason: str) -> None:
        self._idle = False
        if not self._offline:
            self._offline = True
            logger.warning("status heartbeat: app server unreachable — %s", reason)
            call_log.record("status", False, direction="out",
                            label="device status", error=reason)
        else:
            logger.debug("status heartbeat still offline — %s", reason)
