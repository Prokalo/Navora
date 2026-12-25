"""SPEC-003.2 M2: model reservations are atomic, idempotent and conservative in the ledger."""

import threading
from dataclasses import dataclass, field
from uuid import UUID, uuid4

import pytest
from helpers import archived_event, initialize_root
from pydantic import ValidationError

from navora.contracts.agent import AgentInput, BuilderInput, Workspace
from navora.contracts.committed_events import CommittedEvent
from navora.contracts.identity import ExecutionIdentity
from navora.contracts.model import (
    ChargeBasis,
    ChargeLimits,
    ChargeTotals,
    DispatchOutcome,
    ProviderRecord,
    Reservation,
    Settlement,
    Usage,
)
from navora.contracts.state import Role, Stage, Status
from navora.graph.agent import AgentGraph
from navora.graph.models import InvalidDecision, ModelResponse
from navora.identifiers import derive
from navora.ledger.store import Ledger, LedgerConflict, Refused, Reserved
from navora.ledger.wire import decode_ledger_event
from navora.policy import Policy
from navora.tools.contracts import ToolCall, ToolRegistry
from navora.tools.engine import ToolEngine
from navora.tools.retrieval import retrieval_tools

DONE = {"artifacts": ["a"], "implementation_notes": ["n"], "self_check_passed": True}
NEW_TYPES = ("model.reserved", "model.settled")


class Hold:
    """A model that stops inside its first call until released, so the test works on a live operation."""

    mock = True
    capacity = 100_000
    output_reserve = 1_000

    def __init__(
        self, *, reject_first: bool = False, hold: bool = True, second: bool = False
    ):
        # `second`: the first call asks for a tool and the second is the one held
        self.reject_first, self.second, self.calls = reject_first, second, 0
        self.entered, self.release = threading.Event(), threading.Event()
        if not hold:
            self.release.set()

    def complete(self, request, **kwargs):
        self.calls += 1
        if self.second and self.calls == 1:
            return ModelResponse(
                tool_calls=(
                    ToolCall(call_id="c0", name="get_specification", arguments={}),
                )
            )
        if self.calls == (2 if self.second else 1):
            self.entered.set()
            assert self.release.wait(30)
            if self.reject_first:
                raise InvalidDecision("bad", Usage(input_tokens=10, output_tokens=5))
        return ModelResponse(final=DONE, usage=Usage(input_tokens=10, output_tokens=5))


class Unreserved:
    """The agent's own accounting is off, so these tests drive the ledger's reservations by hand."""

    def __init__(self, ledger):
        self._ledger = ledger

    def __getattr__(self, name):
        return getattr(self._ledger, name)

    def reserve_model_call(self, run_id, *, reservation, **_):
        return Reserved(reservation, ChargeTotals())

    def settle_model_call(self, *args, **kwargs):
        return None


@dataclass
class Call:
    run_id: UUID
    spec_id: UUID
    task_id: UUID
    execution_id: UUID
    model: Hold
    thread: threading.Thread
    results: list = field(default_factory=list)

    @property
    def operation_id(self) -> UUID:
        step = 2 if self.model.second else 1
        return derive(self.run_id, "model", self.execution_id, step)

    @property
    def ids(self) -> dict:
        return {
            "operation_id": self.operation_id,
            "spec_id": self.spec_id,
            "task_id": self.task_id,
            "execution_id": self.execution_id,
        }

    def finish(self):
        self.model.release.set()
        self.thread.join(30)
        assert not self.thread.is_alive()
        return self.results[0]


