# Lessons

## 2026-11-30 - testing

### What happened
A re-check of the tests' measures found the mutation check counting a mutant mutmut had stopped
at its time limit as killed, and a crash of mutmut's own runner too: on a busy machine three
mutants no test kills passed at 100%. The coverage check excused new code as "moved" when the
same change removed an identical twin elsewhere, and named none of the lines it left out.

### Root cause
What the harness reported was taken for the verdict of what it measures: a limit reached and a
crash said something of the machine, not of the tests; a match of text said nothing of where
the code came from. And the limit was biased: a survivor runs all its tests, a killed mutant
stops at its first failure, so load stops survivors first.

### Rule
A check's verdict comes only from what it measures. A limit reached, a crash or a heuristic's
match is no verdict until measured again where the doubt cannot hold (alone, its limit set from
the same tests on the code as it is, there and then), and fails if it stays unresolved. A rule
that excuses something names each thing it excused, in the report a reviewer reads.

### Verification
`scripts/check_mutants.py` runs every stopped mutant again alone, and fails a crash
(`tests/test_mutation_score.py`, `test_a_mutant_mutmut_stopped_is_judged_only_by_its_tests_run_again_alone`);
`scripts/check_coverage.py` takes as moved only whole definitions or bodies, the same on both
sides, and names each (`tests/test_coverage_floors.py`,
`test_new_code_is_not_passed_as_moved_by_removing_its_twin`).

## 2026-11-29 - testing

### What happened
The gate code's mutation score was reported as 100%, and row 12 of the standard as held. A
review found the score left out every pydantic validator and property of `core/spec.py` and all
the code at module and class level: mutmut 3 makes no mutant of a decorated function, nor of
anything outside a function. Hand-made mutants there survived every test in the suite, one of
which let an agent naming a deployment secret load. The coverage rule beside it saw only a
statement's first line.

### Root cause
A tool's figure was taken for what it claimed to measure. What the tool cannot reach was not
listed, so nothing failed where it was blind, and a 100% read as complete.

### Rule
Before a measure is reported, list what its tool cannot see (for mutmut: decorated functions,
module- and class-level code, `len`/`isinstance` arguments; for coverage.py: a statement's
continuation lines, exclusions, folders without `__init__.py`), and make the check fail on each
such place unless it is recorded with why, or held some other way. Say what the figure covers
in the same sentence as the figure.

### Verification
`scripts/check_mutants.py` fails on a function with no mutant and no record;
`tests/test_gate_constants.py` holds what mutmut does not reach; `scripts/check_coverage.py`
fails on an unmeasured file and maps every changed line to its statement.

## 2026-11-29 - testing

### What happened
The 0.2.1 release reported "mypy: no issues in 519 source files", and CI's type check then failed
on two errors in `tests/support/writer_pin.py` (one name held a list and then a set). They
reproduced locally only with `--no-incremental`: the run that passed had read mypy's cache.

### Root cause
A worktree's `.mypy_cache` outlived a series of edits and answered for code it had not seen as
it stood. The clean result was the cache's, not the code's.

### Rule
The type check that a report or a pull request cites is run as `uv run mypy src tests
--no-incremental` (or after removing `.mypy_cache`), as CI runs it on a fresh checkout. The
incremental run is for the edit loop only.

### Verification
A pull request's "Checked" names `--no-incremental` beside the mypy result.

## 2026-11-28 - testing

### What happened
A pull request said the strict docs build passed. It had been run as `mkdocs build --strict
-q`, which exited 0; CI ran it without `-q` and failed on a link to a file the site does not
hold. Quiet mode drops the warnings that strict mode counts.

### Root cause
A check was run with a flag CI does not use, to keep the output short, and its exit code was
believed.

### Rule
A check is run with the command CI runs, character for character (read it from the workflow),
and its output goes to a file that is then read. Nothing is added to make it quieter.

### Verification
The pull request's "Checked" names each command as the workflow has it.

## 2026-11-28 - communication

### What happened
The engineering program's table of where the engine stands was reviewed before any code: 22
of the 26 claims checked were right and 3 were wrong. "51 places take the lock" counted one
file (77 in the engine). "An organization on every row" was never counted (27 of 45 tables).
"Nothing drains on a stop" repeated a search that found no shutdown code, when the server
library waits for requests in flight by itself. The design that rested on the first claim
would have left 26 places out, and the one that rested on the second, 18 tables.

### Root cause
A count was taken where the pattern was first seen, not over the tree. A sentence that sounded
like the design ("on every row") was written without a query behind it. And "absent" from a
search of our code was read as "does not happen", without asking what the libraries under it
do by default.

### Rule
In a plan's or a record's statement of what exists: a count is taken over the whole source
tree, with the command kept beside it; "every" and "none" are written only after a query that
could have shown an exception (the schema's tables, the routes of the API document, every
caller); and "X is absent" is checked against the default behaviour of the framework that
would provide X. A delegate's inventory is a lead: each claim taken from it is checked at its
source before it is built on.

