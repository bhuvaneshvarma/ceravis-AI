from __future__ import annotations

"""
Still-frame snapshot for the mobile / cloud live view — the PHOTO twin of
playback.m3u8.

The mobile app plays the camera over WebRTC and can't grab a still from that
video surface (hardware-decoded / tainted canvas), so the edge produces the
still server-side. Two tiers, ONE timestamp authority — the device's local NTP
clock (common.clock), which the camera's burned-in OSD is disciplined to, so the
instant we report lines up with the time painted into the pixels:

    live      -> the freshest decoded frame. The in-memory ingestion FrameBuffer
                 when it is fresh (zero decode, lowest possible latency); else a
                 one-shot grab off the MediaMTX loopback (always live, even for a
                 camera with no fresh AI frame in the buffer). This is what
                 the "snapshot" button calls — it captures ~now.

    recording -> a frame-accurate still pulled from the STORED segment that
                 covers a requested PAST instant (ffmpeg seek). Exact time match
                 within the retention window — the still equivalent of seeking
                 the playback timeline. Only exists where footage exists (we
                 record on person-detection), so an empty stretch has no still.
                 Where a file's video stops short of the time the index gives
                 it, the nearest real frame (at most _NEAREST_SECS away) is
                 returned with ITS time, so deltaMs says how far it is.

No parallel state is introduced: the live tier reuses the ingestion FrameBuffer
and the shared common.rtsp one-shot grab; the recording tier reuses
recording.index to map an instant to its segment + offset — the SAME index that
builds the playlist, so a still and the timeline can never disagree.
"""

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
    """A produced still: the JPEG bytes, the instant it represents (on the device
    clock the camera OSD tracks), which tier produced it, and the pixel size."""
    jpeg: bytes
    time: datetime
    source: str          # "live" | "recording"
    width: int
    height: int

# A buffered frame older than this counts as stale for a live snapshot, so we
# re-grab rather than hand back a frozen frame from an AI-idled camera. Tied to
# the same freshness bound the rest of the pipeline uses.
_LIVE_FRESH_SECS = float(settings.frame_stale_secs)


class SnapshotError(Exception):
    """A snapshot could not be produced (no frame / no footage / encode fail)."""


def _encode_jpeg(frame, quality: int) -> bytes:
    import cv2
    ok, buf = cv2.imencode(".jpg", frame,
                           [cv2.IMWRITE_JPEG_QUALITY, int(quality)])
    if not ok:
        raise SnapshotError("JPEG encode failed")
    return buf.tobytes()


def live_snapshot(camera, frame_buffer, *, mediamtx_active: bool,
                  quality: int = 80) -> Snap:
    """A JPEG of the camera RIGHT NOW, with the instant it represents.

    Prefers the freshest buffered frame (in-memory, no decode) and falls back to
    a one-shot live grab so a camera the AI isn't actively processing still
    yields a current still."""
    frame = frame_buffer.get(camera.camera_id) if frame_buffer else None
    if frame is not None:
        age = (clock.now() - frame.timestamp.astimezone()).total_seconds()
        if age <= _LIVE_FRESH_SECS:
            h, w = frame.frame.shape[:2]
            # frame.timestamp is the edge capture instant (UTC-aware); report it
            # in device-local time so it matches the OSD and every other stamp.
            return Snap(_encode_jpeg(frame.frame, quality),
                        frame.timestamp.astimezone(clock.local_tz()),
                        "live", int(w), int(h))

    # No fresh buffered frame (idled camera / just started) — pull one live frame
    # straight off the backbone. Loopback when MediaMTX is up (one camera pull
    # shared with the AI + WebRTC); the camera directly on a dev box without it.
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
    """The stored segment whose [start, end) contains `ts`, and the one after
    it — (None, None) when no footage covers `ts`."""
    segs = recording_index.segments(record_path_name(camera))
    for i, seg in enumerate(segs):
        if seg.start <= ts < seg.end:
            return seg, (segs[i + 1] if i + 1 < len(segs) else None)
    return None, None


def _jpeg_dims(jpeg: bytes) -> tuple[int, int]:
    """(width, height) of an encoded JPEG — one small decode, only on the archive
    path (live already knows its dims from the source frame)."""
    try:
        import cv2
        import numpy as np
        arr = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)
        if arr is not None:
            h, w = arr.shape[:2]
            return int(w), int(h)
    except Exception:                             # noqa: BLE001 — dims are optional
        pass
    return 0, 0


# The index times a file by the clock (until the next one starts, or its last
# write); the video inside can stop short of that, jump while the camera drops,
# or still be being written. For an instant in such a hole the nearest real
# frame is returned, at most this far from it, with its own time.
_NEAREST_SECS = 2.0
NO_FOOTAGE = "no footage recorded at that instant"
NO_PICTURE = "no picture recorded at that instant"
NO_FFMPEG = "archive snapshots are not available on this device"


def _frame_at(path, offset: float, q: int) -> bytes:
    """One JPEG `offset` seconds into the file; b"" when it holds no frame
    there. ffmpeg's own words go to the device log, never to the caller."""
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
    """How many seconds of media the file really holds (ffprobe), or None."""
    try:
        out = subprocess.run([settings.ffmpeg_binary.replace("ffmpeg", "ffprobe"), "-v", "error",
                              "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
                             capture_output=True, text=True, timeout=10)
        return float(out.stdout.strip())
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def archive_snapshot(camera, ts: datetime, quality: int = 80) -> Snap:
    """A frame-accurate JPEG at a PAST instant, decoded from the stored segment
    that covers it. Raises SnapshotError — with a fixed sentence, never
    ffmpeg's text — when no footage covers `ts` (NO_FOOTAGE: an empty stretch,
    nobody was present), when no frame lies within _NEAREST_SECS of it
    (NO_PICTURE), or when ffmpeg is unavailable (NO_FFMPEG).

    Snap.time is the instant the frame represents: the requested `ts` when the
    file holds a frame there (output-seek lands on it, not on the prior
    keyframe); otherwise the time of the nearest real frame — this file's last,
    or the next file's first."""
    seg, after = _covering(camera, ts)
    if seg is None:
        raise SnapshotError(NO_FOOTAGE)
    q = max(2, min(31, round(31 - (int(quality) / 100.0) * 29)))  # 0-100 -> ffmpeg 31..2
    offset = max(0.0, (ts - seg.start).total_seconds())
    # Output-seek (-ss AFTER -i) is frame-accurate: it decodes the (short)
    # segment to `offset` and emits exactly that frame. One MJPEG frame to
    # stdout — no temp file, no re-encode of anything else.
    tries = [(seg.file, offset, ts)]
    real = _video_secs(seg.file)
    if real is not None and real - 0.2 < offset:          # past the video it holds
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
