"""The single path from a requested operation to its effect.

Claim -> identity and authority -> ledger check -> argument validation -> budget ->
intent -> execution -> output validation -> redaction -> outcome. Default deny.

`_access` is authority over a request: it also guards reconciliation and cached results.
`_authorize` adds what a new effect needs, and runs again before every attempt.
"""

import fcntl
import logging
import os
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from fnmatch import fnmatch
from pathlib import Path
from uuid import UUID, uuid4

from navora.config import ConfigurationError
from navora.contracts.execution import OperationRecord, ReplayPolicy, ToolStatus
from navora.contracts.state import (
    TERMINAL,
    Action,
    DecisionStatus,
    DecisionType,
    ErrorCategory,
    ExecutionError,
    Role,
    Status,
)
from navora.identifiers import derive
from navora.ledger.projection import BudgetExhausted, RunProjection
from navora.ledger.redaction import REDACTED, redact
from navora.ledger.store import (
    Ledger,
    PersistenceFailure,
    canonical,
    evidence_ref,
    plain,
)
from navora.policy import Policy
from navora.tools.contracts import (
    AGENTS,
    NOT_EXECUTED,
    Actor,
    Approval,
    Isolation,
    Revocations,
    Risk,
    Scope,
    ToolCall,
    ToolContext,
    ToolDefinition,
    ToolIdentity,
    ToolRegistry,
    ToolResult,
    TransientFailure,
    UncertainEffect,
    invalid_fields,
    survives_revocation,
)
from navora.watchdog import TIMEOUTS, OperationTimeout, Watchdog

logger = logging.getLogger(__name__)

PROTECTED_NAMES = (
    ".git",
    ".env",
    ".env.*",
    ".navora",
    "*.db",
    "*.db-wal",
    "*.db-shm",
    "*.pem",
    "id_rsa*",
)

_TERMINAL = {ToolStatus.COMPLETED, ToolStatus.DENIED, ToolStatus.FAILED}
_INTERRUPTED = {
    ToolStatus.RUNNING,
    ToolStatus.VALIDATING,
    ToolStatus.RECONCILING,
    ToolStatus.PAUSED,
}
# Statuses in which nothing can have taken effect.
_NOT_DISPATCHED = {ToolStatus.REQUESTED, ToolStatus.AUTHORIZED, ToolStatus.RETRYING}
# Answers about the present rather than about the operation. They are never recorded as its
# outcome, and a graph must not consume them: it holds and asks again later.
HOLDS = frozenset(
    {
        "revoked",
        "revocation_unverifiable",
        "binding_mismatch",
        "unassigned_repository",
        "unassigned_workspace",
        "reconciliation_denied",
        "in_flight",
    }
)


def _error(category: ErrorCategory, code: str, message: str) -> ExecutionError:
    return ExecutionError(code=code, message=message, kind=category)


class ToolHold(RuntimeError):
    """A graph step cannot continue for now. Its node is not checkpointed, so resume repeats it."""

    def __init__(self, result: ToolResult):
        super().__init__(result.error.message)
        self.error, self.operation_id = result.error, result.operation_id


def hold(result: ToolResult) -> ToolResult:
    if result.error is not None and result.error.code in HOLDS:
        raise ToolHold(result)
    return result


_LEGACY = _error(
    ErrorCategory.UNCERTAIN_SIDE_EFFECT,
    "legacy_operation",
    "Recorded before its resources were bound; a human must verify the effect",
)
_UNPINNED = _error(
    ErrorCategory.AUTHORIZATION_DENIED,
    "configuration_unpinned",
    "The run never pinned its configuration, so nothing is executed for it",
)
_MISMATCHED = _error(
    ErrorCategory.AUTHORIZATION_DENIED,
    "configuration_mismatch",
    "The engine's policy is not the configuration this run pinned",
)
_UNVERIFIABLE = _error(
    ErrorCategory.UNCERTAIN_SIDE_EFFECT,
    "reconciliation_denied",
    "No current authority to verify the effect",
)


def _deny(code: str, message: str) -> ExecutionError:
    return _error(ErrorCategory.AUTHORIZATION_DENIED, code, message)


def _protected_name(parts: tuple[str, ...]) -> bool:
    return any(
        fnmatch(part.casefold(), pattern)
        for part in parts
        for pattern in PROTECTED_NAMES
    )


