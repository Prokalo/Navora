"""SPEC-003.2 M4: cancellation and deadlines reach the adapter and settle the dispatch (PC08, O-35, A-5).

Fake non-mock adapters on the real agent graph: what the adapter is told, what it is charged, and that no
dispatch is ever left unsettled.
"""

import threading

import pytest
from helpers import initialize_root  # noqa: F401  (rig fixture dependencies)
from test_agent_graph import final
from test_int_agent_retry import Rig
from test_mr_dispatch import (
    Provider,
    live,
    reservations,
    rig_run,
    settlements,
    tokens,
    totals,
)

from navora.contracts.execution import BudgetKind
from navora.contracts.model import ChargeBasis, DispatchOutcome, Usage
from navora.contracts.state import ErrorCategory, Status
from navora.graph.models import DeadlineExceeded, ProviderCancelled
from navora.policy import Policy
from navora.tools.contracts import TransientFailure


@pytest.fixture
def rig(ledger, run_id, intake, tmp_path):
    return Rig(ledger, run_id, intake, tmp_path)


def timed(*, hard, model=None, **kw) -> Policy:
    """A live policy whose invocation allows `hard` seconds and whose model call allows `model`."""
    data = live(hard=hard, inactivity=hard, **kw).model_dump()
    if model is not None:
        data["tools"]["timeouts"]["model_inference"] = {
            "inactivity_seconds": model,
            "absolute_seconds": model,
        }
    return Policy.model_validate(data)


class Probe(Provider):
    """Remembers the token and the seconds each call was given."""

    def __init__(self, *script, on_call=None):
        super().__init__(*script, on_call=on_call)
        self.given = []

    def complete(self, request, *, cancel, seconds):
        self.given.append((cancel, seconds))
        return super().complete(request)


class Cooperative(Provider):
    """Cancels the run once the request is out, then waits on its token like a well-behaved adapter."""

    def __init__(self, rig, *, claims_unbilled=False):
        super().__init__(final())
        self.rig, self.claims_unbilled = rig, claims_unbilled

    def complete(self, request, *, cancel, seconds):
        self.requests.append(request)
        self.rig.cancel()
        assert cancel.wait(5)
        raise ProviderCancelled("stopped", unbilled=self.claims_unbilled)


class Ignoring(Provider):
    """Passes the deadline while the call is open, then ignores its token and its seconds."""

    def __init__(self, rig, *, returns_after=None):
        super().__init__(final())
        self.rig, self.returns_after = rig, returns_after
        self.gate, self.returned = threading.Event(), threading.Event()

    def complete(self, request, **kw):
        self.requests.append(request)
        self.rig.clock.now += 10_000
        self.gate.wait(5 if self.returns_after is None else self.returns_after)
        self.returned.set()
        return final()


@pytest.mark.parametrize(
    ("hard", "model", "expected"),
    [(100, None, 100), (20, 600, 20), (600, 30, 30)],
    ids=["invocation bounds the call", "invocation is shorter", "call is shorter"],
)
def test_the_adapter_gets_the_time_left_of_its_own_watchdog_never_more_than_the_invocation(
    rig, hard, model, expected
):
    adapter = Probe(final())
    result = rig.run(adapter, timed(hard=hard, model=model))

    assert result.status == Status.COMPLETED
    ((token, seconds),) = adapter.given
    assert seconds == pytest.approx(expected) and not token.cancelled


def test_a_retry_gets_less_time_than_the_first_dispatch(rig):
    adapter = Probe(TransientFailure(), TransientFailure(), final())
    result = rig.run(adapter, timed(hard=100))

    assert result.status == Status.COMPLETED
    first, second, third = (seconds for _, seconds in adapter.given)
    assert first == pytest.approx(100)
    assert rig.clock.sleeps == [2, 4]  # the backoff is time the invocation spent
    assert second == pytest.approx(98) and third == pytest.approx(94)
    tokens_given = [token for token, _ in adapter.given]
    assert len({id(token) for token in tokens_given}) == 3  # one token per dispatch


