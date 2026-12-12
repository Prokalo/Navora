"""SPEC-002.7 RP01-RP12 (RV07, backoff half of RV08): deterministic runtime-retry backoff."""

import random
import threading
from datetime import UTC, datetime

import pytest

from navora.backoff import (
    BackoffDecision,
    delay_for,
    nominal_delay,
    parse_retry_after,
    schedule,
    wait,
)
from navora.contracts.execution import Route
from navora.policy import Policy, RetryBackoff

DEFAULTS = Policy().factory.retry_backoff
NOMINAL, LOW, HIGH = 0.5, 0.0, 1.0  # draws that give factor 1, 1 - ratio, 1 + ratio
NOW = datetime(2026, 1, 1, tzinfo=UTC)


def test_rv07_defaults_are_the_approved_2_4_8_with_twenty_percent_jitter():
    assert (
        DEFAULTS.initial_delay_seconds,
        DEFAULTS.multiplier,
        DEFAULTS.jitter_ratio,
        DEFAULTS.respect_retry_after,
    ) == (2, 2, 0.20, True)
    assert [nominal_delay(DEFAULTS, n) for n in (1, 2, 3)] == [2, 4, 8]


@pytest.mark.parametrize(
    ("ordinal", "low", "nominal", "high"),
    [(1, 1.6, 2, 2.4), (2, 3.2, 4, 4.8), (3, 6.4, 8, 9.6)],
)
def test_rv07_jitter_extremes_and_nominal(ordinal, low, nominal, high):
    delays = [
        schedule(DEFAULTS, ordinal, randomness=lambda draw=draw: draw).selected_delay
        for draw in (LOW, NOMINAL, HIGH)
    ]
    assert delays == pytest.approx([low, nominal, high])


def test_rv07_a_seeded_random_stays_inside_the_bounds_and_is_reproducible():
    delays = [
        schedule(DEFAULTS, 2, randomness=random.Random(seed)).selected_delay
        for seed in range(50)
    ]
    assert all(3.2 <= delay <= 4.8 for delay in delays) and len(set(delays)) > 1
    assert delays == [
        schedule(DEFAULTS, 2, randomness=random.Random(seed)).selected_delay
        for seed in range(50)
    ]


@pytest.mark.parametrize("draw", [-0.01, 1.01, float("nan")])
def test_rv07_a_broken_random_source_fails_closed(draw):
    with pytest.raises(ValueError, match="Randomness"):
        schedule(DEFAULTS, 1, randomness=lambda: draw)


def test_rv07_ordinals_are_one_based():
    with pytest.raises(ValueError, match="one-based"):
        schedule(DEFAULTS, 0, randomness=lambda: NOMINAL)


def test_rv07_configuration_variants_change_the_schedule():
    slow = RetryBackoff(initial_delay_seconds=1.5, multiplier=3, jitter_ratio=0.5)
    assert [
        schedule(slow, n, randomness=lambda: HIGH).selected_delay for n in (1, 2, 3)
    ] == pytest.approx([2.25, 6.75, 20.25])
    flat = RetryBackoff(multiplier=1, jitter_ratio=0)
    assert [
        schedule(flat, n, randomness=lambda: LOW).selected_delay for n in (1, 2, 3)
    ] == [2, 2, 2]


def test_rv07_a_valid_retry_after_is_a_minimum_wait():
    longer = schedule(DEFAULTS, 1, randomness=lambda: HIGH, retry_after=10)
    assert longer.selected_delay == 10 and longer.retry_after_honored
    shorter = schedule(DEFAULTS, 1, randomness=lambda: HIGH, retry_after=1)
    assert shorter.selected_delay == pytest.approx(2.4) and shorter.retry_after_honored
    equal = schedule(DEFAULTS, 1, randomness=lambda: NOMINAL, retry_after=2)
    assert equal.selected_delay == 2 and equal.allowed


@pytest.mark.parametrize(
    "bad", [None, -1, float("nan"), float("inf"), True, "5"]  # a str is not seconds
)
def test_rv07_an_invalid_retry_after_is_ignored_not_an_error(bad):
    decision = schedule(DEFAULTS, 1, randomness=lambda: NOMINAL, retry_after=bad)
    assert decision.selected_delay == 2 and not decision.retry_after_honored
    assert decision.allowed


def test_rv07_retry_after_is_ignored_when_the_policy_does_not_respect_it():
    policy = RetryBackoff(respect_retry_after=False)
    decision = schedule(policy, 1, randomness=lambda: NOMINAL, retry_after=60)
    assert decision.selected_delay == 2 and not decision.retry_after_honored


def test_rv07_a_retry_after_that_does_not_fit_is_denied_not_truncated():
    decision = schedule(
        DEFAULTS, 1, randomness=lambda: NOMINAL, retry_after=30, remaining_seconds=10
    )
    assert not decision.allowed and decision.reason == "delay_exceeds_deadline"
    assert decision.selected_delay == 30 and decision.retry_after_honored


def test_rv07_the_delay_must_leave_time_to_run():
    inside = schedule(DEFAULTS, 1, randomness=lambda: NOMINAL, remaining_seconds=2.001)
    exact = schedule(DEFAULTS, 1, randomness=lambda: NOMINAL, remaining_seconds=2)
    assert inside.allowed and not exact.allowed
    assert exact.reason == "delay_exceeds_deadline"


