from __future__ import annotations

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
_TTL_SECS = 1.0

_lock = threading.Lock()
_cache: tuple[float, dict] | None = None


def _operator() -> dict:
    try:
        data = ConfigStore().load(FILE)
    except Exception:
        logger.exception("ai switch: %s unreadable — treated as ON", FILE)
        data = None
    if not isinstance(data, dict):
        return {"on": True, "changed_at": None}
    return {"on": data.get("on") is not False, "changed_at": data.get("changed_at")}


def state() -> dict:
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
    return state()["running"]


def recording() -> bool:
    return state()["signed_in"]


def set_operator(on: bool) -> dict:
    global _cache
    ConfigStore().save(FILE, {"on": bool(on), "changed_at": clock.now_iso()})
    with _lock:
        _cache = None
    logger.warning("AI switched %s by the operator", "ON" if on else "OFF")
    return state()
