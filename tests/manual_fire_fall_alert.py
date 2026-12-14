#!/usr/bin/env python3
"""
Manual end-to-end test — one FAKE fall, sent to the real app server the way the
pipeline sends a real one.

⚠ NOT an automated test: it raises a REAL fall alert that reaches the carers'
phones. That is why its name does not start with test_ — no test runner picks
it up. Run it only on purpose, on a bench device signed in with a test account.

The three calls of a fall, in production's order and with production's code
(integration/ceravis_api — the functions the outbox sends with):

    saveAlert          FALL + the annotation              -> alertId
    saveSnapshot       the still + annotation, alertId     at once
    saveSnapshotVideo  the clip + annotation, alertId      once the footage
                                                           after the fall is
                                                           recorded

The annotation comes from production's one wording builder (alerts/
alert_format.describe); the clip is production's merge of the recorded segments
around the fall (recording/incident_clip, as alerts/cloud_alert_publisher), and
it is sent at production's moment: as soon as the footage up to 15 s after
the fall is on disk. The clip goes ONLY by saveSnapshotVideo — the still and
the alert do not travel again. Every call is signed with this device's key and written to
the wire log and the sync console (marked TEST). Nothing here touches the
running service.

Before it runs (on the device):
  • a care recipient signed in on the device (account.json) — the device key
    (<data>/edge_api.key) signs every call, so run it as the service's user;
  • at least one enabled camera;
  • for the clip: footage around the fall. Recordings follow people, so with
    nobody in front of the camera now, point the fall at footage that exists:
    --at latest (the newest recorded stretch) or --at <ISO time> — or, on a
    device with no recordings at all, send an MP4 of your own: --clip FILE
    (the same calls at the same moments; only the merge is skipped).

From the repository root, on the device:
    python3 tests/manual_fire_fall_alert.py                  # first camera, now
    python3 tests/manual_fire_fall_alert.py Lounge           # a room / label
    python3 tests/manual_fire_fall_alert.py Lounge --at latest
    python3 tests/manual_fire_fall_alert.py Lounge --at 2026-12-14T21:05:30+05:30
    python3 tests/manual_fire_fall_alert.py Lounge --clip /tmp/lounge.mp4
    python3 tests/manual_fire_fall_alert.py Lounge --no-clip # alert + still only

Exit status 0 only when every call it made was accepted.
"""
from __future__ import annotations

import argparse
import sys
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path

# The edge package, wherever this is launched from.
EDGE = Path(__file__).resolve().parents[1] / "edge"
sys.path.insert(0, str(EDGE))

from alerts.alert_format import describe                                # noqa: E402
from common import clock                                                # noqa: E402
from common.device_identity import identity                             # noqa: E402
from config.account_config import signed_in                             # noqa: E402
from config.camera_config import CameraConfig                           # noqa: E402
from config.settings import settings                                    # noqa: E402
from integration import call_log                                        # noqa: E402
from integration.ceravis_api import (                                   # noqa: E402
    CeravisApiError, alert_id_of, is_configured, room_to_enum, save_alert,
    save_snapshot, save_snapshot_video,
)
from livestream.mediamtx_client import record_path_name                 # noqa: E402
from recording import index as recording_index                          # noqa: E402
from recording.incident_clip import build_incident_clip, wait_for_footage  # noqa: E402
from recording.snapshot import SnapshotError, archive_snapshot, live_snapshot  # noqa: E402
from schemas.event import Event                                         # noqa: E402

TAG = "[test-fall]"


def _say(step: str, state: str, detail: str = "") -> None:
    print(f"{TAG} {step:<17} {state:<4} {detail}".rstrip())


def _die(msg: str) -> None:
    print(f"{TAG} ABORT: {msg}")
    raise SystemExit(1)


def _camera(label: str | None):
    cameras = CameraConfig()
    if label:
        cam = cameras.get_by_label(label)
        if cam is None or not cam.is_enabled:
            _die(f"no enabled camera matches {label!r}")
        return cam
    enabled = cameras.get_enabled()
    if not enabled:
        _die("no enabled camera on this device")
    return enabled[0]


def _fall_instant(cam, at: str | None) -> datetime:
    """The fall's instant: now, the given ISO time, or (`latest`) a moment in
    the newest recorded stretch with the post-roll recorded after it."""
    if not at:
        return clock.now()
    if at == "latest":
        segs = recording_index.segments(record_path_name(cam))
        if not segs:
            _die(f"no recordings for {cam.room_name!r} — nobody recorded on this camera yet")
        last = segs[-1]
        return max(last.start, last.end - timedelta(seconds=settings.fall_clip_post_secs + 1))
    try:
        when = datetime.fromisoformat(at)
    except ValueError:
        _die(f"--at {at!r}: not an ISO time (2026-12-14T21:05:30+05:30) or 'latest'")
    return when if when.tzinfo else when.astimezone()       # naive -> device-local


def _still(cam, at: datetime, now: bool) -> bytes | None:
    """The fall's still: the live picture for a fall now, the recorded frame at
    the instant for a past one."""
    try:
        if not now:
            return archive_snapshot(cam, at).jpeg
        try:                                 # the backbone's copy, else the camera
            return live_snapshot(cam, None, mediamtx_active=True).jpeg
        except SnapshotError:
            return live_snapshot(cam, None, mediamtx_active=False).jpeg
    except SnapshotError as exc:
        _say("still", "SKIP", f"no picture: {exc}")
        return None


