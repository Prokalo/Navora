"""Inspect response structure inside the worker and return only bounded diagnostics."""

import json
from typing import Literal

from baml_py.errors import BamlError
from pydantic import ValidationError

from navora.contracts.evaluation import MODEL
from navora.contracts.state import Count, Record, Role
from navora.evals.activation import EvaluationAdapter
from navora.evals.provider_run import reply_rejection
from navora.graph.baml_adapter import (
    DECISION_PAYLOADS,
    FUNCTIONS,
    _parse_json,
    b,
    decision_body,
    decode,
)
from navora.graph.models import InvalidDecision, LiveInferenceDisabled, ModelResponse
from navora.providers.anthropic_messages import AnthropicModelAdapter, RelayTransport

type DecisionTag = Literal["TOOLS", "FINAL", "NEEDS_INPUT"]


class ResponseEvidence(Record):
    characters: Count
    wrapper: Literal["plain", "json_fence", "unsupported_markdown"]
    raw_json: Literal["object", "non_object", "syntax", "integrity"]
    raw_syntax_offset: Count | None
    body_syntax_offset: Count | None
    known_tag: DecisionTag | None
    direct_baml_tag: DecisionTag | None
    strict_result: Literal[
        "accepted",
        "json_syntax",
        "json_integrity",
        "markdown_wrapper",
        "decision_shape",
        "output_validation",
        "baml_parse",
        "tool_arguments",
    ]


class DiagnosticModelAdapter(AnthropicModelAdapter):
    @staticmethod
    def decode(role: Role, raw: str) -> ModelResponse:
        wrapper, body = decision_body(raw)
        syntax_offset = body_offset = None
        kind = None
        try:
            envelope = _parse_json(raw)
            raw_json = "object" if isinstance(envelope, dict) else "non_object"
        except json.JSONDecodeError as error:
            raw_json, syntax_offset = "syntax", error.pos
        except ValueError, RecursionError:
            raw_json = "integrity"
        try:
            envelope = _parse_json(body)
            tag = envelope.get("kind") if isinstance(envelope, dict) else None
            if isinstance(tag, str) and tag in DECISION_PAYLOADS:
                kind = tag
        except json.JSONDecodeError as error:
            body_offset = error.pos
        except ValueError, RecursionError:
            pass
        try:
            baml_kind = getattr(b.parse, FUNCTIONS[role])(raw).kind
        except BamlError, ValidationError:
            baml_kind = None
        try:
            decode(role, raw)
            result = "accepted"
        except InvalidDecision as error:
            result = reply_rejection(error)
        return ModelResponse(
            final=ResponseEvidence.model_validate(
                {
                    "characters": len(raw),
                    "wrapper": wrapper,
                    "raw_json": raw_json,
                    "raw_syntax_offset": syntax_offset,
                    "body_syntax_offset": body_offset,
                    "known_tag": kind,
                    "direct_baml_tag": baml_kind,
                    "strict_result": result,
                }
            ).model_dump(mode="json")
        )


def relay_diagnostic(
    *,
    capacity: int,
    output_reserve: int,
    relay_fds: tuple[int, int],
    judge: bool = False,
) -> DiagnosticModelAdapter:
    if judge:
        raise LiveInferenceDisabled
    return DiagnosticModelAdapter(
        MODEL,
        api_key="isolated-relay",
        capacity=capacity,
        output_reserve=output_reserve,
        activated=True,
        http_transport=RelayTransport(relay_fds),
    )


class BamlDiagnosticAdapter(EvaluationAdapter):
    source = "navora.evals.baml_diagnostic:relay_diagnostic"
