"""VA-10: an agent step that spent its model retries is resumed only by a human, once."""

import pytest
from factory import Factory, child
from mg_support import roles

from navora.contracts.state import Action, Role, Status
from navora.graph.agent import TransientFailure


def flaky(factory, role, times=4):
    """The first `times` calls of a role fail transiently: the automatic budget is spent."""
    real, calls = factory.runtime.model.complete, []

    def complete(request, **kw):
        if request.role == role and len(calls) < times:
            calls.append(request)
            raise TransientFailure("the provider is unavailable")
        return real(request, **kw)

    factory.runtime.model.complete = complete
    return calls


CASES = {
    "assessment": (Role.ORCHESTRATOR, {}),
    "builder": (Role.BUILDER, {}),
    "research": (Role.RESEARCHER, {"score": 60}),
    "child": (Role.BUILDER, {"score": 90, "children": (child("db"), child("docs"))}),
}


@pytest.mark.parametrize("case", CASES)
def test_a_spent_model_budget_asks_and_resumes_once(tmp_path, case):
    role, options = CASES[case]
    factory = Factory(tmp_path, **options)
    calls = flaky(factory, role)
    paused = factory.start()
    assert paused.status == Status.PAUSED and len(calls) == 4
    assert paused.pending.type == "RUNTIME_RECOVERY"
    done = factory.finish(factory.reply(paused, Action.RESUME))
    assert done.status == Status.COMPLETED
    state = factory.state(done)
    assert state.grants == {}  # no specification retry is spent or granted
    assert all(item.retries_used == 0 for item in state.specs.values())


def test_without_a_resume_the_recorded_failure_is_not_replayed(tmp_path):
    factory = Factory(tmp_path)
    calls = flaky(factory, Role.BUILDER, times=99)
    paused = factory.start()
    factory.runtime.resume(paused.run_id)
    assert len(calls) == 4 and roles(factory, Role.BUILDER) == []


def test_a_second_exhaustion_asks_again(tmp_path):
    factory = Factory(tmp_path)
    calls = flaky(factory, Role.BUILDER, times=8)
    first = factory.start()
    second = factory.reply(first, Action.RESUME)
    assert second.status == Status.PAUSED and len(calls) == 8
    assert second.pending.decision_id != first.pending.decision_id
    done = factory.finish(factory.reply(second, Action.RESUME))
    assert done.status == Status.COMPLETED
