"""A scriptable offline world: mock agents and mock operations.

Scripts are FIFO lists under a key; an empty script means success. Keys use
specification names, e.g. `review:api`, `tests:ui`, `integration:db`, `ci`.

`diagnose` holds one fixture per (recorded failure, diagnostic round). Every fixture must name
the failure it describes: its `stage` and either `failure` (the failure_id) or `failed` (the
failed tests, or the failed operation of a delivery or merge failure), plus optionally
`candidate`, `round` (default 1: a fixture per round of one failure) and `nth` (which of the
run's recorded failures it is; unset, any). The first two rounds of one failure and two
failures of the same stage and test would otherwise be indistinguishable. A fixture without attribution is rejected with
`UnattributedFixture` when it is scripted. Only the investigation whose recorded failure
matches takes it, in the round it names; it is then bound to that (failure, round), recorded
in `consumed`, and never reused. No match, or two matches, binds nothing and is recorded in
`refused`: the round observes nothing.
Once taken it answers every collector, recheck and targeted test of the round:
`tests` (the failed tests observed; never filled in from the recorded failure),
`failures`/`conflicts` (owner names; one list per observed test, so fewer owners than tests
leaves the rest unowned), `infrastructure`, `recheck` (what a second `get_failed_tests`
observes) and `reproduces` (the scopes whose failure a targeted test reproduces; `[]` is the
parent itself). `targeted` entries are `{stage, failure|failed, round, reproduced}`.
"""

from collections import defaultdict
from uuid import uuid4

from navora.contracts.agent import PlannerInput
from navora.contracts.evidence import TestStatus
from navora.contracts.state import Role
from navora.graph import workflow_tools as ops
from navora.graph.models import ModelRequest, ModelResponse, Usage
from navora.identifiers import commit_id, derive
from navora.ledger.store import IntegrityFailure, Ledger
from navora.tools.contracts import NOT_EXECUTED


class UnattributedFixture(ValueError):
    """A diagnostic fixture that does not say which recorded failure it describes."""


def attributed(name: str, item) -> None:
    """Reject a fixture that names no stage and no failure identity, or contradicts itself."""
    if not isinstance(item, dict):
        raise UnattributedFixture(f"{name} fixture {item!r} is not an attributed dict")
    if item.get("stage") not in {"integration", "parent_tests", "delivery"}:
        raise UnattributedFixture(f"{name} fixture names no known stage: {item!r}")
    failed = item.get("failed")
    if not (
        item.get("failure") or (failed and all(isinstance(x, str) for x in failed))
    ):
        raise UnattributedFixture(
            f"{name} fixture names no failure or failed test: {item!r}"
        )
    if not isinstance(item.get("round", 1), int) or item.get("round", 1) < 1:
        raise UnattributedFixture(f"{name} fixture names no valid round: {item!r}")
    if name == "targeted" and not isinstance(item.get("reproduced"), bool):
        raise UnattributedFixture(f"targeted fixture says nothing reproduced: {item!r}")
    if len(item.get("failures", ())) > len(item.get("tests", ())):
        raise UnattributedFixture(
            f"{name} fixture owns failures of no observed test: {item!r}"
        )


class Scripts(defaultdict):
    """Scripts by key; the diagnostic ones are checked as they are scripted."""

    def __init__(self, items):
        super().__init__(list)
        for key, value in items.items():
            self[key] = value

    def __setitem__(self, key, value):
        value = list(value)
        if key in ("diagnose", "targeted"):
            for item in value:
                attributed(key, item)
        super().__setitem__(key, value)


