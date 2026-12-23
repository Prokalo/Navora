"""Anthropic Messages API adapter behind `ModelAdapter` (SPEC-003.3).

BAML renders the prompt and parses the reply; Pydantic stays canonical (`BamlModelAdapter`). This module only maps
the rendered messages onto one Messages request and the reply, usage and failures back onto the 003.2 types.
Needs the `anthropic` extra. Nothing opens a connection until the adapter is constructed with `activated=True`,
which only SPEC-003.6 does.
"""

import base64
import json
import math
import os
import threading
from collections.abc import Callable
from contextvars import ContextVar
from typing import cast

try:
    import anthropic
    import httpx2
    from anthropic.types import JSONOutputFormatParam, MessageParam, OutputConfigParam
except ImportError as error:
    raise ImportError("The Anthropic adapter needs the 'anthropic' extra") from error

from navora.backoff import parse_retry_after
from navora.clock import utc_now
from navora.contracts.agent import ROLE_SCHEMAS
from navora.contracts.evaluation import MODEL as EVALUATION_MODEL
from navora.contracts.model import ProviderRecord, Usage
from navora.contracts.state import Role
from navora.graph.baml_adapter import (
    BamlModelAdapter,
    TransportReply,
    prompt_digest,
    render,
)
from navora.graph.models import (
    NEVER,
    Cancellation,
    Deadline,
    InvalidDecision,
    LiveInferenceDisabled,
    ModelRequest,
    ModelResponse,
    ModelTransientFailure,
    ProviderFailure,
)
from navora.providers import structured
from navora.sandbox.provider_egress import ENDPOINTS, MAX_FRAME

PROVIDER = "anthropic"
BASE_URL = "https://api.anthropic.com"  # never read from the environment (PC12)
# Anthropic needs a user turn; BAML leaves it out when there is no untrusted data.
NO_DATA_TURN: MessageParam = {"role": "user", "content": "Answer with the decision."}
READ_BACKSTOP = (
    60.0  # a silent read ends here at the latest; streams ping well inside it
)
POLL = 0.05  # how soon a cancel or the deadline is noticed while the SDK blocks
SDK_VERSION = f"anthropic {anthropic.__version__}"
# The SDK reads these itself: a header would reach the provider unseen, and debug logging prints the prompt.
UNSAFE_ENVIRONMENT = ("ANTHROPIC_CUSTOM_HEADERS", "ANTHROPIC_LOG")
FINISHED = {"end_turn", "stop_sequence"}
type Call[T] = Callable[[anthropic.Anthropic], T]
# One absolute deadline per `complete`, started before the prompt is rendered (PC08); `send` runs in the same context.
DEADLINE: ContextVar[Deadline | None] = ContextVar("anthropic_deadline", default=None)
# The request's `output_config`, carried to `send` the same way; omitted unless a structured adapter sets it.
OUTPUT_CONFIG: ContextVar[OutputConfigParam | anthropic.Omit] = ContextVar(
    "anthropic_output_config", default=anthropic.omit
)
# Anthropic's documented structured-output limits for this model.
MAX_OPTIONAL, MAX_UNIONS = 24, 16


class RelayTransport(httpx2.BaseTransport):
    """Send one SDK request over the inherited relay pipes instead of opening a network connection."""

    def __init__(self, fds: tuple[int, int]):
        self.fds = fds

    def handle_request(self, request: httpx2.Request) -> httpx2.Response:
        if request.method != "POST" or str(request.url) not in {
            BASE_URL + path for path in ENDPOINTS.values()
        }:
            raise httpx2.ConnectError("Provider endpoint refused", request=request)
        try:
            with (
                os.fdopen(self.fds[0], "rb") as reader,
                os.fdopen(self.fds[1], "wb") as writer,
            ):
                frame = (
                    json.dumps({"body": json.loads(request.read())}).encode() + b"\n"
                )
                if len(frame) > MAX_FRAME:
                    raise ValueError("Provider relay request exceeded its limit")
                writer.write(frame)
                writer.flush()
                reply = json.loads(reader.readline(MAX_FRAME + 1))
                return httpx2.Response(
                    reply["status"],
                    headers=reply["headers"],
                    content=base64.b64decode(reply["body"], validate=True),
                    request=request,
                )
        except KeyError, OSError, ValueError, TypeError:
            raise httpx2.ReadError("Provider relay failed", request=request) from None


