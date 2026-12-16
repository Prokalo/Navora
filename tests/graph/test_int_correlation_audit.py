"""RV19 (RE06, RA07-RA09, RP09, WD19, EC09): one failure, followed through every audit event."""

from types import SimpleNamespace

import pytest
from helpers import archived_event
from int_support import ledger_control
from ra_support import make_family, used

from navora.backoff import schedule, wait
from navora.contracts.execution import Route
from navora.contracts.state import ErrorCategory, ExecutionError, Role, Status
from navora.graph.retry import RecoveryEvidence, RecoveryOutcome, RetryEngine
from navora.identifiers import derive
from navora.ledger.store import PersistenceFailure
from navora.policy import Policy, Timeout
from navora.watchdog import Evidence, Supervisor, Watchdog

SECRET = "sk-test-SECRET-123"
MESSAGE = f"upstream rejected {SECRET}"
OP = derive("op")


class Clock:
    now = 0.0

    def __call__(self):
        return self.now


class Token:
    """What backoff.wait needs; nothing cancels this wait."""

    is_set = staticmethod(lambda: False)
    wait = staticmethod(lambda timeout=None: False)


def stored_bytes(tmp_path):
    """Every byte the ledger database holds: events, evidence and projections."""
    return b"".join(path.read_bytes() for path in tmp_path.glob("navora.db*"))


def run_scenario(ledger, run_id, intake):
    parent, (a, b) = make_family(ledger, run_id, intake)
    policy, clock = Policy(), Clock()
    engine = RetryEngine(ledger, policy)
    control, _ = ledger_control(ledger, run_id)
    control.register("op", status=Status.RUNNING)
    control.register("a", status=Status.RUNNING)
    control.begin_operation("op", str(OP))

    archived_event(
        ledger,
        run_id,
        parent,
        "model.requested",
        str(OP),
        {"role": Role.BUILDER, "step": 1},
        operation_id=OP,
    )
    # 1. a typed failure, decided and audited without its message
    error = ExecutionError(code="http_503", message=MESSAGE, kind="transient_failure")
    decision = engine.decide(error)
    engine.audit(run_id, f"{OP}:1", decision)
    # 2. its reservation, with the counter delta it caused
    reservation = engine.reserve_runtime(run_id, OP, 1)
    assert reservation is not None
    # 3. the scheduled delay, and the wait that actually happened
    backoff = schedule(policy.factory.retry_backoff, 1, randomness=lambda: 0.5)
    archived_event(
        ledger,
        run_id,
        None,
        "retry.scheduled",
        f"{OP}:1",
        {"round_key": reservation.round_key, "decision": backoff},
        operation_id=OP,
    )
    now = [0.0]
    waited = wait(
        backoff.selected_delay,
        Token,
        sleep=lambda step: now.__setitem__(0, now[0] + step),
        clock=lambda: now[0],
    )
    archived_event(
        ledger,
        run_id,
        None,
        "retry.scheduled",
        f"{OP}:1:waited",
        {"round_key": reservation.round_key, "waited": waited},
        operation_id=OP,
    )
    # 4. steady progress to the soft deadline (audited) and on to the hard one (terminated)
    supervisor = Supervisor(
        record=lambda event, key, data: archived_event(
            ledger, run_id, None, event, key, data
        )
    )
    dog = Watchdog(
        Timeout(inactivity_seconds=300, soft_seconds=900, absolute_seconds=1800),
        clock=clock,
    )
    supervisor.register(
        "op",
        dog,
        control.token("op"),
        on_timeout=lambda name, signals: control.interrupt_scope(
            "op", "absolute_timeout", category=ErrorCategory.INTERRUPTED
        ),
    )
    for second in range(100, 1801, 100):
        clock.now = second
        supervisor.tick()  # before progress: poll must see the soft deadline first
        if second < 1800:
            dog.progress(Evidence.VALIDATED_TOOL_RESULT)
    # 5. the specification budget runs out; escalation records intent only
    for round_key in ("r1", "r2"):
        engine.reserve(run_id, round_key, (a,))
    assert engine.reserve(run_id, "r3", (a,)) is None
    control.escalate("a", "retry_exhausted", round_key="r3", category=decision.category)
    # 6. the interrupted operation's recovery outcome
    recovery = engine.recover(
        run_id,
        reservation.round_key,
        RecoveryEvidence(reservation_committed=True, started=True, side_effecting=True),
    )
    return decision, reservation, backoff, waited, recovery, (a, b), engine


