"""A count-only structured-format diagnostic for SPEC-003.6 (structured-output candidate). Diagnostic only.

Each variant is one `count_tokens` request for the frozen ResearcherToolOriented prompt. Every variant changes the
exact researcher format in one way, so the pattern of accepted and refused counts shows which shape the provider
rejects. No variant is a production format, and no decoder is loosened. The grant allows no completions, so this
mode never sends one.
"""

from copy import deepcopy
from typing import cast, get_args

from navora.contracts.evaluation import MODEL, ProbeVariant
from navora.contracts.state import Role
from navora.evals.activation import EvaluationAdapter
from navora.graph.models import (
    Cancellation,
    LiveInferenceDisabled,
    ModelRequest,
    ModelResponse,
)
from navora.providers.anthropic_messages import (
    AnthropicModelAdapter,
    JSONOutputFormatParam,
    OutputConfigParam,
    RelayTransport,
    output_format,
)
from navora.sandbox.provider_egress import format_digest

VARIANTS: tuple[str, ...] = get_args(ProbeVariant)
# A trivial object: does the count accept a format at all.
TRIVIAL = cast(
    JSONOutputFormatParam,
    {
        "type": "json_schema",
        "schema": {
            "type": "object",
            "properties": {"ok": {"type": "boolean"}},
            "required": ["ok"],
            "additionalProperties": False,
        },
    },
)


def _typed_literals(node: object) -> None:
    """Each enum and const names its JSON type, as the published examples do. The researcher literals are strings."""
    if isinstance(node, list):
        for item in node:
            _typed_literals(item)
    elif isinstance(node, dict):
        if {"enum", "const"} & node.keys() and "type" not in node:
            values = node.get("enum", [node.get("const")])
            if not all(isinstance(value, str) for value in values):
                raise ValueError("A literal is not a string")
            node["type"] = "string"
        for value in node.values():
            _typed_literals(value)


def _inlined(node: object, defs: dict, stack: tuple[str, ...] = ()) -> object:
    """The schema with every `$ref` to `$defs` replaced by its definition, and `$defs` removed."""
    if isinstance(node, list):
        return [_inlined(item, defs, stack) for item in node]
    if not isinstance(node, dict):
        return node
    if "$ref" in node:
        name = node["$ref"].removeprefix("#/$defs/")
        if name in stack:
            raise ValueError("A recursive reference cannot be inlined")
        return _inlined(defs[name], defs, (*stack, name))
    return {
        key: _inlined(value, defs, stack)
        for key, value in node.items()
        if key != "$defs"
    }


def _reachable(root: dict, defs: dict) -> dict:
    """The root with only the `$defs` its references reach, directly or through one another."""
    used: dict = {}
    pending: list = [root]
    while pending:
        node = pending.pop()
        if isinstance(node, list):
            pending.extend(node)
        elif isinstance(node, dict):
            pending.extend(node.values())
            if "$ref" in node:
                name = node["$ref"].removeprefix("#/$defs/")
                if name not in used:
                    used[name] = defs[name]
                    pending.append(defs[name])
    return root | ({"$defs": used} if used else {})


def variant_format(name: str) -> JSONOutputFormatParam | None:
    """The `format` object for one variant, or None for the control, which sends no format."""
    if name == "control":
        return None
    if name == "trivial":
        return deepcopy(TRIVIAL)
    exact = output_format(Role.RESEARCHER, MODEL)
    if name == "exact":
        return exact
    schema = cast(dict, deepcopy(exact["schema"]))
    if name == "explicit_type":
        _typed_literals(schema)
    elif name == "inline_refs":
        schema = _inlined(schema, schema["$defs"])
    elif (
        name == "single_branch"
    ):  # the FINAL branch alone, with only the definitions it reaches
        schema = _reachable(schema["$defs"]["ResearcherDecision"], schema["$defs"])
    else:
        raise ValueError(f"Unknown probe variant: {name}")
    return cast(JSONOutputFormatParam, {"type": "json_schema", "schema": schema})


def variant_digests() -> dict[str, str | None]:
    """Each variant's format digest: what the grant pins and the relay enforces before egress."""
    return {
        name: (
            None if (format := variant_format(name)) is None else format_digest(format)
        )
        for name in VARIANTS
    }


class CountProbeModelAdapter(AnthropicModelAdapter):
    """Counts one variant in the isolated child. The parent refuses completions, so none is ever sent."""

    reasons = True  # the only mode that reports a closed reason for a provider error

    def __init__(self, *args, variant: str, **kwargs):
        super().__init__(*args, **kwargs)
        self.variant = variant

    def output_config(self, request: ModelRequest):
        format = variant_format(self.variant)
        if format is None:  # the control: the base class omits the field
            return super().output_config(request)
        return cast(OutputConfigParam, {"format": format})


def relay_count_probe(
    *,
    capacity: int,
    output_reserve: int,
    relay_fds: tuple[int, int],
    variant: str,
    judge: bool = False,
) -> CountProbeModelAdapter:
    if judge or variant not in VARIANTS:
        raise LiveInferenceDisabled
    return CountProbeModelAdapter(
        MODEL,
        api_key="isolated-relay",
        capacity=capacity,
        output_reserve=output_reserve,
        activated=True,
        http_transport=RelayTransport(relay_fds),
        variant=variant,
    )


class CountProbeAdapter(EvaluationAdapter):
    """The parent side of one variant: a relay-pinned count that the grant's ledger records, with no completion path."""

    source = "navora.evals.count_probe:relay_count_probe"

    def __init__(
        self, ledger, policy, approval, *, api_key, preflight_evidence, variant
    ):
        if approval.count_probe is None or variant not in approval.count_probe:
            raise LiveInferenceDisabled
        super().__init__(
            ledger,
            policy,
            approval,
            api_key=api_key,
            preflight_evidence=preflight_evidence,
            purpose="prompt",
            variant=variant,
        )
        self.variant = variant
        self.pin = approval.count_probe[variant]

    def format_pin(self, request: ModelRequest) -> str | None:
        return self.pin

    def complete(
        self, request: ModelRequest, *, cancel: Cancellation, seconds: float
    ) -> ModelResponse:
        raise LiveInferenceDisabled  # the count probe never completes
