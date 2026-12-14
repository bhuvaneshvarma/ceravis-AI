from __future__ import annotations

import logging
import math
import re
import threading
import time
from collections import deque

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request
from pydantic import BaseModel

from common.device_identity import identity
from config.account_config import (
    AccountConfig, effective_edge_id,
)
from config.camera_config import CameraConfig
from maintenance import recipient_reset
from integration.ceravis_api import (
    CeravisApiError,
    delete_camera as cloud_delete_camera,
    get_user_details,
    is_configured,
    room_to_enum,
    save_cameras,
    send_otp,
    unassign_device,
    verify_otp,
)


router = APIRouter(prefix="/api/v1/account", tags=["Account"])
account_config = AccountConfig()
logger = logging.getLogger("account")
# When this process started: a page that waits out a restart polls until it changes.
_BOOTED_AT = time.time()

# One care recipient per device (owner, 2026-12-14): another person never
# signs in while one is assigned here — not even after a typed yes. The device
# is handed to someone else only after Setup's "Remove care recipient" (their
# code + the app server's unassign).
ANOTHER_RECIPIENT = ("This device is set up for another care recipient. Remove them "
                     "first (the profile menu, top right: Remove care recipient), then sign in "
                     "with the new email.")


def _keep_tunnel_keyed(background_tasks: BackgroundTasks) -> tuple[bool, dict | None]:
    """Make sure the frp tunnel routes this device's edge_id (the FMS one).
    Re-applied only when it does not AND the privileged helper can do it —
    never on every login. Returns (provisioning, remote) for the login page:
    `provisioning` = a tunnel restart is really about to happen."""
    edge_id = effective_edge_id()
    if not edge_id:
        return False, None
    from integration.edge_provision import apply_edge_id_async, provisioning_report
    remote = provisioning_report(edge_id)
    if remote["helper_installed"] and not remote["keyed"]:
        background_tasks.add_task(apply_edge_id_async, edge_id)
        return True, remote
    return False, remote


def _cloud_camera(c) -> dict:
    """One camera in the app-server saveCamera shape (camelCase). Every contract
    key is sent, but only the camera's identity and capabilities carry a value:
    device, model, supplier, room, ptzSupported, isEnabled. The rest never leave
    the device and go out empty (the backend made them optional): the stream and
    ONVIF addresses are LAN-only, so the cloud cannot use them and the CloudFront
    WAF rejects a body carrying an IP-address URL; the ONVIF credentials are
    secrets; the live link carries the edge_id. `room` is normalized to the
    server CameraName enum (KITCHEN, LIVING_ROOM, …)."""
    return {
        # `device` is this camera's STABLE UNIQUE identity on the device —
        # CAM_01, CAM_02, ... — allocated once by CameraConfig and never reused.
        # It used to carry the ONVIF manufacturer, which is the same string on
        # every camera in a house ("tp-link") and so could not tell two of them
        # apart; the make is still legible from `model`. The camera_id fallback
        # (the ROOM) only fires if a record somehow escaped label allocation, so
        # this key is never empty and never duplicated across a house.
        # model/supplier still come from ONVIF GetDeviceInformation, filled on
        # save. `supplier` carries the SERIAL number — the backend renames that
        # key to serialNumber later.
        "device": c.device_label or c.camera_id,
        "model": c.model or "",                # ONVIF model
        "supplier": c.serial or "",            # ONVIF serial number
        "room": room_to_enum(c.room_name),     # -> server CameraName enum
        "ptzSupported": bool(c.ptz_supported),
        "isEnabled": bool(c.is_enabled),
        # Device-only — always sent empty (see the docstring).
        "url": "", "webrtcUrl": "", "hlsUrl": "",
        "rtspUrl": "", "recordRtspUrl": "",
        "onvifXaddr": "", "onvifUsername": "", "onvifPassword": "",
        "onvifProfileToken": "", "onvifPtzToken": "",
    }


class RequestOtpRequest(BaseModel):
    email: str


