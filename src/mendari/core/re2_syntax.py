# SPDX-License-Identifier: Apache-2.0
r"""The patterns of an agent on the bounded engine, written in Python's `re` syntax, rewritten
for RE2.

An agent author writes `re` patterns (the spec, the guide and every maintained agent use them).
The patterns of an agent the deployment does not own (one from a registry or a store that is
not a bundled agent of this release: `Agent.bounded`) run on RE2 (`core/patterns.py`),
which never backtracks.
`translate` parses a pattern the way `re` does (`re._parser`, the same parse `re.compile`
makes) and writes out an RE2 pattern that matches the same text, spelling out what `re` means
where RE2 would read the same characters differently:

- `\w`, `\d` and `\s` (and `\W`, `\D`, `\S`) are `re`'s Unicode classes, listed from this
  Python's own tables (RE2's are ASCII only); with `(?a)` they are ASCII, as in `re`.
- With case ignored, every character, class and `.` is written out as the characters `re`
  itself matches there (found by asking `re`, for every character case can relate to another),
  and RE2 folds no case: `ı`, `İ`, `I` and `i` match each other as in `re`, and `\W` never
  matches `ι` (RE2 would fold the class's U+0345 into it). With `(?a)`, as `re`, ASCII only.
- `\b` and `\B` next to a character the pattern names are written with RE2's own `\b` and
  `\B`, which see only ASCII letters, digits and `_` as word characters *in the text*. Each is
  moved into the character on one side of it and written for each kind of character that one
  may be, so it is read as `re` reads it; the character on the other side is read as RE2 reads
  it, which is right unless it is a letter or digit outside ASCII. The boundary is moved so
  that the other side is one where the pattern allows no such letter or digit (`\w\b\s`, into
  the `\w`), when it can be; where the pattern allows one on both sides, such a letter or
  digit on the other side does not continue the word. Just outside the match: `\bpie` also
  matches in "épie", `\bma\b` inside "mañana", and next to letters outside ASCII the pattern
  names, `\bрак\b` inside "практика" (`re` matches none of them). Inside it: `\w\B\D` does not
  match "ñÉ" and `é\Bé` not "éé" (`re` matches both). A boundary next to something that may
  match nothing (`\b\w*`) is RE2's ASCII one.
- `$` is `re`'s: the end of the text, or before a newline that ends it (RE2 cannot stop before
  that newline, so its `$` takes it: the same where nothing follows the `$` in a match, and one
  that more may follow is refused, below); `\Z` is the end only; `a{,3}` is `a{0,3}` (RE2 reads
  it as text).
- A count above 1,000 (RE2's largest) is split into counts of at most 1,000 one after another,
  which match the same texts. Counts nested inside each other may multiply to at most 1,000:
  RE2 refuses `(?:a{1,50}){1,50}`.
- A lone surrogate (U+D800 to U+DFFF) is matched by nothing: a text holding one has it
  replaced with U+FFFD before a pattern runs (`core/patterns.py`).

What RE2 cannot run is refused with what to write instead (`Unsupported`): lookahead and
lookbehind, back references, conditional groups, atomic groups and possessive quantifiers, and a
`$` (not multi-line) with more of the pattern after it (`pain$\W` finds "pain\n" in `re`). So
is what it would run otherwise than `re` reads it: a `\B` where the text may be empty (`re`
finds none in an empty text before Python 3.14, RE2 does), and a class that `(?a:...)` makes
match more than in Unicode (`(?a:\S)`, which `re`'s own search reads as Unicode where a pattern
begins with it, and its match as ASCII). A negatable rule's pattern (of an agent with negation
cues), whose matches are read one after another, is held to more (`each_match`): every match
`re` finds, RE2 starts at the same place.

`size` is how much of RE2's work a pattern can make on each character of a text
(`core/caps.py` caps a bounded agent's total). `copies` is how many parts a pattern is written
out as, anchors and boundaries included, which `size` counts as nothing: what RE2's time to
compile it grows with (`core/patterns.py` bounds it before anything is written or compiled).
And the writing itself stops at `MAX_WRITTEN` characters: a pattern is a few characters, and
what it is written out as need not be. A count over 1,000 is spelt out once for each thousand,
a `\w` is some 12,000 characters wherever it stands, and a boundary beside a count writes what
the count holds once for each side, so that a few hundred characters of counts inside each
other, between two `\b`, came to megabytes.
"""  # noqa: RUF002 (the letters the differences are about)

from __future__ import annotations

import functools
import re
import warnings
from collections.abc import Iterable, Iterator, Sequence
from typing import Any

# The parser `re.compile` uses; private, so imported by name.
_parser: Any = __import__("re._parser", fromlist=["parse"])
_c: Any = __import__("re._constants", fromlist=["MAXREPEAT"])

MAX_COUNT = 1_000  # RE2's largest count in `{m,n}`
# The most characters a pattern may be written out as for RE2 (`translate`): past it the writing
# stops (`Unsupported`), so that no pattern is written out as more than this, whatever its counts
# and boundaries make of it. The longest any pattern of the demo agent or a fixture agent is
# written as is 2,617 characters; `\b\w+\b`, four copies of the word class, is 47,186 (with
# Python 3.12's tables of which characters are letters: each Python's differ by a few hundred).
MAX_WRITTEN = 1_000_000
_TOP = 0x10FFFF
_SURROGATES = (0xD800, 0xDFFF)
Ranges = tuple[tuple[int, int], ...]  # sorted, disjoint, without surrogates
Item = tuple[Any, Any]  # an (opcode, argument) pair of the parse


