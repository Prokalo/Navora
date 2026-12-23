"""SQLite event ledger: events, evidence and projection commit in one transaction."""

import json
import logging
import sqlite3
import subprocess
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from typing import cast
from uuid import UUID

from pydantic import UUID4, BaseModel, JsonValue, ValidationError

from navora import clock as system_clock
from navora.clock import utc_now
from navora.contracts.agent import AgentInput, PlannerOutput
from navora.contracts.budgets import counter_key
from navora.contracts.committed_events import (
    CONTROL_TYPES,
    DIAGNOSIS_TYPES,
    INTEGRATION_TYPES,
    INVOCATION_AUDIT_TYPES,
    MODEL_STEP_TYPES,
    TOOL_STEP_TYPES,
    WATCHDOG_TYPES,
    AgentConfigPinned,
    AgentCorrection,
    AgentProgress,
    AttemptFinished,
    AttemptStarted,
    ChildInitialized,
    CommittedEvent,
    ConfigurationPinned,
    ContextBuilt,
    ContextCompacted,
    ContextThreshold,
    ControlCancelled,
    ControlFact,
    ControlQuarantined,
    ControlReleased,
    ControlRequested,
    ControlSummary,
    ControlTerminated,
    DeliveryUpdated,
    DiagnosisStarted,
    DiagnosticConclusion,
    DiagnosticRoundStarted,
    ErrorDetected,
    EvidenceLink,
    ExhaustedBudget,
    FlowTransition,
    GraphCheckpointLinked,
    GraphCheckpointPrepared,
    HumanConsumed,
    HumanDecided,
    HumanInvalidated,
    HumanRejected,
    HumanRequested,
    IntegrationAttemptClosed,
    IntegrationAttemptOpened,
    IntegrationStepFailed,
    IntegrationStepStarted,
    InvocationAudit,
    InvocationFinished,
    InvocationStarted,
    ModelStep,
    ModelStepRequested,
    ModelStepReserved,
    ModelStepResponded,
    ModelStepSettled,
    ModelTerminationObserved,
    OperationDispatchIntent,
    OperationProgress,
    OperationRecoveryRecorded,
    OperationSettled,
    ReadinessGranted,
    ReadinessWithdrawn,
    ReconciliationBlockedFact,
    ReconciliationCompleted,
    ReconciliationReport,
    RetryClassified,
    RetryDenied,
    RetryExhausted,
    RetryPlanRecorded,
    RetryWaitRecorded,
    RoundRecoveryRecorded,
    TimerRecorded,
    ToolAccessDenied,
    ToolBatch,
    ToolCompleted,
    ToolLifecycle,
    ToolRequested,
    ToolStarted,
    WatchdogDecision,
    WatchdogSignal,
)
from navora.contracts.evaluation import (
    EvaluationApproval,
    EvaluationDispatch,
    EvaluationPurpose,
)
from navora.contracts.event_payloads import (
    CheckpointRecorded,
    ClassificationFailed,
    GrantChanged,
    IntakeAccepted,
    PlanAccepted,
    ReservationRecorded,
    SpecClassified,
)
from navora.contracts.execution import (
    BudgetKind,
    HumanRetryGrant,
    OperationRecord,
    ReplayPolicy,
    RetryDecision,
    ToolStatus,
    Trigger,
)
from navora.contracts.foundation_events import (
    FoundationCheckpointAccepted,
    FoundationDeliveryRequested,
    FoundationPublished,
)
from navora.contracts.handoffs import InvocationBinding, SpecExecutionRequest
from navora.contracts.intake import LegacyIntake, SpecIntake
from navora.contracts.lifecycle import (
    Cause,
    Entity,
    TransitionRejected,
)
from navora.contracts.model import (
    MODEL_OUTCOME_UNVERIFIED,
    ChargeBasis,
    ChargeLimits,
    ChargeTotals,
    DispatchOutcome,
    ModelResponse,
    Reservation,
    Settlement,
    Usage,
    charge,
)
from navora.contracts.notifications import Notification, categorize
from navora.contracts.planning import NormalizedPlan, normalize_plan
from navora.contracts.state import (
    TERMINAL,
    Action,
    DecisionStatus,
    DecisionType,
    ExecutionError,
    HumanDecisionState,
    Record,
    Role,
    Stage,
    Status,
)
from navora.control import Action as ControlAction
from navora.identifiers import derive
from navora.ledger.authority import (
    authorize,
    authorize_lifecycle,
    expired,
    pending_decision,
)
from navora.ledger.migration import format_v1_projection
from navora.ledger.projection import (
    MODEL_CHARGE_EVENTS,
    RULES_VERSION,
    BudgetExhausted,
    DecisionBinding,
    LedgerEvent,
    RunProjection,
    StaleCounter,
    apply,
    model_charges,
)
from navora.ledger.redaction import canonical, redact, redact_text
from navora.ledger.wire import decode_ledger_event, projection_event
from navora.policy import Policy, Timeout
from navora.tools.contracts import Actor, SideEffect, ToolDefinition
from navora.watchdog import TIMEOUTS, model_dispatch_timeout, soft_threshold

logger = logging.getLogger(__name__)

