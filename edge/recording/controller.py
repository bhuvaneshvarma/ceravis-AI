from __future__ import annotations

import json
import logging
import shutil
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path

from config.settings import resolve_path, settings
from config.camera_config import CameraConfig
from detection.detection_buffer import DetectionBuffer
from livestream import mediamtx_client
from common import clock
from livestream.mediamtx_client import (
    MediaMTXError, record_path_name, record_source_codec, recorded_path_names,
)


logger = logging.getLogger("media")

_FRESH_SECS = 3.0

_PLAYABLE = ("h264", "h265", "hevc")

_CODEC_RECHECK_SECS = 60.0

_BACKBONE_RECHECK_SECS = 5.0


def _record_root() -> Path:
    return resolve_path(settings.record_dir)


class RecordingController:
    def __init__(self, detections: DetectionBuffer, frame_buffer=None) -> None:
        self._detections = detections
        self._cameras = CameraConfig()
        self._running = False
        self._thread: threading.Thread | None = None
        self._recording: dict[str, bool] = {}
        self._last_person: dict[str, float] = {}
        self._qual_polls: dict[str, deque] = {}
        from recording.proof import ProofWriter
        self._proof = ProofWriter(frame_buffer)
        self._state_since: dict[str, datetime] = {}
        self._event_sink = None
        self._codec_seen: dict[str, tuple[float, bool]] = {}
        self._backbone_ok: bool | None = None
        self._backbone_checked = 0.0
        self._lock = threading.Lock()
        self._mode_file = resolve_path(settings.data_dir) / "recording_mode.json"
        self._enabled = self._load_enabled()

    def _load_enabled(self) -> bool:
        if not self._mode_file.exists():
            return bool(settings.record_enabled)
        try:
            return bool(json.loads(self._mode_file.read_text())["enabled"])
        except Exception:
            logger.warning("unreadable %s — recording uses the default", self._mode_file,
                           exc_info=True)
            return bool(settings.record_enabled)

    def is_enabled(self) -> bool:
        with self._lock:
            return self._enabled

    def set_enabled(self, on: bool) -> bool:
        with self._lock:
            self._enabled = bool(on)
            try:
                self._mode_file.parent.mkdir(parents=True, exist_ok=True)
                self._mode_file.write_text(json.dumps({"enabled": self._enabled}))
            except Exception:
                logger.exception("recording mode persist failed")
        if not on:
            self._stop_all()
        logger.info("recording %s (runtime toggle)", "ENABLED" if on else "DISABLED")
        return self.is_enabled()

    def recording_now(self) -> list[str]:
        return [cam for cam, on in self._recording.items() if on]

    def health(self) -> list[dict]:
        out: list[dict] = []
        root = _record_root()
        for cam in self._cameras.get_all():
            path = record_path_name(cam)
            recording = self._recording.get(cam.camera_id, False)
            newest, count_1h, bytes_1h = self._segment_stats(root / path)
            age = (time.time() - newest) if newest else None
            gap_limit = max(30.0, settings.record_segment_secs * 3)
            writing_ok = (not recording) or (age is not None and age <= gap_limit)
            out.append({
                "camera_id": cam.camera_id,
                "path": path,
                "recording": recording,
                "recordable": self._codec_seen.get(cam.camera_id, (0, True))[1],
                "newest_segment_age_secs": round(age, 1) if age is not None else None,
                "segments_last_hour": count_1h,
                "megabytes_last_hour": round(bytes_1h / 1e6, 1),
                "writing_ok": writing_ok,
            })
        return out

    def _prune_orphans(self) -> None:
        root = _record_root()
        if not root.is_dir():
            return
        live: set[Path] = set()
        for cam in self._cameras.get_all():
            live |= {root / name for name in recorded_path_names(cam)}
        cutoff = time.time() - settings.record_retention_hours * 3600
        for folder in root.iterdir():
            if not folder.is_dir():
                continue
            if any(d == folder or folder in d.parents for d in live):
                continue
            newest, _, _ = self._segment_stats(folder)
            if newest is not None and newest > cutoff:
                continue
            try:
                shutil.rmtree(folder)
                logger.info("pruned orphaned recording folder: %s", folder.name)
            except OSError as exc:
                logger.warning("could not prune %s: %s", folder.name, exc)

    def _recordable(self, camera_id: str) -> bool:
        now = time.monotonic()
        seen = self._codec_seen.get(camera_id)
        if seen and (now - seen[0]) < _CODEC_RECHECK_SECS:
            return seen[1]
        cam = self._cameras.get_by_id(camera_id)
        codec = record_source_codec(cam) if cam is not None else None
        ok = codec is None or codec in _PLAYABLE
        if not seen or seen[1] != ok:
            if ok:
                logger.info("camera=%s codec=%s — recording enabled",
                            camera_id, codec or "unknown")
            else:
                logger.warning(
                    "camera=%s records a %s stream — NOT recording it. Clips are "
                    "remuxed as-is and %s footage could not be played back. Point "
                    "this camera at an H.264 or H.265 profile.",
                    camera_id, codec.upper(), codec.upper())
        self._codec_seen[camera_id] = (now, ok)
        return ok

    @staticmethod
    def _segment_stats(folder: Path) -> tuple[float | None, int, int]:
        try:
            files = list(folder.glob("*.mp4")) + list(folder.glob("*.ts"))
        except OSError:
            return None, 0, 0
        if not files:
            return None, 0, 0
        hour_ago = time.time() - 3600
        newest = 0.0
        count = 0
        total = 0
        for f in files:
            try:
                stat = f.stat()
            except OSError:
                continue
            newest = max(newest, stat.st_mtime)
            if stat.st_mtime >= hour_ago:
                count += 1
                total += stat.st_size
        return (newest or None), count, total

    def start(self) -> None:
        for step in (self._prune_orphans,):
            try:
                step()
            except Exception:
                logger.exception("recording start-up check failed: %s", step.__name__)
        self._running = True
        self._thread = threading.Thread(
            target=self._run, daemon=True, name="recording-controller")
        self._thread.start()
        logger.info("Recording on person detection — native main stream, %ds "
                    "segments, %.0fs post-roll, keep %dh, enabled=%s",
                    settings.record_segment_secs, settings.record_post_roll_secs,
                    settings.record_retention_hours, self.is_enabled())

    def stop(self) -> None:
        self._running = False

    def join(self, timeout: float | None = None) -> None:
        if self._thread:
            self._thread.join(timeout)

    def _run(self) -> None:
        while self._running:
            try:
                if not self.is_enabled():
                    self._stop_all()
                elif self._backbone_up():
                    self._tick()
            except Exception:
                logger.exception("recording tick failed")
            time.sleep(settings.record_poll_secs)
        self._stop_all()

    def _backbone_up(self) -> bool:
        now = time.monotonic()
        if (self._backbone_ok is not None
                and (now - self._backbone_checked) < _BACKBONE_RECHECK_SECS):
            return self._backbone_ok
        self._backbone_checked = now
        up = mediamtx_client.is_up()
        if up != self._backbone_ok:
            if up:
                logger.info("recording: media backbone is up — recording active")
            else:
                self._recording.clear()
                logger.warning(
                    "recording: media backbone is DOWN — recording PAUSED and "
                    "will resume by itself when MediaMTX answers. Why it died: "
                    "data/mediamtx.log")
            self._backbone_ok = up
        return up

    def _stop_all(self) -> None:
        for cam, on in list(self._recording.items()):
            if on:
                self._set(cam, False)
        self._last_person.clear()
        self._qual_polls.clear()

    def _qualifying_person(self, cam: str, result) -> bool:
        fa = float(result.frame_w) * float(result.frame_h)
        min_area = settings.record_min_person_area_frac * fa if fa > 0 else 0.0
        for d in result.detections:
            if d.bbox.area >= min_area:
                return True
        return False

    def _present(self, cam: str, qualifies: bool) -> bool:
        win = max(1, settings.record_start_window_polls)
        need = max(1, settings.record_start_confirm_polls)
        dq = self._qual_polls.get(cam)
        if dq is None or dq.maxlen != win:
            dq = deque(dq or (), maxlen=win)
            self._qual_polls[cam] = dq
        dq.append(1 if qualifies else 0)
        return sum(dq) >= need

    def _tick(self) -> None:
        now = time.monotonic()
        wall = clock.now()
        for cam, result in self._detections.get_all().items():
            fresh = (wall - result.timestamp).total_seconds() <= _FRESH_SECS
            qualifies = fresh and self._qualifying_person(cam, result)
            if self._present(cam, qualifies):
                self._last_person[cam] = now
            last = self._last_person.get(cam)
            want = last is not None and \
                (now - last) <= settings.record_post_roll_secs
            if want and not self._recordable(cam):
                want = False
            if want != self._recording.get(cam, False):
                if want:
                    self._proof.capture(cam, result)
                self._set(cam, want)
        self._proof.sweep()

    def set_event_sink(self, sender) -> None:
        self._event_sink = sender

    def status(self) -> list[dict]:
        out = []
        for cam in sorted(self._cameras.get_all(), key=lambda c: c.camera_id):
            since = self._state_since.get(cam.camera_id)
            out.append({
                "camera_id": cam.camera_id,
                "recording": bool(self._recording.get(cam.camera_id, False)),
                "since": since.isoformat() if since is not None else None,
            })
        return out

    def _report(self, camera_id: str, on: bool, at: datetime,
                began: datetime | None) -> None:
        sink = self._event_sink
        if sink is None:
            return
        try:
            if on:
                sink.queue_recording_event(camera_id, "started", at.isoformat())
            elif began is None:
                logger.warning("recording event: %s stopped with no recorded "
                               "start — no finalized event sent", camera_id)
            else:
                sink.queue_recording_event(
                    camera_id, "finalized", began.isoformat(),
                    end=at.isoformat(),
                    seconds=round((at - began).total_seconds(), 1))
        except Exception:                     # noqa: BLE001
            logger.exception("recording event: reporting %s %s failed",
                             camera_id, "start" if on else "stop")

    def _set(self, camera_id: str, on: bool) -> None:
        cam = self._cameras.get_by_id(camera_id)
        path = record_path_name(cam) if cam else camera_id
        try:
            mediamtx_client.set_record(path, on)
        except MediaMTXError as exc:
            logger.warning("record %s %s failed: %s",
                           "start" if on else "stop", camera_id, exc)
            return
        self._recording[camera_id] = on
        logger.info("recording %s: %s (path %s)",
                    "started" if on else "stopped", camera_id, path)
        at = clock.now()
        began = self._state_since.get(camera_id)
        self._state_since[camera_id] = at
        self._report(camera_id, on, at, began)