class Unsupported(ValueError):
    """A pattern RE2 cannot run; the message says what to write instead."""


def translate(pattern: str, flags: int = 0) -> str:
    """The RE2 pattern for a `re` pattern compiled with `flags` (module docstring). Raises
    `re.error` for a pattern `re` refuses, and `Unsupported` for one RE2 cannot run or one that
    would be written out as more than `MAX_WRITTEN` characters."""
    tree = _parsed(pattern, flags)
    _ends(list(tree), tree.state.flags)
    written = _Writer().sequence(list(tree), tree.state.flags)
    # After the writer, which refuses what RE2 cannot run at all (lookaround, an atomic group, a
    # possessive count): what follows reads such an item as matching nothing.
    _non_boundaries(list(tree))
    _scoped_ascii(list(tree), tree.state.flags, bool(tree.state.flags & _c.SRE_FLAG_ASCII))
    return written


def each_match(pattern: str, flags: int = 0) -> str | None:
    """Why the matches of `pattern`, read one after another (`finditer`: the rules provider
    reads where each starts, `providers/rules.py` `_matches`), may start in other places on
    RE2 than on `re`, or None; also None for a pattern `re` refuses or RE2 cannot run
    (`translate` says why).
    After an empty match `re` looks again at the same place for a longer one, RE2 a character
    on; a count of what may match nothing ends its match elsewhere on RE2; and `re`'s `$` stops
    before a newline that ends the text, where RE2's takes it. A pattern with none of these
    starts its matches where `re` starts them."""
    try:
        translate(pattern, flags)
        tree = _parsed(pattern, flags)
        items = list(tree)
        if _least(items) == 0:
            return _MAY_MATCH_NOTHING
        if _counts_nothing(items):
            return _COUNTS_NOTHING
        return _END_IN_A_RULE if _ends_at_newline(items, tree.state.flags) else None
    except (re.error, OverflowError, RecursionError, ValueError):
        return None


def size(pattern: str, flags: int = 0) -> int:
    """How much of RE2's work `pattern` can make on each character of a text, at most: the
    characters, classes and `.`s it holds, each as often as the counts around it repeat it
    (`a{1,50}` is 50, `a{5,}` is 5, `\\w+` and `x*` are 1), alternatives added together.
    RE2 runs a pattern's copies of these side by side, so its time on a text grows with this
    number times the text's length (measured in `core/caps.py`). Raises `re.error` for a
    pattern `re` refuses."""
    return _size(list(_parsed(pattern, flags)))


def _size(items: Sequence[Item]) -> int:
    total = 0
    for op, av in items:
        name = str(op)
        if name in _SINGLE:
            total += 1
        elif name == "SUBPATTERN":
            total += _size(list(av[3]))
        elif name == "BRANCH":
            total += sum(_size(list(a)) for a in av[1])
        elif name in _REPEATS:
            low, high, body = av
            copies = low if high == _c.MAXREPEAT else high
            total += max(copies, 1) * _size(list(body))
    return total  # what RE2 cannot run counts nothing: such a pattern is refused anyway


def copies(pattern: str, flags: int = 0) -> int:
    """How many parts `pattern` is written out as for RE2, at most: every character, class, `.`,
    anchor and boundary it holds, each as often as the counts around it repeat it (`a{1,50}` is
    50, `(?:\\bno\\b ?){1,10}` is 50, `x*` is 1), alternatives added together. A count around
    nothing but anchors and boundaries counts too, which `size` leaves at 0: RE2 compiles a copy
    for each (`(?:(?:\\b\\B)|(?:^\\b)){0,30000}`, of size 0, 150,000 instructions). RE2's time
    to compile a pattern grows with this number, and for a count of one character or class with
    its square (`a{1,99999}` took 13 s). Raises `re.error` for a pattern `re` refuses."""
    return _copies(list(_parsed(pattern, flags)))


def _copies(items: Sequence[Item]) -> int:
    total = 0
    for op, av in items:
        name = str(op)
        if name == "SUBPATTERN":
            total += _copies(list(av[3]))
        elif name == "BRANCH":
            total += sum(_copies(list(a)) for a in av[1])
        elif name in _REPEATS:
            low, high, body = av
            times = low if high == _c.MAXREPEAT else high
            total += max(times, 1) * max(_copies(list(body)), 1)
        else:  # a character, a class, a `.`, an anchor or a boundary; what RE2 cannot run, too
            total += 1
    return total


def _parsed(pattern: str, flags: int) -> Any:
    """`re`'s parse of `pattern`, its warnings (a FutureWarning on `[[`) left to `re.compile`."""
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return _parser.parse(pattern, flags)


# -- character sets ------------------------------------------------------------------------------