class MockWorld:
    def __init__(
        self,
        *,
        score: float = 20,
        children: tuple[dict, ...] = (),
        scripts: dict | None = None,
    ):
        self.score, self.children = score, children
        self.scripts = Scripts(scripts or {})
        self.effects: dict[str, object] = {}
        self.performed: list[str] = []
        self.invocations: list[tuple[Role, str]] = []
        self.bound: dict[tuple[str, int], dict] = {}  # (diagnosis, round) -> fixture
        self.decided: dict[tuple[str, int], bool] = {}  # (diagnosis, round) -> targeted
        self.consumed: list[tuple[str, int, dict]] = []  # (failure_id, round, fixture)
        self.refused: list[tuple[str, int, str]] = []  # (failure_id, round, why)
        self.asked: defaultdict[tuple[str, int], int] = defaultdict(int)
        self.ledger: Ledger | None = None

    def bind(self, ledger: Ledger) -> MockWorld:
        self.ledger = ledger
        return self

    def take(self, key: str, default=True):
        return self.scripts[key].pop(0) if self.scripts[key] else default

    def name(self, run_id, spec_id) -> str:
        spec = self.ledger.state(run_id).specs.get(str(spec_id))
        return spec.spec_name if spec else "root"

    def ids(self, run_id, names) -> tuple[str, ...]:
        specs = self.ledger.state(run_id).specs.values()
        by_name = {spec.spec_name: str(spec.spec_id) for spec in specs}
        return tuple(by_name.get(name, name) for name in names)

    # Operations -----------------------------------------------------------

    def verify(self, name, context, arguments):
        return self.effects.get(str(context.operation_id), NOT_EXECUTED)

    def perform(self, name, context, arguments):
        label = self.name(context.run_id, context.spec_id)
        self.performed.append(f"{name}:{getattr(arguments, 'subject', label)}")
        result = getattr(self, f"_{name}")(context, arguments, label)
        self.effects[str(context.operation_id)] = result
        return result

    def _run_tests(self, context, arguments, label):
        key = {
            "unit": f"tests:{arguments.subject}",
            "integration": f"integration:{arguments.subject}",
            "parent": "parent_tests",
        }[arguments.suite]
        passed = self.take(key)
        failures = () if passed else (f"{key} failed",)
        if not isinstance(arguments, ops.TestRun):  # run_tests 1.0.0
            return ops.TestReport(passed=passed, failures=failures)
        # The runner reports each requested test; a failing script fails the first one.
        return ops.TestRunReport(
            passed=passed,
            failures=failures,
            operation_id=context.operation_id,
            commit_sha=arguments.commit_sha,
            outcomes=tuple(
                ops.TestCase(
                    test_id=test_id,
                    status=(
                        TestStatus.PASSED if passed or index else TestStatus.FAILED
                    ),
                )
                for index, test_id in enumerate(arguments.tests)
            ),
        )

    def _merge_child(self, context, arguments, label):
        child = self.name(context.run_id, arguments.child_spec_id)
        if not self.take(f"merge_child:{child}"):
            return ops.MergeChildResult(merged=False)
        return ops.MergeChildResult(
            merged=True,
            integrated_commit=commit_id(arguments.base_commit, arguments.child_commit),
        )

    def _round(self, context) -> tuple[str, int] | None:
        assert self.ledger is not None
        record = self.ledger.state(context.run_id).diagnoses.get(
            str(context.diagnosis_id)
        )
        return (str(context.diagnosis_id), record.rounds) if record else None

    def _event(self, context):
        """The recorded integration failure this operation's investigation answers."""
        assert self.ledger is not None
        for item in self.ledger.events(context.run_id):
            if (
                item.type == "integration.failed"
                and "failure_id" in item.data
                and derive(context.run_id, "diagnosis", item.data["failure_id"])
                == context.diagnosis_id
            ):
                return item
        return None

    def _failure(self, context) -> dict:
        event = self._event(context)
        return event.data if event else {}

    def _content(self, ref):
        assert self.ledger is not None
        try:
            return self.ledger.evidence(str(ref))
        except IntegrityFailure:  # an unreadable reference names nothing
            return None

    def _signature(self, context) -> list[str]:
        """The tests the recorded failure's runner report failed."""
        assert self.ledger is not None
        tests: list[str] = []
        for ref in self._failure(context).get("evidence_refs", ()):
            report = self._content(ref)
            if isinstance(report, dict) and "outcomes" in report:
                tests += [
                    item.test_id
                    for item in ops.TestRunReport.model_validate(report).outcomes
                    if item.status == TestStatus.FAILED
                ]
        return tests

    def _identity(self, context) -> set[str]:
        """What the recorded failure failed: its failed tests, or the failed operation it cites.

        A delivery failure that cites no failed operation (Master records the passing parent
        test) falls back to the last failed gate on the candidate before it, as the graph does.
        """
        assert self.ledger is not None
        event, run = self._event(context), self.ledger.state(context.run_id)
        assert event is not None
        names = set(self._signature(context))
        for ref in event.data.get("evidence_refs", ()):
            content = self._content(ref)
            if (
                isinstance(content, dict)
                and "outcomes" not in content
                and (content.get("passed") is False or content.get("merged") is False)
            ):
                names |= {
                    item.name
                    for item in run.operations.values()
                    if item.result_ref == str(ref)
                }
        if names or event.data.get("stage") != "delivery":
            return names
        events = self.ledger.events(context.run_id)
        asked = {
            str(item.operation_id): item
            for item in events
            if item.type == "tool.requested"
        }
        for item in events[: events.index(event)]:
            operation = run.operations.get(str(item.operation_id))
            if item.type != "tool.completed" or operation is None:
                continue
            if operation.name not in ("greptile_review", "run_ci_checks"):
                continue
            arguments = self._content(
                asked[str(item.operation_id)].data["arguments_ref"]
            )
            result = self._content(operation.result_ref)
            if (
                isinstance(arguments, dict)
                and isinstance(result, dict)
                and arguments.get("commit_sha") == event.data.get("candidate")
            ):
                names = {operation.name} if result.get("passed") is False else set()
        return names

    def _matches(
        self, item: dict, failure: dict, identity: set[str], number: int, nth: int
    ):
        return (
            item["stage"] == failure.get("stage")
            and item.get("nth", nth) == nth
            and item.get("round", 1) == number
            and item.get("failure", failure.get("failure_id"))
            == failure.get("failure_id")
            and item.get("candidate", failure.get("candidate"))
            == failure.get("candidate")
            and ("failed" not in item or set(item["failed"]) == identity)
        )

    def _fixture(self, context, name: str) -> dict:
        """The one fixture attributed to this recorded failure and round, or none.

        Fixtures of other failures, stages or rounds are left alone. Two candidates are
        ambiguous: neither is taken and the round observes nothing.
        """
        assert self.ledger is not None
        key = self._round(context)
        event = self._event(context)
        if key is None or event is None:
            return {}
        if key in self.bound and name == "diagnose":
            return self.bound[key]
        failure, number = event.data, key[1]
        identity = self._identity(context)
        nth = 1 + sum(  # the failure's place among the run's recorded failures
            item.type == "integration.failed" and item.sequence < event.sequence
            for item in self.ledger.events(context.run_id)
        )
        script = self.scripts[name]
        found = [
            index
            for index, item in enumerate(script)
            if self._matches(item, failure, identity, number, nth)
        ]
        if len(found) != 1:
            self.refused.append(
                (
                    failure["failure_id"],
                    number,
                    "ambiguous" if found else "unattributed",
                )
            )
            return {}
        item = script.pop(found[0])
        self.consumed.append((failure["failure_id"], number, item))
        return item

    def _evidence(self, context) -> dict:
        """The fixture of the asking investigation's round; outside one there is nothing to observe."""
        key = self._round(context)
        if key is not None and key not in self.bound:
            self.bound[key] = self._fixture(context, "diagnose")
        return self.bound.get(key, {})

    def _get_failed_tests(self, context, arguments, label):
        evidence, key = self._evidence(context), self._round(context)
        if key is not None:
            self.asked[key] += 1
        if key is not None and self.asked[key] > 1:  # the graph's recheck, same round
            evidence = evidence.get("recheck", evidence)
        owners = list(evidence.get("failures", ()))
        # Only the tests the fixture declares are observed; an omitted name is never filled in.
        return ops.FailedTests(
            failures=tuple(
                ops.Failure(
                    test=name,
                    owner_spec_ids=(
                        self.ids(context.run_id, owners[index])
                        if index < len(owners)
                        else ()
                    ),
                )
                for index, name in enumerate(evidence.get("tests", ()))
            ),
            infrastructure=evidence.get("infrastructure", False),
        )

    def _get_merge_conflicts(self, context, arguments, label):
        return ops.Conflicts(
            conflicts=tuple(
                ops.Conflict(path="api.py", spec_ids=self.ids(context.run_id, owners))
                for owners in self._evidence(context).get("conflicts", ())
            )
        )

    def _get_git_diff(self, context, arguments, label):
        return ops.Diff(diff=f"diff of {arguments.commit_sha}")

    def _get_dependency_graph(self, context, arguments, label):
        children = self.ledger.state(context.run_id).child_specs
        return ops.DependencyGraph(
            dependencies={
                key: tuple(str(item) for item in child.dependency_ids)
                for key, child in children.items()
            }
        )

    def _run_targeted_test(self, context, arguments, label):
        # The recorded failure's fixture decides; the proposed scopes are never echoed as proof.
        scopes = self._evidence(context).get("reproduces")
        key = self._round(context)
        if key is None:  # outside an investigation nothing is observed or reproduced
            return ops.TargetedResult(reproduced=False, spec_ids=())
        if key not in self.decided:  # one decision per (failure, round)
            scripted = bool(
                self.scripts["targeted"]
            )  # none scripted: the default succeeds
            fixture = self._fixture(context, "targeted") if scripted else {}
            self.decided[key] = fixture.get("reproduced", not scripted)
        reproduced = scopes is not None and self.decided[key]
        return ops.TargetedResult(
            reproduced=reproduced,
            spec_ids=self.ids(context.run_id, scopes) if reproduced else (),
        )

    def _greptile_review(self, context, arguments, label):
        return ops.CheckResult(passed=self.take("greptile"))

    def _run_ci_checks(self, context, arguments, label):
        return ops.CheckResult(passed=self.take("ci"))

    def _push_branch(self, context, arguments, label):
        return arguments

    def _create_pull_request(self, context, arguments, label):
        return ops.PullRequestResult(
            pr_url=f"mock://pr/{context.run_id}", commit_sha=arguments.commit_sha
        )

    def _merge_pull_request(self, context, arguments, label):
        merged = self.take("merge")
        return ops.MergeResult(
            merged=merged,
            merged_sha=commit_id("main", arguments.commit_sha) if merged else None,
        )

    def _deploy(self, context, arguments, label):
        return ops.DeployResult(deployed=self.take("deploy"))


