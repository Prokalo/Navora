"""Master Graph: intake -> assessment -> execution -> integration -> delivery.

Graph state holds only routing keys and the ledger cursor; every fact lives in the
ledger. Interrupts happen here and nowhere else.
"""

from typing import TypedDict
from uuid import UUID

from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from navora.contracts.agent import (
    FailureOrigin,
    PlannerInput,
    ResearcherInput,
    ResearcherOutput,
)
from navora.contracts.diagnosis import DiagnosticRequest
from navora.contracts.evidence import (
    EvidenceError,
    EvidenceKind,
    check_delivery,
    validate_readiness,
)
from navora.contracts.execution import (
    ChildCommit,
    ClassificationError,
    DiagnosticResult,
    IntegrationAttemptState,
    IntegrationCheckpoint,
    Route,
    SpecAttemptState,
    Trigger,
    classify,
    dependency_order,
    route,
)
from navora.contracts.identity import AttemptIdentity
from navora.contracts.intake import orchestrator_input
from navora.contracts.lifecycle import Cause
from navora.contracts.planning import PlanError, normalize_plan
from navora.contracts.state import (
    TERMINAL,
    Action,
    ChildSpec,
    Complexity,
    DecisionStatus,
    DecisionType,
    ErrorCategory,
    ExecutionError,
    Role,
    SpecState,
    Stage,
    Status,
)
from navora.graph.diagnostic import DiagnosticGraph
from navora.graph.evidence_index import LedgerEvidenceIndex
from navora.graph.services import Services, TransitionRejected
from navora.graph.spec import SpecGraph, SpecOutcome, rework_key
from navora.identifiers import derive

NODES = (
    "orchestrate",
    "execute",
    "decompose",
    "children",
    "integrate",
    "parent_tests",
    "diagnose",
    "parent_rework",
    "deliver",
    "checks",
    "approval",
    "merge",
    "deploy",
    "rework",
    "human",
    "halt",
)


def integration_order(children) -> tuple[ChildSpec, ...]:
    """Dependency order whose ties break on name, then identity, whatever the proposal order."""
    ordered = sorted(children, key=lambda child: (child.spec_name, str(child.spec_id)))
    return dependency_order(ordered)


class MasterState(TypedDict, total=False):
    run_id: str
    next: str
    cursor: int  # ledger position this checkpoint has seen
    authorizations: dict[str, str]
    clarifications: dict[str, list[str]]
    recoveries: int
    candidate: str
    test_ref: str  # the parent-test result the delivery gate re-resolves
    failure: dict
    gate: dict
    decision_id: str


