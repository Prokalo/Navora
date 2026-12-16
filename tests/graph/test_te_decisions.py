"""SPEC-002.4 Phase B: the owner's decisions and the reviewer findings. Additive to the approved tests."""

from pathlib import Path

import pytest
import tool_harness as harness
from factory import Factory
from helpers import archived_event
from tool_harness import Crash, Done, Spy, git, read_tool, repository, run, write_tool

from navora.config import ConfigurationError
from navora.contracts.execution import ToolStatus
from navora.contracts.state import Record, Status
from navora.graph.runtime import OWNER_REVOCATIONS
from navora.tools.contracts import (
    NOT_EXECUTED,
    Revocation,
    Revocations,
    ToolBinding,
    ToolCall,
    ToolIdentity,
    ToolRegistry,
)
from navora.tools.git_tags import fetch_git_tags


@pytest.fixture
def rig(ledger, intake, tmp_path):
    return harness.Rig(ledger, intake, tmp_path)


def interrupted(rig, spy, **options):
    """A mutation that took effect (or not) and lost its outcome."""

    def crash(point):
        if point == "after_effect":
            raise Crash

    tool = write_tool(spy)
    with pytest.raises(Crash):
        run(rig.engine(tool, crash=crash, **options), rig.context())
    return tool, spy.calls[0].operation_id


# Decision 2: an approval must be valid when the effect happens ----------------


@pytest.mark.parametrize(
    ("expires_during", "merges", "asks"),
    [("run_ci_checks", 1, "merge"), ("merge_pull_request", 1, "deployment")],
)
def test_an_expired_approval_is_renewed_before_the_next_effect(
    tmp_path, clock, expires_during, merges, asks
):
    factory = Factory(tmp_path, clock=clock)
    waiting = factory.start()
    expires = (
        factory.state(waiting).bindings[str(waiting.pending.decision_id)].expires_at
    )
    clock.advance((expires - clock()).total_seconds() - 1)
    perform, expired = factory.world.perform, []

    def slow(name, context, arguments):
        result = perform(name, context, arguments)
        # The recheck before the merge, or the merge itself, outlasts the approval.
        if (
            name == expires_during
            and not expired
            and factory.state(waiting)
            .bindings[str(waiting.pending.decision_id)]
            .consumed
        ):
            expired.append(name)
            clock.advance(2)
        return result

    factory.world.perform = slow
    again = factory.reply(waiting)
    assert (
        expired
        and again.pending.type == "APPROVAL"
        and again.pending.decision_id != waiting.pending.decision_id
    )
    assert asks in again.pending.reason and factory.count("deploy") == 0
    assert factory.count("merge_pull_request") == (0 if asks == "merge" else 1)
    done = factory.reply(again)
    assert done.status == Status.COMPLETED
    assert (
        factory.count("merge_pull_request") == merges and factory.count("deploy") == 1
    )


# Decision 7: cancellation stops effects, not verification ---------------------


@pytest.mark.parametrize(
    ("verdict", "status"),
    [
        (Done(), ToolStatus.COMPLETED),
        (None, ToolStatus.PAUSED),
        (NOT_EXECUTED, ToolStatus.DENIED),
    ],
    ids=["took_effect", "unknown", "did_not_happen"],
)
def test_a_cancelled_run_verifies_but_never_repeats(rig, verdict, status):
    spy = Spy()
    spy.verdict = verdict
    tool, _ = interrupted(rig, spy)
    rig.cancel()
    assert run(rig.engine(tool), rig.context()).status == status
    assert len(spy.calls) == 1 and len(spy.reconciled) == 1


def test_startup_recovery_verifies_effects_of_a_cancelled_run(tmp_path):
    factory = Factory(tmp_path)
    waiting = factory.start()
    perform = factory.world.perform

    def die_after_merge(name, context, arguments):
        result = perform(name, context, arguments)
        if name == "merge_pull_request":
            raise Crash
        return result

    factory.world.perform = die_after_merge
    with pytest.raises(Crash):
        factory.reply(waiting)
    factory.world.perform = perform
    archived_event(
        factory.runtime.ledger,
        waiting.run_id,
        None,
        "run.transitioned",
        "stop",
        {"status": Status.CANCELLED},
    )
    (outcome,) = factory.restart().recover()
    assert outcome.status == Status.CANCELLED
    (merge,) = (
        item
        for item in factory.state(waiting).operations.values()
        if item.name == "merge_pull_request"
    )
    assert merge.status == ToolStatus.COMPLETED
    assert factory.count("merge_pull_request") == 1 and factory.count("deploy") == 0


# Decision 6: reconciliation needs current authority ---------------------------


