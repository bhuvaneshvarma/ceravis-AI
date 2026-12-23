from __future__ import annotations

import logging
import shutil
from functools import lru_cache
from pathlib import Path

from config.config_store import ConfigStore

logger = logging.getLogger("account")


def canonical_edge_id(raw: str | None) -> str:
    eid = (raw or "").strip().strip("/").strip()
    if not eid:
        return ""
    if any(c.isspace() for c in eid) or "/" in eid:
        logger.warning("edge_id rejected: contains '/' or whitespace (%r) — the "
                       "app server must issue a path-safe deviceToken", raw)
        return ""
    return eid


class AccountConfig:
    FILE = "account.json"

    def __init__(self) -> None:
        self.store = ConfigStore()

    def get(self) -> dict:
        data = self.store.load(self.FILE)
        return data if isinstance(data, dict) else {}

    def save(self, account: dict) -> None:
        self.store.save(self.FILE, account)

    def clear(self) -> None:
        (self.store.base_path / self.FILE).unlink(missing_ok=True)


def effective_edge_id() -> str:
    from config.settings import settings
    return settings.edge_id.strip() or _edge_id_from_credstore()


@lru_cache(maxsize=1)
def _edge_id_from_credstore() -> str:
    from config.settings import layout_value
    store = layout_value("CERAVIS_CREDSTORE", "")
    if not store:
        return ""
    try:
        return canonical_edge_id((Path(store) / "edge_id").read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError):
        return ""


RECIPIENT_ID = "recipient"
_RETIRED_KEYS = ("ceravisUserId",)


def signed_in() -> bool:
    return bool((AccountConfig().get().get("email") or "").strip())


def account_recipient() -> dict | None:
    acct = AccountConfig().get()
    if not (acct.get("email") or "").strip():
        return None
    name = " ".join(str(x) for x in (acct.get("firstName"), acct.get("lastName")) if x)
    return {"recipient_id": RECIPIENT_ID, "full_name": name or acct["email"],
            "is_primary_recipient": True}


_RECOGNITION_ONLY = ("body", "face", "status.json", "labels.json")


def migrate_legacy_account() -> None:
    store = AccountConfig()
    acct = store.get()
    base = Path(store.store.base_path) / "recipients"
    old = acct.get("ceravisUserId")
    if old is not None:
        src, dst = base / str(old), base / RECIPIENT_ID
        if src.is_dir() and not dst.exists():
            src.rename(dst)
        store.save({k: v for k, v in acct.items() if k not in _RETIRED_KEYS})
        logger.info("account: the app-server user id is no longer kept on this device "
                    "(account.json and the enrollment folder updated)")
    for folder in (base.iterdir() if base.is_dir() else ()):
        if not folder.is_dir():
            continue
        dropped = [name for name in _RECOGNITION_ONLY if (folder / name).exists()]
        for name in dropped:
            path = folder / name
            if path.is_dir():
                shutil.rmtree(path)
            else:
                path.unlink()
        if dropped:
            logger.info("enrollment %s: recognition data removed (%s) — 2.0 recognises "
                        "nobody; the photos and videos are kept", folder.name, ", ".join(dropped))
