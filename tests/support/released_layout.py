# SPDX-License-Identifier: Apache-2.0
"""Rehearse two changes of a database with the signed, published image (`rehearse`: the two queue
indexes of its own mark's revision 1, and back; `cross`: the candidate's raise of the mark, after
which the release is refused, fenced, and served again only by a restore).

A fresh Postgres owns a loopback-only network namespace. Each probe starts in a new
copy of the released image in that namespace. No host mount or host port is needed.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from itertools import pairwise
from pathlib import Path
from typing import Any


def _probe(database: str, stage: str) -> None:
    """Inside the released image. Use only its installed package, including its demo agent."""
    import psycopg
    from psycopg import sql

    from mendari import AuditStore, Decision, __version__
    from mendari.core.migration import migrate_database
    from mendari.hub.registry import RegistryStore

    target = f"postgresql://postgres:mendari-test@127.0.0.1:5432/{database}"
    if stage:
        with AuditStore(target) as engine, RegistryStore(target) as registry:
            decision = Decision.from_hub("mendari/portal-message-agent", store=engine)
            decision.decide({"message": {"body": "Synthetic refill request"}}, shadow=True)
            registry.create_namespace(f"synthetic-{stage}", "community", "Synthetic publisher")

    states = migrate_database(target, check=True)
    with (
        AuditStore(target, read_only=True) as engine,
        RegistryStore(target, read_only=True) as registry,
    ):
        assert engine.verify(notes=True)["ok"] and registry.verify()["ok"]
    rows = {}
    chains = {}
    with psycopg.connect(target) as db:
        db.execute("SET TRANSACTION READ ONLY")
        for (name,) in db.execute(
            "SELECT tablename FROM pg_tables WHERE schemaname = current_schema()"
        ):
            # The rows a change of layout or of mark writes are checked separately, through migrate.
            source = sql.SQL("SELECT to_jsonb(t)::text FROM {} AS t").format(sql.Identifier(name))
            if name == "settings":
                source += sql.SQL(" WHERE name NOT IN ('layout', 'schema')")
            rows[name] = sorted(row[0] for row in db.execute(source))
        for table in ("audit_events", "hub_events"):
            query = sql.SQL("SELECT hash FROM {} ORDER BY seq").format(sql.Identifier(table))
            chains[table] = [row[0] for row in db.execute(query)]
    print(
        json.dumps(
            {
                "version": __version__,
                "layouts": [[s.found, s.layout, s.due] for s in states],
                "contents": hashlib.sha256(json.dumps(rows, sort_keys=True).encode()).hexdigest(),
                "chains": chains,
            }
        )
    )


def _running(database: str) -> None:
    """Inside the released image: a writer open on both stores before the migration, which tries
    to write once told to go on. The database refuses what it chains on the engine's store, and
    takes the registry's, whose mark did not move."""
    from mendari import AuditStore, Decision
    from mendari.errors import MendariError
    from mendari.hub.registry import RegistryStore

    target = f"postgresql://postgres:mendari-test@127.0.0.1:5432/{database}"
    with AuditStore(target) as engine, RegistryStore(target) as registry:
        decision = Decision.from_hub("mendari/portal-message-agent", store=engine)
        print("open", flush=True)
        sys.stdin.readline()
        try:
            decision.decide({"message": {"body": "Synthetic refill request"}}, shadow=True)
            fenced = "recorded"
        except MendariError as error:
            fenced = type(error).__name__
        registry.create_namespace("synthetic-shared", "community", "Synthetic publisher")
        print(json.dumps({"engine": fenced, "registry": "recorded"}), flush=True)


def _docker(*args: str, data: bytes = b"") -> bytes:
    return subprocess.run(
        ["docker", *args], input=data, stdout=subprocess.PIPE, check=True, timeout=120
    ).stdout


# An image's process beside the database: its network namespace and nothing else, no mount.
ALONE = (
    *("--read-only", "--tmpfs", "/tmp:rw,nosuid,size=64m", "-e", "HOME=/tmp"),
    *("--memory", "512m"),
)
DATABASE = "postgresql://postgres:mendari-test@127.0.0.1:5432/mendari_test"


