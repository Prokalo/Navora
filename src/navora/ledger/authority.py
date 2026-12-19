"""Validate new writes against current state inside the ledger writer transaction."""

from datetime import datetime
from uuid import UUID

from navora.contracts.agent import FailureOrigin
from navora.contracts.budgets import counter_key
from navora.contracts.execution import (
    BudgetKind,
    DiagnosticResult,
    HumanRetryGrant,
    RetryReservation,
)
from navora.contracts.lifecycle import (
    Cause,
    TransitionIntent,
    TransitionRejected,
    validate_transition,
)
from navora.contracts.state import (
    Action,
    DecisionStatus,
    DecisionType,
    HumanDecisionState,
    Stage,
    Status,
)
from navora.ledger.projection import (
    DecisionBinding,
    LedgerEvent,
    RunProjection,
    StaleCounter,
)
from navora.policy import Policy

# The answers that release a paused scope: each asks the human to let work go on.
LIFTING = frozenset(
    {
        Action.RESUME,
        Action.RELEASE_QUARANTINE,
        Action.RETURN_TO_BUILDER,
        Action.REVISE_AND_REPLAN,
        Action.CLARIFY,
    }
)


_RESPONSE_FIELDS = {
    "status",
    "selected_action",
    "resolved_at",
    "instructions",
    "additional_retry_budget",
}


def expired(
    decision: HumanDecisionState,
    binding: DecisionBinding,
    now: datetime,
    cutoff: datetime | None,
) -> bool:
    return now >= binding.expires_at or (
        cutoff is not None and decision.requested_at < cutoff
    )


def authorize_lifecycle(
    state: RunProjection,
    event: LedgerEvent,
    intent: TransitionIntent,
    lift_ref: str | None,
    history: tuple[LedgerEvent, ...],
    cutoff: datetime | None = None,
) -> UUID | None:
    """Resolve the transition's authority against the same snapshot as the write."""
    scope = event.spec_id
    spec = state.spec(scope) if scope is not None else None
    authorization = intent.authorization_ref
    reservation = next(
        (
            item
            for item in state.reservations.values()
            if authorization and str(item.reservation_id) == authorization
        ),
        None,
    )
    if reservation is not None and not _spendable(state, history, reservation, intent):
        reservation = None
    approval = next(
        (
            item
            for item in reversed(state.decisions.values())
            if item.spec_id == scope and item.decision_type == DecisionType.APPROVAL
        ),
        None,
    )
    binding = state.bindings.get(str(approval.decision_id)) if approval else None
    renewing = (
        intent.cause == Cause.APPROVAL_RENEWAL
        and intent.next_stage == Stage.HUMAN_APPROVAL
    )
    if approval is not None and (
        binding is None
        or (not renewing and expired(approval, binding, event.timestamp, cutoff))
        or binding.action != "merge"
        or (approval.commit_sha, approval.pr_url)
        != (state.delivery.commit_sha, state.delivery.pr_url)
    ):
        approval = None
    if approval is not None:
        ref = str(approval.decision_id)
        if any(
            item.type == "spec.transitioned"
            and item.data.get("authorization_ref") == ref
            and item.data.get("stage") == Stage.HUMAN_APPROVAL
            for item in history
        ):
            approval = None
    merge = None
    if intent.next_stage == Stage.MERGE and intent.previous_stage != Stage.MERGE:
        if (
            approval is None
            or authorization != str(approval.decision_id)
            or state.delivery.checks_passed is not True
        ):
            raise TransitionRejected("MERGE requires the current consumed approval")
        merge = _consumption(history, authorization)
        if merge is None:
            raise TransitionRejected("MERGE requires the current consumed approval")
    lift = _lift(state, history, scope, lift_ref, cutoff)
    if (
        intent.previous_status == Status.WAITING
        and intent.next_status == Status.RUNNING
    ):
        previous = next(
            (
                item
                for item in reversed(history)
                if item.type == event.type
                and item.spec_id == scope
                and item.data.get("status") is not None
            ),
            None,
        )
        if (
            previous is not None
            and previous.data.get("cause") == Cause.DECISION_REQUESTED
        ):
            waited = state.decisions.get(str(previous.data.get("authorization_ref")))
            if waited is not None and waited.decision_type == DecisionType.APPROVAL:
                lift = _approved_wait(state, history, waited, lift_ref, event, cutoff)
                if lift is None:
                    raise TransitionRejected(
                        "A pending decision or unspent approval still controls the wait"
                    )
    recovery = (
        recovery_verdict(
            state,
            history,
            scope,
            Policy.model_validate(state.config).factory.retries.runtime,
        )
        if intent.cause == Cause.RUNTIME_RECOVERY and scope is not None
        else None
    )
    validate_transition(
        intent,
        spec=spec,
        readiness=state.readiness.get(str(scope)),
        reservation=reservation,
        approval=approval,
        consumed=binding is not None
        and binding.consumed
        and approval is not None
        and not expired(approval, binding, event.timestamp, cutoff),
        lift_authorized=lift is not None,
        resumed=scope is not None and _resumed_since_moved(state, history, scope),
        merged=state.delivery.merged_sha is not None,
        deployed=state.delivery.deployed,
        pending=pending_decision(state, scope),
        revised=any(
            item.spec_id == scope
            and item.selected_action == Action.REVISE_AND_REPLAN
            and state.bindings[str(item.decision_id)].consumed
            for item in state.decisions.values()
        ),
        recovery=recovery,
    )
    cause = merge or lift
    return cause.event_id if cause is not None else None


