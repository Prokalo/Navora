# SPEC-002.10 closeout: offline validation and regressions

**Status: approved by the owner on 2026-12-17.** Phase 02 closes when PR #25 merges. Everything here runs on
mocked models, transport and delivery; none of it is production evidence.

Criterion by criterion, and the full register of open items with risks and destinations:
[acceptance matrix](SPEC-002.10-ACCEPTANCE-MATRIX.md).

## Revisions and environment

| | |
|---|---|
| Baseline | `b2359ac` (`main`, contains PR #21) |
| Tested code | `91ea4da` on `spec-002.10`, which includes `main` through PR #28; later commits change documents only |
| macOS | 26.7.4 arm64, Python 3.14.7, uv 0.11.21 |
| `uv.lock` SHA-256 | `fd3121bacd935e1c58637dea5d84285263435221a4136adc028a10fcb82979aa` (changed: `langsmith` is now a declared dependency; no package changed) |

## Results

| Check | Baseline | Final (`91ea4da`) |
|---|---|---|
| macOS `make all` | 2,748 passed | 2,982 passed, 0 skipped |
| macOS serial suite | not run | waived by the owner (see below) |
| CI on Linux x86_64, 8 shards | not run | passed (run 49970858187); coverage 96% (316 of 11,804 statements missed) |
| Line and branch coverage | 96.09636123% | 96.14809274% (floor 96.07999292%) |
| Both demos, 17 gate scenarios, graph diagrams, BAML client, lockfile | | passed, no drift |
| Quarantine-release target, 20 runs under CPU and fsync load | failed 2 of 10 | 0 of 20 failed |
| Wheel outside the checkout, network-denied demos and tests | | passed |

Raw logs are in `specs/002-spec-core-graph/evidence-002.10/` (local, git-ignored); `final2/summary.txt`
indexes the final run.

## Owner-approved exception

On 2026-12-17 the owner waived the final serial verification run. It was stopped at 57% with 1,766 tests
passed and no failure. The waiver rests on the earlier successful serial runs; the last complete one (2,844
passed) was on `4cf53ab`, before the changes made after the first review round. `make all` and CI cover the
final code in parallel only.

The first `make all` of the final round failed on a scratch test file left in the git-ignored evidence folder
(2,982 passed, 1 collection error). The file was renamed and the run repeated cleanly.

## Defects found and fixed

| Defect | Effect | Fix |
|---|---|---|
| A process stopping between a failed gate and its retry reservation | Resume asked a human although budget remained | `fa5079f` |
| The installed graph demo had no way to take the revocation file | It crashed | `df6e706`: `--revocations` |
| `LANGSMITH_TRACING` in the environment | The offline demo sent run state to the tracing endpoint | `df6e706`, `36c2f3f` |
| A wall clock stepping back a few milliseconds | A healthy run was held or blocked for good | `4cf53ab`, `3dde6d7` |
| The first clock fix held time still | An approval, retry grant or deadline lasted up to 1 s longer | `3dde6d7` |
| Revocation only moved the expiry time | A revoked approval could still be consumed or dispatched when the clock read earlier | `ee350a4` |
| A diagnosis blaming a child integrated after the failing one | The run looped until `GraphRecursionError` and stayed `RUNNING` | `56a276a` |
| A host application's tracing was on around the runtime | It received the runtime's graph traces | `36c2f3f` |
| A LangSmith export failing after the run was sent | It reported that the export failed | `b941a87` |
| Real-clock deadlines in quarantine and held-step tests | Failures under load | Injected clock; no assertion changed |
| CI combined coverage from 4 of its 8 shards | The report showed 91% | `91ea4da` |

## Authorization expiry and hard deadlines under clock correction

While the host clock is behind by less than 1 s, the default clock advances at the monotonic rate less
500 ppm. It never reads earlier than the host, so within a process an expiry or deadline is postponed by at
most that 500 ppm bleed, never beyond the step. `test_ov_clock.py` shows this for an approval, a retry grant
and a tool deadline. Across processes, a stamp written while ahead can last up to 1 s longer; this remains, and
is in the register. A jump over 1 s holds the run.

## Trusted in-process bypasses

No path from model output, tool results, human replies, intake or the runtime entry points was found
(`test_ov_reachability.py`). The test pins every caller of the ledger writers, stage movers and authority
spenders, so a new one fails. It matches names, not data flow: it cannot see reflection, monkeypatching or
payload contents, and code or database write access stays outside the threat model.

## Runtime and LangSmith

The runtime keeps every fail-closed check and records it. `src/navora/evals/` reads one allowlisted,
redacted projection of the ledger: trajectory and regression evaluations, efficiency and cost metrics and a
four-dimension LLM-as-a-judge. The runtime imports none of it.

- CI: offline regression evaluations run as ordinary tests, with no network or key.
- Online: `python -m navora.evals.export` sends one run when the owner runs it. **No automatic online
  evaluator runs**, and nothing was sent to the real LangSmith service.
- Judge: no provider is wired, so it has scored no real output (O-39).

## Linux tests that had failed under load

On `b2359ac`, 5 of 6 loaded Linux gate runs failed, 16 distinct tests in all. They were repeated under 36
CPU burners on 12 cores, on the old code as a control. The owner stopped the remaining runs:

| Run | Old code (`b2359ac`) | New code (`64ce01c`, same `src/`) |
|---|---|---|
| 14 shorter tests, with fsync writers | 20 of 20 passed | 20 of 20 passed |
| 2 crash sweeps, without fsync writers | 1 of 1 passed | stopped by the owner before finishing |

**The failures were not reproduced, so this cannot show that the fixes cured them.** The VM clock did read
backwards during the runs (58 times), so the suspected trigger occurs. The clock fix rests on the injected-step
tests.

## Independent review (OV23)

Read-only reviewers that took no part in the implementation. First round, on `60a5b13`: one blocker (the clock
step), fixed and re-reviewed. Second round, on `56a276a`: no blocker; the export message and a clock comment
were corrected, and two low items are in the register.

## Owner approval (2026-12-17)

The owner approved the deferral register, the threat model and this closeout, on these terms:

- Trusted in-process code and database writers remain trusted for the offline phase.
- Model-related unrecoverable pauses (O-40) and the cross-process clock discrepancy (O-41) must be addressed in
  SPEC-003.
- All remaining deferrals are approved for their assigned phases.
- The waiver of the final serial run stands.
- The unreproduced Linux load failures stay documented as a verification limitation.

OV05, OV25 and OV26 pass with these dispositions.

## Verification limitations

- The Linux failures seen under load on `b2359ac` were not reproduced: the old code passed under the same load.
- The final serial run was waived, and the crash sweeps on the new code under load were stopped before finishing.

## SPEC-003 handoff

Before real providers or a sandbox:

- **Required:** resolve model-related unrecoverable pauses (O-40) and the cross-process clock discrepancy (O-41).
- Verify that no SDK or transport retry stacks on the single retry gate (O-33).
- Terminate non-cooperative workers with isolated processes and pass the cancel token to adapters (O-34, O-35).
- Give controller operations logical call budgets and real accounting (O-26).
- Decide and enforce access to a revoked tool's results (O-37).
- Define the production tracing configuration: what is traced, where it goes, redaction and retention (O-38).
- Wire a real judge provider (O-39).
- Ship or locate BAML sources and policy in the installed package, and run the BAML prompt tests.

Real workspaces and parallel work stay in Phase 05; real merge and deployment stay disabled until Phase 06
(O-19, O-28).
