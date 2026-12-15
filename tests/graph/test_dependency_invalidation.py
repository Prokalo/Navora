"""Readiness built on a reworked dependency is withdrawn, transitively, until revalidated."""

import pytest
from factory import INTEGRATION, THREE, Factory, child
from helpers import initialize_root

from navora.contracts.state import Action, Complexity, SpecState, Stage, Status
from navora.graph.retry import RetryEngine
from navora.graph.spec import SpecGraph
from navora.identifiers import derive
from navora.policy import Policy

# Ledger invariant ------------------------------------------------------------

# a <- b <- c <- e, d <- e, f is independent
GRAPH = {"a": (), "b": ("a",), "c": ("b",), "d": (), "e": ("c", "d"), "f": ()}


def grant(ledger, run_id, name, key=None, **data):
    ledger.record(
        run_id,
        "readiness.granted",
        key or f"{name}:grant",
        {"attempt_id": derive(name, "attempt"), **data},
        spec_id=derive(name),
    )


def withdraw(ledger, run_id, name, key="defect"):
    ledger.record(
        run_id,
        "readiness.invalidated",
        f"{name}:{key}",
        {"reason": "defect"},
        spec_id=derive(name),
    )


@pytest.fixture
def family(ledger, run_id, intake):
    root = initialize_root(ledger, run_id, intake, Complexity.L3)
    for name, needs in GRAPH.items():
        spec = SpecState(
            spec_id=derive(name),
            parent_spec_id=root,
            spec_name=name,
            complexity=Complexity.L1,
            current_stage=Stage.TEST,
            status=Status.RUNNING,
            branch_name=f"navora/{name}",
        )
        ledger.record(
            run_id,
            "spec.initialized",
            name,
            {
                "spec": spec,
                "child": {
                    "spec_id": spec.spec_id,
                    "parent_spec_id": root,
                    "spec_name": name,
                    "specification": name,
                    "complexity_level": "L1",
                    "dependency_ids": [derive(item) for item in needs],
                },
            },
            spec_id=spec.spec_id,
        )
    for name in GRAPH:
        attempt_id = derive(name, "attempt")
        ledger.record(
            run_id,
            "attempt.started",
            name,
            {"attempt_id": attempt_id, "trigger": "initial"},
            spec_id=derive(name),
        )
        ledger.record(
            run_id,
            "attempt.finished",
            name,
            {
                "attempt_id": attempt_id,
                "status": "COMPLETED",
                "commit_sha": f"{name}-1",
                "evidence_refs": ["t"],
            },
            spec_id=derive(name),
        )
        grant(ledger, run_id, name)
        ledger.record(
            run_id,
            "spec.transitioned",
            f"{name}:done",
            {"status": "COMPLETED"},
            spec_id=derive(name),
        )
    return root


def ready(ledger, run_id):
    return "".join(name for name in GRAPH if ledger.state(run_id).ready(derive(name)))


@pytest.mark.parametrize(
    ("source", "survivors"),
    [
        ("a", "df"),
        ("b", "adf"),
        ("c", "abdf"),
        ("d", "abcf"),
        ("e", "abcdf"),
        ("f", "abcde"),
    ],
)
def test_withdrawal_reaches_every_transitive_dependent_and_nothing_else(
    ledger, run_id, family, source, survivors
):
    withdraw(ledger, run_id, source)
    assert ready(ledger, run_id) == survivors
    state = ledger.state(run_id)
    for name in GRAPH:
        assert (
            state.spec(derive(name)).status == Status.COMPLETED
        )  # nothing is reopened or charged
        assert state.spec(derive(name)).retries_used == 0
        record = state.readiness[str(derive(name))]
        assert record.commit_sha == f"{name}-1"  # history is kept
        assert record.needs_revalidation == (name != source and name not in survivors)


def test_a_dependent_records_which_dependencies_changed(ledger, run_id, family):
    withdraw(ledger, run_id, "d")
    state = ledger.state(run_id)
    assert state.readiness[str(derive("e"))].stale_dependency_ids == (derive("d"),)
    withdraw(ledger, run_id, "a")
    assert set(
        ledger.state(run_id).readiness[str(derive("e"))].stale_dependency_ids
    ) == {derive("c"), derive("d")}


def test_revalidation_needs_ready_dependencies_and_new_evidence(ledger, run_id, family):
    withdraw(ledger, run_id, "a")
    with pytest.raises(ValueError, match="dependency"):
        grant(ledger, run_id, "c", "early", evidence_ref="rerun")
    with pytest.raises(
        ValueError, match="defect"
    ):  # the source itself needs new work, not a re-test
        grant(ledger, run_id, "a", "again", evidence_ref="rerun")


