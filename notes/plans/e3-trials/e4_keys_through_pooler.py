# SPDX-License-Identifier: Apache-2.0
"""E4's pooler trial (ADR-0037, "What only someone outside the code can do"; the plan,
`notes/plans/e4-retry-contract.md`, "Waits on someone outside the code"): an idempotency key's
reservation, its fresh read and the fenced commit, through a pooler in transaction mode, by
Mendari's own store code (`core/idempotency.py`, `AuditStore`, `Decision`).

    uv run python notes/plans/e3-trials/e4_keys_through_pooler.py              # the containers
    uv run python notes/plans/e3-trials/e4_keys_through_pooler.py --hosted \\
        --direct-url postgresql://... --pooler-url postgresql://...

The second form is **the owner's**, on a Neon preview branch (never production), before E4's
phase 2 merges: the direct address makes and drops a database of the trial's own for each route
(`e3trials_e4k_<hex>`), makes its schema the project's way (an open told to migrate,
`AuditStore(..., migrate=True)`, made on the server itself, then `migrate_database(...,
check=True)` finding nothing due) and raises the writer rule in case 4; everything else runs on
the route, `straight` (the direct address) and `pooler` (the pooled one, `-pooler` in its host),
each URL's own query kept (TLS). Locally the routes are `mendari-pg-test` and PgBouncer
(`mendari-pgbouncer-test`). This shell's `MENDARI_*` settings are left out: the engine's
defaults. Nothing here was run against a hosted database by the trial's author.

Asks, on each route:

1. **The reservation's round trips** (`IdempotencyKeys.reserve`, on the counters' pool): 20 new
   keys, each reserved (ours, generation 0) and its time against a lone `SELECT 1`'s on the same
   route (`in_lone_trips`, reported, not judged: the delay proxy counts 3 round trips for a new
   key on the containers: W (d)'s two, `BEGIN` with the database's time, then the insert with
   its `COMMIT`, and one more, as a hold's one session costs 3 in
   `tests/baselines/round_trips.json`; a found key costs 7, its fresh read a session more);
   each reserved again, found (not ours, the same claim). Then 6 callers at once on one key: exactly one holds it, all see one claim.
2. **The fresh read after an empty reservation** (ADR-0037, section 2, point 4): another
   session, through the same route, inserts the key's row and holds it uncommitted; the
   reservation is started and seen waiting on it (`pg_stat_activity`, `wait_event_type =
   'Lock'`); then the holder commits. The insert, which waited, returns no row, and its own
   snapshot cannot see the holder's: the store must read again in a new statement and return
   the holder's row (its claim, not ours), never "no row" and never a pooled connection's
   older snapshot. With the holder rolled back instead, the reservation is ours. Three times
   each.
3. **The fenced commit** (section 2, point 5): two instances (two `AuditStore`s on the route).
   The first reserves a key whose lease has already passed (a claimant paused past its
   lease); the second takes it over (`take_over`, generation 1). The first's decision under its
   old claim is `ClaimFenced`: no decision, no chained event, nothing of the decision readable.
   The second's, under the claim that holds, commits under the row's id, sets the row
   `committed`, and the chain verifies.
4. **The writer fence** (ADR-0028): the chain table's rule raised to the next mark on the
   server itself, as a newer release's migration does under a running engine; the store's next
   chained write through the route is `WriterFenced` and leaves nothing, and the store still
   reads (the chain verifies). Last, since it fences the database.

One JSON line a case (`common.say`); exit 0 when every case held, 1 otherwise.
"""

from __future__ import annotations

import argparse
import os
import statistics
import threading
import time
import uuid
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import psycopg
from common import DIRECT, POOLED, database, say, with_database
from tests.support.released import raise_rule

from mendari.core.audit import ENGINE_SCHEMA, AuditStore
from mendari.core.decision import Decision
from mendari.core.idempotency import (
    KEY_COLUMNS,
    Claim,
    ClaimFenced,
    IdempotencyKeys,
    KeyRow,
    KeyScope,
    claiming,
    key_hash,
)
from mendari.core.migration import migrate_database
from mendari.errors import WriterFenced
from mendari.sandbox.demo import bundled

