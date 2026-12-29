"""Spec Execution Graph: (research -> plan ->) build -> review -> tests -> evidence.

An attempt is identified by the authorization that permits it, so re-entering the
graph resumes the same attempt instead of creating or paying for a new one.
"""

from typing import TypedDict
from uuid import UUID

from langgraph._internal._constants import CONFIG_KEY_DURABILITY
from langgraph.graph import END, START, StateGraph
from langsmith import tracing_context
from pydantic import ValidationError

from navora.contracts.agent import (
    AgentResult,
    BuilderInput,
    BuilderOutput,
    DependencyVersion,
    PlannerInput,
    PlannerOutput,
    ResearcherInput,
    ResearcherOutput,
    ReviewerInput,
    ReviewerOutput,
)
from navora.contracts.budgets import specification_budget
from navora.contracts.evidence import (
    EvidenceError,
    EvidenceKind,
    TestEvidence,
    validate_readiness,
)
from navora.contracts.execution import (
    ROUTES,
    ChildCommit,
    Route,
    SpecAttemptState,
    SpecReadinessState,
    Trigger,
    route,
)
from navora.contracts.handoffs import (
    EntryMode,
    SpecExecutionRequest,
    SpecExecutionResult,
)
from navora.contracts.identity import AttemptIdentity
from navora.contracts.intake import SpecIntake
from navora.contracts.lifecycle import Cause, validate_stage
from navora.contracts.model import MODEL_OUTCOME_UNVERIFIED
from navora.contracts.planning import NormalizedPlan, PlanError, normalize_plan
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
from navora.graph.channels import SpecExecutionState, validate_channels
from navora.graph.evidence_index import LedgerEvidenceIndex
from navora.graph.handoffs import FailureIntent, accept_spec_result
from navora.graph.services import Services
from navora.identifiers import commit_id, derive
from navora.ledger.store import IntegrityFailure, evidence_ref


class SpecOutcome(Record):
    kind: str  # validated | exhausted | needs_input | halted
    attempt_id: UUID | None = None
    round_key: str | None = None
    reason: str | None = None
    model_pause: bool = False
    model_hold: ExecutionError | None = None
    route: Route | None = (
        None  # SG08: the `execution.route` a failure took, when it has one
    )
    # MG03: the request the attempt executed and its result; the receiver accepts the result
    request: SpecExecutionRequest | None = None
    result: SpecExecutionResult | None = None


class SpecGraphState(TypedDict, total=False):
    run_id: str
    spec_id: str
    authorization: str
    clarifications: tuple[str, ...]
    dependencies: tuple[ChildCommit, ...]  # the prerequisite versions Master supplied
    attempt_id: str
    request: SpecExecutionRequest
    research_ref: str | None  # exact refs of this attempt's results (SG04)
    plan_ref: str | None
    artifact_refs: tuple[str, ...]
    artifacts: tuple[str, ...]
    review_ref: str
    outcome: SpecOutcome


def _why(error: Exception) -> str:
    """Fixed text for a rejected request; validation errors never echo their input."""
    return str(error) if isinstance(error, EvidenceError) else "The request is invalid"