def path_violation(value: str, root: Path, protected: tuple[Path, ...]) -> bool:
    """Accept only a plain relative path that stays inside its root, as written and as resolved."""
    parts = value.split("/")
    if (
        not value
        or "\0" in value
        or "\\" in value
        or value.startswith("/")
        or ".." in parts
    ):
        return True
    if _protected_name(tuple(parts)):
        return True
    root = root.resolve()
    resolved = (root / value).resolve()
    if not resolved.is_relative_to(root):
        return True
    # Case is ignored (the filesystem may ignore it), and so are suffixed siblings such as `-wal`.
    target = Path(str(resolved).casefold())
    for item in (Path(str(path).casefold()) for path in protected):
        if (
            target.is_relative_to(item)
            or item.is_relative_to(target)
            or (
                target.parent == item.parent
                and target.name.startswith((f"{item.name}-", f"{item.name}."))
            )
        ):
            return True
    return _protected_name(resolved.relative_to(root).parts)


def _strings(value) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict | list):
        # Mapping keys count too: `{path: content}` is a path-bearing field.
        for item in [*value, *value.values()] if isinstance(value, dict) else value:
            yield from _strings(item)


def _binding(context: ToolContext) -> dict:
    """The trusted facts a logical operation is bound to, besides its actor, spec and tool version."""
    return plain(
        {
            "repository": str(Path(context.repository).resolve()),
            "workspace": (
                str(Path(context.workspace).resolve())
                if context.workspace is not None
                else None
            ),
            "execution_id": context.execution_id,
            "diagnosis_id": context.diagnosis_id,
            "commit_sha": context.commit_sha,
            "workflow_authorized": context.workflow_authorized,
        }
    )


def _sanitized(tool: ToolDefinition, output) -> dict:
    """Validate, redact, and validate again: a redacted result must still honour its contract."""
    content = redact(plain(tool.parse_output(output)))
    tool.parse_output(content)
    return content


