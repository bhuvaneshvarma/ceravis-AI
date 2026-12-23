from __future__ import annotations

import json
import logging
import os
import threading
import time

from common.clock import now_iso
from config.settings import settings

logger = logging.getLogger("talkback.audit")

_DATA = settings.data_path
PATH = _DATA / "talkback_log.jsonl"
_MAX_BYTES = 5 * 1024 * 1024
_lock = threading.Lock()

FRAME_BYTES = 160
RATE_HZ = 8000
_GAP = 0.2
_JUDGE_SECS = 1.0


def record(entry: dict) -> None:
    line = json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n"
    try:
        with _lock:
            PATH.parent.mkdir(parents=True, exist_ok=True)
            if PATH.exists() and PATH.stat().st_size >= _MAX_BYTES:
                os.replace(PATH, PATH.with_suffix(".jsonl.1"))
            with open(PATH, "a", encoding="utf-8") as fh:
                fh.write(line)
    except OSError:
        logger.warning("talk log not written", exc_info=True)


def recent(camera_id: str | None = None, limit: int = 100,
           events: set[str] | None = None) -> list[dict]:
    out: list[dict] = []
    for path in (PATH, PATH.with_suffix(".jsonl.1")):
        try:
            rows = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        for raw in reversed(rows):
            try:
                row = json.loads(raw)
            except ValueError:
                continue
            if camera_id is not None and row.get("camera_id") != camera_id:
                continue
            if events is not None and row.get("event") not in events:
                continue
            out.append(row)
            if len(out) >= limit:
                return out
    return out


class Session:
    def __init__(self, camera_id: str, query: dict, *, holder: str, user_agent: str,
                 name: str, user_id: str, client_id: str, origin: str = "") -> None:
        q = dict(query)
        q.pop("access_token", None)
        for key in ("edge_id", "edgeId"):
            if q.get(key):
                q[key] = "…" + q[key][-6:]
        self._t0 = time.monotonic()
        self.entry = {
            "event": "session", "camera_id": camera_id,
            "name": name, "user_id": user_id, "client_id": client_id,
            "holder": holder, "started_at": now_iso(),
            "request": {"path": f"/api/v1/talkback/{camera_id}/stream", "query": q,
                        "user_agent": (user_agent or "")[:160],
                        "origin": "".join(ch for ch in (origin or "") if ch.isprintable())[:100]},
            "response": None,
        }
        self.frames = self.bytes = self.speech = 0
        self.sizes: dict[int, int] = {}
        self._close: dict | None = None
        self._opened_at: float | None = None
        self._first_audio_ms: int | None = None
        self._press_start: float | None = None
        self._last: float | None = None
        self._held = 0.0
        self.releases = 0
        self.gaps = 0
        self._longest_gap = 0.0
        self._win_t = self._win_bytes = 0.0

    def closed(self, code: int | None, by: str, reason: str = "") -> None:
        if self._close is None:
            self._close = {"code": code, "by": by, "reason": reason[:120]}

    def access(self, note: dict | None) -> None:
        if note:
            self.entry["access"] = note

    def answered(self, message: dict) -> None:
        if self.entry["response"] is None:
            self.entry["response"] = message
            if message.get("type") == "open":
                self._opened_at = time.monotonic()
        elif message.get("type") == "error":
            self.entry["error"] = message

    def frame(self, size: int, speech: bool) -> None:
        now = time.monotonic()
        if self._press_start is None:
            self._press_start = now
            if self._first_audio_ms is None and self._opened_at is not None:
                self._first_audio_ms = round((now - self._opened_at) * 1000)
        else:
            gap = now - self._last
            self.gaps += gap > _GAP
            self._longest_gap = max(self._longest_gap, gap)
        self._last = now
        self.frames += 1
        self.bytes += size
        self.speech += speech
        self.sizes[size] = self.sizes.get(size, 0) + 1
        self._win_bytes += size

    def released(self) -> None:
        self.releases += 1
        if self._press_start is not None:
            self._held += time.monotonic() - self._press_start
            self._press_start = None

    def window_hz(self) -> int | None:
        now = time.monotonic()
        if not self._win_t:
            self._win_t, self._win_bytes = now, 0.0
            return None
        hz = round(self._win_bytes / max(now - self._win_t, 1e-3))
        self._win_t, self._win_bytes = now, 0.0
        return hz

    def finish(self) -> None:
        if self._press_start is not None:
            self._held += self._last - self._press_start + FRAME_BYTES / RATE_HZ
        held = self._held
        received_hz = round(self.bytes / held) if held >= _JUDGE_SECS else None
        rate = round(received_hz / RATE_HZ, 2) if received_hz is not None else None
        self.entry.update({
            "ended_at": now_iso(),
            "duration_secs": round(time.monotonic() - self._t0, 1),
            "close": self._close or {"code": None, "by": "client", "reason": ""},
            "audio": {"frames": self.frames, "bytes": self.bytes,
                      "frame_sizes": {str(k): v for k, v in sorted(self.sizes.items())},
                      "speech_secs": round(self.speech * FRAME_BYTES / RATE_HZ, 1),
                      "held_secs": round(held, 1),
                      "expected_hz": RATE_HZ, "received_hz": received_hz,
                      "realtime_rate": rate,
                      "gaps": self.gaps,
                      "longest_gap_ms": round(self._longest_gap * 1000),
                      "first_audio_ms": self._first_audio_ms,
                      "releases": self.releases},
        })
        warnings = self._judge(rate, received_hz)
        if warnings:
            self.entry["warnings"] = warnings
        record(self.entry)

    def _judge(self, rate: float | None, hz: int | None) -> list[str]:
        granted = (self.entry["response"] or {}).get("type") == "open"
        out = []
        if granted and not self.frames:
            out.append("Granted, but no audio arrived — the app never sent pieces "
                       "(binary 160-byte A-law, after `open`).")
            return out
        odd = sorted(s for s in self.sizes if s != FRAME_BYTES)
        if odd:
            out.append(f"Pieces of {', '.join(map(str, odd))} bytes arrived — send "
                       f"exactly {FRAME_BYTES}-byte pieces (20 ms of 8 kHz A-law).")
        if self.frames and not self.speech:
            out.append("Only silence arrived — the microphone is muted or not "
                       "capturing (every byte was A-law zero).")
        if rate is not None and rate > 1.3:
            out.append(f"Received {hz} Hz, needs {RATE_HZ} Hz ({rate}x) — the app is "
                       f"not resampling its microphone to 8000 Hz, so the room hears "
                       f"it slow and deep.")
        elif rate is not None and rate < 0.8:
            gap = round(self._longest_gap * 1000)
            out.append(f"Received {hz} Hz, needs {RATE_HZ} Hz — only {round(rate * 100)}% "
                       f"of the audio arrived (longest silence between pieces: {gap} ms), "
                       f"so the room hears it broken. Send every 160-byte piece the "
                       f"moment the microphone produces it: no timers, no waiting, "
                       f"no logging per piece.")
            if not self.releases and gap > 1000:
                out.append("No `release` was sent — if the button went up and down "
                           "inside this socket, send {\"type\":\"release\"} on button up "
                           "so a pause is not counted as missing audio.")
        return out
