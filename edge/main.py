from __future__ import annotations

from common.process_env import cap_math_threads

cap_math_threads()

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
    from recording.playback_sessions import hide_key
    if "access_token=" in text:
        text = _TOKEN_IN_LINK.sub(r"\1(hidden)", text)
    return hide_key(text)


class _HideTokens(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(_hidden(a) if isinstance(a, str) else a for a in record.args)
        if isinstance(record.msg, str):
            record.msg = _hidden(record.msg)
        return True


for _name in ("uvicorn.access", "uvicorn.error"):
    logging.getLogger(_name).addFilter(_HideTokens())


def _apply_edge_id_on_boot() -> None:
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
    try:
        from config.camera_config import CameraConfig
        changed = CameraConfig().ensure_device_labels()
        if changed:
            logger.info("boot: assigned device labels to %d camera(s)", changed)
    except Exception:
        logger.warning("camera device-label migration skipped", exc_info=True)


REFRESH_EXIT_CODE = 75


def _listen_for_refresh() -> dict:
    state = {"requested": False}

    def _on_refresh(_signum, _frame) -> None:
        logger.warning("refresh requested — restarting the service cleanly")
        state["requested"] = True
        os.kill(os.getpid(), signal.SIGTERM)

    try:
        signal.signal(signal.SIGUSR1, _on_refresh)
    except (AttributeError, ValueError):
        pass
    return state


@asynccontextmanager
async def lifespan(app: FastAPI):
    local_key.ensure()
    try:
        from maintenance import recipient_reset
        recipient_reset.complete_pending()
    except Exception:
        logger.exception("care recipient removal did not finish — retried next start")
    try:
        from config.account_config import migrate_legacy_account
        migrate_legacy_account()
    except Exception:
        logger.exception("account migration did not finish — retried next start")
    refresh = _listen_for_refresh()
    _ensure_camera_labels_on_boot()
    pipeline = Pipeline()
    pipeline.start()
    pipeline.attach(app.state)
    _apply_edge_id_on_boot()
    reboot.boot_report()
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
    viewers.stop()
    from recording.playback_sessions import sessions as playback_sessions
    playback_sessions.stop()
    pipeline.stop()
    request_log.flush(force=True)
    reboot.mark_clean_stop()
    if refresh["requested"]:
        logger.info("CERAVIS edge refreshed — systemd starts it again now")
        logging.shutdown()
        os._exit(REFRESH_EXIT_CODE)


_docs = settings.api_docs_enabled
app = FastAPI(title="CERAVIS Edge API", version=settings.app_version, lifespan=lifespan,
              docs_url="/docs" if _docs else None, redoc_url=None,
              openapi_url="/openapi.json" if _docs else None)


def _cors_origins() -> list[str]:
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
    expose_headers=["X-Snapshot-Time", "X-Snapshot-Source",
                    "X-Requested-Time", "X-Snapshot-Delta-Ms", "X-Ceravis-Signature"],
)


@app.middleware("http")
async def _no_cache_ui_assets(request, call_next):
    resp = await call_next(request)
    path = request.url.path
    if path.endswith((".js", ".css", ".html")) or path.rstrip("/").endswith("/ui"):
        resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    return resp


from api.control_auth import FLEET_EDGE_KEY  # noqa: E402


class _FleetEdgePrefix:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            return await self.app(scope, receive, send)
        path = scope.get("path", "")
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
                scope = {**scope, "path": new, "raw_path": new.encode("utf-8"),
                         FLEET_EDGE_KEY: eid}
        await self.app(scope, receive, send)


def _inbound_endpoint(path: str) -> str | None:
    if path.endswith("/timeline"):
        return "timeline"
    if "/playback" in path and "/session/" not in path:
        return "playback"
    if "/recordings/" in path and path.endswith("/snapshot"):
        return "snapshot"
    return None


@app.middleware("http")
async def _log_inbound_calls(request, call_next):
    t0 = time.perf_counter()
    response = await call_next(request)
    if request.method == "OPTIONS":
        return response
    endpoint = _inbound_endpoint(request.url.path)
    if endpoint:
        try:
            from integration import call_log
            q = dict(request.query_params)
            q.pop("access_token", None)
            if q.get("edge_id"):
                q["edge_id"] = "…" + q["edge_id"][-6:]
            from recording.playback_sessions import hide_key
            req = {"method": request.method, "path": hide_key(request.url.path), "query": q}
            h = response.headers
            resp = {"status": response.status_code,
                    "type": h.get("content-type"), "bytes": h.get("content-length")}
            call_log.record(endpoint, 200 <= response.status_code < 400,
                            direction="in", status=response.status_code,
                            latency_ms=(time.perf_counter() - t0) * 1000,
                            label=f"{request.method} {req['path']}",
                            request=req, response=resp)
        except Exception:
            logger.debug("inbound call log failed", exc_info=True)
    return response


async def _log_requests(request, call_next):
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
            except Exception:
                logger.debug("request log failed", exc_info=True)


app.add_middleware(SessionGate)
app.middleware("http")(_log_requests)
from api.security_headers import SecurityHeaders  # noqa: E402
app.add_middleware(SecurityHeaders, fleet_key=FLEET_EDGE_KEY)
app.add_middleware(_FleetEdgePrefix)


for _router in (session_router, setup_router,
                account_router, camera_router, zone_router,
                ai_router, recording_router,
                discovery_router, system_router,
                talkback_router, log_router, media_router):
    app.include_router(_router)

app.mount("/ui", StaticFiles(directory=str(APP_DIR / "static"), html=True), name="ui")