def _login_error(exc: CeravisApiError) -> str:
    """The login screen's words for an app-server call that could not be made:
    a plain retry message when the server is unreachable or broken (5xx), the
    error itself otherwise (e.g. the server is not configured on this device)."""
    if not is_configured() or (exc.status is not None and exc.status < 500):
        return str(exc)
    if exc.status is None:
        return ("Couldn't reach the CERAVIS server. Check this device's internet "
                "connection and try again.")
    return "The CERAVIS server couldn't handle this right now. Please try again in a moment."


class CodeLimits:
    """Limits on the one-time codes this device asks for and checks — sign-in
    and removing the care recipient share them, per email (any case), so a
    code cannot be guessed and an inbox cannot be flooded through the device.
    The app server keeps its own limits; these stop a caller here first.

      send   one code per email every `send_gap` s (the screens' resend timer),
             at most `send_max` per `window`
      check  at most `wrong_max` wrong codes per email per `window`, and
             `wrong_max_all` on the device for all emails together (guessing
             across many emails)

    No per-address limit: through the tunnel every caller arrives from
    127.0.0.1. In memory: a restart is not a way in from outside."""

    def __init__(self, send_gap: float = 30, send_max: int = 5, wrong_max: int = 5,
                 wrong_max_all: int = 30, window: float = 15 * 60,
                 clock=time.monotonic) -> None:
        self.send_gap, self.send_max, self.window = send_gap, send_max, window
        self._clock = clock
        self.wrong_max, self.wrong_max_all = wrong_max, wrong_max_all
        self._sent: dict[str, deque] = {}
        self._wrong: dict[str, deque] = {}
        self._wrong_all: deque = deque()
        self._lock = threading.Lock()

    def _recent(self, q: deque, now: float) -> deque:
        while q and q[0] <= now - self.window:
            q.popleft()
        return q

    def _book(self, table: dict, email: str, now: float) -> deque:
        q = self._recent(table.setdefault(email.casefold(), deque()), now)
        for key in [k for k, v in table.items() if not self._recent(v, now)]:
            del table[key]                           # forget emails gone quiet
        return table.setdefault(email.casefold(), q)

    def send_refusal(self, email: str) -> dict | None:
        """None when a code may go to `email` now (and books it), else the
        refusal: {reason, retryAfter}."""
        now = self._clock()
        with self._lock:
            q = self._book(self._sent, email, now)
            wait = max(q[-1] + self.send_gap - now if q else 0,
                       q[0] + self.window - now if len(q) >= self.send_max else 0)
            if wait <= 0:
                q.append(now)
                return None
        return {"reason": (f"Please wait {_span(wait)} before asking for a new code."
                           if len(q) < self.send_max else
                           f"Too many codes asked for this email. Try again in {_span(wait)}."),
                "retryAfter": math.ceil(wait)}

    def check_refusal(self, email: str) -> dict | None:
        """None when a code for `email` may be checked now, else the refusal."""
        now = self._clock()
        with self._lock:
            q = self._book(self._wrong, email, now)
            everyone = self._recent(self._wrong_all, now)
            wait = max(q[0] + self.window - now if len(q) >= self.wrong_max else 0,
                       everyone[0] + self.window - now if len(everyone) >= self.wrong_max_all else 0)
        if wait <= 0:
            return None
        return {"reason": f"Too many wrong codes. Try again in {_span(wait)}.",
                "retryAfter": math.ceil(wait)}

    def checked(self, email: str, right: bool) -> None:
        """Book a code the app server answered: a right one clears the email."""
        now = self._clock()
        with self._lock:
            if right:
                self._wrong.pop(email.casefold(), None)
            else:
                self._book(self._wrong, email, now).append(now)
                self._wrong_all.append(now)


def _span(secs: float) -> str:
    secs = math.ceil(secs)
    return f"{secs} s" if secs < 90 else f"{(secs + 59) // 60} min"


code_limits = CodeLimits()


def _held_email() -> str:
    """The email of the care recipient this device serves (account.json), or ""."""
    return (account_config.get().get("email") or "").strip()


def _same_person(stored: dict, details: dict) -> bool:
    """The app server's details for a sign-in name the care recipient this
    device already holds: the same first and last name (any case), and the
    same gender when both give one."""
    def norm(v):
        return " ".join(str(v or "").split()).casefold()
    if not (norm(stored.get("firstName")) and norm(stored.get("lastName"))):
        return False
    same = all(norm(stored.get(k)) == norm(details.get(k)) for k in ("firstName", "lastName"))
    g1, g2 = norm(stored.get("gender")), norm(details.get("gender"))
    return same and (not g1 or not g2 or g1 == g2)


