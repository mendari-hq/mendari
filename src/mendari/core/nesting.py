# SPDX-License-Identifier: Apache-2.0
"""How deep the JSON someone else sends may nest, and what is shown of what was kept deeper.

Whatever takes JSON from outside takes it nested at most `MAX_DEPTH` deep, objects and lists
inside each other: a request's body before its route runs (`server/guard.py` `BodyCap`), a
decision's input before anything is decided or kept (`core/decision.py`, for every agent), a
dataset's cases as they are read (`evals/harness.py`). Past it the answer is a refusal in words,
and nothing of the value is kept.

Why a bound at all: every reader and writer of JSON has a depth of its own, and they differ.
Python's parser reads some 10,000 levels on one interpreter and 1,000 on another; the serializer
that writes the API's answers stops at 255. So an input nested 400 deep was decided, recorded
with its input, and from then on every read that rendered the record answered 500: the trail of
every caller, broken by one request. A bound below every one of them, at the door, means no part
of Mendari meets a value another part cannot carry.

Why 64: what real inputs need, measured (2026-12-05), with room. The inputs of the 1,752 cases
in the datasets of the demo agent, the fixture agents and the template nest 2 or 3 deep; a
chart fixture's record as a CDS Hooks request or a `$decide`, 12; the deepest of HL7's 5,309 R4
examples 22 (a bundle of value sets; of a patient's data, a questionnaire's answers, 21; six
are deeper than 16), which inside a bundle inside a CDS Hooks request or a `$decide` is 27 at
most. 64 is more than twice that, and a quarter of what the weakest renderer takes. (An agent
on the bounded engine reads less: 32 values deep, `core/origin.py`, as before, a refusal its
decision records.)

A database may hold a record from before the bound. Such a value is shown down to the bound,
and each object or list past it as the text `NOT_SHOWN` (`loads`, `shown`): the record reads,
its hash is still the one of what was kept, and nothing renders more than `MAX_DEPTH` levels.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from itertools import accumulate
from typing import Any

MAX_DEPTH = 64
# What a refusal says of a value past the bound, after naming it ("the input", "a request body").
TOO_DEEP = f"nests more than {MAX_DEPTH} deep (objects and lists inside each other)"
# What stands where a kept value nests past the bound, when it is shown.
NOT_SHOWN = f"(nested more than {MAX_DEPTH} deep: not shown)"
_CONTAINERS = (Mapping, list, tuple)
# A JSON string, to its closing quote or the text's end, in one pass: nothing is tried twice
# (possessive), so no text makes it slow.
_STRING = re.compile(r'"(?:[^"\\]++|\\[\s\S])*+"?')
# Up to the next bracket outside a string, and that bracket.
_TO_BRACKET = re.compile(r'(?:[^"\[\]{}]++|"(?:[^"\\]++|\\[\s\S])*+"?)*+([\[\]{}])')
_OPENS, _CLOSES = b"[{", b"]}"
_BEFORE_JSON = "\ufeff \t\n\r"  # what may stand before a JSON value: a byte order mark, white space
# An opening bracket as +1 and a closing one as -1 (a byte read as signed), nothing else kept.
_STEPS = bytes.maketrans(_OPENS + _CLOSES, b"\x01\x01\xff\xff")
_NOT_BRACKETS = bytes(set(range(256)) - set(_OPENS + _CLOSES))


def too_deep(value: Any, limit: int = MAX_DEPTH) -> bool:
    """Whether objects and lists sit more than `limit` deep inside each other in `value` (an
    object alone is 1). Walked a level at a time, without recursion, and no further than the
    first level past the limit."""
    level = [value] if isinstance(value, _CONTAINERS) else []
    for _ in range(limit):
        if not level:
            return False
        level = [
            child
            for item in level
            for child in (item.values() if isinstance(item, Mapping) else item)
            if isinstance(child, _CONTAINERS)
        ]
    return bool(level)


def text_too_deep(text: str | bytes, limit: int = MAX_DEPTH) -> bool:
    """Whether a JSON text nests more than `limit` deep, told without parsing it: its brackets
    outside its strings are counted, as a parser would open and close them. Bytes are read as
    Python's parser reads them (UTF-8, or the UTF-16 or UTF-32 it detects); what is not text is
    not JSON, and not too deep, and neither is a text that does not begin as an object or a
    list does (a form, a line of words: a deep value begins with its own bracket). A text with
    no more than `limit` opening brackets in all is answered at once: every other cost is for
    a text that could be too deep."""
    if isinstance(text, bytes):
        if text.count(b"[") + text.count(b"{") <= limit:
            return False
        try:
            text = text.decode(json.detect_encoding(text), "surrogatepass")
        except UnicodeDecodeError:
            return False
    elif text.count("[") + text.count("{") <= limit:
        return False
    if text.lstrip(_BEFORE_JSON)[:1] not in ("[", "{"):
        return False
    bare = _STRING.sub("", text).encode("ascii", "ignore")
    steps = bare.translate(_STEPS, _NOT_BRACKETS)
    return max(accumulate(memoryview(steps).cast("b")), default=0) > limit


def shown(value: Any, limit: int = MAX_DEPTH) -> Any:
    """`value` as every renderer takes it: itself when it nests within `limit`, else a copy in
    which each object and list past the limit is the text `NOT_SHOWN`. For what a store kept
    before the bound: a value given now is refused at the door (module docstring)."""
    if not too_deep(value, limit):
        return value
    root: Any = {} if isinstance(value, Mapping) else []
    pending = [(value, root, 1)]
    while pending:
        source, target, depth = pending.pop()
        named = isinstance(source, Mapping)
        for key, child in source.items() if named else enumerate(source):
            if not isinstance(child, _CONTAINERS):
                made = child
            elif depth >= limit:
                made = NOT_SHOWN
            else:
                made = {} if isinstance(child, Mapping) else []
                pending.append((child, made, depth + 1))
            if named:
                target[key] = made
            else:
                target.append(made)
    return root


def shallow_text(text: str, limit: int = MAX_DEPTH) -> str:
    """A JSON text with each object and list past `limit` written as the text `NOT_SHOWN`, the
    rest as it was: what `shown` makes of the value, made of the text, for one nested deeper
    than this interpreter's parser reads."""
    if text.count("[") + text.count("{") <= limit:
        return text
    marker = json.dumps(NOT_SHOWN)
    kept: list[str] = []
    depth, copied, cut = 0, 0, -1
    for found in _TO_BRACKET.finditer(text):
        at = found.end() - 1
        if text[at] in "[{":
            depth += 1
            if depth == limit + 1:
                cut = at
        else:
            if depth == limit + 1:
                kept += [text[copied:cut], marker]
                copied, cut = at + 1, -1
            depth -= 1
    if not kept:
        return text
    return "".join([*kept, text[copied:]])


def loads(text: str, limit: int = MAX_DEPTH) -> Any:
    """A JSON text a store kept, as a value every renderer takes (`shown`), whatever its depth:
    one nested deeper than this interpreter's parser reads is cut as a text first
    (`shallow_text`). A text with no more than `limit` opening brackets, as nearly every kept
    one, is parsed and nothing else."""
    if text.count("[") + text.count("{") <= limit:
        return json.loads(text)
    try:
        return shown(json.loads(text), limit)
    except RecursionError:
        return json.loads(shallow_text(text, limit))
