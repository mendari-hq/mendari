# Engineering standard

What Mendari's engineering is held to: how the engine behaves under load, failure, retries and
upgrades, and how it is tested and run. Fifteen statements. Each is to be held by a machine: a
test or a CI job that fails when the statement stops being true.

This page is honest about where that stands. "Held by" names the checks that exist today.
"Still to hold" says what is missing, and is empty only when nothing is. A test reads this
page (`tests/test_engineering_standard.py`): every check named here must exist, and the number
of statements with something still to hold can only go down.

Where a published practice exists it is named, and followed rather than reinvented.

| # | Statement | Held by | Still to hold |
|---|---|---|---|
| 1 | **Behaviour under concurrency and failure is checked by a machine, not by reading.** The real code runs under a scheduler that picks, from a seed, which client goes next and where a crash falls, against a reference model (deterministic simulation; histories checked for the order they claim). | Concurrent writers on one chain: `tests/test_audit_integrity.py`. A crash during a write, then a restore: `tests/test_restore.py`. | The simulator, its seeds on both databases, and the planted faults it must find. |
| 2 | **A request may be sent twice** (the IETF's Idempotency-Key header draft): every route that changes something takes a key, and the request sent twice, with the answer dropped before and after the commit, has one effect. | | Idempotency keys on every route that changes something. |
| 3 | **A hold is a line on the chain.** No automated decision and no released action follows a hold that covers it, before that hold is lifted. A signed release lives a stated number of seconds, and that number is the only window. | A hold covers what it names, only ever lowers automation, and takes effect at once on the instance that set it: `tests/test_hold.py`. | The order checked on the chain itself, by one function in `audit verify` and in the simulator; no window between instances. |
| 4 | **No lock is held across a round trip to the database, anywhere.** A counter fails on more than one statement between taking the chain's lock and the commit; a decision's round trips have a ceiling; a benchmark runs with the database at a distance. | | The counter and the benchmark in CI, then one statement under the lock at every place that takes it. |
| 5 | **Every wait is bounded, overload is refused, and one organization cannot slow another.** At twice the measured capacity every answer is a success or a 503 that says when to retry; health, the review queue and a hold stay answerable; a lock holder that freezes delays nobody past the bound. | A decision's remote calls share one deadline: `tests/test_decision_deadline.py`. Rate limits and daily caps hold under concurrent callers: `tests/test_limits.py`. | Bounds on every wait on the database; a bound on work that calls a model; the load test; fairness between organizations. |
| 6 | **The log proves itself to someone who does not trust the operator:** a Merkle tree, a signed head at every batch, a proof that one decision is in it, a proof that each head extends the last, a specification, test vectors, and a verifier that shares no code with the engine. | The chain verifies, and a rewritten record, an event left out or a fork is found: `tests/test_audit_integrity.py`. A signed daily checkpoint shows a rewrite from before it: `tests/test_signed_checkpoint.py`. | The tree, receipts, exported heads, the specification and the second verifier. |
| 7 | **A decision can be replayed** from its record alone, with no model, and an upgrade lists the past decisions it would change. | Policy is a pure function of what it is given, and no cap raises an outcome: `tests/test_policy.py`, `tests/test_caps_together.py`. | The replay command, and a corpus of each release's records that CI replays. |
| 8 | **An upgrade cannot corrupt, and what is published stays compatible.** The database refuses the writes of an older release; the last release's suite passes on this one's schema; the API, the agent contract, the record and each chained event kind have a versioned schema. | A database made by a pre-release or by a newer release is refused when it is opened: `tests/test_schema_baseline.py`. | The database refusing an older release's writes, with the released packages run in CI; versioned schemas compared with the last release's; a drill of going back. |
| 9 | **Recovery is automatic, bounded and measured:** how much may be lost and how long it may take are stated, and a drill measures both, with no step by hand. | A restored backup verifies against a signed checkpoint, and a chain rewritten after the restore is found: `tests/test_restore.py`. | A restore that reconciles by itself; continuous archiving at a site; the stated figures and the drill. |
| 10 | **The database enforces tenancy and refuses an impossible row, and no key lives in the environment.** | Every route, called as two organizations, shows neither the other's data: `tests/test_two_organizations.py`. The database refuses a second event after the same head: `tests/test_audit_integrity.py`. | Row-level security on every table that holds an organization's data; the rows the database refuses; a key for each organization, wrapped by a key manager. |
| 11 | **Everything is seen, and nothing a patient wrote is:** traces and metrics, and no input, text or note in a log line, a span, a metric's label or an error's body. | No text an agent wrote is in an answer that should not carry it, or in a log record: `tests/test_no_text_in_fhir_answers.py`, `tests/test_held_texts.py`. The request log's fields are an allow-list: `tests/test_security_log.py`. | Traces and metrics; an inventory of every column that can hold a patient's text; an erasure test over all of them. |
| 12 | **The tests are measured, and time has one source:** branch coverage and mutation testing with floors that only rise, a fuzzer on every parser of untrusted input, the API exercised from its own contract, and no read of a clock outside one module. | Warnings are errors, and the suite runs on three Python versions, on SQLite and Postgres, and in a browser: the CI jobs `test` and `browser`. | Coverage and mutation floors; fuzzing; the API from its contract; one clock. |
| 13 | **What is published can be checked:** provenance and signatures on the images as on the package, a package that rebuilds to the same bytes, and a release that verifies what it published. | The action Mendari publishes uses only commits the workflows pin: `tests/test_ci_action.py`. The package is published by trusted publishing, with provenance: the release workflow's job `publish-pypi`. | A test that every workflow pins what it uses by commit; signatures and provenance on the images; the rebuild; the release verifying itself. |
| 14 | **It works with data in it:** with 1 and 10 million events, verification, the review queue, retention and the benchmark stay under stated ceilings of time and memory. | | Seeded data at both sizes, with the ceilings. |
| 15 | **This standard is executable:** each statement names its checks, and a test fails when one names a check that does not exist. | `tests/test_engineering_standard.py`. | |

## How to read a row

- A file named under "Held by" is a test file in the repository. A job is a job of
  `.github/workflows/ci.yml` or `release.yml`.
- "Held by" is what exists, not what is enough. A statement is held when "Still to hold" is
  empty.
- The decision records say how each statement is to be met: they are under Decisions in
  this site's navigation.