def _merged(ranges: Iterable[tuple[int, int]]) -> Ranges:
    """Ranges sorted and merged, surrogates removed."""
    out: list[tuple[int, int]] = []
    for low, high in sorted(_unsurrogated(ranges)):
        if out and low <= out[-1][1] + 1:
            out[-1] = (out[-1][0], max(out[-1][1], high))
        else:
            out.append((low, high))
    return tuple(out)


def _unsurrogated(ranges: Iterable[tuple[int, int]]) -> Iterable[tuple[int, int]]:
    for low, high in ranges:
        if high < _SURROGATES[0] or low > _SURROGATES[1]:
            yield low, high
            continue
        if low < _SURROGATES[0]:
            yield low, _SURROGATES[0] - 1
        if high > _SURROGATES[1]:
            yield _SURROGATES[1] + 1, high


def _complement(ranges: Ranges) -> Ranges:
    out, start = [], 0
    for low, high in ranges:
        if low > start:
            out.append((start, low - 1))
        start = high + 1
    if start <= _TOP:
        out.append((start, _TOP))
    return _merged(out)


def _intersection(a: Ranges, b: Ranges) -> Ranges:
    """The characters in both: one walk along the two, each sorted and disjoint with a gap
    between its ranges (as `_merged` leaves them), so the result is too. The boundaries of a
    pattern ask for it at every character beside one, against tables of hundreds of ranges."""
    out = []
    i = j = 0
    while i < len(a) and j < len(b):
        low, high = max(a[i][0], b[j][0]), min(a[i][1], b[j][1])
        if low <= high:
            out.append((low, high))
        if a[i][1] < b[j][1]:
            i += 1
        else:
            j += 1
    return tuple(out)


@functools.cache
def _table(category: str) -> Ranges:
    """Every character `re` matches with the Unicode class `category` (`\\w`, `\\d`, `\\s`),
    found by `re` itself, so the lists are this Python's."""
    every = "".join(map(chr, range(_TOP + 1)))
    return _merged((m.start(), m.end() - 1) for m in re.finditer(category + "+", every))


_ASCII_WORD: Ranges = ((0x30, 0x39), (0x41, 0x5A), (0x5F, 0x5F), (0x61, 0x7A))
_ASCII = {
    "DIGIT": ((0x30, 0x39),),
    "SPACE": ((0x09, 0x0D), (0x20, 0x20)),
    "WORD": _ASCII_WORD,
}
_UNICODE = {"DIGIT": r"\d", "SPACE": r"\s", "WORD": r"\w"}


def _category(name: str, ascii_only: bool) -> Ranges:
    """The characters of a `re` category (CATEGORY_WORD, CATEGORY_NOT_DIGIT, ...)."""
    kind = name.removeprefix("CATEGORY_")
    negated = kind.startswith("NOT_")
    kind = kind.removeprefix("NOT_")
    ranges = _ASCII[kind] if ascii_only else _table(_UNICODE[kind])
    return _complement(ranges) if negated else ranges


@functools.cache
def _non_ascii_word() -> Ranges:
    """Word characters RE2's ASCII `\\b` does not count as word characters."""
    return _intersection(_table(r"\w"), _complement(_ASCII_WORD))


@functools.cache
def _not_non_ascii_word() -> Ranges:
    """Every other character: the ones RE2's `\\b` reads as `re` does."""
    return _complement(_non_ascii_word())


@functools.cache
def _cased() -> tuple[str, Ranges]:
    """Every character case can relate to another in `re` (a lower, upper, title or folded
    form differs, those forms themselves, and `re`'s own extra cases such as the dotless i and
    U+0345), as a string and as ranges: elsewhere ignoring case changes nothing."""
    extra: Any = __import__("re._casefix", fromlist=["_EXTRA_CASES"])
    found: set[int] = set()
    for code in range(_TOP + 1):
        if _SURROGATES[0] <= code <= _SURROGATES[1]:
            continue
        char = chr(code)
        forms = (char.lower(), char.upper(), char.title(), char.casefold())
        if any(form != char for form in forms):
            found.add(code)
            found.update(ord(form) for form in forms if len(form) == 1)
    for code, others in extra._EXTRA_CASES.items():
        found.add(code)
        found.update(others)
    codes = sorted(found)
    return "".join(map(chr, codes)), _merged((code, code) for code in codes)


@functools.lru_cache(maxsize=4_096)
def _matched_cased(source: str, flags: int) -> Ranges:
    """The characters of `_cased` that the one-character `re` pattern `source` matches."""
    text, _ = _cased()
    return _merged(
        (ord(m.group()), ord(m.group())) for m in re.compile(source, flags).finditer(text)
    )


_CATEGORY_SOURCE = {
    "CATEGORY_DIGIT": r"\d",
    "CATEGORY_NOT_DIGIT": r"\D",
    "CATEGORY_SPACE": r"\s",
    "CATEGORY_NOT_SPACE": r"\S",
    "CATEGORY_WORD": r"\w",
    "CATEGORY_NOT_WORD": r"\W",
}


_NEGATED, _POSITIVE = "[^", "["  # how `_source` begins a class that says what it leaves out


