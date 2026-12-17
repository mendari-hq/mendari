# SPDX-License-Identifier: Apache-2.0
"""Which fields hold text, which could and which cannot: each answer, and what would undo it."""

from __future__ import annotations

import copy
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

import pytest

from mendari import AuditStore
from mendari.core.phi import PhiPolicy
from tests.support import data_lifetime as lifetime
from tests.support import data_lifetime_origin as origin
from tests.support import data_lifetime_text as classes
from tests.support.data_lifetime_scan import inspect_store, locations

REVIEWED = 121


def _key(name: str) -> lifetime.Key:
    table, _, column = name.partition(".")
    return table, column


def test_every_field_has_one_answer_and_the_unexamined_ones_hold_no_known_text() -> None:
    rules, held = lifetime.checked(lifetime.read()), classes.classified()
    assert held.keys() == rules.keys() and len(held) == 592
    assert Counter(h.text for h in held.values()) == {"holds": 49, "could": 246, "cannot": 297}
    assert Counter(h.by for h in held.values() if h.text == "cannot") == {
        "type": 83,
        "source": 93,
        "review": REVIEWED,
    }
    unexamined = [key for key, rule in rules.items() if not rule.evidence]
    assert Counter(held[key].text for key in unexamined) == {"could": 21, "cannot": 244}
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
        "hub_namespaces.publisher_type",
        "hub_tickets.commitment",
        "hub_tickets.nonce",
        "hub_token_use.token_id",
        "log_heads.note",
        "log_leaves.introduction",
        "log_walked.walk",
        "store_jobs.claim",
        "store_versions.pulled",
        "store_versions.validation",
    }


def test_a_write_to_a_table_the_source_works_out_proves_nothing_there() -> None:
    found = {site.scope.module for site in origin.sites() if site.table == "*"}
    assert found == origin.COMPUTED.keys()
    tables = set().union(*origin.COMPUTED.values())
    assert not {".".join(key) for key in origin.proved() if key[0] in tables}
    known = {table for table, _ in lifetime.checked(lifetime.read())}
    assert tables <= known


WRITES = """
import hashlib
from dataclasses import replace
from datetime import datetime

from mendari.core import clock, ids
from mendari.core.db import Insert, Update

KINDS = ("one", "two")

{}
"""


SITES = origin.sites.__wrapped__  # not the cached answer, which is the package's


def _proved(monkeypatch: pytest.MonkeyPatch, source: str) -> dict[lifetime.Key, frozenset[str]]:
    """What the reader proves of one module of writes, in place of the package."""
    module = origin.module("mendari.synthetic", WRITES.format(source))
    monkeypatch.setattr(origin, "modules", lambda: {module.name: module})
    monkeypatch.setattr(origin, "sites", SITES)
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
        ("def f(at: datetime):\n" + INSERT.format("at.isoformat()").split("\n")[1], "time"),
        (INSERT.format('hashlib.sha256(b"x").hexdigest()'), "digest"),
        # Said again by the conflict, and read there.
        (INSERT.format('"one"')[:-1] + ', "ON CONFLICT (id) DO UPDATE SET '
         'outcome = excluded.outcome")', "constant"),
        # A dict or a list the function only reads stays what it was written as.
        ('def f():\n    row = {"outcome": "one"}\n    len(row)\n'
         '    return Insert("access_requests", tuple(row), (tuple(row.values()),))', "constant"),
        ('def f(db):\n    db.all("update access_requests as a set outcome = ?", '
         "(clock.utc_iso(),))", "time"),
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


# A write in each form this reader does not read, beside one it does: the proof must end.
PROVED = INSERT.format('"one"') + "\n"
SET = "access_requests SET outcome = ?"
RUN = "def g(db, given):\n    db.all({}, (given,))"


