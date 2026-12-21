# E7: an erasure that survives a restore

2026-12-19 · **Accepted**, with every default proposed in *Decisions that are the owner's*, and
being built. What is built, and where the code's facts differ from this page, is in
*The build* next; the rest of the page is the design as it was accepted.

2026-12-17 · Read at `23cf6552` (origin/main). A design. The record it rests on is
[ADR-0042](../../docs/decisions/ADR-0042-erasures-survive-a-restore.md), a profile of
[ADR-0040](../../docs/decisions/ADR-0040-replay-upgrades-and-recovery.md) section 3, which is
Proposed too. Where this page departs from ADR-0040 it says so in *Departures from ADR-0040*.
Paths under `core/` and `server/` are in `src/mendari/`.

`src/mendari/upgrade.py` is not on main at this commit, and another workflow is changing it and
`deploy/site/mendari-site` on another branch now. The steps below that touch either start after
that work merges, and read both files again first.

Revised the same day after a review of the first draft (`577f1418`). Every must-fix and
should-fix of that review is answered in place; *Answers to the review* at the end maps each one
to its section.

## The build

| Step | State |
|---|---|
| 1. Re-application from a kept database, and the command | Built: `core/recovery/erasures.py`, `mendari recovery erasures`, `tests/test_erasure_restore.py` on SQLite and Postgres, each restore a real one |
| 2. The site's step | Built: `deploy/site/restore.py` (`site-restore/4`), `mendari-site`; `tests/test_site_recovery.py` offline, `tests/test_erasure_restore.py` on real rows |
| 3. Detection and refusal | Built: `server/erasures.py`, in front of sign-in and every route; readiness, the System view's check and `mendari mcp`; `tests/test_erasure_guard.py` on SQLite and Postgres, a database put back under a running server included |
| 4. The journal's erasure lane | Built before step 3, which needs the journal to say what is missing: the format and its verifier (`core/recovery/journal.py`), the custodian's interface, its folder and its service for a second machine (`core/recovery/custodian.py`, `server/custodian.py`), the lane (`core/recovery/lane.py`), `mendari recovery enrol`, `custodian` and `erasures`; `tests/test_recovery_lane.py` on SQLite and Postgres |
| 4, at a site. The custodian on a second machine, and the journal read by `restore` and `recover` | Built: `deploy/site/mendari-site` asks the journal before the restore's checkpoint, `deploy/site/restore.py` accepts what it knew, [the guide](../../docs/guides/install-at-your-site.md#a-recovery-journal-on-another-machine); `tests/test_site_recovery.py` offline, `tests/test_recovery_lane.py` on real rows and over real TLS. The guide's commands for the custodian, an enrolment and a check were run by hand with Docker on 2026-12-19; no site's restore with a journal was |
| 1 to 4, together | Searched, not proved: `tests/sim/erasure_model.py` draws histories from seeds over the real store, lane, custodian and guard, and states five invariants and what it leaves out; `tests/test_erasure_model.py` runs some in the suite, and as many as `MENDARI_ERASURE_HISTORIES` says. What it found and missed: *The model's proof* |
| 5. The hosted bucket | Described here only: no account exists and nothing may be bought (decision 4) |

Where the code differs from this page, the code's facts were followed:

- **The mark is `/6`**, released after this page was written against `/5`. The build changes no
  table, kind, key or mark.
- **An item's `erased_at` is not its event's time.** The row takes the process's clock and the event
  the database's, so `written.erased` is matched to its items by the events' counts in their
  order, never by time.
- **`--anchor` is `SEQ:HASH`**, the form the site's restore already records, not a bare hash.
- **A round whose close is refused again** is put in the state `closing` that exists, which hands no
  text to a grader, and a settings row marks it. No route had to change.

- **The site gives the backup's last event wherever it compares** (`next_step`, the step's command and
  the last check). Where the replaced database has it, no other event before it is read: the search
  for the last event both hold read pages nothing else needs, and one of them damaged brought back
  what was erased, though the events that erased it could be read. It may not be in the replaced
  database: a backup taken before an earlier restore belongs to a history that restore left. The last
  event both hold is then searched for, and that database counts as put back, because only one that
  has the backup's last event, went on from it and was not put back
  since can be said to hold all that was erased. Otherwise (`kept_is_whole` false in the JSON)
  the restore ends by saying that the rest is to be erased by hand. A database `recover` made again
  from the archive never counts as whole: the archive can lack the last moments.
