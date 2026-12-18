"""SPEC-003.2 M2: separate processes racing for one ceiling on the same ledger file admit exactly one."""

import os
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "graph"))

from legacy_ledger import LegacyLedger
from test_mr_reservations import start  # noqa: F401  (a fixture)

from navora.contracts.identity import ProjectIdentity, RunIdentity, SpecIdentity
from navora.contracts.intake import SpecIntake
from navora.contracts.model import ChargeLimits
from navora.contracts.state import AcceptanceCriterion, Requirement
from navora.ledger.store import Ledger

CHILD = """
import sys, time
from pathlib import Path
from uuid import UUID
from navora.contracts.model import ChargeLimits, Reservation
from navora.ledger.store import Ledger

db, ready, go, run, operation, spec, task, execution, dispatch = sys.argv[1:]
ledger = Ledger(Path(db))
Path(ready).touch()
while not Path(go).exists():
    time.sleep(0.002)
outcome = ledger.reserve_model_call(
    UUID(run),
    operation_id=UUID(operation),
    dispatch=int(dispatch),
    spec_id=UUID(spec),
    task_id=UUID(task),
    execution_id=UUID(execution),
    reservation=Reservation(dispatch=int(dispatch), input_tokens=50, output_tokens=50, cost_usd=0.0),
    limits=ChargeLimits(task_tokens=150),
)
print(type(outcome).__name__)
"""
UNTRACED = {k: v for k, v in os.environ.items() if not k.startswith("COVERAGE_")}


@pytest.fixture
def ledger(tmp_path):
    return LegacyLedger(tmp_path / "navora.db")


@pytest.fixture
def intake():
    return SpecIntake(
        identity=SpecIdentity.root(RunIdentity.start(ProjectIdentity.create())),
        spec_name="Billing",
        objective="Add billing summary",
        requirements=(Requirement(key="R1", text="Summarize billing"),),
        acceptance_criteria=(
            AcceptanceCriterion(key="A1", text="It works", requirement_keys=("R1",)),
        ),
        repository_ref="repository:assigned",
        config_ref="cfg-fixture",
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
    )


@pytest.fixture
def run_id(ledger, intake):
    run_id = intake.identity.run_id
    ledger.record(
        run_id,
        "run.created",
        "run",
        {"project_id": intake.identity.project_id, "intake": intake},
    )
    return run_id


def test_processes_racing_for_one_slot_admit_exactly_one(
    ledger,
    start,  # noqa: F811
    tmp_path,
):
    call = start()
    racers, go = 4, tmp_path / "go"
    children = []
    for dispatch in range(1, racers + 1):
        ready = tmp_path / f"ready-{dispatch}"
        argv = [
            sys.executable,
            "-c",
            CHILD,
            str(ledger.path),
            str(ready),
            str(go),
            str(call.run_id),
            str(call.operation_id),
            str(call.spec_id),
            str(call.task_id),
            str(call.execution_id),
            str(dispatch),
        ]
        children.append(
            (
                ready,
                subprocess.Popen(argv, stdout=subprocess.PIPE, text=True, env=UNTRACED),
            )
        )
    for ready, _ in children:
        for _ in range(3000):
            if ready.exists():
                break
            time.sleep(0.01)
        assert ready.exists()
    go.touch()
    outcomes = []
    for _, child in children:
        out, _ = child.communicate(timeout=120)
        assert child.returncode == 0
        outcomes.append(out.strip())
    assert sorted(outcomes) == ["Refused"] * (racers - 1) + ["Reserved"]
    reopened = Ledger(ledger.path)
    held = [e for e in reopened.events(call.run_id) if e.type == "model.reserved"]
    assert len(held) == 1
    totals = reopened.model_charges(
        call.run_id, spec_id=call.spec_id, task_id=call.task_id
    )
    assert totals.task_tokens == 100
    assert ChargeLimits(task_tokens=150).ahead  # the default the children relied on
