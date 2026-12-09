"""T0 retrieval of versioned evidence, scoped to the caller's own specification."""

from navora.contracts.execution import ReplayPolicy
from navora.contracts.state import Record
from navora.ledger.store import Ledger
from navora.tools.contracts import (
    EVERYONE,
    Risk,
    Scope,
    SideEffect,
    ToolContext,
    ToolDefinition,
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


def retrieval_tools(ledger: Ledger) -> tuple[ToolDefinition, ...]:
    def scoped(context: ToolContext) -> tuple[str, ...]:
        found: dict[str, None] = {}
        for event in ledger.events(context.run_id):
            if event.spec_id == context.spec_id:
                found.update(dict.fromkeys(event.evidence_refs))
        return tuple(found)

    def read(context, arguments):
        if arguments.ref not in scoped(context):
            raise ValueError("Artifact is outside the caller's scope")
        return Content(ref=arguments.ref, content=str(ledger.evidence(arguments.ref)))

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
            read,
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
