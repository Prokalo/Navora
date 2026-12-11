"""Diagnostic Graph: deterministic analysis first, models only when evidence is ambiguous.

open -> round -> collect/analyze -> (hypothesize -> targeted test -> review) -> conclude
Non-mutating: it reads evidence and runs targeted tests; it never edits code.
"""

from typing import TypedDict
from uuid import UUID

from langgraph.graph import END, START, StateGraph

from navora.contracts.agent import (
    FailureOrigin,
    Hypothesis,
    ResearcherInput,
    ReviewerInput,
    ReviewerOutput,
)
from navora.contracts.budgets import RetryBudgetState, ScopeKind
from navora.contracts.diagnosis import (
    DiagnosticRequest,
    DiagnosticRound,
    ReviewerVerdict,
)
from navora.contracts.evidence import (
    EvidenceError,
    EvidenceIndex,
    EvidenceKind,
    EvidenceRecord,
    require_evidence,
)
from navora.contracts.execution import (
    ACTION_FOR_ORIGIN,
    BudgetKind,
    DiagnosticResult,
    Route,
    route,
)
from navora.contracts.state import Role, Stage, Status
from navora.graph.channels import DiagnosticGraphState, validate_channels
from navora.graph.handoffs import FailureIntent, accept_diagnostic_result
from navora.graph.services import Services
from navora.graph.workflow_tools import Conflicts, FailedTests
from navora.identifiers import derive
from navora.ledger.store import IntegrityFailure, Ledger

COLLECTORS = (
    "get_failed_tests",
    "get_merge_conflicts",
    "get_git_diff",
    "get_dependency_graph",
)


STAGES = frozenset({"integration", "parent_tests", "delivery"})
# Owners are proven but no single recovery fits them; a model cannot add ownership facts.
MIXED = (
    "Failures belong to more than one kind of scope; no single recovery is supported"
)
UNRELATED = "Failures reference unrelated scopes"
# An exhausted retry or correction may try the next round; any other error stops diagnosis.
SOFT = frozenset({Route.RUNTIME_RETRY, Route.MODEL_CORRECTION})
OPERATIONS = frozenset({*COLLECTORS, "run_targeted_test"})
CITABLE = frozenset(
    {EvidenceKind.DIAGNOSTIC, EvidenceKind.TEST, EvidenceKind.INTEGRATION}
)


class DiagnosticEvidence:
    """Resolves what this investigation itself recorded; any other reference goes to the run index.

    A collector or targeted-test result resolves only when its recorded request carries this
    diagnosis id, so a reference from another investigation, candidate or run does not.
    Build a new one to see operations recorded since.
    """

    def __init__(
        self, ledger: Ledger, run_id: UUID, diagnosis_id: UUID, attempt_id, base
    ):
        self.ledger, self.run_id, self.diagnosis_id = ledger, run_id, diagnosis_id
        self.attempt_id, self.base = attempt_id, base
        self.state = ledger.state(run_id)
        events = ledger.events(run_id)
        self.completed = [item for item in events if item.type == "tool.completed"]
        self.requests = {
            str(item.operation_id): item
            for item in events
            if item.type == "tool.requested"
        }

    def resolve(self, ref: str) -> EvidenceRecord | None:
        return self._own(ref) or self.base.resolve(ref)

    def _own(self, ref: str) -> EvidenceRecord | None:
        for event in self.completed:
            operation = self.state.operations.get(str(event.operation_id))
            asked = self.requests.get(str(event.operation_id))
            binding = asked.data.get("binding") if asked else None
            if (
                event.data["result_ref"] != ref
                or operation is None
                or operation.spec_id is None
                or asked is None
                or not isinstance(binding, dict)
                or operation.name not in OPERATIONS
                or operation.result_ref != ref
                or binding.get("diagnosis_id") != str(self.diagnosis_id)
            ):
                continue
            try:
                arguments = self.ledger.evidence(str(asked.data["arguments_ref"]))
                self.ledger.evidence(ref)
            except IntegrityFailure:
                return None
            assert self.state.run is not None and isinstance(arguments, dict)
            return EvidenceRecord(
                ref=ref,
                kind=EvidenceKind.DIAGNOSTIC,
                project_id=self.state.run.project_id,
                run_id=self.run_id,
                spec_id=operation.spec_id,
                version=ref,
                attempt_id=self.attempt_id,
                commit_sha=str(arguments["commit_sha"]),
                config_ref=event.config_version,
            )
        return None


