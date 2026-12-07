# SPDX-License-Identifier: Apache-2.0
"""How deep the JSON someone else sends may nest, and what is shown of what was kept deeper.

Whatever takes JSON from outside takes it nested at most `MAX_DEPTH` deep, objects and lists
inside each other: a request's body as it is read (`server/guard.py` `BodyCap`), a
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

import codecs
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
# Up to the next bracket outside a string, and that bracket: a string is read to its closing
# quote or the text's end in one pass, nothing tried twice (possessive), so no text makes it slow.
_TO_BRACKET = re.compile(r'(?:[^"\[\]{}]++|"(?:[^"\\]++|\\[\s\S])*+"?)*+([\[\]{}])')
_OPENS, _CLOSES = b"[{", b"]}"
# What may stand before a JSON value: a byte order mark (UTF-8's three bytes), white space.
_BEFORE_JSON = b"\xef\xbb\xbf \t\n\r"
# All of a JSON text that says how deep it nests: its quotes and its brackets.
_NOT_MARKS = bytes(set(range(256)) - set(b'"' + _OPENS + _CLOSES))
# An opening bracket as +1 and a closing one as -1 (a byte read as signed).
_STEPS = bytes.maketrans(_OPENS + _CLOSES, b"\x01\x01\xff\xff")
_AT_A_TIME = 1 << 16  # bytes looked at at a time: what a count keeps in memory beside the text
_TELLS_ENCODING = 4  # the first bytes Python's parser tells a text's encoding from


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
    """Whether a JSON text nests more than `limit` deep, told without parsing it (`TextDepth`,
    given the text whole). A text with no more than `limit` opening brackets in all is answered
    at once, by two counts."""
    if isinstance(text, bytes):
        return TextDepth(limit).fed(text, last=True)
    data = text.encode("utf-8", "surrogatepass")  # its characters: no encoding to tell
    if data.count(b"[") + data.count(b"{") <= limit:
        return False
    return TextDepth(limit)._told(data, last=True)


class TextDepth:
    """How deep a JSON text nests, told as its bytes come, a part at a time, without parsing it
    and without keeping it: `fed(part)` says whether the text, as far as it has come, nests
    more than `limit` deep. Its brackets outside its strings are counted, as a parser would open
    and close them, so the answer is there at the part that takes the text past the bound, and
    whoever reads the text can stop reading it there (`server/guard.py` `BodyCap`). Once past
    the bound a text stays past it.

    Bytes are read as Python's parser reads them: UTF-8, or the UTF-16 or UTF-32 it detects
    from a text's first bytes, each read as it comes. What is not text, as far as it has come,
    is not JSON and never too deep (an archive sent raw, or a part of one, whatever its bytes
    look like), and neither is a text that does not begin as an object or a list does (a form,
    a line of words: a deep value begins with its own bracket).

    What it costs is a few passes over each part, none of them a parse, `_AT_A_TIME` bytes at
    a time, so that 2 MiB are beside the text at most, whatever its size. Measured (2026-12-05,
    at a load of 9 on ten cores): 4 MiB of nothing but brackets is told in 51 ms where its
    parser takes 50 to 94, and 4 MiB of records in 26 ms where it takes 34
    (`tests/test_nesting.py` holds a bound of time and of memory)."""

    def __init__(self, limit: int = MAX_DEPTH) -> None:
        self._limit = limit
        self._first: list[bytes] | None = []  # its first bytes, until they tell its encoding
        self._other: codecs.IncrementalDecoder | None = None  # a text that is not UTF-8: its reader
        self._utf8 = codecs.getincrementaldecoder("utf-8")("surrogatepass")
        self._began = False  # whether its first character has come
        self._looking = True  # False: nothing that comes can make it too deep
        self._escape = b""  # a backslash the bytes so far end on: it escapes what comes next
        self._depth = 0
        self._in_string = False
        self._past = False

    def fed(self, part: bytes, last: bool = False) -> bool:
        """Whether the text nests past the limit, now that `part` has come too (`last`: it is
        the text's last part, which tells a text that ends in the middle of a character)."""
        if self._past or not self._looking:
            return self._past
        if self._first is not None:
            part = b"".join([*self._first, part])
            if len(part) < _TELLS_ENCODING and not last:
                self._first = [part]
                return False
            self._first = None
            if last and part.count(b"[") + part.count(b"{") <= self._limit:
                self._looking = False  # the text whole, with too few brackets to be too deep
                return False
            encoding = json.detect_encoding(part)
            if not encoding.startswith("utf-8"):
                self._other = codecs.getincrementaldecoder(encoding)("surrogatepass")
        if self._other is not None:
            try:  # as its parser reads it, and counted as the UTF-8 of that
                part = self._other.decode(part, final=last).encode("utf-8", "surrogatepass")
            except UnicodeDecodeError:
                self._looking = False
                return False
        self._past = self._told(part, last)
        return self._past

    def _told(self, part: bytes, last: bool) -> bool:
        """Whether these bytes of UTF-8, the text's next, take it past the limit."""
        try:
            for at in range(0, len(part), _AT_A_TIME):
                self._utf8.decode(part[at : at + _AT_A_TIME])
            self._utf8.decode(b"", final=last)
        except UnicodeDecodeError:
            self._looking = False  # not text: not JSON, and its reader says so
            return False
        if not self._began:
            part = part.lstrip(_BEFORE_JSON)
            if not part:
                return False
            self._began = True
            if part[:1] not in (b"[", b"{"):
                self._looking = False
                return False
        return any(
            self._opened_past(part[at : at + _AT_A_TIME]) for at in range(0, len(part), _AT_A_TIME)
        )

    def _opened_past(self, data: bytes) -> bool:
        """Whether the brackets these bytes open outside a string take the depth past the
        limit; if not, the depth and the string they leave the text in are kept."""
        data = self._escape + data
        # A backslash the bytes end on escapes what comes next: it waits for it. (An even
        # number of them at the end is pairs, each a backslash that escapes nothing.)
        self._escape = b"\\" if (len(data) - len(data.rstrip(b"\\"))) % 2 else b""
        data = data[: len(data) - len(self._escape)]
        # A quote after a backslash ends no string: it is written over, and so is each pair of
        # backslashes. Every quote left opens or closes a string, and a bracket between an
        # opening one and its closing one is text.
        marks = data.replace(b"\\\\", b"  ").replace(b'\\"', b"  ").translate(None, _NOT_MARKS)
        parts = marks.split(b'"')
        steps = b"".join(parts[1::2] if self._in_string else parts[0::2]).translate(_STEPS)
        if self._depth + max(accumulate(memoryview(steps).cast("b")), default=0) > self._limit:
            return True
        self._depth += steps.count(b"\x01") - steps.count(b"\xff")
        self._in_string ^= len(parts) % 2 == 0  # an odd number of quotes: a string left open
        return False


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
    depth, copied, cut, at = 0, 0, -1, -1
    # Each match runs on from where the last one ended, past the strings between: `finditer`
    # would look again one character on, inside a string, after the first text with no bracket
    # outside one (a top-level string, "[[}").
    while (found := _TO_BRACKET.match(text, at + 1)) is not None:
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
