"""A scriptable offline world: mock agents and mock operations.

Scripts are FIFO lists under a key; an empty script means success. Keys use
specification names, e.g. `review:api`, `tests:ui`, `integration:db`, `ci`.

`diagnose` holds one fixture per diagnostic round. A fixture may name the recorded failure
it describes (`failure`: its failure_id, `stage`); only that failure's investigation takes it.
Once taken it is bound to that investigation and round, and every collector, recheck and
targeted test of the round answers from it: `failures`/`conflicts` (owner names),
`infrastructure`, `recheck` (what a second `get_failed_tests` observes) and `reproduces`
(the scopes whose failure a targeted test reproduces; `[]` is the parent itself).
`failures` observe the tests the recorded failure's runner report failed, unless `tests`
names others: an observation that does not carry the failed test is not about that failure.
"""

from collections import defaultdict
from uuid import uuid4

from navora.contracts.evidence import TestStatus
from navora.contracts.state import Role
from navora.graph import workflow_tools as ops
from navora.graph.models import ModelRequest, ModelResponse, Usage
from navora.identifiers import commit_id, derive
from navora.ledger.store import Ledger
from navora.tools.contracts import NOT_EXECUTED


class MockWorld:
    def __init__(
        self,
        *,
        score: float = 20,
        children: tuple[dict, ...] = (),
        scripts: dict | None = None,
    ):
        self.score, self.children = score, children
        self.scripts = defaultdict(
            list, {key: list(value) for key, value in (scripts or {}).items()}
        )
        self.effects: dict[str, object] = {}
        self.performed: list[str] = []
        self.invocations: list[tuple[Role, str]] = []
        self.bound: dict[tuple[str, int], dict] = {}  # (diagnosis, round) -> fixture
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

    def _failure(self, context) -> dict:
        """The recorded integration failure this operation's investigation answers."""
        assert self.ledger is not None
        for item in self.ledger.events(context.run_id):
            if (
                item.type == "integration.failed"
                and "failure_id" in item.data
                and derive(context.run_id, "diagnosis", item.data["failure_id"])
                == context.diagnosis_id
            ):
                return item.data
        return {}

    def _signature(self, context) -> list[str]:
        """The tests the recorded failure's runner report failed."""
        assert self.ledger is not None
        tests: list[str] = []
        for ref in self._failure(context).get("evidence_refs", ()):
            report = self.ledger.evidence(str(ref))
            if isinstance(report, dict) and "outcomes" in report:
                tests += [
                    item.test_id
                    for item in ops.TestRunReport.model_validate(report).outcomes
                    if item.status == TestStatus.FAILED
                ]
        return tests

    def _evidence(self, context) -> dict:
        """The fixture of the asking investigation's round; outside one there is nothing to observe.

        A fixture that names another failure or stage is left for the investigation it describes.
        """
        key = self._round(context)
        if key is None:
            return {}
        if key not in self.bound:
            failure = self._failure(context)
            script = self.scripts["diagnose"]
            found = next(
                (
                    index
                    for index, item in enumerate(script)
                    if item.get("failure", failure.get("failure_id"))
                    == failure.get("failure_id")
                    and item.get("stage", failure.get("stage")) == failure.get("stage")
                ),
                None,
            )
            self.bound[key] = {} if found is None else script.pop(found)
        return self.bound[key]

    def _get_failed_tests(self, context, arguments, label):
        evidence, key = self._evidence(context), self._round(context)
        if key is not None:
            self.asked[key] += 1
        if key is not None and self.asked[key] > 1:  # the graph's recheck, same round
            evidence = evidence.get("recheck", evidence)
        owners = list(evidence.get("failures", ()))
        failed = evidence.get("tests", self._signature(context))
        # Each failed test is observed, owned by the fixture's owner when it names one.
        names = [
            *failed,
            *(f"test_{index}" for index in range(len(failed), len(owners))),
        ]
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
                for index, name in enumerate(names)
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
        reproduced = scopes is not None and self.take("targeted")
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

    def _children(self, request) -> list[dict]:
        """Each child states its own acceptance criteria and, by default, covers every key (O-07)."""
        assert self.world.ledger is not None
        intake = self.world.ledger.state(request.run_id).intake
        keys = {
            "requirement_keys": [
                item.key
                for item in getattr(intake, "requirements", ())
                if hasattr(item, "key")
            ],
            "criterion_keys": [
                item.key
                for item in getattr(intake, "acceptance_criteria", ())
                if hasattr(item, "key")
            ],
        }
        return [
            {"acceptance_criteria": [f"{child['key']} works"], **keys, **child}
            for child in self.world.children
        ]

    def _planner(self, request, label):
        return {
            "steps": [
                {
                    "task_id": str(uuid4()),
                    "task_name": "implement",
                    "objective": "implement",
                    "success_criteria": ["done"],
                }
            ],
            "success_criteria": ["done"],
            "children": self._children(request),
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
