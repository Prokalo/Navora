# SPEC-003 closeout: provider integration (G5 partial, G6 blocked)

Scope: sub-specs 003.1 to 003.R, merged to `main` at `1ac6a45` (2026-12-21), and 003.6 on PR #39 (branch `spec/navora-003.6`, open, not draft, **not merged: the owner approves the merge**).

Status: **G5 is partially validated under an owner-approved deferral and is NOT passed. G6 is blocked and has not been requested. General provider activation is disabled.** Live L3 validation is deferred to SPEC-005 and is a mandatory acceptance criterion before any general activation.

Matrix: [SPEC-003 acceptance matrix](SPEC-003-ACCEPTANCE-MATRIX.md). Evidence and per-criterion status: [SPEC-003.6 closeout](SPEC-003.6-CLOSEOUT.md) and [SPEC-003.6 matrix](SPEC-003.6-ACCEPTANCE-MATRIX.md).

## Gates

| Gate | Status |
|---|---|
| G1 SPEC-002.10 merged | PASS (PR #25, `dce42bc`) |
| G2 Sandbox SB01 to SB06 | PASS offline (macOS). Exercised by the two 25917f5 and d169958 G5 runs through the isolated child |
| G3 Contract suite for the activated adapter | PASS offline |
| G4 Finite token and cost budgets | PASS offline (003.6 AC01). The approved manifest's ceilings were used by the G5 runs |
| G5 Thresholds reviewed; met on a recorded isolated run | **PARTIAL, NOT PASSED** (owner-approved deferral, 2026-12-29). AC08 passed live; AC09 partial (L1 passed, L3 not judged); AC10 open; AC11 offline pass |
| G6 Owner approves provider, model, spend | **BLOCKED, not requested** |

## Sub-spec closeouts

- 003.1: [provider audit](SPEC-003.1-PROVIDER-AUDIT.md)
- 003.2: [closeout](SPEC-003.2-CLOSEOUT.md), [interface contract](SPEC-003.2-PROVIDER-INTERFACE.md)
- 003.3: [closeout](SPEC-003.3-CLOSEOUT.md), [matrix](SPEC-003.3-ACCEPTANCE-MATRIX.md)
- 003.4: [matrix](SPEC-003.4-ACCEPTANCE-MATRIX.md), [sandbox](SPEC-003.4-SANDBOX.md)
- 003.5: [matrix](SPEC-003.5-ACCEPTANCE-MATRIX.md)
- 003.R: [matrix](SPEC-003.R-ACCEPTANCE-MATRIX.md)
- 003.6: [closeout](SPEC-003.6-CLOSEOUT.md), [matrix](SPEC-003.6-ACCEPTANCE-MATRIX.md)

## Owner decisions

D1 (Claude Messages API first) approved. D2 (model and spend) deferred until activation (G6); the Phase 2 run approvals are recorded in the 003.6 matrix. D3 (thresholds) provisional until the activation review. The stage-2 trajectory rule is amended for the 25917f5 run (owner, 2026-12-29; see the 003.6 matrix). Owner review of judge verdicts is required before activation and none is recorded. D4 (optional extra) approved. D5 (no Agent SDK or Codex) approved.

## Deferral and waiver

- **Deferral (owner, 2026-12-29).** Live L3 validation moves to SPEC-005. It is a mandatory entry criterion before general activation. General activation stays disabled.
- **Waiver (owner, 2026-12-29).** The AC09 trajectory rule is amended for stage 2 only, after the d169958 L1 failure. Agent read-only calls are judged by authority. The strict rule stays the default elsewhere. The 25917f5 L1 pass is the first run under it, and it does not pass G5.

## Limitations

Evidence and replay
- G5 evidence exists only on this machine, in git-ignored `specs/`. SHA-256 values are in the [SPEC-003.6 closeout](SPEC-003.6-CLOSEOUT.md#g5-runs).
- Replay protection is machine-local (`~/Library/Application Support/navora/consumed-grants`). Deleting it lets a grant run again. Commits before `741976a` have no guard. Accepted by the owner for this scope, 2026-12-28.
- The stage-1 gate and the claims do not stop an operator who can edit the checkout.

Platform and CI
- macOS only. Seatbelt is the only isolation backend. Linux CI skips the 14 G5 run tests that need the macOS relay fixture.
- Coverage does not reach `sandbox/child.py` or the runner child.

Live scope
- Live L3 never completed; it paused at 25917f5 on a Reviewer `needs_input` and was not judged.
- The workflows are synthetic and simulated: repository, delivery and final approval are mocks. No real repository, approval or merge was exercised.
- One model (`claude-haiku-4-5-20251001`), one run per stage, 20 prompt cases and 3 calibrations. The judge rests on three labelled fixtures.
- The AC09 amendment was made after a failure. The stage-2 limit of 35 completions is kept (the largest scripted case needs 80).
- D3 thresholds are provisional until the activation review.

Money
- Provider billing reconciliation is not done. Settlements use the isolated child's reported usage. The price table is the reviewed rate and must be re-checked before activation.
- Reservations are $0.031 per dispatch. G5 settled $0.214362 against $2.232 reserved (about 9.6%). Budgets are not calibrated (AC10).
- A report above its reservation can overshoot a ceiling after the fact (SPEC-003.2).
- A lost live reply holds the execution (cancel only). The non-live path retries once (SPEC-003.4 item 6, which predates the live hold).
- The old Anthropic API key has been replaced by a new Keychain entry. **Its revocation is not confirmed.**

Context
- The live sample covers only the 35% crossing. The 40% alert, rearm and resume are verified with synthetic fixtures.
- In the resume test the alert hook is called for already-recorded crossings. Delivery stays single because the notifier deduplicates by key. The hook-level count is not asserted.

Found in the 2026-12-29 fact-check
- Old commits and keys: the git-ignored `specs/003-provider-integration/live-evaluation-candidate/run_evaluation.py` also records a grant and takes no claim. It refuses unless HEAD is `9efe51b`, an ancestor of `741976a`. Its mitigation is owner action: revoke the old key and store the new key under a different Keychain entry name. Not done. The script was not edited.
- Invoice variance: the E9 acceptance covered one run only. G5 has four runs, so that acceptance no longer covers them. Whether to require a verified hard invoice cap before live is an open owner decision (matrix E9).
- Billed rejected reply: the planner's reply at dispatch 13 failed UUID version 4 validation and was billed $0.014285 (3,840 input, 2,089 output). It is inside the stage-2 settled total of $0.103213, and a correction was used.
- No operator idle stop in stage 2: staged-05 had a 120 s idle stop, shorter than the 180 s call bound, and it interrupted a billed call. Stage 2 has only the 180 s adapter bound and the $0.50 settled stop.
- Unisolated HTTP 400: the 2026-12-23 structured count was refused with HTTP 400 `invalid_request_error`. The cause is unproven. The leading candidate (the root `anyOf` of bare `$ref`s) is not isolated.
- Judge review: D3 requires the owner to review judge verdicts (spot-checks) before activation. None is recorded.
- AC06 (003.6): independent read-only review done 2026-12-29; the owner approved the matrix and accepted the findings on 2026-12-29 ([details](SPEC-003.6-CLOSEOUT.md#ac06-independent-review-2026-12-29)).

Carried forward
- SPEC-003.2: the adapter declares its own `mock` flag; `count_input` has no hard timeout; without a count, the reservation uses an estimate and a margin.
- SPEC-003.3: a daemon worker can outlive a stopped call until its socket returns; hard termination is SPEC-003.4 (SB05).
- SPEC-003.4: no Linux backend; `count_input` termination is not recorded; a grace below about 2.5 s quarantines calls the adapter still kills (default 10 s, accepted 2026-12-21, not enforced); the Runtime passes the simulated flag, so no real handler runs.
- SPEC-003.1: provider retention and Managed Agents behaviour not verified.
- SPEC-003.R: the legacy `SQLiteStore.resolve_decision` still serves direct callers; R10 accepted by the owner.
- Open phases: O-27 and O-36 (Phase 05), O-28 (Phase 06). Real workspaces, artifacts and execution are a prerequisite for live L3.

## SPEC-005 entry criterion (mandatory)

**Live L3 validation on real agent workspaces, artifacts and execution, before any general activation.** Recorded in the [roadmap](SPEC-002-ROADMAP.md#phase-05-real-workspaces-and-parallel-work). No code enforces it today; it is a process requirement.

**Enforceable L3 activation gating is a mandatory prerequisite before general activation** (owner, 2026-12-29). See the [roadmap](SPEC-002-ROADMAP.md#phase-05-real-workspaces-and-parallel-work).

## Outstanding owner actions before merge

- [ ] Confirm revocation of the old Anthropic API key. **Not confirmed.**
- [ ] Provider billing reconciliation (AC10) against 252,722 input, 72,608 output and $0.615762 (unreconciled). **Not done.**
- [ ] Budget review (AC10). **Not done.**
- [x] Confirm the deferral record and the SPEC-005 entry criterion (owner, 2026-12-29).
- [ ] Rotate the evaluation key after the tests, revoke the old key, and store the new key under a different Keychain entry name (`run_evaluation.py`, old-commit residual). **Not done.**
- [ ] Decide whether to require a verified hard invoice cap before live (E9; the one-run acceptance no longer covers G5).
- [ ] Spot-check judge verdicts before activation (D3). **None recorded.**
- [ ] Decide whether stage 2 needs an operator idle stop, or accepts the 180 s bound alone.
- [x] AC06: the 003.6 matrix is approved and the non-blocking findings are accepted (owner, 2026-12-29).
- [ ] Merge: **not done**. Merge waits for the owner to confirm old-key revocation and billing reconciliation (owner, 2026-12-29).

## Checks

`make all` at `4707373` (code and tests; later commits change documentation only): exit 0 on macOS (about 14 minutes): black, ruff and ty clean; pytest 4,325 tests collected, none failed; coverage 95% (15,376 statements, 566 missed; 5,358 branches, 391 partial). Later commits change documentation only
