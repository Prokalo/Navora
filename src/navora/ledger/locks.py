"""Maintenance and run ownership use the resolved SQLite path."""

import fcntl
from collections.abc import Generator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from uuid import UUID

from navora.ledger.store import PersistenceFailure


class RunLocked(PersistenceFailure):
    """Another process is using this database or owns the run."""


@contextmanager
def _file_lock(path: str, mode: int) -> Generator[None]:
    with ExitStack() as opened:
        try:
            handle = opened.enter_context(open(path, "a"))
        except OSError as error:
            raise PersistenceFailure("Could not open the database lock") from error
        try:
            fcntl.flock(handle, mode | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RunLocked(
                "The database or run is owned by another executor"
            ) from None
        except OSError as error:
            raise PersistenceFailure("Could not acquire the database lock") from error
        yield


def maintenance_lock(database: Path, *, exclusive: bool = False):
    return _file_lock(
        f"{Path(database).resolve()}.maintenance.lock",
        fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH,
    )


@contextmanager
def run_lock(database: Path, run_id: UUID) -> Generator[None]:
    database = Path(database).resolve()
    with (
        maintenance_lock(database),
        _file_lock(f"{database}.{run_id}.lock", fcntl.LOCK_EX),
    ):
        yield


@contextmanager
def execution_lock(database: Path, run_id: UUID, execution_id: UUID) -> Generator[None]:
    """Keep a live dispatch from being mistaken for a restart's orphan."""
    database = Path(database).resolve()
    with (
        maintenance_lock(database),
        _file_lock(f"{database}.{run_id}.{execution_id}.lock", fcntl.LOCK_EX),
    ):
        yield
