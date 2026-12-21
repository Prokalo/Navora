"""SPEC-003.4 S01, S02, S06, S13: only a verified sandbox and its own handler admit real execution."""

import json
import subprocess
from dataclasses import FrozenInstanceError, replace

import pytest
import tool_harness as harness
from test_agent_acceptance import world  # noqa: F401  (the agent rig)
from test_agent_graph import Script, final, tools
from test_te_authority import TIERS, tier_tool
from tool_harness import Crash, Done, Spy, read_tool, run, write_tool

from navora.config import ConfigurationError
from navora.contracts.execution import ToolStatus
from navora.contracts.state import ErrorCategory, Status
from navora.graph.models import ModelResponse
from navora.sandbox import REQUIRED, IsolatedHandler, Sandbox
from navora.sandbox.admission import _mint as issue
from navora.tools.contracts import (
    CEILING,
    Risk,
    ToolBinding,
    ToolCall,
    ToolRegistry,
    TransientFailure,
)
from navora.tools.engine import ToolEngine
from navora.tools.git_tags import fetch_git_tags

SANDBOX = issue("test-backend", REQUIRED)
OTHER = issue("other-backend", REQUIRED)


class Real(IsolatedHandler):
    """A real (non-mock) controlled-execution handler that counts every run."""

    def __init__(self, sandbox):
        super().__init__(sandbox)
        self.calls, self.fail, self.during = [], [], None

    def job(self, context, arguments):
        self.calls.append(context)
        if self.during:
            self.during()
        if self.fail:
            raise self.fail.pop(0)
        return ["child"], b"{}"

    def parse(self, reply):
        return Done()


@pytest.fixture(autouse=True)
def no_child(monkeypatch):
    """The fixed call reaches run_isolated; the child itself is proven in tests/unit/test_sandbox_*.py."""
    monkeypatch.setattr(
        "navora.sandbox.process.run_isolated", lambda *args, **kwargs: b"{}"
    )


def real_tool(handler, spy=None, **changes):
    """T3 declared real: only an IsolatedHandler may be registered for it."""
    return write_tool(
        spy or Spy(),
        handler=handler,
        risk=Risk.T3,
        allowed_actors=CEILING[Risk.T3],
        path_arguments=(),
        **{**TIERS[Risk.T3], "mock": False, **changes},
    )


@pytest.fixture
def rig(ledger, intake, tmp_path):
    return harness.Rig(ledger, intake, tmp_path)


def denied_with(result, code, *spies):
    assert result.status == ToolStatus.DENIED and result.output is None
    assert result.error.kind == ErrorCategory.AUTHORIZATION_DENIED
    assert result.error.code == code
    assert all(not item.calls for item in spies)


def go(rig, tool, sandbox, key="k", **options):
    return run(rig.engine(tool, sandbox=sandbox, **options), rig.context(), key=key)


# S06: the simulated flag cannot admit a real handler -----------------------------


def test_s06_a_verified_sandbox_runs_its_own_handler_once(rig):
    handler = Real(SANDBOX)
    assert go(rig, real_tool(handler), SANDBOX).status == ToolStatus.COMPLETED
    assert len(handler.calls) == 1


@pytest.mark.parametrize(
    "claim",
    [
        pytest.param(False, id="no-sandbox"),
        pytest.param(True, id="simulated-flag"),
        pytest.param("docker", id="unknown-backend-name"),
        pytest.param(Sandbox("test-backend", REQUIRED), id="forged-never-probed"),
        pytest.param(issue("weak", frozenset({"network"})), id="missing-denials"),
    ],
)
def test_s06_no_claim_but_a_verified_sandbox_admits_a_real_handler(rig, claim):
    handler = Real(SANDBOX)
    denied_with(go(rig, real_tool(handler), claim), "no_sandbox", handler)


def test_s06_a_verified_sandbox_does_not_admit_a_handler_bound_to_another(rig):
    handler = Real(OTHER)
    denied_with(go(rig, real_tool(handler), SANDBOX), "handler_not_isolated", handler)


def test_s06_the_flag_still_admits_a_mock_and_only_a_mock(rig):
    mock = Spy()
    assert go(rig, real_tool(mock.handler, mock, mock=True), True).status == (
        ToolStatus.COMPLETED
    )
    assert len(mock.calls) == 1
    handler = Real(SANDBOX)
    denied_with(go(rig, real_tool(handler), True, key="real"), "no_sandbox", handler)


