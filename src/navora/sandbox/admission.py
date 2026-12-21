"""Admission of real execution (SPEC-003.4 S06, S13).

A boolean, a mock or a hand-built object never admits a real handler: only a `Sandbox` that the backend probe
minted after observing every denial in `REQUIRED` does (`_mint` is private to that probe), and only a handler
whose call is the fixed `IsolatedHandler.__call__`, which always runs through `process.run_isolated`.
"""

import json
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


def _mint(backend: str, denies: frozenset[str]) -> Sandbox:
    """Private to `backend.probe`, after it observed each denial in `denies`. Tests mint doubles with it."""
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

    `__call__` is fixed (a subclass cannot override it): it asks the subclass for a job (`job`) and runs it in a
    child process under `sandbox` (`run_isolated`), so no code of a subclass runs in the parent while handling
    a call, and the engine admits a handler only when this fixed call is its call and `sandbox` is its own.
    """

    def __init__(
        self,
        sandbox: Sandbox,
        *,
        seconds: float = 60.0,
        env: dict[str, str] | None = None,
        scratch: str | None = None,
    ):
        self.sandbox, self.seconds, self.env, self.scratch = (
            sandbox,
            seconds,
            env,
            scratch,
        )

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        if "__call__" in cls.__dict__:
            raise TypeError("an isolated handler always runs through run_isolated")

    def job(self, context, arguments) -> tuple[list[str], bytes]:
        """The argv and the request text for the child; runs in the parent and must not execute anything."""
        raise NotImplementedError

    def parse(self, reply: bytes):
        return json.loads(reply)

    def __call__(self, context, arguments):
        from navora.graph.models import (
            NEVER,
        )  # these import the graph package: not at module load
        from navora.sandbox.process import run_isolated

        argv, request = self.job(context, arguments)
        reply = run_isolated(
            self.sandbox,
            argv,
            request,
            seconds=self.seconds,
            cancel=getattr(context, "cancel", None) or NEVER,
            env=self.env,
            scratch=self.scratch,
        )
        return self.parse(reply)
