"""Replay-stable identities.

Foundation contracts require UUID4-shaped values. Identities that must survive a
re-run of the same graph node are derived from their logical position instead of
being drawn at random.
"""

from hashlib import sha256
from uuid import UUID


def derive(*parts: object) -> UUID:
    digest = sha256("\x1f".join(str(part) for part in parts).encode()).digest()
    return UUID(bytes=digest[:16], version=4)
