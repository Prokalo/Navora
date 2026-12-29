"""Provider-independent model boundary (SPEC-003.2 interface contract).

`ModelAdapter` is the only provider interface. An adapter reports every outcome, including a failed one, through
the types below, so Navora can charge it, retry it through the one gate and stop it.
"""

import re
import threading
import time
from collections.abc import Callable
from typing import Any, Protocol
from uuid import UUID

from pydantic import JsonValue

from navora.config import AgentConfig
from navora.context.builder import ContextItem
from navora.contracts.model import (
    ModelResponse,
    ProviderDiagnostic,
    ProviderRecord,
    Usage,
)
from navora.contracts.state import Record, Role
from navora.tools.contracts import TransientFailure

__all__ = [
    "NEVER",
    "Cancellation",
    "Deadline",
    "DeadlineExceeded",
    "InvalidDecision",
    "LiveInferenceDisabled",
    "ModelAdapter",
    "ModelRequest",
    "ModelResponse",
    "ModelTransientFailure",
    "ProviderCancelled",
    "ProviderFailure",
    "Usage",
    "problems",
]


def problems(error) -> str:
    """Field-level validation problems that are safe to show a model: no input values, bounded names."""
    return "; ".join(
        f"{'.'.join(re.sub(r'[^\w]', '', str(part))[:40] for part in item['loc']) or 'output'}: {item['msg']}"
        for item in error.errors(
            include_input=False, include_url=False, include_context=False
        )
    )


class InvalidDecision(ValueError):
    """A model reply that is ambiguous or breaks a canonical contract. The message is safe to show a model.

    The reply was billed. `usage` is what the provider reported for it; None, or all zero from a real adapter,
    is charged at the reservation instead (never as free).
    """

    def __init__(
        self,
        message: str,
        usage: Usage | None = None,
        provider: ProviderRecord | None = None,
    ):
        super().__init__(message)
        self.usage = usage or Usage()
        self.provider = provider


class ProviderFailure(Exception):
    """A failure that is not safe to repeat: the call fails closed and is charged.

    `usage` is what the provider reported for the failed request. `unbilled` is the adapter's proof that no
    request was accepted (it refused or was cancelled before sending). Neither given means the outcome is
    ambiguous, and the dispatch stays charged at its reservation.
    """

    def __init__(
        self,
        message: str = "",
        *,
        usage: Usage | None = None,
        unbilled: bool = False,
        provider: ProviderRecord | None = None,
        diagnostic: ProviderDiagnostic | None = None,
    ):
        super().__init__(message)
        self.usage, self.unbilled, self.provider = usage, unbilled, provider
        self.diagnostic = diagnostic


class ModelTransientFailure(TransientFailure):
    """A `TransientFailure` that also says what the failed request cost. Plain `TransientFailure` still works."""

    def __init__(
        self,
        *args: object,
        retry_after: float | None = None,
        usage: Usage | None = None,
        unbilled: bool = False,
        provider: ProviderRecord | None = None,
        diagnostic: ProviderDiagnostic | None = None,
    ):
        super().__init__(*args, retry_after=retry_after)
        self.usage, self.unbilled, self.provider = usage, unbilled, provider
        self.diagnostic = diagnostic


class LiveInferenceDisabled(ProviderFailure):
    """The adapter was never activated (I7). Nothing was sent, so nothing is charged."""

    def __init__(self, message: str = "Live inference is not activated"):
        super().__init__(message, unbilled=True)


class ProviderCancelled(ProviderFailure):
    """The cancel token ended the call. Unbilled only when it ended before the request was sent."""


class DeadlineExceeded(ProviderFailure):
    """The total deadline passed (PC08). Unbilled only when it passed before the request was sent."""

    def __init__(self, message: str = "", **kwargs: Any) -> None:
        super().__init__(message, **kwargs)
        self.diagnostic = ProviderDiagnostic(kind="operation_deadline")


class Cancellation(Protocol):
    """What a cancel token offers an adapter. `navora.control.CancelToken` satisfies it."""

    @property
    def cancelled(self) -> bool: ...

    def wait(self, timeout: float | None = None) -> bool:
        """Block up to `timeout` seconds; True as soon as the token is cancelled."""
        ...


class _Never:
    """A token that is never cancelled, for callers (tests, tools) that have none."""

    cancelled = False

    def wait(self, timeout: float | None = None) -> bool:
        # None and inf mean no limit; Event.wait overflows on inf and blocks forever on None.
        threading.Event().wait(
            threading.TIMEOUT_MAX
            if timeout is None
            else min(timeout, threading.TIMEOUT_MAX)
        )
        return False


NEVER: Cancellation = _Never()


class Deadline:
    """A total wall-clock deadline for one provider call (PC08): the time left, never an idle timeout."""

    def __init__(self, seconds: float, *, clock: Callable[[], float] = time.monotonic):
        self._clock, self._end = clock, clock() + seconds

    def remaining(self) -> float:
        return max(0.0, self._end - self._clock())

    def check(self, cancel: Cancellation, *, sent: bool) -> None:
        """Raise when the call must stop. `sent` says whether the request left the process: if it did, the
        outcome is ambiguous and the dispatch stays charged; if not, nothing was billed.
        """
        if cancel.cancelled:
            raise ProviderCancelled("The call was cancelled", unbilled=not sent)
        if self.remaining() <= 0:
            raise DeadlineExceeded("The call's deadline passed", unbilled=not sent)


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


class ModelAdapter(Protocol):
    """The one provider interface. See docs/architecture/SPEC-003.2-PROVIDER-INTERFACE.md for the full contract.

    `complete` makes at most one inference request (PC02), caps output at `output_reserve` (PC07), and must
    return or raise within `seconds` of wall time in total, not idle time (PC08), checking `cancel` before it
    sends and while it waits. Failures use the typed exceptions above; anything else is an unclassified
    failure that fails closed and is charged at its reservation.

    An adapter may also define `count_input(request, *, cancel, seconds) -> int`: a non-billed count of the
    request's input tokens, called before each reservation. Without it the context builder's count is used.
    """

    mock: bool
    capacity: int
    output_reserve: int

    def complete(
        self, request: ModelRequest, *, cancel: Cancellation, seconds: float
    ) -> ModelResponse: ...
