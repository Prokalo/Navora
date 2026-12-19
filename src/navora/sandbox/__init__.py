"""Verified execution isolation (SPEC-003.4). See docs/architecture/SPEC-003.4-SANDBOX.md.

The admission contract is imported eagerly (the tool engine needs it and nothing else). The process, backend, handler
and model modules import the graph package, so they load on first use to keep `navora.sandbox` cycle-free.
"""

from importlib import import_module

from navora.sandbox.admission import REQUIRED, IsolatedHandler, Sandbox, admits, issue

_LAZY = {
    "backend": ("SandboxUnavailable", "probe"),
    "handler": ("CommandHandler",),
    "model": ("IsolatedModelAdapter",),
    "runner": ("RunnerEvidence", "RunnerResult", "run_fixture_tests"),
    "process": (
        "ProtocolError",
        "Termination",
        "WorkerCancelled",
        "WorkerCrashed",
        "WorkerError",
        "WorkerNotStarted",
        "WorkerTimeout",
        "run_isolated",
    ),
}
_HOME = {name: module for module, names in _LAZY.items() for name in names}

__all__ = [
    "REQUIRED",
    "IsolatedHandler",
    "Sandbox",
    "admits",
    "issue",
]  # the rest is lazy: see above


def __getattr__(name: str):
    if name not in _HOME:
        raise AttributeError(name)
    return getattr(import_module(f"navora.sandbox.{_HOME[name]}"), name)
