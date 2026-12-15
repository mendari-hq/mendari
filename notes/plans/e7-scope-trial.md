# E7 trial A · scope bound by the database, the Postgres half

**On the pinned PostgreSQL 16.16, a login that owns nothing read and wrote only the owner its
transaction was bound to, directly and through PgBouncer.** The
[tests](../../tests/test_e7_scope_trial.py) and [trial](../../tests/support/e7_scope_trial.py)
cover part of [trial A](e7-organization-data-and-scale.md#trial-a-scope-and-reuse) for
[ADR-0041](../../docs/decisions/ADR-0041-organization-data-and-scale.md), section 1, on
disposable `e7_scope_*` tables. They start from integration commit `0c7ab91f`. No store opens
those tables, and no product code, schema, writer mark or pin changed. **Row 10 stays open.**

## What is built

Four projections (decisions, inputs, notes, feedback) have keys that start with the owner, and
children that reference `(org, decision_id)`. A `NOLOGIN` role owns them and the functions. Two
real logins, named for the run, hold the four row commands and nothing else. Each table has row
security enabled and forced, and one policy for each command.

- **Proof.** A trusted issuer signs the login, audience, scope, request id and expiry with
  HMAC-SHA256. The fields are length-prefixed. The server checks it with its built-in `sha256`:
  the key is stored as its two padded blocks, so no extension and no XOR is needed. Only the
  functions' owner can read it.
- **Binding.** `e7_scope_bind` sets a transaction-local setting to the scope behind a second
  HMAC, over the login, transaction id, backend id and scope. Its key is made in the database
  and never leaves it. The policies call `e7_scope_owner`, which recomputes that HMAC and
  answers NULL for anything else. Editing the setting can only lose the scope.
- **Single use.** A second candidate. `e7_scope_bind_once` also records the request id, the
  transaction and the scope, and its policies call `e7_scope_once_owner`: the binding counts only
  while that record can be seen. Each design grants its own bind and no other.

## Results

Synthetic owners `clinic-a` and `clinic-b` have equal keys, and one decision only B has. A
superuser connection checks every effect independently. The catalog, reads, writes, proofs,
edited settings, the walk on one backend and the pooled walk run on both candidates. The opening,
the planted faults and the cost were run on the plain binding only.

| Question | Result |
|---|---|
| Can a plain setting grant scope? | Under a policy that trusts one, yes: the login read B's rows and overwrote B's notes, with a catalog exactly as that policy's design says. Under the binding, the same attempt found nothing. |
| A fixed login for each owner | Confined, with the setting able only to agree with the login's mapping. It needs a login and a pool for each owner. |
| Reads, joins, counts, `COPY`, prepared statements (generic and custom plans) | The bound owner's rows only, or none when unbound. |
| `INSERT`, `UPDATE` of owner or parent, `ON CONFLICT`, `DELETE`, `RETURNING`, `FOR UPDATE` | B's rows unchanged. A key B holds and one nobody holds gave the same code, message and detail. |
| A caller's own cheap function, a failing cast, `row_security = off` | Saw A's rows only. The last is an error. |
| Forged, altered, expired, overlong, wrong audience, wrong login, missing field, missing key | One answer: `28000`, `scope refused`. The server log held the statement's placeholders, not the proof. |
| A, B, unbound, A on one backend, over commit, rollback, an aborted transaction and savepoints | No scope carried over. Rolling a savepoint back puts the setting back as it was. Under the plain binding, a copy the caller kept still binds (finding 2). |
| A copied binding in the next transaction, on another backend, under another login, after a reconnect | Nothing visible, the receiving transaction having an id of its own. |
| Which parts of the binding are checked | Version, login, transaction, backend and key: with the superuser making bindings under the real key, one part wrong at a time, each showed nothing. A transaction id is never another's, so it alone stops every copy a caller can make. The login and backend are a second layer. |
| `core/db.py`'s opening, with the binding before the lock | One round trip with or without it, then one for the write and `COMMIT`. A refused proof never asked for the lock. A read-only snapshot binds too. |
| Through PgBouncer 1.26.1, transaction mode | The same walk passed as the trial's own login, and one backend passed between two clients without its scope. |

Eleven planted faults were each named by the catalog check, among them a missing policy, a wrong
owner and a permissive second policy. Eight also showed in what the login could do. The other
three (row security not forced, a definer without its fixed path, a helper open to all) gave
the login nothing by themselves, so **only the catalog check sees them**.

Cost, one unrepeated run on a busy laptop (load 47): the opening's median rose from 3.1 to
4.2 ms over 300 pairs. A count over 20,002 of 40,005 rows took 7.5 ms against 7.2 ms for the
superuser with a predicate. Treat these as a direction only. The scope is resolved once a
statement, as the plan shows.

## What the trial found against the design

1. **A proof can be replayed until it expires.** Plain `e7_scope_bind` keeps no record. A replay
   grants the same login the same scope, never more. Single use costs a write in each
   transaction, cannot run in a `READ ONLY` one (`25006`), and stops less than its name says:
   **one committed transaction a proof, not one read**. The record rolls back with its
   transaction or savepoint, so what was read under it can be read again until the proof expires.
   Refusing that needs a record kept outside the caller's transaction, which was not built.
2. **"Bind once" does not hold for the plain binding.** A transaction keeps its id when a
   savepoint is rolled back. A caller can bind, copy the setting, roll back, and put the copy
   back later in the transaction. With two valid proofs it can go from one scope to the other at
   will, or clear the setting and bind again. It reaches only scopes it holds proofs for. The
   first version of single use had the same hole, found by review: the record was gone and the
   copy still bound, so one proof served any number of committed transactions. Its policies now
   ask for the record, and the copies show and change nothing.
3. **Every bound transaction takes a transaction id, reads included.** Measure the effect on
   freezing at the expected read rate. It also rules out a hot standby, where none is assigned.
4. **The expiry is checked when binding.** A transaction already open keeps its scope until it
   ends, so the transaction bounds decide how long.
5. **Raw SQL still learns how many foreign rows there are.** `EXPLAIN ANALYZE` of a scan says
   how many rows the policy removed, and `pg_class` gives whole-table estimates. A login also
   reads the statement text of its other sessions. A test pins all three. With two owners, the
   first is the other's exact count. Until volume is accepted as a shared fact, "no count
   escapes" holds for query results only. Keep values in parameters.
6. **Raw SQL can confirm a guessed foreign value.** `pg_stats` is withheld, but the planner still
   uses its statistics for an equality. Bound to A, plain `EXPLAIN` of `label = 'secret label'`
   estimated well over 50 rows where only B had that label, and 1 for a label nobody had. So
   **"no existence difference escapes" is false for a caller that can run `EXPLAIN`**: it learns
   that a common value is there and about how often. It must guess the value, and no value or id
   is listed. With the column's statistics removed and their target at 0, the two estimates were
   equal, at the price of worse plans. Other columns, operators and index probes were not tried.
   Row security alone does not close this: only a caller with no way to run `EXPLAIN` is kept out.

## Not shown

- **Authority.** The issuer is the test. Deriving the scope from authenticated records, the
  purpose and authorization generation, revocation, key rotation and where the key lives are
  not built. A compromised issuer, superuser or host is out of scope, as in the ADR.
- **The stores.** No real table, `Backend` path, pool, chain or `head_read` ran under a policy.
  The opening used `core/db.py`'s own statements and pipeline on a direct connection. `atomic`,
  counter, unchained, ping, open and retries are not covered, nor are a cancelled or cut round
  trip, a lease timeout and a stream disconnect.
- **The other principals.** A person with two memberships or none, the operator, reviewer,
  publishers, reporting site, deployment hold, public views and whole-store verification.
- **The hosted deployment.** PostgreSQL 18 and Neon's pooler were not run. The PgBouncer here
  looks logins up as a superuser (`auth_user`). Whether Neon's preserves the login is open.
- **SQLite.** It has no logins or row security. Its views and authorizer need their own trial.
- **Scale and parallel plans.** The functions are left parallel-unsafe, so a covered scan does
  not run in parallel.

## Reproduce

Use only an isolated Mendari test database on the pinned server. The role names are the run's
own. Each trial drops them and fails if one of their sessions is left. Without the pooler URL,
or where the pooler cannot authenticate the login, the pooled test is skipped and says the
evidence is missing.

```sh
export MENDARI_TEST_DATABASE_URL=postgresql://postgres:mendari-test@127.0.0.1:56432/mendari_test
export MENDARI_TEST_POOLER_URL=postgresql://postgres:mendari-test@127.0.0.1:56433/mendari_test
uv run pytest tests/test_e7_scope_trial.py -n0 -rs
```