def analyze(
    parent_id: str,
    child_ids: set[str],
    tests: FailedTests,
    conflicts: Conflicts,
) -> tuple[FailureOrigin, tuple[str, ...], str]:
    """Attribute only what ownership evidence proves. Merge order proves nothing."""
    if tests.infrastructure:
        return FailureOrigin.INFRASTRUCTURE, (), "Infrastructure failure signature"
    owners = [item.owner_spec_ids for item in tests.failures] + [
        item.spec_ids for item in conflicts.conflicts
    ]
    if not owners or any(len(set(item)) != 1 for item in owners):
        return FailureOrigin.UNKNOWN, (), "Ownership evidence is absent or ambiguous"
    implicated = {item[0] for item in owners}
    if implicated == {parent_id}:
        return (
            FailureOrigin.PARENT,
            (),
            "Every failure belongs to the parent integration",
        )
    if implicated <= child_ids:
        return (
            FailureOrigin.CHILD,
            tuple(sorted(implicated)),
            "Every failure is owned by an identified child",
        )
    if implicated - {parent_id} <= child_ids:
        return FailureOrigin.UNKNOWN, (), MIXED
    return FailureOrigin.UNKNOWN, (), UNRELATED


class DiagnosticState(TypedDict, total=False):
    run_id: str
    parent_id: str
    diagnosis_id: str
    failure_stage: str
    commit_sha: str
    request: DiagnosticRequest
    index: EvidenceIndex
    round: int
    rounds: tuple[DiagnosticRound, ...]
    evidence: tuple[str, ...]
    finding: str
    proposed: tuple[Hypothesis, ...]
    hypothesis: Hypothesis | None
    targeted: dict | None
    verdict: ReviewerVerdict | None
    report: DiagnosticResult


