# SPEC-003.6 closeout: scoped provider evaluation (G5 partial)

Branch `spec/navora-003.6`, PR #39 (open, not draft; **not merged: the owner approves the merge**). Baseline `1ac6a45`.
Status at this commit: G5 is **partially validated under an owner-approved deferral and is NOT passed**. Live L3 is
deferred to SPEC-005, which must pass it before any general activation. General provider activation is **disabled**.
G6 has **not been requested**. Criteria and evidence: [SPEC-003.6 acceptance matrix](SPEC-003.6-ACCEPTANCE-MATRIX.md).

## Delivered

| Area | What | Main files |
|---|---|---|
| Evaluation admission | Persisted approval, aggregate allowance, reservations and settlements, count and completion pins, structured outputs | `src/navora/evals/activation.py`, `src/navora/ledger/store.py`, `src/navora/contracts/evaluation.py`, `src/navora/providers/structured.py` |
| Isolated egress (macOS) | Provider-only egress probe, fixed API identity, fail-closed on other hosts | `src/navora/sandbox/provider_egress.py` (AC02) |
| Phase 2 and G5 stages | Prompt run, count probe, stage 1 (23 counts), stage 2 (L1 and L3 workflows, one judge per workflow), gates | `src/navora/evals/phase_two.py`, `src/navora/evals/workflow_stage.py`, `src/navora/evals/baml_diagnostic.py`, `src/navora/evals/count_probe.py` |
| Scoring | Deterministic checks, judge minima (0.80), authorized-reads rule for stage 2 (AC09 amendment) | `src/navora/evals/evaluators.py` |
| Context alerts | Offline boundary and resume tests for the 35% and 40% alerts (AC11) | alert recording and rearm in `src/navora/graph/agent.py` (`39e87fb`); boundary and resume tests |

## Criteria

