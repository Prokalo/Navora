"""The single path from a requested operation to its effect.

Claim -> identity and authority -> ledger check -> argument validation -> budget ->
intent -> execution -> output validation -> redaction -> outcome. Default deny.

`_access` is authority over a request: it also guards reconciliation and cached results.
`_authorize` adds what a new effect needs, and runs again before every attempt.
"""

import fcntl
import logging
import os
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from fnmatch import fnmatch
from pathlib import Path
from uuid import UUID, uuid4

from navora.backoff import Randomness
from navora.config import ConfigurationError
from navora.contracts.budgets import RetryBudgetState, ScopeKind, counter_key
from navora.contracts.committed_events import (
    OperationDispatchIntent,
    OperationRecoveryRecorded,
    OperationSettled,
)
from navora.contracts.execution import (
    BudgetKind,
    OperationRecord,
    ReplayPolicy,
    RetryDecision,
    Route,
    ToolStatus,
)
from navora.contracts.lifecycle import TransitionRejected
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
from navora.control import Action as ControlAction
from navora.control import ExecutionControl
from navora.graph.attempts import (
    REASONS,
    gate_retry,
    restore_watchdog,
)
from navora.graph.retry import RecoveryEvidence, RecoveryOutcome, RetryEngine
from navora.graph.supervised import Context, Outcome, run_supervised, thread_control
from navora.graph.timing import durable_watchdog
from navora.identifiers import derive
from navora.ledger.locks import maintenance_lock
from navora.ledger.projection import BudgetExhausted, RunProjection
from navora.ledger.redaction import REDACTED, redact
from navora.ledger.store import (
    DispatchSettlementRejected,
    Ledger,
    PersistenceFailure,
    canonical,
    evidence_ref,
    plain,
)
from navora.policy import Policy
from navora.sandbox.admission import IsolatedHandler, Sandbox, admits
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
from navora.tools.retrieval import (
    EVIDENCE_RETRIEVAL,
    redact_tool_output,
    retrieved_refs,
    visible_evidence,
)
from navora.watchdog import TIMEOUTS, OperationTimeout, Signal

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

# Execution controls by (ledger path, run), shared by every ToolEngine and AgentGraph of the process:
# Keep the worker handles shared while the authoritative quarantine comes from the ledger.
_CONTROLS: dict[tuple[str, UUID], tuple[ExecutionControl, list, int]] = {}
_CONTROLS_LOCK = threading.Lock()


def clear_controls() -> None:
    """Forget every process-local control for restart tests."""
    with _CONTROLS_LOCK:
        _CONTROLS.clear()


# Answers about the present rather than about the operation. They are never recorded as its
# outcome, and a graph must not consume them: it holds and asks again later.
# How often the supervisor looks at a running handler.
SUPERVISION_POLL = 0.05

HOLDS = frozenset(
    {
        "revoked",
        "revocation_unverifiable",
        "binding_mismatch",
        "unassigned_repository",
        "unassigned_workspace",
        "reconciliation_denied",
        "in_flight",
        "operation_quarantined",
    }
)


def _error(category: ErrorCategory, code: str, message: str) -> ExecutionError:
    return ExecutionError(code=code, message=message, kind=category)


class ToolHold(RuntimeError):
    """A graph step cannot continue for now. Its node is not checkpointed, so resume repeats it."""

    def __init__(self, result: ToolResult):
        super().__init__(result.error.message)
        self.error, self.operation_id = result.error, result.operation_id


class _DispatchDeadline(OperationTimeout):
    """A timeout observed before the adapter entered."""