class ToolEngine:
    def __init__(
        self,
        ledger: Ledger,
        registry: ToolRegistry,
        policy: Policy,
        *,
        protected_paths: tuple[Path, ...] = (),
        sleep: Callable[[float], None] = time.sleep,
        crash: Callable[[str], None] = lambda point: None,
        monotonic: Callable[[], float] = time.monotonic,
        alert: Callable[..., None] = lambda **fields: None,
        pins: dict | None = None,
        revocations: Callable[[], Revocations | None] = Revocations,
        repository: Path | None = None,
        workspaces: Path | None = None,
        sandbox: bool = False,
        defaults: tuple[ToolIdentity, ...] = (),
        bound: bool = False,
    ):
        """`repository` and `workspaces` are the assigned roots; without them the caller is trusted.

        `defaults` choose a version for names the policy leaves open; the policy wins.
        `bound` (set by `Runtime`) requires each run's pinned configuration to be this policy.
        """
        self.monotonic, self.alert, self.bound = monotonic, alert, bound
        self.pins = pins
        self.ledger, self.policy = ledger, policy
        chosen = {item.name for item in policy.tools.versions}
        self.registry = registry.freeze(
            disabled=policy.tools.disabled,
            selected=(
                *policy.tools.versions,
                *(item for item in defaults if item.name not in chosen),
            ),
            pins=pins,
        )
        self.protected = tuple(
            Path(item).resolve() for item in (ledger.path, *protected_paths)
        )
        self.sleep, self.crash = sleep, crash
        self.revocations, self.sandbox = revocations, sandbox
        self.repository = Path(repository).resolve() if repository is not None else None
        self.workspaces = Path(workspaces).resolve() if workspaces is not None else None

    def _matches_pin(self, run_id: UUID, version: str) -> bool:
        """A bound engine runs a run only under its pinned policy and pinned tool versions."""
        recorded = self.ledger.find(run_id, "config.pinned", "config")
        tools = recorded.data.get("tools") if recorded else None
        return version == self.policy.version and (
            tools if isinstance(tools, dict) else None
        ) == (self.pins or None)

    def execute(
        self, context: ToolContext, call: ToolCall, *, operation_key: str
    ) -> ToolResult:
        """`operation_key` is the caller's logical position; replaying it never repeats an effect."""
        state = self.ledger.state(context.run_id)
        if state.run is None:
            raise PersistenceFailure("Unknown run")
        operation_id = derive(context.run_id, "tool", operation_key)
        if state.config_version is None or (
            self.bound and not self._matches_pin(context.run_id, state.config_version)
        ):  # decision 4: nothing recorded, nothing run
            return ToolResult(
                operation_id=operation_id,
                call_id=call.call_id,
                name=call.name,
                status=ToolStatus.DENIED,
                error=_UNPINNED if state.config_version is None else _MISMATCHED,
            )
        with self._claim(operation_id) as held:
            if not held:
                return ToolResult(
                    operation_id=operation_id,
                    call_id=call.call_id,
                    name=call.name,
                    status=ToolStatus.RUNNING,
                    error=_error(
                        ErrorCategory.TRANSIENT_FAILURE,
                        "in_flight",
                        "The operation is already running",
                    ),
                )
            return self._execute(context, call, operation_id)

    @contextmanager
    def _claim(self, operation_id: UUID) -> Iterator[bool]:
        """One executor per operation. The OS releases the lock if its process dies."""
        path = f"{self.ledger.path}.{operation_id}.lock"
        with open(path, "a") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                held = (
                    os.fstat(handle.fileno()).st_ino == os.stat(path).st_ino
                )  # not already removed
            except BlockingIOError, FileNotFoundError:
                held = False
            try:
                yield held
            finally:
                if held:
                    os.unlink(path)

    def _execute(
        self, context: ToolContext, call: ToolCall, operation_id: UUID
    ) -> ToolResult:
        tool = self.registry.get(call.name)
        arguments_ref = evidence_ref(call.arguments)
        operation = self._operation(context, operation_id)
        if operation is None:
            self.ledger.record(
                context.run_id,
                "tool.requested",
                str(operation_id),
                {
                    "name": call.name,
                    "version": tool.version if tool else None,
                    "actor": context.actor,
                    "call_id": call.call_id,
                    "arguments_ref": arguments_ref,
                    "replay_policy": (
                        tool.replay_policy if tool else ReplayPolicy.SAFE_READ
                    ),
                    "approval_id": context.approval_id,
                    "binding": _binding(context),
                },
                spec_id=context.spec_id,
                operation_id=operation_id,
                causation_id=context.execution_id,
                evidence=(call.arguments,),
            )
            operation = self._operation(context, operation_id)
            legacy = False
        else:
            request = self.ledger.find(
                context.run_id, "tool.requested", str(operation_id)
            )
            if (
                operation.name != call.name
                or request.data["arguments_ref"] != arguments_ref
            ):
                raise PersistenceFailure(
                    "Operation identity reused for a different request"
                )
            if self._mismatched(context, tool, request):
                return self._refuse(
                    context,
                    call,
                    operation_id,
                    _deny(
                        "binding_mismatch",
                        "The operation belongs to a different caller, resource or tool version",
                    ),
                )
            if operation.status in _TERMINAL and operation.result_ref is None:
                return self._result(
                    context, operation_id, reused=True
                )  # nothing to disclose
            legacy = "binding" not in request.data

        if denial := self._access(context, tool):
            if operation.status in _NOT_DISPATCHED:
                return self._reject(context, tool, call, operation_id, denial)
            return self._refuse(
                context, call, operation_id, denial
            )  # history and uncertainty stay as they are
        if operation.status in _TERMINAL:
            return self._result(context, operation_id, reused=True)
        if legacy and tool.replay_policy != ReplayPolicy.SAFE_READ:
            if operation.status in _INTERRUPTED:
                return self._pause(context, operation_id, _LEGACY)
            return self._refuse(
                context, call, operation_id, _LEGACY, status=ToolStatus.PAUSED
            )
        if (
            operation.status in _INTERRUPTED
            and (resolved := self._reconcile(context, tool, call, operation_id))
            is not None
        ):
            return resolved

        try:
            arguments = tool.parse_input(call.arguments)
        except ValueError as error:
            return self._finish(
                context,
                operation_id,
                "tool.failed",
                _error(
                    ErrorCategory.INVALID_OUTPUT,
                    "invalid_arguments",
                    f"Arguments failed validation: {invalid_fields(error)}",
                ),
            )
        # Redaction would make different requests identical and recovery impossible. The Controller
        # builds its arguments from recorded state, which is already redacted, so only models are held to this.
        text = canonical(plain(call.arguments))
        if context.actor != Actor.CONTROLLER and (
            canonical(redact(plain(call.arguments))) != text or REDACTED in text
        ):
            return self._finish(
                context,
                operation_id,
                "tool.failed",
                _error(
                    ErrorCategory.INVALID_OUTPUT,
                    "secret_in_arguments",
                    "Arguments must not carry secrets",
                ),
            )
        if self._operation(context, operation_id).status == ToolStatus.REQUESTED:
            if denial := self._authorize(context, tool, arguments, operation_id):
                return self._reject(context, tool, call, operation_id, denial)
            try:
                self._advance(
                    context,
                    operation_id,
                    "tool.authorized",
                    {"budget_limit": self._budget(context, tool)},
                )
            except BudgetExhausted as exhausted:
                return self._finish(
                    context,
                    operation_id,
                    "tool.denied",
                    _error(
                        ErrorCategory.BUDGET_EXCEEDED,
                        "tool_budget",
                        str(exhausted),
                    ),
                )
        return self._run(context, tool, arguments, call, operation_id)

    def settle(self, run_id, operation_id) -> ToolStatus:
        """Reconcile one interrupted operation from its recorded request, without executing it."""
        pinned = self.ledger.state(
            run_id
        ).pinned_config_ref()  # decision 4; raises, records nothing
        if self.bound and not self._matches_pin(run_id, pinned):
            raise ConfigurationError(_MISMATCHED.message)
        with self._claim(operation_id) as held:
            operation = self.ledger.state(run_id).operations[str(operation_id)]
            if not held or operation.status not in _INTERRUPTED:
                return operation.status
            request = self.ledger.find(run_id, "tool.requested", str(operation_id))
            recorded = request.data.get("binding")
            # Without a recorded binding the roots stay unusable: these records are only paused.
            scope = dict(recorded or {"repository": os.devnull, "workspace": None})
            # The record is redacted: a root that merely looks like a secret is the assigned one.
            assigned = {
                "repository": self.repository,
                "workspace": self.workspaces
                and self.workspaces / str(operation.spec_id),
            }
            for name, root in assigned.items():
                if root is not None and scope[name] == redact(str(root)):
                    scope[name] = str(root)
            context = ToolContext(
                run_id=run_id,
                spec_id=operation.spec_id,
                actor=Actor(request.data["actor"]),
                repository=Path(scope["repository"]),
                workspace=Path(scope["workspace"]) if scope["workspace"] else None,
                execution_id=(
                    UUID(scope["execution_id"]) if scope.get("execution_id") else None
                ),
                diagnosis_id=(
                    UUID(scope["diagnosis_id"]) if scope.get("diagnosis_id") else None
                ),
                workflow_authorized=scope.get("workflow_authorized", False),
                commit_sha=scope.get("commit_sha"),
                approval_id=operation.approval_id,
            )
            tool = self._same_version(self.registry.get(operation.name), request)
            if recorded is None:
                self._pause(context, operation_id, _LEGACY)
            elif self._access(context, tool):
                self._pause(context, operation_id, _UNVERIFIABLE)
            else:
                call = ToolCall(
                    call_id=request.data["call_id"],
                    name=operation.name,
                    arguments=self.ledger.evidence(request.data["arguments_ref"]),
                )
                self._reconcile(context, tool, call, operation_id)
            return self._operation(context, operation_id).status

    @staticmethod
    def _same_version(tool: ToolDefinition | None, request) -> ToolDefinition | None:
        """A recorded operation is never silently moved to another version."""
        return (
            tool
            if tool is not None and tool.version == request.data["version"]
            else None
        )

    @staticmethod
    def _mismatched(context: ToolContext, tool: ToolDefinition | None, request) -> bool:
        recorded = request.data
        return (
            recorded["actor"],
            recorded["version"],
            recorded.get("approval_id"),
            request.spec_id,
        ) != (
            context.actor,
            tool.version if tool else None,
            plain(context.approval_id),
            context.spec_id,
        ) or (
            "binding" in recorded and recorded["binding"] != redact(_binding(context))
        )  # stored redacted

    def _run(
        self, context, tool: ToolDefinition, arguments, call, operation_id
    ) -> ToolResult:
        attempts_allowed = 1 + self.policy.factory.retries.runtime
        handler = self.registry.bindings[tool.name, tool.version].handler
        while True:
            operation = self._operation(context, operation_id)
            if operation.attempts >= attempts_allowed:
                return self._finish(
                    context,
                    operation_id,
                    "tool.failed",
                    _error(
                        ErrorCategory.TRANSIENT_FAILURE,
                        "retries_exhausted",
                        "Runtime retry budget is exhausted",
                    ),
                )
            # Authority may have changed during backoff, reconciliation or a restart.
            if denial := self._authorize(context, tool, arguments, operation_id):
                return self._reject(context, tool, call, operation_id, denial)
            attempt_id = derive(operation_id, "attempt", operation.attempts + 1)
            self._advance(
                context,
                operation_id,
                "tool.started",
                {"operation_attempt_id": attempt_id},
            )
            self.crash("before_execution")
            watchdog, report, progress = self._watch(context, tool, operation_id)
            try:
                supervised = replace(
                    context,
                    operation_id=operation_id,
                    operation_attempt_id=attempt_id,
                    progress=progress,
                )
                output = handler(supervised, arguments)
                # A read that overran is discarded; a mutation that returned has a known outcome.
                report(
                    watchdog.poll(),
                    interrupt=tool.replay_policy == ReplayPolicy.SAFE_READ,
                )
                self.crash("after_effect")
            except (TransientFailure, OperationTimeout) as failure:
                if (
                    isinstance(failure, OperationTimeout)
                    and tool.replay_policy != ReplayPolicy.SAFE_READ
                ):
                    if (
                        resolved := self._reconcile(context, tool, call, operation_id)
                    ) is not None:
                        return resolved
                    continue
                error = _error(
                    ErrorCategory.TRANSIENT_FAILURE,
                    "transient",
                    "The operation failed transiently",
                )
                attempts = self._operation(context, operation_id).attempts
                if (
                    attempts >= attempts_allowed
                    or tool.replay_policy == ReplayPolicy.NEVER
                ):
                    return self._finish(context, operation_id, "tool.failed", error)
                self._advance(context, operation_id, "tool.retrying", {"error": error})
                self.sleep(min(2 ** (attempts - 1), 30))
                continue
            except PersistenceFailure:
                raise
            # A tool may have failed after applying an effect.
            except Exception as failure:  # noqa: BLE001
                if tool.replay_policy == ReplayPolicy.SAFE_READ and not isinstance(
                    failure, UncertainEffect
                ):
                    return self._finish(
                        context,
                        operation_id,
                        "tool.failed",
                        _error(
                            ErrorCategory.UNEXPECTED_FAILURE,
                            "tool_error",
                            f"Tool raised {type(failure).__name__}",
                        ),
                    )
                if (
                    resolved := self._reconcile(context, tool, call, operation_id)
                ) is not None:
                    return resolved
                continue
            return self._complete(context, tool, operation_id, output)

    def _watch(self, context, tool: ToolDefinition, operation_id):
        watchdog = Watchdog(
            getattr(self.policy.tools.timeouts, tool.timeout_class),
            clock=self.monotonic,
            notifications=self.policy.notifications,
        )
        operation = self._operation(context, operation_id)
        attempt = operation.attempts

        def report(signals, *, interrupt: bool) -> None:
            for signal in signals:
                timed_out = signal in TIMEOUTS
                self.ledger.record(
                    context.run_id,
                    "execution.timeout" if timed_out else "execution.warning",
                    f"{operation_id}:{attempt}:{signal}:{watchdog.state.active_seconds:.3f}",
                    {
                        "signal": signal,
                        "tool": tool.name,
                        "operation_attempt_id": operation.operation_attempt_id,
                    },
                    spec_id=context.spec_id,
                    operation_id=operation_id,
                )
                try:  # a failed notification never disables the limit
                    self.alert(
                        run_id=context.run_id,
                        spec_id=context.spec_id,
                        kind=f"execution.{signal}",
                        dedup_key=f"watchdog:{operation_id}:{attempt}:{signal}",
                        message=f"{tool.name}: {signal}",
                    )
                except PersistenceFailure:
                    raise
                except Exception:  # noqa: BLE001
                    logger.warning("Could not deliver watchdog notification")
            if interrupt and (expired := TIMEOUTS & set(signals)):
                raise OperationTimeout(min(expired))

        def progress(milestone: str = "progress") -> None:
            report(watchdog.progress(milestone), interrupt=True)

        return watchdog, report, progress

    def _complete(self, context, tool, operation_id, output) -> ToolResult:
        self._advance(context, operation_id, "tool.validating")
        try:
            content = _sanitized(tool, output)
        except ValueError:
            error = _error(
                ErrorCategory.UNEXPECTED_FAILURE,
                "invalid_tool_output",
                "Output failed validation",
            )
            if tool.replay_policy == ReplayPolicy.SAFE_READ:
                return self._finish(context, operation_id, "tool.failed", error)
            return self._pause(
                context,
                operation_id,
                _error(
                    ErrorCategory.UNCERTAIN_SIDE_EFFECT,
                    "invalid_tool_output",
                    "Effect unverified: invalid output",
                ),
            )
        self._advance(
            context,
            operation_id,
            "tool.completed",
            {"result_ref": evidence_ref(content)},
            (content,),
        )
        self.crash("after_result")
        return self._result(context, operation_id)

    def _reconcile(self, context, tool, call, operation_id) -> ToolResult | None:
        """Settle a started operation with no recorded outcome. None means nothing took effect.

        Read-only, so it also serves cancelled runs; re-execution is authorized separately.
        """
        if self._operation(context, operation_id).status != ToolStatus.RECONCILING:
            self._advance(context, operation_id, "tool.reconciling")
        if tool is not None and tool.replay_policy == ReplayPolicy.SAFE_READ:
            self._advance(context, operation_id, "tool.retrying")
            return None
        if self._access(context, tool):  # authority may have gone during the dispatch
            return self._finish(context, operation_id, "tool.paused", _UNVERIFIABLE)
        outcome = None
        reconcile = (
            self.registry.bindings[tool.name, tool.version].reconcile
            if tool is not None
            else None
        )
        if reconcile is not None and tool.replay_policy != ReplayPolicy.NEVER:
            try:
                outcome = reconcile(
                    replace(
                        context,
                        operation_id=operation_id,
                        operation_attempt_id=self._operation(
                            context, operation_id
                        ).operation_attempt_id,
                    ),
                    tool.parse_input(call.arguments),
                )
            # An adapter failure leaves the effect unverified.
            except Exception:  # noqa: BLE001
                outcome = None
        if outcome is NOT_EXECUTED:
            self._advance(context, operation_id, "tool.retrying")
            return None
        if outcome is not None:
            try:
                content = _sanitized(tool, outcome)
            except ValueError:
                pass
            else:
                self._advance(
                    context,
                    operation_id,
                    "tool.completed",
                    {"result_ref": evidence_ref(content)},
                    (content,),
                )
                return self._result(context, operation_id)
        return self._finish(
            context,
            operation_id,
            "tool.paused",
            _error(
                ErrorCategory.UNCERTAIN_SIDE_EFFECT,
                "unresolved_effect",
                "The effect could not be verified",
            ),
        )

    def _access(
        self, context: ToolContext, tool: ToolDefinition | None
    ) -> ExecutionError | None:
        """Does this caller currently hold authority over this tool and these resources?"""
        if tool is None:
            return _deny("unknown_tool", "No such tool is registered")
        if context.actor not in tool.allowed_actors:
            return _deny("actor_not_permitted", "This role may not use the tool")
        if context.actor != Actor.CONTROLLER and not tool.model_callable:
            return _deny(
                "workflow_only",
                "The operation is driven by the workflow, not by a model",
            )
        try:
            current = self.revocations()
        # Fail closed if current revocations cannot be read.
        except Exception:  # noqa: BLE001
            current = None
        known = {name for name, _ in self.registry.definitions}
        if current is None or any(
            item.tool is not None and item.tool not in known for item in current.entries
        ):
            return _deny(
                "revocation_unverifiable", "Current revocations cannot be verified"
            )
        if not survives_revocation(True, current, context.actor, tool.name):
            return _deny(
                "revoked",
                f"Revoked by the current revocation set {evidence_ref(current)[:19]}",
            )
        state = self.ledger.state(context.run_id)
        if (
            str(context.spec_id) not in state.specs
            and context.spec_id != state.run.root_spec_id
        ):
            return _deny("unknown_scope", "The specification is not part of this run")
        if context.execution_id is not None:
            execution = state.executions.get(str(context.execution_id))
            if (
                execution is None
                or execution.agent_role.value != context.actor.value
                or state.tasks[str(execution.task_id)].spec_id != context.spec_id
            ):
                return _deny(
                    "unknown_execution", "The execution does not belong to this caller"
                )
        if (
            self.repository is not None
            and Path(context.repository).resolve() != self.repository
        ):
            return _deny(
                "unassigned_repository", "The repository is not assigned to this run"
            )
        if (
            self.workspaces is not None
            and context.workspace is not None
            and Path(context.workspace).resolve()
            != self.workspaces / str(context.spec_id)
        ):
            return _deny(
                "unassigned_workspace",
                "The workspace is not assigned to this specification",
            )
        if tool.risk == Risk.T2 and context.workspace is None:
            return _deny(
                "no_workspace", "Mutation requires an assigned writable workspace"
            )
        if (
            tool.risk in {Risk.T4, Risk.T5} or tool.approval == Approval.WORKFLOW
        ) and not context.workflow_authorized:
            return _deny(
                "not_workflow_authorized",
                "External mutation requires workflow authorization",
            )
        # Nothing grants external documentation in this phase.
        granted = {Scope.OWN_RUN, Scope.REPOSITORY}
        if context.workspace is not None:
            granted.add(Scope.WORKSPACE)
        if context.actor == Actor.CONTROLLER and context.workflow_authorized:
            granted.add(Scope.DELIVERY_TARGET)
        if not tool.scopes <= granted:
            return _deny(
                "scope_denied", "The caller holds no grant for a scope the tool needs"
            )
        if tool.requires_diagnosis:
            record = state.diagnoses.get(str(context.diagnosis_id))
            if record is None or record.parent_spec_id != context.spec_id:
                return _deny(
                    "no_diagnosis",
                    "The operation belongs to an investigation of this specification",
                )
        return None

    def _authorize(
        self, context, tool: ToolDefinition, arguments, operation_id
    ) -> ExecutionError | None:
        """Everything a new effect needs."""
        if denial := self._access(context, tool):
            return denial
        state = self.ledger.state(context.run_id)
        spec = state.specs.get(str(context.spec_id))
        # A completed specification is still revalidated; a cancelled one is not.
        if state.run.status in TERMINAL or (
            spec is not None and spec.status == Status.CANCELLED
        ):
            return _deny(
                "run_finished", "The run or specification accepts no new effects"
            )
        if (
            context.execution_id is not None
            and state.executions[str(context.execution_id)].status != Status.RUNNING
        ):
            return _deny("execution_finished", "The execution is no longer active")
        if (
            tool.requires_diagnosis
            and state.diagnoses[str(context.diagnosis_id)].report is not None
        ):
            return _deny("no_diagnosis", "The investigation is closed")
        if tool.isolation == Isolation.SANDBOX and not self.sandbox:
            return _deny("no_sandbox", "Controlled execution requires a sandbox")
        if (
            tool.risk == Risk.T5
            and state.spec(context.spec_id).parent_spec_id is not None
        ):
            return _deny(
                "child_delivery", "Child specifications are never merged or deployed"
            )
        if tool.requires_approval:
            if any(
                item.approval_id == context.approval_id
                and item.name == tool.name
                and item.operation_id != operation_id
                and item.status != ToolStatus.DENIED
                for item in state.operations.values()
            ):
                return _deny(
                    "approval_spent", "The authorization has already been used"
                )
            if not self._approved(state, context, tool):
                return _deny(
                    "approval_required",
                    "No valid human authorization covers this operation",
                )
            if (
                self.ledger.clock()
                >= state.bindings[str(context.approval_id)].expires_at
            ):
                return _deny(
                    "approval_expired",
                    "The authorization has expired; a new one is required",
                )
        root = (
            context.workspace if Scope.WORKSPACE in tool.scopes else context.repository
        )
        values = plain(arguments)
        for name in tool.path_arguments:
            if any(
                path_violation(item, Path(root), self.protected)
                for item in _strings(values.get(name))
            ):
                return _deny(
                    "path_violation",
                    "Path escapes the assigned scope or targets a protected file",
                )
        return None

    def _budget(self, context: ToolContext, tool: ToolDefinition) -> int | None:
        """Logical tool calls per agent execution. Workflow budgets belong to a later controller."""
        if (
            tool.budget_ref != "agent_tool_calls"
            or context.execution_id is None
            or context.actor not in AGENTS
        ):
            return None
        return self.policy.limits(Role(context.actor.value)).max_tool_calls

    @staticmethod
    def _approved(
        state: RunProjection, context: ToolContext, tool: ToolDefinition
    ) -> bool:
        decision = state.decisions.get(str(context.approval_id))
        binding = state.bindings.get(str(context.approval_id))
        delivery = state.delivery
        return bool(
            decision is not None
            and binding is not None
            and decision.decision_type == DecisionType.APPROVAL
            and decision.status == DecisionStatus.RESOLVED
            and decision.selected_action == Action.APPROVE
            and binding.consumed
            and binding.action == tool.approval_action
            and decision.spec_id == context.spec_id
            and decision.commit_sha == context.commit_sha == delivery.commit_sha
            and decision.pr_url == delivery.pr_url
            and delivery.checks_passed is True
            and (delivery.merged_sha is not None) == tool.requires_merged
        )

    def _operation(self, context: ToolContext, operation_id) -> OperationRecord | None:
        return self.ledger.state(context.run_id).operations.get(str(operation_id))

    def _advance(
        self, context, operation_id, event_type, data=None, evidence=()
    ) -> None:
        operation = self._operation(context, operation_id)
        if operation.operation_attempt_id is not None:
            data = {
                "operation_attempt_id": operation.operation_attempt_id,
                **(data or {}),
            }
        self.ledger.record(
            context.run_id,
            event_type,
            f"{operation_id}:{operation.revision}",
            data,
            spec_id=context.spec_id,
            operation_id=operation_id,
            evidence=evidence,
        )

    def _finish(
        self, context, operation_id, event_type, error: ExecutionError
    ) -> ToolResult:
        self._advance(context, operation_id, event_type, {"error": error})
        return self._result(context, operation_id)

    def _pause(self, context, operation_id, error: ExecutionError) -> ToolResult:
        status = self._operation(context, operation_id).status
        if status == ToolStatus.PAUSED:
            return self._result(context, operation_id)
        if status == ToolStatus.VALIDATING:
            self._advance(context, operation_id, "tool.reconciling")
        return self._finish(context, operation_id, "tool.paused", error)

    def _reject(
        self, context, tool, call, operation_id, error: ExecutionError
    ) -> ToolResult:
        """Deny an operation that has not taken effect."""
        if error.code not in HOLDS:
            return self._finish(context, operation_id, "tool.denied", error)
        # Revoking an approved operation also spends the approval: lifting it needs a new one.
        approval = str(context.approval_id)
        if (
            error.code == "revoked"
            and tool.requires_approval
            and approval in self.ledger.state(context.run_id).bindings
        ):
            self.ledger.record(
                context.run_id,
                "human.invalidated",
                approval,
                {"decision_id": approval},
                spec_id=context.spec_id,
            )
        return self._refuse(context, call, operation_id, error)

    def _refuse(
        self,
        context,
        call,
        operation_id,
        error: ExecutionError,
        status: ToolStatus = ToolStatus.DENIED,
    ) -> ToolResult:
        """Turn a caller away from a recorded operation without rewriting what happened to it."""
        self.ledger.record(
            context.run_id,
            "tool.access_denied",
            f"{operation_id}:{uuid4()}",
            {"actor": context.actor, "error": error},
            spec_id=context.spec_id,
            operation_id=operation_id,
        )
        return ToolResult(
            operation_id=operation_id,
            call_id=call.call_id,
            name=call.name,
            status=status,
            error=error,
        )

    def _result(self, context, operation_id, *, reused: bool = False) -> ToolResult:
        operation = self._operation(context, operation_id)
        output = (
            self.ledger.evidence(operation.result_ref) if operation.result_ref else None
        )
        return ToolResult(
            operation_id=operation_id,
            name=operation.name,
            status=operation.status,
            output=output,
            call_id=self.ledger.find(
                context.run_id, "tool.requested", str(operation_id)
            ).data["call_id"],
            result_ref=operation.result_ref,
            error=operation.error,
            reused=reused,
        )
