"""SPEC-003.4 S09, S10, S14: an isolated model call under the real supervision, ledger and tool engine.

The real AgentGraph, run_supervised and ToolEngine drive an IsolatedModelAdapter whose child imports a scripted
non-mock provider (sb_provider.py). Nothing is mocked below the adapter: the children are real processes (under
the Seatbelt sandbox where the host has one, plain otherwise: see the `sandbox` fixture) and the clock is real.
The provider's invocations are counted by its own log in the child's scratch directory.
"""

import dataclasses
import json
import os
import re
import shutil
import signal
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

import factory as offline
import pytest
import sb_provider
from factory import Factory
from helpers import initialize_root  # noqa: F401  (rig fixture dependencies)
from test_agent_graph import DONE, tools
from test_int_agent_retry import Crash, Rig
from test_mr_cancellation import timed
from test_mr_dispatch import crash_once, reservations, settlements, tokens, totals

from navora.contracts.budgets import counter_key
from navora.contracts.execution import BudgetKind
from navora.contracts.identity import ProjectIdentity, RunIdentity, SpecIdentity
from navora.contracts.model import (
    ChargeBasis,
    DispatchOutcome,
    Reservation,
    Settlement,
    Usage,
)
from navora.contracts.state import (
    AcceptanceCriterion,
    Action,
    ErrorCategory,
    Requirement,
    Status,
)
from navora.graph import agent as graph_agent
from navora.graph.agent import AgentGraph
from navora.graph.mocks import MockModel
from navora.graph.models import ModelResponse
from navora.graph.supervised import Outcome
from navora.ledger.locks import RunLocked, run_lock
from navora.ledger.store import PersistenceFailure
from navora.policy import Policy
from navora.sandbox import REQUIRED, backend, process
from navora.sandbox.admission import _mint as issue
from navora.sandbox.backend import SandboxUnavailable, probe
from navora.sandbox.model import IsolatedModelAdapter
from navora.tools.contracts import ToolRegistry
from navora.tools.engine import ToolEngine, clear_controls
from navora.tools.retrieval import retrieval_tools

try:
    REAL = probe()
except SandboxUnavailable:
    REAL = None

RESPOND = {"do": "respond", "response": {"final": DONE}}
SLEEP = {"do": "sleep"}


@pytest.fixture
def sandbox(monkeypatch):
    """The verified OS sandbox, or (supervision only) no isolation where the host has none."""
    if REAL is not None:
        return REAL
    monkeypatch.setattr(backend, "command", lambda sandbox, argv, scratch: list(argv))
    return issue("unisolated-test-backend", REQUIRED)


@pytest.fixture
def rig(ledger, run_id, intake, tmp_path):
    return Rig(ledger, run_id, intake, tmp_path)


@pytest.fixture
def other(ledger, intake, tmp_path):
    """A second run on the same ledger."""
    identity = SpecIdentity.root(RunIdentity.start(ProjectIdentity.create()))
    second = intake.model_copy(update={"identity": identity})
    ledger.record(
        identity.run_id,
        "run.created",
        "run",
        {"project_id": identity.project_id, "intake": second},
    )
    (tmp_path / "other").mkdir()
    return Rig(ledger, identity.run_id, second, tmp_path / "other")


class Spy:
    """Delegates to an adapter and keeps what it raised: the termination evidence rides on the exception."""

    def __init__(self, inner):
        self.inner, self.failures, self.requests = inner, [], []

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def complete(self, request, **kw):
        self.requests.append(request)
        try:
            return self.inner.complete(request, **kw)
        except Exception as error:
            self.failures.append(error)
            raise


def scratch_for(tmp_path, name):
    scratch = tmp_path / name
    scratch.mkdir(exist_ok=True)
    shutil.copy(Path(sb_provider.__file__), scratch)
    return scratch


def isolated(sandbox, tmp_path, *script, name="child", counts=False):
    """An isolated model adapter over sb_provider.Fake; returns (spy, scratch)."""
    scratch = scratch_for(tmp_path, name)
    adapter = IsolatedModelAdapter(
        sandbox,
        "sb_provider:make_counting" if counts else "sb_provider:make",
        capacity=sb_provider.Fake.capacity,
        output_reserve=sb_provider.Fake.output_reserve,
        provider="acme",
        model_name="m1",
        counts_input=counts,
        kwargs={"log": "calls.log", "script": list(script)},
        scratch=str(scratch),
        env={"PYTHONPATH": str(scratch)},
    )
    return Spy(adapter), scratch


def isolated_mock(sandbox, tmp_path):
    """The offline mock model, run in an isolated child (it declares the mock's own limits)."""
    scratch = scratch_for(tmp_path, "mock")
    adapter = IsolatedModelAdapter(
        sandbox,
        "sb_provider:make_mock",
        capacity=MockModel.capacity,
        output_reserve=MockModel.output_reserve,
        provider="mock",
        model_name="mock-1",
        mock=True,
        scratch=str(scratch),
        env={"PYTHONPATH": str(scratch)},
    )
    return Spy(adapter)


def calls(scratch) -> list[tuple[int, int]]:
    """(pid, step) of every invocation of the fake provider, as the provider itself recorded it."""
    log = Path(scratch) / "calls.log"
    pairs = (
        (line.split() for line in log.read_text().splitlines()) if log.exists() else ()
    )
    return [(int(pid), int(step)) for pid, step in pairs]


def gone(pid) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


def policy(*, hard=60, model=5, runtime=0, grace=5.0) -> Policy:
    """A live policy with a real model deadline; the grace outlasts the adapter's own kill path."""
    data = timed(hard=hard, model=model, runtime=runtime).model_dump()
    data["factory"]["execution_control"] = {"cancellation_grace_seconds": grace}
    return Policy.model_validate(data)


def graph_for(rig, model, pol):
    engine = ToolEngine(rig.ledger, ToolRegistry(retrieval_tools(rig.ledger)), pol)
    return AgentGraph(
        rig.ledger,
        engine,
        model,
        pol,
        repository=rig.tmp_path,
        sleep=lambda _: None,  # no backoff wait; every clock stays real
        randomness=lambda: 0.5,
    )


def drive(rig, model, pol):
    graph = graph_for(rig, model, pol)
    return graph.run(rig.request), graph.engine


def entered(scratch, timeout=30):
    """Wait until the child is inside the provider's call."""
    end = time.monotonic() + timeout
    while not calls(scratch):
        assert time.monotonic() < end, "the child never reached the provider"
        time.sleep(0.02)


def quarantines(ledger, run_id, scope):
    return [
        e
        for e in ledger.events(run_id)
        if e.type == "control.quarantined" and e.data.get("scope") == scope
    ]


def await_termination(ledger, run_id, key, timeout=30):
    """The worker records its evidence after the supervisor may have returned: wait for that record."""
    end = time.monotonic() + timeout
    while (event := ledger.find(run_id, "model.termination_observed", key)) is None:
        assert time.monotonic() < end, "no termination was recorded"
        time.sleep(0.02)
    return event


def wait_until(condition, timeout=30):
    end = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < end, "the condition never held"
        time.sleep(0.02)


