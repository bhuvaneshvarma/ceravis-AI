from __future__ import annotations

"""
The request contract for the cloud-facing control endpoints (PTZ, camera
start/stop/restart, recording playback): how their body is READ (`field`,
`canon`) and how they are AUTHENTICATED (`check_edge_id`). One module, so every
control endpoint parses and authenticates identically.

Every control request carries this device's `edgeId`, and we verify it MATCHES
the edge_id provisioned for this device — issued by the Fleet Management Server
at enrollment (config.account_config.effective_edge_id), and also used for the
live-link first segment and the frp routing `locations`. Only the app server that
provisioned the device knows that value, so the match IS the authentication.

The edge_id is an ADDRESS, not a secret: it is in every live link. So every
cloud action also takes an ACCESS TOKEN (`authorize`, below) — a short note the
app server signs for one signed-in carer, one device, one action, valid for
minutes. One place, so every control endpoint authenticates identically — see
[[ceravis-one-mechanism-principle]].
"""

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
    """First present, non-null key — so ONE endpoint takes the backend's
    camelCase (cameraLabel, durationMs) and snake_case interchangeably."""
    for key in keys:
        if (body or {}).get(key) is not None:
            return body[key]
    return default


def canon(text: str) -> str:
    """A label as the edge writes it back: upper-cased, spaces as underscores."""
    return (text or "").strip().upper().replace(" ", "_")


# Set on the request scope by main._FleetEdgePrefix when the request arrived on
# this device's own /<edge_id>/… fleet path.
FLEET_EDGE_KEY = "ceravis.fleet_edge_id"


def check_edge_id(req_edge_id: str | None, scope: dict | None = None) -> None:
    """The request must target THIS device. When the device has an edge_id (the
    one the FMS issued it, or a bench's EDGE_ID pin), the request MUST carry a matching
    one — missing => 401, wrong => 409. No edge_id on the device = LAN dev, so
    accept anything (nothing provisioned to check against yet). A refusal
    never names this device's edge_id nor echoes the one sent: the edge_id
    opens the device's live video, recordings and talk-back, so a wrong guess
    must learn nothing.

    Passing the request `scope` lets the fleet URL itself carry it: a request on
    /<edge_id>/… was routed here by that exact value (the prefix is stripped
    only when it matches), so the parameter becomes optional there. A parameter
    that IS given must still match. LAN-direct calls have no prefix and still
    need the parameter."""
    mine = effective_edge_id()
    if not mine:
        return
    req = (req_edge_id or "").strip() or ((scope or {}).get(FLEET_EDGE_KEY) or "")
    if not req:
        raise HTTPException(401, "edgeId required")
    if not hmac.compare_digest(req.encode("utf-8"), mine.encode("utf-8")):
        raise HTTPException(409, EDGE_ID_MISMATCH)


