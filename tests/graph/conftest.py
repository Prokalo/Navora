from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from navora.contracts.execution import SpecIntake
from navora.ledger.store import Ledger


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
    return Ledger(tmp_path / "navora.db", clock=clock)


@pytest.fixture
def intake():
    return SpecIntake(
        spec_id=uuid4(), spec_name="Billing", objective="Add billing summary", acceptance_criteria=("It works",),
    )


@pytest.fixture
def run_id(ledger, intake):
    run_id = uuid4()
    ledger.record(run_id, "run.created", "run", {"project_id": uuid4(), "intake": intake})
    return run_id
