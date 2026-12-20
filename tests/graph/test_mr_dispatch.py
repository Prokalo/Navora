"""SPEC-003.2 M3: every dispatch is reserved before it is sent and settled once; unknown usage is never free.

Failure accounting, retries, crash-safe dispatch (A-4) and budgets that follow the task, on the agent graph.
"""

import queue
import threading
from uuid import uuid4

import pytest
from helpers import initialize_root  # noqa: F401  (rig fixture dependencies)
from test_agent_graph import DONE, Script, final, tools
from test_int_agent_retry import Crash, Rig, limits
from test_rx_agent_supervision import GRACE, Hung

from navora.contracts.execution import BudgetKind
from navora.contracts.model import (
    ChargeBasis,
    DispatchOutcome,
    ModelPrice,
    Reservation,
    Settlement,
    Usage,
)
from navora.contracts.state import ErrorCategory, Status
from navora.graph.agent import AgentGraph
from navora.graph.models import (
    DeadlineExceeded,
    InvalidDecision,
    LiveInferenceDisabled,
    ModelResponse,
    ModelTransientFailure,
    ProviderCancelled,
    ProviderFailure,
    ProviderRecord,
)
from navora.policy import Policy
from navora.tools.contracts import ToolRegistry, TransientFailure
from navora.tools.engine import ToolEngine
from navora.tools.retrieval import retrieval_tools

PRICE = ModelPrice(
    input_per_mtok=1000.0, output_per_mtok=2000.0
)  # $0.001 and $0.002 a token
SOURCE = ProviderRecord(provider="acme", model="m1", request_id="req-1")


class Provider:
    """A non-mock adapter. Each call takes the next scripted outcome; the last one repeats."""

    mock = False
    capacity = 100_000
    output_reserve = 500
    provider = "acme"
    model_name = "m1"

    def __init__(self, *script, on_call=None):
        self.script, self.requests, self.on_call = list(script), [], on_call

    def complete(self, request, **kw):
        self.requests.append(request)
        if self.on_call:
            self.on_call(len(self.requests))
        item = self.script.pop(0) if len(self.script) > 1 else self.script[0]
        if isinstance(item, BaseException):
            raise item
        return item(len(self.requests)) if callable(item) else item


class Blocking(Provider):
    """Holds its call open until released, so a test can act while the dispatch is in flight."""

    def __init__(self, *script):
        super().__init__(*script)
        self.entered, self.release = threading.Event(), threading.Event()

    def complete(self, request, **kw):
        self.entered.set()
        assert self.release.wait(30)
        return super().complete(request, **kw)


class LiveHung(Hung):
    mock = False
    provider = "acme"
    model_name = "m1"


def live(
    runtime=3,
    hard=3600,
    inactivity=900,
    tokens=1_000_000,
    run_cost=1000.0,
    spec_cost=1000.0,
    spec_tokens=None,
    **role,
):
    """A policy a non-mock adapter may run under: explicit budgets and a price (PC13)."""
    data = limits(runtime=runtime, hard=hard, inactivity=inactivity).model_dump()
    data["factory"]["execution_control"] = {"cancellation_grace_seconds": GRACE}
    data["factory"]["budgets"] = {
        "max_spec_cost_usd": spec_cost,
        "max_run_cost_usd": run_cost,
    } | ({"max_spec_tokens": spec_tokens} if spec_tokens else {})
    data["factory"]["prices"] = {"acme/m1": PRICE.model_dump()}
    data["agents"] = {
        "builder": {"agent": "builder", "budgets": {"max_total_tokens": tokens} | role}
    }
    return Policy.model_validate(data)


@pytest.fixture
def rig(ledger, run_id, intake, tmp_path):
    return Rig(ledger, run_id, intake, tmp_path)


def settlements(rig) -> list[Settlement]:
    return [
        Settlement.model_validate(e.data["settlement"])
        for e in rig.events("model.settled")
    ]


def reservations(rig) -> list[Reservation]:
    return [
        Reservation.model_validate(e.data["reservation"])
        for e in rig.events("model.reserved")
    ]


def totals(rig):
    ids = rig.identity
    return rig.ledger.model_charges(
        rig.run_id, spec_id=ids.spec_id, task_id=ids.task_id
    )


def tokens(usage: Usage) -> int:
    return usage.input_tokens + usage.output_tokens


def order(rig) -> list[str]:
    return [
        e.type for e in rig.ledger.events(rig.run_id) if e.type.startswith("model.")
    ]


def crash_once(monkeypatch, rig, name, *, after=False, when=lambda *a, **k: True):
    """Make the first matching call of a ledger method end the process, before or after it commits."""
    original = getattr(rig.ledger, name)
    fired = []

    def crashing(*args, **kwargs):
        if fired or not when(*args, **kwargs):
            return original(*args, **kwargs)
        fired.append(True)
        if not after:
            raise Crash
        original(*args, **kwargs)
        raise Crash

    monkeypatch.setattr(rig.ledger, name, crashing)


