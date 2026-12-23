from __future__ import annotations

import logging
import shutil
from datetime import date, datetime, timedelta

from common import clock, event_snapshots
from config.settings import settings
from schemas.event import Event
from storage.sqlite_store import SqliteStore


logger = logging.getLogger("storage")


_SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    event_id      TEXT PRIMARY KEY,
    event_type    TEXT NOT NULL,
    camera_id     TEXT NOT NULL,
    room_name     TEXT NOT NULL,
    zone_name     TEXT,
    timestamp     TEXT NOT NULL,
    snapshot_path TEXT,
    video_path    TEXT,
    synced        INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_events_ts ON events(timestamp);
CREATE INDEX IF NOT EXISTS idx_events_sync ON events(synced);
"""

_MIGRATIONS = [
    ("track_id", "INTEGER"),
    ("severity", "TEXT"),
    ("title", "TEXT"),
    ("message", "TEXT"),
]


class EventStore:
    def __init__(self, store: SqliteStore) -> None:
        self._store = store
        for stmt in _SCHEMA.strip().split(";"):
            stmt = stmt.strip()
            if stmt:
                self._store.execute(stmt)
        self._migrate()

    def _migrate(self) -> None:
        existing = {row[1] for row in
                    self._store.fetchall("PRAGMA table_info(events)")}
        for col, decl in _MIGRATIONS:
            if col not in existing:
                self._store.execute(f"ALTER TABLE events ADD COLUMN {col} {decl}")

    def save_event(self, event: Event) -> None:
        self._store.execute(
            """INSERT OR REPLACE INTO events
               (event_id, event_type, camera_id, room_name, zone_name,
                timestamp, snapshot_path, video_path,
                track_id, severity, title, message)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                event.event_id, event.event_type, event.camera_id,
                event.room_name, event.zone_name,
                event.timestamp, event.snapshot_path, event.video_path,
                event.track_id, event.severity, event.title, event.message,
            ),
        )

    def sweep_retention(self) -> tuple[int, int]:
        days = int(settings.event_retention_days)
        if days <= 0:
            return 0, 0
        cutoff = clock.now() - timedelta(days=days)
        rows = self._expire_rows(cutoff.isoformat())
        folders = self._expire_snapshots(cutoff.date())
        if rows or folders:
            logger.info("event retention: dropped %d row(s) and %d day "
                        "folder(s) of snapshots older than %dd",
                        rows, folders, days)
        return rows, folders

    def _expire_rows(self, cutoff_iso: str) -> int:
        rows = self._store.fetchall(
            "SELECT COUNT(*) FROM events WHERE timestamp<?", (cutoff_iso,))
        n = int(rows[0][0]) if rows else 0
        if n:
            self._store.execute("DELETE FROM events WHERE timestamp<?",
                                (cutoff_iso,))
        return n

    @staticmethod
    def _expire_snapshots(cutoff: date) -> int:
        root = event_snapshots.events_root()
        if not root.is_dir():
            return 0
        removed = 0
        for device_dir in root.iterdir():
            if not device_dir.is_dir():
                continue
            for day_dir in device_dir.iterdir():
                if not day_dir.is_dir():
                    continue
                try:
                    day = datetime.strptime(day_dir.name, "%Y-%m-%d").date()
                except ValueError:
                    continue
                if day >= cutoff:
                    continue
                try:
                    shutil.rmtree(day_dir)
                    removed += 1
                except OSError as exc:
                    logger.warning("could not expire snapshots %s: %s",
                                   day_dir, exc)
            try:
                device_dir.rmdir()
            except OSError:
                pass
        return removed

    _COLS = ("event_id", "event_type", "camera_id", "room_name", "zone_name",
             "timestamp", "snapshot_path", "track_id",
             "severity", "title", "message")

    def recent(self, limit: int = 50,
               camera_id: str | None = None) -> list[dict]:
        sql = "SELECT " + ", ".join(self._COLS) + " FROM events"
        params: tuple = ()
        if camera_id:
            sql += " WHERE camera_id=?"
            params = (camera_id,)
        sql += " ORDER BY timestamp DESC LIMIT ?"
        params += (int(limit),)
        return [dict(zip(self._COLS, row))
                for row in self._store.fetchall(sql, params)]

    def snapshot_path(self, event_id: str) -> str | None:
        rows = self._store.fetchall(
            "SELECT snapshot_path FROM events WHERE event_id=?", (event_id,))
        return rows[0][0] if rows and rows[0][0] else None
