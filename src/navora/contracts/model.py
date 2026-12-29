"""Provider-independent model output, usage and the records that account for a provider call (SPEC-003.2).

Nothing here names a provider. Any adapter reports through these types, the ledger records them, and the
conservative-charge rule in `charge` is the single place that decides what a dispatch costs.
"""

import math
from decimal import ROUND_CEILING, Decimal
from enum import StrEnum
from typing import Annotated, Literal, Self

from pydantic import (
    Field,
    JsonValue,
    SerializerFunctionWrapHandler,
    model_serializer,
    model_validator,
)

from navora.config import NonEmptyString
from navora.contracts.state import Budget, Count, Record
from navora.tools.contracts import ToolCall

Money = Annotated[float, Field(ge=0, allow_inf_nan=False)]
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
MODEL_OUTCOME_UNVERIFIED = "model_outcome_unverified"


class Usage(Record):
    input_tokens: Count = 0
    output_tokens: Count = 0
    cost_usd: Money = 0.0


class ProviderRecord(Record):
    """Where an outcome came from (PC09): audit only, never an input to a decision."""

    provider: NonEmptyString
    model: NonEmptyString
    sdk: NonEmptyString | None = None  # e.g. "anthropic 2.22.0"
    prompt_digest: Digest | None = None  # sha256 of the rendered request
    request_id: NonEmptyString | None = None  # the provider's own ID for the request


# Anthropic's documented error types; any other provider value is "unrecognized" and never kept.
ProviderErrorType = Literal[
    "invalid_request_error",
    "authentication_error",
    "billing_error",
    "permission_error",
    "not_found_error",
    "conflict_error",
    "request_too_large",
    "rate_limit_error",
    "api_error",
    "timeout_error",
    "overloaded_error",
    "unrecognized",
]


# Closed causes for the count probe only; a provider message is never kept.
ProviderReason = Literal["spend_limit", "schema_too_complex", "unrecognized"]


class ProviderDiagnostic(Record):
    """Why a provider call failed, without any provider text: a closed kind, an HTTP status and an allowlisted type."""

    kind: Literal[
        "http_status",
        "read_timeout",
        "operation_deadline",
        "transport",
        "relay_rejected",
    ]
    http_status: int | None = None
    error_type: ProviderErrorType | None = None
    reason: ProviderReason | None = None

    @model_serializer(mode="wrap")
    def omit_unset_reason(self, handler: SerializerFunctionWrapHandler) -> dict:
        """An unset reason is left out, so every record that predates it serializes as before."""
        data = handler(self)
        if self.reason is None:
            data.pop("reason", None)
        return data


class ModelResponse(Record):
    """Tool calls, a final answer or a question for a human."""

    tool_calls: tuple[ToolCall, ...] = ()
    final: dict[str, JsonValue] | None = None
    needs_input: str | None = None
    usage: Usage = Usage()
    provider: ProviderRecord | None = None


class ModelPrice(Record):
    """USD per million tokens, pinned in policy per `provider/model` (the API reports tokens, not money)."""

    input_per_mtok: Annotated[float, Field(gt=0, allow_inf_nan=False)]
    output_per_mtok: Annotated[float, Field(gt=0, allow_inf_nan=False)]

    def cost(self, input_tokens: int, output_tokens: int) -> float:
        """Rounded up to a nano-dollar, so a charge is never below the true price."""
        # Decimal of the printed price: float arithmetic can land just below the exact amount.
        exact = (
            input_tokens * Decimal(str(self.input_per_mtok))
            + output_tokens * Decimal(str(self.output_per_mtok))
        ) / 1_000_000
        return float(exact.quantize(Decimal("1e-9"), rounding=ROUND_CEILING))


def price_key(provider: str, model: str) -> str:
    return f"{provider}/{model}"


class DispatchOutcome(StrEnum):
    RESPONDED = "responded"  # a usable decision
    REJECTED = "rejected"  # billed but unusable (malformed, contract violation); a correction may follow
    TRANSIENT = "transient"  # failed in a way known safe to repeat
    FAILED = "failed"  # any other failure; fails closed
    CANCELLED = "cancelled"  # a cancel token ended the call
    TIMED_OUT = "timed_out"  # the total deadline passed
    ABANDONED = (
        "abandoned"  # a restart found the reservation unsettled: the outcome is unknown
    )


class ChargeBasis(StrEnum):
    REPORTED = "reported"  # the provider's own usage
    RESERVED = "reserved"  # no usable usage: the reservation stays charged
    UNBILLED = (
        "unbilled"  # the adapter proves no request was accepted: nothing is charged
    )


class Reservation(Record):
    """The worst a dispatch can cost, recorded before it is sent (I6)."""

    dispatch: Budget  # 1 for the first send of a model operation, +1 for each retry
    input_tokens: Count  # counted input including the margin
    output_tokens: Count  # the output cap, thinking included (PC07)
    cost_usd: Money

    @property
    def worst_case(self) -> Usage:
        return Usage(
            input_tokens=self.input_tokens,
            output_tokens=self.output_tokens,
            cost_usd=self.cost_usd,
        )


