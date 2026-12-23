from __future__ import annotations

import logging
import subprocess
from dataclasses import dataclass
from datetime import datetime, timedelta

from common import clock
from config.settings import settings
from livestream.mediamtx_client import ai_local_rtsp_url, record_path_name
from recording import index as recording_index


logger = logging.getLogger("media")


@dataclass(slots=True)
class Snap:
    jpeg: bytes
    time: datetime
    source: str
    width: int
    height: int

_LIVE_FRESH_SECS = float(settings.frame_stale_secs)


class SnapshotError(Exception):
    pass


def _encode_jpeg(frame, quality: int) -> bytes:
    import cv2
    ok, buf = cv2.imencode(".jpg", frame,
                           [cv2.IMWRITE_JPEG_QUALITY, int(quality)])
    if not ok:
        raise SnapshotError("JPEG encode failed")
    return buf.tobytes()


def live_snapshot(camera, frame_buffer, *, mediamtx_active: bool,
                  quality: int = 80) -> Snap:
    frame = frame_buffer.get(camera.camera_id) if frame_buffer else None
    if frame is not None:
        age = (clock.now() - frame.timestamp.astimezone()).total_seconds()
        if age <= _LIVE_FRESH_SECS:
            h, w = frame.frame.shape[:2]
            return Snap(_encode_jpeg(frame.frame, quality),
                        frame.timestamp.astimezone(clock.local_tz()),
                        "live", int(w), int(h))

    from common.rtsp import grab_one_frame
    source = ai_local_rtsp_url(camera) if mediamtx_active else \
        (camera.rtsp_url or "")
    grabbed = grab_one_frame(source, timeout_secs=settings.read_timeout_secs + 5)
    if grabbed is None:
        raise SnapshotError("camera did not yield a live frame")
    h, w = grabbed.shape[:2]
    return Snap(_encode_jpeg(grabbed, quality), clock.now(),
                "live", int(w), int(h))


def _covering(camera, ts: datetime):
    segs = recording_index.segments(record_path_name(camera))
    for i, seg in enumerate(segs):
        if seg.start <= ts < seg.end:
            return seg, (segs[i + 1] if i + 1 < len(segs) else None)
    return None, None


def _jpeg_dims(jpeg: bytes) -> tuple[int, int]:
    try:
        import cv2
        import numpy as np
        arr = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)
        if arr is not None:
            h, w = arr.shape[:2]
            return int(w), int(h)
    except Exception:                             # noqa: BLE001
        pass
    return 0, 0


_NEAREST_SECS = 2.0
NO_FOOTAGE = "no footage recorded at that instant"
NO_PICTURE = "no picture recorded at that instant"
NO_FFMPEG = "archive snapshots are not available on this device"


def _frame_at(path, offset: float, q: int) -> bytes:
    cmd = [settings.ffmpeg_binary, "-v", "error", "-nostdin",
           "-i", str(path), "-ss", f"{offset:.3f}",
           "-frames:v", "1", "-q:v", str(q), "-f", "mjpeg", "pipe:1"]
    try:
        out = subprocess.run(cmd, capture_output=True, timeout=20)
    except FileNotFoundError:
        raise SnapshotError(NO_FFMPEG) from None
    except subprocess.SubprocessError as exc:
        logger.warning("archive snapshot: ffmpeg failed on %s: %s", path.name, exc)
        return b""
    if out.returncode != 0 or not out.stdout:
        logger.debug("archive snapshot: no frame %.3fs into %s (rc %s): %s", offset, path.name,
                     out.returncode, (out.stderr or b"").decode("utf-8", "replace").strip()[-200:])
        return b""
    return out.stdout


def _video_secs(path) -> float | None:
    try:
        out = subprocess.run([settings.ffmpeg_binary.replace("ffmpeg", "ffprobe"), "-v", "error",
                              "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
                             capture_output=True, text=True, timeout=10)
        return float(out.stdout.strip())
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def archive_snapshot(camera, ts: datetime, quality: int = 80) -> Snap:
    seg, after = _covering(camera, ts)
    if seg is None:
        raise SnapshotError(NO_FOOTAGE)
    q = max(2, min(31, round(31 - (int(quality) / 100.0) * 29)))
    offset = max(0.0, (ts - seg.start).total_seconds())
    tries = [(seg.file, offset, ts)]
    real = _video_secs(seg.file)
    if real is not None and real - 0.2 < offset:
        tries.append((seg.file, max(0.0, real - 0.2), seg.start + timedelta(seconds=max(0.0, real - 0.2))))
    if after is not None:
        tries.append((after.file, 0.0, after.start))
    first, *nearest = tries
    for path, off, at in [first, *sorted(nearest, key=lambda t: abs((t[2] - ts).total_seconds()))]:
        if abs((at - ts).total_seconds()) > _NEAREST_SECS:
            continue
        jpeg = _frame_at(path, off, q)
        if jpeg:
            w, h = _jpeg_dims(jpeg)
            return Snap(jpeg, at, "recording", w, h)
    logger.info("archive snapshot: %s %s: no frame within %.0f s (file %s, %s s of video for %.2f s)",
                getattr(camera, "camera_id", "?"), ts.isoformat(), _NEAREST_SECS,
                seg.file.name, "?" if real is None else f"{real:.2f}", seg.duration)
    raise SnapshotError(NO_PICTURE)
