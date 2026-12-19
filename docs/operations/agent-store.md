# The agent store

Each organization can keep its own versions of agents on the server: written and improved by its
authors, checked, evaluated and, once someone other than the author signs off, served to that
organization alone (ADR-0016, Proposed). LP-20 builds it in steps; this page grows with them.

**Status:** off unless `MENDARI_AGENT_STORE=on`, and then only in memberships mode: with the
switch on in claims or open mode, or with a prerequisite below missing, the server stops at
start-up and says why. Its authors' routes are mounted (LP-20f), and a promoted version answers
its own organization's requests (LP-20h). Its tables are created empty in every database.

## Who does what

- **Authors** hold the reserved role `agent_author` (`author`, people only). An administrator
  gives it, themself included: `admin` does not hold it. Authors upload signed archives (the
  `.mendari` file `mendari archive build` writes), copy an agent this deployment serves, edit
  text files into new drafts, run a draft's tests and withdraw a draft (`docs/guides/api.md`,
  "An organization's agent store").
- **Administrators** (`keys`) register and revoke the authors' Ed25519 public keys: an upload
  must be signed by one of the organization's keys that is not revoked.
- **The operator** checks, withdraws and frees versions with the commands below.

## The checks of a new version

For a keyed direct upload, copy or edit, the engine first reserves the version id.
Before staging files, it checks the archive's size, signature, names and expansion
where applicable. The PHI detector checks every text file. A refusal answers `422`
with kinds, files, lines and counts, never a matched value. The agent must load on
the bounded engine and use `<organization>/<name>` or an approved registry namespace.
The names `mendari` and `openhealth` are reserved. The engine records validation
and dataset checks with the version.

At the final write the store checks that the signing key is still active for an upload,
that an edit's parent is still available, that the digest is new to the organization
and that the files and daily quota are available. The version, quota usage, creation
event and keyed result commit together.

## What a version is

- **Kept in the engine's database**, never on disk: a serverless instance has only a scratch
  disk. Each file is kept once by its SHA-256 (`store_files`), whichever versions and
  organizations hold it, and each version is a row (`store_versions`) that lists its files.
- **Keyed by its digest**: the store writes the files to a scratch directory, loads them and
  keys the version by the digest that load hashed, never one it is told. Two versions with the
  same digest are the same agent.
- **Never changed.** Its files, id, version, parent and source are written once, and the hash of
  that row is in its `store_version.created` event. Only its state moves (draft, promoted,
  retired, withdrawn), each move one chained event that names the organization, the digest
  and who acted. `mendari audit verify` fails on a row changed past the store, a state no event
  moved it to, or a version with no event. An edit is a new version whose parent is the old one.
- **Without anything uploaded about it.** `evals/`, a `DECISION_CARD.md` and hidden entries are
  outside an agent's digest, so the store drops them: no uploaded benchmark, leaderboard or card is
  ever kept. The card is rendered by the server from the agent's own files, and says that it shows
  no figure it did not compute itself.
- **Validated** by the same function as `mendari validate` (each problem a kind, a file and a
  place), and the result is kept with the version.

## The engine it runs on

A store version is an agent the deployment does not own (origin `store`, "From this organization's
store"): it runs on the bounded engine (RE2, the caps, the input limits, one second of CPU per
decision; ADR-0009), its model calls are capped as a pulled agent's are, and its id is never a
bundled agent's at a tying version. Beyond what a pulled agent is held to, the deployment chooses
whether its model questions share a call, and an LLM's temperature: the agent's own values are
dropped. Only a provider setting that names it chooses its variants: unscoped
`MENDARI_PROVIDERS` settings do not reach it.

## Evaluating a draft (LP-20g)

There is no worker: a **job** is a row that runs when an author asks, a slice at a time.

- **Datasets.** An author uploads a labelled dataset (JSON Lines) checked against a version:
  the PHI detector and the dataset checks (kept and shown; a schema or label problem refuses
  it), as a version is. It is kept sealed under the deployment's PHI policy
  (`encrypt`), and `mendari phi rotate` re-seals it with the inputs and notes. A job may also run
  on a dataset the version declares, by name.
