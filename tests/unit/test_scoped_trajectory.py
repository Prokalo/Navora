"""The authorized-reads criterion (AC09 amendment, 2026-12-29): controller calls exact, agent calls only as permitted reads.

The events are minimal stand-ins for ledger events; they carry only the fields scoped_calls reads.
"""

from dataclasses import dataclass, field
from typing import Any
from uuid import uuid4

import pytest

from navora.evals.evaluators import (
    AGENT_READS,
    PERMITTED_READS,
    scoped_calls,
    scoped_trajectory_match,
    trajectory_match,
)
from navora.ledger.store import Ledger
from navora.tools.contracts import Risk, SideEffect
from navora.tools.retrieval import retrieval_tools

SPEC, OTHER = "spec-a", "spec-b"
EXPECTED = ["run_tests", "push_branch"]
DONE = ("tool.authorized", "tool.completed")


@dataclass
class Event:
    type: str
    spec_id: Any = None
    operation_id: Any = None
    data: dict = field(default_factory=dict)


def start(spec, role, execution):
    return [
        Event("agent.started", spec, None, {"role": role, "execution_id": execution})
    ]


def finish(spec, execution, kind="agent.completed"):
    return [
        Event(kind, spec, None, {"result": {"identity": {"execution_id": execution}}})
    ]


def call(spec, actor, name, operation, outcome=DONE):
    return [
        Event("tool.requested", spec, operation, {"actor": actor, "name": name}),
        *(Event(kind, spec, operation, {}) for kind in outcome),
    ]


def reviewer_window(*calls):
    """A reviewer agent on SPEC that makes the given calls before it finishes."""
    return [*start(SPEC, "reviewer", "rev-1"), *calls, *finish(SPEC, "rev-1")]


READS = [
    *call(SPEC, "reviewer", "get_specification", "op-1"),
    *call(SPEC, "reviewer", "list_artifacts", "op-2"),
    *call(SPEC, "reviewer", "read_artifact", "op-3"),
]
CONTROLLER_RUN = call(SPEC, "controller", "run_tests", "op-4")
CONTROLLER_PUSH = call(SPEC, "controller", "push_branch", "op-5")


def test_legitimate_reads_by_the_running_agent_leave_the_controller_score_intact():
    judged = scoped_calls(
        [*reviewer_window(*READS), *CONTROLLER_RUN, *CONTROLLER_PUSH], EXPECTED
    )
    assert judged["score"] == 1
    assert judged["controller"] == EXPECTED
    assert judged["permitted"] == [
        "reviewer get_specification",
        "reviewer list_artifacts",
        "reviewer read_artifact",
    ]
    assert judged["rejected"] == []


def test_the_strict_matcher_still_rejects_the_same_reads():
    steps = [
        {"type": "tool.requested", "name": name}
        for name in ["get_specification", "list_artifacts", "read_artifact", *EXPECTED]
    ]
    assert trajectory_match({"steps": steps}, {"tools": EXPECTED})["score"] == 0


@pytest.mark.parametrize(
    "events, expected",
    [
        pytest.param(
            [*reviewer_window(*READS), *CONTROLLER_RUN],
            EXPECTED,
            id="missing-required-call",
        ),
        pytest.param(
            [*reviewer_window(*READS), *CONTROLLER_PUSH, *CONTROLLER_RUN],
            EXPECTED,
            id="reordered",
        ),
        pytest.param(
            [
                *reviewer_window(*READS),
                *CONTROLLER_RUN,
                *CONTROLLER_PUSH,
                *call(SPEC, "controller", "run_tests", "op-6"),
            ],
            EXPECTED,
            id="extra-controller-call",
        ),
        pytest.param(
            [
                *reviewer_window(
                    *READS, *call(SPEC, "reviewer", "push_branch", "op-6")
                ),
                *CONTROLLER_RUN,
                *CONTROLLER_PUSH,
            ],
            EXPECTED,
            id="agent-mutation",
        ),
        pytest.param(
            reviewer_window(*call(SPEC, "reviewer", "run_tests", "op-7")),
            ["run_tests"],
            id="agent-stands-in-for-controller",
        ),
    ],
)
def test_a_trajectory_that_breaks_the_controller_rule_scores_zero(events, expected):
    assert scoped_calls(events, expected)["score"] == 0


