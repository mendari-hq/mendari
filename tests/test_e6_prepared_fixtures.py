# SPDX-License-Identifier: Apache-2.0
"""Compatible writer fixtures in isolated SQLite files and fresh memory stores."""

from __future__ import annotations

import hashlib
import sqlite3
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import pytest

from mendari import AuditStore
from mendari.hub.registry import RegistryStore
from tests.support import e6_fixture_observer as proof
from tests.support import e6_prepared as prepared
from tests.support.e6_fixture_observer import Child, Open
from tests.support.queue_layout import INDEXES, MARKER, OWNER

BOTH = ("engine", "registry")
NODE = "test_sample.py::test_private"


def seed(path: Path, first: str, revision: int) -> prepared.Template:
    for kind in (first, "registry" if first == "engine" else "engine"):
        if kind == "engine":
            with AuditStore(str(path)) as store:
                store.hold_automation(
                    org="fixture", agent_id=None, agent_digest=None, reason="seed", set_by="owner"
                )
                assert store.verify()["ok"]
        else:
            with RegistryStore(str(path)) as registry:
                registry.claim("seed", org="fixture", by="author")
                assert registry.verify()["ok"]
    with closing(sqlite3.connect(path, isolation_level=None)) as connection:
        assert connection.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",)
        if revision:
            for command in (*INDEXES, MARKER):
                connection.execute(command)
    return prepared.Template(path, hashlib.sha256(path.read_bytes()).hexdigest(), revision)


# This code runs under the isolated observer. Every check runs on the
# actual opening connection or on the public store after opening.
SHARED = """
from pathlib import Path
from mendari import AuditStore
from mendari.hub.registry import RegistryStore
from tests.support.e6_prepared import Template, reader

def engine(path, previous, add=False):
    with AuditStore(path) as store:
        with store._db.snapshot() as session:
            assert session.one("SELECT COUNT(*) AS n FROM audit_events")["n"] == previous
        if add:
            store.hold_automation(org="fixture", agent_id=None, agent_digest=None,
                                  reason="private", set_by="owner")
        assert store.verify()["ok"]
        with store._db.snapshot() as session:
            assert session.one("SELECT COUNT(*) AS n FROM audit_events")["n"] == previous + int(add)

def registry(path, previous, add=False):
    with RegistryStore(path) as store:
        with store._db.snapshot() as session:
            assert session.one("SELECT COUNT(*) AS n FROM hub_events")["n"] == previous
        if add:
            store.claim("private", org="fixture", by="author")
        assert store.verify()["ok"]
        with store._db.snapshot() as session:
            count = session.one("SELECT COUNT(*) AS n FROM hub_events")["n"]
            assert count == previous + 2 * int(add)
"""

PARENT = """
def test_private(e6_child):
    with reader(template.revision):
        template.file(Path("a.db"))
        template.file(Path("b.db"))
        engine("a.db", 1, True)
        registry("a.db", 2, True)
        registry("b.db", 2)
        engine("b.db", 1)
        with template.memory("engine"):
            engine(":memory:", 1, True)
        with template.memory("registry"):
            registry(":memory:", 2, True)
        assert e6_child() == 0
"""

CHILD = """
from tests.support.e6_fixture_observer import observe_child
with observe_child(), reader(template.revision):
    registry("a.db", 4)
    engine("a.db", 2)
    with template.memory("engine"):
        engine(":memory:", 1)
"""


@pytest.mark.parametrize("first", BOTH)
@pytest.mark.parametrize("revision", [0, 1])
def test_the_first_open_sees_the_prepared_layout_in_every_process(
    tmp_path: Path, first: str, revision: int
) -> None:
    original = seed(tmp_path / "seed.db", first, revision)
    shared = (
        SHARED + f'\ntemplate = Template(Path("../seed.db"), "{original.sha256}", {revision})\n'
    )
    run = proof.capture(tmp_path, shared + PARENT, child=shared + CHILD)

    def expected(kind: str, target: str) -> Open:
        return Open(kind, target, BOTH, memory=target.startswith(":"), engine_layout=revision)

    steps = (
        expected("engine", "a.db"),
        expected("registry", "a.db"),
        expected("registry", "b.db"),
        expected("engine", "b.db"),
        expected("engine", ":memory:1"),
        expected("registry", ":memory:2"),
        Child(
            (
                expected("registry", "a.db"),
                expected("engine", "a.db"),
                expected("engine", ":memory:1"),
            )
        ),
    )
    with prepared.reader(revision):
        assert proof.reconcile(run, {NODE: steps}, no_db=(), exceptions=()) == {
            "opens": 9,
            "child_reports": 1,
            "no_db": [],
            "exceptions": {},
        }
    assert hashlib.sha256(original.path.read_bytes()).hexdigest() == original.sha256
    file = run["report"]["nodes"][NODE]["steps"][0]
    assert file["before"] == file["after"]
    assert file["before"]["marks"][proof.WRITERS["engine"]] == ("1" if revision else None)
    assert len(file["before"]["triggers"]) >= 2
    # Reopen with the shipping reader, without substituting a test manifest.
    with AuditStore(str(tmp_path / "trial/a.db"), read_only=True) as reopened:
        assert reopened._db.layout_revision == revision and reopened.verify()["ok"]
    assert proof.reconcile(run, {NODE: steps}, no_db=(), exceptions=())["opens"] == 9


