# Mendari: project notes for Claude

Python 3.11+ · uv · pydantic v2 · FastAPI · SQLite (local) or Postgres (Vercel, the one-machine install) · no frontend build step.

## Commands

```bash
uv sync                                   # install (dev group included)
uv run pytest -n 6                        # full suite, about 11,500 tests; warnings are errors
uv run pytest -m core -n 2                # the edit loop, 1,417 tests in half a minute (only its files are collected): manifest loading, decisions, policy and its caps, actions, audit
uv run pytest tests/test_<area>.py        # and the file for what you changed (not with -m core, which filters it)
uv run pytest --lf                        # after a failing full run: only what failed
uv run pytest -m browser                  # dashboard in Chromium, about 420 tests (once: uv run playwright install chromium)
uv run pytest -m slow                     # the structural R4 gate over HL7's 5,309 R4 examples (if cached)
# The latest published release alone (tests/support/older.py: 0.6.0), from PyPI (cached in
# var/older-releases), against this tree (ADR-0028). Set MENDARI_TEST_DATABASE_URL for
# Postgres and MENDARI_TEST_POOLER_URL for PgBouncer on that same disposable server.
# Both CI release checks set both variables. Without the pooler six retry cases skip.
# A new release replaces the pin (tests/test_older_releases_rule.py). At the current marks
# (the release and this tree both at engine /6 and registry /4) the four fence cases of
# test_older_releases.py and the one of test_older_registry.py are skipped until that store's mark
# rises, and then run in place of the sharing ones. No other test switches: test_older_digest.py,
# test_layout_releases.py, test_retry_predecessor.py, test_older_replay.py and the site's rehearsals
# are written for equal marks, and whoever raises one rewrites those that fail.
# MENDARI_OLDER_STEP=mark raises the marks by hand instead of migrating (how main fails).
uv run pytest -m older -rs
MENDARI_WRITE_PIN=1 uv run pytest -n 6     # write the pin of a mark no tag holds yet (tests/pins/)
uv run mendari migrate --db var/mendari.db --check   # what migrating a database would do
# Postgres backend tests (Mendari's own container; never reuse another project's database), on
# the Postgres the installs ship: the suite stops unless the server is the one
# tests/baselines/postgres.json records. "too many clients" there is the container's connection
# limit, not a bug: rerun that file alone.
docker run -d --name mendari-pg-test -e POSTGRES_PASSWORD=mendari-test \
  -e POSTGRES_DB=mendari_test -p 127.0.0.1:56432:5432 \
  postgres:16-alpine@sha256:f2f98726820d0342055351c6e9d36e705f5bfffb3dd53ff556325114b08afb6d
MENDARI_TEST_DATABASE_URL=postgresql://postgres:mendari-test@127.0.0.1:56432/mendari_test uv run pytest -n 6
# The hosted deployment (Neon) runs PostgreSQL 18: the layout, migration and backend tests and
# -m older on it, as CI's postgres-hosted job (the file's `hosted` record, MENDARI_TEST_POSTGRES).
docker run -d --name mendari-pg18-test -e POSTGRES_PASSWORD=mendari-test \
  -e POSTGRES_DB=mendari_test -p 127.0.0.1:56518:5432 \
  postgres:18-alpine@sha256:160c9d77c84f677c94b26bd4756374f9e5a482a2d225b727776e4d8ad864bf58
MENDARI_TEST_POSTGRES=hosted MENDARI_TEST_DATABASE_URL=postgresql://postgres:mendari-test@127.0.0.1:56518/mendari_test \
  uv run pytest -n 6 tests/test_layout_manifests.py tests/test_migrate.py   # e.g.; the job's whole list is in ci.yml; then -m older
# What a request costs the database, held to baselines (tests/baselines/; CI's round-trips job).
# Each needs MENDARI_TEST_DATABASE_URL as above; the pooler is PgBouncer in front of that container.
docker network create mendari-net && docker network connect mendari-net mendari-pg-test
docker run -d --name mendari-pgbouncer-test --network mendari-net -p 127.0.0.1:56433:5432 \
  -e DB_HOST=mendari-pg-test -e DB_USER=postgres -e DB_PASSWORD=mendari-test -e POOL_MODE=transaction \
  -e AUTH_TYPE=scram-sha-256 -e MAX_CLIENT_CONN=400 -e DEFAULT_POOL_SIZE=40 edoburu/pgbouncer:v1.26.1-p0
export MENDARI_TEST_POOLER_URL=postgresql://postgres:mendari-test@127.0.0.1:56433/mendari_test
uv run pytest tests/test_round_trips.py   # a request's round trips and statements under the chain's lock, direct and pooled
MENDARI_ROUND_TRIPS=update uv run pytest tests/test_round_trips.py -n0   # write that baseline from a run
MENDARI_LOCK_RATCHET=check uv run pytest -n 6    # the same for every exclusive session the whole suite runs (update: write it)
# The whole suite on another layout's catalog (tests/support/layout_hook.py; --revision 0 or 1): a
# test whose store must start empty, older, damaged or exact, or that starts a Python process, is
# named in tests/support/layout_cohorts.json, and any other store off the template fails the run.
uv run python -m tests.support.layout_hook --revision 1 --out /tmp/queue.json   # prints FILE#SHA256
MENDARI_TEST_LAYOUT=FILE#SHA256 uv run pytest -n 6
uv run python scripts/bench_chain.py --check tests/baselines/bench_chain.json   # decisions a second, the database 0, 1, 5 ms away
uv run python scripts/bench_chain.py --runs 5 --json tests/baselines/bench_chain.json   # a new baseline (tolerance: its runs' spread), on a quiet machine
# Branch coverage, the subprocesses tests start included (CI: the job coverage-run, the suite in
# six parts side by side, and the job coverage), held to floors that only rise
# (tests/baselines/coverage.json; --update raises them); --base, once for each branch a change
# merges into (CI: the pull request's base and main), measures the lines a change touched.
# With MENDARI_TEST_DATABASE_URL a whole run measures what CI does. --suite-part 2/6: a part.
# A test's upper bound of time is `time_bound(seconds)` (tests/support/timing.py): none under the tracer.
uv run coverage erase && uv run coverage run -m pytest -n 6 && uv run coverage combine && uv run coverage json
uv run python scripts/check_coverage.py --base origin/main
# The gate code's mutation score (core/policy.py, core/policy_view.py, core/spec.py,
# core/workflow_runs.py, core/replay.py, core/replay_wire.py, core/replay_arithmetic.py,
# core/request_key.py, core/audit/_order.py, log_format.py; CI: the job mutation, its runs' times
# in tests/baselines/mutation_job.json; a Mac 10 and 16 minutes with the 8,284 mutants of
# 2026-12-14, eight at a time (--max-children 8) beside other work): every survivor is killed by a
# test or recorded as equivalent, and every function
# with no mutant recorded as unmutated, in tests/baselines/mutation.json; a record holds the hash of the code its reason rests
# on (`rests_on`, and `through` a caller: code its function never meets, which makes no record new), and check_mutants.py says the new one when that code changes. A verdict counts only as the
# session's own report confirms it; a mutant mutmut stopped at its limits (a busy machine), or whose
# verdict nothing confirms, is run again alone by check_mutants.py (--budget), and one that hangs
# fails unless recorded under `hangs`. --base, once for each branch a change merges into, lists the
# records it adds. mutants/ keeps verdicts between runs, and no session's report confirms a verdict
# a reused one kept: remove it for a fresh one.
# run_mutmut.py is `mutmut run` making what mutmut skips in the arguments of `len` and
# `isinstance`, and an f-string's words (on 2026-12-03 2,134 mutants, not 1,578); the check
# fails a mutants/ made otherwise, or before the code or the tests changed.
rm -rf mutants && PYTHONHASHSEED=0 uv run python scripts/run_mutmut.py && uv run python scripts/check_mutants.py --base origin/main
uv run ruff check src tests scripts && uv run ruff format --check src tests scripts
uv run mypy src tests
uv run lint-imports                       # the import contracts (pyproject.toml, [tool.importlinter])
uv run python scripts/check_doc_snippets.py  # the API examples (dashboard/snippets) on a local server
uv run mendari demo                       # the bundled demo agent end to end, offline
uv run python scripts/demo_agent_data.py  # regenerate the demo agent's datasets and simulated grades (--check in CI)
uv run python scripts/log_vectors.py      # regenerate the log's test vectors, tests/vectors/log (--check in CI)
uv run python scripts/journal_vectors.py  # regenerate the recovery journal's draft vectors (a trial, ADR-0040; --check; a test runs it)
uv run python scripts/check_provenance.py --offline  # who published the predecessor's wheel (CI's older-releases job: without --offline, cosign too)
uv run python -m tests.support.fixture_agents   # regenerate the fixture agents' datasets and cards (--check; the tests run it)
uv run python -m tests.support.fixture_records  # regenerate the chart-summary fixture's FHIR records (--check; likewise)
uv run python scripts/agent_wire_schema.py  # regenerate the agent protocol's schemas, tests/contracts/agent-wire (--check; a test runs it)
uv run python scripts/fhir_r4_schema.py   # regenerate the R4 structure rules from HL7's pinned schema
docker compose up --build                 # HAPI FHIR + engine + worker sandbox, on the demo agent
# The one-machine install (deploy/site), run for real with Docker: builds the image, a few minutes.
MENDARI_SITE_E2E=1 uv run pytest tests/test_site_e2e.py -n0 -p no:cacheprovider
# The upgrade from the published 0.6.0, by digest, to this tree and back, and cut at each durable
# step; a registry that signed, never restored over (about a quarter of an hour; cosign for the
# signed cases; MENDARI_REHEARSAL_REPORT=<file> keeps each result).
MENDARI_SITE_E2E=1 uv run pytest tests/test_upgrade_rehearsal.py -n0 -p no:cacheprovider
# The proof the release commit of new marks needs (tests/test_previous_layout.py): from a clean
# checkout, and again whenever a file it names changes (tests/support/signed_crossing.py). Skipped
# while the release's marks are this tree's.
MENDARI_SITE_E2E=1 MENDARI_SIGNED_CROSSING=write uv run pytest -n0 -p no:cacheprovider \
  tests/test_upgrade_rehearsal.py -k signed_release_across_the_mark
# After publication, on the new release tag, before advancing the predecessor pin.
# Use the engine index digest (sha256:...) recorded by verify-release. Requires cosign.
MENDARI_SITE_E2E=1 MENDARI_REHEARSAL_DIGEST="$ENGINE_INDEX" uv run pytest tests/test_upgrade_rehearsal.py -n0 -p no:cacheprovider
docker run --rm -v "$PWD/deploy/site:/mnt:ro" koalaman/shellcheck:stable /mnt/mendari-site /mnt/jobs.sh
# The Hub (hub/, Next.js) against a seeded local registry, as CI's hub-site job: npm ci, lint, typecheck, build, test.
# The log's second verifier (verifiers/log), as CI's log-verifiers job: npm ci, npm run typecheck, npm test, npm run test:browser.
```

