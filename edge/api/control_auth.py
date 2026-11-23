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

There is NO token here (the legacy X-Ceravis-Control-Token was removed for good):
the edge_id match is the single check. One place, so every control endpoint
authenticates identically — see [[ceravis-one-mechanism-principle]].
"""

import hmac

from fastapi import HTTPException

from config.account_config import effective_edge_id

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
