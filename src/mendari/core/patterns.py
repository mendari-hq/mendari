# SPDX-License-Identifier: Apache-2.0
"""Regular expressions an agent's author wrote, compiled when the agent loads, and the engine
that runs them.

An agent's rules patterns (`rules` providers, case ignored) and the `pattern` keywords and
`patternProperties` keys of its input schema are written in Python's `re` syntax. A pattern
that does not compile, or one too large, is the agent's problem: at load each is compiled as it
will run, at most `MAX_PATTERN_CHARS` long, and an agent holds at most `MAX_AGENT_PATTERNS`, so a
bad one is an `AgentValidationError` naming the agent, the file and the rule, never a traceback in
`mendari validate` or an error answer from `/api/health`.

**What checking a pattern costs is bounded by reading it, before anything is compiled**
(`read_problem`). Compiling holds the interpreter, so a pattern that takes long to compile stops
every request of the process, and the caps on what an agent's patterns do to a text
(`core/caps.py`) say nothing of what it costs to compile them: `a{1,99999}`, ten characters, took
RE2 13 s, its time growing with the square of the count. So, in this order, each bounding what
the next costs: a pattern is at most `MAX_PATTERN_CHARS` long; it parses (`re`'s own parser,
which compiles nothing); the ranges of its classes name at most `MAX_CLASS_CHARS` characters
(`class_chars`: `re` walks every character a range names when it compiles a class, on either
engine); and, for the bounded engine, its counts make at most `MAX_RE2_COPIES` copies of its
parts (`re2_syntax.copies`) and it is written out for RE2 as at most `re2_syntax.MAX_WRITTEN`
characters. Only then is it compiled. Measured on the machine the bounds were chosen on
(`tests/test_pattern_cost.py`, which holds every check to two seconds of CPU wherever it runs):
the slowest pattern within them takes 0.27 s to check, classes RE2 compiles into most of the
memory it has for one pattern (`\\b\\W`, 92 times; `(?:\\w{1,20}\\s?){1,20}` takes 0.2 s); a
count of 3,000 takes 0.06 s at most; and nothing refused takes more than 0.08 s to refuse.

One engine choice, `compile` (and `search`), runs every one of them. Its keyword `bounded`
names the bounded engine, which runs the agents the deployment does not own (`Agent.bounded`,
`core/origin.py`, ADR-0009):

- **An agent the deployment does not own** (one pulled from a registry, or kept in an
  organization's agent store, whose digest is not a bundled agent's of this release) has its
  patterns run on RE2 (`google-re2`),
  which never backtracks: its time grows with the text's length times the pattern's compiled
  size, never exponentially, so no pattern can stall a worker the way `(a+)+$` stalls `re`.
  Each is rewritten for RE2 to mean what `re` means (`core/re2_syntax.py`, which lists the
  differences that remain); one RE2 cannot run (a lookaround, a back reference) or cannot
  compile (too large once compiled) makes the agent invalid, saying what to write instead.
- **Every other agent's** (the bundled agents, a pulled copy of one included, and an operator's
  own agents) run on `re`. `re` has no time limit, and checking a
  pattern at load cannot tell how long it will take on an input: a pattern like `(a+)+$`
  backtracks for seconds on a few dozen characters. Installing such an agent means trusting its
  author, as with any plugin (SECURITY.md).

Mendari's own patterns (the rules provider's scope, word and negation patterns) are not agent
content and stay on `re`. RE2 and the rewriting are imported only when a pattern of an agent on
the bounded engine is compiled, so a deployment without one never loads
them.

The patterns of an agent on the bounded engine, and its input schema's checks, share one time
budget per decision (`time_budget`, set by `Decision.decide`), counted in the CPU time of the
decision's own thread (`time.thread_time`): waiting for a model or for another request costs it
nothing, so the same input decides the same way on a busy server. Nor does what that thread
does for Mendari itself while the budget's block is open (ADR-0029, point 4): a wait of
Mendari's own is stepped on the deciding thread (its store asked what a call needs, the time
its own model account says to wait, a turn at that account: `providers/deadline.py` `ours`),
and its CPU, with that of a try the account turned away, is given back to the budget
(`outside_the_budget`, `not_the_patterns`), in a run and in a live decision alike. The budget
is the agent's patterns', never Mendari's waiting. Two things that are not the agent's are
still counted. One is a garbage collection that falls on the deciding thread inside the block.
A server's full collection takes about a hundredth of the second (measured with its agents
loaded and 100,000 objects alive), so it can only tip a decision whose agent already uses
nearly all of it; taking it off the budget would change which decisions automate, a decision
for after 0.2.2, left as it is here. The other is the pace of a thread that has just slept:
the budget is CPU time, and the first milliseconds of work after a sleep take a thread several
times what they take it otherwise (a slower core, nothing of its own cached), after a wait of
Mendari's as after a model's own answer. A wait's own steps are given back to under a third of
a millisecond whatever its length. The call made after it and its answer read, 0.15 ms of the
thread's CPU where it did not sleep, took 0.3 to 6.4 ms after waits of 2 to 65 s (the longest
one wait), and reading the answer of a model that took 20 s, with no wait at all, 0.2 to 4 ms
where it takes 0.1 (one machine, at loads of 1 to 26, no faster idle than busy). That is one
piece of work at the pace of a thread just woken: it varies from one wait to the next, and is
not counted by the second waited, as the steps were. RE2's time is linear and the
caps bound how many patterns run and how large they are (`core/caps.py`), but a crafted agent
within every cap can still take seconds on adversarial text. Each search, each match a search
yields, each step of the rules provider's own loops over a text, each schema applied and each
error a schema check finds (`check_time`) checks the budget, and raises `OutOfTime` once it is
spent: the agent's rules, or its schema check, stop there and the decision abstains, for a person
(an input the schema had already found wrong is refused). A decision runs such an agent's
patterns and schema for at most the budget plus one step already under way: one search can
take about 2.5 s on 10,000 characters of emoji against the largest pattern RE2 compiles, so
about 3.5 s of CPU at worst.
"""