def authorize(
    state: RunProjection, event: LedgerEvent, cutoff: datetime | None = None
) -> None:
    data = event.data
    if event.type == "human.decided":
        decision = HumanDecisionState.model_validate(data["decision"])
        ref = str(decision.decision_id)
        request, binding = state.decisions.get(ref), state.bindings.get(ref)
        if request is None or request.status != DecisionStatus.PENDING:
            raise ValueError("A decision resolves exactly once")
        if (
            binding is None
            or expired(request, binding, event.timestamp, cutoff)
            or decision.model_dump(exclude=_RESPONSE_FIELDS)
            != request.model_dump(exclude=_RESPONSE_FIELDS)
            or event.spec_id != decision.spec_id
            or decision.resolved_at is None
            or decision.resolved_at > event.timestamp
        ):
            raise ValueError("The reply does not match a current request")
        if decision.decision_type == DecisionType.APPROVAL and (
            (decision.pr_url, decision.commit_sha)
            != (state.delivery.pr_url, state.delivery.commit_sha)
            or (
                decision.selected_action == Action.APPROVE
                and state.delivery.checks_passed is not True
            )
        ):
            raise ValueError("The reply does not match a current delivery approval")
    elif event.type == "human.consumed":
        ref = str(data["decision_id"])
        decision, binding = state.decisions.get(ref), state.bindings.get(ref)
        if (
            decision is None
            or decision.status != DecisionStatus.RESOLVED
            or binding is None
        ):
            raise ValueError("A resolved decision is consumed once")
        if expired(decision, binding, event.timestamp, cutoff):
            raise ValueError("The authorization expired or was revoked")
        if event.spec_id != decision.spec_id:
            raise ValueError("The decision belongs to another specification")
    elif event.type == "retry.reserved":
        reservation = RetryReservation.model_validate(data["reservation"])
        policy = Policy.model_validate(state.config) if state.config else None
        for charge in reservation.charges:
            if charge.grant_id is not None:
                grant = state.grants.get(str(charge.grant_id))
                binding = (
                    state.bindings.get(str(grant.decision_id or grant.grant_id))
                    if grant
                    else None
                )
                if (
                    grant is None
                    or (cutoff is not None and grant.granted_at < cutoff)
                    or grant.revoked_at is not None
                    or binding is None
                    or not binding.consumed
                    or event.timestamp >= binding.expires_at
                    or grant.used + charge.amount > grant.granted
                ):
                    raise StaleCounter("Reservation requires an active, unspent grant")
            elif policy is not None:
                limit = {
                    BudgetKind.RUNTIME: policy.factory.retries.runtime,
                    BudgetKind.MODEL_CORRECTION: policy.factory.retries.model_correction,
                    BudgetKind.SPECIFICATION: policy.factory.retries.specification,
                }.get(charge.kind, 0)
                used = (
                    state.spec(charge.scope_id).retries_used
                    if charge.kind == BudgetKind.SPECIFICATION
                    else state.retry_counters.get(
                        counter_key(charge.kind, charge.scope_id), 0
                    )
                )
                if used + charge.amount > limit:
                    raise ValueError("Reservation exceeds the pinned retry budget")
    elif event.type == "retry.granted":
        grant = HumanRetryGrant.model_validate(data["grant"])
        ref = str(grant.decision_id)
        decision, binding = state.decisions.get(ref), state.bindings.get(ref)
        if (
            decision is None
            or binding is None
            or not binding.consumed
            or expired(decision, binding, event.timestamp, cutoff)
            or grant.grant_id != decision.decision_id
            or grant.expires_at != binding.expires_at
            or grant.reason != decision.instructions
            or grant.granted_at != decision.resolved_at
            or grant.used
            or grant.revoked_at is not None
            or str(grant.grant_id) in state.grants
            or decision.selected_action
            not in {Action.RETURN_TO_BUILDER, Action.REVISE_AND_REPLAN}
        ):
            raise ValueError(
                "A retry grant requires the matching human decision, consumed once"
            )


