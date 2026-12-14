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
