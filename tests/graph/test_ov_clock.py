"""SPEC-002.10 OV17: a few milliseconds of backward wall clock must not hold a run."""

from datetime import UTC, datetime, timedelta

from factory import Factory

from navora import clock
from navora.contracts.state import Status


def wall(monkeypatch, *offsets):
    """The host clock reads this many seconds from a fixed instant, in turn."""
    start, pending = datetime.now(UTC), list(offsets)
    monkeypatch.setattr(clock, "_latest", start)

    class Host(datetime):
        @classmethod
        def now(cls, tz=None):
            return start + timedelta(seconds=pending.pop(0))

    monkeypatch.setattr(clock, "datetime", Host)
    return start


def test_a_small_backward_step_reads_as_no_time_passing(monkeypatch):
    start = wall(monkeypatch, 10, 9.95, 10.5)
    readings = [(clock.utc_now() - start).total_seconds() for _ in range(3)]
    assert readings == [10, 10, 10.5]


def test_a_large_backward_jump_is_reported_so_timers_fail_closed(monkeypatch):
    start = wall(monkeypatch, 20, 5, 4.99)
    readings = [(clock.utc_now() - start).total_seconds() for _ in range(3)]
    assert readings == [20, 5, 5]


def test_a_jittering_host_clock_does_not_hold_a_healthy_run(tmp_path, monkeypatch):
    real, reads = datetime, [0]

    class Jittery(datetime):
        @classmethod
        def now(cls, tz=None):
            reads[0] += 1
            return real.now(tz) - timedelta(milliseconds=50 * (reads[0] % 2))

    monkeypatch.setattr(clock, "datetime", Jittery)
    factory = Factory(tmp_path)
    done = factory.finish(factory.start())
    assert reads[0] and done.status == Status.COMPLETED