# ---------------------------------------------------------------------------
# Access tokens (3A) — who may act on this device from the cloud.
#
# A token is a JSON Web Token (RFC 7519) signed with HS256:
#     header   {"alg": "HS256", "typ": "JWT"}
#     payload  {"aud": "<this device's deviceId>", "act": "playback",
#               "cam": "LIVING_ROOM", "iat": 1795173392, "exp": 1795173692,
#               "jti": "<random>", "sub": "<the carer, opaque>"}
# The key is THIS device's own: HMAC-SHA256(device key, "ceravis-access-v1"),
# 32 bytes. The app server already holds every device's key (it signs and
# checks this device's calls with it), so it signs a token for this device and
# no other, and the device checks it offline: no call back, nothing to fetch.
# A renewed device key (a new care recipient) ends every older token.
#
# The app server's STREAM TOKEN (owner, 2026-12-04; the form it issues today)
# carries the same payload in two parts, no header:
#     base64url(payload JSON) "." hex(HMAC-SHA256(device key, part 1 as sent))
# — keyed with the device key itself (its 64 characters as text). Both forms
# end in the same checks below; only how the seal is made differs.
#
# The central FMS (owner, 2026-12-10) issues the same two-part token, sealed
# with its own secret instead (settings.fms_hmac_secret, the FMS's
# cs.hmac-secret, from the install's secrets). Its sub is "central-fms": a
# token with that sub is checked with the FMS secret ONLY (never the device
# key) and taken for LIVE only, every other check the same.
#
#   act   live | playback | timeline | snapshot | ptz | control | talk |
#         talk-setup | status  (one, or a list)
#   cam   optional: the one camera it opens ("*" or absent = any)
#   exp   at most 15 minutes after iat; timeline, snapshot, control, ptz,
#         playback: 1 minute; talk: 2 minutes
#   jti   the token's own number: a live, talk, timeline, snapshot, control or
#         playback token is used ONCE
#
# The token's life, not the stream's (owner, 2026-12-04): a token is good from
# iat until its exp and never from that second on — no grace after it, the
# device's clock is the app server's (ceravis_api._now). A live token starts ONE
# stream (its jti, like talk-back's); a stream it started plays on past exp.
#
# Carried as  Authorization: Bearer <token>  or, where a browser cannot set a
# header (a WebSocket, HLS segment links), as  ?access_token=<token>.
#
# Live video takes a token, always, on every device (owner, 2026-12-04):
# MediaMTX asks media_decision about every viewer, and one without a valid live
# token never watches. Live is WebRTC (WHEP) only: MediaMTX serves no HLS — it
# would ask about every HLS request, and a live token starts ONE stream.
#
# Talk-back takes a token, always, on every device too (owner, 2026-12-07):
# speaking into a home is at least as sensitive as watching it. The `talk`
# action (the talk socket, and the talk camera list and health) is let in by a
# valid talk token or the device's own signed-in console — never the edge_id
# alone, whatever ACCESS_TOKENS says (ALWAYS_TOKEN).
#
# So does PTZ (owner, 2026-12-07): turning a camera away blinds the fall
# watch. A `ptz` token opens move AND revert of its camera, for every press
# until its exp (at most 1 minute) — a carer presses many times in one view,
# so it is not used up; the app asks a fresh one each minute. The device's own
# signed-in console needs none.
#
# So do the timeline, the snapshot and camera control (owner, 2026-12-07).
# Each is ONE request, so its token — `timeline`, `snapshot` (a live or a past
# still), `control` — opens one call: used ONCE (its jti), at most 1 minute.
# So does recorded-video playback (owner, 2026-12-09): a `playback` ticket,
# used ONCE, at most 1 minute, opens ONE playback session for its camera; the
# session's own key, in the path of every later request (the playlist's
# re-reads, every piece), carries the rest (recording.playback_sessions). The
# recording status list is its own action, `status`, and follows ACCESS_TOKENS.
#
# Only the snapshot's answer is SIGNED for the app server (owner: not the
# timeline's; not camera control's — an action, answered at once), keyed with
# the device key the way every edge <-> app server call is (`signed_reply`):
#     X-Ceravis-Signature: Base64( HMAC-SHA256( device key as its text,
#                                  Base64( reply body + the token's iat ) ) )
# — the body byte for byte as sent (one line of compact JSON, or the JPEG),
# the iat in decimal digits: the iat INSIDE the request's token, and nothing
# else — no header of the request (an X-Ceravis-Timestamp is not read), never
# the device's clock (owner, 2026-12-08). Every answer after the token was
# accepted is signed, "no footage" (404) and "no live frame" (503) too; a
# refusal of the token is not, nor an answer to the device's own console (no
# token, no iat).
#
# ACCESS_TOKENS (jetson.env) is the switch for every other action:
#   off       the edge_id alone, as before (no token read)
#   optional  a token, when sent, must be valid; a request without one is
#             still accepted the old way — and counted (/system/health,
#             "access"), so the switch to `required` is made on numbers
#   required  no valid token, no action (the device's own signed-in console
#             counts as signed in)
# A refusal is one fixed 401 sentence; the reason is logged on the device only.
# ---------------------------------------------------------------------------
_MAX_LIFE_SECS = 15 * 60
_LIFE_SECS_FOR = {"talk": 2 * 60, "ptz": 60,      # the rest: _MAX_LIFE_SECS
                  "timeline": 60, "snapshot": 60, "control": 60, "playback": 60}
