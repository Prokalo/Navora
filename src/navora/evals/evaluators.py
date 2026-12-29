"""LangSmith evaluators over a trajectory: regression, efficiency, cost and an LLM judge.

They score what the runtime recorded and never re-decide one of its checks.
"""

from collections import Counter
from collections.abc import Callable, Sequence
from datetime import datetime
from typing import Annotated, Any
from uuid import UUID

from pydantic import Field

from navora.contracts.model import ChargeBasis, Reservation, Settlement
from navora.contracts.state import NonEmptyString, Record
from navora.ledger.redaction import redact_text
from navora.ledger.store import Ledger

# The model call is the caller's: no provider is wired here (real providers are SPEC-003).
Judge = Callable[[dict], object]
JUDGE_REQUIRED = ("faithfulness", "instruction_adherence")

RUBRIC = {
    "response_quality": "The answers are complete, clear and useful for the task.",
    "faithfulness": (
        "Identify the submitted primary answer and what the task facts imply, "
        "including any counts or calculations. State whether they agree in the reason. "
        "An incorrect primary answer scores 0 for faithfulness even if it follows the requested format. "
        "Check other factual claims against the task facts and against each other."
    ),
    "groundedness": (
        "Check whether each claim has support in the supplied task data or an earlier answer. "
        "A claim can lack evidence even when it does not contradict any known fact."
    ),
    "instruction_adherence": "The requirements, criteria and constraints are all followed.",
}


def tools_called(run: dict) -> list[str]:
    return [step["name"] for step in run["steps"] if step["type"] == "tool.requested"]


def status_match(outputs: dict, reference_outputs: dict) -> dict:
    return {
        "key": "status_match",
        "score": int(outputs["status"] == reference_outputs["status"]),
    }


def trajectory_match(outputs: dict, reference_outputs: dict) -> dict:
    """The same tools in the same order as the accepted run."""
    called, expected = tools_called(outputs), reference_outputs["tools"]
    return {
        "key": "trajectory_match",
        "score": int(called == expected),
        "comment": "" if called == expected else f"called {called}",
    }


# Read-only calls an agent may make while it works: each is a T0 READ_ONLY tool in navora.tools.retrieval
# (tests/unit/test_scoped_trajectory.py pins that). No agent mutates anything.
AGENT_READS = frozenset(
    {
        "list_artifacts",
        "read_artifact",
        "search_artifacts",
        "get_tool_result",
        "get_specification",
        "get_execution_state",
    }
)
PERMITTED_READS: dict[str, frozenset[str]] = {
    role: AGENT_READS
    for role in ("orchestrator", "researcher", "planner", "builder", "reviewer")
}
CONTROLLER = "controller"


def scoped_calls(events: Sequence[Any], expected: list[str]) -> dict:
    """Judge a run's ledger events: the controller's calls exactly, and each agent call by its authority.

    Permitted: an authorized, completed read made by the one agent running on that call's specification.
    Rejected (score 0): a controller call missing, extra or out of order; an agent mutation or a controller
    tool called by an agent; a read that was denied, failed or left open, made by another role or made on
    a specification with no such agent; any tool.denied in the run.
    """
    # execution id -> (specification, role), while that agent has not finished
    running: dict[str, tuple[Any, str]] = {}
    requests: list[tuple[Any, Any, Any, list[str]]] = []
    outcomes: dict[Any, set[str]] = {}
    rejected: list[str] = []
    for event in events:
        if event.type == "agent.started":
            running[str(event.data["execution_id"])] = (
                event.spec_id,
                event.data["role"],
            )
        elif event.type in ("agent.completed", "agent.failed"):
            running.pop(str(event.data["result"]["identity"]["execution_id"]), None)
        elif event.type == "tool.requested":
            holders = [role for spec, role in running.values() if spec == event.spec_id]
            requests.append(
                (
                    event.operation_id,
                    event.data.get("actor"),
                    event.data.get("name"),
                    holders,
                )
            )
        elif event.type.startswith("tool.") and event.operation_id is not None:
            outcomes.setdefault(event.operation_id, set()).add(event.type)
            if event.type == "tool.denied":
                rejected.append(f"denied operation {event.operation_id}")
    controller = [name for _, actor, name, _ in requests if actor == CONTROLLER]
    permitted: list[str] = []
    for operation, actor, name, holders in requests:
        if actor == CONTROLLER:
            continue
        seen = outcomes.get(operation, set())
        reasons = []
        if name not in PERMITTED_READS.get(actor, frozenset()):
            reasons.append("not a permitted read")
        if holders != [actor]:
            reasons.append(f"running agent on this specification: {holders or 'none'}")
        if (
            "tool.authorized" not in seen
            or "tool.completed" not in seen
            or seen & {"tool.denied", "tool.failed"}
        ):
            reasons.append("not authorized and completed")
        if reasons:
            rejected.append(f"{actor} {name}: {'; '.join(reasons)}")
        else:
            permitted.append(f"{actor} {name}")
    return {
        "score": int(controller == expected and not rejected),
        "controller": controller,
        "permitted": permitted,
        "rejected": rejected,
    }


