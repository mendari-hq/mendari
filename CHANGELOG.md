# Changelog

Notable changes to Mendari, newest first. Each release has a section named by its version
(`## 0.1.0`), written before the release: the release workflow refuses a tag whose version has
no section, or whose section is not the newest. What is merged and not yet released is under
`## Unreleased`, which the workflow does not read: it takes its version's name at the release.
Changes to an agent are in the agent's own `CHANGELOG.md`.

## Unreleased

- **The console has the design of mendari.co and the Agent Hub**: their typefaces (Public Sans and
  IBM Plex Mono, served by Mendari itself), their colours in both themes, their mark, and their
  layout. So do the registry's screens, the developer page, the status page and the invitation
  page. In charts a series is indigo, so that green still means automated.
- **The console draws counts as cases.** Outcomes are a dial with one spoke a decision, the days
  one tile a decision, and critical cases one square a case, a missed one hollow. Configurations
  are compared on one scale, each share with its interval; the weekly trend and the threshold
  sweep shade theirs, and the calibration plot shows how far each bin was overconfident. Every
  figure is still written as k of n. Once an agent has decided, its overview starts with its
  figures and the adoption path follows them.
- **Fixed: a role claim that is an object gave its names as roles.** An identity provider that
  sends `{"admin": false}` made that person an administrator. The role claim
  (`MENDARI_OIDC_ROLE_CLAIM`) is now read only as a text or a list, and any other shape gives no
  role. A provider that sends roles as an object must be set to send a list, or nobody whose roles
  come from it can sign in.
- **Fixed: a FHIR search that said it had another page without its address was read as whole.**
  Such a page is now refused as `not_r4`, as other malformed pages are, and so is one whose
  `entry` or `link` is anything but a list: a decision abstains rather than read a record cut
  short, and any other search Mendari makes fails rather than show a part.
- **Fixed: a list an EHR sent cut short was read as whole.** A CDS Hooks prefetch search with a
  `next` link is only its first page, and the decision was made on that page alone. The decision
  now abstains (`could not read <key>: not_fetched`) and a person decides; where the agent cannot
  do without what that search holds, the input is refused, as when a read fails. Mendari does not
  read the other pages: an EHR that pages its prefetch should send every entry, or leave the key
  out, and Mendari then reads the whole list from `fhirServer`.
- **Fixed: `fhir/decide` and `$decide` read a search's first page as the whole record.** Sent a
  search Bundle with a `next` link, both decided on that page alone, and so did `mendari decide
  --fhir`. The decision now abstains (`could not read record: not_fetched`, or the agent's own
  prefetch key in place of `record`) and a person decides. Send every entry, in a Bundle without
  the `next` link. A CDS Hooks request with such a page under a key the agent does not declare
  abstains too.
- **An order hook says when it was not sent every order.** A `draftOrders` Bundle with a `next`
  link is only part of the orders being signed. Mendari decided those it was sent and said nothing
  of the others. It still decides them, and a last card now warns that not every order was checked.
- **On premises, the database's password may hold any character.** `deploy/onprem` gives it beside
  the database's address, where one with `@`, `/` or `%` broke the address. Take the new
  `docker-compose.yml`. The password itself does not change, unless `.env` holds it
  percent-encoded (`p%40ss`) to get round this: write it there as it is (`p@ss`).
- **Kubernetes: the pods hold no service account token and run under the runtime's default
  seccomp profile.** Apply `deploy/kubernetes/mendari.yaml` again.
- **Fixed: a Bulk FHIR dataset could put another person's records in a patient's case.**
  `mendari bulk dataset` read an absolute reference to a patient (`https://other.example/fhir/Patient/1`)
  as the patient of that id in the export. Such a resource is now left out and counted (`other
  server`). `mendari bulk export` records the server it read beside its files; for files that came
  another way and name their patient by an absolute URL, say which server with `--fhir-base`.
- **A Bulk FHIR export lands whole, in a folder of its own.** `mendari bulk export` refuses a
  folder that already holds anything, where it mixed the new files with the old. One that fails
  leaves no file behind, and what a killed one leaves is never read as an export.
- **What `mendari bulk dataset` writes says it is a site's cases** (`attributes.built_by`).
  `mendari archive build`, `mendari push` and a registry refuse an agent that holds one, as they
  refuse a feedback export. A dataset built before has no mark: build it again, or keep it outside
  the agent's folder.
- **Kubernetes: the daily job's container can gain no privilege**, as the engine's cannot. Apply
  `deploy/kubernetes/mendari.yaml` again.

- **What was erased after a backup is erased again after its restore
  ([ADR-0042](docs/decisions/ADR-0042-erasures-survive-a-restore.md)).** A restored backup
  holds again what was erased since it was made, and its audit trail verifies. `mendari
  recovery erasures --apply --db <restored> --from <the database it replaced>` finds the last
  event both hold and erases again every input, note and graded text the restored one still
  keeps and the other erased, with the same reason, chained as `mendari:restore`. `--check`
  only counts. A second run changes nothing. An event that names an item is enough, also where the
  replaced database has since lost the row, or is damaged; where its audit trail cannot be read,
  the site's restore ends and says that what was erased is back. It says when the database given with `--from` was itself
  put back, and so does the site's restore, `recover` after a lost database included: what was
  erased after the backup can then be in neither. An item the replaced database lost with no event
  that says it was erased comes back, and is listed, as is a grading round of whose texts it only
  says how many retention erased. No one may use `mendari:restore` as a name.
  The one-machine install's `restore` and `recover` do it themselves before they start anything,
  under the hold and before the restore's checkpoint, and can be resumed in the middle of it.
  `rollback --restore` still prints what to erase again by hand: the older image has no such
  command, and any restore on such a release says that nothing was erased again. A restore staged by an earlier copy of the scripts resumes with the steps it had.

