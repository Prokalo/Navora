"""T0 retrieval of versioned evidence, scoped to the caller's own specification."""

import json
from ast import literal_eval
from graphlib import CycleError, TopologicalSorter

from navora.contracts.execution import ReplayPolicy
from navora.contracts.state import Record
from navora.ledger.redaction import canonical, redact
from navora.ledger.store import Ledger, evidence_ref
from navora.tools.contracts import (
    EVERYONE,
    Actor,
    Risk,
    Scope,
    SideEffect,
    ToolContext,
    ToolDefinition,
    survives_revocation,
)


class NoArguments(Record):
    pass


class RefArgument(Record):
    ref: str


class QueryArgument(Record):
    query: str


class Refs(Record):
    refs: tuple[str, ...]


class Content(Record):
    ref: str
    content: str


class SpecificationView(Record):
    name: str
    specification: str
    acceptance_criteria: tuple[str, ...]


class StateView(Record):
    status: str
    stage: str
    retries_used: int
    attempts: int


_READ = {"read_artifact", "get_tool_result"}
_LIST = {"list_artifacts", "search_artifacts"}
EVIDENCE_RETRIEVAL = _READ | _LIST


def retrieved_refs(name: str, output: dict) -> tuple[str, ...] | None:
    if name in _READ:
        ref = output.get("ref")
        return (ref,) if isinstance(ref, str) else None
    if name in _LIST:
        refs = output.get("refs")
        return (
            tuple(refs)
            if isinstance(refs, list) and all(isinstance(ref, str) for ref in refs)
            else None
        )
    return ()


def _evidence_text(value) -> str:
    if isinstance(value, str) and value.startswith(("{", "[")):
        # Compacted context stores the canonical rendering of the tool output.
        try:
            decoded = json.loads(value)
        except ValueError:
            pass
        else:
            cleaned = redact(decoded)
            return canonical(cleaned) if decoded != cleaned else value
    safe = redact(value)
    if isinstance(safe, dict) and safe.keys() == {"ref", "content"}:
        content = safe["content"]
        if isinstance(content, str) and content.startswith(("{", "[")):
            # Historical read tools rendered evidence with str() before redaction.
            try:
                decoded = literal_eval(content)
            except ValueError, SyntaxError, RecursionError:
                pass
            else:
                if isinstance(decoded, (dict, list)):
                    safe["content"] = _evidence_text(decoded)
    return str(safe)


def redact_tool_output(ledger: Ledger, name: str, output):
    safe = redact(output)
    if (
        name in _READ
        and isinstance(safe, dict)
        and isinstance(ref := safe.get("ref"), str)
    ):
        safe["content"] = _evidence_text(ledger.evidence(ref))
    return safe


def visible_evidence(ledger: Ledger, context: ToolContext) -> tuple[str, ...]:
    current = context.current_revocations()
    if current is None:
        return ()
    events = ledger.events(context.run_id)
    requests = {
        event.operation_id: event for event in events if event.type == "tool.requested"
    }
    offloaded = {
        ref
        for event in events
        if event.type == "context.compacted"
        for ref in event.evidence_refs
    }
    candidates: dict[str, None] = {}
    protected: set[str] = set()
    origins: dict[str, list[tuple[str, ...] | None]] = {}
    for event in events:
        own = event.spec_id == context.spec_id
        if event.type.startswith(("tool.", "operation.")):
            protected.update(event.evidence_refs)
        elif own:
            candidates.update(dict.fromkeys(event.evidence_refs))
        if event.type != "tool.completed":
            continue
        ref = event.data.get("result_ref")
        if not isinstance(ref, str):
            continue
        if own:
            candidates[ref] = None
        request = requests.get(event.operation_id)
        parents = None
        if request is not None and own and request.spec_id == event.spec_id:
            name, actor = request.data.get("name"), request.data.get("actor")
            if (
                isinstance(name, str)
                and isinstance(actor, str)
                and actor in Actor
                and survives_revocation(True, current, Actor(actor), name)
                and survives_revocation(True, current, context.actor, name)
            ):
                if name not in EVIDENCE_RETRIEVAL:
                    parents = ()
                elif isinstance(output := ledger.evidence(ref), dict):
                    parents = retrieved_refs(name, output)
        origins.setdefault(ref, []).append(parents)
        # Agent context offloads persist the JSON rendering as separate evidence.
        if offloaded:
            output = ledger.evidence(ref)
            rendered = canonical(output)
            aliases = {
                evidence_ref(rendered),
                evidence_ref(rendered, historical=True),
                evidence_ref(canonical(redact(output))),
            }
            if request is not None and isinstance(
                name := request.data.get("name"), str
            ):
                aliases.add(
                    evidence_ref(canonical(redact_tool_output(ledger, name, output)))
                )
            for alias in aliases & offloaded:
                origins.setdefault(alias, []).append((ref,))

    dependencies: TopologicalSorter[str] = TopologicalSorter()
    for ref, sources in origins.items():
        dependencies.add(
            ref, *(parent for source in sources if source for parent in source)
        )
    try:
        dependencies.prepare()
    except CycleError:
        pass  # Unresolvable references stay out; unrelated evidence is still available.
    allowed = set(candidates) - protected - origins.keys()
    while dependencies.is_active():
        batch = dependencies.get_ready()
        for ref in batch:
            if ref in origins and all(
                parents is not None and allowed.issuperset(parents)
                for parents in origins[ref]
            ):
                allowed.add(ref)
        dependencies.done(*batch)
    return tuple(ref for ref in candidates if ref in allowed)


