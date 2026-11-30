"""
The board monitor's once-a-minute load line (monitoring/system_monitor.py).

  1. A JetPack 6 tegrastats line is read: RAM, every core, GPU, temperatures,
     board power.
  2. One journal line every SYSTEM_LOAD_LOG_SECS — never between — with the
     load and each AI pipeline's inferences a second COUNTED over that span
     (an idle pipeline reads 0/s, not its last burst's rate).
  3. SYSTEM_LOAD_LOG_SECS=0 writes no load line.

    python tests/test_system_monitor.py
"""
from __future__ import annotations

import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "edge"))

from config.settings import settings                        # noqa: E402
from monitoring import system_monitor                        # noqa: E402
from monitoring.pipeline_metrics import MetricsRegistry      # noqa: E402
from monitoring.system_monitor import SystemMonitor          # noqa: E402

failures: list[str] = []


def check(label: str, ok: bool, detail: str = "") -> None:
    print(f"  {'ok  ' if ok else 'FAIL'}  {label}{('  — ' + detail) if detail else ''}")
    if not ok:
        failures.append(label)


class Clock:
    now = 1000.0

    @classmethod
    def monotonic(cls) -> float:
        return cls.now

    @staticmethod
    def time() -> float:
        return 0.0


class Lines(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.lines: list[str] = []

    def emit(self, record) -> None:
        if record.getMessage().startswith("load:"):
            self.lines.append(record.getMessage())


LINE = ("11-30-2026 01:00:00 RAM 2510/7620MB (lfb 4x4MB) SWAP 0/3810MB (cached 0MB) "
        "CPU [34%@1510,25%@1510,61%@1510,30%@1510,20%@1510,28%@1510] GR3D_FREQ 52% "
        "cpu@56.1C soc2@54.6C gpu@55.9C tj@57.4C VDD_IN 9600mW/9500mW")

real_time = system_monitor.time
system_monitor.time = Clock
lines = Lines()
logging.getLogger("monitoring").addHandler(lines)
logging.getLogger("monitoring").setLevel(logging.INFO)
settings.system_load_log_secs = 60.0

NET = {"eth0": (0, 0), "wlan0": (0, 0)}
system_monitor._net_counters = lambda: dict(NET)

print("\n1. a JetPack 6 tegrastats line")
metrics = MetricsRegistry()
mon = SystemMonitor(metrics)
mon._parse(LINE)
s = mon.snapshot()
check("RAM, cores, GPU, temperature and power are read",
      s.get("ram_used_mb") == 2510 and s.get("ram_total_mb") == 7620
      and len(s.get("cpu_pct_per_core", [])) == 6 and s.get("gpu_pct") == 52
      and s.get("junction_temp_c") == 57.4 and s.get("power_in_w") == 9.6, str(s))

print("\n2. one load line a minute, the AI counted over it")
check("the first reading writes the first line", len(lines.lines) == 1, str(lines.lines))
det, pose = metrics.get_or_create("detection"), metrics.get_or_create("pose")
for _ in range(600):
    det.record(0.05)
for _ in range(300):
    pose.record(0.06)
NET = {"eth0": (15_000_000, 1_500_000), "wlan0": (60_000_000, 0)}   # a minute of traffic
Clock.now += 30.0
mon._parse(LINE)
check("nothing between two lines", len(lines.lines) == 1)
Clock.now += 30.0
mon._parse(LINE)
last = lines.lines[-1] if lines.lines else ""
check("a minute on: one more line", len(lines.lines) == 2, last)
check("...with the load", "cpu=33.0% (busiest core 61.0%) gpu=52% ram=2510/7620MB temp=57C "
      "power=9.6W" in last, last)
check("...the network per interface, in / out Mbit/s",
      "net(in/out Mbit/s) eth0=2.0/0.2 wlan0=8.0/0.0" in last, last)
check("...and each pipeline's rate over the minute",
      "detection=10.0/s" in last and "pose=5.0/s" in last, last)
Clock.now += 60.0
mon._parse(LINE)
check("an idle minute reads 0/s, not the last burst's rate",
      "detection=0.0/s" in lines.lines[-1] and "pose=0.0/s" in lines.lines[-1], lines.lines[-1])

print("\n3. switched off")
settings.system_load_log_secs = 0.0
n = len(lines.lines)
Clock.now += 120.0
mon._parse(LINE)
check("SYSTEM_LOAD_LOG_SECS=0 writes no load line", len(lines.lines) == n)

system_monitor.time = real_time
if failures:
    print(f"\n{len(failures)} FAILED: " + "; ".join(failures))
    sys.exit(1)
print("\nAll system-monitor checks passed.")
