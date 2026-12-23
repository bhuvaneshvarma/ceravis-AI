from __future__ import annotations

import hmac
import logging
import secrets
import threading
from pathlib import Path

from common.atomic import write_atomic
from config.settings import settings

logger = logging.getLogger("auth")

HEADER = "X-Ceravis-Local-Key"


class LocalKey:
    def __init__(self, path: Path | None = None) -> None:
        self._path = path
        self._key: str | None = None
        self._lock = threading.Lock()

    @property
    def path(self) -> Path:
        return self._path or settings.data_path / "local.key"

    def ensure(self) -> str:
        with self._lock:
            key = self._read()
            if not key:
                key = secrets.token_urlsafe(32)
                write_atomic(self.path, key, mode=0o600)
                logger.info("local key created: %s", self.path)
            self._key = key
            return key

    def _read(self) -> str | None:
        try:
            return self.path.read_text(encoding="utf-8").strip() or None
        except OSError:
            return None

    def matches(self, offered: str | bytes | None) -> bool:
        if not offered:
            return False
        if isinstance(offered, bytes):
            offered = offered.decode("latin-1")
        key = self._key or self._read()
        return bool(key) and hmac.compare_digest(offered.strip(), key)

    def headers(self) -> dict[str, str]:
        key = self._key or self._read()
        return {HEADER: key} if key else {}


local_key = LocalKey()
