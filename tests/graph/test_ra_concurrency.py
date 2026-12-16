"""Review fix M8: the same round key delivered twice to separate engines is one reservation."""

from datetime import UTC, datetime, timedelta
from threading import Barrier, BrokenBarrierError, Thread

from legacy_ledger import LegacyLedger
from ra_support import make_family

from navora.contracts.budgets import counter_key
from navora.contracts.execution import BudgetKind
from navora.graph.retry import RetryEngine
from navora.identifiers import derive
from navora.policy import Policy


class RacingClock:
    """Advances on every reading; the first reading waits until both threads have read the state."""

    def __init__(self, gate: Barrier, offset: int):
        self.gate, self.offset, self.calls = gate, offset, 0

    def __call__(self):
        self.calls += 1
        if (
            self.calls == 1
        ):  # `created_at`, taken after the state was read and before recording
            try:
                self.gate.wait()
            except BrokenBarrierError:
                pass
        return datetime(2026, 1, 1, tzinfo=UTC) + timedelta(
            seconds=self.offset + self.calls
        )


def test_m8_concurrent_duplicate_delivery_returns_the_existing_reservation(
    ledger, run_id, intake, tmp_path
):
    make_family(ledger, run_id, intake)
    gate = Barrier(2, timeout=10)
    engines = [
        RetryEngine(
            LegacyLedger(tmp_path / "navora.db", clock=RacingClock(gate, offset)),
            Policy(),
        )
        for offset in (100, 200)
    ]
    op, results = derive("op"), [None, None]

    def deliver(index):
        try:
            results[index] = engines[index].reserve_runtime(run_id, op, 1)
        except Exception as error:  # noqa: BLE001 - surfaced by the assertions
            results[index] = error

    threads = [Thread(target=deliver, args=(i,)) for i in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert [r for r in results if isinstance(r, Exception)] == []
    assert results[0] == results[1] and results[0] is not None
    events = [e for e in ledger.events(run_id) if e.type == "retry.reserved"]
    assert len(events) == 1  # one charge, kept with the winner's timestamp
    assert ledger.state(run_id).retry_counters[counter_key(BudgetKind.RUNTIME, op)] == 1
