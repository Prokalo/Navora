"""Shared deterministic services handed to every graph."""

from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import cast
from uuid import UUID

from navora.contracts.agent import (
    AgentInput,
    AgentResult,
    BuilderInput,
    FailureOrigin,
    OrchestratorInput,
    PlannerInput,
    ResearcherInput,
    RoleInput,
    Workspace,
)
from navora.contracts.execution import (
    DiagnosticResult,
    IntegrationAttemptState,
    ToolStatus,
    integration_attempt_id,
)
from navora.contracts.handoffs import InvocationBinding
from navora.contracts.identity import ExecutionIdentity
from navora.contracts.lifecycle import (
    Cause,
    Entity,
    TransitionIntent,
    TransitionRejected,
    validate_transition,
)
from navora.contracts.state import (
    TERMINAL,
    Action,
    DecisionStatus,
    DecisionType,
    ErrorCategory,
    Role,
    Stage,
    Status,
)
from navora.graph.agent import AgentGraph
from navora.graph.retry import RetryEngine
from navora.human import HumanGate, Notifier
from navora.identifiers import derive
from navora.ledger.projection import RunProjection, dropped_children
from navora.ledger.store import Ledger
from navora.policy import Policy
from navora.tools.contracts import Actor, ToolCall, ToolContext, ToolResult
from navora.tools.engine import ToolEngine, hold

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


