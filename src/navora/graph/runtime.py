"""Composition root: wire the services to a run and drive its master graph."""

import logging
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from uuid import UUID

from langchain_core.runnables import RunnableConfig
from langgraph.types import Command
from langsmith import tracing_context

from navora.clock import utc_now
from navora.config import ConfigurationError
from navora.contracts.identity import ProjectIdentity, RunIdentity, SpecIdentity
from navora.contracts.intake import ContextRef, SpecIntake, authorize_intake
from navora.contracts.lifecycle import Cause
from navora.contracts.state import (
    TERMINAL,
    AcceptanceCriterion,
    Action,
    DecisionStatus,
    DecisionType,
    ErrorCategory,
    ExecutionError,
    Record,
    Requirement,
    Status,
)
from navora.graph.agent import AgentGraph
from navora.graph.checkpoints import LedgerSaver
from navora.graph.master import AGENT_STEPS, MasterGraph
from navora.graph.models import ModelAdapter
from navora.graph.recovery import ReconciliationReport, reconcile, run_lock, unsettled
from navora.graph.retry import RetryEngine
from navora.graph.services import Services
from navora.graph.workflow_tools import CURRENT, HISTORICAL, Backend, workflow_tools
from navora.human import HumanGate, HumanReply, Notifier, Transport, incident
from navora.ledger.locks import maintenance_lock
from navora.ledger.projection import UnpinnedConfiguration
from navora.ledger.store import Ledger, PersistenceFailure
from navora.policy import Policy
from navora.tools.contracts import ToolIdentity, ToolRegistry, load_revocations
from navora.tools.engine import ToolEngine, ToolHold
from navora.tools.git_tags import fetch_git_tags
from navora.tools.retrieval import retrieval_tools

logger = logging.getLogger(__name__)

# The owner's file in this source checkout, never one found from the working directory.
# An installed package has no such file, so every call is denied until `revocations=` is given.
OWNER_REVOCATIONS = Path(__file__).resolve().parents[3] / "config" / "revocations.yaml"


class PendingDecision(Record):
    decision_id: UUID
    spec_id: UUID
    type: str
    reason: str


class RunOutcome(Record):
    run_id: UUID
    status: Status
    pending: PendingDecision | None = None
    # Set when the run was refused or held; `status` is then BLOCKED and the stored status is unchanged.
    error: ExecutionError | None = None


