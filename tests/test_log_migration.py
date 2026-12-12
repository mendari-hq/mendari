# SPDX-License-Identifier: Apache-2.0
"""`mendari-engine/5` (ADR-0039, points 3 and 12): the tables of the log, its origin, and its
bridge, the chain's head as the migration reads it in the transaction that raises the mark.

A store this tree made, with its events, is taken back to an older mark (`downgrade`) and migrated;
the bridge names the chain's last event; nothing chained before it changes; the chain verifies, and
a log signed from there is held by the specification's verifier. That 0.4.0 to 0.4.2, and every
release before them, are refused once it has run is `tests/test_older_releases.py`'s (`-m older`).

Every message is synthetic."""

from __future__ import annotations

import re
import shutil
from pathlib import Path
from typing import Any

import pytest

from mendari import AuditStore, Decision
from mendari.cli import main
from mendari.core import tenancy
from mendari.core.agent import Agent
from mendari.core.audit import ENGINE_SCHEMA, LOG_ORIGIN, _schema
from mendari.core.log.integrator import Integrator, Turn
from mendari.errors import MendariError, NotMigrated
from mendari.log_format import Bridge
from tests.conftest import message
from tests.support.log_tables import direct, heads, leaves, trusted, verified
from tests.support.released import catalog, contents, downgrade, mark_of
from tests.test_log_integrator import Hands, chained
from tests.test_log_integrator import hands as hands

KEY = bytes(range(32))
TEXT = "Synthetic: a refill of the blood pressure tablets, please."


def origin(target: str) -> str:
    with direct(target) as db:
        rows = db.all("SELECT value FROM settings WHERE name = ?", (LOG_ORIGIN,))
    return str(rows[0][0])


def chain(target: str) -> list[tuple[Any, ...]]:
    """Each event as its hash is of it, with the hashes."""
    columns = "seq, decision_id, event, payload, created_at, prev_hash, hash"
    with direct(target) as db:
        return db.all(f"SELECT {columns} FROM audit_events ORDER BY seq")


def bridge(target: str) -> Bridge:
    """The log's only leaf, as its migration left it."""
    (only,) = leaves(target)
    assert isinstance(only, Bridge)
    return only


@pytest.mark.parametrize("found", [1, 2, 3, 4])
def test_a_chain_migrates_behind_its_bridge(
    db_target: str, triage_agent: Agent, found: int, capsys: pytest.CaptureFixture[str]
) -> None:
    with AuditStore(db_target) as store:
        decide = Decision(triage_agent, store=store)
        for _ in range(3):
            decide(message(TEXT))
    made = catalog(db_target)
    downgrade(db_target, "engine", to=found)
    before = chain(db_target)
    assert main(["migrate", "--db", db_target]) == 0
    assert f"migrated from /{found} to /5" in capsys.readouterr().out
    assert mark_of(db_target, "engine") == ENGINE_SCHEMA.mark == "mendari-engine/5"
    assert catalog(db_target) == made
    assert chain(db_target) == before
    seq, _, _, _, time, _, head = before[-1]
    assert bridge(db_target) == Bridge(origin(db_target), seq, time, head)

    with AuditStore(db_target) as store:
        verification = store.verify()
        assert verification["ok"] is True and verification["head"] == head
        Decision(triage_agent, store=store)(message(TEXT))
        after = chain(db_target)
        assert after[: len(before)] == before
        assert Integrator(store, KEY).turn() == Turn(leaves=len(after) - len(before), signed=True)
        assert store.verify()["ok"] is True
    assert verified(db_target, KEY).leaves == len(after) - len(before) + 1


def test_the_bridges_time_is_no_leafs_in_a_heads_time(db_target: str, hands: Hands) -> None:
    """A head's time is the latest of the signer's clock, its newest event leaf and the head before
    (spec 7.1): the bridge is no event leaf, however late the event it names."""
    with AuditStore(db_target) as store:
        hands.ahead(minutes=2)
        chained(store, 3)
        hands.ahead(minutes=-2)
    downgrade(db_target, "engine", to=4)
    with AuditStore(db_target, migrate=True) as store:
        assert Integrator(store, KEY).turn() == Turn(signed=True)
        assert heads(db_target)[-1].time == hands.ms
        hands.ahead(minutes=3)
        chained(store, 1)
        hands.ahead(minutes=-1)
        assert Integrator(store, KEY).turn() == Turn(leaves=1, signed=True)
        assert heads(db_target)[-1].time == hands.ms + 60_000
    verified(db_target, KEY)