@pytest.fixture
def start(ledger, run_id, intake, tmp_path):
    """Begin an invocation whose first model call is open; the ledger sees it running."""
    spec_id = initialize_root(ledger, run_id, intake)
    calls = []

    def open_call(*, task_id=None, **options) -> Call:
        identity = ExecutionIdentity(
            project_id=intake.identity.project_id,
            run_id=run_id,
            spec_id=spec_id,
            parent_spec_id=None,
            task_id=task_id or uuid4(),
            agent_id=uuid4(),
            execution_id=uuid4(),
        )
        request = AgentInput(
            identity=identity,
            role=Role.BUILDER,
            payload=BuilderInput(step_specification="Build it"),
            workspace=Workspace(path=tmp_path),
        )
        policy = Policy()
        model = Hold(**options)
        graph = AgentGraph(
            Unreserved(ledger),
            ToolEngine(ledger, ToolRegistry(retrieval_tools(ledger)), policy),
            model,
            policy,
            repository=tmp_path,
            sleep=lambda _: None,
        )
        call = Call(
            run_id, spec_id, identity.task_id, identity.execution_id, model, None
        )
        call.thread = threading.Thread(
            target=lambda: call.results.append(graph.run(request))
        )
        call.thread.start()
        assert model.entered.wait(30)
        calls.append(call)
        return call

    yield open_call
    for call in calls:
        call.model.release.set()
        call.thread.join(30)


def worst(dispatch=1, tokens=100, cost=0.0) -> Reservation:
    return Reservation(
        dispatch=dispatch,
        input_tokens=tokens // 2,
        output_tokens=tokens - tokens // 2,
        cost_usd=cost,
    )


def reserve(ledger, call, dispatch=1, *, tokens=100, cost=0.0, **limits):
    return ledger.reserve_model_call(
        call.run_id,
        dispatch=dispatch,
        reservation=worst(dispatch, tokens, cost),
        limits=ChargeLimits(**limits),
        **call.ids,
    )


def settle(ledger, call, dispatch=1, *, tokens=0, cost=0.0, **fields):
    settlement = Settlement(
        **{
            "outcome": DispatchOutcome.RESPONDED,
            "basis": ChargeBasis.REPORTED,
            "usage": Usage(input_tokens=tokens, output_tokens=0, cost_usd=cost),
        }
        | fields
    )
    return ledger.settle_model_call(
        call.run_id,
        operation_id=call.operation_id,
        dispatch=dispatch,
        settlement=settlement,
    )


def totals(ledger, call) -> ChargeTotals:
    return ledger.model_charges(call.run_id, spec_id=call.spec_id, task_id=call.task_id)


def count(ledger, run_id, *types) -> int:
    return len([event for event in ledger.events(run_id) if event.type in types])


def test_a_reservation_is_charged_before_the_call_finishes(ledger, start):
    call = start()
    reserved = reserve(ledger, call, tokens=100, cost=0.25)
    assert isinstance(reserved, Reserved) and reserved.reservation == worst(
        tokens=100, cost=0.25
    )
    assert reserved.totals == totals(ledger, call)
    assert (reserved.totals.task_tokens, reserved.totals.task_cost_usd) == (100, 0.25)
    assert reserved.totals.task_steps == 1
    (event,) = [e for e in ledger.events(call.run_id) if e.type == "model.reserved"]
    assert event.key == f"{call.operation_id}:1"
    assert (event.operation_id, event.spec_id) == (call.operation_id, call.spec_id)
    assert event.data["execution_id"] == str(call.execution_id)
    assert ledger.unsettled_dispatches(call.run_id, call.operation_id) == (
        worst(tokens=100, cost=0.25),
    )


def test_provider_credentials_are_redacted_from_settlement_bytes(ledger, start):
    call = start()
    reserve(ledger, call)
    suffix = "12345678:4f8a2b3c-1d2e-4f3a-9b8c-7d6e5f4a3b2c"
    secrets = (f"x:{suffix}", f"x-{suffix}", "opaque_synthetic_credential")
    settle(
        ledger,
        call,
        provider=ProviderRecord(
            provider="acme",
            model="m-1",
            request_id=f"{secrets[0]} {secrets[1]} api_key={secrets[2]}",
        ),
    )
    event = next(
        event for event in ledger.events(call.run_id) if event.type == "model.settled"
    )
    assert (
        event.data["settlement"]["provider"]["request_id"]
        == "x:[REDACTED] x-[REDACTED] [REDACTED]"
    )
    assert event.key == f"{call.operation_id}:1"
    assert ledger.replay(call.run_id) == ledger.state(call.run_id)
    for path in ledger.path.parent.glob(f"{ledger.path.name}*"):
        if path.is_file():
            assert not any(secret.encode() in path.read_bytes() for secret in secrets)
    call.finish()


