# SPDX-License-Identifier: Apache-2.0
"""E7 inventory checks against each store, each shared order, and both database engines."""

from __future__ import annotations

import copy
import json
from collections import Counter
from typing import Any

import pytest

from mendari.core.audit import AuditStore
from mendari.hub.publications import row_sha
from mendari.hub.registry import COLUMNS, RegistryStore
from tests.support import data_inventory as inventory


@pytest.mark.parametrize(
    "order", [("engine",), ("registry",), ("engine", "registry"), ("registry", "engine")]
)
def test_every_physical_column_matches_its_store_and_has_one_first_check(
    db_target: str,
    order: tuple[str, ...],
) -> None:
    for store in order:
        if store == "engine":
            with AuditStore(db_target):
                pass
        else:
            with RegistryStore(db_target):
                pass
    expected = inventory.expected(order)
    actual = inventory.actual(db_target)
    assert expected == actual
    tables, columns = {"engine": (52, 411), "registry": (28, 184), "both": (79, 592)}[
        "both" if len(order) > 1 else order[0]
    ]
    assert len(actual) == tables and sum(map(len, actual.values())) == columns
    groups = inventory.checked(inventory.read())
    assert all((table, column) in groups for table, rows in actual.items() for column, _ in rows)
    if len(order) > 1:
        assert Counter(groups.values()) == {
            "content": 91,
            "identity": 126,
            "scalar": 292,
            "number": 83,
        }


@pytest.mark.parametrize(
    "change", ["omit", "duplicate", "exemption", "unclassified", "unknown_type", "removed_table"]
)
def test_inventory_rejects_each_way_a_field_could_go_unchecked(change: str) -> None:
    data: dict[str, Any] = copy.deepcopy(inventory.read())
    table = data["engine"]["decision_inputs"]
    if change == "omit":
        table["content"].remove("ciphertext")
    elif change == "duplicate":
        table["scalar"].append("ciphertext")
    elif change == "exemption":
        table["ignore"] = ["ciphertext"]
    elif change == "unclassified":
        table["content"].append("unknown")
    elif change == "unknown_type":
        table["content"].remove("ciphertext")
        table["number"].append("ciphertext")
    else:
        del data["registry"]["hub_events"]
    with pytest.raises(ValueError):
        inventory.checked(data)


def test_rows_verify_by_their_original_projection_on_expansion(db_target: str) -> None:
    """A future owner column leaves the old commitments verifiable: the whole row as it is now
    is no longer the row the chain hashed (what the released /4 verifiers compare), and the
    columns the mark declares still are."""
    with RegistryStore(db_target) as registry:
        registry.claim("fixture-name", org="alpha", by="author")
        before = registry.verify()
        assert before["ok"]
        with registry._db.session(exclusive=False) as db:
            event = db.one("SELECT payload FROM hub_events WHERE event = 'namespace.created'")
            digest = json.loads(event["payload"])["row"]["sha256"]
            original = db.one("SELECT * FROM hub_namespaces")
        assert tuple(original) == COLUMNS["hub_namespaces"]
        assert row_sha(original) == digest
        # Only the disposable test database is expanded, in two of the tables the chain covers.
        with registry._db.session(exclusive=True) as db:
            db.all("ALTER TABLE hub_namespaces ADD COLUMN owner_org TEXT")
            db.all("ALTER TABLE hub_claims ADD COLUMN owner_org TEXT")
        with registry._db.session(exclusive=False) as db:
            expanded = db.one("SELECT * FROM hub_namespaces")
            projection = db.one(
                "SELECT name, publisher_type, display_name, created_at FROM hub_namespaces"
            )
        assert expanded == {**original, "owner_org": None}
        assert row_sha(expanded) != digest
        assert projection == original and row_sha(projection) == digest
        assert row_sha({**projection, "display_name": "different"}) != digest
        assert registry.verify() == before  # the head with it
        with registry._db.session(exclusive=True) as db:
            db.all("UPDATE hub_namespaces SET owner_org = 'alpha'")
        assert registry.verify() == before  # no commitment covers the new column yet

        def problem(sql: str) -> str:
            with registry._db.session(exclusive=True) as db:
                db.all(sql)
            return str(registry.verify()["problem"])

        assert problem("UPDATE hub_claims SET org = 'beta'") == (
            "1 of the claims changed since their chained event"
        )
        assert problem("UPDATE hub_namespaces SET display_name = 'different'") == (
            "1 of the namespaces changed since their chained event"
        )
        assert problem("DELETE FROM hub_namespaces") == "1 of the namespaces were removed"
        assert problem(
            "INSERT INTO hub_namespaces (name, publisher_type, display_name, created_at) "
            "VALUES ('extra', 'community', '', '')"
        ) == ("1 of the namespaces have no chained event")
