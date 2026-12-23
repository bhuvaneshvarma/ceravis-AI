#!/usr/bin/env python3
import json
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from config.settings import settings          # noqa: E402
from integration import call_log              # noqa: E402
from maintenance import reboot                # noqa: E402


logging.basicConfig(
    level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("scheduled-reboot")


def _outbox():
    try:
        from storage.outbox_store import OutboxStore
        from storage.sqlite_store import SqliteStore
        return OutboxStore(SqliteStore(settings.sqlite_path))
    except Exception:
        log.exception("could not open the outbox — proceeding without the "
                      "safety check rather than skipping the reboot entirely")
        return None


def _explain(decision: dict) -> int:
    verdict = ("WOULD REBOOT" if decision["reboot"]
               else "WOULD REFRESH" if decision.get("refresh") else "WOULD SKIP")
    print(f"\n  scheduled reboot decision: {verdict}")
    print(f"  now (device-local): {decision['now_local']}")
    up = decision["uptime_secs"]
    print(f"  uptime: {up:.0f}s" if up is not None else "  uptime: unknown")
    print(f"  window: {settings.reboot_window_start_hour % 24:02d}:00–"
          f"{(settings.reboot_window_start_hour + 1) % 24:02d}:00 (+grace)")
    print("  gates:")
    for name, ok in decision["gates"].items():
        print(f"    {'PASS' if ok else 'FAIL'}  {name}")
    print(f"  => {decision['reason']}\n")
    print(json.dumps(decision, default=str))
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    explain = "--explain" in argv or "--dry-run" in argv
    force = "--force" in argv

    if not settings.reboot_scheduled_enabled and not force:
        log.info("scheduled reboot is disabled (REBOOT_SCHEDULED_ENABLED=false)")
        if explain:
            return _explain(reboot.scheduled_decision(outbox=_outbox()))
        return 0

    decision = reboot.scheduled_decision(outbox=_outbox())

    if explain:
        return _explain(decision)

    if force:
        block = reboot.safety_block(_outbox())
        if block:
            log.warning("--force: NOT rebooting — %s", block)
            return 0
        log.warning("--force: rebooting NOW (time-of-day gates bypassed)")
        reboot.perform("forced test", "operator (--force)", delay_secs=0.0)
        return 0

    if decision.get("refresh"):
        log.info("all gates clear — refreshing (the weekly reboot is %.1f "
                 "day(s) away)", max(0.0, settings.reboot_interval_days
                                      - (decision["uptime_secs"] or 0.0) / 86400.0))
        from maintenance import refresh
        refresh.perform("scheduled nightly", "systemd timer")
        return 0

    if not decision["reboot"]:
        log.warning("SKIPPING reboot — %s", decision["reason"])
        call_log.record(
            "event", True,
            label=f"INFO · Nightly reboot skipped · {decision['reason']}")
        return 0

    log.info("all gates clear — rebooting")
    reboot.perform("scheduled nightly", "systemd timer", delay_secs=0.0)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        log.exception("scheduled reboot failed")
        sys.exit(1)