def relay_adapter(
    *,
    capacity: int,
    output_reserve: int,
    relay_fds: tuple[int, int],
    judge: bool = False,
    structured: bool = False,
) -> AnthropicModelAdapter:
    if judge and structured:
        raise LiveInferenceDisabled
    adapter = AnthropicJudgeAdapter if judge else AnthropicModelAdapter
    if structured:
        adapter = StructuredModelAdapter
    return adapter(
        EVALUATION_MODEL,
        api_key="isolated-relay",
        capacity=capacity,
        output_reserve=output_reserve,
        activated=True,
        http_transport=RelayTransport(relay_fds),
    )


def unsafe_environment() -> list[str]:
    return [name for name in UNSAFE_ENVIRONMENT if name in os.environ]


def split(messages: list[dict[str, str]]) -> tuple[str, list[MessageParam]]:
    """BAML's chat messages as the Messages API's `system` text and its alternating turns."""
    if any(not isinstance(m["content"], str) for m in messages):
        raise ProviderFailure("A rendered message is not plain text", unbilled=True)
    system = "\n\n".join(m["content"] for m in messages if m["role"] == "system")
    turns = cast(list[MessageParam], [m for m in messages if m["role"] != "system"])
    return system, turns or [NO_DATA_TURN]


def _nodes(node: object):
    """Every schema object under `node`, depth first."""
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from _nodes(value)
    elif isinstance(node, list):
        for value in node:
            yield from _nodes(value)


def _required_first(node: object) -> None:
    """Haiku 4.5 writes properties in schema order and cannot go back, so required ones come first."""
    for schema in _nodes(node):
        if isinstance(schema.get("properties"), dict):
            required = set(schema.get("required", ()))
            schema["properties"] = dict(
                sorted(
                    schema["properties"].items(),
                    key=lambda item: item[0] not in required,
                )
            )


def _facts(node: object) -> list[str]:
    """What a projection must keep: object fields and required sets, const and enum values, unions, $defs."""
    facts = []
    for schema in _nodes(node):
        if "properties" in schema:
            facts.append(
                [
                    "object",
                    sorted(schema["properties"]),
                    sorted(schema.get("required", [])),
                ]
            )
        if "const" in schema:
            facts.append(["const", schema["const"]])
        if "enum" in schema:
            facts.append(["enum", schema["enum"]])
        if "anyOf" in schema:
            facts.append(["anyOf", len(schema["anyOf"])])
        if "$defs" in schema:
            facts.append(["defs", sorted(schema["$defs"])])
    return sorted(json.dumps(fact, sort_keys=True) for fact in facts)


def output_format(role: Role, model: str = EVALUATION_MODEL) -> JSONOutputFormatParam:
    """The `output_config.format` object sent on the wire, or a refusal this model cannot enforce."""
    if model != EVALUATION_MODEL or role not in ROLE_SCHEMAS:
        raise ProviderFailure(
            "Structured output is not approved for this model or role", unbilled=True
        )
    source = structured.decision_schema(role)
    schema = anthropic.transform_schema(source)
    _required_first(schema)
    objects = [node for node in _nodes(schema) if "properties" in node]
    optional = sum(
        len(node["properties"]) - len(node.get("required", [])) for node in objects
    )
    unions = sum("anyOf" in node for node in _nodes(schema))
    if (
        _facts(source) != _facts(schema)
        or any(node.get("additionalProperties") is not False for node in objects)
        or optional > MAX_OPTIONAL
        or unions > MAX_UNIONS
    ):
        raise ProviderFailure(
            "The structured output schema cannot be enforced", unbilled=True
        )
    return {"type": "json_schema", "schema": schema}


def retry_after(response: httpx2.Response) -> float | None:
    try:
        return max(0.0, float(response.headers["retry-after-ms"]) / 1000)
    except KeyError, ValueError:
        return parse_retry_after(response.headers.get("retry-after"), now=utc_now())