def test_a_new_database_opens_its_log_on_an_empty_chain(db_target: str) -> None:
    AuditStore(db_target).close()
    assert bridge(db_target) == Bridge(origin(db_target), 0, "", "0" * 64)
    rows = contents(db_target)
    AuditStore(db_target).close()
    assert contents(db_target) == rows


def test_an_open_not_told_to_migrate_opens_no_log(db_target: str) -> None:
    AuditStore(db_target).close()
    downgrade(db_target, "engine", to=4)
    schema, rows = catalog(db_target), contents(db_target)
    with AuditStore(db_target) as store:
        with pytest.raises(NotMigrated):
            Integrator(store, KEY).turn()
        assert store.verify()["ok"] is True  # what the older mark holds, with no log to check
    with AuditStore(db_target, read_only=True) as store:
        assert store.verify()["ok"] is True
    assert (catalog(db_target), contents(db_target)) == (schema, rows)


@pytest.mark.parametrize(
    "public, given, said",
    [
        ("", "", "localhost/mendari/log/[0-9a-f]{8}"),
        ("https://Decide.Example.org/", "", "decide.example.org/mendari/log/[0-9a-f]{8}"),
        ("https://mendari.example.org", "", "log.mendari.example.org/mendari/log/[0-9a-f]{8}"),
        ("http://10.0.0.7:8443/base", "", "10.0.0.7:8443/mendari/log/[0-9a-f]{8}"),
        ("https://decide.example.org", "example.org/clinic", "example.org/clinic"),
    ],
)
def test_the_origin_is_fixed_when_the_log_is_opened(
    db_target: str, monkeypatch: pytest.MonkeyPatch, public: str, given: str, said: str
) -> None:
    monkeypatch.setenv("MENDARI_PUBLIC_URL", public)
    monkeypatch.setenv("MENDARI_LOG_ORIGIN", given)
    AuditStore(db_target).close()
    fixed = origin(db_target)
    assert re.fullmatch(said.replace(".", r"\."), fixed), fixed
    monkeypatch.setenv("MENDARI_PUBLIC_URL", "https://moved.example.org")
    monkeypatch.setenv("MENDARI_LOG_ORIGIN", "moved.example.org/log")
    with AuditStore(db_target, migrate=True) as store:
        assert Integrator(store, KEY).turn().signed
    assert origin(db_target) == fixed == trusted(db_target, KEY).origin
    assert verified(db_target, KEY).leaves == 1


