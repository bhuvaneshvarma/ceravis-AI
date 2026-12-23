from __future__ import annotations

import logging
import queue
import random
import threading
import time
import uuid
from collections import OrderedDict
from pathlib import Path

from config.settings import settings
from integration import call_log
from integration.ceravis_api import (
    CeravisApiError, alert_id_of, is_configured, on_reachable, save_alert,
    save_snapshot, save_snapshot_video,
)
from storage.outbox_store import (LANES, MEDIA_KINDS, PRIORITY_ALERT, PRIORITY_AMBIENT,
                                  OutboxStore, lane_of)


logger = logging.getLogger("outbox")

_ATTENTION_STATUSES = {400, 401, 403, 404, 413, 422}

_OVERLOAD_STATUSES = {429, 502, 503, 504}


def _refused(status: int | None) -> bool:
    return status is not None and 400 <= status < 500 and status not in (408, 429)


_RETIRED_KINDS = {"recordingEvent"}

_WORKERS = {"alarm": 2, "ambient": 2}
_AMBIENT_MAX_WAITING = 8
_ALERT_IDS_KEPT = 256


class _Upload:
    __slots__ = ("job_id", "kind", "payload", "label", "priority", "media",
                 "part", "depends_on", "children")

    def __init__(self, kind: str, payload: dict, label: str, priority: int, *,
                 media=None, part: str | None = None,
                 depends_on: str | None = None) -> None:
        self.job_id = uuid.uuid4().hex
        self.kind, self.payload, self.label = kind, payload, label
        self.priority, self.media, self.part = priority, media, part
        self.depends_on = depends_on
        self.children: list[_Upload] = []

    @property
    def lane(self) -> str:
        return lane_of(self.kind, self.part)


class _Refusal:
    __slots__ = ("job_id", "refusing", "probes", "until")

    def __init__(self, job_id: str) -> None:
        self.job_id = job_id
        self.refusing = False
        self.probes = 0
        self.until = 0.0


