# Recovering a ledger written before SPEC-002.2

Applies to any `navora.db` written by commit `9be70cb` or earlier. Tested by
`tests/graph/test_legacy_recovery.py` against a database written by that commit.

## Persisted recovery time in SPEC-003.R

The SQLite database stores one UTC anchor and its boot-scoped elapsed-clock
reading. Processes on the same macOS or Linux host use that anchor for expiry
and recovery, including after a process restart or host suspend. Wall-clock
adjustments after initialization leave elapsed authorization time unchanged.
The first open of an existing ledger allows for its previous clock's maximum
one-second lead and rejects a wall reading further behind recorded history.
This catches a rollback past a recorded event. A ledger with no previous boot
anchor cannot tell whether a reboot preceded that first open. Its existing
approvals keep their original expiry. The anchor leaves the event log and its
hashes intact.

After a host reboot, the first opener atomically records a new anchor and an
authorization cutoff. The new clock starts at the wall reading or just past
recorded history, whichever is later. Earlier approval requests and unused
retry grant capacity expire at admission. New requests can be issued and
answered. Run writes resume with the new clock. Replaying earlier history
still produces the same state, including consumed decisions, retry charges
and model reservations. A lost model dispatch keeps its existing charge.

If the epoch cannot be verified or its anchor is corrupt, writes fail with
`PersistenceFailure`. When the host clock is behind recorded history, recovery
cannot reconstruct elapsed downtime. The cutoff invalidates the prior timed
authorizations even in that case.

## Symptoms

Opening an old run raises one of:

- `IntegrityFailure: Stored projection does not match this schema; rebuild it from the log`
- `ReconciliationBlocked: Projection is ahead of or conflicts with the event log`

`Runtime.recover()` reports each such run as `BLOCKED` and carries on with the rest.
Nothing is executed or written for a reported run.

`Runtime.recover()` runs up to four recoveries at once. If all four workers
are stuck, queued runs wait until a worker becomes available.

The second message also appears for real damage. The procedure below tells the two
apart: it verifies each log and does not write the state of one that fails.

## Procedure

1. Stop every process that uses the database.
2. Back it up. This form includes data still in the write-ahead log:

   ```sh
   sqlite3 navora.db ".backup navora.db.pre-002.2"
   ```

3. Rebuild the derived state, from the directory that holds the database:

   ```sh
   uv run python -c "from navora.graph.recovery import rebuild_projections; from navora.ledger.store import Ledger; print(rebuild_projections(Ledger('navora.db')))"
   ```

4. Start the host process and call `Runtime.recover()` as usual.

Step 3 checks the hash chain, committed evidence and the old projection against
the verified prefix it claims. It records database schema version 1 and
projection schema version 1, including the verified cursor and hashes, in one
SQLite transaction. Events, evidence and LangGraph checkpoints retain their
existing bytes. Running migration again preserves verified state. If a storage
write fails, the version and all projection changes roll back.

## Projection rebuild checks

Replay reads event rows and attached evidence from one SQLite snapshot. It
checks the row's run, sequence and event ID against the event envelope before
applying the event. Rebuild verifies the same history under the transaction that
writes the replacement projection. If the stored projection cursor is ahead of
the verified log, rebuild leaves it in place and reports a failure. Restore a
trusted backup when events are missing.

Recovery can rebuild a missing projection or a stale projection that matches a
verified prefix. A divergent projection or unknown unversioned shape requires
operator review. The migration understands the archived SPEC-002.1 format and
the later unversioned projection format.
Unreadable event, evidence, or projection records block the affected run.
Recovery and migration continue for unrelated runs. A database write failure
rolls back the migration transaction.
Recovery logs a warning for an unreadable run identifier and leaves its rows
untouched because they cannot be assigned a per-run outcome.

## If step 3 fails

The other runs are still rebuilt; the error lists each run that was not.