## Rules of the codebase

- **No real PHI, ever.** Data is synthetic: the demo agent's comes from
  `scripts/demo_agent_data.py`, the fixture agents' from `tests/support/` (`fixture_agents.py`,
  `fixture_records.py`).
- **Mendari is a separate project.** Never reuse another project's code, connectors,
  credentials, databases, containers or configuration defaults. Before connecting to a local
  port, check which container owns it (`docker ps`).
- **Agents only.** The product bundles one agent, the demo agent `agents/portal-message-agent`
  (`mendari/portal-message-agent`), and no other. The tests decide with synthetic fixture
  agents (`mendari-test/...`): `tests/fixtures/agents/` (`triage`, `clinical-review`,
  `chart-summary`, served by `tests/conftest.py` where bundled agents are) and the small ones in
  `tests/fixtures/mini-agents/`. The product names none of them: a command or script that needs
  an agent the product does not bundle takes `--agent`, and CI gives it the fixture's folder
  (`--agent tests/fixtures/agents/triage`).
- **One vocabulary.** The governed unit is an **agent**, in everything a person reads or types
  and in the code. Its former name appears in no tracked text file outside `notes/`, `tasks/`,
  `licenses/`, vendored folders, lockfiles, binaries and the log's generated vectors, and the
  five former reference agents' ids in none outside `notes/` and `tasks/`. One rule holds both,
  `tests/test_vocabulary.py`, and it lets through only the words that merely hold the letters
  (`package`, `packet`, `unpack`, `backpack`, `struct.pack`).
