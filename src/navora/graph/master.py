"""Master Graph: intake -> assessment -> execution -> integration -> delivery.

Graph state holds only routing keys and the ledger cursor; every fact lives in the
ledger. Interrupts happen here and nowhere else.
"""

from typing import TypedDict, cast
from uuid import UUID

from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from navora.contracts.agent import (
    FailureOrigin,
    OrchestratorOutput,
    PlannerInput,
    ResearcherInput,
    ResearcherOutput,
)
from navora.contracts.diagnosis import DiagnosticRequest
from navora.contracts.event_payloads import ClassificationFailed, SpecClassified
from navora.contracts.evidence import (
    EvidenceError,
    EvidenceKind,
    check_delivery,
    check_integration,
    validate_readiness,
)
from navora.contracts.execution import (
    ROUTES,
    ChildCommit,
    ClassificationError,
    DiagnosticResult,
    IntegrationAttemptState,
    IntegrationCheckpoint,
    Route,
    SpecAttemptState,
    ToolStatus,
    Trigger,
    classify,
    dependency_order,
    route,
)
from navora.contracts.identity import AttemptIdentity
from navora.contracts.intake import SpecIntake, orchestrator_input
from navora.contracts.lifecycle import Cause
from navora.contracts.model import MODEL_OUTCOME_UNVERIFIED
from navora.contracts.planning import NormalizedPlan, PlanError, normalize_plan
from navora.contracts.state import (
    TERMINAL,
    Action,
    ChildSpec,
    Complexity,
    DecisionStatus,
    DecisionType,
    ErrorCategory,
    ExecutionError,
    HumanDecisionState,
    Role,
    SpecState,
    Stage,
    Status,
)
from navora.graph.channels import MasterGraphState, validate_channels
from navora.graph.diagnostic import DiagnosisPaused, DiagnosticGraph, cite
from navora.graph.evidence_index import LedgerEvidenceIndex
from navora.graph.handoffs import FailureIntent, accept_spec_result
from navora.graph.recovery import unsettled
from navora.graph.services import Services, TransitionRejected
from navora.graph.spec import SpecGraph, SpecOutcome, current_versions, rework_key
from navora.identifiers import derive
from navora.ledger.store import IntegrityFailure

# Master nodes a human may resume after a technical pause, and where each re-enters.
RESUMABLE = {
    "deliver": "deliver",
    "checks": "checks",
    "merge": "approval",
    "deploy": "approval",
    "integrate": "integrate",
    "parent_tests": "parent_tests",
    "orchestrate": "orchestrate",
    "decompose": "decompose",
    "execute": "execute",
    "children": "children",
    "parent_rework": "parent_rework",
}
# Only a transient failure leaves an agent step open; a budget or interruption closed its attempt.
AGENT_STEPS = frozenset(
    {"orchestrate", "decompose", "execute", "children", "parent_rework"}
)

