from __future__ import annotations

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
    return [s for s in segments(rec_path) if s.start < end and s.end > start]


_FLUSH_SECS = 1.5


def footage_until(rec_path: str) -> datetime | None:
    segs = segments(rec_path)
    return segs[-1].end if segs else None


def wait_for_footage(rec_path: str, at: datetime, post_secs: float,
                     sleep=time.sleep) -> bool:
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
