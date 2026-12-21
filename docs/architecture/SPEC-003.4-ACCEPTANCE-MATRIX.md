# SPEC-003.4 — Sandbox and isolation: acceptance matrix

Status: IMPLEMENTED OFFLINE (macOS), PR #33, not merged. Main with 003.3, 003.5 and 003.R is merged into the branch; all rows pass offline. Current evidence is in Round 4; older sections are history.
Branch: spec-003.4. Baseline: merged 003.2 plus approved planning agreement.
Sources: [parent matrix](SPEC-003-ACCEPTANCE-MATRIX.md), [003.2 final interface](SPEC-003.2-PROVIDER-INTERFACE.md), [002.10 obligations](SPEC-002.10-ACCEPTANCE-MATRIX.md#ov05-disposition-register).

## Scope and boundary

Replace simulated execution isolation where actual execution is needed with verifiable supervision and OS isolation. Keep provider execution and real target-repository mutation disabled. Do not enable real delivery, real parallel child execution, an Agent SDK or provider-native tools. A Git worktree is a development separation mechanism, not a security sandbox.

003.4 owns supervision and execution admission, including runtime/agent/tool-engine wiring. Coordinate persistent recovery with 003.R and security/credential policy with 003.5. Use 003.3's adapter contract and fake implementations while developing. Select and document the smallest supported isolation backend and fail closed on unsupported hosts; do not claim OS isolation from a boolean, thread or mock.

## Milestones

1. Threat model, process boundary and capabilities/admission contract.
2. Hard termination, cancellation and credential separation; OS isolation proof.
3. Tool/test evidence and recovery wiring, regressions and independent review.

## Acceptance criteria

| ID | Requirement / inherited obligation | Required verification | Status and evidence |
| --- | --- | --- | --- |
| S01 | Provider executes no tools or target code (SB01). | Capture provider request; adversarial output cannot create an out-of-band execution path. | PASS offline: `test_sb_admission.py::test_s01_the_provider_receives_data_and_no_executable_path` |
| S02 | Every model-requested tool passes through ToolEngine authorization, validated arguments, revocation and budget checks (SB02). | Allowed/denied/forged tool calls; confirm handler never runs when denied, including retries/resume/cache paths. | PASS offline: `test_sb_admission.py::test_s01_adversarial_output_runs_nothing_outside_the_engine`, `::test_s06_a_resumed_operation_is_re_authorized_before_the_handler_or_reconciler`, `::test_s06_a_cached_result_never_runs_the_handler_again`; existing `test_agent_acceptance.py` AC03/AC04/AC14 |
| S03 | Phase 03 registered tools cannot mutate real target state or execute repository/generated code (SB03). | Inventory handlers and deny unsafe capabilities; test attempted write, shell/test execution, and real target use. Preserve explicitly authorized existing read-only behavior. | PASS offline: `test_sb_inventory.py::test_s03_*`. `fetch_git_tags` (fixed read-only `git tag`, no shell, no model input) is kept as the one explicitly authorized real read |
| S04 | Credentials never enter model context, ledger, logs, results or untrusted process environment (SB04). | Sentinel secrets in parent environment; assert allowed provider transport alone receives its credential; inspect IPC, child environment, logs, persistence and failure paths. | PASS offline: `test_sandbox_process.py::test_s04_*`, `test_sandbox_model.py::test_s04_*` |
| S05 | Noncooperative model call or token count can be forcibly terminated within policy bounds (SB05, O34). | Real isolated child ignoring cancellation; observe process termination, bounded wait and late-result rejection; verify no leaked child/descendant; include cooperative cancellation. | PASS offline on macOS: `test_sandbox_process.py::test_s05_*`, `test_sandbox_model.py::test_s05_*`; `test_sb_supervision.py::test_s09_a_noncooperative_call_is_killed_at_the_deadline_charged_and_sent_once` |
| S06 | Simulated sandbox flag cannot admit a real handler (SB06). | False capability claims, unknown backend, unavailable isolation, mismatched policy and forged sandbox=True all deny without executing. | PASS offline: `test_sb_admission.py::test_s06_*` |
| S07 | Any future generated-code or repository-test execution requires verified OS isolation (SB07). | Actual isolation probe in disposable scratch fixture: unauthorized host filesystem, network and process access denied under documented policy; unsupported hosts fail closed. No real target-code execution enabled by this criterion. | PASS on macOS only: `test_sandbox_backend.py::test_s07_*`. Every other host fails closed (tested); CI (Linux) skips the isolation tests |
| S08 | Worker communication preserves typed request/response, total deadlines and scoped cancellation; parent remains authoritative. | IPC malformed output, worker crash, timeout, cancel race and success tests; no late completion can settle a newer dispatch. | PASS offline: `test_sandbox_process.py::test_s08_*`, `test_sandbox_model.py::test_s08_*` |
| S09 | Termination evidence is scoped and verifiable, not proof of remote non-execution; maintain conservative settlement. | Local kill after fake provider dispatch; 003.R consumes interrupted outcome with no duplicate invocation or unjustified budget refund. | PASS offline: the kill, at-least-reservation charge, no refund and no resend (`test_sb_supervision.py::test_s09_*`); `model.termination_observed` is recorded per dispatch and bound to its reservation, and an unconfirmed kill is cancel-only (Round 4) |
| S10 | A stuck/quarantined worker does not indefinitely block unrelated recovery; per-run locks and isolation remain intact. | Two-run recovery test with noncooperative child; bounded termination and independent healthy run progress; coordinate actual recovery changes with 003.R. | PASS offline: `test_sb_supervision.py::test_s10_*`, including recovery that drives a healthy run while another is stuck, repeated and concurrent recovery with one send per dispatch, and a refused second driver. Accepted limit: four stuck runs delay the rest |
| S11 | Replace misleading/mock-only collector/runner evidence with verifiable provenance and honest targeted-test outcomes; missing output cannot be reported as pass. | Isolated fixtures for success, nonzero exit, timeout, absent/truncated result and incorrect target; use real process evidence without enabling execution in a real target. | PASS as a building block: `test_sandbox_runner.py::test_s11_*`. Not wired into Runtime; real execution stays disabled |
| S12 | Preserve decomposition context in L3 parent rework and accurate targeted-test attribution. | Existing L3 flow regression with failed child/integration; parent rework retains spec/decomposition context and evidence. Coordinate graph changes with 003.R. | PASS offline: `test_sb_rework_context.py` (parent-rework Builder keeps children and the failure; attribution tests added) |
| S13 | Native SDK tools, MCP, hooks, shell and tests cannot bypass admission; handler identity/capabilities are verified or denied. | Negative tests of unregistered/forged handler, hook/native-tool path and untrusted command; document remaining unavailable capabilities. | PASS offline: `test_sb_admission.py::test_s13_*`, `test_sandbox_process.py::test_s13_*`. No hook, native-tool, MCP or shell path exists to bypass |
| S14 | Existing offline runtime, approval, quarantine, retry and replay invariants remain intact. | End-to-end fake adapter through actual supervision/engine; full existing suite; combined 003.3/003.5/003.R scenarios. | PASS offline: `test_sb_supervision.py::test_s14_*`, `test_sb_admission.py`, and the real 003.3 adapter in the isolated child (`test_sb_provider_integration.py`) with 003.5 revocation and 003.R restart and replay |

## Handoff to integration

Document supported host/backend, threat model, isolation capabilities, exact termination evidence and remaining limitations. Coordinate shared policy and contract changes before wiring. 003.R must handle durable settlement and recovery after process death; 003.5 must verify credential/redaction and revocation policy at real call sites. If a platform cannot verify isolation, refuse that path and report the limitation rather than silently weakening it.

## Evidence and closeout

All rows start PLANNED. Replace status only after recording exact test names, commands/results and relevant commit SHA; mark unmet items BLOCKED with a reason. Fakes establish local behavior, not combined-system acceptance. Follow [the parallel execution agreement](SPEC-003-PARALLEL-EXECUTION.md), including independent read-only review, blocker fixes, full quality gate and owner-approved merge. Run both offline demos and retain prior SPEC-002/003.1/003.2 regressions. Do not run live inference or upload evaluations during this track. Combined acceptance is required before 003.6.

## Evidence (checkpoint `e1c1805`)

Design, threat model and limits: [SPEC-003.4-SANDBOX.md](SPEC-003.4-SANDBOX.md). The only isolation backend is macOS Seatbelt; the
OS-isolation tests skip on Linux CI, so CI proves supervision and fail-closed behaviour only. `make all` exited 0 on macOS (full suite, 96% total coverage; `sandbox/child.py` and the runner child reads show less because children do not inherit coverage) after the guard-test fixes below. Open items for integration: (1) persist
`Termination` evidence (new ledger event, 003.R, S09); (2) sequential `Runtime.recover()` (003.R, S10); (3) `cancellation_grace_seconds`
below about 2.5 s quarantines a call the isolated adapter still kills (default is 10 s); (4) no network policy for a live provider child
(003.6); (5) `Runtime` still passes the simulated flag, so no real handler runs.

## Round 2 (merger gate, 2026-12-19)

1. S06/S13: `issue` is gone; `_mint` is private to `backend.probe`. `IsolatedHandler.__call__` is fixed (a subclass that overrides it fails to define; a call replaced later is denied `handler_not_isolated`), so no subclass code runs in the parent while handling a call. `test_sb_admission.py::test_s06_a_subclass_cannot_replace_the_call_that_runs_in_the_child`, `::test_s06_a_call_replaced_after_the_fact_is_denied_before_it_runs`, `::test_s06_a_sandbox_cannot_be_issued_outside_the_backend_probe`, `::test_s06_the_fixed_call_runs_the_job_through_run_isolated`. The reconciler gate uses the same check.
2. S04: credentials are scrubbed from the whole reply (decision, provider metadata) and every message; `kwargs` strings of 8 or more characters only from failures and provider metadata, not from decision text. Secrets belong only in `credentials`; `kwargs` is non-secret configuration, and `kwargs` values under 8 characters and encoded forms are not scrubbed. `test_sandbox_model.py::test_s04_a_credential_in_a_successful_reply_and_its_provider_metadata_is_scrubbed`, `::test_s04_a_secret_passed_as_a_kwarg_is_scrubbed_from_a_failure`.
3. S08/S11: a reply counts only from a worker that then exits with status 0 and sends nothing more; `RunnerEvidence.returncode` is the observed 0. `test_sandbox_process.py::test_s08_a_valid_reply_from_a_worker_that_exits_nonzero_is_not_accepted`, `::test_s08_data_after_the_reply_frame_is_a_protocol_error`, `::test_s08_a_worker_that_replies_and_keeps_running_is_killed_and_refused`.
4. S05: `IsolatedModelAdapter(counts_input=True)` runs `count_input` in the child with the same deadline and kill; the attribute exists only when declared and the child refuses a mismatch. `test_sandbox_model.py::test_s05_count_input_*`, `::test_s05_a_count_that_ignores_its_deadline_is_killed`, `::test_s05_a_count_declaration_that_the_adapter_does_not_match_is_refused`.
5. S11: the runner refuses the home directory, any parent of it and the root on its own account; the test no longer depends on where the checkout is: `test_sandbox_runner.py::test_s11_home_its_parents_and_the_root_are_refused_wherever_the_repository_is` (also run with HOME outside the checkout).
6. Wording: the profile lets files under the Python base prefix execute (fork is denied, so an exec replaces the child); `backend.py` and `SPEC-003.4-SANDBOX.md` now say so.

Still open: durable termination record (003.R, PR #36 split: this PR wires `Termination` into it after 003.R merges and this branch syncs); S14 with the real 003.3 adapter run inside the isolated worker; sync with 003.5 must keep both `_isolation` and the final current-revocation checks.

## Round 3 (merger gate, 2026-12-19, head `ea0ccf3`)

1. S11: the scratch check compares by identity (`os.path.samefile`) against the repository, home and each parent of home, with home from the password database rather than `HOME`. `test_sandbox_runner.py::test_s11_a_changed_home_variable_does_not_move_the_refused_home`, `::test_s11_a_case_variant_of_home_a_parent_or_the_repository_is_refused` (runs only on a case-insensitive file system, as macOS usually is).
2. S04: the `kwargs` contract is documented as above; the scrubbing is unchanged.
3. The four timing-dependent tests now wait on events (child started) or use limits long enough for a loaded machine where the limit is not what is tested (`test_sandbox_model.py::test_s05_a_cooperative_adapter_stops_on_the_child_side_token`, `test_sb_supervision.py::test_s09_*` with a 15 s model deadline, `::test_s10_two_executors_*` with 20 s). The causes of the s05 and s09 failures were never proven; these changes remove the short real deadlines.
4. Recommended: a tool declared `mock=True` with an `IsolatedHandler` is refused at registration (`test_sb_admission.py::test_s13_a_simulated_tool_cannot_carry_an_isolated_handler`); `_clean` skips an empty credential.
5. For the 003.R wiring: `Termination` has no dispatch or operation identity (the caller binds it) and the termination of a successful call is dropped.

## Round 4 (integration with main `099aae8`, 2026-12-21)

1. S09, 003.R R04: the worker records `model.termination_observed` before the outcome leaves it, also when the supervisor has already dropped the result. Owner decision (2026-12-21): an unconfirmed kill keeps the charge, sends nothing and can only be cancelled, live, after a restart and for `count_input`; confirmed kills retry as before. `test_sb_supervision.py::test_an_unconfirmed_kill_*`, `::test_a_restart_after_unconfirmed_evidence_and_before_containment_holds_the_dispatch`, `::test_a_stuck_isolated_call_is_released_only_when_its_kill_is_confirmed_and_recorded`. The tests kill a real child; an unconfirmed kill is simulated by altering only the report.
2. S10, 003.R R11: `::test_s10_recovery_drives_a_healthy_run_to_its_approval_while_another_run_is_stuck`, `::test_s10_repeated_recovery_sends_each_dispatch_once_and_charges_once`, `::test_s10_a_second_driver_is_refused_while_an_isolated_call_is_inside_the_child`, `::test_two_runs_sharing_one_isolated_adapter_keep_their_own_reply_and_evidence`.
3. S14, 003.5 SEC11: `test_sb_provider_integration.py` runs `AnthropicModelAdapter` over its in-memory transport in the child: hostile tracing, proxy and provider variables, the selected revocation file, restart and replay. No network and no live inference. A result revoked after it was recorded stays in ledger history (003.5 SEC05); it is absent from later requests and dispatch records.
4. Limits, including the evidence-write failures and the 2.5 s minimum useful grace, are in [SPEC-003.4-SANDBOX.md](SPEC-003.4-SANDBOX.md) section 5. Linux CI still skips the OS-isolation tests.
