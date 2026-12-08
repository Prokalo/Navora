"""The single path from a requested operation to its effect.

Ledger check -> authorization -> argument validation -> intent -> execution ->
output validation -> redaction -> outcome. Default deny at every step.
"""

import time
from collections.abc import Callable
from dataclasses import replace
from fnmatch import fnmatch
from pathlib import Path

from navora.contracts.execution import OperationRecord, ReplayPolicy, ToolStatus
from navora.contracts.state import Action, DecisionStatus, DecisionType, ErrorCategory, ExecutionError
from navora.identifiers import derive
from navora.ledger.projection import RunProjection
from navora.ledger.redaction import redact
from navora.ledger.store import Ledger, PersistenceFailure, evidence_ref, plain
from navora.policy import Policy
from navora.tools.contracts import (
    NOT_EXECUTED, Actor, Approval, Risk, ToolCall, ToolContext, ToolDefinition, ToolRegistry, ToolResult,
    TransientFailure, UncertainEffect, invalid_fields,
)
from navora.watchdog import TIMEOUTS, OperationTimeout, Watchdog

PROTECTED_NAMES = (".git", ".env", ".env.*", ".navora", "*.db", "*.db-wal", "*.db-shm", "*.pem", "id_rsa*")

_TERMINAL = {ToolStatus.COMPLETED, ToolStatus.DENIED, ToolStatus.FAILED}
_INTERRUPTED = {ToolStatus.RUNNING, ToolStatus.VALIDATING, ToolStatus.RECONCILING, ToolStatus.PAUSED}


def _error(category: ErrorCategory, code: str, message: str) -> ExecutionError:
    return ExecutionError(code=code, message=message, kind=category)


def path_violation(value: str, root: Path, protected: tuple[Path, ...]) -> bool:
    """Resolve symlinks and `..` before deciding whether a path stays inside its root."""
    if "\0" in value:
        return True
    root = root.resolve()
    resolved = (root / value).resolve()
    if not resolved.is_relative_to(root):
        return True
    if any(resolved == item or resolved.is_relative_to(item) for item in protected):
        return True
    return any(fnmatch(part.lower(), pattern) for part in resolved.relative_to(root).parts for pattern in PROTECTED_NAMES)