class Runtime:
    def __init__(
        self,
        *,
        database: Path,
        repository: Path,
        workspaces: Path,
        policy: Policy,
        model: ModelAdapter,
        backend: Backend,
        transport: Transport,
        protected_paths: tuple[Path, ...] = (),
        clock: Callable[[], datetime] = utc_now,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        crash: Callable[[str], None] = lambda point: None,
        repository_ref: str = "repository:assigned",
        revocations: Path = OWNER_REVOCATIONS,
    ):
        self.repository_ref = repository_ref
        if not Path(revocations).is_absolute():
            raise ConfigurationError("The revocation source must be an absolute path")
        self.revocations = Path(
            revocations
        )  # read through any symlink at every dispatch
        self.ledger = Ledger(database, clock=clock)
        self.repository, self.workspaces = Path(repository), Path(workspaces)
        self.policy, self.model, self.backend, self.transport = (
            policy,
            model,
            backend,
            transport,
        )
        self.checkpointer = LedgerSaver.open(self.ledger)
        self.protected_paths, self.monotonic, self.sleep, self.crash = (
            protected_paths,
            monotonic,
            sleep,
            crash,
        )

    def services(
        self,
        policy: Policy,
        pins: dict | None = None,
        defaults: tuple[ToolIdentity, ...] = CURRENT,
    ) -> Services:
        notifier = Notifier(self.ledger, self.transport)
        limits = policy.tools.timeouts.read_only
        registry = ToolRegistry(
            (
                # `git tag` reports no progress, so the quiet limit is the deadline.
                fetch_git_tags(limits.inactivity_seconds or limits.absolute_seconds),
                *retrieval_tools(self.ledger),
                *workflow_tools(self.backend),
            )
        )
        engine = ToolEngine(
            self.ledger,
            registry,
            policy,
            protected_paths=(*self.protected_paths, self.revocations),
            sleep=self.sleep,
            crash=self.crash,
            monotonic=self.monotonic,
            alert=notifier,
            pins=pins,
            revocations=lambda: load_revocations(self.revocations),
            repository=self.repository,
            workspaces=self.workspaces,
            sandbox=True,  # simulated: every controlled-execution binding is a mock
            defaults=defaults,
            bound=True,
        )
        agents = AgentGraph(
            self.ledger,
            engine,
            self.model,
            policy,
            repository=self.repository,
            alert=notifier,
            sleep=self.sleep,
            crash=self.crash,
            monotonic=self.monotonic,
        )
        return Services(
            ledger=self.ledger,
            policy=policy,
            engine=engine,
            agents=agents,
            retries=RetryEngine(self.ledger, policy),
            gate=HumanGate(self.ledger, policy, notifier),
            notifier=notifier,
            repository=self.repository,
            workspaces=self.workspaces,
            crash=self.crash,
        )

    def pinned_policy(self, run_id: UUID) -> Policy:
        """A run keeps the configuration it started with, whatever the files say now."""
        state = self.ledger.state(run_id)
        state.pinned_config_ref()
        policy = Policy.model_validate(state.config)
        if policy.version != state.config_version:
            raise ConfigurationError(
                "Pinned configuration does not match its recorded version"
            )
        return policy

    def run_services(self, run_id: UUID) -> Services:
        """Services bound to what the run pinned: its configuration and its tool versions."""
        policy = self.pinned_policy(run_id)
        # Runs created before T14 recorded no tool pins and bind by their configuration,
        # with the tool versions that existed then.
        pinned = self.ledger.find(run_id, "config.pinned", "config")
        pins = pinned.data.get("tools") if pinned else None
        pins = pins if isinstance(pins, dict) else None
        return self.services(policy, pins, CURRENT if pins else HISTORICAL)

    def intake(
        self,
        *,
        project_id: UUID,
        spec_name: str,
        objective: str,
        requirements: tuple[Requirement, ...],
        acceptance_criteria: tuple[AcceptanceCriterion, ...],
        constraints: tuple[str, ...] = (),
        project_context: tuple[ContextRef, ...] = (),
    ) -> SpecIntake:
        """Issue identity, repository and policy references before anything is classified."""
        run = RunIdentity.start(ProjectIdentity(project_id=project_id))
        return SpecIntake(
            identity=SpecIdentity.root(run),
            spec_name=spec_name,
            objective=objective,
            requirements=requirements,
            acceptance_criteria=acceptance_criteria,
            constraints=constraints,
            project_context=project_context,
            repository_ref=self.repository_ref,
            config_ref=self.policy.version,
            created_at=self.ledger.clock(),
        )

    def create(self, intake: SpecIntake) -> UUID:
        intake = authorize_intake(
            intake,
            repository_refs=frozenset({self.repository_ref}),
            config_ref=self.policy.version,
        )
        run_id = intake.identity.run_id
        # Building the registry first makes a bad tool selection fail before the run exists.
        registry = self.services(self.policy).engine.registry
        with maintenance_lock(self.ledger.path):
            self.ledger._accept_intake(
                intake,
                {
                    "version": self.policy.version,
                    "config": self.policy.model_dump(mode="json"),
                    "registry": registry.digest,
                    "tools": registry.pins,
                },
            )
        return run_id

    def start(self, intake: SpecIntake) -> RunOutcome:
        run_id = intake.identity.run_id
        with run_lock(self.ledger.path, run_id):
            existing = self.ledger.head(run_id) != 0
            self.create(intake)
            if existing:
                return self._resume(run_id)
            return self._drive(run_id, {"run_id": str(run_id)})

    @staticmethod
    def _config(run_id: UUID) -> RunnableConfig:
        return {"configurable": {"thread_id": str(run_id)}, "recursion_limit": 200}

    def graph(self, run_id: UUID) -> MasterGraph:
        return MasterGraph(self.run_services(run_id), self.checkpointer)

    def _refused(self, run_id: UUID) -> RunOutcome | None:
        """Decision 4: a run that never pinned its configuration is never executed."""
        try:
            self._require_pinned(run_id)
        except UnpinnedConfiguration as error:
            return RunOutcome(
                run_id=run_id,
                status=Status.BLOCKED,
                error=ExecutionError(
                    code="configuration_unpinned",
                    message=str(error),
                    kind=ErrorCategory.AUTHORIZATION_DENIED,
                ),
            )
        return None

    def _require_pinned(self, run_id: UUID) -> None:
        """Asked of the log, so it holds before a projection is rebuilt."""
        if self.ledger.find(run_id, "config.pinned", "config") is None:
            raise UnpinnedConfiguration

    # Run execution never live-traces: LangSmith gets the ledger afterwards (navora.evals).
    @tracing_context(enabled=False)
    def _drive(self, run_id: UUID, value) -> RunOutcome:
        if refused := self._refused(run_id):
            return refused
        if isinstance(value, dict):
            value = {**value, "cursor": self.ledger.head(run_id)}
        try:
            self.graph(run_id).graph.invoke(
                value, self._config(run_id), durability="sync"
            )
        except ToolHold as held:
            self.run_services(run_id).notifier(
                run_id=run_id,
                spec_id=self.ledger.state(run_id).run.root_spec_id,
                kind="run.held",
                dedup_key=f"held:{held.error.code}:{held.operation_id}"
                + incident(self.ledger, run_id),
                message=held.error.message,
            )
            return RunOutcome(run_id=run_id, status=Status.BLOCKED, error=held.error)
        return self.outcome(run_id)

    def outcome(self, run_id: UUID) -> RunOutcome:
        snapshot = self.graph(run_id).graph.get_state(self._config(run_id))
        pending = None
        state = self.ledger.state(run_id)
        assert state.run is not None
        if snapshot.interrupts and state.run.status not in TERMINAL:
            pending = PendingDecision.model_validate(snapshot.interrupts[0].value)
            gate = snapshot.values.get("gate", {})
            if pending.type == DecisionType.CANCELLATION or (
                pending.type == DecisionType.QUARANTINE_RELEASE
                and gate.get("model_pause")
            ):
                pending = None  # Recovery can renew this gate outside the graph.
        if pending is None and state.run.status in {
            Status.PAUSED,
            Status.WAITING,
        }:  # asked outside the graph
            asked = [
                item
                for item in state.decisions.values()
                if item.status == DecisionStatus.PENDING
            ]
            if asked:
                pending = PendingDecision(
                    decision_id=asked[-1].decision_id,
                    spec_id=asked[-1].spec_id,
                    type=asked[-1].decision_type.value,
                    reason=asked[-1].reason,
                )
        return RunOutcome(run_id=run_id, status=state.run.status, pending=pending)

    def reconcile(self, run_id: UUID) -> ReconciliationReport:
        with run_lock(self.ledger.path, run_id):
            return self._reconcile_locked(run_id)

    def adopt_legacy_checkpoint(self, run_id: UUID) -> None:
        """Operator step after migrating a verified legacy run."""
        with maintenance_lock(self.ledger.path, exclusive=True):
            self.ledger.require_projection_provenance(run_id)
            self.ledger.replay(run_id)
            self.checkpointer.adopt_legacy(run_id)

    @tracing_context(enabled=False)
    def _reconcile_locked(self, run_id: UUID) -> ReconciliationReport:
        self._require_pinned(run_id)  # reconciliation records events
        return reconcile(
            self.ledger,
            self.checkpointer,
            run_id,
            lambda: self.run_services(run_id).engine,
        )

    def resume(self, run_id: UUID) -> RunOutcome:
        """Reconcile, then continue from the last checkpoint. Recorded operations are not repeated."""
        with run_lock(self.ledger.path, run_id):
            return self._refused(run_id) or self._resume(run_id)

    def _resume(self, run_id: UUID) -> RunOutcome:
        report = self._reconcile_locked(run_id)
        self._announce(
            run_id
        )  # whatever failed to send is retried, whatever comes next
        state = self.ledger.state(run_id)
        assert state.run is not None
        snapshot = self.graph(run_id).graph.get_state(self._config(run_id))
        if state.run.status == Status.PAUSED:
            cancelled = self._cancel_paused_run(
                run_id, snapshot, unresolved=bool(report.unresolved)
            )
            if cancelled is not None:
                return cancelled
        if report.unresolved:
            services = self.run_services(run_id)
            key = f"unresolved:{report.unresolved[0]}"
            # A cancelled run stays cancelled. Each pause of an operation is announced once.
            if state.run.status not in TERMINAL and state.run.status != Status.PAUSED:
                services.run_status(
                    run_id,
                    Status.PAUSED,
                    f"{key}:{self.ledger.head(run_id)}",
                    "Uncertain side effect",
                    cause=Cause.RECONCILIATION,
                )
            pauses = sum(
                item.type == "run.transitioned" and item.key.startswith(f"{key}:")
                for item in self.ledger.events(run_id)
            )
            services.notifier(
                run_id=run_id,
                spec_id=state.run.root_spec_id,
                kind="run.halted",
                dedup_key=f"{key}:{pauses}",
                message="An external effect could not be verified",
            )
            return RunOutcome(
                run_id=run_id, status=self.ledger.state(run_id).run.status
            )
        if state.run.status in TERMINAL:
            return self.outcome(run_id)
        if not snapshot.values:
            return self._drive(run_id, {"run_id": str(run_id)})
        if snapshot.interrupts:
            return self._drive(run_id, Command(resume=True))
        if snapshot.next:
            if not self._lift_reconciliation_pause(run_id):
                return self.outcome(run_id)  # nothing runs past a pending decision
            return self._drive(run_id, None)
        return self.outcome(run_id)

    def _cancel_paused_run(
        self, run_id: UUID, snapshot, *, unresolved: bool
    ) -> RunOutcome | None:
        """Finish a cancellation without re-entering a held or already-ended graph."""
        services = self.run_services(run_id)
        state = services.state(run_id)
        assert state.run is not None
        root = state.run.root_spec_id
        kind = "cancel"
        decision_type = DecisionType.CANCELLATION
        operation = None
        if snapshot.next == ("human",) and unresolved:
            gate = snapshot.values.get("gate", {})
            if gate.get("spec_id") != str(root):
                return None
            if gate.get("kind") == "quarantine" and gate.get("model_pause"):
                kind = "quarantine"
                decision_type = DecisionType.QUARANTINE_RELEASE
                operation = gate["operation_id"]
            elif gate.get("kind") != "cancel":
                return None
            halt_key, reason = gate["round_key"], gate["reason"]
        elif not snapshot.next and not snapshot.interrupts:
            failure = snapshot.values.get("failure", {})
            if (
                failure.get("node") not in AGENT_STEPS | {"diagnose"}
                or failure.get("status") != Status.PAUSED.value
            ):
                return None
            events = self.ledger.events(run_id)
            pause = next(
                (
                    item
                    for item in reversed(events)
                    if item.type == "control.paused"
                    and item.key.startswith("halt:")
                    and item.sequence <= snapshot.values["cursor"]
                    and item.data["reason"] == failure.get("reason")
                ),
                None,
            )
            if pause is None:
                return None
            if not failure.get("model_pause"):
                latest_agent = next(
                    (
                        item
                        for item in reversed(events)
                        if item.type in {"agent.failed", "agent.completed"}
                        and item.sequence < pause.sequence
                    ),
                    None,
                )
                if latest_agent is None or latest_agent.type != "agent.failed":
                    return None
                result = latest_agent.data.get("result")
                if not isinstance(result, dict) or result.get("error") is None:
                    return None
                error = ExecutionError.model_validate(result["error"])
                if not (
                    failure.get("code") == error.code
                    or failure.get("reason")
                    == f"{result['role']}: {error.kind}: {error.message}"
                    or (
                        failure.get("node") in {"decompose", "diagnose"}
                        and str(error.kind) in str(failure.get("reason"))
                    )
                ):
                    return None
            halt_key, reason = pause.key, str(pause.data["reason"])
        else:
            return None
        decision = services.gate.request(
            run_id,
            root,
            f"{kind}:{halt_key}:{root}",
            decision_type=decision_type,
            action=(
                self.ledger.quarantine_release_action(run_id, operation)
                if operation is not None
                else f"cancel:{halt_key}"
            ),
            reason=reason,
        )
        if decision.status == DecisionStatus.PENDING:
            return RunOutcome(
                run_id=run_id,
                status=Status.PAUSED,
                pending=PendingDecision(
                    decision_id=decision.decision_id,
                    spec_id=root,
                    type=decision.decision_type.value,
                    reason=decision.reason,
                ),
            )
        if decision.selected_action != Action.CANCEL:
            return None
        services.gate.consume(run_id, decision.decision_id)
        services.cancel_run(run_id, decision.decision_id)
        return self.outcome(run_id)

    def _announce(self, run_id: UUID) -> None:
        """A halt whose notification failed is announced again; a delivered one never is."""
        state = self.ledger.state(run_id)
        assert state.run is not None
        if self.ledger.notification_status(run_id, "completed") in {
            "requested",
            "failed",
        }:
            self.run_services(run_id).notifier(
                run_id=run_id,
                spec_id=state.run.root_spec_id,
                kind="run.completed",
                dedup_key="completed",
                message="Execution completed",
            )
        for item in self.ledger.events(run_id):
            if (
                item.type in {"control.paused", "control.escalated"}
                and item.key.startswith("halt:")
                and self.ledger.notification_status(run_id, item.key) != "delivered"
            ):
                self.run_services(run_id).notifier(
                    run_id=run_id,
                    spec_id=state.run.root_spec_id,
                    kind="run.halted",
                    dedup_key=item.key,
                    message=str(item.data["reason"]),
                )

    def _quarantined(self, run_id: UUID) -> list[str]:
        """Operations the ledger last saw contained, whatever this process remembers."""
        last: dict[str, str] = {}
        for event in self.ledger.events(run_id):
            if event.type in {"control.quarantined", "control.released"}:
                last[str(event.data["scope"])] = event.type
        operations = self.ledger.state(run_id).operations
        return [
            scope
            for scope, kind in last.items()
            if kind == "control.quarantined" and scope in operations
        ]

    def _lift_reconciliation_pause(self, run_id: UUID) -> bool:
        """Every effect is verified now, but only a human RESUME lets the run go on (O-29).

        False while the pause stands: its request is pending, or it was cancelled.
        """
        state = self.ledger.state(run_id)
        assert state.run is not None
        if state.run.status != Status.PAUSED:
            return True
        moves = [
            item
            for item in self.ledger.events(run_id)
            if item.type == "run.transitioned"
        ]
        if not moves[-1].key.startswith("unresolved:"):
            return True
        services, pause = self.run_services(run_id), moves[-1].key
        held = self._quarantined(run_id)
        key = f"resume:{pause}"
        spec_id = state.run.root_spec_id
        action = key
        if held:  # each answer releases one scope, so a later one is a new request
            spent = sum(
                item.selected_action == Action.RELEASE_QUARANTINE
                and state.bindings[str(item.decision_id)].consumed
                for item in state.decisions.values()
            )
            scope = held[0]
            spec_id = state.operations[scope].spec_id or state.run.root_spec_id
            action = self.ledger.quarantine_release_action(run_id, scope)
            key = f"{action}:{pause}:{spent}"
        decision = services.gate.request(
            run_id,
            spec_id,
            key,
            decision_type=(
                DecisionType.QUARANTINE_RELEASE
                if held
                else DecisionType.RUNTIME_RECOVERY
            ),
            action=action,
            reason="Every effect of the paused operation is verified; resume?",
        )
        if decision.status == DecisionStatus.PENDING:
            return False
        services.gate.consume(run_id, decision.decision_id)
        if decision.selected_action == Action.CANCEL:
            if spec_id == state.run.root_spec_id:
                services.cancel_run(run_id, decision.decision_id)
            else:
                self.graph(run_id)._cancel(run_id, spec_id, str(decision.decision_id))
            return False
        if held and not services.engine.release(
            run_id, UUID(held[0]), str(decision.decision_id)
        ):
            return False  # not shown safe: stays paused
        spec = self.ledger.state(run_id).specs.get(str(spec_id))
        if spec is not None and spec.status == Status.PAUSED:
            services.move(
                run_id,
                spec_id,
                f"verified:{decision.decision_id}",
                status=Status.RUNNING,
                cause=Cause.RECONCILIATION,
                lift=str(decision.decision_id),
            )
        if self._quarantined(run_id):
            return False  # one answer releases one scope; the next resume asks again
        services.run_status(
            run_id,
            Status.RUNNING,
            f"verified:{decision.decision_id}",
            cause=Cause.RECONCILIATION,
            lift=str(decision.decision_id),
        )
        return True

    def reply(self, reply: HumanReply) -> RunOutcome:
        """Validate and persist the decision first, then wake the graph."""
        with run_lock(self.ledger.path, reply.run_id):
            if refused := self._refused(reply.run_id):
                return refused
            gate = self.run_services(reply.run_id).gate
            gate.authenticate(reply)  # nothing is written or reconciled before this
            self._reconcile_locked(reply.run_id)
            gate.submit(reply)
            return self._resume(reply.run_id)

    def recover(self) -> tuple[RunOutcome, ...]:
        """Recover independent runs concurrently, retaining the ledger's result order."""
        with ThreadPoolExecutor(max_workers=4) as workers:
            return tuple(
                outcome
                for outcome in workers.map(self._recover_run, self.ledger.run_ids())
                if outcome is not None
            )

    def _recover_run(self, run_id: UUID) -> RunOutcome | None:
        try:
            state = self.ledger.state(run_id)
            # A finished run can still owe the verification of a dispatched effect.
            if (
                state.run is None
                or state.run.status not in TERMINAL
                or any(map(unsettled, state.operations.values()))
            ):
                return self.resume(run_id)
        except Exception as failure:  # noqa: BLE001
            return self._unrecovered(run_id, failure)
        return None

    @staticmethod
    def _unrecovered(run_id: UUID, failure: Exception) -> RunOutcome:
        # Only our own messages are known to be free of stored values.
        known = isinstance(failure, PersistenceFailure | ConfigurationError)
        error = ExecutionError(
            code="recovery_failed",
            message=str(failure) if known else type(failure).__name__,
            kind=(
                ErrorCategory.PERSISTENCE_FAILURE
                if isinstance(failure, PersistenceFailure)
                else ErrorCategory.UNEXPECTED_FAILURE
            ),
        )
        logger.error("Run %s was not recovered: %s", run_id, error.message)
        return RunOutcome(run_id=run_id, status=Status.BLOCKED, error=error)
