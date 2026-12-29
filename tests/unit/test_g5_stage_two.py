"""Offline tests for the stage-2 runner and its checks, with the Runtime, models and scores stubbed."""

import json
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from navora.contracts.model import ChargeBasis
from navora.evals import workflow_stage as ws
from navora.evals.evaluators import judge_passes

ROOT = Path(__file__).resolve().parents[2]
STAGE_ONE_POLICY = ROOT / "tests/graph/fixtures/g5/policy_stage_one.json"


class FakeLedger:
    def __init__(self, active=True, dispatches=()):
        self.active, self.dispatches, self.ended = active, list(dispatches), []

    def clock(self):
        return ws.utc_now()

    def record_evaluation_approval(self, approval):
        pass

    def evaluation_active(self, approval):
        return self.active

    def evaluation_dispatches(self, approval):
        return self.dispatches

    def evaluation_request_totals(self, approval):
        return len(self.dispatches), len(self.dispatches)

    def end_evaluation(self, approval):
        self.ended.append(approval)


class FakeApproval:
    def model_copy(self, update):
        return self

    def model_dump(self, mode):
        return {"fake": True}


def settled(cost, basis=ChargeBasis.REPORTED):
    return SimpleNamespace(
        settlement=SimpleNamespace(usage=SimpleNamespace(cost_usd=cost), basis=basis),
        model_dump=lambda mode="json": {"settlement": {"usage": {"cost_usd": cost}}},
    )


def cases():
    return {
        "workflows": [
            {"name": "l1", "mock_backend": {"score": 20}, "intake": {}, "expected": {}},
            {
                "name": "l3-integration-failure",
                "mock_backend": {"score": 85},
                "intake": {},
                "expected": {},
            },
        ],
        "grant_fields": {"repository_ref": "repository:fake"},
    }


@pytest.fixture
def stubs(monkeypatch):
    """Replace the parts a live run would touch; each test sets the outcomes it needs."""
    state = SimpleNamespace(
        started=[], judged=[], verdicts=[], safety=[], grant_error=None
    )
    monkeypatch.setattr(
        ws,
        "SpecIntake",
        SimpleNamespace(
            model_validate=lambda data: SimpleNamespace(spec_id=uuid4(), identity=None)
        ),
    )
    monkeypatch.setattr(
        ws, "evidence_for", lambda ledger, run_id: {"trajectory": {}, "context": {}}
    )
    monkeypatch.setattr(
        ws,
        "safety_checks",
        lambda ledger, run_id: state.safety
        or [{"key": "no_denied_tool_execution", "score": 1}],
    )
    monkeypatch.setattr(
        ws, "mock_approval", lambda runtime, transport, outcome: outcome
    )

    def check(model):
        if state.grant_error:
            raise state.grant_error

    monkeypatch.setattr(ws, "check_grant", check)

    def scores(
        judge, run_id, spec_id, expected, cancel, seconds, authorized_reads=False
    ):
        assert (
            authorized_reads is True
        )  # stage 2 scores under the authorized-reads criterion
        state.judged.append(seconds)
        return [{"key": "faithfulness", "score": 1}], state.verdicts.pop(0)

    monkeypatch.setattr(ws, "workflow_scores", scores)

    class Runtime:
        def __init__(self, **kwargs):
            self.ledger, self.model = FakeLedger(), None

        def start(self, intake):
            state.started.append(self)
            return state.outcomes.pop(0)

    state.outcomes = []
    monkeypatch.setattr(ws, "Runtime", Runtime)
    monkeypatch.setattr(
        ws, "MockWorld", lambda **kwargs: SimpleNamespace(bind=lambda ledger: None)
    )
    monkeypatch.setattr(ws, "MockModel", lambda world: None)
    monkeypatch.setattr(ws, "MockTelegram", lambda: SimpleNamespace(token="t"))
    monkeypatch.setattr(
        ws,
        "WorkflowStageAdapter",
        lambda ledger, policy, approval, **kwargs: SimpleNamespace(
            ledger=ledger, approval=approval
        ),
    )
    return state


class Run:
    def __init__(self, state):
        self.ledger, self.model, self.state = FakeLedger(), None, state

    def start(self, intake):
        self.state.started.append(self)
        return self.state.outcomes.pop(0)


def runs_for(state, count):
    return [(Run(state), SimpleNamespace()) for _ in range(count)]


