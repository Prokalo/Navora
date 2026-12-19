# SPEC-003.4 — Sandbox and isolation: acceptance matrix

Status: PLANNED — implementation checklist, not test evidence.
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

| ID | Requirement / inherited obligation | Required verification | Status |
| --- | --- | --- | --- |
| S01 | Provider executes no tools or target code (SB01). | Capture provider request; adversarial output cannot create an out-of-band execution path. | PLANNED |
| S02 | Every model-requested tool passes through ToolEngine authorization, validated arguments, revocation and budget checks (SB02). | Allowed/denied/forged tool calls; confirm handler never runs when denied, including retries/resume/cache paths. | PLANNED |
| S03 | Phase 03 registered tools cannot mutate real target state or execute repository/generated code (SB03). | Inventory handlers and deny unsafe capabilities; test attempted write, shell/test execution, and real target use. Preserve explicitly authorized existing read-only behavior. | PLANNED |
| S04 | Credentials never enter model context, ledger, logs, results or untrusted process environment (SB04). | Sentinel secrets in parent environment; assert allowed provider transport alone receives its credential; inspect IPC, child environment, logs, persistence and failure paths. | PLANNED |
| S05 | Noncooperative model call or token count can be forcibly terminated within policy bounds (SB05, O34). | Real isolated child ignoring cancellation; observe process termination, bounded wait and late-result rejection; verify no leaked child/descendant; include cooperative cancellation. | PLANNED |
| S06 | Simulated sandbox flag cannot admit a real handler (SB06). | False capability claims, unknown backend, unavailable isolation, mismatched policy and forged sandbox=True all deny without executing. | PLANNED |
| S07 | Any future generated-code or repository-test execution requires verified OS isolation (SB07). | Actual isolation probe in disposable scratch fixture: unauthorized host filesystem, network and process access denied under documented policy; unsupported hosts fail closed. No real target-code execution enabled by this criterion. | PLANNED |
| S08 | Worker communication preserves typed request/response, total deadlines and scoped cancellation; parent remains authoritative. | IPC malformed output, worker crash, timeout, cancel race and success tests; no late completion can settle a newer dispatch. | PLANNED |
| S09 | Termination evidence is scoped and verifiable, not proof of remote non-execution; maintain conservative settlement. | Local kill after fake provider dispatch; 003.R consumes interrupted outcome with no duplicate invocation or unjustified budget refund. | PLANNED |
| S10 | A stuck/quarantined worker does not indefinitely block unrelated recovery; per-run locks and isolation remain intact. | Two-run recovery test with noncooperative child; bounded termination and independent healthy run progress; coordinate actual recovery changes with 003.R. | PLANNED |
| S11 | Replace misleading/mock-only collector/runner evidence with verifiable provenance and honest targeted-test outcomes; missing output cannot be reported as pass. | Isolated fixtures for success, nonzero exit, timeout, absent/truncated result and incorrect target; use real process evidence without enabling execution in a real target. | PLANNED |
| S12 | Preserve decomposition context in L3 parent rework and accurate targeted-test attribution. | Existing L3 flow regression with failed child/integration; parent rework retains spec/decomposition context and evidence. Coordinate graph changes with 003.R. | PLANNED |
| S13 | Native SDK tools, MCP, hooks, shell and tests cannot bypass admission; handler identity/capabilities are verified or denied. | Negative tests of unregistered/forged handler, hook/native-tool path and untrusted command; document remaining unavailable capabilities. | PLANNED |
| S14 | Existing offline runtime, approval, quarantine, retry and replay invariants remain intact. | End-to-end fake adapter through actual supervision/engine; full existing suite; combined 003.3/003.5/003.R scenarios. | PLANNED |

## Handoff to integration

Document supported host/backend, threat model, isolation capabilities, exact termination evidence and remaining limitations. Coordinate shared policy and contract changes before wiring. 003.R must handle durable settlement and recovery after process death; 003.5 must verify credential/redaction and revocation policy at real call sites. If a platform cannot verify isolation, refuse that path and report the limitation rather than silently weakening it.

## Evidence and closeout

All rows start PLANNED. Replace status only after recording exact test names, commands/results and relevant commit SHA; mark unmet items BLOCKED with a reason. Fakes establish local behavior, not combined-system acceptance. Follow [the parallel execution agreement](SPEC-003-PARALLEL-EXECUTION.md), including independent read-only review, blocker fixes, full quality gate and owner-approved merge. Run both offline demos and retain prior SPEC-002/003.1/003.2 regressions. Do not run live inference or upload evaluations during this track. Combined acceptance is required before 003.6.
