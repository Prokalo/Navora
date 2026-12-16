"""O-11: integration attempts are their own typed lineage with an explicitly pinned base."""

import gzip
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest
from factory import THREE, Factory
from pydantic import ValidationError

from navora.contracts.events import Event
from navora.contracts.execution import IntegrationAttemptState, integration_attempt_id
from navora.contracts.state import Status
from navora.identifiers import derive
from navora.ledger.projection import evolve


def l3(tmp_path):
    factory = Factory(tmp_path, score=90, children=THREE)
    done = factory.finish(factory.start())
    root = factory.spec(done, "root").spec_id
    return factory, done, root, factory.runtime.run_services(done.run_id)


def checkpoint_on(factory, done, attempt):
    """The run's last checkpoint, recorded again inside `attempt`."""
    last = factory.state(done).integrations[-1]
    return last.model_copy(update={"attempt_id": attempt.attempt_id})


def used(factory, done, root) -> int:
    """Integration attempts the Master Graph already made: the next sequence follows them."""
    return len(factory.state(done).integration_attempts_for(root))


def record_checkpoint(services, done, checkpoint, key="found"):
    services.record(
        done.run_id,
        "integration.checkpointed",
        key,
        {"checkpoint": checkpoint},
        spec_id=checkpoint.parent_spec_id,
    )


def test_an_attempt_is_identified_by_run_parent_base_and_sequence(tmp_path):
    factory, done, root, services = l3(tmp_path)
    n = used(factory, done, root) + 1
    attempt = services.start_integration(done.run_id, root, "main")
    assert (attempt.sequence, attempt.base_commit, attempt.status) == (
        n,
        "main",
        Status.RUNNING,
    )
    assert attempt.attempt_id == integration_attempt_id(done.run_id, root, "main", n)
    assert factory.state(done).current_integration(root) == attempt
    # Starting again resumes the open attempt; another base while it is open is refused.
    assert services.start_integration(done.run_id, root, "main") == attempt
    with pytest.raises(ValueError, match="another base"):
        services.start_integration(done.run_id, root, "other")


def test_integration_attempts_never_join_the_parent_rework_lineage(tmp_path):
    factory, done, root, services = l3(tmp_path)
    before = factory.state(done)
    n = used(factory, done, root)
    first = services.start_integration(done.run_id, root, "main")
    record_checkpoint(services, done, checkpoint_on(factory, done, first))
    commit = before.integrations[-1].integrated_commit
    finished = services.finish_integration(done.run_id, first, Status.COMPLETED, commit)
    assert finished.integrated_commit == commit and finished.finished_at
    second = services.start_integration(done.run_id, root, "rebased")
    after = factory.state(done)
    assert second.sequence == n + 2 and second.attempt_id != first.attempt_id
    assert after.attempts_for(root) == before.attempts_for(root)
    assert after.spec(root).retries_used == before.spec(root).retries_used
    assert str(second.attempt_id) not in after.attempts
    assert [item.base_commit for item in after.integration_attempts_for(root)][n:] == [
        "main",
        "rebased",
    ]


def test_the_pinned_base_and_identity_cannot_change(tmp_path):
    _, done, root, services = l3(tmp_path)
    attempt = services.start_integration(done.run_id, root, "main")
    with pytest.raises(ValidationError):
        attempt.base_commit = "other"  # type: ignore[misc]
    with pytest.raises(ValidationError, match="identified"):
        evolve(attempt, base_commit="other")
    with pytest.raises(ValidationError, match="identified"):
        IntegrationAttemptState(
            **{**attempt.model_dump(), "attempt_id": derive("forged")}
        )
    with pytest.raises(ValidationError, match="integrated commit"):
        evolve(attempt, status=Status.COMPLETED, finished_at=attempt.started_at)


