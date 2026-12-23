"""A `ModelAdapter` whose real adapter runs in an isolated child process (SPEC-003.4 S04, S05, S08, S09).

The parent holds only a factory reference (`"package.module:callable"`), JSON kwargs and the credentials.
The child builds the adapter, calls it once and answers typed data; the parent rebuilds the 003.2 result or
failure. The 003.2 contract is unchanged: this class is one more adapter.

- Credentials travel only in the child's environment (`credentials`: variable name to value). They are never
  in the request frame, and they are scrubbed from every message and repr raised here.
- A noncooperative or stuck call is killed at the deadline (the process group, see `process`). The parent
  maps the outcome conservatively: a deadline or a cancellation after the child started is NOT unbilled (the
  request may have been sent: at least the reservation is charged); only a call that never started is.
  A crash or a malformed reply is a `ProviderFailure`, charged at least the reservation.
- `termination` (the `process.Termination` record) is attached to the raised exception as an attribute. It
  proves the local group is gone, not that a remote provider did not execute the request.
- The child's own claims (`unbilled`, `usage`) are trusted as far as the adapter code is: a compromised child
  could lie. The sandbox profile allows no network, so this runs offline adapters only; a live transport
  needs a different policy (not built: live inference is not activated).
"""

import json
import sys

from pydantic import PrivateAttr

from navora.contracts.model import ProviderDiagnostic, ProviderRecord, Usage
from navora.graph.models import (
    Cancellation,
    DeadlineExceeded,
    InvalidDecision,
    LiveInferenceDisabled,
    ModelRequest,
    ModelResponse,
    ModelTransientFailure,
    ProviderCancelled,
    ProviderFailure,
)
from navora.ledger.redaction import REDACTED
from navora.sandbox.admission import Sandbox, admits
from navora.sandbox.process import (
    Termination,
    WorkerCancelled,
    WorkerError,
    WorkerTimeout,
    run_isolated,
    scrub,
)
from navora.tools.contracts import TransientFailure


def _diagnostic(value: object) -> ProviderDiagnostic | None:
    """The child's diagnostic, held to the closed contract: an invalid one is dropped, never echoed."""
    if value is None:
        return None
    try:
        return ProviderDiagnostic.model_validate(value)
    except ValueError:
        return None


class IsolatedResponse(ModelResponse):
    """A 003.2 response that also carries the parent's Termination; the worker reads it and it is never persisted."""

    _termination: Termination | None = PrivateAttr(default=None)

    @property
    def termination(self) -> Termination | None:
        return self._termination


def _evidenced(error: Exception, termination: Termination | None) -> Exception:
    """The parent's own termination rides on the exception; nothing the child replies can set it."""
    error.termination = termination  # type: ignore  # evidence rides on the typed exception
    return error


def _strings(value) -> list[str]:
    """Every string of 8 characters or more inside a JSON-like value."""
    if isinstance(value, str):
        return [value] if len(value) >= 8 else []
    items = (
        value.values()
        if isinstance(value, dict)
        else value if isinstance(value, list | tuple) else ()
    )
    return [s for item in items for s in _strings(item)]


