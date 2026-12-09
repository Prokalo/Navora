# SPEC-002.4 closeout

Tool implementation and permissions (TE01–TE10), revision 1.0.
Status: **Completed.** Approved by the owner on 2026-12-09 with the conditions recorded below. No Critical or High finding is open.

| | |
|---|---|
| Baseline | `6689414` (contains `a8b347e`), 745 tests |
| Branch | `spec/002.4-tool-implementation-permissions` |
| Approved test plan and RED evidence | [SPEC-002.4-TEST-PLAN.md](SPEC-002.4-TEST-PLAN.md): 93 GREEN, 46 RED, 23 BLOCKED |

## Final results

| Command | Result |
|---|---|
| `uv run pytest` | 947 passed (745 baseline, 162 approved, 20 decisions, 20 review), 0 failed, 0 skipped |
| `uv run python -m navora.graph.demo` | exit 0 |
| `uv run python -m navora.demo` | exit 0 |
| `git diff --check` | clean |

No dependency was added; no lint or type checker is configured. Everything ran offline,
without credentials. The published tool manifest, every tool digest and the policy digest
are unchanged. A database written by `6689414` with a run awaiting approval was recovered
and finished by this code, and the backup and restore commands in
[ledger recovery](SPEC-002-LEDGER-RECOVERY.md) were run on test databases.

## Traceability

Tests are `tests/graph/test_te_*.py`; `acNN` names the criterion. All pass.

| TE | AC | Code |
|---|---|---|
| TE01 single boundary | 01 | `ToolEngine.execute` and `settle` are the only dispatch paths |
| TE02 bindings | 02 | `tools/contracts.py`: `ToolBinding`, `ToolRegistry.freeze` |
| TE03 runtime authority | 03, 04, 11 | `engine._access`, `_authorize`, `_approved` |
| TE04 revocations | 05 | `load_revocations`, `config/revocations.yaml`, `Runtime(revocations=)` |
| TE05 isolation | 06, 15 | `engine.path_violation`, assigned roots, `sandbox` capability |
| TE06 budgets, timeouts | 08 | `ledger/projection.py` `tool.authorized`; Git deadline in `graph/runtime.py` |
| TE07 retries | 10 | `engine._run`, `_reconcile` |
| TE08 identity (**closes O-03**) | 09, 16 | `operation_attempt_id` on context, events, `OperationRecord` |
| TE09 audit and secrets | 07, 12, 13 | `engine._sanitized`, secret refusal, `tool.access_denied` |
| TE10 reference tool and mocks | 14, 15 | `tools/git_tags.py` |
| — | 17 | the commands above |

## Security guarantees

Within `Runtime`, for every call through the engine:

- **Authority first.** Role, revocation, specification, execution, assigned repository and
  workspace, and scope are checked before a dispatch, a reconciliation (including one inside
  a live call) or the disclosure of a cached result.
- **Every attempt is re-authorized**, including after backoff, reconciliation and restart.
  A new effect also needs an unfinished run and, where required, an unexpired approval.
- **One dispatch at a time.** An OS lock per operation; a second request gets `in_flight`.
- **Budgets are atomic.** Check and reservation happen in one ledger write transaction.
- **Intent before effect, validated and redacted outcome before success.** An audit write
  failure propagates and nothing is replayed blindly.
- **Cancellation stops effects, not verification.** A dispatched effect is reconciled
  read-only and never assumed to have been rolled back.
- **Revocation is deny-only, fails closed, and never strands a run.** A missing, malformed
  or misspelt source denies; the affected run is held and continues after the cause is
  removed. The source is read at every dispatch, through symlinks, and does not depend on
  the working directory.
- **Model-supplied arguments that carry secrets are refused**; outputs are redacted before
  storage and must still satisfy their schema.
- **Git** runs with a fixed program location, argv, environment, working directory and
  `--git-dir`, within 30 s.

## Architectural decisions

Owner decisions at Phase B approval:

1. Identity assertions compare stable identity and digest (`test_registry.py`,
   `test_acceptance.py`; both now also assert the bound handler).
2. An approval must be valid when the effect happens.
3. Global workflow budgets are deferred; tool budgets are enforced here.
4. Strict paths; linked worktrees are refused for now.
5. Ambiguous legacy operations pause.
6. Authority is revalidated before dispatch, disclosure, retry and reconciliation.
7. Cancellation prevents new effects and retries.

Implementation choices:

