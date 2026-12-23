from __future__ import annotations

import json
import logging
import shutil
import time
from dataclasses import dataclass
from pathlib import Path

from common.atomic import write_atomic
from config.settings import resolve_path, settings

logger = logging.getLogger("recipient")

MARKER = "recipient_reset.json"

EARLIER = "earlier_recipients"

@dataclass(frozen=True)
class Part:
    key: str
    label: str
    paths: tuple[Path, ...]

    def size(self) -> tuple[int, int]:
        files = size = 0
        for p in self.paths:
            for f in ([p] if p.is_file() else p.rglob("*") if p.is_dir() else []):
                if f.is_file():
                    files += 1
                    size += f.stat().st_size
        return files, size

    def erase(self) -> int:
        files, _ = self.size()
        for p in self.paths:
            if p.is_dir():
                shutil.rmtree(p, ignore_errors=True)
            elif p.exists():
                p.unlink(missing_ok=True)
        return files


def _data() -> Path:
    return resolve_path(settings.data_dir)


def parts() -> list[Part]:
    data = _data()
    db = resolve_path(settings.sqlite_path)
    return [
        Part("enrollment", "Enrollment photos, videos and recognition data (left by 1.1)",
             (data / "recipients",)),
        Part("events", "Alerts, event snapshots and uploads waiting to be sent",
             (db, db.with_name(db.name + "-wal"), db.with_name(db.name + "-shm"),
              resolve_path(settings.events_dir), data / "outbox")),
        Part("recordings", "Video recordings",
             (resolve_path(settings.record_dir), data / "recordings_proof")),
    ]


def log_files() -> list[Path]:
    return [f for pattern in ("cloud_calls.jsonl*", "ceravis_api_wire.jsonl*",
                              "talkback_log.jsonl*", "logs/viewers.jsonl*",
                              "logs/playback.jsonl*")
            for f in sorted(_data().glob(pattern))]


def earlier_root() -> Path:
    return _data() / "logs" / EARLIER


def _set_logs_apart(marker: dict) -> Path | None:
    files = log_files()
    if not files:
        return None
    folder = earlier_root() / (marker.get("folder") or f"unknown_{int(time.time())}")
    folder.mkdir(parents=True, exist_ok=True)
    note = folder / "recipient.json"
    if not note.exists():
        write_atomic(note, json.dumps({**(marker.get("earlier") or {}),
                                       "removed_at": marker.get("requested_at"),
                                       "reason": marker.get("reason")}, indent=1).encode())
    for f in files:
        shutil.move(str(f), str(folder / f.name))
    return folder


def pending() -> dict | None:
    f = _data() / MARKER
    try:
        return json.loads(f.read_text(encoding="utf-8")) if f.exists() else None
    except (OSError, ValueError):
        return {"reason": "unreadable marker"}


def request(reason: str, actor: str, earlier: dict | None = None) -> None:
    who = {k: (earlier or {}).get(k) for k in ("email", "firstName", "lastName")}
    now = time.time()
    when = time.strftime("%Y-%m-%d_%H-%M-%S", time.localtime(now))
    write_atomic(_data() / MARKER, json.dumps(
        {"requested_at": now, "reason": reason, "actor": actor, "earlier": who,
         "folder": when}).encode())
    logger.warning("care recipient removal requested (%s, by %s) — erased when the "
                   "service starts again", reason, actor)


def restart_soon() -> None:
    from maintenance.refresh import restart_service
    time.sleep(1.0)
    if restart_service():
        logger.warning("restarting the service to finish the care recipient removal")
    else:
        logger.warning("service restart NOT signalled (not under systemd) — the "
                       "removal finishes on the next start")


def complete_pending() -> dict | None:
    marker = pending()
    if marker is None:
        return None
    try:
        logs_kept = _set_logs_apart(marker)
    except OSError:
        logger.exception("care recipient removal: logs not set apart — retried on the next start")
        return {}
    removed = {}
    for part in parts():
        try:
            removed[part.key] = part.erase()
        except OSError:
            logger.exception("care recipient removal: %s not fully erased — retried "
                             "on the next start", part.key)
            return removed
    from api.auth import sessions
    signed_out = sessions.revoke_all()
    (_data() / MARKER).unlink(missing_ok=True)
    logger.warning("care recipient data erased (%s): %s; %d browser sign-in(s) ended; "
                   "logs kept in %s", marker.get("reason", "?"),
                   ", ".join(f"{k} {n} file(s)" for k, n in removed.items()), signed_out,
                   logs_kept or "— (there were none)")
    from integration import call_log
    call_log.record("event", True, label=f"INFO · Care recipient data removed from this "
                                         f"device ({marker.get('reason', '?')})")
    return removed