class MasterGraph:
    def __init__(self, services: Services, checkpointer):
        self.s = services
        self.spec_graph = SpecGraph(services)
        self.diagnostics = DiagnosticGraph(services)
        graph = StateGraph(MasterState)
        for name in NODES:
            graph.add_node(name, self._node(name))
            graph.add_conditional_edges(
                name, lambda state: state["next"], [*NODES, END]
            )
        graph.add_edge(START, "orchestrate")
        self.graph = graph.compile(checkpointer=checkpointer)

    def _node(self, name: str):
        method = getattr(self, f"_{name}")

        def node(state: MasterState) -> dict:
            run_id = UUID(state["run_id"])
            self.s.state(
                run_id
            ).pinned_config_ref()  # decision 4: refuse, record nothing
            try:
                update = method(run_id, state)
            except TransitionRejected as error:
                if name == "halt":
                    raise
                update = self._halted(str(error), Status.BLOCKED)
            self.s.crash(f"before_checkpoint:{name}")
            return {**update, "cursor": self.s.ledger.head(run_id)}

        return node

    def _project(self, run_id: UUID) -> UUID:
        run = self.s.state(run_id).run
        assert run is not None
        return run.project_id

    def _root(self, run_id: UUID) -> UUID:
        return self.s.state(run_id).run.root_spec_id

    def _reservation(self, run_id: UUID, spec_id: UUID) -> str | None:
        """The latest reservation that covers this scope: what authorizes a backward move."""
        found = [
            item
            for item in self.s.state(run_id).reservations.values()
            if item.reservation_id is not None and item.covers(spec_id)
        ]
        return str(found[-1].reservation_id) if found else None

    def _stage(self, run_id: UUID, state: MasterState, key: str, stage: Stage) -> None:
        """Move the root one authorized stage; the validator decides, never this graph."""
        root, recoveries = self._root(run_id), state.get("recoveries", 0)
        reservation = self._reservation(run_id, root)
        if reservation is None and recoveries:
            cause, authorization = Cause.RUNTIME_RECOVERY, f"recovery:{recoveries}"
        else:
            cause, authorization = Cause.DISPATCH, reservation
        self.s.move(
            run_id, root, key, stage=stage, cause=cause, authorization=authorization
        )

    # Assessment -----------------------------------------------------------

    def _orchestrate(self, run_id: UUID, state: MasterState) -> dict:
        intake = self.s.state(run_id).intake
        clarifications = tuple(
            state.get("clarifications", {}).get(str(intake.spec_id), ())
        )
        result = self.s.agent(
            run_id,
            intake.spec_id,
            Role.ORCHESTRATOR,
            orchestrator_input(intake),
            "assessment",
            clarifications=clarifications,
        )
        if result.error:
            return self._halted(
                f"assessment failed: {result.error.kind}", Status.BLOCKED
            )
        try:
            level = classify(result.output)
        except ClassificationError as error:
            self.s.record(
                run_id, "assessment.rejected", "assessment", {"reason": str(error)}
            )
            return self._halted(str(error), Status.BLOCKED)
        spec = SpecState(
            spec_id=intake.spec_id,
            spec_name=intake.spec_name,
            complexity=level,
            current_stage=Stage.ORCHESTRATE,
            status=Status.RUNNING,
            branch_name=f"navora/{intake.spec_id.hex[:8]}",
        )
        if str(spec.spec_id) not in self.s.state(run_id).specs:
            self.s.record(
                run_id,
                "spec.initialized",
                str(spec.spec_id),
                {"spec": spec},
                spec_id=spec.spec_id,
            )
        return {"next": "decompose" if level == Complexity.L3 else "execute"}

    # Specification execution ---------------------------------------------

    def _run_spec(self, run_id, spec_id, state) -> SpecOutcome:
        return self.spec_graph.run(
            run_id,
            spec_id,
            authorization=state.get("authorizations", {}).get(str(spec_id), "initial"),
            clarifications=tuple(state.get("clarifications", {}).get(str(spec_id), ())),
        )

    def _stopped(self, spec_id: UUID, outcome: SpecOutcome, resume: str) -> dict:
        """Route an unvalidated specification outcome. An unknown outcome is never retried."""
        if outcome.kind not in {"needs_input", "exhausted"}:
            return {
                **self._halted(
                    outcome.reason or f"unknown outcome: {outcome.kind}", Status.PAUSED
                ),
                "gate": {"spec_id": str(spec_id)},
            }
        return {
            "next": "human",
            "gate": {
                "kind": "input" if outcome.kind == "needs_input" else "retry",
                "spec_id": str(spec_id),
                "round_key": outcome.round_key,
                "scopes": [str(spec_id)],
                "resume": resume,
                "reason": outcome.reason,
            },
        }

    def _execute(self, run_id: UUID, state: MasterState) -> dict:
        root = self._root(run_id)
        outcome = self._run_spec(run_id, root, state)
        if outcome.kind != "validated":
            return self._stopped(root, outcome, "execute")
        return {
            "next": "deliver",
            "candidate": self.s.state(run_id)
            .attempts[str(outcome.attempt_id)]
            .commit_sha,
        }

    def _decompose(self, run_id: UUID, state: MasterState) -> dict:
        run = self.s.state(run_id)
        root, intake = run.run.root_spec_id, run.intake
        clarifications = tuple(state.get("clarifications", {}).get(str(root), ()))
        constraints = (*intake.requirement_texts, *intake.constraint_texts)
        # An older ledger may hold a root that reached DECOMPOSE without these stages.
        early = run.spec(root).current_stage in {
            Stage.ORCHESTRATE,
            Stage.RESEARCH,
            Stage.PLAN,
        }
        if early:
            self._stage(run_id, state, "parent:research", Stage.RESEARCH)
        research = self.s.agent(
            run_id,
            root,
            Role.RESEARCHER,
            ResearcherInput(
                research_queries=(intake.objective,),
                constraints=constraints,
            ),
            "parent:research",
            clarifications=clarifications,
        )
        if research.error:
            return self._parent_failure(root, research, "research")
        if early:
            self._stage(run_id, state, "parent:plan", Stage.PLAN)
        assert intake is not None and isinstance(research.output, ResearcherOutput)
        asked = PlannerInput(
            objective=intake.objective,
            research_findings=research.output.findings,
            constraints=(*constraints, "Decompose into L1/L2 child specifications"),
        )
        plan = self.s.agent(
            run_id,
            root,
            Role.PLANNER,
            asked,
            "parent:plan",
            clarifications=clarifications,
        )
        if plan.error:
            return self._parent_failure(root, plan, "planning")
        try:
            children = self._plan(root, intake, plan.output)
        except PlanError as error:
            # One correction round, then fail closed: Python never repairs a plan itself.
            plan = self.s.agent(
                run_id,
                root,
                Role.PLANNER,
                asked.model_copy(
                    update={
                        "constraints": (
                            *asked.constraints,
                            f"The previous plan was rejected: {error}",
                        )
                    }
                ),
                "parent:plan:correction",
                clarifications=clarifications,
            )
            if plan.error:
                return self._parent_failure(root, plan, "planning")
            try:
                children = self._plan(root, intake, plan.output)
            except PlanError as error:
                return self._halted(f"invalid decomposition: {error}", Status.BLOCKED)
        self._stage(run_id, state, "decompose", Stage.DECOMPOSE)
        for child in children:
            self._initialize_child(run_id, child)
        return {"next": "children"}

    @staticmethod
    def _plan(root: UUID, intake, output) -> tuple[ChildSpec, ...]:
        """O-07: the plan must give every child criteria and cover every requirement and criterion."""
        keys = lambda items: tuple(i.key for i in items if hasattr(i, "key"))
        return normalize_plan(
            output,
            spec_id=root,
            complexity=Complexity.L3,
            requirement_keys=keys(intake.requirements),
            criterion_keys=keys(getattr(intake, "acceptance_criteria", ())),
        ).children

    def _parent_failure(self, root: UUID, result, activity: str) -> dict:
        outcome = route(result.error)
        if outcome != Route.CLARIFY:
            blocked = outcome in {Route.BLOCK, Route.DENY}
            return self._halted(
                f"{activity} failed: {result.error.kind}",
                Status.BLOCKED if blocked else Status.PAUSED,
            )
        return self._stopped(
            root,
            SpecOutcome(
                kind="needs_input",
                round_key=str(result.identity.execution_id),
                reason=result.error.message,
            ),
            "decompose",
        )

    def _operation_failed(
        self,
        run_id: UUID,
        error: ExecutionError,
        activity: str,
        node: str,
        state: MasterState,
        *,
        integration: bool = False,
        failure: dict | None = None,
        attempt: IntegrationAttemptState | None = None,
    ) -> dict:
        """Route one failed operation by its category (O-15); no category has a silent default."""
        where = route(error, integration=integration)
        recoveries = state.get("recoveries", 0)
        if where == Route.DIAGNOSE and failure:
            # A validation failure on integration is attributed before anyone pays.
            return self._integration_failed(run_id, **failure)
        if (
            where == Route.RUNTIME_RETRY
            and recoveries < self.s.policy.factory.retries.runtime
        ):
            return {"next": node, "recoveries": recoveries + 1}  # bounded recovery
        if where == Route.CLARIFY:
            return self._stopped(
                self._root(run_id),
                SpecOutcome(
                    kind="needs_input",
                    round_key=str(error.operation_id or error.code),
                    reason=error.message,
                ),
                node,
            )
        if where == Route.SPEC_REWORK and "candidate" in state and node == "deliver":
            return {
                "next": "rework",
                "failure": {"stage": "delivery", "candidate": state["candidate"]},
            }
        denied = where in {Route.BLOCK, Route.DENY}
        if denied and attempt and attempt.status not in TERMINAL:
            self.s.finish_integration(run_id, attempt, Status.CANCELLED)
        label = "reconciliation required: " if where == Route.RECONCILE else ""
        return self._halted(
            f"{label}{activity} failed: {error.kind}",
            Status.BLOCKED if denied else Status.PAUSED,
            error,
        )

    def _initialize_child(self, run_id: UUID, child: ChildSpec) -> None:
        if str(child.spec_id) in self.s.state(run_id).specs:
            return
        spec = SpecState(
            spec_id=child.spec_id,
            parent_spec_id=child.parent_spec_id,
            spec_name=child.spec_name,
            complexity=child.complexity_level,
            current_stage=Stage.ORCHESTRATE,
            status=Status.PENDING,
            branch_name=f"navora/{child.parent_spec_id.hex[:8]}/{child.spec_id.hex[:8]}",
        )
        self.s.record(
            run_id,
            "spec.initialized",
            str(spec.spec_id),
            {"spec": spec, "child": child},
            spec_id=spec.spec_id,
        )

    def _ordered_children(self, run_id: UUID) -> tuple[ChildSpec, ...]:
        run = self.s.state(run_id)
        parent = run.spec(run.run.root_spec_id)
        return integration_order(
            run.child_specs[str(item)] for item in parent.child_spec_ids
        )

    def _children(self, run_id: UUID, state: MasterState) -> dict:
        """Sequential in Phase 02. A failed child contains only its dependents."""
        stopped = None
        for child in self._ordered_children(run_id):
            run = self.s.state(run_id)
            if run.ready(child.spec_id):
                continue
            if not all(run.ready(item) for item in child.dependency_ids):
                if run.spec(child.spec_id).status == Status.PENDING:
                    self.s.move(
                        run_id,
                        child.spec_id,
                        "blocked",
                        status=Status.BLOCKED,
                        cause=Cause.DEPENDENCY,
                    )
                continue
            outcome = self._run_spec(run_id, child.spec_id, state)
            if outcome.kind != "validated":
                finished = (
                    self.s.state(run_id).spec(child.spec_id).status == Status.COMPLETED
                )
                if outcome.kind != "needs_input" and not finished:
                    self.s.move(
                        run_id,
                        child.spec_id,
                        f"stopped:{outcome.attempt_id}",
                        status=Status.PAUSED,
                        cause=Cause.INTERVENTION,
                    )
                stopped = stopped or (child.spec_id, outcome)
        if stopped:
            return self._stopped(*stopped, "children")
        return {"next": "integrate"}

    # Integration ----------------------------------------------------------

    def _pinned_base(self, run_id: UUID) -> str:
        """The commit children are integrated onto: the latest parent rework, else `main`.

        Integration attempts are a separate lineage, so they can never be mistaken for it.
        """
        attempts = [
            item
            for item in self.s.state(run_id).attempts_for(self._root(run_id))
            if item.commit_sha
        ]
        return attempts[-1].commit_sha if attempts else "main"

    def _attempt(
        self, run_id: UUID, base: str, ordered: tuple, keep: int
    ) -> IntegrationAttemptState:
        """The integration attempt for this base: the open one, or a new sequence after a finished one."""
        run, root = self.s.state(run_id), self._root(run_id)
        if keep == len(ordered):  # nothing left to merge: the last checkpoint's attempt
            return run.integration_attempts[str(run.integrations[-1].attempt_id)]
        open_ = run.current_integration(root)
        if open_ and open_.status not in TERMINAL and open_.base_commit != base:
            self.s.finish_integration(run_id, open_, Status.CANCELLED)
        return self.s.start_integration(run_id, root, base)

    def _integrate(self, run_id: UUID, state: MasterState) -> dict:
        root = self._root(run_id)
        ordered = self._ordered_children(run_id)
        run = self.s.state(run_id)
        if not all(run.ready(child.spec_id) for child in ordered):
            return {"next": "children"}
        base = self._pinned_base(run_id)
        current = tuple(
            ChildCommit(
                spec_id=child.spec_id,
                attempt_id=run.readiness[str(child.spec_id)].attempt_id,
                commit_sha=run.attempts[
                    str(run.readiness[str(child.spec_id)].attempt_id)
                ].commit_sha,
            )
            for child in ordered
        )
        keep = 0
        for index, checkpoint in enumerate(run.integrations):
            if (
                checkpoint.attempt_id is None  # recorded before integration attempts
                or checkpoint.base_commit != base
                or checkpoint.children != current[: index + 1]
            ):
                break
            keep = index + 1
        # Incompatible checkpoints are dropped as a recorded fact before anything re-runs.
        self.s.invalidate_integration(
            run_id,
            root,
            keep,
            "Checkpoint no longer matches the base, order or ready child versions",
        )
        run = self.s.state(run_id)
        head = run.integrations[keep - 1].integrated_commit if keep else base
        recoveries = state.get("recoveries", 0)
        latest = run.current_integration(root)
        if keep < len(ordered) and latest and latest.status == Status.FAILED:
            # Replay of a step that already failed: report it again, never as a new attempt.
            first = f"{latest.sequence}:{head}:{current[keep].commit_sha}:{recoveries}"
            if self.s.ledger.find(run_id, "integration.failed", f"integration:{first}"):
                return {
                    "next": "diagnose",
                    "failure": {"stage": "integration", "key": first},
                }
        attempt = self._attempt(run_id, base, ordered, keep)
        self._stage(run_id, state, f"integrate:{head}:{recoveries}", Stage.INTEGRATE)
        for index in range(keep, len(ordered)):
            child, position = ordered[index], current[index]
            key = f"{attempt.sequence}:{head}:{position.commit_sha}:{recoveries}"
            self.s.record(
                run_id,
                "integration.started",
                key,
                {"child": child.spec_id},
                spec_id=root,
            )
            merge = self.s.operation(
                run_id,
                root,
                "merge_child",
                key,
                {
                    "base_commit": head,
                    "child_commit": position.commit_sha,
                    "child_spec_id": str(child.spec_id),
                },
            )
            failure = {
                "attempt": attempt,
                "stage": "integration",
                "key": key,
                "children": current[: index + 1],
            }
            if merge.error:
                return self._operation_failed(
                    run_id,
                    merge.error,
                    "integration merge",
                    "integrate",
                    state,
                    integration=True,
                    failure={
                        **failure,
                        "candidate": head,
                        "refs": merge.error.evidence_refs,
                        "message": merge.error.message,
                    },
                    attempt=attempt,
                )
            if not merge.output["merged"]:
                return self._integration_failed(
                    run_id,
                    **failure,
                    candidate=head,
                    refs=(merge.result_ref,),
                    message="Merge conflict",
                )
            assert merge.output is not None
            head = str(merge.output["integrated_commit"])
            tests = self.s.operation(
                run_id,
                root,
                "run_tests",
                key,
                {
                    "suite": "integration",
                    "subject": child.spec_name,
                    "commit_sha": head,
                    "attempt_id": str(attempt.attempt_id),
                },
            )
            if tests.error:
                return self._operation_failed(
                    run_id,
                    tests.error,
                    "integration tests",
                    "integrate",
                    state,
                    integration=True,
                    failure={
                        **failure,
                        "candidate": head,
                        "refs": (merge.result_ref,),
                        "message": tests.error.message,
                    },
                    attempt=attempt,
                )
            passed = self._passed(run_id, tests)
            if passed is None:
                return self._unverifiable(run_id, "integration tests", attempt)
            if not passed:
                return self._integration_failed(
                    run_id,
                    **failure,
                    candidate=head,
                    refs=(tests.result_ref,),
                    message="Interface tests did not pass",
                )
            checkpoint = IntegrationCheckpoint(
                parent_spec_id=root,
                attempt_id=attempt.attempt_id,
                base_commit=base,
                children=current[: index + 1],
                integrated_commit=head,
                evidence_refs=(merge.result_ref, tests.result_ref),
                # Each checkpoint extends the one before it, named by its integrated commit.
                predecessor_ref=(
                    self.s.state(run_id).integrations[-1].integrated_commit
                    if index
                    else None
                ),
            )
            self.s.record(
                run_id,
                "integration.checkpointed",
                f"{key}:{head}",
                {"checkpoint": checkpoint},
                spec_id=root,
            )
        if attempt.status not in TERMINAL:
            self.s.finish_integration(run_id, attempt, Status.COMPLETED, head)
        return {"next": "parent_tests", "candidate": head}

    @property
    def _predates_test_policy(self) -> bool:
        """A run pinned before `factory.tests` existed keeps its pinned rules (decision 4 only closes unpinned runs)."""
        return self.s.policy.factory.tests is None

    def _passed(self, run_id: UUID, result) -> bool | None:
        """The suite verdict from the runner's recorded report under the pinned policy (O-09).

        `None` means the evidence cannot be verified, which fails closed.
        """
        if self._predates_test_policy:
            return bool(result.output["passed"])
        try:
            evidence = LedgerEvidenceIndex(self.s.ledger, run_id).test_evidence(
                str(result.result_ref), self.s.policy
            )
        except EvidenceError:
            return None
        return evidence.passed

    def _unverifiable(self, run_id: UUID, activity: str, attempt=None) -> dict:
        error = ExecutionError(
            code="evidence_unverifiable",
            message=f"{activity} left no evidence the runner and the pinned policy can verify",
            kind=ErrorCategory.AUTHORIZATION_DENIED,
        )
        return self._operation_failed(
            run_id, error, activity, "halt", {}, attempt=attempt
        )

    def _integration_failed(
        self,
        run_id: UUID,
        attempt: IntegrationAttemptState,
        stage: str,
        candidate: str,
        key: str,
        children: tuple,
        refs: tuple,
        message: str,
    ) -> dict:
        """Record the exact failed candidate, then diagnose it before anyone pays for rework."""
        if attempt.status not in TERMINAL:
            self.s.finish_integration(run_id, attempt, Status.FAILED)
        self.s.record(
            run_id,
            "integration.failed",
            f"{stage}:{key}",
            {
                "stage": stage,
                "candidate": candidate,
                "attempt_id": attempt.attempt_id,
                "base_commit": attempt.base_commit,
                "child_commits": list(children),
                "evidence_refs": [item for item in refs if item],
                "message": message,
            },
            spec_id=self._root(run_id),
        )
        return {"next": "diagnose", "failure": {"stage": stage, "key": key}}

    def _parent_tests(self, run_id: UUID, state: MasterState) -> dict:
        root, candidate = self._root(run_id), state["candidate"]
        recoveries = state.get("recoveries", 0)
        attempt = self.s.state(run_id).current_integration(root)
        if attempt is None or attempt.integrated_commit != candidate:
            return self._unverifiable(run_id, "parent tests")
        self._stage(run_id, state, f"parent_tests:{candidate}:{recoveries}", Stage.TEST)
        key = f"{attempt.sequence}:{candidate}:{recoveries}"
        report = self.s.operation(
            run_id,
            root,
            "run_tests",
            key,
            {
                "suite": "parent",
                "subject": "parent",
                "commit_sha": candidate,
                "attempt_id": str(attempt.attempt_id),
            },
        )
        failure = {
            "attempt": attempt,
            "stage": "parent_tests",
            "candidate": candidate,
            "key": key,
            "children": self.s.state(run_id).integrations[-1].children,
        }
        if report.error:
            return self._operation_failed(
                run_id,
                report.error,
                "parent tests",
                "parent_tests",
                state,
                integration=True,
                failure={
                    **failure,
                    "refs": report.error.evidence_refs,
                    "message": report.error.message,
                },
            )
        passed = self._passed(run_id, report)
        if passed is None:
            return self._unverifiable(run_id, "parent tests")
        if not passed:
            return self._integration_failed(
                run_id,
                **failure,
                refs=(report.result_ref,),
                message="Parent tests did not pass",
            )
        return {"next": "deliver", "test_ref": report.result_ref}

    def _request(self, run_id: UUID, recorded, key: str) -> DiagnosticRequest:
        """The diagnostic request is built only from the recorded failure and pinned facts."""
        run, data = self.s.state(run_id), recorded.data
        children = tuple(
            ChildCommit.model_validate(item) for item in data["child_commits"]
        )
        dependencies = dict.fromkeys(
            ref
            for item in children
            for ref in run.readiness[str(item.spec_id)].evidence_refs
        )
        stage = {
            "integration": Stage.INTEGRATE,
            "parent_tests": Stage.TEST,
            "delivery": Stage.DELIVER_PR,
        }[data["stage"]]
        return DiagnosticRequest(
            diagnosis_id=derive(run_id, "diagnosis", key),
            parent=AttemptIdentity(
                project_id=self._project(run_id),
                run_id=run_id,
                spec_id=self._root(run_id),
                parent_spec_id=None,
                attempt_id=data["attempt_id"],
            ),
            failure_stage=data["stage"],
            error=ExecutionError(
                code=f"{data['stage']}_failed",
                message=data["message"],
                kind=ErrorCategory.VALIDATION_FAILURE,
                stage=stage,
                evidence_refs=tuple(data["evidence_refs"]),
            ),
            candidate_commit=data["candidate"],
            base_commit=data["base_commit"],
            child_commits=children,
            dependency_refs=tuple(dependencies),
            evidence_refs=tuple(data["evidence_refs"]) or tuple(dependencies),
            config_ref=run.pinned_config_ref(),
        )

    @staticmethod
    def _answers(
        request: DiagnosticRequest, report: DiagnosticResult, children: frozenset
    ) -> bool:
        """The result must be about the recorded failure, not any other investigation."""
        parent = request.parent
        return (
            report.diagnosis_id,
            report.project_id,
            report.run_id,
            report.parent_spec_id,
            report.parent_attempt_id,
            report.failure_stage,
        ) == (
            request.diagnosis_id,
            parent.project_id,
            parent.run_id,
            parent.spec_id,
            parent.attempt_id,
            request.failure_stage,
        ) and {
            *report.affected_spec_ids,
            *report.unaffected_spec_ids,
        } <= children

    def _diagnose(self, run_id: UUID, state: MasterState) -> dict:
        root, failure = self._root(run_id), state["failure"]
        recoveries = state.get("recoveries", 0)
        recorded = self.s.ledger.find(
            run_id, "integration.failed", f"{failure['stage']}:{failure['key']}"
        )
        if recorded is None:
            return self._halted("no recorded failure to diagnose", Status.BLOCKED)
        key = f"{failure['stage']}:{recorded.data['candidate']}:{recoveries}"
        request = self._request(run_id, recorded, key)
        report = self.diagnostics.run(
            run_id,
            root,
            failure_stage=request.failure_stage,
            commit_sha=request.candidate_commit,
            key=key,
            request=request,
            index=LedgerEvidenceIndex(self.s.ledger, run_id),
        )
        known = frozenset(self.s.state(run_id).spec(root).child_spec_ids)
        if not self._answers(request, report, known):
            return self._halted(
                "the diagnosis does not answer the recorded failure", Status.BLOCKED
            )
        if report.origin == FailureOrigin.INFRASTRUCTURE:
            # Runtime recovery spends no specification retry, but stays bounded.
            if recoveries >= self.s.policy.factory.retries.runtime:
                return self._halted(
                    "infrastructure recovery is exhausted", Status.PAUSED
                )
            return {"next": "integrate", "recoveries": recoveries + 1}
        if report.origin == FailureOrigin.UNKNOWN:
            return {
                "next": "human",
                "gate": {
                    "kind": "attribution",
                    "spec_id": str(root),
                    "round_key": f"integration:{report.diagnosis_id}",
                    "scopes": [str(root)],
                    "resume": "integrate",
                    "reason": report.root_cause,
                },
            }
        affected = [str(item) for item in report.affected_spec_ids]
        gate = {
            "kind": "retry",
            "spec_id": str(root),
            "round_key": f"integration:{report.diagnosis_id}",
            "scopes": [str(root), *affected],
            "reason": report.root_cause,
            "resume": "children" if affected else "parent_rework",
        }
        return self._reserve(run_id, state, gate)

    def _reserve(self, run_id: UUID, state: MasterState, gate: dict) -> dict:
        """Charge every required scope at once, then route the authorized rework."""
        key = gate["round_key"]
        scopes = tuple(UUID(item) for item in gate["scopes"])
        root = self._root(run_id)
        affected = [item for item in scopes if item != root]
        # A proven defect revokes readiness whether or not a retry can be paid for.
        for spec_id in affected:
            self.s.record(
                run_id,
                "readiness.invalidated",
                f"{key}:{spec_id}",
                {"reason": gate["reason"]},
                spec_id=spec_id,
            )
        if self.s.retries.reserve(run_id, key, scopes) is None:
            pending = [
                item
                for item in self.s.retries.exhausted(run_id, key)
                if not self._open_grant(run_id, item)
            ]
            return {"next": "human", "gate": {**gate, "spec_id": str(pending[0])}}
        authorizations = dict(state.get("authorizations", {}))
        for spec_id in affected:
            authorizations[str(spec_id)] = key
        if affected:
            return {"next": "children", "authorizations": authorizations}
        authorizations[str(root)] = key
        parent = self.s.state(run_id).spec(root).complexity == Complexity.L3
        return {
            "next": "parent_rework" if parent else "execute",
            "authorizations": authorizations,
        }

    def _open_grant(self, run_id: UUID, spec_id: UUID) -> bool:
        return any(
            grant.spec_id == spec_id and grant.used < grant.granted
            for grant in self.s.state(run_id).grants.values()
        )

    def _parent_rework(self, run_id: UUID, state: MasterState) -> dict:
        root = self._root(run_id)
        outcome = self._run_spec(run_id, root, state)
        if outcome.kind != "validated":
            return self._stopped(root, outcome, "parent_rework")
        return {"next": "integrate"}

    # Delivery -------------------------------------------------------------

    @staticmethod
    def _turn(state: MasterState) -> str:
        return f"{state['candidate']}:{state.get('recoveries', 0)}"

    def _eligibility(self, run_id: UUID, state: MasterState) -> ExecutionError | None:
        """O-12: eligibility for delivery, never authorization. Every input is re-resolved.

        An L3 parent is made ready here, by `validate_readiness` over the parent-suite
        runner evidence; it is a gate result, not a ledger record.
        """
        root, candidate = self._root(run_id), state["candidate"]
        run = self.s.state(run_id)
        spec, policy = run.spec(root), self.s.policy
        if self._predates_test_policy:
            return None  # there is no pinned test policy to verify against
        try:
            config_ref = run.pinned_config_ref()
            index = LedgerEvidenceIndex(self.s.ledger, run_id)
            children, readiness = (), None
            checkpoint = predecessor = None
            if spec.complexity == Complexity.L3:
                attempt = run.current_integration(root)
                if attempt is None or attempt.integrated_commit != candidate:
                    raise EvidenceError(
                        "No completed integration produced this candidate"
                    )
                test = index.test_evidence(state["test_ref"], policy)
                found = [
                    item
                    for item in run.integrations
                    if item.attempt_id == attempt.attempt_id
                    and item.integrated_commit == candidate
                ]
                checkpoint = found[-1] if found else None
                position = run.integrations.index(checkpoint) if checkpoint else 0
                predecessor = run.integrations[position - 1] if position else None
                children = self._ordered_children(run_id)
                # shortcut: the integration attempt stands in for the parent's attempt record.
                finished = SpecAttemptState(
                    attempt_id=attempt.attempt_id,
                    spec_id=root,
                    number=1,
                    trigger=Trigger.INITIAL,
                    status=Status.COMPLETED,
                    started_at=attempt.started_at,
                    finished_at=attempt.finished_at,
                    commit_sha=candidate,
                    evidence_refs=(state["test_ref"],),
                )
                identity = AttemptIdentity(
                    project_id=self._project(run_id),
                    run_id=run_id,
                    spec_id=root,
                    parent_spec_id=None,
                    attempt_id=attempt.attempt_id,
                )
                readiness = validate_readiness(
                    identity=identity,
                    spec=spec,
                    attempt=finished,
                    test=test,
                    config_ref=config_ref,
                    workspace_ref=str(self.s.workspaces / str(root)),
                    index=index,
                    validated_at=attempt.finished_at or attempt.started_at,
                )
                review = None
            else:
                readiness = run.readiness.get(str(root))
                if readiness is None or readiness.commit_sha != candidate:
                    raise EvidenceError("The candidate is not the ready commit")
                assert readiness.attempt_id is not None  # a ready record has one
                identity = AttemptIdentity(
                    project_id=self._project(run_id),
                    run_id=run_id,
                    spec_id=root,
                    parent_spec_id=None,
                    attempt_id=readiness.attempt_id,
                )
                kinds = {ref: index.resolve(ref) for ref in readiness.evidence_refs}
                pick = lambda kind: [
                    ref for ref, item in kinds.items() if item and item.kind == kind
                ]
                reviews, tests = pick(EvidenceKind.REVIEW), pick(EvidenceKind.TEST)
                if not reviews or not tests:
                    raise EvidenceError("Delivery needs review and test evidence")
                review = index.review_evidence(reviews[-1])
                test = index.test_evidence(tests[-1], policy)
            check_delivery(
                identity=identity,
                spec=spec,
                readiness=readiness,
                test=test,
                config_ref=config_ref,
                index=index,
                review=review,
                checkpoint=checkpoint,
                predecessor=predecessor,
                children=tuple(children),
                child_readiness={
                    item.spec_id: run.readiness[str(item.spec_id)] for item in children
                },
            )
        except (EvidenceError, KeyError, ValueError) as error:
            return ExecutionError(
                code="delivery_ineligible",
                message=f"Not eligible for delivery: {error}",
                kind=ErrorCategory.AUTHORIZATION_DENIED,
                stage=Stage.DELIVER_PR,
            )
        return None

    def _deliver(self, run_id: UUID, state: MasterState) -> dict:
        root, candidate = self._root(run_id), state["candidate"]
        turn = self._turn(state)
        if error := self._eligibility(run_id, state):
            return self._operation_failed(
                run_id, error, "delivery eligibility", "deliver", state
            )
        self._stage(run_id, state, f"deliver:{turn}", Stage.DELIVER_PR)
        push = self.s.operation(
            run_id, root, "push_branch", turn, {"commit_sha": candidate}
        )
        if push.error:
            return self._operation_failed(run_id, push.error, "push", "deliver", state)
        pr = self.s.operation(
            run_id, root, "create_pull_request", turn, {"commit_sha": candidate}
        )
        if pr.error:
            return self._operation_failed(
                run_id, pr.error, "pull request", "deliver", state
            )
        self.s.record(
            run_id,
            "delivery.updated",
            f"pr:{turn}",
            {
                "pr_url": pr.output["pr_url"],
                "commit_sha": candidate,
                "checks_passed": None,
            },
            spec_id=root,
        )
        return {"next": "checks"}

    def _checks(self, run_id: UUID, state: MasterState) -> dict:
        root, candidate, turn = (
            self._root(run_id),
            state["candidate"],
            self._turn(state),
        )
        passed = True
        for name, stage in (
            ("greptile_review", Stage.GREPTILE_REVIEW),
            ("run_ci_checks", Stage.CI_CONFLICT_CHECK),
        ):
            self._stage(run_id, state, f"{name}:{turn}", stage)
            result = self.s.operation(
                run_id, root, name, turn, {"commit_sha": candidate}
            )
            if result.error:
                return self._operation_failed(
                    run_id, result.error, f"required check {name}", "deliver", state
                )
            passed &= result.output["passed"]
        self.s.record(
            run_id,
            "delivery.updated",
            f"checks:{turn}",
            {"checks_passed": passed},
            spec_id=root,
        )
        if not passed:
            return {
                "next": "rework",
                "failure": {"stage": "delivery", "candidate": candidate},
            }
        return {"next": "approval"}

    def _await(self, run_id: UUID, spec_id: UUID, key: str, **request):
        """Return the recorded decision, or pause. The resume value itself is never trusted."""
        decision = self.s.gate.request(run_id, spec_id, key, **request)
        waiting = (
            Status.WAITING
            if request["decision_type"] == DecisionType.APPROVAL
            else Status.PAUSED
        )
        if decision.status == DecisionStatus.PENDING:
            self.s.run_status(
                run_id,
                waiting,
                f"wait:{decision.decision_id}",
                request["reason"],
                cause=Cause.DECISION_REQUESTED,
            )
            interrupt(
                {
                    "decision_id": str(decision.decision_id),
                    "spec_id": str(spec_id),
                    "type": decision.decision_type.value,
                    "reason": decision.reason,
                }
            )
            return None
        self.s.run_status(
            run_id,
            Status.RUNNING,
            f"answered:{decision.decision_id}",
            cause=Cause.DECISION_RESOLVED,
        )
        return self.s.gate.consume(run_id, decision.decision_id)

    def _approval(self, run_id: UUID, state: MasterState) -> dict:
        root, candidate = self._root(run_id), state["candidate"]
        turn = self._turn(state)
        self._stage(run_id, state, f"approval:{turn}", Stage.HUMAN_APPROVAL)
        delivery = self.s.state(run_id).delivery
        merged = (
            delivery.merged_sha is not None
        )  # a renewal for an interrupted deployment
        decision = self._await(
            run_id,
            root,
            f"approval:{turn}",
            decision_type=DecisionType.APPROVAL,
            action="merge",
            reason=f"Approve {'deployment' if merged else 'merge'} of {candidate}",
            pr_url=delivery.pr_url,
            commit_sha=candidate,
        )
        if decision is None:
            return {"next": "approval"}  # still unanswered: pause again
        self.s.move(
            run_id,
            root,
            f"decided:{decision.decision_id}",
            status=Status.RUNNING,
            cause=Cause.DECISION_RESOLVED,
        )
        if decision.selected_action != Action.APPROVE:
            if merged:
                return self._halted(
                    "deployment of the merged change was not authorized", Status.PAUSED
                )
            return {
                "next": "rework",
                "failure": {"stage": "delivery", "candidate": candidate},
            }
        return {
            "next": "deploy" if merged else "merge",
            "decision_id": str(decision.decision_id),
        }

    def _merge(self, run_id: UUID, state: MasterState) -> dict:
        root, candidate = self._root(run_id), state["candidate"]
        approval = UUID(state["decision_id"])
        self._stage(run_id, state, f"merge:{candidate}:{approval}", Stage.MERGE)
        if self.s.state(run_id).delivery.merged_sha is None:
            recheck = self.s.operation(
                run_id,
                root,
                "run_ci_checks",
                f"revalidate:{approval}",
                {"commit_sha": candidate},
            )
            if recheck.error:
                return self._operation_failed(
                    run_id,
                    recheck.error,
                    "required checks before merge",
                    "merge",
                    state,
                )
            if not recheck.output["passed"]:
                self.s.record(
                    run_id,
                    "delivery.updated",
                    f"recheck:{approval}",
                    {"checks_passed": False},
                    spec_id=root,
                )
                return {
                    "next": "rework",
                    "failure": {"stage": "delivery", "candidate": candidate},
                }
        merge = self.s.operation(
            run_id,
            root,
            "merge_pull_request",
            str(approval),
            {"pr_url": self.s.state(run_id).delivery.pr_url, "commit_sha": candidate},
            approval_id=approval,
            commit_sha=candidate,
        )
        if merge.error:
            if merge.error.code == "approval_expired":
                self._renew(run_id, root, approval)
                return {"next": "approval"}
            return self._operation_failed(run_id, merge.error, "merge", "merge", state)
        if not merge.output["merged"]:
            return {
                "next": "rework",
                "failure": {"stage": "delivery", "candidate": candidate},
            }
        self.s.record(
            run_id,
            "delivery.updated",
            f"merged:{candidate}",
            {"merged_sha": merge.output["merged_sha"]},
            spec_id=root,
        )
        return {"next": "deploy"}

    def _renew(self, run_id: UUID, root: UUID, approval: UUID) -> None:
        """D10: an expired approval asks again. The backward step names the approval it renews."""
        self.s.move(
            run_id,
            root,
            f"renew:{approval}",
            stage=Stage.HUMAN_APPROVAL,
            cause=Cause.APPROVAL_RENEWAL,
            authorization=str(approval),
        )

    def _deploy(self, run_id: UUID, state: MasterState) -> dict:
        root, candidate = self._root(run_id), state["candidate"]
        approval = UUID(state["decision_id"])
        renewed = self.s.state(run_id).spec(root).current_stage == Stage.HUMAN_APPROVAL
        self.s.move(
            run_id,
            root,
            f"deploy:{candidate}:{approval}",
            stage=Stage.DEPLOY,
            cause=Cause.APPROVAL_RENEWAL if renewed else Cause.DISPATCH,
            authorization=str(approval) if renewed else None,
        )
        deploy = self.s.operation(
            run_id,
            root,
            "deploy",
            str(approval),
            {"merged_sha": self.s.state(run_id).delivery.merged_sha},
            approval_id=approval,
            commit_sha=candidate,
        )
        if deploy.error and deploy.error.code == "approval_expired":
            self._renew(run_id, root, approval)
            return {"next": "approval"}
        if deploy.error or not deploy.output["deployed"]:
            # Immediate escalation: never a retry, never an automatic production repair.
            self.s.record(
                run_id,
                "error.detected",
                f"deploy:{candidate}",
                {"category": "deployment_failure"},
                spec_id=root,
            )
            return self._halted("deployment failure requires a human", Status.PAUSED)
        self.s.record(
            run_id,
            "delivery.updated",
            f"deployed:{candidate}",
            {"deployed": True},
            spec_id=root,
        )
        self.s.move(
            run_id,
            root,
            f"done:{candidate}",
            stage=Stage.DONE,
            status=Status.COMPLETED,
            cause=Cause.GATE_PASSED,
            evidence=(str(deploy.result_ref),),
        )
        self.s.notifier(
            run_id=run_id,
            spec_id=root,
            kind="run.completed",
            dedup_key="completed",
            message="Execution completed",
        )
        self.s.run_status(
            run_id,
            Status.COMPLETED,
            "completed",
            cause=Cause.GATE_PASSED,
            evidence=(str(deploy.result_ref),),
        )
        return {"next": END}

    def _rework(self, run_id: UUID, state: MasterState) -> dict:
        """Delivery gates share the specification budget; L3 must attribute before charging."""
        root = self._root(run_id)
        if self.s.state(run_id).spec(root).complexity == Complexity.L3:
            attempt = self.s.state(run_id).current_integration(root)
            assert attempt is not None  # an L3 delivery follows an integration
            checkpoint = self.s.state(run_id).integrations[-1]
            return self._integration_failed(
                run_id,
                attempt,
                "delivery",
                state["failure"]["candidate"],
                f"{state['failure']['candidate']}:{state.get('recoveries', 0)}",
                checkpoint.children,
                (state["test_ref"],),
                "A delivery gate failed",
            )
        attempt = self.s.state(run_id).attempts_for(root)[-1]
        # The rejected candidate is no longer ready, whether or not a retry can be paid for.
        self.s.record(
            run_id,
            "readiness.invalidated",
            rework_key(attempt.attempt_id),
            {"reason": "A delivery gate failed"},
            spec_id=root,
        )
        return self._reserve(
            run_id,
            state,
            {
                "kind": "retry",
                "spec_id": str(root),
                "round_key": rework_key(attempt.attempt_id),
                "scopes": [str(root)],
                "resume": "execute",
                "reason": "A delivery gate failed",
            },
        )

    # Human intervention ---------------------------------------------------

    def _human(self, run_id: UUID, state: MasterState) -> dict:
        gate = state["gate"]
        spec_id = UUID(gate["spec_id"])
        asking = gate["kind"] == "input"
        decision = self._await(
            run_id,
            spec_id,
            f"{gate['kind']}:{gate['round_key']}:{spec_id}",
            decision_type=DecisionType.INPUT if asking else DecisionType.INTERVENTION,
            action=gate["kind"],
            reason=gate["reason"],
        )
        if decision is None:
            return {"next": "human"}
        if asking:
            clarifications = dict(state.get("clarifications", {}))
            clarifications[str(spec_id)] = [
                *clarifications.get(str(spec_id), ()),
                decision.instructions,
            ]
            self.s.move(
                run_id,
                spec_id,
                f"clarified:{decision.decision_id}",
                status=Status.RUNNING,
                cause=Cause.DECISION_RESOLVED,
            )
            return {"next": gate["resume"], "clarifications": clarifications}
        if decision.selected_action == Action.CANCEL:
            return self._cancel(run_id, spec_id, str(decision.decision_id))
        if decision.selected_action == Action.REVISE_AND_REPLAN:
            return self._halted(
                "revised-specification re-entry has no approved policy", Status.PAUSED
            )
        self.s.retries.grant(run_id, decision.decision_id)
        if gate["kind"] == "attribution":
            # Nobody is attributed, so the human's instructions drive a parent rework.
            gate = {**gate, "kind": "retry", "resume": "parent_rework"}
        update = self._reserve(run_id, state, gate)
        if update["next"] != "human":
            if self.s.state(run_id).spec(spec_id).status == Status.PAUSED:
                self.s.move(
                    run_id,
                    spec_id,
                    f"granted:{decision.decision_id}",
                    status=Status.RETRYING,
                    cause=Cause.AUTHORIZED_RETRY,
                    authorization=self._reservation(run_id, spec_id),
                )
            if spec_id == self._root(run_id):
                self.s.move(
                    run_id,
                    spec_id,
                    f"resumed:{decision.decision_id}",
                    status=Status.RUNNING,
                    cause=Cause.AUTHORIZED_RETRY,
                )
        return update

    def _cancel(self, run_id: UUID, spec_id: UUID, key: str) -> dict:
        if (
            self.s.state(run_id).spec(spec_id).status != Status.COMPLETED
        ):  # finished history stays
            self.s.move(
                run_id,
                spec_id,
                f"cancel:{key}",
                status=Status.CANCELLED,
                cause=Cause.CANCELLATION,
            )
        if spec_id == self._root(run_id):
            self.s.run_status(
                run_id,
                Status.CANCELLED,
                f"cancel:{key}",
                "Cancelled by a human decision",
                cause=Cause.CANCELLATION,
            )
            return {"next": END}
        # How cancelling one child propagates is undecided, so the run stays paused.
        return self._halted(
            "a child was cancelled; parent propagation has no approved policy",
            Status.PAUSED,
        )

    def _halted(
        self, reason: str, status: Status, error: ExecutionError | None = None
    ) -> dict:
        typed = {"code": error.code, "category": str(error.kind)} if error else {}
        return {
            "next": "halt",
            "failure": {
                "stage": "halt",
                "reason": reason,
                "status": status.value,
                **typed,
            },
        }

    def _halt(self, run_id: UUID, state: MasterState) -> dict:
        failure = state["failure"]
        root = self._root(run_id)
        key = f"halt:{state.get('cursor', 0)}"
        self.s.record(
            run_id,
            "error.detected",
            key,
            {
                "reason": failure["reason"],
                **{
                    name: failure[name]
                    for name in ("code", "category")
                    if name in failure
                },
            },
            spec_id=root,
        )
        status = Status(failure["status"])
        cause = Cause.FAIL_CLOSED if status == Status.BLOCKED else Cause.INTERVENTION
        run = self.s.state(run_id)
        if str(root) in run.specs and run.spec(root).status in {
            Status.RUNNING,
            Status.WAITING,
            Status.RETRYING,
        }:
            try:
                self.s.move(run_id, root, key, status=status, cause=cause)
            except (
                TransitionRejected
            ):  # e.g. a retrying spec cannot be blocked: pause it
                self.s.move(
                    run_id,
                    root,
                    f"{key}:paused",
                    status=Status.PAUSED,
                    cause=Cause.INTERVENTION,
                )
        self.s.run_status(run_id, status, key, failure["reason"], cause=cause)
        self.s.notifier(
            run_id=run_id,
            spec_id=root,
            kind="run.halted",
            dedup_key=key,
            message=failure["reason"],
        )
        return {"next": END}
