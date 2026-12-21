# ADR-0042. Erasures survive a restore

## Status

Accepted on 2026-12-19: the owner took every default proposed below and in the plan, as
*What the owner decided* records. Proposed on 2026-12-17 for wave E7, rows 9 and 11 of the
[engineering standard](../engineering-standard.md). Mendari remains in research preview. This
record changes no running service, retention setting or stored format, and authorizes
no new store, credential or spending. What is built is off until a deployment sets it up: the
journal's erasures, a custodian for a second machine, the refusal and the recovery. The hosted
bucket of decision 4 and the log's export as a detector are described here and not built; where
the code differs from this page, the plan's *The build* lists it. It is a profile of
[ADR-0040](ADR-0040-replay-upgrades-and-recovery.md) section 3: it takes that
section's independent journal for one kind of restriction, erasure, and orders its build ahead
of the keeper. Where it does less than ADR-0040 it says so below. The design, the options
compared and the tests are in `notes/plans/e7-erasure-after-restore.md`. The baseline is
`23cf6552`, engine `mendari-engine/5`, registry `mendari-registry/4`.

## Context

Every erasure (an input, a note, a retention run, a grading round's close) is chained in the same
write as the rows it changes, and chooses those rows under the chain's lock. A backup made before
it, once restored, holds the item again, and `mendari audit verify` passes, because a restored
chain is a prefix of the original and a prefix verifies. The erasure's evidence was in the part of
the chain the restore removed (`tests/test_data_lifetime_media.py`, `test_covered_restore`).

Today the one-machine site's restore keeps the incident database and asks a person to erase
again from its export; nothing checks that it was done, and the restored store serves meanwhile.
A recovery from the continuous archive, a hand restore, a hosted provider restore and a snapshot
of the host keep no such source. The log's export holds each erasure's kind and subject outside
the database, but no payload: it names the decision of an erased note, never the note.

## Decision

The points marked *proposed default* were the owner's to settle, and were accepted (see the last section); the rest
is the design.

1. **A restored store discloses nothing erased after its backup.** Mendari checks whether a store
   is behind its erasures before it serves, and keeps checking while it runs: each process
   compares the chain position it last saw with the store at most every `READY_SECONDS`, so a
   store restored in place under a running instance is caught. A store found behind is refused
   **at the request gate**, not only at readiness (*proposed default*: every request but health,
   readiness, sign-in and the System view's status). Readiness says `erasures_pending`
   or `erasures_unknown`; unlike `not_migrated` and `fenced`, these lift
   once the cause is settled.
2. **Re-application erases every target a trusted record names that is still live in the store**,
   read again inside the exclusive session that erases it. The erased things are written once
   under random ids, so this is exact and idempotent by state: a second run finds nothing live
   and chains nothing. One controller re-applies, under the restore's hold at a site; on the
   hosted deployment, the jobs function, in bounded pages, while instances stay refused.
3. **The re-application chains the existing kinds** (`input.erased`, `note.erased`,
   `input.purged`, `written.erased`, `written.round_closed`) with their existing keys and values,
   the original closed reason, and the identity `mendari:restore`, which this release refuses as
   a person's. No writer mark changes, and the change neither waits for nor rides `/6`.
4. **Three sources, in this order of trust and reach:**
   - **the incident database a restore kept** (the site's `mendari_before_<stamp>`, a hand
     restore's original, a Neon restore's old branch). From the restore's anchor, or the two
     chains' longest common prefix, every item live in the restored store and erased in the kept
     one is re-applied, read from the kept rows' state, so there is no window. The site's
     `restore` runs it as a step of its own, `erasures`, after `sessions` and before
     `checkpoint`, and its verifier (`deploy/site/restore.py` `next_step`) accepts exactly the
     re-application suffix the kept database implies. `rollback --restore` cannot: it runs the
     older release, which has no such command, on a store the newer release is fenced from. It
     stays the operator's until the predecessor release carries the command;
   - **the log's export**, as a detector and as a check that the other sources are complete:
     every erasure leaf past the restored log's size must be accounted for;
   - **the erasure lane of ADR-0040's journal**: a read outside the lock scopes and validates the
     request; an `intent` names exactly its targets as tags (an input intent: the input and the
     decision's notes created at or before the request; a retention purge: one intent a batch,
     with the batch's rows) and is made durable before the chain's lock; the commit is held to
     those targets; a `committed` entry with the event's hash and chain position follows, and the
     erase answer waits for it; an `aborted` entry follows a refusal proven in the same process.
     A seal at each restore, and the next generation carries forward every erasure a backup could
     still bring back. The journal holds tags and keyed values, never an id, a reason or text in
     clear. The store records its enrolment, and an S3 custodian must be write-once, so a deleted
     journal is refused, not read as a fresh one.
5. **Detection is cheap when nothing happened**: among the current generation's witnesses and its
   start anchor, the one with the greatest chain position is looked up; if it is in the chain,
   every earlier one is. An unresolved intent past its deadline whose target is live, a log
   behind its export, or a head that went backwards, each also finds a store behind.
6. **Every refusal that cannot lift by itself has a person's exit**: an `acknowledged` journal entry
   naming who decided (*proposed default*; a chained acknowledgement needs a mark), then erasing by
   hand with the existing commands. In that order: an erasure is recorded before it is made, so
   while the journal is refused, one by hand is too.

## Departures from ADR-0040

- **No `recovery_ops` witness row** (a table, so a mark): committed is found from the event,
  aborted is proven only in-process, and a crash between prepare and commit is read
  restrictively.
- **The generation is recorded in the store as a settings row, unfenced**: an older release
  ignores it. ADR-0040's fenced record comes with the mark that carries its recovery tables.
- **Hold, then reconcile** is kept at a site. On the hosted deployment the request gate's refusal
  stands in for the hold until ADR-0040's controller exists.
- **Erasures only**: revocations, holds, denials and spent operations stay on the operator's list.

## Consequences

- The site's own `restore` stops depending on a person for erasures as soon as its step is built,
  with no new store. `rollback --restore` does not, until the release after the one that ships the
  command is the predecessor.
- Once enrolled, an erasure depends on the journal's custodian: one more durable write before
  the lock and one after, and an erasure refused while the custodian is unreachable.
- An enrolment is for good, and the store itself holds to it: under the chain's lock, an erasure by a
  process with no journal's settings is refused where the store's row is there. The way to leave a
  custodian is another one and a person's acknowledgement.
- The store's row names the journal, by an id its first generation drew, and not its keys and
  generation alone: a lost journal's place can be taken by another with the same keys, whose
  generations count from 1 again. A store whose row is of the lost one is as a copy from before the
  enrolment. No server takes such a store into the journal by itself, whatever it holds: a person
  runs the recovery, which says that what was erased before the journal was begun is in none.
- One store has a deployment's journal at a time. Recovering a copy takes it, and the original is
  refused until it is recovered in turn.
- Engines on one store are to have clocks that agree within the 120 s an erasure has. Further apart,
  none is lost; one can be refused, or made by another engine.
- A kept database proves what was erased after a backup only where it went on from that backup and
  was not put back itself. The command and the site's restore say where it did not.
- An input erasure no longer reaches a note created between the request and the lock. The next
  retention run does: it takes the notes of an erased input whatever their age, and records them here
  first as any other.
- What retention empties with no event is in no journal: an improvement dataset holding an erased
  input, and an ended invitation's address. The next retention run on the restored store empties both
  again. Until then every reader refuses the dataset, and the address is shown to administrators.
- An item the kept database lacks with no event that says it was erased is not taken for erased:
  a restore that undoes a loss of rows is made for just that. It is kept, listed, and left to a person.
- An item an event of the kept database names is taken for erased, whether its row is still there or
  not. `written.erased` gives a round and a count, so where the rows are gone and the count is not
  the whole round's, the round is named and its texts are left to a person or the next retention run.
- A damaged kept database never keeps a restore from ending. Its audit trail is used where it can be
  read, whatever else cannot; where it cannot, the restore says that what was erased is back. The
  site's step and the command it runs read the same of it, so that neither asks for what the other
  cannot do.
- A renewal leaves out what is older than the horizon, and no erasure is lost by a horizon set too
  low: a restored store is judged and recovered by every generation since the one its row names,
  and the custodian keeps them all. One that cannot be read is said.
- A store found behind is unavailable, not merely unready, until re-applied.
- A re-closed round reports the grades the restored history holds; its report can differ from
  the one lost with the suffix, and so can whether the judge's figure is shown. A refused re-close
  refuses that round alone.
- After a re-applied retention batch, `last_purge` shows the last purge the restored history ran.
- An older release that opens a restored store ignores the journal and the enrolment row. Only a
  later mark, with ADR-0040's witness rows and the fenced generation, makes the database refuse
  it.
- A custodian on the same host as the database does not survive a snapshot of the host.
- Backups, the archive and the provider's history still hold the erased bytes at rest. This
  record bounds what a restored store serves, not what a backup holds.

## Alternatives considered

- **The log's export alone.** No new store, but not exact for notes and retention, missing the
  window before integration and export, and on the same host as the database at a site.
- **A ledger of its own** (`mendari.erasures/1`). Smaller, but a second format with weaker
  guarantees (a cut tail is not detectable without a custodian's mark) beside one already drafted
  and tested, to be migrated into it later.
- **The operator re-supplying the erasures.** Today's path. Kept as the fallback the journal's
  absence leaves, and for `rollback --restore`, not as the design.
- **Readiness alone as the refusal.** Rejected: an instance answering `503` on readiness still
  serves reads, and a site has no balancer in front of it.
- **One retention intent by cutoff.** Rejected: a purge cut between batches would erase more on a
  restored copy than it had.
- **An event that names the erasure it re-applies** (a `restores` key or a kind of its own). Clearer
  to an auditor, but a mark change after `/6`. Left to the owner.

## What the owner decided

On 2026-12-19, each as the plan's "Decisions that are the owner's" numbers it:

1. A store whose erasures are pending or cannot be established refuses every request but health,
   readiness, sign-in and the System view's status.
2. An erasure is refused while the journal's custodian cannot be reached.
3. A site's custodian is on a second machine. A folder on the database's own machine is not
   offered as protection.
4. The hosted journal goes to a write-once bucket in an account of its own. That is a direction:
   no account exists, nothing is bought, and the adapter is described and not built.
5. An intent with no resolution is applied again.
6. A note's erasure that only the log's export shows, from before enrolment, is listed for a person.
7. `restore` and `recover` apply erasures again by themselves, and so will the hosted jobs.
8. What is applied again is chained as `mendari:restore`, with no change of the writer mark.
9. Production is enrolled only after a test restore has passed, and not now.
10. A round closed after the backup is closed again as `mendari:restore`, with a new report.
11. The journal holds an erasure's reason and retention days as a keyed member, and a batch's
    count of tags may be seen by whoever reads the journal.
12. An input's erasure takes the input and the notes made at or before the request.
13. A refusal that cannot lift by itself is lifted by an `acknowledged` entry of a named person.