NAMES = (
    "decision",
    "reservation",
    "backoff",
    "waited",
    "recovery",
    "children",
    "engine",
)


@pytest.fixture
def scenario(ledger, run_id, intake):
    return SimpleNamespace(
        **dict(zip(NAMES, run_scenario(ledger, run_id, intake), strict=True))
    )


def test_rv19_every_step_of_one_failure_is_audited_in_order(ledger, run_id, scenario):
    s = scenario
    events = ledger.events(run_id)
    types = [e.type for e in events]
    order = [
        "retry.decided",
        "retry.reserved",
        "retry.scheduled",
        "watchdog.soft_decision",
        "control.requested",
        "control.terminated",
        "retry.exhausted",
        "control.escalated",
        "retry.recovery",
    ]
    at = [types.index(t) for t in order]
    assert at == sorted(at)

    def one(event_type):
        (found,) = [e for e in events if e.type == event_type]
        return found

    assert s.decision.category == ErrorCategory.TRANSIENT_FAILURE
    assert one("retry.decided").data["decision"]["route"] == Route.RUNTIME_RETRY
    (charge,) = s.reservation.charges  # the budget delta: from zero to one
    assert (charge.expected_consumed, charge.amount) == (0, 1)
    assert list(ledger.state(run_id).retry_counters.values()) == [1]
    assert s.reservation.authorization_ref == f"policy:{Policy().version}"
    delay, actual = [e for e in events if e.type == "retry.scheduled"]
    assert delay.data["decision"]["selected_delay"] == s.backoff.selected_delay == 2.0
    assert (
        actual.data["waited"]["actual"] == s.waited.actual >= s.backoff.selected_delay
    )
    soft = one("watchdog.soft_decision").data
    assert soft["continue_"] and soft["reason"] == "progress_verified"
    assert soft["evidence"]["soft_seconds"] == 900 and soft["evidence"]["progress_seen"]
    interrupt, escalation = [e.data for e in events if e.type == "control.requested"]
    assert (interrupt["scope"], interrupt["reason"]) == ("op", "absolute_timeout")
    assert (escalation["scope"], escalation["action"]) == ("a", "escalate")
    assert interrupt["evidence"] == {"category": "interrupted"}
    assert one("control.terminated").data["uncertain_operations"] == [str(OP)]
    escalated = one("control.escalated").data
    assert escalated["approved"] is False  # intent only: the human gate is SPEC-002.8
    assert escalated["evidence"]["round_key"] == "r3"
    assert one("retry.exhausted").data["spec_ids"] == [str(s.children[0])]
    assert s.recovery.outcome == RecoveryOutcome.RECONCILE_FIRST
    assert one("retry.recovery").data["outcome"] == "reconcile_first"
    assert used(ledger, run_id, s.children[0]) == [2]


def test_rv19_events_carry_stable_identifiers_and_the_pinned_configuration(
    ledger, run_id, scenario
):
    s = scenario
    events = ledger.events(run_id)
    assert all(e.event_id == derive(run_id, e.type, e.key) for e in events)
    pinned = next(e.sequence for e in events if e.type == "config.pinned")
    assert {e.config_version for e in events if e.sequence > pinned} == {"cfg-fixture"}
    assert s.reservation.reservation_id == derive(
        run_id, "reservation", s.reservation.round_key
    )
    assert s.reservation.round_key == f"runtime:{OP}:1"
    scheduled = [e for e in events if e.type == "retry.scheduled"]
    assert {e.operation_id for e in scheduled} == {OP}
    # Running the engine's steps again, as a restart would, adds no event and no debit.
    head = ledger.head(run_id)
    s.engine.audit(run_id, f"{OP}:1", s.decision)
    assert s.engine.reserve_runtime(run_id, OP, 1) == s.reservation
    assert ledger.head(run_id) == head


