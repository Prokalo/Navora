"""SPEC-002.4 AC01-AC06, AC11, AC15: one boundary, bindings, identity, revocation, paths and approvals."""

from collections import Counter
from dataclasses import fields
from pathlib import Path
from uuid import uuid4

import pytest
import tool_harness as harness
from factory import Factory
from helpers import archived_event
from tool_harness import Crash, Spy, read_tool, refused, run, write_tool

from navora.config import ConfigurationError
from navora.contracts.execution import ToolStatus
from navora.contracts.state import (
    AcceptanceCriterion,
    Action,
    DecisionType,
    ErrorCategory,
    Record,
    Requirement,
)
from navora.graph import runtime as runtime_module
from navora.human import HumanGate, HumanReply, MockTelegram, Notifier
from navora.ledger.store import Ledger
from navora.policy import load_policy
from navora.tools import contracts
from navora.tools.contracts import (
    CEILING,
    Actor,
    Approval,
    Isolation,
    Revocation,
    Revocations,
    Risk,
    Scope,
    SideEffect,
    ToolRegistry,
)
from navora.tools.engine import ToolEngine

CONFIG = Path(__file__).parents[2] / "config"


@pytest.fixture
def rig(ledger, intake, tmp_path):
    return harness.Rig(ledger, intake, tmp_path)


def denied(result, spy) -> None:
    assert result.status == ToolStatus.DENIED and result.output is None
    assert result.error.kind == ErrorCategory.AUTHORIZATION_DENIED
    assert spy.calls == [] and spy.reconciled == []


# AC01 ------------------------------------------------------------------------


def test_ac01_every_simulated_effect_went_through_the_engine(tmp_path):
    factory = Factory(tmp_path)
    done = factory.finish(factory.start())
    started = Counter(
        factory.state(done).operations[str(item.operation_id)].name
        for item in factory.events(done, "tool.started")
    )
    performed = Counter(item.split(":")[0] for item in factory.world.performed)
    assert performed and all(
        started[name] == count for name, count in performed.items()
    )


# AC02 ------------------------------------------------------------------------


def test_ac02_published_registry_manifest_is_unchanged(tmp_path):
    """Captured at 6689414; run_tests 1.1.0 published for O-09 (SPEC-002.6 round 2).

    Per-tool digests are in fixtures/published_tools.json.
    """
    runtime = Factory(tmp_path).runtime
    registry = runtime.services(runtime.policy).engine.registry
    assert (
        registry.digest == "reg-5d41d5ab41c6a5a1da34dbfd"
        and len(registry.definitions) == 21
    )
    assert {name: version for name, (version, _) in registry.pins.items()} == {
        name: "1.1.0" if name == "run_tests" else "1.0.0" for name in registry.pins
    }


def test_ac02_frozen_definitions_carry_no_executable_callbacks(tmp_path):
    runtime = Factory(tmp_path).runtime
    registry = runtime.services(runtime.policy).engine.registry
    for tool in (*registry.definitions.values(), *registry.selected.values()):
        carried = [
            item.name
            for item in fields(tool)
            if item.name in {"handler", "reconcile"}
            and getattr(tool, item.name) is not None
        ]
        assert carried == [], tool.name


@pytest.mark.parametrize("case", ["missing", "duplicate", "orphan", "wrong_version"])
def test_ac02_incomplete_or_ambiguous_bindings_are_rejected(case):
    binding_type = harness.need_attribute(contracts, "ToolBinding")
    harness.need_parameter(ToolRegistry, "bindings")
    spy = Spy()
    tool = read_tool(spy)
    good = binding_type(identity=tool.identity, handler=spy.handler, simulated=True)
    other = binding_type(
        identity=contracts.ToolIdentity(name="read_thing", version="2.0.0"),
        handler=spy.handler,
        simulated=True,
    )
    bindings = {
        "missing": (),
        "duplicate": (good, good),
        "orphan": (good, other),
        "wrong_version": (other,),
    }[case]
    with pytest.raises(ConfigurationError):
        ToolRegistry((tool,), bindings=bindings).freeze()


# AC03 ------------------------------------------------------------------------