| Error | Meaning | Action |
|---|---|---|
| `Event log integrity check failed` | An event was altered | Restore from a trusted backup |
| `Referenced evidence is missing` or does not match | Evidence lost or altered | Restore from a trusted backup |
| `Stored state is ahead of the log` | Events are missing | Restore from a trusted backup |
| `RunLocked` | A process still owns a run | Stop it, then repeat step 3 |

Do not delete or edit rows to get past these.

## How old events replay

Each ledger event records the rule version it was accepted under. Old events are
version 1 and replay with the rules of the code that wrote them. New events are
version 2. A version 1 event can never follow a version 2 event in a run.

The first new event in a carried-over run (normally `reconciliation.completed`)
applies one correction: a child still marked ready on a dependency that has since
changed is marked as needing revalidation.

## What does not carry over

Nothing is backfilled. In a recovered run:

- the intake stays in its old free-text form (`LegacyIntake`);
- reservations have no identity, trigger, authorization or creation time;
- integration checkpoints have no parent attempt or predecessor;
- diagnostic results have no round count or parent attempt;
- readiness with no commit or evidence is not granted.

Such records do not satisfy the SPEC-002.2 gates. A run that was already past
integration is not revalidated: its candidate had been re-integrated and tested.

## Rolling back

The old code cannot read version 2 events. After a new event has been written, going
back means restoring the step 2 backup, which loses what happened since.

# Backup, upgrade and restore

Applies to every upgrade, including to SPEC-002.4. The database holds the event log, the
evidence and the LangGraph checkpoints. These commands were run against a test database.

## Back up

1. Stop every process that uses the database.
2. Write one self-contained copy. It includes data still in the write-ahead log:

   ```sh
   sqlite3 navora.db "VACUUM INTO 'navora.db.pre-002.4'"
   ```

3. Verify the copy. Work on a second copy, so the backup is never opened by the code:

   ```sh
   sqlite3 navora.db.pre-002.4 "PRAGMA integrity_check"     # prints: ok
   cp navora.db.pre-002.4 verify.db
   uv run python -c "from navora.ledger.store import Ledger; l = Ledger('verify.db'); [l.replay(r) for r in l.run_ids()]; print(len(l.run_ids()), 'runs verified')"
   rm verify.db*
   ```

4. Keep, with the backup, the `config/` directory and the commit it was running
   (`git rev-parse HEAD`).

## Upgrade to SPEC-002.4

No rebuild or migration is needed. Start the host process from the new code and call
`Runtime.recover()`. Then check every returned outcome: `BLOCKED` carries the reason in
`error`; `PAUSED` is explained below.

## Restore

**A restored ledger has forgotten everything after the backup, so resuming it can repeat
those effects.** Phase 02 effects are mocks. With real effects, do not resume before each
one listed in step 3 has been checked in the target system.

1. Stop every process that uses the database.
2. Move all three files aside together. A leftover `-wal` file beside a restored database
   corrupts it:

   ```sh
   mkdir aside && mv navora.db aside/ && for f in navora.db-wal navora.db-shm; do [ -e $f ] && mv $f aside/; done
   ```

3. List the effects the backup does not know about:

   ```sh
   sqlite3 aside/navora.db "ATTACH 'navora.db.pre-002.4' AS saved; SELECT json_extract(event,'$.run_id'), json_extract(event,'$.operation_id'), json_extract(event,'$.timestamp') FROM main.event_log WHERE json_extract(event,'$.type')='tool.started' AND event_id NOT IN (SELECT event_id FROM saved.event_log)"
   ```

4. `cp navora.db.pre-002.4 navora.db`, check out the commit recorded with the backup, and
   start. Rolling back from 02.4 always means restoring: older code cannot read a database
   that 02.4 has written to.

# Held and paused runs (SPEC-002.4)

Do not edit the database.

## Held

