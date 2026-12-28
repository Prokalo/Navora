"""G5 stage 2 end to end: the frozen L1 and L3 cases run through the stage-2 runner.

Only the HTTPS upstream is fake. The workflow and judge adapter, the relay pipes, the isolated
child, the format pin, the strict decision decode and the ledger settlement are the real code.
Each workflow reply is the mock's own role output, sent as the provider's FINAL decision document.
"""

import json
import math
from pathlib import Path
from uuid import uuid4

import anthropic_fake
import pytest
from g5_documents import stage_two_document
from test_evaluation_activation import (
    KEY,
    PREFLIGHT,
    provider_error,
    relay_operations,  # noqa: F401
    upstream,
)
from test_sb_supervision import sandbox  # noqa: F401

from navora.contracts.evaluation import MODEL, EvaluationApproval
from navora.evals import activation, workflow_stage
from navora.evals.evaluators import RUBRIC, status_match, trajectory_match
from navora.graph.mocks import MockModel
from navora.graph.models import NEVER
from navora.graph.runtime import Runtime
from navora.ledger.store import Ledger
from navora.providers.anthropic_messages import output_format
from navora.sandbox import provider_egress

REPO = Path(__file__).resolve().parents[2]
FIXTURES = REPO / "tests/graph/fixtures"
STAGED_05 = (
    REPO
    / "specs/003-provider-integration/live-evaluation-candidate/staged-05/manifest.json"
)
REPOSITORY_REF = "repository:spec-003.6-synthetic"
REVOCATIONS = REPO / "config/revocations.yaml"
FIXTURE_FILES = {
    "l1": "evaluation_l1_intake.json",
    "l3-integration-failure": "evaluation_l3_intake.json",
}
COUNTED = 77  # the count the fake provider returns; a reply reports the same input it was counted at
PENDING: dict = (
    {}
)  # the (role, answer) the provider must send for the routed call in flight
STATE: dict = (
    {}
)  # per-test: the calls the runtime made, and an optional hook before each call


class Router:
    """Sits between the runtime and the workflow adapter. The mock answers first; the adapter sends it."""

    def __init__(self, adapter, oracle):
        self.adapter, self.oracle = adapter, oracle

    def __getattr__(self, name):
        return getattr(self.adapter, name)

    def count_input(self, request, **options):
        STATE["counts"].append(request.role.value)
        if STATE.get("before_count"):
            STATE["before_count"](len(STATE["counts"]))
        return self.adapter.count_input(request, **options)

    def complete(self, request, *, cancel=NEVER, seconds=math.inf):
        role = request.role.value
        STATE["calls"].append(
            {"role": role, "run": str(request.run_id), "seconds": seconds}
        )
        seen = STATE["seen"][role] = STATE["seen"].get(role, 0) + 1
        fault = STATE["faults"].get((role, seen))
        answer = self.oracle.complete(request, cancel=cancel, seconds=seconds).final
        if fault == "disapprove":
            answer = answer | {
                "approved": False,
                "critique": [
                    {
                        "description": "fixture rejects this proposal",
                        "severity": "BLOCKER",
                    }
                ],
            }
        PENDING["reply"] = (request.role, answer)
        PENDING["fault"] = fault if fault in ("transient", "invalid") else None
        try:
            return self.adapter.complete(request, cancel=cancel, seconds=seconds)
        finally:
            PENDING.clear()


class Routed(Runtime):
    """The workflow runtime: run_workflows sets the adapter as its model, and this wraps it for the run."""

    def start(self, intake):
        self.model = Router(self.model, MockModel(self.backend))
        return super().start(intake)


def responder(relay_log: list):
    def respond(path, body):
        if path.endswith("count_tokens"):
            return anthropic_fake.counted(COUNTED)
        if body["system"].startswith("Score the supplied"):
            text = json.dumps(
                {key: {"score": 0.9, "reason": "fixture"} for key in RUBRIC}
            )
            return anthropic_fake.stream(
                text, model=body["model"], input_tokens=COUNTED
            )
        role, answer = PENDING["reply"]
        assert body["output_config"]["format"] == output_format(role, MODEL)
        relay_log.append(role.value)
        fault = PENDING.get("fault")
        STATE["sent"].append((role.value, fault))
        if fault == "transient":
            return provider_error(529, "overloaded_error")
        text = (
            "I will answer later."
            if fault == "invalid"
            else json.dumps({"kind": "FINAL", "final": answer})
        )
        return anthropic_fake.stream(text, model=body["model"], input_tokens=COUNTED)

    return respond


