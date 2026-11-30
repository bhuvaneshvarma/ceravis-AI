from __future__ import annotations

"""
Person-triggered local recording.

Watches the DetectionBuffer (the same YOLO output the tracker consumes) and
flips MediaMTX recording per camera:

    person detected on a camera  -> record ON  (MPEG-TS segments of the camera's
                                    MAIN stream at native quality — remux only,
                                    no re-encode, no second camera connection)
    nobody for POST_ROLL seconds -> record OFF

With the AI switched off by the operator (common/ai_switch.py) nothing detects
people, so every camera records continuously instead (owner, 2026-11-30).

Completely independent of alerts/snapshots — this is the playback archive the
ceravishealth frontend browses via /api/v1/recordings. Detections older than
a couple of poll intervals are treated as "nobody" (a camera the AI focus has
idled produces no fresh results, so its recording winds down naturally).
"""

import json
import logging
import shutil
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path

from config.settings import resolve_path, settings
from config.camera_config import CameraConfig
from detection.detection_buffer import DetectionBuffer
from livestream import mediamtx_client
from common import ai_switch, clock
from livestream.mediamtx_client import (
    MediaMTXError, path_codec, record_path_name, recorded_path_names,
)


logger = logging.getLogger("media")

# a detection result older than this is stale — its camera counts as empty
_FRESH_SECS = 3.0

# codecs whose remuxed clips play back (H.265: on a PC, not in most browsers)
_PLAYABLE = ("h264", "h265", "hevc")

# how often to re-ask what codec a camera is really sending, so a camera
# reconfigured while we run starts (or stops) being recorded on its own
_CODEC_RECHECK_SECS = 60.0

# how often to re-ask whether the media backbone is answering. Recording IS
# MediaMTX's job, so when it is down there is nothing to flip — we idle and
# pick straight back up when it returns, with no restart.
_BACKBONE_RECHECK_SECS = 5.0


def _record_root() -> Path:
    return resolve_path(settings.record_dir)