def test_terminal_attempts_are_immutable_and_complete_on_their_own_checkpoint(
    tmp_path,
):
    factory, done, root, services = l3(tmp_path)
    attempt = services.start_integration(done.run_id, root, "main")
    head = factory.runtime.ledger.head(done.run_id)
    with pytest.raises(ValueError, match="own checkpoints"):
        services.finish_integration(done.run_id, attempt, Status.COMPLETED, "unknown")
    assert factory.runtime.ledger.head(done.run_id) == head
    services.finish_integration(done.run_id, attempt, Status.FAILED)
    with pytest.raises(ValueError, match="immutable"):
        services.record(
            done.run_id,
            "integration.attempt_finished",
            "again",
            {
                "attempt_id": attempt.attempt_id,
                "status": Status.CANCELLED,
                "integrated_commit": None,
            },
            spec_id=root,
        )


def test_a_checkpoint_names_the_open_integration_attempt_and_its_base(tmp_path):
    factory, done, root, services = l3(tmp_path)
    rework = factory.state(done).attempts_for(factory.spec(done, "db").spec_id)[-1]
    attempt = services.start_integration(done.run_id, root, "main")
    checkpoint = checkpoint_on(factory, done, attempt)
    for wrong in (
        checkpoint.model_copy(update={"attempt_id": rework.attempt_id}),
        checkpoint.model_copy(update={"base_commit": "elsewhere"}),
    ):
        with pytest.raises(ValueError, match="open integration attempt"):
            record_checkpoint(services, done, wrong, key=str(wrong.attempt_id))
    record_checkpoint(services, done, checkpoint)
    assert factory.state(done).integrations[-1].attempt_id == attempt.attempt_id


def test_only_an_l3_parent_integrates(tmp_path):
    factory = Factory(tmp_path)
    done = factory.finish(factory.start())
    services = factory.runtime.run_services(done.run_id)
    with pytest.raises(ValueError, match="L3"):
        services.start_integration(
            done.run_id, factory.spec(done, "root").spec_id, "main"
        )


def test_attempts_replay_from_the_log(tmp_path):
    factory, done, root, services = l3(tmp_path)
    n = used(factory, done, root)
    attempt = services.start_integration(done.run_id, root, "main")
    services.finish_integration(done.run_id, attempt, Status.CANCELLED)
    services.start_integration(done.run_id, root, "main")
    ledger = factory.runtime.ledger
    assert ledger.replay(done.run_id) == ledger.state(done.run_id)
    assert len(ledger.replay(done.run_id).integration_attempts) == n + 2


def test_an_old_ledger_without_integration_attempts_still_replays(tmp_path):
    dump = gzip.decompress(
        (Path(__file__).parent / "fixtures" / "legacy_ledger_v1.sql.gz").read_bytes()
    ).decode()
    with sqlite3.connect(tmp_path / "navora.db") as db:
        db.executescript(dump)
    factory = Factory(tmp_path, clock=lambda: datetime(2026, 1, 1, tzinfo=UTC))
    ledger = factory.runtime.ledger
    for run_id in ledger.run_ids():
        state = ledger.replay(run_id)
        assert state.integration_attempts == {}
        assert all(item.attempt_id is None for item in state.integrations)


def test_the_event_envelope_checks_the_attempt_against_its_scope():
    run_id, parent = derive("run"), derive("parent")
    attempt = IntegrationAttemptState(
        attempt_id=integration_attempt_id(run_id, parent, "main", 1),
        run_id=run_id,
        parent_spec_id=parent,
        base_commit="main",
        sequence=1,
        status=Status.RUNNING,
        started_at=datetime(2026, 1, 1, tzinfo=UTC),
    )
    fields = {
        "schema_version": 2,
        "event_type": "integration.attempt_started",
        "run_id": run_id,
        "project_id": derive("project"),
        "correlation_id": derive("correlation"),
        "spec_id": parent,
        "attempt_id": attempt.attempt_id,
        "payload": {"attempt": attempt},
    }
    assert Event.emit(**fields).payload.attempt == attempt
    for wrong in (
        {"attempt_id": derive("other")},
        {"spec_id": derive("other")},
        {"event_type": "integration.attempt_finished"},
    ):
        with pytest.raises(ValidationError, match="contradicts"):
            Event.emit(**{**fields, **wrong})
