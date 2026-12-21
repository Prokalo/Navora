# SPEC-003.4: sandbox and isolation

Status: implemented offline on branch `spec-003.4` (draft PR #33); not merged. Acceptance rows and evidence:
[SPEC-003.4-ACCEPTANCE-MATRIX.md](SPEC-003.4-ACCEPTANCE-MATRIX.md). Baseline: `e43082a`. The SPEC-003.2 provider contract
(`ModelAdapter`, `ModelRequest`, `ModelResponse`) is unchanged; nothing here activates live inference, real delivery or
real repository mutation.

## 1. Threat model

| Asset | Threat | Control |
| --- | --- | --- |
| Host files, other runs, the ledger | Code or a model-influenced handler reads or writes outside its scratch directory | Seatbelt profile (deny by default); the probe observes the denial |
| Credentials | A secret in the parent environment reaches an untrusted child, a log, the ledger or a result | Child environment is an allowlist; credentials are passed explicitly, to one child, and scrubbed from every message |
| Wall time and recovery | A model call that ignores cancellation holds a thread forever | The call runs in a child process; SIGKILL of its process group at the deadline or cancel |
| Authority | A simulated flag, a forged object or a claimed handler admits real code | Only a `Sandbox` that a probe issued, bound to its own `IsolatedHandler`, admits (`sandbox/admission.py`) |
| The ledger's truth | A late reply from a killed child settles a newer dispatch | One process and one nonce per dispatch; a reply after a kill or with another nonce is rejected |

Out of scope: a compromised kernel, a compromised parent process, side channels, resource exhaustion other than wall time and file size, and
a provider's own behaviour. A Git worktree is a development separation, not a sandbox.

## 2. Supported host and backend

macOS Seatbelt through `/usr/bin/sandbox-exec` is the only backend. Every other host, Linux included, fails closed with
`SandboxUnavailable`: no backend was verified there, so none is claimed. The unit tests that need OS isolation skip with that
reason (CI runs on Linux), so **CI proves supervision and fail-closed behaviour; only a macOS run proves the isolation**.
`probe()` runs a real child and issues a `Sandbox` only after it observed a denied write and read outside scratch, a denied
connection to a listener the parent opened, a denied process creation, and a permitted write inside scratch. The exact profile and
its limits (readable system and interpreter trees, no CPU or memory limit, 32 MiB file limit) are in the `backend.py` docstring.

## 3. Termination and evidence

`process.run_isolated` is the one way a child runs. The deadline is total wall time. On deadline, on a cancellation the child does not
answer within 0.5 s, or on oversized output, the process group is killed and the parent checks that no member is left. The
`Termination` record (pid, process group, reason, signal, confirmed gone, wait) proves only that the **local** processes are gone. It
is never evidence that a remote provider did not execute a request the child had sent, so `IsolatedModelAdapter` reports a killed call
as billed (not `unbilled`) and 003.2 charges at least the reservation. Fork is denied and exec is limited to files under the Python base prefix, so a child cannot create a descendant (an exec replaces it).

Every outcome of a `complete` call that ran a child carries the parent's own `Termination`: a raised failure as `termination`, and a
successful response as the read-only `termination` of `IsolatedResponse`, a subclass that is not part of the 003.2 contract and
is never persisted. The child's reply cannot supply it. `AgentGraph._observed` records it as `model.termination_observed` (keyed
`operation:dispatch`, caused by that dispatch's reservation) from the worker thread, before the outcome leaves it, so a result the
supervisor has already dropped after a deadline, cancellation or quarantine still leaves its evidence. The record itself settles,
retries and releases nothing; an authorized human release of a held dispatch requires it to be confirmed (003.R).

**Owner-approved rule (2026-12-21).** When the kill is not confirmed gone, the execution is held for cancellation only: the
dispatch keeps its charge, nothing is sent and no retry is reserved. A confirmed kill retries as before. Live, the dispatch
settles FAILED at its reservation and the execution is quarantined; a restart that finds the record settles it ABANDONED and
holds it (`AgentGraph._sweep`). An unconfirmed record is never releasable, whatever the settlement. A count that is killed
unconfirmed holds the execution with nothing reserved or charged. If the process dies before the record is written, a
dispatch already under a stop request or quarantine stays held and can only be cancelled; an unheld one is retried as any lost
dispatch (003.2 section 4), which is the rule SPEC-003.R (R04 and R11) states.

The record is no proof about the remote call: a confirmed local kill says that no local process remains, not that
the provider did or did not execute the request.

## 4. Admission

- `ToolEngine(sandbox=True)` is the simulated flag and admits mock handlers only.
- A tool definition whose handler is an `IsolatedHandler` registers only if it declares sandbox isolation, read-only tools included.
  Explicit `bindings` and `reconcile` callables are not checked at registration; no code in `src` puts such a handler there, and
  `run_isolated` always refuses a sandbox that is not admitted.
- A real (non-mock) controlled-execution tool registers only with an `IsolatedHandler` and runs only if the engine holds an admitted
  `Sandbox` that is that handler's own. The check is in `_authorize` (every fresh dispatch, retry and resume) and gates reconcilers.
- `Runtime` still passes the simulated flag. No real handler is registered anywhere, so real execution is not enabled.

## 5. Remaining limitations

1. No Linux backend; CI does not exercise the OS isolation (section 2).
2. The profile allows no network, so a live provider call cannot run in this child; a live policy (egress to one host) is 003.6 work.
3. `count_input` (003.2 section 3) runs in the child when the adapter declares it (`counts_input`). Its termination is not recorded (no reservation exists to record it on); an unconfirmed count kill still holds the execution (section 3).
4. `model.termination_observed` is persisted for each dispatch that ran a child (section 3). What may release a dispatch is decided by 003.R.
5. Tests run real children but `child.py` shows no coverage because children do not inherit the coverage environment.
6. An evidence write that fails after a good reply loses the reply: the invocation fails closed (`evidence_write_failed`), and a
   restart settles the dispatch ABANDONED at its reservation and retries once under a new reservation. Documented, not fixed. After an unconfirmed kill the failed write still holds the
   execution, through its quarantine record. Only if that record fails too and the process then dies is nothing left to hold
   it: the restart treats it as an unheld lost dispatch (section 3).
7. An evidence write slower than the deadline plus the grace quarantines the execution: the charge is kept and nothing is resent,
   but the write lands after the run has ended, and the supervisor cannot wait for it.
8. `cancellation_grace_seconds` below about 2.5 s (the adapter's own cancel and kill grace) quarantines a call that the adapter
   still kills. The default is 10 s. Owner-accepted 2026-12-21: documented, not enforced.