from __future__ import annotations

import functools
import re
import time
import warnings
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Protocol

from mendari.errors import MendariError

MAX_PATTERN_CHARS = 2_000
MAX_AGENT_PATTERNS = 500
# The most characters the ranges of a pattern's classes may name in all, counted to U+FFFF
# (`class_chars`): compiling a class, `re` walks every character a range names up to there, 17 ns
# each and 48 ns with case ignored, so `[\x00-\uffff]`, five characters, costs 3 ms, and four
# hundred of them in one pattern 1.3 s. A class that says what it leaves out (`[^...]`) names
# only that, and a range above U+FFFF is compiled as a range. At the bound: 0.05 s.
MAX_CLASS_CHARS = 1_000_000
_BMP_TOP = 0xFFFF
# `re`'s own parser, which `re.compile` runs first: it reads a pattern and compiles nothing.
_parser: Any = __import__("re._parser", fromlist=["parse"])
RULES_FLAGS = re.IGNORECASE  # as `providers/rules.py` compiles them
BOUNDED_TIME_BUDGET_S = 1.0  # a bounded agent's patterns, together, in one decision
_DEADLINE: ContextVar[float | None] = ContextVar("bounded_pattern_deadline", default=None)


class OutOfTime(MendariError):
    """A bounded agent's patterns used their time budget for this decision."""


@contextmanager
def time_budget(seconds: float = BOUNDED_TIME_BUDGET_S) -> Iterator[None]:
    """The CPU time (this thread's) a bounded agent's patterns and schema checks may take,
    together, inside this block (one decision). Held in a context variable, so concurrent
    decisions keep their own."""
    token = _DEADLINE.set(time.thread_time() + seconds)
    try:
        yield
    finally:
        _DEADLINE.reset(token)


def budget_active() -> bool:
    """Whether a time budget holds here (inside a bounded agent's decision)."""
    return _DEADLINE.get() is not None


@contextmanager
def transport_only() -> Iterator[None]:
    """A helper inherits request context but cannot use its caller's thread CPU clock."""
    token = _DEADLINE.set(None)
    try:
        yield
    finally:
        _DEADLINE.reset(token)


def cpu() -> float:
    """This thread's CPU time so far, on the clock the budget is counted on."""
    return time.thread_time()


def not_the_patterns(seconds: float) -> None:
    """`seconds` of this thread's CPU, just spent, were not its agent's patterns' nor its schema
    checks': the budget's instant moves by them, so they cost the agent nothing. For what the
    deciding thread does for Mendari itself inside the budget's block (`outside_the_budget`; a
    try its own model account turned away, `providers/deadline.py` `not_the_agents`). Without a
    budget, or with nothing spent, nothing moves."""
    deadline = _DEADLINE.get()
    if deadline is not None and seconds > 0:
        _DEADLINE.set(deadline + seconds)


