"""Browser security headers on every answer the device's web app sends (3D, owner 2026-12-14).

Pure ASGI, so it covers every answer the same way: a page, an API reply, a
refusal by the session gate, a 404, an error.

    X-Frame-Options: DENY                     no site may show a device page in a
    Content-Security-Policy:                  frame (clickjacking) — not even the
        frame-ancestors 'none'                app, which never frames one (owner)
    X-Content-Type-Options: nosniff           a file is only ever what we say it is
    Referrer-Policy: no-referrer              a link that carries ?access_token= is
                                              never passed on to another site
    Strict-Transport-Security:                through the tunnel only (always HTTPS
        max-age=31536000                      there): the browser uses HTTPS on the
                                              fleet domain for a year. Never on the
                                              LAN, where the certificate is the
                                              device's own and a browser must still
                                              let the installer click through it.

The CSP holds frame-ancestors ONLY: a script rule would break the pages'
inline scripts. A header the route already set is kept as it is. The
`server: uvicorn` label is switched off in serve.py (uvicorn adds it itself,
outside the app). Live video and WHEP come from MediaMTX, not from here.
"""
from __future__ import annotations

HEADERS: tuple[tuple[bytes, bytes], ...] = (
    (b"x-frame-options", b"DENY"),
    (b"content-security-policy", b"frame-ancestors 'none'"),
    (b"x-content-type-options", b"nosniff"),
    (b"referrer-policy", b"no-referrer"),
)
HSTS = (b"strict-transport-security", b"max-age=31536000")


class SecurityHeaders:
    """Adds HEADERS to every http answer, and HSTS when the request came through
    the tunnel (the scope carries `fleet_key`, set by main._FleetEdgePrefix — so
    this layer must sit inside it)."""

    def __init__(self, app, fleet_key: str):
        self.app = app
        self.fleet_key = fleet_key

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        extra = HEADERS + ((HSTS,) if scope.get(self.fleet_key) else ())

        async def _send(message):
            if message["type"] == "http.response.start":
                headers = list(message.get("headers") or [])
                have = {bytes(k).lower() for k, _ in headers}
                headers += [h for h in extra if h[0] not in have]
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, _send)
