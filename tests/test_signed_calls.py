#!/usr/bin/env python3
"""
Every app-server call after sign-in is signed with the device key.

Checked over REAL HTTP against a stand-in app server that follows the rules the
Java side is held to — its snapshot manifest built here independently of the
edge's own code:
  1. before its first sign-in a device sends nothing (it has no key);
  2. all eight calls — saveCamera, cameras/delete, deletePatientZoningFile,
     uploadEmbeddingFile, saveAlert, saveSnapshot, recordings/event,
     saveSnapshotVideo — name the device (deviceId) and NOTHING else of who it
     serves: no user id, no edge_id. The app server finds the patient from the
     device's assignment. They carry no API key, are signed with the device key
     and accepted; their answers come back as before (alertId,
     404 = nothing there);
  3. a still goes by saveSnapshot, a clip by saveSnapshotVideo (never by
     saveSnapshot): the same fields, one file each, signed over one manifest;
     a clip is delivered only when the reply says done — a server without the
     call (HTTP 200, code 7 "No static resource …") or one that refuses it
     (code 0) is an error, so the outbox keeps the clip;
  4. saveAlert / saveSnapshot keep one Idempotency-Key across retries, each
     retry signed anew;
  5. a reply that is altered, or a refusal (403: device not assigned), is never
     taken as delivered; an UNSIGNED data reply is used only until
     CERAVIS_API_REQUIRE_SIGNED_REPLIES is on (the live app server does not
     sign data replies yet, 2026-11-20), and never for the sign-in calls;
  6. the clock: a device clock 60 s off the server's is refused once, measured
     from the reply's Date header, signed again and accepted; small gaps are
     left alone;
  7. the wire log holds the request as sent (deviceId in it) and no key;
  8. the stop-gap (CERAVIS_API_DATA_CALLS_API_KEY): the data calls carry the API
     key in X-API-Key, unsigned, and need no device key; sign-in stays signed;
     a wrong key is refused; off again = signed again.

    python tests/test_signed_calls.py
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import threading
import time
from email.parser import BytesParser
from email.policy import HTTP
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "edge"))
_TMP = Path(tempfile.mkdtemp(prefix="ceravis-signed-"))
os.environ["DATA_DIR"] = str(_TMP)
os.environ["NO_PROXY"] = "127.0.0.1,localhost"

from config.settings import settings                              # noqa: E402
from common.device_identity import identity                       # noqa: E402
from integration import ceravis_api                               # noqa: E402
from integration.ceravis_api import CeravisApiError               # noqa: E402

FAILURES: list[str] = []


def check(label: str, ok: bool, detail: str = "") -> None:
    print(f"  {'ok  ' if ok else 'FAIL'}  {label}{('  — ' + detail) if detail else ''}")
    if not ok:
        FAILURES.append(label)


DEVICE = identity().name
DEVICE_KEY = "3c9f" * 16                       # a dummy device key, 64 hex
API_KEY = "test-api-key-not-a-real-one"       # the key the stand-in server issued
PATIENT = 5012
WINDOW = 5.0                                   # the server's timestamp window, seconds


def manifest(fields: dict, files: dict) -> bytes:
    """The saveSnapshot manifest as the Java side builds it (written here from
    the rule, not from the edge's code)."""
    lines = []
    for name in ("deviceId", "patientId", "text", "cameraNumber", "alertId", "category"):
        v = fields.get(name)
        lines.append(f"{name}=" + (hashlib.sha256(v.encode()).hexdigest() if v else ""))
    for name in ("image", "video"):
        v = files.get(name)
        lines.append(f"{name}=" + (hashlib.sha256(v).hexdigest() if v else ""))
    return "\n".join(lines).encode()


class AppServer:
    """The data calls as specified: timestamp within WINDOW of the server's own
    clock (skew = how far that clock is ahead), signature over the raw body or
    the manifest with the device's key, each signature once, the device acting
    only for its own patient; every 2xx reply signed."""

    def __init__(self) -> None:
        self.skew = 0.0
        self.used: set[str] = set()
        self.seen: list[dict] = []
        self.alerts: dict[str, int] = {}       # Idempotency-Key -> alertId
        self.tamper = self.unsigned = False
        self.zoning_stored = False
        self.assigned = True                   # the device's patient is PATIENT
        self.no_video_call = False             # a server not updated yet (pilot, 2026-12-14)
        self.refuse_video = False              # saveSnapshotVideo answered with code 0
        self.slow: dict = {}                   # path -> seconds before answering
        # The live app server's data calls, 2026-11-28: an UNSIGNED request
        # carrying the right API key in X-API-Key is taken too (a wrong one: 401).
        self.legacy = False

    def handle(self, method, path, headers, raw):
        ts = headers.get(ceravis_api.HDR_TIMESTAMP) or ""
        sig = headers.get(ceravis_api.HDR_SIGNATURE) or ""
        seen = {"path": path, "method": method, "api_key": headers.get("X-API-Key"),
                "idem": headers.get("Idempotency-Key"), "sig": sig, "ts": ts}
        self.seen.append(seen)
        time.sleep(self.slow.get(path, 0))
        if self.no_video_call and path == "saveSnapshotVideo":
            # Spring's answer for a path it does not serve, as the live server
            # sends it: HTTP 200, code 7, before any signature check, unsigned.
            return 200, None, {"code": 7, "data": None, "message":
                               f"No static resource v1/ai/{path} for request '/ch/v1/ai/{path}'."}
        if self.legacy and headers.get("X-API-Key") and not ts and not sig:
            body, _ = self._body(headers, raw, seen)
            if headers.get("X-API-Key") != API_KEY:
                return 401, None, {"code": 0, "data": None, "message": "Invalid signature"}
            if body.get("deviceId") != DEVICE:
                return 401, None, {"code": 0, "data": None, "message": "Device not registered"}
            data = ({"alertId": self.alerts.setdefault(seen["idem"], 9000 + len(self.alerts))}
                    if path == "saveAlert" else None)
            return 200, None, {"code": 1, "data": data, "message": "OK"}
        try:
            fresh = abs(time.time() + self.skew - float(ts)) <= WINDOW
        except ValueError:
            fresh = False
        if not fresh:
            return 401, None, {"code": 0, "data": None, "message": "Invalid or expired timestamp"}
        if headers.get("X-API-Key") or headers.get("X-Ceravis-Device"):
            return 400, None, {"code": 0, "data": None, "message": "no API key, no device header"}
        body, payload = self._body(headers, raw, seen)
        return self._checked(path, body, payload, ts, sig, seen)

    @staticmethod
    def _body(headers, raw, seen):
        ctype = headers.get("Content-Type") or ""
        if ctype.startswith("multipart/form-data"):
            msg = BytesParser(policy=HTTP).parsebytes(
                b"Content-Type: " + ctype.encode() + b"\r\n\r\n" + raw)
            fields, files = {}, {}
            for part in msg.iter_parts():
                name = part.get_param("name", header="content-disposition")
                data = part.get_payload(decode=True)
                (files if part.get_filename() else fields)[name] = (
                    data if part.get_filename() else data.decode("utf-8"))
            body, payload = fields, manifest(fields, files)
            seen.update(fields=fields, files={k: len(v) for k, v in files.items()})
        else:
            body, payload = json.loads(raw), raw
            seen["body"] = body
            seen["first_key"] = next(iter(body), None)
        return body, payload

    def _checked(self, path, body, payload, ts, sig, seen):
        if body.get("deviceId") != DEVICE:
            return 401, None, {"code": 0, "data": None, "message": "Device not registered"}
        if not ceravis_api._signed_by(DEVICE_KEY, ts, payload, sig):
            return 401, None, {"code": 0, "data": None, "message": "Invalid signature"}
        if sig in self.used:
            return 401, None, {"code": 0, "data": None, "message": "Request already used"}
        self.used.add(sig)
        # The patient is the device's assignment; a body id, if one is sent at
        # all, must be that patient (as the Java side does it).
        if not self.assigned:
            return 403, None, {"code": 0, "data": None,
                               "message": "Device is not assigned. Sign in first"}
        sent = [body.get(k) for k in ("patientUserId", "userId", "patientId") if body.get(k)]
        seen["ids"] = sent + ([body["edgeId"]] if body.get("edgeId") else [])
        if any(str(x) != str(PATIENT) for x in sent):
            return 403, DEVICE_KEY, {"code": 0, "data": None, "message": "Not allowed for this device"}
        files = seen.get("files")
        if (path == "saveSnapshot" and set(files) != {"image"}) or (
                path == "saveSnapshotVideo" and set(files) != {"video"}):
            return 400, DEVICE_KEY, {"code": 0, "data": None, "message": "Invalid Data"}
        if path == "saveSnapshotVideo" and self.refuse_video:
            return 200, DEVICE_KEY, {"code": 0, "data": None, "message": "Alert not found"}
        data: object = None
        if path == "saveAlert":
            data = {"alertId": self.alerts.setdefault(seen["idem"], 9000 + len(self.alerts))}
        elif path == "saveSnapshotVideo":
            data = {"snapshotId": 7000 + len(self.seen), "alertId": int(body.get("alertId") or 0)}
        elif path == "deletePatientZoningFile" and not self.zoning_stored:
            return 404, None, {"code": 0, "data": None, "message": "No zoning file"}
        return 200, DEVICE_KEY, {"code": 1, "data": data, "message": "OK"}


APP = AppServer()


class _Handler(BaseHTTPRequestHandler):
    def _any(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        path = self.path.split("/v1/ai/", 1)[-1]
        status, key, reply = APP.handle(self.command, path, self.headers, raw)
        out = json.dumps(reply).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        if key and not APP.unsigned:
            self.send_header(ceravis_api.HDR_SIGNATURE, ceravis_api._signature(
                key, self.headers.get(ceravis_api.HDR_TIMESTAMP), out))
        if APP.tamper:
            out = out.replace(b'"OK"', b'"OK!"')
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    do_PUT = do_POST = _any

    def date_time_string(self, timestamp=None):      # the server's own clock, for Date
        return super().date_time_string(time.time() + APP.skew)

    def log_message(self, *_):
        pass


SERVER = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
# A client that stopped waiting (the timeout checks) closes the socket before
# the answer: expected there, not a failure to print.
SERVER.handle_error = lambda *_: None
threading.Thread(target=SERVER.serve_forever, daemon=True).start()
settings.ceravis_api_base_url = f"http://127.0.0.1:{SERVER.server_address[1]}/ch"
settings.ceravis_api_key = API_KEY
# jetson.env may have the stop-gap on; sections 1-8 are the signed path, 9 the stop-gap.
settings.ceravis_api_data_calls_api_key = False
KEY_FILE = _TMP / ceravis_api.EDGE_KEY_FILE


def raises(fn) -> CeravisApiError | None:
    try:
        fn()
    except CeravisApiError as exc:
        return exc
    return None


# --------------------------------------------------------------------------
print("\n1. before its first sign-in a device sends nothing")
exc = raises(lambda: ceravis_api.save_alert("FALL", "Fall detected"))
check("no device key: refused on the device (401, so the outbox keeps it and flags it), "
      "nothing sent", exc is not None and exc.status == 401 and "sign in" in str(exc)
      and not APP.seen, str(exc))
KEY_FILE.write_text(DEVICE_KEY, encoding="utf-8")

# --------------------------------------------------------------------------
print("\n2. all eight calls: deviceId first, no API key, signed with the device key")
CAM = {"device": "CAM_01", "model": "C220", "supplier": "SN1", "room": "LIVING_ROOM",
       "ptzSupported": True, "isEnabled": True}
SEGMENT = {"camera_id": "LIVING_ROOM", "status": "started",
           "segment": {"start": "2026-11-20T10:00:00+05:30", "end": None, "seconds": None}}
results = {
    "saveCamera": ceravis_api.save_cameras([CAM]),
    "cameras/delete": ceravis_api.delete_camera("LIVING_ROOM"),
    "deletePatientZoningFile": ceravis_api.delete_patient_zoning_file(),
    "uploadEmbeddingFile": ceravis_api.upload_embedding_file("ZONING", "zones.json",
                                                              b'{"LIVING_ROOM": []}'),
    "saveAlert": ceravis_api.save_alert("FALL", "Fall detected in LIVING_ROOM",
                                        idempotency_key="job-1"),
    "recordings/event": ceravis_api.send_recording_event(SEGMENT),
    "saveSnapshot": ceravis_api.save_snapshot("Fall detected in LIVING_ROOM", "CAM_01",
                                              image=b"\xff\xd8jpeg", alert_id=9000,
                                              category="FALL", idempotency_key="job-2"),
    "saveSnapshotVideo": ceravis_api.save_snapshot_video("Fall detected in LIVING_ROOM", "CAM_01",
                                                         video=b"\x00\x00mp4", alert_id=9000,
                                                         category="FALL", idempotency_key="job-3"),
}
json_calls = [s for s in APP.seen if "body" in s]
check("eight calls reached the server, each accepted",
      [s["path"] for s in APP.seen] == list(results), str([s["path"] for s in APP.seen]))
check("...every JSON body names the device FIRST",
      len(json_calls) == 6 and all(s["first_key"] == "deviceId" and s["body"]["deviceId"] == DEVICE
                                   for s in json_calls))
check("...the two multipart uploads name it in a deviceId field",
      [s["fields"].get("deviceId") for s in APP.seen[-2:]] == [DEVICE, DEVICE])
check("...no call carries an API key", not any(s["api_key"] for s in APP.seen))
check("...answers as before: saveAlert's alertId, a 404 zoning delete = done",
      ceravis_api.alert_id_of(results["saveAlert"]) == 9000
      and results["deletePatientZoningFile"] is True and results["recordings/event"] is None)
check("...the bodies are the ones the server expects, values unchanged",
      APP.seen[0]["body"] == {"deviceId": DEVICE, "cameras": [CAM]}
      and APP.seen[1]["body"] == {"deviceId": DEVICE, "room": "LIVING_ROOM"}
      and APP.seen[2]["body"] == {"deviceId": DEVICE}
      and APP.seen[5]["body"] == {"deviceId": DEVICE, **SEGMENT})
check("...and none carries a user id or an edge_id (body or snapshot form field)",
      all(not s.get("ids") for s in APP.seen)
      and not {"patientUserId", "userId", "patientId", "edgeId"}
      & set().union(*(s.get("body", {}) for s in APP.seen), *(s.get("fields", {}) for s in APP.seen)))

# --------------------------------------------------------------------------
print("\n3. a still by saveSnapshot, a clip by saveSnapshotVideo: one manifest, signed")
for label, kw in (
        ("a still with an alert link", dict(image=b"\xff\xd8a", alert_id=9001, category="FALL")),
        ("a still, no category", dict(image=b"\xff\xd8b")),
        ("non-ASCII text", dict(image=b"\xff\xd8d", text="Sturz erkannt — Küche"))):
    text = kw.pop("text", "Snapshot")
    ok = raises(lambda: ceravis_api.save_snapshot(text, "CAM_02", **kw)) is None
    check(f"{label}: accepted by saveSnapshot, the image its only file",
          ok and APP.seen[-1]["path"] == "saveSnapshot" and set(APP.seen[-1]["files"]) == {"image"},
          str(APP.seen[-1])[:160])
for label, kw in (
        ("a clip linked to its alert", dict(video=b"\x00\x00mp4a", alert_id=9001, category="FALL")),
        ("a clip, empty text", dict(video=b"\x00\x00mp4c", text=""))):
    text = kw.pop("text", "Fall detected in LIVING_ROOM")
    got = raises(lambda: ceravis_api.save_snapshot_video(text, "CAM_02", **kw))
    check(f"{label}: accepted by saveSnapshotVideo, the video its only file",
          got is None and APP.seen[-1]["path"] == "saveSnapshotVideo"
          and set(APP.seen[-1]["files"]) == {"video"}, str(APP.seen[-1])[:160])
clip = next(s for s in reversed(APP.seen) if s["path"] == "saveSnapshotVideo" and s["fields"].get("alertId"))
check("...the clip carries the still's fields, values unchanged, and nothing more",
      clip["fields"] == {"deviceId": DEVICE, "text": "Fall detected in LIVING_ROOM",
                         "cameraNumber": "CAM_02", "alertId": "9001", "category": "FALL"},
      str(clip["fields"]))
reply = ceravis_api.save_snapshot_video("Fall", "CAM_02", video=b"v", alert_id=9002)
check("...and its answer comes back (the server's snapshot record)",
      isinstance(reply, dict) and reply.get("alertId") == 9002, str(reply))
check("the edge's manifest is the rule's, line for line (a still, a clip)",
      ceravis_api._snapshot_manifest({"deviceId": "d", "patientId": "5", "text": "",
                                      "cameraNumber": "C"}, {"video": ("v.mp4", b"v", "video/mp4")})
      == manifest({"deviceId": "d", "patientId": "5", "text": "", "cameraNumber": "C"}, {"video": b"v"})
      and ceravis_api._snapshot_manifest({"deviceId": "d", "alertId": "4"},
                                         {"image": ("s.jpg", b"i", "image/jpeg")})
      == manifest({"deviceId": "d", "alertId": "4"}, {"image": b"i"}))
try:
    ceravis_api.save_snapshot("x", "CAM_01", image=b"\xff\xd8", video=b"v")
    takes_clip = True
except TypeError:
    takes_clip = False
check("saveSnapshot takes no clip any more", not takes_clip)
before = len(APP.seen)
exc = raises(lambda: ceravis_api.save_snapshot("x", "CAM_01", image=b""))
exc2 = raises(lambda: ceravis_api.save_snapshot_video("x", "CAM_01", video=b""))
check("nothing to send: refused on the device, nothing sent",
      exc is not None and "nothing to send" in str(exc) and exc2 is not None
      and "nothing to send" in str(exc2) and len(APP.seen) == before)
APP.no_video_call = True
exc = raises(lambda: ceravis_api.save_snapshot_video("Fall", "CAM_01", video=b"v", alert_id=9003))
APP.no_video_call = False
check("a server without saveSnapshotVideo (HTTP 200, code 7): NOT delivered — an error the "
      "outbox keeps the clip for, as a 404",
      exc is not None and exc.status == 404 and "No static resource" in str(exc), str(exc))
APP.refuse_video = True
exc = raises(lambda: ceravis_api.save_snapshot_video("Fall", "CAM_01", video=b"v", alert_id=1))
APP.refuse_video = False
check("a clip the server refuses (HTTP 200, code 0): NOT delivered — an error, as a 400",
      exc is not None and exc.status == 400 and "Alert not found" in str(exc), str(exc))
check("a clip's answer is awaited 45 s (ceravis_api_clip_timeout_secs), every other call 20 s",
      settings.ceravis_api_clip_timeout_secs == 45.0 and settings.ceravis_api_timeout_secs == 20.0)
# Scaled down: the usual budget 0.5 s, a clip's 3 s, a server answering in 1.2 s.
usual, clip_budget = settings.ceravis_api_timeout_secs, settings.ceravis_api_clip_timeout_secs
settings.ceravis_api_timeout_secs, settings.ceravis_api_clip_timeout_secs = 0.5, 3.0
APP.slow = {"saveSnapshot": 1.2, "saveSnapshotVideo": 1.2}
slow_clip = raises(lambda: ceravis_api.save_snapshot_video("Fall", "CAM_01", video=b"v", alert_id=9004))
slow_still = raises(lambda: ceravis_api.save_snapshot("Fall", "CAM_01", image=b"\xff\xd8", alert_id=9004))
APP.slow = {}
settings.ceravis_api_timeout_secs, settings.ceravis_api_clip_timeout_secs = usual, clip_budget
check("...a slow server: the clip waits for its answer and is delivered",
      slow_clip is None, str(slow_clip))
check("...the same delay on any other call is a timeout (no answer: status None, kept)",
      slow_still is not None and slow_still.status is None and "timed out" in str(slow_still).lower(),
      str(slow_still)[:120])

# --------------------------------------------------------------------------
print("\n4. one Idempotency-Key across retries, each retry signed anew")
first = ceravis_api.save_alert("NO_MOTION", "No motion", idempotency_key="job-7")
again = ceravis_api.save_alert("NO_MOTION", "No motion", idempotency_key="job-7")
a, b = APP.seen[-2], APP.seen[-1]
check("the same key on both tries, two different signatures, the same alert",
      a["idem"] == b["idem"] == "job-7" and a["sig"] != b["sig"]
      and ceravis_api.alert_id_of(first) == ceravis_api.alert_id_of(again))

# --------------------------------------------------------------------------
print("\n5. a reply never taken as delivered unless it is the server's")
APP.tamper = True
exc = raises(lambda: ceravis_api.save_alert("FALL", "x", idempotency_key="job-8"))
APP.tamper = False
check("altered on the way: refused as unverified (the outbox keeps it and retries)",
      exc is not None and str(exc) == ceravis_api._UNVERIFIED and exc.status == 200, str(exc))
APP.unsigned = True
exc = raises(lambda: ceravis_api.save_cameras([CAM]))
check("unsigned, while the app server does not sign data replies yet (the default): used",
      exc is None and settings.ceravis_api_require_signed_replies is False, str(exc))
settings.ceravis_api_require_signed_replies = True
exc = raises(lambda: ceravis_api.save_cameras([CAM]))
settings.ceravis_api_require_signed_replies = False
APP.unsigned = False
check("unsigned, once CERAVIS_API_REQUIRE_SIGNED_REPLIES is on: refused as unverified",
      exc is not None and str(exc) == ceravis_api._UNVERIFIED)
from integration.ceravis_api import _UNSIGNED_SEEN                 # noqa: E402
# (section 3's "no such call" answer came unsigned too, as the live server sends it)
check("...the unsigned reply is noted once per call, not on every call",
      _UNSIGNED_SEEN == {"saveCamera", "saveSnapshotVideo"}, str(_UNSIGNED_SEEN))
src = (ROOT / "edge/integration/ceravis_api.py").read_text(encoding="utf-8")
sign_in = src[src.index("def get_user_details"):src.index("def save_cameras")]
check("the sign-in calls and unassignDevice never take an unsigned reply",
      "ceravis_api_require_signed_replies" not in sign_in and "_send_data" not in sign_in)
APP.assigned = False                      # the care recipient was unassigned
exc = raises(lambda: ceravis_api.save_alert("FALL", "x"))
APP.assigned = True
check("a device no longer assigned: the server's 403 is an error with its message (the "
      "outbox keeps the alert and flags it)",
      exc is not None and exc.status == 403 and "Device is not assigned" in str(exc), str(exc))

# --------------------------------------------------------------------------
print("\n6. the clock")
stamps = [ceravis_api._timestamp() for _ in range(500)]
check("500 timestamps taken at once are all different and rising (the same body in one "
      "millisecond must never carry the same signature)",
      len(set(stamps)) == 500 and stamps == sorted(stamps, key=float))
APP.skew = 60.0                                   # the server's clock is a minute ahead
before = len(APP.seen)
ok = raises(lambda: ceravis_api.save_cameras([CAM])) is None
check("a device clock 60 s behind: refused once, corrected from the Date header, accepted",
      ok and len(APP.seen) == before + 2 and 55 <= ceravis_api._clock_offset <= 65,
      f"offset={ceravis_api._clock_offset:.1f} calls={len(APP.seen) - before}")
before = len(APP.seen)
ok = raises(lambda: ceravis_api.delete_camera("KITCHEN")) is None
check("...the next call goes straight through on the corrected time",
      ok and len(APP.seen) == before + 1)
APP.skew = 0.0                                    # the device's NTP catches up
ok = raises(lambda: ceravis_api.delete_camera("KITCHEN")) is None
check("...and when the clocks agree again, the correction is dropped",
      ok and ceravis_api._clock_offset == 0.0, f"offset={ceravis_api._clock_offset}")
APP.skew = 1.0
ceravis_api.delete_camera("KITCHEN")
check("a gap of a second (the Date header's own resolution) is left alone",
      ceravis_api._clock_offset == 0.0, f"offset={ceravis_api._clock_offset}")
APP.skew = 0.0

# --------------------------------------------------------------------------
print("\n7. the wire log")
wire = (_TMP / ceravis_api._WIRE_FILE).read_text(encoding="utf-8")
records = [json.loads(line) for line in wire.splitlines()]
snap = next(r for r in records if r["endpoint"] == "saveSnapshot")
clip = next(r for r in records if r["endpoint"] == "saveSnapshotVideo")
check("the request as sent, deviceId in it; file bytes only as size markers",
      snap["request"]["deviceId"] == DEVICE and snap["request"]["image"].startswith("<image:")
      and clip["request"]["deviceId"] == DEVICE and clip["request"]["video"].startswith("<video:")
      and "image" not in clip["request"]
      and next(r for r in records if r["endpoint"] == "uploadEmbeddingFile")["request"]
      ["fileBytes"].startswith("<fileBytes:"))
check("no key and no API key anywhere in it",
      DEVICE_KEY not in wire and settings.ceravis_api_key not in wire)

# --------------------------------------------------------------------------
print("\n8. the stop-gap: data calls with the API key, unsigned; sign-in stays signed")
APP.legacy = True
settings.ceravis_api_data_calls_api_key = True
stranded = KEY_FILE.read_text(encoding="utf-8")
KEY_FILE.unlink()                       # as good as a key the server no longer holds
before = len(APP.seen)
results = {
    "saveCamera": raises(lambda: ceravis_api.save_cameras([CAM])),
    "saveAlert": raises(lambda: ceravis_api.save_alert("FALL", "Fall detected", idempotency_key="job-9")),
    "recordings/event": raises(lambda: ceravis_api.send_recording_event(SEGMENT)),
    "saveSnapshot": raises(lambda: ceravis_api.save_snapshot("Fall detected", "CAM_01", image=b"\xff\xd8s",
                                                             category="FALL", idempotency_key="job-10")),
    "saveSnapshotVideo": raises(lambda: ceravis_api.save_snapshot_video(
        "Fall detected", "CAM_01", video=b"v", category="FALL", idempotency_key="job-12")),
}
sent = APP.seen[before:]
check("five data calls with no device key at all: each accepted",
      not any(results.values()) and [s["path"] for s in sent] == list(results), str(results))
check("...each carried the API key in X-API-Key, and no timestamp, no signature",
      all(s["api_key"] == settings.ceravis_api_key and not s["ts"] and not s["sig"] for s in sent))
check("...still naming the device by deviceId (body, and the snapshot's form field)",
      all(s["body"]["deviceId"] == DEVICE for s in sent[:3])
      and [s["fields"]["deviceId"] for s in sent[3:]] == [DEVICE, DEVICE])
KEY_FILE.write_text(stranded, encoding="utf-8")
ceravis_api.send_otp("carer@example.com", assigned_here=True)
check("sign-in (sendOtp) stays signed with the device key: no API key on it",
      APP.seen[-1]["path"] == "sendOtp" and not APP.seen[-1]["api_key"] and APP.seen[-1]["sig"]
      and APP.seen[-1]["ts"])
real = settings.ceravis_api_key
settings.ceravis_api_key = "a-wrong-api-key"
exc = raises(lambda: ceravis_api.save_alert("FALL", "x", idempotency_key="job-11"))
settings.ceravis_api_key = real
check("a wrong API key: the server's 401 is an error (the outbox keeps the alert)",
      exc is not None and exc.status == 401, str(exc))
settings.ceravis_api_key = ""
exc = raises(lambda: ceravis_api.save_alert("FALL", "x"))
settings.ceravis_api_key = real
check("no API key installed: refused on the device, nothing sent",
      exc is not None and exc.status == 401 and "install_api_key" in str(exc))
settings.ceravis_api_require_signed_replies = True
exc = raises(lambda: ceravis_api.save_cameras([CAM]))
settings.ceravis_api_require_signed_replies = False
check("a reply to an unsigned call cannot be checked: refused once signed replies are required",
      exc is not None and str(exc) == ceravis_api._UNVERIFIED)
settings.ceravis_api_data_calls_api_key = False
exc = raises(lambda: ceravis_api.save_cameras([CAM]))
check("the stop-gap off again: the next data call is signed with the device key, no API key",
      exc is None and not APP.seen[-1]["api_key"] and APP.seen[-1]["sig"], str(exc))
APP.legacy = False
wire = (_TMP / ceravis_api._WIRE_FILE).read_text(encoding="utf-8")
check("the wire log still holds no API key and no device key",
      settings.ceravis_api_key not in wire and DEVICE_KEY not in wire)

SERVER.shutdown()
print()
if FAILURES:
    print(f"{len(FAILURES)} check(s) FAILED:")
    for f in FAILURES:
        print(f"  - {f}")
    sys.exit(1)
print("All signed-call checks passed.")