@contextmanager
def outside_the_budget() -> Iterator[None]:
    """What this thread's CPU does inside the block is not its agent's patterns': a wait of
    Mendari's own, which is stepped on the deciding thread (`providers/deadline.py` `ours`: its
    store asked what a call needs, the time its own model account says to wait, a turn at that
    account). The budget's instant moves by what the block took (`not_the_patterns`), in a run
    and in a live decision alike, so the same input decides the same way however long Mendari
    waited. Nothing of the agent's runs inside such a block. Without a budget (an agent the
    deployment owns, or no decision) the block reads no clock."""
    if _DEADLINE.get() is None:
        yield
        return
    began = time.thread_time()
    try:
        yield
    finally:
        not_the_patterns(time.thread_time() - began)


def check_time() -> None:
    """Raise `OutOfTime` when the current decision's budget is spent (no budget, no limit)."""
    deadline = _DEADLINE.get()
    if deadline is not None and time.thread_time() > deadline:
        raise OutOfTime(
            f"its patterns and schema checks took more than {BOUNDED_TIME_BUDGET_S:g} s"
        )


# RE2's memory for one pattern (its default): its compiled program and the cache of the
# automaton that runs it. Bounds both, and so the compiled size a pattern may reach: a larger
# one does not compile. `re`'s Unicode `\w` is a large class once compiled (about 1,300
# instructions a copy), so `(?:\w{1,20}\s?){1,20}` needs most of it, and `\w{0,1000}` is too large.
RE2_MAX_MEMORY = 8 << 20
_SURROGATE = re.compile("[\ud800-\udfff]")


class Match(Protocol):
    def start(self) -> int: ...


class Matcher(Protocol):
    """A compiled pattern, of either engine: what the runtime calls on one."""

    def search(self, text: str, /) -> Match | None: ...

    def finditer(self, text: str, /) -> Iterator[Match]: ...


class _Re2Pattern:
    """A pattern compiled for RE2, searched like an `re` pattern. Text is UTF-8 to RE2, so a
    lone surrogate (which a JSON string can hold) is read as U+FFFD, the same length."""

    __slots__ = ("_regexp",)

    def __init__(self, regexp: Any):
        self._regexp = regexp

    def search(self, text: str, /) -> Match | None:
        check_time()
        match: Match | None = self._regexp.search(_encodable(text))
        return match

    def finditer(self, text: str, /) -> Iterator[Match]:
        check_time()
        for match in self._regexp.finditer(_encodable(text)):
            yield match
            check_time()


def _encodable(text: str) -> str:
    if text.isascii():
        return text
    try:
        text.encode()
    except UnicodeEncodeError:
        return _SURROGATE.sub("\ufffd", text)
    return text


def _options() -> Any:
    import re2

    options = re2.Options()
    options.max_mem = RE2_MAX_MEMORY
    options.never_capture = True  # only where a match starts is read
    options.log_errors = False  # a refused pattern is the agent's problem, not a log line
    return options


# The most copies of its parts (`re2_syntax.copies`: its characters, classes, `.`s, anchors and
# boundaries, each as often as the counts around it repeat it) a pattern may make for RE2. Past
# it a pattern is refused before it is written out or compiled. RE2's time to compile grows with
# this number, and for a count of one character or class with its square: 0.013 s at 3,000,
# 0.14 s at 10,000, 2.4 s at 40,000, 13 s at 99,999. And a count over RE2's 1,000 is spelt out
# as counts one after another, so `(?:(?:a{99999}){99999}){99999}`, a few characters, would be
# written out as gigabytes. 3,000 is the most all of an agent's patterns come to on one input
# (`caps.MAX_AGENT_PATTERN_SIZE`): one pattern may be as large as all of them, and no larger.
MAX_RE2_COPIES = 3_000


def _written(text: str, flags: int) -> str:
    """`text` written out for RE2, once it is known to be bounded: `Unsupported` for one whose
    classes name too many characters, whose counts make too many copies, that RE2 cannot run,
    or that would be written out too long; `re.error` for one `re` does not parse."""
    from mendari.core.re2_syntax import Unsupported, copies, translate

    if class_chars(text, flags) > MAX_CLASS_CHARS:
        raise Unsupported(_TOO_MANY_CLASS_CHARS)
    if copies(text, flags) > MAX_RE2_COPIES:
        raise Unsupported(_too_many_copies())
    return translate(text, flags)