T = "E4"
SCOPE = KeyScope("default", "trial:e4")
FINGERPRINT = "f" * 64
ROUTE = "POST /api/trial"
HOLDER_CLAIM = "holder-of-the-key"
WAIT_SEEN_S = 3.0  # under the counters' lock bound (5 s): the holder ends before it


def hosted_database(url: str, name: str) -> str:
    """`url` with the database `name`, its parameters (TLS among them) kept."""
    parts = urlsplit(url)
    return urlunsplit(parts._replace(path=f"/{name}"))


def hashed(name: str) -> str:
    return key_hash(b"", SCOPE.org, SCOPE.principal, name)


def reserve(keys: IdempotencyKeys, name: str, *, lease_s: float = 60.0) -> tuple[KeyRow, bool]:
    return keys.reserve(
        SCOPE,
        hashed(name),
        fingerprint=FINGERPRINT,
        route=ROUTE,
        result_kind="decision",
        ids=(str(uuid.uuid4()),),
        lease_s=lease_s,
    )


def claim_of(keys: IdempotencyKeys, row: KeyRow) -> Claim:
    return Claim(
        keys=keys,
        scope=SCOPE,
        key_hash=row.key_hash,
        fingerprint=row.fingerprint,
        route=row.route,
        result_kind=row.result_kind,
        generation=row.generation,
        ids=row.ids,
    )


def count(url: str, table: str) -> int:
    with psycopg.connect(url, autocommit=True) as c:
        return int(c.execute(f"SELECT count(*) FROM {table}").fetchone()[0])


def said(error: BaseException) -> str:
    return f"{type(error).__name__}: {' '.join(str(error).split())[:200]}"


def message(text: str) -> dict[str, Any]:
    return {"message": {"body": f"Synthetic: please refill my inhaler ({text})."}}


# ---- 1: the reservation's round trips, and a race ----


