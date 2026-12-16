from datetime import UTC, datetime, timedelta

import pytest
from legacy_ledger import LegacyLedger

from navora.contracts.identity import ProjectIdentity, RunIdentity, SpecIdentity
from navora.contracts.intake import SpecIntake
from navora.contracts.state import AcceptanceCriterion, Requirement


class FakeClock:
    def __init__(self):
        self.now = datetime(2026, 1, 1, tzinfo=UTC)

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += timedelta(seconds=seconds)


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def ledger(tmp_path, clock):
    return LegacyLedger(tmp_path / "navora.db", clock=clock)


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