class RecordingController:
    def __init__(self, detections: DetectionBuffer, frame_buffer=None) -> None:
        self._detections = detections
        self._cameras = CameraConfig()
        self._running = False
        self._thread: threading.Thread | None = None
        self._recording: dict[str, bool] = {}      # camera_id -> currently recording
        self._last_person: dict[str, float] = {}   # camera_id -> monotonic time
        # Recording-trigger precision (see _qualifying_person + _present): a
        # rolling window of "did a real-sized person qualify this poll" per
        # camera, so a phantom that flickers for a poll or two never opens a clip.
        # (Ignore-zone masking happens upstream in DetectionRunner, so excluded
        # boxes never reach this buffer at all.)
        self._qual_polls: dict[str, deque] = {}
        # Saves one annotated still when a clip opens (audit of what triggered
        # it). None frame_buffer or the setting off = no proof stills; recording
        # is completely unaffected either way. See recording/proof.py.
        from recording.proof import ProofWriter
        self._proof = ProofWriter(frame_buffer)
        # camera_id -> when its CURRENT recording state began (edge-local wall
        # clock). ONE fact with two readers: /recordings/status reports it as
        # `since`, and a "finalized" event uses it as the stretch's `start` (so
        # it repeats exactly what the "started" event sent and the two pair up).
        self._state_since: dict[str, datetime] = {}
        # Optional cloud reporter (the outbox sender), attached at boot AFTER
        # the outbox exists. None = nothing is reported and recording is
        # completely unaffected — this is a notification, never a dependency.
        self._event_sink = None
        # camera_id -> (checked_at_monotonic, is_h264). Recording is a REMUX, so
        # the clip inherits the camera's codec; see _recordable().
        self._codec_seen: dict[str, tuple[float, bool]] = {}
        # Live backbone health (None = not yet checked). Recording used to be
        # gated on a ONE-SHOT boot flag, so a MediaMTX that was merely LATE
        # left recording dead until someone restarted the service.
        self._backbone_ok: bool | None = None
        self._backbone_checked = 0.0
        # Runtime ON/OFF (monitor button) — persisted so a deliberate "stop
        # filling the disk" choice survives restarts. Default from the env.
        self._lock = threading.Lock()
        self._mode_file = resolve_path(settings.data_dir) / "recording_mode.json"
        self._enabled = self._load_enabled()

    # ---- runtime enable/disable (monitor button) ---------------------
    def _load_enabled(self) -> bool:
        if not self._mode_file.exists():
            return bool(settings.record_enabled)
        try:
            return bool(json.loads(self._mode_file.read_text())["enabled"])
        except Exception:
            logger.warning("unreadable %s — recording uses the default", self._mode_file,
                           exc_info=True)
            return bool(settings.record_enabled)

    def is_enabled(self) -> bool:
        with self._lock:
            return self._enabled

    def set_enabled(self, on: bool) -> bool:
        """Flip recording; turning OFF also stops every active recording now."""
        with self._lock:
            self._enabled = bool(on)
            try:
                self._mode_file.parent.mkdir(parents=True, exist_ok=True)
                self._mode_file.write_text(json.dumps({"enabled": self._enabled}))
            except Exception:
                logger.exception("recording mode persist failed")
        if not on:
            self._stop_all()
        logger.info("recording %s (runtime toggle)", "ENABLED" if on else "DISABLED")
        return self.is_enabled()

    def recording_now(self) -> list[str]:
        return [cam for cam, on in self._recording.items() if on]

    # ---- live health (status tooling) --------------------------------
    def health(self) -> list[dict]:
        """Per-camera recording health for the status tools. Verifies that a
        camera which SHOULD be recording is actually landing segments on disk —
        a camera flagged recording but producing no fresh file is a write fault
        (bad path, disk full, MediaMTX hiccup), the kind of silent failure an
        NVR alarms on."""
        out: list[dict] = []
        root = _record_root()
        for cam in self._cameras.get_all():
            path = record_path_name(cam)
            recording = self._recording.get(cam.camera_id, False)
            newest, count_1h, bytes_1h = self._segment_stats(root / path)
            age = (time.time() - newest) if newest else None
            # recording but no fresh segment within ~3 segment durations = fault
            gap_limit = max(30.0, settings.record_segment_secs * 3)
            writing_ok = (not recording) or (age is not None and age <= gap_limit)
            out.append({
                "camera_id": cam.camera_id,
                "path": path,
                "recording": recording,
                # False = deliberately NOT recording: the codec is unplayable
                "recordable": self._codec_seen.get(cam.camera_id, (0, True))[1],
                "newest_segment_age_secs": round(age, 1) if age is not None else None,
                "segments_last_hour": count_1h,
                "megabytes_last_hour": round(bytes_1h / 1e6, 1),
                "writing_ok": writing_ok,
            })
        return out

    # ---- start-up housekeeping ---------------------------------------
    def _prune_orphans(self) -> None:
        """Delete recording folders no live camera writes to any more.

        MediaMTX's `recordDeleteAfter` only expires footage under paths it
        currently knows about, so footage left behind when a path name changes
        (an earlier release recorded a separate `<cam>-rec-aac` sub-stream; a
        removed camera does the same) would sit on disk forever. Runs once at
        start-up, and deletes only a folder that BOTH no camera writes to and
        whose newest file is already past the retention window — so it can never
        touch footage still inside the window a viewer might be playing.

        Two guards make it safe rather than clever: a recorded path can contain
        a slash (the no-ffmpeg fallback records the live `<edge_id>/<cam>` path
        straight), so a top-level entry may be a PARENT of a live folder rather
        than a stale one — those are skipped whole, deliberately leaving any
        orphan nested inside them rather than risking a live tree."""
        root = _record_root()
        if not root.is_dir():
            return
        live: set[Path] = set()
        for cam in self._cameras.get_all():
            live |= {root / name for name in recorded_path_names(cam)}
        cutoff = time.time() - settings.record_retention_hours * 3600
        for folder in root.iterdir():
            if not folder.is_dir():
                continue
            # in use, or an ancestor of something in use
            if any(d == folder or folder in d.parents for d in live):
                continue
            newest, _, _ = self._segment_stats(folder)
            if newest is not None and newest > cutoff:
                continue                       # still inside the window — leave it
            try:
                shutil.rmtree(folder)
                logger.info("pruned orphaned recording folder: %s", folder.name)
            except OSError as exc:
                logger.warning("could not prune %s: %s", folder.name, exc)

    def _recordable(self, camera_id: str) -> bool:
        """Whether footage from this camera would be PLAYABLE if we wrote it.

        Recording is a straight remux, so a clip inherits the camera's codec.
        H.264 and H.265 are kept (H.265 plays on a PC — VLC, Windows with the
        HEVC extension — the owner's choice for the C260's 4K, 2026-11-30); any
        other codec (MJPEG, an unknown one) is not recorded, loudly, rather than
        burning disk on footage nobody can open.

        The codec is re-checked periodically rather than once at start-up: a
        camera can be reconfigured while we are running, and the answer should
        follow it without a restart. An unknown codec (path not ready yet) counts
        as recordable — never withhold footage on missing information."""
        now = time.monotonic()
        seen = self._codec_seen.get(camera_id)
        if seen and (now - seen[0]) < _CODEC_RECHECK_SECS:
            return seen[1]
        codec = path_codec(camera_id)
        ok = codec is None or codec in _PLAYABLE
        if not seen or seen[1] != ok:
            if ok:
                logger.info("camera=%s codec=%s — recording enabled",
                            camera_id, codec or "unknown")
            else:
                logger.warning(
                    "camera=%s streams %s — NOT recording it. Clips are remuxed "
                    "as-is and %s footage could not be played back. Point this "
                    "camera at an H.264 or H.265 profile.",
                    camera_id, codec.upper(), codec.upper())
        self._codec_seen[camera_id] = (now, ok)
        return ok

    @staticmethod
    def _segment_stats(folder: Path) -> tuple[float | None, int, int]:
        """(newest_mtime_epoch|None, count_last_hour, bytes_last_hour) for a
        recorded path's segment files."""
        try:
            files = list(folder.glob("*.mp4")) + list(folder.glob("*.ts"))
        except OSError:
            return None, 0, 0
        if not files:
            return None, 0, 0
        hour_ago = time.time() - 3600
        newest = 0.0
        count = 0
        total = 0
        for f in files:
            try:
                stat = f.stat()
            except OSError:
                continue
            newest = max(newest, stat.st_mtime)
            if stat.st_mtime >= hour_ago:
                count += 1
                total += stat.st_size
        return (newest or None), count, total

    def start(self) -> None:
        for step in (self._prune_orphans,):
            try:
                step()
            except Exception:                  # housekeeping never blocks start
                logger.exception("recording start-up check failed: %s", step.__name__)
        self._running = True
        self._thread = threading.Thread(
            target=self._run, daemon=True, name="recording-controller")
        self._thread.start()
        logger.info("Recording on person detection — native main stream, %ds "
                    "segments, %.0fs post-roll, keep %dh, enabled=%s",
                    settings.record_segment_secs, settings.record_post_roll_secs,
                    settings.record_retention_hours, self.is_enabled())

    def stop(self) -> None:
        self._running = False

    def join(self, timeout: float | None = None) -> None:
        if self._thread:
            self._thread.join(timeout)

    # ---- loop ----------------------------------------------------------
    def _run(self) -> None:
        while self._running:
            try:
                if not self.is_enabled():
                    self._stop_all()          # idempotent — no-op once all off
                elif self._backbone_up():
                    self._tick()
            except Exception:
                logger.exception("recording tick failed")
            time.sleep(settings.record_poll_secs)
        self._stop_all()                       # service stopping — close segments

    def _backbone_up(self) -> bool:
        """Is MediaMTX answering? Throttled, because this runs every poll.

        On the DOWN edge the per-camera record flags are forgotten: MediaMTX
        resets every path to `record: no` when it restarts, so our cached view
        would otherwise say "already recording" and we would never re-issue the
        flip. Clearing it makes the recovery self-healing instead of silent."""
        now = time.monotonic()
        if (self._backbone_ok is not None
                and (now - self._backbone_checked) < _BACKBONE_RECHECK_SECS):
            return self._backbone_ok
        self._backbone_checked = now
        up = mediamtx_client.is_up()
        if up != self._backbone_ok:
            if up:
                logger.info("recording: media backbone is up — recording active")
            else:
                self._recording.clear()       # MediaMTX forgot the flags; so do we
                logger.warning(
                    "recording: media backbone is DOWN — recording PAUSED and "
                    "will resume by itself when MediaMTX answers. Why it died: "
                    "data/mediamtx.log")
            self._backbone_ok = up
        return up

    def _stop_all(self) -> None:
        for cam, on in list(self._recording.items()):
            if on:
                self._set(cam, False)
        self._last_person.clear()
        self._qual_polls.clear()               # reset the persistence window

    def _qualifying_person(self, cam: str, result) -> bool:
        """Is there a box in this result plausibly big enough to be a REAL person
        — not a person on a distant TV/monitor, a framed photo, or a tiny
        reflection? The box must cover >= record_min_person_area_frac of the
        frame AREA (not height, so a FALLEN, horizontal person still passes).
        Confidence is already applied upstream at detection, and drawn ignore
        regions (TV/photo/mirror) are already masked in DetectionRunner, so this
        need only judge size.

        Frame size unknown (older producer) -> the size gate is skipped rather
        than withholding footage on missing information."""
        fa = float(result.frame_w) * float(result.frame_h)
        min_area = settings.record_min_person_area_frac * fa if fa > 0 else 0.0
        for d in result.detections:
            if d.bbox.area >= min_area:
                return True
        return False

    def _present(self, cam: str, qualifies: bool) -> bool:
        """PERSISTENCE: fold this poll's verdict into a rolling window and report
        whether a person is present — >= confirm qualifying polls out of the last
        `window`. A phantom that flickers for a poll or two never reaches the bar;
        a real person builds to it in ~confirm*poll seconds. It only gates the
        START of a clip: once recording, each sustained poll keeps this true and
        post-roll is what ends the clip — the middle is never chopped."""
        win = max(1, settings.record_start_window_polls)
        need = max(1, settings.record_start_confirm_polls)
        dq = self._qual_polls.get(cam)
        if dq is None or dq.maxlen != win:
            dq = deque(dq or (), maxlen=win)
            self._qual_polls[cam] = dq
        dq.append(1 if qualifies else 0)
        return sum(dq) >= need

    def _tick(self) -> None:
        if self._ai_switched_off():
            self._record_all()
            return
        now = time.monotonic()
        wall = clock.now()
        for cam, result in self._detections.get_all().items():
            fresh = (wall - result.timestamp).total_seconds() <= _FRESH_SECS
            qualifies = fresh and self._qualifying_person(cam, result)
            if self._present(cam, qualifies):
                self._last_person[cam] = now
            last = self._last_person.get(cam)
            want = last is not None and \
                (now - last) <= settings.record_post_roll_secs
            if want and not self._recordable(cam):
                want = False               # unplayable codec — see _recordable
            if want != self._recording.get(cam, False):
                if want:                   # OFF -> ON: save the proof still first
                    self._proof.capture(cam, result)
                self._set(cam, want)
        self._proof.sweep()                # throttled housekeeping (once per tick)

    @staticmethod
    def _ai_switched_off() -> bool:
        """The operator switched the AI off with a care recipient signed in
        (common/ai_switch.py): nothing decides who is there, yet the home still
        wants its footage (owner, 2026-11-30). With nobody signed in nothing is
        recorded, as before."""
        st = ai_switch.state()
        return st["signed_in"] and not st["operator_on"]

    def _record_all(self) -> None:
        """AI switched off: every camera records continuously, until it is on
        again (then recording follows people once more, post-roll included)."""
        now = time.monotonic()
        for cam in self._cameras.get_all():
            want = self._recordable(cam.camera_id)
            if want:
                self._last_person[cam.camera_id] = now
            if want != self._recording.get(cam.camera_id, False):
                self._set(cam.camera_id, want)

    def set_event_sink(self, sender) -> None:
        """Attach the cloud reporter (integration.recording_events).
        Wired at boot once the outbox exists — the recorder is built before it,
        and must keep working whether or not this is ever called."""
        self._event_sink = sender

    def status(self) -> list[dict]:
        """Per-camera recording state for the app server: is this camera
        recording right now, and since when has that been so.

        `since` is the instant the CURRENT state began — the start of the open
        stretch while recording, the moment it stopped while not. It is None for
        a camera that has not changed state since this device booted: we do not
        know, and inventing a timestamp is worse than saying so.

        EVERY configured camera is listed, so one call is the whole picture."""
        out = []
        for cam in sorted(self._cameras.get_all(), key=lambda c: c.camera_id):
            since = self._state_since.get(cam.camera_id)
            out.append({
                "camera_id": cam.camera_id,
                "recording": bool(self._recording.get(cam.camera_id, False)),
                "since": since.isoformat() if since is not None else None,
            })
        return out

    def _report(self, camera_id: str, on: bool, at: datetime,
                began: datetime | None) -> None:
        """Tell the app server this camera opened or closed a stretch of
        footage — ONE call per camera per transition, fired from the single
        place that knows recording actually changed state. `at` is the instant
        of this transition and `began` is when the state being LEFT started, so
        a finalized event reports the stretch exactly as /status described it.

        It is queued on the durable outbox, never sent inline: this runs on the
        recording tick, which must not wait on the network, and a stretch that
        ends during an outage must still be reported when the link returns.

        Best-effort by construction. Any failure here is logged and swallowed —
        a cloud problem must never stop a camera recording."""
        sink = self._event_sink
        if sink is None:
            return
        try:
            if on:
                sink.queue_recording_event(camera_id, "started", at.isoformat())
            elif began is None:
                # No open stretch on record (we never saw it start), so there is
                # nothing to finalize. Say so rather than invent a start time the
                # backend would store as fact.
                logger.warning("recording event: %s stopped with no recorded "
                               "start — no finalized event sent", camera_id)
            else:
                sink.queue_recording_event(
                    camera_id, "finalized", began.isoformat(),
                    end=at.isoformat(),
                    seconds=round((at - began).total_seconds(), 1))
        except Exception:                     # noqa: BLE001 — never break recording
            logger.exception("recording event: reporting %s %s failed",
                             camera_id, "start" if on else "stop")

    def _set(self, camera_id: str, on: bool) -> None:
        # One path per camera: the AAC republish of its main stream (or the main
        # stream itself when ffmpeg is absent). Native quality either way.
        cam = self._cameras.get_by_id(camera_id)
        path = record_path_name(cam) if cam else camera_id
        try:
            mediamtx_client.set_record(path, on)
        except MediaMTXError as exc:
            logger.warning("record %s %s failed: %s",
                           "start" if on else "stop", camera_id, exc)
            return
        self._recording[camera_id] = on
        logger.info("recording %s: %s (path %s)",
                    "started" if on else "stopped", camera_id, path)
        # ONE instant for this transition, so `since` and the event's timestamps
        # can never disagree by a scheduling hair.
        at = clock.now()
        began = self._state_since.get(camera_id)    # when the state we leave began
        self._state_since[camera_id] = at
        # After the flip, so the cloud only ever hears what actually happened:
        # a MediaMTX refusal above returns early and reports nothing.
        self._report(camera_id, on, at, began)