A revocation, an unreadable revocation file, or a repository or workspace that differs
from the one recorded **holds** the run: `start`, `resume`, `reply` and `recover` return
`BLOCKED` with the reason in `error`, a `run.held` notification is sent, and the stored
status is unchanged. Remove the cause and call `Runtime.resume(run_id)`; the held step
runs again. If a revocation stopped an approved merge or deployment, a new approval is
requested first.

## Paused

`Runtime.resume(run_id)` verifies unsettled effects again and never repeats one. A run
paused only because an effect was unverified continues once it is verified. A graph that
has already halted does not restart.

| Cause | What to do |
|---|---|
| `unresolved_effect`, run not halted | Make the target system answer, then `resume` |
| `unresolved_effect`, run halted | Check the target by hand, then start a new run (O-28) |
| `legacy_operation` (below) | Check the target by hand, then start a new run |
| Deployment of a merged change refused | A human decides; nothing resumes it (O-28) |

There is no command that marks a paused operation resolved (O-28).

## Operations recorded before SPEC-002.4

These do not record which repository and workspace they were allowed to touch.

| Recorded state | What happens |
|---|---|
| Completed, failed or denied | Preserved and replayed as before |
| Interrupted read | Read again |
| Interrupted mutation, or one not yet dispatched | Paused as `legacy_operation`; never re-executed or reconciled |

# Configuration, test policy and integration attempts (SPEC-002.6)

- A run with no `config.pinned` event can be read (`state`, `replay`, `rebuild`,
  event listing) but never executed. `Runtime.resume`, `reply` and `recover` return
  `BLOCKED` with error `configuration_unpinned` and record nothing; `reconcile` and
  the Master, Spec and Diagnostic graph entries raise `UnpinnedConfiguration`.
- `factory.tests` names the tests each suite must report. Configurations pinned
  before it existed keep their digest (the field is left out of the dump) and run as
  before, but cannot produce `TestEvidence`. `load_policy` requires it.
- `run_tests` 1.1.0 records the attempt and the required tests in its request, and
  the runner's per-test outcomes, operation and commit in its report. Runs pinned to
  1.0.0 keep that contract.
- `integration.attempt_started` / `integration.attempt_finished` record a parent's
  integration attempts, separate from its rework attempts. Older ledgers have none
  and replay unchanged. `integration.invalidated` now also records `reason` and
  `affected_spec_ids`; events with only `keep` replay as before.

## Master Graph round 2 (SPEC-002.6 MG2)

- `_integrate` opens an integration attempt on the pinned base (the latest parent
  rework commit, else `main`). Checkpoints record `attempt_id` and `predecessor_ref`
  (the integrated commit of the checkpoint they extend). A failed integration finishes
  its attempt `FAILED`; the next gets `sequence + 1`. A checkpoint with no attempt, a
  different base or other child versions is dropped by `integration.invalidated`
  before anything re-runs. Operation keys carry the attempt sequence, so a replay of
  a failed step reports the recorded failure instead of opening a new attempt.
- A failed candidate is recorded in `integration.failed` (candidate, attempt, base,
  child commits, evidence). The `DiagnosticRequest` is rebuilt from that event, so a
  restart diagnoses the same candidate.
- Delivery is gated by `validate_readiness` (suite `parent`) and `check_delivery`
  over `LedgerEvidenceIndex` evidence. A parent's readiness is a gate result, not a
  ledger record. A run pinned before `factory.tests` existed has no policy to verify
  against and keeps its pinned rules.
- Contract change in `contracts/lifecycle.py`: three causes. `APPROVAL_RENEWAL`
  (with an `authorization_ref`) allows MERGE/DEPLOY back to HUMAN_APPROVAL, and then
  HUMAN_APPROVAL to DEPLOY for a merged change (D10). `RUNTIME_RECOVERY` allows an L3
  parent to re-enter INTEGRATE from a later stage without a retry reservation.
  `FAIL_CLOSED` is the cause that blocks. `validate_stage` takes `renewal=`.
  For a renewal the `authorization_ref` is resolved: it must name the specification's
  latest approval decision, for the delivered commit, resolved as APPROVE.
  For a runtime recovery it is resolved too: it must be the `diagnosis_id` of the parent's
  latest diagnosis, concluded as `INFRASTRUCTURE`, with no stage move of that parent since,
  and within `factory.retries.runtime` such verdicts. Earlier ledgers hold `recovery:<n>`
  refs; replay does not recheck them. The Master cites that verdict on re-entry even when an
  older rework reservation exists. An approval that has asked again for itself authorizes
  no further renewal.

