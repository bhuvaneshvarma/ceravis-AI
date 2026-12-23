from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import re
import threading
import time
from email.utils import parsedate_to_datetime
from http import HTTPStatus
from pathlib import Path

import requests

from config.settings import resolve_path, settings
from integration import call_log
from common import clock
from common.atomic import write_atomic
from common.device_identity import identity


logger = logging.getLogger("integration")


_local = threading.local()


def _session() -> requests.Session:
    s = getattr(_local, "session", None)
    if s is None:
        s = requests.Session()
        adapter = requests.adapters.HTTPAdapter(
            pool_connections=2, pool_maxsize=4,
            max_retries=0)
        s.mount("https://", adapter)
        s.mount("http://", adapter)
        _local.session = s
    return s


def _timeout(read: float | None = None) -> tuple[float, float]:
    read = float(settings.ceravis_api_timeout_secs if read is None else read)
    return (min(3.05, read), read)

_WIRE_FILE = "ceravis_api_wire.jsonl"
_WIRE_LOCK = threading.Lock()
_WIRE_MAX_BYTES = 16 * 1024 * 1024
_WIRE_KEEP_LINES = 1500
_WIRE_REDACT_KEYS = ("fileBytes",)
_WIRE_SECRET_KEYS = frozenset({"randomId", "ceravisUserId", "patientUserId", "patientId",
                               "userId", "deviceToken"})


def _wire_redact(body):
    if not isinstance(body, dict):
        return body
    out = {}
    for k, v in body.items():
        if k in _WIRE_REDACT_KEYS and isinstance(v, str):
            out[k] = f"<{k}: {len(v)} base64 chars>"
        else:
            out[k] = v
    return out


def _wire_scrub(text: str | None) -> str | None:
    if not text or not any(k in text for k in _WIRE_SECRET_KEYS):
        return text

    def scrub(v):
        if isinstance(v, dict):
            return {k: "<withheld>" if k in _WIRE_SECRET_KEYS else scrub(x) for k, x in v.items()}
        return [scrub(x) for x in v] if isinstance(v, list) else v
    try:
        return json.dumps(scrub(json.loads(text)), ensure_ascii=False)
    except (ValueError, RecursionError):
        return "<withheld: the reply holds key material>"


_REACHABLE: list = []


def on_reachable(callback) -> None:
    if callback not in _REACHABLE:
        _REACHABLE.append(callback)


def _wire(endpoint: str, method: str, url: str, request, *,
          status: int | None = None, response: str | None = None,
          error: str | None = None, latency_ms: float | None = None) -> None:
    if status is not None and 200 <= status < 300:
        for callback in list(_REACHABLE):
            try:
                callback()
            except Exception:
                logger.exception("on_reachable hook failed")
    try:
        base = resolve_path(settings.data_dir)
        base.mkdir(parents=True, exist_ok=True)
        record = {
            "ts": clock.now_iso(),
            "endpoint": endpoint,
            "method": method,
            "url": url,
            "request": _wire_redact(request),
            "http_status": status,
            "latency_ms": round(latency_ms, 1) if latency_ms is not None else None,
            "response": _wire_scrub(response),
            "error": error,
        }
        f = base / _WIRE_FILE
        with _WIRE_LOCK:
            with f.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, default=str, ensure_ascii=False) + "\n")
            if f.stat().st_size > _WIRE_MAX_BYTES:
                lines = f.read_text(encoding="utf-8").splitlines()[-_WIRE_KEEP_LINES:]
                f.write_text("\n".join(lines) + "\n", encoding="utf-8")
    except Exception:
        logger.warning("wire dump for %s failed", endpoint)


CAMERA_ROOM_ENUM = ("KITCHEN", "BEDROOM", "LIVING_ROOM", "LOUNGE", "LIVE_FEED")


def room_to_enum(room_name: str) -> str:
    key = re.sub(r"[^A-Z0-9]+", "_", (room_name or "").upper()).strip("_")
    return key if key in CAMERA_ROOM_ENUM else "LIVE_FEED"