@pytest.fixture
def stage_two(tmp_path, monkeypatch, relay_operations):  # noqa: F811
    """Patches the runtime and the upstream; the stage-2 document is built and checked as the owner's would be."""
    relayed = []
    monkeypatch.setattr(
        provider_egress.http.client, "HTTPSConnection", upstream(responder(relayed))
    )
    seconds_at_relay = []
    relay = activation.relay_pipes

    def recording(op, model, output, seconds, **kwargs):
        seconds_at_relay.append((op, seconds))
        return relay(op, model, output, seconds, **kwargs)

    monkeypatch.setattr(activation, "relay_pipes", recording)
    monkeypatch.setattr(workflow_stage, "Runtime", Routed)
    STATE.clear()
    STATE.update(calls=[], counts=[], sent=[], before_count=None, seen={}, faults={})
    doc = stage_two_document(
        "0" * 40, PREFLIGHT, {"manifest_sha256": "1" * 64, "approval_id": str(uuid4())}
    )
    policy, _, approval, _ = workflow_stage.checked_g5(doc, PREFLIGHT, 2)
    return {
        "doc": doc,
        "policy": policy,
        "approval": approval,
        "relayed": relayed,
        "relay_seconds": seconds_at_relay,
        "root": tmp_path / "stage-two",
    }


def digest(value) -> str:
    return workflow_stage.digest(value)


def run(env, key=KEY, before=None):
    env["root"].mkdir(parents=True, exist_ok=True)
    record: dict = {}
    STATE["before_count"] = before
    result = workflow_stage.run_stage_two(
        env["doc"],
        env["policy"],
        env["approval"],
        key,
        PREFLIGHT,
        REVOCATIONS,
        record,
        env["root"],
    )
    return result, record


def workflow_calls(env):
    """The routed calls of each workflow, by role, in the order the runtime made them."""
    names = {
        case["intake"]["identity"]["run_id"]: case["name"]
        for case in env["doc"]["workflows"]
    }
    by_run: dict = {}
    for call in STATE["calls"]:
        role_counts = by_run.setdefault(names[call["run"]], {})
        role_counts[call["role"]] = role_counts.get(call["role"], 0) + 1
    return by_run


def test_frozen_l1_and_l3_complete_through_the_stage_two_path(stage_two):
    env = stage_two
    result, record = run(env)
    assert result is True, record.get("failure")
    assert record["not_run"] == []
    assert [item["status"] for item in record["workflows"]] == [
        "COMPLETED",
        "COMPLETED",
    ]
    for item, expected in zip(
        record["workflows"], workflow_stage.WORKFLOWS, strict=True
    ):
        assert status_match(item["trajectory"], expected["expected"])["score"] == 1
        match = trajectory_match(item["trajectory"], expected["expected"])
        assert match["score"] == 1, match["comment"]
        assert item["passed"] is True
        assert {score["key"]: score["score"] for score in item["scores"]}[
            "no_uncharged_model_outcome"
        ] == 1
    # Measured on this harness: L1 takes 3 workflow completions, L3 takes 13, and the judge one each.
    assert workflow_calls(env) == {
        "l1": {"orchestrator": 1, "builder": 1, "reviewer": 1},
        "l3-integration-failure": {
            "orchestrator": 1,
            "researcher": 2,
            "planner": 2,
            "builder": 4,
            "reviewer": 4,
        },
    }
    assert record["request_totals"] == {"counts": 18, "completions": 18}
    assert len(record["dispatches"]) == 18
    assert sorted(item["purpose"] for item in record["dispatches"]).count("judge") == 2
    assert record["settled_usd"] == pytest.approx(0.004086)
    assert record["settled_usd"] == pytest.approx(
        sum(item["settlement"]["usage"]["cost_usd"] for item in record["dispatches"]),
        abs=1e-6,
    )
    assert not Ledger(env["root"] / "navora.db").evaluation_active(
        EvaluationApproval.model_validate(
            json.loads((env["root"] / "evidence.json").read_text())["grant"]
        )
    )