def test_rv19_replay_reconstructs_the_offline_state(ledger, run_id, scenario):
    s = scenario
    replayed = ledger.replay(run_id)
    assert replayed == ledger.state(run_id)
    assert replayed.reservations[s.reservation.round_key] == s.reservation
    assert list(replayed.retry_counters.values()) == [1]
    assert replayed.exhausted == {"r3": (str(s.children[0]),)}
    assert replayed.spec(s.children[0]).retries_used == 2
    assert replayed.spec(s.children[1]).retries_used == 0


def test_rv19_no_secret_and_no_failure_message_is_ever_stored(
    ledger, run_id, scenario, tmp_path
):
    stored = stored_bytes(tmp_path)
    assert stored and SECRET.encode() not in stored
    assert b"upstream rejected" not in stored  # decisions are typed, never the message


def test_rv19_a_secret_handed_to_the_audit_as_evidence_is_still_redacted(
    ledger, run_id, intake, tmp_path
):
    make_family(ledger, run_id, intake)
    control, _ = ledger_control(ledger, run_id)
    control.register("a", status=Status.RUNNING)
    # A keyed secret is masked by name; free text only when it has a recognizable shape.
    long_secret = "sk-" + "A1b2C3d4" * 3
    with pytest.raises(ValueError, match="api_key"):
        control.escalate("a", "retry_exhausted", api_key=SECRET)
    control.escalate("a", "retry_exhausted", detail=f"failed with {long_secret}")
    stored = stored_bytes(tmp_path)
    assert SECRET.encode() not in stored and long_secret.encode() not in stored
    assert b"[REDACTED]" in stored


def test_rv19_every_control_event_can_be_recorded(ledger, run_id, intake):
    make_family(ledger, run_id, intake)
    data = {
        "scope": "a",
        "operation_id": str(OP),
        "evidence": "provider shows no merge",
    }
    with pytest.raises(ValueError, match="execution controller"):
        ledger.record(run_id, "control.reconciled", "k", data)
    ledger._record_control(run_id, "control.reconciled", "k", data)


def broken(*args, **kwargs):
    raise PersistenceFailure("disk gone")


def test_rv19_a_failed_control_audit_blocks_the_scope_and_its_dependents(
    ledger, run_id, intake, monkeypatch
):
    make_family(ledger, run_id, intake)
    control, _ = ledger_control(ledger, run_id)
    token = control.register("a", status=Status.RUNNING)
    control.register("b", requires=["a"])
    control.register("c")  # independent
    head = ledger.head(run_id)
    monkeypatch.setattr(ledger, "_record_control", broken)
    with pytest.raises(PersistenceFailure):
        control.pause_scope("a", "retry_exhausted")
    monkeypatch.undo()
    assert token.cancelled and not control.can_dispatch("a")
    assert not control.can_dispatch("b")  # blocked, never allowed on an unaudited state
    assert control.can_dispatch("c")  # containment stays inside the scope
    assert control.status("a") == Status.RUNNING and ledger.head(run_id) == head


def test_rv19_a_failed_reservation_write_authorizes_nothing(
    ledger, run_id, intake, monkeypatch
):
    make_family(ledger, run_id, intake)
    engine = RetryEngine(ledger, Policy())
    monkeypatch.setattr(ledger, "record", broken)
    with pytest.raises(PersistenceFailure):
        engine.reserve_runtime(run_id, OP, 1)
    monkeypatch.undo()
    state = ledger.state(run_id)
    assert state.reservations == {} and state.retry_counters == {}


def test_rv19_a_soft_decision_that_cannot_be_audited_is_not_a_continuation(
    ledger, run_id, intake
):
    make_family(ledger, run_id, intake)
    clock, fired = Clock(), []
    dog = Watchdog(Timeout(soft_seconds=900, absolute_seconds=1800), clock=clock)
    control, _ = ledger_control(ledger, run_id)
    token = control.register("op", status=Status.RUNNING)
    supervisor = Supervisor(record=broken)
    supervisor.register("op", dog, token, on_timeout=lambda name, _: fired.append(name))
    clock.now = 100
    dog.progress(Evidence.VALIDATED_TOOL_RESULT)
    clock.now = 900
    supervisor.tick()
    assert token.cancelled and fired == ["op"]
    assert not control.can_dispatch("op")  # the cancelled token closes the scope
