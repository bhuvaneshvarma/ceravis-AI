from __future__ import annotations

"""
Merge a short incident video clip out of the already-recorded segments.

On a fall the alert + still snapshot fire immediately; this stitches the MOVING
footage around the instant into a single MP4 so a reviewer sees the fall itself,
not just a frame: every stored segment overlapping [at - pre, at + post], WHOLE
(owner, 2026-12-14: the pieces already on disk, never cut) — with 15 s pieces
and 15 s each side, 2-3 pieces, about 30-45 s (a piece runs to the keyframe
after its 15 s, so a little more). wait_for_footage tells when the footage up
to at + post is on disk, so the clip leaves as soon as it can (about 16 s
after the fall), not a fixed time later.

The stored files are self-contained MPEG-TS segments (see recording/index), so
they are concatenated with `-c copy`: NO re-encode, nothing touches the Orin
encoder. Best-effort by design — returns None when ffmpeg is missing or no
footage covers the window (recording was off, or nobody was in frame), so the
caller simply skips the clip; the alert and snapshot have already gone out.
"""

import logging
import subprocess
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path

from common import clock
from config.settings import settings
from livestream.mediamtx_client import ffmpeg_available
from recording.index import segments


logger = logging.getLogger("media")


def _overlapping(rec_path: str, start: datetime, end: datetime) -> list:
    """Stored segments that overlap the window [start, end] (a segment overlaps
    when it begins before the window ends and ends after the window begins)."""
    return [s for s in segments(rec_path) if s.start < end and s.end > start]


# Footage written up to the window's end is needed; MediaMTX flushes a running
# segment within about a second, so this much past at + post is waited first.
_FLUSH_SECS = 1.5


def footage_until(rec_path: str) -> datetime | None:
    """The end of the newest footage on disk for this path (a segment being
    written ends at its last write), or None when there is none."""
    segs = segments(rec_path)
    return segs[-1].end if segs else None


def wait_for_footage(rec_path: str, at: datetime, post_secs: float,
                     sleep=time.sleep) -> bool:
    """Wait until the footage up to `at + post_secs` is on disk — as soon as it
    is, no longer. True when it is; False after one more segment's time and a
    margin (recording stopped or the backbone fell): the clip is then made of
    what there is."""
    need = at + timedelta(seconds=max(0.0, post_secs))
    give_up = need + timedelta(seconds=settings.record_segment_secs + 5.0)
    first = (need - clock.now()).total_seconds() + _FLUSH_SECS
    if first > 0:
        sleep(first)
    while True:
        end = footage_until(rec_path)
        if end is not None and end >= need:
            return True
        if clock.now() >= give_up:
            logger.info("fall clip: footage for %s ends %s, before %s — sending what there is",
                        rec_path, end.isoformat() if end else "nowhere", need.isoformat())
            return False
        sleep(1.0)


def build_incident_clip(rec_path: str, at: datetime, pre_secs: float,
                        post_secs: float) -> bytes | None:
    """The MP4 bytes for the footage around `at`, or None when it can't be built.

    `rec_path` is the camera's recorded MediaMTX path (record_path_name); `at` is
    the incident instant (timezone-aware, edge-local). The whole segments
    overlapping [at - pre, at + post] are concatenated in order with no
    re-encode and no cut."""
    if not ffmpeg_available():
        logger.warning("fall clip skipped — ffmpeg not on this device")
        return None
    window_start = at - timedelta(seconds=max(0.0, pre_secs))
    window_end = at + timedelta(seconds=max(0.0, post_secs))
    segs = _overlapping(rec_path, window_start, window_end)
    if not segs:
        logger.info("fall clip: no footage for %s in [%s, %s]",
                    rec_path, window_start.isoformat(), window_end.isoformat())
        return None

    # concat demuxer + a list file: safe for any path, keeps segment order, and
    # -c copy stays off the encoder; +faststart makes the MP4 seek instantly in
    # a browser. The TS->MP4 Annex-B/AVCC fix is applied by the muxer on its own.
    with tempfile.TemporaryDirectory() as tmp:
        listing = Path(tmp) / "segments.txt"
        listing.write_text(
            "".join(f"file '{s.file.as_posix()}'\n" for s in segs),
            encoding="utf-8")
        out = Path(tmp) / "incident.mp4"
        cmd = [settings.ffmpeg_binary, "-hide_banner", "-loglevel", "error",
               "-f", "concat", "-safe", "0", "-i", str(listing),
               "-c", "copy", "-movflags", "+faststart", str(out)]
        try:
            subprocess.run(cmd, check=True, capture_output=True, timeout=60)
            data = out.read_bytes()
        except (subprocess.SubprocessError, OSError) as exc:
            detail = getattr(exc, "stderr", b"") or b""
            logger.warning("fall clip merge failed (%s): %s", rec_path,
                           detail.decode("utf-8", "replace")[:300] or exc)
            return None
    if not data:
        return None
    logger.info("fall clip built: %s segment(s) from %+.1f s to %+.1f s, %d bytes (%s)",
                len(segs), (segs[0].start - at).total_seconds(),
                (min(segs[-1].end, clock.now()) - at).total_seconds(), len(data), rec_path)
    return data