def test_the_reservation_is_charged_before_the_adapter_runs(rig):
    seen = []

    def inspect(_):
        pending = rig.ledger.unsettled_dispatches(rig.run_id, rig.operation)
        seen.append((pending, totals(rig).task_tokens))

    result = rig.run(Provider(final(), on_call=inspect), live())

    assert result.status == Status.COMPLETED
    ((pending, charged),) = seen
    assert [r.dispatch for r in pending] == [1]
    assert charged == tokens(pending[0].worst_case) > 0
    assert pending[0].output_tokens == 500 and pending[0].cost_usd > 0
    assert order(rig)[:3] == ["model.requested", "model.reserved", "model.settled"]
    assert rig.ledger.unsettled_dispatches(rig.run_id, rig.operation) == ()


@pytest.mark.parametrize(
    ("reported", "cost"),
    [
        (Usage(input_tokens=100, output_tokens=20), 0.1 + 0.04),
        (Usage(input_tokens=100, output_tokens=20, cost_usd=9.0), 9.0),
    ],
    ids=["priced from the table", "reported cost above the table"],
)
def test_reported_usage_is_what_every_record_carries(rig, reported, cost):
    reply = ModelResponse(final=DONE, usage=reported, provider=SOURCE)
    result = rig.run(Provider(reply), live())

    assert result.status == Status.COMPLETED
    (settled,) = settlements(rig)
    assert (settled.outcome, settled.basis) == (
        DispatchOutcome.RESPONDED,
        ChargeBasis.REPORTED,
    )
    assert settled.usage.cost_usd == pytest.approx(cost)
    assert (settled.usage.input_tokens, settled.usage.output_tokens) == (100, 20)
    assert settled.provider == SOURCE
    (responded,) = rig.events("model.responded")
    assert responded.data["usage"] == settled.usage.model_dump()
    assert result.metrics.total_tokens == 120
    assert totals(rig).task_tokens == 120


def test_zero_usage_from_a_real_adapter_is_charged_at_the_reservation(rig):
    result = rig.run(Provider(ModelResponse(final=DONE)), live())

    (settled,), (reserved,) = settlements(rig), reservations(rig)
    assert (settled.basis, settled.usage) == (ChargeBasis.RESERVED, reserved.worst_case)
    assert result.metrics.total_tokens == tokens(reserved.worst_case) > 0
    assert (
        rig.events("model.responded")[0].data["usage"]
        == reserved.worst_case.model_dump()
    )


def test_zero_usage_from_a_mock_is_free(rig):
    result = rig.run(Script(ModelResponse(final=DONE)))

    (settled,) = settlements(rig)
    assert (settled.basis, settled.usage) == (ChargeBasis.REPORTED, Usage())
    assert result.status == Status.COMPLETED and result.metrics is None
    assert totals(rig).task_tokens == 0


def test_an_invalid_decision_is_charged_and_its_correction_carries_the_charge(rig):
    wrong = InvalidDecision("bad", Usage(input_tokens=30, output_tokens=10), SOURCE)
    result = rig.run(Provider(wrong, final()), live())

    assert result.status == Status.COMPLETED
    first, second = settlements(rig)
    assert (first.outcome, first.basis, first.provider) == (
        DispatchOutcome.REJECTED,
        ChargeBasis.REPORTED,
        SOURCE,
    )
    assert tokens(first.usage) == 40 and second.outcome == DispatchOutcome.RESPONDED
    (correction,) = rig.events("agent.correction")
    assert correction.data["usage"] == first.usage.model_dump()
    ledger_order = [e.type for e in rig.ledger.events(rig.run_id)]
    assert ledger_order.index("model.settled") < ledger_order.index("agent.correction")
    assert totals(rig).task_tokens == 40 + 15
    assert result.metrics.total_tokens == 55


def test_an_invalid_decision_without_usage_is_charged_at_the_reservation(rig):
    rig.run(Provider(InvalidDecision("bad"), final()), live())

    first, _ = settlements(rig)
    assert first.basis == ChargeBasis.RESERVED
    assert first.usage == reservations(rig)[0].worst_case
    assert rig.events("agent.correction")[0].data["usage"] == first.usage.model_dump()


def test_every_dispatch_of_a_retry_chain_has_its_own_charge_and_the_total_is_their_sum(
    rig,
):
    chain = [
        ModelTransientFailure("busy", usage=Usage(input_tokens=40), provider=SOURCE),
        TransientFailure(),
        ModelTransientFailure("refused", unbilled=True),
        final(),
    ]
    result = rig.run(Provider(*chain), live())

    assert result.status == Status.COMPLETED
    rows = [(e.key, s) for e, s in zip(rig.events("model.settled"), settlements(rig))]
    assert [key.rsplit(":", 1)[1] for key, _ in rows] == ["1", "2", "3", "4"]
    assert [(s.outcome, s.basis) for _, s in rows] == [
        (
            DispatchOutcome.TRANSIENT,
            ChargeBasis.RESERVED,
        ),  # a failure's usage is a floor
        (DispatchOutcome.TRANSIENT, ChargeBasis.RESERVED),
        (DispatchOutcome.TRANSIENT, ChargeBasis.UNBILLED),
        (DispatchOutcome.RESPONDED, ChargeBasis.REPORTED),
    ]
    assert rows[0][1].provider == SOURCE
    assert [r.dispatch for r in reservations(rig)] == [1, 2, 3, 4]
    assert (
        totals(rig).task_tokens
        == tokens(reservations(rig)[0].worst_case)
        + tokens(reservations(rig)[1].worst_case)
        + 0
        + 15
    )
    assert rig.clock.sleeps == [2, 4, 8]
    assert rig.used(BudgetKind.RUNTIME, rig.operation) == 3


