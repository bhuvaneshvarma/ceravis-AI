from __future__ import annotations

HEADERS: tuple[tuple[bytes, bytes], ...] = (
    (b"x-frame-options", b"DENY"),
    (b"content-security-policy", b"frame-ancestors 'none'"),
    (b"x-content-type-options", b"nosniff"),
    (b"referrer-policy", b"no-referrer"),
)
HSTS = (b"strict-transport-security", b"max-age=31536000")


class SecurityHeaders:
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
