from __future__ import annotations

from common.process_env import cap_math_threads

cap_math_threads()      # before anything imports numpy (common/process_env)

import os               # noqa: E402
import logging
import re
import signal
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

from config.settings import APP_DIR, settings
from bootstrap.pipeline import Pipeline
from maintenance import reboot
from monitoring.request_log import requests as request_log

from api.auth import SessionGate, router as session_router
from common.local_key import local_key
from api.setup_routes import router as setup_router
from api.account_routes import router as account_router
from api.camera_routes import router as camera_router
from api.zone_routes import router as zone_router
from api.ai_routes import router as ai_router
from api.discovery_routes import router as discovery_router
from api.recording_routes import router as recording_router
from api.system_routes import router as system_router
from api.talkback_routes import router as talkback_router
from api.log_routes import router as log_router
from api.control_auth import router as media_router


logging.basicConfig(
    level=getattr(logging, settings.log_level.upper(), logging.INFO),
    format="%(asctime)s %(levelname)s %(name)s | %(message)s",
)
logger = logging.getLogger("ceravis")


class _QuietPolling(logging.Filter):
    """Keep uvicorn's access log for what an operator acts on — every write
    (POST/PUT/DELETE) and every failed request — and drop successful GETs.
    Those are the UI pages polling status several times a second: on the bench
    (2026-09-23) they were ~65k of the 79k journal lines since boot, each one a
    synchronous journald write on the event loop's thread."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) >= 5:
            method, status = args[1], args[4]
            try:
                return not (method == "GET" and int(status) < 400)
            except (TypeError, ValueError):
                return True
        return True


logging.getLogger("uvicorn.access").addFilter(_QuietPolling())

_TOKEN_IN_LINK = re.compile(r"(access_token=)[^&\s\"']+")


def _hidden(text: str) -> str:
    """A log text with any access token in a link and any playback session
    key in a path replaced by "(hidden)"."""
    from recording.playback_sessions import hide_key
    if "access_token=" in text:
        text = _TOKEN_IN_LINK.sub(r"\1(hidden)", text)
    return hide_key(text)


class _HideTokens(logging.Filter):
    """A call's link may carry its access token (?access_token=…: a talk
    socket, a playlist) or a playback session's key (…/session/<key>/…), and
    uvicorn writes links whole — the access line and a socket's line. Neither
    is ever written, only that one came (owner, 2026-12-08/09)."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(_hidden(a) if isinstance(a, str) else a for a in record.args)
        if isinstance(record.msg, str):
            record.msg = _hidden(record.msg)
        return True


for _name in ("uvicorn.access", "uvicorn.error"):        # HTTP lines; a socket's lines
    logging.getLogger(_name).addFilter(_HideTokens())


def _apply_edge_id_on_boot() -> None:
    """(Re)apply this device's edge_id to the frp tunnel on startup, so a
    `systemctl restart ceravis` reliably points frpc at the edge_id the FMS
    issued (config.account_config.effective_edge_id). Runs in a daemon thread — the
    privileged helper restarts frpc, which must not block the API coming up.
    Best-effort: no account or no installed helper just logs (see
    integration.edge_provision — install it with `bash cloud/install_frpc.sh`)."""
    def _run():
        try:
            from config.account_config import effective_edge_id
            from integration.edge_provision import apply_edge_id_verified
            eid = effective_edge_id()
            if eid:
                logger.info("boot: applying edge_id %s to frpc", eid)
                apply_edge_id_verified(eid)
        except Exception:
            logger.warning("edge_id boot-apply skipped", exc_info=True)

    import threading
    threading.Thread(target=_run, daemon=True, name="edge-id-boot").start()


def _ensure_camera_labels_on_boot() -> None:
    """Make sure every stored camera has its CAM_nn device label before anything
    reads cameras.json. Idempotent and normally a no-op — it exists so a device
    upgraded in the field labels its existing cameras once, instead of pushing an
    empty `device` to the cloud until each one is re-saved by hand. Best-effort:
    a storage problem here must never stop the API coming up."""
    try:
        from config.camera_config import CameraConfig
        changed = CameraConfig().ensure_device_labels()
        if changed:
            logger.info("boot: assigned device labels to %d camera(s)", changed)
    except Exception:
        logger.warning("camera device-label migration skipped", exc_info=True)


