# SPDX-License-Identifier: Apache-2.0
"""Which fields hold text, which could and which cannot: each answer, and what would undo it."""

from __future__ import annotations

import ast
import copy
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

import pytest

from mendari import AuditStore
from mendari.core import idempotency
from mendari.core.phi import PhiPolicy
from tests.support import data_lifetime as lifetime
from tests.support import data_lifetime_origin as origin
from tests.support import data_lifetime_text as classes
from tests.support.data_lifetime_scan import inspect_store

# Statements whose table the code works out, by module: the tables each can name. None of these
# tables' columns may be proved from the source, since a write to one may not have been read.
COMPUTED = {
    "mendari.core.db": set(),  # the writers of `Insert` and `Update`, read where they are made
    "mendari.core.idempotency": {*idempotency.ENGINE_TABLES, *idempotency.REGISTRY_TABLES},
    "mendari.core.log.integrator": {
        "log_leaves", "log_tiles", "log_heads", "log_walked", "settings",
        "hub_log_leaves", "hub_log_tiles", "hub_log_heads", "hub_log_walked", "hub_meta",
    },
    "mendari.core.log.walked": {"log_walked", "hub_log_walked"},
}  # fmt: skip


def test_every_field_has_one_answer_and_the_unexamined_ones_hold_no_known_text() -> None:
    rules, held = lifetime.checked(lifetime.read()), classes.classified()
    assert held.keys() == rules.keys() and len(held) == 592
    assert Counter(h.text for h in held.values()) == {"holds": 49, "could": 240, "cannot": 303}
    assert Counter(h.by for h in held.values() if h.text == "cannot") == {
        "type": 83,
        "source": 98,
        "review": 122,
    }
    unexamined = [key for key, rule in rules.items() if not rule.evidence]
    assert Counter(held[key].text for key in unexamined) == {"could": 17, "cannot": 248}
    assert {".".join(key) for key in unexamined if held[key].text == "could"} == {
        "checkpoint_statements.statement",
        "hub_acceptances.name",
        "hub_acceptances.namespace",
        "hub_acceptances.record",
        "hub_acceptances.version",
        "hub_log_heads.note",
        "hub_log_leaves.introduction",
        "hub_log_leaves.org",
        "hub_log_walked.walk",
        "hub_meta.key",
        "hub_meta.value",
        "log_heads.note",
        "log_leaves.introduction",
        "log_walked.walk",
        "store_jobs.claim",
        "store_versions.pulled",
        "store_versions.validation",
    }


def test_a_write_to_a_table_the_source_works_out_proves_nothing_there() -> None:
    found = {site.scope.module for site in origin.sites() if site.table == "*"}
    assert found == COMPUTED.keys()
    tables = set().union(*COMPUTED.values())
    assert not {".".join(key) for key in origin.proved() if key[0] in tables}
    known = {table for table, _ in lifetime.checked(lifetime.read())}
    assert tables <= known


WRITES = """
from mendari.core import clock, ids
from mendari.core.db import Insert, Update

KINDS = ("one", "two")

{}
"""


def _proved(monkeypatch: pytest.MonkeyPatch, source: str) -> dict[lifetime.Key, frozenset[str]]:
    """What the reader proves of one module of writes, in place of the package."""
    module = origin.Module("mendari.synthetic", ast.parse(WRITES.format(source)))
    for node in ast.walk(module.tree):
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                module.imports[alias.name] = f"{node.module}.{alias.name}"
    for node in module.tree.body:
        if isinstance(node, ast.FunctionDef):
            module.functions[node.name] = node
        elif isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name):
            module.constants[node.targets[0].id].append(node.value)
    sites = origin.sites.__wrapped__
    monkeypatch.setattr(origin, "modules", lambda: {module.name: module})
    monkeypatch.setattr(origin, "sites", sites)
    return origin.proved()


FIELD = ("access_requests", "outcome")
INSERT = 'def f():\n    return Insert("access_requests", ("outcome",), (({},),))'


@pytest.mark.parametrize(
    "source, kinds",
    [
        (INSERT.format("clock.utc_iso()"), "time"),
        (INSERT.format("ids.token_hex(8)"), "id"),
        (INSERT.format('"one"'), "constant"),
        (
            "def f(kind):\n    if kind not in KINDS:\n        raise ValueError\n"
            '    return Insert("access_requests", ("outcome",), ((kind,),))',
            "constant",
        ),
        (
            'def f(db):\n    db.all("UPDATE access_requests SET outcome = ?", (clock.utc_iso(),))',
            "time",
        ),
    ],
)  # fmt: skip
def test_the_reader_proves_what_the_engine_makes(
    monkeypatch: pytest.MonkeyPatch, source: str, kinds: str
) -> None:
    assert _proved(monkeypatch, source) == {FIELD: {kinds}}


