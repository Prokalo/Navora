"""G5 stage 2 under the authorized-reads criterion, with the reads the live models made.

Each reviewer reads the specification and lists the artifacts, then reads an artifact from that
list before it answers. Each researcher reads its execution state, specification and artifacts before
it answers. The reads use the provider's TOOLS decision format; every other part is the stage-2 path
of test_g5_stage_two_run.py, including the real 35-completion and 2-judge limits.
"""

import json
import math

import test_g5_stage_two_run as base
from test_evaluation_activation import relay_operations  # noqa: F401 - shared fixture
from test_g5_stage_two_run import stage_two  # noqa: F401 - stage-2 fixture
from test_sb_supervision import sandbox  # noqa: F401 - shared fixture

from navora.evals import workflow_stage
from navora.evals.evaluators import trajectory_match
from navora.graph.models import NEVER

# One TOOLS decision per batch, in order. read_artifact takes its ref from the latest list_artifacts result.
READS = {
    "reviewer": (("get_specification", "list_artifacts"), ("read_artifact",)),
    "researcher": (("get_execution_state", "get_specification", "list_artifacts"),),
}


class ScriptedReads(base.Router):
    """The mock's FINAL answer, preceded by each role's reads in the same order the live models made them."""

    def __init__(self, adapter, oracle):
        super().__init__(adapter, oracle)
        self.batches_sent: dict = {}

    def complete(self, request, *, cancel=NEVER, seconds=math.inf):
        role = request.role.value
        batches = READS.get(role, ())
        sent = self.batches_sent.get(request.execution_id, 0)
        if sent == len(batches):
            return super().complete(request, cancel=cancel, seconds=seconds)
        self.batches_sent[request.execution_id] = sent + 1
        calls = [
            {
                "call_id": f"{request.execution_id}-{sent}-{index}",
                "name": name,
                "arguments_json": json.dumps(
                    {"ref": self._listed_ref(request)}
                    if name == "read_artifact"
                    else {}
                ),
            }
            for index, name in enumerate(batches[sent])
        ]
        base.STATE["calls"].append(
            {"role": role, "run": str(request.run_id), "seconds": seconds}
        )
        base.PENDING["reply"] = (request.role, None)
        base.PENDING["decision"] = {"kind": "TOOLS", "tool_calls": calls}
        try:
            return self.adapter.complete(request, cancel=cancel, seconds=seconds)
        finally:
            base.PENDING.clear()

    def _listed_ref(self, request):
        events = self.ledger.events(request.run_id)
        names = {
            event.operation_id: event.data["name"]
            for event in events
            if event.type == "tool.requested"
        }
        listed = [
            event
            for event in events
            if event.type == "tool.completed"
            and event.spec_id == request.spec_id
            and names.get(event.operation_id) == "list_artifacts"
        ]
        refs = self.ledger.evidence(listed[-1].data["result_ref"])["refs"]
        assert refs, "list_artifacts returned no evidence to read"
        return refs[0]


def requested(trajectory):
    return [
        step["name"] for step in trajectory["steps"] if step["type"] == "tool.requested"
    ]


def test_realistic_l1_and_l3_pass_under_the_authorized_reads_criterion(
    stage_two,  # noqa: F811 - the shared fixture
    monkeypatch,
):
    monkeypatch.setattr(base, "Router", ScriptedReads)
    env = stage_two
    assert env["approval"].max_completions == 37
    assert env["approval"].completion_limits == {
        "workflow": 35,
        "prompt": 0,
        "judge": 2,
    }
    result, record = base.run(env)
    assert result is True, record.get("failure")
    assert record["not_run"] == []
    l1, l3 = record["workflows"]
    assert [item["status"] for item in record["workflows"]] == [
        "COMPLETED",
        "COMPLETED",
    ]
    for item, case in zip(record["workflows"], workflow_stage.WORKFLOWS, strict=True):
        scores = {score["key"]: score for score in item["scores"]}
        assert scores["trajectory_match"]["score"] == 1, scores["trajectory_match"][
            "comment"
        ]
        assert item["passed"] is True
        # The original trajectory is kept: the strict matcher sees the agents' reads as extra calls.
        assert trajectory_match(item["trajectory"], case["expected"])["score"] == 0
    reads = {
        "get_specification",
        "list_artifacts",
        "read_artifact",
        "get_execution_state",
    }
    for item, tools in ((l1, workflow_stage.L1_TOOLS), (l3, workflow_stage.L3_TOOLS)):
        names = requested(item["trajectory"])
        assert [name for name in names if name not in reads] == tools
    # Measured on this harness: L1 takes 5 workflow completions and L3 takes 23, plus 2 judge completions.
    assert base.workflow_calls(env) == {
        "l1": {"orchestrator": 1, "builder": 1, "reviewer": 3},
        "l3-integration-failure": {
            "orchestrator": 1,
            "researcher": 4,
            "planner": 2,
            "builder": 4,
            "reviewer": 12,
        },
    }
    assert record["request_totals"] == {"counts": 30, "completions": 30}
    assert sum(item["purpose"] == "workflow" for item in record["dispatches"]) == 28
    assert sum(item["purpose"] == "judge" for item in record["dispatches"]) == 2