class ToolEngine:
    def __init__(
        self, ledger: Ledger, registry: ToolRegistry, policy: Policy, *,
        protected_paths: tuple[Path, ...] = (), sleep: Callable[[float], None] = time.sleep,
        crash: Callable[[str], None] = lambda point: None, monotonic: Callable[[], float] = time.monotonic,
        alert: Callable[..., None] = lambda **fields: None, pins: dict | None = None,
    ):
        self.monotonic, self.alert = monotonic, alert
        self.ledger, self.policy = ledger, policy
        self.registry = registry.freeze(disabled=policy.tools.disabled, selected=policy.tools.versions, pins=pins)
        self.protected = tuple(Path(item).resolve() for item in (ledger.path, *protected_paths))
        self.sleep, self.crash = sleep, crash

    def execute(self, context: ToolContext, call: ToolCall, *, operation_key: str) -> ToolResult:
        """`operation_key` is the caller's logical position; replaying it never repeats an effect."""
        operation_id = derive(context.run_id, "tool", operation_key)
        tool = self.registry.get(call.name)
        arguments_ref = evidence_ref(call.arguments)
        operation = self._operation(context, operation_id)
        if operation is None:
            self.ledger.record(
                context.run_id, "tool.requested", str(operation_id), {
                    "name": call.name, "version": tool.version if tool else None, "actor": context.actor,
                    "call_id": call.call_id, "arguments_ref": arguments_ref,
                    "replay_policy": tool.replay_policy if tool else ReplayPolicy.SAFE_READ,
                    "approval_id": context.approval_id,
                }, spec_id=context.spec_id, operation_id=operation_id, causation_id=context.execution_id,
                evidence=(call.arguments,),
            )
        else:
            request = self.ledger.find(context.run_id, "tool.requested", str(operation_id))
            if operation.name != call.name or request.data["arguments_ref"] != arguments_ref:
                raise PersistenceFailure("Operation identity reused for a different request")
            if operation.status in _TERMINAL:
                return self._result(context, operation_id, reused=True)
            tool = self._same_version(tool, request)

        operation = self._operation(context, operation_id)
        if operation.status in _INTERRUPTED:
            if (resolved := self._reconcile(context, tool, call, operation_id)) is not None:
                return resolved

        # Authorization is rechecked at every execution, including after a resume.
        if denial := self._authorize(context, tool, call, operation_id):
            return self._finish(context, operation_id, "tool.denied", denial)
        try:
            arguments = tool.parse_input(call.arguments)
        except ValueError as error:
            return self._finish(context, operation_id, "tool.failed", _error(
                ErrorCategory.INVALID_OUTPUT, "invalid_arguments",
                f"Arguments failed validation: {invalid_fields(error)}",
            ))
        if self._operation(context, operation_id).status == ToolStatus.REQUESTED:
            self._advance(context, operation_id, "tool.authorized")
        return self._run(context, tool, arguments, call, operation_id)

    def settle(self, run_id, operation_id) -> ToolStatus:
        """Reconcile one interrupted operation from its recorded request, without executing it."""
        request = self.ledger.find(run_id, "tool.requested", str(operation_id))
        operation = self.ledger.state(run_id).operations[str(operation_id)]
        context = ToolContext(
            run_id=run_id, spec_id=operation.spec_id, actor=Actor(request.data["actor"]),
            repository=Path("."),
        )
        call = ToolCall(
            call_id=request.data["call_id"], name=operation.name,
            arguments=self.ledger.evidence(request.data["arguments_ref"]),
        )
        self._reconcile(
            context, self._same_version(self.registry.get(operation.name), request), call, operation_id,
        )
        return self._operation(context, operation_id).status

    @staticmethod
    def _same_version(tool: ToolDefinition | None, request) -> ToolDefinition | None:
        """A recorded operation is never silently moved to another version."""
        return tool if tool is not None and tool.version == request.data["version"] else None

    def _run(self, context, tool: ToolDefinition, arguments, call, operation_id) -> ToolResult:
        attempts_allowed = 1 + self.policy.factory.retries.runtime
        while True:
            if self._operation(context, operation_id).attempts >= attempts_allowed:
                return self._finish(context, operation_id, "tool.failed", _error(
                    ErrorCategory.TRANSIENT_FAILURE, "retries_exhausted", "Runtime retry budget is exhausted",
                ))
            self._advance(context, operation_id, "tool.started")
            self.crash("before_execution")
            watchdog, report = self._watch(context, tool, operation_id)
            try:
                supervised = replace(context, operation_id=operation_id, progress=lambda milestone="progress": report(
                    watchdog.progress(milestone), interrupt=True,
                ))
                output = tool.handler(supervised, arguments)
                # A read that overran is discarded; a mutation that returned has a known outcome.
                report(watchdog.poll(), interrupt=tool.replay_policy == ReplayPolicy.SAFE_READ)
                self.crash("after_effect")
            except (TransientFailure, OperationTimeout) as failure:
                if isinstance(failure, OperationTimeout) and tool.replay_policy != ReplayPolicy.SAFE_READ:
                    if (resolved := self._reconcile(context, tool, call, operation_id)) is not None:
                        return resolved
                    continue
                error = _error(ErrorCategory.TRANSIENT_FAILURE, "transient", "The operation failed transiently")
                attempts = self._operation(context, operation_id).attempts
                if attempts >= attempts_allowed or tool.replay_policy == ReplayPolicy.NEVER:
                    return self._finish(context, operation_id, "tool.failed", error)
                self._advance(context, operation_id, "tool.retrying", {"error": error})
                self.sleep(min(2 ** (attempts - 1), 30))
                continue
            except PersistenceFailure:
                raise
            except Exception as failure:
                if tool.replay_policy == ReplayPolicy.SAFE_READ and not isinstance(failure, UncertainEffect):
                    return self._finish(context, operation_id, "tool.failed", _error(
                        ErrorCategory.UNEXPECTED_FAILURE, "tool_error", f"Tool raised {type(failure).__name__}",
                    ))
                if (resolved := self._reconcile(context, tool, call, operation_id)) is not None:
                    return resolved
                continue
            return self._complete(context, tool, call, operation_id, output)

    def _watch(self, context, tool: ToolDefinition, operation_id):
        watchdog = Watchdog(
            getattr(self.policy.tools.timeouts, tool.timeout_class), clock=self.monotonic,
            notifications=self.policy.notifications,
        )
        attempt = self._operation(context, operation_id).attempts

        def report(signals, *, interrupt: bool) -> None:
            for signal in signals:
                timed_out = signal in TIMEOUTS
                self.ledger.record(
                    context.run_id, "execution.timeout" if timed_out else "execution.warning",
                    f"{operation_id}:{attempt}:{signal}:{watchdog.state.active_seconds:.3f}",
                    {"signal": signal, "tool": tool.name}, spec_id=context.spec_id, operation_id=operation_id,
                )
                try:  # a failed notification never disables the limit
                    self.alert(
                        run_id=context.run_id, spec_id=context.spec_id, kind=f"execution.{signal}",
                        dedup_key=f"watchdog:{operation_id}:{attempt}:{signal}", message=f"{tool.name}: {signal}",
                    )
                except PersistenceFailure:
                    raise
                except Exception:
                    pass
            if interrupt and (expired := TIMEOUTS & set(signals)):
                raise OperationTimeout(sorted(expired)[0])

        return watchdog, report

    def _complete(self, context, tool, call, operation_id, output) -> ToolResult:
        self._advance(context, operation_id, "tool.validating")
        try:
            validated = tool.parse_output(output)
        except ValueError:
            error = _error(ErrorCategory.UNEXPECTED_FAILURE, "invalid_tool_output", "Output failed validation")
            if tool.replay_policy == ReplayPolicy.SAFE_READ:
                return self._finish(context, operation_id, "tool.failed", error)
            self._advance(context, operation_id, "tool.reconciling")
            return self._finish(context, operation_id, "tool.paused", _error(
                ErrorCategory.UNCERTAIN_SIDE_EFFECT, "invalid_tool_output", "Effect unverified: invalid output",
            ))
        content = redact(plain(validated))
        self._advance(context, operation_id, "tool.completed", {"result_ref": evidence_ref(content)}, (content,))
        self.crash("after_result")
        return self._result(context, operation_id)

    def _reconcile(self, context, tool, call, operation_id) -> ToolResult | None:
        """Settle a started operation with no recorded outcome. None means it is safe to execute."""
        if self._operation(context, operation_id).status != ToolStatus.RECONCILING:
            self._advance(context, operation_id, "tool.reconciling")
        if tool is not None and tool.replay_policy == ReplayPolicy.SAFE_READ:
            self._advance(context, operation_id, "tool.retrying")
            return None
        outcome = None
        if tool is not None and tool.replay_policy != ReplayPolicy.NEVER and tool.reconcile is not None:
            try:
                outcome = tool.reconcile(
                    replace(context, operation_id=operation_id), tool.parse_input(call.arguments),
                )
            except Exception:
                outcome = None
        if outcome is NOT_EXECUTED:
            self._advance(context, operation_id, "tool.retrying")
            return None
        if outcome is not None:
            try:
                content = redact(plain(tool.parse_output(outcome)))
            except ValueError:
                pass
            else:
                self._advance(
                    context, operation_id, "tool.completed", {"result_ref": evidence_ref(content)}, (content,),
                )
                return self._result(context, operation_id)
        return self._finish(context, operation_id, "tool.paused", _error(
            ErrorCategory.UNCERTAIN_SIDE_EFFECT, "unresolved_effect", "The effect could not be verified",
        ))

    def _authorize(self, context, tool: ToolDefinition | None, call: ToolCall, operation_id) -> ExecutionError | None:
        def deny(code: str, message: str) -> ExecutionError:
            return _error(ErrorCategory.AUTHORIZATION_DENIED, code, message)

        if tool is None:
            return deny("unknown_tool", "No such tool is registered")
        if context.actor not in tool.allowed_actors:
            return deny("actor_not_permitted", "This role may not use the tool")
        if context.actor != Actor.CONTROLLER and not tool.model_callable:
            return deny("workflow_only", "The operation is driven by the workflow, not by a model")
        state = self.ledger.state(context.run_id)
        if str(context.spec_id) not in state.specs and str(context.spec_id) != str(state.run.root_spec_id):
            return deny("unknown_scope", "The specification is not part of this run")
        if tool.requires_diagnosis:
            record = state.diagnoses.get(str(context.diagnosis_id))
            if record is None or record.report is not None:
                return deny("no_diagnosis", "The operation belongs to an open investigation")
        if tool.risk == Risk.T2 and context.workspace is None:
            return deny("no_workspace", "Mutation requires an assigned writable workspace")
        if (tool.risk in {Risk.T4, Risk.T5} or tool.approval == Approval.WORKFLOW) and not context.workflow_authorized:
            return deny("not_workflow_authorized", "External mutation requires workflow authorization")
        if tool.risk == Risk.T5 and state.spec(context.spec_id).parent_spec_id is not None:
            return deny("child_delivery", "Child specifications are never merged or deployed")
        if tool.requires_approval and any(
            item.approval_id == context.approval_id and item.name == tool.name
            and item.operation_id != operation_id and item.status != ToolStatus.DENIED
            for item in state.operations.values()
        ):
            return deny("approval_spent", "The authorization has already been used")
        if tool.requires_approval and not self._approved(state, context, tool):
            return deny("approval_required", "No valid human authorization covers this operation")
        root = context.workspace or context.repository
        for name in tool.path_arguments:
            value = call.arguments.get(name)
            if isinstance(value, str) and path_violation(value, root, self.protected):
                return deny("path_violation", "Path escapes the assigned scope or targets a protected file")
        return None

    @staticmethod
    def _approved(state: RunProjection, context: ToolContext, tool: ToolDefinition) -> bool:
        decision = state.decisions.get(str(context.approval_id))
        binding = state.bindings.get(str(context.approval_id))
        delivery = state.delivery
        return bool(
            decision is not None and binding is not None
            and decision.decision_type == DecisionType.APPROVAL
            and decision.status == DecisionStatus.RESOLVED and decision.selected_action == Action.APPROVE
            and binding.consumed and binding.action == tool.approval_action
            and decision.spec_id == context.spec_id
            and decision.commit_sha == context.commit_sha == delivery.commit_sha
            and decision.pr_url == delivery.pr_url and delivery.checks_passed is True
            and (delivery.merged_sha is not None) == tool.requires_merged
        )

    def _operation(self, context: ToolContext, operation_id) -> OperationRecord | None:
        return self.ledger.state(context.run_id).operations.get(str(operation_id))

    def _advance(self, context, operation_id, event_type, data=None, evidence=()) -> None:
        revision = self._operation(context, operation_id).revision
        self.ledger.record(
            context.run_id, event_type, f"{operation_id}:{revision}", data, spec_id=context.spec_id,
            operation_id=operation_id, evidence=evidence,
        )

    def _finish(self, context, operation_id, event_type, error: ExecutionError) -> ToolResult:
        self._advance(context, operation_id, event_type, {"error": error})
        return self._result(context, operation_id)

    def _result(self, context, operation_id, *, reused: bool = False) -> ToolResult:
        operation = self._operation(context, operation_id)
        output = self.ledger.evidence(operation.result_ref) if operation.result_ref else None
        return ToolResult(
            operation_id=operation_id, name=operation.name, status=operation.status, output=output,
            call_id=self.ledger.find(context.run_id, "tool.requested", str(operation_id)).data["call_id"],
            result_ref=operation.result_ref, error=operation.error, reused=reused,
        )