def test_s09_a_noncooperative_call_is_killed_at_the_deadline_charged_and_sent_once(
    rig, sandbox, tmp_path
):
    model, scratch = isolated(sandbox, tmp_path, SLEEP)
    started = time.monotonic()
    # The deadline is what is tested, so it must outlast a slow child start on a loaded machine.
    result, engine = drive(rig, model, policy(model=15))

    assert time.monotonic() - started < 90
    assert (result.error.kind, result.error.code) == (
        ErrorCategory.TRANSIENT_FAILURE,
        "retries_exhausted",
    )
    ((pid, _),) = calls(scratch)  # exactly one dispatch reached the provider
    assert gone(pid)  # and its process is gone
    (failure,) = model.failures
    evidence = failure.termination
    assert (evidence.pid, evidence.signal, evidence.confirmed_gone) == (
        pid,
        signal.SIGKILL,
        True,
    )
    assert failure.unbilled is False  # the request may have been sent
    (settled,), (reserved,) = settlements(rig), reservations(rig)
    assert (settled.outcome, settled.basis) == (
        DispatchOutcome.TIMED_OUT,
        ChargeBasis.RESERVED,
    )
    assert settled.usage == reserved.worst_case  # at least the reservation: no refund
    assert totals(rig).task_tokens == tokens(reserved.worst_case) > 0
    assert rig.ledger.unsettled_dispatches(rig.run_id, rig.operation) == ()
    assert rig.events("model.responded") == []
    assert (
        rig.used(BudgetKind.RUNTIME, rig.operation) == 0
    )  # retries=0: nothing was resent
    assert not engine.control_for(rig.run_id).quarantined(
        str(rig.identity.execution_id)
    )  # the child was stopped, so nothing is left running to quarantine
    evidence = await_termination(rig.ledger, rig.run_id, f"{rig.operation}:1")
    assert evidence.data == {
        "dispatch": 1,
        "reason": "deadline",
        "confirmed_gone": True,
    }
    reserved = rig.ledger.find(rig.run_id, "model.reserved", f"{rig.operation}:1")
    assert (evidence.causation_id, evidence.operation_id) == (
        reserved.event_id,
        rig.operation,
    )
    assert [e.key for e in rig.events("model.termination_observed")] == [
        f"{rig.operation}:1"
    ]


def test_s09_cancelling_a_noncooperative_call_kills_it_and_keeps_the_reservation(
    rig, sandbox, tmp_path
):
    model, scratch = isolated(sandbox, tmp_path, SLEEP)

    def cancel_once_inside():
        entered(scratch)
        rig.cancel()

    canceller = threading.Thread(target=cancel_once_inside)
    canceller.start()
    started = time.monotonic()
    result, engine = drive(rig, model, policy(model=30))
    canceller.join(30)

    assert time.monotonic() - started < 20  # far below the model deadline
    assert (result.error.kind, result.error.code) == (
        ErrorCategory.INTERRUPTED,
        "cancelled",
    )
    ((pid, _),) = calls(scratch)
    assert gone(pid) and model.failures[0].termination.confirmed_gone
    (settled,), (reserved,) = settlements(rig), reservations(rig)
    assert (settled.outcome, settled.basis) == (
        DispatchOutcome.CANCELLED,
        ChargeBasis.RESERVED,
    )
    assert settled.usage == reserved.worst_case
    assert rig.ledger.unsettled_dispatches(rig.run_id, rig.operation) == ()
    assert rig.used(BudgetKind.RUNTIME, rig.operation) == 0  # a cancel is never retried
    assert not engine.control_for(rig.run_id).quarantined(
        str(rig.identity.execution_id)
    )
    evidence = await_termination(rig.ledger, rig.run_id, f"{rig.operation}:1")
    assert evidence.data == {
        "dispatch": 1,
        "reason": "cancelled",
        "confirmed_gone": True,
    }


def test_s09_a_control_grace_shorter_than_the_kill_path_quarantines_a_call_that_is_still_killed(
    rig, sandbox, tmp_path, monkeypatch
):
    # Recorded limitation: the supervisor gives a cancelled worker `cancellation_grace_seconds`, while the isolated
    # adapter needs up to CANCEL_GRACE + KILL_GRACE (about 2.5 s) to kill the child; a shorter grace quarantines
    # an execution whose child dies a moment later. The default grace (10 s) is above it.
    model, scratch = isolated(sandbox, tmp_path, SLEEP)

    def cancel_once_inside():
        entered(scratch)
        rig.cancel()

    canceller = threading.Thread(target=cancel_once_inside)
    canceller.start()
    scope = f"{rig.identity.execution_id}:{rig.operation}:1"
    real_reap = process._reap

    def reap_after_containment(proc, reason):
        # The kill is confirmed only after the supervisor has quarantined and recorded it.
        wait_until(lambda: quarantines(rig.ledger, rig.run_id, scope))
        return real_reap(proc, reason)

    monkeypatch.setattr(process, "_reap", reap_after_containment)
    result, engine = drive(rig, model, policy(model=30, grace=0.05))
    canceller.join(30)

    assert result.error.code == "quarantined"
    assert engine.control_for(rig.run_id).quarantined(str(rig.identity.execution_id))
    ((pid, _),) = calls(scratch)
    end = time.monotonic() + 10
    while not gone(pid) and time.monotonic() < end:
        time.sleep(0.05)
    assert gone(pid)  # the child is not leaked: the adapter still killed it
    (settled,) = settlements(rig)
    assert (settled.outcome, settled.basis) == (
        DispatchOutcome.FAILED,
        ChargeBasis.RESERVED,
    )
    evidence = await_termination(rig.ledger, rig.run_id, f"{rig.operation}:1")
    assert evidence.data == {
        "dispatch": 1,
        "reason": "cancelled",
        "confirmed_gone": True,
    }
    (contained,) = quarantines(rig.ledger, rig.run_id, scope)
    assert contained.sequence < evidence.sequence


def test_s09_a_restart_never_resends_the_killed_dispatch_it_abandons_it_and_retries_once(
    rig, sandbox, tmp_path, monkeypatch
):
    pol = policy(
        runtime=3, model=15
    )  # long enough for a slow child start; the sleep runs to it
    model, scratch = isolated(sandbox, tmp_path, SLEEP, RESPOND)
    with monkeypatch.context() as died:
        crash_once(
            died, rig, "settle_model_call"
        )  # the process dies as the kill is being settled
        with pytest.raises(Crash):
            drive(rig, model, pol)
    ((pid, _),) = calls(scratch)
    assert gone(pid) and model.failures[0].termination.confirmed_gone
    assert [
        r.dispatch for r in rig.ledger.unsettled_dispatches(rig.run_id, rig.operation)
    ] == [1]

    again, _ = isolated(
        sandbox, tmp_path, SLEEP, RESPOND, name="child"
    )  # a new process, the same provider log
    result, _ = drive(rig, again, pol)

    assert result.status == Status.COMPLETED
    assert (
        len(calls(scratch)) == 2
    )  # one new dispatch; the killed one was never sent again
    first, second = settlements(rig)
    assert (first.outcome, first.basis) == (
        DispatchOutcome.ABANDONED,
        ChargeBasis.RESERVED,
    )
    assert first.usage == reservations(rig)[0].worst_case  # it stays charged
    assert second.outcome == DispatchOutcome.RESPONDED
    assert [r.dispatch for r in reservations(rig)] == [1, 2]
    assert rig.used(BudgetKind.RUNTIME, rig.operation) == 1  # it cost one runtime retry
    assert totals(rig).task_tokens == tokens(first.usage) + 15
    assert rig.ledger.unsettled_dispatches(rig.run_id, rig.operation) == ()


