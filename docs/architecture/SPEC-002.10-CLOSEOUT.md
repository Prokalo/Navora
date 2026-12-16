# SPEC-002.10 closeout: offline validation and regressions

**Status: Phase 02 is not closed.** The local verification passed. Closure still needs the owner's approval of
the deferrals, publication of the branch, CI on the exact final commit, and the owner's sign-off. Everything
here runs on mocked models, transport and delivery; none of it is production evidence.

Criterion by criterion: [acceptance matrix](SPEC-002.10-ACCEPTANCE-MATRIX.md).

## Revisions and environment

| | |
|---|---|
| Baseline | `b2359ac` (`main`, contains PR #21) |
| Tested code | `4cf53ab` on `spec-002.10`; later commits change documents only |
| macOS | 26.7.4 arm64, Python 3.14.7, uv 0.11.21 |
| Linux | Docker Desktop, aarch64, Debian trixie, Python 3.14.11, case-sensitive, network disconnected after install |
| `uv.lock` SHA-256 | `0b07886871f2871c52a46430713f57b5c125e4f25f91437a91b12328030385a8` (unchanged) |

## Results

| Check | Baseline | Final (`4cf53ab`) |
|---|---|---|
| macOS `make all` | 2,748 passed, 886 s | 2,844 passed, 914 s |
| macOS serial suite | not run | 2,844 passed, 2,312 s |
| Linux `make all`, twice | not run | 2,844 passed, both runs |
| Line and branch coverage | 96.09636123% | 96.11656596% on macOS and Linux (floor 96.07999292%) |
| Skipped, xfail | 0, 0 | 0, 0 |
| Both demos, 17 gate scenarios | | passed |
| Graph diagrams, BAML client, lockfile | | no drift |
| Flaky target test, 20 runs under CPU and fsync load | failed 2 of 10 | 0 of 20 failed |
| Wheel outside the checkout, network-denied demos and tests | | passed |

Raw logs, with commands, revisions and exit codes, are in
`specs/002-spec-core-graph/evidence-002.10/` (local, git-ignored); `final/summary.txt` indexes the final run.
`final/summary.txt` records exit 1 for the wheel, network-deny and drift scripts: the run script had an unset
variable, so they never started. They were fixed and rerun, and passed.

## Defects found and fixed

| Defect | Effect | Fix |
|---|---|---|
| A process stopping between a failed gate and its retry reservation | Resume asked a human although budget remained | `fa5079f`: reserve under the same round key on resume |
| Installed wheel had no way to pass the revocation file to the graph demo | The demo crashed | `df6e706`: `--revocations`, and it says why it stopped |
| `LANGSMITH_TRACING` in the environment | The offline demo sent run state to the tracing endpoint | `df6e706`: the runtime disables LangSmith tracing |
| A wall clock stepping back a few milliseconds | A healthy run was held or blocked for good | `4cf53ab`: the default clock holds still through steps under 1 s |
| Real-clock deadlines in quarantine and held-step tests | Failures under load | Injected clock; worker joins replace sleeps. No assertion changed |

Behavior changes to note: tracing is off for any process that builds a `Runtime`, and the default clock can read
up to 1 s later than the host during a backward step. It never reads earlier, so nothing is authorized longer.

**Earlier Linux failures.** On `b2359ac`, 5 of 6 loaded Linux gate runs failed, with different tests each time.
The clock step explains the logged symptoms and was reproduced by injecting it, but it was not observed during a
failing run. On the final code both Linux runs passed on a quiet host; loaded Linux runs were not repeated.

## Independent review (OV23)

Two read-only reviewers that took no part in the implementation reviewed `60a5b13`.

- **Architecture and authority:** no blocker. One timing-dependent new test (fixed, `1539778`); `Ledger.record`
  checks less than a test comment claimed (comment and matrix corrected); the tracing switch is a default.
- **Reliability, recovery, platform:** one blocker, the clock step (predates this spec). Fixed in `4cf53ab` and
  re-reviewed by the same reviewer: resolved.

## Process notes

- The local specifications hold no earlier 02.10 criteria beyond one line and the parent's section 9, so the OV
  identifiers conflict with nothing.
- `AGENTS.md` asks to push each checkpoint; the execution prompt asks for approval before publishing. The prompt
  was followed: commits are local.

## Decisions for the owner

1. Approve or change the proposed deferrals in the matrix's "OV05 disposition register".
2. Threat model: trusted in-process code and database writers can still bypass lifecycle authority, including a
   direct `retry.reserved` write (matrix, "OV03 call-path review"). Keep, or open a separate change.
3. L7: results of a revoked tool stay readable. Accept until SPEC-003, or fix now.
4. Publish `spec-002.10` and open the PR, so CI can run.

## SPEC-003 handoff

The offline baseline is the tested revision above. Before real providers or a sandbox:

- Verify that no SDK or transport retry stacks on the single retry gate (O-33).
- Terminate non-cooperative workers with isolated processes, and pass the cancel token to model adapters (O-34, O-35).
- Give controller operations logical call budgets and real accounting (O-26).
- Decide the tracing policy; today the runtime turns LangSmith off.
- Ship or locate BAML sources and policy in the installed package.
- Run the BAML prompt tests, which need credentials and were not run.

Real workspaces and parallel work stay in Phase 05; real merge and deployment stay disabled until Phase 06 (O-19, O-28).
