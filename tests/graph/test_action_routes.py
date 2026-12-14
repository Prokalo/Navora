"""VA-13: each of the eight answers takes exactly one route, and a terminal one dispatches nothing."""

import pytest
from factory import Factory
from mg_support import roles
from test_runtime_recovery import failing

from navora.contracts.state import Action, ErrorCategory, Role, Status
from navora.graph.models import ModelResponse

EXHAUSTED = {"review:root": [False] * 3}
ASKS = {"builder:root": [ModelResponse(needs_input="Which currency?")]}
BUDGET = {"additional_retry_budget": 1}

# action -> (setup, answer fields, status after, merges, deploys, builder calls)
ROUTES = {
    Action.APPROVE: ({}, {}, Status.COMPLETED, 1, 1, 1),
    # The merge it asked for is blocked; the approved rework policy takes it back to the Builder.
    Action.REJECT: ({}, {}, Status.WAITING, 0, 0, 2),
    Action.CLARIFY: (
        {"scripts": ASKS},
        {"instructions": "EUR"},
        Status.WAITING,
        0,
        0,
        2,
    ),
    Action.RETURN_TO_BUILDER: (
        {"scripts": EXHAUSTED},
        {"instructions": "Again", **BUDGET},
        Status.WAITING,
        0,
        0,
        4,
    ),
    Action.REVISE_AND_REPLAN: (
        {"scripts": EXHAUSTED},
        {"instructions": "Euros only", **BUDGET},
        Status.WAITING,
        0,
        0,
        4,
    ),
    Action.RESUME: (
        {"fails": ErrorCategory.TRANSIENT_FAILURE},
        {},
        Status.WAITING,
        0,
        0,
        1,
    ),
    Action.RELEASE_QUARANTINE: (
        {"fails": ErrorCategory.UNCERTAIN_SIDE_EFFECT, "code": "quarantined"},
        {},
        Status.PAUSED,
        0,
        0,
        1,
    ),
    Action.CANCEL: ({"scripts": EXHAUSTED}, {}, Status.CANCELLED, 0, 0, 3),
}


def test_every_action_has_a_route():
    assert set(ROUTES) == set(Action)


@pytest.mark.parametrize("action", ROUTES)
def test_an_answer_takes_its_route(tmp_path, monkeypatch, action):
    setup, fields, status, merges, deploys, builds = ROUTES[action]
    if "fails" in setup:
        failing(
            monkeypatch,
            "push_branch",
            category=setup["fails"],
            code=setup.get("code", "injected"),
        )
    factory = Factory(tmp_path, scripts=setup.get("scripts"))
    paused = factory.start()
    after = factory.reply(paused, action, **fields)
    assert after.status == status
    assert factory.count("merge_pull_request") == merges
    assert factory.count("deploy") == deploys
    assert len(roles(factory, Role.BUILDER)) == builds