def test_s06_a_handler_rebound_mid_flight_is_not_retried_or_reconciled(rig):
    handler, spy = Real(SANDBOX), Spy()
    spy.verdict = Done()
    handler.during = lambda: setattr(handler, "sandbox", OTHER)
    handler.fail = [TransientFailure()]
    result = go(rig, real_tool(handler, spy), SANDBOX)
    # The retry is denied; a mutation is then reconciled first, and that needs admission too.
    assert result.status == ToolStatus.PAUSED and result.output is None
    assert result.error.code == "reconciliation_denied"
    assert len(handler.calls) == 1 and spy.reconciled == []


@pytest.mark.parametrize("crash_at", ["before_execution", "after_effect"])
def test_s06_a_resumed_operation_is_re_authorized_before_the_handler_or_reconciler(
    rig, crash_at
):
    handler, spy = Real(SANDBOX), Spy()
    spy.verdict = Done()
    tool = real_tool(handler, spy)

    def crash(point):
        if point == crash_at:
            raise Crash

    with pytest.raises(Crash):
        run(rig.engine(tool, sandbox=SANDBOX, crash=crash), rig.context())
    before = len(handler.calls)
    result = run(rig.engine(tool, sandbox=True), rig.context())  # restarted on the flag
    assert result.status != ToolStatus.COMPLETED and result.output is None
    assert len(handler.calls) == before and spy.reconciled == []


def test_s06_a_cached_result_never_runs_the_handler_again(rig):
    handler = Real(SANDBOX)
    tool = real_tool(handler)
    assert go(rig, tool, SANDBOX).status == ToolStatus.COMPLETED
    assert go(rig, tool, True).status == ToolStatus.COMPLETED  # replay, reused
    denied_with(go(rig, tool, True, key="new"), "no_sandbox")
    assert len(handler.calls) == 1


# S13: nothing bypasses admission --------------------------------------------------


def test_s13_a_real_controlled_tool_needs_an_isolated_handler_to_register(rig):
    plain = Spy()
    with pytest.raises(ConfigurationError):
        ToolRegistry((real_tool(plain.handler),))

    class Claims:  # carries the attribute without the identity
        sandbox = SANDBOX

        def __call__(self, context, arguments):
            return Done()

    with pytest.raises(ConfigurationError):
        ToolRegistry((real_tool(Claims()),))
    with pytest.raises(ConfigurationError):  # a binding supplied beside the definition
        ToolRegistry(
            (real_tool(None),),
            bindings=(
                ToolBinding(identity=real_tool(None).identity, handler=plain.handler),
            ),
        )


@pytest.mark.parametrize("risk", [Risk.T2, Risk.T4, Risk.T5])
def test_s13_an_isolated_handler_registers_no_other_unsafe_tier(risk):
    tool = replace(tier_tool(risk, Spy()), handler=Real(SANDBOX), mock=False)
    with pytest.raises(ConfigurationError):
        ToolRegistry((tool,))


def test_s13_a_real_tool_cannot_declare_network_destinations():
    with pytest.raises(ConfigurationError):
        ToolRegistry((real_tool(Real(SANDBOX), network_destinations=("example.com",)),))


def test_s13_a_registration_cannot_be_changed_once_the_engine_froze_it(rig):
    handler, spy = Real(SANDBOX), Spy()
    registry = ToolRegistry((real_tool(handler), read_tool(spy)))
    engine = ToolEngine(rig.ledger, registry, harness.policy(), sandbox=SANDBOX)
    with pytest.raises(ConfigurationError):
        registry.register(read_tool(spy, name="late_tool"))
    with pytest.raises(TypeError):
        engine.registry.bindings["apply_patch", "1.0.0"] = None
    with pytest.raises(FrozenInstanceError):
        engine.registry.get("apply_patch").mock = True  # a definition is immutable


@pytest.mark.parametrize(
    "name",
    [
        "shell",
        "bash",
        "run_command",
        "run_tests; rm -rf /",
        "str_replace_based_edit_tool",
        "web_search",
        "code_execution",
        "mcp__server__tool",
        "PreToolUse",
        "post_tool_hook",
    ],
)
def test_s13_native_mcp_hook_and_shell_names_are_not_tools(rig, name):
    spy = Spy()
    engine = rig.engine(read_tool(spy))
    assert engine.registry.get(name) is None
    result = run(engine, rig.context(), name)
    denied_with(result, "unknown_tool", spy)


def test_s13_a_model_cannot_supply_identity_or_authority_or_a_command(rig):
    spy = Spy()
    engine = rig.engine(read_tool(spy))
    for forged in ({"run_id": "x"}, {"workflow_authorized": True}, {"command": "id"}):
        result = run(engine, rig.context(), "read_thing", key=str(forged), **forged)
        assert result.status == ToolStatus.FAILED and result.output is None
        assert result.error.code == "invalid_arguments"
    assert spy.calls == []
    from pydantic import create_model

    from navora.contracts.state import Record

    forged_model = create_model(
        "Forged", __base__=Record, workflow_authorized=(bool, False)
    )
    with pytest.raises(ConfigurationError):
        ToolRegistry((read_tool(spy, name="forged", input_model=forged_model),))


