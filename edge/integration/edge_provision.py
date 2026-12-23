from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import time

logger = logging.getLogger("integration")

_HELPER = "/usr/local/bin/ceravis-apply-edge-id"


def _helper_present() -> bool:
    return os.path.isfile(_HELPER) and os.access(_HELPER, os.X_OK)


def helper_installed() -> bool:
    return bool(shutil.which("sudo")) and _helper_present()


def apply_edge_id_async(edge_id: str) -> None:
    time.sleep(1.5)
    apply_edge_id_verified(edge_id)


def apply_edge_id(edge_id: str) -> bool:
    edge_id = (edge_id or "").strip()
    if not edge_id:
        return False
    if not shutil.which("sudo") or not _helper_present():
        _loud_fail(edge_id,
                   "sudo/helper missing — run 'bash cloud/install_frpc.sh'")
        return False
    try:
        r = subprocess.run(["sudo", "-n", _HELPER, edge_id],
                           capture_output=True, text=True, timeout=30)
        if r.returncode == 0:
            logger.info("frpc updated with edge_id %s: %s", edge_id,
                        (r.stdout or "").strip()[:200])
            return True
        _loud_fail(edge_id, f"helper rc={r.returncode}: "
                   + (r.stderr or r.stdout or "").strip()[:200])
    except (subprocess.SubprocessError, OSError) as exc:
        _loud_fail(edge_id, f"helper error: {exc}")
    return False


def _loud_fail(edge_id: str, why: str) -> None:
    logger.warning("frpc auto-apply FAILED for edge_id %s — %s. Live links stay "
                   "dead until fixed: set locations = [\"/%s\"] in "
                   "/etc/frp/frpc.toml and restart frpc.", edge_id, why, edge_id)
    try:
        from integration import call_log
        call_log.record("event", False,
                        label="Live-link tunnel NOT updated — live links are dead",
                        error=why)
    except Exception:                                 # noqa: BLE001
        pass


_FRPC_CONF = "/etc/frp/frpc.toml"


def tunnel_status(edge_id: str | None = None) -> dict:
    from config.account_config import effective_edge_id
    want = (edge_id or effective_edge_id() or "").strip()
    out = {"edge_id": want or None, "config": _FRPC_CONF,
           "installed": _helper_present(), "readable": False,
           "keyed": False, "connected": None, "reason": None}
    try:
        with open(_FRPC_CONF, encoding="utf-8") as fh:
            conf = fh.read()
    except OSError as exc:
        conf = None
        read_error = exc.__class__.__name__
    out["connected"] = _server_connected(conf)
    if not want:
        out["reason"] = "no edge_id on this device yet (not enrolled with the fleet)"
        return out
    if conf is None:
        out["reason"] = f"cannot read {_FRPC_CONF} ({read_error})"
        return out
    out["readable"] = True
    out["keyed"] = f'"/{want}"' in conf
    out["reason"] = (None if out["keyed"] else
                     f"frpc.toml does not route /{want} — live links are dead "
                     f"until 'sudo {_HELPER} {want}' succeeds")
    return out


def _server_connected(conf: str | None) -> bool | None:
    m = re.search(r"^\s*serverPort\s*=\s*(\d+)", conf or "", re.M)
    port = f"{int(m.group(1)) if m else 7000:04X}"
    rows: list[str] = []
    for table in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            with open(table, encoding="ascii") as fh:
                rows += fh.read().splitlines()[1:]
        except OSError:
            continue
    if not rows:
        return None
    return any(len(f) > 3 and f[2].endswith(":" + port) and f[3] == "01"
               for f in (r.split() for r in rows))


def apply_edge_id_verified(edge_id: str, attempts: int = 3,
                           delay_secs: float = 3.0) -> bool:
    edge_id = (edge_id or "").strip()
    if not edge_id:
        return False
    for attempt in range(1, max(1, attempts) + 1):
        apply_edge_id(edge_id)
        st = tunnel_status(edge_id)
        if st["keyed"] or not st["readable"]:
            if st["keyed"]:
                logger.info("frpc verified: routing /%s (attempt %d)",
                            edge_id, attempt)
            return True
        logger.warning("frpc NOT yet routing /%s (attempt %d/%d) — %s",
                       edge_id, attempt, attempts, st["reason"])
        if attempt < attempts:
            time.sleep(delay_secs)
    _loud_fail(edge_id, f"still not routing /{edge_id} after {attempts} attempts")
    return False


def provisioning_report(edge_id: str | None = None) -> dict:
    from config.settings import settings
    st = tunnel_status(edge_id)
    eid = st["edge_id"]
    return {
        "edge_id": eid,
        "fleet": bool(settings.device_stream_base.strip()),
        "helper_installed": st["installed"],
        "keyed": st["keyed"],
        "reason": st["reason"],
        "install_cmd": "bash cloud/install_frpc.sh",
        "apply_cmd": (f"sudo {_HELPER} {eid}" if eid else None),
    }