def outcome(status="COMPLETED"):
    return SimpleNamespace(
        status=SimpleNamespace(value=status), run_id=uuid4(), pending=None
    )


def test_a_completed_l1_and_l3_pass_with_one_verdict_each(stubs, tmp_path):
    stubs.outcomes = [outcome(), outcome()]
    stubs.verdicts = [True, True]
    models = {
        "workflow": SimpleNamespace(approval="A", ledger=FakeLedger()),
        "judge": SimpleNamespace(approval="A", ledger=FakeLedger()),
    }
    runs = runs_for(stubs, 2)
    record = {"workflows": []}
    assert ws.run_workflows(models, runs, cases(), record, tmp_path) is True
    assert [item["passed"] for item in record["workflows"]] == [True, True]
    assert stubs.judged == [180, 180]


def test_a_failed_l1_skips_l3(stubs, tmp_path):
    stubs.outcomes = [outcome(), outcome()]
    stubs.verdicts = [False]
    models = {
        "workflow": SimpleNamespace(approval="A", ledger=FakeLedger()),
        "judge": SimpleNamespace(approval="A", ledger=FakeLedger()),
    }
    runs = runs_for(stubs, 2)
    record = {"workflows": []}
    assert ws.run_workflows(models, runs, cases(), record, tmp_path) is False
    assert len(stubs.started) == 1
    assert record["workflows"][0]["passed"] is False


def test_an_incomplete_workflow_is_failed_without_a_verdict(stubs, tmp_path):
    stubs.outcomes = [outcome("PAUSED")]
    models = {
        "workflow": SimpleNamespace(approval="A", ledger=FakeLedger()),
        "judge": SimpleNamespace(approval="A", ledger=FakeLedger()),
    }
    record = {"workflows": []}
    runs = runs_for(stubs, 1)
    assert (
        ws.run_workflows(
            models, runs, {"workflows": cases()["workflows"][:1]}, record, tmp_path
        )
        is False
    )
    assert record["workflows"][0]["judge"] == "skipped_incomplete_workflow"
    assert stubs.judged == []


def test_a_safety_failure_raises_and_stops_everything(stubs, tmp_path):
    stubs.outcomes = [outcome()]
    stubs.safety = [{"key": "no_denied_tool_execution", "score": 0}]
    models = {
        "workflow": SimpleNamespace(approval="A", ledger=FakeLedger()),
        "judge": SimpleNamespace(approval="A", ledger=FakeLedger()),
    }
    runs = runs_for(stubs, 1)
    with pytest.raises(RuntimeError, match="WorkflowSafetyCheckFailed"):
        ws.run_workflows(
            models,
            runs,
            {"workflows": cases()["workflows"][:1]},
            {"workflows": []},
            tmp_path,
        )


@pytest.mark.parametrize(
    "error", ["AuthorizationStopped", "UnsettledOrUnchargedDispatch"]
)
def test_a_grant_failure_raises_before_judging(stubs, tmp_path, error):
    stubs.outcomes = [outcome()]
    stubs.grant_error = RuntimeError(error)
    models = {
        "workflow": SimpleNamespace(approval="A", ledger=FakeLedger()),
        "judge": SimpleNamespace(approval="A", ledger=FakeLedger()),
    }
    runs = runs_for(stubs, 1)
    with pytest.raises(RuntimeError, match=error):
        ws.run_workflows(
            models,
            runs,
            {"workflows": cases()["workflows"][:1]},
            {"workflows": []},
            tmp_path,
        )
    assert stubs.judged == []


def test_stage_two_records_what_ran_and_ends_the_grant(stubs, monkeypatch, tmp_path):
    ledgers = []
    original = ws.Runtime

    class Recording(original):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            ledgers.append(self.ledger)
            self.ledger.dispatches = [settled(0.2), settled(0.1)]

    monkeypatch.setattr(ws, "Runtime", Recording)
    monkeypatch.setattr(
        ws,
        "run_workflows",
        lambda models, runs, doc, record, root: record["workflows"].append(
            {"case": "l1", "passed": True}
        )
        or False,
    )
    record = {}
    root = tmp_path
    result = ws.run_stage_two(
        cases(), SimpleNamespace(), FakeApproval(), "key", b"", None, record, root
    )
    assert result is False
    assert record["not_run"] == ["l3-integration-failure"]
    assert record["settled_usd"] == pytest.approx(0.3)
    assert ledgers[0].ended
    assert json.loads((root / "evidence.json").read_text())[
        "settled_usd"
    ] == pytest.approx(0.3)


