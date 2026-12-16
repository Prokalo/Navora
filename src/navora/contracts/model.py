"""Provider-independent model output and usage."""

from typing import Annotated

from pydantic import Field, JsonValue

from navora.contracts.state import Count, Record
from navora.tools.contracts import ToolCall


class Usage(Record):
    input_tokens: Count = 0
    output_tokens: Count = 0
    cost_usd: Annotated[float, Field(ge=0, allow_inf_nan=False)] = 0.0


class ModelResponse(Record):
    """Tool calls, a final answer or a question for a human."""

    tool_calls: tuple[ToolCall, ...] = ()
    final: dict[str, JsonValue] | None = None
    needs_input: str | None = None
    usage: Usage = Usage()