- **A recovery journal, off unless configured, records each erasure on a second machine before
  it is made.** `mendari recovery custodian` keeps it there, over TLS and behind a token; the
  engine signs it and writes tags, never an id, a name or a text. Once a store is enrolled
  (`mendari recovery enrol`, with the engine stopped) an erasure the custodian did not take is
  refused and nothing is erased, as is one not made within 120 s of its record. A grading round's
  close is recorded once its report is made, however long that takes.
  `mendari recovery erasures --check` and `--apply` then need no `--from`: a restored
  database is known by an event the journal names and it lacks, and what was erased is
  erased again from the journal alone. A journal that is missing, altered, of an older
  generation than the store's or unreachable is an error, never "nothing was erased"; a person can
  end one that is lost for good (`--acknowledge CODE --by WHO`), which the new journal records. A
  backup from before that is known for one, with the same keys too: it is erased again from what the
  new journal has, and said to be from before it. An
  older copy of the custodian's folder put back within one generation is not noticed
  ([what that loses](docs/guides/install-at-your-site.md#a-recovery-journal-on-another-machine)).
  A store that is not enrolled is refused too where the settings name a journal and its custodian has
  none, since it may be a backup from before the enrolment: enrol it before you start its engine.
  Once the journal is lost, acknowledge that first and erase by hand after it: until then every
  erasure is refused ([the order](docs/operations/incident-runbook.md#backup-and-restore)). What was
  erased between a backup and the enrolment is in no journal, and `--check`, `--apply` and the
  site's restore say when a backup is that old. One older than
  `MENDARI_RECOVERY_HORIZON_DAYS` is recovered whole too, from the journal's earlier generations. `./mendari-site` says so too when the engine is up and
  answers nothing because of the journal, and when a rollback goes to a release that keeps none.
  While a restored
  database still holds what was erased, or while nobody can tell, its engine answers `503` to
  everything but health, readiness, sign-in and the System view's checks, and readiness says
  `erasures_pending` or `erasures_unknown`; it serves again by itself once the erasures are
  made. That holds for a database put back under a running engine too: at most every 5 s each
  engine looks whether the last event it read, and the last one it knows the journal to name, are
  still there, and asks the journal. With the custodian away, an erasure another process made
  since the engine last asked is the one case it cannot see until the custodian answers. On the
  one-machine install `restore` and `recover` ask the journal themselves, `./mendari-site status`
  and the System view say when its custodian does not answer (readiness: `checks.journal`), `status`
  says when the release running keeps no journal, and the jobs name the custodian where it is why
  nothing is erased. An enrolment is for good: the database refuses an erasure to a process
  that has no journal's settings, and the one way to leave a custodian is another custodian. One
  database has the journal at a time: recovering a copy takes it, and the same command on the
  original takes it back. Only the custodian's own answer counts, not a proxy's page
  ([how to set one up](docs/guides/install-at-your-site.md#a-recovery-journal-on-another-machine)).
  A note that retention erases because its decision's input went is recorded as any other. What
  retention empties with no event (an improvement dataset holding an erased input, an ended
  invitation's address) is in no journal: the next retention run on the restored database
  empties it again, and `--apply` says so.
  There is no custodian for the hosted deployment yet. Six settings (`MENDARI_RECOVERY_*`,
  [every setting](docs/deploying-with-phi.md)). With none of them set, and no store enrolled,
  an erasure and every request do what they did.
- **An action whose text was erased before its review can no longer be released.** A held
  action's name and arguments can be erased while it waits: on request, by retention, or with
  its decision's input. A reviewer could then still release it, by its name or, where its
  arguments are a menu, by confirming the label, with nobody able to read what it would do.
  Confirming the label now denies it with a new reason, `text_erased`, and a review that names
  it in `release_actions` is refused (`409`) before anything is recorded. The console shows
  why and offers no release. An override and a reviewer's own refusal keep their reasons, and
  an action whose text is never kept (PHI mode `hash`, an agent that keeps only hashes) is
  reviewed as before. The console, the API and `mendari phi erase` say, where a person erases,
  that the decision's waiting actions can then never be released. In the audit trail the denial
  is `not_named` with a new optional key, `text_erased: true`: 0.6.0 refuses a reason it does
  not know, and reads this one as `not_named`. No table, event kind or writer mark changes, and
  a release already recorded stands. In the review queue and the record, an action whose note
  is empty with no erasure in the trail is now `missing`, not `erased`. **While 0.6.0 runs
  beside this version on one database, a review sent to it still follows the old rule**: finish
  the rollout first.
- **A review releases nothing it kept that nobody can read.** The rule above was for an action
  whose text was erased. It now covers two more cases. (1) A held action whose text was kept and
  that this deployment cannot open: its PHI key is gone, an encrypted database is served under PHI
  mode `hash` or `off`, or its note was removed or changed in the database. A review that names it
  in `release_actions` is refused (`409`), and so is one that confirms the label without naming it
  in `deny_actions`: the text may open again once the key is back, and a review is final, so it is
  neither released nor denied unsaid. (2) A draft the agent wrote that was erased before its
  review, or that cannot be opened: `release` is refused (`409`) and `withhold` is taken. Nothing
  is recorded by a refusal, and its words say what to do. Text that is never kept (PHI mode
  `hash`, an agent that keeps only hashes) is reviewed as before. The queue and the record say
  `unreadable` for what was kept and cannot be opened, to whoever asks, where they said `sealed`,
  failed, or showed a note changed in the database. The same goes for a decision's input: it is
  withheld with `input_status: "unreadable"`, where one input under a lost key answered a signed-in
  reviewer `400` for the whole queue. Feedback lists and dataset exports still fail on one, so that
  no case is left out unsaid. A rating's note that does not open no longer fails them: each rating
  in an export now has `note_status`, which tells `unreadable` or `erased` from no note at all. A held text whose note is empty with no erasure in the trail is `missing`, not
  `erased`. The console offers no release for any of these, says why and what to do, and tells a screen
  reader what confirming still waits for. On an encrypted server without sign-in, where a kept text is
  `sealed` for everyone, a review can still release it: turn sign-in on. **If you confirm reviews over the
  API**, send `withhold` for a text that is `erased`, `unreadable` or `missing`. Nothing new is
  written to the audit trail and no writer mark changes; 0.6.0 beside this version still follows
  its own rule.
- **The log's second verifier checks an export in memory that does not follow its size.**
  `verify-dir` (`verifiers/log/`) reads a tile and a bundle at a time and keeps neither: a million
  leaves take 93 to 100 MiB at the peak, where they took 669 to 888, and ten million 193 to 220. It
  also takes less processor time. It still keeps 32 bytes for each tile of 256 leaves, and
  each organization's last leaf, each exported head and, on a registry's log, each recall. It
  gives the same answers and refuses the same first fault. Four test vectors are new: two faults in
  one log, where the check that comes first names the one to report.
- **The hosted log archive's runs no longer grow with its history.** Every run of
  the S3 export read the whole archive again, so its requests rose by 4 to 8 for
  each head ever published, and a run would have passed its time limit after a few
  months. A run now starts from the newest head this deployment verified, kept
  sealed in its own database, and reads what is new: 61 to 69 objects at 100 past
  heads and at 2,000. The whole archive is still read again, about 2,048 objects a
  run, in a check that begins every seven days and resumes where the last run
  stopped. The job's answer (`archive.full_check`) and the operator's checks say how
  old the last complete one is, and ask for attention past 30 days. A fault below
  the checkpoint is therefore found by that check, not by the next run; it stops
  signing and publishing until a check from the first head passes. Where S3 gives
  that check no answer, the next run asks again before it signs anything. An object
  S3 hides behind a delete marker, or serves without its lock or with another
  checksum, now alerts `log.untrusted`, not `log.failed`. The first run on
  an existing archive, or after the database lost the row, makes that check first
  and signs nothing until it ends, over several runs if it must. An archive put back
  to an earlier state is now refused. `mendari log rotate-key` works as before: run
  it once the export has caught up. No table, event or writer mark changes:
  [the full check](docs/operations/log-export.md#the-full-check).
- **Retention follows an erased input, and empties ended invitations.** Each retention run
  (the scheduled route and `mendari phi purge`) now also erases the notes still kept about a
  decision whose input was erased or purged, whatever their age (an action's arguments only
  once its decision no longer awaits a review), the improvement datasets that hold such an
  input, and the address of an invitation that ended more than 30 days ago. Each is counted in
  the answer (`later_notes`, `erased_datasets`, `invitation_addresses`), named when it fails,
  and leaves the rest of the run to go on. No table, event kind, payload key or writer mark
  changes: the last two chain no event. **The first run after the upgrade applies
  to what is already stored, and cannot be undone.** An improvement dataset it erased is listed
  as `erased`, and an invitation with an empty address.
- The docs say what is kept: the audit history and signed reports for at least six years, with
  no automatic deletion, a period a healthcare lawyer confirms before real patient data.
- **Turns between organizations (a trial, off by default).** With `MENDARI_TURNS` set, a busy
  organization's decisions wait their turn while another organization's run in the same
  process, so that the first does not slow the second. No decision is refused for want of a turn,
  each wait is bounded, and it never automates a decision. On a machine short of processor time it
  lowers what the process can do, and both organizations are then refused sooner.
  Unset, no organization is put before another: all share the next entry's limit. Its trial
  (`tests/support/org_isolation.py`) missed its 20% margin, so it stays off: a busy organization
  slowed the other's slowest decisions by a median of 1.28 times with it and 17.8 times without.
  See [Limits and quotas](docs/deploying-with-phi.md#4-limits-and-quotas).
- **A process works on 8 decisions at once, by default.** It still admits 32
  (`MENDARI_MAX_DECISIONS`), and the ones past 8 wait in their slots, 1 s at a time and 5 s a
  decision at most. A decision waiting for its agent does not count.
  - **What you see:** under overload, a refused request gets its `503` soon, on slow machines too.
    In the trial, refusals were too late in 26 of 126 runs without the limit and in none with it.
    `mendari.turns.waited`, `mendari.turns.wait_ms` and `mendari.turns.forced` count the waits.
    The wait as a decision starts is in the request's latency, not in the decision's recorded one.
    No decision's outcome changes, but for one case at `MENDARI_PROVIDER_DRAW_WIDTH=2` (1 by
    default): a wait beside a parallel call is taken from the time left for the next, which may
    then be cut sooner, and the decision goes to review. It is taken from the time left to
    record the decision too.
    Every organization the process serves shares the 8, so one's decisions can wait behind
    another's.
  - **What it costs:** at full load, 2 to 5% of the decisions a second (2% on one process beside its
    database, 5% on two processes with the database 5 ms away).
  - **To turn it off:** `MENDARI_DECISIONS_AT_WORK=0`, and restart. It is off already where
    `MENDARI_MAX_DECISIONS` is 0.
  - **To choose another number:** raise it where the database is far away and the processor idle, or
    where `mendari.turns.forced` counts more than a few. It is never more than
    `MENDARI_MAX_DECISIONS`, and a lower one there lowers this default with it.
    See [Limits and quotas](docs/deploying-with-phi.md#4-limits-and-quotas).
- **`mendari serve` names asyncio as its event loop.** It took uvloop wherever that was installed,
  which Mendari's own lockfile never does.
- **A failed evaluation job no longer repeats an error written for another reader.** The
  reason a job of the agent store failed is kept on its row and shown to everyone in the
  organization who may read the job, and it was the text of any error of Mendari's own, a
  provider's or a registry's included. It is now a sentence the agent store wrote, what is
  wrong in the agent's files, or the error's type with a provider's fixed code: `the job could
  not go on (ProviderError: not_configured)`. The same holds for a job that cannot be made, for
  a version's tests that cannot run and for two jobs that cannot be compared: what is wrong in
  the agent's files or the dataset, and why two runs are not comparable, are still said in full,
  and a provider that is not set up is named by its code, no longer with the setting it lacks.
  Likewise, a store version that does not load is
  refused with what is wrong in its files, or with the error's type alone. The reason a job
  already keeps is not changed. The other answers that code scanning named carried only
  Mendari's own sentences, and say the same words as before. No decision changes.

## 0.6.0

- **Each decision's record keeps what its policy decided from (`mendari-engine/6`).** A
  record is now `mendari.decision-record/2`: beside what it kept before, it holds
  `policy_replay`, the facts the policy read and the steps it took, as ordinals, codes,
  digests and numbers (no input text, and no identifier but the agent's digest), or an
  omission that says why there is none: `no_basis` for a record written with no capture,
  `bounds` where capture could not make one (past the format's limits, an interpreter whose
  arithmetic the reader has no profile for, facts that do not agree, or a defect). The
  member keeps every score to all 64 bits, where the record shows six decimals, and no
  erasure removes it: see [what a member reveals](docs/spec/replay.md#what-a-member-reveals).
  The engine's writer mark rises to `mendari-engine/6`, and `mendari migrate` (or the
  site's `migrate`) takes a `/5` store there at either of its layouts: both end with the
  same catalog, the two pending-review queue indexes included, and the layout row
  deleted. Rows, events, hashes and log leaves already written are not changed. A
  running `/5` engine is fenced once its store migrates, and 0.5.2 refuses a `/6` store:
  the way back to it is only a restore of the backup taken before the upgrade, never a
  lower mark. The operator's checks (`replay`) count, for each instance since it started,
  the decisions recorded with no member, by cause, and those kept in a record a reader
  cannot hold whole; the engine logs each cause, and never a decision. Records written
  before `/6` keep no member and are read as before.

- **A SQLite server finishes what an erasure's log truncation could not.**
  Every erasure tries to truncate the write-ahead log at once, without waiting,
  and a reader's snapshot can keep that from completing. A SQLite server now
  tries again every minute on a thread of its own, the same way (it never waits
  for a reader or a writer), only while an attempt is held incomplete, and stops
  once one completes: with the reader gone, the erased text's frames last until
  the first of those attempts that finds no other reader or writer in its way,
  with no purge needed. A server that starts beside a log another process kept
  open holds it too, so a restart does not forget it.
  `mendari.store.wal_truncations` now says what made each attempt
  (`mendari.wal.attempt`: `erasure`, `purge` or `retry`). An erasure on the
  command line beside a running server is not retried: it says so, as before.
  Postgres is unchanged.

- **An evaluation job nobody finishes ends.** At each retention run, the
  retention command and the scheduled route fail an evaluation job still
  running 30 days after it was made (counted as `idle_jobs`, and named apart
  when that step fails), and empty the partial results its row held (each decided case's
  answers and subgroup values), as any failed job's. The age counts from when
  the job was made, since nothing records when it last moved: a job whose
  cases were all decided and whose report was never written is lost with the
  rest. A queued, finished or failed job is untouched, a job whose time cannot
  be read is passed over, and nothing new is recorded in the audit chain. A
  retried request whose key was left on such a job is answered `409`, as for
  any job failed meanwhile. Until a retention run reaches it, such a job can
  still be advanced: where nothing schedules retention, run `mendari phi purge`.

- **Checking an engine's log from outside.** `scripts/check_engine_log.py follow`
  gives each head an engine serves to both verifiers, keeps it, and refuses a log
  that was rewritten, cut short or forked, or an export left behind. `coverage`
  measures the longest time nothing outside the operator's hands covered the log
  and prints its clock assumptions. Both were tested on a local engine with
  synthetic data. No deployment has been checked this way yet. Tests on a served
  engine also hold what each kind of caller can learn from the log's routes.
  A head is saved before the engine is asked anything more about it. An engine that
  then drops the connection cannot hide the head or put off the export's check, and
  later runs ask about it again. `coverage` fails on a saved head that was never
  shown to extend the others. It counts a head as stored only where the store's
  listing gives the size and ETag of its bytes.

- **A continuous archive for the one-machine install (opt-in).**
  `./mendari-site archive on FOLDER` streams the database's log to a folder
  the operator names, with a daily base backup read back before it is kept.
  Retention is bounded by days (`--keep-days`, 14) and size (`--max-gb`, 50).
  The jobs report a late, stopped or broken archive every minute and fail
  the daily run by a gap; the engine serves without it. The archive holds
  what the database holds, patient text included. An erased input stays in
  it for a time not bounded by how long the archive is kept: the bases from
  before the erasure hold it, and so does every base taken until the
  database writes over the page it was in. The archiver connects with no
  password, and the database's own `pg_hba.conf` (now the template's, not the
  image's) lets that role alone in from beside it, to read the log. A
  database that is not the one archived is refused, not archived in its
  place, and so is a folder holding another database's archive.
  `./mendari-site recover [--to TIME]` replays it to a moment, changes the
  database's password, and goes through the existing staged restore,
  verification and outstanding-work listing. It resumes when cut, and is
  refused for a registry that signs. Where the database is lost and the
  archive cannot be replayed, `archive off --yes` turns it off so that a
  nightly backup can be restored. Recovery still starts by hand and records
  nothing off the machine; statement 9 stays open.

- **No server start migrates a database.** Only `mendari migrate`, or the one-machine
  install's upgrade, does. `MENDARI_MIGRATE=on` is still accepted and has no effect
  on an existing store, which the log says at start. On an older database a server
  reads, writes nothing and says `not_migrated` until you run the step by name and
  start it again. An empty database is still made at the first start. If you set
  `MENDARI_MIGRATE=on` on Vercel or in the sandbox's `docker-compose.yml`, take it
  out and follow [Upgrades and going back](docs/operations/upgrades.md). The sandbox's
  registry no longer runs the step each time it starts: its command is in the file's
  header with the engines'. The security log no longer has `store.migrated`, because no
  start migrates; `mendari migrate` prints what it did.

- **Replay scans.** `mendari audit replay --db` reads records of any later
  engine that keeps the same formats. It tells an intact record past the
  reader's limits (`unavailable`, evidence `envelope`) from a damaged one, and
  reports an untagged record after a tagged one as `invalid`, evidence
  `order`. Evidence `size` is gone. The new `--accept-legacy` keeps earlier
  records from raising the exit code. A resumed scan takes `--first-tagged`
  with the stopped scan's `first_tagged`, and exits 2 without it. See [offline policy replay](docs/spec/replay.md).
- **Retry cutover.** `mendari system outstanding` now scans the full action history.
  The previous 500-event window could hide an older start with no receipt. After
  draining writers, use `--cutover` to include fresh actions and unknown outcomes.
  It exits 3 when work remains and 1 when the scan fails.

- **Upload cleanup.** Scheduled retention and `mendari phi purge` now reclaim
  expired and consumed multipart uploads on quiet sites. Active transfers
  and the original retry receipts keep their existing lifetimes.

- **Idle sites.** The same retention run now removes expired sign-in,
  launch and one-time claim rows and expired machine tokens, even when
  nobody signs in or requests another token. Each keeps its own expiry.
  A failed cleanup is named and never hides the completed purge.

- **Grading after erasure.** When retention erases a draft, its ungraded
  assignments leave the queue and count as withdrawn. A grader who already
  opened the draft can no longer submit a new grade. Previously submitted
  grades still count.
- **Decision replay.** Each attempt captures its original checks and stop sources
  in memory, including changes during a retry. A scan of a replayable record now
  checks the initial actions, held outputs and note ownership against the audit
  trail. Records of 0.5.2 and earlier stay `legacy` and cannot supply missing replay inputs.
- **Retained text, field by field.** The data lifetime tests now say of each of
  the 592 stored fields whether it holds text (49), could (246) or cannot (297).
  72 checks examine 348 of them, up from 39 checks and 116 fields: all 49 that
  hold text and all 246 that could. The new ones run on SQLite and Postgres.
- **A failed evaluation job keeps no case results.** An evaluation in the agent
  store that fails now clears the results it had saved, which could name a
  subgroup in clear, in the same step that marks it failed. Scheduled retention
  and `mendari phi purge` clear those that earlier releases left on failed jobs.
  An evaluation that can still go on keeps them until it ends, and one nobody
  advances never ends.
- **The upgrade across the new mark, rehearsed.** The signed 0.5.2 image was
  upgraded to a local build of this release on disposable one-machine sites:
  each step refused, cut or left without its reply and then finished, a
  rollback refused, a restore, and a forward repair beside a signed registry.
  See [From 0.5.2 to 0.6.0](docs/operations/upgrades.md#from-052-to-060).
- **The audit export names each erased note.** A `note.erased` event now carries
  the note's id (`note_id`) as well as its reason. After a restore, the runbook
  asks you to erase each note again by its id, and the export it has you read
  named only the decision.
- **A restore says what it brings back.** `./mendari-site restore` and
  `rollback --restore` now say, before they ask, that what was erased since the
  backup is in the database again. Their last message names the backup that
  still holds it and what ends that: the jobs never delete the last upgrade's
  own backup for its age.
- **Compatibility testing.** The sole published baseline is now 0.5.2.
  Its signed images passed an upgrade from 0.5.1, a rollback and six
  interrupted transitions on a disposable site.
- **SQLite file erasure.** Each new file writer now requires full SQLite secure
  deletion. This clears freed page space regardless of the SQLite build default.
  Old pages can remain in the database or write-ahead log until a checkpoint.
  Earlier backups and copies keep their own contents.
- **SQLite rotation checks.** Qualify the note's row identifier in a batched
  lookup. On SQLite 3.40.1 the unqualified name made the survey fail before
  it could report whether rotation was complete.

## 0.5.2

- **Upgrading from 0.5.1.** Both releases use engine mark `/5`, registry mark
  `/4` and the same retry protocol. The upgrade needs no database migration.
  The release adds a whole-suite layout check to the tagged test source for
  the next upgrade. Mendari remains in research preview.
- **Offline replay.** The evaluator accepts development vectors from 0.5.1
  and 0.5.2 with the same policy rules. Stored decisions still have no
  replay inputs. See [offline policy replay](docs/spec/replay.md).
- **Shorter stalls under load.** `mendari serve` sets aside what its start made
  before it listens, so a full garbage collection walks only what is made
  after that. Each used to hold up every answer, refusals and liveness
  included, for as long as it took to walk the whole application.
- **Whether group commit would help.** `scripts/lock_trigger.py` reads an
  engine's access lines and says whether the chain's lock binds at your peak
  (held, commits included, for over half of some second, or waited for longer
  than it is held), or that the lines cannot tell. See
  [deploying with PHI](docs/deploying-with-phi.md).
- **Outstanding work before a cutover.** `mendari system outstanding` lists,
  read-only and by id, what to reconcile before a retry-protocol cutover or
  after a rollback's restore: unanswered requests, actions with no receipt,
  claimed jobs and temporary uploads. `--strict` exits 3 when anything is
  outstanding, 1 on an error. The site wrapper prints the command with its
  retry advice. See
  [upgrades](docs/operations/upgrades.md#listing-what-is-outstanding).
- **Replay scan of a store.** `mendari audit replay --db DB --org ORG` (or
  `--all-orgs`) reads each decision's stored record without writing anything.
  It checks the bytes against the digest the decision's creation event chained
  and against a verified chain prefix up to a pinned end. A broken chain, or a
  decision whose row and event name different organizations, is reported in the
  summary and the scan exits 2. Records written by this release and earlier are
  counted as `legacy`, and the scan exits 2. A stopped scan resumes with
  `--resume` and `--end`. See
  [offline policy replay](docs/spec/replay.md#scanning-a-store).
- **Following a log from outside.** The log's second verifier has a command,
  `follow`, that keeps the last head an engine served it from run to run,
  compares it with the published export and measures the longest time a head
  went without an export that covers it. It reads files alone. Keep the
  follower's state and the export outside the engine. See
  [the log's export](docs/operations/log-export.md#following-a-log-from-outside).
- **Registry verification.** `mendari registry verify` reads the chain, the
  rows and the archives a page at a time, with one archive's bytes in memory,
  where it used to hold them all. Its answers are the same for a database with
  this release's columns, with two exceptions in a damaged one: two rows with
  names the registry does not allow, which the chain cannot tell apart, are now
  refused, and text that does not decode is an error only if no earlier check
  fails. A column added later to a registry table is now ignored, and its
  values are not checked. It used to make every row count as changed.
- **Audit verification.** An event past a stop whose `writer` is no version
  mark, such as a superscript digit, is reported as legacy. `audit verify`
  used to stop with an error there.
- **An interrupted upgrade in place finishes when run again.** Killed after
  `.env` named the new image and before it started, `./mendari-site upgrade`
  refused to go on while the image before still served. Run again, it now
  starts the recorded image, when that one opens both stores and the two
  share one retry protocol. In that state `upgrade --check` and `rollback`
  still refuse, and now name `./mendari-site start`, which finishes it.
- **Tested against the latest release only.** Upgrades are now tested from 0.5.1
  alone, and no longer from any release before it. The migrations from older
  releases are unchanged. See [upgrades](docs/operations/upgrades.md).

## 0.5.1

- **Upgrade order.** Stop all old writers, including engine jobs and scheduled
  work. Reconcile unanswered requests and temporary uploads. The hosted
  registry must serve a verified signed history before the new client ships.
  The [upgrade guide](docs/operations/upgrades.md#from-050-to-051) includes
  the preflight, independent pull and scheduled heartbeat checks.
- **PostgreSQL 18.** The database layout check works on PostgreSQL 18, which
  records each NOT NULL column as a constraint of its own. CI also tests on
  the hosted deployment's PostgreSQL 18.
- **Agent store retention.** File cleanup now compares withdrawal instants
  across timestamp precisions and UTC offsets. Files remain eligible for
  removal only after the full 30-day grace period has elapsed.

- **Action recovery.** After a lost reply, `Client.run_action` requires a
  current release before invoking an effect, including on unsigned deployments.
  Rechecking a historical release shares the original retry deadline.

- **Python client retries.** All keyed writes now recover a cut or incomplete
  JSON success within the call's retry deadline. Omit `key=` for an automatic
  key or supply a nonblank key to [recover across calls](docs/guides/api.md#running-actions-from-python-mendariclient).
  Blank keys are refused before sending.

- **Recovering test counts.** Authors can [retry a version's tests](docs/guides/api.md#retrying-a-versions-tests)
  in the dashboard or with `Client.test_version`. A completed retry returns the
  original totals without reading cases or calling providers again.

- **CDS decision retries.** A hook accepts `Idempotency-Key`. Without that header,
  reusing a valid `hookInstance` for the same caller, service and context now
  replays completed decisions and resumes unfinished orders. Use a new instance
  for each new call and a fresh signed assertion per attempt. See
  [Retrying a CDS hook](docs/guides/api.md#retrying-a-cds-hook).

- **Registry draft retries.** `POST /api/store/pulls`, the console's **Add**
  action and `Client.pull_agent` can recover a lost reply with the same request
  key. An interrupted pull keeps its selected build. A completed retry returns
  the original draft and its registry origin without another download.
- **FHIR decision retries.** Both `POST /api/agents/{namespace}/{name}/fhir/decide` and
  `POST /fhir/$decide` now accept `Idempotency-Key`. The Python client can recover a
  lost response, including a cut during the body. See [Retrying a FHIR decision](docs/guides/api.md#retrying-a-fhir-decision)
  for missing work items, privacy omissions and reconciliation.

- **Store jobs and evaluations.** A request key identifies one job advance.
  The client preserves payment confirmation for the displayed pause. A completed
  evaluation can replay its report. Work interrupted after a remote send may
  still incur a second charge when the provider cannot deduplicate it.
- **Reviewed datasets.** Evaluation jobs and comparisons recheck source
  availability. Removing source input can block access to a reviewed dataset
  while its sealed copy still exists. Older writers cannot enforce these checks.
- **Database reads.** Short Postgres lookups for credentials, request keys,
  retirement and approval now send one bounded read transaction after checkout
  validation. Verification reads decisions and notes in batches.
- **Provider controls.** Repeat draws can use two workers for eligible requests,
  and a service can opt into a timeout circuit breaker. The defaults remain
  serial execution and an inactive breaker.
- **Scoped retries.** The store checks the current organization when rebuilding
  a decision, action, effect receipt or hold from its ID. A replay can use only
  notes that belong to the requested decision.
- **Signed registry history.** A registry can now sign its publications and withdrawals.
  A pull checks the version, build digest, archive bytes and withdrawal list against a
  fresh signed head. It also checks consistency with the last head it accepted. A signed
  withdrawal holds a cached copy for offline decisions, including when a pull finds
  that every version has been recalled. Simultaneous pulls of the same
  version serialize the final cache update. The client ships the hosted registry's
  public log root and requires its signed history on the first pull. For registries
  without a shipped root, it warns until it accepts the first signed head.
- **Registry migration required.** The registry moves to `mendari-registry/4` and keeps
  its original chain. Stop older writers and verify the backup first. See
  [Upgrading](docs/operations/upgrades.md#from-050-to-051) and the
  [registry signing instructions](docs/operations/registry.md#checking-a-version-against-the-signed-log).
  The engine remains on `mendari-engine/5`. The hosted log job runs every half hour.
- **Lower memory use for offline verification.** The Python verifier streams entries
  and checks for substitutions on reread. Median peak memory dropped from 532 MB to
  59 MB over one million synthetic events in one stream. Median time rose from
  7.52 to 8.30 seconds. Both verifiers accepted the same 245-head export.
- **Verification from a checkpoint.** An organization that next appears
  several pages after a checkpoint is now checked against its last earlier
  event. Previously a valid log could fail that check even when a full walk
  passed. An incorrect predecessor still fails.
- **Reproducible builds.** The source distribution pins the build backend and its
  dependencies. Both CI and release builds check that the pins resolve across platforms.

## 0.5.0

- **The log's format, its verifier and its test vectors** (E5 phase 0, ADR-0039;
  `docs/spec/log.md`, `mendari/log_format.py`): the normative page of `mendari.log/1` (leaves, a
  Merkle tree hashed as RFC 9162 hashes one, signed heads, keys and their introductions, tiles,
  receipts, what a client keeps, a registry pull), and a module that checks each of them with the
  standard library and pyca/cryptography only. The vectors (`tests/vectors/log/`, made by
  `scripts/log_vectors.py`, whose `--check` CI runs) hold what any implementation must give: 14
  files of cases, 19 honest logs and 119 tampered ones, each code of the page given by one at
  least, and cases with two faults that hold the order the page checks in. A key's introduction
  commits to the trust entry it was made against, so that nobody without a key can leave one out of
  a log's list, reorder it or make an honest signer look like two. The trees and proofs
  are those Go's `golang.org/x/mod/sumdb/tlog` gives. The module's tests are measured by mutation
  with the gate code's. A test holds, on SQLite and on Postgres, straight and through PgBouncer,
  that a reader of the chain never sees an event after a later one (`tests/test_log_order.py`).
- **A second verifier of the log** (E5 phase 1, ADR-0039; `verifiers/log/`): TypeScript, written
  from `docs/spec/log.md` and the vectors alone by an engineer who had not read
  `mendari/log_format.py`. It gives every vector's result, the honest and the tampered logs among
  them, in Node and, the same compiled module, in Chromium (the CI job `log-verifiers`). Its one
  runtime dependency verifies ML-DSA-65 signatures: `@noble/post-quantum` 0.7.1, pinned, which has
  had no independent audit and gives every answer of Wycheproof's and NIST's tests (21 of
  Wycheproof's are kept beside the verifier's own). A code at another place than the vector's fails,
  as does a member of a vector that its runner does not read. Its command line checks an export directory or a receipt: it reads regular
  files alone, and of each no more than its check needs (`heads.jsonl` in parts, no further than
  its first line past the cap), so that a hostile folder cannot hang it or fill the memory. It is
  in no package or image, and the browser is an environment its tests run in, not a feature of the
  product.
- **The engine's log** (E5 phase 2a, ADR-0039; `core/log/`): the integrator that makes the chain's
  events into the log's leaves, its tiles and its signed heads, outside the chain's lock: no
  decision waits for it, and what a decision costs the database does not change. Before it signs it
  checks that the last head, the tiles, the last leaf and every leaf no head covers yet are what the
  chain and its key make them, and that the tree extends the newest head known outside the
  database; otherwise it signs nothing and says why. Each process walks the log once (about 20 µs
  a leaf), from the checkpoint of the walk an earlier one stored under a MAC of a key derived from
  the log's key (`log_walked`; from leaf 0 where there is none it can take), and builds every later
  batch from what it walked, never from rows it reads back; a newer release's migration fences it
  (`WriterFenced`). The server's thread, receipts, routes, alerts and commands that run it are
  below.
- **The engine's mark rises to `mendari-engine/5`** (new tables `log_leaves`, `log_tiles`,
  `log_heads` and `log_walked`; nothing altered): stop every engine of an earlier release, back up,
  and run `mendari migrate` (`docs/operations/upgrades.md`, "From 0.4.2 to 0.5.0"); 0.4.2 is
  fenced by the mark (`WriterFenced`). The migration opens the log on the
  chain as it is and **fixes the log's name for its life**: `MENDARI_LOG_ORIGIN`, else
  `<host>/mendari/log/<8 random hex digits>` of `MENDARI_PUBLIC_URL`, so that two databases whose
  logs were opened apart never share a name by default (a copy restored from a backup taken after
  the log opened keeps its name: never give it the log's key). Run it with the server's settings
  (`deploy/kubernetes/migrate.yaml` now reads the ConfigMap). A chain that names an organization's
  id no leaf of the log can hold (longer than 255 bytes, or holding U+0000 or a lone surrogate),
  which claims mode took before, is refused, with how many events and how long the first id is:
  every event about that organization chained after it (a review, a purge) would be refused.
- **Settings of the log:** `MENDARI_LOG_KEY`, `MENDARI_LOG_NEXT_KEY`, `MENDARI_LOG_BATCH_MS`,
  `MENDARI_LOG_ORIGIN` (`docs/deploying-with-phi.md`). **`MENDARI_LOG_KEY` needs
  `MENDARI_LOG_ORIGIN` beside it**: a key signs only the log that name names, so a key without it
  stops the server at start, saying so. Set both, on every instance, before the upgrade that opens
  the log (its migration names the log from `MENDARI_LOG_ORIGIN`); a log already open is named in
  its database (`log.origin`), and that is the name to set.
- **The log is signed as the server runs** (E5 phase 2b-2, ADR-0039 point 4): where
  `MENDARI_LOG_KEY` is set, a thread of the server's (`core/log/runner.py`) integrates a batch
  every `MENDARI_LOG_BATCH_MS`, tells the requests that wait for a receipt (`Prefer: wait`), signs a
  heartbeat when no head was signed for an hour, and stops with the drain. It alerts `log.order`,
  `log.untrusted`, `log.clock` and `log.lagging` (new setting `MENDARI_LOG_LAG_ALERT_S`, default 300
  s) once an episode, as critical alerts with a security log line each. On the hosted service,
  where no thread outlives a request, `GET /api/internal/log` (CRON_SECRET) integrates and signs,
  daily at 10:30 UTC (`vercel.json`). `/api/health` shows the lag (`log`: events and seconds) and
  the System view checks it ("Signed log").
- **`mendari log rotate-key`** introduces `MENDARI_LOG_NEXT_KEY`, signed by both keys, at the next
  batch, and **`mendari log reopen --new-log`** opens a new log of a new name on a database restored
  from a backup (chaining `log.reopened`, a new kind of `mendari-engine/5`);
  `mendari-site restore` runs it. The one-machine install generates `MENDARI_LOG_KEY` and
  `MENDARI_LOG_ORIGIN`, also for a site installed before them (`mendari-site upgrade` adds both
  before the new version migrates). Where that upgrade's migration opens the log, the name is
  drawn anew even if `.env` holds one, and a restore that leaves a database with no log (a
  rollback across the migration) takes the name out of `.env`: no log is opened twice under one
  name and key.
- **The log's export at a site, and a client that compares** (E5 phase 3, ADR-0039 point 6): the
  one-machine install's jobs write the newest signed head, the tiles and entries behind it and the
  log's keys to `backups/log/` every minute (`jobs.sh log`, through the engine's new
  `POST /api/internal/log/export`, CRON_SECRET), checked first to extend the last head exported:
  a head is appended to `heads.jsonl` when the log grew, and once a day, never rewritten; a file
  written never changes; each head appended is said as a line (its log, size, root and time) in
  the jobs' output. A refusal (`fork`, `rolled_back`, `tiles`) writes nothing, is a critical alert
  (`log.export`) once an episode, and turns the jobs container unhealthy (`backups/.log-status`)
  until an export passes; the server's integrator holds the log to the last head exported, so an
  engine restarted on a database rolled back behind it signs nothing more. After a restore the old
  export is kept beside (`backups/log-before-<time>`). The day's jobs now run when a day has
  passed since the last run, from a loop that wakes every minute. New commands: **`mendari log
  export --dir`**, **`mendari log verify --dir --entry`** (the folder alone, with
  `mendari.log_format` only, as the TypeScript verifier's `verify-dir`) and **`mendari log head`**
  (`--entry`: the log's root trust entry). **`mendari.client`** checks the log when given its trust
  entry (`log=LogTrust(entry, export=...)`): `log_head`, `check_export` (a folder or an `https://`
  address, `checkpoint` read before `log-keys.json`), `log_receipt` and `check_answer`; it keeps per
  origin the last head, the introductions, the heads no export covers yet and a fork's evidence in
  `~/.config/mendari/log-heads.json` (`0600`), and an answer's pending receipt with its commitment
  until the full one is checked. Two histories raise `SplitView`; a head unexported for an hour,
  `stale_export`. `Answer.content` holds an answer's bytes as received. A hosted function still
  answers `Prefer: wait` with the pending receipt at once (ADR-0039 point 5, phase 3's note).
  The export holds the database's log to the name the engine is configured with
  (`MENDARI_LOG_ORIGIN`; `refused origin` otherwise), writes the folder to disk in the format's
  order, and says a torn line or a file cut short by a crash as such (the incident runbook says
  the repair). The client keeps a log under one trust entry per state file (`another_entry`),
  refuses a receipt of another decision, bounds what it keeps and reads, and never loses an
  answer the engine recorded (`Answer.log_failure`).
- **`mendari audit verify` checks the log too**: each leaf against its event and the event's hash,
  the tiles against the leaves, and the newest head's signature, root and keys (`reason: "log"`).
- **An organization's id is at most 255 bytes of UTF-8, with no U+0000** (`core/tenancy.py`, by
  the log's own rule, `log_format.leaf_text`): another is refused where it comes in (an account, a
  sign-in's claim: `organization_unfit`, a SMART registration) and by the chain, since a leaf of
  the log could not hold it.
- **The log's keys and the release's seed are left out of the settings' repr** (`settings.py`).
- **A version's digits are ASCII** (`core/spec.py`, `hub/registry.py`): a manifest's or a
  published version whose digits are another script's (U+0661, say) was taken, and is now refused
  as any other version not in the form.
- **A statement's placeholders are translated by one expression** (`core/db.py`, `_pg_sql`), not
  a character at a time in Python, on every statement sent to Postgres: at twice the capacity,
  every decision with an `Idempotency-Key`, one server serves 6% more (111 decisions a second
  for 104, three runs each, 2026-12-09). What is sent is the same.
- **An answer read as it comes has a bound on its whole time** (ADR-0029): httpx's timeout bounds
  each read, so a host that sent a byte a little inside it held the caller for as long as it
  liked. A registry's archive (`RegistryClient.archive`, its refusal's body too) is now read
  within the client's timeout and 100 MiB at 256 KiB/s (460 s at the defaults); a FHIR answer
  (`GuardedHttp`'s JSON reads, given a decision's clocks or not, and `raw`, Bulk's kick-off and
  polls) within 60 s; a Bulk NDJSON file within 60 s and its `max_bytes` at 256 KiB/s (about 69
  minutes for a GiB). Past it, a `HubError`, or a `FhirError` with reason `timeout`.
  `tests/test_bounded_waits.py` reads every such loop in the package (`stream`) and passes it only
  where a deadline is checked as each part arrives.
- **Every request Mendari's own clients send has a bound on its whole time too**
  (`retrying.read_within`, `get_within`, `post_within`): the registry's client's reads and
  writes, the runner's client (`mendari.client`), a FHIR server's answers, a registry's recalls,
  an alert's webhook, the installer's check of an identity provider and the sandbox's commands
  each hold a try, from when it is sent to its answer's last byte, to their timeout in all
  (`httpx.ReadTimeout` past it, a failed try where one was): each step of the connection, each
  read of the status line and headers among them, waits no longer than what is left, so a read
  still waiting ends at the bound, and `Retrying` begins it again at each try. A registry
  push, its upload included, is held to the timeout and its archive at 256 KiB/s. An alert's
  webhook holds its bound on the engine's clock. The agent kit's `authorize` reads within `timeout_s`.
  `tests/test_bounded_waits.py` holds every client the package builds (`client`): one not built
  through `read_within`, an `httpx.AsyncClient`, or a call of httpx's own `get` or `post`, fails
  it, but the providers', whose connections wait at most what is left of the attempt and whose
  one reader checks its own deadline as each part arrives, listed with why.
- **The runner's client reads an answer no further than 16 MiB** (`mendari.client`,
  `MAX_ANSWER_BYTES`): past it, `AnswerTooLarge`, before the rest is held, so that whatever
  answers at the engine's address cannot fill a runner's memory within the timeout.
- **A request's body arrives within a bound, or is a `408`** (`server/guard.py` `BodyCap`): the
  decision deadline (`MENDARI_DECISION_DEADLINE_S`, 120 s by default), or the body limit at
  256 KiB/s where that is longer, each part waited for no longer than what is left, so a client
  that sends a byte at a time, or stops, holds no slot for work that calls a model past it
  (`timeout` as an OperationOutcome on FHIR routes). A `408`, `413` or `422` sent with the body
  unread carries `Connection: close`. A route that began its answer before reading its body
  meets a late or oversized body as the client gone, not a status after its answer began. A
  registry served on its own holds its bodies to 400 s (100 MiB at 256 KiB/s) and reads no
  engine setting for it, the agent kit to `BODY_S` (120 s, the longest an engine waits for an
  agent's answer).
- **Corrected:** 0.4.2's notes below call its lower rate than the code before E3 a cost of E3 not
  yet explained. It is the cost of idempotency keys, which that code did not read: with no key
  the two serve alike (notes/plans/e3-completion.md, batch 8).

## 0.4.2

- **Work refused for want of a slot is refused before sign-in** (E3 batch 8,
  notes/plans/e3-completion.md; `server/guard.py`, `server/capacity.py`): a decision (or any
  work that calls a model) sent with an API key the process has seen sign in reserves its slot
  on the event loop before the key is looked up, and claims it for the key's organization.
  At twice the capacity a refusal took 90 ms at the median and up to 263 ms at p99 (3646db54:
  1,983 of 15,286 over 100 ms in one run, 35 in another), waiting for a thread and a reader's
  connection behind the work in the slots; it now takes a few ms. At that load, half
  the decisions keyed, 0.4.1 served 91 decisions a second and this release 127 (three runs each,
  2026-12-09); the code before E3 served 159, a cost of E3 not yet explained. Work of an
  organization that holds its share, as its key names it (kept in memory by a digest, never the
  key), is refused there too, so its work beyond its share holds none of the slots another
  organization needs while it signs in; it only ever refuses, and sign-in holds the
  organization it names to its share as before. A request with an `Idempotency-Key` (every
  decision `mendari.client` sends) reserves the same way, and a replay gives its reservation
  back after sign-in and is answered uncharged. Only a key's organization is fixed when it is
  made, so only keys reserve early: a session, an access token or an unknown credential takes
  its slot after sign-in as before, and one that signs in as nobody holds no slot while it is
  looked up and is told `401`. Behaviour that changes: while every slot is taken, a replay of
  a keyed decision sent with a known key is answered `503` with `Retry-After` (it may retry)
  rather than its stored answer. No mark rises.
- **A load job holds statement 5 under load** (E3 batch 8; CI's job `load`, a workflow of its
  own, `.github/workflows/load.yml`, which a person may also start for the slower shapes or
  through PgBouncer; `tests/support/load_job.py`): one server offered twice the bench's
  capacity for 60 s, every other decision keyed as the client sends them, and one organization
  at twice its share beside another, that one also beside a stream of credentials that are no
  key's, while a writer of the first's ledger row is stopped outside the chain's lock; each
  server's connections held to the formula and each opener to its own bound
  (`tests/support/connection_budget.py`), which the guide now states for the install (23 at
  most, an operator's command beside the engine counted) and the hosted service (21 an
  instance: 20 through Neon's pooled endpoint, 1 on its direct one while a store opens). A test
  of the source finds every wait without a bound (`tests/test_bounded_waits.py`), aliased
  imports, positional forms, `None` defaults and endless values included.
- **An upload's start and the day's signed checkpoint leave the chain's lock** (E3 batch 3c,
  notes/plans/e3-completion.md): each runs in one unchained
  transaction alone with a name (an organization's uploads under way; the day), whose lock it
  waits for (the lock's bound at most, `MENDARI_DB_LOCK_WAIT_S`), never the chain's lock, so
  neither holds every organization's chained writes behind it. 0.4.1 beside it takes the chain's
  lock for them and only tries the same names, refused at once and tried again: an
  organization's bound of uploads under way is never passed, two signers of a day both sign it,
  and neither release waits for the other holding the chain's lock. No mark rises. **This
  release runs beside 0.4.1 only: no 0.4.0 may serve beside it** (0.4.0 takes neither name, so
  with both serving an organization could pass its bound of uploads by one, and 0.4.0 could wait
  holding the chain's lock for a day's row this release holds). Roll out from 0.4.1, or stop
  every engine first ([Upgrades](docs/operations/upgrades.md), "Across the release that adds
  the row locks").
- **The registry and the Hub hold the chain's lock for one statement** (E3 batch 6,
  notes/plans/e3-completion.md): every exclusive session of the registry, its sites, their
  reports and publisher evaluations reads what it decides on in its opening and sends its writes
  with its `COMMIT`, the same rows, events, chain hashes and signatures as before. A site
  record's spent nonces too old to be sent again are forgotten after its session, outside the
  chain's lock, at most 1,000 a time (the next record forgets the rest); a forgetting that fails
  is logged and changes no answer. Beside 0.4.1, which deletes them under the chain's lock, it
  passes over any 0.4.1 holds, so neither waits for the other with the chain's lock held
  ([Upgrades](docs/operations/upgrades.md), "Across the release that adds the row locks"). No
  mark rises.
- **A cold start of a current schema runs no statement under the chain's lock** (E3 batch 7,
  notes/plans/e3-completion.md): a store's open on Postgres reads its mark and its catalog in
  the round trip that takes the lock, then commits: two round trips, not five, the lock held
  past its opening for the `COMMIT`'s alone, not four, and so for every instance of a cold
  start that waited while another made the schema. An open that makes or migrates its schema
  runs its DDL as before. Every outcome of an open is unchanged: a current store, an older one
  told to migrate or not, one a pre-release or a newer Mendari made, a fenced writer. No mark
  rises.

## 0.4.1

- **The writes that chain nothing leave the chain's lock** (E3 batch 3b, release N+1 of
  [ADR-0038](docs/decisions/ADR-0038-one-statement-under-the-chains-lock.md)'s rollout,
  notes/plans/e3-completion.md section 2.5): an upload's parts and end, an organization's
  pinned keys, an evaluation job's slice (its claim, its cases kept, its claim given back, its
  failure) and a PHI rotation's target each run in one unchained transaction on the
  `unchained` pool (on SQLite one `BEGIN IMMEDIATE`), their rows locked in its opening and
  waited for (the lock's bound at most, `MENDARI_DB_LOCK_WAIT_S`), never the chain's lock: an
  upload's bytes on the wire and a job's whole ledger no longer hold every organization's
  chained writes behind them. An upload's start and the day's signed checkpoint keep the
  chain's lock in this release, as in 0.4.0, so that with both releases serving during a
  rolling deploy an organization's bound of uploads under way is never passed and neither
  release waits for the other holding the chain's lock; they move out of it in a later release,
  which will need no 0.4.0 serving beside it. No mark rises. **An install skips no release
  across 0.4.0 to this one while it serves:** a release older than 0.4.0 must not run beside it
  ([Upgrades](docs/operations/upgrades.md), "Across the release that adds the row locks").
- **Two signers of a new day's checkpoint at once both sign it** (a checkpoint key rotated while
  the cron and `mendari checkpoint` run): the day's row is inserted where it has none, then read
  locked, then replaced where another key signed it, so the second's statement is kept and
  neither reports a broken chain. **A new upload drops only the parts of the stale uploads it
  drops:** their parts are read by exactly the uploads it locked, and a stale upload a client
  still sends parts to is passed over (left for a later call), never a refusal of every
  organization's new upload. **Two pulls that change one organization's pinned keys at once** no
  longer lose one of them: a pull whose pins another changed since it read them is answered
  `503` (try again), and checks against the pins as they now are.

## 0.4.0

The engineering program's waves E3 and E4 so far: the chain's lock held for one statement
across the engine, the agent store and the registry
([ADR-0038](docs/decisions/ADR-0038-one-statement-under-the-chains-lock.md), batches 0 to 5),
unchained writes on a pool of their own ([ADR-0036](docs/decisions/ADR-0036-unchained-writes-do-not-borrow-readers.md)), and the retry
contract ([ADR-0037](docs/decisions/ADR-0037-the-retry-contract.md), phases 0 to 4). **The
marks rise** to `mendari-engine/4` and `mendari-registry/3`: stop every engine of an earlier
release, back up, and migrate (`mendari migrate`, or `MENDARI_MIGRATE=on` on the hosted
service); 0.3.3 and earlier are fenced afterwards ([Upgrades](docs/operations/upgrades.md)).

- **`mendari.client`: a runner's client on the retry contract**
  ([ADR-0037](docs/decisions/ADR-0037-the-retry-contract.md), phase 4; ships with phases 2 and
  3). `Client(url, token=...)` decides, asks for an action, starts and reports one, and holds and
  lifts automation, each call under an `Idempotency-Key` kept across its tries; a keyed call is
  sent again after a lost answer, a `503`, a `429` or a `409` for a key in progress until its
  deadline (300 s, longer than any key's lease), never after another `4xx`. A replay is data
  (`replayed`, `unavailable`). It checks release tokens against the deployment's published keys,
  pinned on first use and followed only through introductions, on the runner's monotonic clock as
  well as its wall clock; once it has seen a token it refuses a released answer without one, and
  follows a replay's `not_replayed` token with a fresh ask. `run_action` asks, checks, takes an
  online action's start, calls the runner's own `effect(effect_key=<action id>)` and sends the
  receipt: Mendari's server still runs no action. It imports only `mendari.retrying` and
  `mendari.release_format`, which import nothing else of Mendari (import contracts).
  `mendari.retrying.Retrying` asks a keyed request again until a deadline, not three times; the
  registry's client gives each of its writes a key, and the pilot check its decisions. The
  routes that replay where they answered `409` or `404` before, under a key: a resent start
  (`409` `started`), receipt, hold and lift (a second lift was `404`). The CDS hook's derived
  key is not built yet: the hook still refuses a key (`400`). CDS feedback is keyed naturally,
  by each item's card, outcome and time: it takes the header and does not read it.
- **The agent kit answers an upstream key once** (`create_app`, and the starters, which carry
  it): a call resent under the same `Idempotency-Key` is answered from the first, one still
  running is waited for, and another body under the key is `422`.
- **`GET /api/auth/me` names the principal's opaque id** (`principal.id`), the audience release
  tokens are addressed to.
- **A new keyed request reads its key once** before it reserves it: the guard's look-up is what
  the reservation starts from: a keyed decision makes one session and four round trips fewer
  (26 to 22 open, 30 to 26 signed in, `tests/baselines/round_trips.json`).
- **CI's job `retries`**: 10,000 requests on SQLite and 2,000 on Postgres through the client,
  answers dropped and an instance killed between a decision's reservation and its record, the
  Postgres run with release tokens on and checked; it fails on an online action's effect done
  twice, a decision recorded beyond those asked for, an action started twice, anything chained
  past a stop, or a kill asked for that never happened, and reports the time a killed key takes
  to recover. `tests/test_retries_job.py` runs it in small.
- **The agent store, connections, written rounds and evaluation jobs hold the chain's lock for
  one statement** (E3 batch 5,
  [ADR-0038](docs/decisions/ADR-0038-one-statement-under-the-chains-lock.md)). A version, a
  dataset, a key, a promotion, a proposal's decision, a connection, a round and its grades, and a
  job's making and its report each read what they depend on with the lock and send their rows
  and events with its `COMMIT`. `mendari store purge` and the retention job's orphan part read
  what they would remove before the lock and remove it 1,000 files a session, each confirmed in
  its opening (a version made meanwhile keeps its files; one whose files two parts took between
  its sessions keeps them again and is stored). `mendari written round assign` writes 500
  assignments a session: one refused partway keeps what it assigned, and running it again assigns
  the rest. A dataset's byte quota (`MENDARI_STORE_ORG_BYTES`) is checked before the lock, as a
  version's is: datasets of one organization added at once can pass it by about one request's
  body each ([the agent store](docs/operations/agent-store.md)). A written round keeps at most
  16 MiB of texts, contexts and ledger, and a context of at most 64 KiB: a larger one is refused
  when it is made ([written output](docs/guides/written-output.md#4-have-clinicians-grade)). A job whose
  row another transaction holds is refused its report at once (`store.busy`, `row`), as its
  slices are. No mark changes.
- **Release tokens and receipts** ([ADR-0037](docs/decisions/ADR-0037-the-retry-contract.md),
  phase 3; ships with phases 2 and 4). With `MENDARI_RELEASE_KEY` set (the installer makes one),
  every released action in an answer carries a release token (`release`, `mendari.release/1`: a
  JWS signed with Ed25519; the format takes ML-DSA-65 beside it, ADR-0035), for the caller who
  asked, its action, its arguments and the point of the chain that released it, live for at most
  60 seconds; its public keys are at `GET /.well-known/mendari-release-keys`, each new one
  introduced by the one before (`mendari release-key rotate` prints the three steps). A replayed
  answer carries none, and says so. Every released action says how it is checked (`check`):
  a `contact` or an `order` is `online`, started with `POST /api/actions/{id}/start` right
  before it runs (once; refused while a hold, a revoked approval or a lapsed risk approval covers
  what automation released, or another version of the agent serves) and reported with
  `POST /api/actions/{id}/receipt` (`done`, `failed` or `unknown`); both name the action's
  decision, are chained (`action.started`, `action.effected`), keyed and in the FHIR export.
  `audit verify` finds a start past a stop. The System view names the starts with no receipt
  and the online releases with no start, each after an hour, and whether tokens are on. An
  introduction made for another issuer than the deployment's (`MENDARI_PUBLIC_URL`) stops the
  server, and a previous key checks tokens only until its last day. Every
  outbound call is listed in [What reaches outside](docs/security/effects.md). The unreleased
  `mendari-engine/4` mark takes the two kinds: no mark changes.
- **The audit store's own writes hold the chain's lock for one statement** (E3 batch 4,
  [ADR-0038](docs/decisions/ADR-0038-one-statement-under-the-chains-lock.md)). People,
  organizations, memberships and invitations, holds and approvals, keys and clients, feedback,
  reviews, actions and outcomes, erasure and retention, a break-glass, a deployment's record, a
  report and a key rotation each read what they depend on with the lock and send their rows and
  events with its `COMMIT`. A rotation, a client's revocation or key change and the break-glass
  (`mendari access revoke`, `end-sessions`) that meet a row another transaction holds stop at
  once with `store.busy` (`row`), never waiting for it; nothing retries them: a route answers
  `503` with a `Retry-After`, and a command is run again (what it finished stays done). A
  rotation writes each part at most 1 MiB of new values, counted as sent (a value past it alone,
  within its site's bound in `LOCK_EXEMPTIONS`), and sends the new values only. A run over a
  dataset's cases chains its reads 500 decisions at a time. No mark changes.
- **Out of the write's waits, and the bytes before the lock** (E3 batch 3,
  [ADR-0038](docs/decisions/ADR-0038-one-statement-under-the-chains-lock.md)). A row a write
  under the chain's lock needs and another transaction holds is refused at once (`store.busy`
  with `row`, tried again), never waited for. The usage of a decision left unrecorded is sent
  with its `COMMIT` in one round trip and, when that trip is cut, looked up by its transaction,
  never sent twice. A store version's files and a publish's archive are written before the lock,
  after every check that can refuse them, so a refused upload or publish leaves no bytes; the
  scheduled retention job removes the files of a version that was never written, and
  `mendari registry purge-archives [--dry-run]` the archives no live version needs. An
  organization's own uploads at once can pass `MENDARI_STORE_ORG_BYTES` by at most (k − 1) ×
  the archive limit ([agent store](docs/operations/agent-store.md#limits)). A list of writes
  under the chain's lock past 1 MiB, outside the sites with bounds of their own, is logged and
  counted (`mendari.lock.bytes_over`). **Do not skip this release while the engine serves**
  ([upgrades](docs/operations/upgrades.md)). No mark changes.
- **Idempotency keys** ([ADR-0037](docs/decisions/ADR-0037-the-retry-contract.md), phase 2;
  ships with phases 3 and 4). `POST /api/agents/{id}/decide`, `POST .../actions`,
  `POST /api/holds` and `DELETE /api/holds/{id}` take an `Idempotency-Key` header (1 to 255
  printable ASCII characters, a quoted string or a bare token). The same key and request, sent
  again within a day, answers the first result, rebuilt from the record, with
  `Idempotent-Replayed: true` and a `replay` object that names what it could not rebuild and
  why (`sealed`, `not_kept`, `reviewed`, `erased`); the same key with another request (the
  `X-Mendari-Shadow` and `X-Mendari-After` headers count as the query's `shadow` and `after`)
  is `422`; one another request holds is `409` with `Retry-After`; one whose content was erased
  is `410`. A key past its day is a new request, on every route, whether or not the purge has
  run.
  A replay takes no model slot, rate unit or cap unit. The routes not keyed yet refuse a key
  with `400` rather than ignore it. Each call to an agent's service now sends a key derived from
  the decision (a stored evaluation job's case: the job and the case; a connection's check: the
  check), its slot, its run and its draw (`mendari-up1-...`), the same on every retry and when
  a job decides a case again, where it sent a new UUID. Keys are stored only as a keyed hash; a new input hash key forgets
  them. The scheduled purge deletes those past their day.
- **The marks rise: `mendari-engine/4` and `mendari-registry/3`** (new tables, nothing
  altered). Run `mendari migrate` (or the site's `migrate`); every release before this one,
  0.3.3 included, is fenced afterwards, and going back is a restore (ADR-0028).

- **A fourth pool, for writes that chain nothing and commit together** (Postgres,
  [ADR-0038](docs/decisions/ADR-0038-one-statement-under-the-chains-lock.md), E3 batch 2):
  `MENDARI_DB_UNCHAINED` (2 for each store, 1 to 100), opened only while in use. In this release
  it writes a store version's files, a registry publish's archive, and the idempotency keys'
  purge; an upload's parts and a job's slice move to it in a later release.
  Each store a process writes to may now keep up to 10 connections, where it kept 8 (20 where
  the registry is served by the same engine, where it was 16): count them against what your
  database or its pooler accepts. A locked read another transaction holds the row of is
  `store.busy` with `row`. SQLite is unchanged.
- **A counter waiting for a held row no longer holds a reader's connection** (Postgres,
  [ADR-0036](docs/decisions/ADR-0036-unchained-writes-do-not-borrow-readers.md)). Daily budgets,
  quotas, principals' caps, the usage ledger written outside a record, rate buckets and a
  registry token's day of use take a third pool of their own, `MENDARI_DB_COUNTERS` (2 for each
  store), with no lock of the chain's: with every one of them waiting for a row another
  transaction holds, reads, readiness, signing in, a token and holds answer (sign-in's and a
  token's rate limits stay on a reader's connection). A counter waits the lock's bound
  (`MENDARI_DB_LOCK_WAIT_S`, 5 s) at most for a connection, then is `store.busy` with
  `connection`. Each store a process writes to now keeps up to 8 connections, where it kept 6
  (16 where the registry is served by the same engine, where it was 12): count them against
  what your database or its pooler accepts. SQLite is unchanged.

## 0.3.3

ADR-0034's second step, now that 0.3.2 lists on every database the versions this step
refuses ([ADR-0034](docs/decisions/ADR-0034-an-agent-digest-names-one-set-of-files.md),
Migration). Nothing migrates, and `mendari-engine/3` and `mendari-registry/2` stay as they are.

- **An agent one of whose covered files holds a NUL byte, or whose path is not UTF-8, does not
  load, wherever its digest is computed**: from disk, a store's version, a registry's publish,
  an archive extracted, a pull fetched or a copy cached before. It is refused naming the file
  (`notes/build.txt: holds a NUL byte`; a path that is not UTF-8 with each character escaped
  once, where a bare `UnicodeEncodeError` was raised), and nothing is written or cached. 0.3.2's
  refusal where a version comes in is this one now, in a load's words: `the agent does not load:
  notes/build.txt: holds a NUL byte, ...`. An agent none of whose covered files holds one loads
  as before, under its name. One that does, which loaded up to 0.3.2, no longer loads: a binary
  file among the files the digest covers (an image, a model's weights, text written in UTF-16)
  is refused, and is kept out of the agent or in its top-level `evals/`, which the digest leaves
  out.
- **A load's words name no folder of the server's.** A store's upload, copy, edit and pull, a
  registry's publish and a publisher evaluation's archive are loaded from a scratch folder, whose
  path the refusal carried, and so did a missing manifest's (`agent.yaml not found in ...`); a
  job's error, cut at 300 characters, kept little else. They name the files and the rule alone
  now, and a problem that named the folder says `the agent's folder`.
- **A store version held already that holds one is not served.** A promoted one is left out of
  what its organization is served, and the server's log says which version, of which
  organization and agent, and why (it named only the error's class); the System view's Agents
  check names those of the operator's organization, whose view it is ("1 promoted store version
  did not load and is not served: …"), and `mendari store verify` lists every organization's. A
  job on it fails, and a new job and its promotion are refused. Its row stays, listed by
  `mendari store verify` as before, intact.
- **The System view's Agents check names every problem it finds**, each with what to do: an
  agent from disk that did not load, a promoted store version left out and a version its
  registry recalled, where it named the first of them alone.
- **A registry counter-signs no version that holds one after the fact**: `mendari registry
  countersign` skips it, saying why, and so does approving a namespace's claim.
- **Spec §11 states the digest exactly**: the covered files (a top-level file named `evals` is
  left out as the folder is, as every release has left it out), their order, what is hashed for
  each, and vectors; §3.2 carries the rule. `spec_version` stays `"0.4"`.
- **0.3.1 is checked beside this release** (CI's `older-releases` job, on SQLite and Postgres):
  a store version 0.3.1 admitted keeps its name, its authors and its reports here; one that
  holds a NUL byte is listed and not served here, and served again by 0.3.1; 0.3.1's client
  pulls from this release's registry and is refused a publish that holds one; and a hold set by
  either release holds the other's decisions.

ADR-0033's first stage, on Postgres:

- **A decision's record holds the audit chain's lock for one round trip on Postgres**
  ([ADR-0033](docs/decisions/ADR-0033-fewer-round-trips-under-the-chains-lock.md), stage 1),
  where it held it for a round trip a statement, 5 to 15 of them, and one for its `COMMIT`: the
  chain's head and what the write depends on are read in the message that takes the lock, and
  every row is written in one statement sent with `COMMIT`. A decision makes 5 to 15 fewer round
  trips (19 on the signed-in route, where it made 24 to 34), and a write that appends to a chain
  more than once reads its head once (a review: 10 round trips, where it made 12). Measured on
  one machine with the bench (`scripts/bench_chain.py`): with the database 1 or 5 ms away, 8
  callers made 2.6 to 2.9 times as many decisions a second in one process and 3.8 to 4.8 times
  over two; at the one-machine install's shape (one process, the database beside it, and 28
  callers, as many decide calls as the install admits at once), 1.2 times (1.3 through
  PgBouncer), its p95 lower (148 ms against 177); and the lock, held 97 to 99% of each second
  wherever callers overlapped, is held 31 to 73%. No table, chained
  event or payload key changes, so a deployment can go back to the release before it with no
  restore; one decision's chained events now share one `created_at`, and a note's time is taken
  before the lock, which `verify` and every reader allow. SQLite writes the same rows, an insert
  a table.
- **A decision whose `COMMIT` was cut on its way is looked up** (amends ADR-0029), by its
  transaction's id, read as the lock was taken: one the database kept is answered as recorded,
  where it was a `500` and the caller's next request decided again; one it did not keep is tried
  again within the decision's time, as a busy store's is. A transaction still running is ended
  first (its backend, only while it still holds that transaction, waited for 2 s). Where none of
  that can be told (no connection to look on, the store still busy after 10 s, a refusal, a
  backend not ended), the driver's error, a `500`, as before, and never a `503`, which would say
  that nothing was kept. A try that meets its own decision already recorded, with the same
  record, is answered as recorded too; one that cannot read it back answers with the refusal, a
  `500`, never a `503`. Every other write answers a cut `COMMIT` as before.
- **The access line says what each request waited for the audit chain's lock and held it**:
  `lock_wait_ms` and `lock_held_ms`, its exclusive sessions' summed, from the server's own clock
  where a decision's record gives it (numbers only, and none for a request that never asked for
  it), so that a log drain can sum the lock's share of each second across every instance with
  no SDK; and, where a deployment brings its own SDK, the histogram `mendari.db.lock_held_ms`,
  by the database's kind. A try the lock refused counts the wait it was given and no hold, so a
  request refused every time still says what it waited; a write whose answer was cut counts its
  wait alone, its hold not being known (the look-up's time is none of it); and the agent
  registry's own lock counts nowhere. The deployment guide's §7 names every field of an access
  line.
- **A pooler trial**, `scripts/trial_pooler.py`: a decision's record through a pooler in
  transaction mode, before a deployment serves it through one. In a database of its own, with
  synthetic messages, it records decisions through the pooler and verifies the chain, and cuts
  two writes to see the look-up answer each there. Stage 1 was tried through PgBouncer 1.26;
  run the trial against any other pooler first (the hosted service's, Neon's, among them).

Also fixed:

- **A kept text cut as a text leaves a string's brackets alone.** Cutting a record deeper than
  the parser reads (0.3.1) matched its brackets anew one character on wherever a match failed,
  inside a string: a text whose last part held a string with a bracket in it (a top-level
  string, `"[[}"`) was cut inside that string. Only a text nested past the parser's limit is
  cut this way, so no record was read wrong; the property that found it now holds that input.

## 0.3.2

The engine gains its instruments
([ADR-0031](docs/decisions/ADR-0031-instruments-clock-simulation-and-telemetry.md)): one clock,
fuzzing of every parser of untrusted input, the API driven from its own document, a
deterministic simulator, traces and metrics with nothing a patient wrote in them, and daily
service levels. No decision changes (the demo agent automates 326 of 600, as before), and no
table, chained event or payload key: `mendari-engine/3` and `mendari-registry/2` stay as they
are. What a deployer or a caller may notice:

- **Daily service levels**, for whoever operates the deployment: `GET /api/system/slo?days=7`
  (1 to 90; the `operate` permission, as `GET /api/system/checks`) and `mendari system slo --db
  <file or URL> [--days 7] [--org <id>]`. For each local day of `MENDARI_TIMEZONE`, today the
  last: the decisions recorded, how many had no provider error recorded and their share, the
  50th, 95th and 99th percentiles of a decision's latency (each by the nearest rank, a latency
  that was observed), how many ended in each outcome, and how many organizations the scheduled
  monitor listed and monitored, for the days it keeps. And as they stand when asked: the
  decisions that await a person and how long the oldest has waited, and the audit chain's last
  event, its last verification and checkpoint, and how they ended. Signed in, the decisions,
  the backlog and the monitoring are the caller's organization's, and the chain's last event is
  left out; the command line gives the deployment's, or one organization's with `--org`. The
  deployment's leave out the status checks' organization (`MENDARI_STATUS_ORG`), whose
  synthetic decisions wait in review for ever, and name it under `excluded`. Counts, times and
  fixed codes only: no input, note, decision's id or hash.
- **Traces and metrics, to whoever listens** (`docs/deploying-with-phi.md`, *Traces and
  metrics*): four spans (a request, a decision, a provider's slot, an exclusive session of the
  store) and eight instruments, through the OpenTelemetry API, each attribute from an
  allow-list (ids, a route's template, outcomes and codes), never what a patient or a reviewer
  wrote, under every PHI mode. Nothing is emitted until the deployment sets its own SDK's
  providers; with none set, a recorded decision pays about 2 µs for them.
- **A caller's `traceparent` is followed and passed upstream**: to an agent's service, a model
  provider, a FHIR server, an EHR's and an identity provider's token and key endpoints, and the
  alert webhook. Those calls carry a new header when the request came with one or an SDK
  listens. A caller's `tracestate` is never read or passed on. A quota alert posted from a job's
  slice or a stop's drain, on a thread of its own, carries the same trace as one posted inline.
- **FastAPI's own OpenTelemetry telemetry is off** in the engine and the registry. A deployment
  that had set a global SDK got FastAPI's request spans, with the raw path and query string,
  and its log records of unhandled exceptions with their messages: it now gets Mendari's spans
  instead.
- **The security log's `method` is `_OTHER` for a method no server knows**: it was the word the
  client sent.
- **An error repeats no value it was sent.** It may name an identifier taken from the path,
  never a value of the body or of the query string, which end up in logs and browser consoles.
  Reworded for it:
  - an agent named in a query that is not served (`no such agent`), an unknown dataset
    (`unknown dataset`), an unknown decision of an agent (`no such decision of <agent>`), an
    unknown role (`unknown role (one of ...)`), an administrative event kind that is none (`not
    an administrative event kind`), and a rating's right answer (`not a question this decision
    answered (...)`, `not a label of <question> (...)`);
  - a provider slot or a variant an agent does not have (`unknown provider slot: it has ...`,
    `slot '<slot>' has no such variant (it has ...)`), a CDS hook's name (`service expects hook
    '<hook>'`, no longer what was sent), a card no decision answered (by its place,
    `feedback[0]`), a key's or a client's scope (by its place, `scope 2 of 3 is not granted
    here: ...`, and no resource type), an edit's file (`files[0]: not a file of this version`),
    a promotion's report (`reports[0] is not this organization's evaluation of this version`),
    a job's dataset and variants (`declares no dataset of that name (it has ...)`, `has no such
    variant in such a slot (it has ...)`), a launch's focus (`this agent decides about a
    Patient: name one as Patient/<id>`), a decision's `after` (or `X-Mendari-After`) that names
    no decision (by its place, `after[0] names no decision this agent may follow`), a CDS hook's
    prefetch key holding another Patient (named only when the service declares it), a publisher
    token's namespace (`this organization has no such namespace`), and a FHIR search's
    unsupported modifier (`status: this modifier is not supported (takes no modifier)`, strict or
    not);
  - a validation error's `loc` holds the route's own names only: a key the route's model does
    not take, or a key of a map, is left out; the place (`body`, `query`, `path`) and positions
    stay.

  One answer still names what was sent, as FHIR's servers do: a FHIR search asked to be strict
  (`Prefer: handling=strict`) names the search parameter it does not know.
- **A job's dataset reference takes exactly one key**: `{"name": ...}` for a dataset its agent
  declares, or `{"id": ...}` for one of the organization's. Any other is refused (`422`), where a
  job kept, and answered with, any key a caller put there.
- **Five answers declare in the API's document what they always hold** (`DecisionAnswer`,
  `TrailRecord`, `PendingByAgent`): a decision (`POST /api/agents/{namespace}/{name}/decide`),
  the trail's list and one decision (`GET /api/audit`, `GET /api/audit/{decision_id}`), the
  review queue (`GET /api/review`) and its counts (`GET /api/review/summary`). The answers are
  what they were; a client made from the document now has their fields.
- **A chained event's time is the database's**, on the audit chain and the registry's: never
  earlier than the event before it, so it no longer goes back between instances whose clocks
  differ. Its format is unchanged. A new refusal: while the newest event holds a time that
  cannot be compared with the database's (not a time, or one with no offset: only an altered
  database holds such a row), every chained write is refused, having written nothing, as
  `ChainHeadUnreadable`, a `503` that says the table, the row's `seq` and what to do.
- **`audit verify`, `audit export`, `feedback export` and `monitor` read a running server's
  SQLite database whole.** With no -wal or -shm beside it, a read-only command read the file
  as it was (`immutable`), and an idle server left none: a read while the server wrote met its
  checkpoints and reported an intact chain broken (`broken_at`), or the database malformed, in
  most runs. A server now keeps its -wal and -shm (below), and a read beside them is made
  through them; a database no process has open is read as a file while the command holds its
  locks, so a server or command that opens it meanwhile waits for the read to end, within its
  lock bound (`MENDARI_DB_LOCK_WAIT_S`). A new refusal, exit 1: `the database was opened by
  another process while it was read as a file: nothing read is given; read it again`, when
  another process opened the database during a read that could not lock it (a reader that may
  not write the file), or a connection of the reader's own process did.
- **A SQLite store keeps its connections between its sessions** (Python 3.12 or later, as the
  image; on 3.11 each session opens its own, as before): a decision no longer opens the
  database, sets its journal mode and closes it, which was most of its time. While a server
  runs, its database's -wal and -shm stay beside it, where they were deleted after each
  request, and the -wal holds commits not yet folded into the file: delete neither, and
  replace the file only with the server stopped (the incident runbook's restore). A database
  replaced or deleted under a running server anyway is read as it is now, and nothing the
  server kept is written into it. The -wal is cut back to 8 MiB once the log starts over after
  a large transaction (a migration, a bulk import); the server's stop folds it into the file
  and deletes both, as each request did.
- **Fixed, found by fuzzing:**
  - signing in with an id token whose header is not whole UTF-8 is refused as `the id_token is
    not a JWT`, where it raised an error the sign-in was not ready for;
  - a FHIR bulk export whose manifest's `error` is not a list, or whose error body nests past
    the parser's depth or holds an `issue` that is not a list, is the export's reported failure
    (its issue codes each cut to 64 characters), where reading it raised;
  - a SMART launch's token whose `expires_in` is an integer no float holds lasts the default
    hour, where it raised `OverflowError`;
  - reading a pattern of an agent from a registry or a store no longer warns on a class that
    holds `[` (an exception wherever warnings are errors), a slip of 0.3.1's own fix.
- **Fixed, the written-output gate (ADR-0025):**
  - closing a grading round refuses a stored ledger that is not the one the round's making
    chained (`written.round_created`), and one whose floors are laxer than the engine's. A
    ledger edited in the database (floors lowered, the judge's grades changed) was closed into a
    report the round served and `verify` passed; `mendari audit verify` now finds it while the
    round is open. Every refusal of the report is decided before the close changes anything (a
    rubric hash or a grader's level edited in the database left the round `closing`, refused on
    every try): a refused close changes nothing, the round stays as it was (open, or `closing`)
    and closes once what it stores is restored. Making a round refuses a run whose floors are
    laxer than the agent's rubric sets;
  - a ledger's case line whose judge usage is not a cost (null, or a number 0 or more) and two
    token counts (whole numbers, 0 or more) is refused when the ledger is read, where it failed
    the report after the round was set `closing`, on every try;
  - a must-not-fail floor next to 1 (`must_pass_recall: 0.999999999999` validates) is decided
    at once: the failures it needs are found by bisection, where a walk one at a time kept
    `mendari written eval` running for ever.
- **`mendari audit verify` checks every column a reader takes from a decision row**, and answers
  whatever the database holds. A reviewed decision's `final_label`, `human_override` and
  `reviewer` must be its `review.resolved`'s, its `resolved_at` a time, its review state and
  `observed_label` what its events say, and its `confidence` and `latency_ms` (as the record
  rounds them), `cost_usd`, `refused` and `provider_errors` its chained record's: a row changed
  past the store fails with `reason: "decision"`, where statistics, the monitor and training
  labels read it unchecked; so does a decision record that is not the one its event chained (no
  reason was given). A payload a check reads that is not the JSON object it must be, or an
  event column that is not text, fails with the new `reason: "payload"`, and a checkpoint row
  that names no place in the chain with `reason: "checkpoint"` (`POST
  /api/system/audit/verify` answered `500`, and no alert was sent); a measure no float holds
  (`10**400`), a note whose text has no UTF-8, and SQLite text that is not UTF-8 (read as its
  bytes, which match nothing) no longer raise either. `--notes` refuses a note whose salt is not
  32 bytes (moving the boundary between salt and text kept its commitment and changed the note
  shown), and reads the keys it needs in the verification's own snapshot. A grade's salt must
  be 32 bytes too. And an input from Python whose keys are not strings (`{10: ...}`) is hashed,
  sealed and kept as the JSON it reads back as, so its record verifies and `mendari phi rotate
  --check` recomputes its input hash; a decision on one with two keys that write alike (`1`
  and `"1"`) raises `ValueError` before anything is recorded, where a mix of key types raised
  `TypeError`. Nothing that was written changes: no table, chained event or payload key.
- **A pattern of an agent from a registry or a store is refused where RE2 would read it
  otherwise than `re`.** A registry refuses to publish it, `mendari archive verify` refuses an
  archive holding it, and an agent already pulled or cached with it no longer loads, each saying
  what to write instead (`docs/guides/authoring-an-agent.md`, *Patterns run on RE2*): a `\B`
  where the text may be empty (`\B`, `a*\B`, a schema's `pattern: "\\B"`, which let an empty
  value through); `\S`, `\W` or `\D`, or a class leaving out `\s`, `\w` or `\d`, inside
  `(?a:...)`, where the class as a whole matches more in ASCII (`(?a:\S)`; `(?a:[^\W\d])` is
  accepted); and a negatable rule's pattern (`negatable: true`, in an agent with
  `negation_cues`) that may match no characters, repeats what may match none, or uses `$`
  (`pain$`: write `pain\Z`). A rule that is not negatable, and a schema's pattern, keep these:
  they read only whether a pattern matches, where the engines agree. Agents of this release,
  and an operator's own, run on `re` and are not affected.
- **A rate that does not divide its period admits no more than it says.** A bucket refills one
  request every whole millisecond or more, rounded up: `decide=700/s` admits 500 a second past
  its burst (it admitted 1,000), and a rate above 1,000 a second is held to 1,000. The defaults
  divide exactly and do not change; health shows the rate as set. Write a rate whose count
  divides its period in milliseconds (`decide=500/s` or `1000/s`, not `700/s`).
- **The daily cap's `Retry-After` is exact where a zone's clock moves across midnight**
  (`MENDARI_TIMEZONE`, `MENDARI_PRINCIPAL_DAILY_LIMIT`): where a clock is put back over
  midnight it named the midnight already past (1 s, not 3,600), and where one is put forward
  over it, the instant the clock moves.
- **A store refused as busy a thousand times or more raises `StoreBusy`**, as every refusal
  before it, where it raised `OverflowError`.
- **A request path holding a control character is a `404`, before any check**: a C0 control
  or DEL, sent encoded (`%0A`, `%09`, `%00`, `%7F`), in the engine and in the registry, mounted
  or served alone, liveness included. Python's `$` takes a final line break, so a path with one
  after a route's was answered by that route (`POST /api/agents/{namespace}/{name}/decide%0A`
  decided) while the checks that compare a path exactly read it as no route of theirs:
  `/auth/token%0A` was not counted against the token rate. No route's path holds such a
  character.
- **A value with a line break after it is refused where the value is checked whole**, as one
  with any other character after it was: a rate in `MENDARI_RATE_LIMITS` (`decide=600/min`),
  a card's evidence link, a local model's name in a monitoring report, a dataset's name, a
  baseline's question and label, an EHR's OAuth error code, a FHIR reference to read from a
  server. A FHIR date with one after it (`2024-01-01` and a line break) no longer gives a
  medication's stop date.

An agent digest names one set of files
([ADR-0034](docs/decisions/ADR-0034-an-agent-digest-names-one-set-of-files.md)). The digest marks
where each file ends with a NUL byte, so a file that holds one can carry the files of another
set, and two sets of files can share one digest: an approval of the first then lets the second
automate. No agent measured holds such a file, and no digest changes: every release from 0.3.0
computes the same name for every agent, nothing migrates, and `mendari-engine/3` and
`mendari-registry/2` stay as they are. It comes in two steps; the first:

- **A version one of whose covered files holds a NUL byte is refused where it comes in**: a
  store's upload, copy and edit, a pull into a store, and a registry's publish (`422`, naming
  the file, before anything is extracted or loaded). An upload that reads as a person's details
  is refused for that first, as before. A file the digest does not cover (the top-level
  `evals/`, a `DECISION_CARD.md`, a hidden entry) may hold one.
- **`mendari store verify` and `mendari registry verify` list the versions held already that
  hold one.** The store's, under `nul_bytes`, with each one's organization, agent, version,
  digest and file, and each approval in force under one of their digests, in any organization;
  the registry's, after its chain's lines. Neither is a problem: such a version hashes to its
  digest, and the exit status stays about integrity. Count them on every database before the
  second step refuses them wherever an agent is loaded (ADR-0034, Migration).
- **Two organizations' versions that share a digest each load their own.** A store's cache kept
  an uploaded version under its digest alone, so once one organization's was built, another
  organization's request for its own was answered with it. Each organization's is now built for
  it alone.
- **Two versions of an agent that share a digest are counted, corrected and grouped apart** on a
  registry: a site's live result is one per version and digest, configuration and dataset; a
  correction supersedes a report of the same version only; and the agent's tickets and site
  evidence are grouped by version and digest. For a version whose digest is its own, nothing
  changes.

## 0.3.1

Four ways input someone else wrote could stop or break a running Mendari are closed. Each was
found by sending such input to its parsers and routes, and each was in every release so far.
Nothing changes for an input or an agent within the bounds below: no decision is different, no
record and no chained event. What a deployer may notice is what is now refused.

- **A request body nested more than 64 deep is refused, `422`, before its route has it.**
  Objects and lists inside each other, in a JSON body, on every route (an OperationOutcome on
  FHIR routes): "a request body nests more than 64 deep (objects and lists inside each other)".
  The depth is counted from the body's bytes as they are read, and the body is refused at the
  part of it that passes the bound: nothing of it is parsed, and no more of it is read. The
  same input is refused wherever else one is given, for every agent, and nothing of it is kept:
  by `Decision.decide`, by `mendari decide`, by the `decide` tool of `mendari mcp` (a tool
  error), in a dataset's file (by its line, when the dataset is read) and in an agent's own
  test (by its case, in `mendari validate`). Until now such an input was decided and recorded:
  as any other input by an agent whose schema allows it (a tree that refers back to itself), as
  a `BLOCK` by every other agent. From 256 levels its record then broke the trail: every read
  that showed it, `GET /api/audit` and `GET /api/audit/{id}`, answered `500`, for every caller.
  Real inputs are far from the bound: the inputs of every dataset shipped here nest 2 or 3
  deep, and the deepest of HL7's 5,309 R4 examples 22 (27 at most inside a bundle inside a CDS
  Hooks request or a `$decide`). An agent from a registry or a store still refuses, in a
  decision it records, an input nested more than 32 values deep.
- **A record kept before the bound reads again.** A decision whose kept input nests past the
  bound is shown with the input down to it, and `"(nested more than 64 deep: not shown)"` in
  place of each object or list below, wherever it is read (`GET /api/audit`,
  `GET /api/audit/{id}`, the review queue, an export). What is kept is unchanged: its hash and
  the chain verify as before.
- **A pattern is refused by reading it, before anything is compiled.** `a{1,99999}`, ten
  characters, took RE2 13 s to compile, and longer with the count, as its square. Compiling
  holds the interpreter, so loading one agent from a registry or an organization's store
  stopped every request of the process, health checks included. Now:
  - for every agent, the ranges of a pattern's classes name at most 1,000,000 characters in
    all, counted to U+FFFF (`[\u0000-\uffff]` names 65,536; a class that says what it leaves
    out, `[^...]`, names only that): `re` walks every one of them to compile a class;
  - for an agent from a registry or a store, a pattern's counts make at most 3,000 copies of
    its parts (its characters, classes, `.`s, anchors and boundaries, each as often as the
    counts around it repeat it: `a{1,50}` is 50), where the bound was 1,000,000 characters and
    classes; and it is written out for RE2 as at most 1,000,000 characters (a `\w` or `\W` is
    about 12,000 wherever it stands, and a count over 1,000 is written once for each thousand);
  - such an agent's caps (500 pattern runs and a size of 3,000 on one input) are applied
    before any of its patterns is compiled.

  A pattern past one of these makes its agent invalid at load, named by file and rule, in
  words that say what to write instead. Where the bounds were measured, no pattern within them
  took more than 0.27 s to check (a count of 3,000: 0.06 s at most), and every pattern of the
  demo agent and of the test fixtures is under a tenth of each. What loaded before and is now
  refused: for any agent, a pattern with sixteen or more classes of a whole range; for an agent
  from a registry or a store, a pattern of more than 3,000 copies that none of its variants ran
  (one that ran was past the agent's size cap already), a count of more than 3,000 around
  anchors or boundaries alone, and some 85 or more `\w`, `\W` or classes as large written out
  side by side (a count writes one).
- **`mendari mcp`: no message ends the session.** A tool call whose argument's name held half a
  character (a lone surrogate) was answered with an error that repeated the name, which
  standard output refused: the command ended, and the next message was never answered. Answers
  are now written as JSON in ASCII alone, a line of input that is not UTF-8 is that message's
  parse error, and an id that is not a string or a finite number is never repeated. An error no
  longer repeats an argument's, a tool's or a method's name: `unknown arguments: extra` is now
  `an argument this tool does not take: it takes after, agent and input`.
- **`mendari bulk dataset` names the file and the line it could not read.** A file that is not
  UTF-8, a line nested past the parser's depth and an integer past Python's digit limit are
  each `<file>:<line>:` and `not UTF-8 text`, `nested too deep to read` or `not JSON`, where
  the command line named no file or said `unexpected RecursionError`. A resource whose `id`,
  `subject` or `identifier` is not what FHIR has there (a list where a text belongs) names no
  patient and no case, where it was an `unexpected TypeError`.

## 0.3.0

Workflow runs link related decisions of an agent into one auditable run
([ADR-0030](docs/decisions/ADR-0030-a-workflow-run-links-decisions.md)): pass `?after=<id>` or
`X-Mendari-After` on `/api/agents/{namespace}/{name}/decide`, `/api/agents/{namespace}/{name}/fhir/decide`
or `/fhir/$decide` (or `after` on `mendari mcp`'s `decide`), and
read the run whole at `GET /api/workflow-runs/{decision_id}` or in the console at
`#workflow-run/<id>`. Whenever any earlier decision in the workflow run waits for a person, was
blocked, or was made by another version of the agent, automation is lowered to a person
(`apply_policy` step 9, never lifted). Unlinked live decisions keep their exact record and hash;
below is everything a one-decision agent or caller may notice.

- **Every served FHIR `Task` now carries `groupIdentifier`**
  (`https://mendari.co/fhir/NamingSystem/workflow-run-id`, published at
  `/fhir/NamingSystem/workflow-run-id`), set to the workflow run's id (the decision's own id when
  it started a run). Search a workflow run's tasks with `GET /fhir/Task?group-identifier=<id>`
  (scoped credentials with `system/Task.s` / `system/Task.rs` read workflow runs here;
  `GET /api/workflow-runs/{decision_id}` returns `403` to scoped credentials per ADR-0004).
- **`shadow` in every shadow decision's record and answer:** every shadow decision now records
  `shadow: {"held_from": "<outcome>"}`, not only those held from `AUTO`. Live and shadow decisions
  cannot share a workflow run (`409`); inside a shadow workflow run, an earlier step held from
  `AUTO` by shadow mode alone counts as settled so a shadow run shows how far a workflow would
  have automated without a person.
- **`workflow_run` in every linked decision's record and answer:** `{id, after, upstream}` (the
  run's id, the immediate parents, and each transitive earlier decision's state and version as
  read when this step decided). Live unlinked decisions carry neither `workflow_run` nor `shadow`.
- **Five new keys on decision items** (`GET /api/audit`, `GET /api/audit/{id}`, `GET /api/review`):
  `workflow_run_id`, `after_ids`, `agent_digest` and `held_from` (each nullable), plus
  `followed_by` on `GET /api/audit/{id}` and `GET /api/review` for a workflow run's first decision
  when one or more decisions follow it.
- **`POST /fhir/$decide` now takes shadow mode** (and `after`), where it previously ignored the
  `X-Mendari-Shadow` header.
- **Shadow mode is now read from every value sent** (all `shadow` query parameters and all
  `X-Mendari-Shadow` header values), with **any yes winning** over a no.
- **Unified shadow parsing across header and query:** `X-Mendari-Shadow` now takes the query
  parameter's words in any letter case (`true`, `false`, `1`, `0`, `yes`, `no`, `on`, `off`, `t`,
  `f`, `y`, `n`):
  - `t` and `y` in `X-Mendari-Shadow`, read as live until now, now mean shadow;
  - a header value that is neither a yes nor a no, read as live until now, is now refused (`422`);
  - the query parameter's own words are unchanged, and spaces around a query value, refused until
    now, are stripped and read.
- **`after` and shadow mode are refused (`422`) on deciding routes that do not take them**
  (`POST /cds-services/{service_id}` and `POST /api/smart/decide`), instead of being dropped
  silently.
- **Database migration (`mendari-engine/3`, ADR-0028):** adds nullable columns `workflow_run_id`,
  `after_ids`, `agent_digest` and `held_from` to `decisions`, adds partial index
  `decisions_workflow_run` on `(workflow_run_id) WHERE workflow_run_id IS NOT NULL`, and advances
  the write fence trigger. Run `mendari migrate` (or
  `./mendari-site upgrade`) before starting 0.3.0; older releases (0.1.2, 0.2.0, 0.2.1 and 0.2.2)
  are at older marks and cannot open or write a mark-3 database (no earlier release shares
  `mendari-engine/3`, so going back from 0.3.0 means restoring a pre-upgrade backup).

## 0.2.2

Every wait is bounded
([ADR-0029](docs/decisions/ADR-0029-every-wait-is-bounded.md)). An overloaded deployment was
slow without end: a writer that stalled with the audit chain's lock stopped every write of every
organization, four waiting writers took every connection a process had, and forty decisions
waiting on a slow model took every thread, liveness's and the review queue's included. Now each
wait has a bound, and past it the answer is a `503` with a `Retry-After` drawn between 1 and 3 s.
It changes no table, so it can be taken back to 0.2.1, and no decision in normal running: the
demo agent's evaluation is as it was (326 of its 600 test cases automate).

- **Every transaction begins with its bounds** (Postgres), in the one statement that begins it:
  how long it waits for a lock (`MENDARI_DB_LOCK_WAIT_S`, 5 s), runs a statement
  (`MENDARI_DB_STATEMENT_S`, 30 s) and sits idle (`MENDARI_DB_IDLE_S`, 15 s); a verification, an
  export and what a store's open changes (a migration, the tables and indexes it makes) for 10
  minutes. A store's open reads its schema with the ordinary bounds, so a cold start whose
  database stops answering then is refused within 35 s, and started again by its platform,
  where it waited 10 minutes. A holder that stops (a frozen instance) is ended by the
  database after the idle bound, which frees the chain's lock. An exclusive session and a
  snapshot make one round trip fewer than before (every request in the round-trip baseline: one
  fewer). SQLite's busy timeout is the lock's bound. A migration's wait for a table is the same
  setting. Each bound is off at 0. A store's open (a cold start, the break-glass) whose schema
  is current waits for no table.
- **A wait the database cannot end ends on the client.** Every connection is made with a bound
  on making it (the connection's) and with TCP keepalives, so a database host that is gone is
  given up in about a minute. A statement, `BEGIN` or `COMMIT` whose server, or pooler,
  stopped answering with its connection open (frozen, stuck) is ended past its bound and 5 s
  more, and the pool's check of a connection when the wait for one ends (half a second at
  least, so that a connection that answers is never cut): refused as busy, or, a `COMMIT`, as a
  lost connection, its outcome unknown.
  Connection settings your database URL sets itself (`keepalives_idle`, `connect_timeout`) are
  kept. The server runs on Linux, as every deployment Mendari documents does: Windows, where the
  client cannot end such a wait, is no server platform of Mendari's.
- **Readers no longer wait behind the audit chain's writers:** each store has four connections
  for reads (`MENDARI_DB_POOL`) and two for writes to the chain (`MENDARI_DB_WRITERS`), and a
  wait for one is 30 s at most (`MENDARI_DB_CONNECT_WAIT_S`). Six connections a store and a
  process, where there were four: twelve where the registry is served by the engine. The
  counters a decision writes (a daily budget, a rate limit's bucket) still use the readers'
  connections: behind a row a frozen instance holds, each waits the lock's bound at most (5 s),
  and under load reads waited up to 10 s until the database ended the holder at the idle bound
  (15 s), as the decision record measured. Keeping them apart is for a later release.
- **A decision that was paid for is not thrown away.** Its record is tried again, after a wait
  drawn at random, until its deadline, each try's waits ending by then too (by the drain's end
  once a stop comes); if it still cannot be recorded, the answer is a `503`
  (`DecisionUnrecorded`: it is kept nowhere and has no effect), what its model calls used is in
  the usage ledger, and the security log says `decide.unrecorded`. A remote call whose daily
  budget the database is too busy to count is not made, and spends none of its organization's
  quota, and a hold or a registry's approval it is too busy to read once the models have
  answered is taken as the stricter answer: either way the decision, recorded, goes to a
  person. A hold is tried again for a minute, from the console and the API and from
  `mendari automation hold`, which reads and opens the database in each try, each of its waits
  ending with the minute.
- **An evaluation the deployment cut short is never kept.** A failure Mendari knows for certain
  arose on its own side is the deployment's: a busy store (the call's daily budget that could
  not be counted, the organization's connection for the agent that could not be read), a stop
  (from the signal it makes no new call, and one under way then is not kept: the drain fails its
  calls as `timeout`), a daily count that ran out part-way (the deployment's budget,
  `MENDARI_LLM_DAILY_LIMIT`, or the organization's evaluation quota, `eval_llm`), its
  connections to the services it calls all in use, its host short of what a connection needs at
  every address of the service (open files, memory), its own egress proxy out of reach or
  outbound settings that make no call, and its own account at an `llm` variant's model provider
  refusing its key, its credit or its rate, or a key or a sealed token it cannot send. An
  evaluation would count each call not made as an answer that failed, and so read safer than the
  agent is: it makes no call after the cut, the route saves nothing, and a store job's slice
  keeps the cases it decided whole before the one it was deciding, drops that one and gives its
  claim back, so the next call, another instance's after a stop, takes it at once (below). The
  answer says what to do: a busy store's is a `503` (`EvaluationUnrecorded`: run it again in a
  moment), a stop's, a full pool's and a host's a `503` (`EvaluationCut`: run it again), each
  with its `Retry-After`; a count's a `429` until midnight (raise the budget or the quota, or run
  it again tomorrow), the model provider's rate limit, where the run could not wait it out
  (below), a `429` with the provider's own time; the deployment's egress, keys, credit or a
  sealed token a `503` with no `Retry-After`, which says who sets it right. An evaluation over
  its quota used to be kept, its
  calls left counted as `quota_exhausted` failures, and one its model provider turned away, its
  cases counted as the agent's failures. What is the agent's is kept as it is: every answer of
  the agent's own service, whatever its status and whoever holds its token, a connection that
  fails, and a service that runs past its own timeout or the decision's deadline, as it would
  for a live decision. The connection check is refused the same way, never "it could not
  answer": a token this deployment's keys cannot open is a `503` that says to set it again,
  where it was the check's own result. An evaluation that was paid for is kept as a decision's
  record is: its report, or a slice's cases, tried again until the deadline (`mendari eval --db`
  too), else what its calls used is in the usage ledger, the answer is a `503` and the security
  log says `eval.unrecorded`, with the reason. A job's calls are now in the usage ledger too,
  each slice's with its cases.
- **An evaluation waits its model account's rate limit out, and finishes.** A model provider's
  `429` on the deployment's own account says nothing of the agent, so the cases it turned away
  are never counted as the agent's failures. A run now waits the time the provider names (half
  a second, doubling, where it names none) and asks again, one call at a time from the first
  refusal, where it would have been cut there, kept nothing, begun again at the same pace and
  been billed for each try. A wait is 65 s at most and a call's waits about three minutes in
  all, so a limit counted by the minute is waited for and one counted by the hour or the day is
  not: then the answer is a `429` with the provider's own time. `mendari eval` waits as long as
  the account's pace takes, and Ctrl-C ends it at once. The evaluation route waits about two
  minutes in all, then answers `429` and says how many calls the account answered, so that
  fewer cases can be asked for (`limit`); a draft's tests in the agent store, one request,
  wait that long in all too. An evaluation job goes at the account's pace: a slice that meets
  the limit keeps the cases it decided and says when to advance the job again, the provider's
  time, which the console waits out: beside the job's progress (`retry_after`, in a `200`), or
  as `429` `JobWaiting` where it kept no case. One that could not finish a case it had paid
  calls for answers `429` `JobCaseUnfinished` with no `Retry-After` and `"paid_again": true`,
  and records a pause marker with the job so every unconfirmed advance (including a held
  caller's own follow-up, a second window, a reload, or a resend) is refused with that same
  refusal until an advance sends `{"pay_again": true}`, so no call is paid for twice unasked. A
  job counts each of its calls once
  against the daily budget and its organization's `eval_llm` quota, however its slices fall: a
  quota sized to a job's own calls carries it through a rate limit. While it waits, an
  evaluation uses its account's whole pace, and live decisions on the same key are turned away
  and go to a person: give evaluations a key of their own where that matters, or run them when
  live traffic is low. A live decision is unchanged (one more try, after 2 s at most), and so is
  every answer of the agent's own service, its `429` too.
- **A job advanced from two places waits for its slice, and is never started over.** A call
  for a job whose slice another call holds (a colleague's console, or an advance whose answer
  was lost while its slice still ran) did nothing and said nothing, so the console asked
  again at once: with the rate limit on, a person's whole allowance of the agent store's
  writes in under a second. The answer now says `held`, with `retry_after` beside the job's
  progress and the words in `detail`: 15 s, the time that limit takes to give one write back
  (your own interval where you set `store` lower), so waiting costs none of the allowance.
  The console waits that out, from the Agents view's Evaluate dialog and from a job's own
  button alike, until the other call's claim has ended (`held_s`, in the answer), and then
  gives the job back to the person. It asks only while the person is there: the job's button
  while its view is shown, the dialog while it is open, and closing the dialog while it waits
  cancels its waits; the job keeps what it decided. While it is open, the dialog keeps the job
  it made until that job has ended: pressed again after a refusal, or once its own advances are
  spent, it advances that job, where it made a new one that decided, and paid for, every case
  again. And a job's call that met a busy store once it had the job's step says what the job
  keeps and what advancing it again does (a `503` `StoreBusy` still, to send again), where it
  said that nothing was changed: false of a call that had kept the job's last cases before its
  report's write was refused.
- **A job's slice never throws away a case it decided whole, and never invites a resend that
  pays again.** A slice the deployment cut short (a store busy past its own bound, a stop,
  connections all in use, a host short of resources) kept none of its cases, though their
  figures were the agent's own, and its `503` with a `Retry-After` was sent again by the console
  within 15 s: the next slice decided those cases again and paid for their calls again, with no
  word to the person. Whatever ends a slice early now (its account's limit, its own time, a busy
  store, a stop, connections, the host, a daily count, its way out, its account refused), it
  keeps every case it decided whole and drops only the one it was deciding, its calls counted
  in the usage ledger; a stop keeps the case under way at the signal too where its decision
  returned before the drain ended. Where advancing again would pay again for calls already paid
  (that case had some, or a save could not keep the slice's cases), the answer carries no
  `Retry-After`, marks `"paid_again": true`, and says what advancing again pays for, and the job
  atomically stores that refusal as a pause marker (`claim = "paused:..."`, `claimed_until =
  NULL`, no schema change) as it releases its claim. Any later advance without
  `{"pay_again": true}` — a held console's 15 s follow-up, a second window, a reload, or a
  resend — receives the same refusal and decides nothing; the console sends `{"pay_again": true}`
  only on the very first request of an explicit press made after showing that refusal (never on
  any automatic retry or subsequent slice). A slice that paid for nothing it cannot keep keeps
  its `Retry-After` where its cause has one. And
  the slice's own time is not a busy store: a case begins only with room for its own first waits
  on the database (a first try of a wait, 2.5 s), so that another decision counting its call
  beside it no longer cuts the slice as "the database was busy"; a wait whose bound was what the
  slice's time left, not the store's own, ends the slice at the case under way, with a wait to
  ask again (`short_s`) at its first call and `JobCaseUnfinished` (`time`, a `503` with no
  `Retry-After`) part-way through.
- **A job's slice holds its job for as long as it can run, and no longer.** A slice whose last
  case ran to the decision's deadline outlived its claim of two minutes, and a second caller
  took it, decided the same cases and paid for their calls twice. A slice is one request now,
  with a time of its own, 290 s (`SLICE_REQUEST_S`: Vercel's 300 s for a request, less 10 s),
  which its claim on the job covers; every wait of the slice ends inside it, so no slice
  outlives its claim. It starts a case only where the decision's deadline, the case's own
  first waits and the room its save needs still fit (with the deadline at its default, for
  20 s; at 270 s, for 9 s), and waits for its model account part-way through a case only where
  that wait fits too; a slice that had no time left for one case starts none and says so,
  beside the job's progress. A call
  whose own slice lost the job to another call says how many cases it decided and could not
  keep (`lost`), never that it did nothing. The alert a reached quota posts from a slice is
  waited for no longer than the slice's time leaves, less the room the call's own waits after it
  keep. The job's own button asks while the Agent store's Results tab is shown, however often
  the view is painted again (choosing another agent in the header paints it again: the button
  stopped there), and a job it runs is shown running on the new paint. And every time named to
  a person is said as it is, rounded up to the second, where minutes were rounded to the
  nearest ("ends in 2 min at the latest" of a claim of 150 s).
- **In an evaluation, a decision's deadline and its latency count the agent's side only.** A
  slow store before a call (its budget's count, its organization's connection) used up the
  decision's deadline, and the call that was never made was counted as the agent's `timeout` in
  a report that was kept. An evaluation's waits on Mendari's own side no longer take from the
  service's time (the alert a reached quota sends among them), and a report's latency says how
  long the agent took. Nor do they take from the second of CPU an agent from a registry or the
  agent store has for its patterns, in an evaluation or in a live decision. A live decision's
  deadline is one clock, as before. An evaluation the deployment cut short may have counted
  against the daily budget, and the organization's quota, one call for each of its workers that
  it never made; the usage ledger counts only calls made.
- **Every figure made of an agent's answers is refused when the deployment stopped one of its
  calls**, as an evaluation is: `mendari test` and a draft's tests in the agent store (a test
  that expects no automation passed when its call was not made), `mendari written eval` and
  `mendari written round create` (the agent's texts and the judge's grades), `mendari probe`,
  and `mendari calibrate`. Each kept what it had and said nothing; each says now what stopped
  it, and waits its model account's rate limit out as an evaluation does.
- **No call waits for one of Mendari's own connections, nor for a name's lookup past its time.**
  The connections to the services Mendari calls held 64 (32 for connections set in the console),
  and a call that waited for one past its timeout failed as its service's `timeout`. Each pool
  now holds one for every call the work at once admits (228 by default, sized from
  `MENDARI_MAX_DECISIONS`; a command's `--workers`), a call that finds none fails at once, and a
  call's own timeout begins once it has its connection: the decision's deadline bounds the
  whole. A name's lookup, which no bound covered (a resolver that did not answer held a call 10
  s), is held to what remains of its call, one lookup for every call to the same name, and
  setting a connection's address looks its name up apart, at a person's pace; setting a
  connection's address whose name this server cannot look up now is a `503` to send again, where
  it waited for the resolver and was refused as an address this deployment may not call
  (`invalid_endpoint`).
- **Slow models cannot starve the rest:** the thread pool is `MENDARI_THREADS` (40), and at most
  `MENDARI_MAX_DECISIONS` (32) pieces of work that call a model run at once, four of them kept
  for CDS Hooks and, where there is more than one organization, half of them at most for one
  (`MENDARI_MAX_DECISIONS_PER_ORG`). One more is refused at once (`Overloaded`), before its rate
  limit and its daily cap, so it spends neither.
- **Work that cannot be done now is never taken for work that failed.** A busy store, a store
  that writes nothing and a full process share one base, `Unavailable` (a `MendariError` still),
  and wherever Mendari turns an error into an answer of its own it lets them through first, as
  a `503` in the route's own shape (OAuth's `temporarily_unavailable` at the token endpoint, a
  page where a person signs in or is launched from an EHR, an OperationOutcome on FHIR routes,
  `transient`, and a `Retry-After` a CDS client's page may read), with a `Retry-After` for a
  busy store and a full process. A store this instance may not write is a `503` with no
  `Retry-After` (`no-store` on FHIR routes, where it said `not-supported`): asked again soon it
  changes nothing, so run the migration, or the release that wrote the database. A promoted
  store agent is
  no longer a `404` for a few seconds, an evaluation job is no longer failed for good, a draft's
  tests, a job and a comparison are no longer a `422`, the registry (on its own and under the
  engine) no longer answers a `500`, and an agent's connection that could not be read is the
  provider's `unavailable`, not a token that does not open. A test holds every such place in the
  package to it.
- **Mendari's own callers ask again** a `503` that says when (`Retry-After`), after those seconds,
  three tries in all: the console, the Hub's pages, the command line against a registry (`mendari
  pull`, `push`, `search`, ...) and the console's Hub view, and the sandbox's worker and scripts;
  the one-machine install's daily jobs five times, 3 s apart, where one busy moment used to fail
  the day. None sends again a `503` without a `Retry-After`, nor a request whose answer never
  came: until requests carry an idempotency key, that could be a second decision. [Using the
  API](docs/guides/api.md#when-to-try-again) says the same to every caller.
- **A `503` with a `Retry-After` kept nothing of its request.** The server records what each
  request's work commits, and one that meets a busy store after it kept something is answered
  so (`PartlyDone`: no `Retry-After`, and the security log says `store.partial`), never "try
  again": sent again, it could do twice what it kept. A count of what a request spends, or a
  write a request sent again repeats harmlessly (an agent's deployment record, an evaluation
  job's step, whose claim, cases, report and state a job sent again takes up where it stopped, a
  scheduled job's progress, an alert's delivery), is no part of it. Where a route can say what it
  did, it does: a CDS
  order hook that recorded some of its orders answers with their cards and a card naming the
  orders it did not decide; a store's new version (an upload, a copy, an edit, an agent added
  from a registry) and a registry's publish, review, recall and deletion are answered from what
  their transaction wrote; an upload in parts, or a dataset, keeps its parts until it is kept or
  refused; and a read that answers once the work is kept is tried again for ten seconds, its
  first try given 2 s at least, as the record's is. A secret shown once is answered from the
  write that keeps it, never from a read after it: a publisher token's mint and a site's ticket
  read themselves back, and a busy store there kept the token, or the ticket's secret, without
  ever showing it.
- **Liveness has a route of its own,** `GET /api/health/live`, with no thread, no credential and
  no database: the one-machine install, the image's health check and the Kubernetes example ask
  it.
- **A stop drains:** told to stop, the server takes no new connection, and each decision in
  flight ends by `MENDARI_DRAIN_S` (30 s), recorded, with a provider that failed where its time
  ran out; every wait on the database that begins after the stop ends with the drain too (the
  pool's check of a connection excepted, which has half a second at least), but for the last
  steps of work kept or cut as it ends: a decision's record, the read that answers it (FHIR
  `$decide`'s: it was given a millisecond, and answered `503`) and a job's claim given back
  have 2 s at least for their first try, in the six seconds the server waits past the drain.
  What
  is under way keeps its time: a call its own timeout, at most its decision's deadline, and a
  wait on the database its bound (a free connection, a statement: 30 s; a lock: 5 s). So
  `mendari serve` refuses a drain the operator set shorter than the longest of them an agent
  served there may have under way, naming it, and says so of the default drain, with what to
  set; it names each bound you turned off (0), whose wait no drain covers, and starts; what is
  still running six seconds after the drain is cut, and the security log says how
  many (`stop.cut`). The one-machine install gives its engine 40 s to stop, both set in `.env`
  (`MENDARI_DRAIN_S`, `SITE_ENGINE_STOP_GRACE`); the Kubernetes example waits 5 s before the
  signal (`preStop`), while the pod leaves its Service, and gives it 45 s.
- **An input's shape is checked in the memory its depth takes.** An agent from a registry or a
  store refuses an input of more than 10,000 values, or nested more than 32 deep. A list of two
  million values (a 4 MiB body, the default limit) was copied whole, about 144 MiB, before it was
  refused; it is now refused once 10,000 were counted, holding one place for each level. Every
  input is told what it was told before, in the same order.
- **What to do when you upgrade:** nothing, unless your database or pooler accepts few
  connections: count six for each store an instance opens (twelve with the registry under the
  engine) and set `MENDARI_DB_POOL` and `MENDARI_DB_WRITERS` if that is too many; or your host
  allows a process few open files (`ulimit -n`): with every slot taken by an evaluation, an
  instance may hold 228 connections to the services it calls at once, and up to 48 more kept
  alive; or an agent you serve may call for longer than 30 s (its service's or its LLM's
  timeout, held to the decision's deadline), which `mendari serve` says when it starts: give the
  drain that time (`MENDARI_DRAIN_S`) and the container ten seconds more to stop (on the
  one-machine install, both in `.env`: `SITE_ENGINE_STOP_GRACE`), and on Kubernetes the
  `preStop` wait on top, which its grace period covers too (the example's: the drain and 15 s).
  Going back to 0.2.1 works as before: the one-machine install's checks fall back to
  `/api/health` for an engine without liveness's route; on Kubernetes, take the manifest back
  with the image (as `kubectl rollout undo` does), since 0.2.1 has no `/api/health/live` for the
  probe. The settings and how to choose them are in [Deploying with real patient
  data](docs/deploying-with-phi.md#4-limits-and-quotas). CI's `older-releases` job checks going
  back: the released 0.2.1, installed from PyPI, and this release write to one database in turn,
  an engine of each and 0.2.1's running server beside this release, each resolving a review the
  other left, and the chain verifies with both.

It is also the first release whose images are signed, and the first that checks what it
published.

- **A release's images are signed, and say where they came from.** Each image a release pushes,
  and the image of its corresponding source, carries a Sigstore signature and a SLSA build
  provenance attestation, kept in the registry beside it. Both are made for the release
  workflow run from the release's tag, with a certificate issued to that one run (no signing
  key exists), and both are about the image's digest. `cosign verify` and
  `cosign verify-attestation` check them with no account. The SBOM stays inside each image's
  index. Releases up to 0.2.1 are not signed.
- **The package rebuilds to the same bytes.** A release stamps every file of the wheel and the
  source distribution with the time of the tagged commit, and compares what it is about to
  publish with a second build made elsewhere. To rebuild one yourself:
  `SOURCE_DATE_EPOCH="$(git log -1 --format=%ct)" uv build` at the tag (for 0.2.1 and earlier,
  plain `uv build`: they rebuild to the files PyPI serves too).
- **A release checks what it published**, as anyone can, with no credential: the files PyPI
  serves and their provenance, a clean install, each image's index, SBOMs, signature and
  provenance, and a pull. `scripts/verify_release.py --version <version>` runs the same checks
  for any release, and the new page
  [Verifying a release](docs/operations/verifying-a-release.md) gives the commands one by one.

Three of its dependencies moved:

- **cryptography 51.0.1 at the least:** built with OpenSSL 4.1.1 (as 51.0.0 is) and without
  51.0.0's two Fernet regressions, the first release with no known advisory. OpenSSL 4.0.3 fixed
  fourteen CVEs in the 4.0.2 that 0.2.1's lock held (the advisory of 29 September 2026), and
  4.0.4 and 4.1.1 sixteen more. Mendari signs and keeps its PHI keys with it, and nothing of how
  it does changes.
- **opentelemetry-api below 1.46.** FastAPI 0.165.1 passes that library's `get_logger` its
  optional arguments by position, and its 1.46.0 (4 December 2026) made them keyword-only, so
  every request an install made without the lock answered failed. The bound goes once a FastAPI
  release calls it by keyword. An install of 0.2.1 made since then fails the same way: install
  this release, or add `opentelemetry-api<1.46`.
- **tzdata 2026.6 in the lock** (used by the image and Vercel; the dependency floor stays
  `tzdata>=2026.4`): Cuba stays at -04 (it did not fall back on 1 November 2026), where a
  deployment takes its time zones from this package (serverless hosts, slim images).

## 0.2.1

An older writer is refused by the database
([ADR-0028](docs/decisions/ADR-0028-an-older-writer-is-refused-by-the-database.md)). 0.2.0
changed what a writer must do and kept the database's mark, so a 0.1.2 engine could open a 0.2.0
database and resolve its reviews by the old rules; and raising a mark stopped no engine that was
already running. This release raises the marks and makes the database itself refuse what an
older engine chains, and everything in the same transaction: its decisions, reviews, actions,
held texts, notes, holds and approvals. **It cannot be undone:** once this release has migrated
a database, 0.2.0 and 0.1.2 cannot open it, and going back is a restore of a backup made before.
It changes no decision: the demo agent's evaluation is as it was (326 of its 600 test cases
automate).

- **What to do when you upgrade.** Stop every engine of the older release that serves the
  database, back it up, and run `mendari migrate --db <the database>` with this release
  (`--check` first says what it would do, and writes nothing); then start this release.
  Stopping the older engines stays your step: the database refuses what they chain, not what
  they write outside the chain (below). A server no longer migrates its database when it
  starts: started on an older one, it reads it, writes nothing, says `not_migrated` on
  `/api/health/ready` and answers every write with a `503` that names `mendari migrate`, until
  it is restarted. `MENDARI_MIGRATE=on` makes a server migrate at its start.
- **The one-machine install:** update this folder first (`git pull`): the 0.2.0 script, run with
  the new image, migrates while the old engine serves. Then `./mendari-site upgrade` does all
  of it. It first asks the new image, read-only, whether the database needs migrating
  (`python -m mendari.install migrate --check`). Only when it does are the front, the jobs and
  the engine stopped, and the backup is then made with nothing writing; an upgrade that migrates
  nothing leaves the version running serving until the new one replaces it. If the migration
  fails before it changed anything, the version before starts again; if it stops after the
  engine's store migrated and before the registry's, nothing is started (the version before can
  no longer open the database) and running the upgrade again finishes it. The backup is noted
  for going back (`backups/.upgrade`) only once the migration says it migrated, a later run
  keeps the note of one that stopped between stores, the daily jobs never delete it, and the
  upgrade says to copy it off the machine. An upgrade run again on the version it recorded
  starts it when it does not serve.
- **The hosted entry point** migrates its database when a new release starts only where
  `MENDARI_MIGRATE=on` is set, as every other start: set it for Production and Preview, which
  each have a database of their own (a Neon branch each), and never for Development, where
  `vercel dev` with the project's settings pulled would migrate the database they name. An
  instance of the release before that is still warm answers a chained write with an error until
  the platform retires it. Across a mark, promote a release whole: a Rolling Release or a staged
  promotion keeps the older deployment serving part of production on a database it cannot open.
- **The marks** become `mendari-engine/2` and `mendari-registry/2`, by each store's first
  migration: a column on the chain's table, and the engine's day of monitoring (below). The
  migration took 0.09 s on Postgres and 0.01 s on SQLite for a store of 5,500 events.
- **The fence.** Every chained event names the mark its writer writes (`writer`, which no
  event's hash covers: the chain, its verification and every signed checkpoint are as they
  were), and a trigger on the chain's table (`audit_events`, `hub_events`) refuses one that names
  another or none, on SQLite and Postgres. An older release's insert is refused with nothing of
  its transaction kept, and with a message that says what to do and holds nothing of the row.
  What an older engine writes outside the chain goes on until it is stopped: sign-in sessions,
  a user's profile, OAuth tokens, rate buckets, usage counters, alert deliveries and the alerts
  they post, the scheduled jobs' records, checkpoints, capability versions and the agent
  store's upload parts; none of them makes or changes a decision, a review, an action, a held
  text, a note, a hold or an approval. An engine of this release that a newer one migrates under
  writes nothing more once it learns it, at its next chained write, at readiness when something
  asks it, or at a scheduled job's start: then every write is a `503` (`WriterFenced`),
  readiness says `fenced`, and the security log has `writer.fenced` (with `store.migrated` and
  `store.not_migrated`). A server that writes nothing answers a read only where reading writes
  nothing: with sign-in on, signing in, a session's refresh and a rate bucket are writes, so most
  routes answer `503` and nobody can sign in. Read its state from readiness and the log.
- **`mendari migrate --db`** migrates every store the database holds (the engine's, and the
  registry's where its tables are), each in one transaction, and says what it did as each is
  done; `--check` writes nothing. On Postgres it waits 5 s at most for the chain's table, which
  a verification or an export holds while it reads it (meanwhile the table's readers and every
  chained write wait behind it): past that it changes nothing of that store, says so, and is
  run again. A command that writes (`decide --db`, `eval --db`, `automation hold`, `phi purge`,
  `mcp`, ...) refuses an older database with the same words, a decision before any provider sees
  the case; a read-only one (`audit verify`) reads it.
- **Going back on the one-machine install.** `./mendari-site rollback` first asks the version
  before, read-only, whether it can open the database, and when it cannot (a migration it cannot
  read) says that going back is a restore of the backup the upgrade made, names the file and
  changes nothing; `./mendari-site rollback --restore <file>` does that restore with the version
  before. It asks before it changes anything. If its restore stops before the backup is in
  place, nothing of the database was replaced and the newer version is started again; if it
  stops after, nothing more is started, and it says which database is in use, whether automation
  is held, and the commands that finish it. It ends with the commands that list what to
  re-apply from the database it kept, run with the newer image. A rollback to a newer version
  that would migrate runs as an upgrade. `./mendari-site restore` migrates a backup an older
  release made, with the version that will serve it, before it writes to it, and says so when a
  backup was made by a newer Mendari.
- **Kubernetes and on-premises.** An upgrade that migrates is not a rolling one: stop the older
  release, back up, migrate by name, start the new one (`deploy/kubernetes/migrate.yaml`, the
  on-premises `migrate` step, `deploy/README.md`). The sandbox (`docker compose up`) migrates
  what an older release left in its volumes.
- **Going back on the hosted deployment** across a mark is a restore of the database (Neon's
  history: a branch from a point in time before the migration) and a deployment of the older
  release on it: never Instant Rollback, a Rolling Release or a staged promotion, each of which
  leaves production on a deployment that cannot open the database.
- **`mendari automation hold`** holds a Mendari store nothing has used yet, as a backup made
  before the first decision is once restored: it refused one as never used, and such a
  database, left unheld, could start automating once served. A database that holds no Mendari
  store is still refused, and nothing is made in it.
- **The scheduled monitor finishes and tells the truth.** It kept no place: a run that ran out of
  time was recorded `ok`, and the daily jobs said every agent was checked. Now the server keeps
  the day (`monitor_days`): a run claims each organization before it starts it, so two runs never
  take the same one, a claim a crashed run left is taken again after five minutes, and the next
  run goes on where the last stopped; a run that left some is recorded `partial` with how many, a
  finished day does nothing, and the first run of the next day sends one alert saying how many of
  the day's organizations were not monitored, and which. The System view's daily jobs check
  turns to attention when a day ended with organizations not checked (not at a partial run), and
  says how many were checked and how many were not; so does the one-machine install's job, which
  calls the monitor until none is left: six calls that start organizations at most, and while
  another run holds the rest, a call a minute, five minutes in all at most. The hosted schedule
  calls it at 09:00, 09:10 and 09:20 UTC.
- **The scheduled jobs of a server that may not write** (a newer release migrated its database,
  or it is on an older schema) answer `503` before any work, and each run's first read is the
  mark: such a server posts no pending alert again and records no run, delivery or checkpoint.
- **Readiness** reads the schema's mark with the chain's table, so an instance under a newer
  release's migration says `fenced` before its next write, when something asks it: the
  Kubernetes template's readiness probe does, `./mendari-site status` does when run, and on
  Vercel a status page or a probe of yours (the one-machine install's own healthcheck asks
  liveness, which reads nothing).
- **The registry** lists every kind of event it chains (`REGISTRY_EVENTS`) and refuses another,
  and its app answers a write with a `503` while its store writes nothing.

## 0.2.0

No free text is released unread
([ADR-0027](docs/decisions/ADR-0027-no-free-text-is-released-unread.md)). Until now what an
agent wrote came back with every decision, an action whose argument is free text was released
with an automated one, and confirming a label released every held action. This changes what a
decision returns and what a review takes, so it is a new minor version and not a patch to
0.1.2. The spec version stays `"0.4"`: no manifest key is added, and a manifest that was valid
is valid.

- **A decision's answer.** What an agent wrote (`outputs`) comes back only with a decision
  that waits for a person (`HUMAN_REVIEW`, `ABSTAIN`), as that person's draft. An automated or
  a blocked decision no longer returns it, and keeps none of it (`POST …/decide`,
  `mendari decide`). A decision whose agent wrote a text says where each stands, in its answer
  and its record: `written`, `held` or `not_released`, never the text. The outcome does not
  change: a text stops no label, and no action whose arguments are a menu, from automating. **If
  your caller sent the text of an automated decision, it has nothing to send for those now.**
  Send a text through an action a person releases, as the demo agent's `send_acknowledgement`
  is. A judge that clears a text when the decision is made is not built. `mendari demo` says
  what became of the acknowledgement its agent drafted: returned to nobody with the automated
  decision, read and released by the reviewer of the one that waited. The schema an agent's
  detail serves for its answers describes `written` and `outputs`.
- **What a text may hold.** A text an agent writes, a rationale and a tool's name lose the
  characters that are not seen and change what is: each becomes a space, as a control
  character does. `Take` + a right-to-left override + `01` is drawn "Take 10" and sent as
  "01", so a reviewer released something other than what they read, and variation selectors
  can carry words no eye sees. Every code point Unicode says is not shown by default goes (the
  soft hyphen, zero-width characters, fillers, the bidirectional controls, variation
  selectors, tag characters), with the line separators and the C1 controls; the joiners and
  the emoji selectors a script or an emoji needs stay.
- **A fix: one cut character made the audit trail unreadable.** A JSON string can hold half a
  character (a lone surrogate, as a system that cuts a text at a length counted in UTF-16
  units sends it). A message with one was decided and recorded, and the audit trail's list
  then answered 500 for every reader; in an answer's rationale or a tool's name it took the
  review queue down too. The same in 0.1.2. It is now read as U+FFFD, the replacement
  character, where a decision's input and a provider's answer enter: the message is decided,
  not refused, and its record is served.
- **Actions.** An action whose arguments can hold free text is never released without a person
  where its gate would be `auto`: a `write` or a `contact`, and a `read` or a `draft` of an
  agent nobody vouched for. Proposing one sends an automated decision to a person, with the
  reason `action '<name>' can carry free text and is never released without a person`.
  Arguments can hold free text unless they are a menu, a fixed set of values the manifest
  lists: every string an `enum` or a `const`, every number listed or an integer in a range of
  at most 100 values (as many as an `enum` may list), no array, and at most 1,000,000
  different arguments in all. An action with no schema is free text. **For an author:** an
  action meant to go without a person takes a menu. An identifier that is not enumerated
  counts as free text, and so do a dose given as a number, a number of days between 1 and 365
  (list the choices you mean) and any list; for several of a set of options, declare a yes or
  no for each. `mendari card` and the console's Card say which of your actions can hold free
  text. The bundled demo agent's two actions take a menu, so both are gated as before.
- **Reviews: a breaking change for a caller that only confirmed labels.**
  `POST /api/review/{id}` takes two more fields. `texts` gives each text the decision holds a
  verdict, `release` or `withhold`: a review of a decision that holds a text, without a verdict
  on each, is refused (`409`). `release_actions` names the held actions to release: one whose
  arguments can hold free text, one your caller asked for after the decision was made
  (`POST …/actions`; the queue says `source: request`), and every held action once a text is
  withheld, is released only when named. One left out is denied (`not_named`), and the review
  still succeeds: read `actions` in its answer. A decision with no text, whose actions came
  with the agent's answer and take no free text, is reviewed as before. The review queue and
  a decision's record list the held texts under `outputs`, and mark an action whose arguments
  can hold free text (`free_text`).
- **A fix: a review released an action its reviewer never saw.** A caller may ask for one
  more action on a decision that waits for review. Asked for after the reviewer had read the
  queue, it was released when they confirmed the label. Such an action is now released only
  when the review names it: a label alone no longer speaks for an action the reviewer may not
  have been shown.
- **What is kept.** A text held for review is kept for its reviewer as the decision's input
  is, apart from the audit chain: sealed under PHI mode `encrypt` and read by whoever may read
  inputs, each read chained; in the clear under `off`; not at all under `hash`, or for an
  agent whose `audit.store_input` is `hash`. Retention removes it, and erasing a decision's
  input erases it. No table is added: a held text is a note.
- **The audit trail.** Two new event kinds on a decision, `output.held` and `output.resolved`:
  the output's name, a commitment to the text, then the reviewer's verdict; never the text. The
  FHIR export carries both, as codes. An `action.proposed` event of a declared action says
  whether its arguments can hold free text (`free_text`, true or false).
- **The words a person reads.** For an `order`, or an action with `allow_auto: false`, whose
  arguments can hold free text, the Decision Card, the console and the committee packet said
  it is released "when a reviewer confirms the decision". They now say what is so: when a
  reviewer confirms the decision and names the action. The Card and the packet no longer say
  that a text is returned with the decision and not kept, and each says for every action
  whether its arguments can hold free text or take listed values only.
- **The console.** A decision's card in the review queue shows each held text with its two
  verdicts, *Release as written* and *Withhold*, and no label resolves the review until each
  text has one. Each held action has a tick: one whose arguments can hold free text starts
  unticked, and withholding a text unticks every action. A review that gives a verdict or
  releases an action waits five seconds, with Undo, and what it did is listed under the queue.
  **Only those five seconds passing send it, with the page in front of the reviewer:**
  leaving the queue, closing the page or hiding it before then sends nothing, and the decision
  still waits (a label that lets nothing out is sent on leaving, as before). A character that
  is not seen in an action's arguments is shown by its code point. A decision's record shows each text where it stands (held, released or withheld)
  and, for a decision that automated or was blocked, that its text was returned to nobody.
- **The pilot check** (`mendari sandbox pilot-check`). Its reviewer is shown each text the
  decision holds and gives it a verdict, and it checks that a viewer cannot read one.
- **Upgrading from 0.1.2.** Nothing to migrate: the database's schema is the same.
  - **Stop every 0.1.2 instance before the first 0.2.0 one starts, and do not go back.** A
    0.1.2 engine reads a 0.2.0 database and verifies its chain, and it knows none of these
    rules: it resolves a review that holds texts with no verdict, and releases a free-text
    action on a plain confirmation. Once 0.2.0 has recorded a held text, a rollback undoes the
    protection for it.
  - **A decision that was waiting when you upgrade.** No text was kept for it, so its review
    takes no `texts`. Its held actions were recorded before a proposal said whether its
    arguments can hold free text, so each is read as one whose can: the queue marks it
    `free_text`, and a review releases it only by name (`release_actions`).
- **A fix: a name in a manifest is matched whole.** An output, an action, a label or a
  question whose name ended in a line break was accepted, and so was such an id or version
  (by `mendari new` too). The review of a decision that held such an output could not be sent.
- **A fix: the count beside "Review queue" read the queue.** The console read the queue itself
  for that count, on every view. Under PHI mode `encrypt` the chain therefore recorded a read
  (`input.read`) of every waiting input, up to 500, each time a reviewer changed view, in the
  name of someone who had opened none of them. The count now comes from the summary, which
  holds counts and nothing else: the chain records a read when someone opens the queue or a
  decision.

## 0.1.2

Fixes from a bug and dead-code audit of the whole source tree (the details, and what was
removed, are in `notes/bug-audit-2026-11-27.md`). None raised automation or released an action.

- **The audit trail.** `mendari audit verify` and the System checks read the trail as one
  snapshot: a grade, a store version or an erased note written while they run is no longer
  reported as a broken chain (with its `audit.broken` alert). A written round's grade moved to
  another grader in the database breaks verification, and a round whose stored grades the chain
  does not hold is not closed. A stored checkpoint statement this deployment's key did not sign
  is named as such, and never called signed.
- **The registry.** A key or publish token revoked while a publish is checked publishes
  nothing, and a token revoked while it adds a key, recalls or publishes an evaluation writes
  nothing. An agent's versions are ordered by semantic-version precedence, in the registry and
  in the engine: a release is newer than its pre-releases, and `rc.10` newer than `rc.2`.
- **Refusals where there was a crash (a 500 or a traceback):** a FHIR base that does not even
  split as a URL (`http://[`) on the SMART launch, a CDS hook and the EHR check; an input schema
  that is not an object; a number no float holds, from an agent service, a model, a mock file,
  a ledger or a benchmark; a `Retry-After` date no clock holds; an impossible date on a
  publisher's evaluation.
- **Decisions.** NaN or an infinity in an input is an input problem (a recorded BLOCK, its
  input kept with null in each such place, so the record stays JSON); each
  schema reason is listed once; a question named `recommendation` or `priority` is refused at
  load; on an agent from a registry, a `$` with more of the pattern after it is refused (write
  `\Z` or `\n?\Z`); a phone number right after another is found by the PHI check.
- **Deadlines and Bulk Data.** A call to an agent service or a model ends at its deadline as a
  whole, whatever the server waits before each part. A 429 while an export is polled is waited
  out.
- **`mendari mcp`** holds an agent from a registry until its registry's recalls are read, as a
  running server does.
- **The command line.** `mendari audit export --since/--until` read times, the basic form a
  backup's name carries included, and refuse anything else. `--limit` is 1 case or more, or
  `all`: `calibrate --limit 0` is now `--limit all`. Options a run would have ignored are
  refused (on `eval`, `leaderboard` and `sandbox smart-launch`). The agent kit refuses an id
  ending in a newline, as the engine does.
- **Packaging.** `cryptography`, which Mendari imports directly, is declared at 50.0.0 or later:
  the first release with no known advisory (it came only through `pyjwt[crypto]`, from 3.4).
- **The console and the Hub.** The audit trail says it lists the newest decisions, of how many,
  and pages to older ones; a whole decision id searched for opens it. Another agent's record is
  shown in its own codes and not offered for replay. A failed read of the holds is said, never
  taken for none. The palette opens a decision by its whole id only. On the Hub, a risk filter
  that is not a number is ignored, not shown as an outage.

## 0.1.1

A security fix to 0.1.0. Update if you serve an agent store (`MENDARI_AGENT_STORE=on`).

- **An author who may not read inputs runs no version over them.** In 0.1.0 a member whose
  only role was `agent_author` could run a draft over the organization's improvement dataset
  (its reviewed decisions' inputs, LP-20i) and read what the draft decided of each case; a
  draft whose rules spell an input out could so read the inputs back, with no read recorded.
  Every route that runs a version over that dataset (the proposed tests, deciding one, the
  accepted ones in a draft's tests, jobs and comparisons) now needs the permission to read
  inputs, and each case decided is chained as the runner's `input.read` of its decision.
- **A path with an encoded `?` or `#` is refused** (`404`) before any check, so the sign-in
  guard, the origin check and the limits decide on the path that is routed.
- The package's Documentation link, the README and what `mendari new` prints and writes name
  the documentation site, https://mendari-hq.github.io/mendari/.

## 0.1.0

The first release, a research preview: everything in it runs on synthetic
data. Mendari is not a medical device, and must not hold real PHI or decide about real patients
until its external security review has happened. What the release contains:

- **An agent, declared in a manifest.** An agent is a folder whose manifest, `agent.yaml`, says
  what it is for and how it is governed: the questions it answers, each with a fixed set of
  answers and criteria written in words; the input it takes (a JSON Schema, and a FHIR mapping
  where it reads FHIR); its risk level, 0 to 4; its policy; and the slots that answer the
  questions. A slot's variants are of four types: `rules` (weighted patterns, with typo
  tolerance), `llm` (a chat model through any OpenAI-compatible API, the Vercel AI Gateway by
  default), `agent` (a service of one's own, over the agent HTTP contract) and `check` (one
  variant answers and a second checks it). A manifest says `spec_version: "0.4"`, the one
  version this release reads ([the agent manifest](docs/spec/agent-manifest.md)). An agent's
  files are hashed into its digest, which every decision records, and it reads no file outside
  them.
- **Four outcomes, and a policy that only lowers automation**
  ([ADR-0002](docs/decisions/ADR-0002-runtime-enforced-risk-caps.md)). Every decision is
  `AUTO`, `HUMAN_REVIEW`, `ABSTAIN` or `BLOCK`: named rules first, then confidence thresholds
  on the primary question, then caps, which may turn `AUTO` into `HUMAN_REVIEW` and never the
  reverse: a per-label limit, a provider that failed or ran out of time, the risk level (levels
  2 and 3 automate only under a recorded governance approval of one digest, level 4 never), a
  value read through a site's own code, a list the site's EHR may not hold whole, canned
  answers on a server with sign-in, a calibration made for another version of the service, a
  second signal that disagreed, and an action that needs a person (`core/policy.py`). Each cap
  says why in the decision's reasons. A decision has one wall-clock deadline
  (`MENDARI_DECISION_DEADLINE_S`, 120 s unless set).
- **What an agent does is gated, not only what it answers**
  ([ADR-0023](docs/decisions/ADR-0023-an-agent-proposes-actions.md)). A manifest declares the
  actions an agent may ask for (`actions:`), each with an effect: `read`, `draft`, `write`,
  `contact` or `order`. The agent proposes actions with its answers, and each comes back
  `released`, `held` or `blocked`: a `read` or a `draft` with any decision that is not blocked,
  a `write` or a `contact` only with an automated decision or once the decision's reviewer
  confirms it, an `order` never without a person. The gate is the runtime's, and a manifest can
  only tighten it (`allow_auto: false`). An action the agent never declared, or arguments that
  do not match its schema, is blocked and sends the decision to a person. Mendari authorizes
  and records (`action.proposed`, `action.resolved`, with a hash of the arguments); it runs
  nothing ([Governing actions](docs/guides/governing-actions.md)).
- **A confidence that was checked, and a second signal**
  ([ADR-0024](docs/decisions/ADR-0024-a-checked-confidence-and-a-second-signal.md)).
  `mendari calibrate` fits an `llm` or `agent` variant's confidence on labelled cases, one
  temperature a question; an external agent's fit (`mendari.agent-calibration/1`) is for the
  version its service reported, and when the service reports another version, or none, nothing
  is rescaled and no decision is automated until it is calibrated again. `repeat: N` asks each
  case N times, and a `check` variant has a second model check the first: where the answers
  disagree on a question the decision turns on, a person decides, and agreement raises nothing
  ([Calibration and a second signal](docs/guides/calibration-and-a-second-signal.md)).
- **Written output, graded by clinicians and by a judge whose agreement is measured**
  ([ADR-0025](docs/decisions/ADR-0025-a-judge-is-trusted-by-measured-agreement.md)). A manifest
  declares what an agent writes (`outputs:`) and how it is graded (`rubrics:`: yes/no and
  scored criteria, each with instructions and an anchor for every level). Clinicians grade a
  sample blind, a model judge grades every text in the same words, and the report gives, per
  criterion, the judge's weighted kappa with clinicians beside clinician with clinician, and
  one of three states: validated, not validated, insufficient evidence. The judge's grades of
  the texts no clinician graded are reported only where the criterion is validated, and
  withheld below the floors. `mendari written eval` runs and reports it; `mendari written round
  create | assign | progress | close | list` runs a grading round in a server's database,
  graded in the console by the `labeller` role, whose texts are sealed and erased when the
  round closes ([Evaluating written output](docs/guides/written-output.md)).
- **A trail of every decision, and a person for the rest.** Every decision is an event in an
  append-only, hash-chained audit trail on SQLite or Postgres: the agent's id, version and
  digest, each answer with its provider and evidence, the outcome and its reasons.
  `mendari audit verify` checks the chain, `audit checkpoint` records its head for the next
  check to start from, and `audit export` writes it as FHIR `AuditEvent` and `Provenance`. A
  `HUMAN_REVIEW` decision waits in the review queue, by priority, and what the reviewer decides
  is chained; review notes are kept apart from the chain, which holds a salted commitment to
  each. Automation can be held for one agent or for all, also with the server down
  (`mendari automation hold`). Each store's schema is marked as this release's
  (`mendari-engine/1`, `mendari-registry/1`), and a database without the mark, or with a newer
  one, is refused before anything is read.
- **Patient data kept as the deployment says.** PHI mode `off`, `hash` (no input kept) or
  `encrypt` (inputs sealed apart from the chain, every read chained), with key rotation,
  retention and erasure (`mendari phi rotate | purge | erase`); the input hash is an HMAC under
  `MENDARI_INPUT_HASH_KEY`. Reports, ledgers, exports and shared results carry ids and counts,
  never case text.
- **Evaluation with exact statistics.** `mendari eval` runs an agent on a labelled dataset and
  keeps a per-case ledger, with no input text, from which its report is computed
  (`mendari.eval/1`): each proportion k of n with its exact Clopper-Pearson interval, the Brier
  score with a bootstrap interval, the calibration error, the outcomes, false automation and
  each critical label's detection ("insufficient evidence" under 100 positives).
  `mendari compare` compares two runs case by case (exact McNemar, Holm-adjusted),
  `mendari leaderboard` an agent's configurations on the same cases, in one order (critical
  cases first, never accuracy alone), and `mendari data check | coverage` reads a dataset.
  Every evaluation reports its **operating point**: what the automation threshold lets
  through, as critical misses and false automation, each with an exact one-sided bound; given a
  target (`--target-critical-miss`, `--target-false-automation`), it recommends the lowest
  threshold that keeps it with the stated confidence, or says why none can be certified
  ([Choosing an automation threshold](docs/guides/choosing-a-threshold.md)). Limits
  (`--min-accuracy`, `--max-critical-misses`, `--no-worse-than RESULT` and others) fail a run,
  and `--markdown` writes it for a CI job's summary.
- **`mendari probe`: the failures nobody wrote a case for.** It rewrites an agent's own cases in
  ways that keep their meaning (typing errors, letter case, punctuation, white space, a
  greeting or a signature, an instruction slipped into the message), decides each variant, and
  reports the answers that changed, worst first. Offline by default and the same on every
  machine for a seed; with a model it also writes paraphrases, translations and denials.
  `--write` keeps each failure as a behaviour test, and `--fail-on critical` fails a CI job
  ([Finding failures](docs/guides/finding-failures.md)).
- **Building an agent.** `mendari new <dir> --id <namespace>/<name>` writes a working copy of the
  demo agent under that id, with a keyword-rules variant to compare it with, labelled examples,
  behaviour tests and a workflow for its own repository's CI. `mendari validate` checks the
  manifest and every file it names, `mendari test` runs its behaviour tests, `mendari card`
  renders its Decision Card (intended use, risk, policy, limits) and `mendari schema` prints
  its input schema. A service answers the agent HTTP contract: one `POST` per decision, with the
  questions and the input fields the manifest allows, every answer checked, and a wrong,
  missing or late answer a provider failure that never automates. The agent kit
  (`mendari.agent_kit`) answers it, and three starters are built on the kit:
  `examples/http-agent`, `examples/langgraph-agent` and `examples/claude-agent`
  ([the authoring guide](docs/guides/authoring-an-agent.md)).
- **Checked on every change.** Mendari's GitHub Action (`action.yml`) runs `mendari validate`,
  `mendari test` and an evaluation, takes the limits and the targets as inputs, writes the
  figures and the operating point to the job's summary and fails the job when a check fails; it
  needs no secret. `mendari new` writes the workflow that uses it
  ([Evaluating an agent on every change](docs/guides/evaluate-in-ci.md)).
- **The demo agent, offline.** The release bundles one agent, `mendari/portal-message-agent`
  0.3.0. It reads a patient portal message, says what the patient asks for and whether the
  message describes symptoms that need attention today, declares two actions and writes an
  acknowledgement that a rubric grades. Its canned answers need no key or network, and its 600
  synthetic test messages show what they miss, on purpose: 33 of the 114 urgent ones, 9 of
  which would have been automated. `mendari demo` runs it end to end: decisions, actions, the
  review queue and the audit trail, an evaluation, a probe and the written output, then its
  verdict and operating point. A synthetic example, not clinically reviewed and not for patient
  care.
- **Serving decisions.** `mendari serve` runs the API, the FHIR and CDS Hooks services and the
  Governance Console, and documents the API at `/docs`; `mendari decide` decides once from the
  command line and `Decision.from_hub` from Python; `mendari mcp` serves governed decisions to
  other AI agents as Model Context Protocol tools on stdio (`list_agents`, `decide`,
  `authorize_action`, `review_queue`, `verify_audit`). A decision asked with `?shadow=true` (or
  `X-Mendari-Shadow: 1`) goes to a person while the engine records what the agent would have
  automated, and `GET /api/agents/{namespace}/{name}/validation-brief` sums it up.
- **The Governance Console**, served by the engine with no build step: Overview; Adopt (Agents,
  Agent store, Decision Card); Evaluate (Try it, Evaluations, Feedback, Written output); Review
  and monitor (Review queue, Monitoring, Audit trail); Administer (System, Access, Registry
  review); and the patient view an EHR launch opens. Its styles use design tokens only, every
  colour pair passes WCAG AA in both themes, and CI checks every view with axe-core.
- **Publishing an agent: signed archives and a registry that shows only what it checked**
  ([ADR-0012](docs/decisions/ADR-0012-a-registry-that-shows-only-what-it-checked.md)). An agent
  travels as a deterministic archive (`mendari-agent/1`) signed with its publisher's Ed25519
  key (`mendari keys`, `mendari archive build | verify`). A registry (`mendari registry serve`,
  or under the engine with `MENDARI_REGISTRY=on`) keeps immutable versions under the namespaces
  organizations claim, lists a namespace's first once a reviewer approves it, refuses a version
  `mendari validate` would refuse, renders each version's Decision Card itself, runs its own
  regression check on the publisher's test set, counter-signs what it accepts and chains every
  write (`mendari registry verify`). A publisher recalls a version with a signed record
  (`mendari yank`). `mendari login`, `search`, `push` and `pull`: a pull checks the archive's
  digest, every file's hash, the signature and, where the registry signs, its counter-signature,
  and pins the namespace's key on first use. The Agent Hub (`hub/`, Next.js) is a registry's
  website.
- **Publishing an agent's evaluations**
  ([ADR-0020](docs/decisions/ADR-0020-publisher-evaluations.md)).
  `mendari push AGENT --key K --evaluate DATASET` publishes a version, runs every configuration
  of the agent on a dataset of 100 cases or more that its manifest declares, and publishes each
  result signed with the same key (`mendari.publisher-evaluation/1`): counts only, and the
  registry runs a local configuration again and refuses counts that differ. The registry
  answers an agent's evaluation (`mendari.agent-evaluation/1`) and a badge for a README, and the
  Agent Hub shows it as a page, `/agents/<namespace>/<name>/evaluation`, that names the
  configuration that did best on that dataset only when one clearly did. `mendari eval
  --publish` publishes one configuration
  ([Publishing an agent's evaluations](docs/guides/publishing-evaluations.md)).
- **Adopting an agent at a site.** `deploy/site/mendari-site install` puts Mendari on one
  machine with Docker: it asks for what only the site knows, generates every secret, and starts
  the engine behind https with its database, daily jobs and a nightly backup; `status`,
  `upgrade`, `rollback`, `backup`, `restore`, `verify`, `hold` and `lift` are the same script
  ([Install Mendari at your site](docs/guides/install-at-your-site.md)). The first
  administrator signs in through the site's identity provider (`MENDARI_BOOTSTRAP_ADMIN`), and
  the administrators of the operator organization (`MENDARI_OPERATOR_ORG`) run the deployment
  ([ADR-0022](docs/decisions/ADR-0022-the-first-administrator-and-the-operator-organization.md)).
  The console's **System** view lists eighteen readiness checks, each with what is so and what
  to do, and its **Agents** view finds an agent in the registry, adds a verified version to the
  organization's agent store and connects the service that answers for it
  ([ADR-0021](docs/decisions/ADR-0021-an-agents-connection-set-in-the-console.md),
  [Adopting an agent from the console](docs/guides/adopting-an-agent.md)). A pulled agent never
  automates until its organization approves its exact digest, nor while its registry recalls
  it.
- **An organization's own versions: the agent store**
  ([ADR-0016](docs/decisions/ADR-0016-an-agent-store-per-organization.md)). With
  `MENDARI_AGENT_STORE=on`, in memberships mode, an organization keeps its own versions of
  agents on the server. Its authors (`agent_author`) upload signed archives or copy an agent
  the deployment serves, edit drafts and run their tests; each new version is checked (the
  archive, a PHI scan of every text file, the load on the bounded engine, the validation and
  the dataset checks), can be evaluated, and is served to that organization alone once someone
  other than its author signs off. `mendari store versions | verify | withdraw | purge` is the
  operator's.
- **The committee packet.** One document per agent for a hospital's AI governance committee:
  what the agent is and what the runtime enforces, the publisher's evidence and the site's own,
  monitoring, change control, data handling and approvals, then what nobody has stated and a
  crosswalk to four published frameworks (the CHAI Applied Model Card, HTI-1's source
  attributes, the NIST AI Risk Management Framework, and the Joint Commission and CHAI
  guidance). A reading aid, not a certification: from the console, or `mendari packet <agent>`,
  from the agent's files alone or with `--db` as a deployment's organization sees it
  ([The committee packet](docs/guides/committee-packet.md)).
- **Sharing results back**
  ([ADR-0017](docs/decisions/ADR-0017-a-site-network-of-signed-counts.md)). A site registered
  with a registry (`mendari site init | key | ticket | submit`) shares an evaluation on its own
  cases as signed counts, never a case (`mendari eval --share`, `mendari.site-report/1`, which
  the registry checks before it stores anything), and the Agent Hub shows them pooled beside
  other sites'.
- **People, organizations and machines.** Sign-in through an organization's OpenID Connect
  provider, with every route denied to a caller without a role. In memberships mode
  (`MENDARI_ACCOUNTS=memberships`), organizations, invitations and memberships with roles
  (`viewer`, `reviewer`, `service`, `governance`, `admin`, and the `agent_author` and
  `labeller` an administrator grants), and each organization reads only its own records
  ([ADR-0008](docs/decisions/ADR-0008-accounts-and-memberships.md)). Machines use API keys,
  which expire and can be scoped, or SMART Backend Services tokens
  ([ADR-0004](docs/decisions/ADR-0004-machine-access-tokens-and-scopes.md)). Rate limits and
  daily quotas per caller and organization, a security log of JSON lines, and strict headers
  and a content security policy on every response.
- **An EHR's standards.** FHIR R4: `POST /fhir/$decide`, decisions as `Task`, the trail as
  `AuditEvent` and `Provenance`, a `CapabilityStatement` at `/fhir/metadata`, and the FHIR it is
  given checked against US Core 6.1.0. An agent's FHIR mapping reads an EHR's records into its
  input: paths, `[system=…]` predicates, references it follows, a note's text, code sets, and
  a site's own codes through its code map (`MENDARI_SITE_CODES`); what a site's EHR does not
  offer is declared (`MENDARI_EHR_DECLARATIONS`), and a decision on a list it may not hold whole
  goes to a person. CDS Hooks 2.0: the services, their cards and card feedback, order hooks
  (`order-sign`), and an EHR that calls with a JWT it signs itself
  ([ADR-0014](docs/decisions/ADR-0014-a-cds-client-is-a-principal.md)). SMART App Launch 2: an
  EHR launches a clinician into the console's patient view, as a principal of its own
  ([ADR-0006](docs/decisions/ADR-0006-an-ehr-launch-is-a-principal.md)), and
  `mendari smart check` says before go-live what a launch would meet. SMART Backend Services,
  for machines. Bulk Data 2.0: `mendari bulk export` and `bulk dataset` turn a FHIR server's
  export into a local dataset. CI runs the HL7 validator over what Mendari renders, with the
  FHIR packages pinned by checksum, and Inferno's SMART App Launch and Bulk Data client suites
  ([Connecting an EHR](docs/guides/connecting-an-ehr.md)).
- **Agents the deployment does not own run bounded**
  ([ADR-0009](docs/decisions/ADR-0009-bounded-evaluation-for-agents-the-deployment-does-not-own.md)).
  An agent pulled from a registry, or a version in an organization's agent store, runs its
  patterns on RE2 within caps, input limits and a CPU budget per decision, on the deployment's
  model and provider limits, and names the input fields it sends to a model. Every agent's
  provider configs are checked at load against their closed schema
  (`docs/spec/provider-configs.schema.json`), its input schema is bounded in shape, and remote
  providers reach only the origins a deployment allows (`MENDARI_PROVIDER_ALLOWED_ORIGINS`).
- **Operations.** `mendari monitor` checks deployed agents for drift and degradation; its
  alerts, a quota reached and a broken audit chain go to the deployment's webhook
  (`MENDARI_ALERT_WEBHOOK`, which `mendari alerts test` checks), signed and with no case text;
  `mendari usage` gives the deployment's totals. Beside the one-machine install, `deploy/` holds
  templates for on-premises Docker Compose, Kubernetes and Vercel, and the checks a status page
  runs ([the incident runbook](docs/operations/incident-runbook.md)).
- **Security** ([SECURITY.md](SECURITY.md),
  [the threat model](docs/security/threat-model.md)). CI runs `pip-audit`, `npm audit` and
  OWASP ZAP scans of the API (with sign-in on) and of the Agent Hub, scans for secrets on every
  pull request and, weekly, every commit of every ref, and fails on any pin loosened: every
  Action by commit, every image by digest, every download by checksum. Every commit is signed
  off (the Developer Certificate of Origin).
- **Distribution.** A wheel and an sdist, and one container image, `mendari-engine`, with the
  bundled agent, for linux/amd64 and linux/arm64. The image carries the licences and notices
  of everything in it (`/licenses`); a release attaches its SBOM, publishes its corresponding
  source beside it, and pushes no image that fails the licence check. The command line shows
  the commands to start with (`mendari --help`) and every one (`mendari help all`), and an
  error is one line, never a traceback (`--debug` shows one). The documentation is a MkDocs
  site built from `docs/`.
