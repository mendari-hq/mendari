# SPDX-License-Identifier: Apache-2.0
"""ADR-0033's stage 1 through a pooler, before a deployment serves it through one: the trial its
point 2 asks of the hosted pooler (Neon's) before stage 1 ships there.

    uv run python scripts/trial_pooler.py --database-url postgresql://... \\
        --pooler-url postgresql://...

`--database-url` reaches the server itself (on Neon, the branch's direct address), only to make
a database of the trial's own and to drop it at the end; `--pooler-url` reaches the same server
through the pooler in transaction mode (on Neon, the branch's pooled address, `-pooler` in its
host), as a deployment's `DATABASE_URL` does. Everything else goes through the pooler, by the
engine's own code, in that database:

1. **Records.** Decisions of the bundled demo agent on synthetic messages, recorded as a server
   records them: `BEGIN` with the chain's lock and the opening read in one message, then the
   write and its `COMMIT` in one pipeline. Each is read back, and the chain verifies.
2. **A cut write the server committed.** One decision's round trip is cut once the server has
   committed it (its socket shut, as the watchdog shuts one): the record looks it up by its
   transaction (`pg_xact_status`) and answers it as recorded, on its first try.
3. **A cut write the server was still running.** One decision's `COMMIT` is held up 3 s by a
   deferred trigger, and its round trip cut meanwhile: the look-up finds it in progress, ends
   its backend (`pg_stat_activity.backend_xid`, `pg_terminate_backend`) and answers busy with
   nothing kept; the next try records it.

Each step says `ok` or what failed, on a line of its own. The run exits 0 when every step
held, 1 when one failed, and 2 when it could not start (no database made). Synthetic data only,
in a database of the trial's own that is dropped at the end: nothing a deployment keeps is read
or written. The settings of this shell (`MENDARI_*`) are left out: the trial runs the engine's
defaults.

The owner runs it against the pull request's Neon preview branch (`preview/<git branch>`)
before stage 1 is merged (ADR-0033, "What building it found"); `tests/test_trial_pooler.py`
runs it through PgBouncer in transaction mode wherever the suite has one.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import psycopg
from psycopg import sql

from mendari.core import db as db_module
from mendari.core import failpoints
from mendari.core.audit import AuditStore
from mendari.core.decision import Decision
from mendari.errors import StoreBusy
from mendari.sandbox.demo import bundled

RECORDS = 20  # decisions recorded in step 1
WAIT_S = 10.0  # the most a step waits for the server to complete what it was sent
SLOW_COMMIT_S = 3  # how long the deferred trigger of step 3 holds a `COMMIT`
# `CREATE DATABASE` copies a template, and fails while another session is in it (another
# database being made at once): tried this many times, this far apart.
CREATE_TRIES, CREATE_APART_S = 10, 0.5


def with_database(url: str, name: str) -> str:
    """`url` with the database `name`: its other parameters kept (TLS among them), and no
    startup `options`, which a pooler in transaction mode does not keep."""
    parts = urlsplit(url)
    query = [(key, value) for key, value in parse_qsl(parts.query) if key != "options"]
    return urlunsplit(parts._replace(path=f"/{name}", query=urlencode(query)))


@contextmanager
def trial_database(direct_url: str) -> Iterator[str]:
    """A database of the trial's own, made on the server and dropped at the end, whatever is
    still connected to it."""
    name = f"mendari_trial_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(direct_url, autocommit=True) as admin:
        for tried in range(1, CREATE_TRIES + 1):
            try:
                admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
                break
            except psycopg.errors.ObjectInUse:
                if tried == CREATE_TRIES:
                    raise
                time.sleep(CREATE_APART_S)
    try:
        yield name
    finally:
        with psycopg.connect(direct_url, autocommit=True) as admin:
            admin.execute(
                sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name))
            )


def status_of(url: str, xid: str) -> str | None:
    """What the server says of a transaction, through `url`."""
    with psycopg.connect(url, autocommit=True) as connection:
        found = connection.execute("SELECT pg_xact_status(%s::xid8)", (xid,)).fetchone()
    return None if found is None else str(found[0])


def cut(url: str, *, completed: bool, pids: list[int]) -> failpoints.Action:
    """At `db.commit.sent`: the round trip carrying the write and its `COMMIT` cut as the
    watchdog cuts one, once the server has committed it (`completed`) or at once; its backend's
    id kept in `pids`."""

    def action(name: str, context: Mapping[str, Any]) -> None:
        session = context["session"]
        opened = session.opened or {}
        pids.append(int(opened["pid"]))
        if completed:
            waited_until = time.monotonic() + WAIT_S
            while status_of(url, str(opened["xid"])) != "committed":
                if time.monotonic() > waited_until:
                    raise AssertionError("the server did not complete the write")
                time.sleep(0.005)
        db_module._shut(session.connection)

    return action


@contextmanager
def a_slow_commit(direct_url: str, pids: list[int]) -> Iterator[None]:
    """Each decision's `COMMIT` takes `SLOW_COMMIT_S` (a deferred trigger that sleeps); every
    backend in `pids` still running at the end is ended."""
    with psycopg.connect(direct_url, autocommit=True) as connection:
        connection.execute(
            "CREATE FUNCTION slow_commit() RETURNS trigger LANGUAGE plpgsql AS "
            f"$$ BEGIN PERFORM pg_sleep({SLOW_COMMIT_S}); RETURN NULL; END $$"
        )
        connection.execute(
            "CREATE CONSTRAINT TRIGGER slow_commit AFTER INSERT ON decisions "
            "DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION slow_commit()"
        )
    try:
        yield
    finally:
        with psycopg.connect(direct_url, autocommit=True) as connection:
            for pid in pids:
                connection.execute("SELECT pg_terminate_backend(%s, 5000)", (pid,))
            connection.execute("DROP TRIGGER slow_commit ON decisions")
            connection.execute("DROP FUNCTION slow_commit()")


def said(error: BaseException) -> str:
    """An error as one line of the trial's output: its kind and its words, a driver's
    message's several lines joined."""
    return f"{type(error).__name__}: {' '.join(str(error).split())}"


