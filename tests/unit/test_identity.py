from uuid import uuid1, uuid4

import pytest
from pydantic import ValidationError

from navora.contracts.identity import (
    AgentIdentity,
    ExecutionIdentity,
    InvocationEventIdentity,
    ProjectIdentity,
    RunIdentity,
    SpecIdentity,
    TaskIdentity,
)


def test_child_retry_and_event_correlation():
    project = ProjectIdentity.create()
    run = RunIdentity.start(project)
    root = SpecIdentity.root(run)
    child = SpecIdentity.child(root)
    task = TaskIdentity.for_spec(child)
    agent = AgentIdentity.register()
    first = ExecutionIdentity.invoke(task, agent)
    retry = ExecutionIdentity.invoke(task, agent)
    failure_event = InvocationEventIdentity.emit(first)
    completion_event = InvocationEventIdentity.emit(retry)
    other_event = InvocationEventIdentity.emit(retry)

    assert root.parent_spec_id is None
    assert child.spec_id != root.spec_id
    assert child.parent_spec_id == root.spec_id
    assert child.run_id == root.run_id == run.run_id
    assert child.project_id == root.project_id == project.project_id
    assert first.execution_id != retry.execution_id
    for execution in (first, retry):
        assert (
            execution.model_dump(exclude={"agent_id", "execution_id"})
            == task.model_dump()
        )
        assert execution.agent_id == agent.agent_id
    assert (
        len({failure_event.event_id, completion_event.event_id, other_event.event_id})
        == 3
    )
    for event, execution in (
        (failure_event, first),
        (completion_event, retry),
        (other_event, retry),
    ):
        assert event.model_dump(exclude={"event_id"}) == execution.model_dump()


def test_round_trip_preserves_all_ids_without_allocating(monkeypatch):
    project = ProjectIdentity.create()
    run = RunIdentity.start(project)
    root = SpecIdentity.root(run)
    child = SpecIdentity.child(root)
    task = TaskIdentity.for_spec(child)
    agent = AgentIdentity.register()
    execution = ExecutionIdentity.invoke(task, agent)
    event = InvocationEventIdentity.emit(execution)

    def unexpected_allocation():
        pytest.fail("Validation or serialization generated a UUID")

    monkeypatch.setattr("navora.contracts.identity.uuid4", unexpected_allocation)
    for identity in (project, run, root, child, task, agent, execution, event):
        cls = type(identity)
        assert cls.model_validate(identity.model_dump()) == identity
        assert cls.model_validate_json(identity.model_dump_json()) == identity
    assert all(value.version == 4 for value in event.model_dump().values())


@pytest.mark.parametrize("bad", ["invalid-uuid", uuid1()])
@pytest.mark.parametrize("field", list(InvocationEventIdentity.model_fields))
def test_all_fields_validate_uuid4(field, bad):
    ids = {name: uuid4() for name in InvocationEventIdentity.model_fields}
    ids[field] = bad
    with pytest.raises(ValidationError, match=field):
        InvocationEventIdentity.model_validate(ids)


def test_only_parent_is_nullable_and_ids_are_required():
    ids = {name: uuid4() for name in InvocationEventIdentity.model_fields}
    for field in ids.keys() - {"parent_spec_id"}:
        with pytest.raises(ValidationError, match=field):
            InvocationEventIdentity.model_validate(ids | {field: None})
        with pytest.raises(ValidationError, match=field):
            InvocationEventIdentity.model_validate(
                {key: value for key, value in ids.items() if key != field}
            )
    assert (
        InvocationEventIdentity.model_validate(
            ids | {"parent_spec_id": None}
        ).parent_spec_id
        is None
    )


def test_identity_is_frozen_and_rejects_self_parent():
    root = SpecIdentity.root(RunIdentity.start(ProjectIdentity.create()))

    with pytest.raises(ValidationError, match="frozen"):
        root.spec_id = uuid4()

    with pytest.raises(ValidationError, match="cannot be its own parent"):
        SpecIdentity.model_validate(
            root.model_dump() | {"parent_spec_id": root.spec_id}
        )

    with pytest.raises(ValidationError, match="extra"):
        SpecIdentity.model_validate(root.model_dump() | {"retry_count": 1})