def test_retry_exhaustion_keeps_every_charge(rig):
    result = rig.run(Provider(TransientFailure()), live(runtime=2))

    assert result.error.code == "retries_exhausted"
    assert [s.basis for s in settlements(rig)] == [ChargeBasis.RESERVED] * 3
    assert totals(rig).task_tokens == sum(
        tokens(r.worst_case) for r in reservations(rig)
    )
    assert rig.ledger.unsettled_dispatches(rig.run_id, rig.operation) == ()


@pytest.mark.parametrize(
    ("failure", "code", "basis", "paid"),
    [
        (
            RuntimeError("secret transport detail"),
            "model_error",
            ChargeBasis.RESERVED,
            None,
        ),
        (ProviderFailure("down"), "model_error", ChargeBasis.RESERVED, None),
        (
            ProviderFailure(
                "refused", usage=Usage(input_tokens=7, output_tokens=3), provider=SOURCE
            ),
            "model_error",
            ChargeBasis.RESERVED,  # the report is a floor: a failed call may have used more
            None,
        ),
        (LiveInferenceDisabled(), "model_error", ChargeBasis.UNBILLED, 0),
        ({"final": 5}, "adapter_contract", ChargeBasis.RESERVED, None),
    ],
    ids=[
        "unclassified",
        "unreported",
        "reported",
        "never activated",
        "malformed reply",
    ],
)
def test_a_failure_that_is_not_known_safe_fails_closed_after_one_charged_dispatch(
    rig, failure, code, basis, paid
):
    model = Provider(failure)
    result = rig.run(model, live())

    assert (result.status, result.error.code) == (Status.FAILED, code)
    assert result.error.kind == ErrorCategory.UNEXPECTED_FAILURE
    assert len(model.requests) == 1 and rig.events("retry.reserved") == []
    (settled,) = settlements(rig)
    assert (settled.outcome, settled.basis) == (DispatchOutcome.FAILED, basis)
    expected = tokens(reservations(rig)[0].worst_case) if paid is None else paid
    assert tokens(settled.usage) == expected
    kinds = [e.type for e in rig.ledger.events(rig.run_id)]
    assert kinds.index("model.settled") < kinds.index("model.failed")
    assert "secret transport detail" not in result.error.message


def test_a_dispatch_the_ceiling_would_not_fit_is_refused_and_nothing_is_sent(rig):
    model = Provider(final())
    result = rig.run(model, live(tokens=100))

    assert (result.error.kind, result.error.code, result.error.message) == (
        ErrorCategory.BUDGET_EXCEEDED,
        "budget",
        "Agent token budget is exhausted",
    )
    assert model.requests == [] and reservations(rig) == []
    (failed,) = rig.events("model.failed")
    assert failed.data["error"]["code"] == "budget"


def test_a_cost_ceiling_refuses_ahead_with_the_cumulative_message(rig):
    model = Provider(final())
    result = rig.run(model, live(run_cost=0.001))

    assert (result.error.code, result.error.message) == (
        "budget",
        "Cumulative resource budget is exhausted",
    )
    assert model.requests == []


@pytest.mark.parametrize(
    ("ceiling", "message"),
    [
        ({"spec_tokens": 100}, "Cumulative resource budget is exhausted"),
        ({"spec_cost": 0.001}, "Cumulative resource budget is exhausted"),
        ({"max_cost_usd": 0.001}, "Cumulative resource budget is exhausted"),
        ({"tokens": 100}, "Agent token budget is exhausted"),
    ],
    ids=["spec tokens", "spec cost", "task cost", "task tokens"],
)
def test_each_ceiling_refuses_a_real_dispatch_whose_worst_case_would_cross_it(
    rig, ceiling, message
):
    model = Provider(final())
    result = rig.run(model, live(**ceiling))

    assert (result.error.kind, result.error.code, result.error.message) == (
        ErrorCategory.BUDGET_EXCEEDED,
        "budget",
        message,
    )
    assert (
        model.requests == [] and reservations(rig) == []
    )  # refused before the adapter


def test_a_mock_keeps_the_rule_that_a_ceiling_already_reached_refuses(rig):
    policy = Policy.model_validate(
        {
            "agents": {
                "builder": {"agent": "builder", "budgets": {"max_total_tokens": 100}}
            }
        }
    )
    model = Script(final())  # worst case (1000 output) is above 100, usage (15) is not
    result = rig.run(model, policy)

    assert result.status == Status.COMPLETED and len(model.requests) == 1


