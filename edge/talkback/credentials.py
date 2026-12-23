from __future__ import annotations

import hashlib
import json
import logging
import threading
from dataclasses import dataclass

from common.clock import now_iso
from common.atomic import write_json_atomic
from config.settings import settings

from . import guard

logger = logging.getLogger("talkback.credentials")

_DATA = settings.data_path
_FILE = _DATA / "talkback.json"
_lock = threading.Lock()

HOME = "__home__"


@dataclass(frozen=True)
class TalkCredential:
    md5: str
    sha256: str
    username: str = "admin"

    def password_for(self, challenge: str) -> tuple[str, str]:
        if 'username="none"' in challenge:
            return "none", "TPL075526460603"
        return self.username, self.sha256 if 'encrypt_type="3"' in challenge else self.md5


def _read() -> dict:
    try:
        return json.loads(_FILE.read_text())
    except FileNotFoundError:
        return {}
    except Exception:
        logger.warning("talkback.json unreadable — treating as empty", exc_info=True)
        return {}


def _write(data: dict) -> None:
    write_json_atomic(_FILE, data, mode=0o600)


def _entry(password: str, source: str) -> dict:
    if not (password or "").strip():
        raise ValueError("password is required")
    raw = password.encode("utf-8")
    return {
        "md5": hashlib.md5(raw).hexdigest().upper(),
        "sha256": hashlib.sha256(raw).hexdigest().upper(),
        "updated_at": now_iso(),
        "source": source,
    }


def set_password(camera_id: str, password: str, source: str = "operator") -> None:
    entry = _entry(password, source)
    with _lock:
        data = _read()
        data[camera_id] = entry
        _write(data)
    guard.reset([camera_id])
    logger.info("talkback credential stored for %s (%s)", camera_id, source)


def set_home_password(password: str, source: str = "operator") -> list[str]:
    entry = _entry(password, source)
    with _lock:
        data = _read()
        cleared = [cid for cid, e in data.items()
                   if cid != HOME and (e or {}).get("source", "operator") == "operator"]
        for cid in cleared:
            del data[cid]
        data[HOME] = entry
        _write(data)
    guard.reset()
    logger.info("talkback home credential stored (cleared %d per-camera)", len(cleared))
    return cleared


def use_device_password() -> bool:
    password = (settings.tapo_password or "").strip()
    if not password:
        return False
    data = _read()
    home = data.get(HOME) or {}
    typed = any(cid != HOME and (e or {}).get("source", "operator") == "operator"
                for cid, e in data.items())
    if (home.get("source") == "device" and not typed and home.get("sha256")
            == hashlib.sha256(password.encode("utf-8")).hexdigest().upper()):
        return False
    set_home_password(password, source="device")
    return True


def _lookup(data: dict, camera_id: str) -> tuple[dict, str]:
    own = data.get(camera_id) or {}
    if own.get("md5") and own.get("sha256"):
        return own, "camera"
    home = data.get(HOME) or {}
    if home.get("md5") and home.get("sha256"):
        return home, "home"
    return {}, ""


def get(camera_id: str) -> TalkCredential | None:
    entry, _ = _lookup(_read(), camera_id)
    if not entry:
        return None
    return TalkCredential(md5=entry["md5"], sha256=entry["sha256"])


def updated_at(camera_id: str) -> str | None:
    entry, _ = _lookup(_read(), camera_id)
    return entry.get("updated_at")


def stamp() -> float:
    try:
        return _FILE.stat().st_mtime
    except OSError:
        return 0.0


def home_configured() -> bool:
    return bool((_read().get(HOME) or {}).get("md5"))


def home_updated_at() -> str | None:
    return (_read().get(HOME) or {}).get("updated_at")


def forget_home() -> bool:
    with _lock:
        data = _read()
        if HOME not in data:
            return False
        del data[HOME]
        _write(data)
    logger.info("talkback home credential removed")
    return True


def forget(camera_id: str) -> bool:
    with _lock:
        data = _read()
        if camera_id not in data:
            return False
        del data[camera_id]
        _write(data)
    logger.info("talkback credential removed for %s", camera_id)
    return True


def configured() -> set[str]:
    return {cid for cid in summary() if cid != HOME}


def summary() -> dict[str, dict]:
    return {cid: {"updated_at": e.get("updated_at"),
                  "source": e.get("source", "operator")}
            for cid, e in _read().items() if (e or {}).get("md5")}


def resolve(camera_ids) -> dict[str, dict]:
    data = _read()
    out = {}
    for cid in camera_ids:
        entry, scope = _lookup(data, cid)
        out[cid] = {"configured": bool(entry), "scope": scope,
                    "updated_at": entry.get("updated_at"),
                    "source": entry.get("source", "operator") if entry else None}
    return out
