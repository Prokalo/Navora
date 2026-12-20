"""Offloaded context stays retrievable, and only inside its own specification."""

from uuid import uuid4

import pytest
from helpers import archived_event, initialize_root

from navora.contracts.execution import ToolStatus
from navora.policy import Policy
from navora.tools.contracts import Actor, ToolCall, ToolContext, ToolRegistry
from navora.tools.engine import ToolEngine
from navora.tools.retrieval import retrieval_tools


@pytest.mark.parametrize("own_scope", [True, False])
def test_artifacts_are_scoped(ledger, run_id, intake, tmp_path, own_scope):
    spec_id = initialize_root(ledger, run_id, intake)
    owner = spec_id if own_scope else uuid4()
    event = archived_event(
        ledger, run_id, owner, "context.compacted", "k", {}, evidence=("a long log",)
    )
    engine = ToolEngine(ledger, ToolRegistry(retrieval_tools(ledger)), Policy())
    context = ToolContext(
        run_id=run_id, spec_id=spec_id, actor=Actor.BUILDER, repository=tmp_path
    )
    result = engine.execute(
        context,
        ToolCall(
            call_id="c", name="read_artifact", arguments={"ref": event.evidence_refs[0]}
        ),
        operation_key="k",
    )
    if own_scope:
        assert result.output["content"] == "a long log"
    else:
        assert result.status == ToolStatus.FAILED and result.output is None


def test_revocation_covers_cached_and_indirect_disclosure(
    ledger, run_id, intake, tmp_path
):
    from navora.ledger.redaction import canonical
    from navora.ledger.store import Ledger
    from navora.tools.contracts import Revocation, Revocations, ToolDefinition
    from navora.tools.retrieval import Content, NoArguments

    spec_id = initialize_root(ledger, run_id, intake)
    context = ToolContext(
        run_id=run_id, spec_id=spec_id, actor=Actor.BUILDER, repository=tmp_path
    )
    tools = retrieval_tools(ledger)
    source = ToolDefinition(
        **{
            **vars(tools[0]),
            "name": "source_tool",
            "input_model": NoArguments,
            "output_model": Content,
            "handler": lambda *_: Content(ref="external", content="private result"),
        }
    )
    current = Revocations()

    def engine(db):
        return ToolEngine(
            db,
            ToolRegistry((*retrieval_tools(db), source)),
            Policy(),
            revocations=lambda: current,
        )

    executor = engine(ledger)

    def call(name, arguments, *, key=None, actor=Actor.BUILDER):
        from dataclasses import replace

        return executor.execute(
            replace(context, actor=actor),
            ToolCall(call_id=key or name, name=name, arguments=arguments),
            operation_key=key or name,
        )

    result = call("source_tool", {})
    assert result.status == ToolStatus.COMPLETED
    ref = result.result_ref
    copied = archived_event(
        ledger,
        run_id,
        spec_id,
        "context.compacted",
        "copied",
        {},
        evidence=(canonical(result.output), "unrelated private result"),
    )
    args = {"ref": ref}
    retrieval = call("get_tool_result", args)
    assert retrieval.status == ToolStatus.COMPLETED
    assert call("read_artifact", {"ref": copied.evidence_refs[0]}).output
    assert ref in call("list_artifacts", {}).output["refs"]
    assert ref in call("search_artifacts", {"query": "private result"}).output["refs"]

    current = Revocations(
        entries=(Revocation(actor=Actor.BUILDER, tool="source_tool"),)
    )
    for _ in range(2):
        assert call("get_tool_result", args).output is None
        assert call("get_tool_result", args, key=f"fresh-{uuid4()}").output is None
        for blocked in (ref, retrieval.result_ref, copied.evidence_refs[0]):
            assert (
                call(
                    "read_artifact",
                    {"ref": blocked},
                    key=f"read-{uuid4()}",
                    actor=Actor.REVIEWER,
                ).output
                is None
            )
        for name, arguments in (
            ("list_artifacts", {}),
            ("search_artifacts", {"query": "private result"}),
        ):
            assert call(name, arguments).output is None
            visible = call(name, arguments, key=f"fresh-{uuid4()}").output["refs"]
            assert copied.evidence_refs[1] in visible
            assert ref not in visible
            assert retrieval.result_ref not in visible
            assert copied.evidence_refs[0] not in visible
        executor = engine(Ledger(ledger.path))


