from uuid import uuid4

import pytest
from helpers import initialize_root

from navora.contracts.agent import AgentInput, BuilderInput, Workspace
from navora.contracts.identity import ExecutionIdentity
from navora.contracts.state import ErrorCategory, Role, Status
from navora.graph.agent import AgentGraph
from navora.graph.models import ModelResponse, Usage
from navora.policy import Policy
from navora.tools.contracts import ToolCall, ToolRegistry, TransientFailure
from navora.tools.engine import ToolEngine
from navora.tools.retrieval import retrieval_tools

DONE = {"artifacts": ["a"], "implementation_notes": ["n"], "self_check_passed": True}


class Script:
    mock = True
    capacity = 100_000
    output_reserve = 1_000

    def __init__(self, *responses):
        self.responses, self.requests = list(responses), []

    def complete(self, request, **kw):
        self.requests.append(request)
        response = (
            self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        )
        if isinstance(response, Exception):
            raise response
        if callable(response):
            return response(len(self.requests))
        return response


def final(value=DONE):
    return ModelResponse(final=value, usage=Usage(input_tokens=10, output_tokens=5))


def tools(*names, prefix="c", **arguments):
    return ModelResponse(
        tool_calls=tuple(
            ToolCall(call_id=f"{prefix}{index}", name=name, arguments=arguments)
            for index, name in enumerate(names)
        )
    )


def fresh(*names):
    """Every model cycle asks for new logical requests."""
    return lambda cycle: tools(*names, prefix=f"s{cycle}-")


@pytest.fixture
def setup(ledger, run_id, intake, tmp_path):
    spec_id = initialize_root(ledger, run_id, intake)
    identity = ExecutionIdentity(
        # Live invocation validation now requires the ledger-owned project.
        project_id=intake.identity.project_id,
        run_id=run_id,
        spec_id=spec_id,
        parent_spec_id=None,
        task_id=uuid4(),
        agent_id=uuid4(),
        execution_id=uuid4(),
    )
    request = AgentInput(
        identity=identity,
        role=Role.BUILDER,
        payload=BuilderInput(step_specification="Build it"),
        workspace=Workspace(path=tmp_path),
    )

    default_policy = Policy()

    def run(model, policy=default_policy, **options):
        engine = ToolEngine(ledger, ToolRegistry(retrieval_tools(ledger)), policy)
        graph = AgentGraph(
            ledger,
            engine,
            model,
            policy,
            repository=tmp_path,
            sleep=lambda _: None,
            **options,
        )
        return graph.run(request)

    return run


def test_tool_results_return_with_their_call_ids(setup, ledger, run_id):
    model = Script(tools("get_specification", "get_execution_state"), final())
    result = setup(model)
    assert result.status == Status.COMPLETED and result.metrics.total_tokens == 15
    paired = [item.group for item in model.requests[1].context if item.group]
    assert paired == ["1:c0", "1:c0", "1:c1", "1:c1"]
    assert {item["name"] for item in model.requests[0].tools} >= {
        "read_artifact",
        "get_specification",
    }
    assert ledger.state(run_id).results[str(result.identity.execution_id)] == result


def test_unknown_tool_is_denied_and_the_agent_continues(setup):
    model = Script(tools("shell"), final())
    assert setup(model).status == Status.COMPLETED
    assert any(
        "authorization_denied" in item.content for item in model.requests[1].context
    )


def test_two_corrections_then_structured_failure(setup):
    model = Script(final({"nope": 1}))
    result = setup(model)
    assert (
        len(model.requests) == 3 and result.error.kind == ErrorCategory.INVALID_OUTPUT
    )
    assert "Output failed validation" in model.requests[1].context[-1].content


def test_invalid_tool_arguments_consume_corrections(setup):
    model = Script(tools("read_artifact", wrong=1))
    result = setup(model)
    assert (
        len(model.requests) == 3 and result.error.kind == ErrorCategory.INVALID_OUTPUT
    )


@pytest.mark.parametrize(
    ("limits", "calls", "code"),
    [
        ({"max_steps": 2}, 2, "budget"),
        ({"max_tool_calls": 1}, 2, "tool_budget"),
    ],
)
def test_step_and_tool_budgets_stop_the_loop(setup, limits, calls, code):
    model = Script(fresh("get_specification"))
    result = setup(model, Policy().restrict(**limits))
    assert (
        result.error.code == code and result.error.kind == ErrorCategory.BUDGET_EXCEEDED
    )
    assert len(model.requests) == calls


def test_default_step_budget_is_ten(setup):
    model = Script(fresh("get_specification"))
    assert setup(model).error.code == "budget" and len(model.requests) == 10


def test_real_models_require_explicit_budgets(setup):
    model = Script(final())
    model.mock, model.provider, model.model_name = False, "acme", "m1"
    priced = Policy.model_validate(
        {
            "factory": {
                "prices": {"acme/m1": {"input_per_mtok": 1, "output_per_mtok": 2}}
            }
        }
    )
    assert (
        setup(model, priced).error.kind == ErrorCategory.BUDGET_EXCEEDED
        and not model.requests
    )


def test_capacity_overflow_stops_before_inference(setup):
    model = Script(final())
    model.capacity = 100
    assert setup(model).error.code == "context_overflow" and not model.requests


def test_model_transient_failures_are_bounded(setup):
    model = Script(TransientFailure())
    assert (
        setup(model).error.kind == ErrorCategory.TRANSIENT_FAILURE
        and len(model.requests) == 4
    )


def test_replay_reuses_recorded_responses_and_never_reasks(setup, ledger, run_id):
    class Crash(BaseException):
        pass

    def crash(point):
        raise Crash

    model = Script(tools("get_specification"), final())
    with pytest.raises(Crash):
        setup(model, crash=crash)
    assert setup(model).status == Status.COMPLETED
    assert [request.step for request in model.requests] == [1, 2]
    assert setup(model).status == Status.COMPLETED and len(model.requests) == 2


def test_corrections_count_as_steps(setup):
    model = Script(final({"nope": 1}))
    result = setup(model, Policy().restrict(max_steps=2))
    assert result.error.code == "budget" and len(model.requests) == 2
