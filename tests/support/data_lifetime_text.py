# SPDX-License-Identifier: Apache-2.0
"""Which columns hold text a person wrote, which could, and which cannot.

A column cannot hold text only where its SQL type says so, the package's source proves it
(`data_lifetime_origin.py`) or a person read its writers (`text.reviewed` in the contract, with
why). Any other could, a new column first. A review holds for the code that was read: each
column's entry has the hash of its writers and of the functions it names besides, and once any
of them changes the column is one that could until somebody looks again. Code that a review does
not name (a caller further away) is not watched. A stored value that is not of the shape its
column is held to fails the inspection that meets it (`check_shape`).

    uv run python -m tests.support.data_lifetime_text                  # the reviews to make again
    uv run python -m tests.support.data_lifetime_text --read FIELD...  # record them, once made"""

from __future__ import annotations

import functools
import re
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Literal

from tests.support import data_lifetime as lifetime

Kinds = frozenset[str]
Answer = Literal["holds", "could", "cannot"]
_WORD = r"[A-Za-z]+([_-][A-Za-z]+){0,4}"
# What a value of each shape looks like. A lone word, the code's own constant included, is
# matched to nothing more than one: what the code lists is held by the proof or the review, not
# here. `bytes` is not among them: it is no text at all (`_random`).
SHAPES = {
    "time": re.compile(r"\d{4}-\d\d-\d\d(T\d\d:\d\d:\d\d(\.\d{1,6})?(Z|[+-]\d\d:\d\d))?"),
    "day": re.compile(r"\d{4}-\d\d-\d\d"),
    "digest": re.compile(r"(sha256:)?[0-9a-f]{64}"),
    "id": re.compile(
        r"(user:|ed25519:|ohs_|hmac-sha256:)?[0-9a-f]{12,64}"
        r"|[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}"
    ),
    "kind": re.compile(r"[a-z_]+(\.[a-z_]+)+"),
    "word": re.compile(_WORD),
    "constant": re.compile(_WORD),
    "number": re.compile(r"-?\d{1,19}"),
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
    from tests.support.data_lifetime_origin import code, proved

    data = lifetime.read()
    return classify(data["text"], lifetime.checked(data), proved(), code)


def classify(
    text: Mapping[str, Any],
    rules: Mapping[lifetime.Key, lifetime.Rule],
    source: Mapping[lifetime.Key, Kinds],
    code: Callable[[lifetime.Key, list[str]], str],
) -> dict[lifetime.Key, Held]:
    def key(name: str) -> lifetime.Key:
        table, _, column = name.partition(".")
        if (table, column) not in rules:
            raise ValueError(f"unknown field {name}")
        return table, column

    holds = [key(name) for name in text["holds"]]
    reviewed = [
        (key(name), (each["shape"], read))
        for each in text["reviewed"]
        for name, read in each["fields"].items()
    ]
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
            shape, read = shapes[each]
            if (shape == "bytes") != (rule.column.sql == "BLOB"):
                raise ValueError(f"{'.'.join(each)} is {rule.column.sql}, which is not {shape}")
            if read["code"] == code(each, read.get("through", [])):
                found[each] = Held("cannot", frozenset({shape}), "review")
            else:
                found[each] = Held("could", frozenset(), "nothing")
        else:
            found[each] = Held("could", frozenset(), "nothing")
    return found


def literal(field: str) -> bool:
    """Whether a field holds hashes or random bytes alone, which are no encoding of anything:
    one that starts with `{` by chance is not JSON."""
    table, _, column = field.partition(".")
    held = classified().get((table, column))
    return held is not None and held.shapes == {"bytes"}


def _random(value: Any) -> bool:
    """Whether a value is bytes of a hash's or a nonce's width, one or several, and not a text
    in disguise. Sixteen random bytes read as printable text once in ten million."""
    if not isinstance(value, bytes) or not value or len(value) % 16:
        return False
    try:
        return not value.decode().isprintable()
    except UnicodeDecodeError:
        return True


def check_shape(table: str, column: str, value: Any) -> None:
    """Refuse a stored value that is not what its column is said to be held to."""
    held = classified()[table, column]
    if held.text != "cannot" or held.by == "type":
        return  # a number is checked by its type (`data_lifetime_scan.opened`)
    if held.shapes == {"bytes"}:
        fits = _random(value)
    else:
        spelled = str(value) if isinstance(value, str | int) else ""
        if "constant" in held.shapes:  # the code's own word, alone or as a prefix
            spelled = re.sub(r"^[a-z0-9_]+:", "", spelled)
        fits = any(SHAPES[shape].fullmatch(spelled) for shape in held.shapes)
    if not fits:
        raise ValueError(f"text in {table}.{column}, which is said to hold none")


def main(arguments: list[str]) -> int:
    from tests.support.data_lifetime_origin import code, rests_on

    path = lifetime.CONTRACTS / "data_lifetime.json"
    data, text = lifetime.read(), path.read_text(encoding="utf-8")
    reads = {
        name: read for each in data["text"]["reviewed"] for name, read in each["fields"].items()
    }
    chosen = arguments[1:] if arguments[:1] == ["--read"] else []
    if (arguments and not chosen) or not reads.keys() >= set(chosen):
        print("--read takes the reviewed fields whose writers you have just read")
        return 2
    stale = 0
    for name, read in sorted(reads.items()):
        table, _, column = name.partition(".")
        now = code((table, column), read.get("through", []))
        if name in chosen:
            text, count = re.subn(
                rf'("{re.escape(name)}": {{"code": ")[0-9a-f]{{12}}', rf"\g<1>{now}", text
            )
            assert count == 1, name
        elif read["code"] != now:
            stale += 1
            parts = ", ".join(rests_on((table, column), read.get("through", [])))
            print(f"{name}: read again {parts}")
    if chosen:
        path.write_text(text, encoding="utf-8")
    return 1 if stale else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
