"""Regressions for the independent review of SPEC-002.4 (H1-H3, then the Medium and Low items)."""

import pytest
import tool_harness as harness
from factory import Factory
from tool_harness import Crash, Spy, git, repository, run, write_tool

from navora.contracts.execution import ToolStatus
from navora.contracts.state import Action, Status
from navora.graph.models import ModelResponse
from navora.tools.contracts import Revocation, Revocations, ToolCall, UncertainEffect
from navora.tools.git_tags import fetch_git_tags

EMPTY = "entries: []\n"


@pytest.fixture
def source(tmp_path):
    path = tmp_path / "revocations.yaml"
    path.write_text(EMPTY)
    return path


@pytest.fixture
def rig(ledger, intake, tmp_path):
    return harness.Rig(ledger, intake, tmp_path)


def revoke(source, tool):
    source.write_text(f"entries: [{{tool: {tool}}}]\n")


def held(outcome, code="revoked"):
    assert outcome.status == Status.BLOCKED and outcome.error.code == code


def completes(factory, outcome):
    done = factory.finish(outcome)
    assert done.status == Status.COMPLETED, done
    assert factory.count("merge_pull_request") == factory.count("deploy") == 1
    return done


def die_during(factory, operation, before_raising=lambda: None, failure=Crash):
    """The effect happens, then its caller does not hear about it."""
    perform = factory.world.perform

    def interrupted(name, context, arguments):
        result = perform(name, context, arguments)
        if name == operation:
            factory.world.perform = perform
            before_raising()
            raise failure()
        return result

    factory.world.perform = interrupted


# H1: a revocation after a crash must not corrupt an agent's replayed history ---


def test_revoked_agent_tool_holds_the_run_instead_of_conflicting(tmp_path, source):
    call = ModelResponse(
        tool_calls=(ToolCall(call_id="c", name="get_specification", arguments={}),)
    )
    factory = Factory(tmp_path, revocations=source, scripts={"builder:root": [call]})
    complete = factory.runtime.model.complete

    def die_on_the_second_step(request, **kw):
        if request.role.value == "builder" and request.step == 2:
            raise Crash
        return complete(request, **kw)

    factory.runtime.model.complete = die_on_the_second_step
    with pytest.raises(Crash):
        factory.start()
    (run_id,) = factory.restart().ledger.run_ids()
    revoke(source, "get_specification")
    held(factory.runtime.resume(run_id))
    held(factory.restart().recover()[0])
    source.write_text(EMPTY)
    completes(factory, factory.runtime.resume(run_id))


# H2: lifting a revocation restores the run -------------------------------------


@pytest.mark.parametrize(
    ("content", "code"),
    [
        ("entries: [{tool: push_branch}]\n", "revoked"),
        ("entries: [{tool: run_tests}]\n", "revoked"),
        ("", "revocation_unverifiable"),
        ("entries: [{tool: merge_pr}]\n", "revocation_unverifiable"),
    ],
    ids=["push", "tests", "truncated_file", "misspelt_tool"],
)
def test_a_held_run_continues_once_the_revocation_is_lifted(
    tmp_path, source, content, code
):
    source.write_text(content)
    factory = Factory(tmp_path, revocations=source)
    outcome = factory.start()
    held(outcome, code)
    assert any(item.kind == "run.held" for item in factory.transport.sent)
    source.write_text(EMPTY)
    completes(factory, factory.runtime.resume(outcome.run_id))
    assert factory.count("push_branch") == 1


def test_a_merge_already_made_survives_a_later_revocation(
    tmp_path, source, monkeypatch
):
    factory = Factory(tmp_path, revocations=source)
    waiting = factory.start()
    record = factory.runtime.ledger.record

    def die_before_noting_the_merge(run_id, event_type, key, *args, **fields):
        if event_type == "delivery.updated" and key.startswith("merged:"):
            raise Crash
        return record(run_id, event_type, key, *args, **fields)

    monkeypatch.setattr(factory.runtime.ledger, "record", die_before_noting_the_merge)
    with pytest.raises(Crash):
        factory.reply(waiting)
    revoke(source, "merge_pull_request")
    held(factory.restart().resume(waiting.run_id))
    source.write_text(EMPTY)
    completes(factory, factory.runtime.resume(waiting.run_id))