def _source(item: Item) -> str:
    """A one-character `re` pattern that parses to `item` (a LITERAL, NOT_LITERAL or IN): a
    class that says what it leaves out begins `[^`, and no other does (a character is written
    as its escape)."""
    op, av = item
    name = str(op)
    if name == "LITERAL":
        return _escaped(av)
    if name == "NOT_LITERAL":
        return f"[^{_escaped(av)}]"
    parts = []
    for kind, value in av:
        kind = str(kind)
        if kind == "NEGATE":
            parts.append("^")
        elif kind == "LITERAL":
            parts.append(_escaped(value))
        elif kind == "RANGE":
            parts.append(f"{_escaped(value[0])}-{_escaped(value[1])}")
        elif str(value) in _CATEGORY_SOURCE:
            parts.append(_CATEGORY_SOURCE[str(value)])
        else:
            raise Unsupported(f"uses {kind} {value} in a class, which RE2 does not have")
    return f"[{''.join(parts)}]"


def _escaped(code: int) -> str:
    return f"\\U{code:08x}"


def _char(code: int) -> str:
    char = chr(code)
    return char if char.isascii() and (char.isalnum() or char == "_") else f"\\x{{{code:x}}}"


def _class(ranges: Ranges, negated: bool = False) -> str:
    if not ranges:  # nothing, or everything
        return "(?s:.)" if negated else "[^\\x{0}-\\x{10ffff}]"
    body = "".join(_char(lo) if lo == hi else f"{_char(lo)}-{_char(hi)}" for lo, hi in ranges)
    return f"[{'^' if negated else ''}{body}]"


# -- writing -------------------------------------------------------------------------------------

_FLIP = {"b": "B", "B": "b"}
_REFUSED = {
    "ASSERT": "a lookahead or lookbehind ((?=...), (?<=...))",
    "ASSERT_NOT": "a negative lookahead or lookbehind ((?!...), (?<!...))",
    "GROUPREF": "a back reference (\\1, (?P=name))",
    "GROUPREF_EXISTS": "a conditional group ((?(1)...|...))",
    "ATOMIC_GROUP": "an atomic group ((?>...))",
    "POSSESSIVE_REPEAT": "a possessive quantifier (*+, ++, ?+, {m,n}+)",
}
_INSTEAD = {
    "ASSERT": "match the text itself instead",
    "ASSERT_NOT": "say what must come there instead, or write a second rule for what must not",
    "GROUPREF": "spell out each repeated text instead, e.g. (?:aa|bb) for ([ab])\\1",
    "GROUPREF_EXISTS": "write the alternatives with | instead",
    "ATOMIC_GROUP": "write (?:...) instead: RE2 never backtracks, so it is not needed",
    "POSSESSIVE_REPEAT": "drop the last +: RE2 never backtracks, so it is not needed",
}
_NOT_AFTER = (
    'for "not after a word" (no pain), mark the rule negatable: true and list the word in '
    "negation_cues; otherwise write a second rule for what must not come before"
)
_GUIDE = 'see "Patterns run on RE2" in docs/guides/authoring-an-agent.md'
_TOO_LONG = (
    f"too large for RE2 (the engine agents from a registry or a store run on): written out for "
    f"it, the pattern is longer than {MAX_WRITTEN:,} characters (a \\w or \\W is about 12,000 "
    "wherever it stands, a count over 1,000 is written once for each thousand, and a \\b beside "
    "a count writes what the count holds again): use fewer of them, or split it into several "
    "rules"
)
_SINGLE = ("LITERAL", "NOT_LITERAL", "ANY", "IN")
_REPEATS = ("MAX_REPEAT", "MIN_REPEAT")