| Topic | Choice |
|---|---|
| Logical call budget | Engine counts accepted calls per `execution_id` against `max_tool_calls`. `AgentGraph` keeps its own counter of all requests as a loop guard. The two counters are separate, so no call is charged twice. |
| Holds | A refusal about the present (revoked, unverifiable revocations, recorded roots differ, effect unverifiable for lack of authority, in flight) is never recorded as the operation's outcome. `hold()` raises `ToolHold`; the graph node is not checkpointed, `Runtime` returns `BLOCKED` with the reason and sends `run.held`, and `resume` runs the step again. Same recovery path as a crash. |
| Revocation and approvals | A revocation that stops an approval-gated operation voids that approval (`human.invalidated`), so lifting it asks for a new one. A broader revocation that holds an earlier step does not: lifting it restores the pinned authority, including an unexpired approval bound to the commit. See open point 1. |
| Expired approval | The graph asks again. If the merge already happened, the new request is for deployment only. Recorded as D10 in `ARCHITECTURE.md`. |
| Denied access to a recorded operation | History is not rewritten; a `tool.access_denied` event is appended. |
| `handler=`, `reconcile=` on definitions | Kept as the permitted adapter. The registry moves them into bindings; registered definitions carry none. With explicit `bindings=`, definition callbacks are ignored. |
| Request binding | Actor, spec, tool version, approval, execution, diagnosis, commit and both roots. |
| Finished runs | `recover()` includes finished runs that still have an unverified effect, and leaves their status alone. |
| Revocation source | `OWNER_REVOCATIONS`: `config/revocations.yaml` of this checkout, found from the source file. Another source needs an absolute `revocations=`. |

## Deviations, and whether they keep the original contracts

| Change | Original contract preserved? | Basis |
|---|---|---|
| No logical budget for graph operations | Yes | Decision 3; attempts are still limited (O-26) |
| No per-approval revocation | Yes | Nothing issues one (O-19); revocation by tool or actor voids the approval it blocks |
| Approval renewal in `graph/master.py`, `human.py` | Yes | Decision 2, now D10. Normal merge → deploy is unchanged; rule 8 and stage 9 hold. A refused deployment pauses for a human, as failed deployment already does |
| Holds and `human.invalidated`, `tool.access_denied` events | Yes | Append-only; no history rewritten; no status change; T15 isolation kept (audit events only) |
| Direct `ToolEngine` trusts its caller, defaults to no revocations and no sandbox | Yes, for `Runtime` | Only `Runtime` is the supported composition and it wires all three |
| No budget without `execution_id` | Yes | Every `AgentGraph` call has one; binding is 02.5 (O-05) |
| `recover()` includes finished runs | Yes | T15: per-run, and status untouched |
| Linked worktrees, submodules, bare repositories refused | Yes | Decision 4; 1.0.0 already assumed a plain repository; security first (§5.1) |
| Git deadline 120 s → 30 s | Yes | Spec 6.3: quiet-operation bound |
| `sandbox=True` in `Runtime` | Yes | Every T3 binding is a mock; the registry enforces it |
| YAML loader moved to `config.py`; policy loader tolerates `revocations.yaml` | Yes | Policy digest unchanged |
| Secret refusal applies to model calls only | Yes | The Controller builds arguments from state that is already redacted |

## Remaining limitations

- **Linked worktrees are refused.** Temporary, and a prerequisite for worktree-based
  parallel execution (O-27).
- **Open points that must be closed before real merge or deployment: O-28** (an operator
  action to resolve a paused effect or restart delivery, and cancel a held run) **and O-19**
  (revoking one approval).
- `git` is looked up only in `/usr/bin`, `/bin` and `/usr/local/bin`.
- Symlinks inside `.git` are not inspected; the assigned repository must be trusted.
- Path checks are not race-proof and are not an OS sandbox. `.` is accepted, and the
  policy directory is not protected by default. No real mutation is enabled.
- Python handlers cannot be preempted; revocation does not interrupt a running one.
- Secret detection is pattern based.
- Handler code is not attested; digests cover declarations only.
- Revoking a tool does not hide its earlier results from `get_tool_result` or `read_artifact`.
- A permanent revocation leaves a run held and resumable forever; each resume adds an audit
  event. A hold is notified once per operation and cause.
- If the revocation source is not at `OWNER_REVOCATIONS` (an installed package), every tool
  call is denied until an absolute `revocations=` is given.
- Operation locks use `fcntl`, like the run lock: POSIX only. Tested on macOS only.

## Compatibility

