"""Retry decisions and reservations: all scopes of a request are charged by one event, or none are."""

from threading import Lock
from uuid import UUID

from navora.backoff import parse_retry_after
from navora.config import NonEmptyString
from navora.contracts.budgets import ReworkOrigin, counter_key, rework_scopes
from navora.contracts.committed_events import RoundRecoveryRecorded
from navora.contracts.execution import (
    BudgetKind,
    Charge,
    HumanRetryGrant,
    RecoveryOutcome,
    RetryDecision,
    RetryReservation,
    Route,
    categorize,
    route,
)
from navora.contracts.state import ErrorCategory, ExecutionError, Record, Status
from navora.identifiers import derive
from navora.ledger.projection import RunProjection, StaleCounter
from navora.ledger.store import Ledger, LedgerConflict, PersistenceFailure
from navora.policy import Policy

type Scope = tuple[BudgetKind, UUID]

# Bounded re-reads when another writer on the same ledger changes a counter under us.
_ATTEMPTS = 5

_REASONS = {
    ErrorCategory.TRANSIENT_FAILURE: "Bounded runtime retry if safe and authorized",
    ErrorCategory.INVALID_OUTPUT: "Bounded model correction with sanitized feedback",
    ErrorCategory.VALIDATION_FAILURE: "Specification rework under the shared budget",
    ErrorCategory.AUTHORIZATION_DENIED: "Denied and audited; never retried",
    ErrorCategory.BUDGET_EXCEEDED: "Hard budget reached; pause the scope",
    ErrorCategory.UNCERTAIN_SIDE_EFFECT: "Reconcile before any replay",
    ErrorCategory.MISSING_INFORMATION: "Pause and request clarification",
    ErrorCategory.PERSISTENCE_FAILURE: "Fail closed; block dependent work",
    ErrorCategory.DEPLOYMENT_FAILURE: "Escalate immediately; no automatic repair",
    ErrorCategory.INTERRUPTED: "Only authorized resumption or recovery",
    ErrorCategory.UNEXPECTED_FAILURE: "Unclassified; fail closed and escalate",
}


class NoCharge(Record):
    """The origin costs no retry (diagnosis, infrastructure): authorized, nothing debited."""

    round_key: NonEmptyString


class RecoveryEvidence(Record):
    reservation_committed: bool
    started: bool | None = None  # None: unknown, which never proves "not started"
    result_ref: NonEmptyString | None = None  # a validated recorded result
    conflicting: bool = False
    side_effecting: bool = False


class RecoveryDecision(Record):
    outcome: RecoveryOutcome
    reservation: RetryReservation | None = None
    result_ref: NonEmptyString | None = None


def _used(state: RunProjection, kind: BudgetKind, scope_id: UUID) -> int:
    if kind == BudgetKind.SPECIFICATION:
        return state.spec(scope_id).retries_used
    return state.retry_counters.get(counter_key(kind, scope_id), 0)


