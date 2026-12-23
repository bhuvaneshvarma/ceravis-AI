from __future__ import annotations

import logging
import threading
import time

from events.event_bus import EventBus
from integration import call_log
from rules.fall_rule import FallRule
from rules.location_rule import LocationRule
from rules.person_motion_rule import PersonMotionRule
from rules.posture_rule import PostureRule
from rules.rule_context import RuleContext
from rules.stillness_rule import StillnessRule
from rules.system_rule import SystemRule


logger = logging.getLogger("rules")

_GIVES_WAY = {"person_motion_snapshot"}


class RuleEngine:
    TICK_HZ = 1.0

    def __init__(self, context: RuleContext, bus: EventBus,
                 enricher=None) -> None:
        self._ctx = context
        self._bus = bus
        self._enricher = enricher
        self.stillness = StillnessRule()
        self._rules = [FallRule(), PostureRule(), self.stillness,
                       LocationRule(), PersonMotionRule(), SystemRule()]
        self._running = False
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._thread = threading.Thread(
            target=self._run, daemon=True, name="rule-engine",
        )
        self._thread.start()

    def stop(self) -> None:
        self._running = False

    def join(self, timeout: float | None = None) -> None:
        if self._thread:
            self._thread.join(timeout)

    @staticmethod
    def _merge_same_frame(batch: list) -> list:
        cams = {e.camera_id for e in batch if e.event_type not in _GIVES_WAY}
        if not cams:
            return batch
        return [e for e in batch
                if e.event_type not in _GIVES_WAY or e.camera_id not in cams]

    def _run(self) -> None:
        interval = 1.0 / self.TICK_HZ
        while self._running:
            t0 = time.perf_counter()
            batch = []
            for rule in self._rules:
                try:
                    batch.extend(rule.evaluate(self._ctx))
                except Exception:
                    logger.exception("rule failed: %s", rule.__class__.__name__)

            for event in self._merge_same_frame(batch):
                try:
                    if self._enricher is not None:
                        event = self._enricher.enrich(event, self._ctx)
                    call_log.record(
                        "event", True,
                        label=f"{(event.severity or 'info').upper()} · "
                              f"{event.message or event.event_type}")
                    self._bus.publish(event)
                except Exception:
                    logger.exception("event publish failed: %s",
                                     event.event_type)
            sleep = interval - (time.perf_counter() - t0)
            if sleep > 0:
                time.sleep(sleep)