@contextmanager
def _server(postgres: str) -> Iterator[str]:
    server = (
        _docker(
            *("run", "--rm", "-d", "--network", "none", "--memory", "512m"),
            *("--name", f"mendari-signed-{os.getpid()}"),
            *("-e", "POSTGRES_PASSWORD=mendari-test", "-e", "POSTGRES_DB=mendari_test", postgres),
        )
        .decode()
        .strip()
    )
    try:
        ready = "until pg_isready -q -h 127.0.0.1 -U postgres; do sleep 1; done"
        _docker("exec", "-i", server, "sh", "-ec", ready)
        yield server
    finally:
        _docker("stop", "--timeout", "15", server)


def _execute(server: str, *statements: str) -> None:
    _docker(
        *("exec", "-i", server, "psql", "-Xq", "-v", "ON_ERROR_STOP=1"),
        *("-U", "postgres", "-d", "mendari_test"),
        data=(";\n".join(statements) + ";\n").encode(),
    )


def _probed(server: str, image: str, stage: str, database: str) -> dict[str, Any]:
    raw = _docker(
        *("run", "--rm", "-i", "--network", f"container:{server}", *ALONE),
        *("--entrypoint", "python", image, "-I", "-B", "-", database, stage),
        data=Path(__file__).read_bytes(),
    )
    seen: dict[str, Any] = json.loads(raw)
    assert all(seen["chains"].values())
    return seen


def _dump(server: str) -> bytes:
    backup = _docker("exec", "-i", server, "pg_dump", "-U", "postgres", "-Fc", "mendari_test")
    assert backup.startswith(b"PGDMP")
    return backup


def _restored(server: str, backup: bytes, name: str) -> None:
    """Only ever into a new, empty database."""
    _docker("exec", "-i", server, "createdb", "-U", "postgres", "-T", "template0", name)
    _docker(
        *("exec", "-i", server, "pg_restore", "-U", "postgres", "--no-owner", "--exit-on-error"),
        *("-d", name),
        data=backup,
    )


def _extends(stages: list[dict[str, Any]]) -> None:
    for table in ("audit_events", "hub_events"):
        for a, b in pairwise(stages):
            prefix, chain = a["chains"][table], b["chains"][table]
            assert len(chain) > len(prefix) and chain[: len(prefix)] == prefix


def rehearse(image: str, postgres: str, version: str) -> dict[str, Any]:
    """The caller checks the release's signature and provenance before starting the trial."""
    from tests.support.queue_layout import AGENT, MARKER, OWNER, indexes

    with _server(postgres) as server:

        def probe(layout: int, stage: str = "", database: str = "mendari_test") -> dict[str, Any]:
            seen = _probed(server, image, stage, database)
            assert seen["version"] == version
            assert seen["layouts"] == [[5, layout, False], [4, 0, False]]
            return seen

        def restore(stage: str, layout: int, before: dict[str, Any]) -> str:
            # All writers have exited.
            backup, name = _dump(server), f"restored_{stage}"
            _restored(server, backup, name)
            assert probe(layout, database=name) == before
            return hashlib.sha256(backup).hexdigest()

        original = probe(0, "original")
        first = restore("original", 0, original)
        _execute(server, "BEGIN", *indexes("postgresql://"), MARKER, "COMMIT")
        assert probe(1) == {**original, "layouts": [[5, 1, False], [4, 0, False]]}
        expanded = probe(1, "expanded")
        second = restore("expanded", 1, expanded)
        # End the connection without committing the first index removal.
        _execute(server, "BEGIN", f"DROP INDEX {OWNER}")
        assert probe(1) == expanded
        _execute(
            server,
            "BEGIN",
            f"DROP INDEX {OWNER}",
            f"DROP INDEX {AGENT}",
            "DELETE FROM settings WHERE name='layout' AND value='1'",
            "COMMIT",
        )
        assert probe(0) == {**expanded, "layouts": original["layouts"]}
        returned = probe(0, "returned")
        stages = [original, expanded, returned]
        _extends(stages)
        return {
            "version": version,
            "dumps_sha256": [first, second],
            "contents_sha256": [s["contents"] for s in stages],
            "events": [{k: len(v) for k, v in s["chains"].items()} for s in stages],
            "layouts": [s["layouts"] for s in stages],
        }