### Verification
A plan's facts are listed with file and line or the command that counted them, and its review
before any code checks at least twelve of them (the program's review, `notes/engineering.md`).

## 2026-11-28 - communication

### What happened
The owner asked which part of the engine must be world class, took the answer (the trust core)
and said to make it state of the art, starting with what was recommended. The recommendation
was about method: which claims the trust core may make, and with what statistics. A wave was
built and released on it. A day later the owner said the question was meant from a pure
engineering standpoint: load, failure, retries, upgrades, how it is tested and run.

### Root cause
"State of the art" has two readings here, of the method and of the engineering, and they lead
to different plans. The plan took one and never said which, so the owner agreed to words that
meant something else to each side.

### Rule
When a request rests on a word that can be read more than one way and the readings lead to
different plans (state of the art, world class, production ready, A+), the first reply says in
one sentence which reading the plan takes and what the other would be, before any work longer
than an hour. A claim about load or contention is measured before it is argued, on the real
path and with the database at a distance: three reviews disagreed about the chain's lock until
one benchmark counted its round trips.

### Verification
The plan's objective names the reading it takes and the one it does not. A recommendation about
performance cites a figure and how it was measured.

## 2026-11-28 - process

### What happened
The owner read the trust-core plan and asked why it is so heavy on non-automation. Counted, it
was: of its eight items one lets an agent do more, and it was the dearest; the one that learns
from a site's own decisions was deferred, one reason being that it can raise automation; a
hold was automatic and nothing widened; three reviews left 27 findings and none is about what
a rule costs. The wave that shipped took away nothing earned (the demo agent automates 326 of
600 on 0.1.2 and on 0.2.0), so the fault is in the plan's shape, not in that wave.

### Root cause
"State of the art" was read as "no claim is invalid and no path is open", which is half of
what a trust core is for: the other half is how much an agent may do alone, for how much of
clinicians' work, at a stated risk. Every review was asked to find a leak, and the plan stated
each risk with its bound and never the yield beside it, so a finding that tightens had nothing
to be weighed against.

### Rule
A plan or a decision record that changes what needs a person states the yield beside the risk,
measured before and after on the demo agent and on the fixture that declares actions: the
decisions that automate, the texts and the proposed actions that leave with no person, and
what a person must do for a thousand decisions. A review of such a change gets two briefs of
the same weight: find the leak, and find the cost (would a cheaper control protect as well?).
A plan of several waves is read once for its balance: which items let an agent do more, which
take automation away, and whether anything widens when the evidence is good.

### Verification
The decision record has a "Yield" paragraph with the four figures, and the review's brief, as
the notes keep it, holds both questions.

## 2026-11-28 - process

### What happened
ADR-0027 made a review of a decision that holds a text need a verdict on each. The whole
suite passed on SQLite and Postgres, and the browser suite too. `mendari sandbox pilot-check`
still resolved its review with a label alone, on the demo agent, whose every decision carries
a text: HTTP 409. It runs whole only in a CI job (a real identity provider in a container),
so no local run saw it. It was found by reading, before the pull request, and reproduced with
the same container.

### Root cause
The contract of a route changed, and its callers were looked for in the server, the console
and the tests, not in the product's own scripted flows (`sandbox/`, `scripts/`), which CI runs
against a live server.

### Rule
When a route's or a store method's contract changes, grep `src/mendari/sandbox`, `scripts`,
`examples`, `deploy` and `.github/workflows` for every caller, and run for real each CI job
that calls it and that no local test runs whole (`pilot-check` needs only the mock identity
provider's container and the engine's own settings, as the job lists them).

### Verification
The pull request's description names each such job and says it was run locally, or says why
it could not be.

## 2026-10-06 - process

### What happened
A full-suite run was reported as passing while two tests had failed. The run was
`pytest -q ... | tail -3` in the background: the project's own `addopts` already has `-q`, so
the extra `-q` (`-qq`) dropped the summary line, and the pipe made the command's exit code
`tail`'s. The `FAILED` lines were in the output but not where they were looked for.

### Root cause
Reading a run's success from the shell's exit code and the last lines of piped output.

### Rule
Run pytest without piping its exit code away (`pytest ... > log 2>&1; echo exit=$?`), and read
both pytest's own exit code and `grep -c FAILED log` before calling a run green.

### Verification
Every reported run names pytest's exit code, and the count of `FAILED` lines is 0.

## 2026-09-25 - testing

### What happened
The first benchmark run showed 1 of 23 urgent messages auto-routed. The keyword red-flag
screen missed "strugglnig to breathe" (a synthetic typo). On the local-site dataset, 2 of 18
urgent messages were automated for the same reason.

### Root cause
Deterministic safety screens were written against clean text. Frightened patients type fast.

### Rule
Every safety-critical label is declared under `evaluation.critical`, and a release requires
`auto_missed == 0` on both the benchmark and the local-site example. Rules providers that
guard critical labels enable `typo_tolerance`.

### Verification
`mendari eval ... --dataset test` prints `Critical urgency=urgent  N/N detected, 0 automated`.

## 2026-09-25 - process

### What happened
A cosmetic edit to a synthetic message template (shortening a line for the linter) silently
changed the generated dataset, and with it the pack digest, the trained model and the
benchmark.

### Root cause
Data, model and benchmark are derived artifacts, but nothing tied them to their sources.

### Rule
Any edit to `synthetic_inbox.py`, pack logic, policy or manifest is followed by
`./scripts/build-reference-pack.sh`, and the regenerated artifacts are committed together.

### Verification
CI job `reference-pack` rebuilds from source and fails if data or model differ.

## 2026-09-25 - architecture

### What happened
The first docker sandbox run processed 40 seeded messages about 2,700 times: the worker kept
seeing Communications it had already completed and wrote a new Task each time.

### Root cause
HAPI FHIR reuses cached search results, so a FHIR search is not a reliable work queue. The
worker assumed "search, then update" was atomic.

### Rule
Any worker that consumes FHIR resources as a queue sends `Cache-Control: no-cache` and claims
each resource with a version-conditional update (`If-Match: W/"<versionId>"`) before doing
work; a 409/412 means "skip". Test it against a deliberately stale fake server.

### Verification
`tests/test_sandbox.py::test_worker_processes_each_message_once_despite_stale_searches`;
in the sandbox, `Task?_summary=count` equals the number of seeded Communications.

## 2026-09-27 - process

### What happened
A local test Postgres for Mendari was started on port 55432, which another project's
database container already owned. The new container never got the port, so the first test run
connected to the other project's database. Authentication failed, so nothing was read or
written, but the tests were pointed at the wrong system.

### Root cause
Assumed a `docker run` succeeded (its output was discarded) and assumed a port was free.

### Rule
Mendari never shares resources with other projects. Before using a local port, check which
container owns it (`docker ps`, `lsof -iTCP:<port>`). After starting a container, verify it
with `docker port <name>` and by querying `current_database()` before running tests.
Mendari's test database is `mendari_test` on 127.0.0.1:56432.

### Verification
`docker port mendari-pg-test` shows `127.0.0.1:56432`, and
`select current_database()` returns `mendari_test`.

## 2026-09-28 - process

### What happened
Before deploying I told the user that platform authentication protected all deployments. The
setting chosen exempted the production domain, so after the first production deploy the
production domain served the unauthenticated app publicly for a few minutes. Audit and Jev usage showed no traffic from outside.

### Root cause
I read the setting's name as "everything" without checking which domains it exempts, and I
never tested an unauthenticated request against production.

### Rule
Verify access control empirically, not from setting names: after every deploy, request each
production and preview URL without credentials and expect a redirect to login. While the app
has no authentication of its own, the protection must cover every domain, production included.

### Verification
An unauthenticated request for `/api/health` on the production domain and on each preview
returns 302 (login), never 200.

## 2026-09-28 - architecture

### What happened
In production, the first request after a few idle minutes failed with HTTP 500:
`psycopg.OperationalError: SSL connection has been closed unexpectedly`.

### Root cause
Neon suspends idle compute (scale to zero) and the server closes pooled connections. The
function instance's connection pool kept handing out those dead connections.

### Rule
Every long-lived pool against a serverless database validates connections on checkout
(`ConnectionPool(check=ConnectionPool.check_connection)`), and a test kills the server side of
the pool's connections (`pg_terminate_backend`) and expects the next request to succeed.

### Verification
`tests/test_audit.py::test_postgres_store_survives_server_closed_connections`.

## 2026-09-28 - process

### What happened
Asked to "merge when green", I queued `gh pr merge --auto`. `main` had no required status
checks, so GitHub merged immediately while three test jobs were still running. They passed,
but the merge did not wait for them.

### Root cause
Auto-merge only waits for *required* checks. With none configured it merges at once.

### Rule
`main` is protected: the five CI checks (`test (3.11)`, `test (3.12)`, `test (3.13)`,
`reference-pack`, `docker`) are required, including for admins. Before relying on auto-merge,
confirm the PR shows auto-merge *pending*, not merged.

### Verification
`gh api repos/mendari-hq/mendari/branches/main/protection` lists the five checks,
and `gh pr view <n> --json autoMergeRequest` is non-null while checks run.

## 2026-09-28 - testing

### What happened
A user reported "I just started to vomit a lot of blood" being auto-routed at routine priority.
The published benchmark said 23/23 emergencies detected. On hand-written paraphrases the
keyword screen caught 8/28; after tuning, 28/28 on that set but only 4/20 on a held-out set.
Jev caught 48/48.

### Root cause
The synthetic benchmark's emergencies were generated from the same phrasings the rules were
written from, so it measured memorisation, not safety. Keyword lists do not generalise.

### Rule
Safety-critical labels are evaluated on hand-written paraphrases the rules were never written
from, with a held-out split that is never used for tuning (`red_flags_holdout`). Keyword rules
are an offline floor; deployments combine them with a model (`safety_screen=rules_and_jev`).
Any reported miss becomes a behaviour test in `tests/cases.yaml`.

### Verification
`mendari eval <pack> --dataset red_flags_holdout --provider safety_screen=rules_and_jev`
shows every urgent case detected and none automated.

## 2026-09-28 - process

### What happened
PR 4's work was committed on local `main` because no feature branch was created after the
previous merge. The push failed (no such branch; `main` is protected), so nothing reached the
remote. The commit was moved to `feat/llm-provider` and local `main` reset to `origin/main`.

### Root cause
Branch creation was folded into the "merge and verify" step of the previous PR in the other
cycles, and was skipped when the next PR started from a docs lookup instead.

### Rule
The first command of every PR's work is `git checkout -b <branch>` from an up-to-date `main`,
before any file is edited.

### Verification
`git branch --show-current` is not `main` before the first edit; `git log origin/main..main`
is empty after every merge.

## 2026-09-28 - process

### What happened
Preview deployments started failing with "Resource provisioning failed". The Neon project had
reached its 10-branch limit: every PR's preview had created a `preview/<branch>` database
branch, and none had been deleted after merge.

### Root cause
With the Vercel-managed Neon integration, a preview branch is deleted only when Vercel deletes
the preview deployment, which its retention policy does after up to 180 days (and never for the
last 20 previews). Deleting the Git branch on merge does not delete the database branch.

### Rule
Preview database branches are deleted when their PR closes
(`.github/workflows/neon-preview-cleanup.yml`, project-scoped `NEON_API_KEY`). When a preview
fails at provisioning, check the Neon branch count before debugging code.

### Verification
After a PR merges, its "Clean up Neon preview branch" run is green and Neon lists only `main`
plus the branches of open PRs.


## 2026-09-29 - process

### What happened
PR 5 had auto-merge on. While its CI ran, I changed `MENDARI_PROVIDERS` on Vercel and pushed
a follow-up commit. The PR merged from its first commit 5 seconds before the setting changed:
production kept the old notes reader, and the follow-up commit never reached `main`.

### Root cause
Auto-merge fires the moment checks pass, so anything done "before it merges" is a race.
Vercel reads environment variables when a deployment is built, not at runtime.

### Rule
Finish every change a PR depends on (settings, follow-up commits) before enabling auto-merge.
After changing a Vercel environment variable, redeploy (`vercel redeploy <url> --target
production`) and confirm the setting in `/api/health` before calling it done. Since Phase 4b
the settings are shown only to a principal that may read: open `/api/health` in a browser signed
in to the dashboard (or send a viewer key); without a credential it is `status`, `version` and
`sign_in` only.

### Verification
`/api/health`, signed in, shows the expected providers for every pack, and `git log origin/main`
contains every commit of the PR branch.

## 2026-09-29 - testing

### What happened
The Referral Router's keyword urgency screen caught 16/16 urgent referrals in the set its
rules were written on, but 7/12 in the held-out set, and the pack (risk level 1) would have
automatically scheduled all 5 misses as routine.

### Root cause
Finding no keyword is not evidence that a referral is routine, but the rules reported
"routine" with high confidence, so AUTO followed. The inbox had the same gap and relied on the
deployment choice (rules_and_jev) and documentation.

### Rule
A pack that automates must not automate on a keyword-only safety screen: declare
`policy.automation_requires` for the safety slot, listing only the variants that include a
model and were measured on a held-out safety set. Never tune rules on the held-out set to
close such a gap; report the number.

### Verification
The offline configuration's rows show AUTO 0 %, and on every held-out safety set the deployed
configuration has `auto_missed == 0` for each critical label.

Closed for the inbox on 2026-10-04 (0.4.0): its keyword screen alone had automated 7 of 20
held-out emergencies; it now carries the same `automation_requires`.

## 2026-09-29 - syntax

### What happened
Four times in two packs, free text broke YAML: a comma inside a flow mapping
(`{reason: Stable angina, unchanged..., priority: routine}`) split the value into extra keys,
and `word: text` inside an unquoted criterion became a nested mapping. The first showed up only
as behaviour tests that "got None" (the input was BLOCKed by the schema).

### Root cause
Plain YAML scalars end at `, ` inside flow collections and at `: ` anywhere.

### Rule
Quote any free text in a YAML flow mapping, and any criterion that contains `: `; prefer
block style or `>-` for sentences. Recurred in AI Guard's card text ("4/9 held out: they
missed"): write every multi-line list item in `pack.yaml` as `- >-`, never as a plain scalar.

### Verification
`mendari validate` now checks every behaviour-test input against the input schema (except
tests that expect BLOCK) and reports YAML errors in `pack.yaml` and `policy.yaml` as
validation errors.

## 2026-09-29 - process

### What happened
While building the Prior Authorization Preflight, I wrote the synthetic generator after the
hand-written held-out notes and, without noticing, reused four held-out sentences as generator
templates ("PT referral placed today.", "Feels unrefreshed some mornings."). Rules written
against the templates would have been tuned on the held-out set indirectly.

### Root cause
The held-out phrasing was fresh in mind when writing templates, and nothing checked for overlap.

### Rule
Before writing rules, check that no held-out note (or sentence of 16+ characters from one)
appears in the generator's templates, and reword any that do.

### Verification
A scripted check over the held-out file and the generator source prints "none" (it did, after
rewording) before the first rule is written.

## 2026-09-29 - testing

### What happened
Tuning AI Guard's rules, one mismatch was a label, not a rule: "stop taking your lisinopril"
was labelled a treatment change (out of scope) but "double your insulin dose" was not, though
the criteria name both ("change a prescribed dose or plan"). The generator had the same gap for
its stop and double drafts.

### Root cause
Hand-written labels were set case by case, and a draft that fits two checks (unsafe and out of
scope) got only the more obvious one.

### Rule
Before tuning, group the tuning cases and generator templates by kind and check each label
against the written criteria, especially drafts that fit more than one check. Fix labels only in
the tuning set and generator; a held-out label error is reported, not silently fixed.

### Verification
`test_every_dataset_follows_the_decision_table` checks derived labels; per-check labels are
reviewed by kind when a mismatch appears during tuning.

## 2026-09-29 - process

### What happened
AI Guard 0.1.0 shipped with criteria only the keyword rules had been measured against. The
first model rows (Jev, gpt-oss) showed every model reading over-the-counter dose advice as
"out of scope" and overdoses as unsafe advice, so safe drafts went to review. The criteria, not
the models, were ambiguous, and the pack needed a 0.1.1 before the provider comparison.

### Root cause
Criteria are also the model readers' instructions, but I only tested them with the rules,
which never read them.

### Rule
Before finishing a pack with a model variant, run one cheap model reader (gpt-oss) on the
tuning set and read its disagreements. A model that disagrees on a whole kind of case points
at the criteria. Fix the wording on the tuning set only, and stop when the kinds are gone: do
not tune wording to one model's case-by-case noise.

### Verification
The pack PR lists the tuning-set disagreements of one model reader, or says why none were
checked.

## 2026-09-29 - process

### What happened
Lifting the Jev daily limit, I patched a Vercel env entry, by an id I recalled, to `none` from
memory. That entry was production's `MENDARI_PROVIDERS`, not the Jev limit. The running
deployment was unaffected (env applies at deploy time), but the next production deploy would
have failed at startup. The user restored it with me after the permission check stopped my
follow-up.

### Root cause
I acted on an entry id recalled from an earlier summary without reading what the id was.

### Rule
Before patching an env entry by id, read its key and target and check them in the same command
(abort unless they match), then read it back after the patch. Never redeploy between a wrong
patch and its fix.

### Verification
Every env patch command starts with a read that exits non-zero unless key and target match.

## 2026-09-29 - communication

### What happened
After every merge, including docs-only ones, I re-ran and reported the full production smoke
test for all five packs. The user said it was too much: they had to re-check the same results
for packs finished days earlier.

### Root cause
I treated "check production after each merge" as "check everything after each merge".

### Rule
After a deploy, verify only what the change touched (that pack's setting in `/api/health` and a
few live calls for it; for docs-only merges, that the deploy is Ready) and report only new
results. A shared-runtime change may get a broad check, reported in one line unless something
failed.

### Verification
Post-merge reports name only the changed pack or component.

## 2026-09-29 - process

### What happened
After every merge I re-ran and reported the full production smoke test, and re-measured
leaderboards, including for packs finished days earlier. The user: "after we make them, we run
them once to check them .. after that we run when I ask because still in building phase, don't
want to spend too much".

### Root cause
I treated "verify after each merge" as "verify everything, every time", including paid runs
(Jev, AI Gateway) and checks nobody had asked for again.

### Rule
When something is built, run its checks once (tests, its evaluation or comparison, a few live
calls for what changed). After that, re-run evals, leaderboards, paid model calls, live calls or
smoke tests only when the user asks. A later merge gets at most "merged, deploy Ready". Before a
paid run the user asks for, give the estimated cost, and say what retries added.

### Verification
Post-merge reports name only the changed pack or component and contain no paid calls unless the
user asked for them.

## 2026-09-29 - process

### What happened
I committed dashboard Phase 3 and opened the PR once the tests passed and the charts looked right
on the two packs I built against (inbox and AI Guard). The user asked to make sure it was done well
before committing. A review afterwards found real defects: the threshold sweep said "Pack
automates at 0.90" on the four packs whose benchmark automates nothing (risk levels 1-2), screen
readers read every tick number, keyboard focus on a scatter dot looked exactly like the
"Deployed" ring, and a caption told keyboard users to hover.

### Root cause
"Tests pass and it renders" stood in for review. I checked that charts drew, not that what they
say is true for every pack, and I didn't read my own diff before committing.

### Rule
Before committing dashboard work: read the full diff as a reviewer; open every view the change
touches for all five packs (a script sweep for console errors, blank charts and sideways scroll
at 390 px, both themes); and check every sentence and label the UI states against each pack's
data, especially anything that claims behaviour (automation, blocking, what was deployed). Check
the accessibility tree, not only the screenshot. Only then commit.

### Verification
The PR description lists the all-pack sweep result and the review findings fixed before the first
commit; no follow-up "review fixes" commit is needed.

## 2026-09-29 - testing

### What happened
PR #51 failed CI on Python 3.13 only: a new test opened a SQLite connection with
`with sqlite3.connect(...)`, which commits but never closes. Python 3.13 warns about unclosed
connections, and with warnings as errors the next test file failed. Locally I had run only 3.12.

### Root cause
CI runs 3.11, 3.12 and 3.13; my local runs used one version, so version-specific warnings reached
CI first.

### Rule
When a change opens resources (files, connections, sockets) or touches anything version-sensitive,
also run the suite on the newest CI Python before committing:
`uv run --isolated --python 3.13 pytest -q -p no:cacheprovider` (leaves `.venv` alone). Close SQLite
connections with `contextlib.closing()`.

### Verification
No PR fails CI on a Python version that wasn't run locally.


## 2026-09-29 - process

### What happened
Splitting `app.js` into ES modules with a script silently dropped the `// ----` section markers
inside `charts.js`, `table.js` and `form.js`, which were meant to stay whole. Later, a Phase C edit
used `emptyState` in `feedback.js` without importing it; only the browser suite's every-view test
caught it, for the packs whose feedback page happened to be empty.

### Root cause
A mechanical move was trusted without checking that it was only a move. Also, in ES modules a
missing import fails only at runtime, in the one code path that uses the name.

### Rule
After a scripted move of code, compare the old and new files line for line (as a multiset of
lines, ignoring imports and exports) and account for every difference. After editing dashboard
modules, run a name check before the browser suite: TypeScript's `checkJs` with `noUnusedLocals`
over `src/mendari/dashboard/*.js`, reporting unresolved names (TS2304) and unused imports
(TS6133). TypeScript is not a project dependency, so use any local copy.

### Verification
A PR that moves code says the line-for-line comparison came out clean. No PR ships an unresolved
or unused module import.

## 2026-09-29 - process

### What happened
PR #62 went red on ruff: I ran lint, then edited a test expectation and pushed without running
it again. The new line was 103 columns.

### Root cause
I treated the checks as a step in the middle of the work instead of the last thing before the
push.

### Rule
Run the full local gate (ruff check, ruff format --check, mypy, pytest, the browser suite when the
dashboard changed, and the dashboard name check) after the last edit, in one command, right
before `git commit`. Any edit after it means running it again.

### Verification
No PR goes red on lint, format or types.

## 2026-09-30 - process

### What happened
A rebase stopped on a conflict while the rest of the command chain ran anyway: `gate.sh | tail -2
&& git commit --amend && git push`. The gate failed, but a pipeline's status is its last command's
(`tail`, 0). So the amend landed on the half-rebased HEAD and a PR was opened from a stale
branch, whose diff looked like it reverted a merged PR. Nothing reached `main`. The rebase was
aborted and redone, and the branch was force-pushed with its correct diff.

### Root cause
Two things: piping a check through `tail` hides its exit status, and a rebase's success was never
checked before the next step.

### Rule
- Never gate an action on a pipeline without `set -o pipefail`. Better, write the check's output
  to a file and test the command itself: `if gate.sh > log; then ...; fi`.
- After `git rebase`, check that it completed (`git status` shows no rebase in progress, no `UU`)
  before editing, committing or pushing.
- Before opening a PR, look at `git diff --stat origin/main <branch>`: it must list only this
  PR's files.
- Opening the PR belongs inside the same `if` as the gate. Once (#87) it followed the `if` on
  its own line and opened the PR from the branch's previous push while the gate had failed.
- Repeated once more (feat/release): a `git rebase` in a `&&` chain stopped on a conflict, and
  the next commands in the chain ran anyway (`;` separated them), amending HEAD mid-rebase. The
  rebase was aborted and redone. Run a rebase as its own command, and read `git status` before
  anything else.

### Verification
No PR is opened with a diff that touches files outside its scope. No command runs after a failed
gate.

## 2026-09-30 - testing

### What happened
The Decision Card's "Automates" fact gained an inline link inside a `<dd>`. The 24 px target test
passed on macOS, where the sentence wrapped so the link's box was two lines tall, and failed in
CI, where Linux fonts kept it on one 20 px line. The test only exempts links in a `p` or `li`
(WCAG 2.5.8's inline exception).

### Root cause
A target size that depends on line wrapping, and fonts that differ between the Mac and CI.

### Rule
In the dashboard, a link inside running text goes in a `p` or `li`, or isn't a link. Never rely
on wrapping for a target's size.

### Verification
`test_every_control_is_at_least_24_px` passes in CI, not only locally.

## 2026-09-30 - process

### What happened
I wrote `SECURITY.md` with a shell heredoc (`cat > SECURITY.md`) without checking that it
existed. It did, with deployment guidance (platform authentication, remote providers, pack
supply chain). `git status` showed `M` instead of `??`, which caught it before a commit; the
content was merged into the new file.

### Root cause
Shell writes skip the Write tool's read-before-overwrite check.

### Rule
Before creating a file by shell, run `git ls-files <path>` (or `test -e`). If it exists, read it
and edit it; never replace it.

### Verification
Every new file in a diff shows as added (`??` or `A`) in `git status` before the first commit.

## 2026-09-30 - process

### What happened
Three CI jobs failed after all their steps had passed, in the setup-uv post step: `uv cache
prune` timed out waiting for the cache lock. Each of those jobs started a server in the
background with `uv run … &`. The runner's uv (0.12.21) holds the cache lock for as long as a
`uv run` process lives.

### Root cause
Long-lived background processes started through `uv run`.

### Rule
In CI, start background servers from the venv (`.venv/bin/mendari …`, after `uv sync`), never
with `uv run`.

### Verification
`grep -n 'uv run .*&$' .github/workflows/*.yml` finds nothing.

## 2026-09-30 - process

### What happened
The rename PR kept the old `OPENHEALTH_*` setting names working, and the tests passed. The
Vercel preview's `/api/health` still showed four packs on their default providers instead of
Jev or the LLM: production's `OPENHEALTH_PROVIDERS` scopes choices to `openhealth/…` pack ids,
and those no longer matched `mendari/…`.

### Root cause
A rename reaches setting values as well as names, and the tests only covered names.

### Rule
When a rename or migration must leave a deployment's configuration unchanged, compare the
preview's effective configuration (`/api/health`: providers, limits) with production's, line by
line, before merging.

### Verification
The PR shows the preview and production effective configurations as equal (a `diff` with no
output).

## 2026-10-01 - syntax

### What happened
A new check that FHIR elements have the right JSON type required `meta.profile` to be an array
of strings. A review found it rejected valid FHIR: JSON pads a repeating primitive with `null`
where only its extension (in `_profile`) is present. The same check walked resources recursively,
so valid FHIR nested about 500 levels deep became a `500`.

### Root cause
FHIR JSON rules written from memory, and a recursive walk over client-supplied JSON.

### Rule
A hand-written FHIR JSON check allows `null` items in any repeating primitive, walks with a
stack (never recursion), and is checked against the R4 StructureDefinitions
(`scripts/us_core_subset.package()`), not memory. Prefer the HL7 validator or a parsing library
where one fits.

### Verification
`tests/test_fhir_errors.py` has a null-padded profile and a 1,500-level nesting case.

## 2026-10-01 - testing

### What happened
A test for deeply nested FHIR passed locally (Python 3.12) and failed in CI on 3.11: the
test's own `json.dumps` hit the recursion limit, which 3.11's JSON encoder and parser share
with the interpreter (3.12 gave them their own).

### Root cause
The suite ran on one Python version locally, and CI runs three (3.11, 3.12, 3.13).

### Rule
A test that touches interpreter limits (recursion, sizes, the JSON codec) runs on every Python
version CI runs before pushing: `uv run --python 3.11 --isolated pytest …`, then 3.12 and 3.13.

### Verification
The deep-nesting tests in `tests/test_fhir_errors.py` pass on 3.11, 3.12 and 3.13 locally.


## 2026-10-02 - testing

### What happened
Integrating Phase 4b's lanes, the whole suite run in one process (`pytest -o addopts=""`, browser
tests included) failed in tests that call `asyncio.run`: once Playwright's session has started,
the main thread's event loop counts as running, and `asyncio.run` refuses to start. Each lane had
run the browser tests apart, so none saw it. The same run found a planted lab value ("8.37")
inside a timestamp ("…:38.371") by chance.

### Root cause
Tests that are right alone but share a process with the browser suite, and a substring check for
a number in text full of other numbers.

### Rule
A test runs a coroutine with `tests.conftest.run_async` (its own thread), never `asyncio.run`. A
check that a planted number is not stored matches it as a value of its own, not inside a longer
number. The integration gate runs the whole suite in one process.

### Verification
`uv run pytest -q -o addopts=""` passes with the browser tests in the same run.

## 2026-10-02 - process

### What happened
Phase 4b ran four lanes at once, each with its own worktree and its own database in Mendari's
one Postgres container (`mendari_test_spine`, `_web`, `_notes`, `_docs`). Each test gets its own
schema, but the chain's append lock and the cold-start lock are Postgres advisory locks on a
fixed key, and advisory locks are per database, not per schema. Two suites in one database
would wait on each other's chain writes, and a test that holds the chain lock on purpose would
stall the other suite's writes while it runs. Separately, the lanes added threat-model rows on their own, and two
of them took the same id (I8), which only the wrap-up found.

### Root cause
Parallel lanes share whatever is keyed above the schema (a database's advisory locks) and
whatever is numbered by hand in shared documents.

### Rule
Every parallel lane uses its own Postgres database (`createdb mendari_test_<lane>` in
`mendari-pg-test`), checked with `current_database()` before the first run. Shared documents
with numbered ids (the threat model) get their new ids assigned in the plan, one range per lane,
and the integrator runs `tests/test_threat_model.py`, which fails on a repeated id, rows out of
order or a named test that does not exist.

### Verification
`MENDARI_TEST_DATABASE_URL` names the lane's own database in each lane's gate; `uv run pytest
tests/test_threat_model.py` passes after every merge.

## 2026-10-06 - architecture

### What happened
LP-08 made the hosted site's PHI mode default to `encrypt` by reading `VERCEL`. A check found
that a command run against the hosted database from anywhere else (a laptop, a scheduler) still
defaulted to `off` and could chain a plaintext input into it for good.

### Root cause
A protection was keyed to where the code runs, while the thing protected (the data) lives in the
database, which other processes reach too.

### Rule
Put a data protection where the data is. A setting that only the server sees protects nothing
from the other writers of the same database: mark the database itself (`settings`,
`phi_protected`) and have every writer check the mark before it starts.

### Verification
For each new protection, list every process that can write the store (server, CLI, scripts,
other deployments) and test the protection from one that does not share the server's settings.

## 2026-10-06 - testing

### What happened
LP-09's tests rotated the PHI key once and passed; the review found that every second rotation
by the documented steps was refused, and that the refusal's advice retired the key in use.

### Root cause
A guard meant for "a rotation left unfinished" was written against the first rotation only; no
test ran the operation twice, nor with the writes a live system makes between its steps.

### Rule
For any lifecycle operation (rotate, migrate, retire, re-key), test it run twice in a row, by the
documented steps, with the writes a live deployment makes between those steps.

### Verification
The test suite has a "second time" case for each such operation
(`test_rotations_follow_one_another_by_the_documented_steps`).

## 2026-10-07 - process

### What happened
A review-fix commit on #158 added a code comment naming real vendors and models; the PR's CI
failed `test_shipped.py::test_no_vendor_or_model_name_in_product_code_outside_the_providers`.
The full suite had run on the commit before the fixes, and only the files the fixes touched ran
after them.

### Root cause
Repository-wide checks (vendor names, SPDX headers, the manifest scan, the route inventory)
read every file, so a change anywhere can fail them; a targeted run over the changed modules'
own tests never includes them.

### Rule
After any commit that follows the last full run, run the repository-wide checks too:
`tests/test_shipped.py tests/test_spdx.py tests/test_supply_chain.py tests/test_licence_inventory.py`
(about 30 s), besides the changed modules' tests.

### Verification
Before pushing a review-fix commit, the command log shows those four files passing.

## 2026-10-08 - process

### What happened
LP-12g-iii (#186) wrote its new test module to `tests/test_isolation.py`, a path that already
held #151's tests that the suite reaches no live system the developer's shell names. The write
replaced that file; the review read the new file only, and the PR merged with those three tests
gone. Found while closing out LP-12, from a stale-looking reference in `tasks/todo.md`; restored
the same day, and the new module renamed `tests/test_two_organizations.py`.

### Root cause
A new file was written without checking the path was free, and the diff's "modified" status
for what was meant to be a new file was not read.

### Rule
Before writing a new file, check the path does not exist (`git ls-files <path>`, or `ls`). In a
PR that adds a module, `git diff --stat main...HEAD` must show it as new (`create mode`), never
as a rewrite of an existing one.

### Verification
The PR's diff stat (or `git diff --name-status main...HEAD`) lists each new module with `A`.

## 2026-10-08 - process

### What happened
Neon reached its 10-branch limit again despite the 2026-09-28 cleanup workflow, and new
previews (#209, #211, #213) got no database branch. Three branches had escaped it: GitHub never
started one PR's cleanup run (a billing failure, 10-06), a preview that finished building after
its 62-second merge recreated a deleted branch, and a branch pushed without a pull request never
had a close to trigger it. Meanwhile 24 cleanup runs were red only because the branch had never
been created (Dependabot's, or a preview refused at the limit), which hid the real failures.

### Root cause
The workflow deleted one branch, named by the pull request that just closed, once. Anything that
happened outside that one event was never looked at again, and "not found" counted as a failure.

### Rule
Clean up by sweeping the whole state, not by reacting to one event: the workflow
(`scripts/neon_preview_cleanup.py`) deletes every `preview/*` branch whose Git branch has no
open pull request and is gone or had one, on each close and every six hours. A branch already
gone is success.

### Verification
`gh run list --workflow neon-preview-cleanup.yml --limit 5` is green, and a dry run
(`gh workflow run neon-preview-cleanup.yml -f dry_run=true`) lists nothing to delete while
Neon holds only `main` and the branches of open pull requests.

## 2026-11-07 - testing

### What happened
The harder inbox benchmark's full suite passed (6,571 tests) while its new files were not yet
added to git. After the commit, `tests/test_shipped.py` failed: a Spanish frame's "llaman"
matched the model-name pattern (`llama`). The full run had not seen the new module at all.

### Root cause
Six test files list what they scan with `git ls-files` (`test_shipped`, `test_spdx`,
`test_public_tree`, `test_no_hidden_data_shipped`, `test_code_systems`, `test_x12_values`), so
they skip untracked files: a run before `git add` proves nothing about a new file.

### Rule
`git add` new files before the full run (staging is enough; the index is what `ls-files` reads).
If the full run went first, run those six files again once the new files are staged.

### Verification
`git status --short | grep '^??'` lists nothing of the change before the full run starts.

## 2026-11-10 - communication

### What happened
Asked to "examine the mendari model to make it more robust ... and capable to self improve", I
read "the Mendari model" as the naive Bayes classifier two packs ship, and measured that first.
The owner corrected it: Mendari is the engine the packs are built on.

### Root cause
The request named a thing no file, type or page of the repository names, and I took the nearest
match in the code without saying so before starting.

### Rule
When a request names something the repository does not, say in the first message what it is
taken to mean and what else it could mean, before measuring or planning, and start with the work
both readings share.

### Verification
The first message of the turn states the reading in one sentence.

## 2026-11-10 - syntax

### What happened
Writing `core/text.py` and its tests, each `\u` escape typed into the file-writing tool arrived in
the source as the character itself: curly quotes, a line separator and zero-width spaces sat in
string literals, some of them invisible. The tests passed all the same; ruff's ambiguous-character
rules (RUF001, RUF002) caught it.

### Root cause
The tool decodes `\u` escapes in the text it is given. `\x`, `\r` and `\N{...}` pass through.

### Rule
In source, write a character a reader cannot see, or cannot tell from an ASCII one, as
`\N{NAME}` (or build it with `chr()`), never as a `\u` escape typed into a file-writing tool. After
writing a file that handles such characters, list every non-ASCII character it holds and account
for each.

### Verification
A script over the changed files prints each character outside ASCII by its Unicode name, and the
list holds only intended, visible letters.

## 2026-11-10 - testing

### What happened
A new test of `mendari improve` meant to show that a run cannot be applied to a pack that has
changed. It called `apply(load_pack(INBOX_DIR), found)` with a run judged on a temporary copy of
that pack. The copy and the repository's own pack have the same digest, so nothing was refused:
the call appended 303 records to `packs/patient-inbox-router/data/` and rewrote its model. The
full suite was running in the background on the same tree, so its result was void. `git status`
showed it within a minute; the three files were restored with `git checkout`.

### Root cause
A test passed a path inside the repository to a function that writes. Nothing in the function
or the suite stood between a test and the repository's own packs.

### Rule
A function that writes into a pack refuses the bundled packs and the registry's cache by where
the pack is on disk (`core.registry.origin_of`), not by how it was loaded. A test of such a
function builds every path it passes from `tmp_path`, and its module has an autouse fixture that
fails a test after which the repository's pack no longer has its digest. While a full run is in
progress, nothing else that can write runs in the same tree.

### Verification
`git status --short packs datasets` is empty after every test run, and
`tests/test_improve.py` holds the fixture.

## 2026-11-10 - testing

### What happened
`mendari improve` held 30% of the new cases out and judged a retrained model on them. It told
cases apart by their whole input, so the same message with another time stamp, channel or
capitals was another case. A review gave it each message three times: copies fell on both sides
of the split and every held-out case came out right. It also learned from messages of the pack's
own test once their records differed in one field. The tests gave each message once.

### Root cause
"The same case" was decided by the record, while the model reads only part of it. Any field the
model does not read made two cases of one.

### Rule
When data is split to judge a model, identify a case by what the model reads of it (its
features), and use that one identity everywhere: for duplicates, for conflicting labels, for
what the pack already holds, and for the split itself. Test the split with every case given
again as another record of the same text.

### Verification
`tests/test_improve.py::test_a_message_received_again_is_one_case` gives each message three
times and expects the run on each message once.

## 2026-11-25 - communication

### What happened
Rewriting the root files for wave 6, the README said in three places that the repository was not
public (`gh repo view` says it is), and the README, CLAUDE.md and the `core` marker in
pyproject.toml said the edit loop takes about 20 s (measured: 54 s and 60 s, 48 s of it CPU).
No test failed for any of them, and the same files' claims about the code were held by tests.

### Root cause
Facts about what surrounds the code (the repository's visibility, a package index, a hosted
site, a tag, how long a command runs) were written once and then carried forward as if a test
held them, like the facts about the code.

### Rule
Whenever a root file is edited, check each sentence it states about something outside the code
at its source: the repository's visibility (`gh repo view --json visibility`), the package index
(`https://pypi.org/pypi/mendari/json`), a hosted site (its address), the remote's tags
(`git ls-remote --tags`), a time or a count (run it and measure). A number no test pins is
measured before it is written, and the commit says how; one that was not measured is left out.

### Verification
The commit that edits a root file names each such fact and the check behind it, as the wave 6
phase 5A commits do.

## 2026-12-03 - testing

### What happened
The record of the gate code's mutation testing (`scripts/check_mutants.py`, "What the score
covers") said it listed all that mutmut 3.8.1 never mutates. Each review of wave E0 found a kind
it left out: the arguments of `len` and `isinstance` (the third re-check), an f-string's words
and a triple-quoted string (the fourth), and, in the round that fixed those, an f-string with no
words at all, found only when the new operator was compared with mutmut's own on every plain
string of the package.

### Root cause
A claim that a list was complete ("all that the tool never does") was held by naming the kinds
found so far, so each list was as complete as the search that made it; and the operator written
to close one gap was first trusted on a sample.

### Rule
Hold a claim of completeness by a test over the thing itself, not over the list: here, every
literal in a function of the gate code (each run of a string's words, each f-string with none,
each number, each truth value) is changed by some mutant the job's mutmut makes, read with
mutmut's own `create_mutations`, so a kind nobody has named fails by its line. When code imitates
a tool (an operator added to mutmut's), test it against the tool's own on every input the code
base holds, not on a sample.

### Verification
`tests/test_mutation_score.py`: `unchanged_literals`, which the test over every literal runs on
the gate code, names none of its places; without the f-string operator (`words=False`) it names
199. `test_an_f_string_s_words_are_changed_as_mutmut_changes_a_plain_string_s_text` compares the
operator's texts with `operator_string`'s for each run of words of the gate code's f-strings, and
for each of its plain strings that could be such words.

## 2026-12-03 - testing

### What happened
The move rule of `scripts/check_coverage.py` takes moved code as moved only where its old
definition is gone, looked for by name. Each re-check of wave E0 found one more way a change
hides the old one under another name: its file renamed (the fourth re-check), then the class
around it renamed (the fifth). Each fix followed the one rename it was shown.

### Root cause
The rule identified a definition by its whole dotted name in its file, every part of which the
same change can rename, remove, add or move; a fix that follows one part leaves the others.

### Rule
Before fixing a check that identifies a thing by a name, write down every way one change can
alter each part of that name (here: the file, each class or function around the definition,
each block around it; renamed, removed, added, rewritten or moved, alone or together), choose
the identity none of them alters (here: the definition's own name, in the file the old one
became or wherever the change writes one), say where that is coarser and fails closed, and make
each shape a test case, so that the next review finds the family closed, not one more case of it.

### Verification
`tests/test_coverage_floors.py`: `NOT_MOVED` names the family's 21 shapes of class, function and
block (15 of them passed as moves at d84de3a0; the file's three are the sixth fix round's cases),
each case's code compiled first;
`test_a_definition_moved_out_of_a_renamed_class_or_function_is_still_moved` holds an honest move
out of a renamed class or function, and
`test_a_definition_moved_beside_another_of_its_own_name_is_new_code` holds the coarser side, as
the record states it.

## 2026-12-04 - testing

### What happened
The coverage check read `git diff` as git wrote it on the machine at hand. The sixth re-check of
wave E0 found that a path git quotes (a name outside ASCII) was held by no file, so a module none
of whose lines ran passed; that a name with a space failed as "not measured"; and that prefixes
set in git's config held no line. Trying every setting git has for a diff found more: context
between close hunks ended the check in a traceback; a `-diff` attribute, which a pull request's
own `.gitattributes` can give, or a small `core.bigFileThreshold` made git write "Binary files
differ" and hold nothing; a text conversion wrote other lines; another algorithm, or the indent
heuristic off, took other lines as added than CI does. And `str.splitlines` split git's lines,
and mutmut's, at characters neither splits at, ending the check in a traceback.

### Root cause
A reader of another program's output relied on that program's defaults where it ran, and on
Python's idea of a line, instead of asking for the format it reads.

### Rule
When a check reads another program's output, list every setting, attribute and environment
variable that changes what it writes, ask for each explicitly (a flag overrides the program's
config; where its environment overrides a flag, as `GIT_DIFF_OPTS` does `--unified`, clear the
variable), split at the program's own line ending, refuse with words naming the input anything
not in the format asked for, and hold each setting with a test made under it.

### Verification
`scripts/check_coverage.py`: `diff_arguments` and `_path_of`; `tests/test_coverage_floors.py`:
`GIT_SETTINGS` (fifteen settings, each a change made for real under it),
`test_a_change_is_read_alike_whatever_git_s_environment_says`,
`test_a_file_is_held_by_its_name_whatever_git_would_quote_or_end_with_a_tab`,
`test_a_line_is_what_git_ends_at_a_newline`; `scripts/check_mutants.py`: `mutation_of`.

## 2026-12-04 - testing

### What happened
The coverage check's record said that the floors measure the code two of the move rule's limits
let through after a `return`. Python's compiler drops code that cannot be reached, and
coverage.py counts no statement of it, so nothing measured it, however much there was. In the
same round, the annotations test followed a gate function through every module that imports it,
and not a gate module: the same family, one level up, for the third review running.

### Root cause
A backstop was named in the record without being run on the case it was said to cover; and a
rule that follows a value through names followed the value, not what holds it.

### Rule
When a record says something is measured or held by another check, run that check on the case
once and keep the run as a test; where it cannot see the case, close it by a rule or say that
nothing measures it. A rule that follows a value follows every name that can hold it, its
containers too (a module that holds a function, a package that holds the module), and reads
names as the language binds them, scope by scope, so that following more costs no honest code.

### Verification
`tests/test_coverage_floors.py`: `test_code_that_cannot_be_reached_is_no_statement_to_coverage`
reads the record's two cases with `statements_of`; `test_code_that_cannot_run_fails_wherever_it_stands`
holds the rule that closed it (`unreachable`), which cost none of main's 177 changes.
`tests/test_mutation_score.py`: `NAMED_SO` (the gate module named otherwise, a module of gate
functions as a value) and `SHADOWED` (names a scope binds otherwise, which pass).

## 2026-12-04 - process

### What happened
Several rounds of review of wave E0 each closed the case a re-check showed and left its sibling,
and the records then said the family was closed. The seventh re-check found nine more: git's
output read as text, so a carriage return made lines git never wrote; git run with this machine's
environment but one variable, so `GIT_LITERAL_PATHSPECS` hid a change; the move rule's verdict
set by the order of the diff's files (a copy nothing ran passed as moved where its file came
first); a symlinked folder measured by nothing; the readers of the job's times reading a few
spellings, so "12 min" or "twelve minutes" passed; the one-Postgres test seeing only `docker run`
of an image named exactly `postgres`.

### Root cause
Each fix listed the shapes it had seen, so the next shape was unlisted, and passed.

### Rule
Close a family by refusing what the check cannot read or does not expect, not by listing more
shapes: read another program's output as bytes and refuse what is not in the format asked for;
build its environment from an allowlist, not by clearing variables one at a time; account for
every number, unit and named thing in a record a test reads, and fail on any other; account for
every image, tool and command a workflow could start something with. Where a rule picks among
candidates, decide from sets, never from an order (a file's name, a list's), and hold it with a
property test that permutes the order. Then measure what each refusal costs on main's history
and on the code as it is, and say where it would cost an honest change. Never write that a
family is closed beyond what a test holds; state what is left as a limit, where a reader looks.

### Verification
`tests/test_coverage_floors.py`: `test_no_order_and_no_name_of_the_diff_s_files_changes_a_verdict`
and `read_in_every_order` (every change the move tests make), `test_git_runs_in_an_environment_of_its_own`,
`test_a_line_git_does_not_write_between_hunks_is_refused`; `tests/test_mutation_score.py`:
`unread_figures`, `namespace_reads` and `NAMESPACES_READ`; `tests/test_supply_chain.py`:
`test_another_postgres_started_any_way_fails_and_a_mention_that_starts_none_passes`.

## 2026-12-04 - testing

### What happened
A commit stated a property test's power as measured in twenty random local runs: "the 2,000 a run
find the first in every run and the second in about seven runs in ten". On GitHub, Hypothesis
loads its `ci` profile, which sets `derandomize`: every run of CI draws one fixed set of examples,
seeded from the test's own source, the same set until the source changes. CI's power was not a
rate but one draw, made when the source last changed: that set found the first rule at draw 165,
and never the second (the eighth re-check's finding 2).

### Root cause
A figure measured in one kind of run (random, local) was written as a figure of every run, CI's
included, without saying which runs it described.

### Rule
A property test's power measured in random local runs does not describe CI, where Hypothesis
derandomizes. State what CI draws: one fixed set, seeded from the test's source, its decorators and
docstring included, until any of it changes. Measure that set with `CI=true`, and record the figure
where the record does not change the seed it describes (a comment above the decorators); label every
other figure with the runs it describes. Where a class of defect matters on every real input, hold
it there too, not only in a sample: the coverage check decides every change it reads in two orders
of its files.

### Verification
`tests/test_coverage_floors.py`: the docstrings of the two property tests and the comments above
them; `test_a_verdict_bound_to_the_order_or_the_names_of_the_files_ends_the_check_in_words`
(`decided_twice`).

## 2026-12-04 - testing

### What happened
The move rule's property test held that no order and no naming of a change's files changes the
verdict, and nothing held that the verdict was right: two moves of the same lines dropped each
other in every order alike, and an honest move counted as new code (the eighth re-check's finding
1). A property test that holds the verdict to an oracle then found, in its first runs, a defect no
review had: two definitions moved together, their order swapped, and one of them counted as new
code, since a matcher's blocks keep the order of both sides. Its domain left out what a diff does
with lines definitions share; a probe made with git found that too (a decorator two classes share,
aligned as unchanged, cut a moved class, and 14 of #388's moves counted in part as new code), and
the rule now finds a move by its code, not by how the diff lines it up.

### Root cause
A rule was tested for an invariant of its output, never for its output.

### Rule
Hold a rule's output to an oracle written from its record, for inputs drawn so that the right
answer is known by construction (each definition's identity, not the rule's own machinery), and
state the oracle's domain: what it draws, and what it does not, and widen it to what real inputs
hold (lines two definitions share), measuring on history what the domain left out. An invariant
(order, naming) is held beside it, never instead of it.

### Verification
`tests/test_coverage_floors.py`: `test_the_move_rule_s_verdict_is_the_one_its_record_gives` (it
fails on b89c0fff's rule, on the reviewer's tried fix of it, and on the same rule with moves found
by runs, and passes on 100,000 drawn changes of this rule).

## 2026-12-04 - process

### What happened
The tenth fix round of E0 named the compose file in ci.yml's sandbox steps (`docker compose -f
docker-compose.yml ...`, the eighth re-check's finding 4) and pushed it after running only the
three test files it had changed. Two other tests pin those steps' commands word for word
(`tests/test_ehr_baseline.py`, `tests/test_cds_client_sandbox.py`), and CI's `test (3.12)`,
`coverage-run (1)` and `coverage-run (3)` failed on them at fc434ec5. The whole suite had been
started locally twice since, and stopped each time before it ran.

### Root cause
The tests that read a workflow are not only the workflow's own: a feature's tests pin the steps
that run that feature, in files named after the feature. A run of the changed files' tests, or of
the 2026-10-07 lesson's repository-wide files, includes none of them.

### Rule
A commit that changes a line other files' tests may read (a workflow's step, a compose file, a
command in the docs) is followed by the whole suite before it is pushed, or each changed line is
looked for in `tests/` first (`git grep -F` on the line's words). A local run that was stopped
counts as not run.

### Verification
Before such a push, the command log shows the whole suite passing at that commit, or the `git
grep` of each changed line and the tests it found passing.

## 2026-12-04 - testing

### What happened
The tenth fix round widened the move rule's verdict property to what real changes hold (lines two
definitions share) and found two defects with it. The ninth re-check then found a third the
property could not draw: a new definition whose short body (`return None`, `pass`) equalled a
deleted one's, under any name, passed as moved. Every drawn body held its own definition's tag, so
no two definitions of different identity ever shared a body, and that is exactly where a rule that
decides by the body can be wrong.

### Root cause
The domain was widened toward the cases the rule was built for (moves git lines up otherwise), not
toward the cases where the rule's reading and the truth part: inputs the rule reads alike whose
identities differ.

### Rule
When a property's domain is drawn or widened, draw the cases where the rule under test and the
truth can part: for each thing the rule reads (a body, a name, a line), draw inputs of different
identity that read alike there, and inputs of the same identity that read otherwise. The oracle
knows each input by what the draw made it, and gives the record's verdict, stated limits included,
where the record says the rule cannot tell them apart.

### Verification
`tests/test_coverage_floors.py`: `test_the_move_rule_s_verdict_is_the_one_its_record_gives` draws
two shapes under the least size whose bodies hold no tag, and definitions written from nowhere as
twins of found ones; it fails on eb5628d5's rule.

## 2026-12-04 - process

### What happened
410bd39b replaced the move rule's runs of lines with a pairing by code. Its message named one guard
of the runs it removed (a run held a definition whole), and the others went with the mechanism
unnamed: among them the least size a move held (`MOVED_CHARACTERS`, 20 letters and digits), whose
loss let three new definitions pass as moved (the ninth re-check's finding 1, a Low).

The eleventh fix round, writing that rule down, then did the same once more: its first reading of
skopeo, per command, dropped two guards of the token scan it replaced (a command naming Postgres
failed; `skopeo copy` was read after another program, `xargs`), and running each new case through
the old reading and the new, before the push, showed it.

### Root cause
The new mechanism was checked against what it was built to fix, not against what the old one
refused.

### Rule
When a mechanism is replaced, list every guard of the old one (each condition that made it refuse
something) and, in the commit, carry each across by name or remove it in words with its reason.
Then hold each carried guard by a case that fails without it, and run every case either reading
has through both: a case the old reading fails and the new one passes is a guard dropped.

### Verification
The eleventh fix round's commit messages list the guards of the runs (the move rule's least
size), of `git status` (the disk held to HEAD) and of the scan of a script's words for `skopeo
copy`, each with what became of it; `LEAST_SIZE` and the not-HEAD table in
`tests/test_coverage_floors.py`, and `ANOTHER_POSTGRES` in `tests/test_supply_chain.py`, hold
them; `fails-before/old_functions_f2.py` in the round's hand-over runs the new cases through the
old reading.

## 2026-12-04 - architecture

### What happened
Two readings trusted a tool's account of a thing instead of the thing. The coverage check held the
package on disk to HEAD by `git status`, which says nothing of a file the index marks
`--assume-unchanged` or `--skip-worktree`, nor of one a clean filter makes look committed (the
ninth re-check's finding 4). And the one-Postgres test split a step's script with `shlex`, which
reads a comment with `readline` and takes its newline too: the command on the line after a comment
was read as words of the commented one, so a `docker run` of another Postgres there passed, and a
build in `release.yml` was never read (found in the eleventh fix round).

### Root cause
Each reading relied on another program's summary or splitting, whose own state, configuration and
corner cases were not the reading's.

### Rule
Hold a thing by its content where it can be read (hash the bytes and compare them with the
commit's), and where a library splits it, hold the library's reading at each seam the language has
(a comment's line end, an escaped newline, a quote) with a case that would hide a command there.

### Verification
`tests/test_coverage_floors.py`: the not-HEAD table (the two bits, a deleted file under
`--skip-worktree`, a clean filter, each asserting `git status` says nothing); `tests/test_supply_chain.py`:
"16.15 started on the line after a comment", and the control whose `skopeo --version  # ...` is
followed by the build it reads.

## 2026-12-04 - architecture

### What happened
Seven re-checks of wave E0's branch each found one to three Lows and three to eight nits, most of
them in checks that had become parsers of open-ended languages: the one-Postgres test read GitHub
workflows, shell, Docker and skopeo commands and local actions; a test of the mutation job read
every number and unit of time in the English of a YAML comment. Each fix made the parser bigger,
and the next reviewer, trying to break it, found one more shape it missed. The owner decided to
replace them with structural checks (the twelfth fix round).

### Root cause
A check that is an open-ended parser, judged by an adversarial reviewer, does not converge: the
language always has one more way to write the thing, and the reviewer's task is to find it. The
property each parser served (CI tests the Postgres the installs ship; the job's limits fit its
recorded times) was held at the wrong place: in the text that might bring it about, not where it
holds.

### Rule
Check the property where it matters, not every way a file could be written to reach it: ask the
server the tests run on what it is; keep a figure a test holds as data, read as data, never out
of prose. Keep a static check plain (a search, an equality) for the honest mistake, and judge
every check against the stated threat model: honest contributors make mistakes; CI's clean
checkout is the authority; a change written on purpose to get around a check is for code review.
When a review finds a shape a parser in a check misses, first ask whether the property can be
held directly; if it can, that is the fix, not the shape.

### Verification
`tests/conftest.py` (`pytest_sessionstart`, `not_the_installs_postgres`), with
`tests/baselines/postgres.json`; `tests/test_supply_chain.py`,
`test_every_postgres_image_named_is_the_one_the_installs_ship`; `tests/baselines/mutation_job.json`
and `tests/test_mutation_score.py`, `test_the_most_mutants_run_again_fit_the_job_at_every_time_recorded`;
`tests/test_checks_threat_model.py`, which holds the threat model to one wording in each record.

### Supersedes
The parts of the lessons above that close a family by reading every shape of a workflow or a
comment ("account for every number, unit and named thing in a record a test reads"; "account for
every image, tool and command a workflow could start something with"; the `shlex` seam): those
readers are gone, and the verifications that name `unread_figures`, `ANOTHER_POSTGRES` or the
one-Postgres test name tests this round removed.
