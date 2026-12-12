# SPDX-License-Identifier: Apache-2.0
"""E7 inventory checks against each store, each shared order, and both database engines."""

from __future__ import annotations

import copy
from collections import Counter
from typing import Any

import pytest

from mendari.core.audit import AuditStore
from mendari.hub.registry import RegistryStore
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