## Delivery gates and pending decisions (SPEC-002.8 VA-16/17)

`Services.move` and `run_status` enforce these through `validate_transition`, from the
ledger projection. A refusal writes nothing.

- MERGE needs a consumed APPROVE: the specification's newest approval request, for the
  delivered PR and commit, not revoked and not already used to ask again. Expiry is checked by the merge
  dispatch, which starts the renewal.
- DEPLOY needs a recorded `merged_sha`. DONE and a completing run need `delivery.deployed`.
- While a request is pending, no cause lifts a WAITING, PAUSED or BLOCKED status. A
  specification is held by its own requests, the run by any. A newer request of the same
  type for the same specification replaces an older one; an expired request that nothing
  replaced still holds.
- `run_status` now requires a `cause`. A verified-effect pause is not lifted while a
  request is pending. Replay is unchanged: earlier ledgers are not rechecked.

## Reply authentication, single-use reservations, gate writes (SPEC-002.8 VA-18/19/20)

- `HumanGate.authenticate` checks the transport token, actor and chat. `Runtime.reply` calls
  it before reconciliation and `submit` calls it before reading the request, so a reply that
  fails writes nothing. An authenticated reply that is invalid is still recorded as
  `human.rejected`. `HumanReply.token` is left out of its `repr`.
- A reservation authorizes a move only under DISPATCH, AUTHORIZED_RETRY or
  INTEGRATION_REWORK, only while it is the newest one covering the specification, and once
  per kind: one stage move back to a given stage, and one start of RETRYING.
- A finished specification does not change stage without changing status.
- The gate's own `spec.transitioned` write goes through `validate_transition`.
  `TransitionRejected` now lives in `contracts/lifecycle.py` and is re-exported by
  `graph/services.py`.

## Human gate lifecycle (SPEC-002.8 VA-01/02/03/04/07/14)

- Five request categories: APPROVAL, INPUT (clarification), INTERVENTION (spec recovery),
  RUNTIME_RECOVERY, QUARANTINE_RELEASE. `RESUME` and `RELEASE_QUARANTINE` are new actions.
  The required actions of the three old types are unchanged, so old decisions replay;
  `CANCEL` is an optional extra, offered to an approval only until the change is merged.
- `gate_status` derives PENDING, AUTHORIZED, REJECTED, EXPIRED, CANCELLED, CONSUMED or REVOKED
  from the decision, its binding, the clock and `human.invalidated`. Nothing new is stored.
- `consume` refuses an authorization that expired or was revoked; a consumed one replays
  harmlessly. An answer nobody spent in time is asked again. `HumanGate.revoke` records
  `human.invalidated` and revokes the retry grant made from it (`retry.grant_changed`).
- A retry grant needs a consumed decision, carries the decision's expiry, and pays for at
  most its `granted` retries while it is unrevoked and unexpired.
- A competing reply that loses the decision write is `DecisionRejected`. The binding
  records the responding `chat_id`. `Master._await` consumes a decision before lifting
  a wait. A recorded `REJECT` grants no authority, remains final after expiry, and
  opens an INTERVENTION request keyed by the rejection ID. Recovery can open the
  same request after interruption without dispatch or retry charges.
- A rejection of deployment leaves the merged commit in place. Cancel ends the run.
  Return to Builder and Revise record the answer and hold the merged change pending
  a policy for post-merge rework.
- Runtime execution entry points hold the per-run file lock. At consumption, the
  reducer checks expiry in the append transaction and refuses a revocation that
  committed first. Dispatch checks current authority again.