class Settlement(Record):
    """What a dispatch is charged. `usage` is the charge, not necessarily what the provider said."""

    outcome: DispatchOutcome
    basis: ChargeBasis
    usage: Usage
    provider: ProviderRecord | None = None

    @model_validator(mode="after")
    def validate_unbilled(self) -> Self:
        if self.basis == ChargeBasis.UNBILLED and self.usage != Usage():
            raise ValueError("An unbilled dispatch is charged nothing")
        if (
            self.outcome == DispatchOutcome.ABANDONED
            and self.basis != ChargeBasis.RESERVED
        ):
            raise ValueError("An abandoned dispatch stays charged at its reservation")
        return self


def reserve(
    *,
    dispatch: int,
    counted_input: int,
    output_cap: int,
    margin: float,
    price: ModelPrice | None,
) -> Reservation:
    """Worst case for one dispatch. The input is a count that may be an estimate, so it carries a margin."""
    tokens = math.ceil(counted_input * (1 + margin))
    return Reservation(
        dispatch=dispatch,
        input_tokens=tokens,
        output_tokens=output_cap,
        cost_usd=price.cost(tokens, output_cap) if price else 0.0,
    )


def charge(
    reservation: Reservation,
    reported: Usage | None,
    *,
    complete: bool = True,
    unbilled: bool = False,
    price: ModelPrice | None = None,
    trust_zero: bool = False,
) -> tuple[Usage, ChargeBasis]:
    """The conservative charge: unknown usage is the reservation, never zero.

    `unbilled` is the adapter's own proof that no request was accepted (it refused before sending); it is
    ignored when the same adapter also reports tokens. `reported` of None, or without input tokens from an
    adapter that is not a mock, is not a usable report: a real request always has input tokens. A mock
    (`trust_zero`) may legitimately report zero. A report above the reservation is charged as reported (the
    margin was too small), and cost is never below the pinned price or a cost the adapter reported. An
    incomplete report (a failure: a stream cut short, a 5xx after the request left) is only a floor: each
    component is charged at least its reserved amount, so a partial count never lowers the charge.
    """
    reported_nothing = reported is None or (
        reported.input_tokens == 0 and reported.output_tokens == 0
    )
    # A contradictory adapter (unbilled, yet it reports tokens) is believed about the tokens, not the claim.
    if unbilled and reported_nothing:
        return Usage(), ChargeBasis.UNBILLED
    # A real request always has input tokens, so a report without them is not usable.
    unusable = reported is None or (
        not trust_zero and (reported.input_tokens == 0 or reported_nothing)
    )
    if unusable:
        worst = reservation.worst_case
        cost = max(worst.cost_usd, reported.cost_usd if reported else 0.0)
        return worst.model_copy(update={"cost_usd": cost}), ChargeBasis.RESERVED
    assert reported is not None
    held = reservation.worst_case
    tokens = (reported.input_tokens, reported.output_tokens)
    cost = reported.cost_usd
    if not complete:
        tokens = (
            max(tokens[0], held.input_tokens),
            max(tokens[1], held.output_tokens),
        )
        cost = max(cost, held.cost_usd)
    if price is not None:
        cost = max(cost, price.cost(*tokens))
    # The ledger accepts RESERVED only for exactly the reserved tokens; a larger component is REPORTED.
    at_reservation = tokens == (held.input_tokens, held.output_tokens)
    return (
        Usage(input_tokens=tokens[0], output_tokens=tokens[1], cost_usd=cost),
        (
            ChargeBasis.RESERVED
            if not complete and at_reservation
            else ChargeBasis.REPORTED
        ),
    )


class ChargeLimits(Record):
    """Ceilings a reservation is checked against; None means no ceiling."""

    task_tokens: Budget | None = (
        None  # across every execution of the task, clarifications included
    )
    task_cost_usd: Annotated[float, Field(gt=0, allow_inf_nan=False)] | None = None
    spec_tokens: Budget | None = None
    spec_cost_usd: Annotated[float, Field(gt=0, allow_inf_nan=False)] | None = None
    run_cost_usd: Annotated[float, Field(gt=0, allow_inf_nan=False)] | None = None
    # False keeps the offline rule: refuse once a ceiling is already reached. True refuses a dispatch whose
    # worst case would cross it, which is what a real provider needs (I6).
    ahead: bool = True
    stop_on_overrun: bool = False


class ChargeTotals(Record):
    """Everything charged so far: settled dispatches at their charge, unsettled ones at their reservation."""

    task_tokens: Count = 0
    task_cost_usd: Money = 0.0
    task_steps: Count = 0  # model operations of the task, clarifications included
    spec_tokens: Count = 0
    spec_cost_usd: Money = 0.0
    run_cost_usd: Money = 0.0
    run_overrun: bool = False
