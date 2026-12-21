"""Diagnostic Graph: deterministic analysis first, models only when evidence is ambiguous.

open -> round -> collect/analyze -> (hypothesize -> targeted test -> review) -> conclude
Non-mutating: it reads evidence and runs targeted tests; it never edits code.
"""

from dataclasses import dataclass
from typing import TypedDict
from uuid import UUID

from langgraph._internal._constants import CONFIG_KEY_DURABILITY
from langgraph.graph import END, START, StateGraph
from langsmith import tracing_context
from pydantic import ValidationError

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
    TestStatus,
    require_evidence,
)
from navora.contracts.execution import (
    ACTION_FOR_ORIGIN,
    BudgetKind,
    ChildCommit,
    DiagnosticResult,
    Route,
    route,
)
from navora.contracts.state import Role, Stage, Status
from navora.graph.channels import DiagnosticGraphState, validate_channels
from navora.graph.handoffs import FailureIntent, accept_diagnostic_result
from navora.graph.services import Services
from navora.graph.workflow_tools import Conflicts, FailedTests, TestRunReport
from navora.identifiers import derive
from navora.ledger.store import IntegrityFailure, Ledger, evidence_ref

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
CONTRADICTED = "Ownership evidence contradicts the infrastructure signature"
# An exhausted correction may try the next round; a spent runtime retry pauses the run
# (RE09) and any other error stops diagnosis.
SOFT = frozenset({Route.MODEL_CORRECTION})


class DiagnosisPaused(Exception):
    """A diagnostic step stopped before a verdict could be established."""

    def __init__(self, error, *, model=False):
        super().__init__(error.message)
        self.error = error
        self.model = model


OPERATIONS = frozenset({*COLLECTORS, "run_targeted_test"})
CHECKS = frozenset({"greptile_review", "run_ci_checks"})  # the delivery gates
GATES = CHECKS | {"merge_pull_request"}  # a merge that was refused fails a gate too
GATE_FAILED = (
    "A delivery gate failed"  # what Master records for a failed required check
)
NOT_OBSERVED = "The observation does not reproduce the recorded failure"
NO_GATE = "The recorded failure names no failed delivery check"  # a valid failure, unattributable
CITABLE = frozenset(
    {EvidenceKind.DIAGNOSTIC, EvidenceKind.TEST, EvidenceKind.INTEGRATION}
)


def cite(operation_id, ref: str) -> str:
    """A reference that names its producer: the result digest and the operation that recorded it.

    The digest alone is shared by every operation that produced the same bytes.
    """
    return f"{ref}@{operation_id}"


@dataclass(frozen=True)
class Signature:
    """What the recorded failure's own operation reported: the evidence an observation must match."""

    tests: frozenset[str] = (
        frozenset()
    )  # tests the failed runner report names as failed
    checks: tuple[str, ...] = ()  # the failed delivery checks, as `cite` references