def test_repeating_a_reservation_charges_nothing_twice(ledger, start):
    call = start()
    first = reserve(ledger, call, tokens=100)
    again = reserve(ledger, call, tokens=100)
    assert again == first and totals(ledger, call).task_tokens == 100
    assert count(ledger, call.run_id, "model.reserved") == 1


def test_a_repeat_is_returned_even_when_the_ceiling_is_now_crossed(ledger, start):
    call = start()
    reserve(ledger, call, tokens=100, task_tokens=150)
    again = reserve(ledger, call, tokens=100, task_tokens=50)
    assert isinstance(
        again, Reserved
    )  # already charged; refusing it would orphan the dispatch


def test_different_facts_for_one_dispatch_conflict(ledger, start):
    call = start()
    reserve(ledger, call, tokens=100)
    with pytest.raises(LedgerConflict):
        reserve(ledger, call, tokens=200)
    assert totals(ledger, call).task_tokens == 100
    assert count(ledger, call.run_id, "model.reserved") == 1


def test_a_refusal_writes_no_event(ledger, start):
    call = start()
    before = ledger.head(call.run_id)
    refused = reserve(ledger, call, tokens=100, task_tokens=99)
    assert refused == Refused("task_tokens", ChargeTotals(task_steps=1))
    assert ledger.head(call.run_id) == before
    assert ledger.unsettled_dispatches(call.run_id, call.operation_id) == ()


@pytest.mark.parametrize(
    ("limits", "reason"),
    [
        ({"task_tokens": 99}, "task_tokens"),
        ({"task_cost_usd": 0.4}, "task_cost_usd"),
        ({"spec_tokens": 99}, "spec_tokens"),
        ({"spec_cost_usd": 0.4}, "spec_cost_usd"),
        ({"run_cost_usd": 0.4}, "run_cost_usd"),
    ],
)
def test_each_ceiling_refuses_a_dispatch_that_would_cross_it(
    ledger, start, limits, reason
):
    call = start()
    refused = reserve(ledger, call, tokens=100, cost=0.5, **limits)
    assert isinstance(refused, Refused) and refused.reason == reason
    exact = {name: value * 10 for name, value in limits.items()}
    assert isinstance(reserve(ledger, call, tokens=100, cost=0.5, **exact), Reserved)


def test_a_dispatch_that_exactly_fills_the_ceiling_is_allowed(ledger, start):
    call = start()
    assert isinstance(reserve(ledger, call, tokens=100, task_tokens=100), Reserved)
    assert isinstance(reserve(ledger, call, 2, tokens=1, task_tokens=100), Refused)


def test_ahead_refuses_the_worst_case_and_not_ahead_only_a_reached_ceiling(
    ledger, start
):
    call = start()
    assert isinstance(reserve(ledger, call, 1, task_tokens=150, ahead=False), Reserved)
    # 100 used, 150 ceiling: the offline rule still admits the next, the real one refuses it
    assert isinstance(reserve(ledger, call, 2, task_tokens=150, ahead=True), Refused)
    assert isinstance(reserve(ledger, call, 2, task_tokens=150, ahead=False), Reserved)
    refused = reserve(ledger, call, 3, task_tokens=150, ahead=False)
    assert refused == Refused("task_tokens", totals(ledger, call))
    assert totals(ledger, call).task_tokens == 200


