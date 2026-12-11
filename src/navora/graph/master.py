"""Master Graph: intake -> assessment -> execution -> integration -> delivery.

Graph state holds only routing keys and the ledger cursor; every fact lives in the
ledger. Interrupts happen here and nowhere else.
"""

from typing import TypedDict
from uuid import UUID

from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from navora.contracts.agent import FailureOrigin, PlannerInput, ResearcherInput
from navora.contracts.diagnosis import DiagnosticRequest
from navora.contracts.execution import (
    ChildCommit,
    ClassificationError,
    IntegrationCheckpoint,
    Route,
    classify,
    decompose,
    dependency_order,
    route,
)
from navora.contracts.identity import AttemptIdentity
from navora.contracts.intake import orchestrator_input
from navora.contracts.lifecycle import validate_stage
from navora.contracts.state import (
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
from navora.graph.services import Services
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


class TransitionRejected(ValueError):
    """A stage change the lifecycle does not authorize. The run fails closed."""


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
                update = self._halted(str(error), Status.BLOCKED)
            self.s.crash(f"before_checkpoint:{name}")
            return {**update, "cursor": self.s.ledger.head(run_id)}

        return node

    def _root(self, run_id: UUID) -> UUID:
        return self.s.state(run_id).run.root_spec_id

    def _stage(self, run_id: UUID, state: MasterState, key: str, stage: Stage) -> None:
        """Move the root one authorized stage. A replayed move was already checked."""
        root = self._root(run_id)
        if self.s.ledger.find(run_id, "spec.transitioned", f"{root}:{key}") is None:
            ledger = self.s.state(run_id)
            rework = state.get("recoveries", 0) > 0 or bool(ledger.reservations)
            try:
                validate_stage(ledger.spec(root), stage, authorized_rework=rework)
            except ValueError as error:
                raise TransitionRejected(str(error)) from None
        self.s.move(run_id, root, key, stage=stage)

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
        plan = self.s.agent(
            run_id,
            root,
            Role.PLANNER,
            PlannerInput(
                objective=intake.objective,
                research_findings=research.output.findings,
                constraints=(*constraints, "Decompose into L1/L2 child specifications"),
            ),
            "parent:plan",
            clarifications=clarifications,
        )
        if plan.error:
            return self._parent_failure(root, plan, "planning")
        try:
            children = decompose(root, plan.output.children)
        except ValueError as error:
            return self._halted(f"invalid decomposition: {error}", Status.BLOCKED)
        self._stage(run_id, state, "decompose", Stage.DECOMPOSE)
        for child in children:
            self._initialize_child(run_id, child)
        return {"next": "children"}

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
                    self.s.move(run_id, child.spec_id, "blocked", status=Status.BLOCKED)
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
                    )
                stopped = stopped or (child.spec_id, outcome)
        if stopped:
            return self._stopped(*stopped, "children")
        return {"next": "integrate"}

    # Integration ----------------------------------------------------------

    def _base_commit(self, run_id: UUID) -> str:
        """A completed parent rework becomes the base that children are re-integrated onto."""
        attempts = [
            item
            for item in self.s.state(run_id).attempts_for(self._root(run_id))
            if item.commit_sha
        ]
        return attempts[-1].commit_sha if attempts else "main"

    def _integrate(self, run_id: UUID, state: MasterState) -> dict:
        root = self._root(run_id)
        ordered = self._ordered_children(run_id)
        run = self.s.state(run_id)
        if not all(run.ready(child.spec_id) for child in ordered):
            return {"next": "children"}
        base = self._base_commit(run_id)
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
                checkpoint.base_commit != base
                or checkpoint.children != current[: index + 1]
            ):
                break
            keep = index + 1
        self.s.invalidate_integration(
            run_id,
            root,
            keep,
            "Checkpoint no longer matches the base, order or ready child versions",
        )
        head = run.integrations[keep - 1].integrated_commit if keep else base
        self._stage(
            run_id,
            state,
            f"integrate:{head}:{state.get('recoveries', 0)}",
            Stage.INTEGRATE,
        )
        for index in range(keep, len(ordered)):
            child, position = ordered[index], current[index]
            key = f"{head}:{position.commit_sha}:{state.get('recoveries', 0)}"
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
            if merge.error:
                return self._halted(
                    f"integration merge unresolved: {merge.error.kind}", Status.PAUSED
                )
            if not merge.output["merged"]:
                return self._integration_failed(run_id, "integration", head, key)
            head = merge.output["integrated_commit"]
            tests = self.s.operation(
                run_id,
                root,
                "run_tests",
                key,
                {
                    "suite": "integration",
                    "subject": child.spec_name,
                    "commit_sha": head,
                },
            )
            if tests.error:
                return self._halted(
                    f"integration tests could not run: {tests.error.kind}",
                    Status.PAUSED,
                )
            if not tests.output["passed"]:
                return self._integration_failed(run_id, "integration", head, key)
            checkpoint = IntegrationCheckpoint(
                parent_spec_id=root,
                base_commit=base,
                children=current[: index + 1],
                integrated_commit=head,
                evidence_refs=(merge.result_ref, tests.result_ref),
            )
            self.s.record(
                run_id,
                "integration.checkpointed",
                f"{key}:{head}",
                {"checkpoint": checkpoint},
                spec_id=root,
            )
        return {"next": "parent_tests", "candidate": head}

    def _integration_failed(self, run_id, stage: str, candidate: str, key: str) -> dict:
        root = self._root(run_id)
        self.s.record(
            run_id,
            "integration.failed",
            f"{stage}:{key}",
            {"stage": stage, "candidate": candidate},
            spec_id=root,
        )
        return {"next": "diagnose", "failure": {"stage": stage, "candidate": candidate}}

    def _parent_tests(self, run_id: UUID, state: MasterState) -> dict:
        root, candidate = self._root(run_id), state["candidate"]
        recoveries = state.get("recoveries", 0)
        self._stage(run_id, state, f"parent_tests:{candidate}:{recoveries}", Stage.TEST)
        report = self.s.operation(
            run_id,
            root,
            "run_tests",
            f"{candidate}:{recoveries}",
            {
                "suite": "parent",
                "subject": "parent",
                "commit_sha": candidate,
            },
        )
        if report.error:
            return self._halted(
                f"parent tests could not run: {report.error.kind}", Status.PAUSED
            )
        if not report.output["passed"]:
            return self._integration_failed(
                run_id, "parent_tests", candidate, f"{candidate}:{recoveries}"
            )
        return {"next": "deliver"}

    def _diagnose(self, run_id: UUID, state: MasterState) -> dict:
        root, failure = self._root(run_id), state["failure"]
        recoveries = state.get("recoveries", 0)
        key = f"{failure['stage']}:{failure['candidate']}:{recoveries}"
        run = self.s.state(run_id)
        assert run.run is not None
        # shortcut: MG2 replaces this with the attempt it opens while integrating and the
        # failure and evidence it records where the failure happens.
        if failure["stage"] == "delivery":
            self.s.record(
                run_id,
                "integration.failed",
                f"delivery:{key}",
                {"stage": "delivery", "candidate": failure["candidate"]},
                spec_id=root,
            )
        refs = [  # the failing merge, test or check is the root's latest recorded result
            item.result_ref
            for item in run.operations.values()
            if item.spec_id == root and item.result_ref
        ]
        attempt = self.s.start_integration(run_id, root, self._base_commit(run_id))
        report = self.diagnostics.run(
            run_id,
            root,
            failure_stage=failure["stage"],
            commit_sha=failure["candidate"],
            key=key,
            request=DiagnosticRequest(
                diagnosis_id=derive(run_id, "diagnosis", key),
                parent=AttemptIdentity(
                    project_id=run.run.project_id,
                    run_id=run_id,
                    spec_id=root,
                    parent_spec_id=None,
                    attempt_id=attempt.attempt_id,
                ),
                failure_stage=failure["stage"],
                error=ExecutionError(
                    code="integration_failed",
                    message=f"{failure['stage']} failed",
                    kind=ErrorCategory.VALIDATION_FAILURE,
                ),
                candidate_commit=failure["candidate"],
                base_commit=attempt.base_commit,
                evidence_refs=(refs[-1],),
                config_ref=run.pinned_config_ref(),
            ),
            index=LedgerEvidenceIndex(self.s.ledger, run_id),
        )
        self.s.finish_integration(run_id, attempt, Status.FAILED)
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

    def _deliver(self, run_id: UUID, state: MasterState) -> dict:
        root, candidate = self._root(run_id), state["candidate"]
        turn = self._turn(state)
        self.s.move(run_id, root, f"deliver:{turn}", stage=Stage.DELIVER_PR)
        push = self.s.operation(
            run_id, root, "push_branch", turn, {"commit_sha": candidate}
        )
        if push.error:
            return self._halted(f"push unresolved: {push.error.kind}", Status.PAUSED)
        pr = self.s.operation(
            run_id, root, "create_pull_request", turn, {"commit_sha": candidate}
        )
        if pr.error:
            return self._halted(
                f"pull request unresolved: {pr.error.kind}", Status.PAUSED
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
            self.s.move(run_id, root, f"{name}:{turn}", stage=stage)
            result = self.s.operation(
                run_id, root, name, turn, {"commit_sha": candidate}
            )
            if result.error:
                return self._halted(
                    f"required check unavailable: {name}", Status.PAUSED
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
                run_id, waiting, f"wait:{decision.decision_id}", request["reason"]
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
        self.s.run_status(run_id, Status.RUNNING, f"answered:{decision.decision_id}")
        return self.s.gate.consume(run_id, decision.decision_id)

    def _approval(self, run_id: UUID, state: MasterState) -> dict:
        root, candidate = self._root(run_id), state["candidate"]
        turn = self._turn(state)
        self.s.move(run_id, root, f"approval:{turn}", stage=Stage.HUMAN_APPROVAL)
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
            run_id, root, f"decided:{decision.decision_id}", status=Status.RUNNING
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
        self.s.move(run_id, root, f"merge:{candidate}:{approval}", stage=Stage.MERGE)
        if self.s.state(run_id).delivery.merged_sha is None:
            recheck = self.s.operation(
                run_id,
                root,
                "run_ci_checks",
                f"revalidate:{approval}",
                {"commit_sha": candidate},
            )
            if recheck.error:
                return self._halted(
                    "required checks unavailable before merge", Status.PAUSED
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
                self.s.move(
                    run_id, root, f"renew:{approval}", stage=Stage.HUMAN_APPROVAL
                )
                return {"next": "approval"}
            return self._halted(f"merge unresolved: {merge.error.kind}", Status.PAUSED)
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

    def _deploy(self, run_id: UUID, state: MasterState) -> dict:
        root, candidate = self._root(run_id), state["candidate"]
        approval = UUID(state["decision_id"])
        self.s.move(run_id, root, f"deploy:{candidate}:{approval}", stage=Stage.DEPLOY)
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
            self.s.move(run_id, root, f"renew:{approval}", stage=Stage.HUMAN_APPROVAL)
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
            run_id, root, f"done:{candidate}", stage=Stage.DONE, status=Status.COMPLETED
        )
        self.s.notifier(
            run_id=run_id,
            spec_id=root,
            kind="run.completed",
            dedup_key="completed",
            message="Execution completed",
        )
        self.s.run_status(run_id, Status.COMPLETED, "completed")
        return {"next": END}

    def _rework(self, run_id: UUID, state: MasterState) -> dict:
        """Delivery gates share the specification budget; L3 must attribute before charging."""
        root = self._root(run_id)
        if self.s.state(run_id).spec(root).complexity == Complexity.L3:
            return {"next": "diagnose"}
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
                )
            if spec_id == self._root(run_id):
                self.s.move(
                    run_id,
                    spec_id,
                    f"resumed:{decision.decision_id}",
                    status=Status.RUNNING,
                )
        return update

    def _cancel(self, run_id: UUID, spec_id: UUID, key: str) -> dict:
        if (
            self.s.state(run_id).spec(spec_id).status != Status.COMPLETED
        ):  # finished history stays
            self.s.move(run_id, spec_id, f"cancel:{key}", status=Status.CANCELLED)
        if spec_id == self._root(run_id):
            self.s.run_status(
                run_id,
                Status.CANCELLED,
                f"cancel:{key}",
                "Cancelled by a human decision",
            )
            return {"next": END}
        # How cancelling one child propagates is undecided, so the run stays paused.
        return self._halted(
            "a child was cancelled; parent propagation has no approved policy",
            Status.PAUSED,
        )

    def _halted(self, reason: str, status: Status) -> dict:
        return {
            "next": "halt",
            "failure": {"stage": "halt", "reason": reason, "status": status.value},
        }

    def _halt(self, run_id: UUID, state: MasterState) -> dict:
        failure = state["failure"]
        root = self._root(run_id)
        key = f"halt:{state.get('cursor', 0)}"
        self.s.record(
            run_id, "error.detected", key, {"reason": failure["reason"]}, spec_id=root
        )
        status = Status(failure["status"])
        run = self.s.state(run_id)
        if str(root) in run.specs and run.spec(root).status in {
            Status.RUNNING,
            Status.WAITING,
            Status.RETRYING,
        }:
            self.s.move(run_id, root, key, status=status)
        self.s.run_status(run_id, status, key, failure["reason"])
        self.s.notifier(
            run_id=run_id,
            spec_id=root,
            kind="run.halted",
            dedup_key=key,
            message=failure["reason"],
        )
        return {"next": END}
