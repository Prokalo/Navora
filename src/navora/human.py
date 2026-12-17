"""Human Gate and notifications.

request -> notify -> (graph interrupts) -> authenticate reply -> validate current
evidence -> persist -> consume once. A reply is recorded before the graph resumes.
"""

from datetime import timedelta
from enum import StrEnum
from typing import Protocol
from uuid import UUID

from pydantic import Field

from navora.config import NonEmptyString
from navora.contracts.notifications import Notification, categorize
from navora.contracts.state import (
    DECISION_ACTIONS,
    OPTIONAL_ACTIONS,
    Action,
    DecisionStatus,
    DecisionType,
    HumanDecisionState,
    Record,
    Status,
)
from navora.identifiers import derive
from navora.ledger.redaction import redact_text
from navora.ledger.store import Ledger, LedgerConflict, PersistenceFailure
from navora.policy import Policy


def incident(ledger: Ledger, run_id: UUID) -> str:
    """Tells a later hold of an operation from a replay of the first: an authorization was spent."""
    spent = sum(item.type == "human.consumed" for item in ledger.events(run_id))
    return f":{spent}" if spent else ""


class HumanReply(Record):
    """Every binding is echoed back so a reply cannot be applied to something else."""

    decision_id: UUID
    project_id: UUID
    run_id: UUID
    spec_id: UUID
    actor: NonEmptyString
    chat_id: NonEmptyString
    token: str = Field(repr=False)
    action: Action
    instructions: NonEmptyString | None = None
    additional_retry_budget: int | None = None
    pr_url: str | None = None
    commit_sha: str | None = None


class Transport(Protocol):
    def send(self, notification: Notification) -> bool: ...
    def authenticate(self, reply: HumanReply) -> bool: ...


class MockTelegram:
    """Offline stand-in. Real transport authentication is a later phase."""

    def __init__(self, *, token: str = "mock-token"):
        self.token, self.sent, self.down = token, [], False

    def send(self, notification: Notification) -> bool:
        if self.down:
            raise ConnectionError("Mock transport is unavailable")
        self.sent.append(notification)
        return True

    def authenticate(self, reply: HumanReply) -> bool:
        return reply.token == self.token


class Notifier:
    def __init__(self, ledger: Ledger, transport: Transport):
        self.ledger, self.transport = ledger, transport

    def __call__(
        self,
        *,
        run_id: UUID,
        spec_id: UUID,
        kind: str,
        dedup_key: str,
        message: str,
        decision_id: UUID | None = None,
    ) -> None:
        """Delivery failure is recorded, never raised: safety does not depend on notification."""
        notification = Notification(
            dedup_key=dedup_key,
            kind=kind,
            category=categorize(kind),
            run_id=run_id,
            spec_id=spec_id,
            message=redact_text(message),
            decision_id=decision_id,
        )
        receipt = self.ledger._queue_notification(notification)
        if receipt is None:
            return
        try:
            delivered = self.transport.send(notification) is True
        # Record a failed delivery even when the transport raises.
        except Exception:  # noqa: BLE001
            delivered = False
        self.ledger._finish_notification(receipt, delivered=delivered)


class DecisionRejected(ValueError):
    """The reply authorizes nothing."""


class GateStatus(StrEnum):
    """The lifecycle of one request, derived from what the ledger recorded; nothing is stored."""

    PENDING = "PENDING"
    AUTHORIZED = "AUTHORIZED"
    REJECTED = "REJECTED"
    EXPIRED = "EXPIRED"
    CANCELLED = "CANCELLED"
    CONSUMED = "CONSUMED"
    REVOKED = "REVOKED"


def _revoked(ledger: Ledger, run_id: UUID, decision_id: UUID) -> bool:
    """A revocation is read as the recorded fact: the clock may be earlier than it."""
    return ledger.find(run_id, "human.invalidated", str(decision_id)) is not None