class IsolatedModelAdapter:
    def __init__(
        self,
        sandbox: Sandbox,
        factory: str,
        *,
        capacity: int,
        output_reserve: int,
        provider: str,
        model_name: str,
        mock: bool = False,
        counts_input: bool = False,
        kwargs: dict | None = None,
        credentials: dict[str, str] | None = None,
        env: dict[str, str] | None = None,
        scratch: str | None = None,
    ):
        """`counts_input` declares that the real adapter has the optional non-billed `count_input` (003.2 section 1);
        the child refuses to run if that is not so. Secrets go only in `credentials`, which are scrubbed from every
        reply and message. `kwargs` is NON-SECRET configuration: its strings of 8 characters or more are scrubbed
        from failures and provider metadata only (not from decision text, which may legitimately contain a
        configured word), and shorter values and encoded forms are not scrubbed at all.
        """
        if not admits(sandbox):
            raise ValueError("an admitted sandbox is required")
        self.sandbox, self.factory, self.scratch = sandbox, factory, scratch
        self.capacity, self.output_reserve, self.mock = capacity, output_reserve, mock
        self.stop_on_overrun = not mock
        self.provider, self.model_name, self._counts = (
            provider,
            model_name,
            counts_input,
        )
        self._kwargs = json.dumps(kwargs or {})
        self._credentials = dict(credentials or {})
        self._env = {**(env or {}), **self._credentials}
        # Credentials are scrubbed from every reply and message; the strings handed to the factory only from
        # failures and provider metadata (decision text may legitimately contain a configured word).
        self._config = {f"kwarg{i}": v for i, v in enumerate(_strings(kwargs))}
        if (
            counts_input
        ):  # an instance attribute: the optional method exists only when declared
            self.count_input = self._count_input

    def __repr__(self) -> str:
        return (
            f"IsolatedModelAdapter({self.factory!r}, {self.provider}/{self.model_name})"
        )

    def _job(
        self,
        op: str,
        request: ModelRequest,
        seconds: float,
        relay_fds: tuple[int, int] | None,
    ) -> bytes:
        declared = {
            "capacity": self.capacity,
            "output_reserve": self.output_reserve,
            "mock": self.mock,
            "provider": self.provider,
            "model_name": self.model_name,
        }
        return json.dumps(
            {
                "op": op,
                "factory": self.factory,
                "kwargs": (
                    json.loads(self._kwargs) | {"relay_fds": relay_fds}
                    if relay_fds is not None
                    else json.loads(self._kwargs)
                ),
                "declared": declared,
                "counts_input": self._counts,
                "request": request.model_dump_json(),
                "seconds": seconds,
            }
        ).encode()

    def _call(
        self,
        op: str,
        request: ModelRequest,
        cancel: Cancellation,
        seconds: float,
        *,
        relay_fds: tuple[int, int] | None = None,
    ) -> tuple[dict, Termination | None]:
        ended: list[Termination] = []
        try:
            raw = run_isolated(
                self.sandbox,
                [sys.executable, "-s", "-P", "-m", "navora.sandbox.child"],
                self._job(op, request, seconds, relay_fds),
                seconds=seconds,
                cancel=cancel,
                env=self._env,
                scratch=self.scratch,
                ended=ended.append,
                relay_fds=relay_fds,
            )
        except WorkerError as error:
            raise self._failure(error) from None
        # run_isolated reports every accepted reply once; a stubbed transport may report none.
        termination = ended[0] if ended else None
        try:
            body = json.loads(self._clean(raw.decode(), self._credentials))
            failure = self._rebuild(body["error"]) if "error" in body else None
        except KeyError, TypeError, ValueError:
            raise _evidenced(
                ProviderFailure("the isolated adapter's reply is malformed"),
                termination,
            ) from None
        if failure is not None:
            raise _evidenced(failure, termination)
        return body, termination

    def _clean(self, text: str, secrets: dict[str, str] | None = None) -> str:
        """Every secret value out of `text` (also as JSON text); by default credentials and configured strings."""
        for value in sorted(
            (self._all() if secrets is None else secrets).values(),
            key=len,
            reverse=True,
        ):
            if not value:  # an empty value would corrupt every reply
                continue
            for form in {value, json.dumps(value)[1:-1]}:
                text = text.replace(form, REDACTED)
        return text

    def _all(self) -> dict[str, str]:
        return {**self._config, **self._credentials}

    def complete(
        self, request: ModelRequest, *, cancel: Cancellation, seconds: float
    ) -> ModelResponse:
        body, termination = self._call("complete", request, cancel, seconds)
        try:
            response = IsolatedResponse.model_validate_json(body["ok"])
            if response.provider is not None:  # metadata may echo configuration
                clean = self._clean(response.provider.model_dump_json())
                response = response.model_copy(
                    update={"provider": ProviderRecord.model_validate_json(clean)}
                )
        except KeyError, ValueError:
            raise _evidenced(
                ProviderFailure("the isolated adapter's reply is malformed"),
                termination,
            ) from None
        response._termination = termination
        return response

    def _count_input(
        self, request: ModelRequest, *, cancel: Cancellation, seconds: float
    ) -> int:
        """The adapter's non-billed count, through the same isolated path and total deadline."""
        return self._call("count", request, cancel, seconds)[0]["count"]

    def _failure(self, error: WorkerError) -> ProviderFailure:
        never_started = error.termination is None
        message = self._clean(str(error))
        if isinstance(error, WorkerTimeout):
            failure = DeadlineExceeded(message, unbilled=never_started)
        elif isinstance(error, WorkerCancelled):
            failure = ProviderCancelled(message, unbilled=never_started)
        else:  # not started, crashed, or a protocol breach: the outcome is ambiguous unless nothing ran
            failure = ProviderFailure(message, unbilled=never_started)
        failure.termination = error.termination  # type: ignore  # evidence rides on the typed exception
        return failure

    def _rebuild(self, error: dict) -> Exception:
        message = self._clean(scrub(error["message"], self._credentials))
        usage = Usage.model_validate(error["usage"]) if error["usage"] else None
        provider = (
            ProviderRecord.model_validate(error["provider"])
            if error["provider"]
            else None
        )
        diagnostic = _diagnostic(error["diagnostic"])
        match error["type"]:
            case "InvalidDecision":
                return InvalidDecision(message, usage, provider)
            case "LiveInferenceDisabled":
                return LiveInferenceDisabled(message)
            case "TransientFailure":
                return TransientFailure(message, retry_after=error["retry_after"])
            case "ModelTransientFailure":
                return ModelTransientFailure(
                    message,
                    retry_after=error["retry_after"],
                    usage=usage,
                    unbilled=error["unbilled"],
                    provider=provider,
                    diagnostic=diagnostic,
                )
            case "ProviderFailure" | "ProviderCancelled" | "DeadlineExceeded" as name:
                cls = {
                    "ProviderFailure": ProviderFailure,
                    "ProviderCancelled": ProviderCancelled,
                    "DeadlineExceeded": DeadlineExceeded,
                }[name]
                return cls(
                    message,
                    usage=usage,
                    unbilled=error["unbilled"],
                    provider=provider,
                    diagnostic=diagnostic,
                )
        raise ValueError("unknown failure type")