class DiagnosticEvidence:
    """Resolves what this investigation itself recorded; any other reference goes to the run index.

    A diagnostic reference is `cite(operation, digest)`. It resolves only when that operation is
    this investigation's call for this round, about this candidate, under the pinned
    configuration, or is one of `failed`: the failed delivery checks of the recorded failure.
    A bare digest never resolves, so identical bytes from another producer never stand in.
    Build a new one to see operations recorded since.
    """

    def __init__(
        self,
        ledger: Ledger,
        run_id: UUID,
        diagnosis_id: UUID,
        attempt_id,
        base,
        *,
        round: int,
        commit: str,
        failed: tuple[str, ...] = (),
    ):
        self.ledger, self.run_id, self.diagnosis_id = ledger, run_id, diagnosis_id
        self.attempt_id, self.base, self.commit = attempt_id, base, commit
        self.failed = frozenset(failed)
        self.calls = {f"{diagnosis_id}:{round}", f"{diagnosis_id}:{round}:recheck"}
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
        digest, _, producer = ref.partition("@")
        for event in self.completed:
            operation = self.state.operations.get(str(event.operation_id))
            asked = self.requests.get(str(event.operation_id))
            binding = asked.data.get("binding") if asked else None
            if (
                str(event.operation_id) != producer
                or event.data["result_ref"] != digest
                or operation is None
                or operation.spec_id is None
                or asked is None
                or operation.result_ref != digest
                or event.config_version != self.state.pinned_config_ref()
            ):
                continue
            ours = (
                isinstance(binding, dict)
                and operation.name in OPERATIONS
                and binding.get("diagnosis_id") == str(self.diagnosis_id)
                and asked.data.get("call_id") in self.calls
            )
            if not ours and not (ref in self.failed and operation.name in GATES):
                continue
            try:
                arguments = self.ledger.evidence(str(asked.data["arguments_ref"]))
                content = self.ledger.evidence(digest)
            except IntegrityFailure:
                return None
            assert self.state.run is not None and isinstance(arguments, dict)
            if arguments.get("commit_sha") != self.commit or (
                not ours
                and not (isinstance(content, dict) and content.get("passed") is False)
            ):
                continue
            return EvidenceRecord(
                ref=ref,
                kind=EvidenceKind.DIAGNOSTIC,
                project_id=self.state.run.project_id,
                run_id=self.run_id,
                spec_id=operation.spec_id,
                version=str(event.operation_id),  # the producer, not only the bytes
                attempt_id=self.attempt_id,
                commit_sha=self.commit,
                config_ref=event.config_version,
            )
        return None


