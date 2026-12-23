from __future__ import annotations

import json
import logging
import time
import uuid
from pathlib import Path
from typing import Callable

from common import clock
from config.settings import resolve_path, settings
from storage.sqlite_store import SqliteStore


logger = logging.getLogger("outbox")

PRIORITY_FALL = 3
PRIORITY_ALERT = 2
PRIORITY_AMBIENT = 1

MEDIA_KINDS = ("saveSnapshot", "saveSnapshotVideo")

LANES = ("alert", "still", "clip")
_LANE_SQL = ("(CASE WHEN kind='saveAlert' THEN 'alert' "
             "WHEN blob_part='video' THEN 'clip' ELSE 'still' END)")


def lane_of(kind: str, part: str | None) -> str:
    if kind == "saveAlert":
        return "alert"
    return "clip" if part == "video" else "still"


def _lanes_sql(lanes, *, keep: bool) -> tuple[str, tuple]:
    lanes = tuple(lanes or ())
    if not lanes:
        return "", ()
    marks = ",".join("?" * len(lanes))
    return f" AND {_LANE_SQL} {'' if keep else 'NOT '}IN ({marks})", lanes

STATE_PENDING = "pending"
STATE_DONE = "done"
STATE_DEAD = "dead"

_HISTORY_MAX_ROWS = 500
_SPOOL_SWEEP_SECS = 600.0
_SPOOL_ORPHAN_GRACE_SECS = 300.0


_SCHEMA = """
CREATE TABLE IF NOT EXISTS outbox (
    seq           INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id        TEXT NOT NULL UNIQUE,
    kind          TEXT NOT NULL,
    label         TEXT,
    priority      INTEGER NOT NULL DEFAULT 1,
    state         TEXT NOT NULL DEFAULT 'pending',
    created_at    TEXT NOT NULL,
    created_epoch REAL NOT NULL,
    payload       TEXT NOT NULL,
    blob_path     TEXT,
    blob_part     TEXT,
    blob_bytes    INTEGER NOT NULL DEFAULT 0,
    depends_on    TEXT,
    attempts      INTEGER NOT NULL DEFAULT 0,
    next_attempt  REAL NOT NULL DEFAULT 0,
    last_error    TEXT,
    sent_at       TEXT,
    result_id     INTEGER,
    blob_owned    INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_outbox_next ON outbox(state, priority DESC, seq);
CREATE INDEX IF NOT EXISTS idx_outbox_dep ON outbox(depends_on);
DROP INDEX IF EXISTS idx_outbox_state;
"""

_COLS = ("seq", "job_id", "kind", "label", "priority", "state", "created_at",
         "created_epoch", "payload", "blob_path", "blob_part", "blob_bytes",
         "depends_on", "attempts", "next_attempt", "last_error", "sent_at",
         "result_id", "blob_owned")


