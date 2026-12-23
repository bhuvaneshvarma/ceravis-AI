from __future__ import annotations

import base64
import functools
import hashlib
import hmac
import inspect
import json
import logging
import re
import secrets
import threading
import time
from collections import Counter
from urllib.parse import parse_qs

from fastapi import APIRouter, Body, HTTPException, Request, Response
from fastapi.responses import JSONResponse

from config.account_config import effective_edge_id
from config.settings import settings

logger = logging.getLogger("access")

EDGE_ID_MISMATCH = "edgeId does not match this device"


def field(body: dict, *keys, default=None):
    for key in keys:
        if (body or {}).get(key) is not None:
            return body[key]
    return default


def canon(text: str) -> str:
    return (text or "").strip().upper().replace(" ", "_")


FLEET_EDGE_KEY = "ceravis.fleet_edge_id"


def check_edge_id(req_edge_id: str | None, scope: dict | None = None) -> None:
    mine = effective_edge_id()
    if not mine:
        return
    req = (req_edge_id or "").strip() or ((scope or {}).get(FLEET_EDGE_KEY) or "")
    if not req:
        raise HTTPException(401, "edgeId required")
    if not hmac.compare_digest(req.encode("utf-8"), mine.encode("utf-8")):
        raise HTTPException(409, EDGE_ID_MISMATCH)


_MAX_LIFE_SECS = 15 * 60
_LIFE_SECS_FOR = {"talk": 2 * 60, "ptz": 60,
                  "timeline": 60, "snapshot": 60, "control": 60, "playback": 60}
_LEEWAY_SECS = 60.0
_KEY_LABEL = b"ceravis-access-v1"
TOKEN_REFUSED = "access token not valid"
TOKEN_REQUIRED = "access token required"
EXPIRED = "expired (past its exp)"
REPEATED = "repeat refused (this token was used already)"
ALWAYS_TOKEN = frozenset({"talk", "ptz", "timeline", "snapshot", "control", "playback"})


class TokenError(Exception):
    def __init__(self, why: str, claims: dict | None = None) -> None:
        super().__init__(why)
        self.claims = claims or {}


def mode() -> str:
    return settings.access_tokens