class OutboxSender:
    def __init__(self, outbox: OutboxStore) -> None:
        self._outbox = outbox
        self._outbox.set_drop_listener(self._log_drop)
        self._running = False
        self._threads: list[threading.Thread] = []
        self._work = {cls: queue.Queue() for cls in _WORKERS}
        self._lock = threading.Lock()
        self._live: dict[str, _Upload] = {}
        self._alert_ids: OrderedDict = OrderedDict()
        self._wake = threading.Event()
        self._kept = True
        self._paused_until = 0.0
        self._failures = 0
        self._last_drained = 0.0
        self._trimmed_at = 0.0
        self._problem: str | None = None
        self._refusals: dict[str, _Refusal] = {}

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._outbox.wake_all()
        on_reachable(self.kick)
        for cls, n in _WORKERS.items():
            for i in range(n):
                self._spawn(self._worker, self._work[cls], f"cloud-send-{cls}-{i}")
        self._spawn(self._drain, None, "cloud-outbox-drain")
        logger.info("Cloud uploads on — sent live; %d kept on the SSD from "
                    "before", self._outbox.stats()["pending"])

    def _spawn(self, target, arg, name: str) -> None:
        thread = threading.Thread(target=target,
                                  args=() if arg is None else (arg,),
                                  daemon=True, name=name)
        self._threads.append(thread)
        thread.start()

    def stop(self) -> None:
        self._running = False
        self._wake.set()
        for work in self._work.values():
            while True:
                try:
                    self._keep(work.get_nowait(), "not sent before shutdown")
                except queue.Empty:
                    break

    def join(self, timeout: float | None = None) -> None:
        end = None if timeout is None else time.monotonic() + timeout
        for thread in self._threads:
            thread.join(None if end is None else max(0.0, end - time.monotonic()))
        with self._lock:
            left = list(self._live.values())
        for up in left:
            if up.job_id in self._live:
                self._keep(up, "in flight at shutdown")

    def kick(self) -> None:
        if not (self._running and self._kept) or self._problem is None:
            return
        self._paused_until, self._failures = 0.0, 0
        self._wake_open_lanes()

    def queue_alert(self, alert_type: str, message: str, *,
                    priority: int = PRIORITY_ALERT) -> str:
        return self._raise(_Upload(
            "saveAlert", {"alert_type": alert_type, "message": message},
            f"{alert_type} · {message}", priority))

    def queue_snapshot(self, text: str, camera_number: str, *,
                       image: bytes | None = None, image_path=None,
                       category: str | None = None, depends_on: str | None = None,
                       priority: int = PRIORITY_AMBIENT) -> str | None:
        media = Path(image_path) if image_path is not None else image
        return self._queue_media("saveSnapshot", "image", media, text, camera_number,
                                 category, depends_on, priority)

    def queue_snapshot_video(self, text: str, camera_number: str, video: bytes, *,
                             category: str | None = None, depends_on: str | None = None,
                             priority: int = PRIORITY_AMBIENT) -> str | None:
        return self._queue_media("saveSnapshotVideo", "video", video, text, camera_number,
                                 category, depends_on, priority)

    def _queue_media(self, kind: str, part: str, media, text: str, camera_number: str,
                     category: str | None, depends_on: str | None,
                     priority: int) -> str | None:
        if not media:
            return None
        return self._raise(_Upload(
            kind, {"text": text, "camera_number": camera_number, "category": category},
            text, priority, media=media, part=part, depends_on=depends_on))

    def _raise(self, up: _Upload) -> str:
        with self._lock:
            parent = self._live.get(up.depends_on) if up.depends_on else None
            self._live[up.job_id] = up
            if parent is not None:
                parent.children.append(up)
                return up.job_id
        if not self._running:
            self._keep(up, "sending is stopped")
        elif up.depends_on and self._kept_job(up.depends_on):
            self._keep(up, "its alert is kept on the SSD")
        else:
            if up.depends_on:
                up.payload["alert_id"] = self._alert_id(up.depends_on)
            self._dispatch(up)
        return up.job_id

    def _dispatch(self, up: _Upload) -> None:
        if up.priority >= PRIORITY_ALERT:
            self._work["alarm"].put(up)
        elif self._problem is not None or time.monotonic() < self._paused_until:
            self._keep(up, "app server unavailable — kept until it answers")
        elif self._is_refusing(up.lane):
            self._keep(up, f"the app server is refusing {up.lane} uploads — kept, "
                           "probed one at a time")
        elif self._work["ambient"].qsize() >= _AMBIENT_MAX_WAITING:
            self._keep(up, "photos are waiting for the server — kept")
        else:
            self._work["ambient"].put(up)

    def _worker(self, work: queue.Queue) -> None:
        while self._running:
            try:
                up = work.get(timeout=1.0)
            except queue.Empty:
                continue
            if not self._running:
                self._keep(up, "not sent before shutdown")
                continue
            try:
                media = up.media.read_bytes() if isinstance(up.media, Path) else up.media
                result = self._call(up.kind, up.payload, media, up.part, up.job_id)
            except Exception as exc:               # noqa: BLE001
                self._keep(up, exc)
                continue
            self._recovered(up.lane)
            self._finish(up, result)

    def _finish(self, up: _Upload, alert_id=None, kept: bool = False) -> None:
        with self._lock:
            self._live.pop(up.job_id, None)
            if up.kind == "saveAlert" and not kept:
                self._alert_ids[up.job_id] = alert_id
                while len(self._alert_ids) > _ALERT_IDS_KEPT:
                    self._alert_ids.popitem(last=False)
            children, up.children = up.children, []
        for child in children:
            if kept or not self._running:
                self._keep(child, "its alert is kept on the SSD")
            else:
                child.payload["alert_id"] = alert_id
                self._dispatch(child)

    def _keep(self, up: _Upload, why) -> None:
        media = up.media
        job_id = self._outbox.enqueue(
            up.kind, up.payload, label=up.label, priority=up.priority,
            blob=media if isinstance(media, bytes) else None,
            blob_file=media if isinstance(media, Path) else None,
            blob_part=up.part, blob_ext="mp4" if up.part == "video" else "jpg",
            depends_on=up.depends_on, job_id=up.job_id)
        if job_id is not None:
            self._kept = True
            if isinstance(why, Exception):
                self._failed(job_id, 0, why, alarm=up.priority >= PRIORITY_ALERT,
                             lane=up.lane)
            call_log.record(up.kind, True, label=up.label, direction="out",
                            state="queued")
            self._wake.set()
        self._finish(up, kept=True)

    def _drain(self) -> None:
        while self._running:
            wait = settings.outbox_poll_secs
            try:
                wait = self._drain_tick()
            except Exception:
                logger.exception("outbox: drain tick failed")
            if wait <= 0:
                continue
            self._wake.wait(timeout=wait)
            self._wake.clear()

    def _drain_tick(self) -> float:
        self._trim_periodically()
        if not is_configured():
            return settings.outbox_poll_secs
        mono = time.monotonic()
        if self._paused_until > mono:
            return self._paused_until - mono
        now = time.time()
        held = self._held_lanes(mono)
        job = self._outbox.next_ready(now, skip_lanes=held)
        if job is None:
            due_at = self._outbox.next_due_at(skip_lanes=held)
            if due_at is None and not held:
                self._kept = self._outbox.stats()["pending"] > 0
                return settings.outbox_poll_secs
            waits = [settings.outbox_poll_secs] + [until - mono for until in held.values()]
            if due_at is not None:
                waits.append(due_at - now)
            return max(0.05, min(waits))
        if job["priority"] < PRIORITY_ALERT and job["kind"] not in _RETIRED_KINDS:
            gap = self._last_drained + settings.outbox_bulk_min_interval_secs - mono
            if gap > 0:
                return gap
        self._deliver(job)
        return 0.0

    def _trim_periodically(self) -> None:
        now = time.monotonic()
        if now - self._trimmed_at >= 60.0:
            self._trimmed_at = now
            self._outbox.trim()

    def _deliver(self, job: dict) -> None:
        if job["kind"] in _RETIRED_KINDS:
            self._outbox.mark_dead(
                job["job_id"],
                f"{job['kind']} is no longer sent from the outbox — moved to the "
                "best-effort reporter (integration/recording_events.py)")
            return
        self._last_drained = time.monotonic()
        lane = lane_of(job["kind"], job["blob_part"])
        call_log.quiet_retries(self._problem is not None or self._is_refusing(lane))
        payload = dict(job["payload"])
        try:
            media = self._outbox.blob(job) if job["kind"] in MEDIA_KINDS else None
            if payload.get("alert_id") is None:
                payload["alert_id"] = self._alert_id(job.get("depends_on"))
            result = self._call(job["kind"], payload, media, job["blob_part"],
                                job["job_id"])
        except Exception as exc:                   # noqa: BLE001
            self._failed(job["job_id"], job["attempts"], exc,
                         alarm=job["priority"] >= PRIORITY_ALERT, lane=lane)
            return
        self._outbox.mark_sent(job["job_id"], result)
        self._recovered(lane)

    @staticmethod
    def _call(kind: str, payload: dict, media, part, key: str) -> int | None:
        if kind == "saveAlert":
            return alert_id_of(save_alert(payload["alert_type"], payload["message"],
                                          idempotency_key=key))
        if kind in MEDIA_KINDS:
            if not media:
                raise CeravisApiError("media body missing")
            text, camera = payload.get("text") or "", payload.get("camera_number") or ""
            linked = dict(alert_id=payload.get("alert_id"),
                          category=payload.get("category"), idempotency_key=key)
            if part == "video":
                save_snapshot_video(text, camera, video=media, **linked)
            else:
                save_snapshot(text, camera, image=media, **linked)
            return None
        raise CeravisApiError(f"unknown upload kind {kind!r}")

    def _alert_id(self, parent: str | None):
        if not parent:
            return None
        with self._lock:
            if parent in self._alert_ids:
                return self._alert_ids[parent]
        row = self._outbox.job(parent)
        return row["result_id"] if row else None

    def _kept_job(self, job_id: str) -> bool:
        row = self._outbox.job(job_id)
        return bool(row and row["state"] == "pending")

    def _failed(self, job_id: str, attempts: int, exc: Exception, *,
                alarm: bool, lane: str) -> None:
        if not isinstance(exc, CeravisApiError):
            logger.error("outbox: upload raised %r — kept, will retry", exc)
            exc = CeravisApiError(f"internal error: {exc}")
        status = exc.status
        refused = _refused(status)
        cap = (settings.outbox_rejected_backoff_max_secs if refused
               else settings.outbox_backoff_max_secs)
        delay = (min(settings.outbox_backoff_base_secs * (2 ** attempts), cap)
                 * random.uniform(0.8, 1.2))
        self._outbox.mark_retry(job_id, str(exc), time.time() + delay)
        if status in _ATTENTION_STATUSES:
            self._outbox.flag_attention(status, str(exc))
        if refused:
            self._refused(lane, job_id, status)
            return
        if status is None or status in _OVERLOAD_STATUSES:
            self._failures += 1
            pause = exc.retry_after
            if pause is None:
                pause = settings.outbox_backoff_base_secs * (2 ** (self._failures - 1))
            cap = (settings.outbox_overload_pause_max_urgent_secs if alarm
                   else settings.outbox_overload_pause_max_secs)
            mono = time.monotonic()
            until = mono + min(pause, cap)
            active = self._paused_until > mono
            self._paused_until = (min(self._paused_until, until)
                                  if alarm and active else until)
        problem = "offline" if status is None else "overloaded"
        if self._problem != problem:
            self._problem = problem
            kept = self._outbox.stats()["pending"]
            if problem == "offline":
                logger.warning("outbox: app server unreachable — %d upload(s) kept "
                               "on the SSD, sent when it answers again", kept)
            else:
                logger.warning("outbox: app server overloaded (HTTP %s) — %d kept, "
                               "probed one at a time", status, kept)

    def _refused(self, lane: str, job_id: str, status: int) -> None:
        with self._lock:
            r = self._refusals.get(lane)
            if r is None:
                self._refusals[lane] = _Refusal(job_id)
                return
            if not r.refusing and r.job_id == job_id:
                return
            began = not r.refusing
            r.refusing = True
            r.probes += 1
            r.until = time.monotonic() + min(
                settings.outbox_backoff_base_secs * (2 ** (r.probes - 1)),
                settings.outbox_rejected_pause_max_secs)
        if began:
            logger.warning("outbox: app server refusing %s uploads (HTTP %s) — "
                           "those are kept and retried one at a time, the other "
                           "uploads go on; nothing is dropped (%d kept)",
                           lane, status, self._outbox.stats()["pending"])

    def _recovered(self, lane: str) -> None:
        self._failures = 0
        with self._lock:
            r = self._refusals.pop(lane, None)
            none_refused = not self._refusals
        if none_refused:
            self._outbox.clear_attention()
        if r is not None and r.refusing:
            self._outbox.wake_all([lane])
            self._wake.set()
            logger.info("outbox: app server accepting %s uploads again — sending "
                        "the kept ones", lane)
        if self._problem is not None:
            self._problem = None
            self._paused_until = 0.0
            self._wake_open_lanes()
            logger.info("outbox: app server accepting again — sending %d kept "
                        "upload(s)", self._outbox.stats()["pending"])

    def _is_refusing(self, lane: str) -> bool:
        r = self._refusals.get(lane)
        return r is not None and r.refusing

    def _held_lanes(self, mono: float) -> dict[str, float]:
        with self._lock:
            return {lane: r.until for lane, r in self._refusals.items()
                    if r.refusing and r.until > mono}

    def _wake_open_lanes(self) -> None:
        with self._lock:
            refusing = {lane for lane, r in self._refusals.items() if r.refusing}
            alone = [r.job_id for r in self._refusals.values() if not r.refusing]
        lanes = [lane for lane in LANES if lane not in refusing]
        if lanes:
            self._outbox.wake_all(None if len(lanes) == len(LANES) else lanes,
                                  skip_jobs=alone)
        self._wake.set()

    def _log_drop(self, job: dict, reason: str) -> None:
        call_log.record(job["kind"], False, label=job.get("label"),
                        direction="out", state="dropped", error=reason)
        logger.warning("outbox: dropped %s (%s) — %s", job["kind"],
                       job.get("label", "")[:80], reason)