@dataclass
class Services:
    ledger: Ledger
    policy: Policy
    engine: ToolEngine
    agents: AgentGraph
    retries: RetryEngine
    gate: HumanGate
    notifier: Notifier
    repository: Path
    workspaces: Path
    crash: Callable[[str], None] = lambda point: None

    def state(self, run_id: UUID) -> RunProjection:
        return self.ledger.state(run_id)

    def record(self, run_id, event_type, key, data=None, **fields):
        return self.ledger.record(run_id, event_type, key, data, **fields)

    def _fresh(self, run_id: UUID, key: str, failed_at) -> str:
        """After a RESUME a failed step runs as a new invocation; the failed one keeps its record."""
        resumes = [
            event.sequence
            for decision in self.state(run_id).decisions.values()
            if decision.selected_action == Action.RESUME
            and (
                event := self.ledger.find(
                    run_id, "human.consumed", str(decision.decision_id)
                )
            )
        ]
        while (failed := failed_at(key)) is not None and any(
            spent > failed for spent in resumes
        ):
            key = f"{key}:resume"
        return key

    def _agent_failed_at(self, run_id: UUID, question: int, key: str) -> int | None:
        execution_id = derive(run_id, "execution", key, question)
        event = self.ledger.find(run_id, "agent.failed", str(execution_id))
        # Only a spent runtime budget runs again: a question that was answered is history.
        if event is None:
            return None
        error = cast(dict, event.data["result"])["error"]
        return (
            event.sequence if error["kind"] == ErrorCategory.TRANSIENT_FAILURE else None
        )

    def agent(
        self,
        run_id: UUID,
        spec_id: UUID,
        role: Role,
        payload: RoleInput,
        key: str,
        *,
        stage: Stage | None = None,
        diagnosis_id: UUID | None = None,
        clarifications: tuple[str, ...] = (),
        attempt_id: UUID | None = None,  # the attempt this invocation belongs to (SG03)
    ) -> AgentResult:
        """Invoke a role at a stable logical position, asking again only once a clarification arrives."""
        state = self.state(run_id)
        assert state.run is not None
        spec = state.specs.get(str(spec_id))
        workspace = self.workspaces / str(spec_id)
        for question in range(len(clarifications) + 1):
            scoped_payload = payload
            answers = clarifications[:question]
            if answers and isinstance(
                payload, (OrchestratorInput, ResearcherInput, PlannerInput)
            ):
                scoped_payload = payload.model_copy(
                    update={"constraints": (*payload.constraints, *answers)}
                )
            elif answers and isinstance(payload, BuilderInput):
                scoped_payload = payload.model_copy(
                    update={"relevant_context": (*payload.relevant_context, *answers)}
                )
            identity = ExecutionIdentity(
                project_id=state.run.project_id,
                run_id=run_id,
                spec_id=spec_id,
                parent_spec_id=spec.parent_spec_id if spec else None,
                task_id=derive(run_id, "task", key),
                agent_id=derive("agent", role),
                execution_id=derive(
                    run_id,
                    "execution",
                    self._fresh(
                        run_id, key, partial(self._agent_failed_at, run_id, question)
                    ),
                    question,
                ),
            )
            result = self.agents.run(
                AgentInput(
                    identity=identity,
                    role=role,
                    payload=scoped_payload,
                    workspace=Workspace(path=workspace),
                ),
                binding=InvocationBinding(
                    identity=identity,
                    role=role,
                    config_ref=state.pinned_config_ref(),
                    attempt_id=attempt_id,
                ),
                task_name=f"{role.value}: {spec.spec_name if spec else 'intake'}",
                stage=stage,
                diagnosis_id=diagnosis_id,
            )
            if (
                result.error is None
                or result.error.kind != ErrorCategory.MISSING_INFORMATION
            ):
                return result
        return result

    def operation(
        self,
        run_id: UUID,
        spec_id: UUID,
        name: str,
        key: str,
        arguments: dict,
        **context,
    ) -> ToolResult:
        """A mandatory, graph-driven operation. No model chooses whether it happens."""
        key = self._fresh(run_id, key, lambda each: self._failed_at(run_id, name, each))
        if name == "run_tests":
            arguments = self._test_arguments(arguments)
        return hold(
            self.engine.execute(
                ToolContext(
                    run_id=run_id,
                    spec_id=spec_id,
                    actor=Actor.CONTROLLER,
                    repository=self.repository,
                    workflow_authorized=True,
                    **context,
                ),
                ToolCall(call_id=key, name=name, arguments=arguments),
                operation_key=f"{name}:{key}",
            )
        )

    def _failed_at(self, run_id: UUID, name: str, key: str) -> int | None:
        """Where the ledger recorded this operation's terminal failure, if it did."""
        operation_id = derive(run_id, "tool", f"{name}:{key}")
        operation = self.state(run_id).operations.get(str(operation_id))
        if (
            operation is None
            or operation.status != ToolStatus.FAILED
            or operation.error is None
            or operation.error.kind != ErrorCategory.TRANSIENT_FAILURE
        ):
            return None
        return max(
            event.sequence
            for event in self.ledger.events(run_id)
            if event.type == "tool.failed" and event.operation_id == operation_id
        )

    def _test_arguments(self, arguments: dict) -> dict:
        """The pinned test policy, never the caller, names the tests a run must report (O-09)."""
        arguments = {key: value for key, value in arguments.items() if key != "tests"}
        tool = self.engine.registry.selected.get("run_tests")
        if tool is None or "tests" not in tool.input_model.model_fields:
            for name in (
                "attempt_id",
                "dependencies",
            ):  # a run pinned to run_tests 1.0.0
                arguments.pop(name, None)
            return arguments
        policy = self.policy.factory.tests
        return arguments | {
            "tests": list(policy.required(arguments["suite"]) if policy else ())
        }

    def start_integration(
        self, run_id: UUID, parent_spec_id: UUID, base_commit: str
    ) -> IntegrationAttemptState:
        """Open the parent's integration attempt on an explicit base, or resume the open one.

        Integration attempts are their own lineage, separate from parent rework attempts.
        """
        current = self.state(run_id).current_integration(parent_spec_id)
        if current is not None and current.status not in TERMINAL:
            if current.base_commit != base_commit:
                raise ValueError(
                    "The open integration attempt is pinned to another base"
                )
            return current
        sequence = current.sequence + 1 if current else 1
        attempt_id = integration_attempt_id(
            run_id, parent_spec_id, base_commit, sequence
        )
        self.record(
            run_id,
            "integration.attempt_started",
            str(attempt_id),
            {
                "attempt_id": attempt_id,
                "base_commit": base_commit,
                "sequence": sequence,
            },
            spec_id=parent_spec_id,
        )
        return self.state(run_id).integration_attempts[str(attempt_id)]

    def finish_integration(
        self,
        run_id: UUID,
        attempt: IntegrationAttemptState,
        status: Status,
        integrated_commit: str | None = None,
    ) -> IntegrationAttemptState:
        self.record(
            run_id,
            "integration.attempt_finished",
            str(attempt.attempt_id),
            {
                "attempt_id": attempt.attempt_id,
                "status": status,
                "integrated_commit": integrated_commit,
            },
            spec_id=attempt.parent_spec_id,
        )
        return self.state(run_id).integration_attempts[str(attempt.attempt_id)]

    def invalidate_integration(
        self, run_id: UUID, parent_spec_id: UUID, keep: int, reason: str
    ) -> None:
        """Drop persisted checkpoints past the compatible prefix, as a recorded fact, before re-integrating."""
        integrations = self.state(run_id).integrations
        if keep >= len(integrations):
            return
        self.record(
            run_id,
            "integration.invalidated",
            f"{self.ledger.head(run_id)}",
            {
                "keep": keep,
                "reason": reason,
                "affected_spec_ids": dropped_children(
                    integrations[:keep], integrations[keep:]
                ),
            },
            spec_id=parent_spec_id,
        )

    def move(
        self,
        run_id: UUID,
        spec_id: UUID,
        key: str,
        *,
        stage: Stage | None = None,
        status: Status | None = None,
        cause: Cause,
        authorization: str | None = None,
        evidence: tuple[str, ...] = (),
        lift: str | None = None,
    ):
        """Record a change after `validate_transition`; the event keeps its cause and authority."""
        state = self.state(run_id).spec(spec_id)
        if self.ledger.find(
            run_id, "spec.transitioned", f"{spec_id}:{key}"
        ) is None and (
            (stage and stage != state.current_stage)
            or (status and status != state.status)
        ):
            self._authorize(
                run_id, state, stage, status, cause, authorization, evidence, lift
            )
            self.record(
                run_id,
                "spec.transitioned",
                f"{spec_id}:{key}",
                {
                    # `recovery` reads a recorded stage as a real move.
                    "stage": stage if stage != state.current_stage else None,
                    "status": status,
                    "cause": cause,
                    "authorization_ref": authorization,
                    "evidence_refs": evidence,
                    **({"lift_ref": lift} if lift else {}),
                },
                spec_id=spec_id,
            )

    def _authorize(
        self, run_id, state, stage, status, cause, authorization, evidence, lift=None
    ):
        run = self.state(run_id)
        reservation = next(
            (
                item
                for item in run.reservations.values()
                if authorization and str(item.reservation_id) == authorization
            ),
            None,
        )
        if reservation is not None and not self._spendable(
            run_id, run, reservation, state.spec_id, stage, status, cause
        ):
            reservation = None
        # Only the latest approval of the delivered commit counts.
        approval = next(
            (
                item
                for item in reversed(run.decisions.values())
                if item.spec_id == state.spec_id
                and item.decision_type == DecisionType.APPROVAL
            ),
            None,
        )
        binding = run.bindings.get(str(approval.decision_id)) if approval else None
        if approval and (
            binding is None
            or binding.action != "merge"
            or (approval.commit_sha, approval.pr_url)
            != (run.delivery.commit_sha, run.delivery.pr_url)
        ):
            approval = None
        revoked = False
        if approval:
            ref, events = str(approval.decision_id), self.ledger.events(run_id)
            # A revoked approval opens no MERGE, but may still be renewed.
            revoked = any(
                event.type == "human.invalidated" and event.data["decision_id"] == ref
                for event in events
            )
            # Once it has asked again, only the new approval counts.
            if any(
                event.type == "spec.transitioned"
                and event.data.get("authorization_ref") == ref
                and event.data.get("stage") == Stage.HUMAN_APPROVAL
                for event in events
            ):
                approval = None
        try:
            validate_transition(
                TransitionIntent(
                    entity=Entity.SPEC,
                    entity_id=state.spec_id,
                    previous_status=state.status,
                    next_status=status or state.status,
                    previous_stage=state.current_stage if stage else None,
                    next_stage=stage,
                    cause=cause,
                    authorization_ref=authorization,
                    evidence_refs=evidence,
                ),
                spec=state,
                readiness=run.readiness.get(str(state.spec_id)),
                reservation=reservation,
                approval=approval,
                consumed=binding is not None and binding.consumed and not revoked,
                lift_authorized=self._lifts(run_id, run, state.spec_id, lift),
                resumed=self._resumed_since_moved(run_id, run, state.spec_id),
                merged=run.delivery.merged_sha is not None,
                deployed=run.delivery.deployed,
                pending=self._pending(run, state.spec_id),
                revised=any(
                    item.spec_id == state.spec_id
                    and item.selected_action == Action.REVISE_AND_REPLAN
                    and run.bindings[str(item.decision_id)].consumed
                    for item in run.decisions.values()
                ),
                recovery=(
                    self.recovery(run_id, state.spec_id)
                    if cause == Cause.RUNTIME_RECOVERY
                    else None
                ),
            )
        except ValueError as error:
            raise TransitionRejected(str(error)) from None

    def _spendable(
        self, run_id, run, reservation, spec_id, stage, status, cause
    ) -> bool:
        """One reservation pays for one retry: a stage move back and a start of RETRYING, once each."""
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
            for event in self.ledger.events(run_id)
        )

    def _lifts(
        self, run_id: UUID, run: RunProjection, scope: UUID | None, authorization
    ) -> bool:
        """A consumed, unspent human answer that releases a pause, for this scope (the run: any)."""
        decision = run.decisions.get(authorization or "")
        binding = run.bindings.get(authorization or "")
        if decision is None or binding is None or not binding.consumed:
            return False
        # Cancelling one child ends its question, so the run (never that child) may go on.
        dropped_child = (
            scope is None
            and decision.selected_action == Action.CANCEL
            and run.spec(decision.spec_id).parent_spec_id is not None
        )
        if not dropped_child and (
            decision.selected_action not in LIFTING
            or (scope is not None and decision.spec_id != scope)
        ):
            return False
        # An answer given before the latest pause was not about it.
        spent = self.ledger.find(run_id, "human.consumed", authorization)
        events = self.ledger.events(run_id)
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
            return False
        # A clarification releases only a wait a question of its scope opened. A question
        # asked again after expiry records no new pause, so any of them may have opened it.
        questions = tuple(
            str(item.decision_id)
            for item in run.decisions.values()
            if item.decision_type == DecisionType.INPUT
            and item.spec_id == decision.spec_id
        )
        if decision.selected_action == Action.CLARIFY and not (
            pauses and pauses[-1].key.endswith(questions)
        ):
            return False
        kind = "run.transitioned" if scope is None else "spec.transitioned"
        return not any(
            event.type == kind
            and event.data.get("lift_ref") == authorization
            and (scope is None or event.spec_id == scope)
            and event.data.get("status") in {Status.RUNNING, Status.RETRYING}
            for event in events
        )

    def _resumed_since_moved(
        self, run_id: UUID, run: RunProjection, spec_id: UUID
    ) -> bool:
        """A RESUME or release spent after this specification last changed stage."""
        answered = [
            str(item.decision_id)
            for item in run.decisions.values()
            if item.selected_action in {Action.RESUME, Action.RELEASE_QUARANTINE}
        ]
        if not answered:
            return False
        events = self.ledger.events(run_id)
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

    @staticmethod
    def _pending(run: RunProjection, spec_id: UUID | None = None) -> bool:
        """Whether a request still awaits its answer; a newer one of its kind replaces it."""
        latest = {
            (item.spec_id, item.decision_type): item for item in run.decisions.values()
        }
        return any(
            item.status == DecisionStatus.PENDING and spec_id in (None, item.spec_id)
            for item in latest.values()
        )

    def revoke_unused(
        self,
        run_id: UUID,
        scopes: set[UUID] | None,
        reason: str,
        *,
        approvals_only: bool = False,
    ) -> None:
        """Cancellation ends the authority nothing has spent; `None` means every scope."""
        run = self.state(run_id)
        for decision in run.decisions.values():
            if (
                (scopes is None or decision.spec_id in scopes)
                and (
                    not approvals_only
                    or decision.decision_type == DecisionType.APPROVAL
                )
                and not run.bindings[str(decision.decision_id)].consumed
            ):
                self.gate.revoke(run_id, decision.decision_id, reason)
        for grant in () if approvals_only else run.grants.values():
            if (
                (scopes is None or grant.spec_id in scopes)
                and grant.revoked_at is None
                and grant.used < grant.granted
            ):
                self.gate.revoke(run_id, grant.decision_id or grant.grant_id, reason)

    def cancel_run(self, run_id: UUID, key: str) -> None:
        """A human cancelled what was paused: the root and the run end, finished history stays."""
        self.revoke_unused(run_id, None, "the run was cancelled")
        run = self.state(run_id)
        assert run.run is not None
        root = run.specs.get(str(run.run.root_spec_id))
        if root is not None and root.status not in TERMINAL:
            self.move(
                run_id,
                root.spec_id,
                key,
                status=Status.CANCELLED,
                cause=Cause.CANCELLATION,
            )
        self.run_status(
            run_id,
            Status.CANCELLED,
            key,
            "Cancelled by a human decision",
            cause=Cause.CANCELLATION,
        )

    def recovery(self, run_id: UUID, spec_id: UUID) -> DiagnosticResult | None:
        """The verdict that may restart a parent's integration: latest, unused and in bounds."""
        found = [
            item
            for item in self.state(run_id).diagnoses.values()
            if item.parent_spec_id == spec_id
        ]
        if not found or (latest := found[-1].report) is None:
            return None
        spent = sum(
            item.report is not None
            and item.report.origin == FailureOrigin.INFRASTRUCTURE
            for item in found
        )
        concluded = self.ledger.find(
            run_id, "diagnosis.concluded", str(latest.diagnosis_id)
        )
        if (
            latest.origin != FailureOrigin.INFRASTRUCTURE
            or spent > self.policy.factory.retries.runtime
            or concluded is None
        ):
            return None
        # A stage move after the verdict means the parent has already gone on from it.
        moved = any(
            event.type == "spec.transitioned"
            and event.spec_id == spec_id
            and event.data.get("stage")
            for event in self.ledger.events(run_id, after=concluded.sequence)
        )
        return None if moved else latest

    def run_status(
        self,
        run_id: UUID,
        status: Status,
        key: str,
        reason: str | None = None,
        *,
        cause: Cause,
        evidence: tuple[str, ...] = (),
        lift: str | None = None,
    ) -> None:
        projection = self.state(run_id)
        run = projection.run
        assert run is not None
        if (
            run.status != status
            and self.ledger.find(run_id, "run.transitioned", key) is None
        ):
            try:
                validate_transition(
                    TransitionIntent(
                        entity=Entity.RUN,
                        entity_id=run_id,
                        previous_status=run.status,
                        next_status=status,
                        cause=cause,
                        evidence_refs=evidence,
                    ),
                    deployed=projection.delivery.deployed,
                    pending=self._pending(projection),
                    lift_authorized=self._lifts(run_id, projection, None, lift),
                )
            except ValueError as error:
                raise TransitionRejected(str(error)) from None
            self.record(
                run_id,
                "run.transitioned",
                key,
                {"status": status, "reason": reason}
                | ({"lift_ref": lift} if lift else {}),
            )
