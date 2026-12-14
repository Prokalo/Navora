from datetime import timedelta

import pytest
from helpers import initialize_root

from navora.contracts.state import Complexity, SpecState, Stage, Status
from navora.graph.retry import RetryEngine
from navora.identifiers import derive
from navora.policy import Policy, Timeout
from navora.watchdog import Signal, Watchdog, WatchdogState


@pytest.fixture
def family(ledger, run_id, intake):
    parent = initialize_root(ledger, run_id, intake, Complexity.L3)
    children = []
    for name in ("a", "b"):
        child = {
            "spec_id": derive(name),
            "parent_spec_id": parent,
            "spec_name": name,
            "specification": name,
            "complexity_level": "L1",
        }
        spec = SpecState(
            spec_id=derive(name),
            parent_spec_id=parent,
            spec_name=name,
            complexity=Complexity.L1,
            current_stage=Stage.BUILD,
            status=Status.RUNNING,
        )
        ledger.record(
            run_id,
            "spec.initialized",
            name,
            {"spec": spec, "child": child},
            spec_id=spec.spec_id,
        )
        children.append(spec.spec_id)
    return parent, children


def used(ledger, run_id, *spec_ids):
    return [ledger.state(run_id).spec(item).retries_used for item in spec_ids]


def test_two_automatic_retries_and_replay_does_not_double_count(ledger, run_id, family):
    parent, (a, b) = family
    retries = RetryEngine(ledger, Policy())
    assert retries.reserve(run_id, "r1", (a,)) == retries.reserve(run_id, "r1", (a,))
    assert retries.reserve(run_id, "r2", (a,)) is not None
    assert retries.reserve(run_id, "r3", (a,)) is None
    assert used(ledger, run_id, a, b, parent) == [2, 0, 0] and retries.exhausted(
        run_id, "r3"
    ) == (a,)


def test_hierarchical_reservation_is_all_or_nothing(ledger, run_id, family):
    parent, (a, b) = family
    retries = RetryEngine(ledger, Policy())
    retries.reserve(run_id, "r1", (a,))
    retries.reserve(run_id, "r2", (a,))
    assert retries.reserve(run_id, "integration", (parent, a, b)) is None
    assert used(ledger, run_id, parent, a, b) == [0, 2, 0]
    assert retries.reserve(run_id, "other", (parent, b)) is not None
    assert used(ledger, run_id, parent, a, b) == [1, 2, 1]


def test_grants_require_a_human_decision_and_stay_separate(
    ledger, run_id, clock, family
):
    _, (a, _) = family
    retries = RetryEngine(ledger, Policy())
    with pytest.raises(KeyError):
        retries.grant(run_id, derive("nothing"))
    retries.reserve(run_id, "r1", (a,))
    retries.reserve(run_id, "r2", (a,))
    decision = {
        "decision_id": derive("d"),
        "spec_id": a,
        "decision_type": "INTERVENTION",
        "reason": "exhausted",
        "available_actions": ["RETURN_TO_BUILDER", "REVISE_AND_REPLAN", "CANCEL"],
        "requested_at": clock(),
    }
    ledger.record(run_id, "spec.transitioned", "pause", {"status": "PAUSED"}, spec_id=a)
    ledger.record(
        run_id,
        "human.requested",
        "d",
        {
            "decision": decision,
            "action": "intervention",
            "expires_at": clock() + timedelta(days=1),
        },
    )
    ledger.record(
        run_id,
        "human.decided",
        "d",
        {
            "responder": "owner",
            "decision": {
                **decision,
                "status": "RESOLVED",
                "selected_action": "RETURN_TO_BUILDER",
                "instructions": "fix it",
                "additional_retry_budget": 1,
                "resolved_at": clock(),
            },
        },
    )
    ledger.record(
        run_id, "human.consumed", "d", {"decision_id": derive("d")}, spec_id=a
    )
    assert retries.grant(run_id, derive("d")).approver == "owner"
    assert retries.reserve(run_id, "r3", (a,)).charges[0].grant_id == derive("d")
    state = ledger.state(run_id)
    assert state.spec(a).retries_used == 2 and state.grants[str(derive("d"))].used == 1
    assert retries.reserve(run_id, "r4", (a,)) is None


class Seconds:
    now = 0.0

    def __call__(self):
        return self.now


def watchdog(inactivity=300, absolute=1800, **options):
    clock = Seconds()
    return (
        Watchdog(
            Timeout(inactivity_seconds=inactivity, absolute_seconds=absolute),
            clock=clock,
            **options,
        ),
        clock,
    )


def test_warning_at_three_quarters_then_inactivity_timeout():
    dog, clock = watchdog()
    clock.now = 224
    assert dog.poll() == ()
    clock.now = 225
    assert dog.poll() == (Signal.INACTIVITY_WARNING,) and dog.poll() == ()
    clock.now = 300
    assert dog.poll() == (Signal.INACTIVITY_TIMEOUT,)


def test_productive_work_outlives_inactivity_but_not_the_absolute_limit():
    dog, clock = watchdog()
    for now in range(200, 1800, 200):
        clock.now = now
        assert Signal.INACTIVITY_TIMEOUT not in dog.progress("test passed")
    clock.now = 1800
    assert Signal.ABSOLUTE_TIMEOUT in dog.progress("test passed")


def test_heartbeat_is_not_progress():
    dog, clock = watchdog()
    clock.now = 299
    dog.progress("heartbeat")
    clock.now = 300
    assert Signal.INACTIVITY_TIMEOUT in dog.poll()


def test_quiet_operations_and_human_waits_and_restarts():
    dog, clock = watchdog(inactivity=None)
    clock.now = 1000
    assert dog.poll() == ()
    dog.pause()
    clock.now = 90_000
    dog.resume()
    assert dog.state.active_seconds == 1000
    restored, clock = watchdog(restored=WatchdogState(active_seconds=1799))
    clock.now = 1
    assert Signal.ABSOLUTE_TIMEOUT in restored.poll()