def _refused(server: str, image: str, *command: str) -> str:
    """What a command of `image` says as it refuses the database, writing nothing."""
    ran = subprocess.run(
        [
            *("docker", "run", "--rm", "--network", f"container:{server}", *ALONE),
            *("--entrypoint", "mendari", image, *command, "--db", DATABASE),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    assert ran.returncode != 0, ran.stdout
    return ran.stderr


def cross(
    released: str,
    candidate: str,
    postgres: str,
    *,
    old: tuple[int, int],
    new: tuple[int, int],
    revision: int,
) -> dict[str, Any]:
    """The raise of a mark, on the two stores `released` (verified by the caller) wrote at
    `revision` of its own mark: the candidate migrates them by name under a release still open
    on them, which is fenced; the release then refuses them cold; and a dump taken before
    returns every row to it. Each open is a process of its own, in the image it names."""
    from tests.support.queue_layout import MARKER, indexes

    with _server(postgres) as server:

        def probe(image: str, stage: str = "", database: str = "mendari_test") -> dict[str, Any]:
            return _probed(server, image, stage, database)

        before = [[old[0], revision, False], [old[1], 0, False]]
        after = [[new[0], 0, False], [new[1], 0, False]]
        original = probe(released, "original")
        if revision:
            _execute(server, "BEGIN", *indexes("postgresql://"), MARKER, "COMMIT")
            original = probe(released)
        assert original["layouts"] == before

        writer = subprocess.Popen(
            [
                *("docker", "run", "--rm", "-i", "--network", f"container:{server}", *ALONE),
                *("--entrypoint", "python", released, "-I", "-B", "-c"),
                *(Path(__file__).read_text(), "running", "mendari_test"),
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        try:
            assert writer.stdout is not None
            assert writer.stdout.readline() == "open\n"
            backup = _dump(server)  # the writer has opened both stores, and written nothing
            migrated_by = _docker(
                *("run", "--rm", "--network", f"container:{server}", *ALONE),
                *("--entrypoint", "mendari", candidate, "migrate", "--db", DATABASE),
            ).decode()
            assert f"mendari-engine: migrated from /{old[0]} to /{new[0]}" in migrated_by
            migrated = probe(candidate)
            assert migrated["layouts"] == after
            for kept in ("chains", "contents"):  # every row but the mark's own
                assert migrated[kept] == original[kept], kept
            told, _ = writer.communicate("go on\n", timeout=120)
        finally:
            writer.kill()
            writer.wait()
        fenced = json.loads(told)
        assert fenced == {"engine": "WriterFenced", "registry": "recorded"}
        shared = probe(candidate)
        assert shared["chains"]["audit_events"] == original["chains"]["audit_events"]

        newer = probe(candidate, "migrated")
        for command in (("audit", "verify"), ("migrate",)):
            assert "was made by a newer Mendari" in _refused(server, released, *command)
        assert probe(candidate) == newer
        _extends([original, newer])

        _restored(server, backup, "returned")
        assert probe(released, database="returned") == original
        returned = probe(released, "returned", "returned")
        assert returned["layouts"] == before
        _extends([original, returned])
        stages = [original, newer, returned]
        return {
            "revision": revision,
            "versions": [s["version"] for s in stages],
            "layouts": [s["layouts"] for s in stages],
            "fenced": fenced,
            "refused": ["audit verify", "migrate"],
            "dump_sha256": hashlib.sha256(backup).hexdigest(),
            "contents_sha256": [s["contents"] for s in stages],
            "events": [{k: len(v) for k, v in s["chains"].items()} for s in stages],
        }


if __name__ == "__main__":
    if sys.argv[0] == "-" and len(sys.argv) == 3:
        _probe(sys.argv[1], sys.argv[2])
    elif sys.argv[0] == "-c" and sys.argv[1:2] == ["running"]:
        _running(sys.argv[2])
    else:
        raise SystemExit("Run the signed layout rehearsal from test_upgrade_rehearsal.py.")
