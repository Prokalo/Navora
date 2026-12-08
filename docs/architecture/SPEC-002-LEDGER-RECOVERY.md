# Recovering a ledger written before SPEC-002.2

Applies to any `navora.db` written by commit `9be70cb` or earlier. Tested by
`tests/graph/test_legacy_recovery.py` against a database written by that commit.

## Symptoms

Opening an old run raises one of:

- `IntegrityFailure: Stored projection does not match this schema; rebuild it from the log`
- `ReconciliationBlocked: Projection is ahead of or conflicts with the event log`

`Runtime.recover()` reports each such run as `BLOCKED` and carries on with the rest.
Nothing is executed or written for a reported run.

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

Step 3 checks the hash chain and every committed evidence item of a run before it
writes that run's state. Only the `projections` table changes. Events, evidence and
LangGraph checkpoints are not modified. Running it again changes nothing.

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
