# REPORT5 — Track DG5 (diagnostic fixture attribution)

Base: `spec-002.6-dg5` @ 56c3760. Nothing committed. Scope: simulated-evidence integrity only; no real collectors.

## Items

### 1. Explicit failure attribution — FIXED
- `mocks.py`: `UnattributedFixture` (typed `ValueError`), `attributed()`, `Scripts` (a `defaultdict` that checks every `diagnose` and `targeted` entry **when it is scripted**, including entries added after construction, as `dg_rig.rig` does).
- A fixture needs a known `stage` and either `failure` (failure_id) or `failed` (failed test ids, or the failed operation for merge/delivery failures). Optional: `candidate`, `round` (default 1), `nth` (the n-th recorded failure of the run). Fixtures with owners but no observed test, a bad round, a non-dict, or a bare `targeted` bool are rejected.
- `targeted` entries are now `{stage, failure|failed, round, reproduced}`; a bare bool is rejected.

### 2. No wildcard matching — FIXED
- `MockWorld._fixture/_matches`: a fixture is taken only when stage, failure_id (if declared), candidate (if declared), `failed` identity (compared with what the ledger's recorded failure failed: failed tests of its runner report, or the cited failed operation), round and `nth` all equal the asking investigation's.
- Consumption is per (failure, round): the fixture is popped, bound to `(diagnosis, round)`, and recorded in `world.consumed`. Refusals go to `world.refused` (`unattributed` / `ambiguous`). Fixtures for other failures/stages/rounds stay in the script.

### 3. Nothing filled in from request or recorded failure — FIXED
- Deleted `failed = evidence.get("tests", self._signature(context))` and the synthetic `test_{i}` names. `get_failed_tests` observes exactly the fixture's `tests`; owners are index-aligned; fewer owners than tests leaves the rest unowned (→ ambiguous). `recheck` likewise has no defaults.
- `diagnostic.py::DiagnosticGraph._reproduces` now also requires that something was observed (failed test, conflict or infrastructure flag). An empty observation reproduces nothing, so the round is NOT_OBSERVED and no Researcher is called (before, an empty observation of a delivery failure — empty signature — counted as observed and reached the model).

### 4. Fail closed — FIXED (mock + graph), delivery master.py request below
Missing, unrelated, ambiguous (two candidates / duplicate attribution) and inconsistent (stage, candidate, failed tests, failed operation) fixtures bind `{}`: the round is NOT_OBSERVED, concludes unknown/`human_intervention`, no Researcher/Reviewer/targeted test. A `targeted` script that is non-empty but has no matching entry means "not reproduced".

**master.py change request (not edited):** for stage `delivery`, `MasterGraph._rework` records `integration.failed` with `evidence_refs=(state["test_ref"],)` — the passing parent test — not the failed delivery gate (`greptile_review` / `run_ci_checks`) operation/result. The graph (`_last_failed_check`, a `shortcut:` already in the tree) and the mock (`_identity`) both recover the failed gate as "the last gate result with `passed is False` on this candidate before the event". Requested: Master should put the failed gate's `result_ref` (and so its operation) in `evidence_refs`; then both shortcuts can be deleted. Until then both fail closed when no failed gate is found (gate passed, other candidate, or no gate ran): unresolved, no model call.

### 5. Adversarial regression tests — DONE
`tests/graph/test_dg5_attribution.py` (27 test cases): unattributed fixtures (8 parametrised + bare targeted), wrong stage, wrong failure_id, fixture for a failure that never happened, replayed fixture for a second failure, round-bound consumption, two candidate fixtures, duplicate attribution, omitted failed names (not copied), fixture naming other failed tests, empty fixture, partial owners, unrelated infrastructure flag, inconsistent failed test, inconsistent candidate, delivery gate named vs failed (negative and positive), targeted outcome for another failure / taken once.

## Migration of existing tests
Mechanical, every assertion kept. `tests/graph/factory.py`: `INTEGRATION`, `MERGE`, `PARENT`, `DELIVERY` (declared stage + failed identity + observed tests for the first required test the mock runner fails), `rounds()`, `failures()`. `tests/graph/dg_rig.py`: `RIG` (stage parent_tests, failure "k"), `rounds()`. Fixtures written `{...}` became `{**CONST, ...}`; `[X] * n` became `rounds(...)` (rounds of one failure) or `failures(...)` (successive failures). `src/navora/graph/demo.py` fixture attributed inline.
Tests changed beyond prefixing (because behaviour is stricter; each has a comment):
- `test_dg2_evidence`: `test_agreement_alone_never_classifies_infrastructure` (+`rounds(RIG, 3)`: a round that observes nothing now proposes nothing, so the 6 collector calls need an observed failure); the two-round fixtures now say `round: 2`.
- `test_dg3_binding`: failure-id test names failure `"a"`; `test_a_proposed_scope_is_not_proof_of_reproduction` (+observed failure); recheck fixture says `round: 2`.
- `test_dg4_failure`: the four delivery tests use a `delivery`-stage fixture.
- `test_dg_assisted`/`test_dg_limits`/`test_dg_deterministic`: tests that ran with no fixture and expected Researcher/targeted calls now script an observed (unowned) failed test per round; `targeted=[False]*n` became attributed entries; owners fixtures with more owners than tests declare the test names.
- `test_mg_downstream`: import alias (`DELIVERY` was a local name).

## Verification
(see bottom — filled from the commands actually run)

Commands actually run (worktree root, `UV_CACHE_DIR=$PWD/.uv-cache`):
- `uv run --locked black .` — clean (re-run after the last edit).
- `make all` (lint, typecheck, tests, coverage) — **exit 0**, final run after all edits (earlier runs failed on ruff I001/BLE001/SIM102 and ty diagnostics in `mocks.py`; fixed, then re-run). Log: `/private/tmp/claude-501/s/782495128553/scratchpad/makeall.log`.
- Before the lint fixes, the full suite had 22 failures from fixtures needing round/failure numbers, a delivery stage, or observed tests; all migrated as listed above.
- Negative-test check: with `mocks.py` and `diagnostic.py` temporarily restored from HEAD (new test file copied with a stand-in `UnattributedFixture` so it could import), **24 of the 27** cases in `test_dg5_attribution.py` failed and 3 passed. The 3 that pass on old code are regression guards for behaviour that was already right: `test_partial_owners_leave_the_attribution_ambiguous`, `test_a_fixture_naming_other_failed_tests_does_not_reproduce_the_failure`, `test_a_targeted_outcome_of_this_failure_is_taken_once`. New source restored and the file re-run: 27 passed. The temporary copy was deleted.
- `make all` final result: **1603 passed**, lint/typecheck clean (base was 1576).

## Not done / caveats
- delivery: depends on the master.py change above; the shortcut stays.
- `nth`/`round` default (round 1) are declared by the fixture rule, not inferred from the run.