- **A job** evaluates one store version, or an agent served here (the current one a draft was
  copied from), on one dataset, with the version's own variants unless others are named. Each
  `POST /api/store/jobs/{id}/advance` runs as many cases as fit about 20 seconds, claimed in
  one transaction for the slice's whole time (one request's, 290 s at the most), every wait of
  the slice ending inside it: two calls at once never decide a case twice. A slice ended early,
  whatever ended it (the database, a stop, the model account, the instance's connections or
  host, a daily count), keeps every case it decided whole and drops only the one it was
  deciding, which the next call decides again; where that case had calls paid for (or a save
  could not keep paid cases), the answer carries no `Retry-After` and `"paid_again": true`, and
  the job atomically stores a pause marker so every later advance without `{"pay_again": true}`
  — a held console's 15 s follow-up, a second window, a reload, or a resend — receives the same
  refusal and decides nothing. Only an explicit press after showing that refusal can
  authorize payment again. The confirmation includes the displayed pause
  identifier. When the server cannot save that identifier, the next click
  checks current progress without authorizing another charge. An empty
  slice preserves its prior pause even when an older client omits a key.
  The last slice writes one evaluation
  report with its ledger (`eval.recorded`), the same bytes a single run would write; where the
  database was too busy for it then, the next call writes it, with nothing decided again. A
  remote variant needs the organization's evaluation quota (`eval_llm`) set and runs 200 cases
  at most; a job runs 5,000 at most, and `store_jobs` bounds the jobs an organization makes a
  day. A job's
  calls each count once against that quota, however its slices meet your model account's rate
  limit: there a slice keeps the cases it decided and its answer says the seconds to wait
  before the next (`retry_after`), which the console waits. A call for a job whose slice
  another call holds (a colleague's console, an advance whose answer was lost) does nothing
  and says so the same way (`held`, with `retry_after`: 15 s, the time the `store` rate limit
  takes to give one write back, or your own limit's interval where you set it lower), which
  the console waits too, until the other call's claim has ended (`held_s`; 290 s at the most,
  the slice's own time, which its claim covers), before it gives the job back to the person. It
  asks only while the person is on the job's view (the Agent store's Results tab, however often
  it is painted again), or has its Evaluate dialog open: leaving, or closing the dialog, stops
  the asks, and the job keeps what it decided.
- **Retrying a step.** Both job controls reuse the same key and body after a lost
  reply. They choose a new key for the next slice or poll. A keyed replay can show
  earlier progress than the job list. A wait in a settled refusal applies to a new step.
  Confirm a paid pause only after reading its warning. The console pins the confirmation
  to that pause and never carries consent to a later step. An interrupted keyed slice
  whose calls are uncertain also needs confirmation. Once every case is kept, the only
  remaining work is to save or verify the report. See
  [Retrying one job step](../guides/api.md#retrying-one-job-step).
- **Draft against current.** `GET /api/store/comparisons?draft=…&current=…` pairs two finished
  jobs on the same dataset: each side's figures as k of n with exact intervals, each difference
  with the exact McNemar test (Holm-adjusted over the family listed), the Brier difference with
  a paired bootstrap, and the cases that changed by the dataset's own ids. A figure on too few
  cases says "insufficient evidence". The statistics are LP-10's (`evals/paired.py`).

## Promotion and serving (LP-20h)

A person who holds `promote` (`governance` and `admin`, people only) signs a version off to be
served to their organization, naming the evaluation reports of that version they relied on, a
reference (where the sign-off is recorded) and a note. It is refused when they made the version
or any version it was edited from, when a report is not their organization's evaluation of that
digest, when the version is withdrawn or does not validate, and when the deployment serves
that agent id from disk. Promoting retires the version promoted before; retiring a promotion stops
serving it (the store agent's recall). Every decision a promoted version makes records the
promotion's id.

Only the promoting organization is served the version: its decide routes, `/api/agents`, CDS
Hooks and the FHIR operation. Promotion is not the automation approval: at risk levels 2 and 3 a
promoted version automates only once its digest is approved too, and holds stop it as any agent.
A promoted version is built on its first use in a process, not at start-up; one that no longer
loads (after an engine upgrade, say) is left out of its organization's agents and logged, and
every other agent is served as before. A promotion to recommend only (`automate: false`, the
default) never automates, as under a hold. The author of a version cannot approve it for
automation either. Retiring a promotion stops serving it at once in the process that retired
it, and within 5 seconds in every other instance. Agents read from disk
are served as before; promotion is the rule for store versions only (owner decision 10).

## Recovering a draft

For [uploads in parts](../guides/api.md#retrying-an-upload-in-parts), the
console uses one key for creation and a separate key for each part. The
server preserves the original receipt for each step and a separate one for
completion, including after cleanup. Ordinary clients without keys can still
replace a part by sending it again before another request begins completion.

Before switching writers, stop all earlier instances and direct clients.
Finish or discard pending uploads first. Earlier releases may have kept
temporary bytes after creating a dataset. The new writer refuses to consume
those older upload ids and excludes them from the three pending slots.
Start a new upload after reconciling prior results.
Temporary bytes expire after one day on the database clock. A failed cleanup
after a confirmed result leaves the upload spent. Starting another upload,
scheduled retention and `mendari phi purge` all sweep eligible temporary
bytes. The latter two also work on a quiet site. A transfer with a live
owner or a locked parent waits for a later sweep. Completion receipts
remain available for their own lifetime. Cleanup does not remove a
published version or dataset.

An author can [retry a direct upload, copy, edit or registry pull](../guides/api.md#recovering-a-lost-draft-reply)
with its original key. A committed retry recovers the creation record and leaves
the upload quota unchanged. It does not restore withdrawn files, promote a version
or attest to current author key trust. Check the version list before acting on it.
If a copy was interrupted and a new deployment serves different files, check the
original source digest and the destination before submitting a fresh copy.

For a keyed registry pull, the server budgets 45 seconds for registry reads
within the 60-second reservation. A live reservation returns `409` with a wait.
After a change of owner, the next attempt verifies the selected version again.
If the organization learned of a new signed head while the files were being
checked, retry with the same key so the server can check that head. A verified
withdrawal or evidence of a fork remains in the organization's pins even when
admission fails. Keep the pins and their companion records together.

## Recovering a lost administrative reply

When registering or revoking an author key, promoting or retiring a version, or
withdrawing a draft, [retry the same request](../guides/api.md#retrying-a-store-administration-request)
with its original key. The response describes what that request committed. Check the
current key list or promotions before deciding whether to act again. A later promotion
of the same digest has a different id and needs its own retirement request.

## Learning from reviewers (LP-20i)

An author who may also read inputs (a reviewer or an administrator) builds an **improvement
dataset** for a draft: one record per decision of the agent (and of the agent it was copied
from) that a reviewer resolved in this organization, its input and final label, each label with
where it came from (the decision, the reviewer by id, when, whether they overrode the system,
the version that decided). Each input read is chained. Decisions kept as a hash only are
counted as skipped. The dataset holds patients' inputs: it is sealed under the PHI policy,
stays in the organization's store, can be a job's dataset, and is never downloadable (no route,
export, registry or site report carries it). Once one of its inputs is erased or purged, nothing
can use the dataset, and the next retention run erases its content whole: the row stays, marked
`erased`. Build another from the decisions that are left.

It is offered to the draft as **proposed behaviour tests**: each case run against the draft,
shown by its case id with the label it expects and whether the draft decides it, never its
input. An author accepts or dismisses each; accepted ones run with the draft's own tests and
are shown apart. They are never written into the agent's files, so the draft's digest does not
change and no agent carries a patient's input.

For a [keyed test run](../guides/api.md#retrying-a-versions-tests), the server
binds the build, provider configuration, reader permission, accepted selection
and each dataset's content before the first provider call. The deployment's
evaluation quotas apply to keyed calls. Each attempted correction is audited, including a case cut
short. After those reads the server checks every source again and compares
the verified chain head under the publication lock. A stale check cannot
publish counts. The key keeps the original totals and commitments for one day.
It holds no case list, labels, failures, arguments or patient text. The totals
describe that earlier run even when a source can no longer be used.

## Limits

| Setting | Default | What it bounds |
|---|---|---|
| `MENDARI_STORE_ORG_BYTES` | 256 MiB | The bytes of files and datasets one organization's store keeps, each file counted once, each dataset as kept (sealed, under `encrypt`) |
| `MENDARI_ORG_DAILY_LIMITS` `store_uploads=N` | no limit | The versions an organization adds a day |
| `MENDARI_ORG_DAILY_LIMITS` `store_datasets=N` | no limit | The datasets an organization adds a day, uploaded or built from its reviewed decisions |
| `MENDARI_ORG_DAILY_LIMITS` `store_jobs=N` | no limit | The evaluation jobs an organization makes a day |
| `MENDARI_STORE_MAX_ARCHIVE_BYTES` | 32 MiB | An archive, sent in parts each under `MENDARI_MAX_BODY_BYTES` |

Past a day's quota a version or a dataset is refused with `429` (the quota is checked before the
archive or the dataset is loaded and checked, and again as it is written). The response for
exceeding the byte limit is `413`. A version has at most 2,000 files of at most 50 MB each.
`mendari store purge` can free a withdrawn version's files once **more than 30 days** have
elapsed. At exactly 30 days the files stay. A file shared with a version that still needs it
stays as well. Purging files preserves the version row and events.

**`MENDARI_STORE_ORG_BYTES` can be passed by an organization's own uploads and datasets at
once.** A version's files are written before the chain's lock, once the quotas, the version's
existence and the PHI detector passed on a reader, so a refused upload leaves no bytes
([ADR-0038](../decisions/ADR-0038-one-statement-under-the-chains-lock.md)). The byte quota is
read there, not under the lock, and so is a dataset's (with its size as kept): uploads and
datasets of one organization in flight together each pass it on the bytes kept before them.
The store can pass the quota by the sizes of the other k − 1 in flight, where k is that
organization's uploads and datasets between the check and their commit at once: at most
`MENDARI_STORE_MAX_ARCHIVE_BYTES` for a version, and for a dataset the request's body limit
(`MENDARI_MAX_BODY_BYTES`) times the sealing's expansion under `encrypt`. Only the server's
concurrency bounds k (`MENDARI_THREADS`, 40 a process, times the processes or instances),
narrowed to `MAX_PENDING_UPLOADS` (3) for archives sent in parts and by `store_uploads` and
`store_datasets` where `MENDARI_ORG_DAILY_LIMITS` sets them: at the install's defaults, 40
uploads of 32 MiB at one instant pass it by about 1.2 GiB. Set `store_uploads` and
`store_datasets` where that matters. The files of an upload refused under the lock, or of a
process that died between, are removed by the scheduled retention job (`purge`'s orphan part:
files no version names, never a withdrawn version's).

## The operator's commands

| Task | Command |
|---|---|
| List an organization's versions, newest first | `mendari store versions --db … --org ORG [--agent ID]` |
| Check every kept file and version against its hash and digest | `mendari store verify --db …` |
| Withdraw a draft, with a reason on the chain | `mendari store withdraw DIGEST --db … --org ORG --reason …` |
| Free the files of versions withdrawn more than 30 days ago | `mendari store purge --db …` |

Every command takes `--db` (a SQLite path or a `postgresql://` URL) or reads `DATABASE_URL`; the
reads open the database read-only.

`mendari store verify` also lists, under `nul_bytes`, each version one of whose files the agent
digest covers holds a NUL byte (its organization, agent, version, digest and the file), with
each approval in force under one of their digests ([ADR-0034](../decisions/ADR-0034-an-agent-digest-names-one-set-of-files.md)):
a release up to 0.3.1 admitted such a version, and another set of files can share its digest.
Such a version still hashes to its digest, so it is never reported corrupt and the exit status
stays about integrity alone. Revoke each approval listed, and have the author remove the byte
and add a new version. A store refuses such a version where it comes in, and it loads nowhere:
a promoted one is left out of what its organization is served, and the server's log names it
with why (`promoted store version <digest> of <organization> (<agent>) is not served: ...`); a
job on it fails, and it is not promoted. The System view's Agents check names those of the
operator's organization, whose view it is: another organization's are in the log, and in this
listing.

## Prerequisites

`mendari.core.agent_store.prerequisites` runs what the store rests on and names what is missing:
memberships mode (LP-12), a store agent on the bounded engine whose rules stop at the budget
(LP-16), the exact statistics and the ledger's canonical JSON answering pinned values (LP-10),
and the canonical forms of a case answering their pinned vectors (LP-11). With the switch on,
the server does not start unless it finds nothing missing.

## Scratch disk

A version is written to the process's temporary directory the first time it is loaded there,
checked against its digest, and kept in a cache of at most 32 versions and 256 MiB; past that
the least recently used is removed. Hosted functions have a writable temporary directory; how
much of it a deployment may use is the hosting platform's limit.
