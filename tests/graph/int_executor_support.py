"""Shared setup for the executor retry tests: a fake clock that sleeping advances, tuned policies."""

from tool_harness import policy

from navora.contracts.budgets import counter_key
from navora.contracts.execution import BudgetKind
from navora.policy import Policy


class Clock:
    """Monotonic time that only moves when a test says so; sleeping moves it by that long."""

    def __init__(self, start: float = 0.0):
        self.now, self.sleeps = start, []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def tuned(
    *,
    retries=3,
    hard=120,
    soft=None,
    inactivity=30,
    initial=None,
    jitter=None,
    grace=None,
) -> Policy:
    data = policy(runtime_retries=retries).model_dump()
    timeout = {"inactivity_seconds": inactivity, "absolute_seconds": hard}
    if soft is not None:
        timeout["soft_seconds"] = soft
    data["tools"]["timeouts"]["read_only"] = timeout
    if grace is not None:  # a real wait: keep it short
        data["factory"]["execution_control"] = {"cancellation_grace_seconds": grace}
    backoff = data["factory"].setdefault("retry_backoff", {})
    if initial is not None:
        backoff["initial_delay_seconds"] = initial
    if jitter is not None:
        backoff["jitter_ratio"] = jitter
    return Policy.model_validate(data)


def world(rig, tool, *, clock=None, policy_=None, **options):
    """An engine whose time, sleep and jitter are all injected (factor 1.0 unless told otherwise)."""
    clock = clock or Clock()
    options.setdefault("randomness", lambda: 0.5)
    options.setdefault("sleep", clock.sleep)
    engine = rig.engine(tool, policy_=policy_ or tuned(), monotonic=clock, **options)
    return engine, clock


def spent(ledger, run_id, operation_id) -> int:
    return ledger.state(run_id).retry_counters.get(
        counter_key(BudgetKind.RUNTIME, operation_id), 0
    )
