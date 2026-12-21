"""SPEC-003.4 S09, S10, S14: an isolated model call under the real supervision, ledger and tool engine.

The real AgentGraph, run_supervised and ToolEngine drive an IsolatedModelAdapter whose child imports a scripted
non-mock provider (sb_provider.py). Nothing is mocked below the adapter: the children are real processes (under
the Seatbelt sandbox where the host has one, plain otherwise: see the `sandbox` fixture) and the clock is real.
The provider's invocations are counted by its own log in the child's scratch directory.
"""

import json
import os
import re
import shutil
import signal
import threading
import time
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

from navora.contracts.execution import BudgetKind
from navora.contracts.identity import ProjectIdentity, RunIdentity, SpecIdentity
from navora.contracts.model import ChargeBasis, DispatchOutcome, Usage
from navora.contracts.state import (
    AcceptanceCriterion,
    ErrorCategory,
    Requirement,
    Status,
)
from navora.graph.agent import AgentGraph
from navora.graph.mocks import MockModel
from navora.graph.models import ModelResponse
from navora.ledger.locks import RunLocked, run_lock
from navora.policy import Policy
from navora.sandbox import REQUIRED, backend
from navora.sandbox.admission import _mint as issue
from navora.sandbox.backend import SandboxUnavailable, probe
from navora.sandbox.model import IsolatedModelAdapter
from navora.tools.contracts import ToolRegistry
from navora.tools.engine import ToolEngine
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


def isolated(sandbox, tmp_path, *script, name="child"):
    """An isolated model adapter over sb_provider.Fake; returns (spy, scratch)."""
    scratch = scratch_for(tmp_path, name)
    adapter = IsolatedModelAdapter(
        sandbox,
        "sb_provider:make",
        capacity=sb_provider.Fake.capacity,
        output_reserve=sb_provider.Fake.output_reserve,
        provider="acme",
        model_name="m1",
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


def test_s09_a_control_grace_shorter_than_the_kill_path_quarantines_a_call_that_is_still_killed(
    rig, sandbox, tmp_path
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


def two_runs(tmp_path, monkeypatch, deadline):
    """A factory with two created, unstarted runs. Returns (factory, victim, healthy) in recovery order."""
    data = offline.policy().model_dump()
    data["factory"]["retries"]["runtime"] = 0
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
    assert shape(other) == shape(rig)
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
    assert shape(other) == shape(rig)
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
    assert shape_of(child.runtime.ledger, actual.run_id) == shape_of(
        inline.runtime.ledger, expected.run_id
    )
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
