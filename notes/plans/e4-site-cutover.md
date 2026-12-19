# E4 retry cutover on one machine

The [predecessor trial](e4-predecessor.md) found that 0.5.0 can release
a newer reservation without chaining an event. The [site wrapper](../../deploy/site/mendari-site)
uses each image's installed release to distinguish 0.5.0 and earlier from
0.5.1 and later. It checks both actual store marks separately. An absent
registry stays absent. Two compatible builds on the same side still switch
in place.

* **Forward.** Check the running engine against its recorded image. The
  pending upgrade records the intended drain before stopping
  writers. Until a stopped dump is pinned, resume can repeat the drain and
  take a new dump. Once pinned, the first verified file and checksum are
  required, including after a lost reply or image change. A same-mark switch
  needs no explicit migration. Check the running image and readiness again
  after startup. An uncertain start may have admitted work.
* **Back.** Never run the older reader on later retry records. Require an
  explicit restore of the matching pre-upgrade dump. The pending restore
  covers the reverse drain, a separate stopped copy of the newer database,
  and the transition to the staged restore. Verify both dumps, preserve
  the newer database and confirm the automation hold, session invalidation
  and checkpoint before startup. Refuse the newer copy on an old reader
  by name and recorded digest. Signed or uncertain registry history requires
  forward repair. Resume can retire a declined pre-swap intent only after
  confirming the signed original.