@functools.lru_cache(maxsize=4_096)
def _re2(text: str, flags: int) -> _Re2Pattern:
    """`text` compiled for RE2, once: raises `re.error`, `Unsupported` or `re2.error`. Nothing
    is compiled that `_written` refuses: every way to a compiled pattern is through here."""
    import re2

    return _Re2Pattern(re2.compile(_written(text, flags), _options()))


def compile(text: str, flags: int = 0, *, bounded: bool = False) -> Matcher:
    """A pattern compiled for the engine its agent's patterns run on (module docstring):
    `bounded` for an agent on the bounded engine (`Agent.bounded`); for any other, this is
    `re.compile(text, flags)`."""
    if bounded:
        return _re2(text, flags)
    return re.compile(text, flags)


def search(pattern: str, text: str, *, bounded: bool = False) -> bool:
    """Whether an agent's pattern (an input schema's, so no flags) matches anywhere in `text`."""
    if bounded:
        return _re2(pattern, 0).search(text) is not None
    return re.search(pattern, text) is not None


def class_chars(text: str, flags: int = 0) -> int:
    """How many characters the ranges of a pattern's classes name in all, counted to U+FFFF:
    what `re` walks, one character at a time, when it compiles them (`MAX_CLASS_CHARS`). A
    class's single characters and its `\\w`, `\\d` and `\\s` cost it nothing to speak of, a
    class that says what it leaves out names only that, and a range above U+FFFF none. Raises
    `re.error` for a pattern `re` does not parse."""
    with warnings.catch_warnings():  # a FutureWarning (`[[`) is `re.compile`'s to give
        warnings.simplefilter("ignore")
        return _class_chars(list(_parser.parse(text, flags)))


def _class_chars(items: Sequence[Any]) -> int:
    total = 0
    pending = [items]
    while pending:
        for op, av in pending.pop():
            name = str(op)
            if name == "IN":
                total += sum(
                    max(0, min(high, _BMP_TOP) - low + 1)
                    for kind, (low, high) in ((k, v) for k, v in av if str(k) == "RANGE")
                )
            elif name == "SUBPATTERN":
                pending.append(list(av[3]))
            elif name == "BRANCH":
                pending += [list(alternative) for alternative in av[1]]
            elif name in ("MAX_REPEAT", "MIN_REPEAT", "POSSESSIVE_REPEAT"):
                pending.append(list(av[2]))
            elif name in ("ASSERT", "ASSERT_NOT"):
                pending.append(list(av[1]))
            elif name == "ATOMIC_GROUP":
                pending.append(list(av))
            elif name == "GROUPREF_EXISTS":
                pending += [list(part) for part in av[1:] if part is not None]
    return total


def read_problem(text: str, flags: int = 0, *, bounded: bool = False) -> str | None:
    """Why `text` may not be an agent pattern compiled with `flags`, as far as reading it tells,
    or None: nothing is compiled here (module docstring). Too long, not a pattern `re` parses,
    or classes that name too many characters by ranges; and, for an agent on the bounded engine
    (`bounded`, `Agent.bounded`), counts that make too many copies, what RE2 cannot run, or a
    pattern too long once written out for it. What only compiling tells is `problem`'s."""
    if len(text) > MAX_PATTERN_CHARS:
        return f"longer than {MAX_PATTERN_CHARS} characters"
    try:
        if bounded:
            from mendari.core.re2_syntax import Unsupported

            try:
                _written(text, flags)
            except Unsupported as error:  # its message says what to write instead
                return str(error)
        elif class_chars(text, flags) > MAX_CLASS_CHARS:
            return _TOO_MANY_CLASS_CHARS
    except (re.error, OverflowError, RecursionError, ValueError) as error:
        return f"invalid regular expression: {error}"
    return None


def problem(text: str, flags: int = 0, *, bounded: bool = False) -> str | None:
    """Why `text` may not be an agent pattern compiled with `flags`, or None: what reading it
    tells (`read_problem`), and then, compiled as it will run, what only compiling does. A
    pattern of an agent on the bounded engine (`bounded`, `Agent.bounded`) must run on RE2."""
    found = read_problem(text, flags, bounded=bounded)
    if found is not None:
        return found
    with warnings.catch_warnings():  # a FutureWarning is not a reason to refuse a pattern
        warnings.simplefilter("ignore")
        if not bounded:
            try:
                re.compile(text, flags)
            except (re.error, OverflowError, RecursionError, ValueError) as error:
                return f"invalid regular expression: {error}"
            return None
        import re2

        try:
            _re2(text, flags)  # written out again, as `read_problem` just wrote it
        except re2.error as error:
            return _re2_problem(str(error))
    return None