@pytest.mark.parametrize(
    "source",
    [
        RUN.format('"update access_requests set outcome = ?"'),
        RUN.format('"INSERT OR REPLACE INTO access_requests (outcome) VALUES (?)"'),
        RUN.format('"REPLACE INTO access_requests (outcome) VALUES (?)"'),
        RUN.format('"UPDATE access_requests AS a SET outcome = ?"'),
        RUN.format('"UPDATE OR IGNORE access_requests SET outcome = ?"'),
        RUN.format('"UPDATE ONLY access_requests SET outcome = ?"'),
        RUN.format("'UPDATE \"access_requests\" SET outcome = ?'"),
        RUN.format('"UPDATE public.access_requests SET outcome = ?"'),
        RUN.format('"UPDATE access_requests " + "SET outcome = ?"'),
        RUN.format('"UPDATE " + "access_requests SET outcome = ?"'),
        RUN.format('"update " + "access_requests set outcome = ?"'),
        RUN.format('"UPDATE {} SET outcome = ?".format("access_requests")'),
        RUN.format('"UPDATE %s SET outcome = ?" % "access_requests"'),
        RUN.format('" ".join(("UPDATE", "access_requests SET outcome = ?"))'),
        "def g(db, given):\n    sql = 'UPDATE access_requests'\n    sql += ' SET outcome = ?'\n"
        "    db.all(sql, (given,))",
        'INS = Insert\ndef g(given):\n    return INS("access_requests", ("outcome",), ((given,),))',
        "def g(given):\n    ins = Insert\n"
        '    return ins("access_requests", ("outcome",), ((given,),))',
        "from mendari.core.db import Insert as Ins\n"
        'def g(given):\n    return Ins("access_requests", ("outcome",), ((given,),))',
        'def g(given):\n    return Insert(*("access_requests", ("outcome",), ((given,),)))',
        'def g(given):\n    return Insert("access_requests", ("outcome",), **given)',
        'def g(db, given):\n    db.stage("access_requests", ("outcome",), [(given,)], [])',
        "def g(db, given):\n    db.stage(given, ('outcome',), [(given,)], [])",
    ],
)  # fmt: skip
def test_a_write_the_reader_does_not_read_ends_the_proof_beside_it(
    monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    assert FIELD in _proved(monkeypatch, PROVED)
    assert FIELD not in _proved(monkeypatch, PROVED + source)


@pytest.mark.parametrize(
    "source",
    [
        INSERT.format('"one"')[:-1] + ', "ON CONFLICT (id) DO UPDATE SET outcome = excluded.org")',
        INSERT.format('"one"')[:-1] + ', then="ON CONFLICT (id) DO UPDATE SET outcome = org")',
        "def f(given):\n    return Insert('access_requests', ('outcome',), (('one',),), given)",
        'def f(given):\n    return replace(Insert("access_requests", ("outcome",), (("one",),)), '
        "rows=((given,),))",
        "def f(given):\n    return replace(Insert('access_requests', ('outcome',), (('one',),)), "
        "**given)",
        'WORD = "one"\ndef g(given):\n    global WORD\n    WORD = given\n' + INSERT.format("WORD"),
        'WORD = "one"\nif KINDS:\n    WORD = open("x").read()\n' + INSERT.format("WORD"),
        'NAMES = ["one"]\ndef g(given):\n    NAMES.append(given)\n'
        "def f(kind):\n    if kind not in NAMES:\n        raise ValueError\n"
        '    return Insert("access_requests", ("outcome",), ((kind,),))',
        'def f(given):\n    rows = [("one",)]\n    rows[0] = (given,)\n'
        '    return Insert("access_requests", ("outcome",), rows)',
        'def f(given):\n    rows = [("one",)]\n    other = rows\n    other.append((given,))\n'
        '    return Insert("access_requests", ("outcome",), rows)',
        'def f(given):\n    row = {"outcome": "one"}\n    other = row\n'
        '    other["outcome"] = given\n'
        '    return Insert("access_requests", tuple(row), (tuple(row.values()),))',
        'def fill(row, given):\n    row["outcome"] = given\n'
        'def f(given):\n    row = {"outcome": "one"}\n    fill(row, given)\n'
        '    return Insert("access_requests", tuple(row), (tuple(row.values()),))',
        'def f(given):\n    row = {"outcome": "one"}\n    given.fill(row)\n'
        '    return Insert("access_requests", tuple(row), (tuple(row.values()),))',
        'def f(given):\n    row = {"outcome": "one"}\n    row |= given\n'
        '    return Insert("access_requests", tuple(row), (tuple(row.values()),))',
        'def f(db, kind):\n    db.commit(Insert("access_requests", ("outcome",), ((kind,),)))\n'
        "    if kind not in KINDS:\n        raise ValueError",
        "def f(db, kind):\n    if kind not in KINDS:\n"
        '        db.commit(Insert("access_requests", ("outcome",), ((kind,),)))\n'
        "        raise ValueError",
        "def f(db, kind):\n    if kind not in KINDS:\n        if db:\n"
        '            return Insert("access_requests", ("outcome",), ((kind,),))\n'
        "        raise ValueError",
        "def f(given):\n" + INSERT.format("given.isoformat()").split("\n")[1],
        "def f(given):\n" + INSERT.format("given.hexdigest()").split("\n")[1],
        "def told(wrapped):\n    return input\n@told\ndef made():\n    return 'one'\n"
        + INSERT.format("made()"),
        # A name of the row's own place, not of the statement's.
        'CELLS = (WORD,)\nWORD = input()\ndef f(db):\n    WORD = "one"\n'
        f'    db.all("UPDATE {SET}", CELLS)\n    return WORD',
    ],
)  # fmt: skip
def test_a_value_changed_where_the_reader_does_not_follow_is_not_proved(
    monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    assert FIELD not in _proved(monkeypatch, source)


@pytest.mark.parametrize(
    "change, said",
    [
        (lambda text: text["holds"].append("users.unknown"), "unknown field"),
        (lambda text: text["holds"].append("users.name"), "classified twice"),
        (lambda text: text["holds"].append("decisions.cost_usd"), "a number"),
        (
            lambda text: text["holds"].append(next(iter(text["reviewed"][0]["fields"]))),
            "two answers",
        ),
        (
            lambda text: text["reviewed"].append(
                {"shape": "id", "why": "x", "fields": dict(text["reviewed"][0]["fields"])}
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
        classes.classify(text, lifetime.checked(data), origin.proved(), origin.code)


def test_a_field_nobody_proved_or_reviewed_could_hold_text() -> None:
    """Taking a review away, or a proof, never leaves a field among those that cannot."""
    data = lifetime.read()
    rules, source = lifetime.checked(data), origin.proved()
    found = classes.classify({"holds": [], "reviewed": []}, rules, {}, origin.code)
    assert {h.text for key, h in found.items() if rules[key].check != "number"} == {"could"}
    key = next(iter(source))
    left = {each: kinds for each, kinds in source.items() if each != key}
    assert classes.classify(data["text"], rules, left, origin.code)[key].text == "could"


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
    assert sum(map(len, by_shape.values())) == REVIEWED


def test_every_review_is_of_the_code_as_it_is() -> None:
    """A failure names the fields: read their writers, then `python -m
    tests.support.data_lifetime_text --read FIELD...`."""
    stale = [
        name
        for each in lifetime.read()["text"]["reviewed"]
        for name in each["fields"]
        if classes.classified()[_key(name)].text != "cannot"
    ]
    assert not stale


AUDIT = "mendari.core.audit."


@pytest.mark.parametrize(
    "field, module, old, new, changed",
    [
        # The whole input in a word's column, put there by what `through` names.
        ("decisions.held_from", AUDIT + "_decisions", "result.held_from.value",
         "str(dict(inputs))", True),
        # A sentence beside the time, in the writer itself.
        ("audit_checkpoints.created_at", AUDIT + "_verify", '"created_at": _now()}',
         '"created_at": f"seen at {_now()}"}', True),
        # A list of columns the writer names.
        ("decisions.held_from", AUDIT + "_write", '    "held_from",\n', "", True),
        ("decisions.held_from", AUDIT + "_decisions", "held_from = None if",
         "# A comment.\n        held_from = None if", False),
        ("hub_sites.status", AUDIT + "_decisions", "result.held_from.value", "None", False),
    ],
)  # fmt: skip
def test_a_review_ends_when_the_code_it_read_changes(
    monkeypatch: pytest.MonkeyPatch, field: str, module: str, old: str, new: str, changed: bool
) -> None:
    data = lifetime.read()
    rules, source = lifetime.checked(data), origin.proved()
    text = origin.modules()[module].text
    assert text.count(old) == 1
    edited = {**origin.modules(), module: origin.module(module, text.replace(old, new))}
    monkeypatch.setattr(origin, "modules", lambda: edited)
    origin._parts.cache_clear()
    origin._code.cache_clear()
    try:
        held = classes.classify(data["text"], rules, source, origin.code)
    finally:
        origin._parts.cache_clear()
        origin._code.cache_clear()
    assert held[_key(field)].text == ("could" if changed else "cannot")


def test_a_review_names_code_that_is_there() -> None:
    with pytest.raises(ValueError, match="no code named"):
        origin.code(("decisions", "held_from"), ["mendari.core.audit._decisions.gone"])


def test_bytes_are_said_of_a_binary_column_alone() -> None:
    data = lifetime.read()
    rules, texts = lifetime.checked(data), [".".join(k) for k in origin._writers()]
    (kept,) = [each for each in data["text"]["reviewed"] if each["shape"] == "bytes"]
    for name in ("users.name", "notes.sealed", "audit_events.payload", "store_versions.pulled"):
        assert name in texts
        text = copy.deepcopy(data["text"])
        text["holds"] = [each for each in text["holds"] if each != name]
        text["reviewed"][data["text"]["reviewed"].index(kept)]["fields"][name] = {"code": "0" * 12}
        with pytest.raises(ValueError, match=f"{name} is TEXT, which is not bytes"):
            classes.classify(text, rules, origin.proved(), origin.code)


def test_a_constant_s_field_takes_one_word_and_no_sentence() -> None:
    constants = [k for k, h in classes.classified().items() if h.shapes == {"constant"}]
    constants = [k for k in constants if classes.classified()[k].by != "type"]
    assert len(constants) == 11
    for table, column in constants:
        classes.check_shape(table, column, "pending")
        for words in ("Patient reports chest pain since Monday", "", "a: b", b"pending"):
            with pytest.raises(ValueError, match="said to hold none"):
                classes.check_shape(table, column, words)


@pytest.mark.parametrize(
    "value",
    ["x" * 32, b"", b"Patient Smith, chest pain since!", b"\x00" * 31, "\x00" * 32],
)
def test_a_hash_s_field_takes_no_text(value: Any) -> None:
    classes.check_shape("log_leaves", "nonce", b"\x00" * 16)
    classes.check_shape("log_tiles", "hashes", b"{" + b"\x01" * 63)
    with pytest.raises(ValueError, match=r"text in log_leaves\.nonce"):
        classes.check_shape("log_leaves", "nonce", value)


@pytest.mark.parametrize("start", [b"{", b"[", b" {"])
def test_random_bytes_are_never_read_as_json(start: bytes) -> None:
    """One nonce in a hundred or so begins as JSON does. It is searched as the bytes it is."""
    for field in ("log_leaves.nonce", "log_heads.root", "log_tiles.hashes", "hub_log_walked.mac"):
        value = start + b"\x01" * 12 + b"zz" + b"\xff" * 16
        assert locations({field: [value]}, {"m": "zz", "n": "absent"}) == {"m": [field]}
    with pytest.raises(ValueError, match=r"unreadable content in log_leaves\.introduction"):
        locations({"log_leaves.introduction": [start + b"\x01" * 31]}, {"m": "zz"})


def test_the_reader_looks_at_this_package() -> None:
    assert origin.SOURCE.samefile(Path(__file__).resolve().parents[1] / "src")
    assert len(origin.sites()) > 400
