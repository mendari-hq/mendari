# SPDX-License-Identifier: Apache-2.0
"""What a decision's remote calls used is counted once, whatever became of its record (D3,
notes/plans/e3-completion.md, section 2.7; ADR-0038): a decision whose record is tried again,
refused to the end, or whose write's round trip is cut, has its usage in the ledger once; and
an unrecorded decision's usage, written outside the lock with its `COMMIT` in one round trip
(`add_usage`), is counted once when that trip is cut, by the look-up of its transaction, never
sent again blindly. Each path on both databases; a cut, a round trip's, is Postgres's alone.

The ledger's row of the decision's day, organization, provider type and purpose is read after
each: its calls are the decision's own, once."""

from __future__ import annotations

import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import replace
from typing import Any

import psycopg
import pytest

from mendari import Agent, AuditStore, Decision
from mendari.core import failpoints, tenancy
from mendari.core.decision import DecisionResult
from mendari.errors import DecisionUnrecorded, StoreBusy
from mendari.providers.base import Metered
from tests.conftest import postgres_target
from tests.test_record_write import TEXT, cut, decisions_in, message

ORG = "org-a"
CALLS = Metered(calls=3, priced=3, input_tokens=21, output_tokens=9, cost_usd=0.0039)


@pytest.fixture(scope="module")
def made(triage_agent: Agent) -> DecisionResult:
    return Decision(triage_agent)(message(TEXT))


@pytest.fixture
def pg_url() -> Iterator[str]:
    with postgres_target() as url:
        yield url


def counted(store: AuditStore) -> list[int]:
    """The calls of each ledger row of `ORG`'s decisions (one row a day and provider type)."""
    return [
        int(row["calls"])
        for row in store.usage_ledger(ORG)
        if row["purpose"] == "decision" and row["provider_type"] == "agent"
    ]


def paid(made: DecisionResult, n: int) -> DecisionResult:
    """`made` as the `n`th decision of a test, its remote calls `CALLS`."""
    return replace(made, id=f"00000000-0000-4000-8000-{n:012d}", usage={"agent": CALLS})


def recorded(
    store: AuditStore, triage_agent: Agent, result: DecisionResult, until: float | None = None
) -> Any:
    """`Decision._record`, as a decision made for `ORG` records itself: tried again on a busy
    store until `until`, its usage kept on its own where it stays refused."""
    decision = Decision(triage_agent, store=store)
    with tenancy.acting_for(ORG):
        return decision._record(result, message(TEXT), store_input="full", until=until)


def once(action: failpoints.Action) -> failpoints.Action:
    """`action` the first time its point is reached, nothing after."""
    done: list[bool] = []

    def first(name: str, context: Mapping[str, Any]) -> None:
        if not done:
            done.append(True)
            action(name, context)

    return first


def test_a_record_tried_again_counts_its_usage_once(
    db_target: str, made: DecisionResult, triage_agent: Agent
) -> None:
    """Its first try's commit refused (a busy store): nothing of it kept, and the next try
    records the decision with its usage, once."""
    with AuditStore(db_target) as store:
        busy = once(failpoints.fail(StoreBusy("lock")))
        with failpoints.install({"db.commit.before": busy}):
            recorded(store, triage_agent, paid(made, 1), until=time.monotonic() + 10)
        assert counted(store) == [CALLS.calls]
        assert decisions_in(store)[0] == 1
        assert store.verify()["ok"] is True