NODES = (
    "orchestrate",
    "execute",
    "decompose",
    "children",
    "integrate",
    "parent_tests",
    "diagnose",
    "parent_rework",
    "resume_spec",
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
    resumes: (
        int  # human resumes within `recoveries`: they spend no infrastructure budget
    )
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
        self.graph = graph.compile(
            checkpointer=checkpointer, interrupt_before=["resume_spec"]
        )

    def _node(self, name: str):
        method = getattr(self, f"_{name}")

        def node(state: MasterState) -> dict:
            run_id = UUID(state["run_id"])
            self.s.state(
                run_id
            ).pinned_config_ref()  # decision 4: refuse, record nothing
            try:
                invalid = name != "halt" and self._invalid(run_id)
                update = (
                    self._halted(invalid, Status.BLOCKED)
                    if invalid
                    else self._adapt(run_id, name, state) or method(run_id, state)
                )
                if update.get("next") == "halt":  # where a recovery would re-enter
                    update["failure"] = {"node": name, **update["failure"]}
            except TransitionRejected as error:
                if name == "halt":
                    raise
                update = self._halted(str(error), Status.BLOCKED)
            self.s.crash(f"before_checkpoint:{name}")
            return {**update, "cursor": self.s.ledger.head(run_id)}

        return node

    def _invalid(self, run_id: UUID) -> str | None:
        """MG10: every entry and re-entry sees a valid `MasterGraphState`, rebuilt from the ledger.

        A run accepted before typed intake has no such view; its records still replay.
        """
        run = self.s.state(run_id)
        if not isinstance(run.intake, SpecIntake):
            return None
        assert run.run is not None
        root = run.specs.get(str(run.run.root_spec_id))
        view: dict = {
            "intake": run.intake,
            "run": run.run,
            "config_ref": run.pinned_config_ref(),
        }
        if root is not None:
            known = (root.spec_id, *root.child_spec_ids)
            view |= {
                "root": root,
                "child_specs": tuple(
                    run.child_specs[str(i)] for i in root.child_spec_ids
                ),
                "children": tuple(run.specs[str(i)] for i in root.child_spec_ids),
                "readiness": tuple(run.readiness[str(i)] for i in known),
                "integration_checkpoints": run.integrations,
            }
        try:
            validate_channels(MasterGraphState, view)
        except KeyError, ValueError:
            return "The run's records do not form a valid Master state"
        return None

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
        root = self._root(run_id)
        # A fresh infrastructure verdict, not an older reservation, authorizes this re-entry.
        verdict = self.s.recovery(run_id, root) if stage == Stage.INTEGRATE else None
        if verdict:
            cause, authorization = Cause.RUNTIME_RECOVERY, str(verdict.diagnosis_id)
        elif stage == Stage.MERGE:
            cause, authorization = Cause.DISPATCH, state["decision_id"]
        else:
            cause, authorization = Cause.DISPATCH, self._reservation(run_id, root)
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
        if result.error and route(result.error) == Route.CLARIFY:
            # O-18: missing information asks a human before anything is classified.
            return self._stopped(
                self._root(run_id),  # the intake's own specification
                SpecOutcome(
                    kind="needs_input",
                    round_key=str(result.identity.execution_id),  # one per question
                    reason=result.error.message,
                ),
                "orchestrate",
            )
        if result.error:
            # RE09 and EC: a spent runtime budget, a quarantine or a controlled stop pauses, never blocks.
            spent = (
                route(result.error)
                in {
                    Route.RUNTIME_RETRY,
                    Route.PAUSE,
                }
                or result.error.code == "corrections_exhausted"
            )
            return self._halted(
                f"assessment failed: {result.error.kind}",
                Status.PAUSED if spent else Status.BLOCKED,
                result.error if spent else None,
                model_pause=spent,
            )
        try:
            level = classify(result.output)
        except ClassificationError as error:
            assert isinstance(result.output, OrchestratorOutput)
            self.s.ledger._record_classification(
                run_id,
                result.identity.execution_id,
                ClassificationFailed(
                    assessment=result.output,
                    error=ExecutionError(
                        code="invalid_assessment",
                        message=str(error),
                        kind=ErrorCategory.INVALID_OUTPUT,
                    ),
                ),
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
            assert isinstance(result.output, OrchestratorOutput)
            self.s.ledger._record_classification(
                run_id,
                result.identity.execution_id,
                SpecClassified(assessment=result.output, spec=spec),
            )
        return {"next": "decompose" if level == Complexity.L3 else "execute"}

    # Specification execution ---------------------------------------------

    def _run_spec(self, run_id, spec_id, state) -> SpecOutcome:
        dependencies = self._dependencies(run_id, spec_id)
        outcome = self.spec_graph.run(
            run_id,
            spec_id,
            authorization=state.get("authorizations", {}).get(str(spec_id), "initial"),
            clarifications=tuple(state.get("clarifications", {}).get(str(spec_id), ())),
            dependencies=dependencies,
        )
        return self._accept_spec(run_id, spec_id, outcome, dependencies)

    def _dependencies(self, run_id: UUID, spec_id: UUID) -> tuple[ChildCommit, ...]:
        """IG03: the current version of each declared prerequisite, from its validated readiness."""
        run = self.s.state(run_id)
        child = run.child_specs.get(str(spec_id))
        return current_versions(run, child.dependency_ids if child else ())

    def _accept_spec(
        self, run_id: UUID, spec_id: UUID, outcome: SpecOutcome, dependencies
    ) -> SpecOutcome:
        """MG03: Master routes only on a result it accepted against the request it names.

        A rejected result becomes a denied halt, so nothing advances on it.
        """

        def rejected(why: str) -> SpecOutcome:
            return SpecOutcome(
                kind="halted",
                attempt_id=outcome.attempt_id,
                reason=f"Specification result rejected: {why}",
                route=Route.DENY,
            )

        request, result = outcome.request, outcome.result
        if request is None or result is None:
            # Without an attempt there is nothing to accept; it is never a success.
            if outcome.kind != "validated" and outcome.attempt_id is None:
                return outcome
            return rejected("no verifiable result")
        run = self.s.state(run_id)
        assert run.run is not None
        named = request.identity
        if (
            named.project_id,
            named.run_id,
            named.spec_id,
            named.attempt_id,
            request.config_ref,
        ) != (
            run.run.project_id,
            run_id,
            spec_id,
            outcome.attempt_id,
            run.pinned_config_ref(),
        ):
            return rejected("the request is not this delegation's")
        accepted = accept_spec_result(
            result,
            request=request,
            current_attempt_id=run.attempts_for(spec_id)[-1].attempt_id,
            index=LedgerEvidenceIndex(self.s.ledger, run_id),
        )
        if isinstance(accepted, FailureIntent):
            return rejected(accepted.error.message)
        if (outcome.kind == "validated") != (accepted.status == Status.COMPLETED):
            return rejected("the outcome contradicts its result")
        expected = {"needs_input": Route.CLARIFY, "exhausted": Route.SPEC_REWORK}.get(
            outcome.kind, outcome.route
        )
        if accepted.error is not None and expected not in {None, route(accepted.error)}:
            return rejected("the route contradicts the result's error")
        if accepted.status == Status.COMPLETED and (
            accepted.readiness is None
            or set(accepted.readiness.dependency_versions) != set(dependencies)
        ):
            return rejected("readiness is not bound to the current prerequisites")
        return outcome.model_copy(update={"result": accepted})

    def _spec_boundary(
        self, run_id: UUID, spec_id: UUID, outcome: SpecOutcome, resume: str
    ) -> dict:
        category = {
            Route.DENY: ErrorCategory.AUTHORIZATION_DENIED,
            Route.BLOCK: ErrorCategory.PERSISTENCE_FAILURE,
            Route.RUNTIME_RETRY: ErrorCategory.TRANSIENT_FAILURE,
            Route.RECONCILE: ErrorCategory.UNCERTAIN_SIDE_EFFECT,
        }.get(outcome.route)
        if category is None:
            return self._stopped(spec_id, outcome, resume)
        error = ExecutionError(
            code=f"spec_{outcome.route}",
            message=outcome.reason or f"Spec stopped at {outcome.route}",
            kind=category,
        )
        if outcome.route == Route.RECONCILE:
            key = f"unresolved:spec:{outcome.attempt_id}:{self.s.ledger.head(run_id)}"
            self.s.ledger._record_error(
                run_id,
                key,
                {"code": error.code, "category": error.kind, "reason": error.message},
                spec_id=spec_id,
            )
            self.s.run_status(
                run_id, Status.PAUSED, key, error.message, cause=Cause.RECONCILIATION
            )
            return {"next": "resume_spec", "failure": {"resume": resume}}
        blocked = outcome.route in {Route.DENY, Route.BLOCK}
        update = self._halted(
            error.message, Status.BLOCKED if blocked else Status.PAUSED, error
        )
        update["failure"]["spec_id"] = str(spec_id)
        return update

    def _resume_spec(self, run_id: UUID, state: MasterState) -> dict:
        # The static interruption lets Runtime settle operations before re-entering Spec.
        return {"next": state["failure"]["resume"]}

    def _stopped(self, spec_id: UUID, outcome: SpecOutcome, resume: str) -> dict:
        """Route an unvalidated specification outcome. An unknown outcome is never retried."""
        if outcome.model_hold is not None:
            return self._halted(
                outcome.model_hold.message,
                Status.PAUSED,
                outcome.model_hold,
                model_pause=True,
            )
        if outcome.kind not in {"needs_input", "exhausted"}:
            return {
                **self._halted(
                    outcome.reason or f"unknown outcome: {outcome.kind}",
                    Status.PAUSED,
                    model_pause=outcome.model_pause,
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
            return self._spec_boundary(run_id, root, outcome, "execute")
        assert outcome.result is not None  # accepted by `_accept_spec`
        return {"next": "deliver", "candidate": outcome.result.commit_sha}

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
        keys = lambda items: tuple(i.key for i in items if hasattr(i, "key"))
        asked = PlannerInput(
            objective=intake.objective,
            research_findings=research.output.findings,
            constraints=(*constraints, "Decompose into L1/L2 child specifications"),
            requirement_keys=keys(
                intake.requirements
            ),  # O-06: what the plan must cover
            criterion_keys=keys(getattr(intake, "acceptance_criteria", ())),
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
            normalized = self._plan(root, intake, plan.output)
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
                normalized = self._plan(root, intake, plan.output)
            except PlanError as error:
                return self._halted(f"invalid decomposition: {error}", Status.BLOCKED)
        self._stage(run_id, state, "decompose", Stage.DECOMPOSE)
        accepted = self.s.ledger._record_plan(
            run_id, plan.identity.execution_id, normalized
        )
        for child in normalized.children:
            self._initialize_child(run_id, child, accepted.event_id)
        return {"next": "children"}

    @staticmethod
    def _plan(root: UUID, intake, output) -> NormalizedPlan:
        """O-07: the plan must give every child criteria and cover every requirement and criterion."""
        keys = lambda items: tuple(i.key for i in items if hasattr(i, "key"))
        return normalize_plan(
            output,
            spec_id=root,
            complexity=Complexity.L3,
            requirement_keys=keys(intake.requirements),
            criterion_keys=keys(getattr(intake, "acceptance_criteria", ())),
        )

    def _parent_failure(self, root: UUID, result, activity: str) -> dict:
        outcome = route(result.error)
        if outcome != Route.CLARIFY:
            blocked = outcome in {Route.BLOCK, Route.DENY}
            return self._halted(
                f"{activity} failed: {result.error.kind}",
                Status.BLOCKED if blocked else Status.PAUSED,
                result.error if outcome in {Route.RUNTIME_RETRY, Route.PAUSE} else None,
                model_pause=outcome == Route.PAUSE
                or result.error.code == "corrections_exhausted",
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
        if where == Route.DIAGNOSE and failure:
            # A validation failure on integration is attributed before anyone pays.
            return self._integration_failed(run_id, **failure)
        # RUNTIME_RETRY needs no branch: the executor already spent its runtime budget on this
        # operation (RE09, RP11), so a re-run under a new key would stack a second one. It pauses below.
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
                "failure": {
                    "stage": "delivery",
                    "candidate": state["candidate"],
                    "refs": list(error.evidence_refs),
                },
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

    def _initialize_child(
        self, run_id: UUID, child: ChildSpec, plan_event_id: UUID
    ) -> None:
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
            causation_id=plan_event_id,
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
            held = self.s.engine.held_specs(run_id)
            if run.spec(child.spec_id).status == Status.CANCELLED:
                continue
            if child.spec_id in held:
                continue
            if (
                run.ready(child.spec_id)
                and run.spec(child.spec_id).status == Status.COMPLETED
            ):
                continue  # a ready child that never reached COMPLETED re-enters its graph
            if not all(
                run.ready(item) and item not in held for item in child.dependency_ids
            ):
                if run.spec(child.spec_id).status == Status.PENDING:
                    self.s.move(
                        run_id,
                        child.spec_id,
                        "blocked",
                        status=Status.BLOCKED,
                        cause=Cause.DEPENDENCY,
                    )
                continue
            if child.dependency_ids:
                evidence = LedgerEvidenceIndex(self.s.ledger, run_id)
                try:
                    for item in child.dependency_ids:
                        self._ready_evidence(evidence, item, run.readiness[str(item)])
                except EvidenceError:
                    stopped = stopped or (
                        child.spec_id,
                        SpecOutcome(
                            kind="halted",
                            reason="A prerequisite has no verified readiness evidence",
                        ),
                    )
                    continue
            outcome = self._run_spec(run_id, child.spec_id, state)
            if outcome.kind != "validated":
                if outcome.model_hold is not None:
                    return self._stopped(child.spec_id, outcome, "children")
                if outcome.route in {
                    Route.DENY,
                    Route.BLOCK,
                    Route.RUNTIME_RETRY,
                    Route.RECONCILE,
                }:
                    return self._spec_boundary(
                        run_id, child.spec_id, outcome, "children"
                    )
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
        run = self.s.state(run_id)
        if any(
            run.spec(child.spec_id).status == Status.CANCELLED
            for child in self._ordered_children(run_id)
        ):
            return self._halted(
                "a child was cancelled; the parent cannot deliver incomplete work",
                Status.PAUSED,
            )
        if self.s.engine.held_specs(run_id) & {
            self._root(run_id),
            *(child.spec_id for child in self._ordered_children(run_id)),
        }:
            self.s.run_status(
                run_id,
                Status.PAUSED,
                f"unresolved:control:{self.s.ledger.head(run_id)}",
                "A child or prerequisite is held by execution control",
                cause=Cause.RECONCILIATION,
            )
            return {"next": "resume_spec", "failure": {"resume": "children"}}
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
        if (
            open_
            and open_.status == Status.FAILED
            and open_.base_commit == base
            and not self._failures_of(run_id, open_.attempt_id)
        ):
            # Finished by older code before its failure was recorded: its steps replay from
            # recorded results and record that failure; no new sequence skips diagnosis.
            return open_
        if open_ and open_.status not in TERMINAL and open_.base_commit != base:
            self.s.finish_integration(run_id, open_, Status.CANCELLED)
        return self.s.start_integration(run_id, root, base)

    def _failures_of(self, run_id: UUID, attempt_id: UUID) -> list:
        return [
            item
            for item in self.s.ledger.events(run_id)
            if item.type == "integration.failed"
            and item.data.get("attempt_id") == str(attempt_id)
        ]

    def _integrate(self, run_id: UUID, state: MasterState) -> dict:
        root = self._root(run_id)
        ordered = self._ordered_children(run_id)
        run = self.s.state(run_id)
        held = self.s.engine.held_specs(run_id)
        if root in held or not all(
            run.ready(child.spec_id)
            and run.spec(child.spec_id).status == Status.COMPLETED
            and child.spec_id not in held
            for child in ordered
        ):
            return {"next": "children"}
        if self.s.policy.factory.tests is None:
            return self._unverifiable(
                run_id,
                "integration",
                code="test_policy_missing",
                reason="needs a pinned test policy; this run's configuration has none",
            )
        evidence = LedgerEvidenceIndex(self.s.ledger, run_id)
        try:  # the projected `ready` bit is not proof: each child's evidence must resolve
            for child in ordered:
                self._ready_evidence(
                    evidence, child.spec_id, run.readiness[str(child.spec_id)]
                )
        except EvidenceError:
            return self._unverifiable(run_id, "child readiness")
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
        for step, checkpoint in enumerate(run.integrations):
            if (
                checkpoint.attempt_id is None  # recorded before integration attempts
                or checkpoint.base_commit != base
                or checkpoint.children != current[: step + 1]
                or not self._checkpoint_verified(
                    run_id,
                    evidence,
                    checkpoint,
                    run.integrations[step - 1] if step else None,
                )
            ):
                break
            keep = step + 1
        latest = run.current_integration(root)
        # A discarded step cannot be replayed under the same attempt and operation keys.
        if (
            latest
            and latest.status not in TERMINAL
            and any(
                item.attempt_id == latest.attempt_id for item in run.integrations[keep:]
            )
        ):
            self.s.finish_integration(run_id, latest, Status.CANCELLED)
        # Incompatible checkpoints are dropped as a recorded fact before anything re-runs.
        self.s.invalidate_integration(
            run_id,
            root,
            keep,
            "Checkpoint no longer matches the base, order, ready child versions or its evidence",
        )
        run = self.s.state(run_id)
        head = run.integrations[keep - 1].integrated_commit if keep else base
        recoveries = state.get("recoveries", 0)
        latest = run.current_integration(root)
        if keep < len(ordered) and latest:
            # Replay of a step whose failure is recorded: finish the attempt if a crash left
            # it open and report the same failure again, never as a new attempt.
            first = f"{latest.sequence}:{head}:{current[keep].commit_sha}:{recoveries}"
            found = self.s.ledger.find(
                run_id, "integration.failed", f"integration:{first}"
            )
            if (
                found
                and found.data["attempt_id"] == str(latest.attempt_id)
                and not any(  # rework since: the same step is a new integration
                    item.type == "attempt.started" and item.sequence > found.sequence
                    for item in self.s.ledger.events(run_id)
                )
            ):
                if latest.status not in TERMINAL:
                    self.s.finish_integration(run_id, latest, Status.FAILED)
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

    def _passed(self, run_id: UUID, result) -> bool | None:
        """The suite verdict from the runner's recorded report under the pinned policy (O-09).

        `None` means the evidence cannot be verified, which fails closed: there is no
        pinned test policy, or the report's own verdict disagrees with its outcomes
        (e.g. `passed=True` without the required outcomes).
        """
        try:
            evidence = LedgerEvidenceIndex(self.s.ledger, run_id).test_evidence(
                str(result.result_ref), self.s.policy
            )
        except EvidenceError:
            return None
        if evidence.passed != result.output.get("passed"):
            return None
        return evidence.passed

    def _unverifiable(
        self,
        run_id: UUID,
        activity: str,
        attempt=None,
        code: str = "evidence_unverifiable",
        reason: str = "left no evidence the runner and the pinned policy can verify",
    ) -> dict:
        error = ExecutionError(
            code=code,
            message=f"{activity} {reason}",
            kind=ErrorCategory.AUTHORIZATION_DENIED,
        )
        return self._operation_failed(
            run_id, error, activity, "halt", {}, attempt=attempt
        )

    def _ready_evidence(self, index: LedgerEvidenceIndex, spec_id: UUID, readiness):
        """A ready record's review and test evidence, resolved through the ledger and bound
        to exactly that version; raises `EvidenceError` otherwise."""
        kinds = {ref: index.resolve(ref) for ref in readiness.evidence_refs}
        pick = lambda kind: [
            ref for ref, item in kinds.items() if item and item.kind == kind
        ]
        reviews, tests = pick(EvidenceKind.REVIEW), pick(EvidenceKind.TEST)
        if not reviews or not tests:
            raise EvidenceError("Readiness needs review and test evidence")
        review = index.review_evidence(reviews[-1])
        test = index.test_evidence(tests[-1], self.s.policy)
        version = (spec_id, readiness.attempt_id, readiness.commit_sha)
        if (
            test.suite != "unit"
            or any(
                (item.spec_id, item.attempt_id, item.commit_sha) != version
                for item in (review, test)
            )
            or not (review.result.passed and test.passed)
        ):
            raise EvidenceError("Readiness evidence does not prove this ready version")
        return review, test

    def _checkpoint_verified(
        self,
        run_id: UUID,
        index: LedgerEvidenceIndex,
        checkpoint: IntegrationCheckpoint,
        previous: IntegrationCheckpoint | None,
    ) -> bool:
        """The checkpoint's merge and interface-test results are recorded runner facts about
        exactly this step: its base or predecessor, child version, attempt and commit.
        """
        head = previous.integrated_commit if previous else checkpoint.base_commit
        run = index.state
        attempt = run.integration_attempts.get(str(checkpoint.attempt_id))
        if (
            attempt is None
            or (attempt.parent_spec_id, attempt.base_commit)
            != (checkpoint.parent_spec_id, checkpoint.base_commit)
            or len(checkpoint.evidence_refs) != 2
            or checkpoint.predecessor_ref != (previous and previous.integrated_commit)
        ):
            return False
        child = checkpoint.children[-1]
        merge_ref, test_ref = checkpoint.evidence_refs
        config = run.pinned_config_ref()
        try:
            test = index.test_evidence(test_ref, self.s.policy)
            report = self.s.ledger.evidence(test_ref)
            merged = self.s.ledger.evidence(merge_ref)
            if not isinstance(report, dict):
                return False
            test_request = self.s.ledger.find(
                run_id, "tool.requested", str(report["operation_id"])
            )
            if test_request is None:
                return False
            key = str(test_request.data["call_id"])
            # Both calls share the step key recorded by the checkpoint event.
            prefix = f"{attempt.sequence}:{head}:{child.commit_sha}:"
            if not key.startswith(prefix) or not key[len(prefix) :].isdecimal():
                return False
            recorded = self.s.ledger.find(
                run_id,
                "integration.checkpointed",
                f"{key}:{checkpoint.integrated_commit}",
            )
            if (
                recorded is None
                or recorded.spec_id != checkpoint.parent_spec_id
                or recorded.config_version != config
                or IntegrationCheckpoint.model_validate(recorded.data["checkpoint"])
                != checkpoint
            ):
                return False
            sequences: dict[str, tuple[int, int]] = {}
            for name, ref in (("merge_child", merge_ref), ("run_tests", test_ref)):
                operation_id = derive(run_id, "tool", f"{name}:{key}")
                operation = run.operations.get(str(operation_id))
                request = self.s.ledger.find(
                    run_id, "tool.requested", str(operation_id)
                )
                if (
                    operation is None
                    or operation.status != ToolStatus.COMPLETED
                    or (operation.name, operation.spec_id, operation.result_ref)
                    != (name, checkpoint.parent_spec_id, ref)
                    or request is None
                    or request.config_version != config
                    or request.sequence >= recorded.sequence
                    or request.data["call_id"] != key
                ):
                    return False
                completed = self.s.ledger.find(
                    run_id, "tool.completed", f"{operation_id}:{operation.revision - 1}"
                )
                if (
                    completed is None
                    or completed.operation_id != operation_id
                    or completed.config_version != config
                    or completed.data["result_ref"] != ref
                    or not request.sequence < completed.sequence < recorded.sequence
                ):
                    return False
                sequences[name] = (request.sequence, completed.sequence)
                arguments = self.s.ledger.evidence(str(request.data["arguments_ref"]))
                if name == "merge_child" and arguments != {
                    "base_commit": head,
                    "child_commit": child.commit_sha,
                    "child_spec_id": str(child.spec_id),
                }:
                    return False
                if name == "run_tests" and (
                    request != test_request
                    or not isinstance(arguments, dict)
                    or arguments.get("subject") != run.spec(child.spec_id).spec_name
                ):
                    return False
            if sequences["merge_child"][1] >= sequences["run_tests"][0]:
                return False  # the interface test must follow the merge it tests
        except EvidenceError, IntegrityFailure, KeyError, TypeError, ValueError:
            return False
        return (
            isinstance(merged, dict)
            and merged.get("merged") is True
            and merged.get("integrated_commit") == checkpoint.integrated_commit
            and (test.spec_id, test.attempt_id, test.commit_sha, test.suite)
            == (
                checkpoint.parent_spec_id,
                checkpoint.attempt_id,
                checkpoint.integrated_commit,
                "integration",
            )
            and test.config_ref == config
            and test.passed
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
        """Record the exact failed candidate, then diagnose it before anyone pays for rework.

        The failure is recorded before the attempt is finished, so a crash between the two
        replays into this same failure; `failure_id` names it for exactly one diagnosis.
        """
        root = self._root(run_id)
        if not self.s.ledger.find(run_id, "integration.failed", f"{stage}:{key}"):
            earlier = sum(
                item.type == "integration.failed" and item.spec_id == root
                for item in self.s.ledger.events(run_id)
            )
            self.s.record(
                run_id,
                "integration.failed",
                f"{stage}:{key}",
                {
                    "failure_id": str(
                        derive(
                            run_id,
                            "failure",
                            attempt.attempt_id,
                            stage,
                            candidate,
                            str(earlier),
                        )
                    ),
                    "stage": stage,
                    "candidate": candidate,
                    "attempt_id": attempt.attempt_id,
                    "base_commit": attempt.base_commit,
                    "child_commits": list(children),
                    "evidence_refs": [item for item in refs if item],
                    "message": message,
                },
                spec_id=root,
            )
        self.s.crash("integration_failed:recorded")
        current = self.s.state(run_id).integration_attempts[str(attempt.attempt_id)]
        if current.status not in TERMINAL:
            self.s.finish_integration(run_id, current, Status.FAILED)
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
        if "failure_id" not in recorded.data:  # older records: never guess an identity
            return self._legacy("the recorded failure has no failure identity")
        key = str(recorded.data["failure_id"])
        request = self._request(run_id, recorded, key)
        try:
            report = self.diagnostics.run(
                run_id,
                root,
                failure_stage=request.failure_stage,
                commit_sha=request.candidate_commit,
                key=key,
                request=request,
                index=LedgerEvidenceIndex(self.s.ledger, run_id),
            )
        except DiagnosisPaused as spent:
            update = self._halted(
                f"diagnosis failed: {spent.error.kind}", Status.PAUSED, spent.error
            )
            if spent.model:
                update["failure"]["model_pause"] = True
            return update
        known = frozenset(self.s.state(run_id).spec(root).child_spec_ids)
        recorded_report = self.s.state(run_id).diagnoses.get(str(request.diagnosis_id))
        if not self._answers(request, report, known) or (
            # MG03: only the verdict the Diagnostic Graph accepted and recorded can charge
            # a retry or restart runtime recovery; anything else may only escalate.
            report.origin != FailureOrigin.UNKNOWN
            and (recorded_report is None or recorded_report.report != report)
        ):
            return self._halted(
                "the diagnosis does not answer the recorded failure", Status.BLOCKED
            )
        if report.origin == FailureOrigin.INFRASTRUCTURE:
            # Runtime recovery spends no specification retry, but stays bounded.
            automatic = recoveries - state.get("resumes", 0)
            if automatic >= self.s.policy.factory.retries.runtime:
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
            grant.spec_id == spec_id and self.s.ledger.grant_usable(grant)
            for grant in self.s.state(run_id).grants.values()
        )

    def _parent_rework(self, run_id: UUID, state: MasterState) -> dict:
        root = self._root(run_id)
        outcome = self._run_spec(run_id, root, state)
        if outcome.kind != "validated":
            return self._spec_boundary(run_id, root, outcome, "parent_rework")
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
        try:
            if policy.factory.tests is None:  # nothing to verify against: fail closed
                raise EvidenceError("The pinned configuration has no test policy")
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
                if not found:
                    raise EvidenceError("No checkpoint holds this candidate")
                checkpoint = found[-1]
                position = run.integrations.index(checkpoint)
                predecessor = run.integrations[position - 1] if position else None
                children = self._ordered_children(run_id)
                child_readiness = {
                    item.spec_id: run.readiness[str(item.spec_id)] for item in children
                }
                for item in children:
                    if run.spec(item.spec_id).status != Status.COMPLETED:
                        raise EvidenceError("A required child has not completed")
                    self._ready_evidence(
                        index, item.spec_id, child_readiness[item.spec_id]
                    )
                if checkpoint.base_commit != self._pinned_base(run_id):
                    raise EvidenceError(
                        "The candidate is no longer on the current base"
                    )
                previous = None
                for item in run.integrations[: position + 1]:
                    check_integration(
                        item,
                        parent=spec,
                        children=children,
                        readiness=child_readiness,
                        predecessor=previous,
                    )
                    if not self._checkpoint_verified(run_id, index, item, previous):
                        raise EvidenceError("A checkpoint's evidence does not verify")
                    previous = item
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
                review, test = self._ready_evidence(index, root, readiness)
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
            delivery_operations=(pr.operation_id,),
        )
        return {"next": "checks"}

    def _checks(self, run_id: UUID, state: MasterState) -> dict:
        root, candidate, turn = (
            self._root(run_id),
            state["candidate"],
            self._turn(state),
        )
        passed, failed, operations = True, [], []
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
            operations.append(result.operation_id)
            if (result.output or {}).get("passed") is False:  # cite the failed gate
                assert result.result_ref is not None
                failed.append(cite(result.operation_id, result.result_ref))
        self.s.record(
            run_id,
            "delivery.updated",
            f"checks:{turn}",
            {"checks_passed": passed},
            spec_id=root,
            delivery_operations=tuple(operations),
        )
        if not passed:
            return {
                "next": "rework",
                "failure": {
                    "stage": "delivery",
                    "candidate": candidate,
                    "refs": failed,
                },
            }
        return {"next": "approval"}

    def _await(
        self, run_id: UUID, spec_id: UUID, key: str, *, defer_lift=False, **request
    ):
        """Return the recorded decision, or pause. The resume value itself is never trusted."""
        decision = self.s.gate.request(run_id, spec_id, key, park_run=True, **request)
        if decision.status == DecisionStatus.PENDING:
            interrupt(
                {
                    "decision_id": str(decision.decision_id),
                    "spec_id": str(spec_id),
                    "type": decision.decision_type.value,
                    "reason": decision.reason,
                }
            )
            return None
        if decision.selected_action == Action.REJECT:
            return decision
        consumed = self.s.gate.consume(
            run_id, decision.decision_id
        )  # spend, then continue
        if not defer_lift and decision.selected_action != Action.CANCEL:
            self.s.run_status(
                run_id,
                Status.RUNNING,
                f"answered:{decision.decision_id}",
                cause=Cause.DECISION_RESOLVED,
                lift=str(decision.decision_id),
            )
        return consumed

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
        if decision.selected_action == Action.REJECT:
            key = f"rejected:{decision.decision_id}"
            reason = f"{'Deployment' if merged else 'Merge'} was rejected. Choose how to proceed."
            self.s.move(
                run_id, root, key, status=Status.PAUSED, cause=Cause.INTERVENTION
            )
            self.s.run_status(
                run_id, Status.PAUSED, key, reason, cause=Cause.INTERVENTION
            )
            return {
                "next": "human",
                "gate": {
                    "kind": "delivery_rejected",
                    "spec_id": str(root),
                    "round_key": key,
                    "scopes": [str(root)],
                    "reason": reason,
                },
            }
        if decision.selected_action == Action.CANCEL:
            return self._cancel(run_id, root, str(decision.decision_id))
        self.s.move(
            run_id,
            root,
            f"decided:{decision.decision_id}",
            status=Status.RUNNING,
            cause=Cause.DECISION_RESOLVED,
            lift=str(decision.decision_id),
        )
        return {
            "next": "deploy" if merged else "merge",
            "decision_id": str(decision.decision_id),
        }

    def _still_eligible(
        self, run_id: UUID, state: MasterState, name: str, key: str
    ) -> dict | None:
        """Settle uncertainty without dispatch, then gate any possible new effect."""
        operation_id = derive(run_id, "tool", f"{name}:{key}")
        operation = self.s.state(run_id).operations.get(str(operation_id))
        if operation is not None:
            status = (
                self.s.engine.settle(run_id, operation_id)
                if unsettled(operation)
                else operation.status
            )
            if status in {
                ToolStatus.RUNNING,
                ToolStatus.VALIDATING,
                ToolStatus.RECONCILING,
                ToolStatus.PAUSED,
            }:
                return self._halted(
                    f"reconciliation required: {name}",
                    Status.PAUSED,
                    ExecutionError(
                        code="unresolved_effect",
                        message=f"The {name} effect could not be verified",
                        kind=ErrorCategory.UNCERTAIN_SIDE_EFFECT,
                        operation_id=operation_id,
                    ),
                )
            if status not in {
                ToolStatus.REQUESTED,
                ToolStatus.AUTHORIZED,
                ToolStatus.RETRYING,
            }:
                return None
        if error := self._eligibility(run_id, state):
            return self._operation_failed(
                run_id, error, f"{name} eligibility", "halt", state
            )
        return None

    def _merge(self, run_id: UUID, state: MasterState) -> dict:
        root, candidate = self._root(run_id), state["candidate"]
        approval = UUID(state["decision_id"])
        if self.s.state(run_id).delivery.merged_sha is None and (
            stop := self._still_eligible(
                run_id, state, "merge_pull_request", str(approval)
            )
        ):
            return stop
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
                assert recheck.result_ref is not None  # a result that failed the gate
                self.s.record(
                    run_id,
                    "delivery.updated",
                    f"recheck:{approval}",
                    {"checks_passed": False},
                    spec_id=root,
                    delivery_operations=(recheck.operation_id,),
                )
                return {
                    "next": "rework",
                    "failure": {
                        "stage": "delivery",
                        "candidate": candidate,
                        "refs": [cite(recheck.operation_id, recheck.result_ref)],
                    },
                }
        if stop := self._still_eligible(
            run_id, state, "merge_pull_request", str(approval)
        ):
            return stop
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
            assert merge.result_ref is not None  # the refusal is a recorded result
            return {
                "next": "rework",
                "failure": {
                    "stage": "delivery",
                    "candidate": candidate,
                    "refs": [cite(merge.operation_id, merge.result_ref)],
                },
            }
        self.s.record(
            run_id,
            "delivery.updated",
            f"merged:{candidate}",
            {"merged_sha": merge.output["merged_sha"]},
            spec_id=root,
            operation_id=merge.operation_id,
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
        if stop := self._still_eligible(run_id, state, "deploy", str(approval)):
            return stop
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
            self.s.ledger._record_error(
                run_id,
                f"deploy:{candidate}",
                {"category": "deployment_failure"},
                spec_id=root,
            )
            return self._halted(
                "deployment failure requires a human",
                Status.PAUSED,
                escalate=ErrorCategory.DEPLOYMENT_FAILURE,
            )
        self.s.record(
            run_id,
            "delivery.updated",
            f"deployed:{candidate}",
            {"deployed": True},
            spec_id=root,
            operation_id=deploy.operation_id,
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
                tuple(state["failure"].get("refs", ())),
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
        recovery = gate["kind"] in {"runtime", "quarantine"}
        model_release = gate["kind"] == "quarantine" and bool(gate.get("model_pause"))
        # A question asked again after an answer is a new request, not the answered one.
        answered = len(state.get("clarifications", {}).get(str(spec_id), ()))
        decision = self._await(
            run_id,
            spec_id,
            f"{gate['kind']}:{gate['round_key']}:{spec_id}"
            + (f":{answered}" if asking and answered else ""),
            defer_lift=model_release,
            decision_type={
                "input": DecisionType.INPUT,
                "runtime": DecisionType.RUNTIME_RECOVERY,
                "quarantine": DecisionType.QUARANTINE_RELEASE,
                "cancel": DecisionType.CANCELLATION,
            }.get(gate["kind"], DecisionType.INTERVENTION),
            action=(
                self.s.ledger.quarantine_release_action(run_id, gate["operation_id"])
                if gate["kind"] == "quarantine"
                else (
                    f"resume:{gate['round_key']}"
                    if recovery
                    else (
                        f"cancel:{gate['round_key']}"
                        if gate["kind"] == "cancel"
                        else gate["kind"]
                    )
                )
            ),
            reason=gate["reason"],
        )
        if decision is None:
            return {"next": "human"}
        if decision.selected_action == Action.CANCEL:
            return self._cancel(run_id, spec_id, str(decision.decision_id))
        if gate["kind"] == "cancel":
            raise IntegrityFailure("A cancellation request cannot resume execution")
        if recovery:
            return self._recovered(run_id, state, gate, decision)
        if asking:
            clarifications = dict(state.get("clarifications", {}))
            clarifications[str(spec_id)] = [
                *clarifications.get(str(spec_id), ()),
                decision.instructions,
            ]
            if str(spec_id) in self.s.state(run_id).specs:  # none before classification
                self.s.move(
                    run_id,
                    spec_id,
                    f"clarified:{decision.decision_id}",
                    status=Status.RUNNING,
                    cause=Cause.DECISION_RESOLVED,
                    lift=str(decision.decision_id),
                )
            return {"next": gate["resume"], "clarifications": clarifications}
        if decision.selected_action == Action.REVISE_AND_REPLAN:
            run = self.s.state(run_id)
            root = self._root(run_id)
            # Approvals of what was specified before no longer authorize delivery.
            self.s.revoke_unused(
                run_id, {root}, "the specification was revised", approvals_only=True
            )
            if (
                decision.additional_retry_budget is None
                or (spec_id == root and run.spec(root).complexity == Complexity.L3)
                or run.delivery.merged_sha is not None
            ):
                # No authorized retry, or an impact that cannot be established: hold.
                return self._halted(
                    "the revision is recorded; the affected work is held", Status.PAUSED
                )
        if (
            gate["kind"] == "delivery_rejected"
            and self.s.state(run_id).delivery.merged_sha is not None
        ):
            return self._halted(
                "the decision is recorded; the merged change is held", Status.PAUSED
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
                    lift=str(decision.decision_id),
                )
            if spec_id == self._root(run_id):
                self.s.move(
                    run_id,
                    spec_id,
                    f"resumed:{decision.decision_id}",
                    status=Status.RUNNING,
                    cause=Cause.AUTHORIZED_RETRY,
                    lift=str(decision.decision_id),
                )
        return update

    def _again(self, gate: dict, reason: str) -> dict:
        """Not safe yet: stay paused and ask again, for the same node, under a new request."""
        update = self._halted(reason, Status.PAUSED)
        quarantined = gate["kind"] == "quarantine"
        update["failure"] |= {
            "node": gate["node"],
            "category": (
                ErrorCategory.UNCERTAIN_SIDE_EFFECT
                if quarantined
                else ErrorCategory.TRANSIENT_FAILURE  # resumable at every node
            ).value,
            **({"code": "quarantined"} if quarantined else {}),
            **({"model_pause": True} if gate.get("model_pause") else {}),
            **(
                {"operation_id": gate["operation_id"]} if "operation_id" in gate else {}
            ),
        }
        return update

    def _released(self, run_id: UUID, scope: str) -> bool:
        found = [
            event.type
            for event in self.s.ledger.events(run_id)
            if event.type in {"control.quarantined", "control.released"}
            and event.data.get("scope") == scope
        ]
        return bool(found) and found[-1] == "control.released"

    def _recovered(
        self, run_id: UUID, state: MasterState, gate: dict, decision: HumanDecisionState
    ) -> dict:
        """RESUME or RELEASE_QUARANTINE: settle what is unsettled, then one new logical operation."""
        spec_id = UUID(gate["spec_id"])
        if gate.get("model_pause") and gate["kind"] == "quarantine":
            if not self.s.ledger._release_model_quarantine(
                run_id, UUID(gate["operation_id"]), decision.decision_id
            ):
                return self._again(
                    gate,
                    "quarantine release denied: local model termination is unverified",
                )
            self.s.run_status(
                run_id,
                Status.RUNNING,
                f"answered:{decision.decision_id}",
                cause=Cause.DECISION_RESOLVED,
                lift=str(decision.decision_id),
            )
            if str(spec_id) in self.s.state(run_id).specs:
                self.s.move(
                    run_id,
                    spec_id,
                    f"recovered:{decision.decision_id}",
                    status=Status.RUNNING,
                    cause=Cause.DECISION_RESOLVED,
                    lift=str(decision.decision_id),
                )
            return {"next": gate["resume"]}
        if (
            gate["kind"] == "quarantine"
            # Already released since it was last quarantined: only its effects remain.
            and not self._released(run_id, gate["operation_id"])
            and not self.s.engine.release(
                run_id, UUID(gate["operation_id"]), str(decision.decision_id)
            )
        ):
            return self._again(
                gate,
                "quarantine release denied: the operation is not shown to be stopped",
            )
        for item in self.s.state(run_id).operations.values():
            if unsettled(item) and self.s.engine.settle(run_id, item.operation_id) in {
                ToolStatus.RUNNING,
                ToolStatus.RECONCILING,
                ToolStatus.PAUSED,
            }:
                return self._again(
                    gate, "reconciliation required: an effect could not be verified"
                )
        spec = self.s.state(run_id).specs.get(str(spec_id))
        if spec is not None and spec.status == Status.PAUSED:
            self.s.move(
                run_id,
                spec_id,
                f"recovered:{decision.decision_id}",
                status=Status.RUNNING,
                cause=Cause.DECISION_RESOLVED,
                lift=str(decision.decision_id),
            )
        operation = self.s.state(run_id).operations.get(gate.get("operation_id", ""))
        if (
            operation is not None
            and operation.name == "merge_pull_request"
            and operation.status == ToolStatus.COMPLETED
            and operation.result_ref is not None
            and (output := cast(dict, self.s.ledger.evidence(operation.result_ref)))[
                "merged"
            ]
        ):  # a verified merge is history: only its deployment is still to be approved
            self.s.record(
                run_id,
                "delivery.updated",
                f"merged:{state['candidate']}",
                {"merged_sha": output["merged_sha"]},
                spec_id=self._root(run_id),
                operation_id=operation.operation_id,
            )
        if operation is not None and operation.status not in {
            ToolStatus.FAILED,
            ToolStatus.DENIED,
        }:  # verified, or cleared to redispatch: the same key reuses it, never a blind replay
            return {"next": gate["resume"]}
        # A fresh turn keys every operation anew: the exhausted ones keep their record.
        return {
            "next": gate["resume"],
            "recoveries": state.get("recoveries", 0) + 1,
            "resumes": state.get("resumes", 0) + 1,
        }

    def _cancel(self, run_id: UUID, spec_id: UUID, key: str) -> dict:
        known = self.s.state(run_id).specs.get(
            str(spec_id)
        )  # none before classification
        if (
            known is not None and known.status != Status.COMPLETED
        ):  # finished history stays
            self.s.move(
                run_id,
                spec_id,
                f"cancel:{key}",
                status=Status.CANCELLED,
                cause=Cause.CANCELLATION,
                authorization=key,
            )
        root = spec_id == self._root(run_id)
        self.s.revoke_unused(run_id, None if root else {spec_id}, "cancelled")
        if root:
            self.s.run_status(
                run_id,
                Status.CANCELLED,
                f"cancel:{key}",
                "Cancelled by a human decision",
                cause=Cause.CANCELLATION,
                authorization=key,
            )
            return {"next": END}
        if known is not None and known.status == Status.COMPLETED:
            # Its history stays COMPLETED, so nothing could mark it: the parent stops here.
            return self._halted(
                "a completed child's rework was cancelled; the parent cannot deliver",
                Status.PAUSED,
            )
        # Its independent siblings may still finish; the parent cannot integrate without it.
        self.s.run_status(
            run_id,
            Status.RUNNING,
            f"cancel-child:{key}",
            cause=Cause.DECISION_RESOLVED,
            lift=key,
        )
        return {"next": "children"}

    def _legacy(self, reason: str) -> dict:
        """An execution checkpoint in a shape this code cannot resume: blocked, never guessed."""
        error = ExecutionError(
            code="legacy_checkpoint",
            message=reason,
            kind=ErrorCategory.AUTHORIZATION_DENIED,
        )
        return self._halted(f"cannot resume: {reason}", Status.BLOCKED, error)

    def _adapt(self, run_id: UUID, name: str, state: MasterState) -> dict | None:
        """Adapt or block checkpoint shapes written by older code before their node runs.

        A parent-test step without an integration attempt re-enters integration, which
        invalidates the old checkpoints first; shapes without a safe reading are blocked.
        """
        failure = state.get("failure") or {}
        if name == "diagnose" and "key" not in failure:
            return self._legacy("the queued diagnosis predates failure identities")
        if name in {"parent_tests", "rework"}:
            root = self._root(run_id)
            l3 = self.s.state(run_id).spec(root).complexity == Complexity.L3
            attempt = self.s.state(run_id).current_integration(root)
            if l3 and attempt is None and name == "parent_tests":
                return {"next": "integrate"}
            if l3 and name == "rework" and (attempt is None or "test_ref" not in state):
                return self._legacy("the queued delivery rework has no integration")
        return None

    def _halted(
        self,
        reason: str,
        status: Status,
        error: ExecutionError | None = None,
        *,
        escalate: ErrorCategory | None = None,
        model_pause: bool = False,
    ) -> dict:
        """`escalate` names a category the halt already recorded itself: it only marks the intent record."""
        typed = (
            {
                "code": error.code,
                "category": str(error.kind),
                **(
                    {"operation_id": str(error.operation_id)}
                    if error.operation_id
                    else {}
                ),
            }
            if error
            else {}
        )
        return {
            "next": "halt",
            "failure": {
                "stage": "halt",
                "reason": reason,
                "status": status.value,
                **typed,
                **({"model_pause": True} if model_pause else {}),
                **({"escalate": escalate.value} if escalate else {}),
            },
        }

    def _halt(self, run_id: UUID, state: MasterState) -> dict:
        failure = state["failure"]
        root = self._root(run_id)
        key = f"halt:{state.get('cursor', 0)}"
        self.s.ledger._record_error(
            run_id,
            key,
            {
                "reason": failure["reason"],
                **{
                    name: failure[name]
                    for name in ("code", "category")
                    if name in failure
                },
            },
            spec_id=UUID(failure["spec_id"]) if "spec_id" in failure else root,
        )
        scope = UUID(failure["spec_id"]) if "spec_id" in failure else root
        # EC: the intent to pause or escalate, with reason, scope, evidence and attempt history. It
        # approves nothing: the human decision belongs to SPEC-002.8.
        category = failure.get("category") or failure.get("escalate")
        escalated = "escalate" in failure or category in {
            item.value for item, where in ROUTES.items() if where == Route.ESCALATE
        }
        self.s.ledger._record_control(
            run_id,
            "control.escalated" if escalated else "control.paused",
            key,
            {
                "scope": str(scope),
                "reason": failure["reason"],
                "status": failure["status"],
                "evidence": {
                    **{name: failure[name] for name in ("code",) if name in failure},
                    **({"category": category} if category else {}),
                },
                "attempt_history": [
                    {
                        "attempt_id": str(item.attempt_id),
                        "number": item.number,
                        "status": item.status.value,
                    }
                    for item in self.s.state(run_id).attempts_for(scope)
                ],
                "approved": False,
            },
            spec_id=scope,
        )
        status = Status(failure["status"])
        run = self.s.state(run_id)
        # A pause ends only by a human answer, so a fail-closed halt leaves it paused.
        assert run.run is not None
        if status == Status.BLOCKED and run.run.status == Status.PAUSED:
            status = Status.PAUSED
        cause = Cause.FAIL_CLOSED if status == Status.BLOCKED else Cause.INTERVENTION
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
        operation = self.s.state(run_id).operations.get(failure.get("operation_id", ""))
        offer = self._offer(failure, operation is not None and unsettled(operation))
        if offer is None:
            return {"next": END}
        kind, node = offer
        return {
            "next": "human",
            "gate": {
                "kind": kind,
                # The halt paused the run through its root, so the root is what is resumed.
                "spec_id": str(root),
                "round_key": key,
                "resume": node,
                "node": failure["node"],
                "reason": failure["reason"],
                **({"model_pause": True} if failure.get("model_pause") else {}),
                **(
                    {"operation_id": failure["operation_id"]}
                    if "operation_id" in failure
                    else {}
                ),
            },
        }

    @staticmethod
    def _offer(failure: dict, unverified: bool) -> tuple[str, str] | None:
        """A technical pause a human may resume, and the node to re-enter. Else it stays halted."""
        step = failure.get("node", "")
        if failure["status"] != Status.PAUSED.value or "escalate" in failure:
            return None
        cancel = ("cancel", step) if failure.get("model_pause") else None
        if failure.get("code") == MODEL_OUTCOME_UNVERIFIED:
            return "cancel", step
        node = RESUMABLE.get(step)
        if (
            cancel
            and failure.get("code") == "quarantined"
            and failure.get("operation_id")
        ):
            return "quarantine", node or step
        if node is None:
            return cancel
        if failure.get("code") == "quarantined":
            # An agent's stuck model call names no operation that could be shown stopped.
            return ("quarantine", node) if "operation_id" in failure else cancel
        resumable = {ErrorCategory.TRANSIENT_FAILURE.value}
        if failure["node"] not in AGENT_STEPS:
            resumable |= {
                ErrorCategory.BUDGET_EXCEEDED.value,
                ErrorCategory.INTERRUPTED.value,
            }
            if unverified:  # re-entry waits until the adapter says what happened
                resumable.add(ErrorCategory.UNCERTAIN_SIDE_EFFECT.value)
        return ("runtime", node) if failure.get("category") in resumable else cancel