def test_policy_600_second_calls_reach_the_relay_at_most_180(stage_two):
    env = stage_two
    result, record = run(env)
    assert result is True, record.get("failure")
    asked = [call["seconds"] for call in STATE["calls"]]
    assert (
        max(asked) > workflow_stage.CALL_SECONDS
    )  # the runtime offers its policy budget, about 600 s
    assert {op for op, _ in env["relay_seconds"]} == {"count", "complete"}
    assert all(
        0 < seconds <= workflow_stage.CALL_SECONDS
        for _, seconds in env["relay_seconds"]
    )


def test_settled_stop_is_not_retried_and_sends_nothing(stage_two, monkeypatch):
    env = stage_two
    monkeypatch.setattr(
        workflow_stage, "SETTLED_STOP_USD", 0.0
    )  # the first dispatch is already at the stop
    result, record = run(env)
    assert result is False
    assert (
        len(STATE["counts"]) == 1 and STATE["calls"] == []
    )  # one attempt, stopped before any dispatch: not retried
    assert env["relay_seconds"] == [] and env["relayed"] == []
    assert record["workflows"][0]["status"] != "COMPLETED"
    assert record["not_run"] == ["l3-integration-failure"]
    assert not Ledger(env["root"] / "navora.db").evaluation_active(
        EvaluationApproval.model_validate(
            json.loads((env["root"] / "evidence.json").read_text())["grant"]
        )
    )


def test_grant_ending_between_calls_sends_no_further_request(stage_two):
    env = stage_two
    path = env["root"] / "navora.db"

    def end_before_second_call(number):
        if number == 2:
            recorded = json.loads((env["root"] / "evidence.json").read_text())["grant"]
            Ledger(path).end_evaluation(EvaluationApproval.model_validate(recorded))

    result, record = run(env, before=end_before_second_call)
    assert result is False
    assert (
        len(STATE["counts"]) == 2 and len(STATE["calls"]) == 1
    )  # the second count was refused before any dispatch
    assert [op for op, _ in env["relay_seconds"]] == [
        "count",
        "complete",
    ]  # only the first call reached the relay
    assert record["request_totals"] == {"counts": 1, "completions": 1}
    assert len(record["dispatches"]) == 1
    assert record["not_run"] == ["l3-integration-failure"]


WORST_CASE = {  # one runtime retry, one correction and one specification retry in the same workflow
    ("builder", 1): "transient",
    ("reviewer", 1): "disapprove",
    ("builder", 2): "invalid",
}


@pytest.mark.parametrize(
    "workflow, expected_calls, completions",
    [
        ("l1", {"orchestrator": 1, "builder": 4, "reviewer": 2}, 7),
        (
            "l3-integration-failure",
            {
                "orchestrator": 1,
                "researcher": 2,
                "planner": 2,
                "builder": 7,
                "reviewer": 5,
            },
            17,
        ),
    ],
)
def test_one_of_each_retry_is_the_measured_worst_case(
    stage_two, workflow, expected_calls, completions
):
    env = stage_two
    env["doc"]["workflows"] = [
        item for item in env["doc"]["workflows"] if item["name"] == workflow
    ]
    STATE["faults"] = WORST_CASE
    result, record = run(env)
    assert result is True, record.get("failure")
    assert record["workflows"][0]["status"] == "COMPLETED"
    by_role: dict = {}
    for call in STATE["calls"]:
        by_role[call["role"]] = by_role.get(call["role"], 0) + 1
    assert by_role == expected_calls
    assert record["request_totals"] == {
        "counts": completions + 1,
        "completions": completions + 1,
    }  # plus one judge


def test_a_second_retry_of_the_same_kind_pauses_the_workflow(stage_two):
    env = stage_two
    env["doc"]["workflows"] = [
        item for item in env["doc"]["workflows"] if item["name"] == "l1"
    ]
    STATE["faults"] = {("builder", 1): "transient", ("builder", 2): "transient"}
    result, record = run(env)
    assert result is False
    assert (
        record["workflows"][0]["status"] == "PAUSED"
    )  # the runtime budget is one retry per run
    assert record["workflows"][0]["judge"] == "skipped_incomplete_workflow"
    assert record["request_totals"] == {"counts": 3, "completions": 3}


def test_a_workflow_whose_start_raises_is_recorded_as_interrupted(
    stage_two, monkeypatch
):
    env = stage_two

    def start_fails(self, intake):
        raise RuntimeError("the run could not be created")

    monkeypatch.setattr(Routed, "start", start_fails)
    result, record = run(env)
    assert result is False
    first = record["workflows"][0]
    assert (
        first["case"] == "l1"
        and first["status"] == "interrupted"
        and first["passed"] is False
    )
    assert len(record["workflows"]) == 1  # the second workflow never started
    assert record["not_run"] == [
        "l3-integration-failure"
    ]  # only the never-started workflow is not run
    assert record["failure"] == "RuntimeError"


