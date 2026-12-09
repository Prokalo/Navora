from uuid import uuid4

import pytest
from pydantic import ValidationError

from navora.contracts.agent import (
    AgentInput,
    AgentResult,
    ReviewerInput,
    ReviewerOutput,
    Workspace,
)
from navora.contracts.identity import ExecutionIdentity
from navora.contracts.state import ChildSpec, validate_children


def invocation():
    return ExecutionIdentity(
        project_id=uuid4(),
        run_id=uuid4(),
        spec_id=uuid4(),
        parent_spec_id=None,
        task_id=uuid4(),
        agent_id=uuid4(),
        execution_id=uuid4(),
    )


def test_review_rejection_is_a_successful_execution(tmp_path):
    identity = invocation()
    request = AgentInput(
        identity=identity,
        role="reviewer",
        workspace=Workspace(path=tmp_path),
        payload=ReviewerInput(
            artifacts=(), success_criteria=("Pass tests",), original_objective="Test"
        ),
    )
    result = AgentResult(
        identity=identity,
        role="reviewer",
        status="COMPLETED",
        output=ReviewerOutput(approved=False),
    )
    actual = AgentResult.model_validate_json(result.model_dump_json()).validate_for(
        request
    )
    assert actual.output.approved is False
    with pytest.raises(ValueError, match="different invocation"):
        actual.validate_for(request.model_copy(update={"identity": invocation()}))
    with pytest.raises(ValidationError, match="match agent role"):
        AgentInput.model_validate({**request.model_dump(), "role": "builder"})
    with pytest.raises(ValidationError, match="matching output"):
        AgentResult.model_validate({**result.model_dump(), "role": "builder"})


@pytest.mark.parametrize("count", [0, 1, 4])
def test_child_decomposition_reuses_contract(count):
    parent = uuid4()
    children = []
    for index in range(count):
        children.append(
            ChildSpec(
                spec_id=uuid4(),
                parent_spec_id=parent,
                spec_name=f"Child {index}",
                specification="Implement scope",
                complexity_level="L1",
                dependency_ids=(children[-1].spec_id,) if children else (),
            )
        )
    validate_children(parent, tuple(children))
    if children:
        with pytest.raises(ValueError, match="lineage"):
            validate_children(uuid4(), tuple(children))
