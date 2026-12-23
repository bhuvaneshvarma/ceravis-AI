from __future__ import annotations

import hashlib
import json
import logging
import threading
import time

from common.clock import local_tz
from common.atomic import write_json_atomic
from config.settings import settings
from datetime import datetime

from .protocol import TalkbackError

logger = logging.getLogger("talkback.guard")

_DATA = settings.data_path
_FILE = _DATA / "talkback_guard.json"
_lock = threading.Lock()

FREE_REFUSALS = 2
_PAUSE_SECS = (15 * 60, 30 * 60, 60 * 60, 3 * 60 * 60)


def fingerprint(credential) -> str:
    material = getattr(credential, "sha256", "") or ""
    return hashlib.sha256(("guard:" + material).encode()).hexdigest()[:12]


def _read() -> dict:
    try:
        return json.loads(_FILE.read_text())
    except FileNotFoundError:
        return {}
    except Exception:
        logger.warning("talkback_guard.json unreadable — starting clean", exc_info=True)
        return {}


def _write(data: dict) -> None:
    write_json_atomic(_FILE, data, mode=0o600)


def _pause_for(refusals: int) -> float:
    if refusals <= FREE_REFUSALS:
        return 0.0
    return float(_PAUSE_SECS[min(refusals - FREE_REFUSALS, len(_PAUSE_SECS)) - 1])


def _at(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, local_tz()).strftime("%H:%M")


def paused_until(camera_id: str, credential) -> float:
    row = _read().get(camera_id) or {}
    if row.get("fp") != fingerprint(credential):
        return 0.0
    until = float(row.get("until") or 0)
    return until if until > time.time() else 0.0


def check(camera_id: str, credential, name: str = "") -> None:
    until = paused_until(camera_id, credential)
    if not until:
        return
    row = _read().get(camera_id) or {}
    raise TalkbackError(
        "cooldown",
        f"Talk-back on {name or camera_id} is paused until {_at(until)} after "
        f"{row.get('refusals', FREE_REFUSALS + 1)} refused logins in a row, so our "
        f"own retries cannot lock the camera out. It resumes then by itself.")


def refused(camera_id: str, credential, count: int = 1) -> float:
    fp = fingerprint(credential)
    with _lock:
        data = _read()
        row = data.get(camera_id) or {}
        if row.get("fp") != fp:
            row = {"fp": fp, "refusals": 0}
        row["refusals"] = int(row.get("refusals", 0)) + max(1, count)
        pause = _pause_for(row["refusals"])
        row["until"] = time.time() + pause if pause else 0
        data[camera_id] = row
        _write(data)
    if pause:
        logger.warning("talk-back %s paused %d min after %d refusals in a row",
                       camera_id, pause // 60, row["refusals"])
    return row["until"]


def accepted(camera_id: str) -> None:
    with _lock:
        data = _read()
        if data.pop(camera_id, None) is not None:
            _write(data)


def reset(camera_ids=None) -> None:
    with _lock:
        data = _read()
        if camera_ids is None:
            changed = bool(data)
            data = {}
        else:
            changed = False
            for cid in camera_ids:
                changed |= data.pop(cid, None) is not None
        if changed:
            _write(data)


def snapshot() -> dict:
    now = time.time()
    out = {}
    for cid, row in _read().items():
        until = float(row.get("until") or 0)
        out[cid] = {"refusals_in_a_row": int(row.get("refusals", 0)),
                    "paused_until": _at(until) if until > now else None}
    return out
