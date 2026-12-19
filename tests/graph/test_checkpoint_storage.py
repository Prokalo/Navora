import sqlite3
from contextlib import closing

import pytest

from navora.graph.checkpoints import LedgerSaver
from navora.ledger.store import Ledger, PersistenceFailure


def test_checkpoint_failed_commit_rolls_back(tmp_path):
    ledger = Ledger(tmp_path / "ledger.db")
    with closing(LedgerSaver.open(ledger).conn) as db:
        saver = LedgerSaver(db, ledger)
        db.executescript("""
            PRAGMA foreign_keys=ON;
            CREATE TABLE parent(id INTEGER PRIMARY KEY);
            CREATE TABLE child(id REFERENCES parent(id) DEFERRABLE INITIALLY DEFERRED);
            """)
        with (
            pytest.raises(PersistenceFailure, match="Checkpoint storage failed") as err,
            saver.cursor() as cursor,
        ):
            cursor.execute("INSERT INTO parent VALUES (1)")
            cursor.execute("INSERT INTO child VALUES (2)")
        assert isinstance(err.value.__cause__, sqlite3.IntegrityError)
        assert db.execute("SELECT * FROM parent").fetchall() == []
        assert db.execute("SELECT * FROM child").fetchall() == []
        with saver.cursor() as cursor:
            cursor.execute("INSERT INTO parent VALUES (2)")
            cursor.execute("INSERT INTO child VALUES (2)")
        assert db.execute("SELECT * FROM child").fetchall() == [(2,)]


def test_checkpoint_read_failure_keeps_original_cause(tmp_path):
    ledger = Ledger(tmp_path / "ledger.db")
    saver = LedgerSaver.open(ledger)
    with closing(saver.conn) as db, db:
        db.execute("DROP TABLE checkpoints")
        with pytest.raises(
            PersistenceFailure, match="Checkpoint storage failed"
        ) as err:
            saver.get_tuple({"configurable": {"thread_id": "missing"}})
        assert isinstance(err.value.__cause__, sqlite3.OperationalError)


def test_checkpoint_open_failure_is_typed(tmp_path):
    ledger = Ledger(tmp_path / "ledger.db")
    ledger.path.unlink()
    ledger.path.mkdir()
    with pytest.raises(
        PersistenceFailure, match="Checkpoint storage could not be opened"
    ) as err:
        LedgerSaver.open(ledger)
    assert isinstance(err.value.__cause__, sqlite3.OperationalError)


def test_checkpoint_write_lock_is_retryable(tmp_path):
    ledger = Ledger(tmp_path / "ledger.db")
    saver = LedgerSaver.open(ledger)
    with (
        closing(saver.conn) as db,
        closing(sqlite3.connect(ledger.path)) as locker,
    ):
        db.execute("PRAGMA busy_timeout=0")
        locker.execute("BEGIN IMMEDIATE")
        with (
            pytest.raises(PersistenceFailure, match="Checkpoint storage failed") as err,
            saver.cursor() as cursor,
        ):
            cursor.execute("DELETE FROM checkpoints")
        assert err.value.__cause__.sqlite_errorcode == sqlite3.SQLITE_BUSY
        locker.rollback()
        with saver.cursor() as cursor:
            cursor.execute("DELETE FROM checkpoints")