_LEEWAY_SECS = 60.0                        # for iat only: the issuer's clock a little ahead
_KEY_LABEL = b"ceravis-access-v1"
TOKEN_REFUSED = "access token not valid"
TOKEN_REQUIRED = "access token required"
# Two refusals by their plain names (owner, 2026-12-08), in every log that
# gives a refusal's reason.
EXPIRED = "expired (past its exp)"
REPEATED = "repeat refused (this token was used already)"
# Actions that take a token always, whatever ACCESS_TOKENS says (live is
# MediaMTX's hook, media_decision, and has no other way in).
ALWAYS_TOKEN = frozenset({"talk", "ptz", "timeline", "snapshot", "control", "playback"})


class TokenError(Exception):
    """Why a token was refused — logged on the device, never told the caller.
    `claims`: what the token says once its seal checked out (whom it names)."""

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
    """This device's token key, or None before its first sign-in."""
    from integration.ceravis_api import _edge_key
    key = _edge_key()
    return hmac.new(key.encode("utf-8"), _KEY_LABEL, hashlib.sha256).digest() if key else None


def mint(claims: dict) -> str:
    """A token signed with this device's key (its own console's live token)."""
    key = access_key()
    if key is None:
        raise TokenError("this device has no key yet")
    head = _b64url_text(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
    body = _b64url_text(json.dumps(claims, separators=(",", ":")).encode())
    sig = hmac.new(key, f"{head}.{body}".encode("ascii"), hashlib.sha256).digest()
    return f"{head}.{body}.{_b64url_text(sig)}"


FMS_SUB = "central-fms"   # the sub of every token the central FMS issues
_FMS = "\x00fms"     # marks claims the FMS secret sealed; dropped from any the device key sealed
_used: dict[str, float] = {}               # one-time tokens already used: jti -> exp
_used_lock = threading.Lock()
_NO_KEY = "this device has no key yet (no care recipient signed in)"


def _jwt_claims(parts: list[str]) -> dict:
    """header.payload.seal (JWT, HS256, the token key): the payload once sealed."""
    try:
        header = json.loads(_b64url(parts[0]))
        claims = json.loads(_b64url(parts[1]))
        signature = _b64url(parts[2])
    except (ValueError, UnicodeDecodeError) as exc:
        raise TokenError("unreadable") from exc
    if not isinstance(header, dict) or header.get("alg") != "HS256" or not isinstance(claims, dict):
        raise TokenError("not an HS256 token")             # never "none", never another algorithm
    key = access_key()
    if key is None:
        raise TokenError(_NO_KEY)
    expected = hmac.new(key, f"{parts[0]}.{parts[1]}".encode("ascii"), hashlib.sha256).digest()
    if not hmac.compare_digest(expected, signature):
        raise TokenError("signature does not match")
    return claims


def _stream_claims(payload: str, seal: str) -> dict:
    """payload.seal (the app server's stream token): part 1 is base64url(payload
    JSON), part 2 is hex(HMAC-SHA256(device key as text, part 1 as sent))."""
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
        # The central FMS's token: checked with ITS secret only, never the device key.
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
    claims.pop(_FMS, None)                                 # never claimed from inside
    return claims


def verify_token(token: str, action: str, camera: str | None = None, *,
                 once: bool = False) -> dict:
    """The claims of a valid token for `action` (and `camera`) on THIS device;
    TokenError with the reason otherwise. `once`: the token opens one action,
    never two (talk)."""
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
        now = _now()                                       # this device's clock, server-corrected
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
                for k in [k for k, v in _used.items() if v <= now]:   # past exp: refused as expired
                    del _used[k]
                if jti in _used:
                    raise TokenError(REPEATED)
                _used[jti] = exp
    except TokenError as exc:
        exc.claims = claims                                # sealed by this device's key: whom it names is true
        raise
    return claims


def _carried(scope: dict) -> tuple[str | None, str | None]:
    """The token a request carries and how: Authorization: Bearer ("header"),
    else ?access_token= ("link")."""
    for name, value in scope.get("headers") or []:
        if name == b"authorization":
            text = value.decode("latin-1").strip()
            if text[:7].lower() == "bearer " and text[7:].strip():
                return text[7:].strip(), "header"
    query = parse_qs((scope.get("query_string") or b"").decode("latin-1"))
    token = (query.get("access_token") or [""])[0]
    return (token, "link") if token else (None, None)


def token_of(scope: dict) -> str | None:
    """The token a request carries: Authorization: Bearer, else ?access_token=."""
    return _carried(scope)[0]


def _plain(value, limit: int = 80):
    """A claim as a log shows it: numbers as they are, text printable and bounded."""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, list):
        return [_plain(v, 40) for v in value[:6]]
    return "".join(ch for ch in str(value) if ch.isprintable())[:limit]