class Stuck:
    """A thread-based adapter that ignores its token and its deadline until released (no isolation)."""

    mock, capacity, output_reserve = False, 100_000, 500
    provider, model_name = "acme", "m1"

    def __init__(self):
        self.gate, self.entered, self.returned = (
            threading.Event(),
            threading.Event(),
            threading.Event(),
        )

    def complete(self, request, **kw):
        self.entered.set()
        self.gate.wait(30)
        self.returned.set()
        return ModelResponse(final=DONE, usage=Usage(input_tokens=1, output_tokens=1))


def start(rig, model, pol, done):
    """Drive one run under its own run lock in a thread; `done` gets (result, engine, finished_at) or the error."""

    def work():
        try:
            with run_lock(rig.ledger.path, rig.run_id):
                result, engine = drive(rig, model, pol)
            done[rig.run_id] = (result, engine, time.monotonic())
        except BaseException as error:  # noqa: BLE001
            done[rig.run_id] = error

    thread = threading.Thread(target=work, daemon=True)
    thread.start()
    return thread


def healthy_alongside(other, model, pol, done):
    """Run `other` to completion and check that it is untouched by the stuck run."""
    thread = start(other, model, pol, done)
    thread.join(60)
    assert not thread.is_alive()
    result, engine, _ = done[other.run_id]
    assert result.status == Status.COMPLETED
    assert [s.outcome for s in settlements(other)] == [DispatchOutcome.RESPONDED]
    assert totals(other).task_tokens == 15  # only its own call is charged to it
    assert other.events("control.requested", "control.quarantined") == []
    assert not engine.control_for(other.run_id).quarantined(
        str(other.identity.execution_id)
    )


def test_s10_a_stuck_isolated_call_ends_within_its_bound_and_never_blocks_another_run(
    rig, other, sandbox, tmp_path
):
    stuck, scratch = isolated(sandbox, tmp_path, SLEEP, name="stuck")
    healthy, _ = isolated(sandbox, tmp_path, RESPOND, name="healthy")
    done = {}
    began = time.monotonic()
    first = start(rig, stuck, policy(model=10), done)
    entered(scratch)

    healthy_alongside(other, healthy, policy(model=10), done)

    ((pid, _),) = calls(scratch)
    assert first.is_alive() and not gone(
        pid
    )  # the healthy run finished while this one was stuck
    with pytest.raises(RunLocked), run_lock(rig.ledger.path, rig.run_id):
        pass  # the stuck run still owns its lock; the healthy run's was never affected
    first.join(60)
    result, engine, finished = done[rig.run_id]
    assert 8 < finished - began < 10 + 6  # the policy bound plus the kill
    assert gone(pid) and stuck.failures[0].termination.confirmed_gone
    assert result.error.code == "retries_exhausted"
    (settled,) = settlements(rig)
    assert (settled.outcome, settled.basis) == (
        DispatchOutcome.TIMED_OUT,
        ChargeBasis.RESERVED,
    )
    assert not engine.control_for(rig.run_id).quarantined(
        str(rig.identity.execution_id)
    )
    with run_lock(rig.ledger.path, rig.run_id):
        pass  # and the lock is released


def test_s10_without_isolation_the_stuck_call_is_quarantined_alive_and_other_runs_still_progress(
    rig, other, tmp_path
):
    stuck = Stuck()
    healthy = sb_provider.Fake(str(tmp_path / "healthy.log"), [RESPOND])
    done = {}
    first = start(rig, stuck, policy(model=1.5, grace=0.3), done)
    assert stuck.entered.wait(30)
    try:
        healthy_alongside(other, healthy, policy(), done)
        first.join(30)
        result, engine, _ = done[rig.run_id]
        assert (result.error.kind, result.error.code) == (
            ErrorCategory.INTERRUPTED,
            "quarantined",
        )
        # The limitation 003.4 removes for isolated calls: a thread cannot be killed, so the call is still running.
        assert not stuck.returned.is_set()
        assert engine.control_for(rig.run_id).quarantined(
            str(rig.identity.execution_id)
        )
        (settled,) = settlements(rig)
        assert (settled.outcome, settled.basis) == (
            DispatchOutcome.FAILED,
            ChargeBasis.RESERVED,
        )
        before = [(e.type, e.key) for e in rig.ledger.events(rig.run_id)]
    finally:
        stuck.gate.set()
    assert stuck.returned.wait(10)  # the abandoned worker finally answers
    time.sleep(0.2)
    assert [
        (e.type, e.key) for e in rig.ledger.events(rig.run_id)
    ] == before  # and nothing sees it


class Routed:
    """The runtime's model: one run's calls go to `stuck`, every other call to the offline mock; calls are timed."""

    mock, capacity, output_reserve = True, 200_000, 4_000

    def __init__(self, offline, stuck, victim):
        self.offline, self.stuck, self.victim = offline, stuck, victim
        self.began: dict = {}

    def complete(self, request, **kw):
        self.began.setdefault(request.run_id, time.monotonic())
        target = self.stuck if request.run_id == self.victim else self.offline
        return target.complete(request, **kw)


def two_runs(tmp_path, monkeypatch, deadline, retries=0):
    """A factory with two created, unstarted runs. Returns (factory, victim, healthy) in recovery order."""
    data = offline.policy().model_dump()
    data["factory"]["retries"]["runtime"] = retries
    data["factory"]["execution_control"] = {"cancellation_grace_seconds": 0.3}
    data["tools"]["timeouts"]["model_inference"] = {
        "inactivity_seconds": deadline,
        "absolute_seconds": deadline,
    }
    pol = Policy.model_validate(data)
    monkeypatch.setattr(offline, "policy", lambda: pol)
    factory = Factory(tmp_path)
    runtime = factory.runtime
    for _ in range(2):
        runtime.create(
            runtime.intake(
                project_id=uuid4(),
                spec_name="root",
                objective="Add billing",
                requirements=(Requirement(key="R1", text="Bill customers"),),
                acceptance_criteria=(
                    AcceptanceCriterion(
                        key="A1", text="It works", requirement_keys=("R1",)
                    ),
                ),
            )
        )
    victim, healthy = runtime.ledger.run_ids()
    return factory, victim, healthy


@pytest.fixture(params=["isolated", "thread"])
def stuck_call(request, sandbox, tmp_path):
    """(kind, adapter, scratch, release) of a stuck model call: killable in a child, or an unkillable thread."""
    if request.param == "isolated":
        model, scratch = isolated(sandbox, tmp_path, SLEEP, name="stuck")
        return request.param, model, scratch, lambda: None
    model = Stuck()
    return request.param, model, None, model.gate.set


def check_the_stuck_run(kind, outcome, ledger, scratch, model):
    """What the victim run is left with: an isolated call is gone; a thread is quarantined and still running."""
    quarantined = [
        e for e in ledger.events(outcome.run_id) if e.type == "control.quarantined"
    ]
    assert outcome.status == Status.PAUSED
    if kind == "isolated":
        assert outcome.pending.type == "RUNTIME_RECOVERY" and not quarantined
        ((pid, _),) = calls(scratch)
        assert gone(pid) and model.failures[0].termination.confirmed_gone
    else:
        assert (
            quarantined and not model.returned.is_set()
        )  # nothing could stop the thread


