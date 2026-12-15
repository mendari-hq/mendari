# E7 trial A · one owner per SQLite connection

**A Mendari-managed SQLite connection can confine reviewed reads and writes
to one owner. It cannot make SQLite a tenant boundary.** The
[cases](../../tests/test_e7_sqlite_scope.py) and the
[prototype](../../tests/support/e7_sqlite_scope.py) run on disposable files
and in memory, under [ADR-0041](../../docs/decisions/ADR-0041-organization-data-and-scale.md#sqlite)
and the SQLite bullet of [trial A](e7-organization-data-and-scale.md). No
product store, schema, mark or pin changes, and `core/db.py` uses none of it.

**Consequence for the trust profile: shared SQLite stays in the trusted local
profile.** Three gaps below are outside any connection's reach, and the parts
that hold rest on every statement going through one wrapper. Use Postgres
where a scope needs a principal of its own. The contract is still worth having
on SQLite as a second wall against a forgotten owner predicate in Mendari's own
SQL, which is the fault it stops.

## The contract

Everything belongs to the connection. The file holds no trace of it.

- A function, `mendari_scope()`, gives the bound owner and raises when there
  is none.
- TEMP views filter by it and take the tables' names, so an unqualified
  `decisions` is the filtered one.
- TEMP `BEFORE` triggers check the old and the new row's owner, and the parent.
- An authorizer denies whatever it does not list: reads of `main` tables
  outside those views and triggers, writes outside a running template, every
  schema change, `ATTACH`, `DETACH`, `PRAGMA` and transaction statement, and
  every function but five.
- A lease reads whole results, runs reviewed write templates and offers
  nothing else. On return it rolls back, clears the owner and ends. On checkout
  the pool reads `foreign_keys`, `recursive_triggers` and the TEMP objects back
  and closes a connection where any differs.

## Results

Measured on 2026-12-15 with SQLite 3.50.4 (Python 3.11, 3.12, 3.13) and 3.53.2
(Python 3.14), the same on each: 42 cases on a new file, a reopened file and a
pool whose connection last served the other owner, and 40 in memory. Each denial
has a control where the same statement runs without the authorizer, and each
trigger's refusal one where the write goes through without the trigger.

| Case | Result |
| --- | --- |
| Scoped views: rows, joins, counts | pass |
| A row without an owner is nobody's | pass |
| Qualified base tables, `count(*)`, `rowid`, `EXPLAIN` | pass |
| A base read inside a CTE named as a view | pass |
| The same, the views' names not reserved | **fail** |
| The catalog and table-valued pragmas | pass |
| An error raised over another owner's row | pass |
| The same, `json_extract` allowed | **fail** |
| The same, `json_extract` allowed and the view fenced | pass |
| Counters the connection carries between owners | pass |
| `ATTACH`, `DETACH`, `VACUUM INTO`, schema changes, view replacement, trigger drop, `PRAGMA`, `load_extension` | pass |
| `BEGIN`, `COMMIT`, `SAVEPOINT` in a scope's SQL, a write outside the templates | pass |
| An authorizer that raises | pass, it denies |
| `INSERT`, `UPDATE`, `DELETE`, giving a row away, a child of another owner's parent | pass |
| `INSERT OR REPLACE` over another owner's row | pass |
| The same, `recursive_triggers` off | **fail** |
| Upsert over another owner's row | pass |
| `RETURNING` and row counts: another owner's row answers as an absent one | pass |
| An id another owner already used | **not enforceable** |
| A cached statement after the owner changed | pass |
| A template's cached statement run as a scope's SQL | pass |
| The same, the authorizer not installed again | **fail** |
| A raw cursor open while the owner changes | **fail** |
| An unbound connection, a lease after its return, two owners at once, checkout | pass |
| A privileged reader apart from every lease | pass |
| Recovery after a process ended mid-write (files) | pass |
| Another connection to the file (files) | **not enforceable** |
| The driver's own calls on a lent connection | **not enforceable** |

`load_extension` has the one control that does not succeed: no extension ships
with the tests, so the control shows SQLite going on to look for the file.

## What fails, and what the contract does about it

- **The authorizer knows a view only by name, and a CTE can take that name.**
  `WITH decisions AS (SELECT * FROM main.decisions) SELECT * FROM decisions`
  reports its base read as coming from `decisions`, exactly as the view's own.
  An authorizer that trusts the public name returns every owner's rows. The
  contract filters in inner views with a reserved prefix and refuses a scope's
  SQL that holds the prefix, in any case, before SQLite sees it. That refusal
  is a check of text, outside the authorizer.
- **The authorizer is asked when a statement is prepared, and the driver keeps
  prepared statements.** A permission given by a flag outlives the flag: the
  template's `UPDATE`, sent again as the scope's own SQL, ran. Installing the
  authorizer again makes SQLite prepare every kept statement again. The
  contract does so before and after each template, transaction statement and
  lease. Its cost is not measured.
- **`REPLACE` deletes another owner's row in silence** unless
  `recursive_triggers` is on, since only then does its delete fire a trigger.
- **A predicate can run on a foreign row before the owner's filter does.**
  `notes_decision` holds the decision and not the owner, so SQLite tested
  `json_extract` on the index first and answered `malformed JSON` about a row
  the scope may not see. Listing only functions that never raise closes it. A
  view with `LIMIT -1` closes it as well, and keeps the query around it from
  using the base table's indexes. An index that begins with the owner would
  be the better shape.
- **A cursor left open goes on under the next owner**, since the function is
  asked per row. Leases return lists.

## What no connection can enforce

- **Any other handle.** A plain `sqlite3.connect` on the same file read both
  owners and wrote an orphan with `foreign_keys` off. The TEMP objects bind
  only the connection that made them. Triggers kept in the file would reach
  other handles, and would change the schema.
- **The process.** `blobopen` and `backup` ask the authorizer nothing, and
  `set_authorizer(None)` removes it. `serialize` reads an in-memory database
  and fails on a file. Code in the process that reaches the connection
  reaches every owner.
- **A key shared by all owners.** Inserting an id another owner used is
  refused as a duplicate, so the refusal tells that somebody has it. Ids the
  server draws at random keep that from being useful. A key that begins with
  the owner would close it.

## For a build

- Product `notes.org` may be null. Such a note is in no scope's view, so a
  backfill comes before the view.
- `VACUUM` fails on such a connection with `views may not be indexed`, since
  SQLite rebuilds an index by the table's bare name and finds the TEMP view.
  `ALTER TABLE ... RENAME` failed the same way in a probe. Maintenance and
  migrations need a privileged handle.
- With triggers on a parent, SQLite asks to read its children's keys even for
  an insert. What a template may read follows SQLite's internals, so an upgrade
  of SQLite has to run these cases.
- `PRAGMA foreign_keys` inside a transaction changes nothing and says nothing.
  Set it and read it back before `BEGIN`.
- Open: the cost of preparing statements again and of the views on real plans,
  the rest of the inventory's relations, worker threads, and whether every
  product statement fits five functions and a template.

```sh
uv run pytest tests/test_e7_sqlite_scope.py -n0
```
