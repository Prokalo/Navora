from datetime import timedelta

"""RV02-RV05: retry accounting, hierarchical reservations, concurrency and idempotency."""

from threading import Barrier, Thread

import pytest
from ra_support import make_family, used

from navora.contracts.budgets import ReworkOrigin
from navora.contracts.execution import BudgetKind
from navora.graph.retry import NoCharge, RetryEngine
from navora.identifiers import derive
from navora.ledger.store import PersistenceFailure
from navora.policy import Policy


@pytest.fixture
def family(ledger, run_id, intake):
    return make_family(ledger, run_id, intake)


@pytest.fixture
def retries(ledger):
    return RetryEngine(ledger, Policy())


def reserved_events(ledger, run_id):
    return [e for e in ledger.events(run_id) if e.type == "retry.reserved"]


def test_rv02_runtime_allows_exactly_three_retries_per_operation(
    ledger, run_id, family, retries
):
    parent, (a, b) = family
    op, other = derive("op"), derive("other-op")
    assert ledger.state(run_id).retry_counters == {}  # the initial attempt costs zero
    for ordinal in (1, 2, 3):
        reservation = retries.reserve_runtime(run_id, op, ordinal)
        assert reservation and reservation.round_key == f"runtime:{op}:{ordinal}"
    assert retries.reserve_runtime(run_id, op, 4) is None
    assert retries.exhausted(run_id, f"runtime:{op}:4") == (op,)
    state = ledger.state(run_id)
    assert list(state.retry_counters.values()) == [3]
    assert retries.reserve_runtime(run_id, other, 1) is not None  # its own scope
    assert used(ledger, run_id, parent, a, b) == [0, 0, 0]  # never a spec debit


def test_rv02_model_correction_allows_exactly_two_per_invocation(
    ledger, run_id, family, retries
):
    execution = derive("execution")
    assert retries.reserve_correction(run_id, execution, 1)
    assert retries.reserve_correction(run_id, execution, 2)
    assert retries.reserve_correction(run_id, execution, 3) is None
    assert used(ledger, run_id, *family[1]) == [0, 0]
    # The same identity under another budget kind is a different counter.
    assert retries.reserve_runtime(run_id, execution, 1)
    assert sorted(ledger.state(run_id).retry_counters.values()) == [1, 2]


def test_rv02_specification_budget_is_shared_across_gates(
    ledger, run_id, family, retries
):
    _, (a, _) = family
    assert retries.reserve(run_id, "review-gate", (a,))
    assert retries.reserve(run_id, "test-gate", (a,))
    assert retries.reserve(run_id, "ci-gate", (a,)) is None
    assert used(ledger, run_id, a) == [2]


def test_rv02_technical_exhaustion_never_charges_specifications(
    ledger, run_id, family, retries
):
    op = derive("op")
    for ordinal in (1, 2, 3, 4):
        retries.reserve_runtime(run_id, op, ordinal)
    parent, (a, b) = family
    assert used(ledger, run_id, parent, a, b) == [0, 0, 0]


def test_rv02_diagnostic_rounds_stop_at_three(ledger, run_id, family):
    parent, _ = family
    ledger.record(
        run_id,
        "diagnosis.started",
        "d",
        {"diagnosis_id": derive("d"), "failure_stage": "INTEGRATE"},
        spec_id=parent,
    )
    for number in (1, 2, 3):
        ledger.record(
            run_id,
            "diagnosis.round_started",
            f"round{number}",
            {"diagnosis_id": str(derive("d")), "round": number},
        )
    with pytest.raises(ValueError):
        ledger.record(
            run_id,
            "diagnosis.round_started",
            "round4",
            {"diagnosis_id": str(derive("d")), "round": 4},
        )


def test_rv02_grants_stay_separate_from_automatic_counts(
    ledger, run_id, clock, family, retries
):
    _, (a, _) = family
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
    retries.grant(run_id, derive("d"))
    assert retries.reserve(run_id, "r3", (a,)).charges[0].grant_id == derive("d")
    state = ledger.state(run_id)
    assert state.spec(a).retries_used == 2  # automatic count untouched by the grant
    assert state.grants[str(derive("d"))].used == 1
    # A grant never extends runtime budgets.
    op = derive("op")
    for ordinal in (1, 2, 3, 4):
        last = retries.reserve_runtime(run_id, op, ordinal)
    assert last is None