- **Nothing from before the first release.** 0.1.0 reads nothing a pre-release Mendari made and
  keeps no old name working (ADR-0026). Each store's schema is the first release's baseline with
  its migrations since (`core/db.py`: `mendari-engine/6`, `mendari-registry/4`, ADR-0028), and a
  database a pre-release made is refused, never read or migrated. Every other format the release
  writes is at `/1`.
- **An older writer is refused by the database** (ADR-0028). Every chained insert names the
  mark its engine writes (`writer`, never hashed) and a trigger on the chain's table refuses
  another or none: a newer release's migration fences a running older one (`WriterFenced`: 503,
  readiness `fenced`). Only a named step migrates (`mendari migrate`, the site's `migrate`),
  never a server's start (`MENDARI_MIGRATE=on` has no effect on an existing store,
  `tests/test_later_mark.py`); an open that was not told to runs no DDL and writes nothing
  (`NotMigrated`). Every change of a table, an event kind or a payload key raises the mark,
  with a migration (`_migrate`, told the version it found): the pin (`tests/pins/`,
  `tests/test_writer_pin.py`, the keys checked at the end of a run) fails one that does not,
  unless it records it as compatible with a reason, and a released mark's pin never changes.
- **The agent and its service.** The governed unit is the agent: `agent_id`, `agent_version`
  and `agent_digest` in decisions, records and the database (a decision's JSON names it under
  `agent`: `id`, `version`, `digest`). The process that answers for an `agent` variant is its
  **service**: the variant's `service_id`, the `service_version` the service reports, a
  calibration's `service`. `type: agent`, `MENDARI_AGENT_URL`, `MENDARI_AGENT_TOKEN` and the
  agent HTTP contract keep the agent's name.
