import json
from unittest.mock import Mock
from uuid import uuid4

import pytest

from navora.evals.evaluators import RUBRIC
from navora.evals.provider_run import judge_case
from navora.graph.models import NEVER, ModelResponse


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