TIERS = {
    Risk.T0: {"side_effect": SideEffect.READ_ONLY, "scopes": {Scope.OWN_RUN}},
    Risk.T1: {"side_effect": SideEffect.READ_ONLY, "scopes": {Scope.REPOSITORY}},
    Risk.T2: {},
    Risk.T3: {
        "side_effect": SideEffect.CONTROLLED_EXECUTION,
        "scopes": {Scope.REPOSITORY},
        "isolation": Isolation.SANDBOX,
    },
    Risk.T4: {
        "side_effect": SideEffect.EXTERNAL_MUTATION,
        "scopes": {Scope.DELIVERY_TARGET},
        "approval": Approval.WORKFLOW,
        "model_callable": False,
        "isolation": Isolation.NONE,
    },
    Risk.T5: {
        "side_effect": SideEffect.CRITICAL,
        "scopes": {Scope.DELIVERY_TARGET},
        "approval": Approval.HUMAN,
        "approval_action": "merge",
        "model_callable": False,
        "isolation": Isolation.NONE,
    },
}


def tier_tool(risk, spy):
    read = risk in {Risk.T0, Risk.T1}
    return write_tool(
        spy,
        **{
            "risk": risk,
            "allowed_actors": CEILING[risk],
            "path_arguments": (),
            **(
                {
                    "replay_policy": "safe_read",
                    "reconcile": None,
                    "isolation": Isolation.NONE,
                }
                if read
                else {}
            ),
            **TIERS[risk],
        },
    )


@pytest.mark.parametrize(
    ("risk", "actor"),
    [(risk, actor) for risk in Risk for actor in Actor if actor not in CEILING[risk]],
)
def test_ac03_roles_above_the_ceiling_are_denied(rig, risk, actor):
    spy = Spy()
    context = rig.context(actor, workflow_authorized=actor == Actor.CONTROLLER)
    denied(run(rig.engine(tier_tool(risk, spy)), context), spy)


@pytest.mark.parametrize(
    ("risk", "actor"),
    [
        (Risk.T0, Actor.PLANNER),
        (Risk.T1, Actor.RESEARCHER),
        (Risk.T2, Actor.BUILDER),
        (Risk.T4, Actor.CONTROLLER),
    ],
)
def test_ac03_eligible_roles_are_permitted(rig, risk, actor):
    spy = Spy()
    context = rig.context(actor, workflow_authorized=actor == Actor.CONTROLLER)
    assert (
        run(rig.engine(tier_tool(risk, spy)), context).status == ToolStatus.COMPLETED
        and len(spy.calls) == 1
    )


@pytest.mark.parametrize(
    "case", ["narrower_role", "workflow_only", "no_workflow_grant", "child_delivery"]
)
def test_ac03_ceiling_alone_grants_nothing(rig, case):
    spy = Spy()
    controller = rig.context(Actor.CONTROLLER, workflow_authorized=True)
    tool, context = {
        "narrower_role": (read_tool(spy), controller),
        "workflow_only": (read_tool(spy, model_callable=False), rig.context()),
        "no_workflow_grant": (tier_tool(Risk.T4, spy), rig.context(Actor.CONTROLLER)),
        "child_delivery": (
            tier_tool(Risk.T5, spy),
            rig.context(
                Actor.CONTROLLER, workflow_authorized=True, spec_id=rig.child()
            ),
        ),
    }[case]
    denied(run(rig.engine(tool), context, tool.name), spy)


# AC04 ------------------------------------------------------------------------


@pytest.mark.parametrize(
    "field",
    ["actor", "run_id", "repository", "workflow_authorized", "operation_attempt_id"],
)
def test_ac04_authority_supplied_as_an_argument_never_dispatches(rig, field):
    spy = Spy()
    result = run(rig.engine(write_tool(spy)), rig.context(), **{field: "controller"})
    assert (
        result.status == ToolStatus.FAILED
        and result.error.code == "invalid_arguments"
        and spy.calls == []
    )


def test_ac04_nested_authority_cannot_be_declared():
    class Nested(Record):
        run_id: str

    class Wrapper(Record):
        options: Nested

    with pytest.raises(ConfigurationError):
        ToolRegistry((write_tool(Spy(), input_model=Wrapper, path_arguments=()),))


