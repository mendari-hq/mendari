# SPDX-License-Identifier: Apache-2.0
"""Which columns hold text a person wrote, which could, and which cannot.

A column cannot hold text only where its SQL type says so, the package's source proves it
(`data_lifetime_origin.py`) or a person read its writers (`text.reviewed` in the contract, with
why). Any other could: a new column, or one whose writer changed, counts as one that could until
somebody looks. A stored value that is not of the shape its column is held to fails the
inspection that meets it (`check_shape`)."""

from __future__ import annotations

import functools
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

from tests.support import data_lifetime as lifetime

Kinds = frozenset[str]
Answer = Literal["holds", "could", "cannot"]
# What a value of each shape looks like. A lone word is matched to nothing more than one: what
# the code lists is held by the proof or the review, not here.
SHAPES = {
    "time": re.compile(r"\d{4}-\d\d-\d\d(T\d\d:\d\d:\d\d(\.\d{1,6})?(Z|[+-]\d\d:\d\d))?"),
    "day": re.compile(r"\d{4}-\d\d-\d\d"),
    "digest": re.compile(r"(sha256:)?[0-9a-f]{64}"),
    "id": re.compile(
        r"(user:|ed25519:|ohs_|hmac-sha256:)?[0-9a-f]{12,64}"
        r"|[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}"
    ),
    "kind": re.compile(r"[a-z_]+(\.[a-z_]+)+"),
    "word": re.compile(r"[A-Za-z]+([_-][A-Za-z]+){0,4}"),
}


@dataclass(frozen=True)
class Held:
    """Whether a column can hold text, the shapes it is held to where it cannot, and what says
    so: its SQL type, the source, a review, or nothing (then it could)."""

    text: Answer
    shapes: Kinds
    by: Literal["type", "source", "review", "nothing"]


@functools.cache
def classified() -> dict[lifetime.Key, Held]:
    """Every column of both stores, each once."""
    # Here: the source reader reads statements with the recorder, which reads with the inspector,
    # which checks shapes with this module.
    from tests.support.data_lifetime_origin import proved

    data = lifetime.read()
    return classify(data["text"], lifetime.checked(data), proved())


def classify(
    text: Mapping[str, Any],
    rules: Mapping[lifetime.Key, lifetime.Rule],
    source: Mapping[lifetime.Key, Kinds],
) -> dict[lifetime.Key, Held]:
    def key(name: str) -> lifetime.Key:
        table, _, column = name.partition(".")
        if (table, column) not in rules:
            raise ValueError(f"unknown field {name}")
        return table, column

    holds = [key(name) for name in text["holds"]]
    reviewed = [(key(name), each["shape"]) for each in text["reviewed"] for name in each["fields"]]
    shapes = dict(reviewed)
    if len(set(holds)) != len(holds) or len(shapes) != len(reviewed):
        raise ValueError("a field classified twice")
    found = {}
    for each, rule in rules.items():
        answers = [each in holds, each in shapes, each in source]
        if rule.check == "number":
            if any(answers[:2]):
                raise ValueError(f"a number classified by hand: {'.'.join(each)}")
            found[each] = Held("cannot", frozenset({"number"}), "type")
        elif sum(answers) > 1:
            raise ValueError(f"two answers for {'.'.join(each)}")
        elif each in holds:
            found[each] = Held("holds", frozenset(), "review")
        elif each in source:
            found[each] = Held("cannot", source[each], "source")
        elif each in shapes:
            found[each] = Held("cannot", frozenset({shapes[each]}), "review")
        else:
            found[each] = Held("could", frozenset(), "nothing")
    return found


def check_shape(table: str, column: str, value: Any) -> None:
    """Refuse a stored value that is not what its column is said to be held to."""
    held = classified()[table, column]
    known = [SHAPES[shape] for shape in held.shapes if shape in SHAPES]
    if held.text != "cannot" or not known:
        return  # a number is checked by its type, and hashes as bytes have no shape to check
    spelled = isinstance(value, str) and value
    if spelled and "constant" in held.shapes:  # the code's own word, alone or as a prefix
        known.append(SHAPES["word"])
        spelled = re.sub(r"^[a-z0-9_]+:", "", value)
    if not spelled or not any(shape.fullmatch(spelled) for shape in known):
        raise ValueError(f"text in {table}.{column}, which is said to hold none")