def test_an_in_flight_reservation_counts_against_the_run_ceiling_of_a_later_invocation(
    rig,
):
    policy = live(run_cost=2.0)
    first = Blocking(final())
    other_task = rig.request.model_copy(
        update={
            "identity": rig.identity.model_copy(
                update={
                    "task_id": uuid4(),
                    "agent_id": uuid4(),
                    "execution_id": uuid4(),
                }
            )
        }
    )
    results = []
    thread = threading.Thread(target=lambda: results.append(rig.run(first, policy)))
    thread.start()
    try:
        assert first.entered.wait(30)
        (held,) = rig.ledger.unsettled_dispatches(rig.run_id, rig.operation)
        assert 1.0 < held.cost_usd < 2.0  # one worst case fits the ceiling, two do not
        second = Provider(final())
        engine = ToolEngine(
            rig.ledger, ToolRegistry(retrieval_tools(rig.ledger)), policy
        )
        refused = AgentGraph(
            rig.ledger,
            engine,
            second,
            policy,
            repository=rig.tmp_path,
            sleep=rig.clock.sleep,
        ).run(other_task)
    finally:
        first.release.set()
        thread.join(30)

    assert (refused.error.code, refused.error.message) == (
        "budget",
        "Cumulative resource budget is exhausted",
    )
    assert second.requests == []
    assert results[0].status == Status.COMPLETED
    assert len(reservations(rig)) == 1


def test_a_restart_after_the_reservation_settles_the_dispatch_and_retries_once(
    rig, monkeypatch
):
    with monkeypatch.context() as crashed:
        crash_once(crashed, rig, "reserve_model_call", after=True)
        with pytest.raises(Crash):
            rig.run(Provider(final()), live())
    assert [
        r.dispatch for r in rig.ledger.unsettled_dispatches(rig.run_id, rig.operation)
    ] == [1]

    model = Provider(final())
    result = rig.run(model, live())

    assert result.status == Status.COMPLETED and len(model.requests) == 1
    first, second = settlements(rig)
    assert (first.outcome, first.basis) == (
        DispatchOutcome.ABANDONED,
        ChargeBasis.RESERVED,
    )
    assert first.usage == reservations(rig)[0].worst_case
    assert second.outcome == DispatchOutcome.RESPONDED
    assert [r.dispatch for r in reservations(rig)] == [1, 2]
    assert rig.used(BudgetKind.RUNTIME, rig.operation) == 1
    audits = rig.events("retry.decided")
    assert [e.key for e in audits] == [f"{rig.operation}:1"]
    assert totals(rig).task_tokens == tokens(first.usage) + 15
    assert rig.ledger.unsettled_dispatches(rig.run_id, rig.operation) == ()


@pytest.mark.parametrize(
    "crash_during_sweep", [False, True], ids=["resume", "resume-after-settlement"]
)
def test_a_historical_input_can_resume_and_sweep_only_its_own_dispatch(
    rig, monkeypatch, crash_during_sweep
):
    from navora.graph import agent
    from navora.ledger import store
    from navora.ledger.redaction import redact
    from navora.ledger.store import evidence_ref

    original = rig.request.model_copy(
        update={
            "payload": rig.request.payload.model_copy(
                update={"step_specification": "Build it api_key=abc123"}
            )
        }
    )
    rig.request = original
    with monkeypatch.context() as historical:
        historical.setattr(
            store, "redact", lambda value, **kw: redact(value, historical=True)
        )
        historical.setattr(
            agent,
            "evidence_ref",
            lambda value, **kw: evidence_ref(value, historical=True),
        )
        crash_once(historical, rig, "reserve_model_call", after=True)
        with pytest.raises(Crash):
            rig.run(Provider(final()), live())
    (started,) = rig.events("agent.started")
    inputs = {"request": original, "diagnosis_id": None}
    assert started.data["input_ref"] == evidence_ref(inputs, historical=True)
    assert started.data["input_ref"] != evidence_ref(inputs)

    rig.request = original.model_copy(
        update={
            "payload": original.payload.model_copy(
                update={"step_specification": "Build something else"}
            )
        }
    )
    model = Provider(final())
    assert rig.run(model, live()).error.code == "binding_mismatch"
    assert not settlements(rig) and not model.requests
    (reservation,) = rig.ledger.unsettled_dispatches(rig.run_id, rig.operation)
    original_charge = totals(rig)

    rig.request = original
    if crash_during_sweep:
        with monkeypatch.context() as crashed:
            crash_once(crashed, rig, "settle_model_call", after=True)
            with pytest.raises(Crash):
                rig.run(model, live())
        (settlement,) = settlements(rig)
        assert settlement.outcome == DispatchOutcome.ABANDONED
        assert totals(rig) == original_charge
        assert not model.requests

    assert rig.run(model, live()).status == Status.COMPLETED
    final_charge = totals(rig)
    assert rig.run(model, live()).status == Status.COMPLETED
    assert len(model.requests) == 1
    first, second = settlements(rig)
    assert (first.outcome, first.basis, first.usage) == (
        DispatchOutcome.ABANDONED,
        ChargeBasis.RESERVED,
        reservation.worst_case,
    )
    assert second.outcome == DispatchOutcome.RESPONDED
    assert [event.key for event in rig.events("model.settled")] == [
        f"{rig.operation}:1",
        f"{rig.operation}:2",
    ]
    assert totals(rig) == final_charge
    assert final_charge.task_tokens == original_charge.task_tokens + tokens(
        second.usage
    )
    assert not rig.ledger.unsettled_dispatches(rig.run_id, rig.operation)
    assert rig.events("agent.started") == [started]


