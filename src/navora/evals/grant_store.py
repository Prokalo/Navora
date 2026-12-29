"""One-time claim on an approved evaluation grant, kept per account outside every checkout.

A claim is one file named by the approval id. It is created exclusively and never removed: nothing
here releases a claim, so a crash, a failed run or a deleted run directory does not free a grant.
The store is found from the account's passwd entry, with no flag or environment override.

Residual limits: the store is per account and per machine, and whoever deletes it can replay.
"""

import json
import os
import pwd
import stat
from pathlib import Path
from uuid import UUID

from navora.clock import utc_now

SUBPATH = Path("Library/Application Support/navora/consumed-grants")
PRIVATE = 0o700


class GrantStoreError(Exception):
    """The store cannot be trusted, so nothing may be claimed or sent."""


def account_home() -> Path:
    """The home directory from the account's passwd entry, never from $HOME."""
    return Path(pwd.getpwuid(os.getuid()).pw_dir)


def store_root() -> Path:
    return account_home() / SUBPATH


def _directory(*, create: bool) -> Path | None:
    """Each component is a real directory owned by this account, and the leaf is private."""
    current = account_home()
    for part in SUBPATH.parts:
        current = current / part
        try:
            info = os.lstat(current)
        except FileNotFoundError:
            if not create:
                return None
            try:
                os.mkdir(current, PRIVATE)
            except FileExistsError:
                pass
            except OSError as error:
                raise GrantStoreError("The grant store cannot be created.") from error
            info = os.lstat(current)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
            raise GrantStoreError("The grant store is not a directory of this account.")
    if stat.S_IMODE(info.st_mode) != PRIVATE:
        raise GrantStoreError("The grant store is not private (mode 0700).")
    return current


def _claim_directory() -> Path:
    """The store for a claim or a readiness check: created when missing, and always a directory."""
    directory = _directory(create=True)
    if (
        directory is None
    ):  # create=True never returns None; the check keeps the type exact
        raise GrantStoreError("The grant store cannot be created.")
    return directory


def _path(directory: Path, approval_id: str) -> Path:
    return directory / str(UUID(approval_id))  # validates the id: no path separators


def _existing(directory: Path, approval_id: str) -> str | None:
    path = _path(directory, approval_id)
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
        raise GrantStoreError("A claim in the grant store is not a private file.")
    try:
        claimed = json.loads(path.read_bytes())["claimed_at"]
    except OSError, ValueError, KeyError, TypeError:
        claimed = "unreadable"  # an empty or corrupt claim still refuses
    return f"claimed at {claimed}"


def consumed(approval_id: str) -> str | None:
    """Read-only: what the store says about a grant. Creates nothing."""
    directory = _directory(create=False)
    return None if directory is None else _existing(directory, approval_id)


def claim_record(approval_id: str) -> dict | None:
    """Read-only: the claim's record, or None when the grant is unclaimed. Refuses a claim it cannot read."""
    directory = _directory(create=False)
    if directory is None:
        return None
    path = _path(directory, approval_id)
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
        raise GrantStoreError("A claim in the grant store is not a private file.")
    try:
        record = json.loads(path.read_bytes())
    except (OSError, ValueError) as error:
        raise GrantStoreError("A claim in the grant store is unreadable.") from error
    if not isinstance(record, dict):
        raise GrantStoreError("A claim in the grant store is unreadable.")
    return record


def ready(approval_id: str) -> None:
    """Before any key read: the store is usable and holds no claim for this grant."""
    directory = _claim_directory()
    if not os.access(directory, os.W_OK | os.X_OK):
        raise GrantStoreError("The grant store is not writable.")
    if _existing(directory, approval_id) is not None:
        raise GrantStoreError("This approval is already consumed.")


def claim(approval_id: str, manifest_sha: str, commit: str) -> None:
    """Consume the grant. Exactly one caller can create the claim; no caller can remove it."""
    directory = _claim_directory()
    record = json.dumps(
        {
            "approval_id": str(UUID(approval_id)),
            "manifest_sha256": manifest_sha,
            "commit": commit,
            "claimed_at": utc_now().isoformat(),
        },
        sort_keys=True,
    ).encode()
    try:
        fd = os.open(
            _path(directory, approval_id),
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
        )
    except FileExistsError:
        raise GrantStoreError("This approval is already consumed.") from None
    except OSError as error:
        raise GrantStoreError("The grant store is not writable.") from error
    # The claim file exists from here on, so a failure below leaves the grant consumed.
    try:
        try:
            view = memoryview(record)
            while view:  # a short write is continued; no progress is an error
                written = os.write(fd, view)
                if written == 0:
                    raise OSError("The claim could not be written.")
                view = view[written:]
            os.fsync(fd)
        finally:
            os.close(fd)
        directory_fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    except OSError as error:
        raise GrantStoreError(
            "The claim could not be made durable; the grant stays consumed."
        ) from error