- Existing databases open without a rebuild: new `OperationRecord` fields are optional.
- **Older code cannot read a database after 02.4 has written to it** (new projection
  fields and event types). Back up first; see [ledger recovery](SPEC-002-LEDGER-RECOVERY.md).
- Non-terminal mutations recorded before 02.4 pause instead of resuming.
- `fetch_git_tags()` now defaults to a 30 s deadline (the quiet limit), not 120 s.

## Independent review

A fresh agent with no access to the implementation context reviewed the whole change, then
re-verified the fixes. It reproduced every finding with probes, including about 8,400
crash-and-revoke trials through `Runtime`.

**Round 1: 0 Critical, 3 High, 6 Medium, 8 Low.**

| ID | Severity | Finding | Resolution |
|---|---|---|---|
| H1 | High | A revocation after a crash made resume fail with `LedgerConflict` | Hold |
| H2 | High | A revocation, or one unreadable file, stopped a run for good, even after being lifted | Hold; approval voided when it blocks the approval-gated operation |
| H3 | High | Reconciliation inside a live call skipped the authority check | `_reconcile` checks `_access` |
| M1 | Medium | A symlinked revocation source could fail open | Read through the link every time |
| M2 | Medium | The secret refusal never fired for model calls | Also refuses the redaction marker |
| M3 | Medium | A Unicode alias bypassed protected names | `casefold` |
| M4 | Medium | A repository path that looks like a secret broke recovery | Assigned root used |
| M5 | Medium | The closeout was stale | Rewritten |
| M6 | Medium | No graph-level tests under revocation | `test_te_review.py` |
| L1, L3, L4, L5, L6, L8 | Low | Misspelt revocation entry, Git `cwd`, U+2028 in a tag, ancestors of protected paths, legacy code, stage during renewal | Fixed |
| L2, L7 | Low | Wrong `revocations.yaml` can be edited; revoked tool results stay readable | Documented |

**Round 2 (after the fixes): 0 Critical, 0 High, 3 Medium, 4 Low.**

| ID | Severity | Finding | Resolution |
|---|---|---|---|
| N1 | Medium | The M2 fix refused graph-built arguments that were already redacted, stopping a run (a regression) | Applies to models only; tested |
| N2 | Medium | A broad revocation holding an earlier step does not void the approval | Documented as a decision, open point 1 |
| N3 | Medium | A second pause of the same operation was misreported | Key includes the ledger position; tested |
| N4 | Low | Stage stayed `HUMAN_APPROVAL` during a renewed merge or deploy | Stage moves keyed by approval; tested |
| N5 | Low | A repeated hold of one operation is not notified again | Documented |
| N6 | Low | Docs contradicted the hold behaviour | Updated |
| N7 | Low | A held run cannot be abandoned; audit grows on each resume | Documented, tracked in O-28 |

**Round 3: targeted re-review of the fixes for N1, N3 and N4 (requested at closure).** No Critical
or High finding. N1 and N4 were found sound: no way to get a raw secret or an impersonated
Controller call past the refusal, and about 330 crash trials kept an identical stage sequence,
including for databases written by `6689414`. One new Medium:

| ID | Severity | Finding | Resolution |
|---|---|---|---|
| N3b | Medium | The N3 fix sent one `run.halted` notification per resume while an effect stayed unverified | Each pause of an operation is announced once; tested. This one-line change came after the review and was verified only by its test. |

The N1 test fails without its fix.

Two approved tests are weaker than intended and were left unchanged:

- `test_ac02_incomplete_or_ambiguous_bindings_are_rejected` builds its "good" binding
  with a classification that is itself invalid, so it could pass for the wrong reason.
- `test_ac13_secrets_reach_neither_the_ledger_nor_the_result` now stops at the secret
  argument and no longer reaches output redaction.

`tests/graph/test_te_decisions.py` adds the missing checks for both.

## Owner decisions at closure (2026-12-09)

1. The revocation and approval-renewal behaviour stays as built: only a revocation that stops
   the approval-gated operation itself voids its approval (roadmap N2).
2. Every Medium and Low finding left open is recorded in the roadmap with its impact, the
   reason for deferral and a milestone. None compromises an architectural contract.
3. Linux, installed-wheel and real `SIGKILL` validation are required work (roadmap, "02.4
   validation still required"), not accepted risks.
4. O-27 (linked worktrees) and O-28 (operator actions) are mandatory prerequisites for
   worktree-based parallel execution and for real merge or deployment respectively.