def token_facts(token: str | None) -> dict | None:
    """What a token asks for, for this device's own logs: its action (act),
    camera (cam) and carer (sub) — read from its payload WITHOUT trusting it
    (whether to believe it is verify_token's job; the reason logged beside it
    says). Nothing else of the token, and never the token itself (owner,
    2026-12-08)."""
    if not token:
        return None
    parts = token.split(".")
    try:                                   # the payload: part 1 of two, part 2 of three
        claims = json.loads(_b64url(parts[-2])) if len(parts) in (2, 3) else None
    except (ValueError, RecursionError):
        claims = None
    if not isinstance(claims, dict):
        return {"readable": False}
    return {key: _plain(claims.get(key)) for key in ("act", "cam", "sub")}


def _says(facts: dict | None, way: str | None) -> str:
    """The refusal line's account of the token: what it says, and how it came."""
    if not facts:
        return ""
    if facts.get("readable") is False:
        return f" — the token ({way}) cannot be read"
    cam = facts["cam"] if facts["cam"] not in (None, "", "*") else "any"
    return f" — the token ({way}) says act={facts['act']} cam={cam} sub={facts['sub']}"


def _request_line(scope: dict) -> str:
    """The call a refusal answered: method (WS for a socket), path — already
    without the fleet's /<edge_id> — and the caller's web origin, if any."""
    from api.auth import _header
    origin = "".join(ch for ch in (_header(scope, b"origin") or b"").decode("latin-1")
                     if ch.isprintable())[:100]
    method = "WS" if scope.get("type") == "websocket" else scope.get("method") or "?"
    return f"{method} {scope.get('path') or '?'}" + (f", origin {origin}" if origin else "")


# How each action was let in (or not) since the service started.
_seen: dict[str, Counter] = {}
_seen_lock = threading.Lock()


def _count(action: str, how: str) -> None:
    with _seen_lock:
        _seen.setdefault(action, Counter())[how] += 1


_LOG_EVERY_SECS = 60.0
_last_logged: dict[tuple[str, str], float] = {}


def _refused(action: str, why: str, where: str = "", says: str = "") -> None:
    """Count a refusal and log why — the call, and what its token said — on the
    device only. The same refusal is logged at most once a minute: a viewer
    retrying every second fills the counter, not the log."""
    _count(action, "refused")
    now = time.monotonic()
    with _seen_lock:
        if now - _last_logged.get((action, why), -_LOG_EVERY_SECS) < _LOG_EVERY_SECS:
            return
        _last_logged[(action, why)] = now
    logger.warning("%s refused%s: %s%s", action, f" ({where})" if where else "", why, says)


