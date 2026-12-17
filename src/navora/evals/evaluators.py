"""LangSmith evaluators over a trajectory: regression, efficiency, cost and an LLM judge.

They score what the runtime recorded and never re-decide one of its checks.
"""

from collections import Counter
from collections.abc import Callable
from datetime import datetime
from typing import Annotated

from pydantic import Field

from navora.contracts.state import NonEmptyString, Record
from navora.ledger.redaction import redact_text

# The model call is the caller's: no provider is wired here (real providers are SPEC-003).
Judge = Callable[[dict], object]

RUBRIC = {
    "response_quality": "The answers are complete, clear and useful for the task.",
    "faithfulness": "The answers contradict neither the task nor each other.",
    "groundedness": "Every claim is supported by the task or an earlier answer.",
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


def llm_judge(judge: Judge) -> Callable[[dict], list[dict]]:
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
