"""SQLite event ledger: events, evidence and projection commit in one transaction."""

import json
import sqlite3
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from uuid import UUID

from pydantic import BaseModel, JsonValue, ValidationError

from navora.identifiers import derive
from navora.ledger.projection import RULES_VERSION, LedgerEvent, RunProjection, apply
from navora.ledger.redaction import redact

Clock = Callable[[], datetime]

_SCHEMA = """
CREATE TABLE IF NOT EXISTS event_log (
    run_id TEXT NOT NULL, sequence INTEGER NOT NULL, event_id TEXT NOT NULL UNIQUE,
    event TEXT NOT NULL, PRIMARY KEY(run_id, sequence)
);
CREATE TABLE IF NOT EXISTS evidence (ref TEXT PRIMARY KEY, content TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS projections (run_id TEXT PRIMARY KEY, cursor INTEGER NOT NULL, state TEXT NOT NULL);
CREATE TRIGGER IF NOT EXISTS event_log_no_update BEFORE UPDATE ON event_log
    BEGIN SELECT RAISE(ABORT, 'event log is append-only'); END;
CREATE TRIGGER IF NOT EXISTS event_log_no_delete BEFORE DELETE ON event_log
    BEGIN SELECT RAISE(ABORT, 'event log is append-only'); END;
CREATE TRIGGER IF NOT EXISTS evidence_no_update BEFORE UPDATE ON evidence
    BEGIN SELECT RAISE(ABORT, 'evidence is immutable'); END;
"""


class PersistenceFailure(RuntimeError):
    """A critical audit write or read failed; dependent operations must not proceed."""


class LedgerConflict(PersistenceFailure):
    """The same logical fact was recorded with different content."""


class IntegrityFailure(PersistenceFailure):
    """Stored history or evidence cannot be trusted."""


def plain(value) -> JsonValue:
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    if isinstance(value, Mapping):
        return {str(key): plain(item) for key, item in value.items()}
    if isinstance(value, list | tuple | set | frozenset):
        return [plain(item) for item in value]
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    return value