def current_versions(run, needs) -> tuple[ChildCommit, ...]:
    """IG03: the current version of each ready prerequisite, from its readiness record."""
    return tuple(
        ChildCommit.model_validate(
            run.readiness[str(item)].model_dump(
                include={"spec_id", "attempt_id", "commit_sha"}
            )
        )
        for item in needs
        if run.readiness[str(item)].ready
    )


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

    @tracing_context(enabled=False)  # as in Runtime: no live tracing
    def run(
        self,
        run_id: UUID,
        spec_id: UUID,
        *,
        authorization: str = "initial",
        clarifications: tuple[str, ...] = (),
        dependencies: tuple[ChildCommit, ...] | None = None,
    ) -> SpecOutcome:
        """Run or resume one attempt; the outcome carries its request and typed result.

        `dependencies` is the prerequisite snapshot Master derived from current readiness;
        a direct caller that gives none is held to the current readiness instead.
        """
        self.s.state(run_id).pinned_config_ref()  # decision 4: refuse, record nothing
        state = self.graph.invoke(
            {
                "run_id": str(run_id),
                "spec_id": str(spec_id),
                "authorization": authorization,
                "clarifications": tuple(clarifications),
                **(
                    {"dependencies": tuple(dependencies)}
                    if dependencies is not None
                    else {}
                ),
            },
            {
                "recursion_limit": 200,
                "configurable": {CONFIG_KEY_DURABILITY: "async"},
            },
        )
        return self._handoff(run_id, spec_id, state["outcome"], state.get("request"))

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
        attempt = run.attempts[state["attempt_id"]]
        earlier = [
            item
            for item in run.attempts_for(spec.spec_id)
            if item.number < attempt.number
        ]
        # A plan made before a revision no longer covers the specification.
        replan = not earlier or any(
            item.resolved_at >= earlier[-1].started_at
            for item in self._revisions(state)
        )
        return "research" if replan and spec.complexity == Complexity.L2 else "build"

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
                key = rework_key(attempt_id)
                # A crash between a failed gate and its reservation still owes the charge.
                if key not in run.reservations and (
                    attempt.failure_stage == "technical"
                    or self.s.retries.reserve(run_id, key, (spec_id,)) is None
                ):
                    return {"outcome": self._failed(run_id, attempt)}
                authorization = key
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
            try:  # MG03, IG03: the request is fixed, and its snapshot verified, before dispatch
                request = self._request(
                    run, spec_id, attempt_id, authorization, state.get("dependencies")
                )
            except (EvidenceError, ValidationError) as error:
                return {"outcome": SpecOutcome(kind="halted", reason=_why(error))}
            self.s.record(
                run_id,
                "attempt.started",
                str(attempt_id),
                {
                    "attempt_id": attempt_id,
                    "trigger": trigger,
                    "permit": authorization,
                    "request_ref": evidence_ref(request),
                },
                spec_id=spec_id,
                evidence=(request,),
            )
        else:
            try:
                request = self._request_of(run_id, spec_id, attempt)
                self._verify_dependencies(
                    run, spec_id, request.dependency_versions, state.get("dependencies")
                )
            except EvidenceError as error:
                return {"outcome": self._unverified(attempt, str(error))}
            self.s.move(
                run_id,
                spec_id,
                f"resume:{attempt_id}:{len(state['clarifications'])}",
                status=Status.RUNNING,
                cause=(
                    Cause.DECISION_RESOLVED
                    if state["clarifications"]
                    else Cause.RECONCILIATION
                ),
            )
        return {
            "attempt_id": str(attempt_id),
            "authorization": authorization,
            "request": request,
            "research_ref": None,
            "plan_ref": None,
            "artifact_refs": (),
        }

    def _request(
        self, run, spec_id, attempt_id, permit: str, supplied
    ) -> SpecExecutionRequest:
        """Identity, revision, workspace, criteria, configuration and prerequisites of one attempt."""
        state = {"run_id": str(run.run.run_id), "spec_id": str(spec_id)}
        rework = permit != "initial"
        child = run.child_specs.get(str(spec_id))
        current = current_versions(run, child.dependency_ids if child else ())
        snapshot = current if supplied is None else tuple(supplied)
        self._verify_dependencies(run, spec_id, snapshot, supplied)
        return SpecExecutionRequest(
            identity=self._identity(run, spec_id, attempt_id),
            spec=run.spec(spec_id),
            spec_revision=evidence_ref(self._specification(state)),
            entry_mode=EntryMode.REWORK if rework else EntryMode.INITIAL,
            workspace_ref=str(self.s.workspaces / str(spec_id)),
            acceptance_criteria=self._criteria(state),
            config_ref=run.pinned_config_ref(),
            authorization_ref=permit if rework else None,
            dependency_versions=snapshot,
        )

    def _verify_dependencies(self, run, spec_id, snapshot, supplied) -> None:
        """IG03: exactly the declared prerequisites, each at its current ready version."""
        child = run.child_specs.get(str(spec_id))
        needs = child.dependency_ids if child else ()
        if supplied is not None and tuple(supplied) != tuple(snapshot):
            raise EvidenceError("The prerequisite versions differ from those supplied")
        if {item.spec_id for item in snapshot} != set(needs) or set(snapshot) != set(
            current_versions(run, needs)
        ):
            raise EvidenceError(
                "The prerequisite versions are not the current ready versions"
            )

    def _request_of(self, run_id, spec_id, attempt) -> SpecExecutionRequest:
        """The request recorded when the attempt started.

        An older attempt recorded none: it is rebuilt only when it has no prerequisites,
        since nothing else proves which versions it was built on.
        """
        started = self.s.ledger.find(run_id, "attempt.started", str(attempt.attempt_id))
        ref = started.data.get("request_ref") if started else None
        ref = None if ref is None else str(ref)
        run = self.s.state(run_id)
        if ref is None:
            child = run.child_specs.get(str(spec_id))
            if child and child.dependency_ids:
                raise EvidenceError("The attempt records no prerequisite versions")
            return self._request(run, spec_id, attempt.attempt_id, attempt.permit, ())
        try:
            request = SpecExecutionRequest.model_validate(self.s.ledger.evidence(ref))
        except IntegrityFailure, ValidationError:
            raise EvidenceError(
                "The attempt's recorded request is unreadable"
            ) from None
        if request.identity != self._identity(run, spec_id, attempt.attempt_id):
            raise EvidenceError("The recorded request belongs to another attempt")
        return request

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
        validated_cursor = index.state.cursor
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
        self.s.ledger._record_validated_attempt(
            run_id,
            "readiness.granted",
            str(attempt.attempt_id),
            {"attempt_id": attempt.attempt_id},
            spec_id=spec_id,
            validated_cursor=validated_cursor,
        )
        return None

    def _finish_child(self, run_id: UUID, spec_id: UUID, attempt_id: UUID) -> None:
        """A child ends COMPLETED once ready; recorded once, so repeating it is harmless."""
        run = self.s.state(run_id)
        if run.spec(spec_id).parent_spec_id is not None:
            self.s.move(
                run_id,
                spec_id,
                f"{attempt_id}:ready",
                status=Status.COMPLETED,
                cause=Cause.GATE_PASSED,
                evidence=tuple(run.readiness[str(spec_id)].evidence_refs),
            )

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
            child = run.child_specs.get(str(spec_id))
            # IG03: the runner is given the exact versions it must compose, and reports them back.
            checked = current_versions(run, child.dependency_ids if child else ())
            key = (
                f"{attempt_id}:{readiness.revision}:"
                + derive(*(item.model_dump_json() for item in checked)).hex[:12]
            )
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
                    "dependencies": [item.model_dump(mode="json") for item in checked],
                },
            )
            if report.error:
                if (
                    route(report.error) == Route.CLARIFY
                ):  # missing information asks a human
                    return SpecOutcome(
                        kind="needs_input",
                        attempt_id=attempt_id,
                        round_key=str(report.error.operation_id or report.error.code),
                        reason=report.error.message,
                    )
                return SpecOutcome(
                    kind="halted",
                    attempt_id=attempt_id,
                    reason=report.error.message,
                    route=route(report.error),
                )
            try:  # O-10: readiness is only ever built by `validate_readiness`
                index = LedgerEvidenceIndex(self.s.ledger, run_id)
                run = index.state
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
                        checked,
                    )
            except (EvidenceError, StopIteration) as error:
                return SpecOutcome(
                    kind="halted",
                    attempt_id=attempt_id,
                    reason=f"evidence rejected: {error}",
                )
            if test.passed:
                self.s.ledger._record_validated_attempt(
                    run_id,
                    "readiness.granted",
                    revalidation_key(key),
                    {
                        "attempt_id": attempt_id,
                        "evidence_ref": report.result_ref,
                        # IG03: the prerequisite versions this revalidation actually checked
                        "dependency_versions": checked,
                    },
                    spec_id=spec_id,
                    validated_cursor=run.cursor,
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
    ) -> tuple[object, str | None, dict | None]:
        """Run a role; a technical or model failure never becomes specification rework.

        Returns the output and the exact reference of the result that carries it.
        """
        run_id, spec_id = UUID(state["run_id"]), UUID(state["spec_id"])
        attempt_id = state["attempt_id"]
        if halted := self._enter(state, stage):
            return None, None, halted
        result = self.s.agent(
            run_id,
            spec_id,
            role,
            payload,
            f"{attempt_id}:{role.value}",
            stage=stage,
            clarifications=state["clarifications"],
            attempt_id=UUID(attempt_id),
        )
        if result.error is None:
            execution = self.s.state(run_id).executions[
                str(result.identity.execution_id)
            ]
            return result.output, execution.result_ref, None
        return (
            None,
            None,
            self._stop(
                state,
                result.error,
                f"{role.value}: {result.error.kind}: {result.error.message}",
                stage.value.lower(),
                f"{attempt_id}:{role.value}:{result.identity.execution_id}",
                model=True,
            ),
        )

    def _stop(
        self,
        state,
        error: ExecutionError,
        reason: str,
        stage: str,
        asked: str,
        *,
        model: bool = False,
    ) -> dict:
        """SG08: a failed role or runner goes where `execution.route` sends its category.

        Rework only for a defect, a question for missing information, an open attempt
        for a spent runtime retry or an uncertain effect (resuming repeats the same
        operation, which the engine reconciles), and a closed technical halt otherwise.
        """
        path, attempt_id = route(error), state["attempt_id"]
        if (
            model
            and error.code in ("quarantined", MODEL_OUTCOME_UNVERIFIED)
            and error.operation_id is not None
        ):
            return {
                "outcome": SpecOutcome(
                    kind="halted", attempt_id=attempt_id, model_hold=error
                )
            }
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
            return self._halt(
                state,
                reason,
                path,
                model_error=(
                    error
                    if model
                    and (path == Route.PAUSE or error.code == "corrections_exhausted")
                    else None
                ),
            )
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
        try:  # MG10: the attempt runs only as a valid view of its own request
            self._channels(state)
        except ValueError:
            return self._halt(state, "The execution state does not match its request")
        if (
            self.s.ledger.find(UUID(run_id), "spec.transitioned", f"{spec_id}:{key}")
            is None
        ):
            try:
                validate_stage(
                    run.spec(spec_id),
                    stage,
                    authorized_rework=run.attempts[attempt_id].permit != "initial",
                    revised=bool(self._revisions(state)),
                )
            except ValueError as error:
                return self._halt(state, str(error))
        self.s.move(
            UUID(run_id),
            UUID(spec_id),
            key,
            stage=stage,
            cause=Cause.DISPATCH,
            authorization=self._permit(run, run.attempts[attempt_id].permit),
        )
        return None

    @staticmethod
    def _permit(run, permit: str) -> str | None:
        """The reservation that authorizes a rework attempt; an initial attempt has none."""
        reservation = run.reservations.get(permit)
        return str(reservation.reservation_id) if reservation else None

    def _channels(self, state) -> dict:
        """The canonical `SpecExecutionState` of this attempt, built from its request and the ledger."""
        run = self.s.state(state["run_id"])
        spec, request = run.spec(state["spec_id"]), state["request"]
        refs = {
            name: state[name]
            for name in ("research_ref", "plan_ref")
            if state.get(name) is not None
        }
        return validate_channels(
            SpecExecutionState,
            {
                "request": request,
                "spec": spec,
                "attempt": run.attempts[state["attempt_id"]],
                "workspace_ref": str(self.s.workspaces / str(spec.spec_id)),
                "budget": specification_budget(
                    spec, self.s.policy.factory.retries.specification
                ),
                "artifact_refs": tuple(state.get("artifact_refs", ())),
                **refs,
            },
        )

    def _halt(
        self,
        state,
        reason: str,
        path: Route | None = None,
        *,
        model_error: ExecutionError | None = None,
    ) -> dict:
        run_id, spec_id = UUID(state["run_id"]), UUID(state["spec_id"])
        attempt_id = state["attempt_id"]
        error = self.s.ledger._record_error(
            run_id,
            attempt_id,
            {
                "reason": reason,
                **({"route": path} if path else {}),
                **(
                    {"code": model_error.code, "category": model_error.kind}
                    if model_error
                    else {}
                ),
            },
            spec_id=spec_id,
            finish_attempt=True,
        )
        return {
            "outcome": SpecOutcome(
                kind="halted",
                attempt_id=attempt_id,
                reason=str(error.data["reason"]),
                route=path,
                model_pause="code" in error.data,
            )
        }

    def _failed(self, run_id: UUID, attempt: SpecAttemptState) -> SpecOutcome:
        if attempt.failure_stage == "technical":
            event = self.s.ledger.find(
                run_id, "error.detected", str(attempt.attempt_id)
            )
            if event is None:  # Legacy history could omit the cause.
                event = self.s.ledger._record_error(
                    run_id,
                    str(attempt.attempt_id),
                    {"reason": "Technical failure; its cause was not recorded"},
                    spec_id=attempt.spec_id,
                )
            return SpecOutcome(
                kind="halted",
                attempt_id=attempt.attempt_id,
                reason=str(event.data["reason"]),
                route=str(event.data["route"]) if "route" in event.data else None,
                model_pause="code" in event.data,
            )
        return SpecOutcome(
            kind="exhausted",
            attempt_id=attempt.attempt_id,
            round_key=rework_key(attempt.attempt_id),
            reason=f"{attempt.failure_stage} failed and no retry is authorized",
        )

    def _revisions(self, state) -> list:
        run = self.s.state(state["run_id"])
        return [
            item
            for item in run.decisions.values()
            if item.selected_action == Action.REVISE_AND_REPLAN
            and str(item.spec_id) == state["spec_id"]
            and run.bindings[str(item.decision_id)].consumed
        ]

    def _specification(self, state) -> tuple[str, tuple[str, ...], tuple[str, ...]]:
        run = self.s.state(state["run_id"])
        child = run.child_specs.get(state["spec_id"])
        intake = run.intake
        assert intake is not None
        constraints = (
            *intake.requirement_texts,
            *intake.constraint_texts,
            # An owner's revision is part of the specification from then on.
            *(f"Revision: {item.instructions}" for item in self._revisions(state)),
        )
        if child:
            return (
                child.specification,
                child.acceptance_criteria or intake.criterion_texts,
                constraints,
            )
        return intake.objective, intake.criterion_texts, constraints

    def _keys(self, state) -> tuple[tuple[str, ...], tuple[str, ...]]:
        """O-06: the requirement and criterion keys the plan must cover."""
        run = self.s.state(state["run_id"])
        child = run.child_specs.get(state["spec_id"])
        if child:
            return child.requirement_keys, child.criterion_keys
        intake = run.intake
        assert intake is not None
        keys = lambda items: tuple(i.key for i in items if hasattr(i, "key"))
        return keys(intake.requirements), keys(
            getattr(intake, "acceptance_criteria", ())
        )

    def _latest(self, run, attempt_id, role: Role) -> tuple[AgentResult, str] | None:
        """This attempt's own latest successful result of a role, and its reference."""
        task = derive(run.run.run_id, "task", f"{attempt_id}:{role.value}")
        found = [
            item
            for item in run.results.values()
            if item.identity.task_id == task and item.error is None and item.output
        ]
        if not found:
            return None
        execution = run.executions[str(found[-1].identity.execution_id)]
        return found[-1], str(execution.result_ref)

    def _research(self, state: SpecGraphState) -> dict:
        objective, _, requirements = self._specification(state)
        _, ref, stop = self._invoke(
            state,
            Role.RESEARCHER,
            ResearcherInput(
                research_queries=(objective,),
                constraints=requirements,
            ),
            Stage.RESEARCH,
        )
        return stop or {"research_ref": ref}

    def _plan(self, state: SpecGraphState) -> dict:
        objective, _, requirements = self._specification(state)
        request = state["request"]
        try:  # SG04: the Planner runs only on this attempt's recorded research
            research = LedgerEvidenceIndex(
                self.s.ledger, UUID(state["run_id"])
            ).role_result(
                state.get("research_ref") or "",
                Role.RESEARCHER,
                attempt_id=state["attempt_id"],
                config_ref=request.config_ref,
            )
        except EvidenceError as error:
            return self._halt(state, f"Planner requires validated research: {error}")
        assert isinstance(research.output, ResearcherOutput)
        requirement_keys, criterion_keys = self._keys(state)
        _, ref, stop = self._invoke(
            state,
            Role.PLANNER,
            PlannerInput(
                objective=objective,
                research_findings=research.output.findings,
                constraints=requirements,
                requirement_keys=requirement_keys,
                criterion_keys=criterion_keys,
            ),
            Stage.PLAN,
        )
        return stop or {"plan_ref": ref}

    def _validated_plan(self, state) -> NormalizedPlan:
        """SG04: the plan the Builder may use, normalized against this request's keys.

        A first attempt uses its own research and plan. Ordinary rework reuses the pair of
        the attempt that planned, only when that attempt's request is compatible with this
        one: same specification revision, criteria, configuration and complexity.
        """
        run_id, request = UUID(state["run_id"]), state["request"]
        run = self.s.state(run_id)
        owner = UUID(state["attempt_id"])
        research_ref, plan_ref = state.get("research_ref"), state.get("plan_ref")
        if plan_ref is None:
            first = run.attempts_for(request.identity.spec_id)[0]
            earlier = self._request_of(run_id, first.spec_id, first)
            if (
                earlier.spec_revision,
                earlier.acceptance_criteria,
                earlier.config_ref,
                earlier.spec.complexity,
            ) != (
                request.spec_revision,
                request.acceptance_criteria,
                request.config_ref,
                request.spec.complexity,
            ):
                raise EvidenceError("The earlier plan was made for another request")
            owner = first.attempt_id
            found = [
                self._latest(run, owner, role)
                for role in (Role.RESEARCHER, Role.PLANNER)
            ]
            research_ref, plan_ref = (item[1] if item else "" for item in found)
        index = LedgerEvidenceIndex(self.s.ledger, run_id)
        index.role_result(
            research_ref or "",
            Role.RESEARCHER,
            attempt_id=owner,
            config_ref=request.config_ref,
        )
        plan = index.role_result(
            plan_ref or "",
            Role.PLANNER,
            attempt_id=owner,
            config_ref=request.config_ref,
            upstream=research_ref,
        )
        requirement_keys, criterion_keys = self._keys(state)
        assert isinstance(plan.output, PlannerOutput)
        return normalize_plan(
            plan.output,
            spec_id=request.identity.spec_id,
            complexity=request.spec.complexity,
            requirement_keys=requirement_keys,
            criterion_keys=criterion_keys,
        )

    def _build(self, state: SpecGraphState) -> dict:
        objective, criteria, requirements = self._specification(state)
        run = self.s.state(state["run_id"])
        attempt = run.attempts[state["attempt_id"]]
        request = state["request"]
        context, feedback = [
            *requirements,
            *(f"Accept when: {item}" for item in criteria),
        ], ()
        if request.spec.complexity == Complexity.L2:
            try:  # SG04: only a validated, covering plan reaches the Builder
                plan = self._validated_plan(state)
            except (EvidenceError, PlanError) as error:
                return self._halt(state, f"Builder requires a validated plan: {error}")
            context += [f"Step: {task.objective}" for task in plan.tasks]
        elif request.spec.complexity == Complexity.L3:
            context += self._decomposition(run, attempt.spec_id)
        earlier = [
            item
            for item in run.attempts_for(attempt.spec_id)
            if item.number < attempt.number
        ]
        if earlier:
            context.append(
                f"Previous attempt failed at: {earlier[-1].failure_stage or 'delivery'}"
            )
            review = self._latest(run, earlier[-1].attempt_id, Role.REVIEWER)
            if review and isinstance(review[0].output, ReviewerOutput):
                feedback = review[0].output.critique
        context += [
            f"Human instructions: {item.instructions}"
            for item in run.decisions.values()
            if item.spec_id == attempt.spec_id
            and item.instructions
            and item.selected_action in {Action.RETURN_TO_BUILDER, Action.REJECT}
        ]
        output, ref, stop = self._invoke(
            state,
            Role.BUILDER,
            BuilderInput(
                step_specification=objective,
                relevant_context=tuple(context),
                review_feedback=feedback,
                dependency_versions=tuple(
                    DependencyVersion.model_validate(item.model_dump())
                    for item in request.dependency_versions
                ),
            ),
            Stage.BUILD,
        )
        return stop or {"artifacts": output.artifacts, "artifact_refs": (ref,)}

    @staticmethod
    def _decomposition(run, spec_id) -> list[str]:
        """The accepted children and the latest diagnosed failure: what a parent rework builds on."""
        context = [
            f"Child {child.spec_name}: {child.specification}"
            for child in run.child_specs.values()
            if child.parent_spec_id == spec_id
        ]
        reports = [
            item.report
            for item in run.diagnoses.values()
            if item.parent_spec_id == spec_id and item.report
        ]
        if reports:
            report = reports[-1]
            context.append(f"Failure at {report.failure_stage}: {report.root_cause}")
            context += [f"Failure evidence: {ref}" for ref in report.evidence_refs]
        return context

    def _review(self, state: SpecGraphState) -> dict:
        objective, criteria, _ = self._specification(state)
        (ref,) = state.get("artifact_refs") or ("",)
        try:  # SG04: review the recorded implementation of this attempt, by its version
            built = LedgerEvidenceIndex(
                self.s.ledger, UUID(state["run_id"])
            ).role_result(
                ref,
                Role.BUILDER,
                attempt_id=state["attempt_id"],
                config_ref=state["request"].config_ref,
            )
        except EvidenceError as error:
            return self._halt(state, f"Reviewer requires the recorded build: {error}")
        assert isinstance(built.output, BuilderOutput)
        output, _, stop = self._invoke(
            state,
            Role.REVIEWER,
            ReviewerInput(
                artifacts=(ref, *built.output.artifacts),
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
        validated_cursor = self.s.state(run_id).cursor
        ready = self._accept(state, sha, report.result_ref)
        if isinstance(ready, FailureIntent):
            return self._halt(state, f"evidence rejected: {ready.error.message}")
        finished = self.s.ledger._record_validated_attempt(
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
            validated_cursor=validated_cursor,
        )
        self.s.ledger._record_validated_attempt(
            run_id,
            "readiness.granted",
            attempt_id,
            {"attempt_id": attempt_id},
            spec_id=spec_id,
            validated_cursor=finished.sequence,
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

    def _ready(self, run, index, attempt, test, review, revision, built_on):
        """The only way readiness is built (O-10): dependencies come from their readiness records.

        IG03: `built_on` is what the attempt recorded it was built on (or what a revalidation
        checked); `validate_readiness` compares it with the independently resolved readiness.
        """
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
            built_on=tuple(built_on),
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
        request = state.get("request") or self._request_of(run_id, spec_id, attempt)
        if self._criteria(state) != request.acceptance_criteria:
            raise EvidenceError(
                "The acceptance criteria changed since the attempt began"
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
            run,
            index,
            done,
            test,
            review,
            run.readiness[str(spec_id)].revision + 1,
            request.dependency_versions,
        )
        # Every required test cites the one runner report: keep each reference once.
        return ready.model_copy(
            update={"evidence_refs": tuple(dict.fromkeys(ready.evidence_refs))}
        )

    def _handoff(
        self, run_id: UUID, spec_id: UUID, outcome: SpecOutcome, request
    ) -> SpecOutcome:
        """MG03: attach the attempt's request and typed result; the receiver accepts it.

        A resumed or reused attempt's result is rebuilt from its verified records. When no
        attempt was selected, or its result cannot be built, none is attached and the
        receiver refuses to advance.
        """
        if outcome.attempt_id is None:
            return outcome
        run = self.s.state(run_id)
        attempt = run.attempts.get(str(outcome.attempt_id))
        try:
            if attempt is None:
                raise EvidenceError("The outcome names no attempt of this run")
            if request is None or request.identity.attempt_id != attempt.attempt_id:
                request = self._request_of(run_id, spec_id, attempt)
            result = SpecExecutionResult(
                identity=request.identity, **self._settled(run, outcome, attempt)
            )
        except EvidenceError, ValidationError:
            return outcome
        return outcome.model_copy(update={"request": request, "result": result})

    def _settled(self, run, outcome: SpecOutcome, attempt) -> dict:
        if outcome.kind == "validated":
            readiness = run.readiness[str(attempt.spec_id)]
            index = LedgerEvidenceIndex(self.s.ledger, run.run.run_id)
            kinds = {ref: index.resolve(ref) for ref in readiness.evidence_refs}
            refs = lambda kind: tuple(
                dict.fromkeys(
                    r for r, item in kinds.items() if item and item.kind == kind
                )
            )
            built = self._latest(run, attempt.attempt_id, Role.BUILDER)
            return {
                "status": Status.COMPLETED,
                "commit_sha": attempt.commit_sha,
                "artifact_refs": (built[1],) if built else (),
                "review_evidence_refs": refs(EvidenceKind.REVIEW),
                "test_evidence_refs": refs(EvidenceKind.TEST),
                "readiness": readiness,
            }
        category = {
            "needs_input": ErrorCategory.MISSING_INFORMATION,
            "exhausted": ErrorCategory.VALIDATION_FAILURE,
        }.get(outcome.kind) or next(
            (key for key, path in ROUTES.items() if path == outcome.route),
            ErrorCategory.UNEXPECTED_FAILURE,
        )
        failed = outcome.kind == "exhausted" or attempt.status == Status.FAILED
        return {
            "status": Status.FAILED if failed else Status.PAUSED,
            "error": ExecutionError(
                code=f"spec_{outcome.kind}",
                message=outcome.reason or f"Specification {outcome.kind}",
                kind=category,
            ),
        }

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
        reservation = self.s.retries.reserve(run_id, key, (spec_id,))
        if reservation is None:
            return {
                "outcome": self._failed(
                    run_id, self.s.state(run_id).attempts[attempt_id]
                )
            }
        self.s.move(
            run_id,
            spec_id,
            f"{key}:retrying",
            status=Status.RETRYING,
            cause=Cause.AUTHORIZED_RETRY,
            authorization=str(reservation.reservation_id),
        )
        return {"authorization": key, "attempt_id": "", "clarifications": ()}