class _Writer:
    """Writes parse items as RE2 text. A Unicode word boundary next to an item travels into
    it as `lead` (before it) or `trail` (after it), down to the single characters at its edge,
    where it becomes RE2's ASCII `\\b` or `\\B`, whichever is right for that character.

    Nothing it writes is longer than `MAX_WRITTEN` characters: every text it puts together goes
    through `_joined`, which stops the writing (`Unsupported`) at the first one that would be,
    before the text is made. So the work of writing a pattern out is bounded with what is
    written, whatever the pattern's counts and boundaries multiply. And nothing is worked out
    twice: a part of the pattern written again the same way (the same boundaries around it) is
    the text it was (`_items`, by the part itself: a boundary on each side of counts inside
    each other writes what they hold at every level), and so is a single character like one
    written before (`_singles`, by what it is: the same class at many places)."""

    def __init__(self) -> None:
        self._items: dict[tuple[int, int, str, str], str] = {}
        self._singles: dict[tuple[Any, ...], str] = {}

    def _joined(self, parts: Iterable[str], between: str = "", around: int = 0) -> str:
        """`parts` put together with `between`, `around` more characters to come around them;
        `Unsupported` at the first part that takes the whole past `MAX_WRITTEN`."""
        taken: list[str] = []
        length = around
        for part in parts:
            length += len(part) + (len(between) if taken else 0)
            if length > MAX_WRITTEN:
                raise Unsupported(_TOO_LONG)
            taken.append(part)
        return between.join(taken)

    def sequence(self, items: Sequence[Item], flags: int, lead: str = "", trail: str = "") -> str:
        leads, trails = [""] * len(items), [""] * len(items)
        kept = [True] * len(items)
        for index, (op, av) in enumerate(items):
            boundary = _boundary(op, av)
            if boundary and not flags & _c.SRE_FLAG_ASCII:
                side = self._side(items, index, flags)
                if side == "next":
                    leads[index + 1], kept[index] = boundary, False
                elif side == "previous":
                    trails[index - 1], kept[index] = boundary, False
        if items and lead and _movable(items[0]):
            leads[0], lead = lead, ""
        if items and trail and _movable(items[-1]):
            trails[-1], trail = trail, ""
        out = self._joined(
            self.item(item, flags, leads[i], trails[i]) for i, item in enumerate(items) if kept[i]
        )
        return _plain(lead) + out + _plain(trail)

    def _side(self, items: Sequence[Item], index: int, flags: int) -> str:
        """Which neighbour a boundary at `index` travels into: the one whose other side names
        no letter or digit outside ASCII (so the result is exact), else the next one (exact
        only where the character on its other side is not one: module docstring); "" when
        neither may hold one (RE2's own `\\b` is exact) or neither can take it."""
        before = items[index - 1] if index else None
        after = items[index + 1] if index + 1 < len(items) else None
        wide_before = before is None or _wide(before, "end", flags)
        wide_after = after is None or _wide(after, "start", flags)
        can_after = after is not None and _movable(after)
        can_before = before is not None and _movable(before)
        if not wide_before and not wide_after:
            return ""
        if not wide_before and can_after:
            return "next"
        if not wide_after and can_before:
            return "previous"
        return "next" if can_after else "previous" if can_before else ""

    def item(self, item: Item, flags: int, lead: str = "", trail: str = "") -> str:
        # By the part itself: the parse holds each part for as long as it is written out.
        key = (id(item), flags, lead, trail)
        written = self._items.get(key)
        if written is None:
            written = self._items[key] = self._item(item, flags, lead, trail)
        return written

    def _item(self, item: Item, flags: int, lead: str, trail: str) -> str:
        op, av = item
        name = str(op)
        if name in _REFUSED:
            instead = _INSTEAD[name]
            if name == "ASSERT_NOT" and av[0] < 0:  # a negative lookbehind
                instead = _NOT_AFTER
            raise Unsupported(
                f"uses {_REFUSED[name]}, which RE2 (the engine agents from a registry or a store "
                f"run on) does not have: {instead} ({_GUIDE})"
            )
        if name in _SINGLE:
            return self._single(item, flags, lead, trail)
        if name == "AT":
            return _at(av, flags)
        if name == "SUBPATTERN":
            _, added, removed, inner = av
            inside = (flags | added) & ~removed
            return f"(?:{self.sequence(list(inner), inside, lead, trail)})"
        if name == "BRANCH":
            alternatives = (self.sequence(list(a), flags, lead, trail) for a in av[1])
            return "(?:" + self._joined(alternatives, "|", around=4) + ")"
        if name in _REPEATS:
            return self._repeat(av, flags, lead, trail, lazy=name == "MIN_REPEAT")
        raise Unsupported(f"uses {name}, which RE2 does not have")

    def _single(self, item: Item, flags: int, lead: str, trail: str) -> str:
        op, av = item
        key = (str(op), tuple(av) if isinstance(av, list) else av, flags, lead, trail)
        written = self._singles.get(key)
        if written is None:
            written = self._singles[key] = self._single_written(item, flags, lead, trail)
        return written

    def _single_written(self, item: Item, flags: int, lead: str, trail: str) -> str:
        negated, chars = _exact(item, flags)
        if not lead and not trail:
            if not negated and len(chars) == 1 and chars[0][0] == chars[0][1]:
                return _char(chars[0][0])
            return _class(chars, negated)
        wide, narrow = _non_ascii_word(), _not_non_ascii_word()
        if negated:  # each part's complement: what RE2 negates
            parts = [
                (_merged(chars + wide), True, False),
                (_merged(chars + narrow), True, True),
            ]
        else:
            parts = [
                (_intersection(chars, narrow), False, False),
                (_intersection(chars, wide), False, True),
            ]
        written = [
            _bounded(_class(ranges, negate), lead, trail, flip)
            for ranges, negate, flip in parts
            if (_complement(ranges) if negate else ranges)
        ]
        if not written:
            return _class(())
        return written[0] if len(written) == 1 else "(?:" + "|".join(written) + ")"

    def _repeat(self, av: Any, flags: int, lead: str, trail: str, *, lazy: bool) -> str:
        low, high, body = av[0], av[1], list(av[2])
        unbounded = high == _c.MAXREPEAT

        def less(count: int) -> int:
            return high if unbounded else high - count

        if low == 0 or not (lead or trail):
            counted = self._counted(self.sequence(body, flags), low, high, lazy)
            return _plain(lead) + counted + _plain(trail)
        if lead and trail and low == 1 and high == 1:
            return self.sequence(body, flags, lead, trail)
        if lead and trail and low == 1:  # one copy holding both, or a first and a last
            both = self.sequence(body, flags, lead, trail)
            rest = self._counted(self.sequence(body, flags), 0, less(2), lazy)
            ends = self._joined(
                (self.sequence(body, flags, lead), rest, self.sequence(body, flags, "", trail)),
                around=len(both) + 5,
            )
            return f"(?:{both}|{ends})" if lazy else f"(?:{ends}|{both})"
        first = self.sequence(body, flags, lead) if lead else ""
        last = self.sequence(body, flags, "", trail) if trail else ""
        peeled = (1 if lead else 0) + (1 if trail else 0)
        middle = self._counted(self.sequence(body, flags), low - peeled, less(peeled), lazy)
        return self._joined((first, middle, last))

    def _counted(self, body: str, low: int, high: int, lazy: bool) -> str:
        """`body` repeated from `low` to `high` times (`high` MAXREPEAT: unbounded), as counts of
        at most `MAX_COUNT` one after another."""
        lazy_mark = "?" if lazy else ""
        unbounded = high == _c.MAXREPEAT
        if body == "":
            return ""
        if unbounded and low <= MAX_COUNT:
            return f"(?:{body}){{{low},}}{lazy_mark}"
        if not unbounded and high <= MAX_COUNT:
            if low == high == 0:
                return ""
            exact = f"{{{low}}}" if low == high else f"{{{low},{high}}}"
            return f"(?:{body}){exact}{lazy_mark}"
        return self._joined(_counts(body, low, high, lazy_mark))