def test_s10_recovery_drives_a_healthy_run_to_its_approval_while_another_run_is_stuck(
    stuck_call, tmp_path, monkeypatch
):
    kind, stuck, scratch, release = stuck_call
    # 20 s leaves a loaded machine room to finish the healthy run before the stuck call's limit.
    factory, victim, healthy = two_runs(tmp_path, monkeypatch, 20)
    ledger = factory.runtime.ledger
    model = Routed(factory.runtime.model, stuck, victim)
    factory.runtime.model = model
    outcomes = []
    # the victim is first in recovery order, so a sequential recover() would reach the healthy run only after it
    recovery = threading.Thread(
        target=lambda: outcomes.extend(factory.runtime.recover()), daemon=True
    )
    try:
        recovery.start()
        assert victim in wait_for(model.began, victim)
        end = time.monotonic() + 60
        while ledger.state(healthy).run.status != Status.WAITING:
            assert time.monotonic() < end, "the healthy run never reached its approval"
            time.sleep(0.02)
        # the victim's call is still running: recovery has not given it up yet
        assert recovery.is_alive()
        assert ledger.state(victim).run.status != Status.PAUSED
        assert not [e for e in ledger.events(victim) if e.type == "model.settled"]
        recovery.join(60)  # the 20 s deadline plus the kill or the grace
        assert not recovery.is_alive()
        assert [o.run_id for o in outcomes] == [victim, healthy]
        check_the_stuck_run(kind, outcomes[0], ledger, scratch, stuck)
        assert (outcomes[1].status, outcomes[1].pending.type) == (
            Status.WAITING,
            "APPROVAL",
        )
    finally:
        release()
        recovery.join(60)


def test_s10_two_executors_on_one_ledger_progress_independently_while_a_call_is_stuck(
    stuck_call, tmp_path, monkeypatch
):
    kind, stuck, scratch, release = stuck_call
    # The healthy run must finish while the stuck call is still inside its limit, however slow the machine.
    factory, victim, healthy = two_runs(tmp_path, monkeypatch, 20)
    first, second = (
        factory.runtime,
        factory.restart(),
    )  # two executors, as two processes would be
    model = Routed(first.model, stuck, victim)
    first.model = second.model = model
    outcomes = {}
    stuck_run = threading.Thread(
        target=lambda: outcomes.setdefault(victim, first.resume(victim)), daemon=True
    )
    try:
        stuck_run.start()
        assert victim in wait_for(model.began, victim)
        done = second.resume(
            healthy
        )  # while the first executor is inside the stuck call
        assert (done.status, done.pending.type) == (Status.WAITING, "APPROVAL")
        assert stuck_run.is_alive()  # the healthy run did not wait for it
        stuck_run.join(120)
        check_the_stuck_run(kind, outcomes[victim], second.ledger, scratch, stuck)
    finally:
        release()


def busy(ledger, run_id):
    """The run's events that are not timers or progress: what a driver records."""
    return [(e.type, e.key) for e in ledger.events(run_id) if e.type not in NOISE]


def dispatches(ledger, run_id):
    """(operation, reservation) and (operation, settlement) pairs of one run, as the ledger recorded them."""
    events = ledger.events(run_id)
    return (
        [
            (e.operation_id, Reservation.model_validate(e.data["reservation"]))
            for e in events
            if e.type == "model.reserved"
        ],
        [
            (e.operation_id, Settlement.model_validate(e.data["settlement"]))
            for e in events
            if e.type == "model.settled"
        ],
    )


def isolated_logged_mock(sandbox, tmp_path, name):
    """The offline mock in a child that logs each call (pid and step), so the count is the provider's own."""
    scratch = scratch_for(tmp_path, name)
    adapter = IsolatedModelAdapter(
        sandbox,
        "sb_provider:make_logged_mock",
        capacity=MockModel.capacity,
        output_reserve=MockModel.output_reserve,
        provider="mock",
        model_name="mock-1",
        mock=True,
        kwargs={"log": "calls.log"},
        scratch=str(scratch),
        env={"PYTHONPATH": str(scratch)},
    )
    return Spy(adapter), scratch


def test_s10_repeated_recovery_sends_each_dispatch_once_and_charges_once(
    sandbox, tmp_path, monkeypatch
):
    # The victim's first dispatch was answered, then the process died before it was settled: that dispatch is lost.
    factory, victim, healthy = two_runs(tmp_path, monkeypatch, 20, retries=1)
    victim_model, victim_scratch = isolated_logged_mock(sandbox, tmp_path, "victim")
    healthy_model, healthy_scratch = isolated_logged_mock(sandbox, tmp_path, "healthy")

    def routed():
        return Routed(healthy_model, victim_model, victim)

    first = factory.runtime
    first.model = routed()
    crash_once(
        monkeypatch,
        first,
        "settle_model_call",
        when=lambda run_id, *a, **k: run_id == victim,
    )
    with pytest.raises(Crash):
        first.resume(victim)
    assert len(calls(victim_scratch)) == 1
    ledger = first.ledger
    op = next(
        e.operation_id for e in ledger.events(victim) if e.type == "model.reserved"
    )
    lost_pid = calls(victim_scratch)[0][0]

    restarted = factory.restart()
    restarted.model = routed()
    outcomes = restarted.recover()
    assert [o.run_id for o in outcomes] == [victim, healthy]
    assert [(o.status, o.pending.type) for o in outcomes] == [
        (Status.WAITING, "APPROVAL")
    ] * 2
    for _ in range(2):  # sequential repeats: a finished step is never sent again
        again = restarted.recover()
        assert [(o.run_id, o.status) for o in again] == [
            (victim, Status.WAITING),
            (healthy, Status.WAITING),
        ]
    # Two executors on the same ledger at once: each run is held by one; the other is refused and sends nothing.
    executors = [factory.restart(), factory.restart()]
    for executor in executors:
        executor.model = routed()
    with ThreadPoolExecutor(max_workers=2) as pool:
        racing = list(pool.map(lambda executor: executor.recover(), executors))
    for batch in racing:
        for o in batch:
            assert o.status == Status.WAITING or (
                o.status == Status.BLOCKED
                and "owned by another executor" in o.error.message
            )

    # every reservation reached the provider exactly once, and each was settled exactly once
    reserved, settled = dispatches(ledger, victim)
    assert len(calls(victim_scratch)) == len(reserved) == len(settled)
    lost_dispatches = [r for o, r in reserved if o == op]
    assert [r.dispatch for r in lost_dispatches] == [
        1,
        2,
    ]  # the lost one, then its one retry
    assert [s.outcome for o, s in settled if o == op] == [
        DispatchOutcome.ABANDONED,
        DispatchOutcome.RESPONDED,
    ]
    abandoned = next(
        s for o, s in settled if o == op and s.outcome == DispatchOutcome.ABANDONED
    )
    assert abandoned.usage == lost_dispatches[0].worst_case  # stays charged, once
    assert gone(lost_pid)
    assert all(
        pid != lost_pid for pid, _ in calls(victim_scratch)[1:]
    )  # the retry is a new child
    assert ledger.state(victim).retry_counters[counter_key(BudgetKind.RUNTIME, op)] == 1
    assert ledger.unsettled_dispatches(victim, op) == ()
    h_reserved, h_settled = dispatches(ledger, healthy)
    assert len(calls(healthy_scratch)) == len(h_reserved) == len(h_settled) > 0
    assert {s.outcome for _, s in h_settled} == {DispatchOutcome.RESPONDED}
    for run in (victim, healthy):
        assert ledger.replay(run) == ledger.state(run)


