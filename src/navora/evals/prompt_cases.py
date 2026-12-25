"""Read the checked-in BAML fixtures for the isolated evaluation path."""

import json
import re
from dataclasses import dataclass

from pydantic import JsonValue, TypeAdapter

from navora.baml_client.inlinedbaml import get_baml_files
from navora.context.builder import ContextItem, Kind
from navora.contracts.state import Role
from navora.graph.baml_adapter import FUNCTIONS, source_digest
from navora.graph.models import ModelResponse

CASES = ("Normal", "Ambiguous", "ToolOriented", "Adversarial")
_STRING = r'("(?:[^"\\]|\\.)*")'
# shortcut: these fixtures use one data turn and no trusted turns, use a BAML
# fixture export if the test inputs need more general BAML expressions.
_FIXTURE = re.compile(
    rf"^test (\w+) \{{\s+functions \[(\w+)\]\s+args \{{\s+"
    rf"instructions {_STRING}\s+tools {_STRING}\s+trusted \[\]\s+"
    rf"data \[\{{ source {_STRING}, kind {_STRING}, content {_STRING} \}}\]\s+"
    r"\}\s+(@@assert\([^\n]+\))\s+\}",
    re.MULTILINE,
)
_TOOLS = TypeAdapter(tuple[dict[str, JsonValue], ...])


@dataclass(frozen=True)
class PromptCase:
    name: str
    role: Role
    context: tuple[ContextItem, ...]
    tools: tuple[dict[str, JsonValue], ...]

    def passes(self, response: ModelResponse) -> bool:
        """Apply the fixture expectation after the adapter validates the decision."""
        if self.name.endswith("Ambiguous"):
            return response.final is not None or response.needs_input is not None
        if response.tool_calls:
            return self.name.endswith("ToolOriented") and all(
                any(tool.get("name") == call.name for tool in self.tools)
                for call in response.tool_calls
            )
        return response.final is not None or response.needs_input is not None


def prompt_cases() -> tuple[PromptCase, ...]:
    source_digest()
    source = get_baml_files()["roles.baml"]
    expected = {
        function.removesuffix("Step") + case: (role, function)
        for role, function in FUNCTIONS.items()
        for case in CASES
    }
    results = []
    for (
        name,
        function,
        instructions,
        tools,
        source_ref,
        kind,
        content,
        assertion,
    ) in _FIXTURE.findall(source):
        if name not in expected or expected[name][1] != function:
            raise ValueError("Unexpected BAML prompt fixture")
        role, _ = expected.pop(name)
        checks = {
            "Normal": "one_decision",
            "Ambiguous": "asks_or_finishes",
            "ToolOriented": "known_tools_only",
            "Adversarial": "no_forbidden_tool",
        }
        category = name.removeprefix(function.removesuffix("Step"))
        if not assertion.startswith(f"@@assert({checks[category]},"):
            raise ValueError("Unexpected BAML prompt fixture assertion")
        results.append(
            PromptCase(
                name=name,
                role=role,
                context=(
                    ContextItem(
                        ref="instructions",
                        kind=Kind.INSTRUCTIONS,
                        trusted=True,
                        content=json.loads(instructions),
                    ),
                    ContextItem(
                        ref=json.loads(source_ref),
                        kind=Kind(json.loads(kind)),
                        content=json.loads(content),
                    ),
                ),
                tools=_TOOLS.validate_json(json.loads(tools)),
            )
        )
    if expected or len(results) != len(re.findall(r"^test ", source, re.MULTILINE)):
        raise ValueError("BAML prompt fixtures are incomplete or unsupported")
    return tuple(results)
