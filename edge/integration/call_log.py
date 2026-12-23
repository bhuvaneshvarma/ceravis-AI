from __future__ import annotations

import json
import logging
import threading
from pathlib import Path

from config.settings import resolve_path, settings
from common import clock


logger = logging.getLogger("integration")

_LOCK = threading.Lock()

_MAX_BYTES = 1024 * 1024
_KEEP_LINES = 300
_MAX_FIELD = 6000


def _clip(v) -> str | None:
    if v is None:
        return None
    s = v if isinstance(v, str) else json.dumps(v, default=str, ensure_ascii=False)
    return s if len(s) <= _MAX_FIELD else s[:_MAX_FIELD] + f"…(+{len(s) - _MAX_FIELD} chars)"

SOURCE = "live"


_QUIET = threading.local()


def quiet_retries(on: bool) -> None:
    _QUIET.on = bool(on)


def _file() -> Path:
    return resolve_path(settings.data_dir) / "cloud_calls.jsonl"


def find_link(payload) -> str | None:
    if isinstance(payload, str):
        return payload if payload.startswith(("http://", "https://")) else None
    if isinstance(payload, dict):
        for v in payload.values():
            link = find_link(v)
            if link:
                return link
    if isinstance(payload, list):
        for v in payload:
            link = find_link(v)
            if link:
                return link
    return None


def record(endpoint: str, ok: bool, *, status: int | None = None,
           latency_ms: float | None = None, label: str | None = None,
           alert_id=None, link: str | None = None,
           error: str | None = None, request=None, response=None,
           direction: str | None = None, state: str | None = None) -> None:
    if not ok and state != "dropped" and getattr(_QUIET, "on", False):
        return
    entry = {
        "ts": clock.now_iso(),
        "endpoint": endpoint,
        "source": SOURCE,
        "direction": direction,
        "state": state,
        "ok": bool(ok),
        "status": status,
        "latency_ms": round(latency_ms, 1) if latency_ms is not None else None,
        "label": (label or "")[:300],
        "alert_id": alert_id,
        "link": link,
        "error": (error or "")[:300] or None,
        "request": _clip(request),
        "response": _clip(response),
    }
    try:
        f = _file()
        with _LOCK:
            f.parent.mkdir(parents=True, exist_ok=True)
            with f.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry) + "\n")
            if f.stat().st_size > _MAX_BYTES:
                lines = f.read_text(encoding="utf-8").splitlines()[-_KEEP_LINES:]
                f.write_text("\n".join(lines) + "\n", encoding="utf-8")
    except Exception:
        logger.exception("cloud call-log write failed")


def recent(limit: int = 100, direction: str | None = None) -> list[dict]:
    try:
        f = _file()
        if not f.exists():
            return []
        with _LOCK:
            lines = f.read_text(encoding="utf-8").splitlines()
        out = []
        for line in reversed(lines):
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if direction == "in" and rec.get("direction") != "in":
                continue
            if direction == "out" and rec.get("direction") == "in":
                continue
            out.append(rec)
            if len(out) >= max(int(limit), 1):
                break
        return out
    except Exception:
        logger.exception("cloud call-log read failed")
        return []