def _spendable(
    run: RunProjection,
    events: tuple[LedgerEvent, ...],
    reservation: RetryReservation,
    intent: TransitionIntent,
) -> bool:
    spec_id, stage, status, cause = (
        intent.entity_id,
        intent.next_stage,
        intent.next_status,
        intent.cause,
    )
    if cause not in {
        Cause.DISPATCH,
        Cause.AUTHORIZED_RETRY,
        Cause.INTEGRATION_REWORK,
    }:
        return False
    covering = [item for item in run.reservations.values() if item.covers(spec_id)]
    if not covering or covering[-1].reservation_id != reservation.reservation_id:
        return False
    return not any(
        event.type == "spec.transitioned"
        and event.spec_id == spec_id
        and event.data.get("authorization_ref") == str(reservation.reservation_id)
        and (
            (stage is not None and event.data.get("stage") == stage)
            or (status == Status.RETRYING and event.data.get("status") == status)
        )
        for event in events
    )


def _lift(
    run: RunProjection,
    events: tuple[LedgerEvent, ...],
    scope: UUID | None,
    authorization: str | None,
    cutoff: datetime | None,
) -> LedgerEvent | None:
    """A consumed, unspent human answer that releases a pause, for this scope (the run: any)."""
    decision = run.decisions.get(authorization or "")
    binding = run.bindings.get(authorization or "")
    if decision is None or binding is None or not binding.consumed:
        return None
    # Cancelling one child ends its question, so the run (never that child) may go on.
    dropped_child = (
        scope is None
        and decision.selected_action == Action.CANCEL
        and run.spec(decision.spec_id).parent_spec_id is not None
    )
    if not dropped_child and (
        decision.selected_action not in LIFTING
        or (cutoff is not None and decision.requested_at < cutoff)
        or (scope is not None and decision.spec_id != scope)
    ):
        return None
    # An answer given before the latest pause was not about it.
    spent = _consumption(events, authorization)
    pauses = [
        event
        for event in events
        if event.data.get("status") == Status.PAUSED
        and (
            event.type == "run.transitioned"
            or (event.type == "spec.transitioned" and event.spec_id == scope)
        )
    ]
    if spent is None or (pauses and spent.sequence < pauses[-1].sequence):
        return None
    # A clarification releases only a wait a question of its scope opened. A question
    # asked again after expiry records no new pause, so any of them may have opened it.
    questions = tuple(
        str(item.decision_id)
        for item in run.decisions.values()
        if item.decision_type == DecisionType.INPUT and item.spec_id == decision.spec_id
    )
    if decision.selected_action == Action.CLARIFY and not (
        pauses and pauses[-1].key.endswith(questions)
    ):
        return None
    kind = "run.transitioned" if scope is None else "spec.transitioned"
    already_lifted = any(
        event.type == kind
        and event.data.get("lift_ref") == authorization
        and (scope is None or event.spec_id == scope)
        and event.data.get("status") in {Status.RUNNING, Status.RETRYING}
        for event in events
    )
    return None if already_lifted else spent