# Exit status that means "restart me": the nightly refresh ends the service with
# it after a normal shutdown, and systemd starts it again (Restart=on-failure /
# RestartForceExitStatus in infra/systemd/ceravis.service).
REFRESH_EXIT_CODE = 75


def _listen_for_refresh() -> dict:
    """SIGUSR1 = the nightly REFRESH (maintenance/refresh.py): shut down exactly
    as `systemctl stop` would, then exit with REFRESH_EXIT_CODE so systemd starts
    the service again. No sudo and no HTTP surface — only this service's user
    (or root) can signal it."""
    state = {"requested": False}

    def _on_refresh(_signum, _frame) -> None:
        logger.warning("refresh requested — restarting the service cleanly")
        state["requested"] = True
        os.kill(os.getpid(), signal.SIGTERM)        # uvicorn's own graceful stop

    try:
        signal.signal(signal.SIGUSR1, _on_refresh)
    except (AttributeError, ValueError):            # Windows dev box / not main thread
        pass
    return state


@asynccontextmanager
async def lifespan(app: FastAPI):
    local_key.ensure()                # this device's own tools prove themselves with it
    # A care recipient removed (or replaced) before this start: their data is
    # erased now, before any component opens a file (maintenance.recipient_reset).
    try:
        from maintenance import recipient_reset
        recipient_reset.complete_pending()
    except Exception:
        logger.exception("care recipient removal did not finish — retried next start")
    try:                              # an older account.json still holding a user id
        from config.account_config import migrate_legacy_account
        migrate_legacy_account()
    except Exception:
        logger.exception("account migration did not finish — retried next start")
    refresh = _listen_for_refresh()
    _ensure_camera_labels_on_boot()   # cameras.json normalized before any read
    pipeline = Pipeline()
    pipeline.start()
    pipeline.attach(app.state)
    _apply_edge_id_on_boot()          # sync frpc to the account's edge_id
    # If a reboot brought us down, say so on the way back up — otherwise a
    # restart is indistinguishable from a crash in the logs and on the console.
    reboot.boot_report()
    # Talk-back runs with everything else: the edge opens its own talk line to
    # every camera from boot (talkback.lines), and the floor that decides who may
    # speak starts with it (talkback.sessions). Best-effort — it must never
    # block the API.
    try:
        from talkback import credentials as talk_credentials
        from talkback.lines import lines
        from talkback.sessions import hub
        talk_credentials.use_device_password()
        lines.start()
        hub.start()
    except Exception:
        logger.warning("talk-back did not start", exc_info=True)
    logger.info("CERAVIS edge ready")
    yield
    try:
        from talkback.lines import lines
        from talkback.sessions import hub
        await hub.stop()
        await lines.stop()
    except Exception:
        logger.warning("talk-back did not stop cleanly", exc_info=True)
    from livestream.viewers import viewers
    viewers.stop()                    # the viewings open now end with the video server
    from recording.playback_sessions import sessions as playback_sessions
    playback_sessions.stop()          # every open playback written; its key dies here
    pipeline.stop()
    request_log.flush(force=True)
    reboot.mark_clean_stop()          # an orderly stop: the next boot is not a power cut
    if refresh["requested"]:
        logger.info("CERAVIS edge refreshed — systemd starts it again now")
        logging.shutdown()
        os._exit(REFRESH_EXIT_CODE)


_docs = settings.api_docs_enabled
app = FastAPI(title="CERAVIS Edge API", version=settings.app_version, lifespan=lifespan,
              docs_url="/docs" if _docs else None, redoc_url=None,
              openapi_url="/openapi.json" if _docs else None)


def _cors_origins() -> list[str]:
    """The web origins that may call this API from a browser: the app server's
    and the fleet domain's (or CORS_ALLOW_ORIGINS). Never "*" — any page the
    household opens could otherwise script calls to this device. The device's
    own pages are same-origin and need no entry."""
    from urllib.parse import urlsplit
    if settings.cors_allow_origins.strip():
        return [o.strip() for o in settings.cors_allow_origins.split(",") if o.strip()]
    out = []
    for url in (settings.ceravis_api_base_url, settings.device_stream_base):
        u = urlsplit(url.strip())
        if u.scheme and u.netloc:
            out.append(f"{u.scheme}://{u.netloc}")
    return out