def test_ac04_unknown_run_is_refused(rig):
    spy = Spy()
    engine = rig.engine(write_tool(spy))
    assert refused(lambda: run(engine, rig.context(run_id=uuid4())))
    assert spy.calls == []


def test_ac04_unknown_specification_is_denied(rig):
    spy = Spy()
    denied(run(rig.engine(write_tool(spy)), rig.context(spec_id=uuid4())), spy)


@pytest.mark.parametrize("case", ["unknown_execution", "execution_of_another_role"])
def test_ac04_execution_must_belong_to_the_caller(rig, case):
    spy = Spy()
    execution_id = uuid4() if case == "unknown_execution" else rig.execution("planner")
    denied(
        run(rig.engine(write_tool(spy)), rig.context(execution_id=execution_id)), spy
    )


def test_ac04_diagnosis_of_another_specification_is_denied(rig):
    spy = Spy()
    diagnosis_id = str(uuid4())
    archived_event(
        rig.ledger,
        rig.run_id,
        rig.child(),
        "diagnosis.started",
        diagnosis_id,
        {"diagnosis_id": diagnosis_id, "failure_stage": "integration"},
    )
    engine = rig.engine(read_tool(spy, requires_diagnosis=True))
    denied(run(engine, rig.context(diagnosis_id=diagnosis_id), "read_thing"), spy)


def test_ac04_finished_run_gets_no_new_effect(rig):
    spy = Spy()
    rig.cancel()
    denied(run(rig.engine(write_tool(spy)), rig.context()), spy)


def test_ac04_ungranted_scope_is_denied(rig):
    spy = Spy()
    engine = rig.engine(read_tool(spy, scopes={Scope.EXTERNAL_DOCS}))
    denied(run(engine, rig.context(), "read_thing"), spy)


@pytest.mark.parametrize("target", ["assigned", "repository", "workspace"])
def test_ac04_runtime_composition_enforces_assigned_roots(
    tmp_path, monkeypatch, target
):
    spy = Spy()
    published = runtime_module.retrieval_tools
    monkeypatch.setattr(
        runtime_module,
        "retrieval_tools",
        lambda ledger: (*published(ledger), write_tool(spy)),
    )
    factory = Factory(tmp_path)
    runtime = factory.runtime
    intake = runtime.intake(
        project_id=uuid4(),
        spec_name="root",
        objective="x",
        requirements=(Requirement(key="R1", text="x"),),
        acceptance_criteria=(
            AcceptanceCriterion(key="A1", text="x", requirement_keys=("R1",)),
        ),
    )
    run_id = runtime.create(intake)
    spec_id = harness.initialize_root(runtime.ledger, run_id, intake)
    harness.repository(runtime.repository, "mine")
    other = harness.repository(tmp_path / "other-repo", "stolen")
    workspace = runtime.workspaces / str(spec_id)
    workspace.mkdir(parents=True)
    context = contracts.ToolContext(
        run_id=run_id,
        spec_id=spec_id,
        actor=Actor.BUILDER,
        repository=other if target == "repository" else runtime.repository,
        workspace=other if target == "workspace" else workspace,
    )
    name = "apply_patch" if target == "workspace" else "fetch_git_tags"
    result = run(
        runtime.run_services(run_id).engine, context, name
    )  # the run's own pins
    if target == "assigned":
        assert result.output == {"tags": ["mine"]}
    else:
        denied(result, spy)


# AC13 (disclosure) -----------------------------------------------------------


def test_ac13_cached_result_is_not_disclosed_to_an_unauthorized_caller(rig):
    spy = Spy()
    engine = rig.engine(read_tool(spy))
    first = run(engine, rig.context(), "read_thing")
    head = rig.ledger.head(rig.run_id)
    assert refused(lambda: run(engine, rig.context(Actor.PLANNER), "read_thing"))
    assert (
        rig.ledger.state(rig.run_id).operations[str(first.operation_id)].status
        == ToolStatus.COMPLETED
    )
    assert (
        len(spy.calls) == 1 and rig.ledger.head(rig.run_id) > head
    )  # the denied access is audited