@pytest.mark.parametrize(
    "point",
    ["inside the call", "after the call before settling", "between audit and settle"],
)
def test_every_crash_window_of_a_dispatch_recovers_to_one_retry_and_one_new_dispatch(
    rig, monkeypatch, point
):
    if point == "inside the call":
        first = Provider(Crash())
    elif point == "after the call before settling":
        first = Provider(final())
        crash_once(monkeypatch, rig, "settle_model_call")
    else:
        first = Provider(TransientFailure())
        crash_once(monkeypatch, rig, "settle_model_call")
    with pytest.raises(Crash):
        rig.run(first, live())
    monkeypatch.undo()
    assert len(rig.events("model.reserved")) == 1 and rig.events("model.settled") == []

    model = Provider(final())
    result = rig.run(model, live())

    assert result.status == Status.COMPLETED and len(model.requests) == 1
    assert [s.outcome for s in settlements(rig)] == [
        DispatchOutcome.ABANDONED,
        DispatchOutcome.RESPONDED,
    ]
    assert rig.used(BudgetKind.RUNTIME, rig.operation) == 1
    assert len(rig.events("retry.decided")) == 1
    assert rig.ledger.unsettled_dispatches(rig.run_id, rig.operation) == ()


def test_a_result_lost_after_its_settlement_is_a_retry_not_a_second_send_of_the_same_dispatch(
    rig, monkeypatch
):
    crash_once(
        monkeypatch,
        rig,
        "_record_model_outcome",
        when=lambda _, kind, *a, **k: kind == "model.responded",
    )
    first = Provider(final())
    with pytest.raises(Crash):
        rig.run(first, live())
    monkeypatch.undo()
    assert [s.outcome for s in settlements(rig)] == [DispatchOutcome.RESPONDED]

    model = Provider(final())
    result = rig.run(model, live())

    assert result.status == Status.COMPLETED and len(model.requests) == 1
    assert [r.dispatch for r in reservations(rig)] == [1, 2]
    assert [s.outcome for s in settlements(rig)] == [DispatchOutcome.RESPONDED] * 2
    assert totals(rig).task_tokens == 30  # both dispatches were billed
    assert rig.used(BudgetKind.RUNTIME, rig.operation) == 1


def test_repeated_crashes_never_count_a_dispatch_twice(rig, monkeypatch):
    for _ in range(2):
        with pytest.raises(Crash):
            rig.run(Provider(Crash()), live())
    model = Provider(final())
    result = rig.run(model, live())

    assert result.status == Status.COMPLETED and len(model.requests) == 1
    assert [r.dispatch for r in reservations(rig)] == [1, 2, 3]
    assert [s.outcome for s in settlements(rig)] == [
        DispatchOutcome.ABANDONED,
        DispatchOutcome.ABANDONED,
        DispatchOutcome.RESPONDED,
    ]
    assert rig.used(BudgetKind.RUNTIME, rig.operation) == 2
    assert sorted(e.key for e in rig.events("retry.decided")) == [
        f"{rig.operation}:1",
        f"{rig.operation}:2",
    ]


def test_a_crash_inside_the_recovery_itself_is_resumed_not_repeated(rig, monkeypatch):
    with pytest.raises(Crash):
        rig.run(Provider(Crash()), live())
    crash_once(
        monkeypatch,
        rig,
        "settle_model_call",
        when=lambda *a, settlement, **k: settlement.outcome
        == DispatchOutcome.ABANDONED,
    )
    with pytest.raises(Crash):  # the audit is written, the settlement is not
        rig.run(Provider(final()), live())
    monkeypatch.undo()
    assert len(rig.events("retry.decided")) == 1 and rig.events("model.settled") == []

    result = rig.run(Provider(final()), live())

    assert result.status == Status.COMPLETED
    assert len(rig.events("retry.decided")) == 1
    assert [s.outcome for s in settlements(rig)] == [
        DispatchOutcome.ABANDONED,
        DispatchOutcome.RESPONDED,
    ]
    assert rig.used(BudgetKind.RUNTIME, rig.operation) == 1


def test_recovery_that_finds_the_retries_spent_fails_closed(rig):
    with pytest.raises(Crash):
        rig.run(Provider(Crash()), live(runtime=0))

    model = Provider(final())
    result = rig.run(model, live(runtime=0))

    assert result.error.code == "retries_exhausted" and model.requests == []
    (settled,) = settlements(rig)
    assert settled.outcome == DispatchOutcome.ABANDONED
    assert totals(rig).task_tokens == tokens(reservations(rig)[0].worst_case)