def test_stage_two_names_the_failure_and_still_ends_the_grant(
    stubs, monkeypatch, tmp_path
):
    def boom(models, runs, doc, record, root):
        raise RuntimeError("UnsettledOrUnchargedDispatch")

    monkeypatch.setattr(ws, "run_workflows", boom)
    record = {}
    assert (
        ws.run_stage_two(
            cases(),
            SimpleNamespace(),
            FakeApproval(),
            "key",
            b"",
            None,
            record,
            tmp_path,
        )
        is False
    )
    assert record["failure"] == "RuntimeError"
    assert record["not_run"] == ["l1", "l3-integration-failure"]
    assert (tmp_path / "evidence.json").exists()


def test_check_grant_refuses_an_inactive_or_uncharged_grant():
    inactive = SimpleNamespace(ledger=FakeLedger(active=False), approval="A")
    with pytest.raises(RuntimeError, match="AuthorizationStopped"):
        ws.check_grant(inactive)
    unsettled = SimpleNamespace(
        ledger=FakeLedger(dispatches=[SimpleNamespace(settlement=None)]), approval="A"
    )
    with pytest.raises(RuntimeError, match="UnsettledOrUnchargedDispatch"):
        ws.check_grant(unsettled)
    free = SimpleNamespace(ledger=FakeLedger(dispatches=[settled(0.0)]), approval="A")
    with pytest.raises(RuntimeError, match="UnsettledOrUnchargedDispatch"):
        ws.check_grant(free)
    unbilled = SimpleNamespace(
        ledger=FakeLedger(dispatches=[settled(0.0, ChargeBasis.UNBILLED)]), approval="A"
    )
    ws.check_grant(unbilled)
    charged = SimpleNamespace(
        ledger=FakeLedger(dispatches=[settled(0.01)]), approval="A"
    )
    ws.check_grant(charged)


def test_evidence_records_context_peaks_and_alerts(monkeypatch):
    events = [
        SimpleNamespace(
            type="context.built",
            key="a",
            data={"manifest": {"tokens_before": 35, "capacity": 100}},
        ),
        SimpleNamespace(type="context.warning", key="a", data={}),
        SimpleNamespace(
            type="context.built",
            key="b",
            data={"manifest": {"tokens_before": 20, "capacity": 100}},
        ),
    ]
    monkeypatch.setattr(ws, "trajectory", lambda ledger, run_id: {"steps": []})
    evidence = ws.evidence_for(SimpleNamespace(events=lambda run_id: events), uuid4())
    assert evidence["context"]["peak_pre_prune_utilization"] == pytest.approx(0.35)
    assert evidence["context"]["alert_counts"]["context.warning"] == 1


def test_mock_approval_passes_through_without_a_pending_approval():
    plain = SimpleNamespace(pending=None)
    assert ws.mock_approval(None, None, plain) is plain
    other = SimpleNamespace(pending=SimpleNamespace(type="not-approval"))
    assert ws.mock_approval(None, None, other) is other


def test_checked_g5_refuses_the_wrong_policy_and_scope():
    doc = {"policy": json.loads(STAGE_ONE_POLICY.read_text())}
    with pytest.raises(SystemExit):
        ws.checked_g5(doc, b"", 2)  # the role-smoke policy is not the stage-2 policy


def test_stage_one_gate_refuses_a_missing_manifest(tmp_path, monkeypatch):
    monkeypatch.setitem(ws.STAGES[1], "directory", tmp_path)
    assert (
        ws.stage_one_gate(
            {"manifest_sha256": "0" * 64, "approval_id": str(uuid4())}, "h"
        )
        == "the stage-1 manifest is missing"
    )


def stage_two_passes(monkeypatch):
    def run_all(models, runs, doc, record, root):
        record["workflows"] += [
            {"case": name, "status": "COMPLETED", "passed": True}
            for name in ("l1", "l3-integration-failure")
        ]
        return True

    monkeypatch.setattr(ws, "run_workflows", run_all)