class OutboxStore:
    def __init__(self, store: SqliteStore,
                 on_drop: Callable[[dict, str], None] | None = None) -> None:
        self._store = store
        self._on_drop = on_drop
        for stmt in _SCHEMA.strip().split(";"):
            stmt = stmt.strip()
            if stmt:
                self._store.execute(stmt)
        cols = {row[1] for row in self._store.fetchall("PRAGMA table_info(outbox)")}
        if "blob_owned" not in cols:
            self._store.execute(
                "ALTER TABLE outbox ADD COLUMN blob_owned INTEGER NOT NULL DEFAULT 1")
        self._spool = self._spool_dir()
        self._swept_at = 0.0
        self._attention: dict | None = None
        self._recover()

    def set_drop_listener(self,
                          on_drop: Callable[[dict, str], None] | None) -> None:
        self._on_drop = on_drop

    def flag_attention(self, code, reason: str, label: str = "") -> None:
        if self._attention and self._attention.get("code") == code:
            return
        self._attention = {"code": code, "reason": (reason or "")[:200],
                           "label": (label or "")[:120], "since": clock.now_iso()}
        logger.warning("outbox: NEEDS ATTENTION — server rejecting uploads "
                       "(HTTP %s): %s", code, reason)

    def clear_attention(self) -> None:
        if self._attention is not None:
            logger.info("outbox: needs-attention cleared — uploads accepted again")
            self._attention = None

    @staticmethod
    def _spool_dir() -> Path:
        spool = resolve_path(settings.data_dir) / "outbox"
        spool.mkdir(parents=True, exist_ok=True)
        return spool

    def _media_path(self, job: dict) -> Path | None:
        if not job.get("blob_path"):
            return None
        return (self._spool / job["blob_path"] if job.get("blob_owned", 1)
                else Path(job["blob_path"]))

    def _recover(self) -> None:
        pending = self.stats()["pending"]
        if pending:
            logger.info("outbox: %d upload(s) waiting from a previous run",
                        pending)
        self._sweep_spool(force=True)

    def _sweep_spool(self, force: bool = False) -> None:
        now = time.monotonic()
        if not force and now - self._swept_at < _SPOOL_SWEEP_SECS:
            return
        self._swept_at = now
        known = {row[0] for row in self._store.fetchall(
            "SELECT blob_path FROM outbox WHERE blob_path IS NOT NULL AND blob_owned=1")}
        settled = time.time() - _SPOOL_ORPHAN_GRACE_SECS
        freed = files = 0
        for f in self._spool.glob("*"):
            if not f.is_file() or f.name in known:
                continue
            try:
                stat = f.stat()
                if stat.st_mtime > settled:
                    continue
                f.unlink()
                freed += stat.st_size
                files += 1
            except OSError:
                pass
        if files:
            logger.info("outbox: reclaimed %d orphaned media file(s), %.1f MB",
                        files, freed / 1e6)

    def enqueue(self, kind: str, payload: dict, *, label: str = "",
                priority: int = PRIORITY_AMBIENT, blob: bytes | None = None,
                blob_file: str | Path | None = None,
                blob_part: str | None = None, blob_ext: str = "bin",
                depends_on: str | None = None,
                job_id: str | None = None) -> str | None:
        job_id = job_id or uuid.uuid4().hex
        priority = self._capped_priority(priority, depends_on)
        media, size, owned = None, 0, 1
        try:
            if blob_file is not None:
                path = Path(blob_file).resolve()
                media, size, owned = str(path), path.stat().st_size, 0
            elif blob:
                f = self._spool / f"{job_id}.{blob_ext}"
                f.write_bytes(blob)
                media, size = f.name, len(blob)
            self._store.execute(
                """INSERT INTO outbox
                   (job_id, kind, label, priority, state, created_at,
                    created_epoch, payload, blob_path, blob_part, blob_bytes,
                    depends_on, blob_owned)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (job_id, kind, (label or "")[:300], int(priority), STATE_PENDING,
                 clock.now_iso(), time.time(), json.dumps(payload, default=str),
                 media, blob_part if media else None, size, depends_on, owned))
        except Exception:
            logger.exception("outbox: enqueue failed (%s)", kind)
            if media and owned:
                self._unlink(media)
            return None
        self.trim()
        return job_id

    def _capped_priority(self, priority: int, depends_on: str | None) -> int:
        if not depends_on:
            return int(priority)
        rows = self._store.fetchall(
            "SELECT priority FROM outbox WHERE job_id=?", (depends_on,))
        return min(int(priority), int(rows[0][0])) if rows else int(priority)

    def enqueue_alert(self, alert_type: str, message: str,
                      *, label: str = "",
                      priority: int = PRIORITY_ALERT) -> str | None:
        return self.enqueue(
            "saveAlert",
            {"alert_type": alert_type, "message": message},
            label=label or f"{alert_type} · {message}",
            priority=priority)

    def enqueue_snapshot(self, text: str, camera_number: str, *,
                         image: bytes | None = None,
                         video: bytes | None = None,
                         image_path: str | Path | None = None,
                         category: str | None = None,
                         depends_on: str | None = None,
                         priority: int = PRIORITY_AMBIENT) -> str | None:
        if sum(x is not None for x in (image, video, image_path)) > 1:
            raise ValueError("outbox: one media part per snapshot job")
        part = "video" if video else "image" if (image or image_path) else None
        if part is None:
            return None
        return self.enqueue(
            "saveSnapshotVideo" if part == "video" else "saveSnapshot",
            {"text": text, "camera_number": camera_number, "category": category},
            label=text, priority=priority, blob=image or video,
            blob_file=image_path, blob_part=part,
            blob_ext="jpg" if part == "image" else "mp4", depends_on=depends_on)

    @staticmethod
    def _row(row: tuple | None) -> dict | None:
        if row is None:
            return None
        job = dict(zip(_COLS, row))
        try:
            job["payload"] = json.loads(job["payload"])
        except (TypeError, ValueError):
            job["payload"] = {}
        return job

    def head(self) -> dict | None:
        rows = self._store.fetchall(
            "SELECT " + ", ".join(_COLS) +
            " FROM outbox WHERE state=? ORDER BY priority DESC, seq ASC LIMIT 1",
            (STATE_PENDING,))
        return self._row(rows[0] if rows else None)

    _DEP_READY = ("(depends_on IS NULL OR depends_on NOT IN "
                  "(SELECT job_id FROM outbox WHERE state=?))")

    def next_ready(self, now: float | None = None,
                   skip_lanes=()) -> dict | None:
        now = time.time() if now is None else now
        lanes, args = _lanes_sql(skip_lanes, keep=False)
        rows = self._store.fetchall(
            "SELECT " + ", ".join(_COLS) + " FROM outbox "
            f"WHERE state=? AND next_attempt<=? AND {self._DEP_READY}{lanes} "
            "ORDER BY priority DESC, seq ASC LIMIT 1",
            (STATE_PENDING, now, STATE_PENDING) + args)
        return self._row(rows[0] if rows else None)

    def next_due_at(self, skip_lanes=()) -> float | None:
        lanes, args = _lanes_sql(skip_lanes, keep=False)
        rows = self._store.fetchall(
            "SELECT MIN(next_attempt) FROM outbox "
            f"WHERE state=? AND {self._DEP_READY}{lanes}",
            (STATE_PENDING, STATE_PENDING) + args)
        return rows[0][0] if rows and rows[0][0] is not None else None

    def wake_all(self, lanes=None, skip_jobs=()) -> None:
        where, args = _lanes_sql(lanes, keep=True)
        skip = tuple(skip_jobs)
        if skip:
            where += f" AND job_id NOT IN ({','.join('?' * len(skip))})"
        self._store.execute(
            f"UPDATE outbox SET next_attempt=0 WHERE state=? AND next_attempt>0{where}",
            (STATE_PENDING,) + args + skip)

    def job(self, job_id: str) -> dict | None:
        rows = self._store.fetchall(
            "SELECT " + ", ".join(_COLS) + " FROM outbox WHERE job_id=?",
            (job_id,))
        return self._row(rows[0] if rows else None)

    def blob(self, job: dict) -> bytes | None:
        path = self._media_path(job)
        if path is None:
            return None
        try:
            return path.read_bytes()
        except OSError:
            logger.warning("outbox: media missing for %s (%s)", job["job_id"], path)
            return None

    def stats(self) -> dict:
        out = {"pending": 0, "sent": 0, "dropped": 0, "pending_bytes": 0,
               "pending_alerts": 0, "next_priority": None,
               "oldest_pending_at": None, "oldest_pending_age_secs": None,
               "attempts_on_head": 0, "last_error": None,
               "attention": self._attention,
               "window_hours": round(settings.outbox_window_secs / 3600.0, 1),
               "max_items": settings.outbox_max_items}
        try:
            for state, n, nbytes in self._store.fetchall(
                    "SELECT state, COUNT(*), COALESCE(SUM(blob_bytes),0) "
                    "FROM outbox GROUP BY state"):
                if state == STATE_PENDING:
                    out["pending"] = n
                    out["pending_bytes"] = int(nbytes)
                elif state == STATE_DONE:
                    out["sent"] = n
                elif state == STATE_DEAD:
                    out["dropped"] = n
            rows = self._store.fetchall(
                "SELECT COUNT(*) FROM outbox WHERE state=? AND priority>=?",
                (STATE_PENDING, PRIORITY_ALERT))
            out["pending_alerts"] = rows[0][0] if rows else 0
            rows = self._store.fetchall(
                "SELECT created_at, created_epoch FROM outbox WHERE state=? "
                "ORDER BY created_epoch ASC LIMIT 1", (STATE_PENDING,))
            if rows:
                out["oldest_pending_at"] = rows[0][0]
                out["oldest_pending_age_secs"] = round(
                    max(0.0, time.time() - rows[0][1]), 1)
            head = self.head()
            if head:
                out["next_priority"] = head["priority"]
                out["attempts_on_head"] = head["attempts"]
                out["last_error"] = head["last_error"]
        except Exception:
            logger.exception("outbox: stats failed")
        return out

    def recent(self, limit: int = 50) -> list[dict]:
        cols = ("seq", "job_id", "kind", "label", "priority", "state",
                "created_at", "blob_part", "blob_bytes", "depends_on",
                "attempts", "last_error", "sent_at", "result_id")
        rows = self._store.fetchall(
            "SELECT " + ", ".join(cols) + " FROM outbox ORDER BY seq DESC "
            "LIMIT ?", (max(int(limit), 1),))
        return [dict(zip(cols, r)) for r in rows]

    def mark_sent(self, job_id: str, result_id: int | None = None) -> None:
        self._release_blob(job_id)
        self._store.execute(
            "UPDATE outbox SET state=?, sent_at=?, last_error=NULL, result_id=? "
            "WHERE job_id=?",
            (STATE_DONE, clock.now_iso(), result_id, job_id))

    def mark_retry(self, job_id: str, error: str, next_attempt: float) -> None:
        self._store.execute(
            "UPDATE outbox SET attempts=attempts+1, next_attempt=?, last_error=? "
            "WHERE job_id=?",
            (float(next_attempt), (error or "")[:300], job_id))

    def mark_dead(self, job_id: str, error: str) -> None:
        job = self.job(job_id)
        self._release_blob(job_id)
        self._store.execute(
            "UPDATE outbox SET state=?, last_error=? WHERE job_id=?",
            (STATE_DEAD, (error or "")[:300], job_id))
        if job and self._on_drop:
            try:
                self._on_drop(job, error)
            except Exception:
                logger.exception("outbox: drop callback failed")

    def _release_blob(self, job_id: str) -> None:
        rows = self._store.fetchall(
            "SELECT blob_path, blob_owned FROM outbox WHERE job_id=?", (job_id,))
        if rows and rows[0][0]:
            if rows[0][1]:
                self._unlink(rows[0][0])
            self._store.execute(
                "UPDATE outbox SET blob_path=NULL WHERE job_id=?", (job_id,))

    def _unlink(self, rel: str) -> None:
        try:
            (self._spool / rel).unlink()
        except OSError:
            pass

    def trim(self) -> None:
        try:
            self._expire_old()
            self._enforce_caps()
            self._prune_history()
            self._sweep_spool()
        except Exception:
            logger.exception("outbox: trim failed")

    def _expire_old(self) -> None:
        window = max(60.0, settings.outbox_window_secs)
        span = (f"{window / 3600:.0f}h" if window >= 3600
                else f"{window / 60:.0f} min")
        rows = self._store.fetchall(
            "SELECT job_id FROM outbox WHERE state=? AND created_epoch<?",
            (STATE_PENDING, time.time() - window))
        for (job_id,) in rows:
            self.mark_dead(job_id,
                           f"dropped — older than the {span} upload window")

    def _enforce_caps(self) -> None:
        max_bytes = settings.outbox_max_blob_mb * 1024 * 1024
        while True:
            rows = self._store.fetchall(
                "SELECT COUNT(*), COALESCE(SUM(CASE WHEN blob_owned=1 "
                "THEN blob_bytes ELSE 0 END),0) FROM outbox WHERE state=?",
                (STATE_PENDING,))
            count, nbytes = (rows[0] if rows else (0, 0))
            over_count = count - settings.outbox_max_items
            over_bytes = nbytes - max_bytes
            if over_count <= 0 and over_bytes <= 0:
                return
            victim = self._pick_victim()
            if not victim:
                return
            reason = (f"dropped — upload queue full ({count} waiting, cap "
                      f"{settings.outbox_max_items})" if over_count > 0 else
                      f"dropped — upload spool full "
                      f"({nbytes / 1e6:.0f} MB, cap {settings.outbox_max_blob_mb:.0f} MB)")
            self.mark_dead(victim, reason)

    def _pick_victim(self) -> str | None:
        order = "ORDER BY priority ASC, seq ASC LIMIT 1"
        for clause in ("AND job_id NOT IN (SELECT depends_on FROM outbox "
                       "WHERE state=? AND depends_on IS NOT NULL) ", ""):
            params = (STATE_PENDING, STATE_PENDING) if clause else (STATE_PENDING,)
            rows = self._store.fetchall(
                f"SELECT job_id FROM outbox WHERE state=? {clause}{order}",
                params)
            if rows:
                return rows[0][0]
        return None

    _DELETABLE = ("state IN (?,?) AND job_id NOT IN "
                  "(SELECT depends_on FROM outbox "
                  " WHERE state=? AND depends_on IS NOT NULL)")

    def _prune_history(self) -> None:
        cutoff = time.time() - max(60.0, settings.outbox_history_secs)
        base = (STATE_DONE, STATE_DEAD, STATE_PENDING)
        self._store.execute(
            f"DELETE FROM outbox WHERE {self._DELETABLE} AND created_epoch<?",
            base + (cutoff,))
        self._store.execute(
            f"DELETE FROM outbox WHERE {self._DELETABLE} AND seq NOT IN "
            f"(SELECT seq FROM outbox WHERE {self._DELETABLE} "
            f" ORDER BY seq DESC LIMIT ?)",
            base + base + (_HISTORY_MAX_ROWS,))