def test_a_request_recorded_without_a_reservation_is_dispatched_again_as_before(
    rig, monkeypatch
):
    crash_once(
        monkeypatch, rig, "reserve_model_call"
    )  # a pre-003.2 history: requested, never reserved
    with pytest.raises(Crash):
        rig.run(Provider(final()), live())
    monkeypatch.undo()
    assert (
        len(rig.events("model.requested")) == 1 and rig.events("model.reserved") == []
    )

    model = Provider(final())
    result = rig.run(model, live())

    assert result.status == Status.COMPLETED and len(model.requests) == 1
    assert [s.outcome for s in settlements(rig)] == [DispatchOutcome.RESPONDED]
    assert (
        rig.events("retry.decided") == []
        and rig.used(BudgetKind.RUNTIME, rig.operation) == 0
    )


def test_a_cancel_after_the_reservation_but_before_the_send_is_unbilled(
    rig, monkeypatch
):
    original = rig.ledger.reserve_model_call

    def reserve_then_cancel(*args, **kwargs):
        taken = original(*args, **kwargs)
        rig.cancel()
        return taken

    monkeypatch.setattr(rig.ledger, "reserve_model_call", reserve_then_cancel)
    model = Provider(final())
    result = rig.run(model, live())

    assert (result.error.kind, result.error.code) == (
        ErrorCategory.INTERRUPTED,
        "cancelled",
    )
    assert model.requests == []
    (settled,) = settlements(rig)
    assert (settled.outcome, settled.basis, settled.usage) == (
        DispatchOutcome.CANCELLED,
        ChargeBasis.UNBILLED,
        Usage(),
    )
    assert totals(rig).task_tokens == 0


def test_a_cancel_while_the_adapter_is_called_keeps_the_reservation(rig):
    model = LiveHung(rig, cooperative=True, jump=0, first=lambda: rig.cancel())
    result = rig_run(rig, model, live())

    assert (result.error.kind, result.error.code) == (
        ErrorCategory.INTERRUPTED,
        "cancelled",
    )
    (settled,) = settlements(rig)
    assert (settled.outcome, settled.basis) == (
        DispatchOutcome.CANCELLED,
        ChargeBasis.RESERVED,
    )
    assert settled.usage == reservations(rig)[0].worst_case


def rig_run(rig, model, policy):
    """Run through an engine the supervised adapter can reach, as the supervision tests do."""
    engine = ToolEngine(rig.ledger, ToolRegistry(retrieval_tools(rig.ledger)), policy)
    model.engine = engine
    graph = AgentGraph(
        rig.ledger,
        engine,
        model,
        policy,
        repository=rig.tmp_path,
        monotonic=rig.clock,
        sleep=rig.clock.sleep,
        randomness=lambda: 0.5,
    )
    return graph.run(rig.request)


def test_a_deadline_that_ends_a_call_in_flight_is_charged_and_retried(rig):
    model = LiveHung(rig, cooperative=True, later=final())
    result = rig_run(rig, model, live())

    assert result.status == Status.COMPLETED and len(model.requests) == 2
    first, second = settlements(rig)
    assert (first.outcome, first.basis) == (
        DispatchOutcome.TIMED_OUT,
        ChargeBasis.RESERVED,
    )
    assert second.outcome == DispatchOutcome.RESPONDED
    assert rig.used(BudgetKind.RUNTIME, rig.operation) == 1
    assert totals(rig).task_tokens == tokens(first.usage) + 15


def test_a_late_reply_after_a_quarantine_is_never_charged_beyond_the_reservation(rig):
    model = LiveHung(rig, cooperative=False)
    result = rig_run(rig, model, live())
    assert result.error.code == "quarantined"
    (settled,) = settlements(rig)
    before = (len(rig.ledger.events(rig.run_id)), totals(rig))

    model.gate.set()
    assert model.returned.wait(30)  # the late worker really returned its reply

    assert (settled.outcome, settled.basis) == (
        DispatchOutcome.FAILED,
        ChargeBasis.RESERVED,
    )
    assert settlements(rig) == [settled]
    assert (len(rig.ledger.events(rig.run_id)), totals(rig)) == before
    assert rig.events("model.responded") == []


@pytest.mark.parametrize(
    ("raised", "basis"),
    [
        (DeadlineExceeded("late", unbilled=True), ChargeBasis.UNBILLED),
        (DeadlineExceeded("late"), ChargeBasis.RESERVED),
    ],
    ids=["before sending", "after sending"],
)
def test_a_deadline_the_adapter_reports_is_settled_and_goes_through_the_retry_gate(
    rig, raised, basis
):
    result = rig.run(Provider(raised, final()), live())

    assert result.status == Status.COMPLETED
    first, second = settlements(rig)
    assert (first.outcome, first.basis) == (DispatchOutcome.TIMED_OUT, basis)
    assert second.outcome == DispatchOutcome.RESPONDED
    assert rig.used(BudgetKind.RUNTIME, rig.operation) == 1


def test_an_adapter_that_reports_a_cancel_stops_the_invocation(rig):
    result = rig.run(Provider(ProviderCancelled("stopped")), live())

    assert (result.error.kind, result.error.code) == (
        ErrorCategory.INTERRUPTED,
        "cancelled",
    )
    (settled,) = settlements(rig)
    assert (settled.outcome, settled.basis) == (
        DispatchOutcome.CANCELLED,
        ChargeBasis.RESERVED,
    )


