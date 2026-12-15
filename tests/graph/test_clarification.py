"""VA-12: a blocked first assessment asks before any specification is classified."""

import pytest
from factory import Factory
from mg_support import roles

from navora.contracts.state import Action, Role, Status
from navora.graph.models import ModelResponse
from navora.human import DecisionRejected

ASK = {"orchestrator:root": [ModelResponse(needs_input="Which market?")]}


def asked(tmp_path, scripts=ASK):
    factory = Factory(tmp_path, scripts=scripts)
    return factory, factory.start()


def test_a_blocked_assessment_asks_without_a_classified_spec(tmp_path):
    factory, outcome = asked(tmp_path)
    state = factory.state(outcome)
    assert outcome.status == Status.PAUSED and outcome.pending.type == "INPUT"
    assert outcome.pending.reason == "Which market?"
    assert state.specs == {}  # nothing was classified to satisfy a schema
    decision = state.decisions[str(outcome.pending.decision_id)]
    assert decision.spec_id == state.run.root_spec_id


def test_a_valid_answer_returns_to_assessment_and_the_run_completes(tmp_path):
    factory, outcome = asked(tmp_path)
    done = factory.finish(factory.reply(outcome, Action.CLARIFY, instructions="Europe"))
    assert done.status == Status.COMPLETED
    assert len(roles(factory, Role.ORCHESTRATOR)) == 2


def test_a_second_question_is_a_new_request(tmp_path):
    scripts = {
        "orchestrator:root": [
            ModelResponse(needs_input="Which market?"),
            ModelResponse(needs_input="Which currency?"),
        ]
    }
    factory, first = asked(tmp_path, scripts)
    second = factory.reply(first, Action.CLARIFY, instructions="Europe")
    assert second.pending.reason == "Which currency?"
    assert second.pending.decision_id != first.pending.decision_id
    done = factory.finish(factory.reply(second, Action.CLARIFY, instructions="EUR"))
    assert done.status == Status.COMPLETED


@pytest.mark.parametrize(
    ("action", "fields"),
    [(Action.APPROVE, {}), (Action.CLARIFY, {}), (Action.RETURN_TO_BUILDER, {})],
)
def test_an_invalid_answer_changes_nothing(tmp_path, action, fields):
    factory, outcome = asked(tmp_path)
    with pytest.raises(DecisionRejected):
        factory.reply(outcome, action, **fields)
    assert factory.state(outcome).specs == {}
    assert len(roles(factory, Role.ORCHESTRATOR)) == 1


def test_a_duplicate_answer_is_refused_and_assessment_runs_once_more(tmp_path):
    factory, outcome = asked(tmp_path)
    factory.reply(outcome, Action.CLARIFY, instructions="Europe")
    with pytest.raises(DecisionRejected, match="already been used"):
        factory.reply(outcome, Action.CLARIFY, instructions="Europe")
    assert len(roles(factory, Role.ORCHESTRATOR)) == 2


def test_cancelling_the_question_cancels_the_run_without_another_call(tmp_path):
    factory, outcome = asked(tmp_path)
    done = factory.reply(outcome, Action.CANCEL)
    assert done.status == Status.CANCELLED
    assert factory.state(outcome).specs == {}
    assert len(roles(factory, Role.ORCHESTRATOR)) == 1
