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

from navora.contracts.model import ProviderRecord, Usage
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
from navora.sandbox.admission import Sandbox, admits
from navora.sandbox.process import (
    WorkerCancelled,
    WorkerError,
    WorkerTimeout,
    run_isolated,
    scrub,
)
from navora.tools.contracts import TransientFailure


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
        kwargs: dict | None = None,
        credentials: dict[str, str] | None = None,
        env: dict[str, str] | None = None,
        scratch: str | None = None,
    ):
        if not admits(sandbox):
            raise ValueError("an admitted sandbox is required")
        self.sandbox, self.factory, self.scratch = sandbox, factory, scratch
        self.capacity, self.output_reserve, self.mock = capacity, output_reserve, mock
        self.provider, self.model_name = provider, model_name
        self._kwargs = json.dumps(kwargs or {})
        self._credentials = dict(credentials or {})
        self._env = {**(env or {}), **self._credentials}

    def __repr__(self) -> str:
        return (
            f"IsolatedModelAdapter({self.factory!r}, {self.provider}/{self.model_name})"
        )

    def _job(self, request: ModelRequest, seconds: float) -> bytes:
        declared = {
            "capacity": self.capacity,
            "output_reserve": self.output_reserve,
            "mock": self.mock,
            "provider": self.provider,
            "model_name": self.model_name,
        }
        return json.dumps(
            {
                "factory": self.factory,
                "kwargs": json.loads(self._kwargs),
                "declared": declared,
                "request": request.model_dump_json(),
                "seconds": seconds,
            }
        ).encode()

    def complete(
        self, request: ModelRequest, *, cancel: Cancellation, seconds: float
    ) -> ModelResponse:
        try:
            raw = run_isolated(
                self.sandbox,
                [sys.executable, "-s", "-P", "-m", "navora.sandbox.child"],
                self._job(request, seconds),
                seconds=seconds,
                cancel=cancel,
                env=self._env,
                scratch=self.scratch,
            )
        except WorkerError as error:
            raise self._failure(error) from None
        try:
            body = json.loads(raw)
            result = (
                ModelResponse.model_validate_json(body["ok"])
                if "ok" in body
                else self._rebuild(body["error"])
            )
        except KeyError, TypeError, ValueError:
            raise ProviderFailure("the isolated adapter's reply is malformed") from None
        if isinstance(result, Exception):
            raise result
        return result

    def _failure(self, error: WorkerError) -> ProviderFailure:
        never_started = error.termination is None
        if isinstance(error, WorkerTimeout):
            failure = DeadlineExceeded(str(error), unbilled=never_started)
        elif isinstance(error, WorkerCancelled):
            failure = ProviderCancelled(str(error), unbilled=never_started)
        else:  # not started, crashed, or a protocol breach: the outcome is ambiguous unless nothing ran
            failure = ProviderFailure(str(error), unbilled=never_started)
        failure.termination = error.termination  # type: ignore  # evidence rides on the typed exception
        return failure

    def _rebuild(self, error: dict) -> Exception:
        message = scrub(error["message"], self._credentials)
        usage = Usage.model_validate(error["usage"]) if error["usage"] else None
        provider = (
            ProviderRecord.model_validate(error["provider"])
            if error["provider"]
            else None
        )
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
                )
            case "ProviderFailure" | "ProviderCancelled" | "DeadlineExceeded" as name:
                cls = {
                    "ProviderFailure": ProviderFailure,
                    "ProviderCancelled": ProviderCancelled,
                    "DeadlineExceeded": DeadlineExceeded,
                }[name]
                return cls(
                    message, usage=usage, unbilled=error["unbilled"], provider=provider
                )
        raise ValueError("unknown failure type")