class DiagnosticGraph:
    def __init__(self, services: Services):
        self.s = services
        graph = StateGraph(DiagnosticState)
        for name in ("open", "round", "analyze", "investigate", "validate"):
            graph.add_node(name, getattr(self, f"_{name}"))
        graph.add_edge(START, "open")
        done = lambda state, target: (END if state.get("report") else target)
        graph.add_conditional_edges(
            "open", lambda state: done(state, "round"), [END, "round"]
        )
        graph.add_edge("round", "analyze")
        graph.add_conditional_edges(
            "analyze", lambda state: done(state, "investigate"), [END, "investigate"]
        )
        graph.add_conditional_edges(
            "investigate",
            lambda state: done(state, "validate"),
            [END, "validate"],
        )
        graph.add_conditional_edges(
            "validate", lambda state: done(state, "round"), [END, "round"]
        )
        self.graph = graph.compile(checkpointer=False)

    def run(
        self,
        run_id: UUID,
        parent_id: UUID,
        *,
        failure_stage: str,
        commit_sha: str,
        key: str,
        request: DiagnosticRequest,
        index: EvidenceIndex,
    ) -> DiagnosticResult:
        """One investigation per failed candidate; its rounds survive restarts.

        `request` is checked against the ledger first (DG-N01); a request that does not
        describe the recorded failure concludes unresolved before any model or test runs.
        """
        self.s.state(run_id).pinned_config_ref()  # decision 4: refuse, record nothing
        parent = self.s.state(run_id).specs.get(str(parent_id))
        diagnosis_id = derive(run_id, "diagnosis", key)
        if (
            parent is None
            or parent.parent_spec_id is not None
            or not parent.child_spec_ids
            or failure_stage not in STAGES
            or not commit_sha.strip()
            or not key.strip()
            or request.diagnosis_id != diagnosis_id
        ):
            raise ValueError("Diagnosis needs a failed parent candidate of this run")
        state = self.graph.invoke(
            {
                "run_id": str(run_id),
                "parent_id": str(parent_id),
                "failure_stage": failure_stage,
                "commit_sha": commit_sha,
                "diagnosis_id": str(diagnosis_id),
                "request": request,
                "index": index,
                "round": 0,
            },
            {"recursion_limit": 100},
        )
        return state["report"]

    def _open(self, state: DiagnosticState) -> dict:
        run_id = UUID(state["run_id"])
        record = self.s.state(run_id).diagnoses.get(state["diagnosis_id"])
        if record is not None and record.report:
            return {"report": record.report}
        if record is None:
            self.s.record(
                run_id,
                "diagnosis.started",
                state["diagnosis_id"],
                {
                    "diagnosis_id": state["diagnosis_id"],
                    "failure_stage": state["failure_stage"],
                },
                spec_id=UUID(state["parent_id"]),
            )
        if reason := self._mismatch(state):
            return {
                "report": self._conclude(
                    state, FailureOrigin.UNKNOWN, (), reason, (), trusted=False
                )
            }
        return {}

    def _mismatch(self, state: DiagnosticState) -> str | None:
        """DG-N01: the request must describe the failure, attempt and children the ledger recorded."""
        run_id, parent_id = UUID(state["run_id"]), UUID(state["parent_id"])
        run, request = self.s.state(run_id), state["request"]
        assert run.run is not None
        who = request.parent
        attempt = run.integration_attempts.get(str(who.attempt_id))
        if (who.project_id, who.run_id, who.spec_id) != (
            run.run.project_id,
            run_id,
            parent_id,
        ):
            return "Request names another parent"
        if request.config_ref != run.pinned_config_ref():
            return "Request pins another configuration"
        if (request.failure_stage, request.candidate_commit) != (
            state["failure_stage"],
            state["commit_sha"],
        ):
            return "Request is not the failure being investigated"
        if (
            attempt is None
            or attempt != run.current_integration(parent_id)
            or attempt.status
            not in {Status.RUNNING, Status.FAILED}
            | ({Status.COMPLETED} if request.failure_stage != "integration" else set())
        ):  # parent tests and delivery run after integration completed
            return "Request names no current integration attempt of this parent"
        if request.base_commit != attempt.base_commit:
            return "Request base is not the base the integration attempt pinned"
        if not any(
            item.type == "integration.failed"
            and item.spec_id == parent_id
            and item.data["stage"] == request.failure_stage
            and item.data["candidate"] == request.candidate_commit
            and item.data.get("attempt_id", str(attempt.attempt_id))
            == str(attempt.attempt_id)
            for item in self.s.ledger.events(run_id)
        ):
            return "The ledger records no such integration failure"
        integrated = {
            child.spec_id: child
            for item in run.integrations
            if item.attempt_id == attempt.attempt_id
            for child in item.children
        }
        children = set(self._children(state))
        for item in request.child_commits:
            done = run.attempts.get(str(item.attempt_id))
            if (
                str(item.spec_id) not in children
                or done is None
                or (done.spec_id, done.commit_sha) != (item.spec_id, item.commit_sha)
                or integrated.get(item.spec_id, item) != item
            ):
                return "A child commit is not the one the ledger recorded"
        return None

    def _round(self, state: DiagnosticState) -> dict:
        number = state["round"] + 1
        run_id = UUID(state["run_id"])
        key = f"{state['diagnosis_id']}:{number}"
        if self.s.ledger.find(run_id, "diagnosis.round_started", key) is None:
            self.s.record(
                run_id,
                "diagnosis.round_started",
                key,
                {"diagnosis_id": state["diagnosis_id"], "round": number},
                spec_id=UUID(state["parent_id"]),
            )
        return {
            "round": number,
            "finding": "",
            "proposed": (),
            "hypothesis": None,
            "targeted": None,
            "verdict": None,
        }

    def _tool(self, state, name: str, arguments: dict, suffix: str = ""):
        return self.s.operation(
            UUID(state["run_id"]),
            UUID(state["parent_id"]),
            name,
            f"{state['diagnosis_id']}:{state['round']}{suffix}",
            arguments,
            diagnosis_id=UUID(state["diagnosis_id"]),
        )

    def _stopped(self, state, evidence, *results) -> dict | None:
        """A denial, budget stop or unknown effect ends the investigation; it is never retried."""
        for result in results:
            if result.error is not None and route(result.error) not in SOFT:
                cause = f"Diagnosis stopped: {result.error.kind}"
                return {
                    "report": self._conclude(
                        {**state, "evidence": tuple(evidence)},
                        FailureOrigin.UNKNOWN,
                        (),
                        cause,
                        evidence,
                    )
                }
        return None

    def _children(self, state) -> tuple[str, ...]:
        run = self.s.state(state["run_id"])
        return tuple(str(item) for item in run.spec(state["parent_id"]).child_spec_ids)

    def _evidence(self, state) -> DiagnosticEvidence:
        return DiagnosticEvidence(
            self.s.ledger,
            UUID(state["run_id"]),
            UUID(state["diagnosis_id"]),
            state["request"].parent.attempt_id,
            state["index"],
        )

    def _analyze(self, state: DiagnosticState) -> dict:
        results = {
            name: self._tool(state, name, {"commit_sha": state["commit_sha"]})
            for name in COLLECTORS
        }
        evidence = tuple(
            result.result_ref for result in results.values() if result.result_ref
        )
        if any(result.error for result in results.values()):
            return self._stopped(state, evidence, *results.values()) or {
                "evidence": evidence
            }
        origin, affected, cause = analyze(
            state["parent_id"],
            set(self._children(state)),
            FailedTests.model_validate(results["get_failed_tests"].output),
            Conflicts.model_validate(results["get_merge_conflicts"].output),
        )
        state = {**state, "finding": cause, "evidence": evidence}
        if origin == FailureOrigin.UNKNOWN:
            if cause in (MIXED, UNRELATED):
                return {"report": self._conclude(state, origin, (), cause, evidence)}
            return {"evidence": evidence, "finding": cause}
        return {
            "evidence": evidence,
            "finding": cause,
            "report": self._conclude(state, origin, affected, cause, evidence),
        }

    def _investigate(self, state: DiagnosticState) -> dict:
        run_id, parent_id = UUID(state["run_id"]), UUID(state["parent_id"])
        key = f"{state['diagnosis_id']}:{state['round']}"
        names = self.s.state(run_id).specs
        citable = self._citable(state)
        result = self.s.agent(
            run_id,
            parent_id,
            Role.RESEARCHER,
            ResearcherInput(
                research_queries=(
                    f"What caused the {state['failure_stage']} failure?",
                ),
                existing_knowledge=(
                    *(f"evidence {ref}" for ref in citable),
                    *(
                        f"child {child} {names[child].spec_name}"
                        for child in self._children(state)
                    ),
                ),
            ),
            f"{key}:researcher",
            stage=Stage.INTEGRATE,
            diagnosis_id=UUID(state["diagnosis_id"]),
        )
        if stopped := self._stopped(state, state["evidence"], result):
            return stopped
        hypotheses = result.output.hypotheses if result.output else ()
        state = {**state, "proposed": hypotheses}
        hypothesis = next(
            (item for item in hypotheses if self._supported(state, item, citable)),
            None,
        )
        if hypothesis is None:
            return {"proposed": hypotheses, "hypothesis": None}
        if hypothesis.origin == FailureOrigin.INFRASTRUCTURE:
            # Decision 3: only a signature the graph itself obtains from the runner counts.
            test = self._tool(
                state,
                "get_failed_tests",
                {"commit_sha": state["commit_sha"]},
                ":recheck",
            )
            seen = (
                test.output is not None
                and FailedTests.model_validate(test.output).infrastructure
            )
            targeted = {
                "reproduced": seen,
                "spec_ids": [],
                "ref": test.result_ref,
            }
        else:
            test = self._tool(
                state,
                "run_targeted_test",
                {
                    "commit_sha": state["commit_sha"],
                    "spec_ids": [str(item) for item in hypothesis.affected_spec_ids],
                },
            )
            targeted = {**test.output, "ref": test.result_ref} if test.output else None
        if stopped := self._stopped(state, state["evidence"], test):
            return stopped
        return {
            "proposed": hypotheses,
            "hypothesis": hypothesis,
            "targeted": targeted if test.result_ref else None,
        }

    def _citable(self, state) -> frozenset[str]:
        """References a hypothesis may cite: this round's collections and the request's own, each resolved."""
        index = self._evidence(state)
        request = state["request"]
        return frozenset(
            ref
            for ref in (*state["evidence"], *request.evidence_refs)
            if self._resolves(index, request, ref)
        )

    def _resolves(self, index, request: DiagnosticRequest, ref: str) -> bool:
        parent = request.parent
        try:
            require_evidence(
                index,
                ref,
                kinds=CITABLE,
                project_id=parent.project_id,
                run_id=parent.run_id,
                spec_id=parent.spec_id,
                attempt_id=parent.attempt_id,
                commit_sha=request.candidate_commit,
                config_ref=request.config_ref,
            )
        except EvidenceError:
            return False
        return True

    def _supported(self, state, hypothesis: Hypothesis, citable) -> bool:
        """Python checks identities and evidence references; confidence is not authority."""
        affected = {str(item) for item in hypothesis.affected_spec_ids}
        return bool(
            hypothesis.origin != FailureOrigin.UNKNOWN
            and (hypothesis.origin == FailureOrigin.CHILD) == bool(affected)
            and affected <= set(self._children(state))
            and hypothesis.evidence_refs
            and set(hypothesis.evidence_refs) <= citable
        )

    def _validate(self, state: DiagnosticState) -> dict:
        hypothesis, targeted = state.get("hypothesis"), state.get("targeted")
        if (
            hypothesis is not None
            and targeted is not None
            and targeted["reproduced"]
            and (
                set(targeted["spec_ids"])
                == {str(item) for item in hypothesis.affected_spec_ids}
            )
        ):
            run_id = UUID(state["run_id"])
            review = self.s.agent(
                run_id,
                UUID(state["parent_id"]),
                Role.REVIEWER,
                ReviewerInput(
                    artifacts=(*hypothesis.evidence_refs, targeted["ref"]),
                    success_criteria=(
                        "The attribution is supported by the cited evidence",
                    ),
                    original_objective=f"Attribution: {hypothesis.origin}: {hypothesis.root_cause}",
                ),
                f"{state['diagnosis_id']}:{state['round']}:reviewer",
                stage=Stage.INTEGRATE,
                diagnosis_id=UUID(state["diagnosis_id"]),
            )
            if stopped := self._stopped(state, state["evidence"], review):
                return stopped
            if isinstance(review.output, ReviewerOutput):
                completed = self.s.ledger.find(
                    run_id, "agent.completed", str(review.identity.execution_id)
                )
                assert completed is not None
                state = {
                    **state,
                    "verdict": ReviewerVerdict(
                        execution_id=review.identity.execution_id,
                        result_ref=str(completed.data["result_ref"]),
                        result=review.output,
                    ),
                }
            if isinstance(review.output, ReviewerOutput) and review.output.passed:
                affected = tuple(str(item) for item in hypothesis.affected_spec_ids)
                return {
                    "report": self._conclude(
                        state,
                        hypothesis.origin,
                        affected,
                        hypothesis.root_cause,
                        (*hypothesis.evidence_refs, targeted["ref"]),
                    )
                }
        if state["round"] >= self.s.policy.factory.retries.diagnostic_rounds:
            return {
                "report": self._conclude(
                    state,
                    FailureOrigin.UNKNOWN,
                    (),
                    "Attribution unresolved after every round",
                    state["evidence"],
                )
            }
        return {"rounds": (*state.get("rounds", ()), self._round_record(state))}

    def _round_record(self, state, cause="", evidence=()) -> DiagnosticRound:
        """What this round examined and proved; verified only when a cause is concluded."""
        targeted = state.get("targeted")
        request = state["request"]
        return DiagnosticRound(
            diagnosis_id=UUID(state["diagnosis_id"]),
            round_number=state["round"],
            input_evidence_refs=tuple(
                dict.fromkeys((*request.evidence_refs, *state.get("evidence", ())))
            ),
            deterministic_findings=(state.get("finding") or "No deterministic cause",),
            hypotheses=state.get("proposed", ()),
            targeted_test_refs=(targeted["ref"],) if targeted else (),
            reviewer=state.get("verdict"),
            verified_findings=(cause,) if evidence else (),
            evidence_refs=tuple(evidence),
        )

    def _conclude(
        self, state, origin, affected, cause, evidence, *, trusted=True
    ) -> DiagnosticResult:
        run_id = UUID(state["run_id"])
        run = self.s.state(run_id).run
        assert run is not None
        request, retries = state["request"], self.s.policy.factory.retries
        affected = tuple(dict.fromkeys(affected))  # a proposal may repeat a child
        known = frozenset(UUID(item) for item in self._children(state))
        rounds = state.get("rounds", ())
        if state["round"]:
            known_cause = origin != FailureOrigin.UNKNOWN
            rounds += (
                self._round_record(state, cause, evidence if known_cause else ()),
            )

        def build(origin, affected, cause, evidence) -> DiagnosticResult:
            return DiagnosticResult(
                diagnosis_id=state["diagnosis_id"],
                project_id=run.project_id,
                run_id=run.run_id,
                parent_attempt_id=request.parent.attempt_id if trusted else None,
                round_count=len(rounds),
                unaffected_complete=True,
                parent_spec_id=state["parent_id"],
                failure_stage=state["failure_stage"],
                origin=origin,
                root_cause=cause,
                affected_spec_ids=affected,
                unaffected_spec_ids=tuple(
                    item for item in self._children(state) if item not in affected
                ),
                evidence_refs=evidence,
                recommended_action=ACTION_FOR_ORIGIN[origin],
                verified=origin != FailureOrigin.UNKNOWN,
            )

        def accept(report):
            return accept_diagnostic_result(
                report,
                request=request,
                known_children=known,
                rounds=rounds,
                index=self._evidence(state),
                round_limit=retries.diagnostic_rounds,
            )

        report = build(origin, affected, cause, evidence)
        if not trusted:  # the request is what failed to match the ledger
            return self._record_report(state, report)
        report = accept(report)
        if isinstance(report, FailureIntent):
            # A conclusion the evidence does not support is never recorded as a cause.
            report = accept(
                build(
                    FailureOrigin.UNKNOWN,
                    (),
                    f"Attribution rejected: {report.error.message}",
                    (),
                )
            )
        # An unresolved result names only what this graph built, so it cannot be rejected.
        assert not isinstance(report, FailureIntent), report.error.message
        validate_channels(
            DiagnosticGraphState,
            {
                "request": request,
                "budget": RetryBudgetState(
                    kind=BudgetKind.DIAGNOSTIC,
                    scope_kind=ScopeKind.DIAGNOSIS,
                    scope_id=request.diagnosis_id,
                    limit=retries.diagnostic_rounds,
                    consumed=len(rounds),
                ),
                "rounds": rounds,
                "result": report,
            },
        )
        return self._record_report(state, report)

    def _record_report(self, state, report: DiagnosticResult) -> DiagnosticResult:
        self.s.record(
            UUID(state["run_id"]),
            "diagnosis.concluded",
            state["diagnosis_id"],
            {"report": report},
            spec_id=UUID(state["parent_id"]),
        )
        return report
