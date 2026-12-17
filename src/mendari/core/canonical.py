# SPDX-License-Identifier: Apache-2.0
"""Canonical JSON: the one text a value is hashed, sealed and kept as.

Keys are sorted, with no spaces. What is hashed is what is kept, and what is kept reads back with
every key a string, so the keys are sorted as the strings JSON writes: a Python caller's
`{10: ..., 9: ...}` is hashed, sealed and kept as the `{"10": ..., "9": ...}` it reads back as.
A record's digest (`core/audit/`), an input's hash and what is sealed of it (`core/phi.py`,
`core/decision.py`) all take this text, so a genuine record always verifies, and an input hash
recomputed from the input read back is the one recorded (AC-09).
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from typing import Any


def canonical(value: Any) -> str:
    """`value` as canonical JSON (`json_keyed`, keys sorted, no spaces). A `ValueError` for a
    mapping with two keys that write alike (`1` and `"1"`)."""
    return json.dumps(json_keyed(value), sort_keys=True, separators=(",", ":"), default=str)


def text_keyed(value: Any) -> str:
    """`canonical(value)` for a value whose every key is a string and that holds no cycle, by
    construction: one JSON parsed, or one built here of literal keys. It is not walked to find
    out (`json_keyed`), which costs as much as writing it, nor its containers kept to find a
    cycle. A key of another kind is written as JSON writes it, in the order of its kind's own
    sort, and the text is then not `canonical`'s; a cycle is a `RecursionError`."""
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), default=str, check_circular=False
    )


def json_keyed(value: Any) -> Any:
    """`value` itself when every key in it is a string (all but a Python caller's input), else a
    copy with each key as JSON writes it (`10` as `"10"`, `True` as `"true"`). Two keys that
    write alike (`1` and `"1"`) are refused: JSON keeps only one of them, so what was hashed
    would not be what is kept."""
    if not _odd_keys(value):
        return value
    return _rekeyed(value)


def _odd_keys(value: Any) -> bool:
    """Whether a key anywhere in `value` (its dicts, lists and tuples, as JSON writes them) is
    not a string. Walked without recursion: a record kept before inputs were bounded in depth
    can nest as deep as JSON's own writer goes."""
    containers = [value] if isinstance(value, _CONTAINERS) else []
    while containers:
        found = containers.pop()
        items: Iterable[Any] = found
        if isinstance(found, dict):
            for key in found:
                if type(key) is not str:
                    return True
            items = found.values()
        for item in items:
            if isinstance(item, _CONTAINERS):
                containers.append(item)
    return False


_CONTAINERS = (dict, list, tuple)  # what JSON writes as an object or an array


def _rekeyed(value: Any) -> Any:
    if isinstance(value, dict):
        rekeyed = {_json_key(key): _rekeyed(item) for key, item in value.items()}
        if len(rekeyed) != len(value):
            raise ValueError('two keys of a mapping write as the same JSON key (1 and "1")')
        return rekeyed
    if isinstance(value, list | tuple):
        return [_rekeyed(item) for item in value]
    return value


def _json_key(key: Any) -> str:
    """A key as JSON writes it (a `TypeError` for one it does not write)."""
    if type(key) is str:
        return key
    (written,) = json.loads(json.dumps({key: None}))
    return str(written)