def gate_status(ledger: Ledger, run_id: UUID, decision_id: UUID) -> GateStatus:
    state = ledger.state(run_id)
    decision, binding = (
        state.decisions[str(decision_id)],
        state.bindings[str(decision_id)],
    )
    expired = ledger.clock() >= binding.expires_at
    if decision.status == DecisionStatus.PENDING:
        expired = expired or _revoked(ledger, run_id, decision_id)
        return GateStatus.EXPIRED if expired else GateStatus.PENDING
    if decision.selected_action == Action.REJECT:
        return GateStatus.REJECTED
    if decision.selected_action == Action.CANCEL:
        return GateStatus.CANCELLED
    if binding.consumed:  # a terminal decision stays as it was spent
        return GateStatus.CONSUMED
    if _revoked(ledger, run_id, decision_id):
        return GateStatus.REVOKED
    return GateStatus.EXPIRED if expired else GateStatus.AUTHORIZED


class HumanGate:
    def __init__(self, ledger: Ledger, policy: Policy, notifier: Notifier):
        self.ledger, self.policy, self.notifier = ledger, policy, notifier

    def request(
        self,
        run_id: UUID,
        spec_id: UUID,
        key: str,
        *,
        decision_type: DecisionType,
        action: str,
        reason: str,
        evidence_refs: tuple[str, ...] = (),
        pr_url: str | None = None,
        commit_sha: str | None = None,
        park_run: bool = False,
    ) -> HumanDecisionState:
        """Idempotent per `key`; an expired request or approval is replaced by a fresh one."""
        generation = 0
        while True:
            decision_id = derive(run_id, "decision", key, generation)
            state = self.ledger.state(run_id)
            existing = state.decisions.get(str(decision_id))
            if existing is None:
                break
            binding = state.bindings[str(decision_id)]
            expired = self.ledger.clock() >= binding.expires_at or _revoked(
                self.ledger, run_id, decision_id
            )
            # A recorded rejection is final even if recovery happens after expiry.
            refused = (
                existing.status == DecisionStatus.RESOLVED
                and existing.selected_action != Action.APPROVE
                and (
                    existing.selected_action == Action.REJECT
                    or binding.consumed
                    or not expired
                )
            )
            if not expired or refused:
                if (
                    existing.status == DecisionStatus.PENDING
                ):  # a failed send is retried
                    if (
                        park_run
                        and state.run is not None
                        and state.run.status == Status.RUNNING
                    ):
                        self.ledger._request_human(
                            run_id, existing, action, binding.expires_at, park_run=True
                        )
                    self.notifier(
                        run_id=run_id,
                        spec_id=spec_id,
                        kind=f"human.{decision_type.value.lower()}",
                        dedup_key=f"decision:{decision_id}",
                        message=existing.reason,
                        decision_id=decision_id,
                    )
                return existing
            generation += 1
        now = self.ledger.clock()
        decision = HumanDecisionState(
            decision_id=decision_id,
            spec_id=spec_id,
            decision_type=decision_type,
            reason=redact_text(reason),
            available_actions=tuple(
                sorted(
                    DECISION_ACTIONS[decision_type]
                    | (
                        OPTIONAL_ACTIONS.get(decision_type, frozenset())
                        if state.delivery.merged_sha is None
                        or decision_type != DecisionType.APPROVAL
                        else frozenset()
                    )
                )
            ),
            requested_at=now,
            evidence_refs=evidence_refs,
            pr_url=pr_url,
            commit_sha=commit_sha,
        )
        self.ledger._request_human(
            run_id,
            decision,
            action,
            now
            + timedelta(seconds=self.policy.security.human_approval.expiration_seconds),
            park_run=park_run,
        )
        self.notifier(
            run_id=run_id,
            spec_id=spec_id,
            kind=f"human.{decision_type.value.lower()}",
            dedup_key=f"decision:{decision_id}",
            message=reason,
            decision_id=decision_id,
        )
        return decision

    def authenticate(self, reply: HumanReply) -> None:
        """Refuse before anything is written or reconciled; a credential is never recorded."""
        allowed = self.policy.security.human_approval
        if not self.notifier.transport.authenticate(reply):
            raise DecisionRejected("Transport authentication failed")
        if (
            reply.actor not in allowed.allowed_actors
            or reply.chat_id not in allowed.allowed_chats
        ):
            raise DecisionRejected("Actor or chat is not authorized")

    def submit(self, reply: HumanReply) -> HumanDecisionState:
        reply = HumanReply.model_validate(reply)
        self.authenticate(reply)
        state = self.ledger.state(reply.run_id)
        decision = state.decisions.get(str(reply.decision_id))
        if state.run is None or decision is None:
            raise DecisionRejected("Unknown request")
        problem = self._problem(state, decision, reply)
        if problem is None:
            try:
                resolved = HumanDecisionState.model_validate(
                    {
                        **decision.model_dump(),
                        "status": DecisionStatus.RESOLVED,
                        "resolved_at": self.ledger.clock(),
                        "selected_action": reply.action,
                        "instructions": reply.instructions,
                        "additional_retry_budget": reply.additional_retry_budget,
                    }
                )
            except ValueError:
                problem = "The action is missing required instructions or budget"
        if problem is not None:
            self.ledger._reject_human(reply.run_id, decision, reply.actor, problem)
            raise DecisionRejected(problem)
        try:
            self.ledger._resolve_human(
                reply.run_id, resolved, reply.actor, reply.chat_id
            )
        except LedgerConflict:  # a competing reply was committed first
            raise DecisionRejected("The request has already been used") from None
        except ValueError as error:
            raise DecisionRejected(str(error)) from None
        return resolved

    def _problem(
        self, state, decision: HumanDecisionState, reply: HumanReply
    ) -> str | None:
        if decision.status != DecisionStatus.PENDING:
            return "The request has already been used"
        if self.ledger.clock() >= state.bindings[str(decision.decision_id)].expires_at:
            return "The request has expired"
        if (reply.project_id, reply.run_id, reply.spec_id) != (
            state.run.project_id,
            state.run.run_id,
            decision.spec_id,
        ):
            return "The reply is bound to a different scope"
        if reply.action not in decision.available_actions:
            return "The action is not offered by this request"
        if decision.decision_type == DecisionType.APPROVAL:
            current = (state.delivery.pr_url, state.delivery.commit_sha)
            if current != (decision.pr_url, decision.commit_sha) or current != (
                reply.pr_url,
                reply.commit_sha,
            ):
                return "The approval no longer matches the reviewed commit"
            if (
                reply.action == Action.APPROVE
                and state.delivery.checks_passed is not True
            ):
                return "Required checks are no longer passing"
        return None

    def consume(self, run_id: UUID, decision_id: UUID) -> HumanDecisionState:
        """Spend a resolved decision exactly once; replaying the same consumption is harmless."""
        state = self.ledger.state(run_id)
        decision = state.decisions[str(decision_id)]
        if decision.status != DecisionStatus.RESOLVED:
            raise PersistenceFailure("Only recorded decisions can be consumed")
        binding = state.bindings[str(decision_id)]
        if binding.consumed:
            return decision
        if self.ledger.clock() >= binding.expires_at or _revoked(
            self.ledger, run_id, decision_id
        ):
            raise PersistenceFailure("The authorization expired or was revoked")
        self.ledger.record(
            run_id,
            "human.consumed",
            str(decision_id),
            # The reducer repeats the check where a concurrent revocation cannot slip in.
            {"decision_id": decision_id, "enforce_expiry": True},
            spec_id=decision.spec_id,
        )
        return decision

    def revoke(self, run_id: UUID, decision_id: UUID, reason: str) -> None:
        """Withdraw an unspent authorization, and the retry grant made from it. Spent effects stay."""
        state = self.ledger.state(run_id)
        decision = state.decisions[str(decision_id)]
        self.ledger._invalidate_human(run_id, decision_id, decision.spec_id)
        grant = state.grants.get(str(decision_id))
        if grant is not None and grant.revoked_at is None:
            self.ledger.record(
                run_id,
                "retry.grant_changed",
                f"revoked:{decision_id}",
                {
                    "grant": grant.model_copy(
                        update={
                            "revoked_at": self.ledger.clock(),
                            "revocation_reason": reason,
                        }
                    )
                },
                spec_id=decision.spec_id,
            )