## Clarification before classification (SPEC-002.8 VA-12, O-18)

A first assessment that needs more information now asks instead of blocking. The question is
an INPUT request bound to the intake's own `spec_id` (the run's root), which the `human.requested`
reducer accepts only while no specification is classified and only for that id. The gate skips
its status write and `Master` skips the clarified move while there is no specification;
`CANCEL` cancels the run alone. Each question is keyed by its own execution id, so a repeat
question is asked again rather than answered with the previous reply.

## Notifications (SPEC-002.8 VA-05/06, N5)

- Every notification has a category (`action_required`, `warning`, `informational`), derived from
  its kind, and `notification.requested` records it with the decision it concerns.
- A pending request is announced again whenever the gate meets it, and a halt whose
  notification failed is announced when the run resumes. Each failed attempt is its own
  `notification.failed` event; a delivery stays the one event of its occurrence.
- A hold is keyed by the number of authorizations spent so far, so a replay is one incident
  and a hold after an authorized resume is another. A question asked again after an answer
  is a new request. Both leave the first occurrence's key unchanged.
- A clarified agent invocation keeps the cumulative active time from the last saved task
  timers. Each earlier sample already includes prior invocations. Waiting for the answer
  costs none.
  Limit: step and token budgets are still per invocation.

## Authorized lift of a pause (SPEC-002.8 VA-21, O-29)

`validate_transition` refuses PAUSED to RUNNING or RETRYING for a specification or a run
unless the move carries a spent human authorization. `Services.move` and `run_status` take it as
`lift=`, the id of a consumed decision whose answer releases a pause (RESUME,
RELEASE_QUARANTINE, RETURN_TO_BUILDER, REVISE_AND_REPLAN, CLARIFY) for that scope (any scope for
the run), consumed after the latest pause and not already used for a lift of that entity. PAUSED
to BLOCKED needs it too, so a pause is not left by that route. The id is recorded as `lift_ref`. A
reservation, a resolved or cancelled decision, reconciliation or elapsed time lifts nothing.

`Runtime` no longer lifts a reconciliation pause when the effect is verified. It asks a
RUNTIME_RECOVERY request, reported as the outcome's pending decision, and resumes on RESUME or
cancels the run on CANCEL. Master's own lifts after an answer cite that answer.

## Runtime recovery and quarantine release (SPEC-002.8 VA-10/11)

A PAUSED halt from a transient, budget or interrupted operation in delivery, integration or parent
tests asks RUNTIME_RECOVERY; a quarantined operation asks QUARANTINE_RELEASE, and an uncertain
one asks only while the ledger still holds it unsettled. RESUME re-enters that node. A failed
operation or agent invocation then runs under a new key (`:resume`, or a new delivery turn) and
keeps its record; a verified or redispatchable one keeps its key, so its effect is not repeated.
No specification retry is spent. A failed merge goes back to approval and a failed CI check runs
the checks again (`validate_stage(resumed=)`). Deployment failures and BLOCKED halts offer nothing.
In an agent step (assessment, planning, specification execution) only a transient failure asks:
a budget or interruption closed the attempt.

A release is denied while any worker under the operation is alive or the adapter cannot verify
its effect (`ToolEngine.release`), and the request is asked again. An idle quarantined operation may
now be settled. The release request binds the exact operation and quarantine receipt.
`control.released` consumes that authority once in the ledger transaction. Restart restores
quarantine from the ledger, while the current process tracks its worker handles. If a
process exits before an interrupt finishes, recovery records a quarantine for the exact
operation linked to its stop request. The same scoped release requires verified settlement
and clears the related attempt hold.

Limits: a diagnosis that exhausts its model retries, and a stuck model call, offer nothing and
stay paused.

## Cancellation propagation (SPEC-002.8 VA-09)