* **Limits.** Compose status and database client checks are observations.
  The [operator](../../docs/guides/install-at-your-site.md#upgrades) must
  isolate traffic and outside writers and reconcile requests, effects, paid
  job claims and temporary uploads before reopening. Keep the input hash key.
  A dump read through to the end still needs a restore rehearsal.

Offline checks use a single pytest process, disposable shell doubles and
SQLite. Real image and Compose behavior, PostgreSQL connections and prepared
transactions, dump recovery, process or host failure, external queue isolation
and independent signed-history verification remain live gates.

## Inventory after the drain

The command in 0.5.2 used the dashboard's recent-event window. A start
without a receipt followed by more than 500 proposals fell out of that
window. The command returned success even with `--strict`. In the working
tree the operator scan walks all action events in decision and sequence
order in one snapshot per store. Only the dashboard keeps the event limit.

Use [cutover mode](../../docs/operations/upgrades.md#listing-what-is-outstanding)
with a reader that supports it. It includes fresh actions and reports
unknown outcomes separately until the runner records a definite result.
An unmatched start or receipt is an inventory error. The tests force
single-event pages and commit a receipt during the scan on SQLite, direct
Postgres and PgBouncer. The first scan still reports the start and the
next sees the receipt. An empty scan cannot establish writer exclusion,
reconcile external effects or attest to any deployed database.

## Rehearsal with the exact images

For the published upgrade, check out the new release tag while it still names
its predecessor, and use the engine index digest from the release workflow's
`verify-release` job. Both the engine image and its predecessor must have
signatures and attestations for their own tags and commits. An empty or changed
digest stops the run. Without the variable the rehearsal builds a local candidate.

```sh
: "${ENGINE_INDEX:?set this to the published engine index digest, including sha256:}"
MENDARI_REHEARSAL_REPORT="$(mktemp)" && export MENDARI_REHEARSAL_REPORT
MENDARI_SITE_E2E=1 MENDARI_REHEARSAL_DIGEST="$ENGINE_INDEX" \
  uv run --frozen pytest tests/test_upgrade_rehearsal.py -n0 -p no:cacheprovider
```

### Published 0.5.2 images

On 16 December 2026 the four tests passed in 294.82 seconds on an arm64
Mac with a disposable Compose project and synthetic work. The checkout
was the unmodified `v0.5.2` tag. Cosign 3.1.6 checked both engine indexes
against their own release workflows, tags and commits before the upgrade.

| Signed engine | Commit | Index digest |
| --- | --- | --- |
| [0.5.1](https://github.com/mendari-hq/mendari/actions/runs/49236445154) | `f5a3b8fc` | `sha256:3e33b983f935531764ea5adf800a4f71a4d71e96b7272d851e9c45c6ab3709f0` |
| [0.5.2](https://github.com/mendari-hq/mendari/actions/runs/49776946310) | `78deca90` | `sha256:62e0c1aac34c8ad82e5fc295f3532854da68077bb197d9d625b521cfa58cacc5` |

The upgrade interrupted access for 2.9 seconds and rollback for 3.7 seconds
on this machine. The trail verified at 60 events after the upgrade and
111 after rollback. The held state, work from both engines, pending reviews
and keyed replies survived. The site refused a chained write from an older
writer. Both published engines use `/5`.

A fresh site recovered after cuts before and after backup, before and
after recording the new image, after recording rollback and after requesting
startup. Its trail verified at 88 events. These tests covered an engine site
without a registry. The database needed no migration or restore. To reproduce
this specific two-image test, use the tag's original pin and supply the
0.5.2 index above. The development branch now starts from 0.6.0.

### Local 0.5.2 candidate

On 2026-12-16 UTC the four tests passed in 318 seconds on an arm64 Mac.
The starting image was the published 0.5.1 index pinned below, checked with
cosign 3.1.6 against its release tag and commit. The locally built candidate
at `69f226b9` had digest
`sha256:cdc20b6b8186d48aeff6fe8d786efb0896b56633b18cd24b07440eb01164f292`.

The site kept engine mark `/5` throughout. The front was unavailable for
3.7 seconds during the upgrade and 3.7 seconds during rollback. Both versions'
work survived. The trail verified at 60 events after the upgrade and at 111
after rollback. A second site recovered through six interruptions, before and
after backup, before and after recording the new image, after recording the
rollback image and after requesting startup. Its trail verified at 88 events.
These observations are specific to the test machine. This run had no registry
store, migration or restore, and used a local candidate image.

### Earlier local candidate

`tests/test_upgrade_rehearsal.py`, as it stands up to the tag `v0.5.2`, ran the
wrapper with Docker from the published images to the tree's build and back.
At the tag `v0.6.0` it rehearses the raise from `/5` to `/6` instead
([the plan](e6-engine-6.md), batch 7). Since 0.6.0 is the pinned predecessor it goes from 0.6.0
to the tree's build and back, at the same marks (batch 8).
It is opt-in (`MENDARI_SITE_E2E=1`) and no CI job runs it. Run of 2026-12-14
(US Eastern), one arm64 Mac under other load, synthetic work, all five tests
passed in 18.6 minutes. The rehearsal then started from the sole published
baseline. The results for the earlier releases below are historical.

| Image | Digest |
|---|---|
| 0.5.0 | `sha256:de70587fa1bd5dd918438b399160bc6426c24169f173b0fcb5be5230cb718931` |
| 0.5.1 | `sha256:3e33b983f935531764ea5adf800a4f71a4d71e96b7272d851e9c45c6ab3709f0` |
| Candidate (local, reports 0.5.1) | `sha256:d6430778015ea7f2f2e569fd02050238a7fe00ae1bbb6f81cfe7d25da0e3d0de` |

Each published digest is the one its tag serves with no sign-in. cosign 3.1.6
verified the signature and provenance on both for `release.yml` at that tag.
That check is a test of its own, skipped with its reason where cosign is not
installed.

| Transition | Marks | Front down | Refused | Result |
|---|---|---|---|---|
| 0.5.1 to candidate | engine `/5` | 3.7 s | A chained write naming `/4` | In place. The candidate serves and extends 0.5.1's work. |
| Candidate to 0.5.1 | engine `/5` | 3.5 s | The same | No restore. 0.5.1 serves both sets of work and writes more. |
| 0.5.0 to candidate | engine `/5` | 51.0 s | Plain rollback, upgrade aimed at 0.5.0 | Drained, with a stopped backup. |
| Candidate to 0.5.0 | engine `/5` | 82.0 s | The newer dump, and a renamed copy of it | By restore. 0.5.0 serves its own work. |
| 0.5.0 with a registry to candidate, cut | engine `/5`, registry `/3` to `/4` | Not a figure (the checks between cuts are in it) | Start, fresh upgrade, rollback, backup, 0.5.0's registry write after the migration | Resumed to the end. One migration, one pinned backup, one opened registry log. |

After each switch the audit trail verified, the hold stood, the pending reviews
waited, and the Idempotency-Key returned its first decision without a new one.
No row of an older writer was kept. An earlier run the same evening measured
10.8 s and 12.0 s in place, 65.4 s forward and 71.2 s back: read the outages as
orders of magnitude.

**Going back to 0.5.0 does not carry the later work.** It stays in the kept
database, where the candidate verified its trail and exported both sets of
decisions, and in the `-after-0.5.0` dump.

**Cuts.** The command's process group was killed before and after the backup, the
migration and the image switch, and after the drain record, the finished record
and the start request. The first cut was in the command itself, each later one in
the resumption before it. In place, the command was run again instead.

**One defect found and fixed.** In place, a kill after `.env` named the new image
and before its start left the old image serving. The same command then refused,
and named no way on (`start` was one). It now starts the recorded image when the
image before it is the one running, both open the stores and both use the same retry
protocol. Any other mismatch is still refused.

Only that command finishes it. In the same state `upgrade --check`, an upgrade to
a third image and `rollback` still refuse, and name `./mendari-site start`. So does
a `rollback` in place run again after a cut at the same point: there a second
`rollback` would mean the newer image, so `start` is what finishes it.
The two rehearsals with cuts were run again with Docker on 2026-12-15 with these
cases and passed. The one across a migration also found the registry's mark still
written by the transaction of the cut command, so no resumption migrated again.

Not rehearsed here: a kill while a container is in the middle of its step, host
or Docker failure, a host with a signed registry, amd64, and a candidate with
another release number or a raised engine mark (a trial from 0.2.0 crossed one
until 2026-12-15; no test does with real images now).