def test_threads_racing_for_a_ceiling_that_fits_one_admit_exactly_one(ledger, start):
    call = start()
    racers = 8
    gate = threading.Barrier(racers)
    outcomes: list = []

    def race(dispatch):
        gate.wait(10)
        outcomes.append(reserve(ledger, call, dispatch, tokens=100, task_tokens=150))

    threads = [threading.Thread(target=race, args=(n,)) for n in range(1, racers + 1)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert [type(item) for item in outcomes].count(Reserved) == 1
    assert [item.reason for item in outcomes if isinstance(item, Refused)] == [
        "task_tokens"
    ] * (racers - 1)
    assert count(ledger, call.run_id, "model.reserved") == 1
    assert totals(ledger, call).task_tokens == 100


def test_threads_repeating_one_dispatch_charge_it_once(ledger, start):
    call = start()
    gate = threading.Barrier(4)
    outcomes: list = []

    def race():
        gate.wait(10)
        outcomes.append(reserve(ledger, call, tokens=100, task_tokens=150))

    threads = [threading.Thread(target=race) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert len(outcomes) == 4 and all(item == outcomes[0] for item in outcomes)
    assert count(ledger, call.run_id, "model.reserved") == 1


def test_an_unsettled_dispatch_stays_charged_at_its_reservation(ledger, start):
    call = start()
    reserve(ledger, call, 1, tokens=100)
    reserve(ledger, call, 2, tokens=40)
    settle(ledger, call, 1, tokens=100)
    assert ledger.unsettled_dispatches(call.run_id, call.operation_id) == (
        worst(2, 40),
    )
    assert totals(ledger, call).task_tokens == 140


def test_a_settlement_below_the_reservation_releases_the_difference(ledger, start):
    call = start()
    reserve(ledger, call, tokens=100, cost=0.5)
    settle(ledger, call, tokens=30, cost=0.1)
    after = totals(ledger, call)
    assert (after.task_tokens, after.spec_tokens, after.run_cost_usd) == (30, 30, 0.1)
    assert ledger.unsettled_dispatches(call.run_id, call.operation_id) == ()


def test_a_settlement_above_the_reservation_is_charged_in_full(ledger, start):
    call = start()
    reserve(ledger, call, tokens=100, cost=0.5)
    settle(ledger, call, tokens=130, cost=0.7)
    after = totals(ledger, call)
    assert (after.task_tokens, after.task_cost_usd) == (130, 0.7)
    reopened = type(ledger)(ledger.path, clock=ledger.clock)
    refused = reserve(reopened, call, dispatch=2, tokens=20, stop_on_overrun=True)
    assert isinstance(refused, Refused)
    assert refused.reason == "reservation_overrun"
    assert totals(reopened, call) == after
    assert count(reopened, call.run_id, "model.reserved") == 1


def test_an_unbilled_settlement_charges_nothing(ledger, start):
    call = start()
    reserve(ledger, call, tokens=100, cost=0.5)
    settle(
        ledger,
        call,
        outcome=DispatchOutcome.CANCELLED,
        basis=ChargeBasis.UNBILLED,
        usage=Usage(),
    )
    after = totals(ledger, call)
    assert (after.task_tokens, after.task_cost_usd, after.task_steps) == (0, 0.0, 1)


def test_an_abandoned_settlement_keeps_the_reservation_charge(ledger, start):
    call = start()
    reserve(ledger, call, tokens=100)
    settle(
        ledger,
        call,
        outcome=DispatchOutcome.ABANDONED,
        basis=ChargeBasis.RESERVED,
        usage=worst().worst_case,
    )
    assert totals(ledger, call).task_tokens == 100


def test_settling_twice_is_one_event_and_a_different_settlement_conflicts(
    ledger, start
):
    call = start()
    reserve(ledger, call)
    settle(ledger, call, tokens=30)
    settle(ledger, call, tokens=30)
    assert count(ledger, call.run_id, "model.settled") == 1
    with pytest.raises(LedgerConflict):
        settle(ledger, call, tokens=31)
    assert totals(ledger, call).task_tokens == 30


def test_settling_a_dispatch_that_was_never_reserved_fails(ledger, start):
    call = start()
    reserve(ledger, call, 1)
    with pytest.raises(ValueError, match="reservation"):
        settle(ledger, call, 2, tokens=1)
    assert count(ledger, call.run_id, "model.settled") == 0


def test_reserving_for_an_unrecorded_operation_fails(ledger, start):
    call = start()
    other = {**call.ids, "operation_id": uuid4()}
    with pytest.raises(ValueError, match="request"):
        ledger.reserve_model_call(
            call.run_id,
            dispatch=1,
            reservation=worst(),
            limits=ChargeLimits(),
            **other,
        )
    with pytest.raises(ValueError, match="dispatch"):
        ledger.reserve_model_call(
            call.run_id,
            dispatch=2,
            reservation=worst(1),
            limits=ChargeLimits(),
            **call.ids,
        )


def test_reserving_under_another_task_is_rejected(ledger, start):
    call = start()
    with pytest.raises(ValueError):
        ledger.reserve_model_call(
            call.run_id,
            dispatch=1,
            reservation=worst(),
            limits=ChargeLimits(),
            **{**call.ids, "task_id": uuid4()},
        )
    assert count(ledger, call.run_id, "model.reserved") == 0


def test_no_reservation_follows_the_end_of_its_operation(ledger, start):
    call = start()
    reserve(ledger, call, 1, tokens=100)
    call.finish()
    with pytest.raises(ValueError):
        reserve(ledger, call, 2, tokens=100)
    assert isinstance(reserve(ledger, call, 1, tokens=100), Reserved)  # a repeat
    with pytest.raises(
        ValueError
    ):  # the invocation is over: nothing is settled under it
        settle(ledger, call, 1, tokens=15)
    assert totals(ledger, call).task_tokens == 100


def test_a_step_that_has_responded_takes_no_reservation(ledger, start):
    call = start(
        second=True
    )  # step 1 has responded; the invocation is held inside step 2
    done = derive(call.run_id, "model", call.execution_id, 1)
    assert ledger.state(call.run_id).operations[str(done)].result_ref is not None
    with pytest.raises(ValueError, match="active"):
        ledger.reserve_model_call(
            call.run_id,
            dispatch=1,
            reservation=worst(),
            limits=ChargeLimits(),
            **{**call.ids, "operation_id": done},
        )
    assert isinstance(reserve(ledger, call, 1, tokens=100), Reserved)
    assert totals(ledger, call).task_steps == 2


@pytest.mark.parametrize("event_type", NEW_TYPES)
def test_the_generic_recorder_refuses_model_accounting(ledger, start, event_type):
    call = start()
    with pytest.raises(ValueError, match="invocation"):
        ledger.record(
            call.run_id,
            event_type,
            f"{call.operation_id}:1",
            {},
            spec_id=call.spec_id,
            operation_id=call.operation_id,
        )


def test_totals_follow_the_spec_the_task_and_the_run(ledger, start):
    first = start(hold=False)
    first.finish()  # 15 tokens reported by a pre-003.2 style operation: no reservation
    second = start(
        task_id=first.task_id
    )  # a clarified invocation: the same task, a new execution
    other = start()
    reserve(ledger, second, tokens=100, cost=0.5)
    reserve(ledger, other, tokens=40, cost=0.25)
    assert totals(ledger, second) == ChargeTotals(
        task_tokens=115,
        task_cost_usd=0.5,
        task_steps=2,
        spec_tokens=155,
        spec_cost_usd=0.75,
        run_cost_usd=0.75,
    )
    assert totals(ledger, other) == ChargeTotals(
        task_tokens=40,
        task_cost_usd=0.25,
        task_steps=1,
        spec_tokens=155,
        spec_cost_usd=0.75,
        run_cost_usd=0.75,
    )


def test_a_ceiling_counts_the_predecessor_of_a_clarified_task(ledger, start):
    first = start(hold=False)
    first.finish()
    second = start(task_id=first.task_id)
    refused = reserve(ledger, second, tokens=100, task_tokens=114)
    assert isinstance(refused, Refused) and refused.totals.task_tokens == 15
    assert isinstance(reserve(ledger, second, tokens=100, task_tokens=115), Reserved)


def test_the_corrections_of_a_reserved_operation_are_not_charged_twice(ledger, start):
    call = start(reject_first=True)
    reserve(ledger, call, tokens=100)
    settle(ledger, call, tokens=15)
    result = call.finish()
    assert result.status == Status.COMPLETED
    corrections = [
        e for e in ledger.events(call.run_id) if e.type == "agent.correction"
    ]
    assert corrections and corrections[0].data["usage"]["input_tokens"] == 10
    # step 1: its settlement (15); step 2: a reported response with no reservation (15)
    assert totals(ledger, call).task_tokens == 30


def test_legacy_history_is_charged_as_the_invocation_always_counted_it(
    ledger, run_id, intake
):
    spec_id = initialize_root(ledger, run_id, intake)
    task, execution = uuid4(), uuid4()
    archived_event(
        ledger,
        run_id,
        spec_id,
        "agent.started",
        str(execution),
        {
            "task_id": task,
            "execution_id": execution,
            "agent_id": uuid4(),
            "role": Role.BUILDER,
            "task_name": "build",
            "stage": Stage.BUILD,
        },
    )
    steps = [derive(run_id, "model", execution, step) for step in (1, 2)]
    for step, operation in enumerate(steps, start=1):
        archived_event(
            ledger,
            run_id,
            spec_id,
            "model.requested",
            str(operation),
            {"role": Role.BUILDER, "step": step, "execution_id": execution},
            operation_id=operation,
        )
    archived_event(
        ledger,
        run_id,
        spec_id,
        "model.responded",
        str(steps[0]),
        {
            "result_ref": "sha256:" + "0" * 64,
            "usage": Usage(input_tokens=100, output_tokens=50, cost_usd=0.5),
            "execution_id": execution,
        },
        operation_id=steps[0],
    )
    archived_event(
        ledger,
        run_id,
        spec_id,
        "agent.correction",
        str(steps[1]),
        {
            "execution_id": execution,
            "step": 2,
            "kind": "decision",
            "corrections": 1,
            "exhausted": False,
            "feedback": "again",
            "usage": Usage(input_tokens=20, output_tokens=10, cost_usd=0.1),
        },
    )
    before = ledger.state(run_id)
    assert ledger.model_charges(run_id, spec_id=spec_id, task_id=task) == ChargeTotals(
        task_tokens=180,
        task_cost_usd=0.6,
        task_steps=2,
        spec_tokens=180,
        spec_cost_usd=0.6,
        run_cost_usd=0.6,
    )
    assert not any(event.type in NEW_TYPES for event in ledger.events(run_id))
    assert ledger.replay(run_id) == before == ledger.rebuild(run_id)


def test_reservations_survive_reopening_and_replay(ledger, start, tmp_path):
    call = start()
    reserve(ledger, call, 1, tokens=100, cost=0.5)
    reserve(ledger, call, 2, tokens=60)
    settle(ledger, call, 1, tokens=70, cost=0.2)
    expected = totals(ledger, call)
    reopened = Ledger(tmp_path / "navora.db")
    assert (
        totals(reopened, call)
        == expected
        == ChargeTotals(
            task_tokens=130,
            task_cost_usd=0.2,
            task_steps=1,
            spec_tokens=130,
            spec_cost_usd=0.2,
            run_cost_usd=0.2,
        )
    )
    assert reopened.replay(call.run_id) == reopened.state(call.run_id)
    assert reopened.rebuild(call.run_id) == reopened.replay(call.run_id)
    assert reopened.unsettled_dispatches(call.run_id, call.operation_id) == (
        worst(2, 60),
    )


def test_a_committed_model_accounting_event_must_name_its_dispatch_and_task(
    ledger, start
):
    call = start()
    reserve(ledger, call)
    settle(ledger, call, tokens=15)
    stored = {}
    with ledger._connect() as db:
        for tag in NEW_TYPES:
            row = ledger._find_row(db, call.run_id, tag, f"{call.operation_id}:1")
            stored[tag] = decode_ledger_event(row[0])

    def seal(event, *, key=None, payload=None):
        return CommittedEvent.seal(
            event_type=event.event_type,
            sequence_number=event.sequence_number,
            timestamp=event.timestamp,
            project_id=event.project_id,
            run_id=event.run_id,
            key=key or event.key,
            config_ref=event.config_ref,
            payload=payload or event.payload,
            previous_hash=event.previous_hash,
            spec_id=event.spec_id,
            operation_id=event.operation_id,
            task_id=event.task_id,
            agent_id=event.agent_id,
            execution_id=event.execution_id,
            attempt_id=event.attempt_id,
            causation_id=event.causation_id,
        )

    for event in stored.values():
        assert seal(event) == event
        for key in (str(call.operation_id), f"{call.operation_id}:0", f"{uuid4()}:1"):
            with pytest.raises(ValueError, match="invocation and operation"):
                seal(event, key=key)
        wrong = event.payload.model_copy(update={"task_id": uuid4()})
        with pytest.raises(ValueError, match="invocation and operation"):
            seal(event, payload=wrong)
    with pytest.raises(ValueError, match="invocation and operation"):
        seal(stored["model.reserved"], key=f"{call.operation_id}:2")
    assert seal(
        stored["model.settled"], key=f"{call.operation_id}:2"
    )  # the key alone names it


def test_a_cost_that_exactly_fits_a_ceiling_is_admitted_and_one_nano_dollar_more_is_not(
    ledger, start
):
    call = start()
    assert isinstance(reserve(ledger, call, 1, cost=0.1, run_cost_usd=0.3), Reserved)
    assert isinstance(reserve(ledger, call, 2, cost=0.2, run_cost_usd=0.3), Reserved)
    assert (
        totals(ledger, call).run_cost_usd == 0.3
    )  # 0.1 + 0.2 is not 0.30000000000000004

    refused = reserve(ledger, call, 3, cost=1e-9, run_cost_usd=0.3)

    assert isinstance(refused, Refused) and refused.reason == "run_cost_usd"
    assert count(ledger, call.run_id, "model.reserved") == 2


@pytest.mark.parametrize(
    ("basis", "usage"),
    [
        (ChargeBasis.UNBILLED, Usage()),
        (ChargeBasis.REPORTED, Usage(input_tokens=30)),
    ],
)
def test_an_abandoned_dispatch_cannot_be_declared_free_or_reported(basis, usage):
    with pytest.raises(ValidationError, match="abandoned"):
        Settlement(outcome=DispatchOutcome.ABANDONED, basis=basis, usage=usage)


@pytest.mark.parametrize(
    "usage",
    [
        Usage(),
        Usage(input_tokens=49, output_tokens=50, cost_usd=1.0),
        Usage(input_tokens=50, output_tokens=49, cost_usd=1.0),
        Usage(input_tokens=50, output_tokens=50, cost_usd=0.5),
    ],
    ids=["zero", "fewer input tokens", "fewer output tokens", "lower cost"],
)
def test_a_reserved_charge_below_its_reservation_is_refused(ledger, start, usage):
    call = start()
    reserve(ledger, call, tokens=100, cost=1.0)

    with pytest.raises(ValueError, match="below its reservation"):
        settle(
            ledger,
            call,
            outcome=DispatchOutcome.ABANDONED,
            basis=ChargeBasis.RESERVED,
            usage=usage,
        )

    assert count(ledger, call.run_id, "model.settled") == 0
    assert totals(ledger, call).task_tokens == 100


def test_a_reserved_charge_may_exceed_the_reservation_in_cost(ledger, start):
    call = start()
    reserve(ledger, call, tokens=100, cost=1.0)
    settle(
        ledger,
        call,
        outcome=DispatchOutcome.TRANSIENT,
        basis=ChargeBasis.RESERVED,
        usage=Usage(input_tokens=50, output_tokens=50, cost_usd=9.0),
    )
    assert (totals(ledger, call).task_tokens, totals(ledger, call).task_cost_usd) == (
        100,
        9.0,
    )
