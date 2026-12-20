"""Commit a ledger prepare, save through LangGraph, then verify and link."""

import re
import sqlite3
from collections.abc import Callable, Generator, Sequence
from contextlib import closing, contextmanager, nullcontext
from hashlib import sha256
from typing import Any, Self, cast
from uuid import UUID

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import (
    ChannelVersions,
    Checkpoint,
    CheckpointMetadata,
    CheckpointTuple,
    empty_checkpoint,
)
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.types import Interrupt

from navora.contracts.committed_events import (
    GraphCheckpointLinked,
    GraphCheckpointPrepared,
)
from navora.contracts.state import TERMINAL, DecisionStatus, DecisionType
from navora.identifiers import derive
from navora.ledger.projection import RunProjection
from navora.ledger.redaction import canonical, redact
from navora.ledger.store import (
    IntegrityFailure,
    Ledger,
    PersistenceFailure,
    plain,
    stored_evidence_ref,
)

_SAVER_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")


class LedgerSaver(SqliteSaver):
    def __init__(self, connection, ledger: Ledger):
        super().__init__(connection)
        self.ledger = ledger
        self.crash: Callable[[str], None] = lambda point: None

    @classmethod
    def open(cls, ledger: Ledger) -> Self:
        connection = None
        try:
            connection = sqlite3.connect(
                ledger.path, check_same_thread=False, timeout=10
            )
            connection.execute("PRAGMA synchronous=FULL")
            saver = cls(connection, ledger)
            saver.setup()
            return saver
        except sqlite3.Error as error:
            if connection is not None:
                connection.close()
            raise PersistenceFailure(
                "Checkpoint storage could not be opened"
            ) from error

    @contextmanager
    def cursor(self, transaction: bool = True) -> Generator[sqlite3.Cursor]:
        with self.lock:
            try:
                self.setup()
                # The upstream cursor commits even when the operation raises.
                with (
                    closing(self.conn.cursor()) as cursor,
                    self.conn if transaction else nullcontext(),
                ):
                    yield cursor
            except sqlite3.Error as error:
                raise PersistenceFailure("Checkpoint storage failed") from error

    def put(
        self,
        config: RunnableConfig,
        checkpoint: Checkpoint,
        metadata: CheckpointMetadata,
        new_versions: ChannelVersions,
    ) -> RunnableConfig:
        return self._save(config, checkpoint, metadata, new_versions)

    def _save(
        self,
        config: RunnableConfig,
        checkpoint: Checkpoint,
        metadata: CheckpointMetadata,
        new_versions: ChannelVersions,
        *,
        adopted: bool = False,
    ) -> RunnableConfig:
        scope = config["configurable"]
        run_id = UUID(scope["thread_id"])
        parent = scope.get("checkpoint_id")
        if scope["checkpoint_ns"] != "" or (
            parent is not None
            and (type(parent) is not str or not _SAVER_ID.fullmatch(parent))
        ):
            raise IntegrityFailure("Unexpected checkpoint namespace or parent")
        snapshot = self._snapshot(run_id, checkpoint, metadata)
        channels = snapshot["checkpoint"]["channel_values"]
        cursor = channels.get("cursor", channels.get("__start__", {}).get("cursor"))
        if type(cursor) is not int or cursor < 1:
            raise IntegrityFailure("Checkpoint represents an invalid ledger cursor")
        prepared = self.ledger._prepare_graph_checkpoint(
            run_id,
            cursor,
            checkpoint["id"],
            parent,
            snapshot,
            self._required_refs(channels),
            adopted=adopted,
        )
        self.crash("checkpoint:prepared")
        # The SQLite saver promotes arbitrary scalar config values into metadata.
        scope = {"thread_id": str(run_id), "checkpoint_ns": ""}
        if parent is not None:
            scope["checkpoint_id"] = parent
        saved = super().put(
            {"configurable": scope},
            snapshot["checkpoint"],
            self._metadata(snapshot["metadata"], prepared),
            new_versions,
        )
        self.crash("checkpoint:saved")
        found = self._read_back(run_id, saved, prepared)
        self._link(run_id, found, prepared)
        self.crash("checkpoint:linked")
        return saved

    @staticmethod
    def _snapshot(
        run_id: UUID,
        checkpoint: Checkpoint,
        metadata: CheckpointMetadata,
        *,
        historical: bool = False,
    ) -> dict:
        snapshot = plain(checkpoint)
        if not isinstance(snapshot, dict) or not isinstance(
            channels := snapshot.get("channel_values"), dict
        ):
            raise IntegrityFailure("Checkpoint channels are unreadable")
        checkpoint_id = snapshot.get("id")
        if type(checkpoint_id) is not str or not _SAVER_ID.fullmatch(checkpoint_id):
            raise IntegrityFailure("Checkpoint has an invalid scheduler ID")
        start = channels.get("__start__")
        start = start if isinstance(start, dict) else {}
        if channels.get("run_id", start.get("run_id")) != str(run_id):
            raise IntegrityFailure("Checkpoint channels belong to another run")
        if (
            metadata.get("source") not in ("input", "loop", "update", "fork")
            or type(metadata.get("step")) is not int
            or metadata.get("parents", {}) != {}
        ):
            raise IntegrityFailure("Checkpoint has invalid scheduler metadata")
        safe = {
            "checkpoint": snapshot,
            "metadata": plain(
                {
                    key: value
                    for key, value in metadata.items()
                    if key in {"source", "step", "parents"}
                }
            ),
        }
        if redact(safe, historical=historical) != safe:
            raise IntegrityFailure("Checkpoint contains sensitive state")
        return safe

    @staticmethod
    def _required_refs(channels: dict) -> tuple[str, ...]:
        candidates = [
            channels.get("test_ref"),
            *channels.get("failure", {}).get("refs", []),
        ]
        return tuple(
            sorted(
                {
                    ref.partition("@")[0]
                    for ref in candidates
                    if isinstance(ref, str) and ref.startswith("sha256:")
                }
            )
        )

    @staticmethod
    def _metadata(
        metadata: CheckpointMetadata, prepare: GraphCheckpointPrepared
    ) -> CheckpointMetadata:
        return cast(
            CheckpointMetadata,
            {
                **metadata,
                "navora_boundary": str(prepare.boundary_id),
                "navora_cursor": prepare.cursor,
                "navora_head_hash": prepare.head_hash,
                "navora_channel_digest": prepare.channel_digest,
            },
        )

    def _verify(
        self, run_id: UUID, found: CheckpointTuple, prepare: GraphCheckpointPrepared
    ) -> None:
        scope = found.config["configurable"]
        checkpoint = found.checkpoint
        snapshot = self._snapshot(run_id, checkpoint, found.metadata, historical=True)
        parent = (
            found.parent_config["configurable"]["checkpoint_id"]
            if found.parent_config
            else None
        )
        actual = (
            scope["thread_id"],
            scope.get("checkpoint_ns"),
            scope.get("checkpoint_id"),
            parent,
        )
        if actual != (
            str(prepare.thread_id),
            prepare.namespace,
            checkpoint["id"],
            prepare.parent_checkpoint_id,
        ):
            raise IntegrityFailure(
                "Checkpoint scope or parent disagrees with its committed prepare"
            )
        if canonical(self._metadata(snapshot["metadata"], prepare)) != canonical(
            found.metadata
        ):
            raise IntegrityFailure(
                "Checkpoint boundary metadata disagrees with its committed prepare"
            )
        if (
            prepare.boundary_id != derive(run_id, "graph_checkpoint", checkpoint["id"])
            or prepare.snapshot_ref != stored_evidence_ref(snapshot)
            or prepare.channel_digest
            != sha256(
                canonical(snapshot["checkpoint"]["channel_values"]).encode()
            ).hexdigest()
        ):
            raise IntegrityFailure(
                "Checkpoint state differs from its committed prepare"
            )

    def _link(
        self, run_id: UUID, found: CheckpointTuple, prepare: GraphCheckpointPrepared
    ) -> None:
        self.ledger._link_graph_checkpoint(
            run_id,
            GraphCheckpointLinked(
                boundary_id=prepare.boundary_id, checkpoint_id=found.checkpoint["id"]
            ),
        )

    def _read_back(
        self, run_id: UUID, saved: RunnableConfig, prepare: GraphCheckpointPrepared
    ) -> CheckpointTuple:
        found = super().get_tuple(saved)
        if found is None:
            raise IntegrityFailure("The saved checkpoint is missing")
        self._verify(run_id, found, prepare)
        return found

    def verify(self, run_id: UUID, head: int) -> None:
        query: RunnableConfig = {
            "configurable": {"thread_id": str(run_id), "checkpoint_ns": ""}
        }
        found = super().get_tuple(query)
        if found is not None:
            cursor = found.checkpoint["channel_values"].get("cursor", 0)
            if type(cursor) is not int or cursor > head:
                raise IntegrityFailure("The graph checkpoint is ahead of the event log")
            key = str(derive(run_id, "graph_checkpoint", found.checkpoint["id"]))
            prepare = self._prepare(run_id, key)
            self._verify(run_id, found, prepare)
            for ref in prepare.required_refs:
                self.ledger.evidence(ref)
        last = self.ledger._last_graph_checkpoint(run_id)
        if last is not None and (
            found is None or found.checkpoint["id"] < last.checkpoint_id
        ):
            self._restore(run_id, last)
        elif found is not None:
            self._link(run_id, found, prepare)

    def _prepare(self, run_id: UUID, key: str) -> GraphCheckpointPrepared:
        record = self.ledger.find(run_id, "graph.checkpoint_prepared", key)
        if record is None:
            raise IntegrityFailure("Graph checkpoint has no committed prepare")
        return GraphCheckpointPrepared.model_validate(record.data)

    def adopt_legacy(self, run_id: UUID) -> None:
        state = self.ledger.state(run_id)
        if state.run is None or state.run.status in TERMINAL:
            return
        config: RunnableConfig = {
            "configurable": {"thread_id": str(run_id), "checkpoint_ns": ""}
        }
        original = super().get_tuple(config)
        if original is None or self.ledger._last_graph_checkpoint(run_id) is not None:
            return
        old = self._snapshot(
            run_id, original.checkpoint, original.metadata, historical=True
        )["checkpoint"]["channel_values"]
        cursor = old.get("cursor")
        if type(cursor) is not int or not 0 < cursor <= state.cursor:
            raise IntegrityFailure("Legacy checkpoint has no verified ledger prefix")
        with self.ledger._connect() as db:
            db.execute("BEGIN")
            prefix = self.ledger._replay(db, run_id, through=cursor)
        if old.get("next") == "approval":
            candidate = prefix.delivery.commit_sha
            approved = any(
                item.decision_type == DecisionType.APPROVAL
                and item.status == DecisionStatus.PENDING
                and item.spec_id == state.run.root_spec_id
                and (item.commit_sha, item.pr_url)
                == (candidate, prefix.delivery.pr_url)
                for item in state.decisions.values()
            )
            if not approved or not candidate or old.get("candidate") != candidate:
                raise IntegrityFailure(
                    "Legacy checkpoint has no matching delivery approval"
                )
            channels = {"next": "approval", "candidate": candidate}
        elif old.get("next") == "human":
            channels = {
                "next": "human",
                "gate": self._legacy_retry_gate(old, state, prefix),
            }
        else:
            raise IntegrityFailure(
                "Legacy checkpoint has no supported recovery boundary"
            )
        checkpoint = empty_checkpoint()
        branch = f"branch:to:{channels['next']}"
        checkpoint["channel_values"] = {
            "run_id": str(run_id),
            "cursor": cursor,
            **channels,
            branch: None,
        }
        version = self.get_next_version(None, None)
        checkpoint["channel_versions"] = {
            name: version for name in checkpoint["channel_values"]
        }
        self._save(
            original.config,
            checkpoint,
            {"step": original.metadata["step"], "source": "update"},
            checkpoint["channel_versions"],
            adopted=True,
        )

    @staticmethod
    def _legacy_retry_gate(
        old: dict, state: RunProjection, prefix: RunProjection
    ) -> dict:
        gate = old.get("gate")
        if not isinstance(gate, dict) or gate.get("kind") != "retry":
            raise IntegrityFailure("Legacy checkpoint has no supported retry gate")
        family, _, diagnosis_id = str(gate.get("round_key")).partition(":")
        diagnostic = prefix.diagnoses.get(diagnosis_id)
        if family != "integration" or diagnostic is None or diagnostic.report is None:
            raise IntegrityFailure("Legacy checkpoint has no recorded retry diagnosis")
        affected = diagnostic.report.affected_spec_ids
        expected_scopes = [
            str(diagnostic.parent_spec_id),
            *(str(scope) for scope in affected),
        ]
        decision = next(
            (
                item
                for item in reversed(state.decisions.values())
                if item.decision_type == DecisionType.INTERVENTION
                and item.status == DecisionStatus.PENDING
                and str(item.spec_id) in expected_scopes
            ),
            None,
        )
        if (
            decision is None
            or state.bindings[str(decision.decision_id)].action != "retry"
        ):
            raise IntegrityFailure("Legacy checkpoint has no matching retry decision")
        expected = {
            "kind": "retry",
            "spec_id": str(decision.spec_id),
            "scopes": expected_scopes,
            "round_key": f"integration:{diagnosis_id}",
            "reason": decision.reason,
            "resume": "children" if affected else "parent_rework",
        }
        if gate != expected:
            raise IntegrityFailure(
                "Legacy checkpoint retry gate disagrees with the ledger"
            )
        return expected

    def _restore(self, run_id: UUID, link: GraphCheckpointLinked) -> None:
        prepare = self._prepare(run_id, str(link.boundary_id))
        if any(
            self.list(None, filter={"navora_boundary": str(link.boundary_id)}, limit=1)
        ):
            raise IntegrityFailure(
                "The graph checkpoint has a conflicting thread or namespace"
            )
        snapshot = self.ledger.evidence(prepare.snapshot_ref)
        if not isinstance(snapshot, dict):
            raise IntegrityFailure("Checkpoint snapshot is unreadable")
        for ref in prepare.required_refs:
            self.ledger.evidence(ref)
        checkpoint = cast(Checkpoint, snapshot["checkpoint"])
        metadata = cast(CheckpointMetadata, snapshot["metadata"])
        scope = {"thread_id": str(run_id), "checkpoint_ns": ""}
        if prepare.parent_checkpoint_id is not None:
            scope["checkpoint_id"] = prepare.parent_checkpoint_id
        saved = super().put(
            {"configurable": scope}, checkpoint, self._metadata(metadata, prepare), {}
        )
        self._read_back(run_id, saved, prepare)

    def put_writes(
        self,
        config: RunnableConfig,
        writes: Sequence[tuple[str, Any]],
        task_id: str,
        task_path: str = "",
    ) -> None:
        scope = config["configurable"]
        run_id = UUID(scope["thread_id"])
        checkpoint_id = scope["checkpoint_id"]
        if (
            scope["checkpoint_ns"] != ""
            or not _SAVER_ID.fullmatch(checkpoint_id)
            or not _SAVER_ID.fullmatch(task_id)
        ):
            return
        interrupts = [
            (channel, value)
            for channel, value in writes
            if channel == "__interrupt__" and self._recorded_interrupt(run_id, value)
        ]
        if interrupts:
            # Navora only keeps interrupt hints for its sequential master graph.
            super().put_writes(
                {
                    "configurable": {
                        "thread_id": str(run_id),
                        "checkpoint_ns": "",
                        "checkpoint_id": checkpoint_id,
                    }
                },
                interrupts,
                task_id,
            )

    def get_tuple(self, config: RunnableConfig) -> CheckpointTuple | None:
        found = super().get_tuple(config)
        if found is None:
            return None
        # Pending node output can skip the previously committed step. Re-run that step;
        # the ledger provides the attempt, decision and result receipts it already committed.
        kept = [
            (task_id, channel, value)
            for task_id, channel, value in found.pending_writes or ()
            if channel == "__interrupt__"
            and self._recorded_interrupt(
                UUID(found.config["configurable"]["thread_id"]), value
            )
        ]
        return found._replace(pending_writes=kept)

    def _recorded_interrupt(self, run_id: UUID, value) -> bool:
        state = self.ledger.state(run_id)
        for interrupt in value if isinstance(value, (tuple, list)) else (value,):
            if (
                type(interrupt) is not Interrupt
                or type(interrupt.value) is not dict
                or interrupt.response_schema is not None
                or not re.fullmatch(r"[0-9a-f]{32}", interrupt.id)
            ):
                return False
            supplied = interrupt.value
            decision = state.decisions.get(supplied.get("decision_id"))
            if decision is None or supplied != {
                "decision_id": str(decision.decision_id),
                "spec_id": str(decision.spec_id),
                "type": decision.decision_type.value,
                "reason": decision.reason,
            }:
                return False
        return bool(value)