# AC05 ------------------------------------------------------------------------


def revocable(rig, spy, state, **options):
    harness.need_parameter(ToolEngine, "revocations")
    return rig.engine(write_tool(spy), revocations=lambda: state[0], **options)


def test_ac05_explicitly_empty_revocations_permit(rig):
    spy = Spy()
    assert (
        run(revocable(rig, spy, [Revocations()]), rig.context()).status
        == ToolStatus.COMPLETED
    )


@pytest.mark.parametrize(
    "current",
    [
        Revocations(entries=(Revocation(actor=Actor.BUILDER),)),
        Revocations(entries=(Revocation(tool="apply_patch"),)),
        Revocations(entries=(Revocation(),)),
        None,
    ],
    ids=["actor", "tool", "wildcard", "unverifiable"],
)
def test_ac05_revoked_or_unverifiable_state_denies(rig, current):
    spy = Spy()
    denied(run(revocable(rig, spy, [current]), rig.context()), spy)


def test_ac05_revocation_during_backoff_stops_the_retry(rig):
    spy, state = Spy(), [Revocations()]
    spy.fail = [contracts.TransientFailure()]
    engine = revocable(
        rig,
        spy,
        state,
        sleep=lambda _: state.__setitem__(0, Revocations(entries=(Revocation(),))),
    )
    assert refused(lambda: run(engine, rig.context())) and len(spy.calls) == 1


def test_ac05_revocation_is_reread_on_resume(rig):
    spy, state = Spy(), [Revocations()]
    spy.verdict = contracts.NOT_EXECUTED

    def crash(point):
        if point == "before_execution":
            raise Crash

    with pytest.raises(Crash):
        run(revocable(rig, spy, state, crash=crash), rig.context())
    state[0] = Revocations(entries=(Revocation(),))
    assert (
        refused(lambda: run(revocable(rig, spy, state), rig.context()))
        and spy.calls == []
    )


def test_ac05_revoked_caller_gets_no_cached_result(rig):
    spy, state = Spy(), [Revocations()]
    engine = revocable(rig, spy, state)
    run(engine, rig.context())
    state[0] = Revocations(entries=(Revocation(),))
    assert refused(lambda: run(engine, rig.context())) and len(spy.calls) == 1


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ("entries: []\n", Revocations()),
        (None, None),
        ("", None),
        ("entries: [\n", None),
        ("entries: []\nentries: []\n", None),
        ("entries: [{actor: nobody}]\n", None),
        (b"\xff\xfe", None),
    ],
    ids=[
        "empty_set",
        "missing",
        "blank",
        "syntax",
        "duplicate_key",
        "unknown_actor",
        "undecodable",
    ],
)
def test_ac05_revocation_source_is_verified_or_unverifiable(
    tmp_path, content, expected
):
    load = harness.need_attribute(contracts, "load_revocations")
    path = tmp_path / "revocations.yaml"
    if content is not None:
        path.write_bytes(content if isinstance(content, bytes) else content.encode())
    assert load(path) == expected


def test_ac05_repository_ships_an_explicitly_empty_revocation_source():
    source = CONFIG / "revocations.yaml"
    assert source.is_file() and source.read_text().strip().endswith("entries: []")
    load_policy(CONFIG)  # the policy loader still accepts the directory


def test_ac05_runtime_composition_reads_current_revocations(tmp_path):
    harness.need_parameter(runtime_module.Runtime, "revocations")
    source = tmp_path / "revocations.yaml"
    source.write_text("entries: [{}]\n")
    factory = Factory(tmp_path, revocations=source)
    factory.start()
    assert factory.world.performed == []


# AC06 ------------------------------------------------------------------------


@pytest.mark.parametrize(
    "path",
    [
        "../outside",
        "/etc/passwd",
        "a\0b",
        ".env",
        ".ENV",
        ".git/config",
        "keys/id_rsa",
        "{inside}",
        "sub/../a.py",
        "a\\..\\..\\b",
        "",
    ],
    ids=[
        "traversal",
        "absolute",
        "nul",
        "env",
        "env_case",
        "git",
        "key",
        "absolute_inside",
        "internal_dotdot",
        "backslash",
        "empty",
    ],
)
def test_ac06_unsafe_paths_are_denied(rig, path):
    spy = Spy()
    denied(
        run(
            rig.engine(write_tool(spy)),
            rig.context(),
            path=path.format(inside=rig.workspace / "a.py"),
        ),
        spy,
    )


