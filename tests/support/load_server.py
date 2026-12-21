# SPDX-License-Identifier: Apache-2.0
"""The processes of the load job (`tests/support/load_job.py`) that run a tree's own Mendari: a
server, as `mendari serve` runs it, counted from inside, and the job's setup and checks of its
database. A tree is a checkout's root: its `src` is put first on the path, and its
`tests/support/round_trips.py` (the counter of sessions) beside it, before anything of either is
imported, so that the job can run this tree's code or an older commit's (a worktree's) with the
same driver.

    python -P tests/support/load_server.py TREE serve PORT DATABASE CONTROL_PORT AUTHKEY LOG
    python -P tests/support/load_server.py TREE setup DATABASE SPEC_JSON
    python -P tests/support/load_server.py TREE check DATABASE

**Counted from inside** (`serve`): each session of the server's database, as the counter sees
it (an exclusive session's hold of the chain's lock: when it was granted and released, on
`time.perf_counter()`, which every process of a machine reads alike), and **every connection the
process opens to the database**, counted as psycopg makes and closes them, never sampled: how
many were open at most at once, in all and by the pool that made each (the store's open and a
one-off read make theirs outside any pool), and each pool's own figures (`psycopg_pool`'s
`get_stats()`), and **every stall** of its garbage collector and its event loop
(`load_stalls.py`). The driver asks for them over a local connection (`multiprocessing`'s, with a
key of its own), and each answer is what happened since the last.

Synthetic data only."""

from __future__ import annotations

import json
import os
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

# What a shell may have left in this process's environment that would change the server: the
# job gives each setting itself.
SETTINGS_CLEARED = ("MENDARI_", "DATABASE_", "POSTGRES_", "VERCEL", "AI_GATEWAY", "LLM_", "AGENT_")


def _tree(root: str) -> None:
    sys.path.insert(0, root)
    sys.path.insert(0, str(Path(root) / "src"))


# -- every connection, counted as it is made and closed ----------------------------------------


class Tally:
    """The connections this process holds open to the database, by what opened each (a pool's
    name, or `direct`), and the most it held at once, in all and by opener."""

    def __init__(self) -> None:
        self.guard = threading.Lock()
        self.open: dict[int, str] = {}
        self.now: dict[str, int] = {}
        self.most: dict[str, int] = {}
        self.most_total = 0
        self.made: dict[str, int] = {}
        self.pools: list[Any] = []
        self.opener = threading.local()

    def made_one(self, connection: Any) -> None:
        name = getattr(self.opener, "name", None) or "direct"
        with self.guard:
            self.open[id(connection)] = name
            self.now[name] = self.now.get(name, 0) + 1
            self.made[name] = self.made.get(name, 0) + 1
            self.most[name] = max(self.most.get(name, 0), self.now[name])
            self.most_total = max(self.most_total, len(self.open))

    def closed_one(self, connection: Any) -> None:
        with self.guard:
            name = self.open.pop(id(connection), None)
            if name is not None:
                self.now[name] -= 1

    def take(self) -> dict[str, Any]:
        """What was held at most since the last `take`, and what is held now; the most is then
        counted again from what is held now."""
        with self.guard:
            taken: dict[str, Any] = {
                "most_total": self.most_total,
                "most": dict(self.most),
                "now_total": len(self.open),
                "now": dict(self.now),
                "made": dict(self.made),
            }
            self.most_total = len(self.open)
            self.most = dict(self.now)
            self.made = {}
        pools: dict[str, Any] = {}
        taken["pools"] = pools
        for pool in list(self.pools):
            try:
                stats = pool.get_stats()
            except Exception as error:  # a pool closed meanwhile says so
                stats = {"error": type(error).__name__}
            pools[pool.name] = {
                key: stats.get(key) for key in ("pool_min", "pool_max", "pool_size", "error")
            }
        return taken


def install_tally(patch: Callable[[Any, str, Any], None] = setattr) -> Tally:
    """Count every connection psycopg makes in this process (`psycopg.connect` and a pool's),
    and every pool made, by wrapping them before Mendari makes either. `patch` sets each
    wrapper (a test's `monkeypatch.setattr`, which undoes them after)."""
    import psycopg
    import psycopg_pool

    tally = Tally()
    connect = psycopg.Connection.connect.__func__  # type: ignore[attr-defined]
    close = psycopg.Connection.close

    def counted_connect(cls: Any, *args: Any, **kwargs: Any) -> Any:
        connection = connect(cls, *args, **kwargs)
        tally.made_one(connection)
        return connection

    def counted_close(self: Any) -> None:
        tally.closed_one(self)
        close(self)

    patch(psycopg.Connection, "connect", classmethod(counted_connect))
    patch(psycopg.Connection, "close", counted_close)
    patch(psycopg, "connect", psycopg.Connection.connect)

    class Counted(psycopg_pool.ConnectionPool):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            tally.pools.append(self)

        def _connect(self, timeout: float | None = None) -> Any:
            tally.opener.name = self.name
            try:
                return super()._connect(timeout)
            finally:
                tally.opener.name = None

    patch(psycopg_pool, "ConnectionPool", Counted)
    return tally