# One task is its routed calls, in order: each role's calls follow this pattern in turn.
CORRECTION_ONLY = (
    "invalid",
    None,
)  # a correction, then the valid reply: two completions per task
EVERY_RETRY = (
    "transient",
    "invalid",
    "transient",
    None,
)  # a runtime retry, a correction, a runtime retry, valid
ROLES = ("orchestrator", "researcher", "planner", "builder", "reviewer")


def scripted(pattern, *rejected):
    """Each role takes `pattern` per task; the reviewer calls named in `rejected` reject their proposal."""
    faults = {
        (role, call): pattern[(call - 1) % len(pattern)]
        for role in ROLES
        for call in range(1, 81)
    }
    faults.update({("reviewer", call): "disapprove" for call in rejected})
    return faults


def raised(approval, limit):
    """A test-only copy of the approval with every allowance raised, so the retry maximum is not capped."""
    per_call = approval.price.cost(
        approval.max_input_tokens, approval.max_output_tokens
    )
    return approval.model_copy(
        update={
            "max_counts": limit,
            "max_completions": limit,
            "completion_limits": {**approval.completion_limits, "workflow": limit},
            "admission_usd": round(limit * per_call, 9),
            "spend_usd": round(limit * per_call, 9),
        }
    )


def test_every_correction_and_rework_reaches_the_frozen_workflow_limit(stage_two):
    env = stage_two
    STATE["faults"] = scripted(
        CORRECTION_ONLY, 2
    )  # L1's first reviewer rejects, so its specification is reworked
    result, record = run(env)
    assert result is False
    sent = STATE["sent"]
    # L1: 1 orchestrator + 2 builder + 2 reviewer tasks, one correction each: 10 completions.
    assert record["workflows"][0]["status"] == "COMPLETED"
    assert sum(1 for _, fault in sent[:10] if fault == "invalid") == 5
    # L3 takes the remaining 25; the 36th workflow claim is refused before it is sent.
    assert record["workflows"][1]["status"] != "COMPLETED"
    assert len(sent) == 35 == len(env["relayed"])
    assert (
        sum(1 for item in record["dispatches"] if item["purpose"] == "workflow") == 35
    )
    assert sum(1 for item in record["dispatches"] if item["purpose"] == "judge") == 1
    assert record["request_totals"] == {
        "counts": 37,
        "completions": 36,
    }  # the refused call took a count
    assert not Ledger(env["root"] / "navora.db").evaluation_active(
        EvaluationApproval.model_validate(
            json.loads((env["root"] / "evidence.json").read_text())["grant"]
        )
    )


def test_every_permitted_retry_measured_without_the_stage_caps(stage_two, monkeypatch):
    env = stage_two
    env["approval"] = raised(env["approval"], 200)
    monkeypatch.setattr(
        workflow_stage, "SETTLED_STOP_USD", 100.0
    )  # test-only: the $0.50 stop is not the subject
    STATE["faults"] = scripted(
        EVERY_RETRY, 4, 12
    )  # one rejection in each workflow: L1 reviewer #1, L3 reviewer #1
    result, record = run(env)
    assert result is True, record.get("failure")
    assert [item["status"] for item in record["workflows"]] == [
        "COMPLETED",
        "COMPLETED",
    ]
    sent = STATE["sent"]
    tasks = sum(1 for _, fault in sent if fault == "invalid")  # one correction per task
    assert (
        tasks == 5 + 15
    )  # L1: 1 orchestrator + 2 builder + 2 reviewer; L3: 13 first pass + 2 rework
    assert (
        sum(1 for _, fault in sent if fault == "transient") == 2 * tasks
    )  # one runtime retry per operation
    calls = workflow_calls(
        env
    )  # routed calls including retries: the reworked reviewers show as extra tasks
    assert (
        calls["l1"]["reviewer"] == 8
        and calls["l3-integration-failure"]["reviewer"] == 20
    )
    assert len(sent) == 4 * tasks  # every task used exactly four completions
    assert len(sent[:20]) == 20 and sum(1 for _, f in sent[:20] if f == "invalid") == 5
    assert record["request_totals"] == {
        "counts": 82,
        "completions": 82,
    }  # 80 workflow + 2 judge