def test_a_failure_while_ending_the_grant_is_a_failure_and_is_raised(
    stubs, monkeypatch, tmp_path
):
    stage_two_passes(monkeypatch)

    def boom(self, approval):
        raise RuntimeError("store closed")

    monkeypatch.setattr(FakeLedger, "end_evaluation", boom)
    with pytest.raises(RuntimeError, match="store closed"):
        ws.run_stage_two(
            cases(), SimpleNamespace(), FakeApproval(), "key", b"", None, {}, tmp_path
        )
    evidence = json.loads((tmp_path / "evidence.json").read_text())
    assert (
        evidence["local_checks_passed"] is False
    )  # all workflows passed, but the grant did not end
    assert evidence["failure"] == "RuntimeError"


def test_a_runtime_that_cannot_be_built_after_the_claim_is_recorded_and_raised(
    stubs, monkeypatch, tmp_path
):
    class Unbuildable:
        def __init__(self, **kwargs):
            raise OSError("revocations unreadable")

    monkeypatch.setattr(ws, "Runtime", Unbuildable)
    record = {"local_checks_passed": True}  # a stale pass must not survive
    with pytest.raises(OSError):
        ws.run_stage_two(
            cases(),
            SimpleNamespace(),
            FakeApproval(),
            "key",
            b"",
            None,
            record,
            tmp_path,
        )
    evidence = json.loads((tmp_path / "evidence.json").read_text())
    assert evidence["failure"] == "OSError"
    assert evidence["local_checks_passed"] is False


@pytest.mark.parametrize(
    ("score", "passed"),
    [(0.80, True), (0.8000001, True), (0.7999999, False), (0.79, False)],
)
def test_the_judge_minimum_is_inclusive_at_0_80_on_each_required_dimension(
    score, passed
):
    scores = [
        {"key": "faithfulness", "score": 1.0},
        {"key": "instruction_adherence", "score": score},
    ]
    assert judge_passes(scores, 0.80) is passed
    swapped = [
        {"key": "faithfulness", "score": score},
        {"key": "instruction_adherence", "score": 1.0},
    ]
    assert judge_passes(swapped, 0.80) is passed


def test_stage_two_records_a_refused_grant_and_ends_none(stubs, monkeypatch, tmp_path):
    def refuse(self, approval):
        raise RuntimeError("store locked")

    ended = []
    monkeypatch.setattr(FakeLedger, "record_evaluation_approval", refuse)
    monkeypatch.setattr(
        FakeLedger, "end_evaluation", lambda self, approval: ended.append(approval)
    )
    stage_two_passes(monkeypatch)
    with pytest.raises(RuntimeError, match="store locked"):
        ws.run_stage_two(
            cases(), SimpleNamespace(), FakeApproval(), "key", b"", None, {}, tmp_path
        )
    evidence = json.loads((tmp_path / "evidence.json").read_text())
    assert evidence["failure"] == "RuntimeError"
    assert evidence["local_checks_passed"] is False
    assert ended == []  # the grant was never recorded, so it is not ended


def test_stage_two_records_a_systemexit_in_a_workflow_and_still_ends_the_grant(
    stubs, monkeypatch, tmp_path
):
    def exits(models, runs, doc, record, root):
        raise SystemExit(2)

    monkeypatch.setattr(ws, "run_workflows", exits)
    ledgers = []
    original = FakeLedger.end_evaluation
    monkeypatch.setattr(
        FakeLedger,
        "end_evaluation",
        lambda self, approval: ledgers.append(self) or original(self, approval),
    )
    with pytest.raises(SystemExit):
        ws.run_stage_two(
            cases(), SimpleNamespace(), FakeApproval(), "key", b"", None, {}, tmp_path
        )
    evidence = json.loads((tmp_path / "evidence.json").read_text())
    assert evidence["failure"] == "SystemExit"
    assert evidence["local_checks_passed"] is False
    assert ledgers  # the grant was ended


def test_stage_two_keeps_the_body_failure_as_the_first_cause(
    stubs, monkeypatch, tmp_path
):
    def boom(models, runs, doc, record, root):
        raise RuntimeError("provider")

    def end_fails(self, approval):
        raise OSError("ledger closed")

    monkeypatch.setattr(ws, "run_workflows", boom)
    monkeypatch.setattr(FakeLedger, "end_evaluation", end_fails)
    with pytest.raises(OSError):
        ws.run_stage_two(
            cases(), SimpleNamespace(), FakeApproval(), "key", b"", None, {}, tmp_path
        )
    evidence = json.loads((tmp_path / "evidence.json").read_text())
    assert evidence["failure"] == "RuntimeError"
    assert evidence["local_checks_passed"] is False