# -- a server ----------------------------------------------------------------------------------


def time_openings(counter: Any) -> bool:
    """Have `counter` time a pipelined opening (a session's reads, sent with the statement that
    waits for the chain's lock), whichever its mode: without it such a session's hold begins at
    the round trip before, the pool's check of the connection, and the whole wait for the lock is
    in it. False for an older `--tree`'s counter, which has no such timing."""
    if not hasattr(counter, "time_pipelines"):
        return False
    counter.time_pipelines = True
    return True


class Sessions:
    """The chain's lock as this server's sessions held it: each exclusive session's grant and
    release, and how long each waited for a connection of its pool, since the last `take`.

    A pipelined opening takes the lock and then reads under it, and is answered after both: its
    hold begins that read's time before the answer, as the server stamped it (`granted`, `read`),
    where the counter times that round trip (`time_openings`)."""

    def __init__(self, counter: Any) -> None:
        self.counter = counter
        self.guard = threading.Lock()
        self.held: list[tuple[float, float, str]] = []
        self.queued: list[float] = []
        counter.listen(self.session)

    def session(self, session: Any) -> None:
        with self.guard:
            self.queued.append(session.queued_s)
            if session.exclusive and session.entered and session.released:
                read_s = 0.0
                if getattr(self.counter, "time_pipelines", False) and "read" in session.stamps:
                    read_s = max(0.0, session.stamps["read"] - session.stamps["granted"])
                self.held.append((session.lock_answered - read_s, session.released, session.site))

    def take(self) -> dict[str, Any]:
        with self.guard:
            taken = {"held": self.held, "queued": self.queued}
            self.held, self.queued = [], []
        return taken


def _observe(path: str) -> dict[str, int | None]:
    """Use this driver's fixture, even with --tree. Never add tests/support to
    sys.path, where its platform.py would shadow the standard library."""
    import runpy

    hook = Path(__file__).with_name("load_observer.py")
    runpy.run_path(str(hook), run_name="load_observer")["install"](path)
    limits = _limits()
    if limits is None:
        raise RuntimeError("the observed trial needs a tree with an organization's share")
    return limits


def _limits() -> dict[str, int | None] | None:
    """The work this server runs at once, as its own settings read its environment: its threads,
    its slots and one organization's share. None from an older `--tree` that has no share."""
    from mendari import settings

    if not hasattr(settings, "max_decisions_per_org"):
        return None
    threads = settings.threads()
    total = settings.max_decisions(threads)
    return {
        "threads": threads,
        "total": total,
        "per_org": settings.max_decisions_per_org(total, threads),
    }


class Turns:
    """The turns this server has (`MENDARI_DECISIONS_AT_WORK`, `MENDARI_TURNS`), and the waits
    for one it counted since it started: by where each waited, and those that ran out. Its own
    numbers, not the metrics a deployment listens for. An older `--tree` has none."""

    def __init__(self, patch: Callable[[Any, str, Any], None] = setattr) -> None:
        from mendari import settings

        self.guard = threading.Lock()
        self.waited: dict[str, int] = {}
        self.forced = 0
        self.each = self.alone = 0
        threads = settings.threads()
        if hasattr(settings, "turns"):
            self.each = settings.turns(settings.max_decisions(threads), threads)
        if hasattr(settings, "decisions_at_work"):
            self.alone = settings.decisions_at_work(settings.max_decisions(threads), threads)
        if not (self.each or self.alone):
            return  # nothing is wrapped in a server without turns
        from mendari.core import turns

        told = turns.turn_waited

        def counted(at: str, seconds: float, *, forced: bool) -> None:
            with self.guard:
                self.waited[at] = self.waited.get(at, 0) + 1
                self.forced += forced
            told(at, seconds, forced=forced)

        patch(turns, "turn_waited", counted)

    def found(self) -> dict[str, Any]:
        with self.guard:
            found = {"each": self.each, "waited": dict(self.waited), "forced": self.forced}
            return {**found, "alone": self.alone} if self.alone else found


def _watch() -> Any:
    """This process's stalls, its collector's and its event loop's (`load_stalls.py`, this
    driver's even with --tree, loaded as `_observe` loads its own)."""
    import runpy

    stalls = runpy.run_path(str(Path(__file__).with_name("load_stalls.py")), run_name="load_stalls")
    watch = stalls["Watch"]()
    stalls["install"](watch)
    return watch


