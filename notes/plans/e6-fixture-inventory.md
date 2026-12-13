# E6 bridge fixture inventory

**Statement 8 stays open.** This is a development checkout experiment on the
`6e6f1e59` integration line. The [published predecessor collector](e6-previous-suite.md)
and ordinary pytest configuration are unchanged. Engine `/5` and registry `/4`
belong to this bridge. The published `v0.5.0` registry writes `/3`.

## Reproduce offline

Use cached project dependencies, synthetic data and a dedicated offline host.
Each capture needs a fresh output directory outside the checkout.

```sh
set -eu
evidence=$(mktemp -d)
e6_fixture_inventory() { uv run --offline --no-sync python scripts/e6_fixture_inventory.py "$@"; }
e6_fixture_inventory collect --out "$evidence/default"
e6_fixture_inventory check "$evidence/default"
for revision in 0 1; do
  e6_fixture_inventory sample --revision "$revision" --out "$evidence/run-$revision"
  e6_fixture_inventory check "$evidence/run-$revision" --against "$evidence/default"
done
```

`collect` only collects the default suite. In `collection.json`, the ordered
selected IDs, marker exclusions and warnings sit under `session`. Each full ID
under `inventory.nodes` links to the resolved pytest fixture definitions and
scopes in `inventory.profiles`. The backend comes from the actual `db_target`
parameter. A path alone never proves an open. Direct Python name references
help prioritize review and confer no coverage. The [declarations](../../tests/support/e6_fixture_inventory.py)
expand fixed, reviewed parameter lists independently of pytest. Stale, duplicate
or unsupported entries fail. An unlisted parameter never inherits an exception.
The ordinary cohort identifies an obligation to observe a store.

`sample` collects five exact bridge IDs and runs each twice with one local xdist
worker. After the ordinary run, the [private copy helper](e6-fixture-observer.md)
prepares the audit and registry files and a fresh workflow memory connection
before their first reads. Revision zero uses an empty mounted image. Revision
one uses the separately reviewed synthetic reader and seeded image. The creation
test still requires a missing file and its one raw mark read. The constants
test requires zero connections.

The [runner](../../tests/support/e6_fixture_runner.py) records setup, call and
teardown, actual fixture setup, catalog and writer fences, and file identities.
Two explicit read-only verifier children check the written chains at teardown.
Their opens count separately from the tests. Reconciliation checks run, role,
worker, node, phase, ordinal, launch ticket and PID, the fixture digest returned
through xdist, controller and worker command, session and process returns,
and both child returns. `check --against` also compares each sampled node with
its default collection entry. Use two default directories to compare collections.

## Local observation at `85fed43d`

Two Python 3.12.12 collections produced byte-identical reports and summaries.
The inventory SHA-256 was
`9f41f1faa93989c8300dd92dd5d983aefe18eb26ba42cd7a1732cedeadc7eaab`.
Pytest selected 23,802 IDs across 571 modules, with 717 deselections
and zero warnings. Of those selected, 2,077 had ordinary obligations and 394
had named reasons (231 historical, 124 broken, 10 absent, 8 exact-schema,
13 no-database and 8 subprocess). **21,331 remained unclassified.** Collection
also saw a Git subprocess in `tests.test_spdx.sources` and an import-time SQLite
connection in `tests.test_fuzz_server_hub_parsers`. Both sit outside test phases.

Both pairs matched the default entries. Each session passed five tests with
five worker opens, two verifier opens, two new engine events, eight new registry
events and zero warnings. The 200 focused checks included the 46 new cases,
the original collectors, prepared fixtures and selected catalog controls.
Ruff and mypy passed. Recollect after integration.

The other 23,797 selected IDs have no paired fixture observations. The audit hooks
only see participating Python interpreters. Shared fixtures, native drivers,
unregistered descendants, PostgreSQL, the full suite on a published bridge,
a deliberately incompatible expansion and rollback still need separate proof.
The local source digest covers Python sources, configuration, lock and layout
manifest. It provides no artifact authentication.

## Integrated queue catalog

At `8e17ea50` the integrated collector selected 23,856 nodes, deselected
717 and emitted no warnings. It found 2,079 ordinary obligations, 394
named cases and 21,383 unclassified nodes. Both sample runs and their
independent checks succeeded with the [compiled queue
layout](e6-layout-bridge.md#queue-layout-recognition) and with layout
zero. Each session reported five test opens, two independent verifier
opens and an increase of two engine and eight registry events. Both
samples matched the same default collection. The other 23,851 nodes
still lack paired observations at this revision.
