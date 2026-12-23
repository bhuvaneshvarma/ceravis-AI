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


def _choice(value: str | None) -> bool | None:
    v = (value or "").strip().lower()
    return True if v == "true" else False if v == "false" else None


@router.get("/roles")
def zone_name_roles(name: list[str] = Query(default=[]),
                    ignored: list[str] = Query(default=[])):
    return {"zones": [zone_roles.describe(n, _choice(ignored[i] if i < len(ignored) else None))
                      for i, n in enumerate(name[:64])],
            "roles": zone_roles.legend()}


@router.post("")
def create_zone(zone: Zone):
    zone_config.add(zone)
    return {"status": "created", "zone_id": zone.zone_id}


@router.put("/camera/{camera_id}")
def replace_zones(camera_id: str, zones: list[Zone]):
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
    grouped: dict[str, list] = {}
    for z in zone_config.get_all():
        grouped.setdefault(z.get("camera_id", ""), []).append(z)
    return grouped


@router.post("/finalize")
def finalize_zones():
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