def reservations(route: str, url: str, store: AuditStore) -> bool:
    keys = store.idempotency
    with psycopg.connect(url, autocommit=True) as c:
        for _ in range(3):
            c.execute("SELECT 1")
        lone = []
        for _ in range(20):
            t0 = time.perf_counter()
            c.execute("SELECT 1")
            lone.append((time.perf_counter() - t0) * 1000)
    reserve(keys, "warm")
    took, firsts, agains = [], True, True
    for n in range(20):
        t0 = time.perf_counter()
        row, ours = reserve(keys, f"timed-{n}")
        took.append((time.perf_counter() - t0) * 1000)
        firsts &= ours and row.generation == 0 and row.state == "reserved"
        again, ours_again = reserve(keys, f"timed-{n}")
        agains &= not ours_again and again.claim == row.claim and again.ids == row.ids
    rtt, p50 = statistics.median(lone), statistics.median(took)
    ok = firsts and agains
    say(
        T,
        f"{route}: 1. 20 keys reserved, each then found",
        ok,
        reserved_ours=firsts,
        found_again_same_claim=agains,
        reserve_p50_ms=round(p50, 3),
        select1_p50_ms=round(rtt, 3),
        in_lone_trips=round(p50 / rtt, 2) if rtt else None,
    )
    found: list[tuple[KeyRow, bool]] = []
    errors: list[str] = []
    gate = threading.Barrier(6)

    def race() -> None:
        gate.wait()
        try:
            found.append(reserve(keys, "raced"))
        except Exception as error:
            errors.append(said(error))

    threads = [threading.Thread(target=race) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    holders = sum(ours for _, ours in found)
    claims = {row.claim for row, _ in found}
    good = not errors and len(found) == 6 and holders == 1 and len(claims) == 1
    say(
        T,
        f"{route}: 1. 6 callers at once on one key",
        good,
        answered=len(found),
        holders=holders,
        claims=len(claims),
        errors=errors,
    )
    return ok and good


# ---- 2: the fresh read after an empty reservation ----

HOLD_INSERT = (
    f"INSERT INTO idempotency_keys ({', '.join(KEY_COLUMNS)}) "
    "SELECT %s, %s, %s, %s, %s, 'reserved', 0, %s, n + 60000, %s, 1, 'decision', NULL, n, "
    "n + 86400000 FROM (SELECT (extract(epoch FROM clock_timestamp()) * 1000)::bigint AS n) t"
)


def waiting(admin_url: str, but: int) -> bool:
    """Whether a session of the trial's database other than `but` waits on a lock, within
    `WAIT_SEEN_S`."""
    until = time.monotonic() + WAIT_SEEN_S
    with psycopg.connect(admin_url, autocommit=True) as c:
        while time.monotonic() < until:
            n = c.execute(
                "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                "AND wait_event_type = 'Lock' AND pid <> %s AND pid <> pg_backend_pid()",
                (but,),
            ).fetchone()[0]
            if n:
                return True
            time.sleep(0.01)
    return False


def interleaved(
    route: str, url: str, admin_url: str, store: AuditStore, outcome: str, n: int
) -> bool:
    keys = store.idempotency
    name = f"interleaved-{outcome}-{n}"
    holder = psycopg.connect(url, autocommit=True)
    holder.execute("BEGIN")
    holder.execute(
        HOLD_INSERT,
        (SCOPE.org, SCOPE.principal, hashed(name), FINGERPRINT, ROUTE, HOLDER_CLAIM, "held-id"),
    )
    holder_pid = holder.execute("SELECT pg_backend_pid()").fetchone()[0]
    reads: list[int] = []
    real_read: Callable[..., Any] = keys._read

    def counted(*args: Any) -> Any:
        reads.append(1)
        return real_read(*args)

    keys._read = counted  # type: ignore[method-assign]  # the fresh reads, counted
    got: dict[str, Any] = {}

    def reserving() -> None:
        try:
            got["row"], got["ours"] = reserve(keys, name)
        except Exception as error:
            got["error"] = said(error)

    thread = threading.Thread(target=reserving)
    t0 = time.perf_counter()
    try:
        thread.start()
        seen = waiting(admin_url, holder_pid)
        holder.execute(outcome.upper())
    finally:
        holder.close()
        thread.join(timeout=30)
        keys._read = real_read  # type: ignore[method-assign]
    took = round((time.perf_counter() - t0) * 1000, 1)
    row: KeyRow | None = got.get("row")
    if outcome == "commit":
        good = (
            seen
            and row is not None
            and got.get("ours") is False
            and row.claim == HOLDER_CLAIM
            and row.ids == ("held-id",)
            and len(reads) >= 1
        )
    else:
        good = seen and row is not None and got.get("ours") is True and row.claim != HOLDER_CLAIM
    say(
        T,
        f"{route}: 2. reservation waited on an uncommitted insert of its key, holder "
        f"{outcome}s ({n + 1}/3)",
        good,
        waiting_seen=seen,
        ours=got.get("ours"),
        holder_s_row=None if row is None else row.claim == HOLDER_CLAIM,
        fresh_reads=len(reads),
        took_ms=took,
        error=got.get("error"),
    )
    return good


# ---- 3: the fenced commit ----


def fenced(route: str, url: str, agent: Decision) -> bool:
    first, second = AuditStore(url), AuditStore(url)
    try:
        a, b = Decision(agent.agent, store=first), Decision(agent.agent, store=second)
        row, ours = reserve(first.idempotency, "fenced", lease_s=-1.0)  # its lease past at once
        stale = claim_of(first.idempotency, row)
        taken = second.idempotency.take_over(SCOPE, row.key_hash, lease_s=60.0)
        before = (count(url, "decisions"), count(url, "audit_events"))
        raised = None
        with claiming(stale):
            try:
                a(message("fenced"))
            except ClaimFenced as error:
                raised = type(error).__name__
            except Exception as error:
                raised = said(error)
        after = (count(url, "decisions"), count(url, "audit_events"))
        stale_ok = (
            ours
            and taken is not None
            and taken.generation == 1
            and raised == "ClaimFenced"
            and stale.fenced
            and not stale.committed
            and before == after
            and first.get(row.ids[0]) is None
        )
        say(
            T,
            f"{route}: 3. a claimant taken over decides under its old claim",
            stale_ok,
            raised=raised,
            taken_generation=None if taken is None else taken.generation,
            decisions_and_events_before=before,
            after=after,
            readable=first.get(row.ids[0]) is not None,
        )
        current = second.idempotency.look_up(SCOPE, row.key_hash)
        holding = claim_of(second.idempotency, current) if current is not None else None
        answer_id, error = None, None
        if holding is not None:
            with claiming(holding):
                try:
                    answer_id = b(message("fenced")).id
                except Exception as caught:
                    error = said(caught)
        done = second.idempotency.look_up(SCOPE, row.key_hash)
        verified = second.verify()
        holder_ok = (
            holding is not None
            and holding.committed
            and answer_id == row.ids[0]
            and done is not None
            and done.state == "committed"
            and second.get(row.ids[0]) is not None
            and verified.get("ok") is True
        )
        say(
            T,
            f"{route}: 3. the claimant that holds decides",
            holder_ok,
            under_the_row_s_id=answer_id == row.ids[0],
            row_state=None if done is None else done.state,
            chain_ok=verified.get("ok"),
            error=error,
        )
        return stale_ok and holder_ok
    finally:
        first.close()
        second.close()


# ---- 4: the writer fence ----


def writer_fence(route: str, url: str, admin_url: str) -> bool:
    store = AuditStore(url)
    try:
        held = store.hold_automation(
            org="default", agent_id=None, agent_digest=None, reason="trial", set_by="u:trial"
        )
        raise_rule(admin_url, "engine", ENGINE_SCHEMA.version + 1)
        before = count(url, "audit_events")
        raised = None
        try:
            store.hold_automation(
                org="default", agent_id=None, agent_digest=None, reason="trial", set_by="u:trial"
            )
        except WriterFenced as error:
            raised = type(error).__name__
        except Exception as error:
            raised = said(error)
        after = count(url, "audit_events")
        verified = store.verify()
        good = (
            bool(held)
            and raised == "WriterFenced"
            and before == after
            and isinstance(store.writes_refused, WriterFenced)
            and verified.get("ok") is True
        )
        say(
            T,
            f"{route}: 4. the rule raised under a running store, its next chained write",
            good,
            raised=raised,
            events_before=before,
            after=after,
            chain_ok=verified.get("ok"),
        )
        return good
    finally:
        store.close()


def run(route: str, url_of: Callable[[str], str], admin_of: Callable[[str], str]) -> bool:
    ok = True
    agent = Decision(bundled())
    with database("e4k") as name:
        url, admin = url_of(name), admin_of(name)
        AuditStore(admin, migrate=True).close()  # the schema, made on the server itself
        states = migrate_database(admin, check=True)
        current = all(state.found == state.current for state in states if state.found)
        say(
            T,
            f"{route}: 0. the schema made, nothing due",
            current,
            stores=[state.said(check=True) for state in states],
        )
        ok &= current
        store = AuditStore(url)
        try:
            steps: list[tuple[str, Callable[[], bool]]] = [
                ("1", lambda: reservations(route, url, store)),
                *[
                    (
                        f"2 {outcome}",
                        lambda o=outcome, n=n: interleaved(route, url, admin, store, o, n),
                    )
                    for outcome in ("commit", "rollback")
                    for n in range(3)
                ],
            ]
            for step, case in steps:
                try:
                    ok &= case()
                except Exception as error:
                    ok = False
                    say(T, f"{route}: {step}", False, raised=said(error))
        finally:
            store.close()
        for step, case in (
            ("3", lambda: fenced(route, url, agent)),
            ("4", lambda: writer_fence(route, url, admin)),
        ):
            try:
                ok &= case()
            except Exception as error:
                ok = False
                say(T, f"{route}: {step}", False, raised=said(error))
    return ok


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--hosted", action="store_true")
    parser.add_argument("--direct-url", default=DIRECT)
    parser.add_argument("--pooler-url", default=POOLED)
    args = parser.parse_args(argv)
    for setting in [setting for setting in os.environ if setting.startswith("MENDARI_")]:
        del os.environ[setting]  # the engine's defaults, not this shell's settings
    if args.hosted:
        import common

        common.DIRECT = args.direct_url  # `database()` makes and drops it there

        def place(url: str) -> Callable[[str], str]:
            return lambda name: hosted_database(url, name)

        routes = {"straight": args.direct_url, "pooler": args.pooler_url}
    else:

        def place(url: str) -> Callable[[str], str]:
            return lambda name: with_database(url, name)

        routes = {"straight": args.direct_url, "pgbouncer": args.pooler_url}
    ok = all([run(route, place(url), place(args.direct_url)) for route, url in routes.items()])
    say(T, "all", ok)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
