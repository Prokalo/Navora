"""SPEC-002.10 M1: the public writer surface (OV03) and one policy-loading gap."""

import shutil
import sqlite3
from contextlib import closing
from pathlib import Path
from uuid import uuid4

import pytest
from factory import INTEGRATION, Factory, child

from navora.contracts.state import Status
from navora.ledger.store import Ledger
from navora.policy import ConfigurationError, load_policy

ROOT = Path(__file__).resolve().parents[2]


# What `Ledger.record` accepts when a recorded fact is offered again as the very next one.
# Each of these is re-validated against history inside the writer transaction; every other
# family needs a private writer. A new entry here widens what a direct caller can write.
PUBLICLY_WRITABLE = frozenset(
    [
        "agent.completed",
        "agent.config_pinned",
        "agent.started",
        "attempt.started",
        "context.built",
        "diagnosis.concluded",
        "diagnosis.round_started",
        "diagnosis.started",
        "human.consumed",
        "integration.attempt_finished",
        "integration.attempt_started",
        "integration.checkpointed",
        "integration.failed",
        "integration.invalidated",
        "integration.started",
        "model.requested",
        "readiness.invalidated",
        "retry.reserved",
        "run.transitioned",
        "spec.transitioned",
    ]
)


@pytest.fixture(scope="module")
def reworked(tmp_path_factory):
    """One L3 run with a failed integration, so diagnosis and rework are recorded too."""
    path = tmp_path_factory.mktemp("ov03")
    factory = Factory(
        path,
        score=90,
        children=(child("db"), child("api", "db"), child("docs")),
        scripts={
            "integration:docs": [False],
            "diagnose": [{**INTEGRATION, "failures": [["db"]]}],
        },
    )
    done = factory.finish(factory.start())
    assert done.status == Status.COMPLETED
    return path / "navora.db", done.run_id, factory.runtime.ledger


def before(database, copy, event):
    """The ledger as it stood when `event` was about to be written."""
    with (
        closing(sqlite3.connect(database)) as source,
        closing(sqlite3.connect(copy)) as target,
    ):
        source.backup(target)
    with closing(sqlite3.connect(copy)) as db, db:
        db.execute("DROP TRIGGER event_log_no_delete")
        db.execute("DELETE FROM event_log WHERE sequence>=?", (event.sequence,))
        db.execute("DELETE FROM projections")
    writer = Ledger(copy, clock=lambda: event.timestamp)
    if event.sequence > 1:
        writer.rebuild(event.run_id)
    return writer


def test_ov03_the_public_writer_surface_is_closed(reworked, tmp_path):
    database, run_id, ledger = reworked
    first = {}
    for event in ledger.events(run_id):
        first.setdefault(event.type, event)
    accepted = set()
    for number, (family, event) in enumerate(first.items()):
        writer = before(database, tmp_path / f"{number}.db", event)
        head = writer.head(run_id)
        try:
            writer.record(
                run_id,
                family,
                event.key,
                event.data,
                spec_id=event.spec_id,
                operation_id=event.operation_id,
                evidence=tuple(ledger.evidence(ref) for ref in event.evidence_refs),
            )
        except ValueError:
            assert writer.head(run_id) == head, family
        except Exception as error:  # noqa: BLE001 - say which family raised what
            pytest.fail(f"{family}: {type(error).__name__}: {error}")
        else:
            accepted.add(family)
    assert len(first) >= 44  # the run has to keep reaching the families it judges
    assert accepted == PUBLICLY_WRITABLE, sorted(accepted)


@pytest.mark.parametrize("family", ["spec.transitioned", "run.transitioned"])
def test_ov03_a_transition_without_a_cause_cannot_skip_authorization(
    reworked, tmp_path, family
):
    database, run_id, ledger = reworked
    finished = [item for item in ledger.events(run_id) if item.type == family][-1]
    writer = before(database, tmp_path / "c.db", finished)
    state = writer.state(run_id)
    with pytest.raises(ValueError, match="canonical"):
        writer.record(
            run_id,
            family,
            str(uuid4()),
            {"status": Status.COMPLETED},
            spec_id=finished.spec_id,
        )
    assert writer.state(run_id) == state == writer.replay(run_id)


def test_ov02_a_duplicate_policy_key_is_refused(tmp_path):
    """02.3/AC06: only the revocation file had a duplicate-key case."""
    directory = tmp_path / "config"
    shutil.copytree(ROOT / "config", directory)
    factory = directory / "factory.yaml"
    text = factory.read_text(encoding="utf-8")
    line = next(item for item in text.splitlines() if "max_steps:" in item)
    factory.write_text(text.replace(line, f"{line}\n{line}"), encoding="utf-8")
    with pytest.raises(ConfigurationError):
        load_policy(directory)
