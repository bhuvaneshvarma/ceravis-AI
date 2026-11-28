from __future__ import annotations

import json
import logging

from fastapi import APIRouter, HTTPException, Query

from common import zone_roles
from config.zone_config import ZoneConfig
from schemas.zone import Zone


router = APIRouter(prefix="/api/v1/zones", tags=["Zones"])
zone_config = ZoneConfig()
logger = logging.getLogger("zones")


@router.get("")
def list_zones(camera_id: str | None = None):
    if camera_id:
        return zone_config.get_for_camera(camera_id)
    return zone_config.get_all()


@router.get("/roles")
def zone_name_roles(name: list[str] = Query(default=[])):
    """What each zone NAME means to the analytics (common/zone_roles.py):
    ignored, floor, rest place or area, whether it is named in alert texts and
    whether it is a height reference — plus every role with the words that give
    it. The zones page shows it beside each zone and as a name is typed."""
    return {"zones": [zone_roles.describe(n) for n in name[:64]],
            "roles": zone_roles.legend(), "height_words": zone_roles.height_words()}


@router.post("")
def create_zone(zone: Zone):
    zone_config.add(zone)
    return {"status": "created", "zone_id": zone.zone_id}


@router.put("/camera/{camera_id}")
def replace_zones(camera_id: str, zones: list[Zone]):
    """Replace ALL zones for a camera in one shot (used by the UI). Zones are
    (re)id'd deterministically per camera — '<camera_id>_zone_<n>' — so ids are
    stable and unambiguous instead of random. This ONLY persists locally; the
    single consolidated cloud upload happens once, on /finalize (wizard Continue)
    — so per-camera saves never spawn multiple cloud files."""
    out: list[Zone] = []
    for i, z in enumerate(zones, 1):
        if z.camera_id != camera_id:
            raise HTTPException(400, "zone.camera_id must match path camera_id")
        z.zone_id = f"{camera_id}_zone_{i}"
        out.append(z)
    zone_config.replace_for_camera(camera_id, out)
    return {"status": "ok", "count": len(out)}


@router.delete("/{zone_id}")
def delete_zone(zone_id: str):
    if not zone_config.delete(zone_id):
        raise HTTPException(404, "zone not found")
    return {"status": "deleted", "zone_id": zone_id}


def _zones_by_camera() -> dict:
    """All saved zones grouped by camera_id — {'<camera_id>': [zone, ...], …}:
    the ONE consolidated shape uploaded as zones.json (a dictionary per
    camera), so the cloud holds exactly one zones file per patient."""
    grouped: dict[str, list] = {}
    for z in zone_config.get_all():
        grouped.setdefault(z.get("camera_id", ""), []).append(z)
    return grouped


@router.post("/finalize")
def finalize_zones():
    """Upload the ONE consolidated zones file (all cameras, grouped per camera)
    to the app server as zones.json — fileCategory ZONING. Called
    exactly once, when the wizard leaves the zoning step (Continue), so per-camera
    saves stay local and only a single zones file is ever written to the cloud."""
    from config.account_config import signed_in
    from integration.ceravis_api import (CeravisApiError, is_configured,
                                          delete_patient_zoning_file,
                                          upload_embedding_file)
    grouped = _zones_by_camera()
    summary = {"cameras": len(grouped),
               "zones": sum(len(v) for v in grouped.values())}
    if not is_configured() or not signed_in():
        return {"uploaded": False,
                "reason": "app server not configured / account not verified",
                **summary}
    # This file replaces the whole zones set — S3 objects can't be edited in
    # place, so delete the patient's existing cloud zones file FIRST, then write
    # the fresh one. Best-effort: a delete hiccup must not block the new upload
    # (a 404 = nothing stored yet is already a success inside the call).
    replaced = None
    try:
        delete_patient_zoning_file()
        replaced = True
    except CeravisApiError as exc:
        logger.warning("zones finalize: prior cloud file delete failed: %s", exc)
        replaced = False
    data = json.dumps(grouped, indent=2).encode("utf-8")
    try:
        upload_embedding_file("ZONING", "zones.json", data)
    except CeravisApiError as exc:
        logger.warning("zones finalize upload failed: %s", exc)
        return {"uploaded": False, "reason": str(exc),
                "prior_deleted": replaced, **summary}
    return {"uploaded": True, "file": "zones.json",
            "prior_deleted": replaced, **summary}