Cancelling a child revokes its unspent approvals and retry grants, releases the run's pause and
lets its independent siblings finish; dependents stay BLOCKED and the parent then halts PAUSED
without integrating. Cancelling the run revokes everything unspent. `RetryEngine` reserves
nothing for a cancelled specification. Cancelling the rework of an already COMPLETED child halts
the parent, since its recorded history stays.

## Specification revision (SPEC-002.8 VA-08)

The consumed REVISE_AND_REPLAN answer is the revision record: its instructions join that
specification's constraints, so `spec_revision` changes and earlier artifacts stop matching.
With an authorized `additional_retry_budget` it follows the grant-funded rework path (readiness
and dependents are withdrawn there), and an L2 specification is researched and planned again.
Unused delivery approvals are revoked. The work is held PAUSED when there is no budget, the
change is already merged, or an L3 root is revised (impact cannot be established).

## SPEC-002.9 delivery and Foundation compatibility

New events use the canonical wire format, including writes that follow a
verified legacy history. Legacy event and evidence rows remain readable and
retain their original bytes and hashes. Runtime intake creates the run and pins
its policy and tools together.

New Core pull request, check, merge, and deployment updates require the
corresponding scoped adapter receipts in the ledger transaction. Each update
links its evidence producers and uses the latest required receipt as the cause.
Replay keeps historical delivery records and verifies a historical adapter
receipt before using it to continue a recorded operation.

Run and specification transitions resolve lifecycle and authorization rules in
that same writer transaction. An approval wait opens with a current consumed
approval for the matching pull request and commit. The wait lift and the move
to MERGE cite the recorded consumption. If the approval expires between
eligibility and the MERGE write, the write is refused and the run halts.

Foundation checks its adopted archive digest when reading publications. A direct
read reports invalid history for that run. A destination-wide pending delivery
scan logs the affected run and continues serving verified publications from
other runs in the database.
An adopted run's verified canonical checkpoint still reserves its identities
when its archive is damaged. Independent checkpoints can continue to save.

## SPEC-002.9 graph checkpoint recovery

Runtime accepts and pins the intake before classification. An unclassified run
has a typed preclassification projection and can record a human clarification
or cancellation. Tool dispatch requires a classified specification.

The master graph waits for each synchronous Saver write. The ledger commits
the prepare first, the Saver commits the checkpoint, and the runtime reads
that checkpoint back before committing the link. Prepare and link records bind
the thread, namespace, safe state, ledger prefix and required evidence. The
Saver persists only the validated scheduler and boundary metadata. On
restart, an exact unlinked save is linked under the run lock. A missing linked
save is restored from its verified snapshot evidence. Node results stored as
pending writes are replayed through the ledger's settled receipts. Pending
interrupts retain their scheduler identifiers and the exact recorded human
request. The Saver discards task paths for these hints.

Stop execution and back up the full SQLite database before migration. Run
`rebuild_projections(ledger)` under its exclusive maintenance lock. For each
still-active legacy run with a supported pending gate, call
`runtime.adopt_legacy_checkpoint(run_id)` with the configured Runtime. Adoption
reconstructs the pending approval or integration retry gate from verified
ledger facts and saves a new linked checkpoint. The legacy Saver rows retain
their original bytes. A legacy boundary without enough evidence stays blocked
for operator review. Resume only after reconciliation verifies the checkpoint.

Runtime recovery and dispatch hold a shared maintenance lock on the resolved
database path. Recover and resume share the exclusive run lock. To roll back,
stop the processes and restore the pre-upgrade SQLite backup, including the
matching ledger and Saver state. Run reconciliation before effects resume.

### Execution timers

Agent invocations, individual model dispatches and tool operations commit
`execution.timer_started` before dispatch and append linked observations of active time,
inactivity, verified progress and the soft deadline decision. Model retries bind their timer to
the retry reservation and keep the invocation's hard limit. Resume charges elapsed UTC time
since the last observation, excluding overlapping committed quarantine and authorized human
wait intervals once. Live execution also accounts for monotonic elapsed time. An older
in-flight operation needs a native start fact to anchor its first timer. Missing or backwards
clock evidence and expired deadlines block redispatch. A heartbeat establishes neither
verified progress nor an effect's outcome.