def refusal_logged(action: str, why: str, where: str = "") -> None:
    """A refusal decided outside authorize (a playback session key): counted
    and logged like every other — the caller keeps secrets out of `where`."""
    _refused(action, why, where)


def access_report() -> dict:
    """For /system/health: the switch, the actions that take a token whatever
    it says, and per action how requests came in —
    token, session (the device's own console), edge_id (the old way),
    refused."""
    with _seen_lock:
        return {"mode": mode(), "always": ["live", *sorted(ALWAYS_TOKEN)],
                "since_start": {a: dict(c) for a, c in sorted(_seen.items())}}


def _signed_in_here(scope: dict) -> bool:
    from api import auth
    return auth.is_local(scope) or auth.sessions.check(auth._cookie(scope)) is not None


def authorize(scope: dict, action: str, req_edge_id: str | None = None,
              camera: str | None = None, *, once: bool = False) -> str:
    """Every cloud action's one check: the address (check_edge_id), then the
    token — always for ALWAYS_TOKEN's actions, as ACCESS_TOKENS says for the
    rest. Returns how the request was let in — token, session or edge_id;
    raises HTTPException 401 when it is refused. Either way the decision is
    left on the scope (ACCESS_NOTE) for the action's own log: how, why, how the
    token came and what it says (token_facts)."""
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
        scope[_ACCEPTED] = claims                  # signed_reply signs with its iat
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


# ---- the signed answer: the snapshot (owner, 2026-12-07/08) -----------------
SIGNATURE_HEADER = "X-Ceravis-Signature"
_ACCEPTED = "ceravis.access_claims"        # on the scope: the token authorize let in
ACCESS_NOTE = "ceravis.access"             # on the scope: how authorize decided, and why


def reply_signature(body: bytes, iat: int | float) -> str | None:
    """Base64( HMAC-SHA256( device key as its text, Base64( body + iat ) ) ):
    the seal on an answer, keyed like every edge <-> app server call
    (integration.ceravis_api). `body` byte for byte as sent; `iat` the one
    inside the accepted token, in decimal digits (whole seconds) — never a
    request header or the clock. None while the device has no key — then no
    token was accepted either."""
    from integration.ceravis_api import _edge_key
    key = _edge_key()
    if not key:
        return None
    message = base64.b64encode(body + str(int(iat)).encode("ascii"))
    return base64.b64encode(hmac.new(key.encode("utf-8"), message, hashlib.sha256).digest()).decode("ascii")


def signed_reply(route):
    """A route whose answer is signed when a token let it in (the snapshot).
    Its result — or an HTTPException raised AFTER the token was accepted —
    goes out as the JSON FastAPI would send anyway, with
    X-Ceravis-Signature. A refusal of the token itself (raised by authorize,
    before acceptance) goes out unsigned, and so does an answer to the device's
    own console (let in by its session: no token, no iat). The route takes
    `request: Request`."""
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

    # FastAPI reads the route's own parameters off this, types resolved where the
    # route was written (its module may use `from __future__ import annotations`).
    wrapper.__signature__ = inspect.signature(route, eval_str=True)
    return wrapper


