import sqlite3
from collections import Counter

import pytest
from factory import INTEGRATION, THREE, Factory

from navora.contracts.state import Status
from navora.graph.recovery import ReconciliationBlocked, RunLocked, run_lock
from navora.ledger.store import IntegrityFailure

MUTATIONS = {
    "run_tests",
    "run_targeted_test",
    "merge_child",
    "push_branch",
    "create_pull_request",
    "merge_pull_request",
    "deploy",
}


class Crash(BaseException):
    """Process death: nothing in the runtime may catch it."""


class CrashAt:
    def __init__(self, at):
        self.at, self.seen = at, []

    def __call__(self, point):
        self.seen.append(point)
        if len(self.seen) == self.at:
            raise Crash(point)


SCENARIOS = {
    "l2_rework": {
        "score": 60,
        "scripts": {"review:root": [False], "tests:root": [False]},
    },
    "l3_diagnosis": {
        "score": 90,
        "children": THREE[:2],
        "scripts": {
            "integration:api": [False],
            "diagnose": [{**INTEGRATION, "failures": [["api"]]}],
        },
    },
    # `db` is reworked; `api` fails revalidation and is reworked; `ui` is revalidated.
    "l3_revalidation": {
        "score": 90,
        "children": THREE,
        "scripts": {
            "integration:ui": [False],
            "diagnose": [{**INTEGRATION, "failures": [["db"]]}],
            "tests:api": [True, False],
        },
    },
}


FAILING = {
    "l3_diagnosis",
    "l3_revalidation",
}  # their runs record an integration failure


def drive(factory, crash=None):
    """Run to completion, restarting the process whenever it dies."""
    outcome = None
    while outcome is None or outcome.pending:
        try:
            if outcome is None:
                run_ids = factory.runtime.ledger.run_ids()
                outcome = (
                    factory.runtime.resume(run_ids[0]) if run_ids else factory.start()
                )
            else:
                outcome = factory.reply(outcome)
        except Crash:
            factory.restart(crash=lambda point: None)
            outcome = None
    return outcome


def summary(factory, outcome):
    state = factory.state(outcome)
    return {
        "status": outcome.status,
        "retries": sorted(
            (spec.spec_name, spec.retries_used) for spec in state.specs.values()
        ),
        "attempts": sorted(
            (state.spec(item.spec_id).spec_name, item.number, item.status.value)
            for item in state.attempts.values()
        ),
        "effects": Counter(
            item for item in factory.world.performed if item.split(":")[0] in MUTATIONS
        ),
        "decisions": len(state.decisions),
        "reservations": len(state.reservations),
        "integrations": len(state.integrations),
        "notifications": sorted(item.kind for item in factory.transport.sent),
    }


@pytest.mark.parametrize("scenario", SCENARIOS)
def test_crashing_at_every_boundary_changes_nothing(tmp_path, scenario):
    counter = CrashAt(0)
    baseline_dir = tmp_path / "baseline"
    baseline_dir.mkdir()
    baseline = Factory(baseline_dir, crash=counter, **SCENARIOS[scenario])
    done = drive(baseline)
    expected = summary(baseline, done)
    assert expected["status"] == Status.COMPLETED
    kinds = {point.split(":")[0] for point in counter.seen}
    # A recorded integration failure must exercise the failure-write crash window.
    required = {
        "before_execution",
        "after_effect",
        "after_result",
        "after_model",
        "before_checkpoint",
    }
    # Declared by the scenario, not read from the event whose absence it must catch.
    if scenario in FAILING:
        required.add("integration_failed")
        assert baseline.events(done, "integration.failed")
        assert "integration_failed:recorded" in counter.seen
    else:
        assert not baseline.events(done, "integration.failed")
    assert kinds == required
    assert max(expected["effects"].values()) >= 1

    for number, point in enumerate(counter.seen, start=1):
        directory = tmp_path / str(number)
        directory.mkdir()
        crash = CrashAt(number)
        factory = Factory(directory, crash=crash, **SCENARIOS[scenario])
        outcome = drive(factory)
        assert len(crash.seen) == number, "the crash did not happen"
        actual = summary(factory, outcome)
        assert actual == expected, f"crash {number} at {point}"
        factory.runtime.ledger.replay(outcome.run_id)