def test_s10_a_second_driver_is_refused_while_an_isolated_call_is_inside_the_child(
    sandbox, tmp_path, monkeypatch
):
    factory, victim, _ = two_runs(tmp_path, monkeypatch, 8)
    stuck, scratch = isolated(sandbox, tmp_path, SLEEP, name="stuck")
    first = factory.runtime
    first.model = Routed(first.model, stuck, victim)
    second = factory.restart()
    second_model, second_scratch = isolated(sandbox, tmp_path, RESPOND, name="second")
    second.model = Routed(second.model, second_model, victim)
    outcome = {}
    driver = threading.Thread(
        target=lambda: outcome.setdefault("first", first.resume(victim)), daemon=True
    )
    driver.start()
    try:
        entered(scratch)  # the first driver's child is inside the provider's call
        before = busy(second.ledger, victim)
        with pytest.raises(RunLocked):
            second.resume(victim)
        assert (
            busy(second.ledger, victim) == before
        )  # the refused driver recorded nothing
        assert second_model.requests == [] and calls(second_scratch) == []
    finally:
        driver.join(60)
    paused = outcome["first"]
    assert (paused.status, paused.pending.type) == (Status.PAUSED, "RUNTIME_RECOVERY")
    ((pid, _),) = calls(
        scratch
    )  # only the first driver's dispatch reached the provider
    assert gone(pid)


def observed(ledger, run_id):
    """model.termination_observed rows: only an isolated run records them (SPEC-003.4 S09)."""
    return [
        (e.key, e.data)
        for e in ledger.events(run_id)
        if e.type == "model.termination_observed"
    ]


def shape_without_termination(ledger, run_id):
    """shape_of minus the one event type that only an isolated run records; the callers assert it explicitly.

    A checkpoint's cursor is the ledger head, so each cursor is shifted down by the evidence committed before it.
    """
    events = ledger.events(run_id)
    started = next(i for i, e in enumerate(events) if e.type == "agent.started")
    evidence = [e.sequence for e in events if e.type == "model.termination_observed"]
    rows = []
    for e in events[started:]:
        if e.type in NOISE or e.type == "model.termination_observed":
            continue
        data = dict(e.data)
        for key, value in data.items():
            if key.endswith("cursor") and type(value) is int:
                data[key] = value - sum(1 for seq in evidence if seq <= value)
        rows.append(
            (
                e.type,
                OPAQUE.sub("*", json.dumps(strip(data), sort_keys=True, default=str)),
            )
        )
    return rows


def wait_for(table, key, timeout=30):
    end = time.monotonic() + timeout
    while key not in table:
        assert time.monotonic() < end, "never started"
        time.sleep(0.02)
    return table


def decide(response):
    return {
        "do": "respond",
        "response": response.model_dump(mode="json", include={"final", "tool_calls"}),
    }