- **A backup that shares no event with the replaced database still restores**, as today (a new
  machine's first restore). Nothing can be erased again from that database, and the last message says so.
- **`next_step` reads the replaced database itself**, through the same module the command uses, and not
  through the command's JSON: one read-only snapshot decides, with no shell between.
- **What the replaced database lacks with no event is kept and listed**, not a refusal
  (nothing says `erasures_incomplete`; the journal's format keeps the word). A restore that undoes an accidental loss of rows is made for
  those very rows: refused, it could end only once a person had erased them again. A restored
  database accepts no erasure of a person's until the restore ends.

- **An intent names each item, never a cutoff.** Retention reads what is past its age before the
  intent, names those rows, and the transaction erases only what was named. A note made after the
  request was recorded is left, and the next run takes it.
- **Aborted on every refusal.** An error of Mendari's own proves that nothing was committed
  (`core/db.py` raises an unknown COMMIT as the driver's), so a busy store ends the intent as
  `aborted`. Only the driver's error, or a stopped process, leaves it open.
- **An intent left open past 120 s is completed, not cancelled**: what it names that is still kept
  is erased as `mendari:restore`, because a person asked for it. The next generation is begun for
  it, with the steps of a renewal, and says that the history it begins at has the erasure. No
  later `committed` could say so: a database put back meanwhile would confirm it with an event of
  its own, and one with nothing to erase would speak for a backup that has. A server does this
  before its first
  answer. It cannot for an intent younger than that, which another process may still be making: a
  store restored in those 120 s serves the item until the thread's next turn, a few seconds
  after they pass. The site's restore stops every writer, and waits for nothing.
- **Those 120 s bind the erasure too.** The transaction looks at the time under the lock and, past
  them, erases nothing and says so. Others rely on it: they make the erasure themselves from then
  on, and a renewal takes one as old as its request. A process held up longer between its request
  and its write could otherwise erase what a backup from before then is thought not to hold.
- **One end for each operation is the custodian's rule** (`410`): two processes ending one intent
  would otherwise leave a journal no one can read. An adapter for a bucket must keep it.
- **So is nothing between a generation's two seals but the second.** An entry taken there has the
  fence the second seal is to have, and no reader takes that seal.
- **What such an intent erases is as old as the generation begun for it**, not as its request. A
  backup taken between the two holds the item.
- **A refusal the journal could not be told of is kept in the store** (a settings row,
  `recovery.refused:<operation>`, gone once the journal has the `aborted` entry, or after 120 s
  where it never had the intent), so that nothing finishes it later: a round whose close was refused
  stays open. An intent whose taking the custodian did not answer is one of them, since its
  transaction never opened. A change of generation reads these rows, and the next generation says
  `aborted`. Where the process stops between the refusal and that row, or a database from before
  it is put back, the intent is read as one that may have been made, and the round is withheld.
- **Every event the journal names is looked for, not the one with the greatest place.** *Detecting a
  restore* takes the greatest, which holds for one history. A restored database of the same
  generation can record an erasure of its own (a scheduled `mendari phi purge` beside an engine that
  refuses), and that event is then the greatest. Such an erasure is made and recorded, and the
  store stays refused until it is recovered. What was found is looked for again only where the
  store lacks the last event it had then.
- **A store whose row is of an older generation is judged by what it keeps**, never by the event the
  generation began at alone: two backups can both hold that event, and an empty database's
  generation begins at none. Every item it keeps is compared with every erasure the generation
  holds, and what is live is erased again, before its row is written.
- **A renewal writes the store's row last**, once every carried erasure is in the new generation, so
  that no erasure is recorded between them. One asked for meanwhile is refused. A server whose store
  lacks no erasure goes on with a renewal that was cut, and refuses no request for it. An erasure
  asked for before the seal, with no end, is not one it lacks: the renewal waits until it is made
  or refused, 120 s at most, and then makes it. What had its 120 s already does not wait with it.
- **Who loses the race to change a generation does not trust the winner with what is overdue.** The
  winner may have stopped before it erased. The loser answers that the store lacks nothing only
  while every erasure left there still has its time, and looks again otherwise.
- **A generation is ended only once it holds all it carries.** A renewal that found the store well
  before another's was cut would else seal what that one had begun, and lose the rest. And what the
  store says was refused is trusted only while the generation is the last: the next one says it, and
  the store's rows then go.
- **A store's row is written only in the store that was judged.** It must have the event it was judged
  at, and what it has after it must have been chained since, on the chain's own clock: another backup
  put in its place meanwhile can have that event too, with an erased item after it, and every backup
  has the place before the first event.
- **A server's own erasure does not hide an earlier one.** The event it looks for is replaced by the
  new one only in a store that still has it.
- **The time a store is judged by is read under the chain's lock, before the snapshot.** An event is
  stamped while its session holds that lock and seen only once it commits. Read in the snapshot,
  the time was later than the stamp of an event still being written, so on Postgres a store that is
  always written to passed for one put back: no generation was ever changed, and every erasure and
  every new engine was refused. The judged head's own time is no bound: the later events of
  another backup meet it too.
- **Why the journal could not be asked is said.** `token` (the custodian refuses it), `contended`
  (others were always first to change the generation) and the code of a journal the custodian itself
  refuses are no longer `unreachable`.
- **An erasure by hand waits for the acknowledgement** of a lost journal, not the reverse: it is
  recorded before it is made. During a site's restore it waits for the restore's end too, since
  `next_step` accepts no event of a person it cannot explain.
- **A restore cut between the journal's erasures and the checkpoint is resumed by asking the journal
  again**: the step is seen a second time, with a longer chain.
- **The site passes the backup's last event to the last `--check`.** A backup from before the
  enrolment lacks what was erased between the two, which no journal has. With it the command says
  `journal begun after the backup`, and the restore does not end with "erased again". Without it,
  that is said only until the store is recovered: its row then says from which event on the journal
  is its own (`since`). The events the generations began at do not say it: one begun in a copy that
  had nothing to erase began at an event later backups of the lost history have too. It decides a warning alone, so an older generation that
  cannot be read stops no command: `it cannot be told` is then said.
- **The store refuses an erasure no journal would hear of.** An engine started before the enrolment, or
  a process with no settings, cannot know of it beforehand. The read is one of those the session
  opens with, under the chain's lock, and costs no round trip. `enrol` refuses where something was
  erased since the journal's start, which a cut enrolment or an engine left running can leave. One
  erased between that check and the row is not seen: the guide stops every engine first.
- **Only an answer with the custodian's own header is one** (`X-Mendari-Custodian`). A proxy's `404`
  was read as "holds no journal", and its page as a malformed one; every healthy server then refused
  every request.
- **A backup from before the key was changed has an end**: acknowledged as `another_deployment`, its row
  is written for the journal there is now, of generation 0, as for a copy from before an enrolment.
  Without it neither `--apply` nor an acknowledgement was accepted.
- **A journal has an id of its own** (`journal` in each generation's start and in the store's row, drawn
  when it is begun). The guide replaces a lost custodian with the same keys, and the new journal's
  generations then count from 1 under the same deployment. By the number alone a backup of the lost
  journal's generation 3 was "older" for good, with no way out, and one of its generation 2 could pass
  for the new one's and was served. Such a row now counts as none: the store is recovered by every
  generation of the journal there is, and said to be from before it.
- **No server takes a store into the journal by itself** (`finish`), but one whose own enrolment was
  cut. A copy from before the journal can hold what was erased before it was begun, and only the
  command says so. It used to be served without a word where the journal had nothing against it.
- **The restore's end always says what to do where the two export commands fail.** A damaged page of
  the kept trail can be one no comparison had to read, so nothing before knows of it.
- **The custodian's absence is said while the store is served** (`ErasureGuard.away`): the System view's
  database check asks for attention, and readiness stays `ready` with `checks.journal` `unavailable`.
  The site's `status` and the jobs read that key. A release that keeps no journal has no such key, and
  `status` then says that erasures are made and recorded nowhere.
- **A round's close is recorded after its report**, just before its texts go: the report can take longer
  than an intent has. The journal is asked before it, so that an unreachable one costs no report. A
  refusal after it leaves the round `closing`, as a cut close does, and closing it again ends it.
- **A lane is read in parts** (`?from=`, 1 MiB each): one answer had 30 s for the whole of it, which a
  long journal over a slow link never met, and every restarted server then refused every request.
- **A full journal is `unavailable` too** (`ErasureGuard.away`, `FULL`): it refuses every erasure as an
  absent custodian does.
- **The kept database is read by its events first** (`compare`). An event that names an item erases it
  again though the row has been lost since; a round's close takes the whole round, and a count
  that is less than the round's texts names the round only (`uncounted`). A table that cannot be read
  leaves the events (`damaged`); a trail that cannot be read ends the site's restore with a warning
  (`KeptSaysNothing`), as 0.6.0 ended it. On Postgres the first damaged read ends the
  transaction, so no row is read after it. A busy or lost database still stops the restore,
  which can be run again.
- **The site says what a restore left before it starts the engine**: a start that failed used to hide it.
- **The jobs read readiness's body with `nc`**, since busybox's `wget` shows none of a refusal, in the
  wait they make anyway. It was run by hand in the install's own Postgres image on 2026-12-19.
- **A release with no journal is named by what it lacks**: `rollback` asks the image for the module
  and says that its erasures are recorded nowhere. It cannot refuse them, and a later release
  cannot tell that there were any.
- **Two questions asked at once are asked again.** The thread and a request each ask the journal, and
  the one told last can have the older answer.
- **A lane is renewed only where that frees an eighth of it.** With no horizon nothing is left out, so
  a journal holds about 32,000 erasures and then refuses the next, keeping room for its seal.
- **A carried erasure has a `state:` witness**: the next generation says the history that begins there
  has it, with no event of its own.
- **The horizon is a setting** (`MENDARI_RECOVERY_HORIZON_DAYS`), 0 unless given: no backup job reports
  how old its oldest copy is, so nothing is left out until a person says so. Only a renewal leaves
  any out, and only one that erases nothing: what is erased again was in that very database until
  then. One a generation was begun with is left out
  once the generation is older than the horizon, since only that bounds when it was made.
- **What a renewal left out is still found** (`ErasureLane._since`). The custodian deletes no generation, so
  a store is judged and recovered by all of them from the one its row names, not by the current one
  alone. The row is the measure and not the anchors: a recovery that had nothing to erase begins
  its generation at an event other histories have too. An unreadable one stops no recovery and is
  said (`it cannot be told`); a server does not serve by itself a store that needs it.
- **Writers that start together wait before they try again** (`_put`): each time up to twice as long,
  by what a try took, 5 s at most. No lock: other processes add to the same lane.
- **No cut is published as a document of its own.** The custodian's marks are read, then the lanes
  up to them. What other writers add in between is left for the next reading. Each process verifies
  a batch once, and the lane again from its start only where the bytes it read have changed.
- **A store from before the enrolment is marked before anything is erased in it** (its row, of
  generation 0), so that a site's restore cut after the erasures knows them for the journal's.
- **The folder custodian is not write-once.** Whoever administers that machine can delete the
  journal. A deleted one, or one of an older generation, is refused, never read as "nothing was
  erased": the store's row names the generation it expects. An older copy of the same generation
  is not noticed: what was erased since is in no journal, and the guide says what to do then. A
  mark in the store would take a second write for each erasure, and a restored database would
  not have it. A store with no row, where the settings name a journal and the
  custodian has none, is refused too (`not_enrolled`): it is not enrolled yet, or it is a copy from
  before the enrolment and the journal is lost, and nothing in either tells which.
- **The log's export is not read for what is missing** (layer 2, rules 3 and 4 of *Detecting a
  restore*): the journal names the last event. So nothing says `erasures_incomplete`, the state this page
  proposed for it.
- **The server's thread asks the journal, not its requests**: the custodian is asked every 5 s, and
  a request waits for it only before the first answer and while the store is refused. A custodian
  that stops answering under a running server stops erasures; the server goes on while its
  events are the ones it saw, the last one it knows the journal to name included. One that starts
  without it is refused. Where no thread runs (`mendari mcp`), the caller's question asks.
- **The refusal is the server's and `mendari mcp`'s.** A command run in a shell on a restored database
  (`mendari audit export`, say) is not refused: whoever runs it holds the database's credentials.
- **The site has no step of its own for the journal**: it is asked inside the step `checkpoint`, which
  every restore has, because a cut plan's steps are read from the databases alone and these do not
  say what the custodian holds.
- **What was answered in the 5 s before a database is put back is found** is not undone. One case
  takes longer: another process erased since the server last asked the journal, a backup made after
  the server's last look at the store is put back over that, and the custodian stops answering in
  those same seconds. The server sees it once the custodian answers. So it is of a backup put where
  the server had a database with no event in it: there was none to look for.
- **Nothing is said of a store with no journal**: the System view does not warn of it, so that such a
  store behaves as it did.

### What retention erases since #555

Main gave retention three sweeps after this page was written, and #563 a rule for an action whose
text is erased before its review. The design's rule is applied to each: what an event names is
recorded before it is erased, and erased again exactly; what no event names is never guessed at from
a journal, and must follow from the restored rows themselves. A sweep of everything due, run by
`--apply`, was not taken: on a deployment that runs no retention it would erase what nobody had.

| What is emptied | Treatment | After a restore |
|---|---|---|
| A note about a decision whose input is gone (`erase_later_notes`), whatever its age | **Recorded before it is made**, as every other note: one operation a page, the notes the page found. Chained `note.erased` with the run's `retention_days`, so both sources name it | Erased again by `restore`, `recover` and `--apply`, and refused until then where there is a journal. The next run would take it too, but a day later, and the text would be served meanwhile |
| An improvement dataset that holds an erased input (`erase_datasets`) | **Not recorded: the retention run erases it again.** No event says it, and the journal's end of an erasure is an event | The input is erased again first, so its event is in the chain and every reader refuses the whole dataset from then on (`checked_dataset`). Its sealed body stays in the database until the next run |
| The address of an invitation that ended 30 days ago (`erase_invitation_addresses`) | **Not recorded: the retention run empties it again**, by the invitation's own times. No event says it, and it is no patient's text | Administrators of the organization see the address again until the next run. Where the restore also undid the revocation or acceptance that ended the invitation, that is 30 days after it expires instead. `--apply`, the site's last message and the runbook say so |
| An upload and its parts, a job's ledger lines (30 days), expired sign-in rows and tokens | As before: each by its own age, in the same run | No reader is given an upload or a ledger line. A site's restore ends every session |

- **The sweep names what it erases, all of it.** With no journal it passes over a note another
  transaction holds (a key rotation, say). With one that would leave a note live under a `committed`
  entry, and a server that then met a renewal cut half way would refuse every request. So there a held
  note refuses its page (`StoreBusy`), the operation is `aborted`, and the next run takes the page.
- **Decision 12 leaves less behind.** A note made between an input erasure's request and its lock is
  not the request's; the next retention run takes it, whatever its age.
- **An action's arguments erased again before a second review.** They go once the decision was
  reviewed. A backup from before the review has the decision waiting again, and the arguments are
  erased again there: #563's rule then denies the action (`text_erased`), and no review can release
  what nobody can read. The agent is asked for a new decision.

Tests, on SQLite and Postgres: `tests/test_recovery_lane.py` (the note recorded first and made again
once, refused with the custodian away or no settings, a held note, the reviewed action, the dataset
and the address), `tests/test_erasure_restore.py` (the note, from the database kept). The model's
retention runs now write such notes and sweep them, drawn aside.

### The model's proof

On 2026-12-19, with the model and the code as committed in `c6abc1b3`. A seed names another
history since: the model was given the point below, and a theme (`written`) that uses it. Twenty-one earlier faults, as read
from the two reviews' commits (`49077cc2`, `a707c1d1`), were put back one at a time in a private copy
and the histories of seeds 0 to 1,499 run on SQLite until one broke an invariant:

| Fault put back | Found by | Seed |
|---|---|---|
| A store of an older generation is judged by the events alone | R | 24 |
| A renewal writes the store's row before all is carried | S | 130 |
| A cut renewal refuses the server | L | 0 |
| The guard looks only for the last event it read | S | 58 |
| A server with no thread never asks the journal again | S | 0 |
| A refusal the journal missed is not kept | N | 23 |
| A recovery leaves out what is older than the horizon | R | 12 |
| The store's row is written whatever store is there | S | 70 |
| A copy is enrolled in a journal that went on | S | 216 |
| An erasure made late is as old as its request | R | 106 |
| Only the last event the journal names is looked for | R | 25 |
| An open intent is ended by a later event | R | 91 |
| A change that waits for an erasure refuses requests | L | 80 |
| What the store says was refused is made | N | 486 |
| An intent whose answer was lost is not kept as refused | N | 23 |
| The custodian takes an entry between the two seals | J | 80 |
| A lane others write to is refused | L | 14 |
| An erasure still under way is made by a renewal | N | 1106 |
| The store is not asked again after `settle` | not found | |
| The next generation does not say what was refused | L | 273 |
| An enrolment cut before the first entry is read as a journal | R | 167 |

The suite runs seeds 0 to 79, which find ten of them. The one not found makes a store put back during `settle` served until the guard's next question, 5 s
later, which is a window this page documents and the model allows. What the reviews
found in the site's scripts, in the readiness page and in a lane with no room left is outside the
model.

A third review found one the model could not: the time a store is judged by (above), since one
worker's write was never open while another looked. A write may now wait before its commit, with the
store's lock held, for one to eight hand-overs. With that fault put back, seeds 48 and 96 of the first
120 break L on SQLite, and the suite runs 48. `tests/test_recovery_lane.py` has it with processes
that write to Postgres for real. The faults above were not put back again in the changed model, but
for the two the suite plants.

A fourth review found twelve more. Two of them the model could have found, and now draws, aside, so
that a history without them is the one its seed gave: an erasure by a process with no journal's
settings over an enrolled store (with the store's refusal taken away, N breaks; the suite plants
it), and a database that was left being used again after another copy was recovered, which found
nothing wrong in the code: it was the pages that did not say it. The others are in what the model
leaves out: the site's scripts, the wire, an old generation's file altered, clocks apart.
With both, seeds 0 to 3,999 broke nothing on SQLite (2026-12-19). A first run of 3,000 stopped at five:
four were the model's own accounts of what it had added, and one was a page that did not say that a
database left for longer than the horizon is as old a copy as a backup of that age. Both are recovered whole since the fifth review.

With main's retention rules the model also draws, aside, notes about a decision whose input went and
the retention of them. Seeds 0 to 1,999 broke nothing on SQLite (2026-12-20); 62 of the 162 sweeps in
them erased a note, few enough that `tests/test_recovery_lane.py` is what holds that erasure.

The model's rounds now take up to 200 s to make their report, and its custodian answers a lane in
parts, of 2,000 bytes in some histories. With the close recorded before its report again, L breaks: the
erasure's time passes meanwhile. Seeds 0 to 1,999 broke nothing on SQLite (2026-12-20).

A later review's two worst faults were outside the model, which had left out the restore from the
database kept. `KeptWorld` (the same file) now draws it: a store with no journal, rows lost with no
event before and after their erasure, retention cut between two batches, each backup restored, and one
table of the kept database, or its audit trail, unreadable in about half of the restores. It holds three
invariants (K, A, E). With events whose note's row is gone passed over, K breaks within the first 60
seeds, which the suite plants. Seeds 0 to 3,999 broke nothing on SQLite and 0 to 39 on Postgres
(2026-12-21). The damage is an error raised by the statement, not a damaged page.

A fifth review found six more. Three of them were outside what was run: the first page of the kept
trail damaged on the disk, which the site's step never read and its command did; a backup older than the
horizon, which the model never restored; and a round with some of its emptied rows lost, whose texts
the model let pass once the round was named. The model now restores every backup whatever its age, and lets
pass only the texts whose rows are gone. The first seeds broke S at once, by the anchors
(above). The suite plants the first of the two in place of the generation that is not whole, which no
invariant sees any more, since the generation before is read too: `tests/test_recovery_lane.py` holds
that one. The damaged page is a test on both databases (`tests/test_erasure_restore.py`), with the page
overwritten in the file. Seeds 0 to 3,999 broke nothing on SQLite (2026-12-21).

What needs the mark after `/6`, and is not built:

- a key `restores` on `input.erased`, `input.purged`, `note.erased`, `written.erased` and
  `written.round_closed`, the hash of the event applied again, or a kind of its own;
- a kind `recovery.acknowledged`, by a person, for a refusal that cannot lift by itself;
- ADR-0040's table `recovery_ops`, a row for each prepared operation in the same write as what it
  did, and the journal's generation recorded under the writer's fence, so that the database refuses
  an older release that ignores the journal;
- a reason on `written.erased` for a round's texts erased after a restore without closing it.

## Objective

Rows 9 and 11 of the [engineering standard](../../docs/engineering-standard.md) each name the same
gap: "a backup made before an erasure brings the item back and verifies"
([E7 data lifetime](e7-data-lifetime.md), *Files and backups*, the `restore` witness), and "a
stale cut loses what was ... erased" (row 9's drill). After any restore Mendari must:

1. **Detect** that the restored store holds items erased after the backup was taken;
2. **Re-apply** exactly those erasures before the store discloses any of them, idempotently, with
   `mendari audit verify` (and `--notes`) still passing.

The restores in scope: SQLite's backup API and a copy of the files of a stopped engine;
`pg_dump` and `pg_restore`; the one-machine site's `restore`, `rollback --restore` and `recover`
(`deploy/site/mendari-site`, `deploy/site/restore.py`, `deploy/site/jobs.sh`); a hosted Postgres
(Neon) put back by its provider, to a new branch or in place under running instances; a snapshot
of the host, volume or VM.

**Success** is the `restore` witness of `tests/test_data_lifetime_media.py` turning from
`retained` to `covered` on both databases, for every erasure path, with a tampered, missing or
stale record of erasures refused rather than read as "nothing was erased".

## What exists

### The erasure paths and what each chains

| Path | Code | Rows changed | Event, subject, payload keys (pin `mendari-engine-5`) |
|---|---|---|---|
| An input on request (`mendari phi erase`, `POST /api/audit/{id}/erase`, `mendari.client` `erase`) | `core/audit/_retention.py` `erase_input` | `decision_inputs` row deleted; every live note of the decision, found under the lock: `sealed`, `erased_at`, `erased_by` | `note.erased` per note, then `input.erased` on the decision: `{org, reason, erased_by}`, `reason` in `request`, `error` |
| One note (`mendari notes erase`; a held text and an action's arguments are notes) | `erase_note` | that note's body and salt | `note.erased` on its decision: `{org, note_id, reason, erased_by}` |
| Retention (`mendari phi purge`, the scheduled purge) | `purge` → `purge_inputs`, `purge_notes`, `purge_written` | rows older than one cutoff, chosen under the lock, `PURGE_BATCH` at a time, many transactions | `input.purged` `{org, retention_days}`; `note.erased` `{org, note_id, reason: retention, retention_days}`; `written.erased` on `written:<round>` `{org, round, erased, reason: retention, retention_days}`; then `retention.purged` on `RETENTION_CHAIN` (counts) |
| A grading round's close | `core/written.py` close | every live `written_items.body` of the round, chosen under the lock | `written.round_closed` `{org, round, graded, erased, report_sha256, by}` |

Every one is chained in the same write as the rows it changes (ADR-0038). Four facts matter here:

- **Within one store, the chain and the rows say exactly what was erased.** The events name
  inputs and notes by id; `written.erased` names a round and a count, but the erased items are
  marked in their rows (`written_items.erased_at`, `body IS NULL`), as erased notes are
  (`sealed IS NULL`, `erased_at`, `erased_by`).
- **`audit verify` cannot see a restore.** A restored database is a prefix of the chain, and a
  prefix verifies (`tests/test_data_lifetime_media.py`, `test_covered_restore`).
- **The erasure's own evidence is in the part of the chain the restore removed.**
- **Every path chooses its rows under the chain's lock** (`_retention.py` 142-167, 100-110,
  375-385; `written.py` 841-843). A record written before the lock knows only what a read before
  it found. This shapes the journal's intents below.

### Copies outside the database today

| Copy | Holds | Survives which restore | Where |
|---|---|---|---|
| The log's export (statement 6, `docs/spec/log.md` §5.1, §8) | One leaf per chained event: `seq`, `time`, `org`, `subject` (the chain id: a decision id, `written:<round>`), `kind`, both hashes, a nonce. **No payload**, so no `note_id`, reason or retention days | Any restore of the database alone, once the event was integrated and exported | Site: `backups/log/` (kept as `backups/log-before-<time>` after a restore, ADR-0039 point 12), on the same host. Hosted: nothing until the S3 archive is built (`notes/plans/e5-hosted-archive.md`, not provisioned) |
| The site's kept database | The whole incident database, chain, payloads and rows | The site's own `restore`, until `forget` | `mendari_before_<stamp>` on the same Postgres cluster |
| A Neon restore's earlier state | The database before the restore, where the operator restored to a new branch as the [incident runbook](../../docs/operations/incident-runbook.md) tells, or where Neon keeps the earlier state as a branch (check the plan in use; nothing here relies on it) | A provider restore done that way | Neon, same project |
| Signed daily checkpoints | A head hash and a date | Any | Wherever the operator keeps them |

Today the site's restore ends by printing two `mendari audit export` commands against the kept
database and asks a person to erase again (`continue_restore`, the runbook's step 3). A
`recover` from the continuous archive keeps no incident database. A hand restore keeps whatever
the operator kept. A snapshot of the host takes the database, `backups/log` and anything else on
that host back together.

### What is planned

ADR-0040 section 3 already decides an **independent recovery journal** outside the database and
its host, holding typed intents with opaque tags, written **before** the change it protects. Its
table "Which changes must survive" lists erasures first. The journal's format is a draft on
trial (`notes/plans/e6-recovery-journal-format.md`, `tests/test_recovery_journal_format.py`):
nothing writes one. Its section 11 leaves open "a purge by cutoff" and "the next generation".
No keeper, lease or custodian exists, and the hosted journal's private bucket is not provisioned.

### Marks

ADR-0028: a new table, event kind or payload key raises the writer mark. `/6` is being built now
(`notes/plans/e6-engine-6.md`): its objective says no event kind changes, and its section 1 sends
recovery tables to later marks.

## The core difficulty

A backup made before an erasure cannot carry it. The evidence has to be somewhere the restore does
not roll back, hold no text (ids, tags or digests only), and be trusted enough that its absence
is never read as "nothing was erased". Three questions decide each option:

1. **Where does the record live**, and which restores, mistakes and attackers also take it?
2. **Is it exact**: does it name what to erase, or only that something was?
3. **Is it complete**: can a cut tail of it be told from a quiet period?

## The options

### A. The log's export

After a restore, read the exported leaves past the restored log's size. Each `input.erased`,
`input.purged`, `note.erased`, `written.erased` and `written.round_closed` leaf there is an
erasure the restored chain lacks.

- **Proves:** that an event of that kind was chained on that subject, at that time, in a head the
  log's key signed and the export holds. The suffix is checked to extend the restored log's head
  (a consistency proof, §6.4), so it is that store's own later history and not another log's.
- **Exact?** For an input (the subject is the decision's id) and a round's close (the subject is
  `written:<round>`, and a close erases every item of the round still live): yes. A `note.erased`
  leaf names the decision, never the note. A retention leaf names neither the cutoff nor the
  items. Recovering the payload from the leaf's `event_hash` by trying candidates needs the
  original `erased_by`, which nothing outside holds.
- **Complete?** Only up to the last export. Events in the batch interval before integration, and
  heads committed but not exported, are missing (spec §12). A site with no `MENDARI_LOG_KEY` has
  no log at all.
- **Defeated by:** the host's loss or a snapshot of the host (the site's export is on the same
  machine); a log reopened on the restored database without the old export kept beside (the jobs
  keep it); the hosted deployment, which has no export yet.
- **Costs:** nothing new to write. Reading the suffix walks its entry bundles, about 20 µs a leaf
  (ADR-0039's integrator walk, measured); bounded by the events since the backup.
- **Mark:** none.

**Verdict.** A good **detector** and an independent **cross-check** of another record's
completeness. A source of exact re-application for inputs and rounds only.

### B. An erasure record outside the database

Write, for each erasure, a record of what it erases, to a store the restore does not touch.
Two forms were weighed:

- **B1. A small append-only ledger** of its own (`mendari.erasures/1`, one line each, hash-linked,
  beside the backups or in the site's state folder; a second table in another database for the
  hosted deployment).
- **B2. The erasure lane of ADR-0040's journal**: the same facts as typed `intent` and
  `committed` entries in `mendari.recovery-journal/1`, signed batches, tags in place of ids, a
  seal at each restore.

Both give:

- **Proves:** each erasure that reached its record, with the ids (B1) or tags (B2) it targets.
  With the record written **before** the database commit (ADR-0040 "A durable intent precedes
  what it protects"), every acknowledged erasure is in it.
- **Exact?** Yes, for every path, once each intent names the rows a read before the lock found
  and the commit is held to them (*Writing the journal's erasure lane*).
- **Complete?** Against a cut tail: B2's custodian marks and seal make truncation detectable
  (draft §9, `unsealed`, `fork`, `stale`); B1's hash links show only a change inside it, not a cut
  tail. Against deletion of the whole journal: only if the store records its enrolment and the
  custodian is write-once (*When the record is missing*). Both are cross-checked by option A where
  an export exists.
- **Defeated by:** a custodian on the same host or volume as the database (a snapshot of the
  host; the machine's loss); a lost tag key (B2 cannot match); someone with the custodian's
  delete rights where the custodian is not write-once; an older release that opens the restored
  store and ignores the record (no mark fences it, see *Marks*).
- **Costs:** two durable appends for each erasure, each purge batch and each round close (one
  before the chain's lock, one after the commit), none per decision. A site's custodian on a
  mounted folder of another host is a few ms an append (an estimate, to be measured); an S3
  conditional write with Object Lock some tens of ms (an estimate). A batch with an Ed25519 and
  an ML-DSA-65 signature is about 3.5 KiB, so 100 erasures a day is about 130 MB a year with
  every batch kept (an estimate from the draft's sizes); a purge adds a 32-byte tag a row it
  erases. An outage of the custodian blocks erasures (ADR-0040: never acknowledge an erase on a
  local latch alone).
- **Mark:** none for the record, which is outside the database. See *Marks* for the events the
  re-application chains and for the store's record of enrolment.

B1 is smaller to build, but a second format with weaker guarantees than one already drafted,
reviewed and vector-tested, which would have to be migrated into the journal later. **B2 is
preferred**, built as the journal's first producer and its first reader, ahead of the keeper.

### C. The operator re-supplies it

Today's path: the site's restore prints `mendari audit export --since <backup>` against the kept
database, and the runbook's step 3 lists the commands to erase again.

- **Proves:** whatever the kept database holds, which is everything, exactly, with payloads.
- **Defeated by:** the kept database's absence (`forget` run, the cluster lost, `recover` from the
  archive, a hand restore with no copy kept, a provider restore in place); a person who skips a
  line or types the wrong id; a person who never reads the message. Nothing checks that it was
  done: the restored store serves meanwhile.
- **Costs:** nothing to build; an operator's time at every restore.
- **Mark:** none (`phi erase` and `notes erase` chain the existing kinds).

**C', automated.** The same source, read by a command instead of a person: `mendari recovery
erasures --check | --apply --from <kept database> --anchor <event hash>` (below). It is exact and
needs no new store. It closes the site's `restore` once that step is built. It does **not** close
`rollback --restore` (*Layer 1 and the rollback*), and it does nothing where no incident database
survives.

### D. The hosted Postgres, restored by its provider

The engine does not see a Neon restore happen: the deployment's `DATABASE_URL` is pointed at
another branch, or a branch is reset or restored in place under running instances, and the next
query meets the older rows.

- **What exists:** nothing outside the database holds a head or an erasure (spec §12: "until its
  store is built ... nothing outside the database holds a head").
- **C' fits** where the operator restored to a **new branch**, as the runbook says: the old branch
  is the incident database. Run the command against it before pointing the deployment at the
  new one.
- **A fits** once the S3 archive (E5 phase 6) exists: the newest exported head ahead of the
  database's own log is a restore, found on the first integrator turn (ADR-0039 point 4,
  `exported`).
- **B2 fits** once a private journal bucket exists (ADR-0040: a separate private locked
  repository, never the public archive).
- **Warm instances** need a check of their own: a restore in place does not restart them
  (*Detecting a restore*, the head-regression check).
- **An interim custodian** (a store of the same hosting account other than Neon) survives a Neon
  restore and an operator's mistake, not an insider. Owner's choice, below.
- **Cost:** a read of the journal's mark (one object) on each cold start, one indexed lookup, and
  the head-regression check (one indexed lookup at most every `READY_SECONDS` an instance);
  estimated tens of ms on a cold start, to be measured against the cold-start budget.

### Compared

| | A. Log export | B2. Journal, erasure lane | C. Operator | C'. Kept database, automated | D. Hosted |
|---|---|---|---|---|---|
| Survives the machine's loss | If exported off it (not today on a site) | Yes, with a custodian on another host | Only if the copy is off it | No | Through A or B2 |
| Survives a snapshot of the host | No (same host) | Yes, custodian off the host | Only if the copy is off it | No | Not applicable |
| Exact for inputs / notes / rounds / retention | Yes / no / yes / no | Yes / yes / yes / yes | Yes, if done | Yes / yes / yes / yes (from the kept rows) | As its source |
| A cut tail found | Up to the export | Yes (seal, custodian's mark) | No | Not needed: the whole database | As its source |
| Holds text | No | No (tags, keyed facts) | The export holds ids and payload keys, never text | No | No |
| New store to run | No | Yes | No | No | Yes |
| Mark | None | None (the enrolment setting: see *Marks*) | None | None | None |
| Discloses before re-applying | No, once detected | No (owner's choice) | Yes | No: under the restore's hold, before `ready` | No (owner's choice) |

## The recommendation

**Three layers, each closing what the one before cannot, and none raising the mark.**

1. **C' first, in the site's `restore`** (no new store). A new restore step `erasures`, **after
   `sessions` and before `checkpoint`**, runs `mendari recovery erasures --apply --from
   mendari_before_<stamp> --anchor <the restore's anchor>` on the restored database, under the
   restore's all-organization hold and after every restored session is ended (ADR-0040 "Apply
   restrictive changes ... under the hold"). The same command, by hand, serves a hand restore or a
   Neon restore to a new branch, where the incident database still exists.
2. **A as the detector** everywhere a log export exists: an engine whose database's log is behind
   the export of the same origin, or a restored database whose export was kept beside under
   another name, is a restored store. The export's erasure leaves past the restored size are
   listed by kind and subject, and every one must be accounted for by layer 1 or 3, or the store
   stays refused.
3. **B2, the journal's erasure lane, for everything else**: `recover` from the archive, a lost
   machine, a hand restore with no copy kept, a provider restore in place, a snapshot of the
   host (with an off-host custodian), and `rollback --restore`. It is the only layer that
   survives the database, its host and its backups together, so it is what closes row 9's
   "independent recovery records" for erasures.

### Layer 1: re-applying from a kept database

**The anchor.** At the site, the restore's own anchor (`plan.audit`, the staged chain's head
that `next_step` already checks with `anchor`, `restore.py:462`). By hand, `--anchor` is optional;
without it the command finds the **longest common prefix** of the two chains (a binary search on
`seq`, comparing hashes, each probe one indexed read in each database) and refuses where the two
share no event or the restored head is not in the kept chain (another database). A `log.reopened`
or an earlier re-application chained after the anchor is therefore not a refusal: those events
are after the common prefix in the restored store and are not erasures of the kept one.

**What it re-applies: the kept rows' state, not a reading of events.** For each item **live** in
the restored store and **erased** in the kept one:

| Item | Live in the restored store | Erased in the kept store | Its erasing event in the kept chain, after the anchor |
|---|---|---|---|
| An input | `decision_inputs` row | no row | the decision's `input.erased` (reason, `erased_by`) or `input.purged` (`retention_days`) |
| A note | `sealed IS NOT NULL` | `sealed IS NULL`, `erased_at`, `erased_by` | the `note.erased` whose `note_id` is the note's (reason, `retention_days`) |
| A grading item | `body IS NOT NULL` | `body IS NULL`, `erased_at` | the round's `written.round_closed`, or the `written.erased` whose time is the item's `erased_at` |

An item erased in the kept store whose erasing event is before the anchor cannot be live in the
restored store (the restored store holds that event and its rows). An item erased in the kept
store with no matching event after the anchor is a refusal (`erasures_incomplete`): the two
stores disagree. This replaces the first draft's reading of `written.erased` by its time less its
retention days: the kept rows say which items were erased, so there is no window. (That draft
also misstated the window as a few ms: `purge` takes its instant once and then runs three passes
of many 500-row transactions, `_retention.py:247-250`, which can be minutes for a backlog.)

The command reads the kept store with a read-only session and never writes to it.

### Layer 1 and the rollback

`rollback --restore` puts back the **older** release's image (`mendari-site:1528`); the kept
export is read with the newer image for that reason (lines 1608-1619). The older release has no
`mendari recovery erasures`, and the newer release cannot write to the rolled-back store: the
writer trigger refuses its mark (`core/db.py:36-44, 1548-1560`) and a rollback does not migrate.
So **`rollback --restore` stays on the operator's path** (today's printed commands, run with the
older image's `phi erase` and `notes erase`) until the predecessor release carries the command:
the release after the one that ships it. The rollback's last message says so. Layer 3 closes it
earlier only where the older release reads the journal, which no released version does.

### Detecting a restore

A store is **behind its erasures** when any of these holds:

1. **The high-water witness is missing.** Over the journal's **current generation**, take the
   `committed` erasure entries whose witness is an event, and the generation's start anchor (the
   event the recovery that opened it re-applied up to, *At a restore*). Each `committed` entry
   carries its event's chain position (`seq`, a draft addition). The **high-water witness** is the
   one with the greatest `seq`. The store is behind if that event's `(prev_hash, hash)` is not in
   `audit_events` (the unique predecessor index answers it). Since a restored chain is a prefix
   of the original, if the highest witness is present, every lower one is. Confirmations arrive
   out of chain order (a worker finishes lost ones late), which is why the maximum is taken by
   `seq` and not by journal position: in the review's case, E1 at seq 100 confirmed late and E2
   at seq 101, a backup at seq 100 lacks the high-water E2 and is found behind.
2. **An intent is unresolved and its target is live.** An `intent` older than the operation's
   deadline (`ERASE_PREPARED_S`, the bound within which a prepared erasure commits or aborts) with
   neither `committed` nor `aborted`, one of whose targets is live in the store. An intent younger
   than the deadline may be in flight on another instance; it is checked again once its deadline
   passes. With scoped intents (below), an unresolved intent can only name targets of the
   organization that asked, never another's.
3. **The log is behind its export.** The log's export of this origin is larger than the
   database's log.
4. **A reopened log hides an erasure.** The database's log origin differs from the export's and
   the export's leaves past the restored bridge include an erasure kind (the site's restore case,
   ADR-0039 point 12).
5. **The head went backwards under a running process.** Each process keeps the last chain
   position it read or wrote, `(seq, hash)`. At most every `READY_SECONDS`, on whichever request
   comes first (and on each readiness tick and each jobs turn), it reads the hash at that `seq`.
   A missing row or another hash means the store was restored or reset beneath it: the process
   turns refused at once and runs the full check. Where an append's opening already returns the
   head, the comparison is made against it in Python and adds no statement under the lock (test
   15's ratchet); otherwise it runs outside the lock, as readiness does. This is what catches a
   Neon restore in place under warm instances, and a raw file swap under a running site.

**After a re-application the chain has forked**: the lost suffix's events will never be in it
again, so the old generation's witnesses are never consulted after its seal. The next generation
starts from the restored head the recovery re-applied up to; its witnesses are the re-applied
events (`event:`) and, for a carried-forward erasure that found nothing live and chained nothing,
`state:<digest>` over the intent's digest and that start anchor (the draft's `state:` witness,
§5, which already fits "chains nothing"). Rule 1 then reads the new generation only.

**Where it runs**: `mendari serve` before it answers anything but liveness, each hosted
instance's first request, rule 5 at its interval, the jobs' first turn, `mendari migrate`, and
every site step that starts the engine (`start`, `upgrade`, `restore`, `rollback`, `recover`).

### What "refused" means

A readiness `503` alone stops nothing: the precedent, `not_migrated`, keeps serving reads
(`app.py:1246-1254`, `server/readiness.py:11-14`, `vercel.py:42`), and a site has no balancer in
front of it. So a store found behind is refused **at the request gate**, not only at readiness:

- **Proposed default**: every request but liveness (`/api/health`), readiness, sign-in and the
  System view's status answers `503` with the code of the state, before any route reads the
  store. Simpler to prove than a list of routes, and an erased item can be disclosed by many:
  inputs, notes, held texts, action arguments, grading bodies, exports, FHIR `Task`s, the
  workflow-run view.
- **Alternative** (owner's decision 1): gate only the routes that disclose an input, a note, a
  held text, an action's arguments or a grading body, and serve the rest with automation held.
  Smaller outage, larger surface to keep right as routes are added.

Readiness gains the states `erasures_pending`, `erasures_unknown` and `erasures_incomplete`
(`server/readiness.py`, beside `not_migrated` and `fenced`). Unlike those two, these **lift while
the instance runs**: when a re-application or an acknowledgement finishes, the next check reads
the state again. The module's docstring, which says a refusal "never lifts while the instance
runs", is changed to say which refusals never lift and which do.

A round whose re-close is refused (*Re-applying*) narrows the refusal: only that round's
grading routes answer `503`, and the store otherwise serves.

### Re-applying

**Rule: erase every target the record names that is live in the restored store**, read again
inside the exclusive session that erases it. That is exact, because:

- an erasure the backup already held has no live target left in it;
- an erasure made after the backup finds its targets live, if they existed when the backup was
  taken, and nothing to do if they did not (created after the backup, they are not in it);
- none of the erased things is ever written again under the same id: ids are random (`ids.py:40`,
  `decision.py:1095`, `_notes.py:115`, `written.py:461`), a decision's input is written once, a
  note's body once, a grading item's body once.

So the step is **idempotent by state**: a second run finds no live target, chains nothing and
changes nothing. A round that is "already closed" or "closed meanwhile" (`written.py:766, 843`)
counts as done, not as a failure.

What each record re-applies, with **existing** event kinds, keys and values:

| Record | Re-applied as | Chained |
|---|---|---|
| Input on request or for an error | `erase_input`'s writes, restricted to the record's scope: the input row and the decision's notes created at or before the intent's instant | `note.erased` per note and `input.erased`, `reason` from the record, `erased_by` `mendari:restore` |
| One note | `erase_note`'s write | `note.erased`, `reason` from the record, `erased_by` `mendari:restore` |
| Retention batch | `purge_inputs`, `purge_notes`, `purge_written` restricted to the batch's tagged rows still live, with the recorded retention days | `input.purged`, `note.erased` (retention), `written.erased`, as a purge chains them; no `retention.purged` summary |
| Round closed | owner's decision 10; proposed: the round's close, run again, `by` `mendari:restore` | `written.round_closed`: the report over the grades this history holds, and its hash |

- `mendari:restore` matches `SYSTEM_ID` and is reserved by this release: `phi erase`, `notes erase`
  and the erase route refuse it as a person's identity. It cannot bind an older release, which
  accepts it as a person's `--by` (0.5.2, `cli.py:4282`); an auditor reading such a store learns
  which release wrote the event from its `writer` mark.
- No `retention.purged` is chained for a re-applied retention batch (its `source` is `schedule`
  or `command`), so `last_purge` (`_retention.py:44-55`) shows the last purge the restored
  history ran, older than the lost one. The System view says so beside a store re-applied after a
  restore; the next scheduled purge brings it current.
- A re-closed round's report differs from the lost one when grades were given after the backup:
  it reports what this history holds, and can change whether the judge's figure is validated or
  withheld (ADR-0025). That is why the re-close is the owner's decision 10. A re-close refused by
  the round's rules (for example `laxer_floors` after a later release raised `ENGINE_FLOORS`,
  `written.py:786-791`) leaves that round **refused alone** (its grading routes answer `503`, the
  System view names it) until a person closes it or erases its bodies by the acknowledgement
  path below. It never holds the whole store refused.
- **One controller.** Re-application, like the seal, is done by one process: the one whose seal
  the custodian accepted (a conditional write; a second sealer is refused). At a site the restore
  runs it with every writer stopped. On the hosted deployment the jobs function runs it, in
  bounded pages (one record at a time, each its own exclusive session, ADR-0038), resuming after
  a timeout; request-serving instances never re-apply, they stay refused until the state lifts.
  Each page is keyed by generation, operation and part (ADR-0040 "Reconcile") through the
  state rule: a repeated page finds nothing live.
- After a SQLite store's re-application its log is truncated waiting (`truncate_wal(wait=True)`),
  as the purge does.

### The site's step

`deploy/site/restore.py` `STEPS` becomes `swap, migrate, reopen, configure, hold, sessions,
erasures, checkpoint, ready`:

- **After `sessions`, before `checkpoint`.** The re-applied events land after `automation.held`
  and `sessions.ended`, under the hold, and the restore's checkpoint covers them. The `reopen` step
  comes earlier, so their leaves go to the new log.
- **`next_step` is redesigned.** Today it accepts only the restore's own suffix, `LIMIT 4`:
  `log.reopened`, `automation.held`, `sessions.ended`, and anything else is "unexpected event
  after the restore point" (`restore.py:454-544`). After `sessions.ended` it now reads the rest of
  the suffix in pages and asks the image's read-only `mendari recovery erasures --check --json
  --from mendari_before_<stamp> --anchor <plan.audit>` for the set it expects: every event after
  `sessions.ended` must be an erasure kind with a subject in that set and, where the payload has
  one, `erased_by` or `by` equal to `mendari:restore`; `--check` must find nothing still live. Then
  `erasures` is done. The checkpoint is checked against the suffix's **last** event, not
  `rows[0]`.
- **`check_files(complete=step in STEPS[4:])`** (`restore.py:355`) keeps its meaning, "from
  `hold` on", because the step is inserted after index 4; the build writes it as
  `STEPS.index("hold")` so a later insertion cannot shift it.
- **The restore record's tag is bumped**: a plan staged from now on is `site-restore/4`, whose
  steps include `erasures`. A pending `site-restore/2` or `/3` resumes under the steps it was
  staged with (no `erasures`; the old final message), so a restore cut across the upgrade never
  meets a step it did not plan.
- `mendari-site` `continue_restore` runs the step; the last message no longer asks a person to
  erase again, but still lists revocations, holds and the like (*What stays open*).

### Writing the journal's erasure lane

For every path in the table of *What exists*, ADR-0040 steps 2 to 5:

1. **Read and scope, before preparing.** A read outside the chain's lock finds the subject and checks the asker's organization and the request's validity, exactly as
   the locked opening will: the decision exists in the asker's organization and keeps an input or
   a note; the note exists; the round exists, is open and is the organization's; the retention
   batch's rows (`PURGE_BATCH` of them at most). A refusal here writes nothing to the journal.
2. **Prepare**: append an `intent`, `restriction: erase`, with its targets as tags (draft §8,
   `mendari.recovery-subject/1`, kinds `input`, `note`, `round`, `written_item`). Wait for the
   custodian's durable position. A failure refuses the erasure (`503`, nothing erased; owner's
   decision 2). What each intent means:
   - **an input**: the decision's input and **every note of the decision created at or before
     the intent's instant `T`**. The locked opening reads the notes with `created_at <= T` (the
     same statement it runs now, with one more condition: no new round trip). A note created after
     the request is not this request's to erase; it is left as it would be had the request come
     a moment earlier. This narrows `erase_input` by the notes created in the milliseconds
     between the read and the lock, and is listed for the owner (decision 12);
   - **a note** and **a round**: that subject;
   - **a retention batch**: the rows the read found, one tag each; the locked opening erases
     those still live and older than the cutoff, and nothing else. A purge is many batches, each
     its own operation, so a run cut between batches has prepared, and therefore re-applies, only
     the batches it started. This replaces the first draft's single intent by cutoff, which would
     have erased more on a restored copy than an interrupted run had (and leaves the draft's
     "a purge by cutoff" open, now unneeded).
3. **Commit** as today, restricted to the intent's targets (a changed set of targets needs a new
   preparation, ADR-0040 step 2).
4. **Confirm**, outside the lock: append `committed` with `event:<hash>` and its `seq`, the last
   event the erasure chained, or `state:<digest>` where it chained nothing (every target already
   gone). The erase answer **waits for this confirmation** (ADR-0040: external confirmation
   before success on a destructive operation). If it cannot be had within its bound, the answer
   is `503` with the operation id and `committed_unconfirmed`, and the bounded confirmer finishes
   it, finding the event by the intent's targets after the intent's position. A retry with the
   same idempotency key reads that answer back.
5. **Abort**: where the locked transaction refused (`NoteError` under the lock: the subject
   vanished, nothing left to erase, a key conflict) the session ended without a commit, so this
   attempt can never commit later: the abort is proven and fenced by the transaction's own end.
   The process appends `aborted` (a draft addition). A crash between prepare and commit leaves no
   such proof: the intent stays unresolved and is read restrictively (owner's decision 5).

**At a restore**, the controller seals the generation (draft §5, `seal`), re-applies under the
hold, and opens the next generation with its start anchor. Its first entries carry forward every
erasure intent still **restorable** (below), each with its new `committed` witness. A second
restore therefore cannot forget them.

**Carry-forward is pruned by backup expiry.** An erasure can come back only from a backup taken
before it. Once the oldest point any backup can restore to (the deployment's **restore horizon**:
the oldest dump the site keeps, the continuous archive's oldest base backup, the provider's
history window) is later than an erasure's commit, no restore can bring it back, and it is not
carried forward. The horizon is recorded in the journal's generation start by the controller and
reported by the backup jobs (`deploy/site/jobs.sh`; on the hosted deployment the configured
history window). An unknown horizon carries everything. The lane's limit (draft §11, 65,536
entries, a guess) is then a bound on the erasures within one restore horizon; a lane that would
exceed it starts a new generation, as a restore does. To be measured (*What stays open*).

**Draft changes this needs** (the journal's format is a draft, so none is a compatibility break):

- the subject kinds `input`, `note`, `round`, `written_item` listed in §8;
- `committed` gains `seq` beside an `event:` witness;
- an `aborted` entry type, naming the intent's digest, written only where the abort is proven;
- an intent's `at` (the instant `T`) for an input intent;
- the next generation's start: its anchor (`event:` or the restored head) and the restore
  horizon, which settles the draft's open item "the next generation" for the erasure lane;
- the erasure's closed facts (`reason`, `retention_days`) as a **keyed** member, never in clear:
  the draft says "Nothing here holds ... a reason" (§5, lines 117-118), and the first draft of
  this page broke that and wrongly claimed it revealed nothing the export does not (the export
  holds no reason; `error` tells a reader something). Proposed: `facts`, an HMAC under the tag
  key over the operation id and the closed values, which the reader recovers by trying the
  closed set (two reasons; retention days within the setting's allowed range). Whether these
  facts belong in the journal at all is the owner's decision 11;
- an `acknowledged` entry (*When the record is missing*);
- a vector for each, valid and refused (`scripts/journal_vectors.py`).

The tag key is the deployment's (draft §8), kept outside the database and its backups
(`MENDARI_RECOVERY_TAG_KEY`); the journal's signing key likewise. Matching a record costs one
HMAC per live candidate row (inputs kept, notes with a body, grading items with a body), paid only
by a store found behind.

### When the record is missing

**The store records its enrolment.** At enrolment (with all writers stopped, ADR-0040 step 1)
the engine writes the deployment id and generation to a `settings` row, `recovery.enrolment`, in
the store; the controller rewrites it when it opens a new generation. From then on, a store that
holds that row and finds no journal setting, an empty journal, a journal of another deployment,
or a journal whose generation is **older** than the row's (the journal rolled back) is refused
(`erasures_unknown`). A row **older** than the journal's generation is what a restore leaves,
and only starts the check above. Removing the settings, or deleting the journal and the custodian's mark
together, no longer looks like a fresh install. The **custodian must be write-once**: the S3
adapter requires Object Lock in compliance mode on its bucket and refuses to start on one
without it; the folder adapter, which cannot be write-once, is reported as a weaker profile
(owner's decision 3). A database restored from before enrolment holds no row: it is the case in
the table's last-but-one line, and ADR-0040's "may not opt itself out" holds only as far as the
journal's own generation start records the enrolment's anchor and the check compares it (rule 1
finds the anchor missing).

| Situation | Behaviour proposed | Alternative |
|---|---|---|
| Not enrolled (no journal configured, no enrolment row) | Layers 1 and 2 only. Readiness `ok`; the System view says erasures do not survive a restore that keeps no incident database. Today's behaviour, said out loud | Refuse to start once a release has the journal, until enrolled or explicitly declined |
| Enrolment row present, journal setting removed or journal empty | `erasures_unknown`: refused | none: this is the downgrade the row exists to catch |
| Enrolled, custodian unreachable at start | `erasures_unknown`: refused | Serve with automation held and an alert |
| Enrolled, journal refused by the verifier (signature, `fork`, `stale`, `unsealed`, another deployment) | `erasures_unknown` | none: a tampered record is never read |
| Journal accepted, log export shows erasure leaves the journal does not account for | `erasures_incomplete` | Re-apply what the journal has and serve with an alert |
| Restored database from before enrolment | Found behind (it lacks the generation's start anchor); re-applied; the gap between the backup and enrolment is reported (`journal begun after the backup`) and covered only by layers 1 and 2 | Refuse such a backup |
| Tag key lost | `erasures_unknown`: targets cannot be matched | Erase every candidate of the subjects the export names (over-erasure) |
| The restored store is no prefix (a raw copy of a running SQLite store, torn) | `erasures_unknown`: the check verifies the restored tail (the last events' hashes link and the head is in the journal's history or the kept chain) before it trusts any witness lookup | none |

**Every permanent refusal has an exit, and it is a person's.** Each refusal names what it lacks.
The exits, none needing a mark. Where the journal itself is what is refused, the second comes
first: no erasure is made that the journal cannot record.

- **erase by hand with the existing commands**, person-attributed (`phi erase`, `notes erase`,
  `written round close`): for a note leaf only the export shows, every live note of that decision
  older than the leaf; for a lost tag key, every live candidate of the subjects the export names;
  for an `erasures_incomplete` leaf, its subject. Each is chained under the person's name as
  today;
- **acknowledge**: `mendari recovery erasures --acknowledge <state> --by <person>` appends
  an `acknowledged` entry to the journal's new generation (the person's id as a tag, the state
  and the digest of what was listed), which lifts that refusal for that generation. The
  acknowledgement is outside the chain: a chained, person-attributed acknowledgement needs a kind
  and therefore the mark after `/6` (owner's decision 13). Where the journal itself is the thing
  lost (custodian gone for good), the acknowledgement re-enrols: a new generation from a
  verified backup, ADR-0040 step 1, with what could not be established reported.

## Departures from ADR-0040

ADR-0042 is a profile of ADR-0040 section 3. Where it does less, it says so and names when the
rest comes:

| ADR-0040 asks | This design | When the rest comes |
|---|---|---|
| A `recovery_ops` witness row in the same write (step 3), which answers committed or aborted without guessing | None (a table needs a mark). Committed is found from the event by the intent's targets; aborted is proven only in-process (`aborted`); a crash between prepare and commit is read restrictively | The mark that carries ADR-0040's recovery tables |
| The generation recorded in each store under the writer fence (step 1) | A `settings` row, `recovery.enrolment`, unfenced: an older release ignores it | The same mark, which fences it |
| External confirmation before success on a destructive operation (step 4) | Kept: the erase answer waits for `committed`, else `503` `committed_unconfirmed` | Now |
| Hold, then reconcile (Recovery, step 4) | Kept at the site (the step runs after `hold` and `sessions`). On the hosted deployment the request gate's refusal stands in for the hold: nothing is served while the jobs function re-applies | A hosted hold, when ADR-0040's controller exists |
| The controller alone appends after a seal | Kept: one controller, by the custodian's conditional seal | Now |
| One inventory of protected operations, all restrictions | Erasures only; revocations, holds, denials and spent operations stay on the operator's list | ADR-0040's keeper |

## Marks

**None of this raises the engine's mark, and none of it rides `/6`.**

- The journal is outside the database: no table.
- Re-application chains `input.erased`, `note.erased`, `input.purged`, `written.erased` and
  `written.round_closed` with keys they already have and values their stored contracts already
  allow (`tests/contracts/stored/engine/*.schema.json`: `input.erased` `reason` in `error`,
  `request`; `erased_by` text; `written.erased` `reason` `retention`). Reserving `mendari:restore`
  is a validation change. ADR-0028's rule covers tables, kinds and keys; the re-application adds
  none.
- The `recovery.enrolment` setting is a row of an existing table. The pin
  (`tests/pins/mendari-engine-5.json`) records the schema, kinds, payload values and documents,
  not settings names; the build checks that against the pin test, and if a settings name counts,
  the row rides the next mark and enrolment waits for it.
- Detection reads; readiness states are not stored.

So the build can land before, with or after `/6`, and should not wait for it. Three things would
need the mark after `/6`, and this plan does not propose them:

- an event that names the erasure it re-applies (a `restores` key, or a kind of its own), which
  an auditor might prefer to `erased_by: mendari:restore`;
- a chained, person-attributed acknowledgement of a refusal that cannot otherwise lift;
- ADR-0040's `recovery_ops` witness row and the generation recorded in each store under the
  fence, which is what would let the database itself refuse an older release that ignores the
  journal. Until then, **an older release opening a restored store serves what was erased**: only
  the operator's choice of image prevents it. A new `written.erased` reason (to erase a round's
  bodies without re-closing it) would need a mark too.

## Statement 6 and statement 9

- The log's export already holds, outside the database, each erasure's kind, subject and time.
  The journal adds tags, and keyed facts recoverable only with the tag key; nothing in clear
  beyond what the draft already holds (entry types, positions, digests). It does reveal one thing
  the export does not, to anyone who reads the journal: how many rows each retention batch
  erased (its count of tags). That is listed for the owner with decision 11.
- Statement 9 wants independent recovery records and an archive off the machine. The journal's
  custodian on a second host is the first independent recovery record that exists; its rows in
  row 9 change from "No keeper or journal exists" to the erasure lane only, with the keeper,
  holds, revocations and effects still open.

## Tests to write first

All on SQLite and Postgres, synthetic data only (the fixture agents' cases), in a new
`tests/test_erasure_restore.py` unless named. Each restore is made the ways the current witness
makes it (SQLite's backup API, a copy of a stopped engine's files, `pg_dump`/`pg_restore`) and,
for the site, the Docker rehearsal.

| # | Case | Expected |
|---|---|---|
| 1 | Backup; erase an input on request; restore | Detected (`erasures_pending`); `audit verify` passes before re-applying (as today) |
| 2 | Then re-apply | The input and its notes are gone (`inspect_store` finds neither canary); one `input.erased` and its `note.erased` chained with `erased_by: mendari:restore` and the original `reason`; `verify(notes=True)` passes, `erased` counted |
| 3 | Re-apply again | No event chained, the chain's head unchanged, no row changed |
| 4 | The same for one note, a held text, an action's arguments, a round's close, and a retention run | Each erased; a closed round's report hashes the grades the restored store holds |
| 5 | Backup taken **after** the erasure | Nothing detected; nothing chained |
| 6 | Layer 1, a purge with a backlog of three batches: the kept store's item rows decide | Exactly the kept store's erased items erased, none created after the purge's instant; no window |
| 7 | Layer 1's anchor: the restored store has `log.reopened` after the anchor; the command run twice after a cut | The common prefix found; no refusal; the second run changes nothing |
| 8 | The site's restore with its kept database | The step `erasures` runs after `sessions`, its events after `sessions.ended`; `next_step` accepts them and the checkpoint is at the suffix's last event; `restore --resume` cut at that step resumes and changes nothing more; a plan staged as `site-restore/3` resumes without the step (`tests/test_site_recovery.py`, offline; `tests/test_upgrade_rehearsal.py` with Docker) |
| 9 | `next_step` given an event after `sessions.ended` that is not an expected re-application (another kind, another subject, `erased_by` a person) | Refused, "unexpected event after the restore point" |
| 10 | `rollback --restore` with an erasure after its backup | Nothing re-applied automatically; the final message lists the erasures to repeat with the older image (as today) |
| 11 | The kept database is not the restored one's later history (another database) | Refused: no common prefix |
| 12 | A person's `--by mendari:restore` | Refused by `phi erase`, `notes erase`, `written round close` and the route |
| 13 | A store found behind: every route that can disclose an input, a note, a held text, arguments, a grading body, an export, a FHIR `Task` | `503` with the state's code before any store read; liveness answers; after re-application the same instance serves without a restart |
| 14 | Warm instance: a Postgres store restored in place (an earlier `pg_dump` restored over the database the running engine uses) | Within `READY_SECONDS` of the next request the instance is refused (rule 5); served again only after re-application |
| 15 | Lock | No journal I/O and no new statement under the chain's lock; round trips under the lock unchanged (`tests/test_round_trips.py`, the lock ratchet) |
| 16 | High-water witness: E1 at seq 100 confirmed late, E2 at seq 101 confirmed first; backup at seq 100 | Found behind (E2 missing); E2 re-applied |
| 17 | Second restore after a re-application (forked chain): a backup older than the first restore | The new generation's witnesses and start anchor decide; the carried-forward erasures re-applied once more; one that finds nothing live has a `state:` witness |
| 18 | Scope: an erase request for another organization's decision; one refused under the lock | Refused before prepare, no intent; the refused-under-lock one has `aborted`, and detection never reads it as behind |
| 19 | An input intent at `T`; a note created on the decision after `T` and before the lock | That note is not erased by the request, nor by the re-application |
| 20 | A purge cut between its second and third batch; restore to before it | Only the two prepared batches re-applied |
| 21 | Prepared, commit never made (process killed in between) | Unresolved after `ERASE_PREPARED_S`; re-applied on restore (the restrictive reading), and counted as such |
| 22 | Confirmation lost after the commit | The erase answers `503` `committed_unconfirmed`; the worker confirms; detection still exact |
| 23 | Journal batch altered; tail cut; other deployment's journal; stale custodian mark; journal deleted with an enrolment row in the store; journal settings removed | Refused (`erasures_unknown`); never read as empty |
| 24 | Journal tail cut, with the log's export ahead and holding the cut erasure's leaf | `erasures_incomplete`; erasing the subject by hand and acknowledging lifts it |
| 25 | Journal unreachable at erase time | The erasure refused (`503`), nothing erased, nothing chained |
| 26 | A round's re-close refused (`laxer_floors`) | That round's grading routes refused alone; the rest serves |
| 27 | A snapshot of the host taking the database, `backups/log` and a same-host custodian back together; the same with the custodian on another host | Same host: nothing detected, the erasure resurrected (the documented weakness, owner's decision 3); other host: found behind and re-applied |
| 28 | A torn copy of a running SQLite store (the file copied mid-write) | Refused (`erasures_unknown`) or the open fails; never served as a prefix |
| 29 | Carry-forward with a restore horizon later than an erasure | That erasure not carried into the next generation |
| 30 | Two hosted jobs turns sealing at once | One seal accepted; the other process re-applies nothing and stays refused until the state lifts |
| 31 | Canaries in input, note, held text, arguments, grading body | None in the journal's bytes, a log line, a span or a metric of the re-application (`tests/test_telemetry_canary.py` style); no reason or retention days in clear in the journal |

Existing tests that change: `tests/test_data_lifetime_media.py::test_retained_restore` (the
observation becomes `covered`, with the re-application in place of the operator's erasure),
`tests/test_recovery_inventory.py` (the erasure kinds classified as journaled),
`tests/test_recovery_journal_format.py` and the vectors (the draft's additions),
`tests/test_restore.py::test_the_runbook_shows_the_commands_the_restore_test_runs`,
`tests/test_site_recovery.py` (the new step and tag), `tests/test_packaging.py` (passes with the
ADR's nav line, added in the commit that adds the ADR).

## Build steps and the files each touches

0. **This page and ADR-0042**, with the ADR's line in `mkdocs.yml`'s nav (the site builds
   `strict`, and `tests/test_packaging.py:121-130` requires every ADR in it).
1. **Re-application from a kept database (layer 1), no new store.** `core/recovery/erasures.py`
   (new: the common prefix, the kept rows' state, re-application by the rule above),
   `core/audit/_retention.py` (restricted erasure of named targets; the reserved identity),
   `core/written.py` (close by `mendari:restore`; "already closed" counted as done), `cli.py`
   (`mendari recovery erasures --check | --apply --from [--anchor] [--json]`),
   `server/audit_routes.py` (the reserved identity), tests 1 to 7, 11, 12. Docs:
   `docs/operations/incident-runbook.md` (step 3 for erasures becomes the command),
   `docs/deploying-with-phi.md`.
2. **The site's step** (after the other workflow merges): `deploy/site/restore.py` (`STEPS` gains
   `erasures` after `sessions`; `next_step` verifies the re-application suffix against the kept
   database through the command's `--check --json`; `check_files` by `STEPS.index("hold")`; the
   checkpoint against the suffix's last event; the plan's tag `site-restore/4`, older tags
   resumed with their own steps), `deploy/site/mendari-site` (`continue_restore` runs the step;
   the last message no longer asks a person to erase again; the rollback's message says the
   rollback is still the operator's), `tests/test_site_recovery.py`,
   `tests/test_upgrade_rehearsal.py`, `docs/guides/install-at-your-site.md`. Tests 8 to 10.
3. **Detection and refusal (layers 2 and 3's check)**: `core/recovery/erasures.py` (behind or
   not; rule 5's head-regression check), `server/readiness.py` (the three states, which lift),
   the request gate in `server/app.py` (refusal before any route reads the store; the narrower
   per-round refusal), `server/health_routes.py` and `server/system.py` (what the System view
   says), the server's startup, `core/log/` (the export's size and origin against the
   database's), tests 1, 5, 13, 14, 26, 28.
4. **The journal's erasure lane**: the draft's additions first
   (`notes/plans/e6-recovery-journal-format.md`, `scripts/journal_vectors.py`,
   `tests/vectors/recovery-journal/`, `tests/support/recovery_journal_format.py`), then, once
   ADR-0040 and ADR-0042 are accepted, the format moves to `src/` (`core/recovery/journal.py`,
   `core/recovery/custodian.py` with a folder adapter and an S3 adapter that requires Object
   Lock, `core/recovery/tags.py`), the settings (`settings.py`, `install.py`'s check,
   `docs/deploying-with-phi.md`'s table), the enrolment row, the scoped read, prepare, confirm
   and abort around each erasure path (`_retention.py`, `written.py`), the confirmer, the seal,
   carry-forward and its pruning (`deploy/site/jobs.sh` reports the restore horizon), the
   acknowledgement, tests 15 to 25, 27, 29, 31.
5. **Hosted**: the S3 custodian in the private bucket, the first-request check, re-application in
   the jobs function, tests 14 and 30 against a disposable bucket prefix. Waits for the owner's
   provisioning.
6. **Evidence**: `notes/plans/e7-data-lifetime.md` (the `restore` row and "Claims left open"),
   `docs/engineering-standard.md` rows 9 and 11.

## Decisions that are the owner's

1. **What "refused" means for a store whose erasures are pending or cannot be established**:
   refuse every request but health, readiness, sign-in and the System view's status (proposed),
   or gate only the routes that disclose an erased kind of item and serve the rest with
   automation held.
2. **An erasure while the journal's custodian is unreachable**: refuse it (proposed, ADR-0040), or
   erase, keep a local record, alert, and send it when the custodian returns, accepting that a
   restore in between brings the item back.
3. **The site's custodian**: a second host only (ADR-0040), or also a folder on the same host as a
   reported, weaker profile that covers a restore of the database but not the machine's loss
   **nor a snapshot of the host**, which takes the database, `backups/log` and the custodian back
   together (test 27).
4. **The hosted journal**: provisioning a private bucket with Object Lock in compliance mode in a
   separate account (spending, credentials), or an interim custodian of the same hosting account,
   which survives a Neon restore and an operator's mistake but not an insider.
5. **An intent with no resolution**: re-applied (proposed, ADR-0040's restrictive reading), which
   may erase on a restored copy something whose erasure was answered with an error.
6. **Before enrolment, a note erasure the log's export alone shows**: list it for a person
   (proposed), or erase every live note of that decision older than the leaf (over-erasure).
7. **Automatic re-application** inside `restore` and `recover`, and by the hosted jobs function
   on detection (proposed, statement 9: no step by hand), or a command a person runs while the
   store is refused. (`rollback --restore` cannot until the predecessor carries the command.)
8. **How a re-application is named**: `erased_by: mendari:restore` with no mark (proposed), or a
   key naming the original erasure, on the mark after `/6`.
9. **Enrolling production**, which writes to production's settings and starts a new dependency.
10. **Re-closing a round after a restore**: re-close it under `mendari:restore` and publish a new
    report from the grades the restored history holds (proposed; it can change whether the
    judge's figure is validated or withheld, ADR-0025), or leave the round refused until a person
    closes it, or erase its bodies without closing it (a new `written.erased` reason: a mark).
11. **What the journal holds about an erasure beyond its targets**: the reason and retention days
    as a keyed member recoverable only with the tag key (proposed), not at all (re-applied events
    then cannot carry the original reason, and `input.erased` requires one), or in clear. And
    whether a retention batch's count of tags may be visible to a reader of the journal.
12. **An input erasure's scope**: the input and the notes created at or before the request
    (proposed, exact for the journal), or every note found under the lock, as today, which leaves
    a note created in between unrecorded.
13. **Acknowledging a refusal that cannot otherwise lift**: an `acknowledged` journal entry by a
    named person (proposed, no mark), or a chained acknowledgement (a kind: the mark after `/6`).

## What stays open

- **The backups themselves.** Re-application acts on a restored store. A dump, a base backup of
  the continuous archive, Neon's history and an export at rest still hold the erased bytes until
  they expire. Row 9's "bound how long an erased input stays in the archive" is not touched here.
- **A restore read outside Mendari** (`pg_restore` then `psql`, a SQLite file opened by another
  tool): nothing can apply an erasure to a copy Mendari never opens.
- **An older release** opening a restored store ignores the journal and the enrolment row until a
  mark fences it, and accepts `mendari:restore` as a person's name.
- **`rollback --restore`** stays the operator's until the predecessor release carries the
  command.
- **A keyed erase retried after a restore**: its idempotency key may be gone with the suffix; the
  retry then answers "nothing to erase" instead of replaying the first answer (ADR-0040, "Keyed
  request ... Preserve spent operation identities").
- **Everything else a restore undoes**: revoked keys and clients, removed memberships, holds,
  denied releases, spent operations. The journal's lane is built for erasures first; the same
  rule (a restriction prepared before, re-applied after) is ADR-0040's for the rest, and the site's
  last message still asks a person to repeat those.
- **Clock skew**: an input intent's `T` is the preparing process's clock and a note's
  `created_at` the writing instance's; across hosted instances a skew moves the boundary of
  decision 12 by that much.
- **Measurements**: the custodian's append latency, the cold-start cost on the hosted deployment,
  rule 5's cost, the journal's growth and the lane's limit within a restore horizon are estimates
  above until measured.
- **The registry**: no erasure path there today; nothing here covers `hub_events`.

## Answers to the review

The review of `577f1418` (base `23cf6552`), finding by finding:

| Finding | Answer | Where |
|---|---|---|
| Must 1, the site step breaks `next_step` | Moved after `sessions`, before `checkpoint`; `next_step` verifies the suffix against the kept database; `check_files` by name; tag `site-restore/4`; `restore.py` named in build step 2 | *The site's step* |
| Must 2, `rollback --restore` cannot re-apply | Agreed; it stays the operator's until the predecessor carries the command; plan and ADR corrected | *Layer 1 and the rollback* |
| Must 3, readiness `503` does not stop serving | Refusal at the request gate; the states lift; readiness's docstring changes | *What "refused" means* |
| Must 4, warm hosted instances | Rule 5, the head-regression check, at most every `READY_SECONDS` | *Detecting a restore* |
| Must 5, steady-state detection | Maximum by `seq` over the current generation, `seq` in `committed`; the next generation's anchor and `state:` witnesses | *Detecting a restore* |
| Must 6, intent before targets and scope | Scoped non-locking read first; an input intent means the input and notes created at or before `T`; purge intents per batch with their rows; `aborted` where proven | *Writing the journal's erasure lane* |
| Must 7, the commit is red | The ADR's nav line added in the same commit | `mkdocs.yml` |
| Should 1, departures not stated | Listed, each with when the rest comes; the enrolment row against the silent downgrade | *Departures from ADR-0040*, *When the record is missing* |
| Should 2, journal deleted | Enrolment row in the store; Object Lock required for the S3 adapter; the folder adapter a weaker profile | *When the record is missing* |
| Should 3, `reason` in the journal | Taken out of the clear; a keyed member proposed; flagged for the owner; the false claim withdrawn | *Draft changes*, decision 11 |
| Should 4, layer 1 inexact for `written.erased` | Layer 1 reads the kept rows' state; the window and the "few ms" claim removed | *Layer 1* |
| Should 5, layer 1's anchor | The restore's anchor at a site, else the longest common prefix | *Layer 1* |
| Should 6, re-closing a round | Flagged as decision 10; a refused re-close refuses that round alone | *Re-applying*, decision 10 |
| Should 7, permanent refusals | Exits by existing person-attributed erasures and an `acknowledged` entry; a chained one flagged | *When the record is missing*, decision 13 |
| Should 8, "exact" for retention | Per-batch intents with their rows; a cut run re-applies only what it prepared | *Writing the journal's erasure lane* |
| Should 9, concurrency | One controller by the conditional seal; liveness read in the exclusive session; "already closed" is done; hosted re-application in the jobs function, paged | *Re-applying* |
| Should 10, carry-forward grows | Pruned by the restore horizon | *Writing the journal's erasure lane* |
| Should 11, missing restore methods | A snapshot of the host (test 27, decision 3); a torn SQLite copy (test 28) | *Tests*, *When the record is missing* |
| Nit 1 | `test_covered_restore` cited in `tests/test_data_lifetime_media.py` | *What exists* |
| Nit 2 | `server/readiness.py` in build step 3 | *Build steps* |
| Nit 3 | The ADR's decisions phrased as proposed defaults where the owner decides | ADR-0042 |
| Nit 4 | An older release accepts `mendari:restore`; the `writer` mark tells them apart | *Re-applying* |
| Nit 5 | `last_purge` shows an older run after a restore; the System view says so | *Re-applying* |