@pytest.mark.parametrize(
    ("origin", "parent_charged", "children_charged"),
    [
        (ReworkOrigin.CHILD_GATE, 0, (1, 0)),
        (ReworkOrigin.INTEGRATION_CHILD, 1, (1, 1)),
        (ReworkOrigin.PARENT_ONLY, 1, (0, 0)),
    ],
)
def test_rv03_origin_decides_which_scopes_are_charged(
    ledger, run_id, family, retries, origin, parent_charged, children_charged
):
    parent, (a, b) = family
    children = {
        ReworkOrigin.CHILD_GATE: (a,),
        ReworkOrigin.INTEGRATION_CHILD: (a, b),
        ReworkOrigin.PARENT_ONLY: (),
    }[origin]
    assert retries.reserve_for(run_id, "round", origin, parent, children)
    assert used(ledger, run_id, parent, a, b) == [parent_charged, *children_charged]


def test_rv03_diagnosis_and_infrastructure_charge_nothing(
    ledger, run_id, family, retries
):
    parent, _ = family
    head = ledger.head(run_id)
    result = retries.reserve_for(
        run_id, "diag", ReworkOrigin.DIAGNOSIS_OR_INFRASTRUCTURE, parent, ()
    )
    assert result == NoCharge(round_key="diag")
    assert ledger.head(run_id) == head and used(ledger, run_id, parent) == [0]


def test_rv03_invalid_scope_shapes_are_rejected(run_id, family, retries):
    parent, (a, b) = family
    with pytest.raises(ValueError):
        retries.reserve_for(run_id, "bad", ReworkOrigin.CHILD_GATE, parent, (a, b))
    with pytest.raises(ValueError):
        retries.reserve_for(run_id, "bad", ReworkOrigin.PARENT_ONLY, parent, (a,))


def test_rv03_exhausted_scope_denies_everything_with_no_partial_debit(
    ledger, run_id, family, retries
):
    parent, (a, b) = family
    retries.reserve(run_id, "r1", (a,))
    retries.reserve(run_id, "r2", (a,))
    before = used(ledger, run_id, parent, a, b)
    assert (
        retries.reserve_for(
            run_id, "integration", ReworkOrigin.INTEGRATION_CHILD, parent, (a, b)
        )
        is None
    )
    assert used(ledger, run_id, parent, a, b) == before == [0, 2, 0]
    assert retries.exhausted(run_id, "integration") == (a,)
    assert len(reserved_events(ledger, run_id)) == 2