@pytest.mark.parametrize(
    "source",
    [
        'def f(given):\n    return Insert("access_requests", ("outcome",), ((given,),))',
        'def f(row):\n    return Insert("access_requests", ("outcome",), ((row["x"],),))',
        'def f(given):\n    return Insert("access_requests", ("outcome",), ((f"a {given}",),))',
        'def f(given):\n    return Insert("access_requests", ("outcome",), ((given or "one",),))',
        'def f(given):\n    rows = []\n    rows.append((given,))\n'
        '    return Insert("access_requests", ("outcome",), rows)',
        'def f(rows):\n    return Insert("access_requests", ("outcome",), rows)',
        'def f(given):\n    row = {"outcome": "one"}\n    row["outcome"] = given\n'
        '    return Insert("access_requests", tuple(row), (tuple(row.values()),))',
        'def f(db, given):\n    db.all("UPDATE access_requests SET outcome = ?", (given,))',
        'def f(db, sql):\n    db.all("UPDATE access_requests SET outcome = ?" + sql, ())',
        # One writer of two is enough to undo the proof.
        'def f(given):\n    return Insert("access_requests", ("outcome",), (("one",),))\n'
        'def g(given):\n    return Update("access_requests", ("id",), ("outcome",), ((1, given),))',
        "def f(kind):\n    if kind not in KINDS:\n        pass\n"
        '    return Insert("access_requests", ("outcome",), ((kind,),))',
    ],
)  # fmt: skip
def test_the_reader_proves_nothing_of_what_a_caller_or_a_row_gives(
    monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    assert FIELD not in _proved(monkeypatch, source)


@pytest.mark.parametrize(
    "change, said",
    [
        (lambda text: text["holds"].append("users.unknown"), "unknown field"),
        (lambda text: text["holds"].append("users.name"), "classified twice"),
        (lambda text: text["holds"].append("decisions.cost_usd"), "a number"),
        (lambda text: text["holds"].append(text["reviewed"][0]["fields"][0]), "two answers"),
        (
            lambda text: text["reviewed"].append(
                {"shape": "id", "why": "x", "fields": text["reviewed"][0]["fields"][:1]}
            ),
            "classified twice",
        ),
    ],
)
def test_a_field_cannot_have_two_answers_or_none(change: Any, said: str) -> None:
    data = lifetime.read()
    text = copy.deepcopy(data["text"])
    change(text)
    with pytest.raises(ValueError, match=said):
        classes.classify(text, lifetime.checked(data), origin.proved())


def test_a_field_nobody_proved_or_reviewed_could_hold_text() -> None:
    """Taking a review away, or a proof, never leaves a field among those that cannot."""
    data = lifetime.read()
    rules, source = lifetime.checked(data), origin.proved()
    found = classes.classify({"holds": [], "reviewed": []}, rules, {})
    assert {h.text for key, h in found.items() if rules[key].check != "number"} == {"could"}
    key = next(iter(source))
    left = {each: kinds for each, kinds in source.items() if each != key}
    assert classes.classify(data["text"], rules, left)[key].text == "could"


@pytest.mark.parametrize("shape", sorted(classes.SHAPES))
def test_no_shape_admits_a_sentence_an_address_or_a_name(shape: str) -> None:
    for words in (
        "Patient reports chest pain since Monday",
        "iris@synthetic.invalid",
        "Synthetic Person",
        "refill\nplease",
        "2026-07-10 chest pain",
        "",
    ):
        assert not classes.SHAPES[shape].fullmatch(words), words


def test_text_in_a_field_said_to_hold_none_stops_the_inspection(db_target: str) -> None:
    """The classification is checked against what is stored, not only against the code."""
    held = classes.classified()["organizations", "created_at"]
    assert held.text == "cannot"
    with AuditStore(db_target) as store:
        store.create_organization(org="synthetic-clinic", name="Synthetic", created_by="a")
        assert inspect_store(db_target, PhiPolicy(), {"x": "absent"}) == {}
        with store._db.session(exclusive=True) as db:
            db.all("UPDATE organizations SET created_at = 'seen with chest pain'")
        with pytest.raises(ValueError, match=r"text in organizations\.created_at") as stopped:
            inspect_store(db_target, PhiPolicy(), {"x": "absent"})
        assert "chest" not in str(stopped.value)


def test_every_review_says_why_and_names_fields_the_source_does_not_prove() -> None:
    data = lifetime.Inventory.model_validate(lifetime.read())
    proved = {".".join(key) for key in origin.proved()}
    by_shape: dict[str, list[str]] = defaultdict(list)
    for each in data.text.reviewed:
        assert len(each.why.split()) > 3
        assert not proved & set(each.fields)
        by_shape[each.shape] += each.fields
    assert sum(map(len, by_shape.values())) == 122


def test_the_reader_looks_at_this_package() -> None:
    assert origin.SOURCE.samefile(Path(__file__).resolve().parents[1] / "src")
    assert len(origin.sites()) > 400