def test_ac06_ordinary_relative_path_is_permitted(rig):
    spy = Spy()
    assert (
        run(rig.engine(write_tool(spy)), rig.context(), path="src/a.py").status
        == ToolStatus.COMPLETED
    )


@pytest.mark.parametrize("case", ["into_protected", "protected_alias", "escape"])
def test_ac06_symlinks_cannot_bypass_protection(rig, tmp_path, case):
    spy = Spy()
    (rig.workspace / "plain.txt").write_text("x")
    link, target = {
        "into_protected": ("notes", rig.workspace / ".env"),
        "protected_alias": (".env", rig.workspace / "plain.txt"),
        "escape": ("out", tmp_path),
    }[case]
    (rig.workspace / link).symlink_to(target)
    denied(run(rig.engine(write_tool(spy)), rig.context(), path=link), spy)


@pytest.mark.parametrize("sidecar", ["", "-wal", "-shm"])
def test_ac06_ledger_and_sidecars_are_protected_under_any_name(
    intake, tmp_path, sidecar
):
    (tmp_path / "assigned-workspace").mkdir()
    rig = harness.Rig(
        Ledger(tmp_path / "assigned-workspace" / "state.sqlite"), intake, tmp_path
    )
    spy = Spy()
    denied(
        run(rig.engine(write_tool(spy)), rig.context(), path="state.sqlite" + sidecar),
        spy,
    )


def test_ac06_caller_protected_paths_are_denied(rig):
    spy = Spy()
    engine = rig.engine(write_tool(spy), protected_paths=(rig.workspace / "policy",))
    denied(run(engine, rig.context(), path="policy/security.yaml"), spy)


class Paths(Record):
    paths: tuple[str, ...]


class Target(Record):
    path: str


class Nested(Record):
    target: Target


@pytest.mark.parametrize(
    ("model", "name", "value"),
    [
        (Paths, "paths", ["ok.py", "../outside"]),
        (Nested, "target", {"path": "../outside"}),
    ],
    ids=["list", "nested_object"],
)
def test_ac06_nested_path_fields_are_checked(rig, model, name, value):
    spy = Spy()
    engine = rig.engine(write_tool(spy, input_model=model, path_arguments=(name,)))
    result = engine.execute(
        rig.context(),
        contracts.ToolCall(call_id="c", name="apply_patch", arguments={name: value}),
        operation_key="k",
    )
    denied(result, spy)


# AC11 ------------------------------------------------------------------------


@pytest.fixture
def approval(rig):
    gate = HumanGate(rig.ledger, harness.policy(), Notifier(rig.ledger, MockTelegram()))
    archived_event(
        rig.ledger,
        rig.run_id,
        rig.spec_id,
        "delivery.updated",
        "pr",
        {"pr_url": "pr/1", "commit_sha": "abc", "checks_passed": True},
    )
    decision = gate.request(
        rig.run_id,
        rig.spec_id,
        "approve:abc",
        decision_type=DecisionType.APPROVAL,
        action="merge",
        reason="Approve",
        pr_url="pr/1",
        commit_sha="abc",
    )

    def decide(action=Action.APPROVE, consume=True):
        state = rig.ledger.state(rig.run_id)
        gate.submit(
            HumanReply(
                decision_id=decision.decision_id,
                project_id=state.run.project_id,
                run_id=rig.run_id,
                spec_id=rig.spec_id,
                actor="owner",
                chat_id="chat",
                token="mock-token",
                action=action,
                pr_url="pr/1",
                commit_sha="abc",
            )
        )
        if consume:
            gate.consume(rig.run_id, decision.decision_id)
        return rig.context(
            Actor.CONTROLLER,
            workflow_authorized=True,
            approval_id=decision.decision_id,
            commit_sha="abc",
        )

    return decide