# A transient failure (retry), a tool call the agent may make and one it may not (default deny), a reply that
# is not a decision (correction), then the decision.
FLOW = [
    {"do": "transient"},
    decide(tools("get_specification", "shell")),
    {"do": "invalid"},
    RESPOND,
]
NOISE = {"execution.timer_started", "execution.timer_observed", "execution.progress"}
# provider fields and measured durations
SKIP = {"provider", "request_id", "actual", "duration_ms", "elapsed_seconds"}
OPAQUE = re.compile(  # uuids, timestamps, temp paths and digests/commit ids: they differ per run, not per mode
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|\d{4}-\d\d-\d\dT[\d:.]+Z|/[^\"\s]*pytest-[^\"\s]*|[0-9a-f]{8,}"
)


def strip(value):
    if isinstance(value, dict):
        return {k: strip(v) for k, v in value.items() if k not in SKIP}
    if isinstance(value, list | tuple):
        return [strip(v) for v in value]
    return value


def shape(rig):
    """The run's invocation as ordered (event type, data) with ids, hashes, paths, durations and provider fields masked."""
    return shape_of(rig.ledger, rig.run_id)


def shape_of(ledger, run_id):
    events = ledger.events(run_id)
    started = next(i for i, e in enumerate(events) if e.type == "agent.started")
    return [
        (
            e.type,
            OPAQUE.sub("*", json.dumps(strip(e.data), sort_keys=True, default=str)),
        )
        for e in events[started:]
        if e.type not in NOISE
    ]


def test_s14_an_isolated_run_has_the_same_ledger_as_an_in_process_run_of_the_same_decisions(
    rig, other, sandbox, tmp_path
):
    pol = policy(runtime=3, model=30)
    inline = sb_provider.Fake(str(tmp_path / "inline.log"), FLOW)
    child, scratch = isolated(sandbox, tmp_path, *FLOW)
    first, _ = drive(rig, inline, pol)
    second, _ = drive(other, child, pol)

    assert first.status == second.status == Status.COMPLETED
    assert first.metrics.total_tokens == second.metrics.total_tokens > 0
    assert (
        len(calls(scratch))
        == len((tmp_path / "inline.log").read_text().splitlines())
        == 4
    )
    assert shape_without_termination(other.ledger, other.run_id) == shape(rig)
    assert observed(rig.ledger, rig.run_id) == []  # no child, no evidence
    reserved = [e.key for e in other.events("model.reserved")]
    assert [key for key, _ in observed(other.ledger, other.run_id)] == reserved
    assert len(reserved) == len(calls(scratch)) == 4
    assert [d for _, d in observed(other.ledger, other.run_id)] == [
        {
            "dispatch": int(key.rsplit(":", 1)[1]),
            "reason": "completed",
            "confirmed_gone": True,
        }
        for key in reserved
    ]
    kinds = [kind for kind, _ in shape(rig)]
    for needed in (
        "retry.decided",
        "model.settled",
        "tool.completed",
        "tool.denied",
        "agent.correction",
    ):
        assert needed in kinds, needed
    assert [s.outcome for s in settlements(other)] == [
        s.outcome for s in settlements(rig)
    ]

    # replaying a finished invocation sends nothing and records nothing, in either mode
    before = [shape(rig), shape(other), len(calls(scratch))]
    assert drive(rig, inline, pol)[0] == first and drive(other, child, pol)[0] == second
    assert [shape(rig), shape(other), len(calls(scratch))] == before


def test_s14_a_restart_after_a_crash_is_the_same_in_process_and_isolated(
    rig, other, sandbox, tmp_path, monkeypatch
):
    pol = policy(runtime=3, model=30)
    inline = sb_provider.Fake(str(tmp_path / "inline.log"), [RESPOND, RESPOND])
    child, scratch = isolated(sandbox, tmp_path, RESPOND, RESPOND)
    for run, model in ((rig, inline), (other, child)):
        with (
            monkeypatch.context() as died
        ):  # the process ends after the call, before it is settled
            crash_once(
                died,
                run,
                "settle_model_call",
                when=lambda id, *a, run=run, **k: id == run.run_id,
            )
            with pytest.raises(Crash):
                drive(run, model, pol)
        assert [
            r.dispatch
            for r in run.ledger.unsettled_dispatches(run.run_id, run.operation)
        ] == [1]
        assert drive(run, model, pol)[0].status == Status.COMPLETED

    assert (
        len(calls(scratch))
        == len((tmp_path / "inline.log").read_text().splitlines())
        == 2
    )
    assert shape_without_termination(other.ledger, other.run_id) == shape(rig)
    op = (
        other.operation
    )  # the crashed dispatch was observed too: its child was already gone
    assert [(k, d["dispatch"]) for k, d in observed(other.ledger, other.run_id)] == [
        (f"{op}:1", 1),
        (f"{op}:2", 2),
    ]
    assert [s.outcome for s in settlements(other)] == [
        DispatchOutcome.ABANDONED,
        DispatchOutcome.RESPONDED,
    ]
    assert (
        rig.used(BudgetKind.RUNTIME, rig.operation)
        == other.used(BudgetKind.RUNTIME, other.operation)
        == 1
    )


def test_s14_a_full_offline_run_with_approval_through_isolated_children_matches_the_in_process_run(
    sandbox, tmp_path
):
    (tmp_path / "inline").mkdir()
    (tmp_path / "isolated").mkdir()
    inline, child = Factory(tmp_path / "inline"), Factory(tmp_path / "isolated")
    model = isolated_mock(sandbox, tmp_path)
    child.runtime.model = model
    expected, actual = inline.start(), child.start()
    assert expected.pending.type == actual.pending.type == "APPROVAL"
    expected, actual = inline.finish(expected), child.finish(actual)

    assert expected.status == actual.status == Status.COMPLETED
    assert (
        len(model.requests) == len(inline.world.invocations) == 3
    )  # orchestrator, builder, reviewer
    assert shape_without_termination(child.runtime.ledger, actual.run_id) == shape_of(
        inline.runtime.ledger, expected.run_id
    )
    terminations = observed(child.runtime.ledger, actual.run_id)
    assert (
        len(terminations) == len(model.requests) == 3
    )  # one per dispatch, all confirmed
    assert all(
        d["reason"] == "completed" and d["confirmed_gone"] for _, d in terminations
    )
    assert observed(inline.runtime.ledger, expected.run_id) == []
    assert (
        len(child.events(actual, "human.consumed"))
        == len(inline.events(expected, "human.consumed"))
        == 1
    )

    # a restart replays the finished run: nothing is sent again, only the reconciliation is recorded
    before = len(child.runtime.ledger.events(actual.run_id))
    again = child.restart()
    again.model = model
    assert again.resume(actual.run_id).status == Status.COMPLETED
    assert len(model.requests) == 3
    assert {e.type for e in again.ledger.events(actual.run_id)[before:]} <= {
        "reconciliation.completed"
    }


class FirstCallStuck:
    """The run's first model call goes to the stuck child; every later call goes to the offline mock."""

    def __init__(self, offline, stuck):
        self.offline, self.stuck, self.sent = offline, stuck, 0

    def __getattr__(self, name):
        return getattr(self.offline, name)

    def complete(self, request, **kw):
        self.sent += 1
        return (self.stuck if self.sent == 1 else self.offline).complete(request, **kw)


def stuck_factory(tmp_path, monkeypatch, stuck):
    """A factory whose first model call is a stuck isolated child, killed at an 8 s deadline."""
    data = offline.policy().model_dump()
    data["factory"]["retries"]["runtime"] = 1
    data["factory"]["execution_control"] = {"cancellation_grace_seconds": 0.3}
    data["tools"]["timeouts"]["model_inference"] = {
        "inactivity_seconds": 8,
        "absolute_seconds": 8,
    }
    pol = Policy.model_validate(data)
    monkeypatch.setattr(offline, "policy", lambda: pol)
    factory = Factory(tmp_path)
    router = FirstCallStuck(factory.runtime.model, stuck)
    factory.runtime.model = router
    return factory, router


@pytest.mark.parametrize("confirmed", [True, False], ids=["confirmed", "unconfirmed"])
def test_a_stuck_isolated_call_is_released_only_when_its_kill_is_confirmed_and_recorded(
    sandbox, tmp_path, monkeypatch, confirmed
):
    stuck, scratch = isolated(sandbox, tmp_path, SLEEP, name="stuck")
    factory, router = stuck_factory(tmp_path, monkeypatch, stuck)
    ledger = factory.runtime.ledger
    proceed = (
        threading.Event()
    )  # the kill waits until the supervisor is dead and the run resumed
    real_reap = process._reap

    def reap_after_containment(proc, reason):
        wait_until(
            lambda: proceed.is_set()
            and any(
                e.type == "control.quarantined"
                for run in ledger.run_ids()
                for e in ledger.events(run)
            )
        )
        result = real_reap(proc, reason)
        return (
            result if confirmed else dataclasses.replace(result, confirmed_gone=False)
        )

    monkeypatch.setattr(process, "_reap", reap_after_containment)
    crash_once(
        monkeypatch,
        factory.runtime,
        "_record_control",
        after=True,
        when=lambda _, kind, __, data: kind == "control.quarantined",
    )
    with pytest.raises(Crash):
        factory.start()  # the supervisor dies right after the quarantine is committed
    (run_id,) = ledger.run_ids()
    runtime = factory.restart()
    paused = runtime.resume(run_id)
    assert (paused.status, paused.pending.type) == (Status.PAUSED, "QUARANTINE_RELEASE")
    (settled,) = factory.events(paused, "model.settled")
    assert settled.data["settlement"]["outcome"] == DispatchOutcome.ABANDONED
    (reserved,) = factory.events(paused, "model.reserved")
    proceed.set()
    evidence = await_termination(runtime.ledger, run_id, reserved.key)
    assert evidence.data == {
        "dispatch": 1,
        "reason": "deadline",
        "confirmed_gone": confirmed,
    }
    assert evidence.causation_id == reserved.event_id
    contained = next(
        e for e in runtime.ledger.events(run_id) if e.type == "control.quarantined"
    )
    assert contained.sequence < evidence.sequence  # the kill came after the containment

    if not confirmed:
        again = factory.reply(paused, Action.RELEASE_QUARANTINE)
        assert (
            again.status == Status.PAUSED
            and again.pending.decision_id != paused.pending.decision_id
        )
        assert not factory.events(paused, "control.released") and router.sent == 1
        assert factory.reply(again, Action.CANCEL).status == Status.CANCELLED
        assert len(calls(scratch)) == 1
        return
    done = factory.reply(paused, Action.RELEASE_QUARANTINE)
    assert (done.status, done.pending.type) == (Status.WAITING, "APPROVAL")
    assert len(factory.events(done, "control.released")) == 1
    op = (
        reserved.operation_id
    )  # the run has other model calls; only this operation is checked here

    def ours(events):
        return [e for e in events if e.operation_id == op]

    assert [e.key for e in ours(factory.events(done, "model.reserved"))] == [
        f"{op}:1",
        f"{op}:2",
    ]
    settlements_now = ours(factory.events(done, "model.settled"))
    assert [e.data["settlement"]["outcome"] for e in settlements_now] == [
        DispatchOutcome.ABANDONED,
        DispatchOutcome.RESPONDED,
    ]
    first = Settlement.model_validate(settlements_now[0].data["settlement"])
    assert (
        first.usage
        == Reservation.model_validate(reserved.data["reservation"]).worst_case
    )
    assert (
        runtime.ledger.state(run_id).retry_counters[counter_key(BudgetKind.RUNTIME, op)]
        == 1
    )
    assert (
        len(calls(scratch)) == 1
    )  # the stuck provider was called once; the retry went to the mock
    assert runtime.ledger.replay(run_id) == runtime.ledger.state(run_id)


def unconfirmed_kill(monkeypatch):
    """The real kill, reported as unconfirmed: the child is really killed, only the report is altered."""
    real_reap = process._reap

    def reap(proc, reason):
        return dataclasses.replace(real_reap(proc, reason), confirmed_gone=False)

    monkeypatch.setattr(process, "_reap", reap)


def fail_once(monkeypatch, ledger, name, error):
    """The first call of a ledger method raises `error`; later calls go through."""
    original = getattr(ledger, name)
    fired = []

    def failing(*args, **kwargs):
        if fired:
            return original(*args, **kwargs)
        fired.append(True)
        raise error

    monkeypatch.setattr(ledger, name, failing)


@pytest.mark.parametrize(
    ("cause", "model", "reason"),
    [("deadline", 3, "deadline"), ("cancel", 30, "cancelled")],
)
def test_an_unconfirmed_kill_holds_the_execution_and_a_restart_sends_nothing(
    rig, sandbox, tmp_path, monkeypatch, cause, model, reason
):
    # Runtime retries are allowed, so a wrong retry would be visible as a second call.
    pol = policy(model=model, runtime=1, grace=30)
    spy, scratch = isolated(sandbox, tmp_path, SLEEP, RESPOND)
    unconfirmed_kill(monkeypatch)

    def cancel_once_inside():
        entered(scratch)
        rig.cancel()

    canceller = threading.Thread(target=cancel_once_inside)
    if cause == "cancel":
        canceller.start()
    result, engine = drive(rig, spy, pol)
    if cause == "cancel":
        canceller.join(30)

    assert result.error.code == "quarantined"
    ((pid, _),) = calls(scratch)  # one call reached the provider
    assert gone(pid)  # and the child really is gone
    (failure,) = spy.failures
    assert failure.termination.confirmed_gone is False
    (reserved,) = reservations(rig)
    (settled,) = settlements(rig)
    assert (settled.outcome, settled.basis) == (
        DispatchOutcome.FAILED,
        ChargeBasis.RESERVED,
    )
    assert settled.usage == reserved.worst_case
    assert rig.used(BudgetKind.RUNTIME, rig.operation) == 0
    assert engine.control_for(rig.run_id).quarantined(str(rig.identity.execution_id))
    evidence = await_termination(rig.ledger, rig.run_id, f"{rig.operation}:1")
    assert evidence.data == {"dispatch": 1, "reason": reason, "confirmed_gone": False}

    clear_controls()  # a restart: a new process, a new graph and engine on the same ledger
    drive(rig, spy, pol)
    assert len(calls(scratch)) == 1 and len(spy.requests) == 1
    assert len(reservations(rig)) == 1 and len(settlements(rig)) == 1
    assert rig.used(BudgetKind.RUNTIME, rig.operation) == 0


def test_an_unconfirmed_kill_the_supervisor_saw_time_out_first_still_holds_the_execution(
    rig, sandbox, tmp_path, monkeypatch
):
    pol = policy(model=3, runtime=1, grace=30)
    spy, scratch = isolated(sandbox, tmp_path, SLEEP, RESPOND)
    real_reap = process._reap

    def reap_after_the_interrupt(proc, reason):
        # The worker reports only once the supervisor has requested its interrupt, so the supervisor's result is dropped.
        wait_until(
            lambda: any(
                e.type == "control.requested" and e.data.get("action") == "interrupt"
                for e in rig.ledger.events(rig.run_id)
            )
        )
        return dataclasses.replace(real_reap(proc, reason), confirmed_gone=False)

    monkeypatch.setattr(process, "_reap", reap_after_the_interrupt)
    supervised = []
    real_run = graph_agent.run_supervised

    def record(*args, **kwargs):
        done = real_run(*args, **kwargs)
        supervised.append(done.outcome)
        return done

    monkeypatch.setattr(graph_agent, "run_supervised", record)
    result, engine = drive(rig, spy, pol)

    assert (
        Outcome.TIMEOUT in supervised
    )  # the supervisor's own TIMEOUT path was the one exercised
    assert result.error.code == "quarantined"
    ((pid, _),) = calls(scratch)
    assert gone(pid)
    (settled,) = settlements(rig)
    assert (settled.outcome, settled.basis) == (
        DispatchOutcome.FAILED,
        ChargeBasis.RESERVED,
    )
    assert rig.used(BudgetKind.RUNTIME, rig.operation) == 0
    assert engine.control_for(rig.run_id).quarantined(str(rig.identity.execution_id))
    evidence = await_termination(rig.ledger, rig.run_id, f"{rig.operation}:1")
    assert evidence.data["confirmed_gone"] is False


def test_a_restart_after_unconfirmed_evidence_and_before_containment_holds_the_dispatch(
    rig, sandbox, tmp_path, monkeypatch
):
    pol = policy(model=30, runtime=1, grace=30)
    # The reply arrives, but its kill is unconfirmed: the supervisor records no control event before the crash.
    spy, scratch = isolated(sandbox, tmp_path, RESPOND, RESPOND)
    unconfirmed_kill(monkeypatch)
    with monkeypatch.context() as died:
        # The process dies after the evidence and before the containment is committed, so the ledger has no quarantine.
        crash_once(
            died,
            rig,
            "_record_control",
            when=lambda _, kind, __, data: kind == "control.quarantined",
        )
        with pytest.raises(Crash):
            drive(rig, spy, pol)
    ((pid, _),) = calls(scratch)
    assert gone(pid)
    assert [
        r.dispatch for r in rig.ledger.unsettled_dispatches(rig.run_id, rig.operation)
    ] == [1]
    assert (
        await_termination(rig.ledger, rig.run_id, f"{rig.operation}:1").data[
            "confirmed_gone"
        ]
        is False
    )

    clear_controls()  # a new process remembers no quarantine
    result, engine = drive(rig, spy, pol)  # the restart sweeps the lost dispatch

    assert result.error.code == "quarantined"
    assert len(calls(scratch)) == 1  # nothing is sent again
    (reserved,) = reservations(rig)  # and no new reservation
    (settled,) = settlements(rig)
    assert (settled.outcome, settled.basis) == (
        DispatchOutcome.ABANDONED,
        ChargeBasis.RESERVED,
    )
    assert settled.usage == reserved.worst_case
    assert rig.used(BudgetKind.RUNTIME, rig.operation) == 0  # not retried
    assert rig.events("retry.decided") == []  # and no retry is even decided
    assert engine.control_for(rig.run_id).quarantined(str(rig.identity.execution_id))


def test_an_unconfirmed_kill_while_counting_input_holds_before_anything_is_reserved_or_sent(
    rig, sandbox, tmp_path, monkeypatch
):
    pol = policy(model=30, runtime=1, grace=30)
    spy, scratch = isolated(sandbox, tmp_path, RESPOND, counts=True)
    unconfirmed_kill(monkeypatch)

    result, engine = drive(rig, spy, pol)

    assert result.error.code == "quarantined"
    assert calls(scratch) == [] and spy.requests == []  # complete is never sent
    assert (
        reservations(rig) == [] and settlements(rig) == []
    )  # nothing reserved, nothing charged
    assert engine.control_for(rig.run_id).quarantined(str(rig.identity.execution_id))

    clear_controls()  # a restart holds it too: the quarantine is durable
    result, _ = drive(rig, spy, pol)
    assert result.error.code == "quarantined"
    assert calls(scratch) == [] and spy.requests == [] and reservations(rig) == []


@pytest.mark.parametrize("live_hold", [False, True])
def test_an_evidence_write_that_fails_after_a_good_reply_fails_closed(
    rig, sandbox, tmp_path, monkeypatch, live_hold
):
    pol = policy(model=30, runtime=1)
    spy, scratch = isolated(sandbox, tmp_path, RESPOND, RESPOND)
    spy.hold_ambiguous_dispatch = live_hold
    fail_once(
        monkeypatch,
        rig.ledger,
        "_record_model_termination",
        PersistenceFailure("the evidence write failed"),
    )
    result, _ = drive(
        rig, spy, pol
    )  # documented: the reply is lost and the invocation fails closed
    assert (result.status, result.error.code) == (
        Status.FAILED,
        "evidence_write_failed",
    )
    assert len(calls(scratch)) == 1
    assert (
        rig.ledger.find(rig.run_id, "model.termination_observed", f"{rig.operation}:1")
        is None
    )
    assert [
        r.dispatch for r in rig.ledger.unsettled_dispatches(rig.run_id, rig.operation)
    ] == [1]

    result, _ = drive(rig, spy, pol)  # the restart

    if live_hold:
        assert (result.status, result.error.code) == (
            Status.PAUSED,
            "model_outcome_unverified",
        )
        assert rig.ledger.model_outcome_held(rig.run_id, rig.operation)
        assert len(calls(scratch)) == len(reservations(rig)) == 1
        (charge,) = settlements(rig)
        assert charge.outcome == DispatchOutcome.ABANDONED
        assert charge.usage == reservations(rig)[0].worst_case
        assert rig.used(BudgetKind.RUNTIME, rig.operation) == 0
        return

    assert result.status == Status.COMPLETED
    assert (
        len(calls(scratch)) == 2
    )  # one new dispatch; the lost reply is not resent by itself
    first, second = settlements(rig)
    assert (first.outcome, second.outcome) == (
        DispatchOutcome.ABANDONED,
        DispatchOutcome.RESPONDED,
    )
    assert [r.dispatch for r in reservations(rig)] == [1, 2]
    assert rig.used(BudgetKind.RUNTIME, rig.operation) == 1


def test_live_reply_settled_before_a_failed_result_write_stays_cancel_only(
    rig, sandbox, tmp_path, monkeypatch
):
    pol = policy(model=30, runtime=1)
    spy, scratch = isolated(sandbox, tmp_path, RESPOND, RESPOND)
    spy.hold_ambiguous_dispatch = True
    fail_once(
        monkeypatch,
        rig.ledger,
        "_record_model_outcome",
        PersistenceFailure("the result write failed"),
    )
    result, _ = drive(rig, spy, pol)
    assert result.error.code == "evidence_write_failed"
    (charge,) = settlements(rig)
    assert charge.outcome == DispatchOutcome.RESPONDED
    for _ in range(2):
        clear_controls()
        result, _ = drive(rig, spy, pol)
        assert result.status == Status.PAUSED
        assert result.error.code == "model_outcome_unverified"
        assert settlements(rig) == [charge]
        assert rig.ledger.model_outcome_held(rig.run_id, rig.operation)
    assert len(calls(scratch)) == len(reservations(rig)) == 1
    assert rig.used(BudgetKind.RUNTIME, rig.operation) == 0


def test_an_unconfirmed_kill_whose_evidence_write_fails_is_still_held_across_a_restart(
    rig, sandbox, tmp_path, monkeypatch, caplog
):
    pol = policy(model=30, runtime=1)
    spy, scratch = isolated(sandbox, tmp_path, RESPOND, RESPOND)
    unconfirmed_kill(monkeypatch)
    fail_once(
        monkeypatch,
        rig.ledger,
        "_record_model_termination",
        PersistenceFailure("the evidence write failed"),
    )
    result, _ = drive(rig, spy, pol)
    assert result.error.code == "quarantined"
    assert "dropped PersistenceFailure" in caplog.text  # the cause is not hidden
    assert observed(rig.ledger, rig.run_id) == []

    clear_controls()  # a restart: only the durable quarantine is left to hold it
    drive(rig, spy, pol)
    assert len(calls(scratch)) == len(reservations(rig)) == len(settlements(rig)) == 1
    assert rig.used(BudgetKind.RUNTIME, rig.operation) == 0


def test_an_evidence_write_slower_than_the_deadline_and_grace_quarantines_and_resends_nothing(
    rig, sandbox, tmp_path, monkeypatch
):
    pol = policy(model=2, runtime=1, grace=0.3)
    spy, scratch = isolated(sandbox, tmp_path, RESPOND, RESPOND)
    real_record = rig.ledger._record_model_termination

    def slow_write(*args, **kwargs):
        time.sleep(4)  # longer than the deadline plus the grace; documented, not a bug
        return real_record(*args, **kwargs)

    monkeypatch.setattr(rig.ledger, "_record_model_termination", slow_write)

    result, engine = drive(rig, spy, pol)

    assert result.error.code == "quarantined"
    assert engine.control_for(rig.run_id).quarantined(str(rig.identity.execution_id))
    (settled,) = settlements(rig)
    assert (settled.outcome, settled.basis) == (
        DispatchOutcome.FAILED,
        ChargeBasis.RESERVED,
    )
    assert settled.usage == reservations(rig)[0].worst_case  # the charge is kept
    await_termination(
        rig.ledger, rig.run_id, f"{rig.operation}:1"
    )  # the late write lands
    assert len(calls(scratch)) == 1 and rig.used(BudgetKind.RUNTIME, rig.operation) == 0


def test_two_runs_sharing_one_isolated_adapter_keep_their_own_reply_and_evidence(
    rig, other, sandbox, tmp_path
):
    pol = policy(model=30)
    shared, scratch = isolated(sandbox, tmp_path, RESPOND, RESPOND)
    done = {}
    threads = [start(rig, shared, pol, done), start(other, shared, pol, done)]
    for thread in threads:
        thread.join(60)
    for run in (rig, other):
        assert not isinstance(done.get(run.run_id), BaseException), done.get(run.run_id)
        result, _, _ = done[run.run_id]
        assert result.status == Status.COMPLETED
        assert [s.outcome for s in settlements(run)] == [DispatchOutcome.RESPONDED]
        assert totals(run).task_tokens == 15  # only its own call is charged to it
        assert [key for key, _ in observed(run.ledger, run.run_id)] == [
            f"{run.operation}:1"
        ]
        assert observed(run.ledger, run.run_id)[0][1] == {
            "dispatch": 1,
            "reason": "completed",
            "confirmed_gone": True,
        }
    assert len(calls(scratch)) == 2
    assert len({pid for pid, _ in calls(scratch)}) == 2  # one child per call