def classify(error: Exception, record: ProviderRecord) -> Exception:
    """The 003.2 failure for an SDK error. Only a connection that failed before any byte was sent is unbilled."""
    if isinstance(error, anthropic.APIResponseValidationError):
        return ProviderFailure("The provider's reply was not valid", provider=record)
    if isinstance(error, anthropic.APIStatusError):
        status = error.status_code
        record = record.model_copy(update={"request_id": error.request_id or None})
        if status in (408, 409, 429) or status >= 500 or status < 400:
            return ModelTransientFailure(
                f"The provider answered HTTP {status}",
                retry_after=retry_after(error.response),
                provider=record,
            )
        return ProviderFailure(f"The provider answered HTTP {status}", provider=record)
    if isinstance(error, anthropic.APIConnectionError):
        refused = isinstance(
            error.__cause__,
            httpx2.ConnectError | httpx2.ConnectTimeout | httpx2.PoolTimeout,
        )
        return ModelTransientFailure(
            "The connection failed", unbilled=refused, provider=record
        )
    if isinstance(
        error, anthropic.APIError | httpx2.HTTPError
    ):  # a cut or failed stream
        return ModelTransientFailure("The reply stream failed", provider=record)
    return error  # unclassified: the caller fails closed and charges the reservation


class AnthropicModelAdapter(BamlModelAdapter):
    """One Messages request per `complete`: no SDK retries, no tools, no provider state, no fallback model."""

    @staticmethod
    def render(request: ModelRequest) -> list[dict[str, str]]:
        return render(request)

    def __init__(
        self,
        model_name: str,
        *,
        api_key: str,
        capacity: int,
        output_reserve: int,
        activated: bool = False,
        http_transport: httpx2.BaseTransport | None = None,
    ):
        if not api_key or unsafe_environment():
            raise ValueError(
                "The adapter needs an explicit key and a clean environment"
            )
        super().__init__(
            capacity,
            output_reserve,
            offline_transport=self.send,
            provider=PROVIDER,
            model_name=model_name,
        )
        self.mock = False  # the base class marks any transport as a mock
        self.model, self.activated = model_name, activated
        self._api_key, self._http_transport = api_key, http_transport

    def client(self) -> anthropic.Anthropic:
        """A fresh client per call: nothing is reused, and closing it drops that call's connection (PC10, P10)."""
        if not self.activated:
            raise LiveInferenceDisabled
        if (
            unsafe_environment()
        ):  # the SDK reads these each time it builds a client, so check each time
            raise ProviderFailure("The environment changed after start", unbilled=True)
        return anthropic.Anthropic(
            api_key=self._api_key,
            base_url=BASE_URL,
            max_retries=0,
            open_telemetry=False,
            http_client=anthropic.DefaultHttpxClient(
                transport=self._http_transport, trust_env=False, follow_redirects=False
            ),
        )

    def admit(self, request: ModelRequest) -> None:
        """Refuse before anything is sent: not activated, or a setting this provider cannot enforce (PC11)."""
        if not self.activated:
            raise LiveInferenceDisabled
        config = request.config
        unsupported = {
            "temperature": config.agent_temperature,
            "reasoning": config.agent_reasoning,
        }
        for name, value in unsupported.items():
            if value is not None:
                raise ProviderFailure(f"Agent {name} is not supported", unbilled=True)
        if config.agent_provider not in (None, PROVIDER) or config.agent_model not in (
            None,
            self.model_name,
        ):
            raise ProviderFailure(
                "The request pins another provider or model", unbilled=True
            )

    def output_config(
        self, request: ModelRequest
    ) -> OutputConfigParam | anthropic.Omit:
        """The Messages `output_config` for this request: none, unless a structured adapter asks for a format."""
        return anthropic.omit

    def guard[T](
        self,
        call: Call[T],
        cancel: Cancellation,
        deadline: Deadline,
        record: ProviderRecord,
    ) -> T:
        """Run `call` on a thread so a cancel or the deadline ends it even while the SDK blocks (PC08).

        A stopped call's client is closed and its late result dropped; the stop is ambiguous (the request left).
        """
        deadline.check(cancel, sent=False)  # render or setup may have used the time
        client, outcome, done = self.client(), [], threading.Event()

        def run() -> None:
            try:
                outcome.append((True, call(client)))
            except BaseException as error:  # noqa: BLE001 - classified below
                outcome.append((False, error))
            finally:
                done.set()

        try:
            deadline.check(
                cancel, sent=False
            )  # immediately before dispatch: still free
            threading.Thread(target=run, daemon=True).start()
            while not done.wait(POLL):
                deadline.check(cancel, sent=True)
            deadline.check(cancel, sent=True)
        finally:
            client.close()
        ok, value = outcome[0]
        if ok:
            return value
        raise classify(value, record) from None

    def provenance(self, messages: list[dict[str, str]]) -> ProviderRecord:
        return ProviderRecord(
            provider=PROVIDER,
            model=self.model or "",
            sdk=SDK_VERSION,
            prompt_digest=prompt_digest(messages),
        )

    def send(self, messages, *, cancel: Cancellation, seconds: float) -> TransportReply:
        deadline, record = DEADLINE.get() or Deadline(seconds), self.provenance(
            messages
        )
        # Read before guard starts its thread, which does not inherit the context.
        config = OUTPUT_CONFIG.get()
        system, turns = split(messages)
        timeout = min(deadline.remaining(), READ_BACKSTOP)

        def call(client):
            with client.messages.stream(
                model=self.model,
                max_tokens=self.output_reserve,
                system=system,
                messages=turns,
                output_config=config,
                timeout=timeout,
            ) as stream:
                return stream.get_final_message(), stream.response.headers.get(
                    "request-id"
                )

        message, request_id = self.guard(call, cancel, deadline, record)
        record = record.model_copy(
            update={
                "model": message.model or record.model,
                "request_id": request_id or None,
            }
        )
        used = message.usage
        usage = Usage(
            input_tokens=used.input_tokens
            + (used.cache_creation_input_tokens or 0)
            + (used.cache_read_input_tokens or 0),
            output_tokens=used.output_tokens,
        )
        if (
            message.stop_reason is None
        ):  # the stream ended before message_delta: its usage is a partial count
            raise ModelTransientFailure("The reply stream ended early", provider=record)
        # A refusal or an output-limit stop is a complete, billed, unusable reply: exact usage, no retry.
        if message.stop_reason not in FINISHED:
            raise InvalidDecision(
                f"The reply stopped with {message.stop_reason}",
                usage=usage,
                provider=record,
            )
        if len(message.content) != 1 or message.content[0].type != "text":
            raise InvalidDecision(
                "The reply is not one text block", usage=usage, provider=record
            )
        return TransportReply(
            text=message.content[0].text, usage=usage, provider=record
        )

    def count_input(
        self,
        request: ModelRequest,
        *,
        cancel: Cancellation = NEVER,
        seconds: float = math.inf,
    ) -> int:
        """The provider's own input count (free, but still egress, so it is gated like `complete`)."""
        deadline = Deadline(seconds)
        self.admit(request)
        deadline.check(cancel, sent=False)
        messages = self.render(request)
        system, turns = split(messages)
        timeout = min(deadline.remaining(), READ_BACKSTOP)
        config = self.output_config(request)
        counted = self.guard(
            lambda client: client.messages.count_tokens(
                model=self.model,
                system=system,
                messages=turns,
                output_config=config,
                timeout=timeout,
            ),
            cancel,
            deadline,
            self.provenance(messages),
        )
        return counted.input_tokens

    def complete(
        self,
        request: ModelRequest,
        *,
        cancel: Cancellation = NEVER,
        seconds: float = math.inf,
    ) -> ModelResponse:
        self.admit(request)
        token = DEADLINE.set(Deadline(seconds))
        config = OUTPUT_CONFIG.set(self.output_config(request))
        try:
            return super().complete(request, cancel=cancel, seconds=seconds)
        finally:
            OUTPUT_CONFIG.reset(config)
            DEADLINE.reset(token)


