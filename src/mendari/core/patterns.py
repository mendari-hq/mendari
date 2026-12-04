# SPDX-License-Identifier: Apache-2.0
"""Regular expressions an agent's author wrote, compiled when the agent loads, and the engine
that runs them.

An agent's rules patterns (`rules` providers, case ignored) and the `pattern` keywords and
`patternProperties` keys of its input schema are written in Python's `re` syntax. A pattern
that does not compile, or one too large, is the agent's problem: at load each is compiled as it
will run, at most `MAX_PATTERN_CHARS` long, and an agent holds at most `MAX_AGENT_PATTERNS`, so a
bad one is an `AgentValidationError` naming the agent, the file and the rule, never a traceback in
`mendari validate` or an error answer from `/api/health`.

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
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Protocol

from mendari.errors import MendariError

MAX_PATTERN_CHARS = 2_000
MAX_AGENT_PATTERNS = 500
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


# The most copies of characters, classes and `.`s (`re2_syntax.size`) a pattern may make for RE2.
# Past it, a pattern never fits `RE2_MAX_MEMORY` (`a{1000000}` does not), and it is refused
# before it is written out for RE2: a count over RE2's 1,000 is spelt out as counts one after
# another, so `(?:(?:a{99999}){99999}){99999}`, a few characters, would be written out as
# gigabytes.
MAX_RE2_SIZE = 1_000_000


@functools.lru_cache(maxsize=4_096)
def _re2(text: str, flags: int) -> _Re2Pattern:
    """`text` compiled for RE2, once: raises `re.error`, `Unsupported` or `re2.error`."""
    import re2

    from mendari.core.re2_syntax import Unsupported, size, translate

    if size(text, flags) > MAX_RE2_SIZE:
        raise Unsupported(_too_large())
    return _Re2Pattern(re2.compile(translate(text, flags), _options()))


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


def problem(text: str, flags: int = 0, *, bounded: bool = False) -> str | None:
    """Why `text` may not be an agent pattern compiled with `flags`, or None. A pattern of an agent
    on the bounded engine (`bounded`, `Agent.bounded`) must also run on RE2."""
    if len(text) > MAX_PATTERN_CHARS:
        return f"longer than {MAX_PATTERN_CHARS} characters"
    with warnings.catch_warnings():  # a FutureWarning is not a reason to refuse a pattern
        warnings.simplefilter("ignore")
        try:
            re.compile(text, flags)
        except (re.error, OverflowError, RecursionError, ValueError) as error:
            return f"invalid regular expression: {error}"
        if not bounded:
            return None
        import re2

        from mendari.core.re2_syntax import Unsupported

        try:
            _re2(text, flags)
        except Unsupported as error:
            return str(error)
        except re2.error as error:
            return _re2_problem(str(error))
        except (re.error, OverflowError, RecursionError, ValueError) as error:
            return f"invalid regular expression: {error}"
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


def rules_patterns(rules: Any) -> Iterator[tuple[str, str]]:
    """(where, pattern) for every pattern of a `rules` config, in the shape the provider reads
    (`questions.<q>.labels.<label>[i].pattern`). Each object is visited once, by identity, so a
    rule or a list of rules shared through YAML aliases is one rule, found where it first is.
    Anything else in the file is the provider's to refuse when it is built."""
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
                    yield where, item["pattern"]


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
