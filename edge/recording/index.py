from __future__ import annotations

import logging
import math
import os
import re
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from common import clock
from config.settings import resolve_path, settings


logger = logging.getLogger("media")

_STEM = re.compile(r"^(\d{4})-(\d{2})-(\d{2})_(\d{2})-(\d{2})-(\d{2})-(\d{6})$")

SEGMENT_SUFFIX = ".ts"

_OPEN_GRACE_SECS = 2.0

_RUN_GAP_SECS = 1.0

_KEYFRAME_SLACK_SECS = 4.0


@dataclass
class Segment:
    start: datetime
    duration: float
    file: Path
    starts_run: bool
    mtime: float

    @property
    def end(self) -> datetime:
        return self.start + timedelta(seconds=self.duration)


def record_root() -> Path:
    return resolve_path(settings.record_dir)


def is_segment_name(name: str) -> bool:
    return name.endswith(SEGMENT_SUFFIX) and bool(_STEM.match(name[:-len(SEGMENT_SUFFIX)]))


def segment_file(rec_path: str, name: str) -> Path | None:
    if not is_segment_name(name):
        return None
    f = record_root() / rec_path / name
    return f if f.is_file() else None


def _parse_start(stem: str) -> datetime | None:
    m = _STEM.match(stem)
    if not m:
        return None
    y, mo, d, h, mi, s, us = (int(x) for x in m.groups())
    try:
        return datetime(y, mo, d, h, mi, s, us).astimezone()
    except ValueError:
        return None


def segments(rec_path: str) -> list[Segment]:
    folder = record_root() / rec_path
    found: list[tuple[datetime, Path, float]] = []
    try:
        with os.scandir(folder) as it:
            for e in it:
                if not e.name.lower().endswith(SEGMENT_SUFFIX):
                    continue
                start = _parse_start(e.name[:-len(SEGMENT_SUFFIX)])
                if start is None:
                    continue
                try:
                    mtime = e.stat().st_mtime
                except OSError:
                    continue
                found.append((start, Path(e.path), mtime))
    except OSError:
        return []
    found.sort(key=lambda sf: sf[0])

    nominal = float(settings.record_segment_secs)
    contiguous = max(nominal * 1.5, nominal + _KEYFRAME_SLACK_SECS)
    out: list[Segment] = []
    prev_end: datetime | None = None
    for i, (start, f, mtime) in enumerate(found):
        to_next = ((found[i + 1][0] - start).total_seconds()
                   if i + 1 < len(found) else None)
        closed = mtime - start.timestamp()
        if to_next is not None and to_next <= contiguous:
            duration = to_next
            if 0.5 <= closed < duration - 1.0:
                duration = closed
        elif 0.5 <= closed <= contiguous:
            duration = closed
        else:
            duration = nominal
        duration = round(duration, 3)
        starts_run = (prev_end is None
                      or (start - prev_end).total_seconds() > _RUN_GAP_SECS)
        seg = Segment(start, duration, f, starts_run, mtime)
        out.append(seg)
        prev_end = seg.end
    return out


def ranges(rec_path: str) -> list[tuple[datetime, datetime]]:
    out: list[tuple[datetime, datetime]] = []
    run_start: datetime | None = None
    run_end: datetime | None = None
    for seg in segments(rec_path):
        if seg.starts_run and run_start is not None:
            out.append((run_start, run_end))
            run_start = None
        if run_start is None:
            run_start = seg.start
        run_end = seg.end
    if run_start is not None:
        out.append((run_start, run_end))
    return out


_seq_lock = threading.Lock()
_seq_state: dict[str, dict[str, tuple[int, int]]] = {}


def _sequence(rec_path: str, segs: list[Segment], nominal: float) -> tuple[int, int]:
    with _seq_lock:
        prev = _seq_state.get(rec_path, {})
        cur: dict[str, tuple[int, int]] = {}
        msn = dsn = 0
        for i, seg in enumerate(segs):
            name = seg.file.name
            if i == 0:
                msn, dsn = prev.get(
                    name,
                    (int(seg.start.timestamp() // max(nominal, 1.0)),
                     max((d for _, d in prev.values()), default=0)))
            else:
                msn += 1
                dsn += 1 if seg.starts_run else 0
            cur[name] = (msn, dsn)
        _seq_state[rec_path] = cur
        return cur[segs[0].file.name]


def peak_bandwidth(rec_path: str, since: datetime, newest: int = 30) -> int | None:
    segs = [s for s in segments(rec_path) if s.end > since][-newest:]
    if not segs:
        return None
    peak = 0
    for seg in segs:
        try:
            if seg.duration > 0:
                peak = max(peak, int(seg.file.stat().st_size * 8 / seg.duration))
        except OSError:
            continue
    return peak or 1_000_000


def playlist(rec_path: str, since: datetime, uri_prefix: str = "segment/") -> str:
    nominal = float(settings.record_segment_secs)
    now = clock.now().timestamp()
    segs = [s for s in segments(rec_path) if s.end > since]
    if segs:
        newest = segs[-1]
        if ((now - newest.mtime) < _OPEN_GRACE_SECS
                or (now - newest.start.timestamp()) < nominal):
            segs.pop()
    if not segs:
        return ""

    msn, dsn = _sequence(rec_path, segs, nominal)
    target = max(1, math.ceil(max(s.duration for s in segs)))
    lines = [
        "#EXTM3U",
        "#EXT-X-VERSION:3",
        f"#EXT-X-TARGETDURATION:{target}",
        f"#EXT-X-MEDIA-SEQUENCE:{msn}",
        f"#EXT-X-DISCONTINUITY-SEQUENCE:{dsn}",
    ]
    for i, seg in enumerate(segs):
        new_run = seg.starts_run and i > 0
        if new_run:
            lines.append("#EXT-X-DISCONTINUITY")
        if i == 0 or new_run:
            lines.append(f"#EXT-X-PROGRAM-DATE-TIME:{seg.start.isoformat()}")
        lines.append(f"#EXTINF:{seg.duration:.3f},")
        lines.append(f"{uri_prefix}{seg.file.name}")
    return "\n".join(lines) + "\n"
