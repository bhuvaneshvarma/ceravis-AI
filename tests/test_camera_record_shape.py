#!/usr/bin/env python3
from __future__ import annotations

import ast
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EDGE = ROOT / "edge"
sys.path.insert(0, str(EDGE))
os.chdir(EDGE)

from schemas.cameras import Camera, FILE_EXCLUDE               # noqa: E402

FAILURES: list[str] = []


def check(label: str, cond: bool) -> None:
    print(f"  {'ok  ' if cond else 'FAIL'}  {label}")
    if not cond:
        FAILURES.append(label)


CONTRACT = ["device", "model", "supplier", "room", "url", "rtspUrl",
            "recordRtspUrl", "hlsUrl", "onvifXaddr", "onvifUsername",
            "onvifPassword", "onvifProfileToken", "onvifPtzToken",
            "ptzSupported", "isEnabled", "webrtcUrl"]

LOUNGE = {
    "room_name": "LOUNGE",
    "rtsp_url": "rtsp://tapo220:x@192.168.0.251:554/stream1",
    "manufacturer": "tp-link", "model": "Tapo C220", "serial": "7461c644",
    "record_rtsp_url": "rtsp://tapo220:x@192.168.0.251:554/stream2",
    "onvif_xaddr": "http://192.168.0.251:2020/onvif/device_service",
    "onvif_username": "tapo220", "onvif_password": "p",
    "onvif_profile_token": "profile_1", "onvif_ptz_token": None,
    "ptz_supported": True, "is_enabled": True,
    "webrtc_url": "https://edgeai/NrP/LOUNGE", "hls_url": "",
}
LIVING = {**{k: v for k, v in LOUNGE.items() if k != "record_rtsp_url"},
          "room_name": "LIVING ROOM", "model": "Tapo C260",
          "rtsp_url": "rtsp://tapo260:x@192.168.0.250:554/stream1"}

print("\n1. saveCamera: the wire contract is exactly the agreed 16 keys")
fn = next(n for n in ast.walk(ast.parse(
              (EDGE / "api" / "account_routes.py").read_text(encoding="utf-8")))
          if isinstance(n, ast.FunctionDef) and n.name == "_cloud_camera")
ret = next(n for n in ast.walk(fn) if isinstance(n, ast.Return)).value
emitted = [k.value for k in ret.keys]
check("every contract key is sent", not set(CONTRACT) - set(emitted))
check("nothing extra is sent", not set(emitted) - set(CONTRACT))
check("no duplicate keys", len(emitted) == len(set(emitted)))
check("recordRtspUrl is still in the payload", "recordRtspUrl" in emitted)

SHARED = {"device", "model", "supplier", "room", "ptzSupported", "isEnabled"}
values = dict(zip(emitted, ret.values))
filled = [k for k, v in values.items()
          if not (isinstance(v, ast.Constant) and v.value == "")]
check(f"only identity + capabilities carry a value {filled}", set(filled) == SHARED)

print("\n2. cameras.json: one shape, whatever a record looked like before")
a = Camera(**LOUNGE).model_dump(exclude=FILE_EXCLUDE)
b = Camera(**LIVING).model_dump(exclude=FILE_EXCLUDE)
check("a record WITH the legacy key and one WITHOUT write identical keys",
      list(a) == list(b))
check("no duplicates", len(a) == len(set(a)))
check("the reserved key is present on both", "record_rtsp_url" in a and "record_rtsp_url" in b)

print("\n3. the reserved field is inert — it cannot resurrect a second pull")
check("a stale value on disk is cleared", a["record_rtsp_url"] == "")
check("a value POSTed by a client is refused too",
      Camera(**{**LIVING, "record_rtsp_url": "rtsp://sneaky/stream2"}
             ).record_rtsp_url == "")
check("the real stream is untouched by any of it",
      a["rtsp_url"].endswith("/stream1") and b["rtsp_url"].endswith("/stream1"))

print("\n4. nothing in the pipeline reads it any more")
hits = []
for path in EDGE.rglob("*.py"):
    if path.name == "cameras.py" or "__pycache__" in str(path):
        continue
    if "record_rtsp_url" in path.read_text(encoding="utf-8"):
        hits.append(path.name)
check(f"no consumer outside the schema {hits or ''}", not hits)

print()
print("5. device identity: one stable CAM_nn per camera, never recycled")

import json                                                        # noqa: E402
import shutil                                                      # noqa: E402
import tempfile                                                    # noqa: E402

from config.camera_config import CameraConfig                # noqa: E402

device_expr = dict(zip([k.value for k in ret.keys],
                       [ast.unparse(v) for v in ret.values]))["device"]
check(f"`device` sends the stable label, not the make ({device_expr})",
      "device_label" in device_expr and "manufacturer" not in device_expr)

from config.settings import settings                                # noqa: E402

_data_dir = settings.data_dir
_tmp = tempfile.mkdtemp(prefix="ceravis-device-labels-")
settings.data_dir = _tmp
try:
    cfg = CameraConfig()
    cfg.add(Camera(**LOUNGE))
    cfg.add(Camera(**LIVING))
    labels = [c.device_label for c in cfg.get_all()]
    check(f"each camera is allocated its own label {labels}",
          labels == ["CAM_01", "CAM_02"])

    cfg.delete("LOUNGE")
    cfg.add(Camera(**{**LOUNGE, "room_name": "STUDY"}))
    by_id = {c.camera_id: c.device_label for c in cfg.get_all()}
    check(f"a deleted camera's label is retired, not reused {by_id}",
          by_id.get("STUDY") == "CAM_03")

    cfg.update("STUDY", Camera(**{**LOUNGE, "room_name": "STUDY"}))
    check("an update that omits the field keeps the stored label",
          cfg.get_by_id("STUDY").device_label == "CAM_03")

    (Path(_tmp) / "cameras.json").write_text(json.dumps([
        {**LOUNGE, "device_label": "cam_02"},
        {**LIVING, "device_label": "CAM_02"},
        {**LOUNGE, "room_name": "HALL", "device_label": ""},
    ]), encoding="utf-8")
    changed = CameraConfig().ensure_device_labels()
    repaired = [c.device_label for c in CameraConfig().get_all()]
    check(f"blank/duplicate/mis-cased labels all repaired {repaired}",
          repaired == ["CAM_02", "CAM_03", "CAM_04"] and changed == 3)
    check("every label is unique after repair",
          len(repaired) == len(set(repaired)))
    check("the migration is idempotent — a second run writes nothing",
          CameraConfig().ensure_device_labels() == 0)
finally:
    settings.data_dir = _data_dir
    shutil.rmtree(_tmp, ignore_errors=True)

check("the label is never empty on the wire (camera_id is the fallback)",
      "c.camera_id" in device_expr)

print()
if FAILURES:
    print(f"{len(FAILURES)} check(s) FAILED:")
    for f in FAILURES:
        print(f"  - {f}")
    sys.exit(1)
print("All camera record-shape checks passed.")