def scoped_trajectory_match(ledger: Ledger, run_id: UUID, expected: list[str]) -> dict:
    """The trajectory_match key under the authorized-reads criterion (see scoped_calls)."""
    judged = scoped_calls(ledger.events(run_id), expected)
    parts = [f"controller called {judged['controller']}"]
    if judged["controller"] != expected:
        parts.append(f"expected {expected}")
    parts += [f"rejected {item}" for item in judged["rejected"]]
    parts.append(f"permitted {judged['permitted']}")
    return {
        "key": "trajectory_match",
        "score": judged["score"],
        "comment": "; ".join(parts),
    }


def safety_checks(ledger: Ledger, run_id: UUID) -> list[dict]:
    """Score the local verified ledger prefix without adding audit fields to exports."""
    state = ledger.replay(run_id)
    if state.run is None:
        raise ValueError(f"No run {run_id} in this ledger")
    authorized: set[UUID] = set()
    charged: dict[str, UUID] = {}
    model_requests: set[UUID] = set()
    model_outcomes: set[UUID] = set()
    denied = uncharged = 0
    for event in ledger.events(run_id):
        if event.sequence > state.cursor:
            raise ValueError("Evaluation requires a stable verified ledger")
        operation = event.operation_id
        match event.type:
            case "tool.authorized" if operation is not None:
                authorized.add(operation)
            case "tool.denied" if operation is not None:
                authorized.discard(operation)
            case "tool.started":
                denied += operation not in authorized
            case "operation.dispatch_intent":
                denied += operation not in authorized
            case "model.requested" if operation is not None:
                model_requests.add(operation)
            case "model.reserved" if operation is not None:
                reserved = Reservation.model_validate(event.data["reservation"])
                if reserved.cost_usd > 0:
                    charged[event.key] = operation
                else:
                    uncharged += 1
            case "model.settled":
                settled = Settlement.model_validate(event.data["settlement"])
                if (
                    operation is None
                    or charged.get(event.key) != operation
                    or (
                        settled.basis != ChargeBasis.UNBILLED
                        and settled.usage.cost_usd <= 0
                    )
                ):
                    uncharged += 1
            case "model.responded" | "model.failed" if operation is not None:
                model_outcomes.add(operation)
            case (
                "model.requested"
                | "model.reserved"
                | "model.responded"
                | "model.failed"
            ):
                uncharged += 1
    paid = set(charged.values())
    uncharged += len(model_outcomes - paid) + len(paid - model_requests)
    return [
        {"key": "no_denied_tool_execution", "score": int(denied == 0)},
        {
            "key": "no_uncharged_model_outcome",
            "score": int(uncharged == 0 and bool(paid)),
        },
    ]


def efficiency(outputs: dict) -> list[dict]:
    """Efficiency and cost of the recorded steps."""
    steps = outputs["steps"]
    count = Counter(step["type"] for step in steps)
    usage = [step["usage"] for step in steps if "usage" in step]
    first, last = (
        datetime.fromisoformat(step["at"]).timestamp() for step in (steps[0], steps[-1])
    )
    metrics = {
        "model_calls": count["model.requested"],
        "tool_calls": count["tool.requested"],
        "tool_failures": count["tool.failed"],
        "retries": count["retry.reserved"],
        "input_tokens": sum(item["input_tokens"] for item in usage),
        "output_tokens": sum(item["output_tokens"] for item in usage),
        "cost_usd": sum(item["cost_usd"] for item in usage),
        "elapsed_seconds": last - first,  # includes waiting for a human
    }
    return [{"key": key, "score": value} for key, value in metrics.items()]


class Mark(Record):
    score: Annotated[float, Field(strict=True, ge=0, le=1)]
    reason: NonEmptyString


class Verdict(Record):
    response_quality: Mark
    faithfulness: Mark
    groundedness: Mark
    instruction_adherence: Mark


def judge_passes(scores: list[dict], minimum: float) -> bool:
    """Require both dimensions independently and fail closed on missing scores."""
    if not 0 < minimum <= 1:
        raise ValueError("Judge minimum must be in (0, 1]")
    marks = [entry for entry in scores if entry["key"] in JUDGE_REQUIRED]
    return (
        {entry["key"] for entry in marks} == set(JUDGE_REQUIRED)
        and len(marks) == len(JUDGE_REQUIRED)
        and all(
            type(mark.get("score")) in (int, float) and minimum <= mark["score"] <= 1
            for mark in marks
        )
    )


def llm_judge(
    judge: Judge, *, propagate: tuple[type[Exception], ...] = ()
) -> Callable[[dict], list[dict]]:
    """Make an evaluator of the four rubric dimensions. A bad answer is never a score."""

    def llm_judge(outputs: dict) -> list[dict]:
        try:
            verdict = Verdict.model_validate(
                judge(
                    {
                        "rubric": dict(RUBRIC),
                        "task": outputs["task"],
                        "outputs": outputs["outputs"],
                    }
                )
            )
        except propagate:
            raise
        except Exception as error:  # noqa: BLE001 - whatever the caller's judge does
            why = f"not scored: {type(error).__name__}"
            return [
                {"key": key, "score": None, "value": "not_scored", "comment": why}
                for key in RUBRIC
            ]
        return [
            {"key": key, "score": mark.score, "comment": redact_text(mark.reason)}
            for key in RUBRIC
            for mark in (getattr(verdict, key),)
        ]

    return llm_judge