def test_revoked_effect_stays_uncertain_until_the_revocation_is_lifted(rig):
    spy = Spy()
    spy.verdict = Done()
    tool, operation_id = interrupted(rig, spy)
    revoked = [Revocations(entries=(Revocation(tool="apply_patch"),))]
    engine = rig.engine(tool, revocations=lambda: revoked[0])
    assert (
        engine.settle(rig.run_id, operation_id) == ToolStatus.PAUSED
        and spy.reconciled == []
    )
    revoked[0] = Revocations()
    assert (
        engine.settle(rig.run_id, operation_id) == ToolStatus.COMPLETED
        and len(spy.calls) == 1
    )


# Bindings: the approved AC02 cases use a classification that is itself invalid --


@pytest.mark.parametrize(
    ("case", "message"),
    [
        ("missing", "exactly one binding"),
        ("duplicate", "bound twice"),
        ("orphan", "exactly one binding"),
        ("wrong_version", "exactly one binding"),
        ("classification", "classification"),
    ],
)
def test_each_binding_fault_is_rejected_for_its_own_reason(case, message):
    spy = Spy()
    tool = read_tool(spy)
    good = ToolBinding(tool.identity, spy.handler)
    other = ToolBinding(ToolIdentity(name="read_thing", version="2.0.0"), spy.handler)
    bindings = {
        "missing": (),
        "duplicate": (good, good),
        "orphan": (good, other),
        "wrong_version": (other,),
        "classification": (ToolBinding(tool.identity, spy.handler, simulated=True),),
    }[case]
    with pytest.raises(ConfigurationError, match=message):
        ToolRegistry((tool,), bindings=bindings).freeze()


def test_explicit_bindings_are_what_runs(rig):
    declared, bound = Spy(), Spy()
    tool = read_tool(declared)
    engine = harness.ToolEngine(
        rig.ledger,
        ToolRegistry((tool,), bindings=(ToolBinding(tool.identity, bound.handler),)),
        harness.policy(),
    )
    assert run(engine, rig.context(), "read_thing").status == ToolStatus.COMPLETED
    assert len(bound.calls) == 1 and declared.calls == []


# The revocation source does not depend on where the process was started --------


def test_the_working_directory_cannot_replace_the_owner_revocations(
    tmp_path, monkeypatch
):
    elsewhere = tmp_path / "elsewhere"
    (elsewhere / "config").mkdir(parents=True)
    (elsewhere / "config" / "revocations.yaml").write_text(
        "entries: [{}]\n"
    )  # a stranger's file
    monkeypatch.chdir(elsewhere)
    factory = Factory(tmp_path)
    assert (
        factory.runtime.revocations
        == OWNER_REVOCATIONS
        == Path(__file__).parents[2] / "config/revocations.yaml"
    )
    assert factory.finish(factory.start()).status == Status.COMPLETED


def test_a_missing_revocation_source_denies_every_effect(tmp_path):
    factory = Factory(tmp_path, revocations=tmp_path / "absent.yaml")
    factory.start()
    assert factory.world.performed == []


def test_a_relative_revocation_path_is_refused(tmp_path):
    with pytest.raises(ConfigurationError):
        Factory(tmp_path, revocations=Path("config/revocations.yaml"))


# Reviewer findings -------------------------------------------------------------


class Content(Record):
    content: str


def test_secret_output_is_redacted_when_the_request_is_clean(rig):
    spy = Spy()
    secret = "sk-" + "c" * 24  # synthetic
    spy.output = Content(content=secret)
    result = run(
        rig.engine(read_tool(spy, output_model=Content)), rig.context(), "read_thing"
    )
    assert (
        result.status == ToolStatus.COMPLETED and secret not in result.model_dump_json()
    )
    assert secret not in str(rig.ledger.evidence(result.result_ref))


class Files(Record):
    files: dict[str, str]


def test_mapping_keys_in_a_path_field_are_checked(rig):
    spy = Spy()
    engine = rig.engine(write_tool(spy, input_model=Files, path_arguments=("files",)))
    result = engine.execute(
        rig.context(),
        ToolCall(
            call_id="c", name="apply_patch", arguments={"files": {"../outside": "x"}}
        ),
        operation_key="k",
    )
    assert result.error.code == "path_violation" and spy.calls == []


def test_repository_configuration_cannot_reshape_the_tag_list(rig, tmp_path):
    path = repository(tmp_path / "columns", "v1", "v2")
    git(path, "config", "column.tag", "always")
    result = run(
        rig.engine(fetch_git_tags()), rig.context(repository=path), "fetch_git_tags"
    )
    assert result.output == {"tags": ["v1", "v2"]}


def test_no_operation_lock_outlives_its_operation(rig):
    spy = Spy()
    run(rig.engine(write_tool(spy)), rig.context())
    assert {path.name for path in rig.ledger.path.parent.glob("*.lock")} == {
        f"{rig.ledger.path.name}.maintenance.lock"
    }