def canonical(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def evidence_ref(value) -> str:
    return "sha256:" + sha256(canonical(redact(plain(value))).encode()).hexdigest()


class Ledger:
    def __init__(self, path: Path, *, clock: Clock = lambda: datetime.now(UTC)):
        self.path = Path(path)
        self.clock = clock
        with self._connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(_SCHEMA)

    @contextmanager
    def _connect(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        try:
            db = sqlite3.connect(self.path, timeout=10)
            try:
                db.execute("PRAGMA synchronous=FULL")
                if write:
                    db.execute("BEGIN IMMEDIATE")
                with db:
                    yield db
            finally:
                db.close()
        except sqlite3.Error as error:
            raise PersistenceFailure(
                f"Ledger storage failed: {type(error).__name__}"
            ) from error

    def record(
        self,
        run_id: UUID,
        event_type: str,
        key: str,
        data: Mapping | None = None,
        *,
        spec_id: UUID | None = None,
        operation_id: UUID | None = None,
        causation_id: UUID | None = None,
        evidence: tuple = (),
    ) -> LedgerEvent:
        """Append a fact once. `(run, type, key)` names the fact, so replay is a no-op."""
        event_id = derive(run_id, event_type, key)
        data = redact(plain(data or {}))
        with self._connect(write=True) as db:
            row = db.execute(
                "SELECT event FROM event_log WHERE event_id=?", (str(event_id),)
            ).fetchone()
            if row:
                existing = LedgerEvent.model_validate_json(row[0])
                if canonical(existing.data) != canonical(data):
                    raise LedgerConflict(
                        f"{event_type} {key} already recorded with different content"
                    )
                return existing
            state = self._projection(db, run_id)
            head = db.execute(
                "SELECT event FROM event_log WHERE run_id=? ORDER BY sequence DESC LIMIT 1",
                (str(run_id),),
            ).fetchone()
            previous = LedgerEvent.model_validate_json(head[0]) if head else None
            if state.cursor != (previous.sequence if previous else 0):
                raise IntegrityFailure(
                    "Projection is out of step with the event log; reconcile first"
                )
            body = {
                "event_id": str(event_id),
                "run_id": str(run_id),
                "sequence": state.cursor + 1,
                "type": event_type,
                "schema_version": RULES_VERSION,
                "timestamp": self.clock().astimezone(UTC).isoformat(),
                "key": key,
                "spec_id": plain(spec_id),
                "operation_id": plain(operation_id),
                "causation_id": plain(causation_id),
                "config_version": state.config_version,
                "data": data,
                "previous_hash": previous.hash if previous else "",
                "evidence_refs": [evidence_ref(value) for value in evidence],
            }
            event = LedgerEvent.model_validate({**body, "hash": self._hash(body)})
            next_state = apply(state, event)
            for value in evidence:
                content = redact(plain(value))
                db.execute(
                    "INSERT INTO evidence VALUES (?, ?) ON CONFLICT(ref) DO NOTHING",
                    (evidence_ref(content), canonical(content)),
                )
            db.execute(
                "INSERT INTO event_log VALUES (?, ?, ?, ?)",
                (str(run_id), event.sequence, str(event_id), event.model_dump_json()),
            )
            self._store_projection(db, run_id, next_state)
            return event

    @staticmethod
    def _hash(body: dict) -> str:
        payload = {
            key: value
            for key, value in body.items()
            if key not in {"hash", "timestamp"}
        }
        payload["timestamp"] = datetime.fromisoformat(body["timestamp"]).timestamp()
        return sha256(canonical(payload).encode()).hexdigest()

    @staticmethod
    def _projection(db: sqlite3.Connection, run_id: UUID) -> RunProjection:
        row = db.execute(
            "SELECT state FROM projections WHERE run_id=?", (str(run_id),)
        ).fetchone()
        try:
            return RunProjection.model_validate_json(row[0]) if row else RunProjection()
        except ValidationError:
            # Written by another schema, or damaged. The log is the truth; `rebuild` is explicit.
            raise IntegrityFailure(
                "Stored projection does not match this schema; rebuild it from the log"
            ) from None

    @staticmethod
    def _store_projection(
        db: sqlite3.Connection, run_id: UUID, state: RunProjection
    ) -> None:
        db.execute(
            "INSERT INTO projections VALUES (?, ?, ?) ON CONFLICT(run_id) DO UPDATE SET "
            "cursor=excluded.cursor, state=excluded.state",
            (str(run_id), state.cursor, state.model_dump_json()),
        )

    def state(self, run_id: UUID) -> RunProjection:
        with self._connect() as db:
            return self._projection(db, run_id)

    def projected_cursor(self, run_id: UUID) -> int:
        """How far the stored state claims to have read, even if it can no longer be decoded."""
        with self._connect() as db:
            row = db.execute(
                "SELECT cursor FROM projections WHERE run_id=?", (str(run_id),)
            ).fetchone()
        return row[0] if row else 0

    def head(self, run_id: UUID) -> int:
        with self._connect() as db:
            return db.execute(
                "SELECT COALESCE(MAX(sequence), 0) FROM event_log WHERE run_id=?",
                (str(run_id),),
            ).fetchone()[0]

    def events(self, run_id: UUID, *, after: int = 0) -> tuple[LedgerEvent, ...]:
        with self._connect() as db:
            rows = db.execute(
                "SELECT event FROM event_log WHERE run_id=? AND sequence>? ORDER BY sequence",
                (str(run_id), after),
            ).fetchall()
        return tuple(LedgerEvent.model_validate_json(row[0]) for row in rows)

    def find(self, run_id: UUID, event_type: str, key: str) -> LedgerEvent | None:
        with self._connect() as db:
            row = db.execute(
                "SELECT event FROM event_log WHERE event_id=?",
                (str(derive(run_id, event_type, key)),),
            ).fetchone()
        return LedgerEvent.model_validate_json(row[0]) if row else None

    def run_ids(self) -> tuple[UUID, ...]:
        with self._connect() as db:
            rows = db.execute(
                "SELECT DISTINCT run_id FROM event_log ORDER BY run_id"
            ).fetchall()
        return tuple(UUID(row[0]) for row in rows)

    def evidence(self, ref: str) -> JsonValue:
        with self._connect() as db:
            row = db.execute(
                "SELECT content FROM evidence WHERE ref=?", (ref,)
            ).fetchone()
        if row is None:
            raise IntegrityFailure("Referenced evidence is missing")
        content = json.loads(row[0])
        if evidence_ref(content) != ref:
            raise IntegrityFailure("Evidence content does not match its reference")
        return content

    def replay(self, run_id: UUID) -> RunProjection:
        """Reduce the verified log from nothing, without writing."""
        state, previous_hash = RunProjection(), ""
        for event in self.events(run_id):
            body = event.model_dump(mode="json")
            if event.previous_hash != previous_hash or self._hash(body) != event.hash:
                raise IntegrityFailure("Event log integrity check failed")
            previous_hash = event.hash
            for ref in event.evidence_refs:
                self.evidence(ref)
            state = apply(state, event)
        return state

    def rebuild(self, run_id: UUID) -> RunProjection:
        state = self.replay(run_id)
        with self._connect(write=True) as db:
            self._store_projection(db, run_id, state)
        return state
