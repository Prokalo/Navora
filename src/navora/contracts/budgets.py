"""Independent retry budgets and a side-effect-free reservation preview.

Atomic durable consumption and concurrency control belong to the ledger.
"""

from enum import StrEnum
from typing import Self

from pydantic import UUID4, model_validator

from navora.contracts.execution import BudgetKind, HumanRetryGrant, RetryReservation
from navora.contracts.state import Count, Record, SpecState


class ScopeKind(StrEnum):
    OPERATION = "operation"
    EXECUTION = "execution"
    SPECIFICATION = "specification"
    DIAGNOSIS = "diagnosis"


# Kind -> (the identity it is counted against, the approved ceiling).
BUDGETS = {
    BudgetKind.RUNTIME: (ScopeKind.OPERATION, 3),
    BudgetKind.MODEL_CORRECTION: (ScopeKind.EXECUTION, 2),
    BudgetKind.SPECIFICATION: (ScopeKind.SPECIFICATION, 2),
    BudgetKind.DIAGNOSTIC: (ScopeKind.DIAGNOSIS, 3),  # total rounds, not retries
}


def counter_key(kind: BudgetKind, scope_id) -> str:
    """Where a runtime or correction counter lives in the projection; spec counters stay on `SpecState`."""
    return f"{kind}:{scope_id}"


class RetryBudgetState(Record):
    kind: BudgetKind
    scope_kind: ScopeKind
    scope_id: UUID4
    limit: Count
    consumed: Count = 0

    @model_validator(mode="after")
    def validate_budget(self) -> Self:
        scope, ceiling = BUDGETS[self.kind]
        if self.scope_kind != scope:
            raise ValueError("Budget kind does not match its scope")
        if self.limit > ceiling or self.consumed > self.limit:
            raise ValueError("Budget exceeds its approved or configured limit")
        return self

    @property
    def remaining(self) -> int:
        return self.limit - self.consumed


def specification_budget(spec: SpecState, limit: int = 2) -> RetryBudgetState:
    """A view of `SpecState.retries_used`, the only automatic specification counter."""
    return RetryBudgetState(
        kind=BudgetKind.SPECIFICATION,
        scope_kind=ScopeKind.SPECIFICATION,
        scope_id=spec.spec_id,
        limit=limit,
        consumed=min(spec.retries_used, limit),
    )


class ReworkOrigin(StrEnum):
    CHILD_GATE = "child_gate"
    INTEGRATION_CHILD = "integration_child"
    PARENT_ONLY = "parent_only"
    DIAGNOSIS_OR_INFRASTRUCTURE = "diagnosis_or_infrastructure"


def rework_scopes(
    origin: ReworkOrigin,
    *,
    parent_id: UUID4 | None = None,
    children: tuple[UUID4, ...] = (),
):
    """Which specifications each rework round charges one automatic retry."""
    if len(set(children)) != len(children) or parent_id in children:
        raise ValueError(
            "Affected children must be distinct from each other and the parent"
        )
    if origin == ReworkOrigin.CHILD_GATE and len(children) == 1:
        return children
    if origin == ReworkOrigin.INTEGRATION_CHILD and parent_id and children:
        return (parent_id, *children)
    if origin == ReworkOrigin.PARENT_ONLY and parent_id and not children:
        return (parent_id,)
    if origin == ReworkOrigin.DIAGNOSIS_OR_INFRASTRUCTURE and not children:
        return ()
    raise ValueError("Affected scopes do not match the rework origin")


class BudgetExhausted(ValueError):
    def __init__(self, scope_ids: tuple[UUID4, ...]):
        super().__init__(
            "A required scope has no authorized retry; nothing is consumed"
        )
        self.scope_ids = scope_ids


class ReservationPreview(Record):
    budgets: tuple[RetryBudgetState, ...]
    grants: tuple[HumanRetryGrant, ...]


def preview_reservation(
    reservation: RetryReservation,
    *,
    budgets: tuple[RetryBudgetState, ...],
    grants: tuple[HumanRetryGrant, ...] = (),
    recorded: tuple[RetryReservation, ...] = (),
) -> ReservationPreview:
    """The counters as they would be afterwards, or an error with nothing consumed.

    `budgets` lists exactly the scopes the caller is authorized to charge.
    """
    reservation = RetryReservation.model_validate(reservation)
    if not reservation.complete:
        raise ValueError(
            "A new reservation records its identity, trigger, authorization and time"
        )
    unchanged = ReservationPreview(budgets=budgets, grants=grants)
    for previous in recorded:
        if (
            previous.reservation_id == reservation.reservation_id
            or previous.round_key == reservation.round_key
        ):
            if previous != reservation:
                raise ValueError("Reservation identity reused with different facts")
            return unchanged
    counters = {(item.kind, item.scope_id): item for item in budgets}
    allowances = {item.grant_id: item for item in grants}
    if len(counters) != len(budgets) or len(allowances) != len(grants):
        raise ValueError("Counters and grants must be listed once")
    exhausted = []
    for charge in reservation.charges:
        budget = counters.get((charge.kind, charge.scope_id))
        if budget is None:
            raise ValueError("Reservation charges an unauthorized scope")
        if charge.grant_id is None:
            if charge.expected_consumed != budget.consumed:
                raise ValueError("Reservation was computed against a stale counter")
            if charge.amount > budget.remaining:
                exhausted.append(charge.scope_id)
                continue
            counters[charge.kind, charge.scope_id] = RetryBudgetState.model_validate(
                {**budget.model_dump(), "consumed": budget.consumed + charge.amount},
            )
        else:
            grant = allowances.get(charge.grant_id)
            if (
                grant is None
                or grant.spec_id != charge.scope_id
                or grant.revoked_at is not None
            ):
                raise ValueError("Grant does not authorize this scope")
            if budget.remaining >= charge.amount:
                raise ValueError("A grant covers only an exhausted automatic budget")
            if charge.expected_consumed != grant.used:
                raise ValueError("Reservation was computed against a stale grant")
            if grant.used + charge.amount > grant.granted:
                exhausted.append(charge.scope_id)
                continue
            allowances[grant.grant_id] = HumanRetryGrant.model_validate(
                {**grant.model_dump(), "used": grant.used + charge.amount},
            )
    if exhausted:
        raise BudgetExhausted(tuple(exhausted))
    return ReservationPreview(
        budgets=tuple(counters.values()), grants=tuple(allowances.values())
    )
