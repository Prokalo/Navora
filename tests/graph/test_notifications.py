"""VA-05/06: a failed notification never opens the gate, and each incident is announced once."""

from types import SimpleNamespace
from uuid import uuid4

import pytest
from factory import Factory
from mg_support import events
from test_adversarial_transitions import Run
from test_gate_replies import reply_to

from navora.contracts.state import Action, ErrorCategory, ExecutionError, Status
from navora.graph.models import ModelResponse
from navora.tools.engine import ToolHold


def kinds(factory):
    return [item.kind for item in factory.transport.sent]


# VA-05: failure ------------------------------------------------------------------


def test_a_failed_decision_notification_is_audited_retried_and_never_approves(tmp_path):
    factory = Factory(tmp_path)
    factory.transport.down = True
    outcome = factory.start()
    assert outcome.status == Status.WAITING and factory.transport.sent == []
    failed = len(events(factory, outcome, "notification.failed"))
    assert failed >= 1
    factory.runtime.resume(outcome.run_id)  # still down: audited again, still closed
    assert len(events(factory, outcome, "notification.failed")) > failed
    assert factory.state(outcome).run.status == Status.WAITING
    factory.transport.down = False
    factory.runtime.resume(outcome.run_id)
    assert kinds(factory) == ["human.approval"]
    assert len(events(factory, outcome, "notification.delivered")) == 1
    assert factory.finish(outcome).status == Status.COMPLETED


def test_a_failed_halt_notification_is_announced_once_the_run_resumes(tmp_path):
    factory = Factory(tmp_path, scripts={"deploy": [False]})
    factory.transport.down = True
    halted = factory.finish(factory.start())
    assert halted.status == Status.PAUSED and "run.halted" not in kinds(factory)
    factory.transport.down = False
    factory.runtime.resume(halted.run_id)
    factory.runtime.resume(halted.run_id)
    assert kinds(factory).count("run.halted") == 1


# VA-06: occurrences --------------------------------------------------------------


@pytest.mark.parametrize(
    ("kind", "category"),
    [
        ("human.approval", "action_required"),
        ("human.input", "action_required"),
        ("run.halted", "action_required"),
        ("run.held", "action_required"),
        ("execution.quarantined", "action_required"),
        ("run.completed", "informational"),
        ("context.warning", "warning"),
        ("execution.soft_timeout", "warning"),
    ],
)
def test_each_notification_has_a_category_and_is_correlated(tmp_path, kind, category):
    factory = Factory(tmp_path)
    outcome = factory.start()
    root = factory.state(outcome).run.root_spec_id
    factory.runtime.run_services(outcome.run_id).notifier(
        run_id=outcome.run_id,
        spec_id=root,
        kind=kind,
        dedup_key=f"x:{kind}",
        message="Something happened",
    )
    assert factory.transport.sent[-1].category == category
    (requested,) = [
        item
        for item in events(factory, outcome, "notification.requested")
        if item.data["dedup_key"] == f"x:{kind}"
    ]
    assert requested.data["category"] == category


def test_a_replay_of_one_hold_is_not_a_new_incident_but_a_later_hold_is(
    tmp_path, monkeypatch
):
    factory = Factory(tmp_path)
    outcome = factory.start()
    runtime, real = factory.runtime, factory.runtime.graph
    held = SimpleNamespace(
        error=ExecutionError(
            code="revoked",
            message="The tool was revoked",
            kind=ErrorCategory.AUTHORIZATION_DENIED,
        ),
        operation_id=uuid4(),
    )

    class Held:
        def __init__(self, inner):
            self.inner = inner

        def __getattr__(self, name):
            return getattr(self.inner, name)

        def invoke(self, *args, **kwargs):
            raise ToolHold(held)

    monkeypatch.setattr(
        runtime, "graph", lambda run_id: SimpleNamespace(graph=Held(real(run_id).graph))
    )
    runtime.resume(outcome.run_id)
    runtime.resume(outcome.run_id)  # the same hold, replayed
    assert kinds(factory).count("run.held") == 1
    run = Run(factory, outcome)  # an authorized resume: an answer is spent
    run.services.gate.submit(reply_to(run))
    run.services.gate.consume(run.id, outcome.pending.decision_id)
    runtime.resume(outcome.run_id)  # and the same operation holds again
    assert kinds(factory).count("run.held") == 2


def test_a_repeated_question_is_asked_again(tmp_path):
    scripts = {
        "builder:root": [
            ModelResponse(needs_input="Which currency?"),
            ModelResponse(needs_input="Which rounding?"),
        ]
    }
    factory = Factory(tmp_path, scripts=scripts)
    first = factory.start()
    second = factory.reply(first, Action.CLARIFY, instructions="EUR")
    assert second.pending.reason == "Which rounding?"
    assert second.pending.decision_id != first.pending.decision_id
    done = factory.finish(factory.reply(second, Action.CLARIFY, instructions="Half-up"))
    assert done.status == Status.COMPLETED
