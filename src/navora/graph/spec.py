"""Spec Execution Graph: (research -> plan ->) build -> review -> tests -> evidence.

An attempt is identified by the authorization that permits it, so re-entering the
graph resumes the same attempt instead of creating or paying for a new one.
"""

from typing import TypedDict
from uuid import UUID

from langgraph.graph import END, START, StateGraph

from navora.contracts.agent import (
    BuilderInput,
    PlannerInput,
    ResearcherInput,
    ReviewerInput,
    ReviewerOutput,
)
from navora.contracts.evidence import (
    EvidenceError,
    EvidenceKind,
    TestEvidence,
    validate_readiness,
)
from navora.contracts.execution import (
    ChildCommit,
    Route,
    SpecAttemptState,
    SpecReadinessState,
    Trigger,
    route,
)
from navora.contracts.handoffs import EntryMode, SpecExecutionRequest
from navora.contracts.identity import AttemptIdentity
from navora.contracts.intake import SpecIntake
from navora.contracts.lifecycle import validate_stage
from navora.contracts.state import (
    AcceptanceCriterion,
    Action,
    Complexity,
    ErrorCategory,
    ExecutionError,
    Record,
    Role,
    Stage,
    Status,
)
from navora.graph.evidence_index import LedgerEvidenceIndex
from navora.graph.handoffs import FailureIntent, accept_spec_result
from navora.graph.services import Services
from navora.identifiers import commit_id, derive
from navora.ledger.store import evidence_ref


class SpecOutcome(Record):
    kind: str  # validated | exhausted | needs_input | halted
    attempt_id: UUID | None = None
    round_key: str | None = None
    reason: str | None = None
    route: str | None = (
        None  # SG08: the `execution.route` a failure took, when it has one
    )


class SpecGraphState(TypedDict, total=False):
    run_id: str
    spec_id: str
    authorization: str
    clarifications: tuple[str, ...]
    attempt_id: str
    artifacts: tuple[str, ...]
    review_ref: str
    outcome: SpecOutcome


def rework_key(attempt_id) -> str:
    return f"rework:{attempt_id}"


def revalidation_key(attempt_id) -> str:
    return f"revalidate:{attempt_id}"


