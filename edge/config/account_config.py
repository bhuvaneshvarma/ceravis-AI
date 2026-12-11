from __future__ import annotations

import logging
import shutil
from functools import lru_cache
from pathlib import Path

from config.config_store import ConfigStore

logger = logging.getLogger("account")


def canonical_edge_id(raw: str | None) -> str:
    """THE single normalizer for an edge_id / the app server's deviceToken, so a
    value compares byte-identical wherever it lands.

    It is stored VERBATIM — never remapped. The only transform is stripping
    surrounding whitespace and any stray leading/trailing '/', which would break
    the `/<edge_id>` path routing. A value that still contains a path separator
    or whitespace after that is refused (returns '') and logged, rather than
    silently mangled into one that no longer matches its issuer's."""
    eid = (raw or "").strip().strip("/").strip()
    if not eid:
        return ""
    if any(c.isspace() for c in eid) or "/" in eid:
        logger.warning("edge_id rejected: contains '/' or whitespace (%r) — the "
                       "app server must issue a path-safe deviceToken", raw)
        return ""
    return eid


class AccountConfig:
    """Persists the signed-in care account (account.json): who this device
    serves — email, names, gender, role, tier. Never an app-server user id: the
    app server finds the patient from the device's assignment, so the device
    neither needs nor keeps one. Never an edge_id: the FMS issued that to the
    device (effective_edge_id). An account.json written before the FMS may still
    carry the app server's old `edgeId`; only setup/sync_edge_id.sh --migrate
    reads it, once, to keep such a home routable."""

    FILE = "account.json"

    def __init__(self) -> None:
        self.store = ConfigStore()

    def get(self) -> dict:
        data = self.store.load(self.FILE)
        return data if isinstance(data, dict) else {}

    def save(self, account: dict) -> None:
        self.store.save(self.FILE, account)

    def clear(self) -> None:
        """No care account on this device any more (maintenance.recipient_reset)."""
        (self.store.base_path / self.FILE).unlink(missing_ok=True)


def effective_edge_id() -> str:
    """THE one resolver for this device's edge_id — the routing token that is the
    first segment of every live link, the key frp routes on, and the value the
    control endpoints verify.

    Like every other secret it lives in ONE root-only file, <credstore>/edge_id
    (written by setup/sync_edge_id.sh), which systemd hands the service as the
    credential `edge_id` -> settings.edge_id. A tool run by hand as root reads
    that file itself. '' until the device has one. (EDGE_ID in jetson.env overrides
    it, for a bench without a fleet only.)"""
    from config.settings import settings
    return settings.edge_id.strip() or _edge_id_from_credstore()


@lru_cache(maxsize=1)
def _edge_id_from_credstore() -> str:
    """The credstore's edge_id file, for a process outside the service (a root
    shell tool). Unreadable — the service account, a dev PC, the tests — is ''."""
    from config.settings import layout_value
    store = layout_value("CERAVIS_CREDSTORE", "")
    if not store:
        return ""
    try:
        return canonical_edge_id((Path(store) / "edge_id").read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError):
        return ""


# The ONE care recipient's local key (and the name of a 1.1 device's enrollment
# folder, data/recipients/<id>). A device serves one care recipient at a time,
# so it is a constant — never the app server's user id.
RECIPIENT_ID = "recipient"
# What account.json no longer keeps (older versions did).
_RETIRED_KEYS = ("ceravisUserId",)


def signed_in() -> bool:
    """Is a care account signed in on this device? (Its email is the one thing
    every sign-in stores.)"""
    return bool((AccountConfig().get().get("email") or "").strip())


def account_recipient() -> dict | None:
    """The ONE care recipient this device serves: the signed-in account holder,
    under the local RECIPIENT_ID. None until someone has signed in."""
    acct = AccountConfig().get()
    if not (acct.get("email") or "").strip():
        return None
    name = " ".join(str(x) for x in (acct.get("firstName"), acct.get("lastName")) if x)
    return {"recipient_id": RECIPIENT_ID, "full_name": name or acct["email"],
            "is_primary_recipient": True}


# What a 1.x enrollment folder held only to RECOGNISE the person — 2.0
# recognises nobody, so none of it is kept (owner, 2026-12-11): the body / face
# vectors with the crops they were made from (body/, face/) and the enrollment
# job's state and frame tags. The person's own photos and videos stay.
_RECOGNITION_ONLY = ("body", "face", "status.json", "labels.json")


def migrate_legacy_account() -> None:
    """At service start, before any component opens a file, what an older
    version left is brought to 2.0: account.json loses the app-server user id
    and the recipient's 1.1 enrollment folder, named after that id, becomes
    RECIPIENT_ID (so the reset finds it) — once; and every enrollment folder
    loses what served recognition only (_RECOGNITION_ONLY), keeping the
    photos and videos. Nothing left to do: nothing changes."""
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
