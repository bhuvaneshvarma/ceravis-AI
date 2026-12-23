import io
import pathlib
import re
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "edge"))

from common import clock                      # noqa: E402


ROOT = pathlib.Path(__file__).resolve().parents[1]
SKIP_DIRS = {"__pycache__", ".git", "node_modules", "static"}

CLOCK_IMPL = "edge/common/clock.py"
SELF = "tests/test_time_unified.py"

UTC_EXEMPT = {"edge/onvif/soap.py"}

DEADLINE_EXEMPT = {"edge/integration/outbox_sender.py",
                   "edge/talkback/guard.py",
                   "edge/integration/ceravis_api.py",
                   "tests/test_signed_calls.py"}

RX_UTCNOW = re.compile(r"\bdatetime\.utcnow\s*\(")
RX_NOW_UTC = re.compile(r"datetime\.now\(\s*timezone\.utc\s*\)")
RX_NOW_NAIVE = re.compile(r"datetime\.now\(\s*\)")
RX_WALL_DEADLINE = re.compile(r"\btime\.time\s*\(\s*\)\s*[+<>]")

failures: list[str] = []


def check(label: str, ok: bool, detail: str = "") -> None:
    print(f"  {'ok  ' if ok else 'FAIL'}  {label}{('  — ' + detail) if detail else ''}")
    if not ok:
        failures.append(label)


def sources():
    for p in sorted(ROOT.rglob("*.py")):
        if any(s in p.parts for s in SKIP_DIRS):
            continue
        rel = p.relative_to(ROOT).as_posix()
        if rel in (CLOCK_IMPL, SELF):
            continue
        for n, line in enumerate(
                io.open(p, encoding="utf-8", errors="replace").read().splitlines(), 1):
            if line.strip().startswith("#"):
                continue
            yield rel, n, line


print("\n1. nobody calls datetime.utcnow() (naive, and deprecated in 3.12)")
hits = [f"{r}:{n}" for r, n, l in sources() if RX_UTCNOW.search(l)]
check("no datetime.utcnow() anywhere", not hits, ", ".join(hits[:5]))


print("\n2. UTC 'now' only where a wire protocol demands it")
hits = [f"{r}:{n}" for r, n, l in sources()
        if RX_NOW_UTC.search(l) and r not in UTC_EXEMPT]
check("datetime.now(timezone.utc) only in the exempt file",
      not hits, ", ".join(hits[:5]))
soap = ROOT / "edge/onvif/soap.py"
check("the exemption is DOCUMENTED where it lives",
      "WS-Security" in io.open(soap, encoding="utf-8").read())


print("\n3. no naive local 'now' (an offset-less timestamp is unorderable)")
hits = [f"{r}:{n}" for r, n, l in sources() if RX_NOW_NAIVE.search(l)]
check("no bare datetime.now()", not hits, ", ".join(hits[:5]))


print("\n4. durations use a monotonic clock, not wall time")
hits = [f"{r}:{n}" for r, n, l in sources()
        if RX_WALL_DEADLINE.search(l) and r not in DEADLINE_EXEMPT]
check("no wall-clock deadline arithmetic", not hits, ", ".join(hits[:6]))


print("\n5. the clock itself behaves")
now = clock.now()
check("clock.now() is timezone-AWARE", now.tzinfo is not None, str(now.tzinfo))
check("clock.now_iso() carries an offset",
      bool(re.search(r"[+-]\d{2}:\d{2}$|Z$", clock.now_iso())), clock.now_iso())
check("clock.local_tz() resolves", clock.local_tz() is not None)
from datetime import datetime, timezone      # noqa: E402
drift = abs((now - datetime.now(timezone.utc)).total_seconds())
check("aware arithmetic vs a UTC stamp is offset-free", drift < 2.0,
      f"{drift:.3f}s apart")


print("\n6. the modules that stamp user-visible time are on the clock")
for rel, marker in [
        ("edge/integration/call_log.py", "clock.now_iso()"),
        ("edge/events/event_enricher.py", "clock.now()"),
        ("edge/alerts/cloud_alert_publisher.py", "clock.now()"),
]:
    src = io.open(ROOT / rel, encoding="utf-8").read()
    check(f"{rel.split('/')[-1]} stamps via clock", marker in src)


if failures:
    print(f"\n{len(failures)} FAILED: " + "; ".join(failures))
    sys.exit(1)
print("\nAll time-unification checks passed.")
