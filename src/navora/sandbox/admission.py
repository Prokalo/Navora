"""Admission of real execution (SPEC-003.4 S06, S13).

A boolean, a mock or a hand-built object never admits a real handler: only a `Sandbox` that
`issue` returned after a backend probe observed every denial in `REQUIRED` does.
"""

from dataclasses import dataclass
from weakref import WeakSet

# What a probe must have seen denied inside the child: writes and reads outside its scratch
# directory, any network connection, and any process it could start or signal.
REQUIRED = frozenset({"fs_write", "fs_read", "network", "process"})

_ISSUED: WeakSet[Sandbox] = WeakSet()


@dataclass(
    frozen=True, eq=False
)  # identity equality: an equal-looking copy is a forgery
class Sandbox:
    backend: str
    denies: frozenset[str]


def issue(backend: str, denies: frozenset[str]) -> Sandbox:
    """Called by a backend probe only, after it observed each denial in `denies`."""
    sandbox = Sandbox(backend, frozenset(denies))
    _ISSUED.add(sandbox)
    return sandbox


def admits(sandbox: object) -> bool:
    return (
        isinstance(sandbox, Sandbox)
        and sandbox in _ISSUED
        and REQUIRED <= sandbox.denies
    )


class IsolatedHandler:
    """Base of every real (non-mock) controlled-execution handler.

    It runs its work only through `sandbox`; the engine admits it only when `sandbox` is the
    one the engine holds (handler identity is verified, not claimed).
    """

    def __init__(self, sandbox: Sandbox):
        self.sandbox = sandbox

    def __call__(self, context, arguments):
        raise NotImplementedError