@pytest.mark.parametrize("remaining", [0, -5])
def test_rv08_an_exhausted_deadline_denies_even_the_first_retry(remaining):
    decision = schedule(
        DEFAULTS, 1, randomness=lambda: NOMINAL, remaining_seconds=remaining
    )
    assert not decision.allowed and decision.reason == "deadline_exhausted"


def test_rv08_no_governing_deadline_never_denies():
    assert schedule(DEFAULTS, 3, randomness=lambda: HIGH).allowed


def test_rv07_replay_keeps_the_recorded_delay_and_does_not_redraw():
    recorded = schedule(DEFAULTS, 2, randomness=lambda: HIGH, retry_after=4.5)

    def forbidden():
        raise AssertionError("replay must not draw randomness")

    again = schedule(
        DEFAULTS, 2, randomness=forbidden, retry_after=99, recorded=recorded
    )
    assert again == recorded
    restored = BackoffDecision.model_validate_json(recorded.model_dump_json())
    assert schedule(DEFAULTS, 2, randomness=forbidden, recorded=restored) == recorded


def test_rv08_replay_is_rechecked_against_the_deadline_that_governs_now():
    recorded = schedule(DEFAULTS, 1, randomness=lambda: NOMINAL, remaining_seconds=60)
    late = schedule(
        DEFAULTS,
        1,
        randomness=lambda: NOMINAL,
        remaining_seconds=1,
        recorded=recorded,
    )
    assert not late.allowed and late.selected_delay == recorded.selected_delay


def test_rv07_a_recorded_delay_cannot_be_reused_for_another_retry():
    recorded = schedule(DEFAULTS, 1, randomness=lambda: NOMINAL)
    with pytest.raises(ValueError, match="different retry"):
        schedule(DEFAULTS, 2, randomness=lambda: NOMINAL, recorded=recorded)


@pytest.mark.parametrize(
    ("header", "seconds"),
    [
        ("120", 120),
        (" 1.5 ", 1.5),
        ("0", 0),
        (7, 7),
        ("Thu, 01 Jan 2026 00:01:00 GMT", 60),
        ("Wed, 31 Dec 2025 23:59:00 GMT", 0),  # a past date means retry now
    ],
)
def test_rv07_retry_after_parses_seconds_and_http_dates(header, seconds):
    assert parse_retry_after(header, now=NOW) == seconds


@pytest.mark.parametrize(
    "header",
    [
        "-5",
        "nan",
        "inf",
        "1e3",
        "soon",
        "",
        "Thu, 01 Jan 2026 00:01:00",
        None,
        True,
        [],
        -1,
    ],
)
def test_rv07_retry_after_garbage_is_none(header):
    assert parse_retry_after(header, now=NOW) is None


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def test_rv08_an_uninterrupted_wait_reports_the_actual_delay():
    clock, slices = Clock(), []

    def sleep(step):
        slices.append(step)
        clock.sleep(step)

    result = wait(2.0, threading.Event(), sleep=sleep, clock=clock, poll=0.75)
    assert (result.requested, result.actual, result.cancelled) == (2.0, 2.0, False)
    assert slices == [0.75, 0.75, 0.5]  # the last slice is clipped, never overshot


def test_rv08_cancellation_during_backoff_stops_the_wait_so_nothing_dispatches():
    clock, cancel, slices = Clock(), threading.Event(), []

    def sleep(step):
        slices.append(step)
        clock.sleep(step)
        if len(slices) == 2:
            cancel.set()

    result = wait(8.0, cancel, sleep=sleep, clock=clock, poll=0.5)
    assert result.cancelled and result.actual == 1.0 and len(slices) == 2


def test_rv08_a_wait_cancelled_before_it_starts_never_sleeps():
    cancel = threading.Event()
    cancel.set()
    slept = []
    result = wait(8.0, cancel, sleep=slept.append, clock=Clock())
    assert result.cancelled and result.actual == 0 and slept == []
    assert wait(8.0, cancel).cancelled  # the token's own wait path: returns at once


def test_rv08_cancellation_at_the_last_slice_still_forbids_dispatch():
    clock, cancel = Clock(), threading.Event()

    def sleep(step):
        clock.sleep(step)
        cancel.set()

    result = wait(1.0, cancel, sleep=sleep, clock=clock, poll=1.0)
    assert result.actual == 1.0 and result.cancelled


def test_rv08_without_a_sleep_the_tokens_own_wait_is_the_interruptible_sleep():
    clock = Clock()

    class Token:
        def __init__(self):
            self.waits: list[float] = []

        def is_set(self):
            return False

        def wait(self, timeout=None):
            assert timeout is not None
            self.waits.append(timeout)
            clock.sleep(timeout)
            return False

    token = Token()
    result = wait(1.0, token, clock=clock, poll=0.4)
    assert token.waits == pytest.approx([0.4, 0.4, 0.2]) and not result.cancelled


def test_rv07_only_runtime_retries_back_off():
    decision = schedule(DEFAULTS, 1, randomness=lambda: NOMINAL)
    assert delay_for(Route.RUNTIME_RETRY, decision) == 2
    for route in (Route.MODEL_CORRECTION, Route.SPEC_REWORK):
        assert delay_for(route) == 0 == delay_for(route, decision)
    assert {delay_for(route) for route in Route if route != Route.RUNTIME_RETRY} == {0}
    with pytest.raises(ValueError, match="backoff decision"):
        delay_for(Route.RUNTIME_RETRY)