def second_execution(rig, model, policy):
    """A clarified invocation: a new execution of the same task."""
    again = rig.request.model_copy(
        update={"identity": rig.identity.model_copy(update={"execution_id": uuid4()})}
    )
    engine = ToolEngine(rig.ledger, ToolRegistry(retrieval_tools(rig.ledger)), policy)
    return AgentGraph(rig.ledger, engine, model, policy, repository=rig.tmp_path).run(
        again
    )


def agent_policy(**execution_or_budgets):
    return Policy.model_validate(
        {"agents": {"builder": {"agent": "builder", **execution_or_budgets}}}
    )


def test_a_clarified_invocation_continues_the_task_tokens_of_its_predecessor(rig):
    policy = agent_policy(budgets={"max_total_tokens": 100})
    first = ModelResponse(final=DONE, usage=Usage(input_tokens=60, output_tokens=20))
    assert rig.run(Script(first), policy).status == Status.COMPLETED
    step = tools("get_execution_state").model_copy(update={"usage": first.usage})
    model = Script(step, final())

    result = second_execution(rig, model, policy)

    # it starts from the 80 already spent: its first reply crosses 100 and no second call is made
    assert (result.error.code, result.error.message) == (
        "budget",
        "Agent token budget is exhausted",
    )
    assert len(model.requests) == 1
    assert (totals(rig).task_tokens, totals(rig).task_steps) == (160, 2)


def test_a_clarified_invocation_continues_the_task_steps_of_its_predecessor(rig):
    policy = agent_policy(execution={"max_steps": 2})
    assert rig.run(Script(final()), policy).status == Status.COMPLETED
    model = Script(tools("get_execution_state"), final())

    result = second_execution(rig, model, policy)

    assert (result.error.code, result.error.message) == (
        "budget",
        "Step budget is exhausted",
    )
    assert len(model.requests) == 1


def test_a_replayed_step_is_not_a_further_step(rig):
    def crash(_):
        raise Crash

    policy = agent_policy(execution={"max_steps": 2})
    with pytest.raises(Crash):
        rig.run(Script(tools("get_execution_state"), crash), policy)

    result = rig.run(
        Script(final()), policy
    )  # step 1 replays; step 2 was already requested

    assert result.status == Status.COMPLETED
    assert len(rig.events("model.requested")) == 2


def test_lowered_step_budget_blocks_redispatch_of_an_unfinished_step(rig):
    def crash(_):
        raise Crash

    with pytest.raises(Crash):
        rig.run(
            Script(tools("get_execution_state"), crash),
            agent_policy(execution={"max_steps": 2}),
        )

    model = Script(final())
    result = rig.run(model, agent_policy(execution={"max_steps": 1}))
    assert result.error.code == "config_changed"
    assert model.requests == []
    assert len(rig.events("model.requested")) == 2


def other_request(rig):
    """The same specification, a different task: a second invocation in the same run."""
    return rig.request.model_copy(
        update={
            "identity": rig.identity.model_copy(
                update={
                    "task_id": uuid4(),
                    "agent_id": uuid4(),
                    "execution_id": uuid4(),
                }
            )
        }
    )


def graph_for(rig, model, policy):
    engine = ToolEngine(rig.ledger, ToolRegistry(retrieval_tools(rig.ledger)), policy)
    return AgentGraph(
        rig.ledger,
        engine,
        model,
        policy,
        repository=rig.tmp_path,
        sleep=rig.clock.sleep,
    )


def test_two_concurrent_invocations_cannot_both_pass_a_run_ceiling_that_fits_one(rig):
    policy = live(run_cost=2.0)  # one worst case fits (about 1.5), two do not
    start, finished = threading.Barrier(2), queue.Queue()
    adapters = [Blocking(final()), Blocking(final())]
    requests = [rig.request, other_request(rig)]

    def invoke(model, request):
        start.wait(30)
        finished.put((model, graph_for(rig, model, policy).run(request)))

    threads = [
        threading.Thread(target=invoke, args=pair)
        for pair in zip(adapters, requests, strict=True)
    ]
    for thread in threads:
        thread.start()
    try:
        # Only the loser can finish while the winner is held inside complete().
        loser, refused = finished.get(timeout=30)
    finally:
        for model in adapters:
            model.release.set()
        for thread in threads:
            thread.join(30)
    winner, completed = finished.get(timeout=30)

    assert loser is not winner and len(reservations(rig)) == 1
    assert (refused.error.code, refused.error.message) == (
        "budget",
        "Cumulative resource budget is exhausted",
    )
    assert completed.status == Status.COMPLETED
    assert (len(winner.requests), len(loser.requests)) == (1, 0)
    assert winner.entered.is_set() and not loser.entered.is_set()


@pytest.mark.parametrize(
    "usage",
    [
        Usage(output_tokens=20),
        Usage(cost_usd=9.0),
        Usage(output_tokens=20, cost_usd=9.0),
    ],
    ids=["output tokens only", "cost only", "output tokens and cost"],
)
def test_a_report_without_input_tokens_is_charged_at_the_reservation(rig, usage):
    result = rig.run(Provider(ModelResponse(final=DONE, usage=usage)), live())

    (settled,), (reserved,) = settlements(rig), reservations(rig)
    assert (settled.outcome, settled.basis) == (
        DispatchOutcome.RESPONDED,
        ChargeBasis.RESERVED,
    )
    assert (settled.usage.input_tokens, settled.usage.output_tokens) == (
        reserved.input_tokens,
        reserved.output_tokens,
    )
    assert settled.usage.cost_usd == max(reserved.cost_usd, usage.cost_usd)
    assert result.metrics.total_tokens == tokens(reserved.worst_case)
    assert totals(rig).task_cost_usd == settled.usage.cost_usd