class SpecGraph:
    def __init__(self, services: Services):
        self.s = services
        graph = StateGraph(SpecGraphState)
        for name in ("begin", "research", "plan", "build", "review", "test"):
            graph.add_node(name, getattr(self, f"_{name}"))
        graph.add_edge(START, "begin")
        graph.add_conditional_edges("begin", self._entry, [END, "research", "build"])
        for source, target in (
            ("research", "plan"),
            ("plan", "build"),
            ("build", "review"),
            ("review", "test"),
        ):
            graph.add_conditional_edges(
                source,
                lambda state, target=target: self._next(state, target),
                [END, target, "begin"],
            )
        graph.add_conditional_edges(
            "test", lambda state: self._next(state, END), [END, "begin"]
        )
        self.graph = graph.compile(checkpointer=False)

    def run(
        self,
        run_id: UUID,
        spec_id: UUID,
        *,
        authorization: str = "initial",
        clarifications: tuple[str, ...] = (),
    ) -> SpecOutcome:
        self.s.state(run_id).pinned_config_ref()  # decision 4: refuse, record nothing
        state = self.graph.invoke(
            {
                "run_id": str(run_id),
                "spec_id": str(spec_id),
                "authorization": authorization,
                "clarifications": tuple(clarifications),
            },
            {"recursion_limit": 200},
        )
        return state["outcome"]

    @staticmethod
    def _next(state: SpecGraphState, target: str) -> str:
        if state.get("outcome") is not None:
            return END
        # A failed gate with authorized rework clears the attempt and starts again.
        return "begin" if state.get("attempt_id") == "" else target

    def _entry(self, state: SpecGraphState) -> str:
        if state.get("outcome") is not None:
            return END
        run = self.s.state(state["run_id"])
        spec = run.spec(state["spec_id"])
        first = run.attempts[state["attempt_id"]].number == 1
        return "research" if first and spec.complexity == Complexity.L2 else "build"

    def _begin(self, state: SpecGraphState) -> dict:
        run_id, spec_id = UUID(state["run_id"]), UUID(state["spec_id"])
        authorization = state["authorization"]
        while True:  # walk to the newest attempt, then past anything already reworked
            run = self.s.state(run_id)
            attempt_id = derive(run_id, "attempt", spec_id, authorization)
            attempt = run.attempts.get(str(attempt_id))
            if attempt is None:
                break
            latest = run.attempts_for(spec_id)[-1]
            if attempt.attempt_id != latest.attempt_id:
                authorization = latest.permit
            elif attempt.status == Status.FAILED:
                if rework_key(attempt_id) not in run.reservations:
                    return {"outcome": self._failed(run_id, attempt)}
                authorization = rework_key(attempt_id)
            elif attempt.status == Status.COMPLETED:
                readiness = run.readiness[str(spec_id)]
                if readiness.attempt_id != attempt_id:
                    # Interrupted between finishing and recording readiness: F8, re-verify first.
                    if stop := self._recover(run_id, spec_id, attempt):
                        return {"outcome": stop}
                    run = self.s.state(run_id)
                    readiness = run.readiness[str(spec_id)]
                    if readiness.attempt_id != attempt_id:
                        return {"outcome": self._unverified(attempt, "no readiness")}
                if readiness.ready:
                    # ... or between readiness and the child's final status transition.
                    self._finish_child(run_id, spec_id, attempt_id)
                    return {
                        "outcome": SpecOutcome(kind="validated", attempt_id=attempt_id)
                    }
                reworked = next(
                    (
                        key
                        for key in (
                            revalidation_key(attempt_id),
                            rework_key(attempt_id),
                        )
                        if key in run.reservations
                        and run.reservations[key].covers(spec_id)
                    ),
                    None,
                )
                if reworked:
                    authorization = reworked
                elif outcome := self._revalidate(run_id, spec_id, attempt):
                    return {"outcome": outcome}
            else:
                break
        if attempt is None:
            reservation = run.reservations.get(authorization)
            if (
                authorization == "initial"
                and run.spec(spec_id).complexity == Complexity.L3
            ):
                return {
                    "outcome": SpecOutcome(
                        kind="halted",
                        reason="An L3 specification is decomposed, not executed as a leaf",
                    )
                }
            if authorization != "initial" and (
                reservation is None or not reservation.covers(spec_id)
            ):
                return {
                    "outcome": SpecOutcome(
                        kind="halted", reason="Rework was not authorized for this scope"
                    )
                }
            granted = reservation and any(
                charge.scope_id == spec_id and charge.grant_id
                for charge in reservation.charges
            )
            trigger = (
                Trigger.HUMAN_AUTHORIZED_REWORK
                if granted
                else Trigger.AUTOMATIC_REWORK if reservation else Trigger.INITIAL
            )
            self.s.record(
                run_id,
                "attempt.started",
                str(attempt_id),
                {"attempt_id": attempt_id, "trigger": trigger, "permit": authorization},
                spec_id=spec_id,
            )
        else:
            self.s.move(
                run_id,
                spec_id,
                f"resume:{attempt_id}:{len(state['clarifications'])}",
                status=Status.RUNNING,
            )
        return {"attempt_id": str(attempt_id), "authorization": authorization}

    @staticmethod
    def _unverified(attempt: SpecAttemptState, why: str) -> SpecOutcome:
        return SpecOutcome(
            kind="halted",
            attempt_id=attempt.attempt_id,
            reason=f"The completed attempt's evidence cannot be verified: {why}",
        )

    def _recover(
        self, run_id: UUID, spec_id: UUID, attempt: SpecAttemptState
    ) -> SpecOutcome | None:
        """A completed attempt without readiness is granted only after its stored evidence verifies.

        The same `_accept` path as a fresh attempt runs over the recorded runner and
        review results; a legacy attempt whose evidence cannot be verified halts.
        """
        if self.s.policy.factory.tests is None:
            return self._unverified(
                attempt, "the pinned configuration has no test policy"
            )
        index = LedgerEvidenceIndex(self.s.ledger, run_id)
        test_ref = next(
            (
                ref
                for ref in attempt.evidence_refs
                if (found := index.resolve(ref)) and found.kind == EvidenceKind.TEST
            ),
            None,
        )
        if attempt.commit_sha is None or test_ref is None:
            return self._unverified(attempt, "no recorded commit or runner report")
        ready = self._accept(
            {
                "run_id": str(run_id),
                "spec_id": str(spec_id),
                "attempt_id": str(attempt.attempt_id),
            },
            attempt.commit_sha,
            test_ref,
        )
        if isinstance(ready, FailureIntent):
            return self._unverified(attempt, ready.error.message)
        if tuple(ready.evidence_refs) != tuple(attempt.evidence_refs):
            return self._unverified(attempt, "the stored references differ")
        self.s.record(
            run_id,
            "readiness.granted",
            str(attempt.attempt_id),
            {"attempt_id": attempt.attempt_id},
            spec_id=spec_id,
        )
        return None

    def _finish_child(self, run_id: UUID, spec_id: UUID, attempt_id: UUID) -> None:
        """A child ends COMPLETED once ready; recorded once, so repeating it is harmless."""
        if self.s.state(run_id).spec(spec_id).parent_spec_id is not None:
            self.s.move(run_id, spec_id, f"{attempt_id}:ready", status=Status.COMPLETED)

    def _revalidate(
        self, run_id: UUID, spec_id: UUID, attempt: SpecAttemptState
    ) -> SpecOutcome | None:
        """Re-test an unchanged commit whose dependency changed. `None` means rework was reserved.

        No model runs and no retry is spent unless the tests fail, which is then an
        ordinary failure of this specification's own gate.
        """
        run = self.s.state(run_id)
        readiness = run.readiness[str(spec_id)]
        attempt_id = attempt.attempt_id
        reason = "Revalidation against changed dependencies failed"
        exhausted = SpecOutcome(
            kind="exhausted",
            attempt_id=attempt_id,
            round_key=revalidation_key(attempt_id),
            reason=reason,
        )
        failure = f"revalidation:{attempt_id}"
        if readiness.needs_revalidation:
            key = f"{attempt_id}:{readiness.revision}"
            report = self.s.operation(
                run_id,
                spec_id,
                "run_tests",
                revalidation_key(key),
                {
                    "suite": "unit",
                    "subject": run.spec(spec_id).spec_name,
                    "commit_sha": attempt.commit_sha,
                    "validation_revision": readiness.revision,
                    "attempt_id": str(attempt_id),
                },
            )
            if report.error:
                return SpecOutcome(
                    kind="halted",
                    attempt_id=attempt_id,
                    reason=report.error.message,
                    route=route(report.error),
                )
            try:  # O-10: readiness is only ever built by `validate_readiness`
                index = LedgerEvidenceIndex(self.s.ledger, run_id)
                test = self._test_evidence(index, report.result_ref)
                if test.passed:
                    review_ref = next(
                        ref
                        for ref in attempt.evidence_refs
                        if (found := index.resolve(ref))
                        and found.kind == EvidenceKind.REVIEW
                    )
                    self._ready(
                        run,
                        index,
                        attempt,
                        test,
                        index.review_evidence(review_ref),
                        readiness.revision + 1,
                    )
            except (EvidenceError, StopIteration) as error:
                return SpecOutcome(
                    kind="halted",
                    attempt_id=attempt_id,
                    reason=f"evidence rejected: {error}",
                )
            if test.passed:
                self.s.record(
                    run_id,
                    "readiness.granted",
                    revalidation_key(key),
                    {
                        "attempt_id": attempt_id,
                        "evidence_ref": report.result_ref,
                    },
                    spec_id=spec_id,
                )
                return SpecOutcome(kind="validated", attempt_id=attempt_id)
            self.s.record(
                run_id,
                "readiness.invalidated",
                failure,
                {"reason": reason},
                spec_id=spec_id,
            )
        elif self.s.ledger.find(run_id, "readiness.invalidated", failure) is None:
            return (
                exhausted  # withdrawn elsewhere: only that route may reserve its rework
            )
        if (
            self.s.retries.reserve(run_id, revalidation_key(attempt_id), (spec_id,))
            is None
        ):
            return exhausted
        return None

    def _invoke(
        self, state, role: Role, payload, stage: Stage
    ) -> tuple[object, dict | None]:
        """Run a role; a technical or model failure never becomes specification rework."""
        run_id, spec_id = UUID(state["run_id"]), UUID(state["spec_id"])
        attempt_id = state["attempt_id"]
        if halted := self._enter(state, stage):
            return None, halted
        result = self.s.agent(
            run_id,
            spec_id,
            role,
            payload,
            f"{attempt_id}:{role.value}",
            stage=stage,
            clarifications=state["clarifications"],
        )
        if result.error is None:
            return result.output, None
        return None, self._stop(
            state,
            result.error,
            f"{role.value}: {result.error.kind}: {result.error.message}",
            stage.value.lower(),
            f"{attempt_id}:{role.value}:{result.identity.execution_id}",
        )

    def _stop(
        self, state, error: ExecutionError, reason: str, stage: str, asked: str
    ) -> dict:
        """SG08: a failed role or runner goes where `execution.route` sends its category.

        Rework only for a defect, a question for missing information, an open attempt
        for a spent runtime retry or an uncertain effect (resuming repeats the same
        operation, which the engine reconciles), and a closed technical halt otherwise.
        """
        path, attempt_id = route(error), state["attempt_id"]
        if path == Route.CLARIFY:
            outcome = SpecOutcome(
                kind="needs_input",
                attempt_id=attempt_id,
                round_key=asked,
                reason=error.message,
            )
        elif path == Route.SPEC_REWORK:
            return self._gate_failed(state, stage)
        elif path in {Route.RUNTIME_RETRY, Route.RECONCILE}:
            outcome = SpecOutcome(
                kind="halted", attempt_id=attempt_id, reason=reason, route=path
            )
        else:
            return self._halt(state, reason, path)
        return {"outcome": outcome}

    def _enter(self, state, stage: Stage) -> dict | None:
        """Move to a stage only along the lifecycle path; only authorized rework may go back."""
        run_id, spec_id, attempt_id = (
            state["run_id"],
            state["spec_id"],
            state["attempt_id"],
        )
        run = self.s.state(run_id)
        key = f"{attempt_id}:{stage}"
        if (
            self.s.ledger.find(UUID(run_id), "spec.transitioned", f"{spec_id}:{key}")
            is None
        ):
            try:
                validate_stage(
                    run.spec(spec_id),
                    stage,
                    authorized_rework=run.attempts[attempt_id].permit != "initial",
                )
            except ValueError as error:
                return self._halt(state, str(error))
        self.s.move(UUID(run_id), UUID(spec_id), key, stage=stage)
        return None

    def _halt(self, state, reason: str, path: Route | None = None) -> dict:
        run_id, spec_id = UUID(state["run_id"]), UUID(state["spec_id"])
        attempt_id = state["attempt_id"]
        self.s.record(
            run_id,
            "attempt.finished",
            attempt_id,
            {
                "attempt_id": attempt_id,
                "status": Status.FAILED,
                "failure_stage": "technical",
            },
            spec_id=spec_id,
        )
        self.s.record(
            run_id,
            "error.detected",
            attempt_id,
            {"reason": reason, **({"route": path} if path else {})},
            spec_id=spec_id,
        )
        return {
            "outcome": SpecOutcome(
                kind="halted", attempt_id=attempt_id, reason=reason, route=path
            )
        }

    def _failed(self, run_id: UUID, attempt: SpecAttemptState) -> SpecOutcome:
        if attempt.failure_stage == "technical":
            event = self.s.ledger.find(
                run_id, "error.detected", str(attempt.attempt_id)
            )
            if event is None:  # crashed between `attempt.finished` and its cause
                event = self.s.record(
                    run_id,
                    "error.detected",
                    str(attempt.attempt_id),
                    {"reason": "Technical failure; its cause was not recorded"},
                    spec_id=attempt.spec_id,
                )
            return SpecOutcome(
                kind="halted",
                attempt_id=attempt.attempt_id,
                reason=str(event.data["reason"]),
                route=str(event.data["route"]) if "route" in event.data else None,
            )
        return SpecOutcome(
            kind="exhausted",
            attempt_id=attempt.attempt_id,
            round_key=rework_key(attempt.attempt_id),
            reason=f"{attempt.failure_stage} failed and no retry is authorized",
        )

    def _specification(self, state) -> tuple[str, tuple[str, ...], tuple[str, ...]]:
        run = self.s.state(state["run_id"])
        child = run.child_specs.get(state["spec_id"])
        intake = run.intake
        constraints = (*intake.requirement_texts, *intake.constraint_texts)
        if child:
            return (
                child.specification,
                child.acceptance_criteria or intake.criterion_texts,
                constraints,
            )
        return intake.objective, intake.criterion_texts, constraints

    def _output(self, state, role: Role):
        """The latest validated output of a role for this specification: clean data, no conversation."""
        run = self.s.state(state["run_id"])
        found = [
            result
            for result in run.results.values()
            if str(result.identity.spec_id) == state["spec_id"]
            and result.role == role
            and result.output
        ]
        return found[-1].output if found else None

    def _research(self, state: SpecGraphState) -> dict:
        objective, _, requirements = self._specification(state)
        _, stop = self._invoke(
            state,
            Role.RESEARCHER,
            ResearcherInput(
                research_queries=(objective,),
                constraints=requirements,
            ),
            Stage.RESEARCH,
        )
        return stop or {}

    def _plan(self, state: SpecGraphState) -> dict:
        objective, _, requirements = self._specification(state)
        research = self._output(state, Role.RESEARCHER)
        _, stop = self._invoke(
            state,
            Role.PLANNER,
            PlannerInput(
                objective=objective,
                research_findings=research.findings if research else (),
                constraints=requirements,
            ),
            Stage.PLAN,
        )
        return stop or {}

    def _build(self, state: SpecGraphState) -> dict:
        objective, criteria, requirements = self._specification(state)
        run = self.s.state(state["run_id"])
        attempt = run.attempts[state["attempt_id"]]
        context, feedback = [
            *requirements,
            *(f"Accept when: {item}" for item in criteria),
        ], ()
        plan = self._output(state, Role.PLANNER)
        if plan is None and run.spec(state["spec_id"]).complexity == Complexity.L2:
            return self._halt(state, "Builder requires this specification's plan")
        if plan:
            context += [f"Step: {step.objective}" for step in plan.steps]
        earlier = [
            item
            for item in run.attempts_for(attempt.spec_id)
            if item.number < attempt.number
        ]
        if earlier:
            context.append(
                f"Previous attempt failed at: {earlier[-1].failure_stage or 'delivery'}"
            )
            review = self._output(state, Role.REVIEWER)
            feedback = review.critique if review else ()
        context += [
            f"Human instructions: {item.instructions}"
            for item in run.decisions.values()
            if item.spec_id == attempt.spec_id
            and item.instructions
            and item.selected_action in {Action.RETURN_TO_BUILDER, Action.REJECT}
        ]
        output, stop = self._invoke(
            state,
            Role.BUILDER,
            BuilderInput(
                step_specification=objective,
                relevant_context=tuple(context),
                review_feedback=feedback,
            ),
            Stage.BUILD,
        )
        return stop or {"artifacts": output.artifacts}

    def _review(self, state: SpecGraphState) -> dict:
        objective, criteria, _ = self._specification(state)
        output, stop = self._invoke(
            state,
            Role.REVIEWER,
            ReviewerInput(
                artifacts=state["artifacts"],
                success_criteria=criteria,
                original_objective=objective,
            ),
            Stage.REVIEW,
        )
        if stop:
            return stop
        if not output.passed:
            return self._gate_failed(state, "review")
        return {}

    def _test(self, state: SpecGraphState) -> dict:
        run_id, spec_id = UUID(state["run_id"]), UUID(state["spec_id"])
        attempt_id = state["attempt_id"]
        if halted := self._enter(state, Stage.TEST):
            return halted
        if self.s.policy.factory.tests is None:  # no deterministic tests, no readiness
            return self._halt(state, "The pinned configuration has no test policy")
        spec = self.s.state(run_id).spec(spec_id)
        sha = commit_id(attempt_id)
        report = self.s.operation(
            run_id,
            spec_id,
            "run_tests",
            attempt_id,
            {
                # a parent's rework attempt is gated by the parent suite (O-10)
                "suite": "parent" if spec.complexity == Complexity.L3 else "unit",
                "subject": spec.spec_name,
                "commit_sha": sha,
                "attempt_id": attempt_id,
            },
        )
        if report.error:
            return self._stop(
                state,
                report.error,
                f"tests could not run: {report.error.message}",
                "tests",
                f"{attempt_id}:tests:{report.error.code}",
            )
        try:
            test = self._test_evidence(
                LedgerEvidenceIndex(self.s.ledger, run_id), report.result_ref
            )
        except EvidenceError as error:
            return self._halt(state, f"evidence rejected: {error}")
        if not test.passed:
            return self._gate_failed(state, "tests", (report.result_ref,))
        ready = self._accept(state, sha, report.result_ref)
        if isinstance(ready, FailureIntent):
            return self._halt(state, f"evidence rejected: {ready.error.message}")
        self.s.record(
            run_id,
            "attempt.finished",
            attempt_id,
            {
                "attempt_id": attempt_id,
                "status": Status.COMPLETED,
                "commit_sha": sha,
                "artifact_refs": state["artifacts"],
                "evidence_refs": ready.evidence_refs,
            },
            spec_id=spec_id,
        )
        self.s.record(
            run_id,
            "readiness.granted",
            attempt_id,
            {"attempt_id": attempt_id},
            spec_id=spec_id,
        )
        self._finish_child(run_id, spec_id, UUID(attempt_id))
        return {"outcome": SpecOutcome(kind="validated", attempt_id=attempt_id)}

    def _test_evidence(self, index: LedgerEvidenceIndex, ref) -> TestEvidence:
        """Outcomes come from the runner's recorded report under the pinned test policy."""
        return index.test_evidence(str(ref), self.s.policy)

    def _agent_ref(self, run, attempt_id, role: Role) -> str | None:
        """This attempt's own result of a role; an unapproving Reviewer is no evidence."""
        task = derive(run.run.run_id, "task", f"{attempt_id}:{role.value}")
        found = [
            item
            for item in run.results.values()
            if item.identity.task_id == task
            and item.error is None
            and (
                role != Role.REVIEWER
                or isinstance(item.output, ReviewerOutput)
                and item.output.passed
            )
        ]
        return (
            run.executions[str(found[-1].identity.execution_id)].result_ref
            if found
            else None
        )

    def _rebuilt_after_review(self, run_id: UUID, attempt_id: UUID, review_ref: str):
        """SG06: a Builder that ran again after the review makes the reviewed commit stale.

        One attempt owns one build; new work after approval needs a new attempt, whose
        evidence is bound to its own commit.
        """
        task = str(derive(run_id, "task", f"{attempt_id}:{Role.BUILDER.value}"))
        events = self.s.ledger.events(run_id)
        reviewed = next(
            event.sequence
            for event in events
            if event.type == "agent.completed"
            and event.data["result_ref"] == review_ref
        )
        return any(
            event.type == "agent.started"
            and event.data["task_id"] == task
            and event.sequence > reviewed
            for event in events
        )

    def _identity(self, run, spec_id, attempt_id) -> AttemptIdentity:
        spec = run.spec(spec_id)
        return AttemptIdentity(
            project_id=run.run.project_id,
            run_id=run.run.run_id,
            spec_id=spec_id,
            parent_spec_id=spec.parent_spec_id,
            attempt_id=attempt_id,
        )

    def _ready(self, run, index, attempt, test, review, revision):
        """The only way readiness is built (O-10): dependencies come from their readiness records."""
        spec_id = attempt.spec_id
        child = run.child_specs.get(str(spec_id))
        needs = child.dependency_ids if child else ()
        deps = tuple(run.readiness[str(item)] for item in needs)
        return validate_readiness(
            identity=self._identity(run, spec_id, attempt.attempt_id),
            spec=run.spec(spec_id),
            attempt=attempt,
            test=test,
            config_ref=run.pinned_config_ref(),
            workspace_ref=str(self.s.workspaces / str(spec_id)),
            index=index,
            validated_at=self.s.ledger.clock(),
            review=review,
            dependency_ids=needs,
            dependencies=deps,
            built_on=tuple(
                ChildCommit(
                    spec_id=item.spec_id,
                    attempt_id=item.attempt_id,
                    commit_sha=item.commit_sha,
                )
                for item in deps
                if item.ready
            ),
            revision=revision,
        )

    def _accept(self, state, sha: str, test_ref) -> SpecReadinessState | FailureIntent:
        """SG-N07: the attempt's results pass `accept_spec_result` and then `validate_readiness`.

        Builder, Reviewer and runner records come from the ledger's index; nothing a
        model or the Builder claims is an input. Any failed gate is a `FailureIntent`.
        """
        try:
            return self._validated(state, sha, test_ref)
        except EvidenceError as error:
            failure = ExecutionError(
                code="handoff_rejected",
                message=str(error),
                kind=ErrorCategory.AUTHORIZATION_DENIED,
            )
            return FailureIntent(error=failure, route=route(failure))

    def _validated(self, state, sha: str, test_ref) -> SpecReadinessState:
        index = LedgerEvidenceIndex(self.s.ledger, UUID(state["run_id"]))
        test = self._test_evidence(index, test_ref)
        run_id, spec_id = UUID(state["run_id"]), UUID(state["spec_id"])
        attempt_id = UUID(state["attempt_id"])
        run = self.s.state(run_id)
        attempt = run.attempts[state["attempt_id"]]
        refs = {
            EvidenceKind.ARTIFACT: self._agent_ref(run, attempt_id, Role.BUILDER),
            EvidenceKind.REVIEW: self._agent_ref(run, attempt_id, Role.REVIEWER),
            EvidenceKind.TEST: str(test_ref),
        }
        if not refs[EvidenceKind.REVIEW]:
            raise EvidenceError("Independent review is required")
        if self._rebuilt_after_review(
            run_id, attempt_id, str(refs[EvidenceKind.REVIEW])
        ):
            raise EvidenceError("The implementation changed after it was reviewed")
        identity = self._identity(run, spec_id, attempt_id)
        rework = attempt.permit != "initial"
        request = SpecExecutionRequest(
            identity=identity,
            spec=run.spec(spec_id),
            spec_revision=evidence_ref(self._specification(state)),
            entry_mode=EntryMode.REWORK if rework else EntryMode.INITIAL,
            workspace_ref=str(self.s.workspaces / str(spec_id)),
            acceptance_criteria=self._criteria(state),
            config_ref=run.pinned_config_ref(),
            authorization_ref=attempt.permit if rework else None,
        )
        accepted = accept_spec_result(
            {
                "identity": identity,
                "status": Status.COMPLETED,
                "commit_sha": sha,
                **{
                    name: tuple(filter(None, (refs[kind],)))
                    for name, kind in (
                        ("artifact_refs", EvidenceKind.ARTIFACT),
                        ("review_evidence_refs", EvidenceKind.REVIEW),
                        ("test_evidence_refs", EvidenceKind.TEST),
                    )
                },
            },
            request=request,
            current_attempt_id=run.attempts_for(spec_id)[-1].attempt_id,
            index=index,
        )
        if isinstance(accepted, FailureIntent):
            raise EvidenceError(accepted.error.message)
        review = index.review_evidence(str(refs[EvidenceKind.REVIEW]))
        done = attempt.model_copy(
            update={"status": Status.COMPLETED, "commit_sha": sha}
        )
        ready = self._ready(
            run, index, done, test, review, run.readiness[str(spec_id)].revision + 1
        )
        # Every required test cites the one runner report: keep each reference once.
        return ready.model_copy(
            update={"evidence_refs": tuple(dict.fromkeys(ready.evidence_refs))}
        )

    def _criteria(self, state) -> tuple[AcceptanceCriterion, ...]:
        """The typed criteria of the intake; a child gets those its plan assigned it. Never invented."""
        run = self.s.state(state["run_id"])
        if not isinstance(run.intake, SpecIntake):
            raise EvidenceError("Typed acceptance criteria are required")
        child = run.child_specs.get(state["spec_id"])
        if child is None:
            return run.intake.acceptance_criteria
        chosen = tuple(
            item
            for item in run.intake.acceptance_criteria
            if item.key in child.criterion_keys
        )
        if not chosen or len(chosen) != len(set(child.criterion_keys)):
            raise EvidenceError(
                "The child specification has no typed acceptance criteria"
            )
        return chosen

    def _gate_failed(self, state, stage: str, evidence: tuple[str, ...] = ()) -> dict:
        run_id, spec_id = UUID(state["run_id"]), UUID(state["spec_id"])
        attempt_id = state["attempt_id"]
        self.s.record(
            run_id,
            "attempt.finished",
            attempt_id,
            {
                "attempt_id": attempt_id,
                "status": Status.FAILED,
                "failure_stage": stage,
                "evidence_refs": evidence,
            },
            spec_id=spec_id,
        )
        key = rework_key(attempt_id)
        if self.s.retries.reserve(run_id, key, (spec_id,)) is None:
            return {
                "outcome": self._failed(
                    run_id, self.s.state(run_id).attempts[attempt_id]
                )
            }
        self.s.move(run_id, spec_id, f"{key}:retrying", status=Status.RETRYING)
        return {"authorization": key, "attempt_id": "", "clarifications": ()}