def test_revoking_an_approved_merge_requires_a_new_approval(tmp_path, source):
    factory = Factory(tmp_path, revocations=source)
    waiting = factory.start()
    revoke(source, "merge_pull_request")
    held(factory.reply(waiting))
    source.write_text(EMPTY)
    again = factory.runtime.resume(waiting.run_id)
    assert (
        again.pending.type == "APPROVAL"
        and again.pending.decision_id != waiting.pending.decision_id
    )
    assert factory.count("merge_pull_request") == 0
    completes(factory, again)


# H3: reconciliation inside a live call needs current authority -----------------


def test_authority_lost_during_a_dispatch_stops_reconciliation(rig):
    spy, current = Spy(), [Revocations()]
    spy.fail, spy.verdict = [UncertainEffect()], harness.Done()
    spy.during = lambda _: current.__setitem__(0, Revocations(entries=(Revocation(),)))
    result = run(
        rig.engine(write_tool(spy), revocations=lambda: current[0]), rig.context()
    )
    assert (
        result.status == ToolStatus.PAUSED
        and result.error.code == "reconciliation_denied"
    )
    assert result.output is None and spy.reconciled == []


def test_a_merge_revoked_in_flight_is_verified_after_lifting(tmp_path, source):
    factory = Factory(tmp_path, revocations=source)
    waiting = factory.start()
    die_during(
        factory,
        "merge_pull_request",
        lambda: revoke(source, "merge_pull_request"),
        UncertainEffect,
    )
    held(factory.reply(waiting), "reconciliation_denied")
    source.write_text(EMPTY)
    completes(factory, factory.runtime.resume(waiting.run_id))


def test_a_run_paused_by_reconciliation_continues_once_verified(tmp_path, source):
    factory = Factory(tmp_path, revocations=source)
    waiting = factory.start()
    die_during(factory, "merge_pull_request")
    with pytest.raises(Crash):
        factory.reply(waiting)
    revoke(source, "merge_pull_request")
    assert factory.restart().resume(waiting.run_id).status == Status.PAUSED
    source.write_text(EMPTY)
    asked = factory.runtime.resume(waiting.run_id)  # verified, but only a human resumes
    assert asked.status == Status.PAUSED and asked.pending.type == "RUNTIME_RECOVERY"
    completes(factory, factory.reply(asked, Action.RESUME))


# Medium and Low ----------------------------------------------------------------


def test_repointing_a_symlinked_revocation_source_takes_effect(tmp_path, source):
    link = tmp_path / "current.yaml"
    link.symlink_to(source)
    factory = Factory(tmp_path, revocations=link)
    waiting = factory.start()
    deny = tmp_path / "deny.yaml"
    deny.write_text("entries: [{}]\n")
    link.unlink()
    link.symlink_to(deny)
    held(factory.reply(waiting))
    assert factory.count("merge_pull_request") == 0


def test_a_secret_in_a_model_tool_call_is_refused(tmp_path):
    secret = "ghp_" + "a" * 30  # synthetic
    call = ModelResponse(
        tool_calls=(
            ToolCall(call_id="c", name="search_artifacts", arguments={"query": secret}),
        )
    )
    factory = Factory(tmp_path, scripts={"builder:root": [call]})
    waiting = factory.start()
    (search,) = (
        item
        for item in factory.state(waiting).operations.values()
        if item.name == "search_artifacts"
    )
    assert (
        search.status == ToolStatus.FAILED
        and search.error.code == "secret_in_arguments"
    )


def test_a_root_that_looks_like_a_secret_can_still_be_recovered(tmp_path):
    root = tmp_path / "sk-learn-experiments-2024"
    root.mkdir()
    factory = Factory(root)
    waiting = factory.start()
    die_during(factory, "merge_pull_request")
    with pytest.raises(Crash):
        factory.reply(waiting)
    completes(factory, factory.restart().resume(waiting.run_id))