@pytest.mark.parametrize("revoke_at", ["before-count", "during-count", "after-count"])
def test_revocation_after_context_build_withholds_tool_result_from_model(
    tmp_path, monkeypatch, revoke_at
):
    from factory import Factory

    from navora.context.builder import Kind
    from navora.graph.agent import AgentGraph
    from navora.graph.models import ModelResponse

    source = tmp_path / "revocations.yaml"
    source.write_text("entries: []\n")
    factory = Factory(
        tmp_path,
        revocations=source,
        scripts={
            "builder:root": [
                ModelResponse(
                    tool_calls=(
                        ToolCall(
                            call_id="read", name="get_specification", arguments={}
                        ),
                    )
                )
            ]
        },
    )
    model = factory.runtime.model
    counted, sent = [], []
    dispatch = AgentGraph._complete
    reserve = AgentGraph._reserve
    complete = model.complete

    def tool_results(request):
        return [
            item.content for item in request.context if item.kind == Kind.TOOL_RESULT
        ]

    def revoke_before_dispatch(graph, call, *args, **kwargs):
        if (
            call.role.value == "builder"
            and call.step == 2
            and revoke_at == "before-count"
        ):
            assert any(tool_results(call))
            source.write_text("entries: [{tool: get_specification}]\n")
        return dispatch(graph, call, *args, **kwargs)

    def count_input(request, **_):
        if request.role.value == "builder" and request.step == 2:
            counted.append(request)
            if revoke_at == "during-count" and len(counted) == 1:
                assert any(tool_results(request))
                source.write_text("entries: [{tool: get_specification}]\n")
        return 1

    def revoke_after_reservation(graph, state, *args, **kwargs):
        taken = reserve(graph, state, *args, **kwargs)
        if (
            revoke_at == "after-count"
            and counted
            and state["request"].identity.execution_id == counted[-1].execution_id
            and state["steps"] == 1
        ):
            source.write_text("entries: [{tool: get_specification}]\n")
        return taken

    def inspect(request, **kwargs):
        if request.role.value == "builder" and request.step == 2:
            sent.append(request)
        return complete(request, **kwargs)

    monkeypatch.setattr(AgentGraph, "_complete", revoke_before_dispatch)
    monkeypatch.setattr(AgentGraph, "_reserve", revoke_after_reservation)
    model.count_input = count_input
    model.complete = inspect
    outcome = factory.start()
    assert len(counted) == (2 if revoke_at == "during-count" else 1)
    if revoke_at == "after-count":
        assert any(tool_results(counted[0])) and not sent
        assert any(
            event.data["error"]["code"] == "context_authorization_changed"
            for event in factory.events(outcome, "model.failed")
        )
        return
    (request,) = sent
    assert request is counted[-1]
    assert tool_results(request) == [""]


def test_revocation_after_result_is_committed_prevents_disclosure(
    ledger, run_id, intake, tmp_path
):
    from navora.tools.contracts import Revocation, Revocations

    spec_id = initialize_root(ledger, run_id, intake)
    current = Revocations()

    def revoke(point):
        nonlocal current
        if point == "after_result":
            current = Revocations(entries=(Revocation(tool="get_specification"),))

    engine = ToolEngine(
        ledger,
        ToolRegistry(retrieval_tools(ledger)),
        Policy(),
        revocations=lambda: current,
        crash=revoke,
    )
    result = engine.execute(
        ToolContext(
            run_id=run_id, spec_id=spec_id, actor=Actor.BUILDER, repository=tmp_path
        ),
        ToolCall(call_id="describe", name="get_specification", arguments={}),
        operation_key="describe",
    )
    assert result.status == ToolStatus.DENIED
    assert result.output is None and result.result_ref is None
    assert any(event.type == "tool.completed" for event in ledger.events(run_id))


def test_historical_evidence_replays_and_is_sanitized_for_read_and_search(
    ledger,
    run_id,
    intake,
    tmp_path,
    monkeypatch,
):
    import legacy_ledger

    from navora.ledger.store import evidence_ref
    from navora.tools import retrieval

    spec_id = initialize_root(ledger, run_id, intake)
    old_value = {"credentials": {"value": "opaque fixture secret"}, "text": "visible"}
    with monkeypatch.context() as historical:
        historical.setattr(
            legacy_ledger,
            "evidence_ref",
            lambda value: evidence_ref(value, historical=True),
        )
        entry = archived_event(
            ledger,
            run_id,
            spec_id,
            "context.compacted",
            "historical",
            {},
            evidence=(old_value,),
        )
    ref = entry.evidence_refs[0]
    assert ledger.evidence(ref) == old_value
    assert ledger.replay(run_id) == ledger.state(run_id)
    engine = ToolEngine(ledger, ToolRegistry(retrieval_tools(ledger)), Policy())
    context = ToolContext(
        run_id=run_id, spec_id=spec_id, actor=Actor.BUILDER, repository=tmp_path
    )
    call = ToolCall(call_id="read", name="read_artifact", arguments={"ref": ref})
    with monkeypatch.context() as historical:
        historical.setattr(retrieval, "_evidence_text", str)
        old_read = engine.execute(context, call, operation_key="read")
    assert "opaque fixture secret" in ledger.evidence(old_read.result_ref)["content"]
    cached = engine.execute(context, call, operation_key="read")
    assert cached.reused
    fresh = engine.execute(context, call, operation_key="fresh-read")
    assert cached.output == fresh.output
    assert (
        cached.output["content"] == "{'credentials': '[REDACTED]', 'text': 'visible'}"
    )
    search = engine.execute(
        context,
        ToolCall(
            call_id="search",
            name="search_artifacts",
            arguments={"query": "opaque fixture secret"},
        ),
        operation_key="search",
    )
    assert search.output["refs"] == []
