# SPDX-License-Identifier: Apache-2.0
"""The most connections a deployment opens to its database, computed from its settings
(ADR-0036's budget with ADR-0038's `unchained` pool; notes/plans/e3-completion.md, §2.5 and
batch 8). `tests/test_connection_budget.py` holds the source and `docs/deploying-with-phi.md`
to it, and the load job (`tests/support/load_job.py`) fails a run whose processes held more.

A process opens, to each store it writes to (the engine's, and the registry's where it serves
one, `MENDARI_REGISTRY=on`), its four pools at most: `readers + writers + counters + unchained`
(`Bounds.connections`, from `MENDARI_DB_POOL`, `MENDARI_DB_WRITERS`, `MENDARI_DB_COUNTERS`,
`MENDARI_DB_UNCHAINED`: 4 + 2 + 2 + 2). Beside them:

- **a store's open** makes one connection of its own, outside the pools, for its schema's lock
  and reads, and closes it before its pools open (`PostgresBackend.__init__`); a process opens
  its stores one after another, so one at a time (`OPEN`);
- **the look-up** of a commit whose answer was cut (`PostgresBackend.outcome`, ADR-0033) reads
  on one of the store's readers, so it adds none (`LOOKUP`).

**The deployment shapes** (`DEPLOYMENTS`), each a number of server processes (on the hosted
service, instances, each one process), the stores each serves, and the connections other
processes hold at once:

- `install`, the one-machine install (`deploy/site`): one engine, the engine's store; its
  scheduled jobs call the engine's routes, but for the backup and its check (`pg_dump`, `psql`),
  one connection at a time (`deploy/site/jobs.sh`); `migrate` runs and ends before the engine
  starts. Beside the engine, one operator command at a time runs in a one-off engine container
  of its own (`mendari-site`'s `in_engine`): `verify`, an upgrade's or a rollback's checks
  before the writers stop (`opens_with`, `$VERIFY`), a hold, a lift, a checkpoint. Each opens a
  store, and is counted as a process (`commands`): a read-only check holds its open's and a
  reader or two, but the formula bounds what any one process may.
- `hosted`, an instance of the hosted service (Vercel and Neon): the engine's store and the
  registry's, on one database. Its pools reach the database through Neon's pooled endpoint
  (`DATABASE_URL`), and a store's open through the direct one (`DATABASE_URL_UNPOOLED`,
  `server/vercel.py`, the open's `migrate_url`): `pooled` and `direct` split a process's
  figure between them. The instances' number is Vercel's (Fluid Compute), not a setting: the
  total is this times the instances (the plan's §7: measured with the owner)."""

from __future__ import annotations

from dataclasses import dataclass

from mendari.core.db import Bounds

# A store's open: one connection outside the pools, one open at a time in a process.
OPEN = 1
# The look-up of a cut commit's outcome: on a reader of the store's own pool.
LOOKUP = 0


@dataclass(frozen=True)
class Shape:
    """A deployment: its server processes (or instances), the stores each serves, and the
    connections other processes of it hold at once; its pools' sizes from `bounds` (None: the
    deployment's settings, `settings.database_bounds()`)."""

    processes: int = 1
    stores: int = 1
    others: int = 0
    bounds: Bounds | None = None
    commands: int = 0  # operator commands beside the servers, each a process opening a store


DEPLOYMENTS = {
    "install": Shape(processes=1, stores=1, others=1, commands=1),
    "hosted": Shape(processes=1, stores=2, others=0),
}


def _bounds(shape: Shape) -> Bounds:
    if shape.bounds is not None:
        return shape.bounds
    from mendari.settings import database_bounds

    return database_bounds()


def pooled(shape: Shape) -> int:
    """The connections one server process of `shape` keeps in its pools (through a pooler
    where there is one): each store's four pools, the look-up's among its readers."""
    return shape.stores * _bounds(shape).connections + LOOKUP


def direct(shape: Shape) -> int:
    """The connections one server process of `shape` opens outside its pools: a store's open,
    one at a time (on the hosted service, to the database's direct endpoint)."""
    return OPEN


def per_process(shape: Shape) -> int:
    """The most connections one server process of `shape` opens: its stores' pools, and an
    open's (the look-up's are its readers')."""
    return pooled(shape) + direct(shape)


def most_connections(shape: Shape) -> int:
    """The most connections `shape` opens to its database at once: each process's, each
    operator command's (a process of its own, held to a process's budget), and the others'."""
    return (shape.processes + shape.commands) * per_process(shape) + shape.others
