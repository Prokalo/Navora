"""Inspect response structure inside the worker and return only bounded diagnostics."""

import json
import re
from collections.abc import Callable
from functools import partial
from typing import Literal, Self

from baml_py.errors import BamlError
from pydantic import Field, ValidationError, model_validator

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
from navora.providers.anthropic_messages import (
    AnthropicModelAdapter,
    RelayTransport,
    StructuredModelAdapter,
)
from navora.providers.structured import decode as decode_structured

type DecisionTag = Literal["TOOLS", "FINAL", "NEEDS_INPUT"]


class ResponseEvidence(Record):
    characters: Count
    wrapper: Literal[
        "plain", "prose", "inline_markdown", "json_fence", "unsupported_markdown"
    ]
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


def inspect_response(
    role: Role,
    raw: str,
    *,
    compare_native: bool = False,
    decoder: Callable[[Role, str], ModelResponse] = decode,
) -> tuple[ResponseEvidence, ModelResponse | None]:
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
    baml_kind = None
    if compare_native:
        try:
            baml_kind = getattr(b.parse, FUNCTIONS[role])(raw).kind
        except BamlError, ValidationError:
            pass
    answer = None
    try:
        answer = decoder(role, raw)
        result = "accepted"
    except InvalidDecision as error:
        result = reply_rejection(error)
    return (
        ResponseEvidence.model_validate(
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
        ),
        answer,
    )


class DiagnosticModelAdapter(AnthropicModelAdapter):
    @staticmethod
    def decode(role: Role, raw: str) -> ModelResponse:
        evidence, _ = inspect_response(role, raw, compare_native=True)
        return ModelResponse(final=evidence.model_dump(mode="json"))


REPLAY_LIMIT = 16_384
REPLAY_SCOPE = "researcher_tool_masked_replay_v1"
_REPLAY_WORDS = frozenset(
    (
        "kind",
        "call_id",
        "name",
        "arguments_json",
        "get_specification",
        "findings",
        "description",
        "source_refs",
        "sources",
        "open_questions",
        "hypotheses",
        "origin",
        "root_cause",
        "affected_spec_ids",
        "evidence_refs",
        "json",
        "JSON",
        "true",
        "false",
        "null",
        *DECISION_PAYLOADS,
        *DECISION_PAYLOADS.values(),
    )
)
_REPLAY_PUNCTUATION = "{}[]\":,`~\\.*<>!+?=/#;()'-"
_REPLAY_WHITESPACE = " \t\r\n"
_REPLAY_MASK = re.compile(
    rf"\w+|[^\w{re.escape(_REPLAY_WHITESPACE + _REPLAY_PUNCTUATION)}]"
)
REPLAY_CAPTURE = {
    "max_characters": REPLAY_LIMIT,
    "retained_words": sorted(_REPLAY_WORDS),
    "retained_punctuation": _REPLAY_PUNCTUATION,
    "retained_whitespace": _REPLAY_WHITESPACE,
    "replacement": "x_per_other_character",
    "retain": ["response_structure", "verified_masked_replay"],
    "raw_reply_retained": False,
    "local_run_directory_only": True,
}


def mask_replay(raw: str) -> str:
    return _REPLAY_MASK.sub(
        lambda token: (token[0] if token[0] in _REPLAY_WORDS else "x" * len(token[0])),
        raw,
    )


class ResearcherEvidence(Record):
    response: ResponseEvidence
    replay_status: Literal["matched", "changed", "size_limit", "unchanged"]
    replay: str | None = Field(max_length=REPLAY_LIMIT)

    @model_validator(mode="after")
    def validate_replay(self) -> Self:
        if self.replay is None:
            if self.replay_status == "matched":
                raise ValueError("Matching replay is missing")
        elif (
            self.replay_status != "matched"
            or len(self.replay) != self.response.characters
            or mask_replay(self.replay) != self.replay
        ):
            raise ValueError("Replay is outside the approved capture scope")
        return self


class ResearcherDiagnosticModelAdapter(DiagnosticModelAdapter):
    @staticmethod
    def decode(role: Role, raw: str) -> ModelResponse:
        if role != Role.RESEARCHER:
            raise LiveInferenceDisabled
        evidence, _ = inspect_response(role, raw, compare_native=True)
        replay = None
        status = "size_limit"
        if len(raw) <= REPLAY_LIMIT:
            candidate = mask_replay(raw)
            status = "unchanged"
            if candidate != raw:
                reproduced, _ = inspect_response(role, candidate, compare_native=True)
                status = "changed"
                if reproduced == evidence:
                    replay, status = candidate, "matched"
        return ModelResponse(
            final=ResearcherEvidence.model_validate(
                {"response": evidence, "replay": replay, "replay_status": status}
            ).model_dump(mode="json")
        )


class InspectedPrompt(Record):
    response: ResponseEvidence
    decision: ModelResponse | None


def inspected_prompt(
    role: Role, raw: str, decoder: Callable[[Role, str], ModelResponse] = decode
) -> ModelResponse:
    evidence, answer = inspect_response(role, raw, decoder=decoder)
    return ModelResponse(
        final=InspectedPrompt(response=evidence, decision=answer).model_dump(
            mode="json"
        )
    )


class PromptModelAdapter(AnthropicModelAdapter):
    @staticmethod
    def decode(role: Role, raw: str) -> ModelResponse:
        return inspected_prompt(role, raw)


class StructuredPromptModelAdapter(PromptModelAdapter, StructuredModelAdapter):
    @staticmethod
    def decode(role: Role, raw: str) -> ModelResponse:
        return inspected_prompt(role, raw, decode_structured)


def relay_prompt(
    *,
    capacity: int,
    output_reserve: int,
    relay_fds: tuple[int, int],
    judge: bool = False,
    structured: bool = False,
) -> PromptModelAdapter:
    if judge:
        raise LiveInferenceDisabled
    adapter = StructuredPromptModelAdapter if structured else PromptModelAdapter
    return adapter(
        MODEL,
        api_key="isolated-relay",
        capacity=capacity,
        output_reserve=output_reserve,
        activated=True,
        http_transport=RelayTransport(relay_fds),
    )


def relay_diagnostic(
    *,
    capacity: int,
    output_reserve: int,
    relay_fds: tuple[int, int],
    judge: bool = False,
    researcher: bool = False,
) -> DiagnosticModelAdapter:
    if judge:
        raise LiveInferenceDisabled
    adapter = ResearcherDiagnosticModelAdapter if researcher else DiagnosticModelAdapter
    return adapter(
        MODEL,
        api_key="isolated-relay",
        capacity=capacity,
        output_reserve=output_reserve,
        activated=True,
        http_transport=RelayTransport(relay_fds),
    )


relay_researcher_diagnostic = partial(relay_diagnostic, researcher=True)


class BamlDiagnosticAdapter(EvaluationAdapter):
    source = "navora.evals.baml_diagnostic:relay_diagnostic"


class ResearcherDiagnosticAdapter(EvaluationAdapter):
    source = "navora.evals.baml_diagnostic:relay_researcher_diagnostic"


class PromptEvaluationAdapter(EvaluationAdapter):
    source = "navora.evals.baml_diagnostic:relay_prompt"