# What a load-time message says RE2 is: it names no one origin, as the same check refuses a
# pattern of an agent from a registry and of one from a store.
_RE2_ENGINE = "the engine agents from a registry or a store run on"


def _re2_problem(message: str) -> str:
    """What RE2 refused, in words an agent's author can act on."""
    if "repetition" in message:
        return (
            f"repeats nested inside each other multiply past 1,000, the most RE2 ({_RE2_ENGINE}) "
            "allows (e.g. (?:a{1,50}){1,50}): use smaller counts"
        )
    if "too large" in message:
        return _too_large()
    return f"RE2 ({_RE2_ENGINE}) cannot compile it"


def _too_large() -> str:
    return (
        f"too large for RE2 ({_RE2_ENGINE}) once compiled: use smaller counts and classes, or "
        "split it into several rules"
    )


def _too_many_copies() -> str:
    return (
        f"too large for RE2 ({_RE2_ENGINE}): its counts make more than {MAX_RE2_COPIES:,} "
        "copies of its parts (a{1,50} is 50; a boundary or an anchor under a count is a part "
        "too); use smaller counts, or split it into several rules"
    )


_TOO_MANY_CLASS_CHARS = (
    f"its classes name more than {MAX_CLASS_CHARS:,} characters by ranges (a range such as "
    "[\\u0000-\\uffff] names 65,536): narrow them, or say what a class leaves out ([^...])"
)


def rules_patterns(rules: Any) -> Iterator[tuple[str, str]]:
    """(where, pattern) for every pattern of a `rules` config, in the shape the provider reads
    (`questions.<q>.labels.<label>[i].pattern`). Each object is visited once, by identity, so a
    rule or a list of rules shared through YAML aliases is one rule, found where it first is.
    Anything else in the file is the provider's to refuse when it is built."""
    for where, item in rules_items(rules):
        yield where, item["pattern"]


def rules_items(rules: Any) -> Iterator[tuple[str, dict[str, Any]]]:
    """(where, rule) for every rule of a `rules` config whose `pattern` is a string, as
    `rules_patterns` finds them: the rule whole, for what else it says (`negatable`)."""
    questions = rules.get("questions") if isinstance(rules, dict) else None
    if not isinstance(questions, dict):
        return
    seen: set[int] = set()
    for question, spec in questions.items():
        labels = spec.get("labels") if isinstance(spec, dict) else None
        if not isinstance(labels, dict) or id(labels) in seen:
            continue
        seen.add(id(labels))
        for label, items in labels.items():
            if not isinstance(items, list) or id(items) in seen:
                continue
            seen.add(id(items))
            for index, item in enumerate(items):
                if not isinstance(item, dict) or id(item) in seen:
                    continue
                seen.add(id(item))
                if isinstance(item.get("pattern"), str):
                    name = item.get("name")
                    where = f"questions.{question}.labels.{label}[{index}]"
                    if isinstance(name, str):
                        where += f" ({name})"
                    yield where, item


def schema_patterns(schema: Any) -> Iterator[tuple[str, str]]:
    """(where, pattern) for every string `pattern` and every key of a `patternProperties` object
    in an input schema (jsonschema runs both with `re.search`). The whole document is searched,
    as a `$ref` can make any object in it a schema; each object once, by identity."""
    stack: list[tuple[str, Any]] = [("", schema)]
    seen: set[int] = set()
    found = []
    while stack:
        path, node = stack.pop()
        if not isinstance(node, dict | list) or id(node) in seen:
            continue
        seen.add(id(node))
        items = node.items() if isinstance(node, dict) else enumerate(node)
        for key, value in items:
            here = f"{path}/{key}" if path else str(key)
            if key == "pattern" and isinstance(node, dict) and isinstance(value, str):
                found.append((here, value))
            if key == "patternProperties" and isinstance(node, dict) and isinstance(value, dict):
                found += [(f"{here}/{_shortened(text)}", text) for text in value]
            stack.append((here, value))
    yield from sorted(found)


def _shortened(text: str, limit: int = 40) -> str:
    """A pattern named in a location, cut to `limit` characters."""
    return text if len(text) <= limit else text[:limit] + "..."
