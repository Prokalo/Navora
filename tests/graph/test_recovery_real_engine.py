"""VA-10/11/12: recovery driven by real engine failures, not stubbed results."""

import threading

import factory as offline
import pytest
from factory import Factory, child
from mg_support import events, l3, roles

from navora.contracts.state import Action, Role, Status
from navora.graph.agent import TransientFailure
from navora.graph.models import ModelResponse
from navora.policy import Policy
from navora.tools.contracts import UncertainEffect


@pytest.fixture
def quick(monkeypatch):
    """Tool limits short enough for a stuck worker to be quarantined."""
    data = offline.policy().model_dump()
    # Healthy read-only tools get these limits too: leave room for a loaded CI runner.
    short = {"inactivity_seconds": 1.0, "absolute_seconds": 2.0}
    data["tools"]["timeouts"]["read_only"] = short
    data["tools"]["timeouts"]["tests"] = short
    data["factory"]["execution_control"] = {"cancellation_grace_seconds": 0.05}
    policy = Policy.model_validate(data)
    monkeypatch.setattr(offline, "policy", lambda: policy)


def stuck(factory, operation):
    """The first dispatch of an operation ignores its token until it is let go."""
    release, perform, calls = threading.Event(), factory.world.perform, []

    def hang(name, context, arguments):
        if name == operation and not calls:
            calls.append(name)
            release.wait(30)
        return perform(name, context, arguments)

    factory.world.perform = hang
    return release


@pytest.mark.parametrize("operation", ["push_branch", "run_tests"])
def test_a_stuck_worker_is_released_only_after_it_stopped(tmp_path, quick, operation):
    factory = Factory(tmp_path)
    release = stuck(factory, operation)
    try:
        paused = factory.start()
        if operation == "run_tests":  # held inside the spec: nothing is asked yet
            assert paused.status == Status.PAUSED
            release.set()
            threading.Event().wait(0.3)
            paused = factory.runtime.resume(paused.run_id)
        assert paused.status == Status.PAUSED, paused
        assert paused.pending.type == "QUARANTINE_RELEASE", paused
        if operation == "push_branch":
            # The answer is recorded while the worker is alive, and releases nothing.
            held = factory.reply(paused, Action.RELEASE_QUARANTINE)
            assert held.status == Status.PAUSED
            assert events(factory, held, "control.released") == []
            release.set()
            threading.Event().wait(0.3)
            done = factory.finish(factory.runtime.resume(held.run_id))
        else:
            done = factory.finish(factory.reply(paused, Action.RELEASE_QUARANTINE))
        assert done.status == Status.COMPLETED, done
        assert len(events(factory, done, "control.released")) == 1
    finally:
        release.set()


@pytest.mark.parametrize("expired", [False, True])
def test_an_uncertain_merge_is_resumed_and_never_performed_twice(
    tmp_path, clock, expired
):
    factory = Factory(tmp_path, clock=clock)
    waiting = factory.start()
    perform, verify = factory.world.perform, factory.world.verify

    def lost(name, context, arguments):
        result = perform(name, context, arguments)
        if name == "merge_pull_request":
            raise UncertainEffect()
        return result

    factory.world.perform = lost
    factory.world.verify = lambda name, context, arguments: (
        None if name == "merge_pull_request" else verify(name, context, arguments)
    )
    paused = factory.reply(waiting)
    assert paused.pending.type == "RUNTIME_RECOVERY", paused
    held = factory.reply(paused, Action.RESUME)  # still unverifiable: nothing runs
    assert held.status == Status.PAUSED and factory.count("deploy") == 0
    assert factory.count("merge_pull_request") == 1
    factory.world.perform, factory.world.verify = perform, verify
    if expired:
        clock.advance(86401)  # the answer lapses before the effect is verified
        asked = factory.runtime.resume(held.run_id)
        assert asked.pending.type == "RUNTIME_RECOVERY", asked
        done = factory.finish(factory.reply(asked, Action.RESUME))
    else:
        done = factory.finish(factory.runtime.resume(held.run_id))
    assert done.status == Status.COMPLETED, done
    assert factory.count("merge_pull_request") == factory.count("deploy") == 1


def test_an_answered_question_is_not_asked_of_the_model_again(tmp_path):
    scripts = {"builder:root": [ModelResponse(needs_input="Which currency?")]}
    factory = Factory(tmp_path, scripts=scripts)
    asked = factory.start()
    real, failed = factory.runtime.model.complete, []

    def complete(request, **kw):
        if request.role == Role.REVIEWER and len(failed) < 4:
            failed.append(request)
            raise TransientFailure("down")
        return real(request, **kw)

    factory.runtime.model.complete = complete
    paused = factory.reply(asked, Action.CLARIFY, instructions="EUR")
    assert paused.pending.type == "RUNTIME_RECOVERY"
    done = factory.finish(factory.reply(paused, Action.RESUME))
    assert done.status == Status.COMPLETED
    assert roles(factory, Role.BUILDER) == ["root", "root"]  # the question, the answer


@pytest.mark.parametrize("role", [Role.RESEARCHER, Role.PLANNER])
def test_a_parent_planning_step_that_spent_its_retries_asks(tmp_path, role):
    factory = l3(tmp_path, children=(child("db"),))
    real, failed = factory.runtime.model.complete, []

    def complete(request, **kw):
        if request.role == role and len(failed) < 4:
            failed.append(request)
            raise TransientFailure("down")
        return real(request, **kw)

    factory.runtime.model.complete = complete
    paused = factory.start()
    assert paused.pending and paused.pending.type == "RUNTIME_RECOVERY", paused
    done = factory.finish(factory.reply(paused, Action.RESUME))
    assert done.status == Status.COMPLETED, done