def media_decision(request: dict) -> bool:
    """MediaMTX's question about one client (authMethod http, the body it
    posts: action, protocol, path, query, id, …): may it? RTSP and MediaMTX's
    own API listen on 127.0.0.1 only, so they are this device's own readers (the
    AI, the audio republisher) and are let through. Watching is WebRTC only and
    always takes a live token, which starts ONE stream; anything else from
    outside (publishing, playback) is refused. Every viewer let in or turned
    away is written to the viewer log (livestream.viewers), named by its token."""
    from livestream.viewers import viewers
    action, protocol = request.get("action"), request.get("protocol")
    if action in ("api", "metrics", "pprof") or protocol == "rtsp":
        return True
    if action != "read" or protocol != "webrtc":
        return False
    # WHEP's "Authorization: Bearer" reaches here as jwt=… (MediaMTX v1.9);
    # a WHEP link may carry ?access_token=… instead.
    query = parse_qs(str(request.get("query") or ""))
    token = (query.get("jwt") or query.get("access_token") or [""])[0]
    token_in = "header" if query.get("jwt") else "link" if token else None
    camera = str(request.get("path") or "").rsplit("/", 1)[-1]
    session = str(request.get("id") or "")         # MediaMTX's number for the viewing; none for its page
    where = f"{protocol} {camera} from {request.get('ip') or '?'}"
    try:
        if not token:
            raise TokenError("no access token")
        claims = verify_token(token, "live", camera, once=True)    # one token, one stream start
    except TokenError as exc:
        _refused("live", str(exc), where, _says(token_facts(token), token_in))
        viewers.refused(session, camera, str(exc), exc.claims, token_in)
        return False
    _count("live", "token")
    viewers.started(session, camera, claims, token_in)
    return True


# ---- the two endpoints of this module -------------------------------------
router = APIRouter(prefix="/api/v1/media", tags=["Media"])


@router.post("/auth")
def media_auth(body: dict = Body(default={})) -> Response:
    """MediaMTX's auth hook (authHTTPAddress) — reachable only from this device
    itself, never through the tunnel or the LAN (api/auth). 2xx = allow."""
    return Response(status_code=204 if media_decision(body) else 403)


_CONSOLE_LIVE_SECS = 60
_WHEP_PATH = re.compile(r"(?:[A-Za-z0-9_-]+/)?[A-Za-z0-9_-]+/whep")


def _neighbour_mac(ip: str) -> str | None:
    """The MAC the kernel holds for a directly connected address (its ARP
    table) — None off this device's own networks, or where it cannot be read."""
    try:
        with open("/proc/net/arp", encoding="ascii") as table:
            for row in table.read().splitlines()[1:]:
                cols = row.split()
                if len(cols) >= 4 and cols[0] == ip:
                    return cols[3].lower()
    except OSError:
        pass
    return None


def _trusted_laptop(scope: dict) -> str | None:
    """BENCH ONLY (LIVE_TRUSTED_MACS): the MAC of a caller DIRECTLY on this
    device's own network when the list names it — judged by the connection's
    own address, never a header, never through the tunnel."""
    from api import auth
    trusted = {m.strip().lower().replace("-", ":")
               for m in settings.live_trusted_macs.split(",") if m.strip()}
    if not trusted or not auth.on_device_network(scope):
        return None
    mac = _neighbour_mac((scope.get("client") or ("", 0))[0])
    return mac if mac in trusted else None


@router.post("/token")
def console_live_token(request: Request, body: dict = Body(default={})) -> dict:
    """A `live` token for this device's OWN signed-in console (its live wall
    plays over WebRTC, which MediaMTX checks without the console's cookie):
    `live` only, one stream start, a minute — the same rule as the app server's
    stream token, so the player asks for a fresh one before every start. On a
    bench, a laptop LIVE_TRUSTED_MACS names gets one too while it is on this
    device's own network (its `sub` names the laptop). Anyone else: 403 —
    never the gate's "sign in" 401, which would sign a page out (the AI monitor
    opens without a sign-in on a bench); its player then starts nothing."""
    from common.device_identity import identity
    from integration.ceravis_api import _now
    if _signed_in_here(request.scope):
        sub = "console"
    elif (mac := _trusted_laptop(request.scope)):
        sub = f"laptop {mac}"
    else:
        raise HTTPException(403, "sign in on this device's console first")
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
    """The console's live start on its OWN address, for a page on this device's
    HTTPS listener (8443) when MediaMTX serves plain HTTP (a device behind the
    tunnel): a browser never lets an https page call http. Callers directly on
    this device's own network only; the SDP offer and its Authorization go to
    MediaMTX unchanged, so the live token is judged exactly as on the direct
    link (media_decision). Only the answer comes back — the session's own link
    is MediaMTX's, and the console never uses it."""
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