class RetryEngine:
    def __init__(self, ledger: Ledger, policy: Policy):
        self.ledger, self.policy = ledger, policy
        self._lock = Lock()

    def decide(
        self, error: ExecutionError, *, integration: bool = False
    ) -> RetryDecision:
        """Trusted classification only: the error carries no model-supplied retry flag."""
        try:
            category = categorize(error)
        except ValueError:  # an unknown kind is never assumed transient
            category = ErrorCategory.UNEXPECTED_FAILURE
            return RetryDecision(
                route=Route.ESCALATE, category=category, reason=_REASONS[category]
            )
        return RetryDecision(
            route=route(error, integration=integration),
            category=category,
            reason=_REASONS[category],
        )

    def audit(
        self,
        run_id: UUID,
        key: str,
        decision: RetryDecision,
        *,
        execution_id: UUID | None = None,
        retry_after: float | None = None,
        model_error: ExecutionError | None = None,
    ) -> None:
        self.ledger._record_retry_classification(
            run_id,
            key,
            decision,
            execution_id=execution_id,
            retry_after=(
                parse_retry_after(retry_after, now=self.ledger.clock())
                if isinstance(retry_after, int | float)
                else None
            ),
            model_error=model_error,
        )

    def reserve(
        self, run_id: UUID, round_key: str, spec_ids: tuple[UUID, ...]
    ) -> RetryReservation | None:
        """Reserve one rework for each scope before it executes. `None` means a scope is exhausted."""
        return self._reserve(
            run_id,
            round_key,
            tuple((BudgetKind.SPECIFICATION, item) for item in spec_ids),
        )

    def reserve_runtime(
        self, run_id: UUID, operation_id: UUID, ordinal: int
    ) -> RetryReservation | None:
        """The one-based retry of a logical operation; the initial attempt is free."""
        return self._reserve_one(
            run_id,
            f"runtime:{operation_id}:{ordinal}",
            BudgetKind.RUNTIME,
            operation_id,
            ordinal,
        )

    def reserve_correction(
        self, run_id: UUID, execution_id: UUID, ordinal: int
    ) -> RetryReservation | None:
        return self._reserve_one(
            run_id,
            f"correction:{execution_id}:{ordinal}",
            BudgetKind.MODEL_CORRECTION,
            execution_id,
            ordinal,
        )

    def reserve_for(
        self,
        run_id: UUID,
        round_key: str,
        origin: ReworkOrigin,
        parent_id: UUID | None,
        children: tuple[UUID, ...],
    ) -> RetryReservation | NoCharge | None:
        scopes = rework_scopes(origin, parent_id=parent_id, children=children)
        if not scopes:
            return NoCharge(round_key=round_key)
        return self.reserve(run_id, round_key, scopes)

    def recover(
        self, run_id: UUID, round_key: str, evidence: RecoveryEvidence
    ) -> RecoveryDecision:
        """After a simulated crash: never refund, re-charge or blindly replay a started effect."""
        reservation = self.ledger.state(run_id).reservations.get(round_key)
        if (
            reservation is None
            or not evidence.reservation_committed
            or evidence.conflicting
            or (evidence.result_ref is not None and evidence.started is False)
        ):
            decision = RecoveryDecision(outcome=RecoveryOutcome.PAUSE)
        elif evidence.result_ref is not None:
            decision = RecoveryDecision(
                outcome=RecoveryOutcome.REUSE_RESULT,
                reservation=reservation,
                result_ref=evidence.result_ref,
            )
        elif evidence.started is False:
            decision = RecoveryDecision(
                outcome=RecoveryOutcome.REUSE_RESERVATION_AND_DISPATCH,
                reservation=reservation,
            )
        else:  # started, or unknown: dispatch may have escaped the ledger
            outcome = (
                RecoveryOutcome.RECONCILE_FIRST
                if evidence.started or evidence.side_effecting
                else RecoveryOutcome.PAUSE
            )
            decision = RecoveryDecision(outcome=outcome, reservation=reservation)
        self.ledger._record_round_recovery(
            run_id, RoundRecoveryRecorded(round_key=round_key, outcome=decision.outcome)
        )
        return decision

    def _reserve_one(
        self,
        run_id: UUID,
        round_key: str,
        kind: BudgetKind,
        scope_id: UUID,
        ordinal: int,
    ) -> RetryReservation | None:
        if ordinal < 1:
            raise ValueError("Retries are numbered from one")
        return self._reserve(run_id, round_key, ((kind, scope_id),))

    def _limit(self, kind: BudgetKind) -> int:
        retries = self.policy.factory.retries
        return {
            BudgetKind.RUNTIME: retries.runtime,
            BudgetKind.MODEL_CORRECTION: retries.model_correction,
            BudgetKind.SPECIFICATION: retries.specification,
        }[kind]

    def _reserve(
        self, run_id: UUID, round_key: str, scopes: tuple[Scope, ...]
    ) -> RetryReservation | None:
        # The lock serializes this engine; the re-read covers another writer on the ledger.
        with self._lock:
            for _ in range(_ATTEMPTS):
                try:
                    return self._reserve_once(run_id, round_key, scopes)
                except StaleCounter:
                    continue
        raise PersistenceFailure("Reservation kept racing; nothing was authorized")

    def _reserve_once(
        self, run_id: UUID, round_key: str, scopes: tuple[Scope, ...]
    ) -> RetryReservation | None:
        state = self.ledger.state(run_id)
        if existing := state.reservations.get(round_key):
            return self._same_scopes(existing, scopes)
        charges, exhausted = [], []
        for kind, spec_id in dict.fromkeys(scopes):
            spec = state.specs.get(str(spec_id))
            if (
                spec is not None and spec.status == Status.CANCELLED
            ):  # nothing is paid for it
                exhausted.append(spec_id)
                continue
            counter = _used(state, kind, spec_id)
            if counter < self._limit(kind):
                charges.append(
                    Charge(kind=kind, scope_id=spec_id, expected_consumed=counter)
                )
                continue
            grant = next(
                (
                    item
                    for item in state.grants.values()
                    if kind == BudgetKind.SPECIFICATION
                    and item.spec_id == spec_id
                    and item.usable(self.ledger.clock())
                    and self.ledger.find(
                        run_id,
                        "human.invalidated",
                        str(item.decision_id or item.grant_id),
                    )
                    is None
                ),
                None,
            )
            if grant is None:
                exhausted.append(spec_id)
            else:
                charges.append(
                    Charge(
                        scope_id=spec_id,
                        expected_consumed=grant.used,
                        grant_id=grant.grant_id,
                    )
                )
        if exhausted:
            self.ledger._record_retry_exhaustion(
                run_id,
                round_key,
                tuple(
                    (kind, scope_id)
                    for kind, scope_id in dict.fromkeys(scopes)
                    if scope_id in exhausted
                ),
                self.policy,
            )
            return None
        grants = sorted(str(item.grant_id) for item in charges if item.grant_id)
        reservation = RetryReservation(
            reservation_id=derive(run_id, "reservation", round_key),
            round_key=round_key,
            charges=tuple(charges),
            trigger_ref=round_key,
            created_at=self.ledger.clock(),
            authorization_ref=(
                f"grant:{','.join(grants)}"
                if grants
                else f"policy:{self.policy.version}"
            ),
        )
        try:
            self.ledger.record(
                run_id, "retry.reserved", round_key, {"reservation": reservation}
            )
        except LedgerConflict:
            # Another engine committed this round first, with its own timestamp: that is the charge.
            existing = self.ledger.state(run_id).reservations.get(round_key)
            if existing is None:
                raise
            return self._same_scopes(existing, scopes)
        return reservation

    @staticmethod
    def _same_scopes(
        existing: RetryReservation, scopes: tuple[Scope, ...]
    ) -> RetryReservation:
        if {(c.kind, c.scope_id) for c in existing.charges} != set(scopes):
            raise PersistenceFailure("Rework round replayed with different scopes")
        return existing

    def exhausted(self, run_id: UUID, round_key: str) -> tuple[UUID, ...]:
        return tuple(
            UUID(item)
            for item in self.ledger.state(run_id).exhausted.get(round_key, ())
        )

    def grant(self, run_id: UUID, decision_id: UUID) -> HumanRetryGrant:
        """Turn a recorded human Return-to-Builder decision into additional budget."""
        state = self.ledger.state(run_id)
        if existing := state.grants.get(str(decision_id)):
            return existing
        decision = state.decisions[str(decision_id)]
        binding = state.bindings[str(decision_id)]
        if not binding.consumed:
            raise PersistenceFailure("Only a consumed decision grants retries")
        grant = HumanRetryGrant(
            grant_id=decision_id,
            decision_id=decision_id,
            spec_id=decision.spec_id,
            approver=state.bindings[str(decision_id)].responder,
            reason=decision.instructions,
            granted_at=decision.resolved_at,
            granted=decision.additional_retry_budget,
            expires_at=binding.expires_at,
        )
        self.ledger.record(
            run_id,
            "retry.granted",
            str(decision_id),
            {"grant": grant},
            spec_id=decision.spec_id,
        )
        return grant