app.add_middleware(
    CORSMiddleware, allow_origins=_cors_origins(), allow_credentials=False,
    allow_methods=["*"], allow_headers=["*"],
    # Custom response headers a browser/webview caller must be able to READ
    # cross-origin — the snapshot's real instant, source and signature (native
    # apps ignore CORS, but a JS/webview client can't see these without this).
    expose_headers=["X-Snapshot-Time", "X-Snapshot-Source",
                    "X-Requested-Time", "X-Snapshot-Delta-Ms", "X-Ceravis-Signature"],
)


@app.middleware("http")
async def _no_cache_ui_assets(request, call_next):
    """Serve the UI code (HTML/CSS/JS) with `no-cache` so a browser ALWAYS
    revalidates and picks up a redeploy instead of running a stale cached bundle
    — the exact failure that made a freshly-pushed setup.html/ceravis.js appear
    broken (old JS, new HTML) on the device. Revalidation is a cheap 304 on the
    LAN; images keep normal caching. (Not encryption — just cache correctness.)"""
    resp = await call_next(request)
    path = request.url.path
    if path.endswith((".js", ".css", ".html")) or path.rstrip("/").endswith("/ui"):
        resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    return resp


from api.control_auth import FLEET_EDGE_KEY  # noqa: E402


class _FleetEdgePrefix:
    """Fleet per-edge path handling — a PURE-ASGI middleware on purpose.

    In the fleet every request arrives path-prefixed with this device's
    /<edge_id> (frps routes each home by that prefix — it routes ONLY by URL,
    never the request body). We strip our own prefix so the app's normal /api
    and /ui routes match, and we normalise a trailing-slash page url.

    Pure ASGI rather than @app.middleware("http") so the strip happens before
    routing for EVERY scope type, with none of Starlette's per-request
    request/response wrapping on a path that runs on every single call.

    LAN-direct requests carry no prefix -> no-op. effective_edge_id() is an
    in-memory resolve. The body `edge_id` stays as a second check (control_auth)."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            return await self.app(scope, receive, send)
        path = scope.get("path", "")
        # 308 `…/page.html/` -> `…/page.html` (http only) so a page's relative
        # assets (fleet-prefix.js, ceravis.js, css) resolve against the file, not
        # a phantom directory. Done BEFORE the strip, so the full /<edge_id> stays.
        # Same-origin only: ONE leading "/" and the rest percent-encoded, so a
        # crafted `//evil.com/x.html/` (or /%5C…, /%09/…) can never come back as
        # a Location the browser reads as another host — an open redirect.
        if scope["type"] == "http" and path.endswith(".html/"):
            from urllib.parse import quote
            dest = "/" + quote(path.strip("/"))
            qs = scope.get("query_string", b"")
            if qs:
                dest += "?" + qs.decode("latin-1")
            await send({"type": "http.response.start", "status": 308,
                        "headers": [(b"location", dest.encode("latin-1")),
                                    (b"content-length", b"0")]})
            await send({"type": "http.response.body", "body": b""})
            return
        from config.account_config import effective_edge_id
        eid = effective_edge_id()
        if eid:
            prefix = "/" + eid
            if path == prefix or path.startswith(prefix + "/"):
                new = path[len(prefix):] or "/"
                # FLEET_EDGE_KEY: the request was routed here BY this device's
                # edge_id, which is the same proof the edgeId parameter gives
                # (control_auth.check_edge_id accepts it where a caller passes
                # the scope).
                scope = {**scope, "path": new, "raw_path": new.encode("utf-8"),
                         FLEET_EDGE_KEY: eid}
        await self.app(scope, receive, send)


def _inbound_endpoint(path: str) -> str | None:
    """Classify an inbound request into the ONLY kinds the Cloud Sync Console
    shows — the endpoints the app.ceravishealth.in backend calls on THIS device.
    Everything else (local UI CRUD, status polls, HLS segment fetches) returns
    None and is never logged, so the console stays a clean cloud-only view. PTZ
    is handled here too even though camera_routes logs it with richer detail —
    the label check keeps it a single entry."""
    if path.endswith("/timeline"):
        return "timeline"
    if "/playback" in path and "/session/" not in path:
        return "playback"             # the opening; a session's re-reads are not calls
    # Only the recordings still-frame (mobile/cloud live view), never the local
    # zone-labeler's /cameras/{id}/snapshot.
    if "/recordings/" in path and path.endswith("/snapshot"):
        return "snapshot"
    return None


@app.middleware("http")
async def _log_inbound_calls(request, call_next):
    """Mirror ONLY the backend-facing inbound calls into the monitor's Cloud Sync
    Console: the recording endpoints app.ceravishealth.in hits (playback,
    timeline). PTZ is logged with richer detail by camera_routes; the edge's
    OUTBOUND calls to ceravishealth.in (userDetails / saveCamera / saveAlert /
    saveSnapshot / saveSnapshotVideo / uploadEmbeddingFile) are logged by the
    API client. All other inbound traffic is intentionally NOT logged."""
    t0 = time.perf_counter()
    response = await call_next(request)
    if request.method == "OPTIONS":
        return response
    endpoint = _inbound_endpoint(request.url.path)
    if endpoint:
        try:
            from integration import call_log
            # Request RECEIVED: method + path + query (these endpoints are GETs, no
            # body). Shorten edge_id so the console line stays readable; an access
            # token in the link is never kept (owner, 2026-12-08).
            q = dict(request.query_params)
            q.pop("access_token", None)
            if q.get("edge_id"):
                q["edge_id"] = "…" + q["edge_id"][-6:]
            from recording.playback_sessions import hide_key
            req = {"method": request.method, "path": hide_key(request.url.path), "query": q}
            # Response SENT: the outcome + shape, never the (huge/binary) body.
            h = response.headers
            resp = {"status": response.status_code,
                    "type": h.get("content-type"), "bytes": h.get("content-length")}
            call_log.record(endpoint, 200 <= response.status_code < 400,
                            direction="in", status=response.status_code,
                            latency_ms=(time.perf_counter() - t0) * 1000,
                            label=f"{request.method} {req['path']}",
                            request=req, response=resp)
        except Exception:                 # the log must never break a response
            logger.debug("inbound call log failed", exc_info=True)
    return response


async def _log_requests(request, call_next):
    """Every request into the device -> logs/incoming.jsonl (monitoring/
    request_log): writes and failures one line each, successful reads counted
    per minute. Path and query NAMES only — never bodies or values. Registered
    outside the session gate, so a refused call (401/403) is logged too."""
    t0 = time.perf_counter()
    status = 500
    try:
        response = await call_next(request)
        status = response.status_code
        return response
    finally:
        if request.method != "OPTIONS":
            try:
                client = request.client.host if request.client else None
                origin = ("fleet" if request.scope.get(FLEET_EDGE_KEY)
                          else "local" if client in ("127.0.0.1", "::1") else "lan")
                request_log.record(request.method, request.url.path, status,
                                   (time.perf_counter() - t0) * 1000, origin, client,
                                   sorted(request.query_params.keys()))
            except Exception:             # the log must never break a response
                logger.debug("request log failed", exc_info=True)


# Who may call /api — inside the prefix strip, so it sees the real route and
# whether the request came through the tunnel (api/auth).
app.add_middleware(SessionGate)
app.middleware("http")(_log_requests)
# Browser security headers on every answer, refusals included; inside the prefix
# strip, so it knows a request came through the tunnel (api/security_headers).
from api.security_headers import SecurityHeaders  # noqa: E402
app.add_middleware(SecurityHeaders, fleet_key=FLEET_EDGE_KEY)
# Added LAST so it wraps everything — the per-edge prefix must be stripped (for
# http AND websocket) before any routing or the other middleware run.
app.add_middleware(_FleetEdgePrefix)


for _router in (session_router, setup_router,
                account_router, camera_router, zone_router,
                ai_router, recording_router,
                discovery_router, system_router,
                talkback_router, log_router, media_router):
    app.include_router(_router)

# Static UI (dashboard, cameras, zones) served same-origin.
app.mount("/ui", StaticFiles(directory=str(APP_DIR / "static"), html=True), name="ui")
