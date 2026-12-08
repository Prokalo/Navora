"""Shared specification rework: all affected scopes are charged by one event, or none are."""

from uuid import UUID

from navora.contracts.execution import Charge, GrantRecord, Reservation
from navora.ledger.store import Ledger, PersistenceFailure
from navora.policy import Policy


class RetryEngine:
    def __init__(self, ledger: Ledger, policy: Policy):
        self.ledger, self.policy = ledger, policy

    def reserve(self, run_id: UUID, round_key: str, spec_ids: tuple[UUID, ...]) -> Reservation | None:
        """Reserve one rework for each scope before it executes. `None` means a scope is exhausted."""
        state = self.ledger.state(run_id)
        wanted = set(spec_ids)
        if existing := state.reservations.get(round_key):
            if {charge.spec_id for charge in existing.charges} != wanted:
                raise PersistenceFailure("Rework round replayed with different scopes")
            return existing
        charges, exhausted = [], []
        for spec_id in dict.fromkeys(spec_ids):
            if state.spec(spec_id).retries_used < self.policy.factory.retries.specification:
                charges.append(Charge(spec_id=spec_id))
                continue
            grant = next(
                (item for item in state.grants.values() if item.spec_id == spec_id and item.used < item.granted), None,
            )
            if grant is None:
                exhausted.append(spec_id)
            else:
                charges.append(Charge(spec_id=spec_id, grant_id=grant.grant_id))
        if exhausted:
            names = sorted(str(item) for item in exhausted)
            self.ledger.record(
                run_id, "retry.exhausted", f"{round_key}:{','.join(names)}",
                {"round_key": round_key, "spec_ids": names},
            )
            return None
        reservation = Reservation(round_key=round_key, charges=tuple(charges))
        self.ledger.record(run_id, "retry.reserved", round_key, {"reservation": reservation})
        return reservation

    def exhausted(self, run_id: UUID, round_key: str) -> tuple[UUID, ...]:
        return tuple(UUID(item) for item in self.ledger.state(run_id).exhausted.get(round_key, ()))

    def grant(self, run_id: UUID, decision_id: UUID) -> GrantRecord:
        """Turn a recorded human Return-to-Builder decision into additional budget."""
        state = self.ledger.state(run_id)
        if existing := state.grants.get(str(decision_id)):
            return existing
        decision = state.decisions[str(decision_id)]
        grant = GrantRecord(
            grant_id=decision_id, spec_id=decision.spec_id,
            approver=state.bindings[str(decision_id)].responder, reason=decision.instructions,
            granted_at=decision.resolved_at, granted=decision.additional_retry_budget,
        )
        self.ledger.record(run_id, "retry.granted", str(decision_id), {"grant": grant}, spec_id=decision.spec_id)
        return grant