@pytest.mark.parametrize(
    "fault", ["bytes", "index", "required", "trigger", "link", "sidecar", "marker"]
)
def test_reject_before_application_open_even_if_the_payload_digest_is_updated(
    tmp_path: Path, fault: str
) -> None:
    path = tmp_path / "seed.db"
    original = seed(path, "engine", 1)
    if fault == "link":
        (tmp_path / "alias").hardlink_to(path)
    elif fault == "sidecar":
        (tmp_path / "seed.db-wal").write_bytes(b"outstanding")
    else:
        with closing(sqlite3.connect(path, isolation_level=None)) as connection:
            connection.execute(
                {
                    "bytes": "UPDATE automation_holds SET reason = 'changed'",
                    "index": f"DROP INDEX {OWNER}",
                    "required": "ALTER TABLE decisions ADD COLUMN extra TEXT NOT NULL",
                    "trigger": "DROP TRIGGER hub_events_writer",
                    "marker": "DELETE FROM settings WHERE name='layout'",
                }[fault]
            )
    current = hashlib.sha256(path.read_bytes()).hexdigest()
    template = prepared.Template(path, original.sha256 if fault == "bytes" else current, 1)
    output = tmp_path / "a.db"
    with prepared.reader(1), pytest.raises(ValueError):
        template.file(output)
    assert not output.exists()
    with prepared.reader(1), pytest.raises(ValueError), template.memory("engine"):
        AuditStore(":memory:").close()
    assert hashlib.sha256(path.read_bytes()).hexdigest() == current


def test_each_memory_template_has_one_intended_owner_and_cannot_be_silently_unused(
    tmp_path: Path,
) -> None:
    original = seed(tmp_path / "seed.db", "registry", 0)
    with pytest.raises(ValueError), original.memory("engine"):
        pass
    with pytest.raises(ValueError), original.memory("engine"):
        RegistryStore(":memory:").close()
    with pytest.raises(ValueError), original.memory("engine"):
        AuditStore(":memory:").close()
        AuditStore(":memory:").close()
    with pytest.raises(ValueError), original.memory("engine"):
        AuditStore(str(tmp_path / "wrong.db")).close()
    assert not (tmp_path / "wrong.db").exists()
    target = tmp_path / "exists"
    target.write_bytes(b"previous")
    with pytest.raises(FileExistsError):
        original.file(target)
    assert target.read_bytes() == b"previous"
    with AuditStore(":memory:") as fresh, fresh._db.snapshot() as opened:
        assert opened.one("SELECT COUNT(*) AS n FROM audit_events") == {"n": 0}


def test_catching_a_wrong_open_cannot_consume_the_fixture_on_another_attempt(
    tmp_path: Path,
) -> None:
    original = seed(tmp_path / "seed.db", "engine", 0)
    with pytest.raises(ValueError), original.memory("engine"):
        with pytest.raises(ValueError):
            RegistryStore(":memory:").close()
        AuditStore(":memory:").close()


def test_changed_layout_evidence_cannot_be_selected_by_the_template(tmp_path: Path) -> None:
    original = seed(tmp_path / "seed.db", "registry", 1)
    with pytest.raises(ValueError, match="unexpected fixture catalog"):
        replace(original, revision=0).file(tmp_path / "copy.db")
    with pytest.raises(ValueError, match="unrecognized"):
        replace(original, revision=2).file(tmp_path / "copy.db")
    assert not (tmp_path / "copy.db").exists()
    with pytest.raises(ValueError), prepared.reader(2):
        pytest.fail("unsupported reader was activated")
    with pytest.raises(ValueError), original.memory("other"):
        pytest.fail("unknown store")
