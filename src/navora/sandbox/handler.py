"""A handler that runs one FIXED command in an isolated child (SPEC-003.4 S13).

The argv is set at construction and never comes from model arguments; the arguments are data on the child's
stdin (one JSON line, see `process`). It exists only for an admitted sandbox.
"""

import json
from collections.abc import Sequence

from navora.graph.models import NEVER
from navora.sandbox.admission import IsolatedHandler, Sandbox, admits
from navora.sandbox.process import run_isolated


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
        super().__init__(sandbox)
        self.argv, self.seconds, self.env, self.scratch = (
            tuple(argv),
            seconds,
            env,
            scratch,
        )

    def __call__(self, context, arguments):
        """The child's reply parsed as JSON; raises a `WorkerError` when the child does not answer."""
        reply = run_isolated(
            self.sandbox,
            self.argv,
            json.dumps(arguments).encode(),
            seconds=self.seconds,
            cancel=getattr(context, "cancel", None) or NEVER,
            env=self.env,
            scratch=self.scratch,
        )
        return json.loads(reply)