def test_s13_untrusted_command_arguments_never_start_a_process(
    rig, tmp_path, monkeypatch
):
    started = []
    monkeypatch.setattr(
        subprocess, "Popen", lambda *a, **k: started.append((a, k)) or pytest.fail()
    )
    result = run(
        rig.engine(fetch_git_tags()),
        rig.context(),
        "fetch_git_tags",
        command="touch /tmp/pwned",
        git_dir="/",
    )
    assert result.status == ToolStatus.FAILED and result.output is None
    assert result.error.code == "invalid_arguments" and started == []


# S01 / S02: the provider only returns data; the engine alone runs a handler -------


class Capturing(Script):
    def complete(self, request, **kw):
        self.keywords = kw
        return super().complete(request, **kw)


def test_s01_the_provider_receives_data_and_no_executable_path(world):  # noqa: F811
    model = Capturing(tools("get_specification"), final())
    assert world.run(model).status == Status.COMPLETED
    request = model.requests[0]
    assert set(model.keywords) == {
        "cancel",
        "seconds",
    }  # no engine, registry or handler
    wire = json.dumps(request.model_dump(mode="json"))  # only JSON values
    assert json.loads(wire)["tools"] == [dict(item) for item in request.tools]
    assert request.tools and all(
        set(item) <= {"name", "version", "description", "parameters"}
        for item in request.tools
    )
    assert not {"shell", "bash", "run_tests"} & {item["name"] for item in request.tools}


def test_s01_adversarial_output_runs_nothing_outside_the_engine(world):  # noqa: F811
    spy = Spy()
    registry = ToolRegistry((read_tool(spy),))
    attack = ModelResponse(
        tool_calls=(
            ToolCall(call_id="a", name="read_thing", arguments={"run_id": "forged"}),
            ToolCall(call_id="b", name="bash", arguments={"command": "rm -rf /"}),
            ToolCall(call_id="c", name="read_thing; rm -rf /"),
            ToolCall(call_id="d", name="read_thing"),
        )
    )
    model = Script(attack, final())
    assert world.run(model, registry=registry).status == Status.COMPLETED
    assert len(spy.calls) == 1  # only the one valid call
    (invocation,) = spy.calls
    assert invocation.dispatch_id is not None and invocation.operation_id is not None
    assert (
        len(world.events("tool.started")) == 1
        and not world.events("tool.completed")[1:]
    )
    assert str(invocation.run_id) != "forged"


def test_s06_a_subclass_cannot_replace_the_call_that_runs_in_the_child():
    with pytest.raises(TypeError, match="run_isolated"):

        class Forged(
            IsolatedHandler
        ):  # the round-2 forgery: parent-process code behind a minted sandbox
            def __call__(self, context, arguments):
                return Done()


def test_s06_a_call_replaced_after_the_fact_is_denied_before_it_runs(rig):
    class Patched(Real):
        pass

    ran = []
    Patched.__call__ = lambda self, context, arguments: ran.append(1) or Done()
    handler = Patched(SANDBOX)
    denied_with(go(rig, real_tool(handler), SANDBOX), "handler_not_isolated", handler)
    assert not ran


def test_s06_a_sandbox_cannot_be_issued_outside_the_backend_probe():
    import navora.sandbox as package
    from navora.sandbox import admission

    assert not hasattr(package, "issue") and not hasattr(admission, "issue")


def test_s06_the_fixed_call_runs_the_job_through_run_isolated(monkeypatch):
    seen = []
    monkeypatch.setattr(
        "navora.sandbox.process.run_isolated",
        lambda sandbox, argv, request, **kwargs: seen.append((sandbox, argv, request))
        or b"{}",
    )
    handler = Real(SANDBOX)
    assert isinstance(handler(None, {}), Done)
    assert seen == [(SANDBOX, ["child"], b"{}")]


def test_s13_a_simulated_tool_cannot_carry_an_isolated_handler():
    with pytest.raises(ConfigurationError):
        ToolRegistry((replace(real_tool(Real(SANDBOX)), mock=True),))


def test_s13_a_read_only_tool_cannot_carry_an_isolated_handler_without_sandbox_isolation():
    tool = read_tool(Spy(), handler=Real(SANDBOX), mock=False)
    with pytest.raises(ConfigurationError, match="requires sandbox isolation"):
        ToolRegistry((tool,))