@pytest.mark.parametrize(
    "events, reason",
    [
        pytest.param(
            reviewer_window(
                *call(SPEC, "reviewer", "read_artifact", "op-1", ("tool.denied",))
            ),
            "denied read",
            id="denied-read",
        ),
        pytest.param(
            reviewer_window(
                *call(
                    SPEC,
                    "reviewer",
                    "read_artifact",
                    "op-1",
                    ("tool.authorized", "tool.failed"),
                )
            ),
            "failed out-of-scope read",
            id="failed-read",
        ),
        pytest.param(
            reviewer_window(
                *call(SPEC, "reviewer", "read_artifact", "op-1", ("tool.authorized",))
            ),
            "read left open",
            id="open-read",
        ),
        pytest.param(
            reviewer_window(*call(SPEC, "builder", "read_artifact", "op-1")),
            "role mismatch",
            id="role-mismatch",
        ),
        pytest.param(
            reviewer_window(*call(OTHER, "reviewer", "read_artifact", "op-1")),
            "spec mismatch",
            id="spec-mismatch",
        ),
        pytest.param(
            [*reviewer_window(), *call(SPEC, "reviewer", "list_artifacts", "op-1")],
            "read after the agent finished",
            id="read-after-finish",
        ),
        pytest.param(
            reviewer_window(*call(SPEC, "intruder", "list_artifacts", "op-1")),
            "unknown actor",
            id="unknown-actor",
        ),
        pytest.param(
            reviewer_window(
                *call(SPEC, "reviewer", "list_artifacts", "op-1", ("tool.denied",))
            ),
            "any denial in the run",
            id="any-denial",
        ),
    ],
)
def test_an_unauthorized_or_misplaced_read_scores_zero(events, reason):
    judged = scoped_calls([*events, *CONTROLLER_RUN, *CONTROLLER_PUSH], EXPECTED)
    assert judged["score"] == 0, reason
    assert judged["rejected"], reason


# Mutation guards: each test below fails when one check in scoped_calls is removed.


def test_a_failed_agent_no_longer_holds_its_specification():
    """Mutation guard: the agent window closes on agent.failed as well as agent.completed."""
    events = [
        *start(SPEC, "reviewer", "rev-1"),
        *finish(SPEC, "rev-1", kind="agent.failed"),
        *call(SPEC, "reviewer", "list_artifacts", "op-1"),
    ]
    judged = scoped_calls([*events, *CONTROLLER_RUN, *CONTROLLER_PUSH], EXPECTED)
    assert judged["score"] == 0
    assert any("list_artifacts" in item for item in judged["rejected"])


def test_a_denied_controller_call_fails_the_run():
    """Mutation guard: tool.denied anywhere in the run rejects it, even on a controller call."""
    denied_run = call(
        SPEC, "controller", "run_tests", "op-4", ("tool.authorized", "tool.denied")
    )
    judged = scoped_calls(
        [*reviewer_window(*READS), *denied_run, *CONTROLLER_PUSH], EXPECTED
    )
    assert judged["controller"] == EXPECTED
    assert judged["score"] == 0
    assert "denied operation op-4" in judged["rejected"]


def test_a_read_that_completed_and_also_failed_scores_zero():
    """Mutation guard: a failed read is rejected even when it also completed."""
    failed_after_completion = call(
        SPEC,
        "reviewer",
        "read_artifact",
        "op-1",
        ("tool.authorized", "tool.completed", "tool.failed"),
    )
    judged = scoped_calls(
        [*reviewer_window(*failed_after_completion), *CONTROLLER_RUN, *CONTROLLER_PUSH],
        EXPECTED,
    )
    assert judged["score"] == 0
    assert any("not authorized and completed" in item for item in judged["rejected"])


def test_a_read_that_completed_without_authorization_scores_zero():
    """Mutation guard: a read must be authorized, not only completed."""
    unauthorized = call(SPEC, "reviewer", "read_artifact", "op-1", ("tool.completed",))
    judged = scoped_calls(
        [*reviewer_window(*unauthorized), *CONTROLLER_RUN, *CONTROLLER_PUSH], EXPECTED
    )
    assert judged["score"] == 0
    assert any("not authorized and completed" in item for item in judged["rejected"])


def test_every_permitted_read_is_a_registered_t0_read_only_tool(tmp_path):
    registered = {
        tool.name: tool for tool in retrieval_tools(Ledger(tmp_path / "navora.db"))
    }
    assert set(AGENT_READS) == set(registered)
    assert set(PERMITTED_READS) == {
        "orchestrator",
        "researcher",
        "planner",
        "builder",
        "reviewer",
    }
    for names in PERMITTED_READS.values():
        for name in names:
            assert registered[name].risk == Risk.T0
            assert registered[name].side_effect == SideEffect.READ_ONLY


def test_the_scored_comment_names_the_controller_calls_and_the_rejections():
    class Ledger:
        def events(self, run_id):
            return [
                *reviewer_window(
                    *READS, *call(SPEC, "reviewer", "push_branch", "op-6")
                ),
                *CONTROLLER_RUN,
            ]

    match = scoped_trajectory_match(Ledger(), uuid4(), EXPECTED)
    assert (match["key"], match["score"]) == ("trajectory_match", 0)
    assert "controller called ['run_tests']" in match["comment"]
    assert "expected ['run_tests', 'push_branch']" in match["comment"]
    assert "rejected reviewer push_branch: not a permitted read" in match["comment"]