def test_a_dispatch_with_no_time_left_is_never_reserved_or_sent(rig):
    def runs_out(_):
        rig.clock.now += 1_000  # the invocation's hard deadline passes during the call
        raise TransientFailure

    adapter = Probe(runs_out, final())
    result = rig.run(adapter, timed(hard=100))

    assert (result.error.kind, result.error.code) == (
        ErrorCategory.TRANSIENT_FAILURE,
        "deadline_exhausted",
    )
    assert len(adapter.given) == 1  # the retry was never sent
    assert [r.dispatch for r in reservations(rig)] == [1]  # and never reserved
    assert len(settlements(rig)) == 1
    assert rig.ledger.unsettled_dispatches(rig.run_id, rig.operation) == ()
    assert totals(rig).task_tokens == tokens(reservations(rig)[0].worst_case)


def test_a_cancel_while_the_adapter_waits_stops_the_invocation_and_keeps_the_reservation(
    rig,
):
    adapter = Cooperative(rig)
    result = rig_run(rig, adapter, live())

    assert (result.status, result.error.kind, result.error.code) == (
        Status.FAILED,
        ErrorCategory.INTERRUPTED,
        "cancelled",
    )
    assert len(adapter.requests) == 1
    (settled,), (reserved,) = settlements(rig), reservations(rig)
    assert (settled.outcome, settled.basis) == (
        DispatchOutcome.CANCELLED,
        ChargeBasis.RESERVED,
    )
    assert settled.usage == reserved.worst_case
    assert totals(rig).task_tokens == tokens(reserved.worst_case) > 0
    assert rig.ledger.unsettled_dispatches(rig.run_id, rig.operation) == ()
    assert rig.events("model.responded") == []
    assert rig.used(BudgetKind.RUNTIME, rig.operation) == 0  # a cancel is not retried


def test_a_cancel_that_ended_a_call_in_flight_is_charged_even_if_the_adapter_claims_it_unbilled(
    rig,
):
    # The supervisor decided first and the adapter's own report is dropped: the safe charge wins.
    adapter = Cooperative(rig, claims_unbilled=True)
    rig_run(rig, adapter, live())

    (settled,) = settlements(rig)
    assert (settled.outcome, settled.basis) == (
        DispatchOutcome.CANCELLED,
        ChargeBasis.RESERVED,
    )


@pytest.mark.parametrize(
    ("unbilled", "basis"),
    [(True, ChargeBasis.UNBILLED), (False, ChargeBasis.RESERVED)],
    ids=["before sending", "after sending"],
)
def test_a_cancel_the_adapter_reports_is_unbilled_only_when_it_says_so(
    rig, unbilled, basis
):
    adapter = Provider(ProviderCancelled("stopped", unbilled=unbilled), final())
    result = rig.run(adapter, live())

    assert (result.error.kind, result.error.code) == (
        ErrorCategory.INTERRUPTED,
        "cancelled",
    )
    assert len(adapter.requests) == 1  # a cancel is never retried
    (settled,) = settlements(rig)
    assert (settled.outcome, settled.basis) == (DispatchOutcome.CANCELLED, basis)
    assert (settled.usage == Usage()) is unbilled
    assert rig.used(BudgetKind.RUNTIME, rig.operation) == 0


def test_a_deadline_the_adapter_honours_is_charged_and_retried_under_a_new_reservation(
    rig,
):
    adapter = Probe(DeadlineExceeded("late"), final())
    result = rig.run(adapter, timed(hard=100))

    assert result.status == Status.COMPLETED and len(adapter.given) == 2
    first, second = settlements(rig)
    assert (first.outcome, first.basis) == (
        DispatchOutcome.TIMED_OUT,
        ChargeBasis.RESERVED,
    )
    assert first.usage == reservations(rig)[0].worst_case
    assert second.outcome == DispatchOutcome.RESPONDED
    assert [r.dispatch for r in reservations(rig)] == [1, 2]
    assert [e.key.rsplit(":", 1)[1] for e in rig.events("model.reserved")] == ["1", "2"]
    assert rig.used(BudgetKind.RUNTIME, rig.operation) == 1  # it passed the retry gate
    assert len(rig.events("retry.decided")) == 1
    assert adapter.given[1][1] < adapter.given[0][1]
    assert totals(rig).task_tokens == tokens(first.usage) + 15