def _b64url(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _b64url_text(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def access_key() -> bytes | None:
    from integration.ceravis_api import _edge_key
    key = _edge_key()
    return hmac.new(key.encode("utf-8"), _KEY_LABEL, hashlib.sha256).digest() if key else None


def mint(claims: dict) -> str:
    key = access_key()
    if key is None:
        raise TokenError("this device has no key yet")
    head = _b64url_text(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
    body = _b64url_text(json.dumps(claims, separators=(",", ":")).encode())
    sig = hmac.new(key, f"{head}.{body}".encode("ascii"), hashlib.sha256).digest()
    return f"{head}.{body}.{_b64url_text(sig)}"


FMS_SUB = "central-fms"
_FMS = "\x00fms"
_used: dict[str, float] = {}
_used_lock = threading.Lock()
_NO_KEY = "this device has no key yet (no care recipient signed in)"


def _jwt_claims(parts: list[str]) -> dict:
    try:
        header = json.loads(_b64url(parts[0]))
        claims = json.loads(_b64url(parts[1]))
        signature = _b64url(parts[2])
    except (ValueError, UnicodeDecodeError) as exc:
        raise TokenError("unreadable") from exc
    if not isinstance(header, dict) or header.get("alg") != "HS256" or not isinstance(claims, dict):
        raise TokenError("not an HS256 token")
    key = access_key()
    if key is None:
        raise TokenError(_NO_KEY)
    expected = hmac.new(key, f"{parts[0]}.{parts[1]}".encode("ascii"), hashlib.sha256).digest()
    if not hmac.compare_digest(expected, signature):
        raise TokenError("signature does not match")
    return claims


def _stream_claims(payload: str, seal: str) -> dict:
    from integration.ceravis_api import _edge_key
    seal = seal.lower()
    if len(seal) != 64 or seal.strip("0123456789abcdef"):
        raise TokenError("unreadable")
    try:
        signed = payload.encode("ascii")
        claims = json.loads(_b64url(payload))
    except (ValueError, UnicodeError) as exc:
        raise TokenError("unreadable") from exc
    if not isinstance(claims, dict):
        raise TokenError("unreadable")
    if claims.get("sub") == FMS_SUB:
        fms = settings.fms_hmac_secret
        if not fms:
            raise TokenError("an FMS token, and this device has no FMS secret")
        if not hmac.compare_digest(
                hmac.new(fms.encode("utf-8"), signed, hashlib.sha256).hexdigest(), seal):
            raise TokenError("signature does not match")
        claims[_FMS] = True
        return claims
    key = _edge_key()
    if not key:
        raise TokenError(_NO_KEY)
    expected = hmac.new(key.encode("utf-8"), signed, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, seal):
        raise TokenError("signature does not match")
    claims.pop(_FMS, None)
    return claims


def verify_token(token: str, action: str, camera: str | None = None, *,
                 once: bool = False) -> dict:
    from common.device_identity import identity
    from integration.ceravis_api import _now
    parts = (token or "").split(".")
    if len(parts) not in (2, 3) or not all(parts):
        raise TokenError("not a token")
    claims = _stream_claims(*parts) if len(parts) == 2 else _jwt_claims(parts)
    try:
        if claims.get("aud") != identity().name:
            raise TokenError("for another device")
        if claims.get(_FMS) and action != "live":
            raise TokenError(f"an FMS token is for live only, not {action}")
        acts = claims.get("act")
        if action not in ([acts] if isinstance(acts, str) else acts if isinstance(acts, list) else []):
            raise TokenError(f"not for {action}")
        cam = claims.get("cam")
        if cam not in (None, "", "*") and (not camera or canon(str(cam)) != canon(camera)):
            raise TokenError("for another camera")
        iat, exp = claims.get("iat"), claims.get("exp")
        if not all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in (iat, exp)):
            raise TokenError("iat / exp missing")
        now = _now()
        life = _LIFE_SECS_FOR.get(action, _MAX_LIFE_SECS)
        if now >= exp:
            raise TokenError(EXPIRED)
        if iat > now + _LEEWAY_SECS or exp <= iat or exp - iat > life:
            raise TokenError("issued in the future, or lives too long")
        if once:
            jti = claims.get("jti")
            if not isinstance(jti, str) or not jti:
                raise TokenError("a one-time token without a jti")
            with _used_lock:
                for k in [k for k, v in _used.items() if v <= now]:
                    del _used[k]
                if jti in _used:
                    raise TokenError(REPEATED)
                _used[jti] = exp
    except TokenError as exc:
        exc.claims = claims
        raise
    return claims


def _carried(scope: dict) -> tuple[str | None, str | None]:
    for name, value in scope.get("headers") or []:
        if name == b"authorization":
            text = value.decode("latin-1").strip()
            if text[:7].lower() == "bearer " and text[7:].strip():
                return text[7:].strip(), "header"
    query = parse_qs((scope.get("query_string") or b"").decode("latin-1"))
    token = (query.get("access_token") or [""])[0]
    return (token, "link") if token else (None, None)


def token_of(scope: dict) -> str | None:
    return _carried(scope)[0]


def _plain(value, limit: int = 80):
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, list):
        return [_plain(v, 40) for v in value[:6]]
    return "".join(ch for ch in str(value) if ch.isprintable())[:limit]


def token_facts(token: str | None) -> dict | None:
    if not token:
        return None
    parts = token.split(".")
    try:
        claims = json.loads(_b64url(parts[-2])) if len(parts) in (2, 3) else None
    except (ValueError, RecursionError):
        claims = None
    if not isinstance(claims, dict):
        return {"readable": False}
    return {key: _plain(claims.get(key)) for key in ("act", "cam", "sub")}


def _says(facts: dict | None, way: str | None) -> str:
    if not facts:
        return ""
    if facts.get("readable") is False:
        return f" — the token ({way}) cannot be read"
    cam = facts["cam"] if facts["cam"] not in (None, "", "*") else "any"
    return f" — the token ({way}) says act={facts['act']} cam={cam} sub={facts['sub']}"


def _request_line(scope: dict) -> str:
    from api.auth import _header
    origin = "".join(ch for ch in (_header(scope, b"origin") or b"").decode("latin-1")
                     if ch.isprintable())[:100]
    method = "WS" if scope.get("type") == "websocket" else scope.get("method") or "?"
    return f"{method} {scope.get('path') or '?'}" + (f", origin {origin}" if origin else "")


_seen: dict[str, Counter] = {}
_seen_lock = threading.Lock()


def _count(action: str, how: str) -> None:
    with _seen_lock:
        _seen.setdefault(action, Counter())[how] += 1


_LOG_EVERY_SECS = 60.0
_last_logged: dict[tuple[str, str], float] = {}


def _refused(action: str, why: str, where: str = "", says: str = "") -> None:
    _count(action, "refused")
    now = time.monotonic()
    with _seen_lock:
        if now - _last_logged.get((action, why), -_LOG_EVERY_SECS) < _LOG_EVERY_SECS:
            return
        _last_logged[(action, why)] = now
    logger.warning("%s refused%s: %s%s", action, f" ({where})" if where else "", why, says)


def refusal_logged(action: str, why: str, where: str = "") -> None:
    _refused(action, why, where)


def access_report() -> dict:
    with _seen_lock:
        return {"mode": mode(), "always": ["live", *sorted(ALWAYS_TOKEN)],
                "since_start": {a: dict(c) for a, c in sorted(_seen.items())}}


def _signed_in_here(scope: dict) -> bool:
    from api import auth
    return auth.is_local(scope) or auth.sessions.check(auth._cookie(scope)) is not None


def authorize(scope: dict, action: str, req_edge_id: str | None = None,
              camera: str | None = None, *, once: bool = False) -> str:
    check_edge_id(req_edge_id, scope)
    always = action in ALWAYS_TOKEN
    token, way = _carried(scope)
    note = scope[ACCESS_NOTE] = {"action": action, "how": "edge_id", "in": way,
                                 "token": token_facts(token)}

    def refuse(why: str, answer: str) -> HTTPException:
        note.update(how="refused", why=why)
        _refused(action, why, _request_line(scope), _says(note["token"], way))
        return HTTPException(401, answer)

    if mode() == "off" and not always:
        return "edge_id"
    if token:
        try:
            claims = verify_token(token, action, camera, once=once)
        except TokenError as exc:
            raise refuse(str(exc), TOKEN_REFUSED) from None
        scope[_ACCEPTED] = claims
        note["how"] = "token"
        _count(action, "token")
        return "token"
    if _signed_in_here(scope):
        note["how"] = "session"
        _count(action, "session")
        return "session"
    if always or mode() == "required":
        raise refuse("no access token", TOKEN_REQUIRED)
    _count(action, "edge_id")
    return "edge_id"


SIGNATURE_HEADER = "X-Ceravis-Signature"
_ACCEPTED = "ceravis.access_claims"
ACCESS_NOTE = "ceravis.access"


def reply_signature(body: bytes, iat: int | float) -> str | None:
    from integration.ceravis_api import _edge_key
    key = _edge_key()
    if not key:
        return None
    message = base64.b64encode(body + str(int(iat)).encode("ascii"))
    return base64.b64encode(hmac.new(key.encode("utf-8"), message, hashlib.sha256).digest()).decode("ascii")


def signed_reply(route):
    @functools.wraps(route)
    def wrapper(*args, **kwargs):
        scope = kwargs["request"].scope
        try:
            result = route(*args, **kwargs)
        except HTTPException as exc:
            if _ACCEPTED not in scope:
                raise
            result = JSONResponse({"detail": exc.detail}, status_code=exc.status_code,
                                  headers=exc.headers)
        claims = scope.get(_ACCEPTED)
        if claims is None:
            return result
        if not isinstance(result, Response):
            result = JSONResponse(result)
        signature = reply_signature(result.body, claims["iat"])
        if signature:
            result.headers[SIGNATURE_HEADER] = signature
        return result

    wrapper.__signature__ = inspect.signature(route, eval_str=True)
    return wrapper


def media_decision(request: dict) -> bool:
    from livestream.viewers import viewers
    action, protocol = request.get("action"), request.get("protocol")
    if action in ("api", "metrics", "pprof") or protocol == "rtsp":
        return True
    if action != "read" or protocol != "webrtc":
        return False
    query = parse_qs(str(request.get("query") or ""))
    token = (query.get("jwt") or query.get("access_token") or [""])[0]
    token_in = "header" if query.get("jwt") else "link" if token else None
    camera = str(request.get("path") or "").rsplit("/", 1)[-1]
    session = str(request.get("id") or "")
    where = f"{protocol} {camera} from {request.get('ip') or '?'}"
    try:
        if not token:
            raise TokenError("no access token")
        claims = verify_token(token, "live", camera, once=True)
    except TokenError as exc:
        _refused("live", str(exc), where, _says(token_facts(token), token_in))
        viewers.refused(session, camera, str(exc), exc.claims, token_in)
        return False
    _count("live", "token")
    viewers.started(session, camera, claims, token_in)
    return True


router = APIRouter(prefix="/api/v1/media", tags=["Media"])


@router.post("/auth")
def media_auth(body: dict = Body(default={})) -> Response:
    return Response(status_code=204 if media_decision(body) else 403)


_CONSOLE_LIVE_SECS = 60
_WHEP_PATH = re.compile(r"(?:[A-Za-z0-9_-]+/)?[A-Za-z0-9_-]+/whep")


@router.post("/token")
def console_live_token(request: Request, body: dict = Body(default={})) -> dict:
    from common.device_identity import identity
    from integration.ceravis_api import _now
    if not _signed_in_here(request.scope):
        raise HTTPException(403, "sign in on this device's console first")
    sub = "console"
    now = int(_now())
    claims = {"aud": identity().name, "act": "live", "iat": now,
              "exp": now + _CONSOLE_LIVE_SECS, "jti": secrets.token_hex(16), "sub": sub}
    camera = str(field(body, "camera", default="") or "").strip()
    if camera:
        claims["cam"] = canon(camera)
    try:
        return {"token": mint(claims), "expiresIn": _CONSOLE_LIVE_SECS}
    except TokenError:
        raise HTTPException(409, "no care recipient signed in on this device yet") from None


@router.post("/whep/{path:path}")
async def console_whep(path: str, request: Request) -> Response:
    import requests
    from starlette.concurrency import run_in_threadpool
    from api import auth
    if not auth.on_device_network(request.scope):
        raise HTTPException(403, "this device's own network only")
    if not _WHEP_PATH.fullmatch(path):
        raise HTTPException(404, "no such live path")
    headers = {"Content-Type": "application/sdp"}
    if request.headers.get("authorization"):
        headers["Authorization"] = request.headers["authorization"]
    body = await request.body()
    try:
        r = await run_in_threadpool(
            requests.post, f"http://127.0.0.1:{settings.mediamtx_webrtc_port}/{path}",
            data=body, headers=headers, timeout=10)
    except requests.RequestException:
        raise HTTPException(502, "the media server did not answer") from None
    return Response(r.content, r.status_code,
                    media_type=r.headers.get("content-type", "application/sdp"))
