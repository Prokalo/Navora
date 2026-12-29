"""Provider-neutral structured decisions: the canonical decision schema and its strict whole-reply decoder.

Provider adapters project `decision_schema` onto their own wire format. Nothing here imports a provider SDK.
"""

from typing import Any, Literal

from pydantic import Field, TypeAdapter, create_model

from navora.contracts.agent import ROLE_SCHEMAS
from navora.contracts.state import Record, Role
from navora.graph.baml_adapter import canonical, strict_json
from navora.graph.models import ModelResponse


class ToolCallDecision(Record):
    call_id: str
    name: str
    arguments_json: str


class ToolsDecision(Record):
    kind: Literal["TOOLS"]
    tool_calls: list[ToolCallDecision] = Field(min_length=1)


class NeedsInputDecision(Record):
    kind: Literal["NEEDS_INPUT"]
    needs_input: str


def final_decision(role: Role) -> type[Record]:
    return create_model(
        f"{role.name.title()}Decision",
        __base__=Record,
        kind=(Literal["FINAL"], ...),
        final=(ROLE_SCHEMAS[role][1], ...),
    )


def decision_schema(role: Role) -> dict:
    # ty cannot read a runtime-built class as a type, so the variable is annotated Any.
    final: Any = final_decision(role)
    return TypeAdapter(ToolsDecision | final | NeedsInputDecision).json_schema()


def decode(role: Role, raw: str) -> ModelResponse:
    """The whole reply must be the one decision document: no prose, fences or wrappers."""
    return canonical(role, strict_json(raw))