def test_a_stale_dependent_is_revalidated_on_the_same_commit(ledger, run_id, family):
    withdraw(ledger, run_id, "a")
    RetryEngine(ledger, Policy()).reserve(run_id, "fix-a", (derive("a"),))
    ledger.record(
        run_id,
        "attempt.started",
        "a2",
        {"attempt_id": derive("a", "second"), "trigger": "rework", "permit": "fix-a"},
        spec_id=derive("a"),
    )
    ledger.record(
        run_id,
        "attempt.finished",
        "a2",
        {
            "attempt_id": derive("a", "second"),
            "status": "COMPLETED",
            "commit_sha": "a-2",
            "evidence_refs": ["t"],
        },
        spec_id=derive("a"),
    )
    ledger.record(
        run_id,
        "readiness.granted",
        "a2",
        {"attempt_id": derive("a", "second")},
        spec_id=derive("a"),
    )
    assert (
        ready(ledger, run_id) == "adf"
    )  # a new upstream version does not revalidate anyone by itself
    with pytest.raises(ValueError, match="new test evidence"):
        grant(ledger, run_id, "b", "no-evidence")
    grant(ledger, run_id, "b", "revalidated", evidence_ref="rerun")
    record = ledger.state(run_id).readiness[str(derive("b"))]
    assert (
        record.ready
        and record.commit_sha == "b-1"
        and record.evidence_refs == ("t", "rerun")
    )
    assert [item.commit_sha for item in record.dependency_versions] == ["a-2"]
    assert ready(ledger, run_id) == "abdf"


def test_a_defect_found_in_a_stale_dependent_cannot_be_retested_away(
    ledger, run_id, family
):
    withdraw(ledger, run_id, "a")
    withdraw(ledger, run_id, "b", "own-defect")
    record = ledger.state(run_id).readiness[str(derive("b"))]
    assert not record.needs_revalidation and record.invalidation_reason == "defect"


def test_replay_reaches_the_same_withdrawals(ledger, run_id, family):
    withdraw(ledger, run_id, "a")
    assert ledger.replay(run_id) == ledger.state(run_id)


# Running graphs --------------------------------------------------------------

# The integration of `ui` fails and the evidence blames `db`, the root of db <- api <- ui.
BLAME_DB = {
    "integration:ui": [False],
    "diagnose": [{**INTEGRATION, "failures": [["db"]]}],
}
RETURN = {
    "action": Action.RETURN_TO_BUILDER,
    "instructions": "Try again",
    "additional_retry_budget": 1,
}


def build(tmp_path, **scripts):
    return Factory(tmp_path, score=90, children=THREE, scripts={**BLAME_DB, **scripts})


def per_spec(factory, outcome, value):
    return [value(name) for name in ("db", "api", "ui")]


def attempts(factory, outcome):
    return per_spec(factory, outcome, lambda name: len(factory.attempts(outcome, name)))


def retries(factory, outcome):
    return per_spec(
        factory, outcome, lambda name: factory.spec(outcome, name).retries_used
    )


def readiness(factory, outcome, name):
    return factory.state(outcome).readiness[str(factory.spec(outcome, name).spec_id)]


def test_transitive_dependents_are_revalidated_without_new_attempts_or_retries(
    tmp_path,
):
    factory = build(tmp_path)
    done = factory.finish(factory.start())
    assert done.status == Status.COMPLETED
    assert attempts(factory, done) == [2, 1, 1] and retries(factory, done) == [1, 0, 0]
    for name, dependency in (("api", "db"), ("ui", "api")):
        record, upstream = readiness(factory, done, name), readiness(
            factory, done, dependency
        )
        assert record.ready and record.revision == 3  # granted, withdrawn, revalidated
        assert [item.commit_sha for item in record.dependency_versions] == [
            upstream.commit_sha
        ]
        # initial gate, after its merge, revalidation, after the re-merge
        assert factory.world.performed.count(f"run_tests:{name}") >= 3
    assert factory.world.performed.count("run_tests:db") == 4


def test_a_failed_revalidation_reworks_that_dependent_and_continues_downstream(
    tmp_path,
):
    factory = build(tmp_path, **{"tests:api": [True, False]})
    done = factory.finish(factory.start())
    assert done.status == Status.COMPLETED
    assert attempts(factory, done) == [2, 2, 1] and retries(factory, done) == [1, 1, 0]
    first, second = factory.attempts(done, "api")
    assert (
        first.status == Status.COMPLETED
        and second.previous_attempt_id == first.attempt_id
    )
    assert readiness(factory, done, "api").attempt_id == second.attempt_id
    (version,) = readiness(factory, done, "ui").dependency_versions
    assert version.attempt_id == second.attempt_id


def exhausted_revalidation(tmp_path):
    # api spends both automatic retries before it first succeeds, then fails revalidation.
    return build(tmp_path, **{"review:api": [False, False], "tests:api": [True, False]})


