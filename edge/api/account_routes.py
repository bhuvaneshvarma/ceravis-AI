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
_BOOTED_AT = time.time()

ANOTHER_RECIPIENT = ("This device is set up for another care recipient. Remove them "
                     "first (the profile menu, top right: Remove care recipient), then sign in "
                     "with the new email.")


def _keep_tunnel_keyed(background_tasks: BackgroundTasks) -> tuple[bool, dict | None]:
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
    return {
        "device": c.device_label or c.camera_id,
        "model": c.model or "",
        "supplier": c.serial or "",
        "room": room_to_enum(c.room_name),
        "ptzSupported": bool(c.ptz_supported),
        "isEnabled": bool(c.is_enabled),
        "url": "", "webrtcUrl": "", "hlsUrl": "",
        "rtspUrl": "", "recordRtspUrl": "",
        "onvifXaddr": "", "onvifUsername": "", "onvifPassword": "",
        "onvifProfileToken": "", "onvifPtzToken": "",
    }


class RequestOtpRequest(BaseModel):
    email: str


def _login_error(exc: CeravisApiError) -> str:
    if not is_configured() or (exc.status is not None and exc.status < 500):
        return str(exc)
    if exc.status is None:
        return ("Couldn't reach the CERAVIS server. Check this device's internet "
                "connection and try again.")
    return "The CERAVIS server couldn't handle this right now. Please try again in a moment."


class CodeLimits:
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
            del table[key]
        return table.setdefault(email.casefold(), q)

    def send_refusal(self, email: str) -> dict | None:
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
    return (account_config.get().get("email") or "").strip()


def _same_person(stored: dict, details: dict) -> bool:
    def norm(v):
        return " ".join(str(v or "").split()).casefold()
    if not (norm(stored.get("firstName")) and norm(stored.get("lastName"))):
        return False
    same = all(norm(stored.get(k)) == norm(details.get(k)) for k in ("firstName", "lastName"))
    g1, g2 = norm(stored.get("gender")), norm(details.get("gender"))
    return same and (not g1 or not g2 or g1 == g2)


@router.post("/request-otp")
def request_otp(req: RequestOtpRequest):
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
    otp: str | None = None


def _account_from(user: dict, email: str, phone: str | None) -> dict:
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
    provisioning, remote = _keep_tunnel_keyed(background_tasks)
    return {"verified": True, "user": account, "fresh": fresh,
            "edgeId": effective_edge_id() or None,
            "provisioning": provisioning, "remote": remote}


@router.post("/verify")
def verify(req: VerifyRequest, request: Request, background_tasks: BackgroundTasks):
    email = (req.email or "").strip()
    if not email:
        return {"verified": False, "reason": "Email is required"}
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

    verified = verified or {}
    try:
        details, details_error = get_user_details(email), None
    except CeravisApiError as exc:
        details, details_error = None, exc
        logger.warning("userDetails failed for %s (sign-in continues): %s", email, exc)

    stored = account_config.get()
    stored_email = (stored.get("email") or "").strip().casefold()
    if stored_email and stored_email == email.casefold():
        logger.info("returning login: %s", email)
        return _signed_in(stored, background_tasks, fresh=False)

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

    user = verified if verified.get("email") else details
    if not user and details_error is not None:
        return {"verified": False, "reason": _login_error(details_error)}
    if not user:
        return {"verified": False,
                "reason": "No CERAVIS account found for this email"}
    account = {**_account_from(user, email, req.phone), "setupDone": False}
    account_config.save(account)
    logger.info("account verified (fresh): %s", account["email"])
    return _signed_in(account, background_tasks, fresh=True)


_NO_RECIPIENT = "No care recipient is assigned to this device."


@router.post("/remove-recipient/code")
def remove_recipient_code():
    email = (account_config.get().get("email") or "").strip()
    if not email:
        return {"sent": False, "reason": _NO_RECIPIENT}
    refusal = code_limits.send_refusal(email)
    if refusal:
        return {"sent": False, **refusal}
    try:
        ok, reason = send_otp(email, assigned_here=True)
    except CeravisApiError as exc:
        logger.warning("removal code not sent to %s: %s", email, exc)
        return {"sent": False, "reason": _login_error(exc)}
    logger.info("removal code %s to %s", "sent" if ok else f"refused ({reason})", email)
    return {"sent": True, "email": email} if ok else {"sent": False, "reason": reason}


class RemoveRecipientRequest(BaseModel):
    otp: str = ""


def _free_cameras() -> tuple[bool, str, list[str]]:
    try:
        cams = CameraConfig().get_all()
    except Exception as exc:                    # noqa: BLE001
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
    if not cams:
        return
    try:
        save_cameras([_cloud_camera(c) for c in cams])
        logger.info("removal stopped: %d camera(s) sent back to the app server", len(cams))
    except Exception as exc:                    # noqa: BLE001
        logger.warning("removal stopped: %d camera(s) could not be sent back (%s) — "
                       "the next Setup or the Cameras page sends them again", len(cams), exc)


@router.post("/remove-recipient")
def remove_recipient(req: RemoveRecipientRequest, request: Request,
                     background_tasks: BackgroundTasks):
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
    return acct.get("setupDone") is not False


@router.post("/setup-done")
def finish_setup() -> dict:
    acct = account_config.get()
    if not acct.get("email"):
        raise HTTPException(409, _NO_RECIPIENT)
    if not setup_done(acct):
        account_config.save({**acct, "setupDone": True})
        logger.info("setup finished for %s", acct.get("email"))
    return {"setupDone": True}


@router.get("")
def get_account(request: Request):
    acct = account_config.get()
    from api.auth import signed_in
    if not signed_in(request):
        return {"verified": bool(acct.get("email")), "user": None,
                "configured": is_configured(), "bootedAt": _BOOTED_AT}
    from integration.edge_provision import provisioning_report
    return {
        "verified": bool(acct.get("email")),
        "user": acct or None,
        "device_id": identity().name,
        "edge_id": effective_edge_id(),
        "configured": is_configured(),
        "setupDone": setup_done(acct),
        "remote": provisioning_report(),
        "bootedAt": _BOOTED_AT,
    }