def run_threads(targets):
    barrier = Barrier(len(targets))
    results = [None] * len(targets)

    def worker(index, target):
        barrier.wait()
        try:
            results[index] = target()
        except Exception as error:  # noqa: BLE001 - surfaced by the assertions
            results[index] = error

    threads = [Thread(target=worker, args=(i, t)) for i, t in enumerate(targets)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return results


@pytest.mark.parametrize("shared_engine", [True, False])
def test_rv04_one_remaining_retry_is_won_by_exactly_one_thread(
    ledger, run_id, family, retries, shared_engine
):
    _, (a, _) = family
    retries.reserve(run_id, "first", (a,))
    engines = [
        retries if shared_engine else RetryEngine(ledger, Policy()) for _ in range(6)
    ]
    results = run_threads(
        [
            lambda e=e, n=n: e.reserve(run_id, f"race{n}", (a,))
            for n, e in enumerate(engines)
        ]
    )
    assert [r for r in results if isinstance(r, Exception)] == []
    assert sum(r is not None for r in results) == 1
    assert used(ledger, run_id, a) == [2]


def test_rv04_runtime_counter_is_never_oversubscribed(ledger, run_id, family):
    op = derive("op")
    results = run_threads(
        [
            lambda n=n: RetryEngine(ledger, Policy()).reserve_runtime(run_id, op, n)
            for n in range(1, 9)
        ]
    )
    assert [r for r in results if isinstance(r, Exception)] == []
    assert sum(r is not None for r in results) == 3
    assert list(ledger.state(run_id).retry_counters.values()) == [3]


def test_rv04_overlapping_hierarchical_requests_never_partially_commit(
    ledger, run_id, family, retries
):
    parent, (a, b) = family
    retries.reserve(run_id, "parent-use", (parent,))  # one parent retry left
    results = run_threads(
        [
            lambda: RetryEngine(ledger, Policy()).reserve(run_id, "x", (parent, a)),
            lambda: RetryEngine(ledger, Policy()).reserve(run_id, "y", (parent, b)),
        ]
    )
    assert [r for r in results if isinstance(r, Exception)] == []
    assert sum(r is not None for r in results) == 1
    winner_child = a if results[0] is not None else b
    loser_child = b if winner_child == a else a
    assert used(ledger, run_id, parent, winner_child, loser_child) == [2, 1, 0]


def test_rv04_stale_rereads_are_bounded_and_authorize_nothing(
    ledger, run_id, family, retries
):
    _, (a, _) = family
    snapshot = ledger.state(run_id)
    RetryEngine(ledger, Policy()).reserve(run_id, "winner", (a,))
    behind = RetryEngine(ledger, Policy())
    calls = []

    def stale(_run_id):
        calls.append(1)
        return snapshot

    behind.ledger = type(
        "Stale",
        (),
        {"state": staticmethod(stale), "record": ledger.record, "clock": ledger.clock},
    )()
    with pytest.raises(PersistenceFailure):
        behind.reserve(run_id, "loser", (a,))
    assert 1 < len(calls) <= 5 and used(ledger, run_id, a) == [1]


def test_rv04_reservation_write_failure_authorizes_nothing(
    ledger, run_id, family, retries, monkeypatch
):
    parent, (a, b) = family
    head = ledger.head(run_id)

    def broken(*args, **kwargs):
        raise PersistenceFailure("disk gone")

    monkeypatch.setattr(ledger, "record", broken)
    with pytest.raises(PersistenceFailure):
        retries.reserve(run_id, "r", (parent, a, b))
    with pytest.raises(PersistenceFailure):
        retries.reserve_runtime(run_id, derive("op"), 1)
    monkeypatch.undo()
    assert ledger.head(run_id) == head
    assert used(ledger, run_id, parent, a, b) == [0, 0, 0]
    assert ledger.state(run_id).retry_counters == {}


def test_rv05_duplicate_request_returns_the_prior_reservation_without_a_debit(
    ledger, run_id, family, retries
):
    _, (a, _) = family
    first = retries.reserve(run_id, "r1", (a,))
    assert RetryEngine(ledger, Policy()).reserve(run_id, "r1", (a,)) == first
    assert retries.reserve_runtime(run_id, derive("op"), 1) == retries.reserve_runtime(
        run_id, derive("op"), 1
    )
    assert used(ledger, run_id, a) == [1]
    assert list(ledger.state(run_id).retry_counters.values()) == [1]


def test_rv05_conflicting_identity_reuse_fails_closed(ledger, run_id, family, retries):
    parent, (a, b) = family
    retries.reserve(run_id, "r1", (a,))
    with pytest.raises(PersistenceFailure):
        retries.reserve(run_id, "r1", (a, b))
    with pytest.raises(PersistenceFailure):
        retries.reserve(run_id, "r1", (b,))
    key = f"runtime:{derive('op')}:1"
    retries.reserve_runtime(run_id, derive("op"), 1)
    with pytest.raises(PersistenceFailure):  # same key, different kind
        retries._reserve(run_id, key, ((BudgetKind.MODEL_CORRECTION, derive("op")),))
    assert used(ledger, run_id, parent, a, b) == [0, 1, 0]


def test_rv05_a_new_failure_is_charged_separately_and_nothing_resets(
    ledger, run_id, family, retries
):
    _, (a, _) = family
    retries.reserve(run_id, "failure-1", (a,))
    fresh = RetryEngine(
        ledger, Policy()
    )  # a context reset: counters come from the ledger
    assert fresh.reserve(run_id, "failure-2", (a,))
    assert fresh.reserve(run_id, "failure-3", (a,)) is None
    assert used(ledger, run_id, a) == [2]


@pytest.mark.parametrize("ordinal", [0, -1])
def test_rv05_retries_are_numbered_from_one(run_id, family, retries, ordinal):
    with pytest.raises(ValueError):
        retries.reserve_runtime(run_id, derive("op"), ordinal)
    with pytest.raises(ValueError):
        retries.reserve_correction(run_id, derive("op"), ordinal)


def test_rv05_a_spec_id_is_not_a_runtime_scope(run_id, family, retries):
    _, (a, _) = family
    with pytest.raises(ValueError, match="charges specification scopes"):
        retries.reserve_runtime(run_id, a, 1)
