import sqlite3
from contextlib import closing

from navora.identifiers import derive
from navora.ledger.projection import LedgerEvent
from navora.ledger.redaction import canonical
from navora.ledger.store import Ledger, evidence_ref, plain


class LegacyLedger(Ledger):
    """Exercise pre-cutover reducer and engine fixtures with v2 archival rows."""

    @staticmethod
    def _insert_event(db, event):
        # Ledger._append rejects legacy fallback for native streams before insertion.
        if not isinstance(event, LedgerEvent):
            return Ledger._insert_event(db, event)
        db.execute(
            "INSERT INTO event_log VALUES (?, ?, ?, ?)",
            (
                str(event.run_id),
                event.sequence,
                str(event.event_id),
                event.model_dump_json(),
            ),
        )


def archived_event(
    ledger, run_id, spec_id, event_type, key, data, *, operation_id=None, evidence=()
):
    """Seed a v2 fact for tests that exercise behavior after legacy replay."""
    existing = ledger.find(run_id, event_type, key)
    if existing is not None:
        assert existing.schema_version == 2
        assert (existing.spec_id, existing.operation_id) == (spec_id, operation_id)
        assert existing.data == plain(data)
        assert existing.evidence_refs == tuple(map(evidence_ref, evidence))
        return existing
    history = ledger.events(run_id)
    previous = history[-1] if history else None
    body = {
        "event_id": derive(run_id, event_type, key),
        "run_id": run_id,
        "sequence": previous.sequence + 1 if previous else 1,
        "type": event_type,
        "schema_version": 2,
        "timestamp": ledger.clock().isoformat(),
        "key": key,
        "spec_id": spec_id,
        "operation_id": operation_id,
        "config_version": ledger.state(run_id).config_version,
        "data": plain(data),
        "evidence_refs": tuple(evidence_ref(item) for item in evidence),
        "previous_hash": previous.hash if previous else "",
    }
    event = LedgerEvent.model_validate({**body, "hash": ""})
    event = event.model_copy(
        update={"hash": ledger._hash(event.model_dump(mode="json"))}
    )
    with closing(sqlite3.connect(ledger.path)) as db, db:
        db.executemany(
            "INSERT INTO evidence VALUES (?, ?) ON CONFLICT(ref) DO NOTHING",
            zip(event.evidence_refs, map(canonical, evidence), strict=True),
        )
        db.execute(
            "INSERT INTO event_log VALUES (?, ?, ?, ?)",
            (
                str(run_id),
                event.sequence,
                str(event.event_id),
                event.model_dump_json(),
            ),
        )
    ledger.rebuild(run_id)
    return event
