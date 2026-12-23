from __future__ import annotations

from datetime import datetime, timezone

TRACK_FRESH_SECS = 5.0
POSTURE_FRESH_SECS = 10.0


def is_fresh(ts: datetime, now: datetime, max_age_secs: float) -> bool:
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return (now - ts).total_seconds() <= max_age_secs
