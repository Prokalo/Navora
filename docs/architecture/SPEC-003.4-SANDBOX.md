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

## 4. Admission

- `ToolEngine(sandbox=True)` is the simulated flag and admits mock handlers only.
- A real (non-mock) controlled-execution tool registers only with an `IsolatedHandler` and runs only if the engine holds an admitted
  `Sandbox` that is that handler's own. The check is in `_authorize` (every fresh dispatch, retry and resume) and gates reconcilers.
- `Runtime` still passes the simulated flag. No real handler is registered anywhere, so real execution is not enabled.

## 5. Remaining limitations

1. No Linux backend; CI does not exercise the OS isolation (section 2).
2. The profile allows no network, so a live provider call cannot run in this child; a live policy (egress to one host) is 003.6 work.
3. `count_input` (003.2 section 3) is not run in the child.
4. `Termination` is not persisted in the ledger; whether it reaches a persisted record depends on 003.R.
5. Tests run real children but `child.py` shows no coverage because children do not inherit the coverage environment.
