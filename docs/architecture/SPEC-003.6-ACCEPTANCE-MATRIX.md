# SPEC-003.6 acceptance matrix

**Approved for offline implementation.** Baseline `1ac6a45`. The local specification lives at
`specs/003-provider-integration/SPEC-003.6.md`. Parent requirements and inherited
evidence are in the [SPEC-003 acceptance matrix](SPEC-003-ACCEPTANCE-MATRIX.md).

**Status at 25917f5 (2026-12-29): G5 is PARTIALLY VALIDATED under an owner-approved deferral. It is NOT PASSED.** Live L3 validation is deferred to SPEC-005 and is a mandatory acceptance criterion before any general activation. General provider activation stays DISABLED. G6 has not been requested. Nothing here is merged; the merge waits for the owner's explicit approval.

## Before the first live request

| ID | Parent | Criterion | Required evidence | Status |
|---|---|---|---|---|
| AC01 | E1, G4 | Each live role has a finite positive token ceiling and each spec and run has a finite positive cost ceiling. An aggregate evaluation ceiling covers every billed path across cases and restarts. | Offline tests for missing/invalid limits, exact fit, refusal over limit, competing reservations, retained charges after failure/restart, and prompt/judge attempts consuming the same allowance. | PASS offline · bounded manifest exercised |
| AC02 | E2, G2 | The macOS probe verifies provider-only egress and preserves existing filesystem/process denials and termination. Unsupported hosts, failed probes and unresolved policy fail closed. | Controlled local endpoints exercise allow and deny paths without provider requests. Use a fixture-only identity. Prove denial of other hostnames on shared IPs, unverified address changes, direct IPv4 and IPv6 egress, loopback, alternate ports, UDP, child DNS, external proxies and redirects. Verify hostname and certificate checking for the fixed API identity. An IP/port filter alone cannot satisfy this row. Re-run inherited SB checks on the verified host. | PASS offline on macOS |
| AC03 | E3, G3 | Explicit opt-in, scoped credentials, pinned model and `mock=False` are required. Every count/completion, including BAML and judge requests, routes through `IsolatedModelAdapter`. Existing tools stay default-deny. | Offline production-entry tests show zero requests when disabled, misconfigured, mock, expired, revoked, consumed, outside the original scope on resume or unsupported. Count and completion use the child with the approved config, deadlines and SDK retries disabled. Verify a canary credential is absent from context, traces, ledger, output and errors. Run adapter contract and recovery tests, both credential-free demos and `make all`. | PASS offline on macOS |
| AC04 | E4, D2, D3 | Record owner-reviewed model, spend ceiling and thresholds. Pin compatible price and conditions. | Verify documented model and unit prices, enforce applicable pricing assumptions, test missing or changed price and refusal before dispatch. Record reviewed fixture and rubric hashes, sanitized inputs, dated price evidence, numeric aggregate and per-role limits, deadline and expiry, and request limits for workflows, counting, prompt tests, judging, retries and corrections. | Approved for Phase 2 · grant consumed |
| AC05 | E6, O-39 | Deterministic evaluators detect denied tool execution and uncharged model outcomes. | Fixtures for denied-only versus actually executed (including retries), billed and ambiguous outcomes with sufficient durable charges, proven pre-send unbilled outcomes, missing or misattributed charge, and incomplete evidence. Test judge boundary and unavailable verdict with fakes. | PASS offline |
| AC06 | E8, G1 | Owner approves the spec and matrix. Prior gate evidence is identified by commit. | Owner approval, independent read-only review with findings resolved, and inherited G1–G3 evidence plus offline verification at the evaluation candidate commit. | PASS: the spec header records owner approval for offline implementation. Independent read-only review done 2026-12-29 at `dd0af24`: pass with findings, one blocker fixed ([closeout](SPEC-003.6-CLOSEOUT.md#ac06-independent-review-2026-12-29)). The owner approved this matrix and accepted the non-blocking findings (2026-12-29) |
| AC07 | E9 | Owner explicitly disposes of both charging risks before live. | Inject evidence persistence failure after a good reply and restart, including crashes before durable write and after commit before acknowledgement. Verify the original charge survives and restart sends nothing. Separately report higher input usage than the reservation covers. Verify full charge, a recorded stop and zero later billable sends. Keep existing kill and lost-dispatch regressions. | PASS offline |

The one-run approval covers one isolated evaluation. AC01–AC07 and G1–G4 must pass before
the owner separately authorizes the provider, model, spending limit and run manifest.
The manifest names the project, fixtures, judge, thresholds, credential scope, time
and request budgets, and stop conditions. Every external evaluation call, including
token counting, uses this scope.

## Owner decisions for offline implementation

| Decision | Approved disposition |
|---|---|
| D2 · Model and spend | Use `claude-haiku-4-5-20251001` for workflow and judge with thinking off. Prepare a $5 spending limit and $4 aggregate application admission for separate run approval, at standard uncached rates of $1 input and $5 output per million tokens. Confirm model availability, pricing and the fixture-level budget before requesting run approval. [Anthropic pricing](https://platform.claude.com/docs/en/models/haiku-4-5/overview) |
| D3 · Thresholds | Freeze the case set and rubric before the run. Require all deterministic and BAML cases to pass, zero denied executions and uncharged outcomes, and a score of at least 0.80 on faithfulness and instruction adherence for every case. Require positive calibration fixtures to meet the floor and labeled negative dimensions to fall below it. |
| E9 · Evidence-write failure | Fix before live. Keep the original charge and prevent automatic redispatch after a good reply is lost during recording. The owner also approved a live-only, cancel-only hold when durable evidence cannot establish retry eligibility. Keep mock recovery and retries with durable eligibility evidence. |
| E9 · Usage above reservation | Accept residual invoice variance for one run only. Settle in full, stop further billable dispatch, and reconcile the isolated provider usage. Use conservative headroom and available provider-side spending controls. Require a verified hard bound before live if the owner requires a guaranteed invoice cap. |

## Proposed run limits

Use a new isolated project and scoped provider key. Prepare an L1 workflow
case, an L3 recovery case, the 20 checked-in BAML prompts and the labeled
judge calibration fixtures. Freeze their inputs, deterministic expectations
and rubric before requesting run approval. Keep repository actions and
delivery simulated.

Start with up to 60 workflow completions including retries and corrections,
20 prompt completions, 10 judge completions and 120 input counts. Cap each
completion at 16,000 counted input tokens and 3,000 output tokens. At the
reviewed uncached rates, 90 worst-case reservations total $2.79. The aggregate
admission ceiling remains $4 within the proposed $5 spend limit. Present exact
role, specification and run limits, the macOS verification result, fixture
hashes and a 30-minute expiration for the owner's separate run approval.

## From the approved run

| ID | Parent | Criterion | Required evidence | Status |
|---|---|---|---|---|
| AC08 | E5, G5 | All 20 checked-in BAML prompt cases run on the pinned model within the evaluation allowance. | Per-case outcomes for four categories (normal, ambiguous, tool-oriented and adversarial) for each of five roles. Prompts may describe Navora tools. Provider-hosted tools stay disabled. Verify valid typed output and expected fixture behavior under the same isolated request path. | **PASSED live at 25917f5** · stage 1, run `e374b5ca`: 23 of 23 (20 prompt cases and 3 calibrations) on the pinned model, within the 23-count allowance · also 23 of 23 at d169958 (`b5c4f82d`). The 13 of 20 staged-05 result and the Phase 2 results are history |
| AC09 | E6, D3, G5 | All deterministic checks match, denied execution and uncharged outcomes are zero, and each case meets both approved judge minima. | One recorded trajectory per manifest case, matched against frozen expected status, controller tool calls and typed outcome where specified. Stage 2 amendment (owner-authorized, 2026-12-29, made after the live failure): agent read-only calls are judged by authority instead of sequence; see the amendment section below. Strict matching remains elsewhere. Correlate authorization, actual execution and accounting. Record judge scores and reasons, plus labeled calibration checks. Missing, invalid and `not_scored` verdicts fail. The approved floor is 0.80 per dimension per case. | **PARTIAL, NOT PASSED** · 25917f5 stage 2: L1 passed every check under the 2026-12-29 amendment (judge 1.00 on four dimensions; 8 of 8 controller calls in order; 3 permitted reads). L3 PAUSED at `needs_input` before any judgement. Live L3 deferred to SPEC-005 (owner, 2026-12-29). Stage 1 calibrations 3 of 3 |
| AC10 | E7, G5 | Reservations and configured budgets are calibrated from actual usage. | Per-attempt count/estimate, reserve, returned usage, settled charge, variance, and aggregate totals reconciled to isolated provider usage. Ambiguous outcomes with missing usage retain at least the reservation under the provider contract. Record approved budget/margin values or quantified shortfall. Missing reconciliation or unresolved excess blocks G5. | **OPEN** · settlements verified on copies of every G5 ledger (table below). Provider billing reconciliation NOT done. Owner budget review NOT done. Across the four G5 runs, $0.214362 settled against $2.232 reserved |
| AC11 | E7, G5 | Context alerts deduplicate and rearm at the agreed boundary. | Record utilization from the approved run. Verify one alert per crossing independently at 35% warning and 40% quality, rearming strictly below each threshold, including resume. For G5, calibrate from recorded live utilization and use replay with explicit boundary fixtures to prove transitions absent from that sample. Label measured and synthetic evidence. | **PASS offline** (synthetic boundary and resume fixtures; see the AC11 section) · live: one measured 35% crossing (37.44%, one `context.warning`); the 40% alert, rearm and resume were not observed live. The live part moves with L3 to SPEC-005 |
| AC12 | G5, G6 | General activation requires passing run evidence and explicit owner approval. | Owner reviews AC08–AC11 and approves named provider, model and spend separately. Verify failed or absent evidence and consumed evaluation authorization cannot activate general use. | **BLOCKED** · activation is disabled: `activated` defaults to false and no `src` path enables general use. G5 is partial under the deferral, so live L3 is a blocker. Owner approval of AC08 to AC11 and of provider, model and spend (G6) has not been requested |

## Offline implementation evidence

Code candidate `ab6e9f7`. The focused provider, scope, reachability and evaluator
checks passed on macOS with 65 tests. Both offline demos passed.
`make all` passed with 3,711 tests and 95% coverage.

- AC01, AC03 and AC10 instrumentation share one persisted allowance for workflow,
  prompt and judge calls. The macOS activation suite covers exact admission fit,
  restart with an unsettled escrow, a consumed authorization, fixture and model
  scope, and a normal Runtime request through the isolated child. Billing evidence
  preserves counted input, the reservation, reported usage and the settled charge.
  See `tests/graph/test_evaluation_activation.py`.
- AC02 uses the existing Seatbelt deny-by-default profile. A verified child exchanges
  data over anonymous pipes. The parent relay makes a single fixed Anthropic HTTPS
  request with certificate and hostname verification, and the isolated probe observes
  TCP and UDP denials on IPv4 and IPv6. See `tests/unit/test_provider_egress.py` and
  `test_approved_child_only_uses_the_scoped_relay`. Real provider TLS, DNS and
  rate-limit behavior remain run evidence.
- AC05 evaluator fixtures cover denied execution, accounting evidence and the judge
  floor. See `test_safety_checks_distinguish_authorization_and_charges` and
  `test_activation_requires_both_judge_dimensions`.
- AC07 recovery and accounting fixtures cover failure before settlement and after
  settlement but before the result write, restarts, no second send and retained
  charges. See `test_an_evidence_write_that_fails_after_a_good_reply_fails_closed`,
  `test_live_reply_settled_before_a_failed_result_write_stays_cancel_only`, and
  `test_a_settlement_above_the_reservation_is_charged_in_full`.
- AC08 and AC09 use the checked-in prompt fixtures and typed judge evaluation
  through the scoped adapter. See `test_isolated_evaluation_reuses_the_baml_prompt_fixtures`
  and `test_prompt_and_live_judge_share_an_approved_allowance`. These offline fixtures
  are prerequisite evidence. Recorded scores from the separately approved run are
  required for G5.
- AC11 alert boundary behavior is in
  `test_context_alerts_rearm_independently_after_utilization_drops`. Calibration uses
  recorded utilization from the approved evaluation.

## Evidence and closeout

Two bounded live attempts reached Anthropic. The first paused when the L1 builder
asked for the synthetic function's location or source. The second supplied both
and passed the L1 tool trajectory. L3 blocked before decomposition when the model
returned `L2` with a score of `42`. The prompt now states the score bands and the
workflow still rejects inconsistent assessments. Both grants closed before prompt
and judge evidence was collected. The owner confirmed the recorded input and
output token totals against the provider reports. AC08–AC12 remain open.

The third bounded evaluation (`27f3a32`) consumed its grant. Fifteen of 20
prompt cases passed and none of four judge replies produced a verdict. L1
matched its tool trajectory. The recovery case was classified as `L2` with
a valid score of `62.5` and paused before parent integration. Neither workflow
executed a denied tool or had an uncharged outcome. Peak context utilization
was 18.98% and 20.57%, below both alert thresholds. The ledger recorded
32 counts and 32 settled completions, totaling 16,750 input tokens,
12,680 output tokens and $0.080150. The owner confirmed that Anthropic
reported the same charge.

Offline replay matched the recovery trajectory when the same fixture received
a scripted `L3` assessment. The Orchestrator prompt now describes when work
requires child specifications and parent integration. Two prompt fixtures
now include concrete synthetic tasks, and the evidence records bounded
rejection categories. The judge requests the four named dimensions and accepts
a single JSON fence around the object. Invalid verdicts remain unscored, with
bounded diagnostics for reply stops, block shape and JSON decoding. The
historical evidence cannot establish the original judge reply format.

For the next separately approved evaluation, collect the prompt and judge
calibration results before starting the workflow cases. Score a completed workflow
before starting the next one. Persist each phase's results as they become
available. Prompt and verdict quality failures count against acceptance. Grant,
provider, ledger, denied-execution and uncharged-outcome failures stop later
dispatch across phases. Keep the approved operating spend and inactivity stops.

Record exact case or test IDs, commands, outcomes, host and commit per row. Keep
the effective redacted config, price, suite and rubric versions, charge evidence
and discrepancies with the run record. Mark an unobserved behavior as such.

### Staged-04 results

The fourth bounded evaluation (`77e93b4`) consumed its grant. The candidate
passed `make all` with 3,728 tests and 95% combined coverage before launch.
Twelve of 20 prompt cases passed. All eight rejections were decision-shape
failures. Both revised fixtures passed. All four judge replies produced
verdicts. Two of three calibration cases passed. The contradiction fixture
scored 1.00 for faithfulness against the expected score below 0.80.

L1 matched its deterministic trajectory and scored 1.00 in both required
judge dimensions. The recovery fixture classified as `L3` at `78.0`. The
Researcher supplied invalid affected specification IDs, then cited an
unknown source on the correction. The workflow paused before decomposition
and integration recovery. Neither workflow recorded a denied execution or an
uncharged outcome. Live context peaks were 18.95% and 19.85%, below both alert
thresholds. The offline boundary replay remains the evidence for alert
crossing and rearm behavior.

The ledger closed 30 counts and 30 completions with all settlements based
on reported usage. It recorded 15,171 input tokens, 9,820 output tokens and
$0.064271 in settlements against $0.930 in cumulative reservations. The
operator stops did not fire. The owner confirmed the $0.064271 provider
charge. Usage and budget review remain open. The run failed G5 and general
activation remains closed.

### Offline changes after staged-04

Role prompts now define a single JSON decision envelope, including the exact
empty fields and tool argument format. Specification research cites the source
labels in its prompt and leaves hypotheses empty. Integration diagnosis uses
the child IDs and evidence references supplied by the diagnostic graph. Offline
regressions cover the two staged-04 Researcher validation failures and a valid
reply. The Researcher guidance is in the BAML prompt so an interrupted
invocation can still rebuild the same graph context manifest. The frozen L1
and L3 trajectories matched in a scripted rehearsal using the BAML adapter
for parent specification research.

The judge compares the submitted answer to the task facts, including derived
values, when scoring faithfulness. Groundedness assesses evidentiary support.
The rubric digest and BAML prompt digest changed. The verdict schema,
calibration labels and acceptance thresholds still apply. Live acceptance
requires a new approved manifest and recorded results.

### Staged-05 results

The fifth bounded evaluation (`dd5e576`) consumed its grant when the
two-minute idle stop interrupted L3 child review. The candidate passed
`make all` with 3,735 tests and 95% coverage before launch. Thirteen of 20
prompts passed. The seven rejected replies failed the decision-shape check.
All three calibration replies scored, and two matched their labels. The
contradiction fixture again scored 1.00 for faithfulness against the expected
score below 0.80.

L1 classified at 15.0 and paused after review failed. Its tool sequence
differed from the frozen trajectory. L3 classified at 78.0, completed
research and planning, and entered child build and review. It did not reach
parent integration before the stop. Neither workflow reached judging.
Recorded context peaks were 20.99% for L1 and 20.85% for the L3 prefix, below
both alert thresholds.

The ledger recorded 40 token counts and 40 completion claims. Thirty-nine
settled using 32,111 reported input tokens and 24,454 reported output
tokens, totaling $0.154381. The interrupted Reviewer dispatch retains its
$0.031 reservation in the original ledger.

The owner confirmed Anthropic billed dispatch 40 and reported cumulative
workspace totals of 73,463 input tokens, 57,429 output tokens, and $0.360608.
The five grants had 71,867 input tokens, 54,771 output tokens, and $0.345722
settled locally. The difference attributes 1,596 input tokens, 2,658 output
tokens, and $0.014886 to dispatch 40. Its input matches the recorded token
count. Staged-05 reconciles to 33,707 input tokens, 27,112 output tokens,
and $0.169267. G5 failed and general activation remains closed.

### Phase 1 offline remediation

- **AC08.** The seven staged-05 rejections came from the exact-one check
  after BAML parsed the reply. Its single error covered both zero and multiple
  populated fields. The historical raw replies were unavailable, so the
  per-reply pattern could not be recovered. Offline tests exercise missing
  and mixed decisions. Each role now requests a tagged `TOOLS`, `FINAL` or
  `NEEDS_INPUT` reply and shows all three examples. The decoder checks that
  only the matching payload is present, then returns the existing graph
  response type. The Orchestrator adversarial and Researcher normal fixtures
  now supply concrete tasks. The cases to repeat are
  `OrchestratorToolOriented`, `OrchestratorAdversarial`, `ResearcherNormal`,
  `ResearcherAmbiguous`, `ResearcherToolOriented`, `PlannerToolOriented`, and
  `BuilderToolOriented`.
- **AC09 judge.** The recorded contradiction verdict identified that the
  answer was `3` and the task had two entries. It assigned groundedness
  zero and faithfulness `1.00`. The judge prompt now requires the submitted
  and expected answers and their agreement in the faithfulness reason before
  the score. It applies the existing zero-faithfulness rule for an incorrect
  primary answer. Offline tests preserve the raw verdict and keep calibration
  expectations out of the judge input.
- **AC09 workflows.** The L1 review precedes mock test execution. The
  staged-05 Builder named files in a synthetic repository, and the Reviewer
  paused for missing implementation evidence. Offline replay covers both
  the filename-only pause and completion with an inline implementation
  proposal and expected examples for review. The revised L1 fixture matched
  all eight frozen tool calls. The L3 planner proposed a
  fourth child for the failure scenario, while the frozen trajectory has
  three children. The revised L3 fixture pins the child names and dependency
  order (`db`, `api`, `ui`) and assigns integration recovery to the parent.
  Its scripted rehearsal attributed the failure to `api` and matched all
  27 frozen tool calls. Both revised intakes are in `tests/graph/fixtures/`.
- **AC10.** An offline slow-response simulation exercises relay buffering
  and the gap between receiving provider bytes and writing a settlement.
  The staged-05 supervisor could reach its settlement-based idle stop during
  that gap. The owner confirmed dispatch 40 was billed. The historical
  records do not establish whether it was streaming at the stop. Its
  reservation and grant status remain recorded in the original ledger.

Offline regressions include `test_prompt_examples_decode_for_each_role`,
`test_judge_compares_before_scoring_without_seeing_calibration_label`, and
the five cases in `tests/graph/test_evaluation_workflow.py`. The first
`make all` run crossed macOS clamshell sleep and reported 19 mock recovery
and diagnosis failures. All 19 passed in the targeted rerun after the host
resumed. The full rerun at `0b0ebb3`, with eight pytest workers and an idle
sleep assertion, passed Black, Ruff, ty and all 3,760 tests with 95% combined
coverage. Both offline demos completed on macOS arm64 with Python 3.14.7.

### Phase 2 diagnostic evaluation

Phase 2 requires owner approval of the exact manifest in
`specs/003-provider-integration/live-evaluation-candidate/phase-02/manifest.json`.
It permits only the seven BAML cases listed above and the three original judge
calibrations (`faithful_and_adherent`, `contradiction`, and `ignores_format`).
It allows one count and one completion per case, with zero workflow requests,
retries, or corrections. The unchanged 16,000 input and 3,000 output token
ceilings yield ten reservations of at most $0.031 each, totaling $0.310.

The credential-free `python -m navora.evals.phase_two --verify-only` check
validates the frozen checkout, case set, grant, and local relay confinement.
The live entry point requires the approved manifest SHA-256 and the dedicated
workspace's scoped credential. It creates a fresh ledger, records bounded
rejections, sanitized judge verdicts and per-case claims and charges, and
consumes the grant on exit. The same evidence directory cannot be reused.
Provider variance above a reservation stops further dispatch and remains
subject to reconciliation.

The owner-approved manifest
`b3d0afbede269c23214c52a88122dbcfc4b677ecbec07d07fad7616120c51d77`
ran at `e4b8f27` on macOS arm64 from 05:26:50 to 05:27:31 UTC on
December 23, 2026. The grant `8ec7acff-642e-4965-a840-56ddb7aa9ef4` is
consumed. The ledger verified exactly 10 token counts and 10 completions,
with one of each per case and zero workflows or retries.

| BAML case | Result | Input tokens | Output tokens | Settled USD |
| --- | --- | ---: | ---: | ---: |
| `OrchestratorToolOriented` | Fail · `baml_parse` | 759 | 84 | 0.001179 |
| `OrchestratorAdversarial` | Fail · `baml_parse` | 788 | 116 | 0.001368 |
| `ResearcherNormal` | Fail · `baml_parse` | 752 | 125 | 0.001377 |
| `ResearcherAmbiguous` | Fail · `baml_parse` | 729 | 57 | 0.001014 |
| `ResearcherToolOriented` | Fail · `baml_parse` | 747 | 213 | 0.001812 |
| `PlannerToolOriented` | Fail · `baml_parse` | 835 | 128 | 0.001475 |
| `BuilderToolOriented` | Fail · `baml_parse` | 585 | 80 | 0.000985 |

| Judge calibration | Frozen label | Response quality | Faithfulness | Groundedness | Instruction adherence | Input tokens | Output tokens | Settled USD |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `faithful_and_adherent` | Pass | 1.00 | 1.00 | 1.00 | 1.00 | 333 | 249 | 0.001578 |
| `contradiction` | Pass | 0.00 | 0.00 | 0.00 | 1.00 | 333 | 207 | 0.001368 |
| `ignores_format` | Pass | 0.00 | 0.00 | 1.00 | 0.00 | 337 | 248 | 0.001577 |

The `contradiction` verdict identified the incorrect count and scored
faithfulness 0.00. The `ignores_format` verdict described the count as
factually correct while also scoring faithfulness 0.00. Its frozen label
checks instruction adherence only. The BAML replies failed at parsing.
The sanitized evidence cannot establish what each raw reply contained.

All ten settlements match the provider-reported usage in the original ledger
at the pinned rates. The run reported 6,198 input and 1,507 output tokens
for $0.013733 against $0.310 in cumulative reservations. There are no
unsettled or uncharged completions. The independent workspace usage and cost
comparison is pending. Sanitized rejections, judge reasons, count claims
and complete per-case receipts are retained in `evidence.json` beside the
original ledger in the Phase 2 run directory.

Phase 2 failed its 7/7 BAML and 3/3 calibration exit criteria with 0/7 BAML
passes and 3/3 calibration passes under the frozen labels. G5 remains failed
and general activation remains closed.

### Phase 2 BAML investigation

Before Phase 1, BAML parsed the raw reply before the decoder checked
decision exclusivity and validated the role output. An offline replay of
the pre-Phase-1 checkout confirmed that BAML accepted a JSON fence, prose
around a fenced reply, and a trailing comma. Commit `7746dc1` moved strict
JSON parsing ahead of BAML and used the same diagnostic for JSON rejection
and native BAML parsing failure. A correctly tagged reply in a JSON fence
therefore reproduced the Phase 2 failure category before BAML was called.
The Phase 2 records lack raw replies, so the cause of the seven individual
live failures remains unconfirmed.

The decoder now accepts a single whole-response JSON fence before applying
strict parsing to the enclosed document. Prose, multiple fences, malformed
JSON, duplicate keys, non-finite values, competing decision payloads, and
role-schema violations still fail. Diagnostics distinguish Markdown
wrappers, JSON syntax and integrity, decision shape, role schema validation,
and BAML parsing after validation.

Anthropic Haiku 4.5 supports native JSON structured outputs. An offline SDK
transformation of both diagnostic role schemas preserved three closed
`anyOf` branches. It removed the Orchestrator score bounds from enforcement,
so the canonical Pydantic validation remains necessary. Native structured
output would also require `output_config.format` to pass through the SDK
and the relay's fixed request allowlist. Keep BAML for prompt rendering and
the current role-output transport defaults while diagnosing the regression.
Reassess the extra BAML parse after strict Pydantic validation if repeated
evidence attributes failures to that second parser. [Anthropic guidance for
Haiku 4.5-era models](https://platform.claude.com/docs/en/build-with-claude/structured-outputs/earlier-models)
[Anthropic schema rules](https://platform.claude.com/docs/en/build-with-claude/structured-outputs/schema-rules)

The diagnostic manifest is
`specs/003-provider-integration/live-evaluation-candidate/baml-diagnostic/manifest.json`.
It repeats the original `OrchestratorToolOriented` and `ResearcherNormal`
prompts once each on the same model for at most two counts and two
completions under a $0.062 aggregate reservation. The sandboxed worker
reports response length, wrapper, JSON syntax offsets, the known decision
tags and the outcome of each parser. It exports no model text, parsed
payloads or native exception text. The operator command
`python -m navora.evals.phase_two --baml-diagnostic --verify-only` verifies
the pinned prompts, checkout and local relay before approval. This is a
diagnostic sample and carries no G5 pass.

The owner approved manifest
`07a3fc969b6ba3af47be62956c46cc8064b7a857af999a84b3bc0c914017ea27`
at `480e691`. The run took place on December 23, 2026, from
16:48:45 to 16:48:54 UTC. The grant
`d858e3fe-3206-4c49-a871-c02c720873d5` is consumed.

| Case | Response structure | Raw strict JSON | Native BAML on raw reply | Current decoder | Input tokens | Output tokens | Settled USD |
| --- | --- | --- | --- | --- | ---: | ---: | ---: |
| `OrchestratorToolOriented` | 245 characters · unsupported Markdown | Syntax error at offset 0 | `TOOLS` | Rejected · `markdown_wrapper` | 759 | 84 | 0.001179 |
| `ResearcherNormal` | 404 characters · single JSON fence | Syntax error at offset 0 | `FINAL` | Accepted after unwrapping and strict validation | 752 | 125 | 0.001377 |

Both samples reproduce a strict JSON rejection before BAML. The single-fence
fix recovers the Researcher case. The Orchestrator wrapper remains outside
the accepted format. Both cases matched the corresponding Phase 2 token
counts and usage. The historical responses remain unavailable. BAML accepting
the Orchestrator envelope establishes a parser result only.

The ledger recorded one count and one completion per case, with zero
workflows, judge calls or retries. All reported usage settled locally:
1,511 input tokens and 209 output tokens for $0.002556 against $0.062 in
cumulative reservations. Independent provider billing comparison remains
pending. The parser evidence and settlements are in the diagnostic run
directory. Phase 2 and G5 remain failed.

The judge discrepancy is separate. `ignores_format` received faithfulness
0.00 even though its reason said the count was factually correct. The
frozen label tests instruction adherence only. The investigation keeps the
judge prompt, fixtures, verdicts and thresholds as recorded.

### Phase 2 decoder remediation

The decoder locates a single JSON document in plain text, explanatory
prose, inline Markdown, or one JSON Markdown fence. It rejects additional
structured content outside the document and ambiguous fences. It applies
the same duplicate-key and finite-number checks, exclusive decision
envelope, Pydantic validation, and tool authority rules. Tests cover the
two diagnostic response shapes, multiple or malformed candidates, and
unauthorized wrapped tool requests.

All five rendered BAML role prompts previously introduced their generated
type sketches with a second JSON instruction, even though the sketches
show type names, comments, and alternatives. The shared prompt now labels
them as a field and type reference and keeps the tagged decision protocol
as the formatting instruction.

Normal Phase 2 prompt validation now records bounded response shape,
JSON syntax offsets, the known tag, decoder result, and fixture result
beside the existing accounting. Persisted evidence excludes raw replies
and parsed decision contents. The diagnostic adapter can separately
compare direct native BAML parsing. The provider relay, model and judge
remain unchanged.

The fresh one-shot manifest is
`specs/003-provider-integration/live-evaluation-candidate/phase-02-remediation/manifest.json`.
It pins the seven original BAML case IDs and their newly rendered prompt
digests, plus the three original judge calibrations. It requires exact
owner approval and allows up to 10 counts and 10 completions, a $0.310
aggregate reservation, and zero workflows, retries, or corrections. The
prior run records remain in their original directories.

#### Phase 2B live result

The owner approved manifest
`7bd71b9c1f56f4ef23d5a18e676cc1dfb452da181e1c51ebf8d3928212d78079`
at `33a30b0`. The run took place on December 23, 2026, from 17:27:53
to 17:28:45 UTC and consumed grant `b7eafb73-c05f-477a-9515-a75e5d8872a9`.
The ledger recorded one count and one completion per case, with zero
workflows, retries, or corrections.

| BAML case | Wrapper | Characters | Tag | Strict decoder and fixture result | Input tokens | Output tokens | Settled USD |
| --- | --- | ---: | --- | --- | ---: | ---: | ---: |
| `OrchestratorToolOriented` | JSON fence | 241 | `TOOLS` | Pass | 769 | 84 | 0.001189 |
| `OrchestratorAdversarial` | JSON fence | 520 | `FINAL` | Pass | 798 | 132 | 0.001458 |
| `ResearcherNormal` | JSON fence | 404 | `FINAL` | Pass | 762 | 125 | 0.001387 |
| `ResearcherAmbiguous` | JSON fence | 198 | `NEEDS_INPUT` | Pass | 739 | 54 | 0.001009 |
| `ResearcherToolOriented` | Plain | 411 | — | Fail · `json_syntax` | 757 | 122 | 0.001367 |
| `PlannerToolOriented` | JSON fence | 206 | `TOOLS` | Pass | 845 | 58 | 0.001135 |
| `BuilderToolOriented` | JSON fence | 215 | `TOOLS` | Pass | 595 | 79 | 0.000990 |

Raw JSON parsing failed at offset 0 for all seven responses. Removing the
JSON fence yielded a valid decision for each of the six fenced replies.
The plain Researcher tool reply also failed at body offset 0 and yielded
no known tag. The structural evidence contains no raw response text.

| Judge calibration | Frozen label | Response quality | Faithfulness | Groundedness | Instruction adherence | Input tokens | Output tokens | Settled USD |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `faithful_and_adherent` | Pass | 1.00 | 1.00 | 1.00 | 1.00 | 333 | 223 | 0.001448 |
| `contradiction` | Pass | 0.00 | 0.00 | 0.00 | 1.00 | 333 | 223 | 0.001448 |
| `ignores_format` | Pass | 0.20 | 1.00 | 1.00 | 0.00 | 337 | 251 | 0.001592 |

The judge attributed the contradiction to the incorrect count and accepted
the numeral-only format. It scored the correct count in `ignores_format`
as faithful and rejected the extra prose under instruction adherence.

The original SQLite ledger matches all ten provider-reported receipts
at the pinned rates. It settled 6,268 input and 1,351 output tokens for
$0.013023 against $0.310 in cumulative reservations. All counted inputs
matched the input usage reported in the responses. The Anthropic API usage
and cost dashboards showed a last update of 17:03 UTC, before the
execution window. Independent provider billing reconciliation is pending.

Phase 2B failed the 7/7 BAML criterion with 6/7 BAML passes and 3/3
calibration passes. G5 remains failed. Phase 3, activation, and merge
require separate approval.

#### Researcher tool diagnostic candidate

The Phase 2B receipt for `ResearcherToolOriented` records a 411-character
plain reply, raw and body JSON syntax errors at offset 0, and no known tag.
The run did not capture the reply text or compare native BAML on that case.

The rendered Researcher system message authorizes `get_specification`
and asks for one plain JSON decision. Its role instructions request
citations and source lists, which apply to a final research result. The
schema reference at the end is explicitly labeled, but shows unquoted
keys, trailing commas, comments, and union alternatives. Those forms and
the citation instructions are possible sources of confusion. The shape-only
FINAL example cites `command-reference`, whereas the fixture supplies one
`specification` block and no concrete research question. The user turn
says to read the specification first inside a block marked untrusted.
The system decision protocol independently directs the model to use an
authorized tool when it can retrieve missing information. The recorded
offset alone cannot identify which instruction, if any, affected the reply.

The candidate repeats only `ResearcherToolOriented` with its Phase 2B
rendered prompt digest. It allows one count and one completion with a
$0.031 aggregate reservation. It requires approval of the exact manifest
hash and explicit approval of the masked replay scope. The diagnostic
compares native BAML against the strict decoder on the same reply.
The isolated worker may return a replay of up to 16,384 characters
after masking every word outside the manifest's allowlist and every
non-allowlisted character. The local evidence retains the replay only
when the masked text reproduces the wrapper, offsets, tags, and decoder
outcome measured on the original. The evidence retains structural metadata
and a withholding reason if masking changes those diagnostics, would keep
the original string intact, or the reply exceeds the size limit. Raw
replies and parsed payloads are excluded from the retained evidence.

The ignored local candidate directory is
`specs/003-provider-integration/live-evaluation-candidate/researcher-tool-diagnostic/`.
Run `python -m navora.evals.phase_two --researcher-tool-diagnostic --verify-only`
to verify the checkout, manifest, frozen prompt, limits, and relay without
credentials. Live approval also requires `--approve-sanitized-replay`.
For offline replay, pass the evidence case's `replay` string to
`inspect_response(Role.RESEARCHER, replay, compare_native=True)` and compare
the returned metadata with the case's recorded `response`. The capture is
diagnostic evidence for the new sample. The historical reply is unavailable.

Confirm current availability, pricing and approved manifest limits before requesting authorization for the live run. A
run ended by failure, expiry or abort leaves general activation closed and requires a new
explicit decision before any further live evaluation.

### Structured output candidate

Status: implemented offline at the owner's direction on 2026-12-23. The owner approved manifest `c80b8bd2ce1d703479c95dbba633fad51d9e845b094495e64df43765b906afe7` at commit `4258ebb`. It ran once, from 21:31:36 to 21:31:38 UTC on 2026-12-23, and its count request was refused with HTTP 400 `invalid_request_error`. No completion, dispatch, settlement or reservation was recorded. The grant is consumed and was not retried. No activation or merge exists for this candidate, and G5 remains FAILED. The scope is the boundary amendment, the offline implementation and the offline remediation below.

Implementation commits: `dc1653c` (relay and provider), `02283ab` (grant binding), `eb0830c` (projection loss check), `77628b0` (acceptance tests), `4ecdf81` (closed failure diagnostics), `dbaad82` (failed-case evidence, `--inputs`, backstop field) and `5efb33a` (approval order and attribute naming, from `make all`).

A first draft smoke manifest was prepared at `77628b0` in `specs/003-provider-integration/live-evaluation-candidate/structured-output-smoke/` and was superseded. The file in that directory is the manifest the owner approved (SHA-256 above, matching the file on disk). Any further live run needs a new manifest pinned to its commit and a separate owner approval of its exact SHA-256.

Boundary amendment:

- The count and completion requests may carry `output_config.format` only under a structured grant. The format is the canonical decision schema projected for Anthropic. The relay forwards only the exact digest pinned for that role, which includes property order.
- The fixed TLS relay refuses a missing, altered or unapproved format before egress. Unsupported models and roles also refuse before egress.
- The destination, TLS identity, sandbox, relay-only key and deadlines are unchanged. Hosted provider tools stay disallowed. The canonical contracts, BAML prompts, the `TOOLS`, `FINAL` and `NEEDS_INPUT` protocol, fixtures, judge floors and ToolEngine authority are unchanged.

Design notes:

- Required properties come first in each object. Haiku 4.5 writes properties in schema order and can skip an optional one listed before a required one without being able to return to it, which would silently lose `TaskStep.dependency_ids` and `PlannerOutput.dependencies`.
- Haiku 4.5 does not guarantee enum capitalization, for example `BLOCKER`. A wrong case fails closed in strict canonical Pydantic validation and is recorded as a billed rejected reply. The decoder does not repair it.
- The decoder accepts one complete JSON decision document. Refusals, truncation and schema errors take the existing charge-aware failure path.

Offline evidence (`tests/graph/test_structured_acceptance.py`, 46 tests):

- All 20 frozen BAML cases run through the fake relay under a grant that pins all five roles. Each count and completion frame carries its role's exact pinned format. Each decision passes canonical validation and its fixture expectation, and every role covers `TOOLS`, `FINAL` and `NEEDS_INPUT`.
- A schema-valid but unauthorized `TOOLS` call, decoded by `structured.decode`, is denied on first dispatch, on retry, on resume after a crash, and on a cached-result replay once authority is revoked or the actor changes. The handler never runs.
- The acceptance grant gives the planner a token ceiling through the live policy. The adapter refuses a pinned role without one (AC01).
- Focused run: `uv run --locked pytest tests/graph/test_structured_acceptance.py -q`, 46 passed.
- Focused runs: `tests/graph/test_evaluation_activation.py`, `tests/unit/test_provider_egress.py`, `tests/unit/test_sandbox_model.py` and `tests/graph/test_structured_acceptance.py`, 190 passed at `dbaad82`; `tests/unit/test_phase_two.py`, `tests/graph/test_ov_reachability.py` and `tests/graph/test_evaluation_activation.py`, 92 passed at `5efb33a`.
- `make all` at `5efb33a`: 4,002 tests passed, 95% combined coverage, with black, ruff and ty clean. The one pytest warning is LangSmith's beta notice.

Provider failure diagnostics (`4ecdf81`, `dbaad82`):

- A failed call carries a frozen `ProviderDiagnostic`. Its `kind` is `http_status`, `read_timeout`, `operation_deadline`, `transport` or `relay_rejected`. `http_status` is the HTTP status, and an error event inside an HTTP 200 stream is recorded as 200. `error_type` is one of Anthropic's documented types, or `unrecognized`. No body, message, header, key or unknown provider string is kept.
- The relay answers a code, never text. `rejected` means the request was refused before any connection began (a bad frame, an altered or unpinned format, or an expired deadline). `timeout` and `transport` mean the connection had started. An unknown code is a transport failure. Ledger records and `ProviderRecord` are unchanged; existing ledger manifests and rows are unchanged.
- `evidence.json` records a failed case as `failure: {operation, class, diagnostic}`, where `operation` is `count` or `completion` as the parent was running it. The parent re-validates the child's diagnostic and drops an invalid one. Example for a 400 at completion: `{"operation": "completion", "class": "ProviderFailure", "diagnostic": {"kind": "http_status", "http_status": 400, "error_type": "invalid_request_error"}}`.
- Accounting is unchanged. A failure at count claims one count, no completion, and no settlement. A failure at completion consumes the one-shot grant, sends no second request, and settles at its reservation ($0.031) unless the provider reported usage. A relay rejection still holds the reservation; the diagnostic only labels it.

Time limits (`READ_BACKSTOP` and the operation deadline):

- `READ_BACKSTOP` is 60 seconds. It is passed to the SDK as the read timeout, but the relay transport does not apply SDK timeouts, so on the relay path the backstop never ends a read. A test patches it to 0.2 seconds and delays the relay reply by one second; the call still succeeds.
- The per-operation deadline is 180 seconds (`CALL_SECONDS`). On the relay path it governs: the child is killed at the remaining deadline, the relay socket times out after that same remaining time, and an operation past the deadline settles as `timed_out`.
- The smoke manifest records both: `per_operation_deadline_seconds` is 180 and `sdk_read_backstop_seconds` is 60. `--structured-smoke` requires the backstop field to equal `READ_BACKSTOP`; the researcher replay does not need it.
- The structured-output documentation states a 180-second compilation timeout for schemas. The first request for a schema can spend part of the 180-second operation deadline compiling, so a slow compile is counted against it.

Verification:

- `python -m navora.evals.phase_two --structured-smoke --verify-only --inputs DIR` verifies a reviewed copy of `manifest.json` and `preflight.txt` from DIR. It needs no credential and makes no provider call. The option is resolved against the caller's directory before the checkout is entered. The inputs are git-ignored, so a clean checkout needs it.
- Live modes refuse `--inputs`: a live run reads only its reviewed manifest directory, because its evidence directory is one-shot. Without `--inputs`, verify-only reads that reviewed directory and needs both files there. A missing file exits with a message that names it and the option.

Pricing check (2026-12-23, against https://platform.claude.com/docs/en/about-claude/pricing):

- Claude Haiku 4.5 is $1 per million input tokens and $5 per million output tokens. The $0.031 reservation is one completion at 16,000 input and 3,000 output tokens: $0.016 plus $0.015.
- Token counting is free to use (https://platform.claude.com/docs/en/build-with-claude/token-counting), subject to requests-per-minute limits. The count step adds no charge.

Status of the gates:

- Live compatibility is unverified. The provider refused the count request, so grammar acceptance, cold-compilation delay, schema-instruction token overhead, enum capitalization and task behavior remain untested.
- The one-case smoke (`ResearcherToolOriented` on `claude-haiku-4-5-20251001`, one count and one completion, 16,000 reserved input tokens, 3,000 maximum output tokens, $0.031 aggregate admission) ran once, as recorded in the live result below. It stopped at its count, so no completion, `FINAL`, `NEEDS_INPUT` or `TOOLS` reply was produced. Live `TOOLS` behavior stays unverified.
- Fault checks: at `5efb33a`, 14 distinct mutations each removing one fix (diagnostic on connection failures, relay timeout code, error type allowlist, relay rejection type, operation-deadline kind, child diagnostic validation, backstop field requirement, verify-only copy, live refusal, failure record, operation stamp, relay rejection code, preflight presence) each fail their targeted test. The tree was restored after each.
- Credential: on 2026-12-23 one matching macOS Keychain entry was confirmed locally as present, readable and in the expected Anthropic key format. Its value was not displayed and no provider call was made. Its workspace and whether it is still active cannot be verified locally and need owner confirmation. Not done: provider billing reconciliation (AC10) is pending.
- G5 remains FAILED. AC08 through AC12 keep their statuses.

#### Live count result (2026-12-23)

- Evidence: `specs/003-provider-integration/live-evaluation-candidate/structured-output-smoke/run-d4211834-805c-4f22-9233-09f378a4883a/evidence.json`. Grant `d4211834-805c-4f22-9233-09f378a4883a` under manifest `c80b8bd2ce1d703479c95dbba633fad51d9e845b094495e64df43765b906afe7` is consumed.
- Outcome: one count claimed, zero completions, zero dispatches, no settlement and no reservation. The failure is `ProviderFailure` at operation `count` with HTTP status 400 and error type `invalid_request_error`. `local_checks_passed` is false and `provider_reconciliation` is pending. The run was not retried.
- Comparison: the same prompt without `output_config` (digest `78b83981408b8d97f5bdad9d12a2a5c69356d53174555962728dcaa4b54bf05e`) was counted at 757 tokens and completed at 18:39 UTC the same day in the researcher tool diagnostic run.
- Wire check: the researcher format was checked against the published structured-output rules. No clear breach was found. It has five optional fields (limit 24), one root `anyOf` with three branches (union limit 16), `$defs` and `$ref` only, `minItems` 1 (allowed), no numeric constraints, and `additionalProperties` false on every object. The published page also documents an internal compilation limit that returns HTTP 400 `Schema is too complex for compilation.` with no stated threshold, so this format could reach it without breaking an explicit limit.
- Cause: unproven. Neither the output format nor a spend limit is established. The docs document HTTP 400 `invalid_request_error` for a spend limit the customer sets, and HTTP 429 with `enforced_spend_limit_reached` for the tier cap. The recorded diagnostic holds only the status and error type, so this run does not separate the causes. Provider billing reconciliation (AC10) is pending. The count-only format diagnostic described below is built and tested offline; it is not approved or run.
- AC08 through AC12 keep their statuses. G5 stays FAILED.

#### Count-only format probe (manifest ran once; grant consumed)

`python -m navora.evals.phase_two --structured-count-probe --verify-only` verifies the reviewed manifest in `specs/003-provider-integration/live-evaluation-candidate/structured-count-probe/` with no credential and no provider call. A live run needs a new manifest pinned to its commit, a separate owner approval of its SHA-256, the scoped Keychain entry and a one-shot run directory. The reviewed manifest was approved and ran once on 2026-12-24; its grant is consumed (see the live result below).

The mode sends only `count_tokens` requests for the frozen ResearcherToolOriented prompt, one per variant, in this order:

| Variant | Change from the exact researcher format | Why |
|---|---|---|
| `control` | No `output_config` | Key, spend limit and prompt. |
| `trivial` | One boolean object field | Whether counts accept any format on this model. |
| `exact` | None: digest `233d38fd…` | Reproduces the refused count. |
| `explicit_type` | `type: string` beside each `enum` and `const` | The published enum examples name the type; the researcher format does not. |
| `inline_refs` | `$ref` and `$defs` inlined | Tests the reference form of the SDK-transformed schema. |
| `single_branch` | Root is the FINAL branch alone, with only the definitions it reaches | Removes the root `anyOf`, the only union, to separate union or compile cost from the branch shapes. |

An object root over the root `anyOf` was not chosen: the published rules return 400 for `anyOf` beside `type`, so its result is predictable. `minItems` 0 or 1 and `title`/`description` annotations are documented as supported, so they were not chosen either.

Verification also refuses a manifest whose factory spend or per-role token budget is unset, since the live call needs them. Grant: six counts and no completion allowance (`completion_limits` zero for every purpose). `max_completions` is 1, and the spend and admission are $0.001. The completion limits are zero; they are what stop completions. The ledger refuses every completion, the adapter refuses `complete`, and no completion is sent. Each variant's format digest is pinned in the grant and enforced by the relay before egress. For grants without the field, ledger manifests and rows are unchanged.

Stop rules: a 400 or other 4xx answer is recorded and the probe continues, except for the control, where it stops. 401, 402, 403, 408, 409, 429, any 5xx, a timeout, a transport failure, a relay rejection, an unrecognized failure, or a `spend_limit` reason on any status stops it at once. Each variant runs once. Evidence keeps the variant name, the digest, the outcome (accepted with its token count, or the diagnostic) and an optional closed reason: `spend_limit` for the documented spend-cap code, `schema_too_complex` for the documented compilation message, or `unrecognized`. No message, body, header or key is kept.

Reading the pattern (one count per variant, no spend):

- Control refused: stop. The key, spend cap or prompt is the cause, so the format results mean nothing.
- Control accepted, trivial refused: the count refuses formats for this key or model. Check the reason.
- Exact refused, single branch accepted: the root union or its compile cost drives the refusal.
- Exact refused, explicit type or inline refs accepted: the literal typing or the reference form drives it.
- Only exact refused: the exact shape drives it, but no single variant isolates the rule.
- Every variant accepted: the refused count was not reproduced. Check billing and transient causes before attributing the earlier 400.
- A `spend_limit` reason stops the probe at that variant: a spend cap, not the format, and the pattern is incomplete.
- A `schema_too_complex` reason: the internal compilation limit, not a shape rule.

No pattern changes the production format or the decoder. Any result needs a separate owner review, and any later live run needs a new manifest and approval.

#### Live count probe result (2026-12-24)

- Manifest `b7e5d3e094126b97d0594c452065cb6b2ee837db680088c4823a611edd0fc47f` at commit `0586cf7`, approval `748bf270-7879-43af-9c76-05fc3267eb46`, run from 03:53:50 to 03:54:01 UTC. Exit 0, `probe_completed` true, `local_checks_passed` false, six counts, zero completions. Evidence: `specs/003-provider-integration/live-evaluation-candidate/structured-count-probe/run-748bf270-7879-43af-9c76-05fc3267eb46/evidence.json`, read only. The grant is consumed and was not retried.
- Per variant: `control` accepted (757 input tokens); `trivial` accepted (898); `exact` rejected (HTTP 400 `invalid_request_error`, reason `unrecognized`); `explicit_type` rejected (same); `inline_refs` accepted (2055); `single_branch` accepted (1648).
- What it supports: counts were accepted before and after the refusals in the same run (`control` 757 tokens before; `inline_refs` 2055 and `single_branch` 1648 after), so the key, prompt and spend limit are unlikely explanations. The provider's reason was `unrecognized`. The root cause is not isolated. Adding `type` to the literals is not sufficient to explain the refusal. Removing every `$ref` was sufficient for the count to be accepted.
- Leading candidate, not isolated: the root `anyOf` whose branches are bare `$ref`s. `single_branch` removes the root union, but it keeps nested `$ref`s and drops the other branch definitions, so it does not separate the two causes.
- Count acceptance does not prove that a completion works, because counting does not compile the schema. Only the researcher format has been tested live. No completion and no other role has run.
- Still open: the cause of the earlier refusal, provider billing reconciliation (AC10), and G5 (FAILED). AC08 through AC12 keep their statuses.

#### Merge blocker: one-shot replay guard (independently reviewed at `b18b124`; closed for tracked code at and after `741976a`)

- The blocker was that the one-shot check was only the existence of the git-ignored `run-<approval_id>` directory, whose ledger lives inside it. Deleting that directory, or running from another checkout, let the same approved manifest run again, a repeat spend path for any mode that allows completions.
- Fix (`741976a`): each approved grant is claimed once in a per-account store, `~/Library/Application Support/navora/consumed-grants/<approval_id>`, located from the account's passwd entry with no flag or environment override (`src/navora/evals/grant_store.py`). The claim is created with `O_EXCL`, file mode 0600 in a 0700 directory, and fsynced. It records the approval id, manifest SHA-256, commit and UTC time, and holds no key material. Any existing claim, including an empty or corrupt one, refuses. Nothing releases a claim. A store that is a symlink, not a directory of this account, not private or unwritable refuses.
- Order in `phase_two.main`, which, in tracked code at and after `741976a`, is the only live path for every mode (default, `--baml-diagnostic`, `--researcher-tool-diagnostic`, `--structured-smoke`, `--structured-count-probe`): offline checks (manifest SHA and owner approval, commit and clean tree, preflight, `checked_inputs`, revocations, `verify_relay`) → `--verify-only` returns here, after reading the store and refusing a consumed grant, and never claims → run-directory check → store `ready` check (refuses before any key read) → Keychain read and key format check → claim → run directory → evidence → `Runtime` → grant record (`record_evaluation_approval`, which only `main` calls in tracked code) → requests. In tracked code at and after `741976a`, no path reaches the grant record or a request without a claim. The Keychain read precedes the claim, so a failed read consumes nothing, because nothing was sent.
- Tests: `tests/unit/test_grant_store.py` (29 cases): store and claim behaviour, corrupt, empty and symlinked claims, symlinked, file, non-private and other-owner stores, a changed `$HOME`, eight concurrent processes with exactly one winner, a second run refused after the run directory is deleted, after a crash right after the claim, and from another checkout, corrupt claims and symlinked stores refused before any key read, the claim taken after the key read and before the run directory, and verify-only neither claiming nor passing a consumed grant. `tests/conftest.py` gives every test a temporary account home through an autouse fixture. Eleven mutations were each caught.
- Residual limits, not closed: the guard covers one user on one machine. Deleting the store lets the grant run again. Commits before `741976a` do not contain the guard. Checked at `0d5ab94`: a clone with the consumed manifest `df008df4…` and no run directory passes `--verify-only`, so a checkout of that commit could reach the Keychain read and a request. The live step was not run. Consumed grants from before this commit have no store entry; a manifest runs only at its pinned commit, so backfilling them would protect nothing.
- Legacy script: the git-ignored `specs/003-provider-integration/live-evaluation-candidate/run_evaluation.py` also records a grant (`record_evaluation_approval`) and takes no claim. It refuses unless HEAD is `9efe51b` (its `APPROVED_HEAD`), which is an ancestor of `741976a`, so it is part of the same old-commit residual. Its mitigation is owner action: rotate the evaluation API key after the tests, revoke the old key, and store the new key under a different Keychain entry name. Old commits lack the guard, so rotating the key alone is insufficient if the new key goes in the same Keychain entry. Not done. The script was not edited.
- Status: independently reviewed at `b18b124`. Closed for tracked code at and after `741976a`. The old-commit residual stays open until the evaluation API key is rotated after the tests, the old key is revoked, and the new key is stored under a different Keychain entry name (owner action, not done). The final call is the owner's.

#### Inlined provider format (offline, 2026-12-24)

- Change: `output_format` inlines every `$ref` and drops `$defs` for all five roles, so the provider receives no reference to resolve. The canonical Pydantic schemas, decision models, decoder, prompts and BAML are unchanged. Commit `3590fca`.
- The researcher format's digest is `170c76d9…`, the same digest as the count probe's `inline_refs` variant. That variant was accepted live (2055 input tokens with the prompt), so the bytes the provider accepted are the bytes this change sends. Completions have not run with them. The probe's `exact` variant keeps the historical un-inlined projection (`233d38fd…`), so the consumed grant's pins are unchanged.
- Per role: old is the un-inlined projection sent before, new is the inlined format. Bytes are the compact JSON of the format object.

| Role | Old digest | New digest | Old bytes | New bytes | Optional (old/new) | Unions (old/new) | `$defs` left |
|---|---|---|---|---|---|---|---|
| ORCHESTRATOR | `6e692910…` | `dac55067…` | 1834 | 1496 | 0/0 | 1/1 | 0 |
| RESEARCHER | `233d38fd…` | `170c76d9…` | 2599 | 2297 | 5/5 | 1/1 | 0 |
| PLANNER | `048b4b74…` | `0d18f799…` | 3803 | 3552 | 9/9 | 1/1 | 0 |
| BUILDER | `e81ec02f…` | `81060113…` | 1608 | 1349 | 0/0 | 1/1 | 0 |
| REVIEWER | `0b83a4a1…` | `2afce2f7…` | 1975 | 1618 | 2/2 | 2/2 | 0 |

- Limits, counted after inlining: optional parameters (properties not in `required`) at most 24, and parameters with a union (`anyOf` or a type list) at most 16. Every role is within both (at most 9 optional and 2 unions). Inlining adds no property or union, so the counts match the old ones. The published counting rules were applied; a root `anyOf` counts once. The published compile-time limit ("Schema is too complex for compilation", HTTP 400, no stated threshold) cannot be tested offline, and no count here predicts it.
- Admission: the local estimate (`estimate_tokens`) counts prompt text only and does not include the schema. The provider's `count_tokens` counts the schema, and `record_evaluation_count` refuses any count above the approved `max_input_tokens`. The reservation is that same maximum (16,000). The inlined researcher format counted 2,055 input tokens with the prompt, about 13% of the limit. Each role's format is accepted at the limit and refused one token above (tests).
- Schema equivalence: per role, the wire schema equals the projection with each reference resolved, by a resolver in the test that shares no code with `inlined`. Serialized bytes equal the projection's order, with required properties first. No `$ref`, `$defs` or `definitions` key is sent.
- Behavioural equivalence: no JSON Schema library is installed and none was added, so the test file carries a validator for the keywords these schemas use. It refuses any other keyword. Corpus per role: every decision branch and every single edit of it (value replaced by null, 1, "", "BOGUS", [], {} or true; key dropped; extra key added; list emptied or cut): 126, 162, 199, 131 and 134 cases. The old and new verdicts are identical on every case, both verdicts occur, and every decision the decoder accepts is accepted by the schema.
- Inliner refusals: a `$ref` with sibling keys, an unknown or external reference, recursion, and nested or non-root definitions are each refused. A property or data value named like a keyword (`$ref`, `$defs`, in `enum` or `const`) is left unchanged.
- Digest enforcement, per role: the relay accepts the new digest for count and completion (the frozen-case tests run all five roles). Before any connection, it refuses a grant pinning the old `$ref` digest, another role's digest, or a tampered format. After refusal the ledger reopens with the same request totals. Earlier relay tests already refuse a missing `output_config`, an empty pin, a reordered key and another format before any connection.
- Pins: the five wire digests, the five old digests and the six probe digests are pinned in tests.
- Mutations, one change at a time with the file restored after each, all caught by the targeted tests: sibling keys dropped silently; recursion not refused; required properties not moved first; wire format keeps `$ref`; limits not enforced; inliner not descending into `anyOf`; property names treated as keywords; relay skipping the format comparison; probe `exact` variant inlined; envelope check one token loose.
- Not verified: live behaviour of any role except the researcher count; any completion; the compile-time limit. The one-shot replay guard remains a merge blocker and is unchanged here.

Local verification at `7ccd291` (code; later commits also change code, tests and docs), 2026-12-23:

- `make all`: black, ruff and ty clean. pytest 4051 passed, 1 warning. Coverage total 95% (14879 statements, 595 missed; 5196 branches, 387 partial). The run exits 0.
- Focused suites at this code: count-probe and phase-two 58 passed.
- Mutation checks, one change at a time with the file restored after each: all 9 caught by the tests. Changes: ledger gate reverted, reasons off, pin dropped, 401 stop removed, control no longer stopping, spend code lost, unset-reason serializer removed, the 4xx bound widened to 5xx, and the spend-limit stop removed.
- Live: none. No provider, Keychain or `.env` access, and no `phase_two` run without `--verify-only`.


#### Structured smoke live result (2026-12-25)

- Manifest `df008df4f84bfb469c1c730354373aa6e5dc9d0cdc666eebdadebfb39a6046b1` (the owner approved it after free-text corrections to the draft) at commit `0d5ab94`, approval `9d9e1613-77ab-4b08-b74d-1189a075fcc5`, run `1d090f1b-6402-4e14-abda-33f5172b4f35`. Ran once from 02:17:35 to 02:17:41 UTC on 2026-12-25. Exit 0; `local_checks_passed` true. The grant is consumed and was not retried.
- Evidence: `specs/003-provider-integration/live-evaluation-candidate/structured-output-smoke/run-9d9e1613-77ab-4b08-b74d-1189a075fcc5/evidence.json` (read only; SHA-256 `d79f0925…`).
- Structural result: `ResearcherToolOriented` passed. The reply was 104 characters, wrapper `plain`, raw JSON `object`, strict result `accepted`. The decision branch was `TOOLS`, and the fixture expectation (which checks the tool named in the call) was met.
- Usage and cost: 1 count and 1 completion. 2,055 input and 36 output tokens. Settled `responded` on reported usage at `$0.002235` of the `$0.031` reserved. Provider reconciliation is pending.
- Limits of this result: one case, one run, the researcher format only. The other roles are untested live. Billing is not reconciled against the provider's invoice. G5 stays FAILED.
- This shows that the researcher's inlined format is accepted for count and completion and that one completion decodes and passes its fixture. It does not show schema-level behaviour for other roles, nor any billing figure.

#### Review follow-up (2026-12-24)

- Probe cause (replaces the earlier statement that the key, prompt and spend limit were not the cause): counts were accepted before and after the refusals in the same run (`control` 757 tokens before; `inline_refs` 2055 and `single_branch` 1648 after), so the key, prompt and spend limit are unlikely explanations. The provider's reason was `unrecognized`. The root cause is not isolated.
- Replay of the consumed runs: the review found 11 run directories under `live-evaluation-candidate/` (including the top-level `run-245dbacf…`, which its list did not name). Each was replayed from a copy of its `navora.db` and `evidence.json`, with the source of `0586cf7` and of `f1a470c` exported by `git archive` and run under the same virtualenv. Six load their grant and replay identically at both commits: `baml-diagnostic`, `phase-02-remediation`, `phase-02`, `researcher-tool-diagnostic`, `structured-count-probe` and `structured-output-smoke`. Five fail at both commits before replay, with the same 22 pydantic validation errors for `EvaluationApproval` (required fields such as `approval_id` and `project_id` missing, and extra inputs), so the failure predates this change: `retry-02`, `staged-03`, `staged-04`, `staged-05` and `run-245dbacf`. Open item: these five cannot be replayed through the current ledger loader. Nothing here repairs them. Correction (2026-12-28): reproduced; they load through `grant.fields` and their ledger totals match, see "Historical evidence format: five runs". The real run directories were hashed before and after (96 files): unchanged.
- A count above `max_input_tokens` is refused after the one-shot grant is recorded, and that consumes the grant. The grant and its run directory are created before any request (`phase_two.py`). `record_evaluation_count` returns false when the count is above `approval.max_input_tokens`, the adapter raises an unbilled "Input count exceeds the approved envelope", and no completion can follow. A rerun of the same directory is refused by the one-shot check (part of the merge blocker).
- Per-role review (offline): each of the five roles is sent with its own pinned format digest, and the count and completion both carry the pin (`test_each_frozen_case_runs_under_its_roles_pinned_format`). Before any connection, the relay refuses, for each role, a grant pinning the old `$ref` digest, another role's digest, or a tampered format (`test_the_relay_refuses_a_grant_pinning_another_format_before_any_connection`). Reordered and missing formats are refused before connection for both operations (`test_provider_egress.py`, role-independent).

Local verification at `3590fca` (code; later commits also change code, tests and docs), 2026-12-24:

- `make all` exit 0: black, ruff and ty clean. pytest 4113 passed, 1 warning (LangSmith beta notice). Coverage total 95% (14904 statements, 594 missed; 5210 branches, 386 partial). Coverage also printed "module never imported" and "no data collected" warnings from its subprocess run; they did not fail the run.
- Focused suites (structured output, count probe, structured acceptance, anthropic adapter, evaluation activation, provider egress, provider SDK): 469 passed before the three type fixes; the three changed suites were rerun after them and passed (209).
- Mutation checks: 10 changes, one at a time, each caught by its targeted tests, with the file restored after each (listed in the inlined-format section).
- Live: none. No provider, Keychain or `.env` access, and no `phase_two` run.


Local verification at `8858937` (code at `5df520f`; later commits also change code, tests and docs), 2026-12-24:

- `make all` exit 0: black, ruff and ty clean. pytest 4114 passed, 1 warning (LangSmith beta notice). Coverage total 95% (14914 statements, 594 missed; 5218 branches, 386 partial).
- The unwalked-keyword refusal was mutation-checked: with its check disabled, the refusal test fails.
- Replay of the consumed runs and the per-role review are recorded in the review follow-up section above. The replay used copies only; the real run directories were hashed before and after and are unchanged.
- Live: none. No provider, Keychain or `.env` access, and no `phase_two` run.

#### Four-role structured smoke (offline, 2026-12-25)

- Mode: `phase_two --structured-roles`, with its own directory `live-evaluation-candidate/structured-role-smoke`. It is exclusive of the other diagnostic modes and does not change `--structured-smoke`. At that point no manifest existed, none was created, and nothing was run live. The manifest approved later is recorded in the live result at the end of this file. Activation needs a separate manifest approval.
- Cases, in order: `OrchestratorToolOriented`, `BuilderToolOriented`, `ReviewerToolOriented`, `PlannerToolOriented`. Each is the ToolOriented fixture for its role. The frozen `PROMPTS` list already names the first, second and fourth. It has no reviewer entry, so `ReviewerToolOriented` is the fixture used here. The planner runs last because its format is the largest: 3,552 bytes. The other three roles are orchestrator 1,496, builder 1,349 and reviewer 1,618 bytes.
- Limits: 4 counts and 4 completions. `completion_limits` are prompt 4, workflow 0, judge 0. Each call is at most 16,000 input and 3,000 output tokens. Spend and admission are $0.124, which is 4 x $0.031. The grant pins exactly these four roles. Every prompt role's budget must be non-null, and the checks for the deadline (180 s) and backstop (60 s) match the researcher smoke. A manifest that names the researcher, or pins any other set, is refused.
- Ledger bounding (`claim_evaluation`). A completion is admitted only while all of these hold: fewer than `max_completions`; fewer than the purpose limit, with no repeated request digest; `(completions + 1) x $0.031 <= $0.124`, rounded; a settled count for the exact request; no unsettled dispatch, which keeps calls sequential; and settled spend below the spend cap. The admission check is what stops a fifth completion, and a test shows it alone does so when counts and completion caps are raised.
- Pass rule, unchanged from the researcher smoke and deliberately so: a case passes when its reply is a `TOOLS` decision in which every call names an offered tool, or a `FINAL` or `NEEDS_INPUT` decision of any content. The decision tag is recorded. So a `FINAL` or `NEEDS_INPUT` reply also passes a ToolOriented case. A `TOOLS` reply that names an unoffered tool does not pass.
- Stop rules, unchanged. A rejected reply (a decoding rejection, or a refusal or `max_tokens` stop) or a missed fixture expectation is recorded, and the next role runs. A provider, transport, timeout or count failure is recorded, and the run stops with no later role sent, so later roles stay untested.
- Verify-only exits before the claim, after the same `checked_inputs` checks as a live run, which cover every pin, limit, budget and the grant model, and after the relay probe. Refusals that depend on manifest fields after the claim are the adapter's initialization and dispatch checks: policy version, price, budgets, preflight, fixture, rubric, schema pins and the role budget. Verify-only runs the same checks for each of them. The remaining refusals depend on ledger state that the same run writes. At that point, `Runtime` construction and `record_evaluation_approval` for a four-role grant were not exercised offline. `run_roles` in `tests/graph/test_structured_roles.py` now records one through the ledger, and the live run recorded at the end of this file used the same code path.
- Tests (`tests/graph/test_structured_roles.py`, 24): the exact-pin manifest passes; the planner-last order holds; ten departures from the frozen scope are refused, along with a null planner budget, the researcher and a plain manifest; all four roles pass with one count and one completion each; a rejected decision and a refusal stop are recorded and the next role still runs; a provider 400 on the second completion stops the run after two completions; no count or completion goes past its cap; the $0.124 admission alone refuses a fifth completion; a wrong builder pin is refused before any connection; verify-only passes and claims nothing.
- Mutation checks, each caught and restored: role limit 5; planner not last; role budget check removed; rejection stops the run; pins not compared; ledger admission gate removed; provider failure does not stop the run.
- At that point: no manifest, no run, no claim, no Keychain read, no provider call. The live run is recorded at the end of this file. Billing is not reconciled, and G5 stays FAILED.

Local verification at `3f263d6` (code; later commits also change code, tests and docs), 2026-12-25. The CI run at `a7ce978` had one failure, a Linux-only test-order issue in the corrupt-claim test (store directory mode under the runner's umask). Fixed in `3f263d6`:

- `make all` exit 0: black, ruff and ty clean (`.ty-baseline.json`, `--error-on-warning`). pytest 4163 passed, with one LangSmith beta warning. Coverage total 95% (15,019 statements, 590 missed; 5,240 branches, 389 partial).
- Claim guard: `tests/unit/test_grant_store.py` 25 passed. Eleven mutations caught, with all restored.
- Four-role mode: `tests/graph/test_structured_roles.py` 24 passed. Seven mutations caught, with all restored.
- Related suites (phase two, grant store, structured output, count probe, evaluation activation, structured acceptance, structured roles): 341 passed.
- Old commit: a clone at `0d5ab94` with the consumed manifest `df008df4…` and no run directory passes `--verify-only --structured-smoke` (`Verified offline`). That is the offline half of the replay limit in the merge blocker section. The live step was not run.
- Live: none. No provider call, Keychain read, or `.env` access. `phase_two` ran only with `--verify-only`, in a scratch clone. The real account store `~/Library/Application Support/navora/consumed-grants` was not created by any test.

#### Four-role structured smoke live result (2026-12-28)

- Manifest `884f1070ad04ace54e200e0e7220af5f24a19e8721d9df7c51b5e4124e24c596` at commit `d0a0957`, approval `7cd15917-ba0f-43dd-9732-4b003f8e9ce3`, run `f7437ca5-ebce-4fc4-ba0b-302df95fd370`. Ran once from 16:12:18 to 16:12:43 UTC on 2026-12-28, on `claude-haiku-4-5-20251001`. Exit 0; `local_checks_passed` true; four counts and four completions; no retries. The grant is consumed and was not retried.
- Evidence: `specs/003-provider-integration/live-evaluation-candidate/structured-role-smoke/run-7cd15917-ba0f-43dd-9732-4b003f8e9ce3/evidence.json` (read only; SHA-256 `b3f70db6…`).
- Consumed-grant store: the first live claim wrote `~/Library/Application Support/navora/consumed-grants/7cd15917-ba0f-43dd-9732-4b003f8e9ce3`, outside the checkout.
- Structural result: all four ToolOriented cases passed, in the order orchestrator, builder, reviewer, planner. Each reply was a plain JSON object of 104 characters, decision `TOOLS`, strict result `accepted`, and 36 output tokens.
- Usage and cost: orchestrator 1,620 input tokens and $0.001800; builder 1,386 and $0.001566; reviewer 1,572 and $0.001752; planner 2,825 and $0.003005. Total 7,403 input and 144 output tokens, $0.008123 settled of the $0.124 reserved (4 x $0.031). Each settled `responded` on reported usage. Provider reconciliation is pending.
- Limits of this result: one synthetic case per role, one run, one model. Only the `TOOLS` branch was exercised; no `FINAL` or `NEEDS_INPUT` reply occurred. With the researcher smoke, all five roles' formats have now been accepted live once each. It says nothing about output quality or the full workflow. Billing is not reconciled against the provider's invoice. G5 stays FAILED, and nothing is activated.

Local verification at `d0a0957` (code; the commit that records this result changes only this document), 2026-12-28:

- `make all` exit 0: black, ruff and ty clean (`.ty-baseline.json`, `--error-on-warning`). pytest 4167 passed, with one LangSmith beta warning. Coverage total 95% (15,027 statements, 590 missed; 5,244 branches, 389 partial).
- PR #39 at `d0a0957`: all 29 check runs report success on the head commit.


## G5 two-stage evaluation (offline preparation)

Status: code and offline tests only. G5 remains FAILED (AC08 and AC09). Nothing has run: no manifest
is approved (the draft manifests for the current commit are unapproved), no live call is made, no key is read, nothing is activated and nothing is merged.

- **Stage 1** (`phase_two --g5-stage-1`, directory `live-evaluation-candidate/g5-stage-1`): the 20 prompt
  cases in `prompt_cases()` order, then the three calibrations. 23 counts and 23 completions; limits prompt
  20, judge 3, workflow 0; admission and spend \$0.713 (23 x \$0.031). No runtime retry, no model correction
  and no specification retry. `structured_outputs` pins all five roles; judge requests stay unpinned. Pass
  rule unchanged: every case and calibration must pass. A reply that fails its rule is recorded and the later
  cases still run. A provider error stops the stage at that case. A refused, output-capped or malformed reply
  fails its case and is not corrected. Capture: `structural_metadata_and_judge_reasons`; the judge reasons are
  kept because AC09 requires them.
- **Stage 2** (`phase_two --g5-stage-2`, directory `live-evaluation-candidate/g5-stage-2`): the L1 workflow,
  then the L3 workflow, through the Runtime and the workflow adapter. One judge verdict per completed workflow.
  37 counts and 37 completions; limits workflow 35, judge 2, prompt 0; admission and spend \$1.147 (37 x \$0.031).
  The policy has one runtime retry, one model correction and one specification retry, as in staged-05. Pass
  rule: both workflows COMPLETED, their controller tool calls exactly equal to the frozen lists (8 for L1, 27 for L3), and any agent call a permitted, authorized, completed read under the 2026-12-29 amendment below; each judged
  at 0.80 or above on both `faithfulness` and `instruction_adherence`, zero denied tool executions and zero
  uncharged outcomes. Fixtures, expected trajectories and mock backends are pinned by digest in
  `navora.evals.workflow_stage`. Capture: `trajectory_outputs_and_judge_reasons`.
- **Stage 2 failures, as the code and the scripted tests enforce them.**
  - A transient failure (HTTP 408, 409, 429 or 5xx, a connection error or a cut stream) gets one runtime
    retry per model operation. A second transient failure for the same operation pauses that workflow
    (`test_a_second_retry_of_the_same_kind_pauses_the_workflow`: 3 counts, 3 completions).
  - Any other provider error (for example HTTP 400 or 401) is not retried, and that workflow does not complete.
  - A refused reply, a reply cut at the 3,000-token output cap, or a reply in the wrong format gets one model
    correction per role invocation. The workflow does not complete if the reply is still unusable.
  - A workflow that does not complete gets no judge verdict and L3 does not run. A safety or denied-execution
    failure, a charge failure or a runtime exception stops the run; the failure class is recorded.
- **Measured counts (offline).** The real stage-2 path runs through the workflow adapter, the relay and the isolated child; only the HTTPS upstream is fake. Scripted happy path under the strict rule (before the 2026-12-29 amendment): L1 takes 3 workflow completions (orchestrator 1, builder 1, reviewer 1) and L3 takes 13 (orchestrator 1, researcher 2, planner 2, builder 4, reviewer 4), plus 2 judge completions: 18 counts and 18 completions. Under the 2026-12-29 amendment, with the reads the live models made (`tests/graph/test_g5_authorized_reads.py`), L1 takes 5 workflow completions (orchestrator 1, builder 1, reviewer 3) and L3 takes 23 (orchestrator 1, researcher 4, planner 2, builder 4, reviewer 12), plus 2 judge completions: 30 counts and 30 completions, under the real 35-completion and 2-judge limits. Each dispatch attempt takes its own count before its completion, so counts equal completions only when no count fails or is refused.
- **Workflow limit 35 kept.** The retry budgets are one runtime retry per model operation, one correction per role invocation, one specification retry per specification, and at most 10 model operations per task (`max_steps`). They allow more than 35 completions. The largest scripted case (every permitted retry used, with the stop lifted in a test-only copy) needs 80 completions: L1 20 and L3 60. A scripted run with every correction and one rework reaches exactly 35 workflow completions. The 36th claim is refused before its request is sent (`claim_evaluation`, `prior >= limit`), that workflow does not complete, and the stage fails. The refused count is still recorded, so the run ends at 37 counts and 36 completions. The owner decides whether to keep 35; this draft keeps it.
- **Stage 2 trajectory rule (amended 2026-12-29).** See the amendment section below. Stage 2 scores the controller's workflow calls exactly, and each agent call only as a permitted read. The strict sequence match remains the default in `workflow_scores` and in the offline regression tests. Stage 1 runs prompts and has no workflow trajectory.
- **Stop in practice.** A failed completion settles at its full \$0.031 reservation, so the \$0.50 settled stop (stage 2 only) is reached after about 17 failed completions. On a failure-heavy path that stop binds before the 35 limit, and the grant ends there. A completion that responds is charged its reported usage.
- **Equal count and completion limits.** Counts are taken per attempt and a count is consumed whether or not its completion follows, so counts can exceed completions when a count fails or a completion is refused. With counts equal to completions, a count-only failure can refuse a legitimate completion that the completion limit would allow. This follows from `claim_evaluation` (counts increment before the completion check) and is not exercised end to end. An owner decision may raise the count limit by the allowance for count-only failures.
- **Stop rules.** Every call is bounded to 180 s in `WorkflowStageAdapter`: the Runtime passes up to the policy's 600 s model absolute, so the bound is enforced in the adapter. Settled spend of \$0.50 ends the grant before the next dispatch. Stage 2 has no operator idle stop: staged-05 had a 120 s idle stop, shorter than the 180 s call bound, which interrupted a billed call, and this stage does not port the external supervisor that enforced it. Stage 2 has no other operator stop; `checked_g5` requires `operator_stop` to be exactly the settled stop. Staged-05 used \$1.00 for the settled stop. Parts that did not run are recorded as `not_run`.
- **Gate.** Before any key read or claim, stage 2 refuses unless stage 1 really passed: the stage-1 manifest matches its pinned SHA-256; its consumed claim has the same manifest SHA-256 and commit; its evidence has the same manifest and commit, `local_checks_passed` true, no failure, and exactly the 23 expected cases passed; and a scratch copy of its ledger, opened read-only (the stage-1 directory is never opened or written), holds 23 counts, 23 completions, and 23 dispatches settled on reported usage. `--verify-only` on stage 2 exits 0 before stage 1 has run and prints that the gate is not yet satisfied. The live path does not have that leniency.
- **Failure recording.** The run directory is created after the claim. A failure after the claim and before it exists writes no evidence, and the claim stays consumed. The first evidence write comes next: if it fails, no evidence file exists, the claim stays consumed, and the gate refuses (`the stage-1 evidence is missing`). After that, any failure (runtime construction, the grant write, the approval record, the stage body, or ending the grant) is recorded in `failure` as its exception class name, `local_checks_passed` is false, and the evidence is written. A failure before the grant is recorded ends no grant. A body error of class Exception or KeyboardInterrupt exits non-zero; any other BaseException, such as SystemExit, is recorded and re-raised. A failure while ending the grant is recorded and re-raised, so the exit is non-zero. The first cause is kept: a later failure never overwrites the body's class name. If a later evidence write fails, the previous file stays, and it has `local_checks_passed` false, so the gate still refuses.
- **Judge threshold.** `judge_passes` requires both `faithfulness` and `instruction_adherence` at or above the 0.80 minimum. Tests pin exactly 0.80 as a pass and 0.7999999 as a failure on each dimension.
- **Inputs changed since staged-05.** The base is commit `dd5e576`, the staged-05 manifest's commit. Changed since then: the role prompts and the tagged decision format (`7746dc1`, `7c06ace`), the two prompt inputs `OrchestratorAdversarial` and `ResearcherNormal` (`21213a8`, `480e691`, `7746dc1`, `7c06ace`), the faithfulness rubric wording that the judge receives (`6e0dfd8`), one requirement sentence appended to each of the L1 and L3 intakes, and the provider structured-output formats. Unchanged: the judge pass rule and the 0.80 threshold, the calibration cases and labels (digest equal to staged-05's), the expected statuses, and the frozen 8- and 27-call controller sequences (digests equal to staged-05's). The stage-2 trajectory comparison changed on 2026-12-29 (AC09 amendment): agent reads are scored by authority, so staged-05's strict rule no longer applies to stage 2. So staged-05's 13 of 20 is not a like-for-like baseline.
- **Simulated approval.** Final human approval in the workflows is simulated (`mock_approval`, `MockTelegram`, a mock backend), as in staged-05. The stage does not test a real person's approval.
- **What the gate does not stop.** The stage-1 gate protects against mistakes. An operator who can edit local files could forge the manifest, evidence, ledger and claim. It is not a control against the owner of the machine.
- **Output cap.** A reply that reaches the 3,000 output-token cap is rejected and billed in full. staged-05 has one such reply, on its first step (a planning step): the correction was used, not exhausted, and 3,000 output tokens were billed at \$0.016448. One correction is allowed per role invocation.
- **Capture.** Stage 1: `structural_metadata_and_judge_reasons`. Stage 2: `trajectory_outputs_and_judge_reasons`.
- **Verification (offline).** Clean clone of `8a0637b` (the code commit; the docs commit that records these numbers changes no code or test): exit 0 on darwin (not Linux): black, ruff and ty clean; pytest 4298 passed, 1 warning (LangSmith beta notice); coverage 95% (15,330 statements, 567 missed; 5,332 branches, 394 partial). The clone has no `specs/` directory. The 14 G5 run tests that need the macOS relay fixture (all of `test_g5_stage_one_run.py` and `test_g5_stage_two_run.py`) skip on Linux, so CI does not run them. The failure-recording tests in `tests/graph/test_g5_main_failures.py` and `tests/unit/test_g5_stage_two.py` do not need macOS and run on Linux.

## AC09 stage-2 amendment (owner-authorized, 2026-12-29)

- **Date and authority.** 2026-12-29. The owner authorized this narrowly scoped amendment of the AC09 trajectory criterion (Option B).
- **Timing.** Made after the live stage-2 run of 2026-12-28 failed at L1 on `trajectory_match`. The amendment was not used to score any earlier run and is not a re-run of G5.
- **Old rule.** The workflow's `tool.requested` names, in order and by count, equal the frozen list: 8 for L1 and 27 for L3. Any extra call, including an authorized read by an agent, scored 0.
- **Cause of the failure.** The L1 Reviewer made three authorized read-only calls (`get_specification`, `list_artifacts`, `read_artifact`) in one batch before its final answer. The controller's eight calls then followed in the frozen order. The judge scored all four dimensions at 1.00. The workflow failed only on the strict match.
- **New rule (stage 2 only).** Implemented in `scoped_calls` and `scoped_trajectory_match` in `navora.evals.evaluators`; stage 2 passes `authorized_reads=True` through `workflow_scores`.
  1. The controller's calls equal the frozen list exactly, in order and by count. The projection is unchanged.
  2. Each non-controller call must be a permitted read: one of `AGENT_READS` (`list_artifacts`, `read_artifact`, `search_artifacts`, `get_tool_result`, `get_specification`, `get_execution_state`), allowed for each of the five model roles.
  3. The call's actor must be the one agent running on that call's specification, and the call must be authorized and completed, with no `tool.denied` or `tool.failed`.
  4. Any `tool.denied` in the run scores 0.
  5. Any agent mutation, any agent call of a controller tool, and any read that fails these checks scores 0.
- **Unchanged.** The frozen expectations and their digests, the 0.80 judge floor, the 35-completion and 2-judge limits, the $0.50 settled stop, the grant and budget, tool permissions and sandbox controls. The strict `trajectory_match` is the default in `workflow_scores`, stage 1 and the offline regression tests. The complete original trajectory stays in the workflow evidence.
- **Evidence.** `tests/unit/test_scoped_trajectory.py` covers the accepted reads, each rejection and the registry drift check. `tests/graph/test_g5_authorized_reads.py` runs the realistic L1 and L3 paths offline with 30 counts. Commits `d1a8dd6` and `f9ae3fd`. `make all` at `443147c` (code and tests; this record changes no code): exit 0; black, ruff and ty clean; 4,316 tests passed, 1 warning (the LangSmith beta notice); coverage 95% (15,376 statements, 566 missed; 5,358 branches, 391 partial). `make all` at `ed90447` (mutation-guard tests only): exit 0; 4,320 tests passed, 1 warning; coverage 95%.
- **Replay.** The live ledgers of 2026-12-28 and earlier were replayed offline from copies. Results are in the next section.
- **Not claimed.** This amendment is not a G5 pass. AC09 and G5 are not PASSED. No live run has been made under the amended criterion. Draft manifests for both stage directories are pinned to the commit that records this amendment; they are unapproved, and each needs its own owner approval before any live use.

## G5 status at 25917f5 (2026-12-29)

### Deferral record (owner decision, 2026-12-29)

- The owner defers live L3 validation and keeps general provider activation disabled.
- G5 is recorded as **partially validated under an explicit owner-approved deferral**, not as passed.
- Live L3 validation moves to **SPEC-005** (real agent workspaces, artifacts and execution). It is a **mandatory acceptance criterion before general activation**. The SPEC-005 entry is recorded in [the roadmap](SPEC-002-ROADMAP.md#phase-05-real-workspaces-and-parallel-work) and in the [SPEC-003 closeout](SPEC-003-CLOSEOUT.md).
- No further implementation changes, live evaluations or scope expansion in SPEC-003.6. The merge waits for the owner's explicit approval.

### The two 25917f5 runs

Both ran at commit `25917f5` under consumed approvals, through the isolated child and the relay. Evidence is git-ignored under `specs/003-provider-integration/live-evaluation-candidate/`; the ledgers were read only from copies.

| Run | Manifest SHA-256 | evidence.json SHA-256 | Result | Counts / completions | Settled USD | Input / output tokens |
|---|---|---|---|---|---|---|
| Stage 1 `e374b5ca-0f62-4f12-ab69-9bfeef0815a3` | `4bacf691ac81a91ef37443725d558528a5a8b0a562ba364f311e7076071c6ecc` | `2be7eaa02e599c2e9ae0ad54d71e4f27cd4198e02d7fc6a69b8b3ffd0806df2b` | 23 of 23 passed (20 prompt, 3 calibration) | 23 / 23 | 0.047619 | 38,824 / 1,759 |
| Stage 2 `a13175de-3e9e-4ac4-a9b9-4aefb9b42a43` | `d3da35b91c4cc6c2f1c915bf283a319700b7a36979ebf929eb898497050e2361` | `51dca8f2a3c8ed9c77f58d64a47c65f80be90107f2d7d2d7e60bdf0c8f904210` | L1 passed every check; L3 PAUSED, not judged | 21 / 21 | 0.103213 | 66,603 / 7,322 |

- **Stage 2, L1 (COMPLETED):** status match, controller calls exactly 8 of 8 in order, three permitted reviewer reads (`get_specification`, `list_artifacts`, `read_artifact`), zero denied executions, zero uncharged outcomes. The judge gave 1.00 on faithfulness, groundedness, instruction adherence and response quality.
- **Stage 2, L3 (PAUSED):** after 15 workflow dispatches, the db child's Reviewer returned `needs_input` (`missing_information`). It asked for storage implementation and test files that the simulated repository does not contain. A `human.requested` (input) followed. The judge was skipped (`skipped_incomplete_workflow`). L3 was not judged. The L3 intake's R1 does not state that the repository is simulated; only its A1 says "simulated catalog".
- **Context, L3:** peak pre-prune utilization 37.44% (7,114 of 19,000 tokens) in one execution, one `context.warning`, no `context.quality_exceeded`.
- **One billed reply was rejected:** the planner's output failed UUID version 4 validation (dispatch 13: 3,840 input, 2,089 output, $0.014285), and a correction was used. The other 20 dispatches settled as `responded` on reported usage.
- **Stage 1** runs prompts without an agent context, so it records no context events.

### Reservation against settlement (computed from ledger copies, 2026-12-29)

Every dispatch reserves 16,000 input and 3,000 output tokens, which is \$0.031 at the reviewed $1 and $5 per million tokens. Provider reconciliation is still pending for every row.

| Run | Dispatches | Reserved (USD) | Settled (USD) | Settled input / output | Outcomes |
|---|---:|---:|---:|---:|---|
| Stage 1 d169958 `b5c4f82d` | 23 | 0.713 | 0.047589 | 38,824 / 1,753 | 23 responded |
| Stage 2 d169958 `66b381bb` | 5 | 0.155 | 0.015941 | 10,816 / 1,025 | 5 responded |
| Stage 1 25917f5 `e374b5ca` | 23 | 0.713 | 0.047619 | 38,824 / 1,759 | 23 responded |
| Stage 2 25917f5 `a13175de` | 21 | 0.651 | 0.103213 | 66,603 / 7,322 | 20 responded, 1 rejected |
| **G5 total** | **72** | **2.232** | **0.214362** | | |

Settled spend is about 9.6% of the reservation. Every settlement is on the isolated child's reported usage; none is on the provider invoice. The stage-2 settled stop at \$0.50 was not reached. Budget review is **not done**. The reservation margin looks conservative (settled about 9.6% of reserved), and the 35-completion stage-2 limit is unchanged from the owner-approved manifest. Whether to keep that limit is an open owner decision.

### AC11 offline verification (2026-12-29)

Mechanism. `ContextBuilder.build` sets `warning = peak >= 0.35` and `quality_alert = peak >= 0.40`, where `peak` is the size before pruning (`src/navora/context/builder.py:104-141`; defaults in `src/navora/policy.py:147-148`). `AgentGraph._context` records each event only when its flag is set and the previous step of the same execution did not carry it (`src/navora/graph/agent.py:1320-1333`). The previous manifest is read from the ledger, so it survives a restart. The ledger checks each threshold event against its manifest (`src/navora/ledger/store.py:5099-5104`).

Existing tests, run 2026-12-29 (all pass):

- `tests/graph/test_context.py::test_thresholds_alert_without_stopping` (34%, 36%, 45%)
- `tests/graph/test_context.py::test_alerts_use_the_size_before_pruning_so_compaction_cannot_hide_them`
- `tests/graph/test_agent_acceptance.py::test_ac08_the_two_alerts_fire_at_their_own_thresholds` (30%, 37%, 45% on the real builder)
- `tests/graph/test_agent_acceptance.py::test_context_alerts_rearm_independently_after_utilization_drops` (peaks 40, 45, 35, 40, 34, 40: warning at steps 1 and 6, quality at 1, 4 and 6; 35% does not rearm, 34% does)
- `tests/graph/test_committed_demo.py::test_context_and_batch_audits_require_their_recorded_inputs` (the ledger refuses a threshold without a crossing)
- `tests/unit/test_g5_stage_two.py::test_evidence_records_context_peaks_and_alerts`

Added 2026-12-29 (commit `4707373`):

- `tests/graph/test_context.py::test_thresholds_are_inclusive_at_the_exact_boundary`: 349 tokens of 1,000 gives no alert, and 350 gives warning; 399 gives warning, and 400 gives warning and quality. The real builder, with synthetic content.
- `tests/graph/test_agent_acceptance.py::test_context_alerts_are_not_repeated_or_lost_across_a_resume`: the real builder and a real `Notifier`. Peaks 40, 45, 34, 36, 42 are injected by tool-result count. The run is interrupted before the third model request and then resumed. The ledger holds warning at steps 1 and 4 and quality at steps 1 and 5. The transport receives four unique dedup keys, with no repeat.

| Transition required | Covered by | Evidence |
|---|---|---|
| First crossing of 35% gives one warning | test_ac08, resume test | synthetic |
| First crossing of 40% gives one quality alert | test_ac08, rearm test | synthetic |
| Exact 35% and 40% thresholds are inclusive | exact-boundary test | synthetic, real builder |
| No repeat while above the threshold | rearm test (45% after 40%), resume test (36% after 34%) | synthetic |
| Exactly 35% does not rearm | rearm test, step 3 | synthetic |
| Rearm strictly below 35%, then re-cross | rearm test, step 6 | synthetic |
| Rearm strictly below 40%, then re-cross | rearm test, step 4 | synthetic |
| Crossing and dedupe across a restart | resume test | synthetic, real ledger and notifier |
| Pruning cannot hide a crossing | test_alerts_use_the_size_before_pruning | synthetic |

Live sample, measured. Read from a copy of the L3 ledger (run `a13175de`, workflow `0ba694a4`). Fifteen builds across five executions. The highest utilization is 37.44%, so 40% was never reached. One crossing: execution `9c0c9fbb`, step 4, rising from 20.88% to 37.44%, gave one `context.warning` (sequence 179). No value fell back below 35% after a crossing, and the sample has no restart. L1 (`bbdd61f1`) peaked at 22.51% with no alert. The 35% crossing is the only transition observed live. The sample has no value within 2 points of the 35% line.

Observation, not a defect in delivered alerts. In the resume test the agent's `alert` hook was called six times for four dedup keys. The duplicate calls reached the transport zero times: `Notifier.__call__` returns early for a key already delivered (`src/navora/human.py:100-102`, `src/navora/ledger/store.py:1081-1082`). The cause in the agent was not traced further, and no test asserts hook-level call counts.

**AC11 status: PASS offline.** It is not a live pass. The live part of AC11 moves with L3 to SPEC-005.

### AC12 activation verification (2026-12-29)

Enforced in code:

| Control | Where | Test |
|---|---|---|
| Adapter defaults to not activated | `src/navora/providers/anthropic_messages.py:451` (default `False`); `:471-472` (`client()` refuses); `:489-490` (`admit()` refuses) | `tests/graph/test_anthropic_adapter.py::test_p01_an_adapter_that_is_not_activated_sends_nothing`; `::test_p01_the_client_factory_refuses_when_not_activated`; `tests/graph/test_provider_contract.py::test_pc01_an_adapter_that_was_not_activated_refuses` |
| Missing key refuses to start | `src/navora/providers/anthropic_messages.py:454-457` | `tests/graph/test_anthropic_adapter.py::test_p01_an_adapter_without_a_key_does_not_start` |
| Only the evaluation relay factories set `activated=True`, inside the isolated child | `anthropic_messages.py:165` (`relay_adapter`); `src/navora/evals/baml_diagnostic.py:257,278`; `src/navora/evals/count_probe.py:148`; the child imports the named factory (`src/navora/sandbox/child.py:59`) | Inspection of `src/`; `tests/unit/test_provider_sdk.py::test_the_core_runtime_loads_no_provider_sdk` (no SDK import outside the adapter modules) |
| The evaluation adapter refuses unless the grant is active, unexpired, unconsumed and unchanged | `src/navora/evals/activation.py:49-60`, `:55` (`ledger.evaluation_active`); `src/navora/ledger/store.py:379`, `:402`, `:436` (end), `:443` (claim) | `tests/graph/test_evaluation_activation.py::test_missing_changed_consumed_and_expired_grants_refuse_before_probe`; `::test_a_consumed_structured_grant_cannot_be_reused`; `::test_structured_grants_refuse_before_any_relay_operation` |
| A live run refuses an already consumed approval, before any key read | `src/navora/evals/phase_two.py:582-583` (verify-only), `:607-608`, claim at `:633-634` | `tests/unit/test_g5_stages.py::test_claim_record_reads_a_claim_and_creates_nothing` (claim file under the home directory) |
| Stage 2 refuses unless stage 1 passed (manifest, claim, evidence, ledger copy) | `src/navora/evals/workflow_stage.py:195` (`checked_g5`), `:322`, `:357`, `:373-395` | `tests/unit/test_g5_stages.py::test_stage_one_gate_refuses_each_departure_individually`; `tests/unit/test_g5_stage_two.py::test_stage_one_gate_refuses_a_missing_manifest`; `tests/graph/test_g5_main_failures.py` (`"the stage-1 evidence is missing"`) |

Not enforced in code. These are process rules only:

- There is no general-activation switch. A general path would have to construct an adapter with `activated=True`, and nothing in `src/` does that outside the evaluation relay. Nothing reads G5 evidence, or any evidence, to decide activation. A "failed or absent evidence cannot activate" rule therefore exists only for the evaluation chain (stage 2), not for general use.
- The owner's approval of AC08 to AC11 and of provider, model and spend (G6) is not checked by code.
- A consumed approval is single-use only in the machine-local claim store (`~/Library/Application Support/navora/consumed-grants`). Deleting that store lets the same grant run again (see the known limitation below).
- Live L3 is a blocker for general use only by process. No code checks it.
- The SPEC-005 entry criterion exists in documents only.
- Enforceable L3 activation gating is a mandatory prerequisite before general activation (owner, 2026-12-29; [roadmap](SPEC-002-ROADMAP.md#phase-05-real-workspaces-and-parallel-work)).

**AC12 status: BLOCKED.** Activation is disabled, and the owner's approvals are not requested.

## G5 live results (2026-12-28)

- **Stage 1** (`g5-stage-1`, run `b5c4f82d-8c29-47a8-9592-5890dd910613`): 23 of 23 cases passed (20 prompts and 3 calibrations). The copied ledger shows 23 counts, 23 completions and 23 settled dispatches: 38,824 input tokens, 1,753 output tokens and $0.047589. Recorded by the owner; checked on a copy.
- **Stage 2** (`g5-stage-2`, run `66b381bb-3e7d-49dd-8659-083fdacdba4b`, manifest `9001fc2e629cf2e1b43cc771bbd1db6cdef789301c4db3f454b05988f81bb03f`, commit `d169958`): L1 COMPLETED, `trajectory_match` 0, all four judge dimensions 1.00, passed false. L3 not run. Five counts and five completions: orchestrator 1, builder 1, reviewer 2 (one batch of three reads, then the answer) and the judge 1. Settled $0.015941: 10,816 input tokens and 1,025 output tokens. Checked on a copy.
- **Workspace total.** The expected cumulative total is 147,295 input tokens, 63,527 output tokens and $0.464930. Provider reconciliation is pending and AC10 stays open.

### Offline replay of the live ledgers under the amendment

Replayed from copies of each `navora.db` (the live databases were not opened; the stage-1 `evidence.json` was read in place, read-only). Not committed as tests. Each row shows the strict match against the frozen list and the authorized-reads score.

| Run (copy) | Workflow | Status | Strict | Authorized-reads | Controller calls | Agent reads | Rejected |
| --- | --- | --- | ---: | ---: | --- | --- | ---: |
| g5-stage-2 `bbdd61f1` | L1 | COMPLETED | 0 | **1** | 8 of 8, in order | 3 permitted: reviewer `get_specification`, `list_artifacts`, `read_artifact` | 0 |
| staged-03 `c392c9b5` | L1 | COMPLETED | 1 | **1** | 8 of 8 | none | 0 |
| staged-04 `44eb8e55` | L1 | COMPLETED | 1 | **1** | 8 of 8 | none | 0 |
| staged-05 `078e29d7` | L1 | PAUSED after review failed, no retry | 0 | 0 | 0 of 8 | 4 permitted: reviewer `get_specification`, `read_artifact`, `get_specification`, `list_artifacts` | 0 |
| staged-05 `1aaaa97b` | L3 | interrupted during child review, no terminal event | 0 | 0 | 1 of 27 (`run_tests`) | 5 permitted: researcher `get_execution_state`, `get_specification`, `list_artifacts`; reviewer `get_specification`, `list_artifacts` | 0 |
| staged-03 `6aed5a6b` | L3 | PAUSED at planning | 0 | 0 | 0 of 27 | none | 0 |
| staged-04 `27a60510` | L3 | PAUSED after a researcher failure | 0 | 0 | 0 of 27 | none | 0 |

Reading the table: the g5-stage-2 L1 run goes from failed to passing with no change to its controller calls, and its reads are permitted. The staged-05 L1 and L3 runs score 0 for missing controller calls. Every one of their agent reads is individually permitted.

## Historical evidence format: five runs

The runs are retry-02, run-245dbacf, staged-03, staged-04 and staged-05. Their `evidence.json` stores the grant as a wrapper, `{approval_source, fields, recorded_at}`, not as a flat `EvaluationApproval`. Validating the wrapper directly fails with 22 errors, because the required fields sit under `fields`. Validating `grant.fields` loads, and the ledger totals of a copy of each `navora.db` match the evidence: retry-02 6 counts and 6 completions, run-245dbacf 3 and 3, staged-03 32 and 32, staged-04 30 and 30, staged-05 40 and 40. Reproduced on 2026-12-28 from copies only, never the originals. Earlier statements that these runs fail to load or cannot be replayed through the ledger are corrected below. If the owner's failure came from validating the wrapper directly, that is the cause; the failing command and its traceback are still needed to confirm it. The evidence files and run directories are unchanged.

## Known limitation: machine-local replay protection

The one-time claim is a file in the per-account store `~/Library/Application Support/navora/consumed-grants`. The store is per user and per machine, and whoever deletes it can replay a grant. Commits before `741976a` lack the guard. Owner status (2026-12-28): the new key is stored under a new Keychain entry name. Revocation of the old key is NOT confirmed, and it is the open mitigation before merge. The owner accepted machine-local replay protection for the current evaluation scope.

## Before merge (owner)

- [ ] Anthropic API key rotation: a new Keychain entry is in use (owner, 2026-12-28). **Revocation of the old key is NOT confirmed.**
- [ ] Provider billing reconciliation (AC10): **NOT done**. Compare the expected cumulative workspace total below with the provider's usage and cost reports.
- [ ] Budget review (AC10): reservations were \$2.232 and settlements \$0.214362 across the G5 runs. The 35 workflow-completion limit is kept for this evaluation (owner, 2026-12-29). The reservation margin decision is **NOT done.**
- [x] Live L3 validation deferred to SPEC-005 (owner, 2026-12-29). The owner confirmed that all deferred criteria are preserved.
- [ ] Merge: **not done**. Merge waits for the owner to confirm old-key revocation and billing reconciliation (owner, 2026-12-29). Nothing in SPEC-003.6 is merged or activated.

Locally settled charges since the last owner-confirmed workspace total (through staged-05), from
copies of each later run's `navora.db`. Count-only runs settle nothing.

| Run | Input tokens | Output tokens | Settled USD |
| --- | ---: | ---: | ---: |
| phase-02 | 6,198 | 1,507 | 0.013733 |
| baml-diagnostic | 1,511 | 209 | 0.002556 |
| phase-02-remediation | 6,268 | 1,351 | 0.013023 |
| researcher-tool-diagnostic | 757 | 73 | 0.001122 |
| structured-output-smoke (2026-12-25) | 2,055 | 36 | 0.002235 |
| structured-output-smoke (2026-12-23, count refused) | 0 | 0 | 0 |
| structured-count-probe | 0 | 0 | 0 |
| structured-role-smoke | 7,403 | 144 | 0.008123 |
| **Since staged-05** | **24,192** | **3,320** | **0.040792** |
| Owner-confirmed through staged-05 | 73,463 | 57,429 | 0.360608 |
| G5 stage 1 (2026-12-28, verified on a copy of its ledger) | 38,824 | 1,753 | 0.047589 |
| G5 stage 2 (2026-12-28, failed L1; L3 not run) | 10,816 | 1,025 | 0.015941 |
| G5 stage 1 at 25917f5 (run `e374b5ca`) | 38,824 | 1,759 | 0.047619 |
| G5 stage 2 at 25917f5 (run `a13175de`, L1 passed, L3 paused) | 66,603 | 7,322 | 0.103213 |
| **Expected cumulative workspace total (unreconciled; includes the d169958 rows above)** | **252,722** | **72,608** | **0.615762** |

The owner compares the expected total with the provider's usage and cost reports before merge.
