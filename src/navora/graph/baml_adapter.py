"""BAML boundary: render prompts and parse decisions locally. Live inference is refused.

BAML owns prompt text and the transport shapes. Pydantic stays canonical: every
parsed value is converted into `ModelResponse` and its final candidate is checked
against the role's real output contract. Nothing here sends a request.
"""

import hashlib
import json
import math
import re
from base64 import urlsafe_b64encode
from collections.abc import Callable
from importlib.metadata import files as distribution_files
from importlib.metadata import version
from pathlib import Path

from baml_py.errors import BamlError
from langsmith import tracing_context
from pydantic import ValidationError

from navora.baml_client.inlinedbaml import get_baml_files
from navora.baml_client.sync_client import b as _generated
from navora.baml_client.types import ContextTurn
from navora.context.builder import Kind
from navora.contracts.agent import ROLE_SCHEMAS
from navora.contracts.model import ProviderRecord, Usage
from navora.contracts.state import Record, Role
from navora.graph.models import (
    NEVER,
    Cancellation,
    DeadlineExceeded,
    InvalidDecision,
    LiveInferenceDisabled,
    ModelRequest,
    ModelResponse,
    ProviderCancelled,
    problems,
)
from navora.tools.contracts import ToolCall

BAML_SOURCE = Path(__file__).parents[3] / "baml_src"
# BAML reads these for trace sinks. Per-call overrides leave the host environment intact.
OFFLINE_ENV: dict[str, str | None] = dict.fromkeys(
    ("BOUNDARY_API_KEY", "BOUNDARY_SECRET", "BAML_TRACE_FILE")
)
b = _generated.with_options(env=OFFLINE_ENV)
FUNCTIONS = {
    role: f"{role.name.capitalize()}Step" for role in Role if role in ROLE_SCHEMAS
}
DECISION_PAYLOADS = {
    "TOOLS": "tool_calls",
    "FINAL": "final",
    "NEEDS_INPUT": "needs_input",
}
DECISION_SHAPE = "A decision is exactly one of tools, final or a question"
JSON_SYNTAX = "Decision is not valid JSON"
JSON_INTEGRITY = (
    "Decision JSON contains duplicate keys, non-finite numbers or excessive nesting"
)
MARKDOWN_WRAPPER = "Decision has an unsupported Markdown wrapper"
BAML_PARSE = "BAML could not parse the validated decision"
_FENCE_LINE = re.compile(r"^[ \t]*(?:```|~~~)", re.MULTILINE)
_JSON_FENCE = re.compile(
    r"^[ \t]*(?P<fence>`{3,}|~{3,})(?:json)?[ \t]*\r?\n"
    r"(?P<body>.*?)\r?\n[ \t]*(?P=fence)[ \t]*\r?$",
    re.IGNORECASE | re.DOTALL | re.MULTILINE,
)
_STRUCTURE = re.compile(r"[{}\[\]]")
_WRAPPER_SYNTAX = re.compile(r'[{}\[\]`<>"\\]')
_INLINE_MARKUP = ("``", "`", "**", "__", "*", "_", "~~")


class TransportReply(Record):
    """What a provider transport returns: the raw reply and what the provider said it cost."""

    text: str
    usage: Usage | None = (
        None  # None: not reported, so the dispatch is charged at its reservation
    )
    provider: ProviderRecord | None = None


# A transport is called with the rendered messages and must honour `cancel` and `seconds` itself (PC08).
type Transport = Callable[..., TransportReply | str]


