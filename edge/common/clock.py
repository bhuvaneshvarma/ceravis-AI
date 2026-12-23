from __future__ import annotations

from datetime import datetime, timezone, tzinfo


def local_tz() -> tzinfo:
    return datetime.now().astimezone().tzinfo or timezone.utc


def now() -> datetime:
    return datetime.now(local_tz())


def now_iso() -> str:
    return now().isoformat()
