# SPDX-License-Identifier: Apache-2.0
"""Rehearse the proposed queue indexes and restore with the signed, published image.

A fresh Postgres owns a loopback-only network namespace. Each probe starts in a new
copy of the released image in that namespace. No host mount or host port is needed.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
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
            # The sole row changed by the expansion is checked separately through migrate.
            source = sql.SQL("SELECT to_jsonb(t)::text FROM {} AS t").format(sql.Identifier(name))
            if name == "settings":
                source += sql.SQL(" WHERE name <> 'layout'")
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


def _docker(*args: str, data: bytes = b"") -> bytes:
    return subprocess.run(
        ["docker", *args], input=data, stdout=subprocess.PIPE, check=True, timeout=120
    ).stdout


def rehearse(image: str, postgres: str, version: str) -> dict[str, Any]:
    """The caller checks the release's signature and provenance before starting the trial."""
    from tests.support.queue_layout import AGENT, MARKER, OWNER, indexes

    server = (
        _docker(
            "run",
            "--rm",
            "-d",
            "--network",
            "none",
            "--memory",
            "512m",
            "-e",
            "POSTGRES_PASSWORD=mendari-test",
            "-e",
            "POSTGRES_DB=mendari_test",
            postgres,
        )
        .decode()
        .strip()
    )

    def command(*args: str, data: bytes = b"") -> bytes:
        return _docker("exec", "-i", server, *args, data=data)

    def execute(*statements: str) -> None:
        command(
            "psql",
            "-Xq",
            "-v",
            "ON_ERROR_STOP=1",
            "-U",
            "postgres",
            "-d",
            "mendari_test",
            data=(";\n".join(statements) + ";\n").encode(),
        )

    def probe(layout: int, stage: str = "", database: str = "mendari_test") -> dict[str, Any]:
        raw = _docker(
            "run",
            "--rm",
            "-i",
            "--network",
            f"container:{server}",
            "--read-only",
            "--tmpfs",
            "/tmp:rw,nosuid,size=64m",
            "-e",
            "HOME=/tmp",
            "--memory",
            "512m",
            "--entrypoint",
            "python",
            image,
            "-I",
            "-B",
            "-",
            database,
            stage,
            data=Path(__file__).read_bytes(),
        )
        seen: dict[str, Any] = json.loads(raw)
        assert seen["version"] == version
        assert seen["layouts"] == [[5, layout, False], [4, 0, False]]
        assert all(seen["chains"].values())
        return seen

    def restore(stage: str, layout: int, before: dict[str, Any]) -> str:
        # All writers have exited. Restore only into a new, empty database.
        backup = command("pg_dump", "-U", "postgres", "-Fc", "mendari_test")
        assert backup.startswith(b"PGDMP")
        name = f"restored_{stage}"
        command("createdb", "-U", "postgres", "-T", "template0", name)
        command(
            "pg_restore", "-U", "postgres", "--no-owner", "--exit-on-error", "-d", name, data=backup
        )
        assert probe(layout, database=name) == before
        return hashlib.sha256(backup).hexdigest()

    try:
        command("sh", "-ec", "until pg_isready -q -h 127.0.0.1 -U postgres; do sleep 1; done")
        original = probe(0, "original")
        first = restore("original", 0, original)
        execute("BEGIN", *indexes("postgresql://"), MARKER, "COMMIT")
        assert probe(1) == {**original, "layouts": [[5, 1, False], [4, 0, False]]}
        expanded = probe(1, "expanded")
        second = restore("expanded", 1, expanded)
        # End the connection without committing the first index removal.
        execute("BEGIN", f"DROP INDEX {OWNER}")
        assert probe(1) == expanded
        execute(
            "BEGIN",
            f"DROP INDEX {OWNER}",
            f"DROP INDEX {AGENT}",
            "DELETE FROM settings WHERE name='layout' AND value='1'",
            "COMMIT",
        )
        assert probe(0) == {**expanded, "layouts": original["layouts"]}
        returned = probe(0, "returned")
        stages = [original, expanded, returned]
        for table in ("audit_events", "hub_events"):
            for a, b in pairwise(stages):
                prefix, chain = a["chains"][table], b["chains"][table]
                assert len(chain) > len(prefix) and chain[: len(prefix)] == prefix
        return {
            "version": version,
            "dumps_sha256": [first, second],
            "contents_sha256": [s["contents"] for s in stages],
            "events": [{k: len(v) for k, v in s["chains"].items()} for s in stages],
            "layouts": [s["layouts"] for s in stages],
        }
    finally:
        _docker("stop", "--timeout", "15", server)


if __name__ == "__main__":
    if sys.argv[0] != "-" or len(sys.argv) != 3:
        raise SystemExit("Run the signed layout rehearsal from test_upgrade_rehearsal.py.")
    _probe(sys.argv[1], sys.argv[2])
