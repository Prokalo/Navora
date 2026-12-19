"""A handler that runs one FIXED command in an isolated child (SPEC-003.4 S13).

The argv is set at construction and never comes from model arguments; the arguments are data on the child's
stdin (one JSON line, see `process`). It exists only for an admitted sandbox.
"""

import json
from collections.abc import Sequence

from navora.sandbox.admission import IsolatedHandler, Sandbox, admits


class CommandHandler(IsolatedHandler):
    def __init__(
        self,
        sandbox: Sandbox,
        argv: Sequence[str],
        *,
        seconds: float,
        env: dict[str, str] | None = None,
        scratch: str | None = None,
    ):
        if not admits(sandbox):
            raise ValueError("a command handler needs an admitted sandbox")
        super().__init__(sandbox, seconds=seconds, env=env, scratch=scratch)
        self.argv = tuple(argv)

    def job(self, context, arguments):
        return list(self.argv), json.dumps(arguments).encode()