Clock = Callable[[], datetime]
DELIVERY_EFFECTS = frozenset({"merge_pull_request", "deploy"})
GATE_CHECKS = frozenset({"run_tests", "run_ci_checks"})
PROTECTED_RESULTS = (
    DELIVERY_EFFECTS | GATE_CHECKS | {"create_pull_request", "greptile_review"}
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS event_log (
    run_id TEXT NOT NULL, sequence INTEGER NOT NULL, event_id TEXT NOT NULL UNIQUE,
    event TEXT NOT NULL, PRIMARY KEY(run_id, sequence)
);
CREATE TABLE IF NOT EXISTS evidence (ref TEXT PRIMARY KEY, content TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS clock_anchor (
    id INTEGER PRIMARY KEY CHECK (id = 1), boot TEXT NOT NULL,
    stamp TEXT NOT NULL, tick INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS clock_reboot (
    id INTEGER PRIMARY KEY CHECK (id = 1), cutoff TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS projections (run_id TEXT PRIMARY KEY, cursor INTEGER NOT NULL, state TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS projection_metadata (
    run_id TEXT PRIMARY KEY, schema_version INTEGER NOT NULL, cursor INTEGER NOT NULL,
    head_hash TEXT NOT NULL, state_hash TEXT NOT NULL, outcome TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS ledger_outbox (
    publication_id TEXT NOT NULL, destination TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0, acknowledged INTEGER NOT NULL DEFAULT 0,
    last_error TEXT, PRIMARY KEY(publication_id, destination)
);
CREATE TABLE IF NOT EXISTS evaluation_approvals (
    approval_id TEXT PRIMARY KEY, manifest TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    counts INTEGER NOT NULL DEFAULT 0, completions INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS evaluation_input_counts (
    approval_id TEXT NOT NULL, request_digest TEXT NOT NULL, ordinal INTEGER NOT NULL, tokens INTEGER,
    PRIMARY KEY (approval_id, request_digest)
);
CREATE TABLE IF NOT EXISTS evaluation_dispatches (
    approval_id TEXT NOT NULL, ordinal INTEGER NOT NULL, run_id TEXT NOT NULL,
    purpose TEXT NOT NULL, request_digest TEXT NOT NULL, counted_input INTEGER NOT NULL,
    reservation TEXT NOT NULL,
    reported TEXT, settlement TEXT,
    PRIMARY KEY (approval_id, ordinal)
);
CREATE TRIGGER IF NOT EXISTS evaluation_manifest_immutable
    BEFORE UPDATE OF manifest, approval_id ON evaluation_approvals
    BEGIN SELECT RAISE(ABORT, 'evaluation approval identity is immutable'); END;
CREATE TRIGGER IF NOT EXISTS evaluation_approval_no_delete BEFORE DELETE ON evaluation_approvals
    BEGIN SELECT RAISE(ABORT, 'evaluation approvals are retained'); END;
CREATE TRIGGER IF NOT EXISTS evaluation_allowance_monotonic BEFORE UPDATE ON evaluation_approvals
    WHEN NEW.active > OLD.active OR NEW.counts < OLD.counts OR NEW.completions < OLD.completions
    BEGIN SELECT RAISE(ABORT, 'evaluation allowance cannot be restored'); END;
CREATE TRIGGER IF NOT EXISTS evaluation_dispatch_no_delete BEFORE DELETE ON evaluation_dispatches
    BEGIN SELECT RAISE(ABORT, 'evaluation dispatches are retained'); END;
CREATE TRIGGER IF NOT EXISTS evaluation_dispatch_reservation_immutable
    BEFORE UPDATE OF approval_id, ordinal, run_id, purpose, request_digest, counted_input, reservation
    ON evaluation_dispatches
    BEGIN SELECT RAISE(ABORT, 'evaluation reservation is immutable'); END;
CREATE TRIGGER IF NOT EXISTS evaluation_dispatch_settled
    BEFORE UPDATE OF reported, settlement ON evaluation_dispatches WHEN OLD.settlement IS NOT NULL
    BEGIN SELECT RAISE(ABORT, 'evaluation settlement is immutable'); END;
CREATE TRIGGER IF NOT EXISTS event_log_no_update BEFORE UPDATE ON event_log
    BEGIN SELECT RAISE(ABORT, 'event log is append-only'); END;
CREATE TRIGGER IF NOT EXISTS event_log_no_delete BEFORE DELETE ON event_log
    BEGIN SELECT RAISE(ABORT, 'event log is append-only'); END;
CREATE TRIGGER IF NOT EXISTS evidence_no_update BEFORE UPDATE ON evidence
    BEGIN SELECT RAISE(ABORT, 'evidence is immutable'); END;
"""
PROJECTION_SCHEMA_VERSION = 1
DATABASE_SCHEMA_VERSION = 1


class PersistenceFailure(RuntimeError):
    """A critical audit write or read failed; dependent operations must not proceed."""


class LedgerConflict(PersistenceFailure):
    """The same logical fact was recorded with different content."""


class IntegrityFailure(PersistenceFailure):
    """Stored history or evidence cannot be trusted."""


class DispatchSettlementRejected(TransitionRejected):
    """The effect is no longer proven absent at the dispatch boundary."""


@dataclass(frozen=True)
class Reserved:
    """The dispatch is charged its worst case; `totals` include it."""

    reservation: Reservation
    totals: ChargeTotals


@dataclass(frozen=True)
class Refused:
    """No event was written. `reason` identifies the admission rule that refused the dispatch."""

    reason: str
    totals: ChargeTotals


def _ceiling_crossed(
    limits: ChargeLimits, totals: ChargeTotals, extra: Usage
) -> str | None:
    """The first ceiling this dispatch crosses: ahead, with its worst case added; otherwise once already reached."""
    tokens = extra.input_tokens + extra.output_tokens
    for name, used, added in (
        ("task_tokens", totals.task_tokens, tokens),
        ("task_cost_usd", totals.task_cost_usd, extra.cost_usd),
        ("spec_tokens", totals.spec_tokens, tokens),
        ("spec_cost_usd", totals.spec_cost_usd, extra.cost_usd),
        ("run_cost_usd", totals.run_cost_usd, extra.cost_usd),
    ):
        ceiling = getattr(limits, name)
        # Rounded to nano-dollars: 0.1 + 0.2 must fit a 0.3 ceiling exactly, and one nano-dollar more must not.
        if ceiling is not None and (
            round(used + added, 9) > ceiling
            if limits.ahead
            else round(used, 9) >= ceiling
        ):
            return name
    return None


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


def _content_ref(content: str) -> str:
    return "sha256:" + sha256(content.encode()).hexdigest()


def evidence_ref(value, *, historical: bool = False) -> str:
    return stored_evidence_ref(redact(plain(value), historical=historical))


def stored_evidence_ref(value: JsonValue) -> str:
    """Verify stored content against its address without applying today's redaction."""
    return _content_ref(canonical(value))


class RunCreatedPayload(Record):
    project_id: UUID4
    intake: SpecIntake | LegacyIntake


class Ledger:
    def __init__(self, path: Path, *, clock: Clock = utc_now):
        self.path = Path(path).resolve()
        self.clock = clock
        with self._connect() as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version not in {0, DATABASE_SCHEMA_VERSION}:
                raise IntegrityFailure("Database schema version is unsupported")
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(_SCHEMA)
            self._reboot_cutoff = self._clock_cutoff(db)
            if clock is utc_now:
                self.clock, self._reboot_cutoff = self._durable_clock(db)

    @staticmethod
    def _evaluation_manifest(approval: EvaluationApproval) -> str:
        exclude = {"run_ids"}
        if not approval.structured_outputs:
            # Keeps grants made before structured outputs byte-identical to their stored manifests.
            exclude.add("structured_outputs")
        if approval.count_probe is None:
            # Keeps grants made before the count probe byte-identical to their stored manifests.
            exclude.add("count_probe")
        return canonical(
            approval.model_dump(mode="json", exclude=exclude)
            | {"run_ids": sorted(map(str, approval.run_ids))}
        )

    def record_evaluation_approval(self, approval: EvaluationApproval) -> None:
        """Persist an explicit owner approval. Repeating it cannot refresh its allowance."""
        approval = EvaluationApproval.model_validate(approval.model_dump())
        with self._connect(write=True) as db:
            db.execute(
                "INSERT INTO evaluation_approvals (approval_id, manifest) VALUES (?, ?) "
                "ON CONFLICT (approval_id) DO NOTHING",
                (str(approval.approval_id), self._evaluation_manifest(approval)),
            )
            row = self._evaluation_row(db, approval)
            if row is None or row[0] != self._evaluation_manifest(approval):
                raise ValueError(
                    "Evaluation approval is already bound to another manifest"
                )

    @staticmethod
    def _evaluation_row(db, approval):
        return db.execute(
            "SELECT manifest, active, counts, completions FROM evaluation_approvals "
            "WHERE approval_id=?",
            (str(approval.approval_id),),
        ).fetchone()

    def evaluation_active(self, approval: EvaluationApproval) -> bool:
        with self._connect() as db:
            row = self._evaluation_row(db, approval)
        return (
            row is not None
            and row[0] == self._evaluation_manifest(approval)
            and bool(row[1])
            and self.clock() < approval.expires_at
        )

    def evaluation_request_totals(
        self, approval: EvaluationApproval
    ) -> tuple[int, int]:
        """Return persisted count and completion claims, including after grant closure."""
        with self._connect() as db:
            row = self._evaluation_row(db, approval)
        if row is None or row[0] != self._evaluation_manifest(approval):
            raise IntegrityFailure(
                "Evaluation approval does not match the persisted grant"
            )
        return row[2], row[3]

    def evaluation_scopes(self, run_id: UUID) -> bool:
        """Remember that a dispatch can belong to a live evaluation across adapter restarts."""
        with self._connect() as db:
            return (
                db.execute(
                    "SELECT 1 FROM evaluation_approvals, json_each(manifest, '$.run_ids') "
                    "WHERE json_each.value=? LIMIT 1",
                    (str(run_id),),
                ).fetchone()
                is not None
            )

    def end_evaluation(self, approval: EvaluationApproval) -> None:
        with self._connect(write=True) as db:
            db.execute(
                "UPDATE evaluation_approvals SET active=0 WHERE approval_id=? AND manifest=?",
                (str(approval.approval_id), self._evaluation_manifest(approval)),
            )

    def claim_evaluation(
        self,
        approval: EvaluationApproval,
        run_id: UUID,
        op: str,
        request_digest: str,
        purpose: EvaluationPurpose = "workflow",
    ) -> int | None:
        """Atomically consume one request from the approved evaluation allowance."""
        limit = approval.completion_limits.get(purpose, 0)
        # A count-only grant allows counts with no completion allowance; completions stay impossible.
        if not limit and not (op == "count" and approval.count_probe is not None):
            return None
        with self._connect(write=True) as db:
            row = self._evaluation_row(db, approval)
            if (
                row is None
                or row[0] != self._evaluation_manifest(approval)
                or not row[1]
                or self.clock() >= approval.expires_at
                or run_id not in approval.run_ids
            ):
                return None
            if db.execute(
                "SELECT 1 FROM evaluation_dispatches WHERE approval_id=? AND settlement IS NULL LIMIT 1",
                (str(approval.approval_id),),
            ).fetchone():
                return None
            spent = db.execute(
                "SELECT COALESCE(SUM(json_extract(settlement, '$.usage.cost_usd')), 0) "
                "FROM evaluation_dispatches WHERE approval_id=?",
                (str(approval.approval_id),),
            ).fetchone()[0]
            if round(spent, 9) >= approval.spend_usd:
                db.execute(
                    "UPDATE evaluation_approvals SET active=0 WHERE approval_id=?",
                    (str(approval.approval_id),),
                )
                return None
            state = self._projection(db, run_id)
            if (
                not isinstance(state.intake, SpecIntake)
                or state.intake.identity.project_id != approval.project_id
                or state.intake.repository_ref != approval.repository_ref
                or state.config_version != approval.policy_version
                or sha256(canonical(plain(state.intake)).encode()).hexdigest()
                != approval.workflow_hashes[run_id]
            ):
                return None
            for candidate in approval.run_ids:
                totals = self._model_totals(
                    db, candidate, UUID(int=0), UUID(int=0), detect_overrun=True
                )
                if totals.run_overrun:
                    db.execute(
                        "UPDATE evaluation_approvals SET active=0 WHERE approval_id=?",
                        (str(approval.approval_id),),
                    )
                    return None
            counts, completions = row[2:]
            if op == "count" and counts < approval.max_counts:
                counts += 1
            elif op == "complete" and completions < approval.max_completions:
                per_call = approval.price.cost(
                    approval.max_input_tokens, approval.max_output_tokens
                )
                if round((completions + 1) * per_call, 9) > approval.admission_usd:
                    return None
                prior = db.execute(
                    "SELECT request_digest FROM evaluation_dispatches WHERE approval_id=? AND purpose=?",
                    (str(approval.approval_id), purpose),
                ).fetchall()
                if len(prior) >= limit or (
                    purpose != "workflow" and (request_digest,) in prior
                ):
                    return None
                counted = db.execute(
                    "DELETE FROM evaluation_input_counts WHERE approval_id=? AND request_digest=? "
                    "AND tokens IS NOT NULL RETURNING tokens",
                    (str(approval.approval_id), request_digest),
                ).fetchone()
                if counted is None:
                    return None
                completions += 1
            else:
                return None
            if op == "complete":
                reservation = Reservation(
                    dispatch=completions,
                    input_tokens=approval.max_input_tokens,
                    output_tokens=approval.max_output_tokens,
                    cost_usd=approval.price.cost(
                        approval.max_input_tokens, approval.max_output_tokens
                    ),
                )
                db.execute(
                    "INSERT INTO evaluation_dispatches VALUES (?, ?, ?, ?, ?, ?, ?, NULL, NULL)",
                    (
                        str(approval.approval_id),
                        completions,
                        str(run_id),
                        purpose,
                        request_digest,
                        counted[0],
                        reservation.model_dump_json(),
                    ),
                )
            else:
                db.execute(
                    "INSERT INTO evaluation_input_counts VALUES (?, ?, ?, NULL) "
                    "ON CONFLICT (approval_id, request_digest) DO UPDATE "
                    "SET ordinal=excluded.ordinal, tokens=NULL",
                    (str(approval.approval_id), request_digest, counts),
                )
            db.execute(
                "UPDATE evaluation_approvals SET counts=?, completions=? WHERE approval_id=?",
                (counts, completions, str(approval.approval_id)),
            )
            return counts if op == "count" else completions

    def settle_evaluation(
        self,
        approval: EvaluationApproval,
        ordinal: int,
        outcome: DispatchOutcome,
        *,
        reported: Usage | None,
        unbilled: bool = False,
    ) -> None:
        with self._connect(write=True) as db:
            row = db.execute(
                "SELECT reservation FROM evaluation_dispatches WHERE approval_id=? AND ordinal=?",
                (str(approval.approval_id), ordinal),
            ).fetchone()
            if row is None:
                raise PersistenceFailure("Evaluation charge has no reservation")
            reserved = Reservation.model_validate_json(row[0])
            usage, basis = charge(
                reserved,
                reported,
                complete=outcome
                in (DispatchOutcome.RESPONDED, DispatchOutcome.REJECTED),
                unbilled=unbilled,
                price=approval.price,
            )
            settlement = Settlement(outcome=outcome, basis=basis, usage=usage)
            if not db.execute(
                "UPDATE evaluation_dispatches SET reported=?, settlement=? "
                "WHERE approval_id=? AND ordinal=? AND settlement IS NULL",
                (
                    reported.model_dump_json() if reported is not None else None,
                    settlement.model_dump_json(),
                    str(approval.approval_id),
                    ordinal,
                ),
            ).rowcount:
                raise PersistenceFailure("Evaluation dispatch was already settled")
            if (
                usage.input_tokens > reserved.input_tokens
                or usage.output_tokens > reserved.output_tokens
                or usage.cost_usd > reserved.cost_usd
            ):
                db.execute(
                    "UPDATE evaluation_approvals SET active=0 WHERE approval_id=?",
                    (str(approval.approval_id),),
                )

    def evaluation_dispatches(
        self, approval: EvaluationApproval
    ) -> tuple[EvaluationDispatch, ...]:
        """Actual charges, with unsettled attempts retaining their escrow reservation."""
        with self._connect() as db:
            rows = db.execute(
                "SELECT run_id, purpose, counted_input, reservation, reported, settlement "
                "FROM evaluation_dispatches "
                "WHERE approval_id=? ORDER BY ordinal",
                (str(approval.approval_id),),
            ).fetchall()
        return tuple(
            EvaluationDispatch(
                run_id=UUID(run_id),
                purpose=purpose,
                counted_input=counted,
                reservation=Reservation.model_validate_json(reservation),
                reported=(
                    Usage.model_validate_json(reported)
                    if reported is not None
                    else None
                ),
                settlement=(
                    Settlement.model_validate_json(settlement)
                    if settlement is not None
                    else None
                ),
            )
            for run_id, purpose, counted, reservation, reported, settlement in rows
        )

    def record_evaluation_count(
        self,
        approval: EvaluationApproval,
        request_digest: str,
        ordinal: int,
        count: int,
    ) -> bool:
        """A completion needs a count for its exact request and consumes it once."""
        with self._connect(write=True) as db:
            row = self._evaluation_row(db, approval)
            if (
                row is None
                or row[0] != self._evaluation_manifest(approval)
                or not row[1]
                or self.clock() >= approval.expires_at
                or not 0 < count <= approval.max_input_tokens
            ):
                return False
            return bool(
                db.execute(
                    "UPDATE evaluation_input_counts SET tokens=? WHERE approval_id=? "
                    "AND request_digest=? AND ordinal=? AND tokens IS NULL",
                    (count, str(approval.approval_id), request_digest, ordinal),
                ).rowcount
            )

    @staticmethod
    def _clock_cutoff(db: sqlite3.Connection) -> datetime | None:
        row = db.execute("SELECT cutoff FROM clock_reboot WHERE id=1").fetchone()
        if row is None:
            return None
        return Ledger._clock_stamp(row[0])

    @staticmethod
    def _clock_stamp(value: str) -> datetime:
        try:
            stamp = datetime.fromisoformat(value)
            if stamp.utcoffset() == timedelta(0):
                return stamp
        except TypeError, ValueError:
            pass
        raise PersistenceFailure("Ledger clock anchor is invalid")

    @staticmethod
    def _clock_anchor(db: sqlite3.Connection) -> tuple[str, datetime, int] | None:
        row = db.execute(
            "SELECT boot, stamp, tick FROM clock_anchor WHERE id=1"
        ).fetchone()
        if row is None:
            return None
        boot, stamp, tick = row
        try:
            UUID(boot)
        except AttributeError, TypeError, ValueError:
            raise PersistenceFailure("Ledger clock anchor is invalid") from None
        if not isinstance(tick, int) or tick < 0:
            raise PersistenceFailure("Ledger clock anchor is invalid")
        return boot, Ledger._clock_stamp(stamp), tick

    @staticmethod
    def _durable_clock(db: sqlite3.Connection) -> tuple[Clock, datetime | None]:
        try:
            boot = system_clock.boot_session()
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            raise PersistenceFailure("Ledger clock epoch is unavailable") from error
        saved = Ledger._clock_anchor(db)
        if saved is None or saved[0] != boot:
            db.execute("BEGIN IMMEDIATE")
            saved = Ledger._clock_anchor(db)
            if saved is None or saved[0] != boot:
                saved = Ledger._reanchor_clock(db, boot, saved)
        _, anchor, saved_tick = saved

        def now() -> datetime:
            try:
                elapsed = system_clock.elapsed_ns() - saved_tick
                if elapsed >= 0:
                    return anchor + timedelta(microseconds=elapsed // 1000)
            except (OSError, OverflowError) as error:
                raise PersistenceFailure("Ledger clock epoch is unavailable") from error
            raise PersistenceFailure("Ledger clock epoch changed")

        now()
        return now, Ledger._clock_cutoff(db)

    @staticmethod
    def _reanchor_clock(
        db: sqlite3.Connection, boot: str, saved: tuple[str, datetime, int] | None
    ) -> tuple[str, datetime, int]:
        try:
            tick = system_clock.elapsed_ns()
            stamp = system_clock.wall_now()
            latest = max(
                (
                    parsed
                    for row in db.execute(
                        "SELECT json_extract(event, '$.timestamp'), "
                        "COALESCE(json_extract(event, '$.payload.decision.requested_at'), "
                        "json_extract(event, '$.data.decision.requested_at')), "
                        "COALESCE(json_extract(event, '$.payload.grant.granted_at'), "
                        "json_extract(event, '$.data.grant.granted_at')) "
                        "FROM event_log WHERE json_valid(event)"
                    )
                    for value in row
                    if (parsed := Ledger._historical_stamp(value)) is not None
                ),
                default=None,
            )
            cutoff = Ledger._clock_cutoff(db)
            if saved is None and cutoff is None and latest is not None:
                stamp += system_clock.SLEW
                if latest > stamp:
                    raise PersistenceFailure("Host clock is behind ledger history")
            if saved is not None or cutoff is not None:
                if saved is not None:
                    stamp = max(stamp, saved[1] + timedelta(microseconds=1))
                if latest is not None:
                    stamp = max(stamp, latest + timedelta(microseconds=1))
                if cutoff is not None:
                    stamp = max(stamp, cutoff)
                db.execute(
                    "INSERT OR REPLACE INTO clock_reboot VALUES (1, ?)",
                    (stamp.isoformat(),),
                )
            db.execute(
                "INSERT OR REPLACE INTO clock_anchor VALUES (1, ?, ?, ?)",
                (boot, stamp.isoformat(), tick),
            )
            return boot, stamp, tick
        except (OSError, OverflowError) as error:
            raise PersistenceFailure("Ledger clock epoch is unavailable") from error

    @staticmethod
    def _historical_stamp(value: str | None) -> datetime | None:
        try:
            stamp = datetime.fromisoformat(value) if value is not None else None
        except TypeError, ValueError:
            return None  # The affected run's replay handles malformed events.
        return stamp if stamp is not None and stamp.tzinfo is not None else None

    def decision_expired(
        self,
        decision: HumanDecisionState,
        binding: DecisionBinding,
        now: datetime | None = None,
    ) -> bool:
        return expired(decision, binding, now or self.clock(), self._reboot_cutoff)

    def grant_usable(self, grant: HumanRetryGrant, now: datetime | None = None) -> bool:
        return not self.from_earlier_boot(grant.granted_at) and grant.usable(
            now or self.clock()
        )

    def from_earlier_boot(self, timestamp: datetime) -> bool:
        return self._reboot_cutoff is not None and timestamp < self._reboot_cutoff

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
        delivery_operations: tuple[UUID, ...] = (),
    ) -> LedgerEvent:
        """Append a fact once. `(run, type, key)` names the fact, so replay is a no-op."""
        if event_type == "human.decided":
            raise ValueError("Only an authenticated human reply can resolve a decision")
        if event_type in {"human.rejected", "human.invalidated"}:
            raise ValueError(
                "Human audit facts require the authenticated gate or tool engine"
            )
        if event_type in CONTROL_TYPES:
            raise ValueError("Control facts come from the execution controller")
        if event_type in WATCHDOG_TYPES:
            raise ValueError("Watchdog facts require a recorded timer owner")
        if event_type in {"retry.decided", "retry.exhausted"}:
            raise ValueError("Retry audit facts come from the retry engine")
        if event_type == "retry.recovery":
            raise ValueError(
                "Only the retry engine and tool adapter can record recovery"
            )
        if event_type in {"retry.scheduled", "retry.denied"}:
            raise ValueError("Only the retry gate can record schedules and waits")
        if event_type in {"operation.dispatch_intent", "operation.settled"}:
            raise ValueError("Only the tool engine can commit operation effects")
        if event_type in {
            "model.failed",
            "model.responded",
            "model.reserved",
            "model.settled",
            "model.termination_observed",
        }:
            raise ValueError("Only the invocation can commit a model outcome")
        if event_type in {"reconciliation.completed", "reconciliation.blocked"}:
            raise ValueError("Reconciliation facts come from the recovery workflow")
        if event_type in {
            "agent.correction",
            "tool.batch_admitted",
            "tool.batch_rejected",
            "tool.access_denied",
        }:
            raise ValueError(
                "Only the invocation or tool engine can record dispatch audit facts"
            )
        if event_type == "execution.progress":
            raise ValueError("Progress facts come from the invocation or tool engine")
        if event_type == "config.changed":
            raise ValueError("A run keeps the configuration it pinned at intake")
        if event_type in {
            "notification.requested",
            "notification.delivered",
            "notification.failed",
        }:
            raise ValueError("Notification delivery uses the committed outbox")
        with self._connect(write=True) as db:
            return self._append(
                db,
                run_id,
                event_type,
                key,
                data,
                spec_id=spec_id,
                operation_id=operation_id,
                causation_id=causation_id,
                evidence=evidence,
                delivery_operations=delivery_operations,
            )

    def _record_validated_attempt(
        self, run_id, event_type, key, data, *, spec_id, validated_cursor
    ) -> LedgerEvent:
        """Commit the specification graph's validation against its exact cursor."""
        if event_type not in {"attempt.finished", "readiness.granted"}:
            raise ValueError("Specification validation records an outcome or readiness")
        with self._connect(write=True) as db:
            return self._append(
                db,
                run_id,
                event_type,
                key,
                data,
                spec_id=spec_id,
                validated_cursor=validated_cursor,
            )

    def _resolve_human(
        self,
        run_id: UUID,
        decision: HumanDecisionState,
        responder: str,
        chat_id: str,
    ) -> LedgerEvent:
        """Commit the reply authenticated by HumanGate against the current request."""
        if any(redact_text(value) != value for value in (responder, chat_id)):
            raise ValueError("Responder and chat identity must be safe to persist")
        with self._connect(write=True) as db:
            return self._append(
                db,
                run_id,
                "human.decided",
                str(decision.decision_id),
                {"decision": decision, "responder": responder, "chat_id": chat_id},
                spec_id=decision.spec_id,
            )

    def _reject_human(
        self,
        run_id: UUID,
        decision: HumanDecisionState,
        actor: str,
        reason: str,
    ) -> None:
        if redact_text(actor) != actor:
            raise ValueError("Actor identity must be safe to persist")
        with self._connect(write=True) as db:
            cursor = self._projection(db, run_id).cursor
            self._append(
                db,
                run_id,
                "human.rejected",
                f"{decision.decision_id}:{cursor}",
                {"decision_id": decision.decision_id, "actor": actor, "reason": reason},
                spec_id=decision.spec_id,
            )

    def _invalidate_human(
        self,
        run_id: UUID,
        decision_id: UUID,
        spec_id: UUID,
        *,
        grant_reason: str | None = None,
    ) -> None:
        with self._connect(write=True) as db:
            event = self._append(
                db,
                run_id,
                "human.invalidated",
                str(decision_id),
                HumanInvalidated(decision_id=decision_id).model_dump(mode="json"),
                spec_id=spec_id,
            )
            if grant_reason is None:
                return
            grant = self._projection(db, run_id).grants.get(str(decision_id))
            if grant is not None and grant.revoked_at is None:
                self._append(
                    db,
                    run_id,
                    "retry.grant_changed",
                    f"revoked:{decision_id}",
                    {
                        "grant": grant.model_copy(
                            update={
                                "revoked_at": max(event.timestamp, grant.granted_at),
                                "revocation_reason": grant_reason,
                            }
                        )
                    },
                    spec_id=spec_id,
                )

    def _request_human(
        self,
        run_id: UUID,
        decision: HumanDecisionState,
        action: str,
        expires_at: datetime,
        *,
        park_run: bool = False,
    ) -> None:
        """A committed request and its wait become visible together."""
        spec_id = decision.spec_id
        waiting = (
            Status.WAITING
            if decision.decision_type == DecisionType.APPROVAL
            else Status.PAUSED
        )
        with self._connect(write=True) as db:
            state = self._projection(db, run_id)
            existing = state.decisions.get(str(decision.decision_id))
            if existing is not None and existing.status != DecisionStatus.PENDING:
                return
            spec = state.specs.get(str(spec_id))
            finished_child = (
                spec is not None
                and spec.parent_spec_id is not None
                and spec.status == Status.COMPLETED
            )
            self._append(
                db,
                run_id,
                "human.requested",
                str(decision.decision_id),
                {"decision": decision, "action": action, "expires_at": expires_at},
                spec_id=spec_id,
                typed_payload=HumanRequested(
                    decision=decision, action=action, expires_at=expires_at
                ),
            )
            if spec is not None and spec.status != waiting and not finished_child:
                self._append(
                    db,
                    run_id,
                    "spec.transitioned",
                    f"gate:{decision.decision_id}",
                    {
                        "status": waiting,
                        "cause": Cause.DECISION_REQUESTED,
                        "authorization_ref": decision.decision_id,
                    },
                    spec_id=spec_id,
                )
            if park_run and state.run is not None and state.run.status != waiting:
                self._append(
                    db,
                    run_id,
                    "run.transitioned",
                    f"wait:{decision.decision_id}",
                    {
                        "status": waiting,
                        "reason": decision.reason,
                        "cause": Cause.DECISION_REQUESTED,
                        "authorization_ref": decision.decision_id,
                    },
                )
            kind = f"human.{decision.decision_type.value.lower()}"
            self._append_notification(
                db,
                Notification(
                    run_id=run_id,
                    spec_id=spec_id,
                    kind=kind,
                    category=categorize(kind),
                    dedup_key=f"decision:{decision.decision_id}",
                    message=decision.reason,
                    decision_id=decision.decision_id,
                ),
            )

    def _append_notification(
        self, db: sqlite3.Connection, notification: Notification
    ) -> UUID | None:
        run_id, key = notification.run_id, notification.dedup_key
        state = self._projection(db, run_id)
        row = self._find_row(db, run_id, "notification.requested", key)
        if row is not None:
            original = decode_ledger_event(row[0])
            if isinstance(original, LedgerEvent):
                if (
                    original.spec_id != notification.spec_id
                    or original.data.get("kind") != notification.kind
                    or original.data.get("decision_id")
                    not in (None, plain(notification.decision_id))
                ):
                    raise LedgerConflict(
                        "Notification does not match its archived request"
                    )
                if state.notifications.get(key) == "delivered":
                    return None
                key = f"archived:{key}"
        assert state.run is not None
        scope = (
            notification.spec_id if str(notification.spec_id) in state.specs else None
        )
        if scope is None and notification.spec_id != state.run.root_spec_id:
            raise ValueError("Notification belongs to an unknown scope")
        decision_id = notification.decision_id
        if decision_id is not None:
            decision = state.decisions.get(str(decision_id))
            if (
                decision is None
                or decision.spec_id != notification.spec_id
                or decision.status != DecisionStatus.PENDING
                or decision.reason != notification.message
            ):
                raise ValueError("Notification does not match a pending decision")
        event = self._append(
            db,
            run_id,
            "notification.requested",
            key,
            notification.model_dump(mode="json"),
            spec_id=scope,
            causation_id=(
                derive(run_id, "human.requested", str(decision_id))
                if decision_id
                else None
            ),
            typed_payload=notification,
        )
        receipt = db.execute(
            "SELECT acknowledged FROM ledger_outbox WHERE publication_id=? AND destination='telegram'",
            (str(event.event_id),),
        ).fetchone()
        if receipt is None:
            raise IntegrityFailure("Committed notification has no outbox entry")
        return None if receipt[0] else event.event_id

    def _queue_notification(self, notification: Notification) -> UUID | None:
        with self._connect(write=True) as db:
            return self._append_notification(db, notification)

    def _finish_notification(self, notification_id: UUID, *, delivered: bool) -> None:
        with self._connect(write=True) as db:
            db.execute(
                "UPDATE ledger_outbox SET attempts=attempts+1, acknowledged=?, last_error=? "
                "WHERE publication_id=? AND destination='telegram' AND acknowledged=0",
                (
                    int(delivered),
                    None if delivered else "transport failed",
                    str(notification_id),
                ),
            )

    def notification_status(self, run_id: UUID, dedup_key: str) -> str | None:
        with self._connect() as db:
            db.execute("BEGIN")
            for key in (f"archived:{dedup_key}", dedup_key):
                row = self._find_row(db, run_id, "notification.requested", key)
                if row is not None and isinstance(
                    event := decode_ledger_event(row[0]), CommittedEvent
                ):
                    receipt = db.execute(
                        "SELECT acknowledged, attempts FROM ledger_outbox "
                        "WHERE publication_id=? AND destination='telegram'",
                        (str(event.event_id),),
                    ).fetchone()
                    if receipt is None:
                        raise IntegrityFailure(
                            "Committed notification has no outbox entry"
                        )
                    acknowledged, attempts = receipt
                    return (
                        "delivered"
                        if acknowledged
                        else "failed" if attempts else "requested"
                    )
            return self._projection(db, run_id).notifications.get(dedup_key)

    def _record_tool_result(
        self,
        run_id: UUID,
        key: str,
        data: Mapping,
        *,
        spec_id: UUID,
        operation_id: UUID,
        evidence: tuple,
    ) -> LedgerEvent:
        """Record a result validated by the pinned tool adapter."""
        with self._connect(write=True) as db:
            return self._append(
                db,
                run_id,
                "tool.completed",
                key,
                data,
                spec_id=spec_id,
                operation_id=operation_id,
                evidence=evidence,
                adapter_result=True,
            )

    def _record_tool_fact(
        self,
        run_id: UUID,
        event_type: str,
        key: str,
        data: Mapping | None,
        *,
        spec_id: UUID,
        operation_id: UUID,
        evidence: tuple = (),
        controller_cap: int | None = None,
    ) -> LedgerEvent:
        """Commit a scoped request or lifecycle transition from the tool engine.

        With a controller_cap, a tool.authorized is refused (BudgetExhausted, nothing appended) once that many
        Controller operations of the spec are authorized. Count and append share one write transaction.
        """
        schema = (
            OperationProgress
            if event_type == "execution.progress"
            else TOOL_STEP_TYPES.get(event_type)
        )
        if schema is None:
            raise ValueError("Expected a tool request or lifecycle fact")
        with self._connect(write=True) as db:
            if controller_cap is not None and event_type == "tool.authorized":
                used = self._controller_calls(db, run_id, spec_id)
                if used >= controller_cap:
                    raise BudgetExhausted("Controller call budget is exhausted")
            return self._append(
                db,
                run_id,
                event_type,
                key,
                data,
                spec_id=spec_id,
                operation_id=operation_id,
                evidence=evidence,
                typed_payload=schema.model_validate(redact(plain(data or {}))),
            )

    def _controller_calls(
        self, db: sqlite3.Connection, run_id: UUID, spec_id: UUID
    ) -> int:
        """Logical Controller operations of a spec already authorized (O-26): one per operation id, from the log.

        shortcut: scans the run's tool requests and authorizations per call, because the projection only counts
        per execution; revisit if controller runs get long enough for the scan to matter.
        """
        rows = db.execute(
            "SELECT event FROM event_log WHERE run_id=? AND "
            "COALESCE(json_extract(event, '$.event_type'), json_extract(event, '$.type')) "
            "IN ('tool.requested', 'tool.authorized') ORDER BY sequence",
            (str(run_id),),
        ).fetchall()
        events = [projection_event(decode_ledger_event(row[0])) for row in rows]
        mine = {
            event.operation_id
            for event in events
            if event.type == "tool.requested"
            and event.spec_id == spec_id
            and event.data.get("actor") == Actor.CONTROLLER
        }
        return len(
            {
                event.operation_id
                for event in events
                if event.type == "tool.authorized" and event.operation_id in mine
            }
        )

    @staticmethod
    def _latest_effect_fact(
        db: sqlite3.Connection,
        run_id: UUID,
        operation_id: UUID,
        tag: str,
        *,
        before: int | None = None,
    ) -> CommittedEvent | None:
        row = db.execute(
            "SELECT event FROM event_log WHERE run_id=? AND "
            "json_extract(event, '$.event_type')=? AND "
            "json_extract(event, '$.operation_id')=? AND "
            "sequence<COALESCE(?, sequence+1) ORDER BY sequence DESC LIMIT 1",
            (str(run_id), tag, str(operation_id), before),
        ).fetchone()
        fact = decode_ledger_event(row[0]) if row else None
        return fact if isinstance(fact, CommittedEvent) else None

    def _latest_tool_effects(
        self, run_id: UUID, operation_id: UUID
    ) -> tuple[CommittedEvent | None, CommittedEvent | None]:
        with self._connect() as db:
            db.execute("BEGIN")
            return (
                self._latest_effect_fact(
                    db, run_id, operation_id, "operation.dispatch_intent"
                ),
                self._latest_effect_fact(db, run_id, operation_id, "operation.settled"),
            )

    def _record_tool_settlement(
        self,
        run_id: UUID,
        operation_id: UUID,
        payload: OperationSettled,
        *,
        evidence: tuple = (),
    ) -> LedgerEvent:
        with self._connect(write=True) as db:
            state = self._projection(db, run_id, for_write=True)
            operation = state.operations[str(operation_id)]
            key = f"{payload.dispatch_event_id}:{state.cursor + 1}"
            return self._append(
                db,
                run_id,
                "operation.settled",
                key,
                payload.model_dump(mode="json"),
                spec_id=operation.spec_id,
                operation_id=operation_id,
                typed_payload=payload,
                evidence=evidence,
            )

    def _record_tool_dispatch(
        self,
        run_id: UUID,
        operation: OperationRecord,
        tool: ToolDefinition,
        *,
        redispatch: int | None,
    ) -> LedgerEvent:
        """Claim the exact physical dispatch atomically with its logical attempt."""
        op = operation.operation_id
        assert operation.spec_id is not None
        with self._connect(write=True) as db:
            state = self._projection(db, run_id, for_write=True)
            request_row = self._find_row(db, run_id, "tool.requested", str(op))
            request = decode_ledger_event(request_row[0]) if request_row else None
            request_view = projection_event(request) if request is not None else None
            payload = (
                request.payload
                if isinstance(request, CommittedEvent)
                else (
                    ToolRequested.model_validate(request.data)
                    if isinstance(request, LedgerEvent)
                    and request.schema_version == 2
                    and "binding" in request.data
                    else None
                )
            )
            if (
                state.operations.get(str(op)) != operation
                or state.run is None
                or state.run.status in TERMINAL
                or request_view is None
                or request_view.config_version != state.config_version
                or request_view.spec_id != operation.spec_id
                or request_view.operation_id != op
                or not isinstance(payload, ToolRequested)
                or request_view.evidence_refs != (payload.arguments_ref,)
                or payload.binding.execution_id != operation.execution_id
                or payload.approval_id != operation.approval_id
                or payload.name != operation.name
                or payload.name != tool.name
                or payload.version != tool.version
                or payload.replay_policy != operation.replay_policy
                or payload.replay_policy != tool.replay_policy
            ):
                raise TransitionRejected(
                    "Tool dispatch requires its current pinned request"
                )
            pin_row = self._find_row(db, run_id, "config.pinned", "config")
            pin = decode_ledger_event(pin_row[0]) if pin_row else None
            if (
                isinstance(pin, CommittedEvent)
                and isinstance(pin.payload, ConfigurationPinned)
                and pin.payload.tools
                and pin.payload.tools.get(tool.name) != (tool.version, tool.digest)
            ):
                raise TransitionRejected(
                    "Tool dispatch does not match its pinned version"
                )
            if self._tool_dispatch_held(db, state, operation, tool.side_effect):
                raise TransitionRejected("The tool dispatch scope is held")
            if (
                redispatch is not None
                and self._find_row(
                    db, run_id, "retry.decided", f"{op}:{operation.attempts}"
                )
                is not None
            ):
                raise TransitionRejected("A classified failure requires the retry gate")
            previous = self._latest_effect_fact(
                db, run_id, op, "operation.dispatch_intent"
            )
            serial = (
                previous.payload.dispatch_ordinal + 1
                if previous is not None
                and isinstance(previous.payload, OperationDispatchIntent)
                else 1
            )
            attempt = operation.attempts + (redispatch is None)
            predecessor = (
                self._find_row(
                    db, run_id, "retry.reserved", f"runtime:{op}:{attempt - 1}"
                )
                if attempt > 1
                else None
            )
            if attempt > 1 and predecessor is None:
                raise TransitionRejected(
                    "Retry dispatch requires its charged reservation"
                )
            if attempt > 1:
                reservation = state.reservations[f"runtime:{op}:{attempt - 1}"]
                if (
                    len(reservation.charges) != 1
                    or reservation.charges[0].kind != BudgetKind.RUNTIME
                    or reservation.charges[0].scope_id != op
                    or state.retry_counters.get(counter_key(BudgetKind.RUNTIME, op))
                    != attempt - 1
                    or self._find_row(
                        db, run_id, "retry.scheduled", f"{op}:{attempt - 1}:waited"
                    )
                    is None
                ):
                    raise TransitionRejected(
                        "Retry dispatch requires its eligible reservation"
                    )
            timer = self._timer_head(db, run_id, op)
            if timer is None:
                raise TransitionRejected("Tool dispatch requires its pinned timer")
            saved = TimerRecorded.model_validate(timer.data)
            now = self.clock()
            if operation.attempts and (
                tool.replay_policy == ReplayPolicy.NEVER
                or (
                    previous is None
                    and tool.replay_policy != ReplayPolicy.SAFE_READ
                    and not self._legacy_no_effect(db, state, operation, now)
                )
            ):
                raise DispatchSettlementRejected(
                    "Replay policy and verified settlement must permit redispatch"
                )
            elapsed = (now - saved.observed_at).total_seconds()
            if (
                elapsed < 0
                or TIMEOUTS.intersection(saved.state.latched)
                or saved.state.active_seconds + elapsed
                >= saved.timeout.absolute_seconds
            ):
                raise TransitionRejected("Tool dispatch timer is expired or uncertain")
            approval = None
            if tool.requires_approval:
                approval = self._tool_dispatch_approval(db, state, operation, tool, now)
                if approval is None:
                    raise TransitionRejected(
                        "Tool dispatch requires its current consumed authorization"
                    )
            if redispatch is None:
                payload = ToolStarted(
                    operation_attempt_id=derive(op, "attempt", attempt)
                )
                self._append(
                    db,
                    run_id,
                    "tool.started",
                    f"{op}:{operation.revision}",
                    payload.model_dump(mode="json"),
                    spec_id=operation.spec_id,
                    operation_id=op,
                    typed_payload=payload,
                )
            else:
                recovery = OperationRecoveryRecorded(
                    operation_id=op,
                    ordinal=attempt,
                    outcome="redispatch_same_attempt",
                )
                self._append(
                    db,
                    run_id,
                    "retry.recovery",
                    f"{op}:{attempt}:redispatch:{redispatch}",
                    recovery.model_dump(mode="json"),
                    spec_id=operation.spec_id,
                    operation_id=op,
                    typed_payload=recovery,
                )
            intent = OperationDispatchIntent(
                dispatch_ordinal=serial,
                attempt_ordinal=attempt,
                adapter_version=tool.version,
                timer_event_id=timer.event_id,
                reservation_event_id=(
                    decode_ledger_event(predecessor[0]).event_id
                    if predecessor
                    else None
                ),
                authorization_event_id=approval,
            )
            return self._append(
                db,
                run_id,
                "operation.dispatch_intent",
                f"{op}:{serial}",
                intent.model_dump(mode="json"),
                spec_id=operation.spec_id,
                operation_id=op,
                typed_payload=intent,
            )

    def _tool_dispatch_approval(
        self,
        db: sqlite3.Connection,
        state: RunProjection,
        operation: OperationRecord,
        tool: ToolDefinition,
        now: datetime,
    ) -> UUID | None:
        assert state.run is not None
        key = str(operation.approval_id)
        binding = state.bindings.get(key)
        decision = state.decisions.get(key)
        if (
            binding is None
            or decision is None
            or not binding.consumed
            or self.decision_expired(decision, binding, now)
            or self._revoked(db, state.run.run_id, key)
            or decision.spec_id != operation.spec_id
            or decision.selected_action != Action.APPROVE
            or binding.action != tool.approval_action
            or decision.commit_sha != state.delivery.commit_sha
            or decision.pr_url != state.delivery.pr_url
            or state.delivery.checks_passed is not True
            or (state.delivery.merged_sha is not None) != tool.requires_merged
        ):
            return None
        row = self._find_row(db, state.run.run_id, "human.consumed", key)
        return decode_ledger_event(row[0]).event_id if row else None

    def _admit_tool_dispatch(
        self, intent: LedgerEvent, predecessor: OperationRecord, tool: ToolDefinition
    ) -> bool:
        """Check the claimed dispatch and its predecessor proof in one SQLite snapshot."""
        run_id, op = intent.run_id, predecessor.operation_id
        with self._connect() as db:
            db.execute("BEGIN")
            state = self._projection(db, run_id)
            operation = state.operations[str(op)]
            latest = self._latest_effect_fact(
                db, run_id, op, "operation.dispatch_intent"
            )
            if (
                operation.status != ToolStatus.RUNNING
                or state.run is None
                or state.run.status in TERMINAL
                or state.config_version != intent.config_version
                or latest is None
                or latest.event_id != intent.event_id
                or latest.operation_attempt_id != operation.operation_attempt_id
                or self._tool_dispatch_held(db, state, operation, tool.side_effect)
            ):
                return False
            now = self.clock()
            if tool.requires_approval and (
                (
                    approval := self._tool_dispatch_approval(
                        db, state, operation, tool, now
                    )
                )
                is None
                or str(approval) != intent.data["authorization_event_id"]
            ):
                return False
            settled = self._latest_effect_fact(db, run_id, op, "operation.settled")
            if settled is not None and settled.sequence_number > intent.sequence:
                return False
            if predecessor.attempts and tool.replay_policy != ReplayPolicy.SAFE_READ:
                previous = self._latest_effect_fact(
                    db, run_id, op, "operation.dispatch_intent", before=intent.sequence
                )
                if previous is None:
                    # The adjacent lifecycle record belongs to the new claim, not its legacy predecessor.
                    fresh = self._legacy_no_effect(
                        db, state, predecessor, now, before=intent.sequence - 1
                    )
                else:
                    fresh = (
                        settled is not None
                        and settled.event_id == latest.causation_id
                        and self._fresh_no_effect(state, previous, settled, now)
                    )
                if not fresh:
                    raise DispatchSettlementRejected(
                        "The predecessor settlement is stale"
                    )
            return True

    def _tool_dispatch_held(
        self,
        db: sqlite3.Connection,
        state: RunProjection,
        operation: OperationRecord,
        side_effect: SideEffect,
    ) -> bool:
        assert state.run is not None and operation.spec_id is not None
        if operation.execution_id is not None:
            execution = state.executions.get(str(operation.execution_id))
            if execution is None or execution.status != Status.RUNNING:
                return True
        scopes = {
            str(operation.operation_id),
            f"run:{state.run.run_id}",
            str(operation.execution_id),
        }
        if operation.status == ToolStatus.RUNNING:
            scopes.add(f"{operation.operation_id}:{operation.attempts}")
        lineage = [operation.spec_id]
        for scope in lineage:
            scopes.add(str(scope))
            spec = state.specs.get(str(scope))
            if spec is not None and spec.status == Status.CANCELLED:
                return True
            if side_effect in {
                SideEffect.WORKSPACE_MUTATION,
                SideEffect.EXTERNAL_MUTATION,
                SideEffect.CRITICAL,
            } and pending_decision(state, scope):
                return True
            if (
                spec is not None
                and spec.parent_spec_id is not None
                and spec.parent_spec_id not in lineage
            ):
                lineage.append(spec.parent_spec_id)
            child = state.child_specs.get(str(scope))
            if child is not None:
                for dependency in child.dependency_ids:
                    if dependency not in lineage:
                        lineage.append(dependency)
                    for item in state.operations.values():
                        if item.spec_id == dependency:
                            scopes.add(str(item.operation_id))
                            if item.status in {
                                ToolStatus.RUNNING,
                                ToolStatus.VALIDATING,
                                ToolStatus.RECONCILING,
                                ToolStatus.PAUSED,
                            }:
                                scopes.add(f"{item.operation_id}:{item.attempts}")
        held: set[str] = set()
        requests = {}
        for fact in self._control_history(db, state.run.run_id, 0):
            scope = str(fact.data["scope"])
            if scope not in scopes:
                continue
            if fact.type == "control.quarantined":
                held.add(scope)
            elif fact.type == "control.released":
                held = {
                    name
                    for name in held
                    if name != scope and not name.startswith(f"{scope}:")
                }
                requests = {
                    key: (name, action)
                    for key, (name, action) in requests.items()
                    if action != ControlAction.INTERRUPT
                    or (name != scope and not name.startswith(f"{scope}:"))
                }
            elif fact.type == "control.requested":
                requests[fact.key] = (scope, fact.data["action"])
            elif fact.data["outcome"] != "unconfirmed" and requests.get(fact.key) == (
                scope,
                ControlAction.INTERRUPT,
            ):
                del requests[fact.key]
        return bool(held or requests)

    def _record_model_outcome(
        self,
        run_id: UUID,
        event_type: str,
        key: str,
        data: Mapping,
        *,
        spec_id: UUID,
        operation_id: UUID,
        evidence: tuple = (),
    ) -> LedgerEvent:
        """Commit the result of the invocation's model call."""
        if event_type not in {"model.failed", "model.responded"}:
            raise ValueError("Expected a model outcome")
        with self._connect(write=True) as db:
            return self._append(
                db,
                run_id,
                event_type,
                key,
                data,
                spec_id=spec_id,
                operation_id=operation_id,
                evidence=evidence,
            )

    def reserve_model_call(
        self,
        run_id: UUID,
        *,
        operation_id: UUID,
        dispatch: int,
        spec_id: UUID,
        task_id: UUID,
        execution_id: UUID,
        reservation: Reservation,
        limits: ChargeLimits,
    ) -> Reserved | Refused:
        """Charge a dispatch its worst case, or refuse it, in one write transaction (SPEC-003.2).

        The totals are read and the `model.reserved` appended under the same lock, so two writers cannot both
        pass a ceiling only one fits under. Repeating a reservation returns it without charging again.
        """
        if reservation.dispatch != dispatch:
            raise ValueError("Reservation does not match its dispatch")
        key = f"{operation_id}:{dispatch}"
        with self._connect(write=True) as db:
            if self._find_row(db, run_id, "model.requested", str(operation_id)) is None:
                raise ValueError("Model reservation requires its recorded request")
            if self._find_row(db, run_id, "model.reserved", key) is None:
                totals = self._model_totals(
                    db, run_id, spec_id, task_id, detect_overrun=limits.stop_on_overrun
                )
                if limits.stop_on_overrun and totals.run_overrun:
                    return Refused("reservation_overrun", totals)
                if reason := _ceiling_crossed(limits, totals, reservation.worst_case):
                    return Refused(reason, totals)
            event = self._append(
                db,
                run_id,
                "model.reserved",
                key,
                {
                    "execution_id": execution_id,
                    "task_id": task_id,
                    "reservation": reservation,
                },
                spec_id=spec_id,
                operation_id=operation_id,
            )
            return Reserved(
                Reservation.model_validate(event.data["reservation"]),
                self._model_totals(db, run_id, spec_id, task_id),
            )

    def settle_model_call(
        self,
        run_id: UUID,
        *,
        operation_id: UUID,
        dispatch: int,
        settlement: Settlement,
    ) -> None:
        """Replace a dispatch's reservation with what it is charged; the same settlement again is a no-op."""
        key = f"{operation_id}:{dispatch}"
        with self._connect(write=True) as db:
            row = self._find_row(db, run_id, "model.reserved", key)
            if row is None:
                raise ValueError("Settlement requires a recorded reservation")
            reserved = projection_event(decode_ledger_event(row[0]))
            held = Reservation.model_validate(reserved.data["reservation"])
            # The charge of an unknown outcome is the reservation (A-4): a caller cannot settle it lower.
            if settlement.basis == ChargeBasis.RESERVED and not (
                settlement.usage.input_tokens == held.input_tokens
                and settlement.usage.output_tokens == held.output_tokens
                and settlement.usage.cost_usd >= held.cost_usd
            ):
                raise ValueError("A reserved charge cannot be below its reservation")
            self._append(
                db,
                run_id,
                "model.settled",
                key,
                {
                    "execution_id": reserved.data["execution_id"],
                    "task_id": reserved.data["task_id"],
                    "settlement": settlement,
                },
                spec_id=reserved.spec_id,
                operation_id=operation_id,
            )

    def _record_model_termination(
        self,
        run_id: UUID,
        *,
        execution_id: UUID,
        operation_id: UUID,
        dispatch: int,
        reason: str,
        confirmed_gone: bool,
    ) -> LedgerEvent:
        """Record trusted local supervisor evidence without settling or releasing the dispatch."""
        payload = ModelTerminationObserved.model_validate(
            {"dispatch": dispatch, "reason": reason, "confirmed_gone": confirmed_gone}
        )
        key = f"{operation_id}:{dispatch}"
        with self._connect(write=True) as db:
            row = self._find_row(db, run_id, "model.reserved", key)
            reserved = decode_ledger_event(row[0]) if row else None
            if (
                not isinstance(reserved, CommittedEvent)
                or not isinstance(reserved.payload, ModelStepReserved)
                or reserved.execution_id != execution_id
                or reserved.operation_id != operation_id
            ):
                raise ValueError(
                    "Termination observation requires its dispatch reservation"
                )
            return self._append(
                db,
                run_id,
                "model.termination_observed",
                key,
                payload.model_dump(mode="json"),
                spec_id=reserved.spec_id,
                operation_id=operation_id,
                causation_id=reserved.event_id,
                typed_payload=payload,
            )

    def model_charges(
        self, run_id: UUID, *, spec_id: UUID, task_id: UUID
    ) -> ChargeTotals:
        with self._connect() as db:
            return self._model_totals(db, run_id, spec_id, task_id)

    def unsettled_dispatches(
        self, run_id: UUID, operation_id: UUID
    ) -> tuple[Reservation, ...]:
        """Reservations with no settlement: after a restart each may have reached the provider."""
        with self._connect() as db:
            facts = [
                event
                for event in self._model_facts(db, run_id)
                if event.operation_id == operation_id
            ]
        settled = {event.key for event in facts if event.type == "model.settled"}
        return tuple(
            Reservation.model_validate(event.data["reservation"])
            for event in facts
            if event.type == "model.reserved" and event.key not in settled
        )

    def lost_dispatches(
        self, run_id: UUID, execution_id: UUID
    ) -> tuple[tuple[UUID, Reservation], ...]:
        """Unsettled reservations of every model operation of an execution, oldest first."""
        with self._connect() as db:
            facts = self._model_facts(db, run_id)
        settled = {event.key for event in facts if event.type == "model.settled"}
        return tuple(
            (event.operation_id, Reservation.model_validate(event.data["reservation"]))
            for event in facts
            if event.type == "model.reserved"
            and event.key not in settled
            and str(event.data["execution_id"]) == str(execution_id)
        )

    def _model_facts(self, db: sqlite3.Connection, run_id: UUID):
        rows = db.execute(
            "SELECT event FROM event_log WHERE run_id=? AND "
            "COALESCE(json_extract(event, '$.event_type'), json_extract(event, '$.type')) "
            f"IN ({','.join('?' * len(MODEL_CHARGE_EVENTS))}) ORDER BY sequence",
            (str(run_id), *MODEL_CHARGE_EVENTS),
        ).fetchall()
        return tuple(projection_event(decode_ledger_event(row[0])) for row in rows)

    def _model_totals(
        self,
        db: sqlite3.Connection,
        run_id: UUID,
        spec_id: UUID,
        task_id: UUID,
        *,
        detect_overrun: bool = False,
    ) -> ChargeTotals:
        return model_charges(
            self._projection(db, run_id),
            self._model_facts(db, run_id),
            spec_id=spec_id,
            task_id=task_id,
            detect_overrun=detect_overrun,
        )

    def _record_retry_classification(
        self,
        run_id: UUID,
        key: str,
        decision: RetryDecision,
        *,
        execution_id: UUID | None,
        retry_after: float | None = None,
        model_error: ExecutionError | None = None,
    ) -> None:
        payload = RetryClassified(
            decision=decision,
            execution_id=execution_id,
            retry_after=retry_after,
            model_error=model_error,
        )
        data = payload.model_dump(
            mode="json", exclude_none=True, exclude={"execution_id"}
        )
        with self._connect(write=True) as db:
            state = self._projection(db, run_id)
            if state.config_version is None:
                self._append(db, run_id, "retry.decided", key, data)
                return
            if execution_id is None:
                owner, _, ordinal = key.partition(":")
                operation = state.operations.get(owner)
                if (
                    operation is None
                    or not ordinal.isascii()
                    or not ordinal.isdecimal()
                    or int(ordinal) < 1
                ):
                    raise ValueError(
                        "Retry classification requires a recorded operation and ordinal"
                    )
                if operation.kind == "tool":
                    if operation.attempts != int(ordinal):
                        raise ValueError(
                            "Retry classification requires the current tool attempt"
                        )
                    row = self._find_tool_dispatch(db, run_id, operation)
                else:
                    row = self._find_row(db, run_id, "model.requested", owner)
            else:
                operation = None
                row = self._find_row(db, run_id, "agent.started", str(execution_id))
            if row is None:
                raise ValueError("Retry classification has no recorded source")
            source = projection_event(decode_ledger_event(row[0]))
            if source.config_version != state.config_version:
                raise ValueError("Retry classification source does not match the pin")
            receipt = self._find_row(db, run_id, "retry.decided", key)
            if receipt is not None:
                old = decode_ledger_event(receipt[0])
                if isinstance(old, LedgerEvent) and old.data == plain(data):
                    return
            self._append(
                db,
                run_id,
                "retry.decided",
                key,
                payload.model_dump(mode="json", exclude_none=True),
                spec_id=source.spec_id,
                operation_id=operation.operation_id if operation else None,
                causation_id=source.event_id,
                typed_payload=payload,
            )

    def _record_retry_exhaustion(
        self,
        run_id: UUID,
        round_key: str,
        scopes: tuple[tuple[BudgetKind, UUID], ...],
        policy: Policy,
    ) -> None:
        with self._connect(write=True) as db:
            state = self._projection(db, run_id)
            now = self.clock()
            pinned = Policy.model_validate(state.config) if state.config else policy
            retries = pinned.factory.retries
            limits = {
                BudgetKind.RUNTIME: retries.runtime,
                BudgetKind.MODEL_CORRECTION: retries.model_correction,
                BudgetKind.SPECIFICATION: retries.specification,
            }
            if round_key in state.reservations:
                raise StaleCounter("The retry round already has a reservation")
            budgets = []
            for kind, scope_id in scopes:
                spec = (
                    state.spec(scope_id) if kind == BudgetKind.SPECIFICATION else None
                )
                used = (
                    spec.retries_used
                    if spec
                    else state.retry_counters.get(counter_key(kind, scope_id), 0)
                )
                cancelled = spec is not None and spec.status == Status.CANCELLED
                if not cancelled and (
                    used < limits[kind]
                    or (
                        spec is not None
                        and any(
                            grant.spec_id == scope_id
                            and self.grant_usable(grant, now)
                            and not self._revoked(
                                db, run_id, grant.decision_id or grant.grant_id
                            )
                            for grant in state.grants.values()
                        )
                    )
                ):
                    raise StaleCounter("The scope is no longer exhausted")
                budgets.append(
                    ExhaustedBudget(
                        kind=kind,
                        scope_id=scope_id,
                        used=used,
                        limit=limits[kind],
                        cancelled=cancelled,
                    )
                )
            ids = tuple(sorted({scope for _, scope in scopes}))
            names = ",".join(map(str, ids))
            key = f"{round_key}:{names}"
            receipt = self._find_row(db, run_id, "retry.exhausted", key)
            if receipt is not None:
                stored = decode_ledger_event(receipt[0])
                if isinstance(stored, LedgerEvent) or (
                    isinstance(stored.payload, RetryExhausted)
                    and {(item.kind, item.scope_id) for item in stored.payload.budgets}
                    == set(scopes)
                ):
                    return
                raise LedgerConflict(
                    "Retry exhaustion already recorded with different scopes"
                )
            payload = RetryExhausted(
                round_key=round_key,
                spec_ids=ids,
                budgets=tuple(
                    sorted(budgets, key=lambda item: (item.kind, item.scope_id))
                ),
            )
            data = payload.model_dump(mode="json")
            if state.config_version is None:
                del data["budgets"]
            self._append(
                db,
                run_id,
                "retry.exhausted",
                key,
                data,
                typed_payload=payload if state.config_version is not None else None,
            )

    def _record_retry_step(
        self,
        run_id: UUID,
        key: str,
        payload: RetryPlanRecorded | RetryWaitRecorded | RetryDenied,
    ) -> None:
        with self._connect(write=True) as db:
            operation = self._projection(db, run_id).operations.get(
                str(payload.operation_id)
            )
            if operation is None:
                raise ValueError("Retry step requires a recorded operation")
            self._append(
                db,
                run_id,
                (
                    "retry.denied"
                    if isinstance(payload, RetryDenied)
                    else "retry.scheduled"
                ),
                key,
                payload.model_dump(mode="json"),
                spec_id=operation.spec_id,
                operation_id=operation.operation_id,
                typed_payload=payload,
            )

    def _record_round_recovery(
        self, run_id: UUID, payload: RoundRecoveryRecorded
    ) -> None:
        with self._connect(write=True) as db:
            self._append(
                db,
                run_id,
                "retry.recovery",
                f"{payload.round_key}:{payload.outcome}",
                payload.model_dump(mode="json"),
                typed_payload=payload,
            )

    def _record_operation_recovery(
        self, run_id: UUID, key: str, payload: OperationRecoveryRecorded
    ) -> None:
        with self._connect(write=True) as db:
            operation = self._projection(db, run_id).operations.get(
                str(payload.operation_id)
            )
            if operation is None or operation.spec_id is None:
                raise ValueError("Recovery requires a recorded tool operation")
            self._append(
                db,
                run_id,
                "retry.recovery",
                key,
                payload.model_dump(mode="json"),
                spec_id=operation.spec_id,
                operation_id=operation.operation_id,
                typed_payload=payload,
            )

    def _has_verified_settlement(self, event: LedgerEvent) -> bool:
        with self._connect() as db:
            state = self._projection(db, event.run_id)
            operation = state.operations.get(str(event.operation_id))
            return operation is not None and self._legacy_no_effect(
                db, state, operation, self.clock(), event_id=event.event_id
            )

    def _legacy_no_effect(
        self,
        db: sqlite3.Connection,
        state: RunProjection,
        operation: OperationRecord,
        now: datetime,
        *,
        event_id: UUID | None = None,
        after: int = 0,
        before: int | None = None,
    ) -> bool:
        assert state.run is not None
        dispatch = self._legacy_dispatch(db, state.run.run_id, operation, before=before)
        if dispatch is None or state.config is None:
            return False
        prefix = f"{operation.operation_id}:{operation.attempts}:settled:"
        row = db.execute(
            "SELECT event FROM event_log WHERE run_id=? AND sequence>? AND "
            "sequence<COALESCE(?, sequence+1) AND "
            "COALESCE(json_extract(event, '$.event_type'), "
            "json_extract(event, '$.type'))='retry.recovery' AND "
            "json_extract(event, '$.key') GLOB ? ORDER BY sequence DESC LIMIT 1",
            (
                str(state.run.run_id),
                max(dispatch.sequence, after),
                before,
                f"{prefix}*",
            ),
        ).fetchone()
        fact = decode_ledger_event(row[0]) if row else None
        return (
            isinstance(fact, CommittedEvent)
            and isinstance(fact.payload, OperationRecoveryRecorded)
            and (event_id is None or event_id == fact.event_id)
            and fact.payload.outcome == "not_executed"
            and fact.causation_id == dispatch.event_id
            and fact.config_ref == dispatch.config_version == state.config_version
            and fact.spec_id == operation.spec_id
            and fact.operation_id == operation.operation_id
            and fact.operation_attempt_id == operation.operation_attempt_id
            and fact.payload.ordinal == operation.attempts
            and fact.payload.observed_at is not None
            and not self.from_earlier_boot(fact.payload.observed_at)
            and dispatch.timestamp <= fact.payload.observed_at <= fact.timestamp <= now
            and (now - fact.payload.observed_at).total_seconds()
            <= Policy.model_validate(
                state.config
            ).factory.execution_control.settlement_seconds
        )

    def _record_control(
        self,
        run_id: UUID,
        event_type: str,
        key: str,
        data: Mapping,
        *,
        spec_id: UUID | None = None,
    ) -> LedgerEvent:
        payload = CONTROL_TYPES[event_type].model_validate(redact(plain(data)))
        with self._connect(write=True) as db:
            state = self._projection(db, run_id)
            if state.run is None:
                raise ValueError("Control facts require a recorded run")
            operation = state.operations.get(payload.scope.split(":", 1)[0])
            operation_id = None
            cause = None
            if isinstance(payload, ControlReleased):
                cause = self._authorize_control_release(
                    db, state, run_id, payload, operation
                )
                assert operation is not None
                spec_id, operation_id = operation.spec_id, operation.operation_id
            elif isinstance(payload, ControlSummary) and spec_id is not None:
                row = self._find_row(db, run_id, "error.detected", key)
                source = projection_event(decode_ledger_event(row[0])) if row else None
                if (
                    source is None
                    or source.spec_id != spec_id
                    or payload.scope != str(spec_id)
                ):
                    raise ValueError("Workflow control requires its scoped error")
                cause = source.event_id
            elif isinstance(payload, ControlTerminated | ControlCancelled):
                request_key = key
                if isinstance(payload, ControlCancelled):
                    epoch, _, rest = key.partition(":")
                    _, _, root_key = rest.partition(f"{payload.scope}:")
                    request_key = f"{epoch}:{root_key}"
                row = self._find_row(db, run_id, "control.requested", request_key)
                requested = decode_ledger_event(row[0]) if row else None
                root = (
                    payload.root
                    if isinstance(payload, ControlCancelled)
                    else payload.scope
                )
                if (
                    not isinstance(requested, CommittedEvent)
                    or not isinstance(requested.payload, ControlRequested)
                    or requested.payload.scope != root
                    or requested.payload.action
                    not in {ControlAction.CANCEL, ControlAction.INTERRUPT}
                    or isinstance(payload, ControlCancelled)
                    and requested.payload.action != ControlAction.CANCEL
                ):
                    raise ValueError(
                        "Control outcome requires its recorded stopping request"
                    )
                cause = requested.event_id
            if spec_id is None and operation is not None:
                spec_id = operation.spec_id
            return self._append(
                db,
                run_id,
                event_type,
                key,
                payload.model_dump(mode="json", by_alias=True, exclude_none=True),
                spec_id=spec_id,
                operation_id=operation_id,
                causation_id=cause,
                typed_payload=payload,
            )

    def _authorize_control_release(
        self,
        db: sqlite3.Connection,
        state: RunProjection,
        run_id: UUID,
        payload: ControlReleased,
        operation: OperationRecord | None,
    ) -> UUID:
        decision_id = str(payload.decision)
        decision, binding = state.decisions.get(decision_id), state.bindings.get(
            decision_id
        )
        now = self.clock()
        if (
            operation is None
            or operation.kind != "tool"
            or operation.spec_id is None
            or decision is None
            or binding is None
            or not binding.consumed
            or decision.spec_id != operation.spec_id
            or decision.decision_type != DecisionType.QUARANTINE_RELEASE
            or decision.selected_action != Action.RELEASE_QUARANTINE
            or self.decision_expired(decision, binding, now)
        ):
            raise TransitionRejected(
                "Quarantine release requires a current scoped decision"
            )
        row = self._find_row(db, run_id, "human.consumed", decision_id)
        consumed = decode_ledger_event(row[0]) if row else None
        if not isinstance(consumed, CommittedEvent) or not isinstance(
            consumed.payload, HumanConsumed
        ):
            raise TransitionRejected(
                "Quarantine release requires a verified decision use"
            )
        if db.execute(
            "SELECT 1 FROM event_log WHERE run_id=? AND "
            "COALESCE(json_extract(event, '$.event_type'), json_extract(event, '$.type'))='control.released' AND "
            "COALESCE(json_extract(event, '$.payload.decision'), json_extract(event, '$.data.decision'))=?",
            (str(run_id), decision_id),
        ).fetchone():
            raise TransitionRejected(
                "The quarantine release decision has already been used"
            )
        quarantine = self._quarantine_at(db, run_id, payload.scope)
        if quarantine is None or consumed.sequence_number <= quarantine.sequence:
            raise TransitionRejected("Release must follow the quarantine it resolves")
        if binding.action != f"release:{payload.scope}:{quarantine.event_id}":
            raise TransitionRejected(
                "Quarantine release does not match the authorized operation"
            )
        sequence = quarantine.sequence
        if operation.status == ToolStatus.COMPLETED:
            result = self._find_row(
                db,
                run_id,
                "tool.completed",
                f"{operation.operation_id}:{operation.revision - 1}",
            )
            fact = decode_ledger_event(result[0]) if result else None
            if isinstance(fact, CommittedEvent) and isinstance(
                fact.payload, ToolCompleted
            ):
                return consumed.event_id
        if operation.status == ToolStatus.RETRYING:
            if operation.replay_policy == ReplayPolicy.SAFE_READ:
                return consumed.event_id
            intent = self._latest_effect_fact(
                db, run_id, operation.operation_id, "operation.dispatch_intent"
            )
            if intent is not None:
                settled = self._latest_effect_fact(
                    db, run_id, operation.operation_id, "operation.settled"
                )
                if (
                    settled is not None
                    and settled.sequence_number > sequence
                    and intent.operation_attempt_id == operation.operation_attempt_id
                    and self._fresh_no_effect(state, intent, settled, now)
                ):
                    return consumed.event_id
                raise TransitionRejected(
                    "Quarantine release requires verified settlement"
                )
            if self._legacy_no_effect(db, state, operation, now, after=sequence):
                return consumed.event_id
        raise TransitionRejected("Quarantine release requires verified settlement")

    @staticmethod
    def _quarantine_at(
        db: sqlite3.Connection, run_id: UUID, scope: str
    ) -> LedgerEvent | None:
        fact = Ledger._latest_containment(db, run_id, scope)
        return fact if fact is not None and fact.type == "control.quarantined" else None

    @staticmethod
    def _latest_containment(
        db: sqlite3.Connection, run_id: UUID, scope: str
    ) -> LedgerEvent | None:
        prior = db.execute(
            "SELECT event FROM event_log WHERE run_id=? AND "
            "COALESCE(json_extract(event, '$.event_type'), json_extract(event, '$.type')) "
            "IN ('control.quarantined', 'control.released') AND "
            "COALESCE(json_extract(event, '$.payload.scope'), json_extract(event, '$.data.scope'))=? "
            "ORDER BY sequence DESC LIMIT 1",
            (str(run_id), scope),
        ).fetchone()
        return projection_event(decode_ledger_event(prior[0])) if prior else None

    def quarantine_release_action(self, run_id: UUID, scope: str) -> str:
        with self._connect() as db:
            requested = self._find_row(db, run_id, "model.requested", scope)
            model = False
            if requested is not None:
                event = decode_ledger_event(requested[0])
                if isinstance(event, CommittedEvent) and event.execution_id is not None:
                    scope = str(event.execution_id)
                    model = True
            fact = (
                self._latest_containment(db, run_id, scope)
                if model
                else self._quarantine_at(db, run_id, scope)
            )
        return f"release:{scope}:{fact.event_id if fact else 'unverified'}"

    def model_outcome_held(self, run_id: UUID, operation_id: UUID) -> bool:
        with self._connect() as db:
            row = self._find_row(db, run_id, "model.requested", str(operation_id))
            requested = decode_ledger_event(row[0]) if row else None
            if (
                not isinstance(requested, CommittedEvent)
                or requested.execution_id is None
            ):
                return False
            latest = self._latest_containment(db, run_id, str(requested.execution_id))
            return (
                latest is not None
                and latest.data.get("reason") == MODEL_OUTCOME_UNVERIFIED
            )

    def _release_model_quarantine(
        self, run_id: UUID, operation_id: UUID, decision_id: UUID
    ) -> bool:
        """A human may release only the current held local dispatch with confirmed stop evidence."""
        key = f"model-release:{decision_id}"
        with self._connect(write=True) as db:
            state = self._projection(db, run_id, for_write=True)
            operation = state.operations.get(str(operation_id))
            requested = self._find_row(db, run_id, "model.requested", str(operation_id))
            request = decode_ledger_event(requested[0]) if requested else None
            if (
                state.run is None
                or state.run.status in TERMINAL
                or operation is None
                or operation.kind != "model"
                or operation.status != ToolStatus.RUNNING
                or not isinstance(request, CommittedEvent)
                or request.execution_id is None
            ):
                return False
            scope = str(request.execution_id)
            latest = self._latest_containment(db, run_id, scope)
            if (
                latest is not None
                and latest.data.get("reason") == MODEL_OUTCOME_UNVERIFIED
            ):
                return False
            if latest is not None and latest.type == "control.released":
                if latest.operation_id != operation_id:
                    return False
                if latest.key == key:
                    return True
            decision = state.decisions.get(str(decision_id))
            binding = state.bindings.get(str(decision_id))
            spent = self._find_row(db, run_id, "human.consumed", str(decision_id))
            consumed = decode_ledger_event(spent[0]) if spent else None
            if (
                latest is None
                or decision is None
                or decision.spec_id != state.run.root_spec_id
                or decision.decision_type != DecisionType.QUARANTINE_RELEASE
                or decision.selected_action != Action.RELEASE_QUARANTINE
                or binding is None
                or not binding.consumed
                or self.decision_expired(decision, binding, self.clock())
                or self._revoked(db, run_id, decision_id)
                or binding.action != f"release:{scope}:{latest.event_id}"
                or not isinstance(consumed, CommittedEvent)
                or consumed.sequence_number <= latest.sequence
                or str(request.execution_id) in state.results
            ):
                return False
            if latest.type == "control.released":
                return True  # A fresh decision may finish the lift after a reboot.
            reservation = next(
                (
                    fact
                    for fact in reversed(self._model_facts(db, run_id))
                    if fact.type == "model.reserved"
                    and fact.data["execution_id"] == scope
                ),
                None,
            )
            if (
                reservation is None
                or reservation.operation_id != operation_id
                or reservation.sequence >= latest.sequence
            ):
                return False
            stop = self._find_row(
                db, run_id, "model.termination_observed", reservation.key
            )
            charge = self._find_row(db, run_id, "model.settled", reservation.key)
            observed = decode_ledger_event(stop[0]) if stop else None
            settled = decode_ledger_event(charge[0]) if charge else None
            if (
                not isinstance(observed, CommittedEvent)
                or not isinstance(observed.payload, ModelTerminationObserved)
                or observed.causation_id != reservation.event_id
                or not observed.payload.confirmed_gone
                or not isinstance(settled, CommittedEvent)
                or not isinstance(settled.payload, ModelStepSettled)
                or settled.payload.settlement.outcome != DispatchOutcome.ABANDONED
            ):
                return False
            payload = ControlReleased(scope=scope, decision=decision_id)
            self._append(
                db,
                run_id,
                "control.released",
                key,
                payload.model_dump(mode="json"),
                spec_id=request.spec_id,
                operation_id=operation_id,
                causation_id=consumed.event_id,
                typed_payload=payload,
            )
            return True

    def _recover_tool_quarantine(
        self, run_id: UUID, operation: OperationRecord
    ) -> bool:
        """An interrupted stop is durable authority to contain its logical operation."""
        scope = str(operation.operation_id)
        with self._connect(write=True) as db:
            state = self._projection(db, run_id, for_write=True)
            if (
                state.operations.get(scope) != operation
                or self._quarantine_at(db, run_id, scope) is not None
            ):
                return False
            requests: dict[str, LedgerEvent] = {}
            for fact in self._control_history(db, run_id, 0, native_only=True):
                name = fact.data["scope"]
                if name not in {scope, f"{scope}:{operation.attempts}"}:
                    continue
                if fact.type == "control.released" and name == scope:
                    requests.clear()
                elif (
                    fact.type == "control.requested"
                    and fact.data["action"] == ControlAction.INTERRUPT
                ):
                    requests[fact.key] = fact
                elif (
                    fact.type == "control.terminated"
                    and fact.data["outcome"] != "unconfirmed"
                ):
                    requests.pop(fact.key, None)
            if not requests:
                return False
            # A process exit during a stop establishes containment, independent of
            # whether the adapter will later prove the effect.
            source = next(reversed(requests.values()))
            payload = ControlQuarantined(scope=scope, reason="incomplete stop")
            self._append(
                db,
                run_id,
                "control.quarantined",
                f"recovered:{source.event_id}",
                payload.model_dump(mode="json"),
                spec_id=operation.spec_id,
                causation_id=source.event_id,
                typed_payload=payload,
            )
            return True

    def _record_watchdog(
        self,
        run_id: UUID,
        event_type: str,
        key: str,
        data: Mapping,
        *,
        spec_id: UUID | None,
        operation_id: UUID | None = None,
    ) -> LedgerEvent:
        payload = WATCHDOG_TYPES[event_type].model_validate(redact(plain(data)))
        with self._connect(write=True) as db:
            return self._append(
                db,
                run_id,
                event_type,
                key,
                payload.model_dump(mode="json", exclude_none=True),
                spec_id=spec_id,
                operation_id=operation_id,
                typed_payload=payload,
            )

    def _timer(self, run_id: UUID, owner_id: UUID) -> LedgerEvent | None:
        with self._connect() as db:
            return self._timer_head(db, run_id, owner_id)

    def _timer_anchor(
        self, run_id: UUID, event_type: str, owner_id: UUID
    ) -> LedgerEvent | None:
        """Native start facts can anchor an upgraded in-flight timer."""
        with self._connect() as db:
            row = db.execute(
                "SELECT event FROM event_log WHERE run_id=? AND "
                "json_extract(event, '$.event_type')=? AND "
                "(json_extract(event, '$.key')=? OR json_extract(event, '$.operation_id')=?) "
                "ORDER BY sequence LIMIT 1",
                (str(run_id), event_type, str(owner_id), str(owner_id)),
            ).fetchone()
        return projection_event(decode_ledger_event(row[0])) if row else None

    def _timer_hold(
        self,
        run_id: UUID,
        spec_id: UUID,
        owner_id: UUID,
        scopes: set[str],
        observed: datetime,
        now: datetime,
    ) -> tuple[float, float, bool] | None:
        """Human holds exclude active and idle time, and retry waits exclude idle time."""
        with self._connect() as db:
            specs = self._projection(db, run_id).specs
            ancestors = {run_id, spec_id}
            spec = specs.get(str(spec_id))
            while spec is not None and spec.parent_spec_id is not None:
                ancestors.add(spec.parent_spec_id)
                spec = specs.get(str(spec.parent_spec_id))
            rows = db.execute(
                "SELECT event FROM event_log WHERE run_id=? AND "
                "json_extract(event, '$.event_type') IN "
                "('run.transitioned', 'spec.transitioned', 'control.quarantined', "
                "'control.released', 'retry.scheduled') ORDER BY sequence",
                (str(run_id),),
            ).fetchall()
        held: set[str] = set()
        holds: list[tuple[datetime, datetime]] = []
        waits: dict[str, tuple[datetime, datetime]] = {}
        last = None
        for row in rows:
            event = decode_ledger_event(row[0])
            assert isinstance(event, CommittedEvent)
            payload = event.payload
            if isinstance(payload, FlowTransition):
                move = payload.transition
                if (
                    move.entity_id not in ancestors
                    or move.previous_status == move.next_status
                ):
                    continue
                scope = f"status:{move.entity}:{move.entity_id}"
                opening = move.next_status in {Status.WAITING, Status.PAUSED}
            elif isinstance(payload, ControlQuarantined | ControlReleased):
                if payload.scope not in scopes:
                    continue
                scope = f"control:{payload.scope}"
                opening = isinstance(payload, ControlQuarantined)
            elif isinstance(payload, RetryPlanRecorded):
                if payload.timer_owner_id != owner_id:
                    continue
                assert payload.next_eligible_at is not None
                if event.timestamp > now:
                    return None
                waits[event.key] = (event.timestamp, payload.next_eligible_at)
                continue
            elif isinstance(payload, RetryWaitRecorded):
                base = event.key.removesuffix(":waited")
                if not payload.cancelled and base in waits:
                    start, end = waits[base]
                    if not start <= event.timestamp <= now:
                        return None
                    waits[base] = (start, min(end, event.timestamp))
                continue
            else:
                raise TypeError("Unexpected timer hold fact")
            at = event.timestamp
            if at > now or (last is not None and at < last):
                return None
            if held and at > observed and last is not None:
                holds.append((max(observed, last), at))
            if opening:
                held.add(scope)
            else:
                held.discard(scope)
            last = at
        if held and last is not None:
            holds.append((max(observed, last), now))
        excluded = sum((end - start).total_seconds() for start, end in holds)
        idle_excluded = 0.0
        last_end = observed
        for start, end in sorted([*holds, *waits.values()]):
            start, end = max(last_end, start), min(now, end)
            if end > start:
                idle_excluded += (end - start).total_seconds()
                last_end = end
        return excluded, idle_excluded, bool(held)

    @staticmethod
    def _timer_head(db: sqlite3.Connection, run_id: UUID, owner_id: UUID):
        row = db.execute(
            "SELECT event FROM event_log WHERE run_id=? AND "
            "json_extract(event, '$.event_type') IN "
            "('execution.timer_started', 'execution.timer_observed') AND "
            "json_extract(event, '$.payload.owner_id')=? "
            "ORDER BY sequence DESC LIMIT 1",
            (str(run_id), str(owner_id)),
        ).fetchone()
        return projection_event(decode_ledger_event(row[0])) if row else None

    def _record_timer(
        self,
        run_id: UUID,
        payload: TimerRecorded,
        *,
        spec_id: UUID,
        operation_id: UUID | None = None,
        previous: UUID | None = None,
        tool: ToolDefinition | None = None,
    ) -> LedgerEvent:
        with self._connect(write=True) as db:
            if previous is None:
                self._verify_timer_limits(db, run_id, payload, operation_id, tool)
            return self._append(
                db,
                run_id,
                (
                    "execution.timer_started"
                    if previous is None
                    else "execution.timer_observed"
                ),
                (
                    str(payload.owner_id)
                    if previous is None
                    else f"{payload.owner_id}:{previous}"
                ),
                payload.model_dump(mode="json"),
                spec_id=spec_id,
                operation_id=operation_id,
                typed_payload=payload,
            )

    def _verify_timer_limits(
        self,
        db: sqlite3.Connection,
        run_id: UUID,
        timer: TimerRecorded,
        operation_id: UUID | None,
        tool: ToolDefinition | None,
    ) -> None:
        left = timer.state.active_seconds
        if (
            timer.hard_deadline
            != timer.observed_at
            + timedelta(seconds=timer.timeout.absolute_seconds - left)
            or timer.soft_deadline > timer.hard_deadline
        ):
            raise ValueError("Timer deadlines must match the accounted time and limits")
        row = self._find_row(db, run_id, "config.pinned", "config")
        pin = decode_ledger_event(row[0]) if row else None
        if not isinstance(pin, CommittedEvent):
            return
        assert isinstance(pin.payload, ConfigurationPinned)
        policy = pin.payload.config
        state = self._projection(db, run_id)
        if operation_id is None:
            execution = state.executions[str(timer.owner_id)]
            limits = policy.limits(execution.agent_role)
            timeout = Timeout(
                inactivity_seconds=limits.inactivity_timeout_seconds,
                absolute_seconds=limits.absolute_timeout_seconds,
            )
        elif timer.dispatch_ordinal is not None:
            row = self._find_row(db, run_id, "model.requested", str(operation_id))
            if row is None:
                raise ValueError("Model timer requires its recorded operation")
            start = projection_event(decode_ledger_event(row[0]))
            parent = self._timer_head(db, run_id, UUID(str(start.data["execution_id"])))
            if parent is None:
                raise ValueError("Model timer requires its invocation timer")
            invocation = TimerRecorded.model_validate(parent.data)
            timeout = model_dispatch_timeout(
                policy.tools.timeouts.model_inference,
                invocation.timeout.absolute_seconds - invocation.state.active_seconds,
            )
        else:
            operation = state.operations[str(operation_id)]
            if (
                tool is None
                or operation.name != tool.name
                or pin.payload.tools.get(tool.name) != (tool.version, tool.digest)
            ):
                raise ValueError("Timer requires its pinned tool definition")
            timeout = getattr(policy.tools.timeouts, tool.timeout_class)
        if (
            timer.timeout != timeout
            or timer.soft_deadline
            != timer.observed_at
            + timedelta(
                seconds=soft_threshold(
                    timeout, policy.notifications.absolute_warning_ratio
                )
                - left
            )
        ):
            raise ValueError("Timer limits disagree with its pinned configuration")

    def _record_error(
        self,
        run_id: UUID,
        key: str,
        data: Mapping,
        *,
        spec_id: UUID,
        finish_attempt: bool = False,
    ) -> LedgerEvent:
        payload = ErrorDetected.model_validate(redact(plain(data)))
        with self._connect(write=True) as db:
            if finish_attempt:
                self._append(
                    db,
                    run_id,
                    "attempt.finished",
                    key,
                    {
                        "attempt_id": key,
                        "status": Status.FAILED,
                        "failure_stage": "technical",
                    },
                    spec_id=spec_id,
                )
            return self._append(
                db,
                run_id,
                "error.detected",
                key,
                payload.model_dump(mode="json", exclude_none=True),
                spec_id=spec_id,
                typed_payload=payload,
            )

    def _record_invocation_fact(
        self, run_id: UUID, event_type: str, key: str, data: Mapping, *, spec_id: UUID
    ) -> LedgerEvent:
        with self._connect(write=True) as db:
            return self._append(db, run_id, event_type, key, data, spec_id=spec_id)

    def _record_tool_access_denial(
        self, run_id: UUID, key: str, data: Mapping, *, operation_id: UUID
    ) -> LedgerEvent:
        payload = ToolAccessDenied.model_validate(redact(plain(data)))
        with self._connect(write=True) as db:
            operation = self._projection(db, run_id).operations.get(str(operation_id))
            row = self._find_row(db, run_id, "tool.requested", str(operation_id))
            if operation is None or row is None:
                raise ValueError("Tool refusal requires a recorded operation")
            return self._append(
                db,
                run_id,
                "tool.access_denied",
                key,
                payload.model_dump(mode="json"),
                spec_id=operation.spec_id,
                operation_id=operation_id,
                causation_id=decode_ledger_event(row[0]).event_id,
                typed_payload=payload,
            )

    def _record_execution_progress(
        self,
        run_id: UUID,
        key: str,
        data: Mapping,
        *,
        spec_id: UUID,
    ) -> LedgerEvent:
        with self._connect(write=True) as db:
            return self._append(
                db, run_id, "execution.progress", key, data, spec_id=spec_id
            )

    def _record_reconciliation(
        self,
        run_id: UUID,
        *,
        report: ReconciliationReport | None = None,
        reason: str | None = None,
    ) -> LedgerEvent:
        with self._connect(write=True) as db:
            state = self._projection(db, run_id)
            if report is not None:
                if state != self._replay(db, run_id):
                    raise IntegrityFailure(
                        "Reconciliation no longer matches the verified run"
                    )
                payload = ReconciliationCompleted(report=report)
                tag, key = "reconciliation.completed", str(state.cursor)
            else:
                payload = ReconciliationBlockedFact.model_validate({"reason": reason})
                tag, key = "reconciliation.blocked", payload.reason
            return self._append(
                db,
                run_id,
                tag,
                key,
                payload.model_dump(mode="json"),
                typed_payload=payload,
            )

    def _accept_intake(self, intake: SpecIntake, pin: Mapping) -> None:
        """Open an admitted run and pin its configuration in one transaction."""
        payload = ConfigurationPinned.model_validate(pin)
        if payload.version != intake.config_ref:
            raise ValueError("Policy pin does not match accepted intake")
        identity = intake.identity
        with self._connect(write=True) as db:
            self._append(
                db,
                identity.run_id,
                "run.created",
                "run",
                {"project_id": identity.project_id, "intake": intake},
                runtime_intake=True,
            )
            self._append(
                db,
                identity.run_id,
                "config.pinned",
                "config",
                pin,
                typed_payload=payload,
            )

    def _prepare_graph_checkpoint(
        self,
        run_id: UUID,
        cursor: int,
        checkpoint_id: str,
        parent: str | None,
        snapshot: dict,
        required_refs: tuple[str, ...],
        *,
        adopted: bool = False,
    ) -> GraphCheckpointPrepared:
        with self._connect(write=True) as db:
            state = self._projection(db, run_id)
            assert state.run is not None
            row = db.execute(
                "SELECT event FROM event_log WHERE run_id=? AND sequence=?",
                (str(run_id), cursor),
            ).fetchone()
            if row is None:
                raise IntegrityFailure("Checkpoint represents a missing ledger prefix")
            prefix = decode_ledger_event(row[0])
            root = state.run.root_spec_id
            classified = db.execute(
                "SELECT 1 FROM event_log WHERE run_id=? AND sequence<=? "
                "AND COALESCE(json_extract(event, '$.event_type'), "
                "json_extract(event, '$.type')) IN ('intake.classified', 'spec.initialized') "
                "AND COALESCE(json_extract(event, '$.spec_id'), "
                "json_extract(event, '$.data.spec.spec_id'))=?",
                (str(run_id), cursor, str(root)),
            ).fetchone()
            for ref in required_refs:
                self._read_evidence(db, ref)
            payload = GraphCheckpointPrepared(
                boundary_id=derive(run_id, "graph_checkpoint", checkpoint_id),
                thread_id=run_id,
                namespace="",
                phase="classified" if classified else "preclassification",
                cursor=cursor,
                head_hash=prefix.hash,
                channel_digest=sha256(
                    canonical(snapshot["checkpoint"]["channel_values"]).encode()
                ).hexdigest(),
                snapshot_ref=evidence_ref(snapshot),
                parent_checkpoint_id=parent,
                required_refs=required_refs,
                adopted=adopted,
            )
            self._append(
                db,
                run_id,
                "graph.checkpoint_prepared",
                str(payload.boundary_id),
                payload.model_dump(mode="json"),
                spec_id=root if classified else None,
                causation_id=prefix.event_id,
                evidence=(snapshot,),
                typed_payload=payload,
            )
        return payload

    def _link_graph_checkpoint(
        self, run_id: UUID, payload: GraphCheckpointLinked
    ) -> None:
        key = str(payload.boundary_id)
        with self._connect(write=True) as db:
            row = self._find_row(db, run_id, "graph.checkpoint_prepared", key)
            if row is None:
                raise IntegrityFailure("Checkpoint has no committed prepare")
            prepared = decode_ledger_event(row[0])
            self._append(
                db,
                run_id,
                "graph.checkpoint_linked",
                key,
                payload.model_dump(mode="json"),
                spec_id=prepared.spec_id,
                causation_id=prepared.event_id,
                typed_payload=payload,
            )

    def _last_graph_checkpoint(self, run_id: UUID) -> GraphCheckpointLinked | None:
        with self._connect() as db:
            row = db.execute(
                "SELECT event FROM event_log WHERE run_id=? AND "
                "json_extract(event, '$.event_type')='graph.checkpoint_linked' "
                "ORDER BY sequence DESC LIMIT 1",
                (str(run_id),),
            ).fetchone()
        if row is None:
            return None
        event = decode_ledger_event(row[0])
        assert isinstance(event, CommittedEvent)
        assert isinstance(event.payload, GraphCheckpointLinked)
        return event.payload

    def _record_classification(
        self,
        run_id: UUID,
        execution_id: UUID,
        payload: SpecClassified | ClassificationFailed,
    ) -> None:
        with self._connect(write=True) as db:
            state = self._projection(db, run_id)
            result = state.results.get(str(execution_id))
            row = self._find_row(db, run_id, "agent.completed", str(execution_id))
            spec_id = (
                payload.spec.spec_id if isinstance(payload, SpecClassified) else None
            )
            if (
                state.run is None
                or (spec_id is not None and state.run.root_spec_id != spec_id)
                or result is None
                or result.role != Role.ORCHESTRATOR
                or result.identity.spec_id != state.run.root_spec_id
                or result.output != payload.assessment
                or row is None
            ):
                raise ValueError(
                    "Classification requires the accepted assessment for this intake"
                )
            producer = projection_event(decode_ledger_event(row[0]))
            ref = evidence_ref(result)
            if ref not in producer.evidence_refs:
                raise ValueError("Classification requires attached assessment evidence")
            self._read_evidence(db, ref)
            self._append(
                db,
                run_id,
                (
                    "intake.classified"
                    if spec_id is not None
                    else "intake.classification_failed"
                ),
                str(spec_id) if spec_id is not None else "assessment",
                (
                    payload.model_dump(mode="json")
                    if isinstance(payload, SpecClassified)
                    else {"reason": payload.error.message}
                ),
                spec_id=spec_id,
                typed_payload=payload,
                causation_id=producer.event_id,
                reused_evidence=(
                    EvidenceLink(
                        kind="agent_result",
                        ref=ref,
                        producer_event_id=producer.event_id,
                    ),
                ),
            )

    def _record_plan(
        self, run_id: UUID, execution_id: UUID, plan: NormalizedPlan
    ) -> LedgerEvent:
        with self._connect(write=True) as db:
            state = self._projection(db, run_id)
            result = state.results.get(str(execution_id))
            row = self._find_row(db, run_id, "agent.completed", str(execution_id))
            if (
                result is None
                or result.identity.spec_id != plan.spec_id
                or result.role != Role.PLANNER
                or not isinstance(result.output, PlannerOutput)
                or row is None
                or state.intake is None
            ):
                raise ValueError("Plan requires the completed planner execution")
            spec = state.spec(plan.spec_id)
            intake = state.intake
            if plan != normalize_plan(
                result.output,
                spec_id=spec.spec_id,
                complexity=spec.complexity,
                requirement_keys=(
                    tuple(item.key for item in intake.requirements)
                    if isinstance(intake, SpecIntake)
                    else ()
                ),
                criterion_keys=(
                    tuple(item.key for item in intake.acceptance_criteria)
                    if isinstance(intake, SpecIntake)
                    else ()
                ),
            ):
                raise ValueError("Plan does not match the validated proposal")
            producer = projection_event(decode_ledger_event(row[0]))
            ref = evidence_ref(result)
            if ref not in producer.evidence_refs:
                raise ValueError("Plan requires attached planner evidence")
            self._read_evidence(db, ref)
            payload = PlanAccepted(plan=plan)
            return self._append(
                db,
                run_id,
                "plan.accepted",
                str(execution_id),
                payload.model_dump(mode="json"),
                spec_id=plan.spec_id,
                causation_id=producer.event_id,
                typed_payload=payload,
                reused_evidence=(
                    EvidenceLink(
                        kind="agent_result",
                        ref=ref,
                        producer_event_id=producer.event_id,
                    ),
                ),
            )

    def _revoked(self, db: sqlite3.Connection, run_id: UUID, decision_id) -> bool:
        """The recorded fact, not `expires_at`: an earlier clock cannot undo it."""
        key = str(decision_id)
        return self._find_row(db, run_id, "human.invalidated", key) is not None

    def _require_unrevoked(
        self,
        db: sqlite3.Connection,
        state: RunProjection,
        run_id: UUID,
        event_type: str,
        data: dict,
    ) -> None:
        """No new fact spends a revoked decision. Admission only: replay is unchanged."""
        match event_type:
            case "human.decided":
                used = [data["decision"]["decision_id"]]
            case "human.consumed":
                used = [data["decision_id"]]
            case "retry.granted":
                used = [data["grant"]["decision_id"]]
            case "retry.reserved":
                used = [
                    state.grants[str(item["grant_id"])].decision_id or item["grant_id"]
                    for item in data["reservation"]["charges"]
                    if item.get("grant_id")
                ]
            case "control.released":
                used = [data["decision"]]
            case "run.transitioned" | "spec.transitioned":
                if data.get("stage") == Stage.HUMAN_APPROVAL:
                    return  # going back to ask again retires an approval, not spends it
                used = [data.get("authorization_ref"), data.get("lift_ref")]
            case _:
                return
        if any(ref and self._revoked(db, run_id, ref) for ref in used):
            if event_type == "retry.reserved":
                raise StaleCounter("The retry grant was revoked")
            raise TransitionRejected("The authorization expired or was revoked")

    def _append(
        self,
        db: sqlite3.Connection,
        run_id: UUID,
        event_type: str,
        key: str,
        data: Mapping | None = None,
        *,
        spec_id: UUID | None = None,
        operation_id: UUID | None = None,
        causation_id: UUID | None = None,
        evidence: tuple = (),
        adapter_result: bool = False,
        runtime_intake: bool = False,
        typed_payload: Record | None = None,
        reused_evidence: tuple[EvidenceLink, ...] = (),
        delivery_operations: tuple[UUID, ...] = (),
        validated_cursor: int | None = None,
    ) -> LedgerEvent:
        event_id = derive(
            run_id, "intake.accepted" if runtime_intake else event_type, key
        )
        raw_data = plain(data or {})
        current_data = cast(dict[str, JsonValue], redact(raw_data))
        data = current_data
        is_transition = (
            event_type in {"run.transitioned", "spec.transitioned"} and "cause" in data
        )
        transition_defaults: dict[str, JsonValue] = {}
        if is_transition:
            if operation_id is not None or evidence:
                raise TransitionRejected(
                    "Transition scope and proof come from committed history"
                )
            if causation_id is not None:
                raise LedgerConflict("Transition cause comes from committed history")
            transition_defaults = {
                "status": None,
                "authorization_ref": None,
                "evidence_refs": [],
            }
            transition_defaults[
                "stage" if event_type == "spec.transitioned" else "reason"
            ] = None
            if data.keys() - transition_defaults.keys() - {"cause", "lift_ref"}:
                raise TransitionRejected("Unsupported transition payload fields")
            data = transition_defaults | data
        if event_type == "human.consumed":
            consumed = HumanConsumed.model_validate(
                {
                    name: value
                    for name, value in data.items()
                    if name != "enforce_expiry"
                }
            )
            if key != str(consumed.decision_id):
                raise ValueError("Consumption key must match the decision")
            data = {**consumed.model_dump(mode="json"), "enforce_expiry": True}
        is_decision = event_type in {
            "human.decided",
            "human.consumed",
            "human.rejected",
            "human.invalidated",
        }
        is_invocation = (
            event_type == "agent.started" and "binding" in data and bool(evidence)
        ) or (event_type in {"agent.completed", "agent.failed"} and bool(evidence))
        audit_schema = (
            None
            if isinstance(typed_payload, OperationProgress)
            else INVOCATION_AUDIT_TYPES.get(event_type)
        )
        model_schema = MODEL_STEP_TYPES.get(event_type)
        model_step = (
            model_schema.model_validate({**data, "invocation_spec_id": spec_id})
            if model_schema
            else None
        )
        if model_step is not None and causation_id is not None:
            raise ValueError("Model causation comes from the recorded invocation")
        if audit_schema is not None and (
            operation_id is not None
            or causation_id is not None
            or (evidence and audit_schema is not ContextCompacted)
        ):
            raise ValueError(
                "An invocation audit takes scope and cause from its source"
            )
        if is_decision and (
            operation_id is not None or causation_id is not None or evidence
        ):
            raise ValueError(
                "Decision scope and preceding cause are assigned by the ledger"
            )
        contents = tuple(canonical(redact(plain(value))) for value in evidence)
        refs = tuple(_content_ref(content) for content in contents)
        if event_type == "run.created" and any(
            item is not None for item in (spec_id, operation_id, causation_id)
        ):
            raise ValueError("Run creation has no specification, operation or cause")
        row = self._find_row(db, run_id, event_type, key)
        if row:
            stored = decode_ledger_event(row[0])
            existing = projection_event(stored)
            stored_payload = (
                stored.payload if isinstance(stored, CommittedEvent) else None
            )
            if isinstance(model_step, ModelStepRequested) and operation_id != derive(
                run_id, "model", model_step.execution_id, model_step.step
            ):
                raise ValueError("Model request does not match its invocation")
            is_delivery = isinstance(stored_payload, DeliveryUpdated)
            if is_delivery:
                ids = delivery_operations or (
                    (operation_id,) if operation_id is not None else ()
                )
                _, links = self._delivery_receipts(
                    db, self._projection(db, run_id), event=existing, ids=ids
                )
                if (
                    links != stored.evidence_refs
                    or causation_id is not None
                    or evidence
                ):
                    raise LedgerConflict(
                        "Delivery replay does not match the original proof"
                    )
                reused_evidence = links
            normalized_attempt = isinstance(
                stored_payload, AttemptStarted | AttemptFinished | ReadinessGranted
            )
            if not refs and isinstance(
                stored_payload, AttemptFinished | ReadinessGranted
            ):
                refs = existing.evidence_refs
            derived_cause = (
                is_decision
                or is_transition
                or is_invocation
                or audit_schema is not None
                or normalized_attempt
                or model_step is not None
                or isinstance(stored_payload, GrantChanged | ReservationRecorded)
                or (
                    stored_payload is not None
                    and (
                        event_type in DIAGNOSIS_TYPES
                        or event_type in INTEGRATION_TYPES
                        or event_type == "readiness.invalidated"
                    )
                )
                or isinstance(
                    typed_payload,
                    ToolRequested
                    | ToolLifecycle
                    | OperationProgress
                    | ReconciliationCompleted
                    | ReconciliationBlockedFact
                    | RetryPlanRecorded
                    | RetryWaitRecorded
                    | RetryDenied
                    | OperationRecoveryRecorded
                    | RoundRecoveryRecorded
                    | ErrorDetected
                    | WatchdogSignal
                    | WatchdogDecision
                    | TimerRecorded
                    | ControlFact,
                )
                or is_delivery
                or isinstance(
                    typed_payload, HumanRequested | ConfigurationPinned | Notification
                )
            )

            def comparison_data(candidate: dict[str, JsonValue]) -> str:
                if isinstance(typed_payload, ToolLifecycle):
                    candidate = typed_payload.model_dump(
                        mode="json", exclude_defaults=True
                    )
                elif isinstance(model_step, ModelStepRequested):
                    if isinstance(stored, LedgerEvent):
                        candidate = {
                            k: v for k, v in candidate.items() if k != "execution_id"
                        }
                    else:
                        candidate = ModelStepRequested.model_validate(
                            {**candidate, "invocation_spec_id": spec_id}
                        ).model_dump(mode="json", exclude_none=True)
                        del candidate["invocation_spec_id"]
                elif isinstance(
                    stored_payload, AttemptStarted | AttemptFinished | ReadinessGranted
                ):
                    candidate = (
                        type(stored_payload)
                        .model_validate(candidate)
                        .model_dump(mode="json", exclude_defaults=True)
                    )
                if (
                    isinstance(stored_payload, FlowTransition)
                    and candidate.get("status")
                    == stored_payload.transition.previous_status
                ):
                    candidate = {**candidate, "status": None}
                return canonical(candidate)

            def comparison_refs(candidate: tuple[str, ...]) -> tuple[str, ...]:
                ordered = (
                    tuple(sorted(candidate))
                    if audit_schema is ContextCompacted
                    else candidate
                )
                return ordered + tuple(link.ref for link in reused_evidence)

            stored_data = canonical(existing.data)
            current_comparison = comparison_data(data)

            def matches_historical_record() -> bool:
                historical_refs = (
                    tuple(evidence_ref(value, historical=True) for value in evidence)
                    if evidence
                    else refs
                )
                if existing.evidence_refs != comparison_refs(historical_refs):
                    return False
                historical = cast(
                    dict[str, JsonValue], redact(raw_data, historical=True)
                )
                if historical == current_data:
                    return stored_data == current_comparison
                try:
                    return stored_data == comparison_data(
                        transition_defaults | historical
                    )
                except ValidationError:
                    return False

            if (
                existing.spec_id,
                existing.operation_id,
                None if derived_cause else existing.causation_id,
            ) != (
                spec_id,
                operation_id,
                None if derived_cause else causation_id,
            ) or (
                (
                    existing.evidence_refs != comparison_refs(refs)
                    or stored_data != current_comparison
                )
                and not matches_historical_record()
            ):
                raise LedgerConflict(
                    f"{event_type} {key} already recorded with different content"
                )
            return existing
        state = self._projection(db, run_id, for_write=True)
        if event_type == "error.detected" and state.config_version is not None:
            if not isinstance(typed_payload, ErrorDetected):
                raise ValueError("Errors require a typed workflow fact")
            if state.run is None or (
                str(spec_id) not in state.specs and spec_id != state.run.root_spec_id
            ):
                raise ValueError("Error scope belongs to another run")
            source = self._find_row(db, run_id, "attempt.finished", key)
            if source is not None:
                attempt = projection_event(decode_ledger_event(source[0]))
                if attempt.spec_id != spec_id:
                    raise ValueError("Error scope does not match the finished attempt")
                causation_id = attempt.event_id
        if (
            event_type == "spec.initialized"
            and "child" in data
            and causation_id is not None
        ):
            child = ChildInitialized.model_validate(data)
            source = db.execute(
                "SELECT event FROM event_log WHERE run_id=? AND event_id=?",
                (str(run_id), str(causation_id)),
            ).fetchone()
            plan = decode_ledger_event(source[0]) if source is not None else None
            if (
                not isinstance(plan, CommittedEvent)
                or not isinstance(plan.payload, PlanAccepted)
                or plan.spec_id != child.child.parent_spec_id
                or child.child not in plan.payload.plan.children
                or plan.config_ref != state.config_version
            ):
                raise ValueError("Child initialization requires its accepted plan")
            typed_payload = child
        if (
            event_type == "config.pinned"
            and state.config_version is None
            and isinstance(state.intake, SpecIntake)
            and data.get("version") != state.intake.config_ref
        ):
            raise ValueError("Policy pin does not match accepted intake")
        if (
            state.run is None
            and db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='runs'"
            ).fetchone()
            and db.execute(
                "SELECT 1 FROM runs WHERE run_id=?", (str(run_id),)
            ).fetchone()
        ):
            raise LedgerConflict("Foundation and Core runs cannot share an identity")
        operation = state.operations.get(str(operation_id))
        if (
            (event_type in TOOL_STEP_TYPES or event_type == "tool.completed")
            and operation_id is not None
            and typed_payload is None
            and not adapter_result
        ):
            request = self._find_row(db, run_id, "tool.requested", str(operation_id))
            if (
                request is not None
                and isinstance(decode_ledger_event(request[0]), CommittedEvent)
            ) or (event_type == "tool.requested" and "binding" in data):
                raise ValueError("Only the tool engine can commit bound tool facts")
        if (
            event_type == "tool.completed"
            and operation is not None
            and operation.name in PROTECTED_RESULTS
            and not adapter_result
        ):
            raise ValueError(
                "Only a verified adapter can complete a delivery operation"
            )
        if event_type == "run.created":
            RunCreatedPayload.model_validate(data)
        head = db.execute(
            "SELECT event FROM event_log WHERE run_id=? ORDER BY sequence DESC LIMIT 1",
            (str(run_id),),
        ).fetchone()
        previous = projection_event(decode_ledger_event(head[0])) if head else None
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
            "evidence_refs": refs,
        }
        event = LedgerEvent.model_validate({**body, "hash": self._hash(body)})
        authorize(state, event, self._reboot_cutoff)
        transition_cause = (
            self._authorize_gate_transition(db, state, event) if is_transition else None
        )
        if event_type == "delivery.updated":
            if state.spec(spec_id).parent_spec_id is not None:
                raise ValueError("Child specifications are never delivered")
            effect = "merged_sha" in data or "deployed" in data
            if causation_id is not None or evidence:
                raise ValueError(
                    "Delivery cause and evidence come from verified receipts"
                )
            if effect != (operation_id is not None) or (effect and delivery_operations):
                raise ValueError("Delivery operation scope does not match the update")
            ids = delivery_operations if operation_id is None else (operation_id,)
            receipts, reused_evidence = self._delivery_receipts(
                db, state, event=event, ids=ids
            )
            self._authorize_delivery(state, event, receipts)
            typed_payload = DeliveryUpdated.model_validate({"change": data})
            causation_id = max(
                (item[3] for item in receipts), key=lambda fact: fact.sequence
            ).event_id
        if state.config_version is not None and event_type in {
            "retry.granted",
            "retry.grant_changed",
        }:
            grant = GrantChanged.model_validate(data)
            if (
                spec_id != grant.grant.spec_id
                or operation_id is not None
                or causation_id is not None
                or evidence
            ):
                raise ValueError("Grant scope is assigned from the recorded decision")
            source = self._find_row(
                db,
                run_id,
                (
                    "human.consumed"
                    if event_type == "retry.granted"
                    else "human.invalidated"
                ),
                str(grant.grant.decision_id),
            )
            if source is None:
                raise ValueError("Grant requires its consumed or revoked decision")
            typed_payload = grant
            causation_id = projection_event(decode_ledger_event(source[0])).event_id
        if state.config_version is not None and event_type == "retry.reserved":
            reservation = ReservationRecorded.model_validate(data)
            if reservation.reservation.complete:
                if (
                    spec_id is not None
                    or operation_id is not None
                    or causation_id is not None
                    or evidence
                ):
                    raise ValueError(
                        "A reservation takes its scope from its charged units"
                    )
                typed_payload = reservation
                family, _, tail = key.partition(":")
                source_key, _, _ = tail.partition(":")
                tags = {
                    "integration": ("diagnosis.concluded",),
                    "rework": ("readiness.invalidated", "attempt.finished"),
                    "revalidate": ("readiness.invalidated", "attempt.finished"),
                    "runtime": ("tool.requested", "model.requested"),
                    "correction": ("agent.started",),
                }.get(family, ())
                for tag in tags:
                    source = self._find_row(
                        db,
                        run_id,
                        tag,
                        key if tag == "readiness.invalidated" else source_key,
                    )
                    if source is not None:
                        causation_id = projection_event(
                            decode_ledger_event(source[0])
                        ).event_id
                        break
        if (
            event_type in {"attempt.started", "attempt.finished", "readiness.granted"}
            and state.config_version is not None
        ):
            attempt_id = str(data.get("attempt_id"))
            producer_type = (
                "attempt.finished"
                if event_type == "readiness.granted"
                else "attempt.started"
            )
            row = self._find_row(db, run_id, producer_type, attempt_id)
            producer = decode_ledger_event(row[0]) if row is not None else None
            if event_type == "attempt.started" and "request_ref" in data:
                if pending_decision(state, spec_id):
                    raise TransitionRejected("A pending decision holds this attempt")
                started = AttemptStarted.model_validate(data)
                if refs != (started.request_ref,):
                    raise ValueError(
                        "Attempt start requires its attached execution request"
                    )
                request = SpecExecutionRequest.model_validate_json(contents[0])
                if (
                    state.run is None
                    or (
                        request.identity.run_id,
                        request.identity.project_id,
                        request.identity.spec_id,
                        request.identity.attempt_id,
                    )
                    != (run_id, state.run.project_id, spec_id, started.attempt_id)
                    or request.config_ref != state.config_version
                    or (request.authorization_ref or "initial") != started.permit
                    or (request.authorization_ref is None)
                    != (started.trigger == Trigger.INITIAL)
                    or any(
                        attempt.permit == started.permit
                        for attempt in state.attempts_for(request.identity.spec_id)
                    )
                ):
                    raise ValueError(
                        "Attempt start does not match a fresh scoped execution request"
                    )
                typed_payload = started
                reused_evidence = (
                    EvidenceLink(
                        kind="attempt_input",
                        ref=started.request_ref,
                        producer_event_id=event_id,
                    ),
                )
                if started.trigger != Trigger.INITIAL:
                    reservation = self._find_row(
                        db, run_id, "retry.reserved", started.permit
                    )
                    if reservation is not None:
                        causation_id = projection_event(
                            decode_ledger_event(reservation[0])
                        ).event_id
            elif isinstance(producer, CommittedEvent):
                if (
                    producer.spec_id != spec_id
                    or str(producer.attempt_id) != attempt_id
                ):
                    raise ValueError(
                        "Attempt outcome does not match its recorded scope"
                    )
                typed_payload = (
                    AttemptFinished.model_validate(data)
                    if event_type == "attempt.finished"
                    else ReadinessGranted.model_validate(data)
                )
                if isinstance(typed_payload, ReadinessGranted) or (
                    isinstance(typed_payload, AttemptFinished)
                    and typed_payload.status == Status.COMPLETED
                ):
                    if validated_cursor != state.cursor or pending_decision(
                        state, spec_id
                    ):
                        raise TransitionRejected(
                            "The outcome requires current specification graph evidence"
                        )
                    result_refs = (
                        typed_payload.evidence_refs
                        if isinstance(typed_payload, AttemptFinished)
                        else state.attempts[attempt_id].evidence_refs
                        + (
                            (typed_payload.evidence_ref,)
                            if typed_payload.evidence_ref
                            else ()
                        )
                    )
                    reused_evidence = self._attempt_evidence_links(
                        db, event, result_refs
                    )
                causation_id = producer.event_id
        if isinstance(typed_payload, RoundRecoveryRecorded):
            reservation = self._find_row(
                db, run_id, "retry.reserved", typed_payload.round_key
            )
            if reservation is not None:
                causation_id = projection_event(
                    decode_ledger_event(reservation[0])
                ).event_id
            elif typed_payload.outcome != "pause":
                raise ValueError("Recovery requires its committed reservation")
        committed: CommittedEvent | None = None
        if runtime_intake:
            payload = IntakeAccepted.model_validate({"intake": data["intake"]})
            committed = CommittedEvent.seal(
                event_type="intake.accepted",
                sequence_number=event.sequence,
                timestamp=event.timestamp,
                run_id=run_id,
                project_id=payload.intake.identity.project_id,
                key=key,
                config_ref=payload.intake.config_ref,
                payload=payload,
            )
        elif (
            state.config_version is not None
            and spec_id is not None
            and isinstance(state.intake, SpecIntake)
            and (
                event_type in DIAGNOSIS_TYPES
                or event_type in INTEGRATION_TYPES
                or event_type == "readiness.invalidated"
            )
        ):
            if causation_id is not None or operation_id is not None or evidence:
                raise ValueError(
                    "Workflow facts take scope and proof from recorded history"
                )
            committed = self._seal_workflow_fact(db, state, event)
        elif isinstance(
            typed_payload, ToolRequested | ToolLifecycle | OperationProgress
        ):
            committed = self._seal_tool_fact(db, state, event, typed_payload)
        elif isinstance(typed_payload, OperationDispatchIntent | OperationSettled):
            assert operation is not None
            committed = self._seal_tool_effect(
                db, state, event, operation, typed_payload
            )
        elif model_step is not None:
            committed = self._seal_model_step(db, state, event, model_step, contents)
        elif audit_schema is not None:
            payload = audit_schema.model_validate(
                {**data, "invocation_spec_id": spec_id}
            )
            committed = self._seal_invocation_audit(db, state, event, payload)
        elif is_invocation:
            assert state.run is not None and previous is not None
            if event_type == "agent.started":
                payload = InvocationStarted.model_validate(data)
                binding = payload.binding
                identity = binding.identity
                attachment = json.loads(contents[0])
                invocation = AgentInput.model_validate(attachment["request"])
                if (
                    refs != (payload.input_ref,)
                    or invocation.identity != identity
                    or invocation.role != payload.role
                ):
                    raise ValueError("Invocation input does not match its binding")
                kind = "agent_input"
                cause_id = previous.event_id
            else:
                payload = InvocationFinished.model_validate(data)
                identity = payload.result.identity
                started = self._find_row(
                    db, run_id, "agent.started", str(identity.execution_id)
                )
                if started is None:
                    raise ValueError("Invocation result has no recorded start")
                start_event = projection_event(decode_ledger_event(started[0]))
                binding = InvocationBinding.model_validate(
                    start_event.data.get("binding")
                )
                if (
                    refs != (payload.result_ref,)
                    or evidence_ref(payload.result) != payload.result_ref
                    or identity != binding.identity
                    or payload.result.role != binding.role
                ):
                    raise ValueError(
                        "Invocation result does not match its recorded start"
                    )
                kind = "agent_result"
                cause_id = start_event.event_id
            if (
                identity.spec_id != spec_id
                or binding.config_ref != state.config_version
            ):
                raise ValueError("Invocation does not match the current spec or pin")
            committed = CommittedEvent.seal(
                event_type=event_type,
                sequence_number=event.sequence,
                timestamp=event.timestamp,
                project_id=state.run.project_id,
                run_id=run_id,
                key=key,
                config_ref=state.pinned_config_ref(),
                payload=payload,
                previous_hash=previous.hash,
                spec_id=spec_id if str(spec_id) in state.specs else None,
                task_id=identity.task_id,
                agent_id=identity.agent_id,
                execution_id=identity.execution_id,
                attempt_id=binding.attempt_id,
                causation_id=cause_id,
                evidence_refs=(
                    EvidenceLink(kind=kind, ref=refs[0], producer_event_id=event_id),
                ),
            )
        elif isinstance(typed_payload, ModelTerminationObserved):
            row = self._find_row(db, run_id, "model.reserved", event.key)
            assert row is not None
            reservation = decode_ledger_event(row[0])
            assert isinstance(reservation, CommittedEvent)
            committed = CommittedEvent.seal(
                event_type=event.type,
                sequence_number=event.sequence,
                timestamp=event.timestamp,
                project_id=reservation.project_id,
                run_id=run_id,
                key=event.key,
                config_ref=reservation.config_ref,
                payload=typed_payload,
                previous_hash=event.previous_hash,
                spec_id=reservation.spec_id,
                task_id=reservation.task_id,
                agent_id=reservation.agent_id,
                execution_id=reservation.execution_id,
                attempt_id=reservation.attempt_id,
                operation_id=reservation.operation_id,
                causation_id=reservation.event_id,
            )
        elif isinstance(
            typed_payload, RetryPlanRecorded | RetryWaitRecorded | RetryDenied
        ):
            assert operation is not None
            committed = self._seal_retry_step(
                db, event, state, operation, typed_payload
            )
        elif isinstance(typed_payload, WatchdogSignal | WatchdogDecision):
            committed = self._seal_watchdog(db, event, state, operation, typed_payload)
        elif isinstance(typed_payload, TimerRecorded):
            committed = self._seal_timer(db, event, state, operation, typed_payload)
        elif isinstance(typed_payload, OperationRecoveryRecorded):
            assert operation is not None
            committed = self._seal_operation_recovery(
                db, event, state, operation, typed_payload
            )
        elif typed_payload is not None:
            assert state.run is not None and previous is not None
            is_pin = isinstance(typed_payload, ConfigurationPinned)
            if isinstance(typed_payload, GraphCheckpointPrepared):
                if refs != (typed_payload.snapshot_ref,):
                    raise IntegrityFailure(
                        "Checkpoint snapshot differs from its committed reference"
                    )
                reused_evidence = (
                    EvidenceLink(
                        kind="graph_checkpoint",
                        ref=typed_payload.snapshot_ref,
                        producer_event_id=event_id,
                    ),
                )
            committed = CommittedEvent.seal(
                event_type=event_type,
                sequence_number=event.sequence,
                timestamp=event.timestamp,
                run_id=run_id,
                project_id=state.run.project_id,
                key=key,
                config_ref=(
                    typed_payload.version if is_pin else state.pinned_config_ref()
                ),
                payload=typed_payload,
                previous_hash=previous.hash,
                spec_id=spec_id,
                operation_id=(
                    operation_id
                    if isinstance(
                        typed_payload,
                        DeliveryUpdated
                        | RetryClassified
                        | ControlReleased
                        | ToolAccessDenied,
                    )
                    else None
                ),
                operation_attempt_id=(
                    operation.operation_attempt_id
                    if operation is not None
                    and isinstance(typed_payload, RetryClassified | ToolAccessDenied)
                    else None
                ),
                execution_id=(
                    typed_payload.execution_id
                    if isinstance(typed_payload, RetryClassified)
                    else (
                        UUID(typed_payload.scope)
                        if isinstance(typed_payload, ControlReleased)
                        and operation is not None
                        and operation.kind == "model"
                        else None
                    )
                ),
                attempt_id=(
                    typed_payload.attempt_id
                    if isinstance(
                        typed_payload,
                        AttemptStarted | AttemptFinished | ReadinessGranted,
                    )
                    else None
                ),
                decision_id=(
                    typed_payload.decision.decision_id
                    if isinstance(typed_payload, HumanRequested)
                    else (
                        typed_payload.decision
                        if isinstance(typed_payload, ControlReleased)
                        else (
                            typed_payload.decision_id
                            if isinstance(typed_payload, Notification)
                            else (
                                typed_payload.grant.decision_id
                                if isinstance(typed_payload, GrantChanged)
                                else None
                            )
                        )
                    )
                ),
                causation_id=causation_id or previous.event_id,
                evidence_refs=reused_evidence,
            )
        elif is_transition and state.config_version is not None:
            assert state.run is not None and previous is not None
            spec = state.spec(spec_id) if spec_id is not None else None
            current = spec or state.run
            stage = Stage(data["stage"]) if data.get("stage") is not None else None
            try:
                payload = FlowTransition.model_validate(
                    {
                        "transition": {
                            "entity": Entity.SPEC if spec is not None else Entity.RUN,
                            "entity_id": spec_id or run_id,
                            "previous_status": current.status,
                            "next_status": data["status"] or current.status,
                            "previous_stage": (
                                spec.current_stage
                                if spec is not None and stage is not None
                                else None
                            ),
                            "next_stage": stage,
                            "cause": data["cause"],
                            "authorization_ref": data["authorization_ref"],
                            "evidence_refs": data["evidence_refs"],
                        },
                        "reason": data.get("reason"),
                        "lift_ref": data.get("lift_ref"),
                    }
                )
                history = tuple(
                    projection_event(decode_ledger_event(raw))
                    for (raw,) in db.execute(
                        "SELECT event FROM event_log WHERE run_id=? AND "
                        "COALESCE(json_extract(event, '$.event_type'), json_extract(event, '$.type')) "
                        "IN ('run.transitioned', 'spec.transitioned', 'human.consumed', 'diagnosis.concluded') "
                        "ORDER BY sequence",
                        (str(run_id),),
                    )
                )
                lift_cause = authorize_lifecycle(
                    state,
                    event,
                    payload.transition,
                    payload.lift_ref,
                    history,
                    self._reboot_cutoff,
                )
            except ValueError as error:
                raise TransitionRejected(str(error)) from None
            committed = CommittedEvent.seal(
                event_type=event_type,
                sequence_number=event.sequence,
                timestamp=event.timestamp,
                run_id=run_id,
                project_id=state.run.project_id,
                key=key,
                config_ref=state.config_version,
                payload=payload,
                previous_hash=previous.hash,
                spec_id=spec_id,
                causation_id=transition_cause or lift_cause or previous.event_id,
            )
        elif is_decision:
            committed = self._seal_decision(db, state, event)
        elif adapter_result:
            payload = ToolCompleted.model_validate(data)
            if (
                state.run is None
                or operation is None
                or operation_id is None
                or operation.spec_id != spec_id
                or operation.operation_attempt_id != payload.operation_attempt_id
                or refs != (payload.result_ref,)
                or key != f"{operation_id}:{operation.revision}"
            ):
                raise ValueError(
                    "Verified tool result does not match the active attempt"
                )
            intent = self._latest_effect_fact(
                db, run_id, operation_id, "operation.dispatch_intent"
            )
            proof = self._latest_effect_fact(
                db, run_id, operation_id, "operation.settled"
            )
            cause = derive(run_id, "tool.requested", str(operation_id))
            if intent is not None:
                if (
                    proof is None
                    or not isinstance(proof.payload, OperationSettled)
                    or proof.payload.dispatch_event_id != intent.event_id
                    or proof.payload.result_ref != payload.result_ref
                    or proof.operation_attempt_id != payload.operation_attempt_id
                    or proof.config_ref != state.config_version
                    or proof.spec_id != spec_id
                ):
                    raise ValueError(
                        "Verified tool result requires its exact dispatch settlement"
                    )
                cause = proof.event_id
            committed = CommittedEvent.seal(
                event_type=event_type,
                sequence_number=event.sequence,
                timestamp=event.timestamp,
                project_id=state.run.project_id,
                run_id=run_id,
                key=key,
                config_ref=state.pinned_config_ref(),
                payload=payload,
                previous_hash=event.previous_hash,
                spec_id=spec_id,
                operation_id=operation_id,
                operation_attempt_id=payload.operation_attempt_id,
                causation_id=cause,
                evidence_refs=(
                    EvidenceLink(
                        kind="tool_result",
                        ref=payload.result_ref,
                        producer_event_id=event_id,
                    ),
                ),
            )
        if committed is not None:
            event = projection_event(committed)
        next_state = apply(state, event)
        self._require_unrevoked(db, state, run_id, event_type, data)
        if (
            committed is None
            and previous is not None
            and db.execute(
                "SELECT 1 FROM event_log WHERE run_id=? AND sequence=1 "
                "AND json_extract(event, '$.event_type')='intake.accepted'",
                (str(run_id),),
            ).fetchone()
        ):
            raise ValueError("A canonical run cannot append legacy execution facts")
        for ref, content in zip(refs, contents, strict=True):
            db.execute(
                "INSERT INTO evidence VALUES (?, ?) ON CONFLICT(ref) DO NOTHING",
                (ref, content),
            )
        self._insert_event(db, committed or event)
        self._store_projection(db, run_id, next_state)
        if isinstance(typed_payload, Notification):
            db.executemany(
                "INSERT INTO ledger_outbox (publication_id, destination) VALUES (?, ?)",
                (
                    (str(event_id), destination)
                    for destination in typed_payload.destinations
                ),
            )
        return event

    def _attempt_evidence_links(self, db, event, refs) -> tuple[EvidenceLink, ...]:
        links = []
        for ref in dict.fromkeys(refs):
            rows = db.execute(
                "SELECT event FROM event_log WHERE run_id=? AND "
                "json_extract(event, '$.event_type') IN ('agent.completed', 'tool.completed') "
                "AND json_extract(event, '$.payload.result_ref')=?",
                (str(event.run_id), ref),
            ).fetchall()
            if len(rows) != 1:
                raise TransitionRejected(
                    "Attempt evidence requires one committed result"
                )
            producer = decode_ledger_event(rows[0][0])
            assert isinstance(producer, CommittedEvent)
            if (
                producer.spec_id != event.spec_id
                or producer.config_ref != event.config_version
                or ref not in {link.ref for link in producer.evidence_refs}
            ):
                raise TransitionRejected(
                    "Attempt evidence does not match its committed scope"
                )
            self._read_evidence(db, ref)
            links.append(
                EvidenceLink(
                    kind=(
                        "agent_result"
                        if producer.event_type == "agent.completed"
                        else "tool_result"
                    ),
                    ref=ref,
                    producer_event_id=producer.event_id,
                )
            )
        return tuple(
            sorted(
                links, key=lambda link: (link.kind, link.ref, link.producer_event_id)
            )
        )

    @staticmethod
    def _insert_event(
        db: sqlite3.Connection, event: CommittedEvent | LedgerEvent
    ) -> None:
        if isinstance(event, LedgerEvent):
            raise ValueError(  # noqa: TRY004
                "Live writes require a canonical committed event"
            )
        db.execute(
            "INSERT INTO event_log VALUES (?, ?, ?, ?)",
            (
                str(event.run_id),
                event.sequence_number,
                str(event.event_id),
                event.to_bytes().decode(),
            ),
        )

    def _seal_timer(
        self,
        db: sqlite3.Connection,
        event: LedgerEvent,
        state: RunProjection,
        operation: OperationRecord | None,
        payload: TimerRecorded,
    ) -> CommittedEvent:
        assert state.run is not None
        binding = None
        owner = payload.owner_id
        if event.operation_id is None:
            source = self._find_row(db, event.run_id, "agent.started", str(owner))
            execution = state.executions.get(str(owner))
            if (
                source is None
                or execution is None
                or execution.status != Status.RUNNING
            ):
                raise ValueError("Invocation timer requires a running invocation")
            start = projection_event(decode_ledger_event(source[0]))
            binding = InvocationBinding.model_validate(start.data["binding"])
        elif payload.dispatch_ordinal is not None:
            source = self._find_row(
                db, event.run_id, "model.requested", str(event.operation_id)
            )
            if (
                source is None
                or operation is None
                or operation.kind != "model"
                or operation.status != ToolStatus.RUNNING
                or owner
                != derive(operation.operation_id, "dispatch", payload.dispatch_ordinal)
            ):
                raise ValueError("Model timer requires its exact dispatch")
            start = projection_event(decode_ledger_event(source[0]))
            execution_id = str(start.data["execution_id"])
            invocation = self._find_row(db, event.run_id, "agent.started", execution_id)
            if (
                invocation is None
                or state.executions[execution_id].status != Status.RUNNING
            ):
                raise ValueError("Model timer requires a running invocation")
            binding = InvocationBinding.model_validate(
                projection_event(decode_ledger_event(invocation[0])).data["binding"]
            )
            if (
                payload.dispatch_ordinal > 1
                and self._find_row(
                    db,
                    event.run_id,
                    "retry.reserved",
                    f"runtime:{operation.operation_id}:{payload.dispatch_ordinal - 1}",
                )
                is None
            ):
                raise ValueError("Model retry timer requires its exact reservation")
        else:
            source = self._find_row(db, event.run_id, "tool.requested", str(owner))
            if (
                source is None
                or operation is None
                or operation.kind != "tool"
                or operation.operation_id != owner
            ):
                raise ValueError("Tool timer requires its recorded operation")
            start = projection_event(decode_ledger_event(source[0]))
        if (
            start.spec_id != event.spec_id
            or start.config_version != state.config_version
        ):
            raise ValueError("Timer owner does not match its specification or pin")
        prior = self._timer_head(db, event.run_id, owner)
        if prior is not None:
            saved = TimerRecorded.model_validate(prior.data)
            if (
                payload.timeout != saved.timeout
                or payload.dispatch_ordinal != saved.dispatch_ordinal
                or payload.soft_deadline != saved.soft_deadline
                or payload.hard_deadline != saved.hard_deadline
                or payload.observed_at < saved.observed_at
                or payload.state.active_seconds < saved.state.active_seconds
                or payload.state.progress_events < saved.state.progress_events
                or (
                    saved.state.soft_decision is not None
                    and payload.state.soft_decision != saved.state.soft_decision
                )
            ):
                raise ValueError(
                    "Timer sample cannot move its limits or accounting backwards"
                )
        return CommittedEvent.seal(
            event_type=event.type,
            sequence_number=event.sequence,
            timestamp=event.timestamp,
            project_id=state.run.project_id,
            run_id=event.run_id,
            key=event.key,
            config_ref=state.pinned_config_ref(),
            payload=payload,
            previous_hash=event.previous_hash,
            spec_id=(
                event.spec_id
                if binding and str(event.spec_id) in state.specs
                else start.spec_id if binding is None else None
            ),
            causation_id=(prior or start).event_id,
            agent_id=binding.identity.agent_id if binding else None,
            execution_id=binding.identity.execution_id if binding else None,
            task_id=binding.identity.task_id if binding else None,
            attempt_id=binding.attempt_id if binding else None,
            operation_id=event.operation_id,
            operation_attempt_id=(
                owner
                if payload.dispatch_ordinal is not None
                else operation.operation_attempt_id if operation else None
            ),
        )

    def _seal_watchdog(
        self,
        db: sqlite3.Connection,
        event: LedgerEvent,
        state: RunProjection,
        operation: OperationRecord | None,
        payload: WatchdogSignal | WatchdogDecision,
    ) -> CommittedEvent:
        assert state.run is not None
        owner, _, _ = event.key.partition(":")
        binding = None
        if event.operation_id is None:
            row = self._find_row(db, event.run_id, "agent.started", owner)
            if row is None:
                raise ValueError("Agent watchdog requires its recorded invocation")
            cause = projection_event(decode_ledger_event(row[0]))
            binding = InvocationBinding.model_validate(cause.data.get("binding"))
            identity = binding.identity
            if owner != str(identity.execution_id) or event.spec_id != identity.spec_id:
                raise ValueError("Watchdog scope does not match the invocation")
        else:
            if (
                operation is None
                or operation.kind != "tool"
                or operation.spec_id != event.spec_id
                or operation.name != payload.tool
                or operation.operation_attempt_id is None
            ):
                raise ValueError("Tool watchdog requires its recorded dispatch")
            row = self._find_tool_dispatch(db, event.run_id, operation)
            if row is None:
                raise ValueError("Tool watchdog requires its recorded dispatch")
            cause = projection_event(decode_ledger_event(row[0]))
        if cause.config_version != state.config_version:
            raise ValueError("Watchdog cause does not match its pinned configuration")
        return CommittedEvent.seal(
            event_type=event.type,
            sequence_number=event.sequence,
            timestamp=event.timestamp,
            project_id=state.run.project_id,
            run_id=event.run_id,
            key=event.key,
            config_ref=state.pinned_config_ref(),
            payload=payload,
            previous_hash=event.previous_hash,
            spec_id=event.spec_id,
            operation_id=event.operation_id,
            causation_id=cause.event_id,
            agent_id=binding.identity.agent_id if binding else None,
            execution_id=binding.identity.execution_id if binding else None,
            task_id=binding.identity.task_id if binding else None,
            attempt_id=binding.attempt_id if binding else None,
            operation_attempt_id=operation.operation_attempt_id if operation else None,
        )

    @staticmethod
    def _find_tool_dispatch(
        db: sqlite3.Connection, run_id: UUID, operation: OperationRecord
    ):
        return db.execute(
            "SELECT event FROM event_log WHERE run_id=? AND "
            "COALESCE(json_extract(event, '$.event_type'), "
            "json_extract(event, '$.type'))='tool.started' AND "
            "json_extract(event, '$.operation_id')=? AND "
            "COALESCE(json_extract(event, '$.operation_attempt_id'), "
            "json_extract(event, '$.data.operation_attempt_id'))=? "
            "ORDER BY sequence DESC LIMIT 1",
            (
                str(run_id),
                str(operation.operation_id),
                str(operation.operation_attempt_id),
            ),
        ).fetchone()

    def _legacy_dispatch(
        self,
        db: sqlite3.Connection,
        run_id: UUID,
        operation: OperationRecord,
        *,
        before: int | None = None,
    ) -> LedgerEvent | None:
        started = self._find_tool_dispatch(db, run_id, operation)
        if started is None:
            return None
        start = projection_event(decode_ledger_event(started[0]))
        redispatch = db.execute(
            "SELECT event FROM event_log WHERE run_id=? AND sequence>? AND "
            "sequence<COALESCE(?, sequence+1) AND "
            "COALESCE(json_extract(event, '$.event_type'), "
            "json_extract(event, '$.type'))='retry.recovery' AND "
            "json_extract(event, '$.key') GLOB ? ORDER BY sequence DESC LIMIT 1",
            (
                str(run_id),
                start.sequence,
                before,
                f"{operation.operation_id}:{operation.attempts}:redispatch:*",
            ),
        ).fetchone()
        return (
            projection_event(decode_ledger_event(redispatch[0]))
            if redispatch
            else start
        )

    def _legacy_dispatch_id(
        self, run_id: UUID, operation: OperationRecord
    ) -> UUID | None:
        with self._connect() as db:
            dispatch = self._legacy_dispatch(db, run_id, operation)
        return dispatch.event_id if dispatch is not None else None

    def _seal_operation_recovery(
        self,
        db: sqlite3.Connection,
        event: LedgerEvent,
        state: RunProjection,
        operation: OperationRecord,
        payload: OperationRecoveryRecorded,
    ) -> CommittedEvent:
        assert state.run is not None
        if (
            operation.kind != "tool"
            or (
                operation.status != ToolStatus.RUNNING
                and (
                    operation.status != ToolStatus.RECONCILING
                    or payload.outcome != "not_executed"
                )
            )
            or operation.attempts != payload.ordinal
            or operation.operation_attempt_id is None
        ):
            raise ValueError("Recovery requires the active dispatch")
        row = self._find_tool_dispatch(db, event.run_id, operation)
        if row is None:
            raise ValueError("Recovery requires its recorded dispatch")
        cause = (
            self._legacy_dispatch(db, event.run_id, operation)
            if payload.outcome == "not_executed"
            and self._latest_effect_fact(
                db, event.run_id, operation.operation_id, "operation.dispatch_intent"
            )
            is None
            else projection_event(decode_ledger_event(row[0]))
        )
        assert cause is not None
        return CommittedEvent.seal(
            event_type=event.type,
            sequence_number=event.sequence,
            timestamp=event.timestamp,
            project_id=state.run.project_id,
            run_id=event.run_id,
            key=event.key,
            config_ref=state.pinned_config_ref(),
            payload=payload,
            previous_hash=event.previous_hash,
            spec_id=event.spec_id,
            operation_id=operation.operation_id,
            operation_attempt_id=operation.operation_attempt_id,
            causation_id=cause.event_id,
        )

    def _seal_retry_step(
        self,
        db: sqlite3.Connection,
        event: LedgerEvent,
        state: RunProjection,
        operation: OperationRecord,
        payload: RetryPlanRecorded | RetryWaitRecorded | RetryDenied,
    ) -> CommittedEvent:
        assert state.run is not None
        base = f"{payload.operation_id}:{payload.ordinal}"
        if isinstance(payload, RetryPlanRecorded):
            if payload.decision.allowed:
                predecessor = ("retry.reserved", f"runtime:{base}")
            else:
                predecessor = (
                    f"{operation.kind}.requested",
                    str(operation.operation_id),
                )
        else:
            predecessor = ("retry.scheduled", base)
        row = self._find_row(db, event.run_id, *predecessor)
        if row is None:
            raise ValueError("Retry step requires its recorded predecessor")
        cause = projection_event(decode_ledger_event(row[0]))
        if cause.config_version != state.config_version or (
            operation.kind == "tool" and operation.attempts != payload.ordinal
        ):
            raise ValueError("Retry step does not match its pinned operation attempt")
        if isinstance(payload, RetryPlanRecorded) and payload.decision.allowed:
            reservation = ReservationRecorded.model_validate(cause.data).reservation
            if (
                reservation != state.reservations.get(f"runtime:{base}")
                or len(reservation.charges) != 1
                or reservation.charges[0].scope_id != payload.operation_id
                or reservation.charges[0].kind != BudgetKind.RUNTIME
            ):
                raise ValueError("Retry plan lacks its current scoped reservation")
            owner = operation.operation_id
            if operation.kind == "model":
                row = self._find_row(db, event.run_id, "model.requested", str(owner))
                request = decode_ledger_event(row[0]) if row else None
                owner = (
                    request.payload.execution_id
                    if isinstance(request, CommittedEvent)
                    and isinstance(request.payload, ModelStepRequested)
                    else None
                )
            if owner is not None:
                payload = payload.model_copy(
                    update={
                        "next_eligible_at": event.timestamp
                        + timedelta(seconds=payload.decision.selected_delay),
                        "timer_owner_id": owner,
                    }
                )
        if isinstance(payload, RetryWaitRecorded | RetryDenied):
            plan = RetryPlanRecorded.model_validate(cause.data)
            if (
                plan.operation_id != payload.operation_id
                or plan.ordinal != payload.ordinal
            ):
                raise ValueError("Retry outcome does not match its approved operation")
            if isinstance(payload, RetryWaitRecorded) and (
                not plan.decision.allowed
                or (
                    plan.decision.selected_delay != payload.requested
                    if plan.next_eligible_at is None
                    else event.timestamp < cause.timestamp
                    or payload.requested > plan.decision.selected_delay
                    or payload.requested + 0.0000005
                    < (plan.next_eligible_at - event.timestamp).total_seconds()
                )
                or payload.elapsed_seconds < plan.elapsed_seconds
            ):
                raise ValueError("Retry wait does not match its approved delay")
            if isinstance(payload, RetryDenied) and (
                plan.decision.allowed or plan.decision.reason != payload.reason
            ):
                raise ValueError("Retry denial does not match its recorded plan")
        return CommittedEvent.seal(
            event_type=event.type,
            sequence_number=event.sequence,
            timestamp=event.timestamp,
            project_id=state.run.project_id,
            run_id=event.run_id,
            key=event.key,
            config_ref=state.pinned_config_ref(),
            payload=payload,
            previous_hash=event.previous_hash,
            spec_id=event.spec_id,
            operation_id=operation.operation_id,
            operation_attempt_id=operation.operation_attempt_id,
            causation_id=cause.event_id,
        )

    def _seal_model_step(
        self,
        db: sqlite3.Connection,
        state: RunProjection,
        event: LedgerEvent,
        payload: ModelStep,
        contents: tuple[str, ...],
    ) -> CommittedEvent:
        def source(tag: str, key: str) -> LedgerEvent:
            row = self._find_row(db, event.run_id, tag, key)
            if row is None:
                raise ValueError(f"Model step requires a recorded {tag}")
            return projection_event(decode_ledger_event(row[0]))

        execution_key = str(payload.execution_id)
        start = source("agent.started", execution_key)
        binding = InvocationBinding.model_validate(start.data.get("binding"))
        identity = binding.identity
        execution = state.executions.get(execution_key)
        operation = state.operations.get(str(event.operation_id))
        requested = isinstance(payload, ModelStepRequested)
        settled = isinstance(payload, ModelStepSettled)
        # a reservation's key is longer than the operation it belongs to
        owner = (
            str(event.operation_id)
            if settled or isinstance(payload, ModelStepReserved)
            else event.key
        )
        if isinstance(payload, ModelStepRequested):
            cause = source("context.built", f"{execution_key}:{payload.step}")
            step, role = payload.step, payload.role
        else:
            asked = source("model.requested", owner)
            step, role = asked.data["step"], asked.data["role"]
            cause = source("model.reserved", event.key) if settled else asked
        if (
            state.run is None
            or execution is None
            or execution.status != Status.RUNNING
            or (
                identity.run_id,
                identity.project_id,
                identity.execution_id,
                identity.spec_id,
            )
            != (event.run_id, state.run.project_id, payload.execution_id, event.spec_id)
            or binding.config_ref != state.config_version
            or binding.role != role
            or cause.spec_id != event.spec_id
            or cause.config_version != binding.config_ref
            or event.operation_id
            != derive(event.run_id, "model", identity.execution_id, step)
            or (requested and operation is not None)
            or (
                not requested
                and (
                    operation is None
                    or operation.kind != "model"
                    or operation.status != ToolStatus.RUNNING
                    or self._find_row(db, event.run_id, "model.failed", owner)
                    is not None
                )
            )
        ):
            raise ValueError("Model step does not match the active pinned invocation")
        links = ()
        if isinstance(payload, ModelStepResponded):
            if event.evidence_refs != (payload.result_ref,) or (
                ModelResponse.model_validate_json(contents[0]).usage != payload.usage
            ):
                raise ValueError("Model response requires its exact attached result")
            links = (
                EvidenceLink(
                    kind="model_result",
                    ref=payload.result_ref,
                    producer_event_id=event.event_id,
                ),
            )
        elif contents:
            raise ValueError("Only a model response attaches result evidence")
        return CommittedEvent.seal(
            event_type=event.type,
            sequence_number=event.sequence,
            timestamp=event.timestamp,
            project_id=identity.project_id,
            run_id=event.run_id,
            key=event.key,
            config_ref=binding.config_ref,
            payload=payload,
            previous_hash=event.previous_hash,
            spec_id=identity.spec_id if str(identity.spec_id) in state.specs else None,
            task_id=identity.task_id,
            agent_id=identity.agent_id,
            execution_id=identity.execution_id,
            attempt_id=binding.attempt_id,
            operation_id=event.operation_id,
            causation_id=cause.event_id,
            evidence_refs=links,
        )

    def _seal_tool_fact(
        self,
        db: sqlite3.Connection,
        state: RunProjection,
        event: LedgerEvent,
        payload: ToolRequested | ToolLifecycle | OperationProgress,
    ) -> CommittedEvent:
        operation_id = event.operation_id
        operation = state.operations.get(str(operation_id))
        if state.run is None or operation_id is None or event.spec_id is None:
            raise ValueError("Tool facts require a running workflow scope")
        if isinstance(payload, ToolRequested):
            if operation is not None or event.evidence_refs != (payload.arguments_ref,):
                raise ValueError(
                    "Tool request requires fresh scope and attached arguments"
                )
            source = (
                self._find_row(
                    db, event.run_id, "agent.started", str(payload.binding.execution_id)
                )
                if payload.binding.execution_id is not None
                else None
            )
            if payload.approval_id is not None and payload.name in DELIVERY_EFFECTS:
                decision = state.decisions.get(str(payload.approval_id))
                binding = state.bindings.get(str(payload.approval_id))
                if (
                    decision is not None
                    and binding is not None
                    and binding.consumed
                    and decision.spec_id == event.spec_id
                    and decision.selected_action == Action.APPROVE
                    and decision.commit_sha == payload.binding.commit_sha
                    and decision.commit_sha == state.delivery.commit_sha
                ):
                    cause_tag, cause_key = (
                        ("human.consumed", str(payload.approval_id))
                        if payload.name == "merge_pull_request"
                        else ("delivery.updated", f"merged:{decision.commit_sha}")
                    )
                    delivery_source = self._find_row(
                        db, event.run_id, cause_tag, cause_key
                    )
                    if delivery_source is not None:
                        source = delivery_source
            if source is None:
                source = self._find_row(
                    db, event.run_id, "spec.initialized", str(event.spec_id)
                )
            if source is None:
                source = db.execute(
                    "SELECT event FROM event_log WHERE run_id=? AND sequence=1",
                    (str(event.run_id),),
                ).fetchone()
            attempt_id = None
            links = (
                EvidenceLink(
                    kind="tool_arguments",
                    ref=payload.arguments_ref,
                    producer_event_id=event.event_id,
                ),
            )
        else:
            if (
                operation is None
                or operation.kind != "tool"
                or operation.spec_id != event.spec_id
                or event.key
                != (
                    f"{operation_id}:{operation.attempts}:end"
                    if isinstance(payload, OperationProgress)
                    else f"{operation_id}:{operation.revision}"
                )
                or event.evidence_refs
            ):
                raise ValueError(
                    "Tool lifecycle requires the current operation revision"
                )
            attempt_id = (
                derive(operation_id, "attempt", operation.attempts + 1)
                if event.type == "tool.started"
                else operation.operation_attempt_id
            )
            if (
                isinstance(payload, ToolLifecycle)
                and payload.operation_attempt_id != attempt_id
            ):
                raise ValueError("Tool lifecycle does not match the operation attempt")
            if isinstance(payload, OperationProgress) and (
                operation.status != ToolStatus.RUNNING or attempt_id is None
            ):
                raise ValueError("Tool progress requires the running dispatch")
            if operation.revision == 0:
                source = self._find_row(
                    db, event.run_id, "tool.requested", str(operation_id)
                )
            else:
                source = db.execute(
                    "SELECT event FROM event_log WHERE run_id=? AND event_id IN ("
                    + ",".join(
                        "?" for tag in TOOL_STEP_TYPES if tag != "tool.requested"
                    )
                    + ")",
                    (
                        str(event.run_id),
                        *(
                            str(
                                derive(
                                    event.run_id,
                                    tag,
                                    f"{operation_id}:{operation.revision - 1}",
                                )
                            )
                            for tag in TOOL_STEP_TYPES
                            if tag != "tool.requested"
                        ),
                    ),
                ).fetchone()
            links = ()
        if source is None:
            raise ValueError("Tool fact has no recorded predecessor")
        cause = projection_event(decode_ledger_event(source[0]))
        if cause.spec_id not in (None, event.spec_id):
            raise ValueError("Tool predecessor belongs to another specification")
        return CommittedEvent.seal(
            event_type=event.type,
            sequence_number=event.sequence,
            timestamp=event.timestamp,
            project_id=state.run.project_id,
            run_id=event.run_id,
            key=event.key,
            config_ref=state.pinned_config_ref(),
            payload=payload,
            previous_hash=event.previous_hash,
            spec_id=event.spec_id,
            operation_id=operation_id,
            operation_attempt_id=attempt_id,
            causation_id=cause.event_id,
            evidence_refs=links,
        )

    def _seal_tool_effect(
        self,
        db: sqlite3.Connection,
        state: RunProjection,
        event: LedgerEvent,
        operation: OperationRecord,
        payload: OperationDispatchIntent | OperationSettled,
    ) -> CommittedEvent:
        assert state.run is not None
        op, run_id = operation.operation_id, event.run_id
        prior = self._latest_effect_fact(db, run_id, op, "operation.dispatch_intent")
        settlement = self._latest_effect_fact(db, run_id, op, "operation.settled")
        if (
            operation.kind != "tool"
            or operation.spec_id != event.spec_id
            or operation.operation_attempt_id is None
        ):
            raise ValueError("An operation effect requires its exact tool attempt")
        links = ()
        if isinstance(payload, OperationDispatchIntent):
            started = self._find_tool_dispatch(db, run_id, operation)
            cause = decode_ledger_event(started[0]) if started else None
            if (
                operation.status != ToolStatus.RUNNING
                or cause is None
                or event.evidence_refs
            ):
                raise TransitionRejected("Dispatch intent requires its started attempt")
            if prior is not None and operation.replay_policy != ReplayPolicy.SAFE_READ:
                if not self._fresh_no_effect(state, prior, settlement, event.timestamp):
                    raise DispatchSettlementRejected(
                        "Mutation redispatch requires fresh settlement"
                    )
                cause = settlement
        else:
            cause = prior
            if (
                operation.status
                not in {
                    ToolStatus.RUNNING,
                    ToolStatus.VALIDATING,
                    ToolStatus.RECONCILING,
                }
                or cause is None
                or not isinstance(cause.payload, OperationDispatchIntent)
                or cause.event_id != payload.dispatch_event_id
                or cause.operation_attempt_id != operation.operation_attempt_id
                or cause.config_ref != state.config_version
                or cause.payload.adapter_version != payload.adapter_version
                or (
                    settlement is not None
                    and isinstance(settlement.payload, OperationSettled)
                    and settlement.causation_id == cause.event_id
                    and settlement.payload.outcome == "completed"
                )
                or event.evidence_refs
                != ((payload.result_ref,) if payload.result_ref else ())
            ):
                raise TransitionRejected(
                    "Settlement requires the latest unresolved tool dispatch"
                )
            if payload.result_ref is not None:
                links = (
                    EvidenceLink(
                        kind="tool_result",
                        ref=payload.result_ref,
                        producer_event_id=event.event_id,
                    ),
                )
        assert cause is not None
        return CommittedEvent.seal(
            event_type=event.type,
            sequence_number=event.sequence,
            timestamp=event.timestamp,
            project_id=state.run.project_id,
            run_id=run_id,
            key=event.key,
            config_ref=state.pinned_config_ref(),
            payload=payload,
            previous_hash=event.previous_hash,
            spec_id=event.spec_id,
            operation_id=op,
            operation_attempt_id=operation.operation_attempt_id,
            causation_id=cause.event_id,
            evidence_refs=links,
        )

    def _fresh_no_effect(
        self,
        state: RunProjection,
        intent: CommittedEvent,
        settlement: CommittedEvent | None,
        now: datetime,
    ) -> bool:
        return (
            isinstance(intent.payload, OperationDispatchIntent)
            and settlement is not None
            and isinstance(settlement.payload, OperationSettled)
            and settlement.payload.outcome == "no_effect"
            and settlement.payload.dispatch_event_id == intent.event_id
            and settlement.causation_id == intent.event_id
            and settlement.payload.adapter_version == intent.payload.adapter_version
            and settlement.config_ref == intent.config_ref == state.config_version
            and intent.spec_id == settlement.spec_id
            and intent.operation_attempt_id == settlement.operation_attempt_id
            and state.config is not None
            and settlement.payload.observed_at is not None
            and not self.from_earlier_boot(settlement.payload.observed_at)
            and intent.timestamp
            <= settlement.payload.observed_at
            <= settlement.timestamp
            <= now
            and 0
            <= (now - settlement.payload.observed_at).total_seconds()
            <= Policy.model_validate(
                state.config
            ).factory.execution_control.settlement_seconds
        )

    def _seal_workflow_fact(
        self,
        db: sqlite3.Connection,
        state: RunProjection,
        event: LedgerEvent,
    ) -> CommittedEvent:
        assert event.spec_id is not None and state.run is not None
        scope = state.spec(event.spec_id)
        schema = (
            DIAGNOSIS_TYPES.get(event.type)
            or INTEGRATION_TYPES.get(event.type)
            or ReadinessWithdrawn
        )
        payload = schema.model_validate(event.data)
        attempt_id = diagnosis_id = None
        predecessor = ("spec.initialized", str(scope.spec_id))
        cause = None
        if isinstance(
            payload, DiagnosisStarted | DiagnosticRoundStarted | DiagnosticConclusion
        ):
            diagnosis_id = (
                payload.report.diagnosis_id
                if isinstance(payload, DiagnosticConclusion)
                else payload.diagnosis_id
            )
            investigation = state.diagnoses.get(str(diagnosis_id))
            if isinstance(payload, DiagnosisStarted):
                if investigation is not None:
                    raise ValueError("Diagnostic occurrence already started")
                for (raw,) in db.execute(
                    "SELECT event FROM event_log WHERE run_id=? ORDER BY sequence DESC",
                    (str(event.run_id),),
                ):
                    candidate = projection_event(decode_ledger_event(raw))
                    if (
                        candidate.type == "integration.failed"
                        and derive(
                            event.run_id, "diagnosis", candidate.data.get("failure_id")
                        )
                        == diagnosis_id
                    ):
                        cause = candidate
                        break
            else:
                if (
                    investigation is None
                    or investigation.parent_spec_id != scope.spec_id
                ):
                    raise ValueError("Diagnostic fact names another investigation")
                if (
                    isinstance(payload, DiagnosticConclusion)
                    and payload.report.verified
                    and len(payload.rounds) != investigation.rounds
                ):
                    raise ValueError(
                        "A verified conclusion must account for the recorded rounds"
                    )
                ordinal = (
                    payload.round - 1
                    if isinstance(payload, DiagnosticRoundStarted)
                    else investigation.rounds
                )
                predecessor = (
                    ("diagnosis.round_started", f"{diagnosis_id}:{ordinal}")
                    if ordinal
                    else ("diagnosis.started", str(diagnosis_id))
                )
        elif isinstance(payload, ReadinessWithdrawn):
            ready = state.readiness[str(scope.spec_id)]
            attempt_id = ready.attempt_id
            if attempt_id is None:
                attempts = state.attempts_for(scope.spec_id)
                if attempts:
                    attempt_id = attempts[-1].attempt_id
            if attempt_id is not None:
                # Legacy writers could use an occurrence key other than the attempt ID.
                rows = db.execute(
                    "SELECT event FROM event_log WHERE run_id=? AND "
                    "COALESCE(json_extract(event, '$.event_type'), "
                    "json_extract(event, '$.type')) IN ('attempt.started', 'attempt.finished') "
                    "ORDER BY sequence DESC",
                    (str(event.run_id),),
                )
                for (raw,) in rows:
                    candidate = projection_event(decode_ledger_event(raw))
                    if candidate.spec_id == scope.spec_id and candidate.data.get(
                        "attempt_id"
                    ) == str(attempt_id):
                        cause = candidate
                        break
                if cause is None:
                    raise ValueError(
                        "Readiness withdrawal requires its recorded attempt"
                    )
        else:
            active = state.current_integration(scope.spec_id)
            if isinstance(payload, IntegrationAttemptOpened):
                attempt_id = payload.attempt_id
                ordinal = len(state.integration_attempts_for(scope.spec_id)) + 1
                if event.key != str(attempt_id) or payload.sequence != ordinal:
                    raise ValueError("Integration opening must match the next attempt")
                if active is not None:
                    predecessor = (
                        "integration.attempt_finished",
                        str(active.attempt_id),
                    )
            elif active is not None:
                attempt_id = active.attempt_id
                if (
                    isinstance(
                        payload, IntegrationAttemptClosed | IntegrationStepFailed
                    )
                    and payload.attempt_id != attempt_id
                    or isinstance(payload, CheckpointRecorded)
                    and payload.checkpoint.attempt_id != attempt_id
                    or isinstance(payload, IntegrationStepStarted)
                    and payload.child not in scope.child_spec_ids
                ):
                    raise ValueError(
                        "Integration fact does not match the open integration attempt"
                    )
                predecessor = ("integration.attempt_started", str(attempt_id))
        if cause is None:
            row = self._find_row(db, event.run_id, *predecessor)
            if row is None:
                raise ValueError("Workflow fact requires its recorded predecessor")
            cause = projection_event(decode_ledger_event(row[0]))
        if cause.spec_id != scope.spec_id:
            raise ValueError("Workflow predecessor belongs to another specification")
        return CommittedEvent.seal(
            event_type=event.type,
            sequence_number=event.sequence,
            timestamp=event.timestamp,
            project_id=state.run.project_id,
            run_id=event.run_id,
            key=event.key,
            config_ref=state.pinned_config_ref(),
            payload=payload,
            previous_hash=event.previous_hash,
            spec_id=scope.spec_id,
            attempt_id=attempt_id,
            diagnosis_id=diagnosis_id,
            causation_id=cause.event_id,
        )

    def _seal_invocation_audit(
        self,
        db: sqlite3.Connection,
        state: RunProjection,
        event: LedgerEvent,
        payload: InvocationAudit,
    ) -> CommittedEvent:
        execution_key, _, _ = event.key.partition(":")
        if isinstance(payload, AgentCorrection | ToolBatch):
            execution_key = str(payload.execution_id)
        row = self._find_row(db, event.run_id, "agent.started", execution_key)
        if row is None:
            raise ValueError("Invocation audit requires a recorded start")
        start = projection_event(decode_ledger_event(row[0]))
        binding = InvocationBinding.model_validate(start.data.get("binding"))
        identity = binding.identity
        execution = state.executions.get(execution_key)
        if (
            state.run is None
            or execution is None
            or execution.status != Status.RUNNING
            or (
                identity.project_id,
                identity.run_id,
                identity.spec_id,
                str(identity.execution_id),
            )
            != (state.run.project_id, event.run_id, event.spec_id, execution_key)
            or binding.config_ref != state.config_version
        ):
            raise ValueError(
                "Invocation audit does not match the recorded scope and pin"
            )
        if isinstance(payload, AgentConfigPinned | ContextBuilt):
            input_ref = str(start.data["input_ref"])
            if input_ref not in start.evidence_refs:
                raise ValueError(
                    "Invocation audit requires the original attached input"
                )
            attachment = self._read_evidence(db, input_ref)
            if not isinstance(attachment, dict):
                raise TypeError("Invocation input must be a record")
            request = AgentInput.model_validate(attachment["request"])
            if request.config != payload.config:
                raise ValueError(
                    "Invocation audit config differs from the recorded input"
                )
        cause = start
        if isinstance(payload, AgentCorrection | ToolBatch):
            step_key = str(
                derive(event.run_id, "model", identity.execution_id, payload.step)
            )
            predecessor = self._find_row(db, event.run_id, "model.responded", step_key)
            if predecessor is None and isinstance(payload, AgentCorrection):
                predecessor = self._find_row(
                    db, event.run_id, "model.requested", step_key
                )
            if predecessor is None:
                raise ValueError("Invocation audit requires its recorded model step")
            cause = projection_event(decode_ledger_event(predecessor[0]))
        if isinstance(payload, AgentProgress):
            if payload.task_id != identity.task_id:
                raise ValueError("Progress task does not match the recorded invocation")
            _, _, step_key = event.key.partition(":")
            step, _, _ = step_key.partition(":")
            if step != "0":
                if not step.isascii() or not step.isdecimal():
                    raise ValueError("Invalid progress step")
                operation_key = str(
                    derive(event.run_id, "model", identity.execution_id, int(step))
                )
                source = self._find_row(
                    db, event.run_id, "model.responded", operation_key
                ) or self._find_row(db, event.run_id, "agent.correction", operation_key)
                if source is None:
                    raise ValueError("Agent progress requires the preceding model step")
                cause = projection_event(decode_ledger_event(source[0]))
        if isinstance(payload, ContextBuilt):
            pin_row = self._find_row(
                db, event.run_id, "agent.config_pinned", execution_key
            )
            if pin_row is None:
                raise ValueError(
                    "Context requires the effective invocation configuration"
                )
            cause = projection_event(decode_ledger_event(pin_row[0]))
        if isinstance(payload, ContextCompacted | ContextThreshold):
            built = self._find_row(db, event.run_id, "context.built", event.key)
            if built is None:
                raise ValueError("Context audit requires the manifest for this step")
            cause = projection_event(decode_ledger_event(built[0]))
            manifest = ContextBuilt.model_validate(
                {**cause.data, "invocation_spec_id": event.spec_id}
            ).manifest
            if isinstance(payload, ContextCompacted):
                if payload.manifest != manifest or (
                    not manifest.removed and not manifest.offloaded
                ):
                    raise ValueError("Compaction must match the context manifest")
            elif payload.utilization != manifest.utilization or not (
                manifest.warning
                if event.type == "context.warning"
                else manifest.quality_alert
            ):
                raise ValueError("Context threshold must match an observed crossing")
        if cause.spec_id != event.spec_id or cause.config_version != binding.config_ref:
            raise ValueError("Invocation audit cause belongs to another scope or pin")
        return CommittedEvent.seal(
            event_type=event.type,
            sequence_number=event.sequence,
            timestamp=event.timestamp,
            project_id=identity.project_id,
            run_id=event.run_id,
            key=event.key,
            config_ref=state.pinned_config_ref(),
            payload=payload,
            previous_hash=event.previous_hash,
            spec_id=identity.spec_id if str(identity.spec_id) in state.specs else None,
            task_id=identity.task_id,
            agent_id=identity.agent_id,
            execution_id=identity.execution_id,
            attempt_id=binding.attempt_id,
            causation_id=cause.event_id,
            evidence_refs=tuple(
                EvidenceLink(
                    kind="context_offload", ref=ref, producer_event_id=event.event_id
                )
                for ref in sorted(event.evidence_refs)
            ),
        )

    def _append_foundation(
        self,
        db: sqlite3.Connection,
        *,
        run_id: UUID,
        project_id: UUID,
        payload: (
            FoundationCheckpointAccepted
            | FoundationPublished
            | FoundationDeliveryRequested
        ),
        previous: CommittedEvent | None,
    ) -> CommittedEvent:
        spec_id = None
        if isinstance(payload, FoundationCheckpointAccepted):
            tag, key = "foundation.checkpoint_accepted", str(payload.revision)
        elif isinstance(payload, FoundationPublished):
            tag, key = "foundation.published", str(payload.publication.event_id)
            spec_id = payload.publication.spec_id
        else:
            tag, key = (
                "foundation.delivery_requested",
                f"{payload.publication_id}:{previous.sequence_number if previous else 0}",
            )
        event = CommittedEvent.seal(
            event_type=tag,
            sequence_number=previous.sequence_number + 1 if previous else 1,
            timestamp=self.clock(),
            run_id=run_id,
            project_id=project_id,
            key=key,
            config_ref=None,
            payload=payload,
            spec_id=spec_id,
            previous_hash=previous.hash if previous else "",
            causation_id=previous.event_id if previous else None,
        )
        self._insert_event(db, event)
        return event

    @staticmethod
    def _foundation_history(
        db: sqlite3.Connection, run_id: UUID
    ) -> tuple[CommittedEvent, ...]:
        events: list[CommittedEvent] = []
        previous = None
        revision = 0
        for row in db.execute(
            "SELECT sequence, event_id, event FROM event_log WHERE run_id=? ORDER BY sequence",
            (str(run_id),),
        ):
            sequence, event_id, raw = tuple(row)
            event = decode_ledger_event(raw)
            if not isinstance(event, CommittedEvent) or not event.event_type.startswith(
                "foundation."
            ):
                raise LedgerConflict(
                    "Foundation and Core runs cannot share an identity"
                )
            if (
                (event.run_id, event.sequence_number, str(event.event_id))
                != (run_id, sequence, event_id)
                or sequence != len(events) + 1
                or event.previous_hash != (previous.hash if previous else "")
                or event.causation_id != (previous.event_id if previous else None)
                or (previous is not None and event.project_id != previous.project_id)
            ):
                raise IntegrityFailure("Foundation event history is inconsistent")
            payload = event.payload
            if isinstance(payload, FoundationCheckpointAccepted):
                if previous is not None and (
                    payload.expected_revision != revision
                    or payload.archive_digest is not None
                ):
                    raise IntegrityFailure(
                        "Foundation snapshot history is inconsistent"
                    )
                revision = payload.revision
            elif (
                isinstance(payload, FoundationPublished | FoundationDeliveryRequested)
                and payload.snapshot_revision != revision
            ):
                raise IntegrityFailure(
                    "Foundation publication references another snapshot"
                )
            events.append(event)
            previous = event
        return tuple(events)

    def _authorize_gate_transition(
        self, db: sqlite3.Connection, state: RunProjection, event: LedgerEvent
    ) -> UUID | None:
        cause = event.data.get("cause")
        if cause not in {
            Cause.GATE_PASSED,
            Cause.GATE_FAILED,
            Cause.CANCELLATION,
            Cause.DECISION_REQUESTED,
        }:
            return None
        assert state.run is not None
        scope = event.spec_id or state.run.root_spec_id
        ref = str(event.data.get("authorization_ref"))
        decision = state.decisions.get(ref)
        binding = state.bindings.get(ref)
        if cause == Cause.DECISION_REQUESTED:
            if (
                decision is None
                or (event.spec_id is not None and decision.spec_id != scope)
                or decision.status != DecisionStatus.PENDING
            ):
                raise TransitionRejected("The wait requires its pending decision")
            return derive(event.run_id, "human.requested", ref)
        if cause == Cause.CANCELLATION:
            if (
                decision is None
                or decision.spec_id != scope
                or decision.selected_action != Action.CANCEL
                or binding is None
                or not binding.consumed
            ):
                raise TransitionRejected(
                    "Cancellation requires its consumed human decision"
                )
            return derive(event.run_id, "human.consumed", ref)
        refs = event.data.get("evidence_refs")
        if not isinstance(refs, list) or not refs:
            raise TransitionRejected("The gate requires scoped outcome evidence")
        if cause == Cause.GATE_PASSED and scope != state.run.root_spec_id:
            ready = state.readiness.get(str(scope))
            if ready and ready.ready and tuple(refs) == ready.evidence_refs:
                row = self._find_row(
                    db, event.run_id, "readiness.granted", str(ready.attempt_id)
                )
                if row is not None:
                    return projection_event(decode_ledger_event(row[0])).event_id
                return None
            raise TransitionRejected(
                "Child completion requires its current readiness evidence"
            )
        for operation in state.operations.values():
            if (
                operation.spec_id != scope
                or operation.status != ToolStatus.COMPLETED
                or operation.result_ref is None
                or refs != [operation.result_ref]
                or operation.name
                not in (GATE_CHECKS if cause == Cause.GATE_FAILED else {"deploy"})
            ):
                continue
            result = self._find_row(
                db,
                event.run_id,
                "tool.completed",
                f"{operation.operation_id}:{operation.revision - 1}",
            )
            if result is None:
                continue
            committed = decode_ledger_event(result[0])
            if not isinstance(committed, CommittedEvent) or not isinstance(
                committed.payload, ToolCompleted
            ):
                continue
            if committed.payload.result_ref != operation.result_ref:
                continue
            output = self._read_evidence(db, operation.result_ref)
            if isinstance(output, dict) and (
                (cause == Cause.GATE_FAILED and output.get("passed") is False)
                or (
                    cause == Cause.GATE_PASSED
                    and state.delivery.deployed
                    and output.get("deployed") is True
                )
            ):
                return committed.event_id
        raise TransitionRejected(
            "The gate requires a verified result in the current scope"
        )

    def _delivery_receipt(
        self,
        db: sqlite3.Connection,
        state: RunProjection,
        event: LedgerEvent,
        operation_id: UUID,
    ) -> tuple[
        OperationRecord, dict[str, JsonValue], dict[str, JsonValue], LedgerEvent
    ]:
        operation = state.operations.get(str(operation_id))
        if (
            operation is None
            or operation.spec_id != event.spec_id
            or operation.status != ToolStatus.COMPLETED
            or operation.result_ref is None
        ):
            raise ValueError("Delivery requires a verified result in the current scope")
        request_id = derive(event.run_id, "tool.requested", str(operation.operation_id))
        result_id = derive(
            event.run_id,
            "tool.completed",
            f"{operation.operation_id}:{operation.revision - 1}",
        )
        proof = []
        for event_id in (request_id, result_id):
            row = db.execute(
                "SELECT event FROM event_log WHERE run_id=? AND event_id=?",
                (str(event.run_id), str(event_id)),
            ).fetchone()
            if row is None:
                raise ValueError("Delivery evidence is missing")
            proof.append(decode_ledger_event(row[0]))
        request, result = proof
        request_view, result_view = map(projection_event, proof)
        intent = self._latest_effect_fact(
            db, event.run_id, operation_id, "operation.dispatch_intent"
        )
        settlement = self._latest_effect_fact(
            db, event.run_id, operation_id, "operation.settled"
        )
        settlement_id = request.event_id
        if intent is not None:
            if (
                settlement is None
                or not isinstance(settlement.payload, OperationSettled)
                or settlement.payload.dispatch_event_id != intent.event_id
                or settlement.payload.result_ref != operation.result_ref
                or settlement.operation_attempt_id != operation.operation_attempt_id
                or settlement.spec_id != event.spec_id
                or settlement.config_ref != state.config_version
            ):
                raise ValueError(
                    "Delivery evidence lacks a verified adapter settlement"
                )
            settlement_id = settlement.event_id
        verified_receipt = (
            isinstance(result, CommittedEvent)
            and isinstance(result.payload, ToolCompleted)
            and result.causation_id == settlement_id
        ) or (
            isinstance(result, LedgerEvent)
            and result.schema_version == 2
            and self._replay(db, event.run_id) == state
        )
        if (
            not verified_receipt
            or result_view.data.get("result_ref") != operation.result_ref
            or result_view.data.get("operation_attempt_id")
            != str(operation.operation_attempt_id)
            or result_view.evidence_refs != (operation.result_ref,)
            or request_view.data.get("arguments_ref") not in request_view.evidence_refs
            or any(
                (fact.type, fact.spec_id, fact.operation_id, fact.config_version)
                != (tag, event.spec_id, operation_id, state.config_version)
                for fact, tag in (
                    (request_view, "tool.requested"),
                    (result_view, "tool.completed"),
                )
            )
        ):
            raise ValueError("Delivery evidence lacks a verified adapter result")
        arguments = self._read_evidence(db, str(request_view.data["arguments_ref"]))
        output = self._read_evidence(db, operation.result_ref)
        if not isinstance(arguments, dict) or not isinstance(output, dict):
            raise TypeError("Delivery receipts require structured adapter evidence")
        return operation, arguments, output, result_view

    def _delivery_receipts(self, db, state, *, event, ids):
        if not ids or len(set(ids)) != len(ids):
            raise ValueError(
                "Delivery requires distinct verified results in the current scope"
            )
        receipts = tuple(self._delivery_receipt(db, state, event, item) for item in ids)
        links = tuple(
            sorted(
                (
                    EvidenceLink(
                        kind="tool_result",
                        ref=result.evidence_refs[0],
                        producer_event_id=result.event_id,
                    )
                    for _, _, _, result in receipts
                ),
                key=lambda link: (link.ref, link.producer_event_id),
            )
        )
        return receipts, links

    @staticmethod
    def _authorize_delivery(state: RunProjection, event: LedgerEvent, receipts) -> None:
        delivery = state.delivery
        operation, arguments, output, _ = receipts[0]
        if "pr_url" in event.data:
            if (
                len(receipts) == 1
                and operation.name == "create_pull_request"
                and event.data
                == {
                    "pr_url": output.get("pr_url"),
                    "commit_sha": arguments.get("commit_sha"),
                    "checks_passed": None,
                }
                and delivery.merged_sha is None
            ):
                return
            raise ValueError("Pull request does not match the verified adapter result")
        if "checks_passed" in event.data:
            names = {item.name for item, _, _, _ in receipts}
            passed = event.data["checks_passed"]
            if (
                len(names) == len(receipts)
                and (
                    names == {"greptile_review", "run_ci_checks"}
                    or (names == {"run_ci_checks"} and passed is False)
                )
                and event.data == {"checks_passed": passed}
                and all(
                    args.get("commit_sha") == delivery.commit_sha
                    and type(check.get("passed")) is bool
                    for _, args, check, _ in receipts
                )
                and passed is all(check["passed"] for _, _, check, _ in receipts)
            ):
                return
            raise ValueError("Checks do not match the verified candidate outcomes")
        decision = state.decisions.get(str(operation.approval_id))
        binding = state.bindings.get(str(operation.approval_id))
        if (
            len(receipts) != 1
            or decision is None
            or binding is None
            or not binding.consumed
            or decision.selected_action != Action.APPROVE
            or (decision.spec_id, decision.commit_sha, decision.pr_url)
            != (event.spec_id, delivery.commit_sha, delivery.pr_url)
        ):
            raise ValueError(
                "Delivery evidence does not match the authorized candidate"
            )
        if operation.name == "merge_pull_request" and (
            list(event.data) == ["merged_sha"]
            and output.get("merged") is True
            and output.get("merged_sha") == event.data["merged_sha"]
            and arguments.get("commit_sha") == delivery.commit_sha
            and arguments.get("pr_url") == delivery.pr_url
            and delivery.merged_sha is None
        ):
            return
        if operation.name == "deploy" and (
            event.data == {"deployed": True}
            and output.get("deployed") is True
            and delivery.merged_sha is not None
            and arguments.get("merged_sha") == delivery.merged_sha
            and not delivery.deployed
        ):
            return
        raise ValueError("Delivery result does not establish this transition")

    @staticmethod
    def _seal_decision(
        db: sqlite3.Connection, state: RunProjection, event: LedgerEvent
    ) -> CommittedEvent:
        assert state.run is not None
        if event.type == "human.decided":
            payload = HumanDecided.model_validate(event.data)
            decision_id = payload.decision.decision_id
            cause_type = "human.requested"
        else:
            schema = {
                "human.consumed": HumanConsumed,
                "human.rejected": HumanRejected,
                "human.invalidated": HumanInvalidated,
            }[event.type]
            payload = schema.model_validate(
                event.data
                if event.type != "human.consumed"
                else {"decision_id": event.data["decision_id"]}
            )
            decision_id = payload.decision_id
            cause_type = (
                "human.decided" if event.type == "human.consumed" else "human.requested"
            )
            decision = state.decisions.get(str(decision_id))
            if decision is None or decision.spec_id != event.spec_id:
                raise ValueError(
                    "Human fact does not match the recorded decision scope"
                )
        cause_id = derive(event.run_id, cause_type, str(decision_id))
        if (
            db.execute(
                "SELECT 1 FROM event_log WHERE run_id=? AND event_id=?",
                (str(event.run_id), str(cause_id)),
            ).fetchone()
            is None
        ):
            raise ValueError("A decision requires its recorded predecessor")
        return CommittedEvent.seal(
            event_type=event.type,
            sequence_number=event.sequence,
            timestamp=event.timestamp,
            project_id=state.run.project_id,
            run_id=event.run_id,
            key=event.key,
            config_ref=state.pinned_config_ref(),
            payload=payload,
            previous_hash=event.previous_hash,
            spec_id=event.spec_id,
            decision_id=decision_id,
            causation_id=cause_id,
        )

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
    def _projection_row(db: sqlite3.Connection, run_id: UUID) -> tuple[int, str] | None:
        row = db.execute(
            "SELECT CASE WHEN typeof(cursor)='integer' THEN cursor END, "
            "CAST(state AS BLOB) FROM projections WHERE run_id=?",
            (str(run_id),),
        ).fetchone()
        if row is None:
            return None
        cursor, raw = row
        if not isinstance(cursor, int) or cursor < 0:
            raise IntegrityFailure("Stored projection has an invalid cursor")
        try:
            return cursor, raw.decode("utf-8")
        except UnicodeError:
            raise IntegrityFailure("Stored projection is not valid UTF-8") from None

    @staticmethod
    def _projection(
        db: sqlite3.Connection, run_id: UUID, *, for_write: bool = False
    ) -> RunProjection:
        row = Ledger._projection_row(db, run_id)
        try:
            state = (
                RunProjection.model_validate_json(row[1]) if row else RunProjection()
            )
        except ValidationError:
            # Written by another schema, or damaged. The log is the truth; `rebuild` is explicit.
            raise IntegrityFailure(
                "Stored projection does not match this schema; rebuild it from the log"
            ) from None
        if row is not None and for_write:
            Ledger._verify_projection_metadata(db, run_id, row[0], row[1])
        return state

    @staticmethod
    def _verify_projection_metadata(
        db: sqlite3.Connection, run_id: UUID, cursor: int, raw: str
    ) -> None:
        metadata = db.execute(
            "SELECT CASE WHEN typeof(schema_version)='integer' THEN schema_version END, "
            "CASE WHEN typeof(cursor)='integer' THEN cursor END, CAST(head_hash AS BLOB), "
            "CAST(state_hash AS BLOB), CAST(outcome AS BLOB) "
            "FROM projection_metadata WHERE run_id=?",
            (str(run_id),),
        ).fetchone()
        if metadata is None:
            raise IntegrityFailure("The unversioned projection requires migration")
        if metadata != (
            PROJECTION_SCHEMA_VERSION,
            cursor,
            Ledger._prefix_hash(db, run_id, cursor).encode(),
            sha256(raw.encode()).hexdigest().encode(),
            b"verified",
        ):
            raise IntegrityFailure("Projection provenance disagrees with the ledger")

    @staticmethod
    def _prefix_hash(db: sqlite3.Connection, run_id: UUID, cursor: int) -> str:
        if cursor == 0:
            return ""
        row = db.execute(
            "SELECT json_extract(event, '$.hash') FROM event_log WHERE run_id=? AND sequence=?",
            (str(run_id), cursor),
        ).fetchone()
        if row is None:
            raise IntegrityFailure("Projection is ahead of the event log")
        return row[0]

    @staticmethod
    def _store_projection(
        db: sqlite3.Connection, run_id: UUID, state: RunProjection
    ) -> None:
        raw = state.model_dump_json()
        db.execute(
            "INSERT INTO projections VALUES (?, ?, ?) ON CONFLICT(run_id) DO UPDATE SET "
            "cursor=excluded.cursor, state=excluded.state",
            (str(run_id), state.cursor, raw),
        )
        db.execute(
            "INSERT INTO projection_metadata VALUES (?, ?, ?, ?, ?, 'verified') "
            "ON CONFLICT(run_id) DO UPDATE SET schema_version=excluded.schema_version, "
            "cursor=excluded.cursor, head_hash=excluded.head_hash, state_hash=excluded.state_hash, "
            "outcome=excluded.outcome",
            (
                str(run_id),
                PROJECTION_SCHEMA_VERSION,
                state.cursor,
                Ledger._prefix_hash(db, run_id, state.cursor),
                sha256(raw.encode()).hexdigest(),
            ),
        )
        if db.execute("PRAGMA user_version").fetchone()[0] == 0:
            db.execute(f"PRAGMA user_version={DATABASE_SCHEMA_VERSION}")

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
        return tuple(projection_event(decode_ledger_event(row[0])) for row in rows)

    def _control_updates(self, run_id: UUID, after: int) -> tuple[LedgerEvent, ...]:
        with self._connect() as db:
            return self._control_history(db, run_id, after)

    @staticmethod
    def _control_history(
        db, run_id, after, *, native_only=False
    ) -> tuple[LedgerEvent, ...]:
        rows = db.execute(
            "SELECT event FROM event_log WHERE run_id=? AND sequence>? AND "
            "COALESCE(json_extract(event, '$.event_type'), json_extract(event, '$.type')) "
            "IN ('control.quarantined', 'control.released', 'control.requested', "
            "'control.terminated') AND (? OR json_extract(event, '$.schema_version')=3) "
            "ORDER BY sequence",
            (str(run_id), after, not native_only),
        ).fetchall()
        return tuple(projection_event(decode_ledger_event(row[0])) for row in rows)

    def find(self, run_id: UUID, event_type: str, key: str) -> LedgerEvent | None:
        with self._connect() as db:
            row = self._find_row(db, run_id, event_type, key)
        return projection_event(decode_ledger_event(row[0])) if row else None

    @staticmethod
    def _find_row(db: sqlite3.Connection, run_id: UUID, event_type: str, key: str):
        alias = {
            "run.created": "intake.accepted",
            "spec.initialized": "intake.classified",
        }
        candidates = (event_type, alias.get(event_type, event_type))
        return db.execute(
            "SELECT event FROM event_log WHERE run_id=? AND event_id IN (?, ?)",
            (str(run_id), *(str(derive(run_id, tag, key)) for tag in candidates)),
        ).fetchone()

    def run_ids(self) -> tuple[UUID, ...]:
        with self._connect() as db:
            rows = db.execute(
                "SELECT DISTINCT CASE WHEN typeof(log.run_id)='text' "
                "THEN CAST(log.run_id AS BLOB) END FROM event_log AS log WHERE NOT EXISTS ("
                "SELECT 1 FROM event_log AS first WHERE first.run_id=log.run_id "
                "AND first.sequence=1 AND CASE WHEN json_valid(first.event) "
                "THEN json_extract(first.event, '$.event_type') END="
                "'foundation.checkpoint_accepted') ORDER BY log.run_id"
            ).fetchall()
        run_ids = []
        for (raw,) in rows:
            try:
                text = raw.decode("ascii") if raw is not None else ""
                run_id = UUID(text)
                if str(run_id) != text:
                    raise ValueError("Run identity is not in canonical form")
            except ValueError:
                logger.warning(
                    "Skipping an event log run with an invalid stored identity"
                )
            else:
                run_ids.append(run_id)
        return tuple(run_ids)

    def evidence(self, ref: str) -> JsonValue:
        with self._connect() as db:
            return self._read_evidence(db, ref)

    @staticmethod
    def _read_evidence(db: sqlite3.Connection, ref: str) -> JsonValue:
        row = db.execute(
            "SELECT CAST(content AS BLOB) FROM evidence WHERE ref=?", (ref,)
        ).fetchone()
        if row is None:
            raise IntegrityFailure("Referenced evidence is missing")
        try:
            content = json.loads(row[0].decode("utf-8"))
            computed = stored_evidence_ref(content)
        except ValueError, TypeError, RecursionError:
            raise IntegrityFailure("Evidence content is not valid JSON") from None
        if computed != ref:
            raise IntegrityFailure("Evidence content does not match its reference")
        return content

    def replay(self, run_id: UUID) -> RunProjection:
        """Reduce the verified log from a consistent read snapshot."""
        with self._connect() as db:
            db.execute("BEGIN")
            return self._replay(db, run_id)

    def _replay(
        self, db: sqlite3.Connection, run_id: UUID, *, through: int | None = None
    ) -> RunProjection:
        rows = db.execute(
            "SELECT CASE WHEN typeof(sequence)='integer' THEN sequence END, "
            "CAST(event_id AS BLOB), CAST(event AS BLOB) FROM event_log WHERE run_id=? "
            "AND sequence <= COALESCE(?, sequence) ORDER BY sequence",
            (str(run_id), through),
        )
        state, previous_hash = RunProjection(), ""
        seen: dict[UUID, LedgerEvent] = {}
        model_reservations: dict[UUID, CommittedEvent] = {}
        for sequence, event_id, raw in rows:
            try:
                committed = decode_ledger_event(raw.decode("utf-8"))
                event = projection_event(committed)
                invalid_hash = isinstance(committed, LedgerEvent) and (
                    self._hash(event.model_dump(mode="json")) != event.hash
                )
            except ValueError, TypeError, RecursionError:
                raise IntegrityFailure("Event log contains an invalid record") from None
            if (event.run_id, event.sequence, str(event.event_id).encode()) != (
                run_id,
                sequence,
                event_id,
            ):
                raise IntegrityFailure("Event log row disagrees with its contents")
            if (
                event.sequence != state.cursor + 1
                or event.previous_hash != previous_hash
                or invalid_hash
            ):
                raise IntegrityFailure("Event log integrity check failed")
            if (
                isinstance(committed, CommittedEvent)
                and not isinstance(committed.payload, IntakeAccepted)
                and (
                    state.run is None
                    or committed.project_id != state.run.project_id
                    or committed.config_ref
                    != (
                        state.intake.config_ref
                        if isinstance(committed.payload, ConfigurationPinned)
                        and isinstance(state.intake, SpecIntake)
                        else state.config_version
                    )
                    or committed.causation_id not in seen
                )
            ):
                raise IntegrityFailure(
                    "Canonical scope or predecessor disagrees with history"
                )
            if isinstance(committed, CommittedEvent):
                if isinstance(committed.payload, ModelStepReserved):
                    model_reservations[event.event_id] = committed
                elif isinstance(committed.payload, ModelTerminationObserved):
                    reservation = model_reservations.get(committed.causation_id)
                    scope = (
                        "spec_id",
                        "task_id",
                        "agent_id",
                        "execution_id",
                        "attempt_id",
                        "operation_id",
                    )
                    if reservation is None or any(
                        getattr(committed, field) != getattr(reservation, field)
                        for field in scope
                    ):
                        raise IntegrityFailure(
                            "Termination observation disagrees with its dispatch"
                        )
                for link in committed.evidence_refs:
                    if link.producer_event_id != event.event_id and (
                        (producer := seen.get(link.producer_event_id)) is None
                        or link.ref not in producer.evidence_refs
                        or producer.config_version != event.config_version
                        or producer.spec_id
                        != (
                            state.run.root_spec_id
                            if isinstance(committed.payload, ClassificationFailed)
                            and state.run is not None
                            else event.spec_id
                        )
                    ):
                        raise IntegrityFailure(
                            "Canonical evidence producer disagrees with history"
                        )
            previous_hash = event.hash
            seen[event.event_id] = event
            for ref in event.evidence_refs:
                self._read_evidence(db, ref)
            # Only pure reduction belongs here, so storage errors remain fatal.
            try:
                state = apply(state, event)
            except Exception:  # noqa: BLE001
                raise IntegrityFailure(
                    "Event cannot be applied to the verified history"
                ) from None
        return state

    def rebuild(self, run_id: UUID) -> RunProjection:
        with self._connect(write=True) as db:
            return self._rebuild(db, run_id)

    def _migrate_projections(
        self, run_ids: tuple[UUID, ...]
    ) -> tuple[tuple[UUID, ...], dict[UUID, str]]:
        migrated, failed = [], {}
        with self._connect(write=True) as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version not in {0, DATABASE_SCHEMA_VERSION}:
                raise IntegrityFailure("Database schema version is unsupported")
            for run_id in run_ids:
                try:
                    self._rebuild(db, run_id)
                except IntegrityFailure as error:
                    failed[run_id] = str(error)
                    db.execute(
                        "INSERT INTO projection_metadata VALUES (?, ?, 0, '', '', 'blocked') "
                        "ON CONFLICT(run_id) DO UPDATE SET outcome='blocked'",
                        (str(run_id), PROJECTION_SCHEMA_VERSION),
                    )
                else:
                    migrated.append(run_id)
            db.execute(f"PRAGMA user_version={DATABASE_SCHEMA_VERSION}")
        return tuple(migrated), failed

    def _rebuild(self, db: sqlite3.Connection, run_id: UUID) -> RunProjection:
        state = self._replay(db, run_id)
        stored = self._projection_row(db, run_id)
        if stored is not None:
            cursor, raw = stored
            if cursor > state.cursor:
                raise IntegrityFailure("Stored projection is ahead of the event log")
            prefix = (
                state
                if cursor == state.cursor
                else self._replay(db, run_id, through=cursor)
            )
            version = db.execute(
                "SELECT CAST(outcome AS BLOB) FROM projection_metadata WHERE run_id=?",
                (str(run_id),),
            ).fetchone()
            if version is None or version[0] == b"blocked":
                self._verify_unversioned_projection(raw, prefix)
            else:
                try:
                    projected = RunProjection.model_validate_json(raw)
                except ValidationError:
                    raise IntegrityFailure(
                        "Stored projection has an unsupported schema"
                    ) from None
                if projected != prefix:
                    raise IntegrityFailure(
                        "Stored projection conflicts with the event log"
                    )
                self._verify_projection_metadata(db, run_id, cursor, raw)
                if prefix is state:
                    return state
        self._store_projection(db, run_id, state)
        return state

    @staticmethod
    def _verify_unversioned_projection(raw: str, prefix: RunProjection) -> None:
        try:
            original = json.loads(raw)
        except ValueError, RecursionError:
            raise IntegrityFailure("Unversioned projection is unreadable") from None
        if not isinstance(original, dict):
            raise IntegrityFailure("Unversioned projection has an unsupported shape")
        if prefix.rules_version == 1 and "rules_version" not in original:
            expected = format_v1_projection(prefix.model_dump(mode="json"))
            if original == expected:
                return
        else:
            try:
                projected = RunProjection.model_validate(original)
            except ValidationError:
                raise IntegrityFailure(
                    "Unversioned projection has an unsupported shape"
                ) from None
            if "preclassification" not in original:
                projected.preclassification = prefix.preclassification
            if projected == prefix:
                return
        raise IntegrityFailure(
            "Unversioned projection conflicts with the verified prefix"
        )

    def require_projection_provenance(self, run_id: UUID) -> None:
        with self._connect() as db:
            db.execute("BEGIN")
            stored = self._projection_row(db, run_id)
            if stored is not None:
                self._verify_projection_metadata(db, run_id, *stored)