def _boundary(op: Any, av: Any) -> str:
    if str(op) != "AT":
        return ""
    return {"AT_BOUNDARY": "b", "AT_NON_BOUNDARY": "B"}.get(str(av), "")


def _movable(item: Item) -> bool:
    """An item a boundary can travel into: one that matches text."""
    return str(item[0]) != "AT"


def _plain(boundary: str) -> str:
    return f"\\{boundary}" if boundary else ""


def _bounded(text: str, lead: str, trail: str, flip: bool) -> str:
    """A single character with boundaries around it: flipped for a letter or digit outside
    ASCII, which RE2's `\\b` counts as a non-word character."""
    before = _FLIP[lead] if flip and lead else lead
    after = _FLIP[trail] if flip and trail else trail
    return _plain(before) + text + _plain(after)


def _exact(item: Item, flags: int) -> tuple[bool, Ranges]:
    """(negated, characters) of a single-character item as `re` matches it, case and all: it
    matches every character in the ranges, or with `negated`, every one outside them. With
    case ignored, the characters case relates (`_cased`) are the ones `re` matches, asked of
    `re` itself; RE2 then folds no case (module docstring)."""
    if str(item[0]) == "ANY" or not flags & _c.SRE_FLAG_IGNORECASE:
        return _chars(item, flags)
    return _folded(_source(item), flags & (re.IGNORECASE | re.ASCII))


@functools.lru_cache(maxsize=4_096)
def _folded(source: str, flags: int) -> tuple[bool, Ranges]:
    """`_exact` for the one-character `re` pattern `source`, with case ignored."""
    negated, chars = _chars(next(iter(_parser.parse(source, flags))), flags)
    kept = _intersection(chars, _uncased())  # case changes nothing for these
    if negated:
        # The characters not matched: as written, and the cased ones `re` refuses. `re` refuses
        # a character for `[^...]` exactly where it matches `[...]` (its class is one test of a
        # character, turned round), so the class is asked without its `^`: the few characters
        # it names, where asking the negated class finds nearly every cased character there is
        # (500 different `[^x]` in one pattern took 0.6 s).
        return True, _merged(kept + _matched_cased(_POSITIVE + source[len(_NEGATED) :], flags))
    return False, _merged(kept + _matched_cased(source, flags))


@functools.cache
def _uncased() -> Ranges:
    return _complement(_cased()[1])


def _chars(item: Item, flags: int) -> tuple[bool, Ranges]:
    """(negated, characters) of a single-character item, case aside: it matches every
    character in the ranges, or with `negated`, every one outside them."""
    op, av = item
    name = str(op)
    if name == "LITERAL":
        return False, _merged([(av, av)])
    if name == "NOT_LITERAL":
        return True, _merged([(av, av)])
    if name == "ANY":
        return True, () if flags & _c.SRE_FLAG_DOTALL else ((0x0A, 0x0A),)
    negated, found = False, []
    for kind, value in av:
        kind = str(kind)
        if kind == "NEGATE":
            negated = True
        elif kind == "LITERAL":
            found.append((value, value))
        elif kind == "RANGE":
            found.append(value)
        elif kind == "CATEGORY":
            found += _category(str(value), bool(flags & _c.SRE_FLAG_ASCII))
        else:
            raise Unsupported(f"uses {kind} in a class, which RE2 does not have")
    return negated, _merged(found)


def _wide(item: Item, edge: str, flags: int) -> bool:
    """Whether the character at an edge ("start" or "end") of what `item` matches may be a
    letter or digit outside ASCII, or is not known."""
    op, av = item
    name = str(op)
    if name in _SINGLE:
        negated, chars = _exact(item, flags)
        wide = _non_ascii_word()
        if negated:
            return _intersection(wide, _complement(chars)) != ()
        return _intersection(wide, chars) != ()
    if name == "SUBPATTERN":
        _, added, removed, inner = av
        return _wide_sequence(list(inner), edge, (flags | added) & ~removed)
    if name == "BRANCH":
        return any(_wide_sequence(list(a), edge, flags) for a in av[1])
    if name in _REPEATS and av[0] >= 1:
        return _wide_sequence(list(av[2]), edge, flags)
    return True


