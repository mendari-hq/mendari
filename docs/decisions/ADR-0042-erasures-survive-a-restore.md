# ADR-0042. Erasures survive a restore

## Status

Proposed on 2026-12-17 for wave E7, rows 9 and 11 of the
[engineering standard](../engineering-standard.md). Mendari remains in research preview. This
record changes no running service, release, retention setting or stored format, and authorizes
no new store, credential or spending. It is a profile of
[ADR-0040](ADR-0040-replay-upgrades-and-recovery.md) section 3, which is Proposed: it takes that
section's independent journal for one kind of restriction, erasure, and orders its build ahead
of the keeper. The design, the options compared and the tests are in
`notes/plans/e7-erasure-after-restore.md`. The baseline is `23cf6552`, engine
`mendari-engine/5`, registry `mendari-registry/4`.

## Context

Every erasure (an input, a note, a retention run, a grading round's close) is chained in the same
write as the rows it changes. A backup made before it, once restored, holds the item again, and
`mendari audit verify` passes, because a restored chain is a prefix of the original and a prefix
verifies. The erasure's evidence was in the part of the chain the restore removed
(`tests/test_data_lifetime_media.py`, `test_retained_restore`).

Today the one-machine site's restore keeps the incident database and asks a person to erase
again from its export; nothing checks that it was done, and the restored store serves meanwhile.
A recovery from the continuous archive, a hand restore and a hosted provider restore keep no such
source. The log's export holds each erasure's kind and subject outside the database, but no
payload: it names the decision of an erased note, never the note.

## Decision

1. **A restored store does not serve what was erased after its backup.** Mendari checks, before a
   store serves, whether it is behind its erasures, and re-applies them first.
2. **Re-application erases every target a trusted record names that is live in the store.** The
   erased things are written once under their ids, so this is exact and idempotent by state: a
   second run finds nothing live and chains nothing.
3. **The re-application chains the existing kinds** (`input.erased`, `note.erased`,
   `input.purged`, `written.erased`, `written.round_closed`) with their existing keys and values,
   the original closed `reason`, and the reserved identity `mendari:restore`, which no person may
   give. Retention is re-applied with the recorded cutoff instant, not the current setting. No
   writer mark changes, and the change neither waits for nor rides `/6`.
4. **Three sources, in this order of trust and reach:**
   - the incident database a restore kept (the site's `mendari_before_<stamp>`, a hand restore's
     original, a Neon restore to a new branch's old branch), read after the restored chain's head
     once that head is shown to be one of its events. The site's restore runs it as a step of its
     own, after `configure` and before `hold`;
   - the log's export, as a detector and as a check that the other sources are complete: every
     erasure leaf past the restored log's size must be accounted for;
   - **the erasure lane of ADR-0040's journal**: an `intent` appended and made durable before the
     chain's lock, a `committed` with the event's hash after the commit, a seal at each restore,
     and the next generation carrying the facts forward. Targets are tags (the journal draft's
     section 8), never ids in clear or text. The draft gains a closed `reason`, a retention
     intent with `cutoff` and `kinds`, and the subject kinds `input`, `note` and `round`.
5. **Detection is cheap when nothing happened**: the journal's newest confirmed erasure names an
   event; if that event is in the chain, every earlier one is. A store found behind, or whose
   record cannot be established, answers readiness `503` with a database state of its own
   (`erasures_pending`, `erasures_unknown`, `erasures_incomplete`), as `not_migrated` and `fenced`
   do now.

## Consequences

- The site's own `restore` and `rollback --restore` stop depending on a person for erasures as
  soon as the first step is built, with no new store.
- Once enrolled, an erasure depends on the journal's custodian: one more durable write before
  the lock and one after, and an erasure refused while the custodian is unreachable.
- A re-closed round reports the grades the restored history holds; its report can differ from
  the one lost with the suffix.
- An older release that opens a restored store ignores the journal. Only a later mark, with
  ADR-0040's witness rows and the generation recorded in the store, makes the database refuse it.
- Backups, the archive and the provider's history still hold the erased bytes at rest. This
  record bounds what a restored store serves, not what a backup holds.

## Alternatives considered

- **The log's export alone.** No new store, but not exact for notes and retention, missing the
  window before integration and export, and on the same host as the database at a site.
- **A ledger of its own** (`mendari.erasures/1`). Smaller, but a second format with weaker
  guarantees (a cut tail is not detectable without a custodian's mark) beside one already drafted
  and tested, to be migrated into it later.
- **The operator re-supplying the erasures.** Today's path. Kept as the fallback the journal's
  absence leaves, not as the design.
- **An event that names the erasure it re-applies** (a `restores` key or a kind of its own). Clearer
  to an auditor, but a mark change after `/6`. Left to the owner.

## Open, and the owner's

Whether a store whose erasures cannot be established is refused or served held; whether an
erasure is refused while the custodian is unreachable; whether a site's custodian may be on the
same host; the hosted journal's bucket; re-applying an intent with no confirmation; automatic
re-application within `restore`, `rollback --restore`, `recover` and on the hosted deployment;
how a re-application is named; and enrolling production. Each is set out in the plan's
"Decisions that are the owner's".
