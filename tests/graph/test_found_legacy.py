"""Decision 4: a ledger without `config.pinned` is read, never executed."""

from uuid import uuid4

import pytest
from factory import Factory
from helpers import archived_event

from navora.contracts.state import (
    AcceptanceCriterion,
    Action,
    ErrorCategory,
    Requirement,
    Status,
)
from navora.graph.diagnostic import DiagnosticGraph
from navora.graph.master import MasterGraph
from navora.graph.spec import SpecGraph
from navora.human import HumanReply
from navora.ledger.projection import UnpinnedConfiguration


@pytest.fixture
def legacy(tmp_path):
    """A run recorded before configurations were pinned: created, nothing more."""
    factory = Factory(tmp_path)
    runtime = factory.runtime
    intake = runtime.intake(
        project_id=uuid4(),
        spec_name="root",
        objective="Add billing",
        requirements=(Requirement(key="R1", text="Bill customers"),),
        acceptance_criteria=(
            AcceptanceCriterion(key="A1", text="It works", requirement_keys=("R1",)),
        ),
    )
    archived_event(
        runtime.ledger,
        intake.identity.run_id,
        None,
        "run.created",
        "run",
        {"project_id": intake.identity.project_id, "intake": intake},
    )
    return factory, intake


def unchanged(factory, run_id, head):
    return (
        factory.runtime.ledger.head(run_id) == head
        and not factory.world.performed
        and not factory.world.invocations
    )


def refused(outcome) -> bool:
    return (
        outcome.status == Status.BLOCKED
        and outcome.error.code == "configuration_unpinned"
        and outcome.error.kind == ErrorCategory.AUTHORIZATION_DENIED
    )


def test_resume_reply_and_recovery_refuse_and_record_nothing(legacy):
    factory, intake = legacy
    runtime, run_id = factory.runtime, intake.identity.run_id
    head = runtime.ledger.head(run_id)
    assert refused(runtime.resume(run_id))
    reply = HumanReply(
        decision_id=uuid4(),
        project_id=intake.identity.project_id,
        run_id=run_id,
        spec_id=intake.spec_id,
        actor="owner",
        chat_id="chat",
        token="mock-token",
        action=Action.APPROVE,
    )
    assert refused(runtime.reply(reply))
    assert [refused(item) for item in runtime.recover()] == [True]
    with pytest.raises(UnpinnedConfiguration):
        runtime.reconcile(run_id)
    with pytest.raises(UnpinnedConfiguration):
        runtime.run_services(run_id)
    assert unchanged(factory, run_id, head)


def test_every_graph_entry_refuses_before_recording(legacy):
    factory, intake = legacy
    runtime, run_id = factory.runtime, intake.identity.run_id
    head = runtime.ledger.head(run_id)
    services = runtime.services(runtime.policy)
    with pytest.raises(UnpinnedConfiguration):
        SpecGraph(services).run(run_id, intake.spec_id)
    with pytest.raises(UnpinnedConfiguration):
        DiagnosticGraph(services).run(
            run_id,
            intake.spec_id,
            failure_stage="integration",
            commit_sha="c",
            key="k",
            request=None,  # type: ignore[arg-type]  # refused before it is read
            index=None,  # type: ignore[arg-type]
        )
    with pytest.raises(UnpinnedConfiguration):
        MasterGraph(services, runtime.checkpointer).graph.invoke(
            {"run_id": str(run_id)}, runtime._config(run_id)
        )
    assert unchanged(factory, run_id, head)


def test_inspection_still_works(legacy):
    factory, intake = legacy
    ledger, run_id = factory.runtime.ledger, intake.identity.run_id
    state = ledger.state(run_id)
    assert state.run.status == Status.RUNNING and state.config_version is None
    assert ledger.replay(run_id) == state == ledger.rebuild(run_id)
    assert [item.type for item in ledger.events(run_id)] == ["run.created"]


def test_a_pinned_run_is_unaffected(tmp_path):
    factory = Factory(tmp_path)
    done = factory.finish(factory.start())
    assert done.status == Status.COMPLETED and done.error is None
    assert factory.state(done).pinned_config_ref() == factory.runtime.policy.version
