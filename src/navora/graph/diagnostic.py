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
)
from navora.contracts.diagnosis import DiagnosticRequest
from navora.contracts.evidence import EvidenceIndex
from navora.contracts.execution import ACTION_FOR_ORIGIN, DiagnosticResult, Route, route
from navora.contracts.state import Role, Stage
from navora.graph.services import Services
from navora.graph.workflow_tools import Conflicts, FailedTests
from navora.identifiers import derive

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
    parent_attempt_id: str | None
    round: int
    evidence: tuple[str, ...]
    hypothesis: Hypothesis | None
    targeted: dict | None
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
        request: DiagnosticRequest | None = None,
        index: EvidenceIndex | None = None,
    ) -> DiagnosticResult:
        """One investigation per failed candidate; its rounds survive restarts."""
        self.s.state(run_id).pinned_config_ref()  # decision 4: refuse, record nothing
        parent = self.s.state(run_id).specs.get(str(parent_id))
        if (
            parent is None
            or parent.parent_spec_id is not None
            or not parent.child_spec_ids
            or failure_stage not in STAGES
            or not commit_sha.strip()
            or not key.strip()
        ):
            raise ValueError("Diagnosis needs a failed parent candidate of this run")
        state = self.graph.invoke(
            {
                "run_id": str(run_id),
                "parent_id": str(parent_id),
                "failure_stage": failure_stage,
                "commit_sha": commit_sha,
                "parent_attempt_id": request and str(request.parent.attempt_id),
                "diagnosis_id": str(derive(run_id, "diagnosis", key)),
            },
            {"recursion_limit": 100},
        )
        return state["report"]

    def _open(self, state: DiagnosticState) -> dict:
        run_id = UUID(state["run_id"])
        record = self.s.state(run_id).diagnoses.get(state["diagnosis_id"])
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
            return {"round": 0}
        return {"report": record.report} if record.report else {"round": 0}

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
        return {"round": number, "hypothesis": None, "targeted": None}

    def _tool(self, state, name: str, arguments: dict):
        return self.s.operation(
            UUID(state["run_id"]),
            UUID(state["parent_id"]),
            name,
            f"{state['diagnosis_id']}:{state['round']}",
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
                        state, FailureOrigin.UNKNOWN, (), cause, evidence
                    )
                }
        return None

    def _children(self, state) -> tuple[str, ...]:
        run = self.s.state(state["run_id"])
        return tuple(str(item) for item in run.spec(state["parent_id"]).child_spec_ids)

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
        if origin == FailureOrigin.UNKNOWN:
            if cause in (MIXED, UNRELATED):
                return {"report": self._conclude(state, origin, (), cause, evidence)}
            return {"evidence": evidence}
        return {
            "evidence": evidence,
            "report": self._conclude(state, origin, affected, cause, evidence),
        }

    def _investigate(self, state: DiagnosticState) -> dict:
        run_id, parent_id = UUID(state["run_id"]), UUID(state["parent_id"])
        key = f"{state['diagnosis_id']}:{state['round']}"
        names = self.s.state(run_id).specs
        result = self.s.agent(
            run_id,
            parent_id,
            Role.RESEARCHER,
            ResearcherInput(
                research_queries=(
                    f"What caused the {state['failure_stage']} failure?",
                ),
                existing_knowledge=(
                    *(f"evidence {ref}" for ref in state["evidence"]),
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
        hypothesis = next(
            (item for item in hypotheses if self._supported(state, item)), None
        )
        if hypothesis is None:
            return {"hypothesis": None}
        test = self._tool(
            state,
            "run_targeted_test",
            {
                "commit_sha": state["commit_sha"],
                "spec_ids": [str(item) for item in hypothesis.affected_spec_ids],
            },
        )
        if stopped := self._stopped(state, state["evidence"], test):
            return stopped
        return {
            "hypothesis": hypothesis,
            "targeted": (
                {**test.output, "ref": test.result_ref} if test.output else None
            ),
        }

    def _supported(self, state, hypothesis: Hypothesis) -> bool:
        """Python checks identities and evidence references; confidence is not authority."""
        affected = {str(item) for item in hypothesis.affected_spec_ids}
        return bool(
            hypothesis.origin != FailureOrigin.UNKNOWN
            and (hypothesis.origin == FailureOrigin.CHILD) == bool(affected)
            and affected <= set(self._children(state))
            and hypothesis.evidence_refs
            and set(hypothesis.evidence_refs) <= set(state["evidence"])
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
            if review.output and review.output.passed:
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
        return {}

    def _conclude(self, state, origin, affected, cause, evidence) -> DiagnosticResult:
        run = self.s.state(state["run_id"]).run
        affected = tuple(dict.fromkeys(affected))  # a proposal may repeat a child
        report = DiagnosticResult(
            diagnosis_id=state["diagnosis_id"],
            project_id=run.project_id,
            run_id=run.run_id,
            parent_attempt_id=state.get("parent_attempt_id"),
            round_count=state["round"],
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
        self.s.record(
            UUID(state["run_id"]),
            "diagnosis.concluded",
            state["diagnosis_id"],
            {"report": report},
            spec_id=UUID(state["parent_id"]),
        )
        return report