def _consumption(
    events: tuple[LedgerEvent, ...], authorization: str | None
) -> LedgerEvent | None:
    return next(
        (
            event
            for event in events
            if event.type == "human.consumed" and event.key == authorization
        ),
        None,
    )


def _approved_wait(
    state: RunProjection,
    history: tuple[LedgerEvent, ...],
    waited: HumanDecisionState,
    lift_ref: str | None,
    current: LedgerEvent,
    cutoff: datetime | None,
) -> LedgerEvent | None:
    approval = next(
        (
            item
            for item in reversed(state.decisions.values())
            if item.spec_id == waited.spec_id
            and item.decision_type == DecisionType.APPROVAL
        ),
        None,
    )
    binding = state.bindings.get(lift_ref or "")
    if (
        approval is None
        or str(approval.decision_id) != lift_ref
        or approval.selected_action != Action.APPROVE
        or binding is None
        or not binding.consumed
        or binding.action != "merge"
        or expired(approval, binding, current.timestamp, cutoff)
        or (approval.commit_sha, approval.pr_url)
        != (state.delivery.commit_sha, state.delivery.pr_url)
    ):
        return None
    return _consumption(history, lift_ref)


def _resumed_since_moved(
    run: RunProjection, events: tuple[LedgerEvent, ...], spec_id: UUID
) -> bool:
    """A RESUME or release spent after this specification last changed stage."""
    answered = [
        str(item.decision_id)
        for item in run.decisions.values()
        if item.selected_action in {Action.RESUME, Action.RELEASE_QUARANTINE}
    ]
    if not answered:
        return False
    moved = max(
        (
            event.sequence
            for event in events
            if event.type == "spec.transitioned"
            and event.spec_id == spec_id
            and event.data.get("stage")
        ),
        default=0,
    )
    return any(
        event.type == "human.consumed"
        and event.data.get("decision_id") in answered
        and event.sequence > moved
        for event in events
    )


def pending_decision(run: RunProjection, spec_id: UUID | None = None) -> bool:
    """Whether a request still awaits its answer; a newer one of its kind replaces it."""
    latest = {
        (item.spec_id, item.decision_type): item for item in run.decisions.values()
    }
    return any(
        item.status == DecisionStatus.PENDING and spec_id in (None, item.spec_id)
        for item in latest.values()
    )


def recovery_verdict(
    state: RunProjection,
    events: tuple[LedgerEvent, ...],
    spec_id: UUID,
    runtime_limit: int,
) -> DiagnosticResult | None:
    """The verdict that may restart a parent's integration: latest, unused and in bounds."""
    found = [
        item for item in state.diagnoses.values() if item.parent_spec_id == spec_id
    ]
    if not found or (latest := found[-1].report) is None:
        return None
    spent = sum(
        item.report is not None and item.report.origin == FailureOrigin.INFRASTRUCTURE
        for item in found
    )
    concluded = next(
        (
            event
            for event in events
            if event.type == "diagnosis.concluded"
            and event.key == str(latest.diagnosis_id)
        ),
        None,
    )
    if (
        latest.origin != FailureOrigin.INFRASTRUCTURE
        or spent > runtime_limit
        or concluded is None
    ):
        return None
    # A stage move after the verdict means the parent has already gone on from it.
    moved = any(
        event.type == "spec.transitioned"
        and event.spec_id == spec_id
        and event.data.get("stage")
        for event in events
        if event.sequence > concluded.sequence
    )
    return None if moved else latest