def test_a_record_refused_to_the_end_counts_its_usage_once(
    db_target: str, made: DecisionResult, triage_agent: Agent, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every try refused until the decision's time ends: no decision kept, `DecisionUnrecorded`,
    and its usage written on its own (`add_usage`), once."""
    with AuditStore(db_target) as store:

        def refused(*args: Any, **kwargs: Any) -> None:
            raise StoreBusy("lock")

        monkeypatch.setattr(store, "record", refused)
        with pytest.raises(DecisionUnrecorded) as unrecorded:
            recorded(store, triage_agent, paid(made, 2), until=time.monotonic() + 0.5)
        assert unrecorded.value.calls_unkept == 0
        monkeypatch.undo()
        assert counted(store) == [CALLS.calls]
        assert decisions_in(store)[0] == 0


def test_a_record_cut_once_committed_counts_its_usage_once(
    pg_url: str, made: DecisionResult, triage_agent: Agent
) -> None:
    """Its write and `COMMIT` cut after the server committed them: the look-up finds it
    committed, the decision is answered as recorded, and its usage is in the ledger once."""
    with AuditStore(pg_url) as store:
        with failpoints.install({"db.commit.sent": once(cut(completed=True, url=pg_url))}):
            recorded(store, triage_agent, paid(made, 3))
        assert counted(store) == [CALLS.calls]
        assert decisions_in(store)[0] == 1


def test_a_record_cut_and_aborted_is_tried_again_and_counts_its_usage_once(
    pg_url: str, made: DecisionResult, triage_agent: Agent
) -> None:
    """Its round trip cut while its `COMMIT` still ran: the look-up ends the backend and reads
    it aborted (nothing kept), the next try records the decision, and its usage is counted
    once."""
    with AuditStore(pg_url) as store, slow_commit(pg_url, "decisions") as pids:
        action = once(cut(completed=False, url=pg_url, pids=pids))
        with failpoints.install({"db.commit.sent": action}):
            recorded(store, triage_agent, paid(made, 4), until=time.monotonic() + 10)
        assert counted(store) == [CALLS.calls]
        assert decisions_in(store)[0] == 1


def test_an_unrecorded_decisions_usage_cut_once_committed_is_counted_once(
    pg_url: str,
) -> None:
    """`add_usage`'s upsert and its `COMMIT` cut after the server committed them: the look-up,
    by the transaction's id its opening read, finds it committed, and it is not sent again."""
    with AuditStore(pg_url) as store:
        with (
            failpoints.install({"db.commit.sent": once(cut(completed=True, url=pg_url))}),
            tenancy.acting_for(ORG),
        ):
            store.add_usage("decision", {"agent": CALLS})
        assert counted(store) == [CALLS.calls]


def test_an_unrecorded_decisions_usage_cut_and_aborted_is_never_counted_twice(
    pg_url: str,
) -> None:
    """Cut while its `COMMIT` still ran: the look-up ends its backend and reads it aborted, so
    nothing of it was kept and it is `StoreBusy`, which its caller says as calls not counted
    (`Decision._unrecorded`). Sent again, it is counted once."""
    with AuditStore(pg_url) as store, slow_commit(pg_url, "usage_ledger") as pids:
        action = once(cut(completed=False, url=pg_url, pids=pids))
        with (
            failpoints.install({"db.commit.sent": action}),
            tenancy.acting_for(ORG),
            pytest.raises(StoreBusy),
        ):
            store.add_usage("decision", {"agent": CALLS})
        assert counted(store) == []
        with tenancy.acting_for(ORG):
            store.add_usage("decision", {"agent": CALLS})
        assert counted(store) == [CALLS.calls]


@contextmanager
def slow_commit(url: str, table: str) -> Iterator[list[int]]:
    """A `COMMIT` of a write of `table` takes 2 s (a deferred trigger that sleeps), so a cut
    sent at once finds its transaction in progress. Whatever backend is still in it at the end
    (the list given to the block, filled by `cut`) is ended."""
    pids: list[int] = []
    with psycopg.connect(url, autocommit=True) as connection:
        connection.execute(
            "CREATE FUNCTION slow_commit() RETURNS trigger LANGUAGE plpgsql AS "
            "$$ BEGIN PERFORM pg_sleep(2); RETURN NULL; END $$"
        )
        connection.execute(
            f"CREATE CONSTRAINT TRIGGER slow_commit AFTER INSERT OR UPDATE ON {table} "
            "DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION slow_commit()"
        )
    try:
        yield pids
    finally:
        with psycopg.connect(url, autocommit=True) as connection:
            for pid in pids:
                connection.execute("SELECT pg_terminate_backend(%s, 5000)", (pid,))
            connection.execute(f"DROP TRIGGER slow_commit ON {table}")
            connection.execute("DROP FUNCTION slow_commit()")