def test_every_deadline_failure_exhausts_the_retries_with_every_dispatch_charged(rig):
    adapter = Provider(DeadlineExceeded("late"))
    result = rig.run(adapter, live(runtime=2))

    assert result.error.code == "retries_exhausted" and len(adapter.requests) == 3
    assert [s.outcome for s in settlements(rig)] == [DispatchOutcome.TIMED_OUT] * 3
    assert totals(rig).task_tokens == sum(
        tokens(r.worst_case) for r in reservations(rig)
    )
    assert rig.ledger.unsettled_dispatches(rig.run_id, rig.operation) == ()


def test_an_adapter_that_ignores_the_deadline_is_stopped_and_charged_once_at_the_reservation(
    rig,
):
    adapter = Ignoring(rig, returns_after=0.01)  # lets go just after being told to stop
    result = rig_run(rig, adapter, live(hard=100, inactivity=100))

    assert result.error.code == "deadline_exhausted"
    assert len(adapter.requests) == 1 and adapter.returned.wait(2)
    (settled,) = settlements(rig)
    assert (settled.outcome, settled.basis) == (
        DispatchOutcome.TIMED_OUT,
        ChargeBasis.RESERVED,
    )
    assert settled.usage == reservations(rig)[0].worst_case
    assert rig.events("model.responded") == []  # its late reply is dropped
    assert rig.ledger.unsettled_dispatches(rig.run_id, rig.operation) == ()
    assert totals(rig).task_tokens == tokens(settled.usage)


def test_an_adapter_that_cannot_be_stopped_is_quarantined_and_its_late_reply_is_never_charged(
    rig,
):
    adapter = Ignoring(rig)
    result = rig_run(rig, adapter, live(hard=100, inactivity=100))

    assert (result.error.kind, result.error.code) == (
        ErrorCategory.INTERRUPTED,
        "quarantined",
    )
    (settled,) = settlements(rig)
    assert (settled.outcome, settled.basis) == (
        DispatchOutcome.FAILED,
        ChargeBasis.RESERVED,
    )
    assert rig.ledger.unsettled_dispatches(rig.run_id, rig.operation) == ()
    before = [(e.type, e.key) for e in rig.ledger.events(rig.run_id)]
    charged = totals(rig)

    adapter.gate.set()  # the abandoned worker finally answers
    assert adapter.returned.wait(2)

    assert [(e.type, e.key) for e in rig.ledger.events(rig.run_id)] == before
    assert totals(rig) == charged and len(settlements(rig)) == 1
    assert len(adapter.requests) == 1 and rig.events("model.responded") == []


def test_a_cancel_while_waiting_out_a_retry_backoff_leaves_no_dispatch_unsettled(rig):
    def cancels_during_the_wait(seconds):
        rig.cancel()
        rig.clock.sleep(seconds)

    adapter = Provider(TransientFailure(), final())
    result = rig.run(adapter, live(), sleep=cancels_during_the_wait)

    assert (result.error.kind, result.error.code) == (
        ErrorCategory.INTERRUPTED,
        "cancelled",
    )
    assert len(adapter.requests) == 1  # the next dispatch never started
    assert [r.dispatch for r in reservations(rig)] == [1]
    (settled,) = settlements(rig)
    assert settled.outcome == DispatchOutcome.TRANSIENT
    assert rig.ledger.unsettled_dispatches(rig.run_id, rig.operation) == ()


def test_a_deadline_that_passes_during_a_retry_backoff_leaves_no_dispatch_unsettled(
    rig,
):
    def sleeps_past_the_deadline(seconds):
        rig.clock.sleep(seconds + 1_000)

    adapter = Provider(TransientFailure(), final())
    result = rig.run(
        adapter, live(hard=100, inactivity=100), sleep=sleeps_past_the_deadline
    )

    assert result.error.code == "deadline_exhausted"
    assert len(adapter.requests) == 1
    assert [r.dispatch for r in reservations(rig)] == [1]
    assert [s.outcome for s in settlements(rig)] == [DispatchOutcome.TRANSIENT]
    assert rig.ledger.unsettled_dispatches(rig.run_id, rig.operation) == ()