On restart, a committed containment request blocks its scope while its termination is
unconfirmed. The run, ancestor specification and invocation scopes govern each handler.
A held prerequisite blocks dependent dispatch and parent integration. A quarantine stays
in force until the exact release is committed, including when a process exits during the
stop or release.

### Dispatch and retry recovery

An allowed retry plan records its UTC eligibility time and the original delay.
Recovery waits out the remaining delay and uses the reservation already recorded for
that attempt. Backoff counts toward the hard deadline. The portion of downtime
covered by the scheduled delay is excluded from inactivity.

Tool dispatch commits `operation.dispatch_intent` with its logical attempt, timer,
adapter version and any retry reservation or human authorization. If the intent
transaction rolls back, a reserved retry can still claim its original attempt. Once
the intent commits, recovery treats it as potentially executed. Each physical
dispatch has a different identity which the tool adapter receives.

At worker entry, model calls recheck the invocation and call timers and the
invocation's current controls. Tool calls recheck their timer and current
authority and read the claimed intent, durable controls and preceding settlement
in one SQLite snapshot. This snapshot closes before the adapter runs. An expired
negative proof at worker entry pauses the operation without invoking the handler.

If the process exits after committing `retry.decided` while the operation is
still running, recovery applies the recorded decision and verifies the previous
effect where required. A classified failure that permits a retry must pass the
reservation and backoff gate before a new attempt starts. The classification
keeps the provider's valid Retry-After floor available even if the process exits
after the retry reservation and before the plan commits. A classified terminal
model error is restored without another provider call.

`operation.settled` records the adapter's outcome and observation time against
the exact dispatch.
Recovery can finish a completed operation from its validated evidence even if the
process exited before `tool.completed`. A new dispatch makes earlier negative
settlement stale. The freshness bound runs from the observation time. A historical
negative verdict without this time, an expired observation, or uncertain clock
ordering requires a fresh adapter observation or a hold. Unknown outcomes stay
paused for reconciliation.

The specification graph verifies review and runner evidence before recording an
attempt's completion or readiness. These receipts link to the scoped result
events and commit only at the cursor that authorized the outcome. Dependent
children recheck prerequisite evidence before dispatch.

## Authorization limits (rechecked by SPEC-002.10)

Canonical validation and append are one transaction, grants and reservations are single-use, and forged
decisions, delivery updates and configuration changes are refused. What remains needs trusted in-process code
or database write access; no route from agent output, tool results, replies or checkpoints was found.

- Forward stage moves other than MERGE, DEPLOY and DONE need no authority.
- A renewal may move to DEPLOY on a resolved, unconsumed approval; the deploy dispatch still needs a consumed one.
- DISPATCH, DEPENDENCY, INTERVENTION, RECONCILIATION and FAIL_CLOSED cite no record.
- A direct `Ledger.record` can still write workflow facts such as `retry.reserved`: shape, scope, predecessor
  and budget are checked, not who wrote them.
- The hash chain has no key, so database write access can forge history.

## Clock steps, revocations and lost retry reservations (SPEC-002.10)

