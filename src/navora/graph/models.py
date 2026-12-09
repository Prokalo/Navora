"""Provider-independent model boundary."""

from typing import Annotated, Protocol
from uuid import UUID

from pydantic import Field, JsonValue

from navora.context.builder import ContextItem
from navora.contracts.state import Count, Record, Role
from navora.tools.contracts import ToolCall


class Usage(Record):
    input_tokens: Count = 0
    output_tokens: Count = 0
    cost_usd: Annotated[float, Field(ge=0, allow_inf_nan=False)] = 0.0


class ModelRequest(Record):
    run_id: UUID
    execution_id: UUID
    spec_id: UUID
    role: Role
    step: int
    context: tuple[ContextItem, ...]
    tools: tuple[dict[str, JsonValue], ...]


class ModelResponse(Record):
    """Either tool calls or a final answer. There is deliberately no reasoning field."""

    tool_calls: tuple[ToolCall, ...] = ()
    final: dict[str, JsonValue] | None = None
    needs_input: str | None = None  # a question only a human can answer
    usage: Usage = Usage()


class ModelAdapter(Protocol):
    mock: bool
    capacity: int
    output_reserve: int

    def complete(self, request: ModelRequest) -> ModelResponse: ...
