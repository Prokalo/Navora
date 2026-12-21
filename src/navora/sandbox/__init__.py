"""Verified execution isolation (SPEC-003.4). See docs/architecture/SPEC-003.4-SANDBOX.md.

Only the admission contract is exported here (minting a sandbox is private to the backend probe): the tool engine
needs it and nothing else. The process, backend, handler, model and runner modules import the graph package, so
import them as submodules (`from navora.sandbox import process`).
"""

from navora.sandbox.admission import REQUIRED, IsolatedHandler, Sandbox, admits

__all__ = ["REQUIRED", "IsolatedHandler", "Sandbox", "admits"]
