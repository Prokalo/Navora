"""The wall clock the ledger and runtime default to."""

import threading
from datetime import UTC, datetime, timedelta

# NTP and VM clock sync step back by milliseconds; the timers treat any step as tampering.
SLEW = timedelta(seconds=1)
_lock = threading.Lock()
_latest = datetime.min.replace(tzinfo=UTC)


def utc_now() -> datetime:
    """Wall time that holds still through a small backward step.

    It never reads earlier than the host, so no approval or deadline lasts longer.
    A larger jump is reported as it is, and the timers still fail closed on it.
    """
    # shortcut: the high-water mark is per process; a step between a crash and its
    # restart still holds the run. Persist it if that is ever seen.
    global _latest
    with _lock:
        now = datetime.now(UTC)
        if now >= _latest or _latest - now > SLEW:
            _latest = now
        return _latest