def retrieval_tools(ledger: Ledger) -> tuple[ToolDefinition, ...]:
    def scoped(context: ToolContext) -> tuple[str, ...]:
        return visible_evidence(ledger, context)

    def read(context, arguments):
        if arguments.ref not in scoped(context):
            raise ValueError("Artifact is outside the caller's scope")
        return Content(
            ref=arguments.ref, content=_evidence_text(ledger.evidence(arguments.ref))
        )

    def tool_result(context, arguments):
        if not any(
            event.type == "tool.completed"
            and event.spec_id == context.spec_id
            and event.data["result_ref"] == arguments.ref
            for event in ledger.events(context.run_id)
        ):
            raise ValueError("No tool result in the caller's scope")
        return read(context, arguments)

    def search(context, arguments):
        return Refs(
            refs=tuple(
                ref
                for ref in scoped(context)
                if arguments.query.lower()
                in _evidence_text(ledger.evidence(ref)).lower()
            )
        )

    def specification(context, arguments):
        state = ledger.state(context.run_id)
        child = state.child_specs.get(str(context.spec_id))
        if child:
            return SpecificationView(
                name=child.spec_name,
                specification=child.specification,
                acceptance_criteria=child.acceptance_criteria
                or state.intake.criterion_texts,
            )
        return SpecificationView(
            name=state.intake.spec_name,
            specification=state.intake.objective,
            acceptance_criteria=state.intake.criterion_texts,
        )

    def execution_state(context, arguments):
        state = ledger.state(context.run_id)
        spec = state.spec(context.spec_id)
        return StateView(
            status=spec.status,
            stage=spec.current_stage,
            retries_used=spec.retries_used,
            attempts=len(state.attempts_for(spec.spec_id)),
        )

    def tool(name, description, input_model, output_model, handler):
        return ToolDefinition(
            name=name,
            version="1.0.0",
            description=description,
            risk=Risk.T0,
            side_effect=SideEffect.READ_ONLY,
            allowed_actors=EVERYONE,
            scopes={Scope.OWN_RUN},
            input_model=input_model,
            output_model=output_model,
            handler=handler,
            replay_policy=ReplayPolicy.SAFE_READ,
        )

    return (
        tool(
            "list_artifacts",
            "List evidence references for this specification.",
            NoArguments,
            Refs,
            lambda context, arguments: Refs(refs=scoped(context)),
        ),
        tool(
            "read_artifact", "Read one versioned artifact.", RefArgument, Content, read
        ),
        tool(
            "search_artifacts",
            "Find artifacts containing text.",
            QueryArgument,
            Refs,
            search,
        ),
        tool(
            "get_tool_result",
            "Read a persisted tool result.",
            RefArgument,
            Content,
            tool_result,
        ),
        tool(
            "get_specification",
            "Read the current specification.",
            NoArguments,
            SpecificationView,
            specification,
        ),
        tool(
            "get_execution_state",
            "Read current execution state.",
            NoArguments,
            StateView,
            execution_state,
        ),
    )