def message(number: int) -> dict[str, Any]:
    return {"message": {"body": f"Synthetic: please refill my inhaler ({number})."}}


def _records(store: AuditStore, agent: Decision, said: list[str]) -> None:
    recorded = Decision(agent.agent, store=store)
    ids = [recorded(message(number)).id for number in range(RECORDS)]
    missing = [each for each in ids if store.get(each) is None]
    if missing:
        raise AssertionError(f"{len(missing)} of {RECORDS} decisions are not in the store")
    said.append(f"{RECORDS} decisions recorded through the pooler and read back")


def _committed_cut(store: AuditStore, agent: Decision, pooled: str, said: list[str]) -> None:
    result = agent(message(RECORDS))
    opened: list[str] = []

    def exclusive(name: str, context: Mapping[str, Any]) -> None:
        if context.get("lock"):
            opened.append(name)

    with failpoints.install(
        {"db.commit.sent": cut(pooled, completed=True, pids=[]), "db.session.open": exclusive}
    ):
        store.record(result, message(RECORDS))
    if len(opened) != 1:
        raise AssertionError(f"answered after {len(opened)} tries, not on its first")
    if store.get(result.id) is None:
        raise AssertionError("answered as recorded, and not in the store")
    said.append("a write cut once committed was looked up and answered as recorded")


def _running_cut(
    store: AuditStore, agent: Decision, direct: str, pooled: str, said: list[str]
) -> None:
    result = agent(message(RECORDS + 1))
    pids: list[int] = []
    raised: BaseException | None = None
    with a_slow_commit(direct, pids):
        with failpoints.install({"db.commit.sent": cut(pooled, completed=False, pids=pids)}):
            try:
                store.record(result, message(RECORDS + 1))
            except StoreBusy as error:
                raised = error
        if not isinstance(raised, StoreBusy):
            raise AssertionError("a write cut while it ran was not answered busy")
        if store.get(result.id) is not None:
            raise AssertionError("answered busy, and the decision is in the store")
    store.record(result, message(RECORDS + 1))
    if store.get(result.id) is None:
        raise AssertionError("the next try did not record it")
    said.append(
        "a write cut while its COMMIT ran had its backend ended, was answered busy with nothing "
        "kept, and the next try recorded it"
    )


def trial(direct_url: str, pooler_url: str) -> tuple[list[str], list[str]]:
    """Every step, in a database of the trial's own: what held, and what failed. Raises only
    when that database cannot be made (`psycopg.Error`)."""
    held: list[str] = []
    failed: list[str] = []
    agent = Decision(bundled())
    with trial_database(direct_url) as name:
        direct, pooled = with_database(direct_url, name), with_database(pooler_url, name)
        try:
            AuditStore(direct, migrate=True).close()  # the schema, made on the server itself
            store = AuditStore(pooled)
        except Exception as error:
            failed.append(f"the store, opened through the pooler: {said(error)}")
            return held, failed
        steps: Sequence[tuple[str, Callable[[], None]]] = (
            ("records", lambda: _records(store, agent, held)),
            (
                "a cut write the server committed",
                lambda: _committed_cut(store, agent, pooled, held),
            ),
            (
                "a cut write the server was still running",
                lambda: _running_cut(store, agent, direct, pooled, held),
            ),
        )
        with store:
            for step, run in steps:
                try:
                    run()
                except Exception as error:  # each step is said, and the next still runs
                    failed.append(f"{step}: {said(error)}")
            verified = store.verify()
            if verified.get("ok") is True:
                held.append("the chain verifies")
            else:
                failed.append(f"the chain does not verify: {verified}")
    return held, failed


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--database-url", required=True, help="the server itself (direct)")
    parser.add_argument("--pooler-url", required=True, help="the same server through its pooler")
    args = parser.parse_args(argv)
    for name in [name for name in os.environ if name.startswith("MENDARI_")]:
        del os.environ[name]  # the engine's defaults, not this shell's settings
    try:
        held, failed = trial(args.database_url, args.pooler_url)
    except psycopg.Error as error:
        print(f"could not start: {said(error)}", file=sys.stderr)
        return 2
    for line in held:
        print(f"ok: {line}")
    for line in failed:
        print(f"FAIL: {line}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