@pytest.mark.parametrize(
    ("path", "protected"),
    [("id_rſa", ()), ("policy", ("policy/security.yaml",))],
    ids=["unicode_alias", "parent_of_protected"],
)
def test_protected_files_are_not_reachable_by_alias_or_parent(rig, path, protected):
    spy = Spy()
    engine = rig.engine(
        write_tool(spy),
        protected_paths=tuple(rig.workspace / item for item in protected),
    )
    assert (
        run(engine, rig.context(), path=path).error.code == "path_violation"
        and spy.calls == []
    )


def test_a_line_separator_inside_a_tag_name_does_not_split_it(rig, tmp_path):
    path = repository(tmp_path / "separator")
    git(path, "tag", "a b")
    result = run(
        rig.engine(fetch_git_tags()), rig.context(repository=path), "fetch_git_tags"
    )
    assert result.output == {"tags": ["a b"]}


# Second review round ------------------------------------------------------------


def test_a_specification_named_like_a_secret_does_not_stop_the_run(tmp_path):
    from factory import child

    name = "sk-learn-pipeline-upgrade"
    factory = Factory(tmp_path, score=90, children=(child(name),))
    outcome = factory.finish(factory.start())
    assert outcome.status == Status.COMPLETED and factory.count("run_tests") >= 1


def test_cancelling_a_verified_pause_ends_the_run_without_dispatching(tmp_path, source):
    factory = Factory(tmp_path, revocations=source)
    waiting = factory.start()
    die_during(factory, "merge_pull_request")
    with pytest.raises(Crash):
        factory.reply(waiting)
    revoke(source, "merge_pull_request")
    assert factory.restart().resume(waiting.run_id).status == Status.PAUSED
    source.write_text(EMPTY)
    asked = factory.runtime.resume(waiting.run_id)
    done = factory.reply(asked, Action.CANCEL)
    assert done.status == Status.CANCELLED and factory.count("deploy") == 0


def test_the_same_effect_can_be_found_unverified_twice(tmp_path, source):
    factory = Factory(tmp_path, revocations=source)
    waiting = factory.start()
    die_during(factory, "merge_pull_request")
    with pytest.raises(Crash):
        factory.reply(waiting)
    revoke(source, "merge_pull_request")
    assert factory.restart().resume(waiting.run_id).status == Status.PAUSED
    source.write_text(EMPTY)
    asked = factory.runtime.resume(waiting.run_id)  # verified, but only a human resumes
    assert asked.status == Status.PAUSED and asked.pending.type == "RUNTIME_RECOVERY"
    completes(factory, factory.reply(asked, Action.RESUME))


def test_an_effect_that_stays_unverified_is_announced_once(tmp_path, source):
    factory = Factory(tmp_path, revocations=source)
    waiting = factory.start()
    die_during(factory, "merge_pull_request")
    with pytest.raises(Crash):
        factory.reply(waiting)
    revoke(source, "merge_pull_request")
    for _ in range(5):
        assert factory.restart().resume(waiting.run_id).status == Status.PAUSED
    assert sum(item.kind == "run.halted" for item in factory.transport.sent) == 1


def test_a_renewed_approval_shows_its_own_stage(tmp_path, clock):
    factory = Factory(tmp_path, clock=clock)
    waiting = factory.start()
    perform = factory.world.perform

    def slow_merge(name, context, arguments):
        result = perform(name, context, arguments)
        if name == "merge_pull_request":
            clock.advance(86401)
        return result

    factory.world.perform = slow_merge
    again = factory.reply(waiting)
    factory.world.perform = perform
    stages = []
    deploy = factory.world.perform

    def watch(name, context, arguments):
        stages.append(
            factory.runtime.ledger.state(waiting.run_id)
            .spec(context.spec_id)
            .current_stage
        )
        return deploy(name, context, arguments)

    factory.world.perform = watch
    assert factory.reply(again).status == Status.COMPLETED
    assert [item.value for item in stages] == ["DEPLOY"]