class StructuredModelAdapter(AnthropicModelAdapter):
    """Asks for the canonical decision JSON with `output_config.format` and decodes only that whole document."""

    decode = staticmethod(structured.decode)

    def admit(self, request: ModelRequest) -> None:
        super().admit(request)
        # Refuses an unsupported model or role before anything is sent.
        self.output_config(request)

    def output_config(
        self, request: ModelRequest
    ) -> OutputConfigParam | anthropic.Omit:
        return {"format": output_format(request.role, self.model)}


class AnthropicJudgeAdapter(AnthropicModelAdapter):
    """A JSON transport for the isolated evaluation judge's separate rubric."""

    @staticmethod
    def render(request: ModelRequest) -> list[dict[str, str]]:
        return [
            {"role": "system" if item.trusted else "user", "content": item.content}
            for item in request.context
        ]

    @staticmethod
    def decode(role: Role, raw: str) -> ModelResponse:
        opening, _, body = raw.strip().partition("\n")
        if opening.rstrip() in {"```", "```json"} and body.endswith("\n```"):
            raw = body.removesuffix("\n```")
        try:
            result = json.loads(raw)
            if not isinstance(result, dict):
                raise TypeError("Judge output is not an object")
            return ModelResponse(final=result)
        except (ValueError, TypeError) as error:
            raise InvalidDecision("The judge did not return a JSON object") from error