def prompt_digest(messages: list[dict[str, str]]) -> str:
    return hashlib.sha256(
        json.dumps(messages, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def source_digest() -> str:
    source = get_baml_files()
    if not source:
        raise RuntimeError("BAML prompt assets are missing")
    # The generated client embeds the exact source files it renders and parses.
    embedded = next(
        (
            path
            for path in distribution_files("navora") or ()
            if path.as_posix() == "navora/baml_client/inlinedbaml.py"
            and Path(path.locate())
            == Path(__file__).parents[1] / "baml_client/inlinedbaml.py"
        ),
        None,
    )
    if embedded is not None:
        digest = hashlib.sha256(Path(embedded.locate()).read_bytes()).digest()
        encoded = urlsafe_b64encode(digest).decode().rstrip("=")
        if (
            embedded.hash is None
            or embedded.hash.mode != "sha256"
            or embedded.hash.value != encoded
        ):
            raise RuntimeError("Installed BAML prompt assets failed integrity check")
    elif {path.name: path.read_bytes() for path in BAML_SOURCE.glob("*.baml")} != {
        name: value.encode() for name, value in source.items()
    }:
        raise RuntimeError("BAML prompt assets are missing or differ from the client")
    return hashlib.sha256(
        b"".join(name.encode() + source[name].encode() for name in sorted(source))
    ).hexdigest()


def identity(role: Role) -> dict[str, str]:
    """Stable function identity, source digest and runtime version for the audit trail."""
    return {
        "function": FUNCTIONS[role],
        "source_digest": source_digest(),
        "runtime_version": version("baml-py"),
    }


@tracing_context(enabled=False)
def render(request: ModelRequest) -> list[dict[str, str]]:
    """The exact chat messages BAML would send. Trusted text is system, everything else data."""
    instructions = ""
    trusted, data = [], []
    for item in request.context:
        turn = ContextTurn(source=item.ref, kind=item.kind, content=item.content)
        if item.kind == Kind.INSTRUCTIONS and item.trusted:
            instructions = item.content
        elif item.trusted:
            trusted.append(turn)
        else:
            data.append(turn)
    tools = json.dumps(request.tools, sort_keys=True, separators=(",", ":"))
    prompt = getattr(b.request, FUNCTIONS[request.role])(
        instructions, tools, trusted, data
    )
    return prompt.body.json()["messages"]


def _json_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate JSON object key")
    return result


def _json_number(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("Non-finite JSON number")
    return number


def _parse_json(raw: str):
    return json.loads(
        raw,
        object_pairs_hook=_json_object,
        parse_float=_json_number,
        parse_constant=_json_number,
    )


def _ambiguous_prose(prefix: str, suffix: str) -> bool:
    return suffix.lstrip().startswith((",", ":")) or any(
        _WRAPPER_SYNTAX.search(part) or part.strip() in {"true", "false", "null"}
        for part in (prefix, suffix)
    )


def decision_body(raw: str) -> tuple[str, str]:
    """Locate one JSON document without skipping malformed or competing candidates."""
    text = raw.strip()
    fences = _FENCE_LINE.findall(text)
    if fences:
        fenced = _JSON_FENCE.search(text)
        if (
            len(fences) == 2
            and fenced
            and not _ambiguous_prose(text[: fenced.start()], text[fenced.end() :])
        ):
            return "json_fence", fenced["body"]
        return "unsupported_markdown", text

    start = _STRUCTURE.search(text)
    if not start:
        return "plain", text
    prefix = text[: start.start()]
    try:
        # Find the document end. The strict decoder still checks the entire selected body.
        _, end = json.JSONDecoder().raw_decode(text, start.start())
    except ValueError, RecursionError:
        return ("prose" if prefix else "plain"), text[start.start() :]
    suffix = text[end:]
    if not prefix and not suffix:
        return "plain", text
    wrapper = "prose"
    for mark in _INLINE_MARKUP:
        if prefix.endswith(mark) and suffix.startswith(mark):
            prefix, suffix = prefix.removesuffix(mark), suffix.removeprefix(mark)
            wrapper = "inline_markdown"
            break
    if _ambiguous_prose(prefix, suffix) or any(
        part.strip() and not any(char.isalpha() for char in part)
        for part in (prefix, suffix)
    ):
        return "unsupported_markdown", text
    return wrapper, text[start.start() : end]


def strict_json(text: str):
    """The one JSON document in `text`; malformed or integrity-breaking JSON is refused."""
    try:
        return _parse_json(text)
    except json.JSONDecodeError:
        raise InvalidDecision(JSON_SYNTAX) from None
    except ValueError, RecursionError:
        raise InvalidDecision(JSON_INTEGRITY) from None


def canonical(role: Role, envelope) -> ModelResponse:
    """Check a parsed decision envelope against the role's canonical contract."""
    kind = envelope.get("kind") if isinstance(envelope, dict) else None
    field = DECISION_PAYLOADS.get(kind) if isinstance(kind, str) else None
    if field is None or set(envelope) != {"kind", field}:
        raise InvalidDecision(DECISION_SHAPE)
    payload = envelope[field]

    if kind == "NEEDS_INPUT":
        if not isinstance(payload, str) or not payload.strip():
            raise InvalidDecision(DECISION_SHAPE)
        return ModelResponse(needs_input=payload)

    if kind == "FINAL":
        if not isinstance(payload, dict):
            raise InvalidDecision(DECISION_SHAPE)
        try:
            validated = ROLE_SCHEMAS[role][1].model_validate_json(
                json.dumps(payload), strict=True
            )
        except RecursionError:
            raise InvalidDecision(JSON_INTEGRITY) from None
        except ValidationError as error:
            feedback = (
                "unexpected field"
                if any(item["type"] == "extra_forbidden" for item in error.errors())
                else problems(error)
            )
            raise InvalidDecision(f"Output failed validation: {feedback}") from None
        return ModelResponse(final=validated.model_dump(mode="json", exclude_none=True))

    if not isinstance(payload, list) or not payload:
        raise InvalidDecision(DECISION_SHAPE)
    calls = []
    for call in payload:
        if (
            not isinstance(call, dict)
            or set(call) != {"call_id", "name", "arguments_json"}
            or not all(
                isinstance(value, str) and value.strip() for value in call.values()
            )
        ):
            raise InvalidDecision(DECISION_SHAPE)
        try:
            arguments = _parse_json(call["arguments_json"])
        except ValueError, RecursionError:
            raise InvalidDecision("Tool arguments are not JSON") from None
        if not isinstance(arguments, dict):
            raise InvalidDecision("Tool arguments must be an object")
        try:
            calls.append(
                ToolCall(
                    call_id=call["call_id"], name=call["name"], arguments=arguments
                )
            )
        except ValidationError:
            raise InvalidDecision("Tool arguments are not JSON") from None
    return ModelResponse(tool_calls=tuple(calls))


def decode(role: Role, raw: str) -> ModelResponse:
    """Validate a tagged BAML reply before producing the existing graph response."""
    wrapper, body = decision_body(raw)
    if wrapper == "unsupported_markdown":
        raise InvalidDecision(MARKDOWN_WRAPPER)
    response = canonical(role, strict_json(body))
    if response.final is None:
        return response
    # The native parser fills the BAML transport defaults for the graph.
    try:
        decision = getattr(b.parse, FUNCTIONS[role])(body)
        if decision.kind != "FINAL":
            raise InvalidDecision(BAML_PARSE)
    except BamlError, ValidationError:
        raise InvalidDecision(BAML_PARSE) from None
    return ModelResponse(
        final=decision.final.model_dump(mode="json", exclude_none=True)
    )


class BamlModelAdapter:
    """A `ModelAdapter` whose live path is closed.

    Without `offline_transport` it refuses every call. A transport is trusted test
    or fixture code that maps rendered messages to a reply, and it marks the
    adapter as a mock so the graph's real-inference budget gates still apply.
    """

    @staticmethod
    def render(request: ModelRequest) -> list[dict[str, str]]:
        return render(request)

    @staticmethod
    def decode(role: Role, raw: str) -> ModelResponse:
        return decode(role, raw)

    def __init__(
        self,
        capacity: int,
        output_reserve: int,
        *,
        offline_transport: Transport | None = None,
        provider: str | None = None,
        model_name: str | None = None,
    ):
        self.provider, self.model_name = provider, model_name
        self.capacity, self.output_reserve = capacity, output_reserve
        self.transport = offline_transport
        self.mock = offline_transport is not None

    def identity(self, role: Role) -> dict[str, str]:
        return identity(role)

    @tracing_context(enabled=False)
    def complete(
        self,
        request: ModelRequest,
        *,
        cancel: Cancellation = NEVER,
        seconds: float = math.inf,
    ) -> ModelResponse:
        if self.transport is None:
            raise LiveInferenceDisabled
        # Nothing has been sent yet, so stopping here is free.
        if cancel.cancelled:
            raise ProviderCancelled("Cancelled before the request", unbilled=True)
        if seconds <= 0:
            raise DeadlineExceeded("No time left for the request", unbilled=True)
        messages = self.render(request)
        reply = self.transport(messages, cancel=cancel, seconds=seconds)
        if isinstance(reply, str):
            reply = TransportReply(text=reply)
        provider = reply.provider
        if provider is None and self.provider and self.model_name:
            provider = ProviderRecord(
                provider=self.provider,
                model=self.model_name,
                prompt_digest=prompt_digest(messages),
            )
        try:
            response = self.decode(request.role, reply.text)
        except InvalidDecision as invalid:  # billed, so it keeps what the reply cost
            raise InvalidDecision(
                str(invalid), usage=reply.usage, provider=provider
            ) from invalid.__cause__
        return response.model_copy(
            update={"usage": reply.usage or Usage(), "provider": provider}
        )