@router.post("/request-otp")
def request_otp(req: RequestOtpRequest):
    """Kick off the login one-time-code for a care recipient signing in on this
    edge device: POST the email to app.ceravishealth `/v1/ai/sendOtp`, which
    emails a 5-digit code. Returns {"sent": True} only when the server accepts it
    (the account exists); {"sent": False, reason} otherwise — the server's own
    message when it gives one — so the UI knows whether to advance to the code
    screen. The full exchange lands in the wire log.

    While a care recipient is assigned here, the device keeps its key whatever
    email is typed (`assigned_here`). Another email reaches the app server
    only to let IT decide: it sends a code only for the care recipient the
    device is assigned to there (their email changed), and refuses anyone else
    — then the screen says to remove the current care recipient first.
    """
    email = (req.email or "").strip()
    if not email:
        return {"sent": False, "reason": "Email is required"}
    refusal = code_limits.send_refusal(email)
    if refusal:
        logger.warning("login code for %s not asked for: %s", email, refusal["reason"])
        return {"sent": False, **refusal}
    held = _held_email()
    other = bool(held) and held.casefold() != email.casefold()
    try:
        ok, reason = send_otp(email, assigned_here=bool(held))
    except CeravisApiError as exc:
        logger.warning("sendOtp failed for %s: %s", email, exc)
        return {"sent": False, "reason": _login_error(exc)}
    if not ok:
        logger.info("sendOtp refused for %s: %s", email, reason)
        return {"sent": False, "reason": ANOTHER_RECIPIENT if other else reason}
    logger.info("login OTP sent to %s", email)
    return {"sent": True, "email": email}


class VerifyRequest(BaseModel):
    email: str
    phone: str | None = None
    # The 5-digit login code the recipient typed; checked with the app server
    # (/v1/ai/verifyOtp) BEFORE the account is fetched.
    otp: str | None = None


def _account_from(user: dict, email: str, phone: str | None) -> dict:
    """The care account kept on this device: who it serves. Never an app-server
    user id or device token (the app server finds the patient from the device's
    assignment) and never an edge_id (the FMS issued that to the device)."""
    return {
        "firstName": user.get("firstName"),
        "lastName": user.get("lastName"),
        "email": user.get("email") or email,
        "phone": (phone or "").strip(),
        "gender": user.get("gender"),
        "role": user.get("role"),
        "tier": user.get("tier"),
    }


def _signed_in(account: dict, background_tasks: BackgroundTasks, fresh: bool) -> dict:
    """The answer to a sign-in that checked out. `fresh` = a new care recipient
    (the setup wizard opens), else the live wall."""
    provisioning, remote = _keep_tunnel_keyed(background_tasks)
    return {"verified": True, "user": account, "fresh": fresh,
            "edgeId": effective_edge_id() or None,
            "provisioning": provisioning, "remote": remote}