- **The demo agent's data is derived.** `scripts/demo_agent_data.py` writes its `test.jsonl`,
  `written.jsonl` and `written_grades.jsonl`; edit the script, rerun it and commit the script
  with what it wrote. Its canned agent misses paraphrased urgent messages on purpose: the
  evaluation is meant to catch it.
- **The gate code is measured by mutation.** mutmut 3.8.1 never mutates the code at module or
  class level; a decorated function, `__new__`, `__getattribute__`, `__setattr__` or an
  enumeration's `__init__` or `_generate_next_value_`; a decorator, an annotation, or a default
  more than a name, a number or a string; nor, in a function's body, the arguments of `len` and
  `isinstance`, or a function or class defined there; nor the words of an f-string, or a
  triple-quoted string. So a validator or property in a gate module (`core/spec.py`,
  `core/policy.py`, `core/workflow_runs.py`, `core/replay.py`) only hands its work to a
  function of the module (`_checked_labels`), which mutmut mutates; a function with no mutant is recorded in `tests/baselines/mutation.json` with
  why; the job's mutmut makes the mutants of `len`'s and `isinstance`'s arguments and of an
  f-string's words (`scripts/run_mutmut.py`); and the code at module and class level is pinned by
  `tests/test_gate_constants.py`, which a change to it updates: each class whole, as written
  (each field's type and constraints, a model's settings, an enumeration's members, a
  dataclass's fields), each value at module level as plain data of exactly its kind, each
  parameter's default and decorator, each bound checked at its edge. The gate modules keep to the
  shape mutmut and the checks read: no `if`, `try` or `with` at module or class level, no
  lambda outside a function's body, no function, class or lambda's default in a function's
  body, no triple-quoted string in a function but its docstring, and `from __future__ import
  annotations`, so that no annotation runs. Every literal in a function (a string's words, a
  number, a truth value) is changed by some mutant (`tests/test_mutation_score.py`). The whole
  list, and what holds each: `scripts/check_mutants.py`, "What the score covers".
- **The log's format is its specification's** (ADR-0039, `docs/spec/log.md`): `log_format.py` is
  the verifier, stands alone (the standard library and pyca/cryptography) and is measured with the
  gate code. What each vector must give is written in `scripts/log_vectors.py` from the page,
  which never imports the verifier; a new rule gets a valid case and a negative one.
- **Policy only lowers automation.** Caps (per-label, provider failure, risk level) may turn
  AUTO into HUMAN_REVIEW, never the reverse. Risk-level limits live in `core/policy.py`, not
  in manifests (ADR-0002).
- **The action gate lives in `core/policy.py` and only tightens** (ADR-0023): `EFFECT_GATES`,
  `gate_of`, `disposition`. A manifest (`allow_auto: false`), an agent nobody vouched for, a
  second signal that did not agree on a proposal and arguments that can hold free text
  (ADR-0027: `ActionSpec.free_text`, `holds_free_text` in `core/spec.py`; anything but a menu:
  every string an `enum` or a `const`, every number listed or an integer in a range of at most
  `MAX_ACTION_ENUM` values, no array, at most `MAX_ACTION_MENU` arguments in all) each make a
  gate stricter; nothing
  loosens one. A proposal chains `free_text` either way, and one that says nothing is read as
  free text. Mendari authorizes an action and records it, and runs none: its client
  (`mendari.client`, ADR-0037) calls only the runner's callable, and the server runs no effect.
- **A text is handed only to a person** (ADR-0027). An answer carries what an agent wrote only
  with a decision that awaits one (`DecisionResult.drafts` and `written`, `core/decision.py`):
  an automated or a blocked decision returns none and keeps none, and no outcome changes. A
  held text is the note of `output.held`, kept only where the input is; a review gives each a
  verdict and releases only by name free text and an action asked for after the decision
  (`AuditStore.resolve_review`: `texts`, `release_actions`, `not_named`; `actions.by_name`),
  and never a text or an action that was kept and that nobody can read: erased (`text_erased`;
  `actions.erased`), or not opened here (`unreadable`, `missing`; `actions.unopened`: the review
  is refused unless it withholds the one and denies the other by name).
  `tests/test_agent_outputs.py`, `tests/test_held_texts.py`,
  `tests/test_held_text_routes.py`, `tests/test_unreadable_texts.py`.
- **A calibration is tied to the service version it was fitted for** (ADR-0024): when the
  agent's service reports another version, or none, nothing is rescaled and the decision is
  capped. The version cap and the second signal's are `apply_policy`'s step 7, the actions'
  cap its step 8, and the workflow run cap its step 9 (ADR-0030), in that order (the module's
  docstring; `tests/test_caps_together.py`).
- **A workflow run only lowers automation** (ADR-0030): linking a decision with `after` joins the
  workflow run of those earlier decisions (`core/workflow_runs.py`, measured by mutation with
  `core/policy.py` and `core/spec.py`). Its cap is `apply_policy`'s step 9 (last): any decision
  it follows through `after` (the transitive closure, not every earlier decision of the run) that
  waits for a person, was blocked, or was made by another version of the agent lowers `AUTO` to
  `HUMAN_REVIEW`, and nothing lifts it. Shadow runs record `held_from` and
  never mix with live runs (`409`); `GET /api/workflow-runs/{decision_id}` and
  `#workflow-run/<id>` show ids and states only; served FHIR `Task`s carry `groupIdentifier` and
  search by `group-identifier` (which scoped credentials use).
- **A judge's figure is withheld unless validated.** Written output (ADR-0025): an agent's
  manifest declares `outputs` and `rubrics`; clinicians grade blind, a model judge grades
  every text, and the judge's pass share for ungraded texts is reported only where its agreement
  with clinicians clears the floors (on the levels and on pass or fail, not leaning lenient, few
  texts it could not grade). `mendari written eval` and `mendari written round create | assign |
  progress | close | list`; the gate and report are `evals/written.py`, the round store
  `core/written.py`, the judge `providers/judge.py`, the console `dashboard/written.js`. The
  floors live in `core/spec.py` and a manifest may only tighten them. A state takes 2,000
  resamples or more, and no command takes a seed once grades exist. A closed round's report is
  served only while its hash is the one the audit chain holds. The demo's three states are
  staged, and it says so.
- **Providers never raise anything but `ProviderError`** for expected failures, with stable
  codes and no remote error bodies or credentials in messages.
- **Reports never contain case text**, only ids.
- Keep manifest criteria human-readable: they are both documentation and the agent's instructions.
- **Dashboard styles use tokens only** (`src/mendari/dashboard/style.css`, section 1): no hex
  colours, raw spacing or z-index values in components; `tests/test_dashboard_contrast.py` checks
  that, and every colour pair for WCAG AA in both themes. Design plan: `notes/ui-ux-review.md`;
  grade and roadmap: `notes/design-grade.md`.
- **Dashboard scripts are ES modules** with no build step: `main.js` boots, each view registers
  itself in `views` (`router.js`), shared helpers live in `ui.js`; `docs.js` runs the `/docs`
  landing (`docs.html`, filled by `server/landing.py`). The server stamps every module a page's
  scripts import through that page's import map, so a new module needs no registration anywhere.

## Layout

See README "Project layout". Spec: one page, `docs/spec/agent-manifest.md`, for one
`spec_version`, `"0.4"` (`SPEC_VERSION` in `core/spec.py`): a manifest that says another is
refused. Decisions: `docs/decisions/` (ADR-0021: an agent's connection; ADR-0022: the first
administrator and the operator organization; ADR-0023: actions; ADR-0024: a checked confidence
and a second signal; ADR-0025: a judge is trusted by measured agreement; ADR-0026: one release
baseline, agents only; ADR-0027: no free text is released unread). The one-machine install is
`deploy/site/` (its script `mendari-site`,
its settings made by `src/mendari/install.py`); the console's Agents, connection and System
views are `dashboard/agents.js`, `connection.js` and `system.js`, over `server/hub_routes.py`,
`connection_routes.py` and `system_routes.py`. Lessons: `tasks/lessons.md`. Plan and status:
`tasks/todo.md` (the current plan at its top, the engine to the state of the art in
engineering, whose program is `notes/engineering.md`; below it the parked trust-core plan,
"the engineering to A+" and the vision plan, whose Definition of shipped and build prompts are
in `notes/vision-audit.md`, Phase 4).
Plans, reviews and the build log: `notes/` (outside the docs site and the sdist; `docs/` is
only what readers of the site need).