Before SPEC-003.R, the default clock smoothed short backward steps within one process. Another process
could see up to one second of extra authorization lifetime. The [persisted clock anchor](#persisted-recovery-time-in-spec-003r)
now governs ledger time shared by runtime processes. An explicitly injected test clock is used as given.

A revocation is read from the recorded `human.invalidated` fact, not from the expiry time, so an earlier
clock reading cannot revive it. No new write may spend a revoked decision. History replays unchanged.

A process that stops after a failed review or test and before the retry is reserved now reserves it on resume,
under the same round key, so the retry is charged once. An integration failure recorded before a rework is
not replayed after it.

## Agent invocation evidence (SPEC-002.6)

New Agent starts record the trusted invocation binding and a fingerprint of the
scoped input. Graph entry, cache reuse and graph return validate the binding
against the run's pinned configuration and the selected attempt when supplied.
The Agent graph has no persisted channel checkpoint. Its channel serializer
redacts the versioned view when a caller needs to export it.

Historical Agent events still replay. A cached or unfinished invocation with no
recorded binding produces an `invocation_unverifiable` failure on the existing
reconciliation route. Projection rebuild preserves the original evidence and
cannot recover a missing invocation binding.

## SPEC-003.2 model reservations

Two additive committed events record what a model dispatch may cost, so a ceiling holds across threads, processes
and restarts. An old history contains neither and replays unchanged; their reducers are audit-only, so the projection
gains no field and a stored projection from older code stays valid.

| Event | Key | Cause | Accepted while |
|---|---|---|---|
| `model.reserved` | `{operation_id}:{dispatch}` | `model.requested` | the invocation runs, the operation is running and has no `model.failed` |
| `model.settled` | `{operation_id}:{dispatch}` | its `model.reserved` | same; a settlement of a dispatch that was never reserved is refused |

- `Ledger.reserve_model_call` reads the totals and appends `model.reserved` in one `BEGIN IMMEDIATE` transaction.
  A refusal (`Refused`) writes nothing. The same dispatch with the same facts returns the stored reservation, even
  if a ceiling has since been crossed; different facts raise `LedgerConflict`. `settle_model_call` follows the same
  rule. The generic `Ledger.record` refuses both types.
- Totals (`Ledger.model_charges`, `projection.model_charges`) are computed from the log, not a projected tally: for
  an operation with a `model.reserved`, each dispatch counts its settlement's usage, else its reservation's worst
  case; an operation without one counts `model.responded` and `agent.correction` usage exactly as before. The
  `agent.correction` of a reserved operation is not counted again. Task totals span every execution of the task, so a
  clarified invocation continues its predecessor's totals.
- `Ledger.unsettled_dispatches` lists the reservations with no settlement: the crash window of a dispatch that may have
  reached the provider (recovery policy is milestone 3).
- Cost: each reservation or total scans the run's model and correction events (a filtered read of `event_log`), not the
  whole log. A per-run tally in the projection would be O(1) but would not cover a projection stored before it existed.

### Review hardening (SPEC-003.2)

- A lost dispatch is swept at the start of `AgentGraph.run`, before the scope, configuration, deadline or budget
  checks: `Ledger.lost_dispatches` lists the unsettled reservations of the execution, each is audited once as a
  transient failure (one runtime retry through the gate) and settled `ABANDONED` at its reservation. Only the recorded
  binding sweeps. A crash between audit and settlement resumes without a second audit.
- `settle_model_call` refuses a `RESERVED` charge below its reservation (tokens equal, cost not lower), and a
  `Settlement` of outcome `ABANDONED` must have basis `RESERVED`, so a caller cannot settle an ambiguous dispatch at zero.
- Cost ceilings and cost totals compare at nano-dollar precision (a cost that exactly fits is admitted); model
  prices are computed on the printed decimal and rounded up.
- A history written before the cutover has `model.requested` events that name no execution: their step is attributed
  to the task whose execution derives the operation id, so `task_steps` counts them.
- Limitations. An orphaned reservation whose execution has ended can no longer be settled (the ledger accepts model
  facts only for a running invocation): it stays charged, conservatively, and is listed by `unsettled_dispatches`.
  The reserve and settle API trusts its caller: limits are supplied by the caller and the ledger checks only that a
  reserved charge is not below its reservation. Totals scan the run's model facts under the write lock, so the cost
  of a reservation grows with the run's model events. `mock` is a flag the adapter declares about itself (a mock may
  report zero usage and is checked by the offline ceiling rule). A crash between settling a rejected reply and
  recording its correction counts the reply as a lost dispatch and spends a runtime retry.