class CeravisApiError(Exception):
    def __init__(self, message: str, *, status: int | None = None,
                 retry_after: float | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after


def _brief(text: str | None, n: int) -> str:
    return " ".join((text or "").split())[:n]


def _retry_after(resp) -> float | None:
    try:
        v = float(resp.headers.get("Retry-After", ""))
        return max(0.0, min(v, 300.0))
    except (TypeError, ValueError):
        return None


def is_configured() -> bool:
    return bool(settings.ceravis_api_base_url.strip())


def api_key_problem() -> str | None:
    if not is_configured():
        return None
    key = settings.ceravis_api_key.strip()
    if not key:
        return ("app-server API key not installed — the app server refuses this "
                "device's sign-in, alerts and snapshots (uploads queued, not lost); "
                "run setup/install_api_key.sh")
    if hashlib.sha256(key.encode("utf-8")).hexdigest() in _REVOKED_API_KEYS_SHA256:
        return ("app-server API key is the old revoked one (it was public) — the app "
                "server refuses this device's sign-in; install the new key: "
                "setup/install_api_key.sh --replace")
    if not _edge_key() and not settings.ceravis_api_data_calls_api_key:
        from config.account_config import signed_in
        if signed_in():
            return ("this device has no app-server key yet — sign in once with a code; "
                    "until then the app server refuses its alerts and uploads (kept, not lost)")
    return None


_REVOKED_API_KEYS_SHA256 = frozenset({
    "b4dee005f91e1641f1b557b20f2945e2d593d5dcb4a24cc05a30c15f8b2989c7",
})


def _headers() -> dict[str, str]:
    h = {"Content-Type": "application/json", "Accept": "application/json"}
    key = settings.ceravis_api_key.strip()
    if key:
        h["X-API-Key"] = key
    return h


HDR_TIMESTAMP = "X-Ceravis-Timestamp"
HDR_SIGNATURE = "X-Ceravis-Signature"
EDGE_KEY_FILE = "edge_api.key"
_PENDING_TTL_SECS = 900.0
_UNVERIFIED = "The CERAVIS server's reply could not be verified. Please try again."
_CLOCK_GAP_SECS = 2.0
_clock_offset = 0.0


def _signature(key: str, timestamp: str, payload: bytes) -> str:
    message = f"{timestamp}\n{hashlib.sha256(payload).hexdigest()}".encode("utf-8")
    mac = hmac.new(key.encode("utf-8"), message, hashlib.sha256).digest()
    return base64.b64encode(mac).decode("ascii")


def _signed_by(key: str, timestamp: str, payload: bytes, signature: str | None) -> bool:
    return hmac.compare_digest(_signature(key, timestamp, payload).encode("ascii"),
                               (signature or "").strip().encode("utf-8", "replace"))


def _derive_edge_key(key: str, random_id: str) -> str:
    return hmac.new(key.strip().encode("utf-8"), random_id.encode("utf-8"),
                    hashlib.sha256).hexdigest()


def _now() -> float:
    return time.time() + _clock_offset


_last_stamp = 0.0
_stamp_lock = threading.Lock()


def _timestamp() -> str:
    global _last_stamp
    with _stamp_lock:
        stamp = round(_now(), 3)
        if _last_stamp - 1.0 < stamp <= _last_stamp:
            stamp = round(_last_stamp + 0.001, 3)
        _last_stamp = stamp
        return f"{stamp:.3f}"


def _learn_clock(resp, sent_at: float) -> bool:
    global _clock_offset
    try:
        server = parsedate_to_datetime(resp.headers.get("Date")).timestamp() + 0.5
    except (TypeError, ValueError, IndexError, OverflowError):
        return False
    gap = server - (sent_at + time.time()) / 2
    offset = gap if abs(gap) > _CLOCK_GAP_SECS else 0.0
    changed = abs(offset - _clock_offset) > _CLOCK_GAP_SECS
    if changed and offset:
        logger.log(logging.WARNING if abs(offset) > 10 else logging.INFO,
                   "this device's clock is %.1f s %s the app server's — calls are signed "
                   "with the server's time%s", abs(offset), "behind" if offset > 0 else "ahead of",
                   " (is NTP running?)" if abs(offset) > 10 else "")
    _clock_offset = offset
    return changed


def _edge_key_path() -> Path:
    return resolve_path(settings.data_dir) / EDGE_KEY_FILE


def _edge_key() -> str | None:
    try:
        return _edge_key_path().read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


_pending: dict = {}
_pending_lock = threading.Lock()


def _hold_pending(email: str, key: str) -> None:
    with _pending_lock:
        _pending.clear()
        _pending.update(email=email.casefold(), key=key,
                        expires=time.monotonic() + _PENDING_TTL_SECS)


def _drop_pending() -> None:
    with _pending_lock:
        _pending.clear()


def _pending_key(email: str) -> str | None:
    with _pending_lock:
        if _pending.get("email") == email.casefold() and _pending["expires"] > time.monotonic():
            return _pending["key"]
    return None


def _keep_edge_key(key: str) -> None:
    write_atomic(_edge_key_path(), key, mode=0o600)
    _drop_pending()
    logger.info("this device's app-server key is renewed; every call is signed with it from now on")


def _random_id(body) -> str | None:
    data = _unwrap(body)
    value = data.get("randomId") if isinstance(data, dict) else None
    return value if isinstance(value, str) and value.strip() and len(value) <= 256 else None


def _json_bytes(body: dict) -> bytes:
    return json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _signed_call(method: str, path: str, key: str, *, name: str, body: bytes = b"",
                 payload: bytes | None = None, form: dict | None = None,
                 files: dict | None = None, headers: dict | None = None,
                 kind: str | None = None, label: str = "", log_request=None,
                 api_key: bool = False, read_timeout: float | None = None):
    url = settings.ceravis_api_base_url.rstrip("/") + "/v1/ai/" + path
    signed = body if payload is None else payload
    send = getattr(_session(), method.lower())
    for attempt in (1, 2):
        timestamp = _timestamp()
        h = ({"Accept": "application/json", **(headers or {}), "X-API-Key": key} if api_key
             else {"Accept": "application/json", **(headers or {}), HDR_TIMESTAMP: timestamp,
                   HDR_SIGNATURE: _signature(key, timestamp, signed)})
        if body:
            h["Content-Type"] = "application/json"
        sent_at, t0 = time.time(), time.perf_counter()
        try:
            resp = send(url, data=form if files else body, files=files, headers=h,
                        timeout=_timeout(read_timeout))
        except requests.RequestException as exc:
            lat = (time.perf_counter() - t0) * 1000
            logger.warning("%s: cannot reach %s — %s", name, url, exc)
            call_log.record(kind or name, False, label=label, error=str(exc), latency_ms=lat)
            _wire(name, method, url, log_request, error=str(exc), latency_ms=lat)
            raise CeravisApiError(f"cannot reach app server: {exc}") from exc
        lat = (time.perf_counter() - t0) * 1000
        if not (_learn_clock(resp, sent_at) and resp.status_code == 401 and attempt == 1
                and not api_key):
            break
    trusted = not api_key and _signed_by(key, timestamp, resp.content,
                                         resp.headers.get(HDR_SIGNATURE))
    logger.info("%s <- HTTP %s%s", name, resp.status_code,
                "" if trusted or resp.status_code >= 300
                else " — reply not signed" if resp.headers.get(HDR_SIGNATURE) is None
                else " — reply signature does not match, not acted on")
    _wire(name, method, url, log_request, status=resp.status_code,
          response=resp.text, latency_ms=lat)
    return resp, lat, trusted


def _signing_key() -> str:
    if not is_configured():
        raise CeravisApiError("CERAVIS app server not configured (set CERAVIS_API_BASE_URL)")
    key = _edge_key()
    if not key:
        raise CeravisApiError("this device has no app-server key yet — sign in once with a code",
                              status=401)
    return key


def _data_api_key() -> str:
    if not is_configured():
        raise CeravisApiError("CERAVIS app server not configured (set CERAVIS_API_BASE_URL)")
    key = settings.ceravis_api_key.strip()
    if not key:
        raise CeravisApiError("this device has no app-server API key installed "
                              "(setup/install_api_key.sh)", status=401)
    return key


_MANIFEST = ("deviceId", "patientId", "text", "cameraNumber", "alertId", "category",
             "image", "video")


def _snapshot_manifest(form: dict, files: dict) -> bytes:
    def digest(name: str) -> str:
        value = files[name][1] if name in files else form.get(name)
        if isinstance(value, str):
            value = value.encode("utf-8")
        return hashlib.sha256(value).hexdigest() if value else ""
    return "\n".join(f"{n}={digest(n)}" for n in _MANIFEST).encode("utf-8")


_UNSIGNED_SEEN: set[str] = set()


def _idempotency(key: str | None) -> dict | None:
    return {"Idempotency-Key": key} if key else None


def _send_data(method: str, path: str, *, name: str, body: dict | None = None,
               form: dict | None = None, files: dict | None = None,
               headers: dict | None = None, kind: str | None = None, label: str = "",
               absent=None, logged: dict | None = None, report=None,
               confirmed: bool = False, read_timeout: float | None = None):
    by_api_key = settings.ceravis_api_data_calls_api_key
    key = _data_api_key() if by_api_key else _signing_key()
    kind = kind or name
    device = {"deviceId": identity().name}
    if form is None:
        body = {**device, **(body or {})}
        raw, payload, log_request = _json_bytes(body), None, body
    else:
        form = {**device, **form}
        raw, payload = b"", _snapshot_manifest(form, files or {})
        log_request = {**form, **{k: f"<{k}: {len(f[1])} bytes>" for k, f in (files or {}).items()}}
    resp, lat, trusted = _signed_call(method, path, key, name=name, body=raw, payload=payload,
                                      form=form, files=files, headers=headers, kind=kind,
                                      label=label, log_request=log_request,
                                      api_key=by_api_key, read_timeout=read_timeout)
    status = resp.status_code
    if (not trusted and status < 400 and not settings.ceravis_api_require_signed_replies
            and (by_api_key or resp.headers.get(HDR_SIGNATURE) is None)):
        trusted = True
        if kind not in _UNSIGNED_SEEN:
            _UNSIGNED_SEEN.add(kind)
            if by_api_key:
                logger.warning("%s: sent with the API key, unsigned (the "
                               "CERAVIS_API_DATA_CALLS_API_KEY stop-gap) — its reply is used "
                               "unchecked", kind)
            else:
                logger.warning("%s: the app server's reply is not signed — used (it does not "
                               "sign data replies yet; CERAVIS_API_REQUIRE_SIGNED_REPLIES=true "
                               "once it does)", kind)
    if status == 404 and absent is not None:
        call_log.record(kind, True, label=label, status=status, latency_ms=lat, **(logged or {}))
        return absent
    if status >= 400 or not trusted:
        error = _brief(resp.text, 200) if status >= 400 else "reply signature does not match"
        call_log.record(kind, False, label=label, status=status, latency_ms=lat, error=error,
                        **(logged or {}))
        if status >= 400:
            raise CeravisApiError(f"app server returned HTTP {status}: {error}",
                                  status=status, retry_after=_retry_after(resp))
        raise CeravisApiError(_UNVERIFIED, status=status)
    refusal = _envelope_refusal(resp) if confirmed else None
    if refusal:
        as_status, error = refusal
        call_log.record(kind, False, label=label, status=status, latency_ms=lat, error=error,
                        **(logged or {}))
        raise CeravisApiError(f"app server did not take it (HTTP {status}): {error}",
                              status=as_status)
    try:
        result = _unwrap(resp.json())
    except ValueError:
        result = True
    call_log.record(kind, True, label=label, status=status, latency_ms=lat,
                    **(logged or {}), **(report(result) if report else {}))
    return result


def _envelope_refusal(resp) -> tuple[int, str] | None:
    body = _json_or_none(resp)
    code = body.get("code") if isinstance(body, dict) else None
    if code is None or _flag(code) is True:
        return None
    reason = _server_message(resp) or f"code {code}"
    return (404 if "no static resource" in reason.lower() else 400), reason


def _unwrap(body):
    if isinstance(body, dict) and "data" in body and set(body) <= {
            "status", "message", "data", "success", "code", "timestamp"}:
        return body.get("data")
    return body


def _json_or_none(resp):
    try:
        return resp.json()
    except (ValueError, RecursionError):
        return None


_HTTP_PHRASES = {s.phrase.lower() for s in HTTPStatus}


def _server_message(resp) -> str | None:
    body = _json_or_none(resp)
    if isinstance(body, dict):
        texts = [body.get(k) for k in ("message", "msg", "responseMessage", "error_description",
                                       "detail", "reason", "error")]
    elif isinstance(body, str):
        texts = [body]
    elif body is None and not (resp.text or "").lstrip().startswith(("{", "[")):
        texts = [resp.text]
    else:
        texts = []
    for text in texts:
        text = text.strip() if isinstance(text, str) else ""
        if text and not text.startswith("<") and text.lower() not in _HTTP_PHRASES:
            return _brief(text, 200)
    return None


_STATUS_OK = {"SUCCESS", "SUCCEEDED", "TRUE"}
_STATUS_BAD = {"FAIL", "FAILED", "FAILURE", "ERROR", "INVALID", "REJECTED", "EXPIRED", "FALSE"}
_FAILED_STATUS = re.compile(r"FAIL|INVALID|MISMATCH|EXPIRED|ERROR|DENIED|REJECT|LOCKED|BLOCKED|"
                            r"WRONG|UNVERIFIED|UNAUTHORI|NOT_?(?:VERIFIED|VALID|FOUND|MATCH)", re.I)


def _key(name) -> str:
    return re.sub(r"[\s_-]", "", str(name)).casefold()


def _flag(value) -> bool | None:
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower() if isinstance(value, (str, int)) else ""
    return True if text in ("true", "1", "yes", "y") else False if text in ("false", "0", "no", "n") else None


def _status_ok(status) -> bool | None:
    text = str(status).strip().upper() if status is not None else ""
    number = re.match(r"([0-9]{3})(?![0-9])", text)
    named = HTTPStatus.__members__.get(text.replace(" ", "_"))
    code = int(number.group(1)) if number else named.value if named else None
    if code is not None:
        return True if 200 <= code < 300 else False if code >= 400 else None
    return True if text in _STATUS_OK else False if text in _STATUS_BAD else None


def _status_failed(value) -> bool:
    return (_status_ok(value) is False
            or (isinstance(value, str) and bool(_FAILED_STATUS.search(value))))


def _code_refused(top: dict) -> bool:
    return _flag(top.get("code")) is False


_OTP_VERIFIED = "otp verified successfully"


def _otp_confirmed(body) -> bool:
    return (isinstance(body, dict) and _flag(body.get("code")) is True
            and isinstance(body.get("message"), str)
            and body["message"].strip().rstrip(".!").casefold() == _OTP_VERIFIED)


def _send_refused(body) -> bool:
    if isinstance(body, bool):
        return not body
    if not isinstance(body, dict):
        return False
    top = {_key(k): v for k, v in body.items()}
    return bool(_code_refused(top) or _flag(top.get("success")) is False or top.get("data") is False
                or any(_status_failed(v) for k, v in top.items() if k.endswith(("status", "code"))))


_GENERIC_OK = re.compile(
    r"^\W*(?:ok|done|success(?:ful(?:ly)?)?|otp (?:sent|verified)(?: successfully)?)\W*$", re.I)


def get_user_details(email: str) -> dict | None:
    key = _signing_key()
    device_id = identity().name
    request_body = {"email": email, "deviceId": device_id}
    logger.info("userDetails -> email=%s  deviceId=%s", email, device_id)
    resp, lat, trusted = _signed_call("POST", "userDetails", key, name="userDetails",
                                      body=_json_bytes(request_body), label=email,
                                      log_request=request_body)
    call_log.record("userDetails", resp.status_code < 400 and trusted, label=email,
                    status=resp.status_code, latency_ms=lat)
    if resp.status_code == 404:
        return None
    if resp.status_code >= 400:
        logger.warning("userDetails error body: %s", _brief(resp.text, 300))
        raise CeravisApiError(
            f"app server returned HTTP {resp.status_code}",
            status=resp.status_code)
    if not trusted:
        raise CeravisApiError(_UNVERIFIED, status=resp.status_code)
    try:
        data = _unwrap(resp.json())
    except ValueError as exc:
        raise CeravisApiError("app server returned non-JSON",
                              status=resp.status_code) from exc
    if not isinstance(data, dict) or not data.get("email"):
        return None
    return data


def send_otp(email: str, *, assigned_here: bool) -> tuple[bool, str | None]:
    if not is_configured():
        raise CeravisApiError(
            "CERAVIS app server not configured (set CERAVIS_API_BASE_URL)")
    device_key = _edge_key()
    api_key = settings.ceravis_api_key.strip()
    if not (device_key or api_key):
        return False, "This device has no app-server API key installed (setup/install_api_key.sh)."
    request_body = {"email": email, "deviceId": identity().name}
    logger.info("sendOtp -> email=%s  signed with %s", email,
                "this device's key" if device_key else "the API key (first sign-in)")
    resp, lat, trusted = _signed_call("POST", "sendOtp", device_key or api_key, name="sendOtp",
                                      body=_json_bytes(request_body), label=email,
                                      log_request=request_body)
    if resp.status_code >= 500:
        call_log.record("sendOtp", False, label=email, status=resp.status_code,
                        latency_ms=lat)
        raise CeravisApiError(
            f"app server returned HTTP {resp.status_code}: {_brief(resp.text, 200)}",
            status=resp.status_code)
    message = _server_message(resp)
    body = _json_or_none(resp)
    reason = None
    if resp.status_code == 404:
        reason = message or "No CERAVIS account found for this email"
    elif not 200 <= resp.status_code < 300:
        reason = message or f"The CERAVIS server refused the request (HTTP {resp.status_code})"
    elif not trusted:
        reason = _UNVERIFIED
        _drop_pending()
    elif _send_refused(body):
        reason = ((message if message and not _GENERIC_OK.match(message) else None)
                  or "The CERAVIS server did not send the code")
    elif (random_id := _random_id(body)) and device_key and assigned_here:
        _drop_pending()
        logger.warning("sendOtp: the app server sent a new key (randomId) for %s, the care "
                       "recipient already assigned to this device — ignored: the device keeps "
                       "its key (a new key belongs only to a new care recipient)", email)
    elif random_id:
        _hold_pending(email, _derive_edge_key(device_key or api_key, random_id))
    elif device_key is None:
        reason = "The CERAVIS server sent no key for this device. Please try again."
    else:
        _drop_pending()
    call_log.record("sendOtp", reason is None, label=email, error=reason,
                    status=resp.status_code, latency_ms=lat)
    return reason is None, reason


_OTP_REFUSED = {
    401: "The CERAVIS server refused this device's request (HTTP 401)",
    403: "The CERAVIS server refused this device's request (HTTP 403)",
    429: "Too many attempts. Wait a minute, then try again.",
}


def verify_otp(email: str, otp: str) -> tuple[bool, str | None, dict | None]:
    if not is_configured():
        raise CeravisApiError(
            "CERAVIS app server not configured (set CERAVIS_API_BASE_URL)")
    next_key = _pending_key(email)
    key = next_key or _edge_key()
    if not key:
        return False, "Ask for a new code first, then enter it here.", None
    logger.info("verifyOtp -> email=%s", email)
    resp, lat, trusted = _signed_call("POST", "verifyOtp", key, name="verifyOtp",
                                      payload=otp.encode("utf-8"), label=email)
    if resp.status_code >= 500:
        call_log.record("verifyOtp", False, label=email, status=resp.status_code,
                        latency_ms=lat)
        raise CeravisApiError(
            f"app server returned HTTP {resp.status_code}: {_brief(resp.text, 200)}",
            status=resp.status_code)
    answered = 200 <= resp.status_code < 300
    body = _json_or_none(resp) if answered and trusted else None
    ok = _otp_confirmed(body)
    reason = None
    if ok and next_key:
        try:
            _keep_edge_key(next_key)
        except OSError as exc:
            logger.error("this device's app-server key could not be saved: %s", exc)
            ok, reason = False, "This device could not save its sign-in key. Please try again."
    account = body.get("data") if ok and isinstance(body.get("data"), dict) else None
    if reason is None and not ok:
        message = _server_message(resp)
        reason = (_UNVERIFIED if answered and not trusted
                  else (message if message and not _GENERIC_OK.match(message) else None)
                  or _OTP_REFUSED.get(resp.status_code)
                  or ("The CERAVIS server did not confirm the code. Please try again."
                      if answered else "Invalid or expired code"))
    call_log.record("verifyOtp", ok, label=email, error=reason,
                    status=resp.status_code, latency_ms=lat)
    return ok, reason, account


def unassign_device(email: str) -> tuple[bool, str | None]:
    key = _signing_key()
    request_body = {"email": email, "deviceId": identity().name}
    logger.info("unassignDevice -> email=%s  deviceId=%s", email, request_body["deviceId"])
    resp, lat, trusted = _signed_call("POST", "unassignDevice", key, name="unassignDevice",
                                      body=_json_bytes(request_body), label=email,
                                      log_request=request_body)
    if resp.status_code >= 500:
        call_log.record("unassignDevice", False, label=email, status=resp.status_code,
                        latency_ms=lat)
        raise CeravisApiError(
            f"app server returned HTTP {resp.status_code}: {_brief(resp.text, 200)}",
            status=resp.status_code)
    answered = 200 <= resp.status_code < 300
    body = _json_or_none(resp) if answered and trusted else None
    ok = isinstance(body, dict) and _flag(body.get("code")) is True
    reason = None
    if not ok:
        message = _server_message(resp)
        reason = (_UNVERIFIED if answered and not trusted
                  else (message if message and not _GENERIC_OK.match(message) else None)
                  or "The CERAVIS server did not unassign this device.")
    call_log.record("unassignDevice", ok, label=email, error=reason,
                    status=resp.status_code, latency_ms=lat)
    return ok, reason


def save_cameras(cameras: list[dict]):
    rooms = [c.get("room") for c in cameras]
    logger.info("saveCamera -> cameras=%d  rooms=%s", len(cameras), rooms)
    return _send_data("PUT", "saveCamera", name="saveCamera",
                      label=f"{len(cameras)} camera(s): " + ", ".join(r or "?" for r in rooms),
                      body={"cameras": cameras})


def delete_camera(room: str):
    logger.info("cameras/delete -> room=%s", room)
    return _send_data("PUT", "cameras/delete", name="cameraDelete",
                      label=f"delete camera: {room}", body={"room": room})


def delete_patient_zoning_file():
    logger.info("deletePatientZoningFile ->")
    return _send_data("PUT", "deletePatientZoningFile", name="deletePatientZoningFile",
                      kind="deleteZoningFile", label="delete zoning file", body={},
                      absent=True)


def alert_id_of(response) -> int | None:
    def _as_long(v) -> int | None:
        if isinstance(v, bool):
            return None
        if isinstance(v, int):
            return v
        if isinstance(v, str) and v.strip().lstrip("-").isdigit():
            return int(v)
        return None

    if isinstance(response, dict):
        for key in ("alertId", "alertID", "id"):
            got = _as_long(response.get(key))
            if got is not None:
                return got
        return None
    return _as_long(response)


def save_alert(alert_type: str, message_text: str, *,
               idempotency_key: str | None = None):
    logger.info("saveAlert -> type=%s", alert_type)
    return _send_data("PUT", "saveAlert", name="saveAlert",
                      label=f"{alert_type} · {message_text}",
                      body={"alertType": alert_type, "messageText": message_text},
                      headers=_idempotency(idempotency_key),
                      report=lambda result: {"alert_id": alert_id_of(result)})


def send_recording_event(payload: dict) -> None:
    seg = payload.get("segment") or {}
    logger.info("recordingEvent -> camera=%s  status=%s", payload.get("camera_id"),
                payload.get("status"))
    _send_data("POST", "recordings/event", name="recordingEvent", body=payload,
               label=(f"{payload.get('camera_id')} {payload.get('status')} "
                      f"{seg.get('seconds') if seg.get('seconds') is not None else ''}").strip())


def save_snapshot(text: str, camera_number: str, *, image: bytes,
                  alert_id: int | None = None, category: str | None = None,
                  idempotency_key: str | None = None):
    if not image:
        raise CeravisApiError("saveSnapshot: nothing to send (no image)")
    return _send_media("saveSnapshot", "image", ("snapshot.jpg", image, "image/jpeg"),
                       text, camera_number, alert_id, category, idempotency_key)


def save_snapshot_video(text: str, camera_number: str, *, video: bytes,
                        alert_id: int | None = None, category: str | None = None,
                        idempotency_key: str | None = None):
    if not video:
        raise CeravisApiError("saveSnapshotVideo: nothing to send (no video)")
    return _send_media("saveSnapshotVideo", "video", ("incident.mp4", video, "video/mp4"),
                       text, camera_number, alert_id, category, idempotency_key,
                       confirmed=True, read_timeout=settings.ceravis_api_clip_timeout_secs)


def _send_media(path: str, part: str, file: tuple, text: str, camera_number: str,
                alert_id: int | None, category: str | None,
                idempotency_key: str | None, *, confirmed: bool = False,
                read_timeout: float | None = None):
    form = {"text": text or "", "cameraNumber": camera_number or ""}
    if alert_id is not None:
        form["alertId"] = str(alert_id)
    if category:
        form["category"] = category
    logger.info("%s -> cam=%s  alert=%s  %s=%d bytes", path, camera_number, alert_id,
                part, len(file[1]))
    return _send_data("POST", path, name=path, label=text, form=form, files={part: file},
                      headers=_idempotency(idempotency_key), confirmed=confirmed,
                      read_timeout=read_timeout,
                      logged={"alert_id": alert_id},
                      report=lambda result: {"link": call_log.find_link(result)})


def upload_embedding_file(file_category: str, file_name: str, file_bytes: bytes):
    label = f"{file_category} {file_name} ({len(file_bytes)} B)"
    logger.info("uploadEmbeddingFile -> %s", label)
    return _send_data("PUT", "uploadEmbeddingFile", name="uploadEmbeddingFile", label=label,
                      body={"fileCategory": file_category, "fileName": file_name,
                            "fileBytes": base64.b64encode(file_bytes).decode("ascii")})


def send_status(payload: dict) -> tuple[bool, int | None, str | None]:
    url = settings.status_heartbeat_url.strip()
    t0 = time.perf_counter()
    try:
        resp = _session().post(url, json=payload, headers=_headers(),
                             timeout=_timeout())
    except requests.RequestException as exc:
        _wire("status", "POST", url, payload, error=str(exc),
              latency_ms=(time.perf_counter() - t0) * 1000)
        return False, None, str(exc)
    lat = (time.perf_counter() - t0) * 1000
    _wire("status", "POST", url, payload, status=resp.status_code,
          response=resp.text, latency_ms=lat)
    if resp.status_code < 400:
        return True, resp.status_code, None
    return False, resp.status_code, f"HTTP {resp.status_code}: {_brief(resp.text, 120)}"
