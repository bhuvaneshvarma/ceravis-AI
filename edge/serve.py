from __future__ import annotations

from common.process_env import cap_math_threads

cap_math_threads()

import asyncio          # noqa: E402
import contextlib
import inspect
import logging
import os
from pathlib import Path

import uvicorn

from config.settings import settings

logger = logging.getLogger("serve")

HTTP_PORT = 8000
HTTPS_PORT = 8443
_LOOPBACK = {"127.0.0.1", "::1", "localhost"}


class LanToHttps:
    def __init__(self, app, https_port: int, ready=lambda: True) -> None:
        self.app, self.https_port, self.ready = app, https_port, ready

    async def __call__(self, scope, receive, send):
        if (scope["type"] not in ("http", "websocket") or not self._lan(scope)
                or not self.ready()):
            return await self.app(scope, receive, send)
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        host = (_header(scope, b"host") or "").rsplit(":", 1)[0].strip("[]") \
            or (scope.get("server") or ("localhost",))[0]
        host = f"[{host}]" if ":" in host else host
        query = scope.get("query_string", b"").decode("latin-1")
        target = f"https://{host}:{self.https_port}{scope.get('path', '/')}" \
                 + (f"?{query}" if query else "")
        await send({"type": "http.response.start", "status": 308,
                    "headers": [(b"location", target.encode("latin-1")),
                                (b"content-length", b"0")]})
        await send({"type": "http.response.body", "body": b""})

    @staticmethod
    def _lan(scope) -> bool:
        client = (scope.get("client") or ("", 0))[0]
        return client not in _LOOPBACK and _header(scope, b"x-forwarded-for") is None


def _header(scope, name: bytes) -> str | None:
    for k, v in scope.get("headers") or []:
        if k == name:
            return v.decode("latin-1")
    return None


class _Second(uvicorn.Server):
    @contextlib.contextmanager
    def capture_signals(self):
        yield

    def install_signal_handlers(self) -> None:
        pass


def _config(app, **kw) -> uvicorn.Config:
    if "timeout_graceful_shutdown" in inspect.signature(uvicorn.Config).parameters:
        kw.setdefault("timeout_graceful_shutdown",
                      int(os.environ.get("UVICORN_TIMEOUT_GRACEFUL_SHUTDOWN") or 10))
    kw.setdefault("server_header", False)
    return uvicorn.Config(app, proxy_headers=True, forwarded_allow_ips="127.0.0.1", **kw)


def certificate() -> tuple[Path, Path] | None:
    certs = Path(settings.mediamtx_cert_dir)
    crt, key = certs / "server.crt", certs / "server.key"
    return (crt, key) if crt.is_file() and key.is_file() else None


def lan_url(host: str) -> str:
    return f"https://{host}:{HTTPS_PORT}" if certificate() else f"http://{host}:{HTTP_PORT}"


async def _listen(server: uvicorn.Server) -> None:
    try:
        await server.serve()
    except (SystemExit, Exception):
        logger.exception("HTTPS listener stopped — the LAN is served on plain HTTP")


class WebServer:
    def __init__(self, app, http_port: int = HTTP_PORT, https_port: int = HTTPS_PORT,
                 cert: tuple[Path, Path] | None = None) -> None:
        self.app, self.cert = app, cert or certificate()
        self.https_port = https_port
        self.http = uvicorn.Server(_config(LanToHttps(app, https_port, self.https_up),
                                           host="0.0.0.0", port=http_port))
        self.https: uvicorn.Server | None = None
        self._https_task: asyncio.Task | None = None

    def https_up(self) -> bool:
        return (self.https is not None and self.https.started
                and self._https_task is not None and not self._https_task.done())

    async def run(self) -> None:
        main = asyncio.create_task(self.http.serve())
        if self.cert is None:
            logger.warning("no certificate in %s — the LAN is served on plain HTTP only",
                           settings.mediamtx_cert_dir)
            await main
            return
        while not self.http.started and not main.done():
            await asyncio.sleep(0.1)
        if not main.done():
            crt, key = self.cert
            self.https = _Second(_config(self.app, host="0.0.0.0", port=self.https_port,
                                         lifespan="off", ssl_certfile=str(crt),
                                         ssl_keyfile=str(key)))
            self._https_task = asyncio.create_task(_listen(self.https))
            logger.info("LAN: https://<this device>:%d (plain HTTP from the LAN "
                        "redirects there)", self.https_port)
        await main
        if self.https is not None:
            self.https.should_exit = True
            await self._https_task


def _loop_runner():
    try:
        import uvloop
        return getattr(uvloop, "run", None) or asyncio.run
    except ImportError:
        return asyncio.run


if __name__ == "__main__":
    from main import app
    _loop_runner()(WebServer(app).run())