def _call(step: str, send):
    """One call, made as the outbox makes it: `send(key)` with one
    Idempotency-Key, and once more with the SAME key when no answer came (a
    timeout, the network) — so the server never takes it twice. A refusal is
    not retried."""
    key = uuid.uuid4().hex
    try:
        return send(key)
    except CeravisApiError as exc:
        if exc.status is not None:
            raise
        _say(step, "…", f"no answer ({exc}) — once more, the same Idempotency-Key")
    return send(key)


def _brief(reply) -> str:
    """The reply in a line: its ids, and the names of its other fields (links
    are named, not printed)."""
    if not isinstance(reply, dict):
        return repr(reply)
    ids = {k: v for k, v in reply.items() if k.lower().endswith("id") and v is not None}
    rest = sorted(k for k in reply if k not in ids)
    return " ".join([*(f"{k}={v}" for k, v in ids.items()),
                     *(["fields: " + ", ".join(rest)] if rest else [])])


def main() -> int:
    ap = argparse.ArgumentParser(description="Send one fake FALL: alert, still, then its clip.")
    ap.add_argument("label", nargs="?", help="camera room or label (default: the first enabled)")
    ap.add_argument("--at", help="the fall's instant: an ISO time, or 'latest' (the newest "
                                 "recorded footage); default now")
    ap.add_argument("--clip", type=Path, help="send this MP4 as the clip instead of merging "
                                              "the recorded footage")
    ap.add_argument("--no-clip", action="store_true", help="send the alert and the still only")
    args = ap.parse_args()
    if args.clip and not args.clip.is_file():
        _die(f"--clip {args.clip}: no such file")

    if not is_configured():
        _die("CERAVIS_API_BASE_URL is not set — the app server is not configured")
    if not signed_in():
        _die("no care recipient is signed in on this device — sign in first (Setup step 1)")
    call_log.SOURCE = "test"                 # a TEST chip on the sync console

    cam = _camera(args.label)
    at = _fall_instant(cam, args.at)
    is_now = not args.at
    text = describe(Event(event_id=f"manual-fall-{uuid.uuid4().hex[:8]}", event_type="fall",
                          title="Fall detected", camera_id=cam.camera_id,
                          room_name=cam.room_name, timestamp=at.isoformat()))
    camera_number = room_to_enum(cam.room_name)
    print(f"{TAG} device={identity().name} server={settings.ceravis_api_base_url}")
    print(f"{TAG} camera={cam.camera_id} room={cam.room_name!r} cameraNumber={camera_number} "
          f"fall at {at.isoformat(timespec='seconds')}")
    print(f"{TAG} annotation: {text!r}")
    ok = True

    # 1. the alert — the still and the clip are linked to its id.
    try:
        alert_id = alert_id_of(_call("saveAlert", lambda key: save_alert(
            "FALL", text, idempotency_key=key)))
    except CeravisApiError as exc:
        _die(f"saveAlert refused: {exc}")
    if alert_id is None:
        _die("saveAlert accepted but returned no alertId — nothing to link the media to")
    _say("saveAlert", "OK", f"alertId={alert_id}")

    # 2. the still, at once.
    jpeg = _still(cam, at, is_now)
    if jpeg:
        try:
            reply = _call("saveSnapshot", lambda key: save_snapshot(
                text, camera_number, image=jpeg, alert_id=alert_id, category="FALL",
                idempotency_key=key))
            _say("saveSnapshot", "OK", f"image {len(jpeg)} bytes · {_brief(reply)}")
        except CeravisApiError as exc:
            ok = False
            _say("saveSnapshot", "FAIL", str(exc))
    else:
        ok = False

    # 3. the clip, by its own call, once the footage after the fall is recorded.
    if args.no_clip:
        _say("saveSnapshotVideo", "SKIP", "--no-clip")
        return 0 if ok else 1
    # Production's moment, also for --clip: as soon as the footage up to
    # 15 s after the fall is recorded.
    _say("saveSnapshotVideo", "…", f"waiting for the footage up to "
                                   f"{settings.fall_clip_post_secs:.0f} s after the fall")
    if args.clip:
        ready = at + timedelta(seconds=settings.fall_clip_post_secs + 1.5)
        time.sleep(max(0.0, (ready - clock.now()).total_seconds()))
        clip = args.clip.read_bytes()
    else:
        wait_for_footage(record_path_name(cam), at, settings.fall_clip_post_secs)
        clip = build_incident_clip(record_path_name(cam), at, settings.fall_clip_pre_secs,
                                   settings.fall_clip_post_secs)
    if not clip:
        _say("saveSnapshotVideo", "SKIP", "no footage around the fall (nobody recorded then?) "
                                          "— try --at latest, or --clip FILE")
        return 1
    try:
        reply = _call("saveSnapshotVideo", lambda key: save_snapshot_video(
            text, camera_number, video=clip, alert_id=alert_id, category="FALL",
            idempotency_key=key))
        _say("saveSnapshotVideo", "OK", f"video {len(clip)} bytes · {_brief(reply)}")
    except CeravisApiError as exc:
        ok = False
        _say("saveSnapshotVideo", "FAIL", str(exc))
    print(f"{TAG} {'DONE — alert, still and clip accepted' if ok else 'FAILED — see above'} "
          f"(alertId={alert_id})")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
