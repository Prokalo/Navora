"""The wall clock the ledger and runtime default to."""

import re
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime, timedelta
from functools import cache
from pathlib import Path
from time import monotonic
from uuid import UUID

# NTP and VM clock sync step back by milliseconds; the timers treat any step as tampering.
SLEW = timedelta(seconds=1)
# A lead over the host is given back at 500 ppm, so drift does not add up to SLEW
# unless the host clock runs more than 500 ppm slow.
BLEED = 0.0005
_lock = threading.Lock()
_latest, _anchor = datetime.min.replace(tzinfo=UTC), 0.0


@cache
def boot_session() -> str:
    if sys.platform == "darwin":
        result = subprocess.run(
            ["/usr/sbin/ioreg", "-r", "-l", "-d", "1", "-c", "IOPMrootDomain"],
            capture_output=True,
            text=True,
            check=True,
            timeout=5,
        )
        match = re.search(r'"BootSessionUUID" = "([0-9a-fA-F-]+)"', result.stdout)
        if match is None:
            raise ValueError("Boot session UUID unavailable")
        return str(UUID(match[1]))
    return str(UUID(Path("/proc/sys/kernel/random/boot_id").read_text().strip()))


def elapsed_ns() -> int:
    """A system-wide monotonic counter that includes suspend time."""
    clock_id = (
        time.CLOCK_MONOTONIC_RAW if sys.platform == "darwin" else time.CLOCK_BOOTTIME
    )
    return time.clock_gettime_ns(clock_id)


def wall_now() -> datetime:
    return datetime.now(UTC)


def utc_now() -> datetime:
    """Wall time that does not go back, or stand still, through a small backward step.

    It never reads earlier than the host, and time keeps passing at the monotonic rate
    (less BLEED) until the host catches up, so a step does not postpone an expiry.
    A step over SLEW is reported as it is, and the timers still fail closed on it.
    """
    # The ledger uses its persisted anchor for comparisons across processes.
    global _latest, _anchor
    with _lock:
        now, tick = datetime.now(UTC), monotonic()
        floor = _latest + timedelta(seconds=(tick - _anchor) * (1 - BLEED))
        if now >= floor or floor - now > SLEW:
            _latest, _anchor = now, tick
            return now
        return floor