def test_an_unbilled_claim_does_not_waive_the_tokens_the_adapter_reported(rig):
    busy = ModelTransientFailure(
        "busy", unbilled=True, usage=Usage(input_tokens=40, output_tokens=5)
    )
    result = rig.run(Provider(busy, final()), live())

    assert result.status == Status.COMPLETED
    first, _ = settlements(rig)
    assert (first.outcome, first.basis) == (
        DispatchOutcome.TRANSIENT,
        ChargeBasis.RESERVED,  # reported below the reservation: the floor is the reservation
    )
    held = reservations(rig)[0]
    assert (first.usage.input_tokens, first.usage.output_tokens) == (
        held.input_tokens,
        held.output_tokens,
    )
    assert first.usage.cost_usd == held.cost_usd >= 0.04 + 0.01
    assert totals(rig).task_tokens == tokens(held.worst_case) + 15


def test_a_crash_between_the_audit_and_the_settlement_of_a_provider_failure_replays_the_error(
    rig, monkeypatch
):
    crash_once(monkeypatch, rig, "settle_model_call")
    with pytest.raises(Crash):
        rig.run(Provider(ProviderFailure("down")), live())
    monkeypatch.undo()
    (audit,) = rig.events("retry.decided")
    assert rig.events("model.settled") == [] and rig.events("model.failed") == []

    model = Provider(final())
    result = rig.run(model, live())

    assert (result.status, result.error.code) == (Status.FAILED, "model_error")
    assert (
        model.requests == []
    )  # the recorded decision is replayed, nothing is sent again
    assert rig.events("retry.decided") == [audit]
    (settled,) = settlements(rig)
    assert (settled.outcome, settled.basis) == (
        DispatchOutcome.ABANDONED,
        ChargeBasis.RESERVED,
    )
    assert rig.used(BudgetKind.RUNTIME, rig.operation) == 0
    assert len(rig.events("model.failed")) == 1
    assert rig.ledger.unsettled_dispatches(rig.run_id, rig.operation) == ()


@pytest.mark.parametrize("real", [False, True], ids=["mock", "real adapter"])
def test_a_crash_after_the_final_response_replays_without_a_model_call_when_later_steps_fill_the_ceiling(
    rig, monkeypatch, real
):
    # Replaying step 1 sees totals that already include step 2, so the ceiling must not refuse it.
    if (
        real
    ):  # both steps exactly fill the ceiling, which a real adapter's reservation allows
        usage = Usage(input_tokens=1500, output_tokens=500)
        policy, build = live(tokens=2 * tokens(usage)), Provider
    else:  # the offline rule refuses once a ceiling is reached: 150 < 100 + 100
        usage = Usage(input_tokens=60, output_tokens=40)
        policy, build = agent_policy(budgets={"max_total_tokens": 150}), Script
    step = tools("get_execution_state").model_copy(update={"usage": usage})
    last = ModelResponse(final=DONE, usage=usage, provider=SOURCE if real else None)
    crash_once(
        monkeypatch,
        rig,
        "record",
        when=lambda _run, event_type, *a, **k: event_type == "agent.completed",
    )
    with pytest.raises(Crash):
        rig.run(build(step, last), policy)
    assert len(rig.events("model.responded")) == 2 and not rig.events("agent.completed")

    replay = build(final())
    result = rig.run(replay, policy)

    assert result.status == Status.COMPLETED
    assert replay.requests == [] and len(rig.events("model.requested")) == 2
    assert totals(rig).task_tokens == 2 * tokens(usage)


def test_a_siblings_unsettled_dispatch_is_left_alone_by_another_executions_sweep(rig):
    policy = live()
    first = Blocking(final())
    results = []
    thread = threading.Thread(target=lambda: results.append(rig.run(first, policy)))
    thread.start()
    try:
        assert first.entered.wait(30)
        (held,) = rig.ledger.unsettled_dispatches(rig.run_id, rig.operation)
        second = Provider(final())
        sibling = graph_for(rig, second, policy).run(other_request(rig))
        # The sibling ran its own sweep while the first execution's dispatch was in flight.
        assert sibling.status == Status.COMPLETED and len(second.requests) == 1
        assert rig.ledger.unsettled_dispatches(rig.run_id, rig.operation) == (held,)
        assert [s.outcome for s in settlements(rig)] == [DispatchOutcome.RESPONDED]
    finally:
        first.release.set()
        thread.join(30)

    assert results[0].status == Status.COMPLETED
    assert [s.outcome for s in settlements(rig)] == [DispatchOutcome.RESPONDED] * 2
    assert rig.ledger.unsettled_dispatches(rig.run_id, rig.operation) == ()
