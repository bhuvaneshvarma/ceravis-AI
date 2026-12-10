from __future__ import annotations

"""
Is the AI watching right now — the one owner of that answer.

The AI is everything that follows the person detector: tracking, pose,
falls, no-motion, moves and snapshots. It runs only when BOTH hold:

  * a care recipient is signed in on this device. With nobody assigned, the app
    server accepts nothing this device sends (after a clean setup, or once the
    care recipient is removed), so watching would only cost power and fill the
    device with events nobody can receive (owner, 2026-11-29);
  * the operator has not switched it off — the AI switch in every page's
    header (a bench in a busy office, a home during a visit by the
    installer). The choice is kept in <data>/ai_switch.json and survives a
    restart; a device that never had one is ON.

Cameras, live view and the recordings already made are untouched either way.
Person-triggered recording is NOT part of the AI: the operator's switch stops
the AI, never the recordings (owner, 2026-11-30). While a care recipient is
signed in the person detector keeps running — with the AI switched off, for
the recorder alone (recording()); with nobody signed in nothing is detected
and nothing recorded. The detector is the only reader that acts on either
answer (detection/detection_runner.py) — the AI's chain stops because no new
detection reaches it. The status report and the header read state() to say
plainly why the AI is off.
"""

import logging
import threading
import time

from common import clock
from config.account_config import signed_in
from config.config_store import ConfigStore

logger = logging.getLogger("ai")

FILE = "ai_switch.json"
NO_ACCOUNT = "no care recipient is signed in on this device"
SWITCHED_OFF = "switched off on this device"
_TTL_SECS = 1.0                 # the detector asks every tick; the files at most this often

_lock = threading.Lock()
_cache: tuple[float, dict] | None = None


def _operator() -> dict:
    """The operator's last choice: {"on": bool, "changed_at": iso | None}."""
    try:
        data = ConfigStore().load(FILE)
    except Exception:
        logger.exception("ai switch: %s unreadable — treated as ON", FILE)
        data = None
    if not isinstance(data, dict):
        return {"on": True, "changed_at": None}
    return {"on": data.get("on") is not False, "changed_at": data.get("changed_at")}


def state() -> dict:
    """{"running", "operator_on", "signed_in", "reason", "changed_at"} —
    `reason` says why the AI is off (None while it runs)."""
    global _cache
    now = time.monotonic()
    with _lock:
        if _cache is not None and now - _cache[0] < _TTL_SECS:
            return dict(_cache[1])
    op, account = _operator(), signed_in()
    reason = None if account and op["on"] else (NO_ACCOUNT if not account else SWITCHED_OFF)
    st = {"running": reason is None, "operator_on": op["on"], "signed_in": account,
          "reason": reason, "changed_at": op["changed_at"]}
    with _lock:
        _cache = (now, st)
    return dict(st)


def running() -> bool:
    """May the AI watch right now?"""
    return state()["running"]


def recording() -> bool:
    """May person-triggered recording look for people right now? Whenever a
    care recipient is signed in, whatever the operator's switch says: it stops
    the AI, never the recordings (owner, 2026-11-30)."""
    return state()["signed_in"]


def set_operator(on: bool) -> dict:
    """The operator switches the AI on or off; kept across restarts."""
    global _cache
    ConfigStore().save(FILE, {"on": bool(on), "changed_at": clock.now_iso()})
    with _lock:
        _cache = None
    logger.warning("AI switched %s by the operator", "ON" if on else "OFF")
    return state()
