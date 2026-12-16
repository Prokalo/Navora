"""Wiring for the SPEC-002.7 integration tests: ExecutionControl audited into the real ledger."""

from navora.control import ExecutionControl


class Stopped:
    """Every worker stops cooperatively."""

    def stopped(self, scope):
        return True

    def force(self, scope):
        return True


def ledger_control(ledger, run_id, terminator=None, **options):
    """Returns the control and the list of events the ledger refused (always empty)."""
    refused: list[str] = []

    def record(event, key, data):
        ledger._record_control(run_id, event, f"test:{key}", data)

    control = ExecutionControl(
        clock=lambda: 0.0,
        wait=lambda seconds: None,
        record=record,
        terminator=terminator or Stopped(),
        **options,
    )
    return control, refused