def test_a_failed_revalidation_without_budget_asks_a_human(tmp_path):
    factory = exhausted_revalidation(tmp_path)
    paused = factory.start()
    api = factory.spec(paused, "api")
    assert (
        paused.pending.type == "INTERVENTION" and paused.pending.spec_id == api.spec_id
    )
    assert api.status == Status.COMPLETED and retries(factory, paused) == [1, 2, 0]
    assert (
        not readiness(factory, paused, "api").ready
        and not readiness(factory, paused, "ui").ready
    )
    assert (
        factory.runtime.resume(paused.run_id).pending == paused.pending
    )  # asking again changes nothing
    done = factory.finish(factory.reply(paused, **RETURN))
    assert done.status == Status.COMPLETED
    assert attempts(factory, done) == [2, 4, 1] and retries(factory, done) == [1, 2, 0]
    assert factory.attempts(done, "api")[-1].trigger == "human_return"


def test_cancelling_after_a_failed_revalidation_keeps_history(tmp_path):
    factory = exhausted_revalidation(tmp_path)
    outcome = factory.reply(factory.start(), action=Action.CANCEL)
    assert (
        outcome.status == Status.PAUSED
        and factory.spec(outcome, "api").status == Status.COMPLETED
    )
    assert (
        not readiness(factory, outcome, "api").ready
        and factory.count("create_pull_request") == 0
    )


def test_dependents_are_withdrawn_even_when_the_rework_cannot_be_paid_for(tmp_path):
    factory = build(tmp_path, **{"review:db": [False, False]})
    paused = factory.start()
    assert paused.pending.spec_id == factory.spec(paused, "db").spec_id
    assert not any(
        per_spec(factory, paused, lambda name: readiness(factory, paused, name).ready)
    )
    assert (
        retries(factory, paused) == [2, 0, 0]
        and factory.spec(paused, "root").retries_used == 0
    )
    done = factory.finish(factory.reply(paused, **RETURN))
    assert done.status == Status.COMPLETED and attempts(factory, done) == [4, 1, 1]


def test_a_test_that_cannot_run_during_revalidation_halts_without_spending_a_retry(
    tmp_path,
):
    factory = build(tmp_path)
    original = factory.world.perform

    def fail_revalidation(name, context, arguments):
        if (
            name == "run_tests"
            and arguments.subject == "api"
            and factory.world.performed.count("run_tests:db") == 3
        ):
            raise RuntimeError("runner unavailable")
        return original(name, context, arguments)

    factory.world.perform = fail_revalidation
    outcome = factory.start()
    assert outcome.status == Status.PAUSED
    assert (
        outcome.pending.type == "RUNTIME_RECOVERY"
    )  # transient: a human may resume it
    assert retries(factory, outcome) == [1, 0, 0] and attempts(factory, outcome) == [
        2,
        1,
        1,
    ]


def test_independent_children_keep_their_readiness(tmp_path):
    factory = Factory(
        tmp_path,
        score=90,
        children=(child("db"), child("api", "db"), child("docs")),
        scripts={
            "integration:docs": [False],
            "diagnose": [{**INTEGRATION, "failures": [["db"]]}],
        },
    )
    done = factory.finish(factory.start())
    assert done.status == Status.COMPLETED
    assert (
        readiness(factory, done, "docs").revision == 1
        and readiness(factory, done, "api").revision == 3
    )


def test_a_dependent_reworked_once_is_revalidated_again_next_time(tmp_path):
    factory = Factory(
        tmp_path,
        score=90,
        children=THREE,
        scripts={
            "integration:ui": [False, False],
            "diagnose": [
                {**INTEGRATION, "nth": 1, "failures": [["db"]]},
                {**INTEGRATION, "nth": 2, "failures": [["db"]]},
            ],
            "tests:api": [True, False],
        },
    )
    done = factory.finish(factory.start())
    assert done.status == Status.COMPLETED
    assert attempts(factory, done) == [3, 2, 1] and retries(factory, done) == [2, 1, 0]
    assert (
        readiness(factory, done, "api").attempt_id
        == factory.attempts(done, "api")[-1].attempt_id
    )
    assert all(
        per_spec(factory, done, lambda name: readiness(factory, done, name).ready)
    )


def test_a_defect_found_elsewhere_is_not_reworked_by_the_spec_graph_on_its_own(
    tmp_path,
):
    factory = Factory(tmp_path, score=90, children=THREE)
    done = factory.finish(factory.start())
    db = factory.spec(done, "db")
    services = factory.runtime.services(factory.runtime.pinned_policy(done.run_id))
    services.record(
        done.run_id,
        "readiness.invalidated",
        "manual",
        {"reason": "defect"},
        spec_id=db.spec_id,
    )
    outcome = SpecGraph(services).run(done.run_id, db.spec_id)
    assert outcome.kind == "exhausted"
    assert attempts(factory, done) == [1, 1, 1] and retries(factory, done) == [0, 0, 0]
