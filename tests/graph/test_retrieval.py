"""Offloaded context stays retrievable, and only inside its own specification."""

from uuid import uuid4

import pytest
from helpers import archived_event, initialize_root

from navora.contracts.execution import ToolStatus
from navora.policy import Policy
from navora.tools.contracts import Actor, ToolCall, ToolContext, ToolRegistry
from navora.tools.engine import ToolEngine
from navora.tools.retrieval import retrieval_tools


@pytest.mark.parametrize("own_scope", [True, False])
def test_artifacts_are_scoped(ledger, run_id, intake, tmp_path, own_scope):
    spec_id = initialize_root(ledger, run_id, intake)
    owner = spec_id if own_scope else uuid4()
    event = archived_event(
        ledger, run_id, owner, "context.compacted", "k", {}, evidence=("a long log",)
    )
    engine = ToolEngine(ledger, ToolRegistry(retrieval_tools(ledger)), Policy())
    context = ToolContext(
        run_id=run_id, spec_id=spec_id, actor=Actor.BUILDER, repository=tmp_path
    )
    result = engine.execute(
        context,
        ToolCall(
            call_id="c", name="read_artifact", arguments={"ref": event.evidence_refs[0]}
        ),
        operation_key="k",
    )
    if own_scope:
        assert result.output["content"] == "a long log"
    else:
        assert result.status == ToolStatus.FAILED and result.output is None
