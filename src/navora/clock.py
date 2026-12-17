"""The wall clock the ledger and runtime default to."""

import threading
from datetime import UTC, datetime, timedelta
from time import monotonic

# NTP and VM clock sync step back by milliseconds; the timers treat any step as tampering.
SLEW = timedelta(seconds=1)
# A lead over the host is given back at 500 ppm, so drift does not add up to SLEW
# unless the host clock runs more than 500 ppm slow.
BLEED = 0.0005
_lock = threading.Lock()
_latest, _anchor = datetime.min.replace(tzinfo=UTC), 0.0


def utc_now() -> datetime:
    """Wall time that does not go back, or stand still, through a small backward step.

    It never reads earlier than the host, and time keeps passing at the monotonic rate
    (less BLEED) until the host catches up, so a step does not postpone an expiry.
    A step over SLEW is reported as it is, and the timers still fail closed on it.
    """
    # shortcut: the lead is per process. A stamp written while ahead (at most SLEW) lasts
    # that much longer when another or restarted process compares it with the raw host,
    # and a restart inside that lead holds the run. Persist the mark if that matters.
    global _latest, _anchor
    with _lock:
        now, tick = datetime.now(UTC), monotonic()
        floor = _latest + timedelta(seconds=(tick - _anchor) * (1 - BLEED))
        if now >= floor or floor - now > SLEW:
            _latest, _anchor = now, tick
            return now
        return floor
