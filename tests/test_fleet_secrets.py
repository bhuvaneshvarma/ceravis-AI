"""
The fleet's secrets from ceravis-secrets.env, on the device (owner, 2026-12-10):

  1. the central FMS's live token — the two-part stream token sealed with the
     FMS's secret (FMS_HMAC_SECRET): opens LIVE only, on this device only,
     used once, never after its exp; a device-sealed token cannot pretend to
     be the FMS's; no secret set = refused;
  2. the camera login (CAMERA_USERNAME / CAMERA_PASSWORD): a scanned Tapo
     camera is "auto"; probing it with no login uses the device's and the
     reply's URIs carry no login; saving it puts the login back on the device;
     a camera with its own typed login is left alone;
  3. the Tapo password (TAPO_PASSWORD) becomes talk-back's home password at
     start, unless an operator typed one;
  4. the installer takes the new keys, stores them root-only, hands four to
     the app, and runs the central agent's command once.

    python tests/test_fleet_secrets.py
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import sys
import tempfile
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "edge"))
_TMP = Path(tempfile.mkdtemp(prefix="ceravis-fleet-secrets-"))
os.environ["DATA_DIR"] = str(_TMP)

from api import control_auth as ca                                  # noqa: E402
from common.device_identity import identity                         # noqa: E402
from config.settings import settings                                # noqa: E402
from integration import ceravis_api                                 # noqa: E402

FAILURES: list[str] = []


def check(label: str, ok: bool, detail: str = "") -> None:
    print(f"  {'ok  ' if ok else 'FAIL'}  {label}{('  — ' + detail) if detail else ''}")
    if not ok:
        FAILURES.append(label)


def refused(fn) -> str | None:
    try:
        fn()
    except ca.TokenError as exc:
        return str(exc)
    return None


DEVICE_KEY = "25797315d0eb01a23b57c60b19f4e2c4def9cf364ee2cf93d1fc6dcfe9784fbb"   # dummy
FMS_SECRET = "dummy-fms-secret-for-tests-only"                                    # dummy
ME = identity().name
(_TMP / ceravis_api.EDGE_KEY_FILE).write_text(DEVICE_KEY, encoding="utf-8")


# The FMS's snippet, as handed to the devops team (DOCS/fms_live_token.py).
def live_bearer(secret: str, device_id: str, camera: str | None = None,
                ttl: int = 60, sub: str = "central-fms", act: str = "live") -> str:
    now = int(time.time())
    claims = {"aud": device_id, "act": act, "iat": now, "exp": now + ttl,
              "jti": uuid.uuid4().hex, "sub": sub}
    if camera:
        claims["cam"] = camera
    part1 = base64.urlsafe_b64encode(
        json.dumps(claims, separators=(",", ":")).encode()).rstrip(b"=").decode()
    seal = hmac.new(secret.encode(), part1.encode(), hashlib.sha256).hexdigest()
    return f"{part1}.{seal}"


# --------------------------------------------------------------------------
print("\n1. the central FMS's live token")
settings.fms_hmac_secret = ""
check("no FMS secret on the device: an FMS token is refused",
      refused(lambda: ca.verify_token(live_bearer(FMS_SECRET, ME), "live", once=True)) is not None)
settings.fms_hmac_secret = FMS_SECRET
t = live_bearer(FMS_SECRET, ME)
claims = ca.verify_token(t, "live", "LOUNGE", once=True)
check("an FMS token opens live on this device, its sub naming the FMS",
      claims.get("sub") == "central-fms")
check("...once: the same token again is refused",
      refused(lambda: ca.verify_token(t, "live", once=True)) == ca.REPEATED)
for act in ("playback", "ptz", "talk", "snapshot", "control"):
    why = refused(lambda: ca.verify_token(live_bearer(FMS_SECRET, ME, act=act), act, once=True))
    check(f"an FMS token never opens {act}", bool(why) and "live only" in why, why or "ACCEPTED")
check("an FMS token for another device is refused",
      refused(lambda: ca.verify_token(live_bearer(FMS_SECRET, "OTHER-DEVICE"), "live", once=True))
      == "for another device")
check("an FMS token for one camera does not open another",
      refused(lambda: ca.verify_token(live_bearer(FMS_SECRET, ME, camera="LOUNGE"),
                                      "live", "KITCHEN", once=True)) == "for another camera")
old = live_bearer(FMS_SECRET, ME, ttl=60)
part1 = json.loads(base64.urlsafe_b64decode(old.split(".")[0] + "=="))
now = int(time.time())
past = dict(part1, iat=now - 120, exp=now - 60)
p1 = base64.urlsafe_b64encode(json.dumps(past).encode()).rstrip(b"=").decode()
check("an expired FMS token is refused",
      refused(lambda: ca.verify_token(f"{p1}.{hmac.new(FMS_SECRET.encode(), p1.encode(), hashlib.sha256).hexdigest()}",
                                      "live", once=True)) == ca.EXPIRED)
check("a central-fms token sealed with the DEVICE key is refused (its key is the FMS's only)",
      refused(lambda: ca.verify_token(live_bearer(DEVICE_KEY, ME), "live", once=True))
      == "signature does not match")
check("a token sealed with the FMS secret but another sub is refused (not the FMS's)",
      refused(lambda: ca.verify_token(live_bearer(FMS_SECRET, ME, sub="carer-7"), "live", once=True))
      == "signature does not match")
check("another secret's seal is refused",
      refused(lambda: ca.verify_token(live_bearer("not-the-secret", ME), "live", once=True)) is not None)
# A token the DEVICE key sealed that names the FMS marker itself stays a
# device token: still taken for playback (the device's own rules), never
# turned into an FMS one.
forged = dict(aud=ME, act="playback", iat=now, exp=now + 60, jti=uuid.uuid4().hex)
forged["\x00fms"] = True
p1 = base64.urlsafe_b64encode(json.dumps(forged).encode()).rstrip(b"=").decode()
dev = f"{p1}.{hmac.new(DEVICE_KEY.encode(), p1.encode(), hashlib.sha256).hexdigest()}"
c = ca.verify_token(dev, "playback", once=True)
check("a device-sealed token cannot claim to be the FMS's", "\x00fms" not in c)
check("the device's own tokens still work beside the FMS's (playback with the device key)",
      c.get("act") == "playback")

# --------------------------------------------------------------------------
print("\n2. the camera login: the scan connects the hotspot's cameras by itself")
from fastapi import HTTPException                                    # noqa: E402
from api import discovery_routes as dr                               # noqa: E402
from api import camera_routes as cr                                  # noqa: E402
from schemas.cameras import Camera                                   # noqa: E402

settings.camera_username, settings.camera_password = "", ""
check("no camera login on the device: nothing is automatic", dr.device_login() is None)
settings.camera_username, settings.camera_password = "fleetcam", "p@ss:word/1"
check("the device's camera login", dr.device_login() == ("fleetcam", "p@ss:word/1"))

found = [{"ip": "10.42.0.20", "xaddr": "http://10.42.0.20:2020/onvif/device_service",
          "name": "Tapo C220", "via": "multicast"},
         {"ip": "10.42.0.21", "xaddr": "http://10.42.0.21:2020/onvif/device_service",
          "name": "Other camera", "via": "multicast"},
         {"ip": "192.168.0.50", "xaddr": "http://192.168.0.50/onvif/device_service",
          "name": "Home Wi-Fi camera", "via": "multicast"}]
reply = {"device": {"manufacturer": "TP-LINK", "model": "C220"}, "ptz": True,
         "profiles": [{"token": "p1", "codec": "H264", "width": 2560, "height": 1440,
                       "uri": "rtsp://10.42.0.20:554/stream1"}],
         "recommended": {"token": "p1", "uri": "rtsp://10.42.0.20:554/stream1"},
         "ai": {"token": "", "uri": ""}}
signed_in = []
def fake_probe(xaddr, user, pw, **kw):
    signed_in.append((xaddr, user, pw))
    if "10.42.0.21" in xaddr:
        raise dr.OnvifError("401 Unauthorized")
    return dict(reply)
dr.discover = lambda **kw: [dict(c) for c in found]
dr.probe = fake_probe
dr._added_ips = lambda: set()
out = dr.scan()
rows = {r["ip"]: r for r in out["cameras"]}
check("a hotspot camera that takes the login is ready, with its model and PTZ",
      rows["10.42.0.20"]["ready"] and rows["10.42.0.20"]["model"] == "TP-LINK C220"
      and rows["10.42.0.20"]["ptz"] is True)
check("one that refuses it is not, and says why",
      not rows["10.42.0.21"]["ready"] and rows["10.42.0.21"]["reason"] == "login refused")
check("a camera off the hotspot is listed, never signed in to",
      not rows["192.168.0.50"]["ready"] and rows["192.168.0.50"]["reason"]
      == "not on the camera hotspot" and all("192.168" not in x for x, _, _ in signed_in))
check("the scan signs in with the device's login",
      {(u, pw) for _, u, pw in signed_in} == {("fleetcam", "p@ss:word/1")})
check("nothing the browser gets carries a login, a stream or an ONVIF address",
      all(k not in json.dumps(out) for k in ("fleetcam", "p@ss", "rtsp://", "onvif")))

def refused(fn, *a):
    try:
        fn(*a)
    except HTTPException as exc:
        return exc.status_code
    return None
check("no preview of a camera the scan did not connect",
      refused(dr.preview, "10.42.0.21") == 404 and refused(dr.preview, "192.168.0.50") == 404)
check("...and no saving one", refused(dr.add, "10.42.0.21", dr.AddRequest(room_name="LOUNGE"), None) == 404)

saved = {}
cr.create_camera = lambda cam, request: (saved.update(cam=cam), {"status": "created",
                                                                  "camera_id": "LOUNGE"})[1]
res = dr.add("10.42.0.20", dr.AddRequest(room_name="LOUNGE"), None)
cam = saved["cam"]
check("saving a ready camera stores the device's login, on the device",
      res["camera_id"] == "LOUNGE"
      and cam.rtsp_url.startswith("rtsp://fleetcam:p%40ss%3Aword%2F1@10.42.0.20")
      and (cam.onvif_username, cam.onvif_password) == ("fleetcam", "p@ss:word/1")
      and cam.onvif_xaddr == found[0]["xaddr"] and cam.ptz_supported and cam.onvif_profile_token == "p1")
check("a saved camera is no longer offered", refused(dr.add, "10.42.0.20",
                                                     dr.AddRequest(room_name="KITCHEN"), None) == 404)
settings.camera_username, settings.camera_password = "", ""
rows = {r["ip"]: r for r in dr.scan()["cameras"]}
check("a device with no camera login connects nothing, and says so",
      not rows["10.42.0.20"]["ready"] and rows["10.42.0.20"]["reason"] == "this device has no camera login")
settings.camera_username, settings.camera_password = "fleetcam", "p@ss:word/1"

stored = Camera(room_name="LOUNGE", rtsp_url="rtsp://fleetcam:p%40ss@10.42.0.20:554/stream1",
                ai_rtsp_url="rtsp://fleetcam:p%40ss@10.42.0.20:554/stream2",
                onvif_xaddr="http://10.42.0.20:2020/onvif/device_service",
                onvif_username="fleetcam", onvif_password="p@ss:word/1")
cr.camera_config = type("C", (), {"get_all": lambda self: [stored]})()
listed = json.dumps([c.model_dump() for c in cr.list_cameras()])
check("the camera list never carries a login", "fleetcam" not in listed and "p%40ss" not in listed
      and "rtsp://10.42.0.20:554/stream1" in listed)
check("...and the stored record keeps it", stored.rtsp_url.startswith("rtsp://fleetcam:"))

# --------------------------------------------------------------------------
print("\n3. the Tapo password: talk-back's home password")
from talkback import credentials as tc                               # noqa: E402

settings.tapo_password = ""
check("no Tapo password on the device: nothing stored", tc.use_device_password() is False
      and not tc.home_configured())
settings.tapo_password = "TpLink-account-1"
check("the device's Tapo password becomes the home password", tc.use_device_password() is True
      and tc.home_configured())
check("...once: the same one again changes nothing", tc.use_device_password() is False)
settings.tapo_password = "TpLink-account-2"
check("a changed Tapo password in the secrets replaces the device's", tc.use_device_password() is True)
tc.set_home_password("typed-by-the-installer")
tc.set_password("cam_9", "typed-for-one-camera")
check("the device's Tapo password replaces a typed one, and a typed per-camera one",
      tc.use_device_password() is True and tc._read()[tc.HOME]["source"] == "device"
      and "cam_9" not in tc._read())
check("...and then stays as it is", tc.use_device_password() is False)

# --------------------------------------------------------------------------
print("\n4. the installer")
install = (ROOT / "setup" / "install.sh").read_text(encoding="utf-8")
lib = (ROOT / "setup" / "lib.sh").read_text(encoding="utf-8")
example = (ROOT / "setup" / "usb" / "ceravis-secrets.env.example").read_text(encoding="utf-8")
agent = (ROOT / "setup" / "install_central_agent.sh").read_text(encoding="utf-8")
usb = (ROOT / "setup" / "usb" / "install.sh").read_text(encoding="utf-8")
for key in ("CAMERA_USERNAME", "CAMERA_PASSWORD", "TAPO_PASSWORD", "FMS_HMAC_SECRET",
            "CENTRAL_AGENT_CMD"):
    check(f"{key}: taken by the installer and in the template",
          key in install.split("read_secrets()")[0] and f"\n{key}=" in example)
for cred in ("camera_username", "camera_password", "tapo_password", "fms_hmac_secret"):
    check(f"{cred}: handed to the app as a credential, a setting of the same name",
          cred in lib.split("CREDENTIALS=(")[1].split(")")[0] and hasattr(settings, cred))
check("the central agent's command is NOT handed to the app",
      "central_agent_cmd" not in lib.split("CREDENTIALS=(")[1].split(")")[0])
check("the central agent runs once per command, never printed, at the install's end",
      "install_central_agent.sh" in install and "fingerprint" in agent
      and 'bash -c "$(cat "$CMD_FILE")"' in agent and "echo \"$(cat" not in agent)
# Run for real (stand-ins for root and systemctl): never installed twice.
import shutil as _sh, subprocess as _sp                               # noqa: E401,E402
_bash = _sh.which("bash")
if _bash is None:
    print("  skipped: needs bash")
else:
    def _bp(p: Path) -> str:
        t = p.as_posix()
        return f"/{t[0].lower()}{t[2:]}" if os.name == "nt" and t[1:2] == ":" else t
    _ag = _TMP / "agent"
    (_ag / "stubs").mkdir(parents=True, exist_ok=True)
    (_ag / "cred").mkdir(exist_ok=True)
    for _n, _body in {"id": "echo 0\n",
                      "systemctl": 'case "$1" in list-unit-files) [ "$AGENT" = 1 ] && '
                                   'echo "ceravis-agent.service enabled enabled" ;; '
                                   'is-active) echo active ;; esac; exit 0\n'}.items():
        (_ag / "stubs" / _n).write_bytes(("#!/bin/sh\n" + _body).encode())
        (_ag / "stubs" / _n).chmod(0o755)
    (_ag / "cred" / "central_agent_cmd").write_text(f'touch "{_bp(_ag / "ran")}"; echo "home=$HOME"')

    def _agent_run(agent: int, *args: str):
        env = {**os.environ, "AGENT": str(agent), "CERAVIS_LAYOUT_FILE": "/nonexistent",
               "CERAVIS_CREDSTORE": _bp(_ag / "cred"), "CERAVIS_PYTHON": Path(sys.executable).as_posix(),
               "CENTRAL_AGENT_DONE": _bp(_ag / "done"), "CENTRAL_AGENT_LOG": _bp(_ag / "agent.log")}
        env.pop("HOME", None)
        return _sp.run([_bash, "-c", f'export PATH="{_bp(_ag / "stubs")}:$PATH"; '
                        f'env -u HOME bash "{(ROOT / "setup/install_central_agent.sh").as_posix()}" {" ".join(args)}'],
                       capture_output=True, text=True, timeout=60, env=env)
    r = _agent_run(1)
    check("the agent already installed (ceravis-agent): NOT installed again, marked done",
          r.returncode == 0 and not (_ag / "ran").exists() and "not installed again" in r.stdout
          and (_ag / "done").exists(), r.stdout + r.stderr)
    r = _agent_run(1, "--status")
    check("...--status says installed", "central agent: installed" in r.stdout, r.stdout)
    (_ag / "done").unlink()
    r = _agent_run(0)
    check("no agent yet: the command runs once, with HOME set (the install has none)",
          r.returncode == 0 and (_ag / "ran").exists()
          and "home=/root" in (_ag / "agent.log").read_text(), r.stdout + r.stderr)
    (_ag / "ran").unlink()
    r = _agent_run(0)
    check("...and never a second time", r.returncode == 0 and not (_ag / "ran").exists()
          and "already installed" in r.stdout, r.stdout + r.stderr)
check("the install ends with every service's state", "---- services ----" in install
      and "system/health" in install)
check("the passphrase is asked on one small screen (whiptail), fed to openssl by stdin",
      "whiptail" in usb and "-pass stdin" in usb)

# --------------------------------------------------------------------------
print("\n5. the reference device's engines (collect -> ship -> reuse)")
import contextlib, io, importlib.util, shutil                        # noqa: E401,E402
spec = importlib.util.spec_from_file_location("export_models", ROOT / "setup" / "export_models.py")
em = importlib.util.module_from_spec(spec); spec.loader.exec_module(em)
bench, device = _TMP / "bench-models", _TMP / "device-models"
em._tensorrt_version = lambda: "10.3.0.30"
em._board = lambda: "nvidia,p3767-0005-super"
_catalog = em.catalog
def on(folder):
    em._models_dir = lambda: folder
    ms = _catalog()
    for m in ms:                                   # the catalog's paths, re-rooted
        rel_o = m.onnx.relative_to(m.onnx.parents[1]); m.onnx = folder / rel_o
        if m.engine is not None:
            m.engine = folder / m.engine.relative_to(m.engine.parents[1])
    em.catalog = lambda: ms
    return ms
ms = on(bench)
for m in ms:
    m.onnx.parent.mkdir(parents=True, exist_ok=True); m.onnx.write_bytes(b"onnx-" + m.name.encode())
    m.engine.write_bytes(b"engine-" + m.name.encode())
out = io.StringIO()
with contextlib.redirect_stdout(out):
    em.main(["--fingerprint"])
lines = out.getvalue().splitlines()
check("--fingerprint records a fingerprint for an engine that had none, rebuilds nothing",
      all(em._fingerprint_path(m.engine).exists() for m in ms)
      and all(m.engine.read_bytes().startswith(b"engine-") for m in ms))
check("...and lists the folder and exactly the ONNX, engines and fingerprints to ship",
      lines[0] == f"DIR {bench}" and sum(l.startswith("FILE ") for l in lines) == 3 * len(ms))
ms2 = on(device)
for m, src in zip(ms2, ms):                         # the release's ONNX = the bench's
    m.onnx.parent.mkdir(parents=True, exist_ok=True); shutil.copy2(src.onnx, m.onnx)
em.Model._build = lambda self: (_ for _ in ()).throw(AssertionError("built"))
with contextlib.redirect_stdout(io.StringIO()):
    for m in ms2:
        m.build_engine([_TMP / "nothing-here", bench])
check("a device with the same ONNX, TensorRT and board copies the engines (first matching folder)",
      all(m.engine.read_bytes().startswith(b"engine-") for m in ms2))
built = []
em.Model._build = lambda self: (built.append(self.name), self.engine.write_bytes(b"built"))
em._board = lambda: "nvidia,p3767-0003"            # another board
for m in ms2:
    m.engine.unlink(); em._fingerprint_path(m.engine).unlink()
with contextlib.redirect_stdout(io.StringIO()):
    for m in ms2:
        m.build_engine([bench])
check("another board never takes them: it builds its own", built == [m.name for m in ms2])

print()
if FAILURES:
    print(f"FAILED {len(FAILURES)}:", *FAILURES, sep="\n  ")
    sys.exit(1)
print("all fleet-secret checks passed")