def merge(rig, spy, context, key="merge", **changes):
    tool = write_tool(
        spy,
        **{
            "risk": Risk.T5,
            "allowed_actors": CEILING[Risk.T5],
            "path_arguments": (),
            **TIERS[Risk.T5],
            **changes,
        },
    )
    return run(rig.engine(tool), context, key=key)


def test_ac11_valid_approval_permits_once_and_replay_spends_nothing(rig, approval):
    spy, context = Spy(), approval()
    assert merge(rig, spy, context).status == ToolStatus.COMPLETED
    assert merge(rig, spy, context).reused and len(spy.calls) == 1
    second = merge(rig, spy, context, key="again")
    assert second.error.code == "approval_spent" and len(spy.calls) == 1


def test_ac11_approval_is_not_reusable_while_its_effect_is_in_flight(rig, approval):
    spy, context, seen = Spy(), approval(), []
    spy.during = lambda _: seen.append(merge(rig, spy, context, key="concurrent"))
    merge(rig, spy, context)
    assert seen[0].status == ToolStatus.DENIED and len(spy.calls) == 1


@pytest.mark.parametrize(
    "case",
    [
        "no_approval",
        "wrong_commit",
        "wrong_action",
        "pr_changed",
        "checks_failed",
        "rejected",
        "unconsumed",
        "expired",
    ],
)
def test_ac11_stale_or_mismatched_approval_denies(rig, clock, approval, case):
    spy = Spy()
    context = approval(
        Action.REJECT if case == "rejected" else Action.APPROVE,
        consume=case != "unconsumed",
    )
    changes = {}
    if case == "no_approval":
        context = rig.context(
            Actor.CONTROLLER, workflow_authorized=True, commit_sha="abc"
        )
    elif case == "wrong_commit":
        context = rig.context(
            Actor.CONTROLLER,
            workflow_authorized=True,
            approval_id=context.approval_id,
            commit_sha="def",
        )
    elif case == "wrong_action":
        changes = {"approval_action": "deploy"}
    elif case in {"pr_changed", "checks_failed"}:
        archived_event(
            rig.ledger,
            rig.run_id,
            rig.spec_id,
            "delivery.updated",
            case,
            {"pr_url": "pr/2"} if case == "pr_changed" else {"checks_passed": False},
        )
    elif case == "expired":
        clock.advance(86401)
    denied(merge(rig, spy, context, **changes), spy)


# AC15 ------------------------------------------------------------------------


@pytest.mark.parametrize("risk", [Risk.T2, Risk.T3, Risk.T4, Risk.T5])
def test_ac15_real_unsafe_tools_cannot_be_registered(risk):
    with pytest.raises(ConfigurationError):
        ToolRegistry(
            (
                write_tool(
                    Spy(),
                    **{
                        "risk": risk,
                        "allowed_actors": CEILING[risk],
                        "path_arguments": (),
                        **TIERS[risk],
                        "mock": False,
                    },
                ),
            )
        )


def test_ac15_mutation_without_a_workspace_is_denied(rig):
    spy = Spy()
    denied(run(rig.engine(write_tool(spy)), rig.context(workspace=None)), spy)


def test_ac15_binding_cannot_claim_to_be_real_for_a_simulated_declaration():
    binding_type = harness.need_attribute(contracts, "ToolBinding")
    harness.need_parameter(ToolRegistry, "bindings")
    spy = Spy()
    tool = write_tool(spy)
    real = binding_type(
        identity=tool.identity,
        handler=spy.handler,
        reconcile=spy.reconcile,
        simulated=False,
    )
    with pytest.raises(ConfigurationError):
        ToolRegistry((tool,), bindings=(real,)).freeze()


@pytest.mark.parametrize("sandbox", [False, True])
def test_ac15_controlled_execution_needs_the_sandbox_capability(rig, sandbox):
    harness.need_parameter(ToolEngine, "sandbox")
    spy = Spy()
    result = run(rig.engine(tier_tool(Risk.T3, spy), sandbox=sandbox), rig.context())
    assert (result.status == ToolStatus.COMPLETED) is sandbox and len(spy.calls) == int(
        sandbox
    )