class MockModel:
    """Role-aware mock inference. A scripted value replaces the default response."""

    mock = True
    capacity = 200_000
    output_reserve = 4_000

    def __init__(self, world: MockWorld):
        self.world = world

    def complete(self, request: ModelRequest) -> ModelResponse:
        label = self.world.name(request.run_id, request.spec_id)
        self.world.invocations.append((request.role, label))
        scripted = self.world.take(f"{request.role.value}:{label}", None)
        if isinstance(scripted, ModelResponse):
            return scripted
        output = (
            scripted
            if scripted is not None
            else getattr(self, f"_{request.role.value}")(request, label)
        )
        return ModelResponse(
            final=output, usage=Usage(input_tokens=100, output_tokens=20)
        )

    def _orchestrator(self, request, label):
        score = self.world.score
        level = "L1" if score < 50 else "L2" if score < 75 else "L3"
        return {
            "complexity_level": level,
            "complexity_score": score,
            "risk_assessment": "mock",
            "execution_strategy": "mock",
        }

    def _researcher(self, request, label):
        payload = next(item for item in request.context if item.ref == "specification")
        diagnosing = "What caused the" in payload.content
        hypothesis = self.world.take("hypothesis", None) if diagnosing else None
        output = {
            "findings": [{"description": "mock finding", "source_refs": ["mock"]}],
            "sources": ["mock"],
        }
        if hypothesis:
            refs = [
                word
                for word in payload.content.replace('"', " ").split()
                if word.startswith("sha256:")
            ]
            output["hypotheses"] = [
                {
                    "origin": hypothesis["origin"],
                    "root_cause": "mock cause",
                    "affected_spec_ids": list(
                        self.world.ids(request.run_id, hypothesis.get("affected", ()))
                    ),
                    "evidence_refs": hypothesis.get("evidence_refs", refs),
                }
            ]
        return output

    def _children(self, request, payload: PlannerInput) -> list[dict]:
        """Each child states its own acceptance criteria and, by default, covers every key (O-07)."""
        assert self.world.ledger is not None
        intake = self.world.ledger.state(request.run_id).intake
        # The pre-boundary Master caller supplies no keys. Its offline decomposition
        # fixtures still need intake coverage when running this track independently.
        keys = {
            "requirement_keys": list(payload.requirement_keys),
            "criterion_keys": list(payload.criterion_keys),
        }
        if not any(keys.values()):
            keys = {
                name: [
                    item.key
                    for item in getattr(intake, field, ())
                    if hasattr(item, "key")
                ]
                for name, field in (
                    ("requirement_keys", "requirements"),
                    ("criterion_keys", "acceptance_criteria"),
                )
            }
        return [
            {"acceptance_criteria": [f"{child['key']} works"], **keys, **child}
            for child in self.world.children
        ]

    def _planner(self, request, label):
        payload = PlannerInput.model_validate_json(
            next(
                item.content for item in request.context if item.ref == "specification"
            )
        )
        return {
            "steps": [
                {
                    "task_id": str(uuid4()),
                    "task_name": "implement",
                    "objective": "implement",
                    "success_criteria": ["done"],
                    "requirement_keys": list(payload.requirement_keys),
                    "criterion_keys": list(payload.criterion_keys),
                }
            ],
            "success_criteria": ["done"],
            "children": self._children(request, payload),
        }

    def _builder(self, request, label):
        return {
            "artifacts": [f"mock:{label}"],
            "implementation_notes": ["built"],
            "self_check_passed": True,
        }

    def _reviewer(self, request, label):
        approved = self.world.take(f"review:{label}")
        critique = (
            [] if approved else [{"description": "mock defect", "severity": "BLOCKER"}]
        )
        return {"approved": approved, "critique": critique}