class _DispatchDenied(Exception):
    def __init__(self, error: ExecutionError):
        self.error = error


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
_CONTAINED = _error(
    ErrorCategory.AUTHORIZATION_DENIED,
    "operation_quarantined",
    "The operation's worker could not be stopped; it is contained until a human verifies it",
)
_UNVERIFIABLE = _error(
    ErrorCategory.UNCERTAIN_SIDE_EFFECT,
    "reconciliation_denied",
    "No current authority to verify the effect",
)
_INCOMPLETE_STOP = _error(
    ErrorCategory.UNCERTAIN_SIDE_EFFECT,
    "quarantined",
    "The stopped operation is contained until its effect is verified and release is authorized",
)
_STALE_PROOF = _error(
    ErrorCategory.UNCERTAIN_SIDE_EFFECT,
    "recovery_unproven",
    "The dispatch no longer has a verified no-effect settlement",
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
        sleep: Callable[[float], None] | None = None,
        crash: Callable[[str], None] = lambda point: None,
        monotonic: Callable[[], float] = time.monotonic,
        alert: Callable[..., None] = lambda **fields: None,
        pins: dict | None = None,
        revocations: Callable[[], Revocations | None] = Revocations,
        repository: Path | None = None,
        workspaces: Path | None = None,
        sandbox: bool | Sandbox = False,
        defaults: tuple[ToolIdentity, ...] = (),
        bound: bool = False,
        randomness: Randomness | None = None,
    ):
        """`repository` and `workspaces` are the assigned roots; without them the caller is trusted.

        `defaults` choose a version for names the policy leaves open; the policy wins.
        `bound` (set by `Runtime`) requires each run's pinned configuration to be this policy.
        `sandbox`: True is the simulated flag and admits mocks only; a real controlled-execution tool needs an
        admitted `Sandbox` and an `IsolatedHandler` bound to that same object (SPEC-003.4 S06, S13).
        `randomness` draws the backoff jitter; a retry's drawn delay is recorded and reused on replay.
        `sleep` is a test fake; by default backoff really waits, in slices that notice a cancellation.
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
        self.retry, self.randomness = RetryEngine(ledger, policy), randomness
        self.revocations, self.sandbox = revocations, sandbox
        self.repository = Path(repository).resolve() if repository is not None else None
        self.workspaces = Path(workspaces).resolve() if workspaces is not None else None

    def control_for(self, run_id: UUID) -> ExecutionControl:
        """The one execution control of a run on this ledger, shared by every engine of the process."""
        key = (str(self.ledger.path.resolve()), run_id)
        with _CONTROLS_LOCK:
            head = self.ledger.head(run_id)
            if (entry := _CONTROLS.get(key)) is None:
                owner = [self]

                def record(kind: str, name: str, data: dict) -> None:
                    # The latest engine writes: an earlier one's ledger handle may be gone.
                    owner[0].ledger._record_control(
                        run_id, kind, f"control:{name}", data
                    )

                control = thread_control(
                    record,
                    grace_seconds=self.policy.factory.execution_control.cancellation_grace_seconds,
                    clock=lambda: owner[0].monotonic(),
                    last_sequence=head,
                )
                entry = (control, owner, 0)
            control, owner, cursor = entry
            owner[0] = self
            for fact in (
                self.ledger._control_updates(run_id, cursor) if head > cursor else ()
            ):
                scope = str(fact.data["scope"])
                if fact.type == "control.requested":
                    control.restore_request(
                        fact.key, scope, ControlAction(fact.data["action"])
                    )
                elif fact.type == "control.terminated":
                    control.restore_termination(
                        fact.key, fact.data["outcome"] != "unconfirmed"
                    )
                elif fact.type == "control.released":
                    control.restore_release(scope)
                else:
                    control.restore_quarantine(scope, True)
                head = max(head, fact.sequence)
            _CONTROLS[key] = (control, owner, head)
            return control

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
        denial = None
        if state.preclassification is not None:
            denial = _deny(
                "classification_required",
                "Tool dispatch requires a classified specification",
            )
        elif state.config_version is None or (
            self.bound and not self._matches_pin(context.run_id, state.config_version)
        ):  # decision 4: nothing recorded, nothing run
            denial = _UNPINNED if state.config_version is None else _MISMATCHED
        if denial is not None:
            return ToolResult(
                operation_id=operation_id,
                call_id=call.call_id,
                name=call.name,
                status=ToolStatus.DENIED,
                error=denial,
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
        with maintenance_lock(self.ledger.path), open(path, "a") as handle:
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
            self.ledger._record_tool_fact(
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
                evidence=(call.arguments,),
            )
            operation = self._known(context, operation_id)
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
        assert tool is not None
        if self.dispatch_held(
            context.run_id, context.spec_id, context.execution_id, operation_id
        ):
            if operation.status in _INTERRUPTED and self._recover_quarantine(
                context.run_id, operation
            ):
                return self._pause(context, operation_id, _INCOMPLETE_STOP)
            return self._refuse(
                context, call, operation_id, _CONTAINED, status=ToolStatus.PAUSED
            )
        if operation.status in _TERMINAL:
            return self._result(context, operation_id, reused=True)
        if legacy and tool.replay_policy != ReplayPolicy.SAFE_READ:
            if operation.status in _INTERRUPTED:
                return self._pause(context, operation_id, _LEGACY)
            return self._refuse(
                context, call, operation_id, _LEGACY, status=ToolStatus.PAUSED
            )
        resumed = self._known(context, operation_id).status == ToolStatus.RUNNING
        if resumed and (decision := self._classification(context.run_id, operation)):
            resumed = False
            if (
                resolved := self._resume_classified(
                    context, tool, call, operation, decision
                )
            ) is not None:
                return resolved
        elif resumed:  # a dispatch the crash cut short is recovered as the same attempt
            if (
                recovered := self._recover(context, tool, call, operation_id)
            ) is not None:
                return recovered
        elif (
            operation.status in _INTERRUPTED
            and not (
                operation.status == ToolStatus.RETRYING
                and tool.replay_policy != ReplayPolicy.SAFE_READ
                and self._settled(context.run_id, operation_id, operation.attempts)
            )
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
                    controller_cap=(
                        self.policy.factory.budgets.max_controller_calls
                        if context.actor == Actor.CONTROLLER
                        else None
                    ),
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
        return self._run(context, tool, arguments, call, operation_id, resumed=resumed)

    def settle(self, run_id, operation_id) -> ToolStatus:
        """Reconcile one interrupted operation from its recorded request, without executing it."""
        pinned = self.ledger.state(
            run_id
        ).pinned_config_ref()  # decision 4; raises, records nothing
        if self.bound and not self._matches_pin(run_id, pinned):
            raise ConfigurationError(_MISMATCHED.message)
        with self._claim(operation_id) as held:
            operation = self.ledger.state(run_id).operations[str(operation_id)]
            if (
                not held
                or operation.status not in _INTERRUPTED
                or (
                    self._contained(run_id, operation_id)
                    and not self._idle(run_id, operation_id)
                )
            ):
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
            if self._recover_quarantine(run_id, operation):
                return self._pause(context, operation_id, _INCOMPLETE_STOP).status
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
                # A dispatch cut short (no failure was decided) is redispatched as the SAME attempt
                # (M5): it stays RUNNING so execute() recovers it in place, with no new attempt number
                # or reservation. Anything else becomes RETRYING and is gated like a retry.
                cut_short = operation.status == ToolStatus.RUNNING
                if cut_short and (decision := self._classification(run_id, operation)):
                    self._resume_classified(context, tool, call, operation, decision)
                    return self._known(context, operation_id).status
                if (
                    cut_short
                    and tool is not None
                    and tool.replay_policy == ReplayPolicy.RECONCILE
                    and self._settled(run_id, operation_id, operation.attempts)
                ):
                    return (
                        ToolStatus.RETRYING
                    )  # already proven: the adapter is asked once
                outcome = self._reconcile(
                    context, tool, call, operation_id, in_place=cut_short
                )
                if cut_short and outcome is None:
                    return (
                        ToolStatus.RETRYING
                    )  # cleared to redispatch; nothing is recorded yet
            return self._operation(context, operation_id).status

    def _redispatches(self, run_id, operation_id) -> int:
        """Counted per operation, so a crash loop that spans retries cannot reset the bound."""
        prefix = f"{operation_id}:"
        return sum(
            item.type == "retry.recovery"
            and item.key.startswith(prefix)
            and ":redispatch:" in item.key
            for item in self.ledger.events(run_id)
        )

    def _classification(
        self, run_id: UUID, operation: OperationRecord
    ) -> RetryDecision | None:
        event = self.ledger.find(
            run_id, "retry.decided", f"{operation.operation_id}:{operation.attempts}"
        )
        return RetryDecision.model_validate(event.data["decision"]) if event else None

    def _resume_classified(
        self, context, tool, call, operation, decision: RetryDecision
    ):
        """Recover a committed failure route before entering the ordinary retry gate."""
        op = operation.operation_id
        if decision.route not in (Route.RUNTIME_RETRY, Route.RECONCILE):
            return self._pause(context, op, _INCOMPLETE_STOP)
        if tool.replay_policy != ReplayPolicy.SAFE_READ and not self._settled(
            context.run_id, op, operation.attempts
        ):
            return self._reconcile(context, tool, call, op)
        error = _error(decision.category, "transient", decision.reason)
        if tool.replay_policy == ReplayPolicy.NEVER:
            return self._finish(context, op, "tool.failed", error)
        self._advance(context, op, "tool.retrying", {"error": error})
        return None

    def _verdict_key(self, run_id, operation_id, attempt) -> str:
        """Names the NOT_EXECUTED verdicts for this attempt and redispatch count: a redispatch makes them stale."""
        return f"{operation_id}:{attempt}:settled:{self._redispatches(run_id, operation_id)}"

    def _verdicts(self, run_id, operation_id, attempt):
        base = self._verdict_key(run_id, operation_id, attempt)
        return [
            item
            for item in self.ledger.events(run_id)
            if item.type == "retry.recovery" and item.key.split("#")[0] == base
        ]

    def _settled(self, run_id, operation_id, attempt) -> bool:
        """A recorded 'nothing took effect' verdict still authorizes a redispatch only while fresh.

        An old verdict says nothing about a request that was still in flight when it was given, so a
        stale one is ignored: the adapter is asked again, and anything short of NOT_EXECUTED pauses.
        """
        intent, verdict = self.ledger._latest_tool_effects(run_id, operation_id)
        if intent is not None:
            return (
                isinstance(intent.payload, OperationDispatchIntent)
                and intent.payload.attempt_ordinal == attempt
                and self.ledger._fresh_no_effect(
                    self.ledger.state(run_id), intent, verdict, self.ledger.clock()
                )
            )
        verdicts = self._verdicts(run_id, operation_id, attempt)
        return bool(verdicts and self.ledger._has_verified_settlement(verdicts[-1]))

    def _next_verdict_key(self, run_id, operation_id, attempt) -> str:
        base = self._verdict_key(run_id, operation_id, attempt)
        count = len(self._verdicts(run_id, operation_id, attempt))
        return base if not count else f"{base}#{count}"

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
        self,
        context,
        tool: ToolDefinition,
        arguments,
        call,
        operation_id,
        *,
        resumed: bool = False,
    ) -> ToolResult:
        """`resumed`: the first dispatch is a crashed one being recovered, so it is the same attempt."""
        attempts_allowed = 1 + self.policy.factory.retries.runtime
        handler = self.registry.bindings[tool.name, tool.version].handler
        # One watchdog for the whole operation: a retry never resets the hard deadline (WD18).
        watchdog, report = self._watch(context, tool, operation_id)
        if resumed and tool.replay_policy != ReplayPolicy.SAFE_READ:
            # Reconciliation established that the prior physical dispatch did not take effect.
            watchdog.new_dispatch()
        control = self.control_for(context.run_id)
        parent = self._dispatch_scope(
            control, context.run_id, context.spec_id, context.execution_id, operation_id
        )

        def cancelled() -> (
            bool
        ):  # the same authority and run-state check as before a dispatch
            return bool(self._authorize(context, tool, arguments, operation_id))

        def stopped(code: str) -> ToolResult:
            error = _error(ErrorCategory.TRANSIENT_FAILURE, code, REASONS[code])
            return self._finish(context, operation_id, "tool.failed", error)

        def classified(error: ExecutionError, retry_after: float | None = None) -> None:
            attempts = self._known(context, operation_id).attempts
            self.retry.audit(
                context.run_id,
                f"{operation_id}:{attempts}",
                self.retry.decide(error),
                retry_after=retry_after,
            )

        def timed_out() -> bool:
            return bool(TIMEOUTS & set(report(watchdog.poll(), interrupt=False)))

        def stamp() -> None:
            """Elapsed time when an attempt fails, so a restart before the retry is scheduled keeps it."""
            watchdog.checkpoint()
            key = f"{operation_id}:{self._known(context, operation_id).attempts}:end"
            if self.ledger.find(context.run_id, "execution.progress", key) is None:
                self.ledger._record_tool_fact(
                    context.run_id,
                    "execution.progress",
                    key,
                    {
                        "operation_id": operation_id,
                        "elapsed_seconds": watchdog.snapshot().active_seconds,
                    },
                    spec_id=context.spec_id,
                    operation_id=operation_id,
                )

        while True:
            operation = self._known(context, operation_id)
            if operation.attempts >= attempts_allowed and not resumed:
                return stopped("retries_exhausted")
            # A retry follows a classified failure; recovering an interrupted dispatch is not one.
            # Reached RETRYING with attempts behind it, so this dispatch is a retry: it is gated.
            if (
                not resumed
                and operation.attempts
                and operation.status == ToolStatus.RETRYING
            ):
                watchdog.new_dispatch()
                if (
                    timed_out()
                ):  # no reservation is spent on a dispatch that cannot happen
                    return stopped("deadline_exhausted")
                gate = gate_retry(
                    ledger=self.ledger,
                    retry=self.retry,
                    policy=self.policy,
                    run_id=context.run_id,
                    operation_id=operation_id,
                    ordinal=operation.attempts,
                    watchdog=watchdog,
                    cancelled=cancelled,
                    sleep=self.sleep,
                    clock=self.monotonic,
                    randomness=self.randomness,
                )
                if gate.reason == "cancelled":
                    return self._reject(
                        context,
                        tool,
                        call,
                        operation_id,
                        self._authorize(context, tool, arguments, operation_id)
                        or _deny("run_finished", "Stopped during backoff"),
                    )
                if not gate.proceed or timed_out():
                    return stopped(
                        gate.reason if not gate.proceed else "deadline_exhausted"
                    )
            # Authority may have changed during backoff, reconciliation or a restart.
            if denial := self._authorize(context, tool, arguments, operation_id):
                if resumed:  # still RUNNING: only a retrying operation can be denied
                    self._advance(context, operation_id, "tool.retrying")
                return self._reject(context, tool, call, operation_id, denial)
            signals = watchdog.poll()
            if operation.attempts:
                signals = report(signals, interrupt=False)
            if TIMEOUTS & set(signals):
                watchdog.checkpoint()
                if operation.attempts:
                    return stopped("deadline_exhausted")
                return self._reject(
                    context,
                    tool,
                    call,
                    operation_id,
                    _deny("deadline_exhausted", REASONS["deadline_exhausted"]),
                )
            if (
                operation.attempts
                and tool.replay_policy != ReplayPolicy.SAFE_READ
                and not self._settled(context.run_id, operation_id, operation.attempts)
            ):
                if (
                    result := self._reconcile(
                        context, tool, call, operation_id, in_place=resumed
                    )
                ) is not None:
                    return result
                operation = self._known(context, operation_id)
                if denial := self._authorize(context, tool, arguments, operation_id):
                    if resumed:
                        self._advance(context, operation_id, "tool.retrying")
                    return self._reject(context, tool, call, operation_id, denial)
            watchdog.checkpoint()
            predecessor = operation
            try:
                intent = self.ledger._record_tool_dispatch(
                    context.run_id,
                    operation,
                    tool,
                    redispatch=(
                        self._redispatches(context.run_id, operation_id) + 1
                        if resumed
                        else None
                    ),
                )
            except DispatchSettlementRejected:
                return self._pause(context, operation_id, _STALE_PROOF)
            resumed = False
            self.crash("before_execution")
            operation = self._known(context, operation_id)
            attempt, attempt_id = operation.attempts, operation.operation_attempt_id
            dispatch_id = (
                intent.event_id if intent.type == "operation.dispatch_intent" else None
            )
            observed_at = None

            def work(
                ctx: Context,
                attempt_id=attempt_id,
                intent=intent,
                predecessor=predecessor,
            ):
                nonlocal observed_at

                def guarded(milestone: str = "progress") -> None:
                    with (
                        ctx.guard()
                    ):  # serialized with the supervisor; refused once abandoned
                        before = watchdog.state.progress_events
                        signals = watchdog.progress(milestone)
                        if watchdog.state.progress_events != before:
                            watchdog.checkpoint()
                        report(signals, interrupt=True)

                invocation = replace(
                    context,
                    operation_id=operation_id,
                    operation_attempt_id=attempt_id,
                    dispatch_id=intent.event_id,
                    progress=guarded,
                    cancel=ctx.token,
                    current_revocations=self._current_revocations,
                )
                with ctx.guard():
                    signals = watchdog.poll(admission=True)
                    while True:
                        if signals:
                            signals = report(signals, interrupt=False)
                            if expired := TIMEOUTS & set(signals):
                                raise _DispatchDeadline(min(expired))
                        if denial := self._authorize(
                            context, tool, arguments, operation_id
                        ):
                            raise _DispatchDenied(denial)
                        if not self.ledger._admit_tool_dispatch(
                            intent, predecessor, tool
                        ):
                            raise _DispatchDenied(_CONTAINED)
                        signals = watchdog.poll(admission=True)
                        if expired := TIMEOUTS & set(signals):
                            raise _DispatchDeadline(min(expired))
                        if not signals:
                            break
                    ctx.enter()
                try:
                    return handler(invocation, arguments)
                finally:
                    observed_at = self.ledger.clock()

            try:
                supervised = run_supervised(
                    work,
                    control=control,
                    scope=f"{operation_id}:{attempt}",
                    operation_id=str(attempt_id),
                    parent_scope=parent,
                    watchdog=watchdog,
                    report=lambda signals: report(signals, interrupt=False),
                    cancelled=cancelled,
                    poll_seconds=SUPERVISION_POLL,
                )
                report(
                    supervised.signals, interrupt=False
                )  # a deadline is always recorded
                if supervised.outcome == Outcome.QUARANTINED:
                    stamp()
                    return self._quarantine(
                        context,
                        tool,
                        operation_id,
                        parent,
                        supervised.reason,
                        classified,
                    )
                if supervised.outcome == Outcome.CANCELLED:
                    stamp()
                    return self._cancelled(context, tool, arguments, call, operation_id)
                if supervised.outcome == Outcome.TIMEOUT:
                    if not supervised.entered:
                        stamp()
                        return stopped("deadline_exhausted")
                    raise OperationTimeout(Signal(supervised.reason))
                output = supervised.value
                # A read that overran is discarded; a mutation that returned has a known outcome.
                report(
                    watchdog.poll(),
                    interrupt=tool.replay_policy == ReplayPolicy.SAFE_READ,
                )
                self.crash("after_effect")
            except _DispatchDeadline as timeout:
                report((timeout.signal,), interrupt=False)
                stamp()
                return stopped("deadline_exhausted")
            except _DispatchDenied as denied:
                if denied.error == _CONTAINED:
                    return self._pause(context, operation_id, _CONTAINED)
                self._advance(context, operation_id, "tool.retrying")
                return self._reject(context, tool, call, operation_id, denied.error)
            except DispatchSettlementRejected:
                return self._pause(context, operation_id, _STALE_PROOF)
            except (TransientFailure, OperationTimeout) as failure:
                if isinstance(failure, TransientFailure):
                    self._record_settlement(
                        context,
                        tool,
                        operation_id,
                        "no_effect",
                        "handler",
                        dispatch_id=dispatch_id,
                        observed_at=observed_at,
                    )
                stamp()
                error = _error(
                    ErrorCategory.TRANSIENT_FAILURE,
                    "transient",
                    "The operation failed transiently",
                )
                classified(error, getattr(failure, "retry_after", None))
                if (
                    isinstance(failure, OperationTimeout)
                    and tool.replay_policy != ReplayPolicy.SAFE_READ
                ):
                    if (
                        resolved := self._reconcile(context, tool, call, operation_id)
                    ) is not None:
                        return resolved
                    continue
                attempts = self._known(context, operation_id).attempts
                if (
                    attempts >= attempts_allowed
                    or tool.replay_policy == ReplayPolicy.NEVER
                ):
                    return self._finish(context, operation_id, "tool.failed", error)
                self._advance(context, operation_id, "tool.retrying", {"error": error})
                continue  # the backoff waits at the top, behind the reservation
            except PersistenceFailure:
                raise
            # A tool may have failed after applying an effect.
            except Exception as failure:  # noqa: BLE001
                stamp()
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
                classified(
                    _error(
                        ErrorCategory.UNCERTAIN_SIDE_EFFECT,
                        "uncertain_effect",
                        "The effect of the attempt is unverified",
                    )
                )
                if (
                    resolved := self._reconcile(context, tool, call, operation_id)
                ) is not None:
                    return resolved
                continue
            return self._complete(
                context, tool, operation_id, output, dispatch_id, observed_at
            )

    def _dispatch_scope(
        self,
        control: ExecutionControl,
        run_id: UUID,
        spec_id: UUID,
        execution_id: UUID | None = None,
        operation_id: UUID | None = None,
    ) -> str:
        """Connect handlers to their run, ancestor specifications and invocation."""
        specs = self.ledger.state(run_id).specs
        lineage = [str(spec_id)]
        spec = specs.get(str(spec_id))
        while spec is not None and spec.parent_spec_id is not None:
            lineage.append(str(spec.parent_spec_id))
            spec = specs.get(str(spec.parent_spec_id))
        scopes = [
            f"run:{run_id}",
            *reversed(lineage),
            *(
                str(scope)
                for scope in (execution_id, operation_id)
                if scope is not None
            ),
        ]
        with _CONTROLS_LOCK:
            parent = None
            for name in scopes:
                try:
                    control.token(name)
                except KeyError:
                    control.register(name, parent=parent, status=Status.RUNNING)
                parent = name
        return scopes[-1]

    def _idle(self, run_id: UUID, operation_id: UUID) -> bool:
        control = self.control_for(run_id)
        try:
            if control.quarantined(str(operation_id)):
                operation = self.ledger.state(run_id).operations.get(str(operation_id))
                if operation is None or operation.spec_id is None:
                    return False
                self._dispatch_scope(
                    control, run_id, operation.spec_id, operation_id=operation_id
                )
            return control.idle(str(operation_id))
        except KeyError:
            return False

    def release_authorized(self, run_id: UUID, authorization: str) -> bool:
        """A consumed RELEASE_QUARANTINE decision that has released nothing yet."""
        state = self.ledger.state(run_id)
        decision, binding = (
            state.decisions.get(authorization),
            state.bindings.get(authorization),
        )
        return (
            decision is not None
            and binding is not None
            and binding.consumed
            and decision.selected_action == Action.RELEASE_QUARANTINE
            and not any(
                event.type == "control.released"
                and event.data.get("decision") == authorization
                for event in self.ledger.events(run_id)
            )
        )

    def release(self, run_id: UUID, operation_id: UUID, authorization: str) -> bool:
        """Lift the containment of one operation; False while it is not provably safe.

        A worker that may still act, or an effect the adapter cannot verify, keeps it closed.
        """
        if not self.release_authorized(run_id, authorization):
            return False
        state = self.ledger.state(run_id)
        if state.bindings[
            authorization
        ].action != self.ledger.quarantine_release_action(
            run_id, str(operation_id)
        ) or not self._idle(
            run_id, operation_id
        ):
            return False
        # An answer given before this quarantine was not about it.
        spent = self.ledger.find(run_id, "human.consumed", authorization)
        quarantined = [
            event.sequence
            for event in self.ledger.events(run_id)
            if event.type == "control.quarantined"
            and event.data.get("scope") == str(operation_id)
        ]
        if spent is None or (quarantined and spent.sequence < quarantined[-1]):
            return False
        control = self.control_for(run_id)
        if self.settle(run_id, operation_id) in {
            ToolStatus.RUNNING,
            ToolStatus.VALIDATING,
            ToolStatus.RECONCILING,
            ToolStatus.PAUSED,
        }:
            return False
        control.settle_below(str(operation_id), "verified by reconciliation")
        try:
            return control.release(str(operation_id), authorization)
        except TransitionRejected:
            return False

    def _contained(self, run_id: UUID, operation_id: UUID) -> bool:
        return self.control_for(run_id).quarantined(str(operation_id))

    @staticmethod
    def _operation_held(control: ExecutionControl, operation: OperationRecord) -> bool:
        scope = str(operation.operation_id)
        return control.blocked(scope) or (
            operation.status in _INTERRUPTED
            and control.blocked(f"{scope}:{operation.attempts}")
        )

    def _recover_quarantine(self, run_id: UUID, operation: OperationRecord) -> bool:
        control = self.control_for(run_id)
        return self._operation_held(control, operation) and (
            self.ledger._recover_tool_quarantine(run_id, operation)
            or (
                operation.status == ToolStatus.RUNNING
                and control.quarantined(str(operation.operation_id))
            )
        )

    def held_specs(self, run_id: UUID) -> set[UUID]:
        state = self.ledger.state(run_id)
        control = self.control_for(run_id)
        return {
            spec.spec_id
            for spec in state.specs.values()
            if control.blocked(str(spec.spec_id))
        } | {
            operation.spec_id
            for operation in state.operations.values()
            if operation.spec_id is not None
            and self._operation_held(control, operation)
        }

    def dispatch_held(
        self, run_id: UUID, spec_id: UUID, execution_id: UUID | None, operation_id: UUID
    ) -> bool:
        control = self.control_for(run_id)
        if any(
            control.blocked(str(scope))
            for scope in (f"run:{run_id}", execution_id, operation_id)
        ):
            return True
        state = self.ledger.state(run_id)
        operation = state.operations.get(str(operation_id))
        if operation is not None and self._operation_held(control, operation):
            return True
        scopes = [spec_id]
        for scope in scopes:
            spec = state.specs.get(str(scope))
            if control.blocked(str(scope)) or (
                scope != spec_id
                and spec is not None
                and spec.status == Status.CANCELLED
            ):
                return True
            child = state.child_specs.get(str(scope))
            if child:
                for dependency in child.dependency_ids:
                    if dependency not in scopes:
                        scopes.append(dependency)
                    if any(
                        operation.spec_id == dependency
                        and self._operation_held(control, operation)
                        for operation in state.operations.values()
                    ):
                        return True
            if (
                spec is not None
                and spec.parent_spec_id is not None
                and spec.parent_spec_id not in scopes
            ):
                scopes.append(spec.parent_spec_id)
        return False

    def _quarantine(
        self, context, tool, operation_id, scope, reason, classified
    ) -> ToolResult:
        """The worker did not stop and cannot be killed: contain the operation and pause it for a human."""
        self.control_for(context.run_id).quarantine(scope, reason)
        mutating = tool.replay_policy != ReplayPolicy.SAFE_READ
        error = _error(
            (
                ErrorCategory.UNCERTAIN_SIDE_EFFECT
                if mutating
                else ErrorCategory.INTERRUPTED
            ),
            "quarantined",
            "The worker could not be stopped; the operation is contained"
            + ("; its effect is unverified" if mutating else ""),
        )
        classified(error)
        try:  # a failed notification never undoes the containment
            self.alert(
                run_id=context.run_id,
                spec_id=context.spec_id,
                kind="execution.quarantined",
                dedup_key=f"quarantine:{operation_id}",
                message=f"{tool.name}: worker quarantined",
            )
        except PersistenceFailure:
            raise
        except Exception:  # noqa: BLE001
            logger.warning("Could not deliver quarantine notification")
        return self._pause(context, operation_id, error)

    def _cancelled(self, context, tool, arguments, call, operation_id) -> ToolResult:
        """A cancelled dispatch stopped in time: a mutation is reconciled first, never assumed unapplied."""
        denial = self._authorize(context, tool, arguments, operation_id) or _deny(
            "operation_cancelled", "The operation was cancelled while it ran"
        )
        if (resolved := self._reconcile(context, tool, call, operation_id)) is not None:
            return resolved
        return self._reject(context, tool, call, operation_id, denial)

    def _recover(self, context, tool, call, operation_id) -> ToolResult | None:
        """Decide what a dispatch cut short by a crash may do. None: dispatch it again, as the same attempt.

        It is never a retry: no attempt number, reservation or decision is added. Anything the ledger
        cannot prove safe pauses instead (RA recovery, RV18).
        """
        state = self.ledger.state(context.run_id)
        operation = state.operations[str(operation_id)]
        attempt = operation.attempts
        mutating = tool.replay_policy != ReplayPolicy.SAFE_READ
        evidence = RecoveryEvidence(
            reservation_committed=attempt < 2
            or f"runtime:{operation_id}:{attempt - 1}" in state.reservations,
            started=operation.operation_attempt_id is not None,
            result_ref=operation.result_ref,
            # The retries charged must be exactly those this attempt followed.
            conflicting=state.retry_counters.get(
                counter_key(BudgetKind.RUNTIME, operation_id), 0
            )
            != attempt - 1,
            side_effecting=mutating,
        )
        if attempt >= 2:
            outcome = self.retry.recover(
                context.run_id, f"runtime:{operation_id}:{attempt - 1}", evidence
            ).outcome
        else:  # the first attempt holds no reservation
            outcome = (
                RecoveryOutcome.PAUSE
                if evidence.conflicting
                else RecoveryOutcome.RECONCILE_FIRST
            )
        kind = (
            ErrorCategory.UNCERTAIN_SIDE_EFFECT
            if mutating
            else ErrorCategory.INTERRUPTED
        )
        if outcome == RecoveryOutcome.REUSE_RESULT:
            return self._result(context, operation_id)
        if outcome == RecoveryOutcome.RECONCILE_FIRST and mutating:
            if tool.replay_policy == ReplayPolicy.RECONCILE and self._settled(
                context.run_id, operation_id, attempt
            ):
                pass  # settle() recently proved nothing took effect since the last dispatch
            elif (
                resolved := self._reconcile(
                    context, tool, call, operation_id, in_place=True
                )
            ) is not None:
                return resolved
        elif outcome == RecoveryOutcome.PAUSE:
            return self._pause(
                context,
                operation_id,
                _error(
                    kind,
                    "recovery_unproven",
                    "Redispatch is not proven safe from the ledger",
                ),
            )
        # A crash loop must not become unbounded retries: the same attempt is redispatched a few times.
        # Counted per operation, so a loop that spans retries cannot reset the bound.
        count = self._redispatches(context.run_id, operation_id)
        if count >= 1 + self.policy.factory.retries.runtime:
            return self._pause(
                context,
                operation_id,
                _error(
                    kind, "recovery_exhausted", "Too many recoveries of one attempt"
                ),
            )
        return None

    def _watch(self, context, tool: ToolDefinition, operation_id):
        attempts = self._known(context, operation_id).attempts
        watchdog = durable_watchdog(
            self.ledger,
            context.run_id,
            context.spec_id,
            operation_id,
            getattr(self.policy.tools.timeouts, tool.timeout_class),
            clock=self.monotonic,
            notifications=self.policy.notifications,
            legacy=lambda: restore_watchdog(
                self.ledger, context.run_id, operation_id, attempts
            ),
            operation_id=operation_id,
            tool=tool,
            execution_id=context.execution_id,
        )
        seen: set[tuple[Signal, int]] = (
            set()
        )  # (signal, cycle): a re-armed warning repeats

        def budgets_ok() -> bool:
            return self._within_budgets(context, tool, operation_id, watchdog)

        def safe() -> bool:
            operation = self._known(context, operation_id)
            return (
                self._access(context, tool) is None
                and operation.status == ToolStatus.RUNNING
            )

        def soft_decision() -> tuple[Signal, ...]:
            decision = watchdog.evaluate_soft(budgets_ok(), safe())
            self.ledger._record_watchdog(
                context.run_id,
                "watchdog.soft_decision",
                f"{operation_id}:soft",
                {
                    "operation_id": operation_id,
                    "tool": tool.name,
                    **decision.model_dump(mode="json"),
                },
                spec_id=context.spec_id,
                operation_id=operation_id,
            )
            watchdog.checkpoint()
            return watchdog.poll()  # a denial latches a timeout

        def report(signals, *, interrupt: bool) -> tuple[Signal, ...]:
            signals = tuple(signals)
            if Signal.SOFT_DEADLINE in signals:
                signals += tuple(s for s in soft_decision() if s not in signals)
            operation = self._known(context, operation_id)
            attempt = operation.attempts
            # A latched timeout repeats on every poll; it is reported once.
            for signal in signals:
                timed_out = signal in TIMEOUTS
                cycle = 0 if timed_out else watchdog.state.cycle
                if (signal, cycle) in seen:
                    continue
                seen.add((signal, cycle))
                self.ledger._record_watchdog(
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
                        dedup_key=f"watchdog:{operation_id}:{attempt}:{signal}"
                        + (f":{cycle}" if cycle else ""),
                        message=f"{tool.name}: {signal}",
                    )
                except PersistenceFailure:
                    raise
                except Exception:  # noqa: BLE001
                    logger.warning("Could not deliver watchdog notification")
            if interrupt and (expired := TIMEOUTS & set(signals)):
                raise OperationTimeout(min(expired))
            return signals

        return watchdog, report

    def _within_budgets(self, context, tool, operation_id, watchdog) -> bool:
        """May this execution run past its soft deadline? Every budget it holds must still be sound."""
        state = self.ledger.state(context.run_id)
        operation = state.operations[str(operation_id)]
        retry = operation.attempts - 1
        try:  # the contract's own validator rejects a counter beyond its limit or ceiling
            RetryBudgetState(
                kind=BudgetKind.RUNTIME,
                scope_kind=ScopeKind.OPERATION,
                scope_id=operation_id,
                limit=self.policy.factory.retries.runtime,
                consumed=state.retry_counters.get(
                    counter_key(BudgetKind.RUNTIME, operation_id), 0
                ),
            )
        except ValueError:
            return False
        if retry >= 1 and f"runtime:{operation_id}:{retry}" not in state.reservations:
            return False  # a retry that was never reserved is not a continuation
        limit = self._budget(context, tool)
        if limit is not None and (
            sum(
                item.charged and item.execution_id == operation.execution_id
                for item in state.operations.values()
            )
            > limit
        ):
            return False
        return watchdog.snapshot().active_seconds < watchdog.timeout.absolute_seconds

    def _complete(
        self, context, tool, operation_id, output, dispatch_id, observed_at
    ) -> ToolResult:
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
            self._record_settlement(
                context,
                tool,
                operation_id,
                "unknown",
                "handler",
                dispatch_id=dispatch_id,
                observed_at=observed_at,
            )
            return self._pause(
                context,
                operation_id,
                _error(
                    ErrorCategory.UNCERTAIN_SIDE_EFFECT,
                    "invalid_tool_output",
                    "Effect unverified: invalid output",
                ),
            )
        self._record_settlement(
            context,
            tool,
            operation_id,
            "completed",
            "handler",
            content,
            dispatch_id=dispatch_id,
            observed_at=observed_at,
        )
        return self._commit_result(context, operation_id, content)

    def _commit_result(self, context, operation_id, content) -> ToolResult:
        self.crash("after_settlement")
        self._advance(
            context,
            operation_id,
            "tool.completed",
            {"result_ref": evidence_ref(content)},
            (content,),
        )
        self.crash("after_result")
        return self._result(context, operation_id)

    def _record_settlement(
        self,
        context,
        tool,
        operation_id,
        outcome,
        source,
        content=None,
        *,
        dispatch_id,
        observed_at,
    ):
        if dispatch_id is not None:
            result_ref = evidence_ref(content) if outcome == "completed" else None
            self.ledger._record_tool_settlement(
                context.run_id,
                operation_id,
                OperationSettled(
                    dispatch_event_id=dispatch_id,
                    adapter_version=tool.version,
                    outcome=outcome,
                    source=source,
                    result_ref=result_ref,
                    observed_at=observed_at,
                ),
                evidence=(content,) if result_ref is not None else (),
            )
            return
        if outcome == "no_effect":
            attempt = self._known(context, operation_id).attempts
            self.ledger._record_operation_recovery(
                context.run_id,
                self._next_verdict_key(context.run_id, operation_id, attempt),
                OperationRecoveryRecorded(
                    operation_id=operation_id,
                    ordinal=attempt,
                    outcome="not_executed",
                    observed_at=observed_at,
                ),
            )

    def _reconcile(
        self, context, tool, call, operation_id, *, in_place: bool = False
    ) -> ToolResult | None:
        """Settle a started operation with no recorded outcome. None means nothing took effect.

        Read-only, so it also serves cancelled runs; re-execution is authorized separately.
        in_place leaves the operation RUNNING when nothing took effect, so the same attempt
        can be dispatched again (a retry would need a new tool.started and attempt number).
        """
        if (
            not in_place
            and self._known(context, operation_id).status != ToolStatus.RECONCILING
        ):
            self._advance(context, operation_id, "tool.reconciling")
        intent, settlement = self.ledger._latest_tool_effects(
            context.run_id, operation_id
        )
        if (
            intent is not None
            and settlement is not None
            and isinstance(settlement.payload, OperationSettled)
            and settlement.payload.dispatch_event_id == intent.event_id
            and settlement.payload.result_ref is not None
        ):
            if in_place:
                self._advance(context, operation_id, "tool.validating")
            return self._commit_result(
                context,
                operation_id,
                self.ledger.evidence(settlement.payload.result_ref),
            )
        if tool is not None and tool.replay_policy == ReplayPolicy.SAFE_READ:
            if not in_place:
                self._advance(context, operation_id, "tool.retrying")
            return None
        # A reconciler runs the tool's code too: without current authority or isolation it is not called.
        if self._access(context, tool) or (tool is not None and self._isolation(tool)):
            return self._finish(context, operation_id, "tool.paused", _UNVERIFIABLE)
        outcome = None
        reconcile = (
            self.registry.bindings[tool.name, tool.version].reconcile
            if tool is not None
            else None
        )
        observed_at = None
        if reconcile is not None and tool.replay_policy != ReplayPolicy.NEVER:
            operation = self._known(context, operation_id)
            try:
                outcome = reconcile(
                    replace(
                        context,
                        operation_id=operation_id,
                        operation_attempt_id=operation.operation_attempt_id,
                        dispatch_id=(
                            intent.event_id
                            if intent is not None
                            else self.ledger._legacy_dispatch_id(
                                context.run_id, operation
                            )
                        ),
                    ),
                    tool.parse_input(call.arguments),
                )
            # An adapter failure leaves the effect unverified.
            except Exception:  # noqa: BLE001
                outcome = None
            finally:
                observed_at = self.ledger.clock()
        if outcome is NOT_EXECUTED:
            self._record_settlement(
                context,
                tool,
                operation_id,
                "no_effect",
                "reconciler",
                dispatch_id=intent.event_id if intent is not None else None,
                observed_at=observed_at,
            )
            if not in_place:
                self._advance(context, operation_id, "tool.retrying")
            return None
        if outcome is not None:
            try:
                content = _sanitized(tool, outcome)
            except ValueError:
                pass
            else:
                if in_place:  # RUNNING reaches COMPLETED only through validation
                    self._advance(context, operation_id, "tool.validating")
                self._record_settlement(
                    context,
                    tool,
                    operation_id,
                    "completed",
                    "reconciler",
                    content,
                    dispatch_id=intent.event_id if intent is not None else None,
                    observed_at=observed_at,
                )
                return self._commit_result(context, operation_id, content)
        if intent is not None and tool is not None:
            self._record_settlement(
                context,
                tool,
                operation_id,
                "unknown",
                "reconciler",
                dispatch_id=intent.event_id if intent is not None else None,
                observed_at=observed_at,
            )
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

    def _current_revocations(self) -> Revocations | None:
        try:
            current = self.revocations()
        # Fail closed if current revocations cannot be read.
        except Exception:  # noqa: BLE001
            current = None
        known = {name for name, _ in self.registry.definitions}
        if current is None or any(
            item.tool is not None and item.tool not in known for item in current.entries
        ):
            return None
        return current

    def readable_evidence(self, context: ToolContext) -> tuple[str, ...]:
        return visible_evidence(
            self.ledger, replace(context, current_revocations=self._current_revocations)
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
        current = self._current_revocations()
        if current is None:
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

    def _isolation(self, tool: ToolDefinition) -> ExecutionError | None:
        """The flag admits a mock; only a verified sandbox and the handler bound to it admit real code."""
        if tool.isolation != Isolation.SANDBOX:
            return None
        if tool.mock:
            return (
                None
                if self.sandbox
                else _deny("no_sandbox", "Controlled execution requires a sandbox")
            )
        if not admits(self.sandbox):
            return _deny("no_sandbox", "Real execution requires a verified sandbox")
        handler = self.registry.bindings[tool.name, tool.version].handler
        if not (
            isinstance(handler, IsolatedHandler)
            and type(handler).__call__
            is IsolatedHandler.__call__  # the call that always runs in the child
            and handler.sandbox is self.sandbox
        ):
            return _deny(
                "handler_not_isolated", "The handler is not bound to this sandbox"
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
        if denial := self._isolation(tool):
            return denial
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
            key = str(context.approval_id)
            # The revocation fact too: the clock may read earlier than it.
            if self.ledger.decision_expired(
                state.decisions[key], state.bindings[key]
            ) or (
                self.ledger.find(context.run_id, "human.invalidated", key) is not None
            ):
                return _deny(
                    "approval_expired",
                    "The authorization has expired or was revoked; a new one is required",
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
        """Logical tool calls per agent execution. Controller operations are capped by the ledger (O-26)."""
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

    def _known(self, context: ToolContext, operation_id) -> OperationRecord:
        operation = self._operation(context, operation_id)
        if operation is None:
            raise PersistenceFailure("Unknown operation")
        return operation

    def _advance(
        self,
        context,
        operation_id,
        event_type,
        data=None,
        evidence=(),
        controller_cap=None,
    ) -> None:
        operation = self._known(context, operation_id)
        if operation.operation_attempt_id is not None:
            data = {
                "operation_attempt_id": operation.operation_attempt_id,
                **(data or {}),
            }
        if event_type == "tool.completed":
            self.ledger._record_tool_result(
                context.run_id,
                f"{operation_id}:{operation.revision}",
                data or {},
                spec_id=context.spec_id,
                operation_id=operation_id,
                evidence=evidence,
            )
            return
        self.ledger._record_tool_fact(
            context.run_id,
            event_type,
            f"{operation_id}:{operation.revision}",
            data,
            spec_id=context.spec_id,
            operation_id=operation_id,
            evidence=evidence,
            controller_cap=controller_cap,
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
        if status in {ToolStatus.VALIDATING, ToolStatus.RETRYING}:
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
            self.ledger._invalidate_human(
                context.run_id, UUID(approval), context.spec_id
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
        self.ledger._record_tool_access_denial(
            context.run_id,
            f"{operation_id}:{uuid4()}",
            {"actor": context.actor, "error": error, "caller_spec_id": context.spec_id},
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
        assert operation is not None  # a result is only built for a recorded operation
        output = (
            self.ledger.evidence(operation.result_ref) if operation.result_ref else None
        )
        request = self.ledger.find(context.run_id, "tool.requested", str(operation_id))
        assert request is not None
        call_id = request.data["call_id"]
        assert isinstance(call_id, str)
        if operation.result_ref:
            denial = self._access(context, self.registry.get(operation.name))
            if denial is None and operation.name in EVIDENCE_RETRIEVAL:
                refs = (
                    retrieved_refs(operation.name, output)
                    if isinstance(output, dict)
                    else None
                )
                if refs is None or (
                    refs and not set(refs) <= set(self.readable_evidence(context))
                ):
                    denial = _deny(
                        "evidence_access_denied",
                        "Evidence is outside the caller's current scope",
                    )
            if denial:
                return self._refuse(
                    context,
                    ToolCall(call_id=call_id, name=operation.name, arguments={}),
                    operation_id,
                    denial,
                )
        return ToolResult(
            operation_id=operation_id,
            name=operation.name,
            status=operation.status,
            output=redact_tool_output(self.ledger, operation.name, output),
            call_id=call_id,
            result_ref=operation.result_ref,
            # Whoever handles a failure must be able to name the operation that failed.
            error=(
                operation.error.model_copy(update={"operation_id": operation_id})
                if operation.error and operation.error.operation_id is None
                else operation.error
            ),
            reused=reused,
        )
