#!/usr/bin/env python3
"""
Browser security headers on every answer the device sends (api/security_headers, 3D).

Checked: every http answer — a page, an API reply, a refusal, an error — carries
frame blocking (X-Frame-Options DENY + CSP frame-ancestors 'none'), nosniff and
no-referrer; HSTS only when the request came through the tunnel, never on the
LAN; a header a route set itself is kept, never doubled; a WebSocket passes
untouched; main.py wraps the whole app in it INSIDE the tunnel-prefix strip
(so it sees the tunnel mark, and the session gate's refusals get it too);
serve.py switches off uvicorn's `server` label.

Pure ASGI, driven by asyncio — no server, no web stack, no network.

    python tests/test_security_headers.py
"""
from __future__ import annotations

import asyncio
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EDGE = ROOT / "edge"
sys.path.insert(0, str(EDGE))

from api.security_headers import SecurityHeaders   # noqa: E402

FAILURES: list[str] = []
KEY = "fleet-edge-key"


def check(label: str, cond: bool, detail: str = "") -> None:
    print(f"  {'ok  ' if cond else 'FAIL'}  {label}" + (f"  ({detail})" if detail and not cond else ""))
    if not cond:
        FAILURES.append(label)


def make_app(status: int, headers: list[tuple[bytes, bytes]]):
    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": status, "headers": list(headers)})
        await send({"type": "http.response.body", "body": b"x"})
    return app


def run(app, scope: dict) -> list[dict]:
    sent: list[dict] = []

    async def send(msg):
        sent.append(msg)

    async def receive():
        return {"type": "http.request", "body": b""}

    asyncio.run(SecurityHeaders(app, fleet_key=KEY)(scope, receive, send))
    return sent


def headers_of(sent: list[dict]) -> dict[bytes, list[bytes]]:
    out: dict[bytes, list[bytes]] = {}
    for k, v in sent[0]["headers"]:
        out.setdefault(k.lower(), []).append(v)
    return out


BASE = {
    b"x-frame-options": b"DENY",
    b"content-security-policy": b"frame-ancestors 'none'",
    b"x-content-type-options": b"nosniff",
    b"referrer-policy": b"no-referrer",
}

print("1. every answer, LAN and tunnel")
for status in (200, 401, 404, 500):
    for fleet in (False, True):
        scope = {"type": "http", "path": "/ui/login.html"}
        if fleet:
            scope[KEY] = "E1"
        h = headers_of(run(make_app(status, [(b"content-type", b"text/html")]), scope))
        where = "tunnel" if fleet else "LAN"
        check(f"{status} on the {where}: frame block, nosniff, no-referrer",
              all(h.get(k) == [v] for k, v in BASE.items()), str(h))
        hsts = h.get(b"strict-transport-security")
        if fleet:
            check(f"{status} on the tunnel: HSTS one year, this host only",
                  hsts == [b"max-age=31536000"], str(hsts))
        else:
            check(f"{status} on the LAN: no HSTS (the device's own certificate)", hsts is None)

print("\n2. a route's own header is kept, never doubled; the body passes")
sent = run(make_app(200, [(b"Referrer-Policy", b"same-origin"), (b"content-type", b"x")]),
           {"type": "http", "path": "/api/v1/x"})
h = headers_of(sent)
check("a route's own Referrer-Policy is kept as it is", h.get(b"referrer-policy") == [b"same-origin"],
      str(h.get(b"referrer-policy")))
check("the other headers are still added", h.get(b"x-frame-options") == [b"DENY"])
check("the body is passed on unchanged",
      sent[1] == {"type": "http.response.body", "body": b"x"})

print("\n3. a WebSocket passes untouched")
seen: list[dict] = []


async def ws_app(scope, receive, send):
    await send({"type": "websocket.accept"})


async def ws_send(msg):
    seen.append(msg)


async def ws_recv():
    return {"type": "websocket.connect"}

asyncio.run(SecurityHeaders(ws_app, fleet_key=KEY)({"type": "websocket", "path": "/x"}, ws_recv, ws_send))
check("websocket.accept is sent as it was", seen == [{"type": "websocket.accept"}])

print("\n4. wired into the app and the server")
main = (EDGE / "main.py").read_text(encoding="utf-8")
add = main.find("app.add_middleware(SecurityHeaders, fleet_key=FLEET_EDGE_KEY)")
gate = main.find("app.add_middleware(SessionGate)")
prefix = main.find("app.add_middleware(_FleetEdgePrefix)")
check("main.py adds it after the session gate and before the tunnel-prefix strip "
      "(so it wraps the gate's refusals and sees the tunnel mark)",
      0 < gate < add < prefix, f"gate={gate} add={add} prefix={prefix}")
serve = (EDGE / "serve.py").read_text(encoding="utf-8")
check("serve.py switches off uvicorn's `server` label",
      re.search(r'kw\.setdefault\("server_header", False\)', serve) is not None)

print()
if FAILURES:
    print(f"{len(FAILURES)} check(s) FAILED:")
    for f in FAILURES:
        print("  -", f)
    sys.exit(1)
print("All security-header checks passed.")
