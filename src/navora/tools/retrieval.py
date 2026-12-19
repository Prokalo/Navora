"""T0 retrieval of versioned evidence, scoped to the caller's own specification."""

from navora.contracts.execution import ReplayPolicy
from navora.contracts.state import Record
from navora.ledger.redaction import canonical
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


def retrieved_refs(name: str, output: dict) -> tuple[str, ...]:
    if name in _READ:
        return (output["ref"],)
    if name in _LIST:
        return tuple(output["refs"])
    return ()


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
            alias = evidence_ref(canonical(ledger.evidence(ref)))
            if alias in offloaded:
                origins.setdefault(alias, []).append((ref,))

    def allowed(ref: str, seen: frozenset[str]) -> bool:
        if ref in seen:
            return False
        if ref not in origins:
            return ref in candidates and ref not in protected
        return all(
            parents is not None
            and all(allowed(parent, seen | {ref}) for parent in parents)
            for parents in origins[ref]
        )

    return tuple(ref for ref in candidates if allowed(ref, frozenset()))


def retrieval_tools(ledger: Ledger) -> tuple[ToolDefinition, ...]:
    def scoped(context: ToolContext) -> tuple[str, ...]:
        return visible_evidence(ledger, context)

    def read(context, arguments):
        if arguments.ref not in scoped(context):
            raise ValueError("Artifact is outside the caller's scope")
        return Content(ref=arguments.ref, content=str(ledger.evidence(arguments.ref)))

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
                if arguments.query.lower() in str(ledger.evidence(ref)).lower()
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