def _wide_sequence(items: list[Item], edge: str, flags: int) -> bool:
    matching = [item for item in items if str(item[0]) != "AT"]
    if not matching:
        return True
    return _wide(matching[0] if edge == "start" else matching[-1], edge, flags)


_END_THEN_MORE = (
    "uses $ with more of the pattern after it, which RE2 (the engine agents from a registry or a "
    "store run on) does not have: in re, $ stops before a newline that ends the text, and what "
    "follows matches from there; match that newline as \\n, and end the pattern with \\Z, or "
    f"\\n?\\Z for the end or a newline that ends it ({_GUIDE})"
)


def _ends(items: Sequence[Item], flags: int, followed: bool = False) -> None:
    """Refuse a `$` (not multi-line) that more of the pattern may follow in a match: an item
    after it in its sequence, after the group or alternatives holding it (`followed`), or the
    next copy of a count around it. RE2's `$` takes the newline `re`'s stops before (`_at`), so
    what follows it would match from another place."""
    for index, (op, av) in enumerate(items):
        name = str(op)
        after = followed or index + 1 < len(items)
        if name == "AT" and str(av) == "AT_END" and not flags & _c.SRE_FLAG_MULTILINE:
            if after:
                raise Unsupported(_END_THEN_MORE)
        elif name == "SUBPATTERN":
            _, added, removed, inner = av
            _ends(list(inner), (flags | added) & ~removed, after)
        elif name == "BRANCH":
            for alternative in av[1]:
                _ends(list(alternative), flags, after)
        elif name in _REPEATS:
            _ends(list(av[2]), flags, after or av[1] > 1)  # a copy may follow another


_EMPTY_TEXT = (
    "uses \\B where the text may be empty, which RE2 (the engine agents from a registry or a "
    "store run on) reads differently: re finds no \\B in an empty text (before Python 3.14), "
    "RE2 does; write it beside a character the pattern must match there (\\Bitis, not "
    f"\\B(?:itis)?) ({_GUIDE})"
)


def _least(items: Sequence[Item]) -> int:
    """The fewest characters `items` match, one after another: anchors and boundaries none."""
    total = 0
    for op, av in items:
        name = str(op)
        if name in _SINGLE:
            total += 1
        elif name == "SUBPATTERN":
            total += _least(list(av[3]))
        elif name == "BRANCH":
            total += min(_least(list(a)) for a in av[1])
        elif name in _REPEATS:
            total += av[0] * _least(list(av[2]))
    return total


def _non_boundaries(items: Sequence[Item]) -> None:
    """Refuse a `\\B` that may be met in an empty text: everything around it in `items` may
    match nothing, and `items` are the whole pattern or, where that holds of them too, a
    group's, an alternative's or a count's copy (the other copies may match nothing). `re`
    finds no `\\B` there before Python 3.14 (3.14's does), and RE2 does, so `\\B`, `a*\\B`
    and `\\B|x` match an empty text on RE2 only."""
    least = [_least([item]) for item in items]
    for index, (op, av) in enumerate(items):
        if any(least[:index]) or any(least[index + 1 :]):
            continue
        name = str(op)
        if name == "AT" and str(av) == "AT_NON_BOUNDARY":
            raise Unsupported(_EMPTY_TEXT)
        if name == "SUBPATTERN":
            _non_boundaries(list(av[3]))
        elif name == "BRANCH":
            for alternative in av[1]:
                _non_boundaries(list(alternative))
        elif name in _REPEATS:
            _non_boundaries(list(av[2]))  # the other copies may match nothing


_SCOPED_ASCII = (
    "uses \\S, \\W or \\D (or a class that leaves out \\s, \\w or \\d) inside (?a:...), "
    "which re does not read one way: where the pattern begins with such a class, re's search "
    "reads it as Unicode (\\S never matching a no-break space), and RE2 as ASCII; put (?a) at "
    f"the start of the whole pattern instead, or list the characters ({_GUIDE})"
)


def _scoped_ascii(items: Sequence[Item], flags: int, whole: bool) -> None:
    """Refuse a class that `(?a:...)` makes match more than it does in Unicode (`\\S`, `\\W`,
    `\\D`, `[^\\s]`) where the whole pattern is not ASCII (`whole`): `re` itself reads it two
    ways, ASCII where it matches and Unicode where its search skips to where a match may begin
    (`re.search(r"(?a:\\S)", "\\xa0")` finds nothing, `re.match` matches)."""
    for op, av in items:
        name = str(op)
        if name == "IN" and flags & _c.SRE_FLAG_ASCII and not whole and _wider_in_ascii(av):
            raise Unsupported(_SCOPED_ASCII)
        if name == "SUBPATTERN":
            _, added, removed, inner = av
            _scoped_ascii(list(inner), (flags | added) & ~removed, whole)
        elif name == "BRANCH":
            for alternative in av[1]:
                _scoped_ascii(list(alternative), flags, whole)
        elif name in _REPEATS:
            _scoped_ascii(list(av[2]), flags, whole)


