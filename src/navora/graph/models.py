"""Provider-independent model boundary."""

import re
from typing import Annotated, Protocol
from uuid import UUID

from pydantic import Field, JsonValue

from navora.config import AgentConfig
from navora.context.builder import ContextItem
from navora.contracts.state import Count, Record, Role
from navora.tools.contracts import ToolCall


class Usage(Record):
    input_tokens: Count = 0
    output_tokens: Count = 0
    cost_usd: Annotated[float, Field(ge=0, allow_inf_nan=False)] = 0.0


def problems(error) -> str:
    """Field-level validation problems that are safe to show a model: no input values, bounded names."""
    return "; ".join(
        f"{'.'.join(re.sub(r'[^\w]', '', str(part))[:40] for part in item['loc']) or 'output'}: {item['msg']}"
        for item in error.errors(
            include_input=False, include_url=False, include_context=False
        )
    )


class InvalidDecision(ValueError):
    """A model reply that is ambiguous or breaks a canonical contract. The message is safe to show a model."""

    def __init__(self, message: str, usage: Usage | None = None):
        super().__init__(message)
        self.usage = usage or Usage()


class ModelRequest(Record):
    run_id: UUID
    execution_id: UUID
    spec_id: UUID
    role: Role
    step: int
    context: tuple[ContextItem, ...]
    tools: tuple[dict[str, JsonValue], ...]
    config: AgentConfig = (
        AgentConfig()
    )  # pinned, trusted; never taken from model output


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
