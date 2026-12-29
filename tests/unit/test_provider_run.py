import json
from unittest.mock import Mock
from uuid import uuid4

import pytest

from navora.evals.evaluators import RUBRIC
from navora.evals.provider_run import judge_case, prompt_results
from navora.graph.models import NEVER, ModelResponse
from navora.identifiers import derive


def test_prompt_allowlist_preserves_order_and_dispatches_only_selected_cases():
    model = Mock(purpose="prompt")
    model.complete.return_value = ModelResponse(needs_input="Which scope?")
    run_id, spec_id = uuid4(), uuid4()
    names = ("BuilderToolOriented", "ResearcherAmbiguous")

    assert prompt_results(
        model, run_id, spec_id, cancel=NEVER, seconds=10, case_names=names
    ) == dict.fromkeys(names, True)
    assert model.count_input.call_args_list == model.complete.call_args_list
    assert [call.args[0].execution_id for call in model.complete.call_args_list] == [
        derive(run_id, "evaluation-prompt", name) for name in names
    ]


@pytest.mark.parametrize(
    "names", [("ResearcherNormal", "unknown"), ("ResearcherNormal",) * 2]
)
def test_invalid_prompt_allowlist_refuses_before_any_count(names):
    model = Mock(purpose="prompt")
    with pytest.raises(ValueError, match="allowlist"):
        prompt_results(
            model, uuid4(), uuid4(), cancel=NEVER, seconds=10, case_names=names
        )
    model.count_input.assert_not_called()
    model.complete.assert_not_called()


@pytest.mark.parametrize("faithfulness", [1.0, 0.0])
def test_judge_compares_before_scoring_without_seeing_calibration_label(faithfulness):
    task = {
        "objective": "Return the number of entries.",
        "constraints": ["Return only the numeral."],
        "data": ["red", "blue"],
    }
    outputs = [{"output": "3"}]
    reason = "The task data contains two entries. The submitted answer is '3'."
    judge = Mock(purpose="judge")
    judge.complete.return_value = ModelResponse(
        final={
            **{key: {"reason": "Checked.", "score": 1.0} for key in RUBRIC},
            "faithfulness": {"reason": reason, "score": faithfulness},
        }
    )

    scores = judge_case(
        judge,
        uuid4(),
        uuid4(),
        {
            "task": task,
            "outputs": outputs,
            "expected": {"faithfulness": "below_0.80"},
        },
        case_id="contradiction",
        cancel=NEVER,
        seconds=10,
    )

    (request,) = judge.complete.call_args.args
    rules, evidence = request.context
    assert rules.trusted and not evidence.trusted
    assert '"reason" (a short nonempty string) and "score"' in rules.content
    assert 'Write "faithfulness" first.' in rules.content
    assert (
        "If the faithfulness reason identifies an incorrect primary answer, its score is 0."
        in rules.content
    )
    assert json.loads(evidence.content) == {
        "rubric": RUBRIC,
        "task": task,
        "outputs": outputs,
    }
    assert {"key": "faithfulness", "score": faithfulness, "comment": reason} in scores