# The characters whose class depends on ASCII: each is in no category of `re`'s ASCII classes,
# and in these of its Unicode ones (a digit outside ASCII, as "٣"; another letter, as "é"; a
# space outside ASCII's six, as "\\xa0" or "\\x1c"). Every other character is in the same
# categories either way.
_UNICODE_ONLY = ({"DIGIT", "WORD"}, {"WORD"}, {"SPACE"})


def _wider_in_ascii(members: Any) -> bool:
    """Whether a class (an IN's members) matches a character in ASCII that it does not in
    Unicode: the class whole, its categories weighed together (`\\S`, `[^\\s]` are wider in
    ASCII; `[^\\W\\d]`, `[\\S\\s]` are not). Its characters and ranges are the same
    either way, and taken to hold none of those characters: a class that lists them all is
    refused too."""
    negated = any(str(kind) == "NEGATE" for kind, _ in members)
    categories = [
        str(value).removeprefix("CATEGORY_") for kind, value in members if str(kind) == "CATEGORY"
    ]
    for unicode_only in _UNICODE_ONLY:
        in_unicode = any(_in_category(name, unicode_only) for name in categories)
        in_ascii = any(_in_category(name, set()) for name in categories)
        if (in_unicode and not in_ascii) if negated else (in_ascii and not in_unicode):
            return True
    return False


def _in_category(name: str, holding: set[str]) -> bool:
    """Whether a character in the categories `holding` is in category `name` (`DIGIT`,
    `NOT_SPACE`)."""
    return (name.removeprefix("NOT_") in holding) != name.startswith("NOT_")


_MAY_MATCH_NOTHING = (
    "may match no characters at all (as a*, \\b or (?:x)? alone do), which RE2 (the engine "
    "agents from a registry or a store run on) reads differently: after an empty match re looks "
    "again at the same place, RE2 a character on, so the rule's matches, and which of them a "
    "negation cue comes before, differ; make it match at least one character (a+, not a*) "
    f"({_GUIDE})"
)
_COUNTS_NOTHING = (
    "repeats something that may match no characters (as (?:a?)+b or (?:\\s*,?)+pain do), "
    "which RE2 (the engine agents from a registry or a store run on) reads differently: it ends "
    "such a match in another place than re does, so the rule's next match, and which of them a "
    "negation cue comes before, differ; repeat what must match (a*b, [\\s,]*pain) "
    f"({_GUIDE})"
)
_END_IN_A_RULE = (
    "uses $ in a rule, which RE2 (the engine agents from a registry or a store run on) reads "
    "differently: re's $ stops before a newline that ends the text, RE2's takes it, so the "
    "rule's next match, and which of them a negation cue comes before, differ; write \\Z for "
    f"the end of the text, or \\n?\\Z for the end or a newline that ends it ({_GUIDE})"
)


def _counts_nothing(items: Sequence[Item]) -> bool:
    """Whether a count of more than one copy (`*`, `+`, `{2,5}`) holds what may match nothing."""
    for op, av in items:
        name = str(op)
        if name in _REPEATS:
            body = list(av[2])
            if (av[1] > 1 and _least(body) == 0) or _counts_nothing(body):
                return True
        elif (name == "SUBPATTERN" and _counts_nothing(list(av[3]))) or (
            name == "BRANCH" and any(_counts_nothing(list(a)) for a in av[1])
        ):
            return True
    return False


def _ends_at_newline(items: Sequence[Item], flags: int) -> bool:
    """Whether a `$` (not multi-line) is among `items`."""
    for op, av in items:
        name = str(op)
        if name == "AT" and str(av) == "AT_END" and not flags & _c.SRE_FLAG_MULTILINE:
            return True
        if name == "SUBPATTERN":
            _, added, removed, inner = av
            if _ends_at_newline(list(inner), (flags | added) & ~removed):
                return True
        elif name == "BRANCH":
            if any(_ends_at_newline(list(a), flags) for a in av[1]):
                return True
        elif name in _REPEATS and _ends_at_newline(list(av[2]), flags):
            return True
    return False


def _at(av: Any, flags: int) -> str:
    where = str(av)
    multiline = flags & _c.SRE_FLAG_MULTILINE
    if where == "AT_BEGINNING":
        return "(?m:^)" if multiline else "\\A"
    if where == "AT_BEGINNING_STRING":
        return "\\A"
    if where == "AT_END":
        return "(?m:$)" if multiline else "(?:\\n?\\z)"
    if where == "AT_END_STRING":
        return "\\z"
    if where in ("AT_BOUNDARY", "AT_NON_BOUNDARY"):
        return _plain(_boundary("AT", av))
    raise Unsupported(f"uses {where}, which RE2 does not have")


def _counts(body: str, low: int, high: int, lazy_mark: str) -> Iterator[str]:
    """A count over `MAX_COUNT` as counts of at most `MAX_COUNT`, one at a time: `low` copies,
    then up to `high` (MAXREPEAT: any number) more."""
    required = low
    while required > 0:
        count = min(required, MAX_COUNT)
        yield f"(?:{body}){{{count}}}"
        required -= count
    if high == _c.MAXREPEAT:
        yield f"(?:{body})*{lazy_mark}"
        return
    optional = high - low
    while optional > 0:
        count = min(optional, MAX_COUNT)
        yield f"(?:{body}){{0,{count}}}{lazy_mark}"
        optional -= count
