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
)
from navora.contracts.execution import SpecAttemptState, Trigger
from navora.contracts.state import (
    Action,
    Complexity,
    ErrorCategory,
    Record,
    Role,
    Stage,
    Status,
)
from navora.graph.services import Services
from navora.identifiers import commit_id, derive


class SpecOutcome(Record):
    kind: str  # validated | exhausted | needs_input | halted
    attempt_id: UUID | None = None
    round_key: str | None = None
    reason: str | None = None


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
                if (
                    readiness.attempt_id != attempt_id
                ):  # interrupted between finishing and recording it
                    self.s.record(
                        run_id,
                        "readiness.granted",
                        str(attempt_id),
                        {"attempt_id": attempt_id},
                        spec_id=spec_id,
                    )
                if readiness.attempt_id != attempt_id or readiness.ready:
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
                },
            )
            if report.error:
                return SpecOutcome(
                    kind="halted", attempt_id=attempt_id, reason=report.error.message
                )
            if report.output["passed"]:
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
        self.s.move(run_id, spec_id, f"{attempt_id}:{stage}", stage=stage)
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
        if result.error.kind == ErrorCategory.MISSING_INFORMATION:
            asked = f"{attempt_id}:{role.value}:{result.identity.execution_id}"
            return None, {
                "outcome": SpecOutcome(
                    kind="needs_input",
                    attempt_id=attempt_id,
                    round_key=asked,
                    reason=result.error.message,
                )
            }
        return None, self._halt(
            state, f"{role.value}: {result.error.kind}: {result.error.message}"
        )

    def _halt(self, state, reason: str) -> dict:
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
            run_id, "error.detected", attempt_id, {"reason": reason}, spec_id=spec_id
        )
        return {
            "outcome": SpecOutcome(kind="halted", attempt_id=attempt_id, reason=reason)
        }

    def _failed(self, run_id: UUID, attempt: SpecAttemptState) -> SpecOutcome:
        if attempt.failure_stage == "technical":
            event = self.s.ledger.find(
                run_id, "error.detected", str(attempt.attempt_id)
            )
            return SpecOutcome(
                kind="halted",
                attempt_id=attempt.attempt_id,
                reason=event.data["reason"],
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
        if plan := self._output(state, Role.PLANNER):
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
        self.s.move(run_id, spec_id, f"{attempt_id}:{Stage.TEST}", stage=Stage.TEST)
        spec = self.s.state(run_id).spec(spec_id)
        sha = commit_id(attempt_id)
        report = self.s.operation(
            run_id,
            spec_id,
            "run_tests",
            attempt_id,
            {
                "suite": "unit",
                "subject": spec.spec_name,
                "commit_sha": sha,
            },
        )
        if report.error:
            return self._halt(state, f"tests could not run: {report.error.message}")
        if not report.output["passed"]:
            return self._gate_failed(state, "tests", (report.result_ref,))
        self.s.record(
            run_id,
            "attempt.finished",
            attempt_id,
            {
                "attempt_id": attempt_id,
                "status": Status.COMPLETED,
                "commit_sha": sha,
                "artifact_refs": state["artifacts"],
                "evidence_refs": [report.result_ref],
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
        if spec.parent_spec_id is not None:
            self.s.move(run_id, spec_id, f"{attempt_id}:ready", status=Status.COMPLETED)
        return {"outcome": SpecOutcome(kind="validated", attempt_id=attempt_id)}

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