def serve(
    port: str,
    database: str,
    control_port: str,
    authkey: str,
    log: str,
    observe: str = "",
    *,
    lightweight: bool = False,
) -> None:
    """One server, as `mendari serve` runs it, counted from inside; it answers the driver's
    `take` with what it counted since the last."""
    from multiprocessing.connection import Client

    out = os.open(log, os.O_WRONLY | os.O_CREAT | os.O_APPEND)
    os.dup2(out, 1)
    os.dup2(out, 2)
    tally = install_tally()
    from tests.support import round_trips

    # Older --tree counters expose only the original no-argument install.
    counter = round_trips.install(lightweight=True) if lightweight else round_trips.install()
    cursor_analysis = not getattr(counter, "lightweight", False)
    lock_waits_apart = time_openings(counter)
    sessions = Sessions(counter)
    trial = {"limits": _observe(observe) if observe else _limits()}
    turns = Turns()
    watch = None if observe else _watch()  # a trial times its own requests
    control = Client(("127.0.0.1", int(control_port)), authkey=bytes.fromhex(authkey))

    def answer() -> None:
        while True:
            try:
                control.recv()
            except (EOFError, OSError):
                return
            stalls = {} if watch is None else {"stalls": watch.take()}
            control.send(
                {
                    "sessions": sessions.take(),
                    "connections": tally.take(),
                    "cursor_analysis": cursor_analysis,
                    "lock_waits_apart": lock_waits_apart,
                    "turns": turns.found(),
                    **trial,
                    **stalls,
                }
            )

    threading.Thread(target=answer, daemon=True).start()
    from mendari import cli

    raise SystemExit(cli.main(["serve", "--db", database, "--port", port]))


# -- the job's setup and its checks -------------------------------------------------------------


def setup(database: str, spec: str) -> None:
    """For each organization `spec` names, a service key; and for the probes, a reviewer's and a
    governance lead's sessions in the organization `spec["people"]` names (as `/auth/callback`
    makes one: `tests/conftest.py`, `signed_in`). Printed as JSON."""
    import base64
    import secrets
    import time

    from mendari.core.audit import AuditStore
    from mendari.core.phi import PhiPolicy
    from mendari.server import sessions

    wanted = json.loads(spec)
    policy = PhiPolicy(
        mode="encrypt",
        key=base64.b64decode(os.environ["MENDARI_PHI_KEY"]),
        hash_key=base64.b64decode(os.environ["MENDARI_INPUT_HASH_KEY"]),
    )
    made: dict[str, Any] = {"keys": {}, "people": {}}
    with AuditStore(database, phi=policy) as store:
        for org in wanted["orgs"]:
            made["keys"][org] = store.create_api_key(
                name=f"load-{org}", role="service", org=org, created_by="load_job"
            )["key"]
        issuer = os.environ.get("MENDARI_OIDC_ISSUER", "").strip().rstrip("/")
        org = wanted["people"]
        for role in ("reviewer", "governance"):
            sid = secrets.token_urlsafe(32)
            email = f"{role}@{org}.example.org"
            row = {
                "iss": issuer,
                "sub": f"{org}-{role}",
                "name": f"{org} {role}",
                "actor": email,
                "claims": {"roles": [role], "email": email, "email_verified": True},
                "org": org,
            }
            session, expires_at = sessions.begin(row, int(time.time()), sessions.Lifetime())
            store.smart_put(sid, "user", session, expires_at)
            made["people"][role] = f"{sessions.cookie_name(sessions.SESSION, '127.0.0.1')}={sid}"
    print(json.dumps(made), flush=True)


def check(database: str) -> None:
    """Whether the chain verifies, as the tree's own `verify` says. Printed as JSON."""
    import base64

    from mendari.core.audit import AuditStore
    from mendari.core.phi import PhiPolicy

    policy = PhiPolicy(
        mode="encrypt",
        key=base64.b64decode(os.environ["MENDARI_PHI_KEY"]),
        hash_key=base64.b64decode(os.environ["MENDARI_INPUT_HASH_KEY"]),
    )
    with AuditStore(database, phi=policy) as store:
        verified = store.verify()
    print(json.dumps({"ok": bool(verified.get("ok")), "verify": _plain(verified)}), flush=True)


def _plain(value: Any) -> Any:
    return json.loads(json.dumps(value, default=str))


def main(argv: list[str]) -> None:
    tree, command, *rest = argv
    _tree(tree)
    if command == "serve":
        serve(*rest)
    elif command == "serve-sessions":
        serve(*rest, lightweight=True)
    elif command == "setup":
        setup(*rest)
    elif command == "check":
        check(*rest)
    else:
        raise SystemExit(f"no command {command!r}")


if __name__ == "__main__":
    main(sys.argv[1:])