@router.post("/verify")
def verify(req: VerifyRequest, request: Request, background_tasks: BackgroundTasks):
    """
    Gate the setup wizard. First check the login one-time code with the app
    server (/v1/ai/verifyOtp). Its confirmation carries the account itself.
    Then EVERY sign-in reports this device to the server: /v1/ai/userDetails
    with {email, deviceId}, so the server maps the device (its FMS record in
    the shared DB) to the account; its account answer is used only when the
    confirmation has none. Persist the account and
    return it so the next screen can pre-fill. The edge_id is never taken from
    here: the FMS issued it to this device (config.account_config). Every
    app-server hit is recorded in the wire log.

    ANOTHER person never signs in while a care recipient is assigned here
    (ANOTHER_RECIPIENT). A different email gets in only when the app server
    sent it the code (it is the assigned care recipient's new email) AND its
    details name the same person: account.json then takes the new email.
    """
    email = (req.email or "").strip()
    if not email:
        return {"verified": False, "reason": "Email is required"}
    # 1) The one-time code must check out before we fetch anything — and only
    # a well-formed code is worth asking the server about.
    otp = re.sub(r"\s+", "", req.otp or "")
    if not re.fullmatch(r"[0-9]{5}", otp):
        return {"verified": False, "reason": "Enter the 5-digit code from your email."}
    refusal = code_limits.check_refusal(email)
    if refusal:
        logger.warning("login code for %s not checked: %s", email, refusal["reason"])
        return {"verified": False, **refusal}
    try:
        ok, reason, verified = verify_otp(email, otp)
    except CeravisApiError as exc:
        logger.warning("verifyOtp failed for %s: %s", email, exc)
        return {"verified": False, "reason": _login_error(exc)}
    code_limits.checked(email, ok)
    if not ok:
        logger.info("login code not accepted for %s: %s", email, reason)
        return {"verified": False, "reason": reason}

    # 2) Tell the app server which device this sign-in happens on (userDetails
    # carries this device's deviceId). A report: a failure here never blocks a
    # sign-in the confirmation (or the stored account) already allows.
    verified = verified or {}
    try:
        details, details_error = get_user_details(email), None
    except CeravisApiError as exc:
        details, details_error = None, exc
        logger.warning("userDetails failed for %s (sign-in continues): %s", email, exc)

    # 3) RETURNING device — account.json already holds THIS recipient. The local
    # account stays the source of truth (userDetails above only reported the
    # device; its answer does not overwrite it). We only make sure the frp
    # tunnel is still keyed to this device's edge_id, then let the operator
    # straight into the app. `fresh:false` tells the login page to open the
    # Live Wall (not the onboarding wizard). The edge_id is the FMS's, so what
    # the app server calls this device never changes the route.
    stored = account_config.get()
    stored_email = (stored.get("email") or "").strip().casefold()
    if stored_email and stored_email == email.casefold():
        logger.info("returning login: %s", email)
        return _signed_in(stored, background_tasks, fresh=False)

    # 4) A DIFFERENT email while a care recipient is assigned here: only that
    # same person under a new email (their details must match), never another.
    if stored_email:
        if not details or not _same_person(stored, details):
            logger.warning("sign-in by %s refused: the device serves %s (%s)", email,
                           stored.get("email"), "details unavailable" if not details
                           else "another person")
            return {"verified": False, "reason": (_login_error(details_error)
                    if details is None and details_error is not None else ANOTHER_RECIPIENT)}
        account = {**stored, "email": email}
        account_config.save(account)
        logger.warning("care recipient's email changed: %s -> %s", stored.get("email"), email)
        return _signed_in(account, background_tasks, fresh=False)

    # 5) FRESH registration (no care recipient here yet) — the account the
    # server confirmed with the code, else the userDetails answer, and onboard
    # via the wizard (`fresh:true`).
    user = verified if verified.get("email") else details
    if not user and details_error is not None:
        return {"verified": False, "reason": _login_error(details_error)}
    if not user:
        return {"verified": False,
                "reason": "No CERAVIS account found for this email"}
    # setupDone: false until the Setup wizard's Finish — the console shows
    # Setup only until then (a new care recipient's first sign-in only).
    account = {**_account_from(user, email, req.phone), "setupDone": False}
    account_config.save(account)
    logger.info("account verified (fresh): %s", account["email"])
    return _signed_in(account, background_tasks, fresh=True)


# Removing the care recipient — two steps, confirmed by a code to their email:
#   1. remove-recipient/code   sendOtp to the care recipient's email
#   2. remove-recipient {otp}  verifyOtp -> unassignDevice (the app server lets
#                              the device go) -> the account leaves at once,
#                              every browser is signed out, their data is erased
#                              and their logs set apart when the service restarts
#                              (maintenance.recipient_reset)
# Nothing changes on the device unless the code AND the unassign succeed.
_NO_RECIPIENT = "No care recipient is assigned to this device."


@router.post("/remove-recipient/code")
def remove_recipient_code():
    """Step 1: email the care recipient a code that confirms their removal."""
    email = (account_config.get().get("email") or "").strip()
    if not email:
        return {"sent": False, "reason": _NO_RECIPIENT}
    refusal = code_limits.send_refusal(email)
    if refusal:
        return {"sent": False, **refusal}
    try:
        ok, reason = send_otp(email, assigned_here=True)     # the care recipient served here
    except CeravisApiError as exc:
        logger.warning("removal code not sent to %s: %s", email, exc)
        return {"sent": False, "reason": _login_error(exc)}
    logger.info("removal code %s to %s", "sent" if ok else f"refused ({reason})", email)
    return {"sent": True, "email": email} if ok else {"sent": False, "reason": reason}