def test_two_databases_opened_alike_get_two_origins(
    db_target: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Staging made from a backup of production taken before the log, and production, each
    migrated with the same settings: their logs never share a name."""
    monkeypatch.setenv("MENDARI_PUBLIC_URL", "https://decide.example.org")
    with AuditStore(db_target) as store:
        chained(store, 3)
    downgrade(db_target, "engine", to=4)
    copy = str(tmp_path / "staging.db")
    if db_target.startswith("postgres"):
        copy = db_target  # its own schema: migrated here, taken back and migrated again below
    else:
        shutil.copyfile(db_target, copy)
    assert main(["migrate", "--db", db_target]) == 0
    first = origin(db_target)
    if db_target.startswith("postgres"):
        downgrade(db_target, "engine", to=4)
    assert main(["migrate", "--db", copy]) == 0
    assert first != origin(copy)
    assert first.startswith("decide.example.org/mendari/log/")


@pytest.mark.parametrize("given", ["with space", "a+b", "mendari.example/log", "x" * 256, "é"])
def test_an_origin_no_head_could_name_opens_nothing(
    db_target: str, monkeypatch: pytest.MonkeyPatch, given: str
) -> None:
    monkeypatch.setenv("MENDARI_LOG_ORIGIN", given)
    with pytest.raises(MendariError, match="MENDARI_LOG_ORIGIN"):
        AuditStore(db_target)
    monkeypatch.delenv("MENDARI_LOG_ORIGIN")
    AuditStore(db_target).close()  # nothing was made: it is made now, whole
    assert mark_of(db_target, "engine") == ENGINE_SCHEMA.mark


def test_an_origin_is_kept_as_it_is_written(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It is written with the schema, in the statement's own text: its quotes are its own."""
    monkeypatch.setenv("MENDARI_LOG_ORIGIN", "o'brien.example/a;b--%s/?")
    AuditStore(db_target).close()
    assert origin(db_target) == "o'brien.example/a;b--%s/?"


# No leaf can hold them (spec 5.1, `log_format.leaf_text`): past 255 bytes of UTF-8 (one byte, two
# and four a character, the last a surrogate pair in JSON), holding U+0000, a lone surrogate.
UNLEAFABLE = [
    "x" * 256,
    "\N{LATIN SMALL LETTER E WITH ACUTE}" * 128,
    "\N{MUSICAL SYMBOL G CLEF}" * 64,
    "clinic\x00a",
    "clinic\udc80",
]
UNLEAFABLE_IDS = ["256 bytes", "128 two-byte", "64 four-byte", "U+0000", "lone surrogate"]


@pytest.mark.parametrize("org", UNLEAFABLE, ids=UNLEAFABLE_IDS)
def test_a_chain_naming_an_organization_no_leaf_can_hold_is_not_migrated(
    db_target: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    org: str,
) -> None:
    """Claims mode took any organization's id before 0.5: the migration counts the events that
    name one no leaf can hold, says how many and how long the first is, never what it is, and
    changes nothing."""
    with AuditStore(db_target) as store:
        chained(store, 2)
        with monkeypatch.context() as earlier:  # as a release before the cap chained it
            earlier.setattr(tenancy, "fits", lambda text: True)
            chained(store, 4, (org, "y" * 255))
    downgrade(db_target, "engine", to=4)
    schema, rows = catalog(db_target), contents(db_target)
    assert main(["migrate", "--db", db_target, "--check"]) == 1
    dry = capsys.readouterr()
    assert "2 events" in dry.err and org[:8] not in dry.err + dry.out
    assert (catalog(db_target), contents(db_target)) == (schema, rows)
    with pytest.raises(MendariError) as refused:
        AuditStore(db_target, migrate=True)
    said = str(refused.value)
    length = len(org.encode("utf-8", "surrogatepass"))
    assert "2 events" in said and f"{length} bytes" in said, said
    assert "docs/operations/upgrades.md" in said
    assert org[:8] not in said
    assert main(["migrate", "--db", db_target]) == 1
    printed = capsys.readouterr()
    assert "2 events" in printed.err and org[:8] not in printed.err + printed.out
    assert mark_of(db_target, "engine") == "mendari-engine/4"
    assert (catalog(db_target), contents(db_target)) == (schema, rows)


@pytest.mark.parametrize("org", UNLEAFABLE, ids=UNLEAFABLE_IDS)
def test_what_the_refusal_keeps_from_happening(
    db_target: str, monkeypatch: pytest.MonkeyPatch, org: str
) -> None:
    """Why the migration refuses: the events chained before the log never become leaves, but none
    about that organization could be chained after it (a review, a purge, a key's revocation),
    and the log, opened, would sign on without them."""
    with AuditStore(db_target) as store, monkeypatch.context() as earlier:
        earlier.setattr(tenancy, "fits", lambda text: True)
        chained(store, 2, (org,))
    downgrade(db_target, "engine", to=4)
    monkeypatch.setattr(_schema, "_refuse_unleafable", lambda db: None)
    assert main(["migrate", "--db", db_target]) == 0
    with AuditStore(db_target) as store:
        assert Integrator(store, KEY).turn().signed  # the old events are behind the bridge
        with pytest.raises(ValueError, match="no U\\+0000"):
            chained(store, 1, (org,))


@pytest.mark.parametrize(
    "org",
    [
        "\N{LATIN SMALL LETTER E WITH ACUTE}" * 127 + "x",  # 255 bytes
        "\N{MUSICAL SYMBOL G CLEF}" * 63 + "xyz",  # 255 bytes, each pair written \ud834\udd1e
    ],
    ids=["two-byte", "four-byte"],
)
def test_an_organization_of_255_bytes_is_migrated(db_target: str, org: str) -> None:
    with AuditStore(db_target) as store:
        chained(store, 3, (org,))
    downgrade(db_target, "engine", to=4)
    assert main(["migrate", "--db", db_target]) == 0
    with AuditStore(db_target) as store:
        assert Integrator(store, KEY).turn() == Turn(signed=True)
    verified(db_target, KEY)