| ID | Status | Evidence |
|---|---|---|
| AC01 | PASS offline | Bounded manifest; offline ceiling tests (matrix) |
| AC02 | PASS offline on macOS | Controlled endpoints; provider-only egress |
| AC03 | PASS offline on macOS | Isolated adapter; `mock=False`; canary checks |
| AC04 | Approved for Phase 2; grant consumed | Matrix, D2 and D3 |
| AC05 | PASS offline | Deterministic evaluator fixtures |
| AC06 | PASS | Spec approval for offline implementation is recorded. Independent read-only review done 2026-12-29 ([below](#ac06-independent-review-2026-12-29)). The owner approved the matrix and accepted the non-blocking findings (2026-12-29). Gate evidence is identified by commit |
| AC07 | PASS offline | Live path holds a lost reply (cancel only): `tests/graph/test_sb_supervision.py::test_an_evidence_write_that_fails_after_a_good_reply_fails_closed` (live hold). The non-live path retries once (SPEC-003.4 item 6) |
| AC08 | **PASSED live at 25917f5** | Stage 1, run `e374b5ca`: 23 of 23 (20 prompt cases, 3 calibrations). Also 23 of 23 at d169958 |
| AC09 | **PARTIAL, NOT PASSED** | 25917f5 stage 2: L1 passed every check; L3 paused (`needs_input`) and was not judged |
| AC10 | **OPEN** | Settlements verified on ledger copies; provider reconciliation and budget review not done |
| AC11 | **PASS offline**; live partial | Synthetic boundary and resume fixtures; live: one measured 35% crossing (37.44%) only |
| AC12 | **BLOCKED** | Activation disabled; L3 a blocker; owner approvals not requested |

## G5 runs

Both 25917f5 runs ran under consumed approvals through the isolated child. Details are in the matrix section
[G5 status at 25917f5](SPEC-003.6-ACCEPTANCE-MATRIX.md#g5-status-at-25917f5-2026-12-29).

| Run | Commit | Result | Counts | Settled USD | Input / output |
|---|---|---|---|---|---|
| Stage 1 `e374b5ca` | 25917f5 | 23 of 23 passed | 23 | 0.047619 | 38,824 / 1,759 |
| Stage 2 `a13175de` | 25917f5 | L1 passed; L3 PAUSED, not judged | 21 | 0.103213 | 66,603 / 7,322 |
| Stage 1 `b5c4f82d` | d169958 | 23 of 23 passed | 23 | 0.047589 | 38,824 / 1,753 |
| Stage 2 `66b381bb` | d169958 | L1 failed strict trajectory only; L3 not run | 5 | 0.015941 | 10,816 / 1,025 |

SHA-256 of each `evidence.json` (git-ignored, under `specs/003-provider-integration/live-evaluation-candidate/`):

- Stage 1, d169958 `b5c4f82d`: `927352587afaaa9a4fbeed6892015d7c4d9fe59bb8ba3e9d4abbbb319e8f1f2c`
- Stage 1, 25917f5 `e374b5ca`: `2be7eaa02e599c2e9ae0ad54d71e4f27cd4198e02d7fc6a69b8b3ffd0806df2b`
- Stage 2, d169958 `66b381bb`: `5f1dae89dfaa243e67f3759113dba4d4592bf590334ec2dbb2118a0e40cdc349`
- Stage 2, 25917f5 `a13175de`: `51dca8f2a3c8ed9c77f58d64a47c65f80be90107f2d7d2d7e60bdf0c8f904210`

Manifest SHA-256: stage 1 at 25917f5 `4bacf691ac81a91ef37443725d558528a5a8b0a562ba364f311e7076071c6ecc`; stage 2 at 25917f5 `d3da35b91c4cc6c2f1c915bf283a319700b7a36979ebf929eb898497050e2361`; stage 1 at d169958 `c0c05f36bb29c8059ab483073e43a0eefa19f5202845e9a6345890f3c8a86fd3`; stage 2 at d169958 `9001fc2e629cf2e1b43cc771bbd1db6cdef789301c4db3f454b05988f81bb03f`.

The 25917f5 stage-2 L3 pause: the db child's Reviewer returned `needs_input` (`missing_information`) for storage files that the simulated repository does not contain. A `human.requested` followed. No live L3 run has completed.

## Deferral and waiver

- **Deferral (owner, 2026-12-29).** Live L3 validation is deferred to SPEC-005 (real agent workspaces, artifacts and execution). It is a **mandatory acceptance criterion before any general activation**. Recorded in the [roadmap](SPEC-002-ROADMAP.md#phase-05-real-workspaces-and-parallel-work) and the [SPEC-003 closeout](SPEC-003-CLOSEOUT.md). G5 is therefore partial, not passed.
- **Waiver (owner, 2026-12-29).** The AC09 trajectory rule is amended for stage 2 only: agent read-only calls are judged by authority (`scoped_calls`), and controller calls still match exactly. The amendment was made after the d169958 L1 failure. The 25917f5 L1 pass is the first run under it. It is not a re-run and does not pass G5. The strict rule stays the default elsewhere.
- No further live evaluations, implementation changes or scope expansion in this spec.

## Known limitations

Evidence and replay
1. Evidence exists only on this machine, in git-ignored `specs/` (`.gitignore:1`), including this spec, the manifests, the preflight files, the ledgers and the `evidence.json` files. Only this closeout and the matrices are tracked. The hashes are above.
2. Replay protection is machine-local. The one-time claims are files under `~/Library/Application Support/navora/consumed-grants`. The store is per user and per machine, and deleting it lets the same grant run again. Commits before `741976a` have no guard. The owner accepted this for the current scope on 2026-12-28.
3. The stage-1 gate and the claims stop mistakes, not an operator who can edit the checkout. Such an operator could forge the manifest, evidence, ledger or claim.
4. The five earlier runs store the grant as a wrapper. Validating it directly fails with 22 errors; the matrix records that fact and its reproduction. The cause of the seven individual live failures is unconfirmed.

Platform and CI
5. macOS only. Seatbelt is the only isolation backend, and every other host fails closed. Linux CI skips the 14 G5 run tests that need the macOS relay fixture (`tests/graph/test_g5_stage_one_run.py`, `tests/graph/test_g5_stage_two_run.py`). The failure-recording tests run on Linux.
6. Coverage does not reach `sandbox/child.py` or the runner child, because children do not inherit the coverage environment.

Live scope
7. Live L3 never completed. It paused at 25917f5 and was not judged. Its acceptance is the SPEC-005 criterion.
8. The workflows are synthetic and simulated: the repository, delivery and final approval (`mock_approval`, `MockTelegram`, a mock backend). No real repository, approval or merge was exercised.
9. One model (`claude-haiku-4-5-20251001`). Four G5 runs: two per stage (d169958 and 25917f5). Stage 1 has 20 synthetic prompt cases and 3 calibrations; stage 2 has the L1 and L3 workflows. The quality claim is limited to these cases.
10. The judge is calibrated on three labelled fixtures. The 0.80 floor is the approved threshold, and it is not a measure of judge accuracy.
11. The AC09 amendment was made after a failure, and the 25917f5 L1 pass depends on it.
12. The stage-2 workflow limit of 35 completions is kept. The largest scripted case needs 80, and the 36th claim is refused before it is sent. Raising the limit is an owner decision.
13. Stop rules: a failed completion settles at its full $0.031 reservation. The stage-2 settled stop at $0.50 was not reached. Each call is bounded to 180 s in the adapter.
14. D3 thresholds remain provisional in the [SPEC-003 matrix](SPEC-003-ACCEPTANCE-MATRIX.md) until the owner's activation review.

Money
15. Provider reconciliation is not done. Every settlement uses the isolated child's reported usage, not the invoice. The price table ($1 and $5 per million tokens) is the reviewed rate and must be re-checked before any activation.
16. Reservations are 16,000 input and 3,000 output tokens per dispatch ($0.031). G5 settled $0.214362 against $2.232 reserved, about 9.6%. Budgets are not yet calibrated (AC10).
17. A report above its reservation can overshoot a ceiling after the fact (SPEC-003.2 section 8, item 11). AC07 reports higher input usage separately.
18. A live lost reply holds the execution, cancel only, with `model_outcome_unverified`. The non-live path retries once, as SPEC-003.4 item 6 describes. SPEC-003.4 predates the live hold, so its text covers only the non-live path.
19. The old Anthropic API key has been replaced by a new Keychain entry. **Its revocation is not confirmed.**

Context
20. The live sample covers only the 35% crossing. The 40% alert, rearm and resume are verified with synthetic fixtures only.
21. In the resume test the agent's `alert` hook was called six times for four dedup keys. Delivery stayed single, because `Notifier` returns early for a delivered key. The hook-level count is not asserted, and the cause was not traced further.

Carried forward from sub-specs
22. SPEC-003.2: the adapter declares its own `mock` flag (003.6 verifies `mock=False`); `count_input` has no hard timeout; without a count, the reservation uses an estimate and a margin; one live driver per execution is assumed.
23. SPEC-003.3: a daemon worker can outlive a stopped call until its socket returns. Closing the client from another thread does not wake a blocked read on a real socket. Hard termination is SPEC-003.4 (SB05).
24. SPEC-003.4: no Linux backend. `count_input` termination is not recorded. A `cancellation_grace_seconds` below about 2.5 s quarantines calls that the adapter still kills (default 10 s; accepted 2026-12-21, documented, not enforced). `Runtime` passes the simulated flag, so no real handler runs.
25. SPEC-003.1: provider retention and Managed Agents behaviour were not verified.
26. SPEC-003.R: the legacy `SQLiteStore.resolve_decision` still serves direct callers. R10 was accepted by the owner.
27. Open phases: O-27 and O-36 (Phase 05, worktrees and parallel children), O-28 (Phase 06, real delivery). Real workspaces, artifacts and execution are what SPEC-005 needs before L3 can run live.

Found in the 2026-12-29 fact-check
- Old commits and keys: the git-ignored `specs/003-provider-integration/live-evaluation-candidate/run_evaluation.py` also records a grant and takes no claim. It refuses unless HEAD is `9efe51b`, an ancestor of `741976a`. Its mitigation is owner action: revoke the old key and store the new key under a different Keychain entry name. Not done. The script was not edited.
- Invoice variance: the E9 acceptance covered one run only. G5 has four runs, so that acceptance no longer covers them. Whether to require a verified hard invoice cap before live is an open owner decision (matrix E9).
- Billed rejected reply: the planner's reply at dispatch 13 failed UUID version 4 validation and was billed $0.014285 (3,840 input, 2,089 output). It is inside the stage-2 settled total of $0.103213, and a correction was used.
- No operator idle stop in stage 2: staged-05 had a 120 s idle stop, shorter than the 180 s call bound, and it interrupted a billed call. Stage 2 has only the 180 s adapter bound and the $0.50 settled stop.
- Unisolated HTTP 400: the 2026-12-23 structured count was refused with HTTP 400 `invalid_request_error`. The cause is unproven. The leading candidate (the root `anyOf` of bare `$ref`s) is not isolated.
- Judge review: D3 requires the owner to review judge verdicts (spot-checks) before activation. None is recorded.

## Outstanding owner actions before merge

- [ ] Confirm revocation of the old Anthropic API key. **Not confirmed.**
- [ ] Provider billing reconciliation (AC10). Compare with the expected cumulative workspace total of 252,722 input, 72,608 output and $0.615762 (unreconciled). **Not done.**
- [ ] Budget review (AC10): reservations $2.232 against settlements $0.214362 across the G5 runs. The 35-completion limit is kept for this evaluation (owner, 2026-12-29). The margin decision is **not done.**
- [x] Confirm the deferral record and the SPEC-005 entry criterion (owner, 2026-12-29).
- [x] Confirm that general activation stays disabled until SPEC-005 passes live L3 and G6 is requested.
- [ ] Rotate the evaluation key after the tests, revoke the old key, and store the new key under a different Keychain entry name (`run_evaluation.py`, old-commit residual). **Not done.**
- [ ] Decide whether to require a verified hard invoice cap before live (E9; the one-run acceptance no longer covers G5).
- [ ] Spot-check judge verdicts before activation (D3). **None recorded.**
- [ ] Decide whether stage 2 needs an operator idle stop, or accepts the 180 s bound alone.
- [x] AC06: the matrix is approved and the non-blocking findings are accepted (owner, 2026-12-29).
- [ ] Merge: **not done**. Merge waits for the owner to confirm old-key revocation and billing reconciliation (owner, 2026-12-29). Nothing is merged or activated.

## Checks

`make all` at `4707373` (code and tests; later commits change documentation only): exit 0 on macOS (about 14 minutes): black, ruff and ty clean; pytest 4,325 tests collected, none failed; coverage 95% (15,376 statements, 566 missed; 5,358 branches, 391 partial). Later commits change documentation only

## Handoff

SPEC-005 must include live L3 validation on real agent workspaces, artifacts and execution as a mandatory entry criterion before any general activation. Nothing in code enforces it today; see the [matrix AC12 section](SPEC-003.6-ACCEPTANCE-MATRIX.md#ac12-activation-verification-2026-12-29).

Enforceable L3 activation gating is a mandatory prerequisite before general activation (owner, 2026-12-29). The requirement is in the [roadmap](SPEC-002-ROADMAP.md#phase-05-real-workspaces-and-parallel-work). It is not built here.

## AC06 independent review (2026-12-29)

A separate Haiku 5.5 agent reviewed the spec, matrices, closeouts, roadmap and activation code at `dd0af24`, read-only. Verdict: pass with findings. It reported 540 focused tests passing; `make all` was not re-run.

One merge blocker, fixed: this closeout said `src/navora/graph/agent.py` was unchanged.

Addressed by the L3 gating text: activation is a constructor flag, and the SPEC-005 entry had no pass rule.

Not merge blockers, accepted by the owner (2026-12-29):

- AC02 lists denials (shared-IP hostnames, address changes, child DNS, external proxies) that no test isolates; they rest on the default-deny profile.
- The [SPEC-003 matrix](SPEC-003-ACCEPTANCE-MATRIX.md) "Entry to SPEC-003.6" table is the 2026-12-21 state and reads as current.
- The 003.6 matrix keeps superseded statements (the replay guard as a merge blocker; the five runs "cannot be replayed").
- The local spec says approval closes AC06's specification requirement, and allows continuation after interruption; the code treats an interrupted grant as consumed, which is stricter.
- The d169958 manifests are no longer on disk; only their SHA-256 values remain.