class RemoveRecipientRequest(BaseModel):
    otp: str = ""


def _free_cameras() -> tuple[bool, str, list[str]]:
    """Delete this device's cameras from the care recipient on the app server
    (PUT /v1/ai/cameras/delete, one call per room), so the next care recipient
    can be given them. Runs while the device is still assigned: after
    unassignDevice the server no longer knows whose cameras they are. The
    cameras stay on the device; the next care recipient's Setup sends them
    again (saveCamera).

    A camera the server refuses (4xx: e.g. it never had it) is already gone and
    logged; a server that cannot be reached or fails (no answer, 5xx) stops
    the removal; the cameras it had already deleted are sent back (saveCamera)
    so the care recipient keeps them all. Returns (ok, reason, rooms freed)."""
    try:
        cams = CameraConfig().get_all()
    except Exception as exc:                    # noqa: BLE001 — an unreadable list frees nothing
        logger.warning("care recipient removal: the camera list cannot be read (%s) — no "
                       "camera deleted on the app server", exc)
        cams = []
    rooms = sorted({room_to_enum(c.room_name) for c in cams})
    freed = []
    for room in rooms:
        try:
            cloud_delete_camera(room)
            freed.append(room)
        except CeravisApiError as exc:
            if exc.status is None or exc.status >= 500:
                logger.warning("care recipient removal stopped: camera %s not deleted "
                               "on the app server: %s", room, exc)
                _restore_cameras([c for c in cams if room_to_enum(c.room_name) in freed])
                return False, _login_error(exc), []
            logger.warning("camera %s: the app server refused its delete (taken as "
                           "already gone): %s", room, exc)
    return True, "", freed


def _restore_cameras(cams: list) -> None:
    """A stopped removal: send back the cameras it had deleted (best effort)."""
    if not cams:
        return
    try:
        save_cameras([_cloud_camera(c) for c in cams])
        logger.info("removal stopped: %d camera(s) sent back to the app server", len(cams))
    except Exception as exc:                    # noqa: BLE001 — best effort, never fails the answer
        logger.warning("removal stopped: %d camera(s) could not be sent back (%s) — "
                       "the next Setup or the Cameras page sends them again", len(cams), exc)


@router.post("/remove-recipient")
def remove_recipient(req: RemoveRecipientRequest, request: Request,
                     background_tasks: BackgroundTasks):
    """Step 2: the code checks out, the app server unassigns the device, then
    the care recipient leaves it — the account at once (every browser signed
    out), the rest when the service restarts. Before the unassign, the
    device's cameras are deleted from the care recipient on the app server
    (_free_cameras) so the next one can be given them; on the device the
    cameras, the fleet enrollment, the key and settings stay. `codeUsed` = ask
    for a new code."""
    acct = account_config.get()
    email = (acct.get("email") or "").strip()
    if not email:
        return {"removed": False, "reason": _NO_RECIPIENT}
    otp = re.sub(r"\s+", "", req.otp or "")
    if not re.fullmatch(r"[0-9]{5}", otp):
        return {"removed": False, "reason": "Enter the 5-digit code from the email."}
    refusal = code_limits.check_refusal(email)
    if refusal:
        return {"removed": False, "codeUsed": False, **refusal}
    code_used = False
    try:
        ok, reason, _ = verify_otp(email, otp)
        code_limits.checked(email, ok)
        if ok:
            code_used = True
            ok, reason, freed = _free_cameras()
            if freed:
                logger.info("cameras deleted on the app server for %s: %s",
                            email, ", ".join(freed))
        if ok:
            ok, reason = unassign_device(email)
    except CeravisApiError as exc:
        logger.warning("care recipient removal stopped for %s: %s", email, exc)
        ok, reason = False, _login_error(exc)
    if not ok:
        if code_used:
            reason = f"{reason.rstrip('.')}. Nothing was removed — request a new code and try again."
        return {"removed": False, "reason": reason, "codeUsed": code_used}
    from api.auth import session_of
    who = (session_of(request) or {}).get("email") or "this device"
    account_config.clear()
    recipient_reset.request("care recipient removed", who, acct)
    background_tasks.add_task(recipient_reset.restart_soon)
    logger.warning("care recipient %s unassigned and removed from this device by %s",
                   email, who)
    return {"removed": True, "restarting": True, "bootedAt": _BOOTED_AT}