def test_state_rebuilds_from_events_alone(tmp_path):
    factory = Factory(
        tmp_path,
        score=90,
        children=THREE,
        scripts={
            "integration:ui": [False],
            "diagnose": [{**INTEGRATION, "failures": [["api"]]}],
        },
    )
    done = factory.finish(factory.start())
    expected = factory.state(done)
    with sqlite3.connect(factory.runtime.ledger.path) as db:
        db.execute("DELETE FROM projections")
    factory.restart()
    assert factory.runtime.ledger.rebuild(done.run_id) == expected
    with sqlite3.connect(factory.runtime.ledger.path) as db:
        db.execute("DELETE FROM projections")
    assert factory.runtime.reconcile(done.run_id).projection_rebuilt
    # Reconciliation appends only its own audit event.
    ignored = {"cursor", "run"}
    assert factory.state(done).model_dump(exclude=ignored) == expected.model_dump(
        exclude=ignored
    )
    assert (
        expected.attempts
        and expected.readiness
        and expected.reservations
        and expected.decisions
    )
    assert expected.operations and expected.integrations and expected.config_version


def test_ledger_and_checkpoints_share_one_database(tmp_path):
    factory = Factory(tmp_path)
    factory.start()
    with sqlite3.connect(tmp_path / "navora.db") as db:
        tables = {
            row[0]
            for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert {"event_log", "projections", "evidence", "checkpoints", "writes"} <= tables


def truncate_log(factory, run_id, keep):
    with sqlite3.connect(factory.runtime.ledger.path) as db:
        db.execute("DROP TRIGGER event_log_no_delete")
        db.execute("DELETE FROM event_log WHERE sequence > ?", (keep,))


def test_projection_ahead_of_the_log_blocks(tmp_path):
    factory = Factory(tmp_path)
    waiting = factory.start()
    truncate_log(factory, waiting.run_id, 5)
    with pytest.raises(ReconciliationBlocked):
        factory.restart().resume(waiting.run_id)


def test_checkpoint_ahead_of_the_log_blocks(tmp_path):
    factory = Factory(tmp_path)
    waiting = factory.start()
    truncate_log(factory, waiting.run_id, 5)
    factory.runtime.ledger.rebuild(waiting.run_id)
    with pytest.raises(ReconciliationBlocked, match="checkpoint"):
        factory.restart().resume(waiting.run_id)


def test_missing_evidence_blocks(tmp_path):
    factory = Factory(tmp_path)
    waiting = factory.start()
    with sqlite3.connect(factory.runtime.ledger.path) as db:
        db.execute("DELETE FROM evidence")
    with pytest.raises(IntegrityFailure):
        factory.restart().resume(waiting.run_id)
    assert factory.count("merge_pull_request") == 0


def test_unverifiable_merge_pauses_instead_of_repeating(tmp_path):
    factory = Factory(tmp_path)
    waiting = factory.start()
    original = factory.world.perform

    def die_after_merge(name, context, arguments):
        result = original(name, context, arguments)
        if name == "merge_pull_request":
            raise Crash(name)
        return result

    factory.world.perform = die_after_merge
    with pytest.raises(Crash):
        factory.reply(waiting)
    factory.world.perform = original
    factory.world.verify = (
        lambda name, context, arguments: None
    )  # reality cannot be established
    outcome = factory.restart().resume(waiting.run_id)
    assert outcome.status == Status.PAUSED
    assert factory.restart().resume(waiting.run_id).status == Status.PAUSED
    assert factory.count("merge_pull_request") == 1 and factory.count("deploy") == 0


def test_only_one_executor_may_own_a_run(tmp_path):
    factory = Factory(tmp_path)
    waiting = factory.start()
    with (
        run_lock(factory.runtime.ledger.path, waiting.run_id),
        pytest.raises(RunLocked),
    ):
        factory.runtime.resume(waiting.run_id)


def test_a_run_keeps_its_pinned_configuration(tmp_path):
    factory = Factory(tmp_path)
    waiting = factory.start()
    factory.restart().policy = factory.runtime.policy.restrict(max_steps=1)
    assert (
        factory.runtime.pinned_policy(
            waiting.run_id
        ).factory.execution_defaults.max_steps
        == 10
    )
    assert (
        factory.finish(factory.runtime.resume(waiting.run_id)).status
        == Status.COMPLETED
    )


def test_startup_recovers_only_unfinished_runs(tmp_path):
    factory = Factory(tmp_path)
    done = factory.finish(factory.start())
    waiting = factory.start()
    assert [item.run_id for item in factory.restart().recover()] == [waiting.run_id]
    assert done.status == Status.COMPLETED