def analyze(
    parent_id: str,
    child_ids: set[str],
    tests: FailedTests,
    conflicts: Conflicts,
    merge_conflict: bool = False,
) -> tuple[FailureOrigin, tuple[str, ...], str]:
    """Attribute only what ownership evidence proves. Merge order proves nothing.

    Ownership is checked first: a signature never outweighs a failure someone owns, and a
    recorded merge conflict is a repository fact, never an infrastructure fault.
    """
    every = [
        *(item.owner_spec_ids for item in tests.failures),
        *(item.spec_ids for item in conflicts.conflicts),
    ]
    owners = [
        item for item in every if item
    ]  # a failure nobody owns attributes nothing
    if tests.infrastructure:
        if owners or merge_conflict:
            return FailureOrigin.UNKNOWN, (), CONTRADICTED
        return FailureOrigin.INFRASTRUCTURE, (), "Infrastructure failure signature"
    if not every or len(owners) != len(every) or any(len(set(i)) != 1 for i in owners):
        # one unowned failure leaves the attribution of the whole run ambiguous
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
    key: str
    failure_stage: str
    commit_sha: str
    request: DiagnosticRequest
    index: EvidenceIndex
    merge_conflict: bool  # the recorded failure is a merge conflict
    signature: Signature  # what the recorded failed operation reported
    observed: bool  # this round's collectors reproduced that signature
    owned: bool  # this round's collectors found failures someone owns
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

    @tracing_context(enabled=False)  # as in Runtime: no live tracing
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
        started = self.s.ledger.find(run_id, "diagnosis.started", str(diagnosis_id))
        bound = started.data.get("request_ref") if started else None
        record = self.s.state(run_id).diagnoses.get(str(diagnosis_id))
        if bound not in (None, binding(request)) or (
            record is not None and record.report and bound is None
        ):  # a pre-binding verdict cannot show which failure it answered
            raise ValueError("This investigation belongs to another failure")
        # MG10: the investigation enters as a valid `DiagnosticGraphState` of this request.
        validate_channels(
            DiagnosticGraphState,
            {
                "request": request,
                "budget": self._budget(request, record.rounds if record else 0),
            },
        )
        state = self.graph.invoke(
            {
                "run_id": str(run_id),
                "parent_id": str(parent_id),
                "key": key,
                "failure_stage": failure_stage,
                "commit_sha": commit_sha,
                "diagnosis_id": str(diagnosis_id),
                "request": request,
                "index": index,
                "round": 0,
            },
            {
                "recursion_limit": 100,
                "configurable": {CONFIG_KEY_DURABILITY: "async"},
            },
        )
        return state["report"]

    def _budget(self, request: DiagnosticRequest, consumed: int) -> RetryBudgetState:
        return RetryBudgetState(
            kind=BudgetKind.DIAGNOSTIC,
            scope_kind=ScopeKind.DIAGNOSIS,
            scope_id=request.diagnosis_id,
            limit=self.s.policy.factory.retries.diagnostic_rounds,
            consumed=consumed,
        )

    def _cached(self, state: DiagnosticState, report: DiagnosticResult) -> dict:
        """MG03: a recorded verdict is accepted again before it is returned.

        It must still answer the recorded failure this request names, with the rounds it
        recorded and evidence that resolves now. Anything unprovable is unresolved.
        """
        if report.parent_attempt_id is None:
            return {"report": report}  # recorded as unresolved: it answers nothing
        run_id = UUID(state["run_id"])
        concluded = self.s.ledger.find(
            run_id, "diagnosis.concluded", state["diagnosis_id"]
        )
        failure = self._failure(state)
        signature = (
            None if isinstance(failure, str) else self._signature(state, failure)
        )
        why = failure if isinstance(failure, str) else signature
        try:
            recorded = concluded.data.get("rounds") if concluded else None
            rounds = tuple(
                DiagnosticRound.model_validate(item)
                for item in (recorded if isinstance(recorded, list) else ())
            )
        except ValidationError:
            rounds, why = (), "The recorded rounds are unreadable"
        if not isinstance(why, str):
            assert isinstance(signature, Signature)
            accepted = accept_diagnostic_result(
                report,
                request=state["request"],
                known_children=frozenset(UUID(i) for i in self._children(state)),
                rounds=rounds,
                index=self._evidence(
                    {**state, "round": report.round_count or 0, "signature": signature}
                ),
                round_limit=self.s.policy.factory.retries.diagnostic_rounds,
            )
            if not isinstance(accepted, FailureIntent):
                return {"report": accepted}
            why = accepted.error.message
        # Not recorded again: the verdict stays in the ledger, it is only not trusted.
        return {
            "report": report.model_copy(
                update={
                    "origin": FailureOrigin.UNKNOWN,
                    "root_cause": f"The recorded attribution no longer verifies: {why}",
                    "affected_spec_ids": (),
                    "unaffected_spec_ids": tuple(
                        UUID(i) for i in self._children(state)
                    ),
                    "unaffected_complete": True,
                    "evidence_refs": (),
                    "recommended_action": ACTION_FOR_ORIGIN[FailureOrigin.UNKNOWN],
                    "verified": False,
                }
            )
        }

    def _open(self, state: DiagnosticState) -> dict:
        run_id = UUID(state["run_id"])
        record = self.s.state(run_id).diagnoses.get(state["diagnosis_id"])
        if record is not None and record.report:
            return self._cached(state, record.report)
        if record is None:
            self.s.record(
                run_id,
                "diagnosis.started",
                state["diagnosis_id"],
                {
                    "diagnosis_id": state["diagnosis_id"],
                    "failure_stage": state["failure_stage"],
                    "request_ref": binding(state["request"]),  # F6: one failure per id
                },
                spec_id=UUID(state["parent_id"]),
            )
        failure = self._failure(state)
        if isinstance(failure, str):
            return {
                "report": self._conclude(
                    state, FailureOrigin.UNKNOWN, (), failure, (), trusted=False
                )
            }
        signature = self._signature(state, failure)
        if signature == NO_GATE:
            # The request is the recorded failure, but nothing observable can be reproduced:
            # an unresolved verdict that escalates, never a cause.
            return {
                "report": self._conclude(
                    {**state, "signature": Signature()},
                    FailureOrigin.UNKNOWN,
                    (),
                    NO_GATE,
                    (),
                )
            }
        if isinstance(signature, str):
            return {
                "report": self._conclude(
                    state, FailureOrigin.UNKNOWN, (), signature, (), trusted=False
                )
            }
        return {
            "merge_conflict": self._merge_conflict(run_id, failure),
            "signature": signature,
        }

    def _signature(self, state: DiagnosticState, failure) -> Signature | str:
        """H2: the failed operation the event names, or why it names none.

        A failed runner report must be for this candidate; a delivery failure must cite the
        failed delivery check, never the parent test that passed before it.
        """
        run_id = UUID(state["run_id"])
        run, candidate = self.s.state(run_id), state["commit_sha"]
        tests, checks = set(), []
        refs = failure.data.get("evidence_refs") or ()
        for ref in refs:
            digest, _, producer = str(ref).partition("@")
            try:
                content = self.s.ledger.evidence(digest)
            except IntegrityFailure:
                continue
            if not isinstance(content, dict):
                continue
            if "outcomes" in content and "operation_id" in content:
                try:
                    report = TestRunReport.model_validate(content)
                except ValidationError:
                    continue
                if report.commit_sha != candidate:
                    return "The recorded failure's test report is for another candidate"
                tests |= {
                    item.test_id
                    for item in report.outcomes
                    if item.status == TestStatus.FAILED
                }
            elif content.get("passed") is False or content.get("merged") is False:
                # Master cites the failed gate by its producer; equal bytes name no gate.
                operation = run.operations.get(producer)
                if (
                    operation is not None
                    and operation.name in GATES
                    and operation.result_ref == digest
                ):
                    checks.append(str(ref))
        if state["failure_stage"] == "delivery" and not checks:
            # Nothing cited, or a result that is no failed gate: an operation that errored or a
            # refused approval leaves no observable failure to reproduce, so nothing is verified.
            return NO_GATE
        return Signature(frozenset(tests), tuple(dict.fromkeys(checks)))

    def _failure(self, state: DiagnosticState):
        """DG-N01: the recorded failure event this request describes, or why it describes none.

        The event is the one whose `failure_id` is this investigation's key, and the request must
        equal it: attempt, stage, candidate, base, every child commit and the evidence.
        """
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
        failures = [
            item
            for item in self.s.ledger.events(run_id)
            if item.type == "integration.failed" and item.spec_id == parent_id
        ]
        bound = [
            item for item in failures if item.data.get("failure_id") == state["key"]
        ]
        if not bound:
            # shortcut: Master before MG3 records no failure_id; only its latest failure binds,
            # and only by equality below. Remove once every integration.failed carries one.
            bound = [item for item in failures[-1:] if "failure_id" not in item.data]
        if len(bound) != 1:
            return "The ledger records no such integration failure"
        data = bound[0].data
        refs, children = data.get("evidence_refs") or [], data.get("child_commits", [])
        refs = tuple(str(item) for item in refs) if isinstance(refs, list) else None
        try:
            recorded = tuple(
                ChildCommit.model_validate(item)
                for item in (children if isinstance(children, list) else [None])
            )
        except ValueError:
            recorded = None
        if (
            data["stage"],
            data["candidate"],
            str(data.get("attempt_id")),
            data.get("base_commit"),
            recorded,
        ) != (
            request.failure_stage,
            request.candidate_commit,
            str(attempt.attempt_id),
            request.base_commit,
            request.child_commits,
        ) or request.evidence_refs not in {
            refs,
            *((request.dependency_refs,) if refs == () else ()),  # Master's fallback
        }:
            return "Request is not the integration failure the ledger recorded"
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
        return bound[0]

    def _merge_conflict(self, run_id: UUID, failure) -> bool:
        """The failure's own evidence is a merge that reported a conflict."""
        for ref in failure.data.get("evidence_refs") or ():
            try:
                content = self.s.ledger.evidence(str(ref))
            except IntegrityFailure:
                continue
            if isinstance(content, dict) and content.get("merged") is False:
                return True
        return False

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
            "owned": False,
            "observed": False,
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

    def _stopped(self, state, evidence, *results, model=False) -> dict | None:
        """A denial, budget stop or unknown effect ends the investigation; it is never retried."""
        for result in results:
            if result.error is None:
                continue
            path = route(result.error)
            if path == Route.RUNTIME_RETRY or (
                model
                and (
                    path == Route.PAUSE or result.error.code == "corrections_exhausted"
                )
            ):
                raise DiagnosisPaused(result.error, model=model)
            if path not in SOFT:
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
            round=state["round"],
            commit=state["request"].candidate_commit,
            failed=state["signature"].checks,
        )

    def _analyze(self, state: DiagnosticState) -> dict:
        results = {
            name: self._tool(state, name, {"commit_sha": state["commit_sha"]})
            for name in COLLECTORS
        }
        signature = state["signature"]
        evidence = (
            *signature.checks,
            *(
                cite(result.operation_id, result.result_ref)
                for result in results.values()
                if result.result_ref
            ),
        )
        if any(result.error for result in results.values()):
            return self._stopped(state, evidence, *results.values()) or {
                "evidence": evidence
            }
        tests = FailedTests.model_validate(results["get_failed_tests"].output)
        conflicts = Conflicts.model_validate(results["get_merge_conflicts"].output)
        if not self._reproduces(signature, tests, conflicts):
            return {"evidence": evidence, "finding": NOT_OBSERVED, "owned": False}
        origin, affected, cause = analyze(
            state["parent_id"],
            set(self._children(state)),
            tests,
            conflicts,
            state.get("merge_conflict", False),
        )
        owned = any(item.owner_spec_ids for item in tests.failures) or bool(
            conflicts.conflicts
        )
        state = {**state, "finding": cause, "evidence": evidence}
        if origin == FailureOrigin.UNKNOWN:
            if cause in (MIXED, UNRELATED):
                return {"report": self._conclude(state, origin, (), cause, evidence)}
            return {
                "evidence": evidence,
                "finding": cause,
                "owned": owned,
                "observed": True,
            }
        return {
            "evidence": evidence,
            "finding": cause,
            "report": self._conclude(state, origin, affected, cause, evidence),
        }

    @staticmethod
    def _reproduces(
        signature: Signature, tests: FailedTests, conflicts: Conflicts | None = None
    ) -> bool:
        """H2: an observation about this failure names every test its failed run reported.

        An observation of nothing at all (no failed test, conflict or signature) reproduces
        nothing, so it is not evidence about this failure.
        """
        seen = (
            tests.failures
            or tests.infrastructure
            or (conflicts and conflicts.conflicts)
        )
        return bool(seen) and signature.tests <= {item.test for item in tests.failures}

    def _investigate(self, state: DiagnosticState) -> dict:
        run_id, parent_id = UUID(state["run_id"]), UUID(state["parent_id"])
        if not state.get("observed"):  # nothing observed is about the recorded failure
            return {"proposed": (), "hypothesis": None}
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
        if stopped := self._stopped(state, state["evidence"], result, model=True):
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
            recheck = FailedTests.model_validate(test.output or {})
            # Ownership comes first (F3): a signature never outweighs a failure someone owns.
            seen = (
                test.output is not None
                and recheck.infrastructure
                and self._reproduces(state["signature"], recheck)
                and not any(item.owner_spec_ids for item in recheck.failures)
                and not state.get("owned")
                and not state.get("merge_conflict")
            )
            targeted = {
                "reproduced": seen,
                "spec_ids": [],
                "ref": test.result_ref and cite(test.operation_id, test.result_ref),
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
            targeted = (
                {**test.output, "ref": cite(test.operation_id, test.result_ref)}
                if test.output and test.result_ref
                else None
            )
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
            if stopped := self._stopped(state, state["evidence"], review, model=True):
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
                "budget": self._budget(request, len(rounds)),
                "rounds": rounds,
                "result": report,
            },
        )
        return self._record_report(state, report, rounds)

    def _record_report(
        self, state, report: DiagnosticResult, rounds=()
    ) -> DiagnosticResult:
        self.s.record(
            UUID(state["run_id"]),
            "diagnosis.concluded",
            state["diagnosis_id"],
            # the rounds let a later reader accept the verdict again (MG03)
            {"report": report, "rounds": rounds},
            spec_id=UUID(state["parent_id"]),
        )
        return report


def binding(request: DiagnosticRequest) -> str:
    """The failure a request names. Dependency refs follow readiness, which a verdict may revoke."""
    return evidence_ref(request.model_dump(mode="json", exclude={"dependency_refs"}))