@router.post("/sync-cameras")
def sync_cameras(camera_id: str | None = None):
    """
    Push registered camera(s) to the app server for this device's patient (the
    server knows it from the device): PUT /v1/ai/saveCamera, one record per camera carrying
    its identity and capabilities only (device, model, supplier, room,
    ptzSupported, isEnabled); addresses, credentials and the live link stay on
    the device — see _cloud_camera.

    `camera_id` (optional) pushes ONLY that one camera — used when a single new
    camera is added on cameras.html, so the server isn't re-sent cameras it
    already has (which it rejects as duplicates). The setup wizard's Continue
    omits it to push the whole first-time batch.
    """
    if not (account_config.get().get("email") or "").strip():
        return {"synced": False, "reason": "Account not verified — verify first"}
    cams = CameraConfig().get_all()
    if camera_id:
        cams = [c for c in cams if c.camera_id == camera_id]
        if not cams:
            return {"synced": False, "reason": f"Camera {camera_id} not found"}
    if not cams:
        return {"synced": False, "reason": "No cameras registered yet"}

    cameras = [_cloud_camera(c) for c in cams]
    logger.info("sync-cameras: pushing %d camera(s): %s",
                len(cameras), [(c["device"], c["room"]) for c in cameras])

    try:
        result = save_cameras(cameras)
    except CeravisApiError as exc:
        logger.warning("saveCamera failed: %s", exc)
        return {"synced": False, "reason": str(exc), "count": len(cameras)}
    logger.info("saveCamera: %d camera(s) sent", len(cameras))
    return {"synced": True, "count": len(cameras), "cameras": cameras, "server": result}


def setup_done(acct: dict) -> bool:
    """Setup is finished unless a new care recipient's sign-in marked it open
    (an account saved before the mark existed counts as finished)."""
    return acct.get("setupDone") is not False


@router.post("/setup-done")
def finish_setup() -> dict:
    """The Setup wizard's Finish: from now on the console hides Setup, until
    the care recipient is removed (account.json goes with them)."""
    acct = account_config.get()
    if not acct.get("email"):
        raise HTTPException(409, _NO_RECIPIENT)
    if not setup_done(acct):
        account_config.save({**acct, "setupDone": True})
        logger.info("setup finished for %s", acct.get("email"))
    return {"setupDone": True}


@router.get("")
def get_account(request: Request):
    """Return the stored verified account (so the wizard can resume) plus
    whether the app-server integration is configured on this device.

    `edge_id` is the CANONICAL routing token — the same value the edge serves
    its MediaMTX paths under and frp routes on. LAN-served UI pages read it to
    build a camera's live-stream path; through the tunnel they already know it
    (it is the URL prefix) and never ask.

    Not signed in: only whether an account exists, whether the server is set up
    and when the service started (the sign-in page waits on that across a
    restart) — never the account's email, details or edge_id."""
    acct = account_config.get()
    from api.auth import signed_in
    if not signed_in(request):
        return {"verified": bool(acct.get("email")), "user": None,
                "configured": is_configured(), "bootedAt": _BOOTED_AT}
    # `remote` is the SAME provisioning summary the verify response carries, read
    # live from frpc.toml — so after the background apply runs, the wizard's
    # reconnect poll can confirm the tunnel is REALLY keyed (remote.keyed) rather
    # than assuming success, and show the manual command if it isn't.
    from integration.edge_provision import provisioning_report
    return {
        "verified": bool(acct.get("email")),
        "user": acct or None,
        "device_id": identity().name,           # what the screens show
        "edge_id": effective_edge_id(),         # routing only (live paths), never shown
        "configured": is_configured(),
        "setupDone": setup_done(acct),
        "remote": provisioning_report(),
        "bootedAt": _BOOTED_AT,
    }
