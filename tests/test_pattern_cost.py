# SPDX-License-Identifier: Apache-2.0
"""What checking one pattern costs is bounded by reading it, before anything is compiled
(core/patterns.py, core/re2_syntax.py).

`patterns.problem("a{1,99999}", bounded=True)` took 13 s inside `re2.compile`, which holds the
interpreter, and then accepted the pattern; the time grew with the square of the count, and the
only bound, a size of 1,000,000, admitted far more. Three more were found beside it: a count
around nothing but boundaries has no size at all and was written out for RE2 once for each
thousand (`(?:\\b){1,4294967294}`: 60 MB), a boundary on each side of counts inside each other
wrote what they hold again at every level (megabytes from a few hundred characters), and a class
of a wide range costs `re` a walk over every character it names, in every pattern, on either
engine. Each is refused now, in words, in the time the tests below hold every check to."""

from __future__ import annotations

import re
import shutil
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml

from mendari.core import patterns, re2_syntax
from mendari.core.agent import PatternsRefused, authored_patterns, load_agent
from mendari.errors import AgentValidationError
from tests.conftest import DEMO_AGENT_DIR, FIXTURE_AGENTS, TRIAGE_DIR, cpu_time
from tests.support.timing import time_bound

# The most of this thread's CPU one check may take, wherever the tests run. On the machine the
# bounds were chosen on (2026-12-05, ten cores, at a load of 4 to 5), the slowest pattern within
# them took 0.27 s and the slowest refusal 0.08 s: the slowest of `WITHIN` below, and of 9,337
# patterns a random search then made from the same parts (counts, classes, boundaries, towers of
# groups, hundreds of different characters), each checked on both engines with nothing compiled
# before. Two seconds leaves room for a machine a few times slower (CI's are about half as fast:
# tests/baselines/mutation_job.json) and none for what was found: 13 s, and longer by the square.
CHECK_S = time_bound(2.0)
WIDE = "[\x00-￿]"  # 65,536 characters by one range
TOWER = "\\b" + "(?:" * 150 + "a" + ")+" * 150 + "\\b"  # counts inside each other, between two \b
LETTERS = [chr(code) for code in range(0x100, 0x100 + 660)]
I = re.IGNORECASE  # noqa: E741 (as `re` names it)


@pytest.fixture(autouse=True)
def _nothing_compiled_before() -> Iterator[None]:
    """Each test checks its patterns as a process meets them first: nothing compiled is kept
    from before. The tables the rewriting reads `re`'s classes and case from are the process's,
    built once whatever the pattern (0.6 s), and no pattern's own cost: built before."""
    import re2

    for flags in (0, I):
        re2_syntax.translate("\\bk\\w\\d\\s\\b", flags)
    patterns._re2.cache_clear()
    re2.purge()  # the binding keeps the last patterns it compiled, too
    re.purge()
    yield
    patterns._re2.cache_clear()


def checked(text: str, flags: int = 0, *, bounded: bool) -> tuple[str | None, float]:
    """What `patterns.problem` says of a pattern, and the CPU time of this thread it took."""
    with cpu_time() as spent:
        problem = patterns.problem(text, flags, bounded=bounded)
    return problem, spent()


# -- refused by reading it ------------------------------------------------------------------------

TOO_MANY_COPIES = [
    "a{1,99999}",  # the finding: 13 s to compile, then accepted
    "a{1,3001}",
    "a{3001}",
    "(?:ab){1,1501}",
    "(?:a{1,31}){1,97}",
    "x.{0,1000}x.{0,1000}x.{0,1000}y",
    "(?:\\b){1,3001}",  # of size 0: `size` counts no boundary
    "(?:(?:\\b\\B)|(?:^\\b)){0,751}",  # of size 0, and RE2 compiles every copy
    "(?:\\b){1,4294967294}",  # written out for RE2, 60 MB
    "(?:^){0,4294967294}",
    "(?:(?:(?:a{99999}){99999}){99999}){99999}",
]


@pytest.mark.parametrize("pattern", TOO_MANY_COPIES)
def test_a_pattern_of_more_than_3000_copies_is_refused_before_it_is_written_or_compiled(
    monkeypatch: pytest.MonkeyPatch, pattern: str
) -> None:
    def never(*args: object) -> str:
        raise AssertionError("written out for RE2")

    monkeypatch.setattr(re2_syntax, "translate", never)
    problem, took = checked(pattern, bounded=True)
    assert problem == (
        "too large for RE2 (the engine agents from a registry or a store run on): its counts "
        "make more than 3,000 copies of its parts (a{1,50} is 50; a boundary or an anchor "
        "under a count is a part too); use smaller counts, or split it into several rules"
    )
    assert took < CHECK_S
    # An agent the deployment owns runs it on `re`, which compiles a count as a count.
    assert patterns.problem(pattern) is None


def test_counts_inside_each_other_are_refused_whatever_they_would_be_written_out_as() -> None:
    """Never run on the code before: written out, its counts over 1,000 came to more than a
    machine holds (4,294,967 copies of 60 MB)."""
    problem, took = checked("(?:(?:\\b){1,4294967294}){1,4294967294}", bounded=True)
    assert problem is not None and problem.startswith("too large for RE2")
    assert took < CHECK_S


WRITTEN_TOO_LONG = [
    ("\\w" * 90, 0),  # 12,000 characters each
    ("\\W" * 100, 0),
    ("\\b\\w\\b" * 90, 0),
    ("\\b[^a]\\b" * 60, I),
    (TOWER, 0),  # 3 copies; written out, megabytes
    (TOWER.replace("a", "é"), I),
    ("\\b" + "(?:" * 60 + "\\w" + ")+" * 60 + "\\b", 0),
]


@pytest.mark.parametrize(("pattern", "flags"), WRITTEN_TOO_LONG)
def test_a_pattern_written_out_as_more_than_a_million_characters_is_refused_as_it_is_written(
    monkeypatch: pytest.MonkeyPatch, pattern: str, flags: int
) -> None:
    import re2

    def never(*args: object) -> None:
        raise AssertionError("compiled")

    monkeypatch.setattr(re2, "compile", never)
    assert re2_syntax.copies(pattern, flags) <= patterns.MAX_RE2_COPIES
    problem, took = checked(pattern, flags, bounded=True)
    assert problem is not None and problem.startswith(
        "too large for RE2 (the engine agents from a registry or a store run on): written out "
        "for it, the pattern is longer than 1,000,000 characters"
    )
    assert took < CHECK_S
    with pytest.raises(re2_syntax.Unsupported):
        re2_syntax.translate(pattern, flags)


@pytest.mark.parametrize("bounded", [False, True], ids=["re", "re2"])
@pytest.mark.parametrize("flags", [0, I], ids=["as-written", "case-ignored"])
def test_classes_that_name_more_than_a_million_characters_by_ranges_are_refused_on_either_engine(
    bounded: bool, flags: int
) -> None:
    """`re` walks every character a range names when it compiles a class, and so does the
    rewriting for RE2 where case is ignored (it asks `re` which characters the class matches):
    400 such classes, 2,000 characters of pattern, took 1.3 s."""
    problem, took = checked(WIDE * 16, flags, bounded=bounded)
    assert problem == (
        "its classes name more than 1,000,000 characters by ranges (a range such as "
        "[\\u0000-\\uffff] names 65,536): narrow them, or say what a class leaves out ([^...])"
    )
    assert took < CHECK_S
    distinct = "".join(f"[{chr(low)}-￿]" for low in range(16))
    assert checked(distinct, flags, bounded=bounded)[0] == problem
    # Fifteen of them, and a class that says what it leaves out, are within the bound.
    assert checked(WIDE * 15, flags, bounded=bounded)[0] is None
    assert checked("[^\x00-\x1f]" * 300, flags, bounded=bounded)[0] is None
    # A range above U+FFFF costs `re` nothing: it compiles it as a range.
    assert checked("[\U00010000-\U0010ffff]" * 100, flags, bounded=bounded)[0] is None


def test_the_bounds_are_checked_in_the_order_that_keeps_each_cheap() -> None:
    """Its length before it is parsed, its syntax before anything is counted, its copies before
    it is written out: each check's own cost is bounded by the one before it."""
    assert patterns.problem("a" * 2_001, bounded=True) == "longer than 2000 characters"
    said = patterns.problem("a{1,99999}(", bounded=True)
    assert said is not None and said.startswith("invalid regular expression: ")
    said = patterns.problem(WIDE * 16 + "a{1,99999}", bounded=True)
    assert said is not None and said.startswith("its classes name more than 1,000,000")
    said = patterns.problem("\\w" * 90 + "a{1,99999}", bounded=True)
    assert said is not None and "copies of its parts" in said


def test_one_pattern_may_be_as_large_as_all_an_agents_together_and_no_larger() -> None:
    from mendari.core import caps

    assert patterns.MAX_RE2_COPIES == caps.MAX_AGENT_PATTERN_SIZE == 3_000
    assert patterns.MAX_CLASS_CHARS == re2_syntax.MAX_WRITTEN == 1_000_000


# -- within the bounds: checked in the stated time ------------------------------------------------

WITHIN = [
    # The largest counts: RE2's time to compile a count of one character grows with its square.
    ("a{1,3000}", 0),
    ("k{1,3000}", I),
    (".{0,3000}", 0),
    ("\\d{1,3000}", 0),
    ("\\S{1,3000}", 0),
    ("[^a]{1,3000}", I),
    ("a{0,3000}?", 0),
    ("(?:a|\\b){0,1500}", 0),
    # Boundaries, each its own copy (a \B where the text may be empty is refused: \b here).
    ("(?:(?:\\b\\b)|(?:^\\b)){0,750}", 0),
    ("a{1,1000}b{1,1000}c{1,1000}", 0),
    ("(?:a{1,31}){1,32}", 0),
    ("x.{0,1000}x.{0,1000}y", 0),
    # The classes RE2 compiles into the most: these use most of its memory for one pattern.
    ("\\w{1,300}", 0),
    ("[^\\W\\d_]{1,300}", 0),
    ("(?:\\w{1,20}\\s?){1,20}", 0),
    ("\\Bitis\\s(?:\\w{1,20}\\s?){1,20}:", I),
    # The longest written out: just under a million characters. With a boundary beside each
    # class RE2 compiles them into most of its memory too: the slowest check found, 0.27 s.
    ("\\b\\W" * 92, 0),
    ("\\b" + "\\b\\W\\b" * 84, re.MULTILINE),
    ("\\w" * 84, 0),
    ("\\b\\w\\b" * 20, 0),
    ("\\b\\w+\\b" * 20, I),
    ("\\b" + "(?:" * 40 + "a" + ")+" * 40 + "\\b", 0),
    # The most to work out: a boundary beside each of hundreds of different characters, and
    # five hundred different classes that say what they leave out (0.6 s, before the rewriting
    # asked `re` about the class without its `^`).
    ("".join(f"[^{chr(code)}]" for code in range(0x531, 0x531 + 500)), I),
    ("".join(f"[^{chr(code)}]" for code in range(0x391, 0x391 + 500)), I | re.ASCII),
    ("".join("\\b" + letter for letter in LETTERS), I),
    ("".join("\\b" + letter + "\\b" for letter in LETTERS[:330]), 0),
    ("".join(f"\\b[^{letter}]" for letter in LETTERS[:40]), I),
    ("".join(f"[{letter}-{chr(ord(letter) + 40)}]" for letter in LETTERS[:400]), I),
    # The most characters named by ranges.
    (WIDE * 15, I),
    ("".join(f"[{chr(low)}-￿]" for low in range(15)), I),
    # The longest pattern.
    ("a" * 2_000, I),
    ("(?:" * 200 + "a" + ")" * 200, 0),
]


@pytest.mark.parametrize("bounded", [False, True], ids=["re", "re2"])
@pytest.mark.parametrize(("pattern", "flags"), WITHIN)
def test_no_pattern_within_the_bounds_takes_long_to_check_on_either_engine(
    pattern: str, flags: int, bounded: bool
) -> None:
    """The slowest found for each thing a check does, each just inside its bound: one count of
    3,000, the classes RE2 compiles into most of its memory, a million characters written out,
    a boundary beside every character of the longest pattern, fifteen classes of a whole
    range. Each is an agent pattern, and each check is over in `CHECK_S`."""
    assert len(pattern) <= patterns.MAX_PATTERN_CHARS
    problem, took = checked(pattern, flags, bounded=bounded)
    assert problem is None
    assert took < CHECK_S


REFUSED_BY_RE2_ITSELF = [
    ("\\w{1,1000}", "too large for RE2"),
    ("(?:a{1,50}){1,50}", "repeats nested inside each other"),
    ("(?:\\w{1,30}\\s?){1,30}", "too large for RE2"),
]


@pytest.mark.parametrize(("pattern", "says"), REFUSED_BY_RE2_ITSELF)
def test_what_only_re2_can_refuse_is_refused_in_the_same_time(pattern: str, says: str) -> None:
    """Within every bound, RE2 still refuses a pattern its own memory or its own limit on counts
    inside each other does not take: it finds out soon."""
    assert re2_syntax.copies(pattern) <= patterns.MAX_RE2_COPIES
    problem, took = checked(pattern, bounded=True)
    assert problem is not None and says in problem
    assert took < CHECK_S


# -- an agent's patterns --------------------------------------------------------------------------


def declared() -> list[tuple[str, str, int]]:
    """(where, pattern, flags) of every pattern the bundled demo agent and the fixture agents
    declare."""
    roots = [DEMO_AGENT_DIR, *sorted(FIXTURE_AGENTS.iterdir())]
    found = []
    for root in roots:
        if (root / "agent.yaml").is_file():
            found += [
                (f"{root.name}: {where}", text, flags)
                for where, text, flags in authored_patterns(load_agent(root))
            ]
    return found


def test_no_pattern_the_demo_agent_or_a_fixture_agent_declares_is_near_a_bound() -> None:
    """Measured on 2026-12-05: 52 patterns, the largest 101 copies, the longest written out
    2,617 characters (with Python 3.12's tables of which characters are letters: 2,541 with
    3.11's), none with a range in a class. Every one loads on either engine, with a tenth of
    each bound to spare."""
    found = declared()
    assert len(found) >= 52
    for where, text, flags in found:
        assert patterns.problem(text, flags, bounded=False) is None, where
        assert patterns.problem(text, flags, bounded=True) is None, where
        assert re2_syntax.copies(text, flags) * 10 <= patterns.MAX_RE2_COPIES, where
        assert len(re2_syntax.translate(text, flags)) * 10 <= re2_syntax.MAX_WRITTEN, where
        assert patterns.class_chars(text, flags) * 10 <= patterns.MAX_CLASS_CHARS, where
    assert max(re2_syntax.copies(text, flags) for _, text, flags in found) == 101
    longest = max(len(re2_syntax.translate(text, flags)) for _, text, flags in found)
    assert 2_000 < longest < 3_000  # a class is written out from this Python's own tables


RULES = "logic/screen_rules.yaml"


def triage_with(base: Path, *added: str) -> Path:
    """A copy of the triage fixture with these patterns added to its screen's same-day rules,
    as another version of it (a changed copy of the tests' own version takes no place)."""
    root = base / "agent"
    shutil.copytree(TRIAGE_DIR, root)
    manifest = (root / "agent.yaml").read_text()
    assert manifest.count("\nversion: 1.0.0\n") == 1
    (root / "agent.yaml").write_text(manifest.replace("\nversion: 1.0.0\n", "\nversion: 9.0.0\n"))
    rules = yaml.safe_load((root / RULES).read_text())
    urgent = rules["questions"]["urgency"]["labels"]["yes"]
    urgent += [{"name": f"added{i}", "pattern": text, "weight": 1} for i, text in enumerate(added)]
    (root / RULES).write_text(yaml.safe_dump(rules, sort_keys=False, allow_unicode=True))
    return root


def compiles(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every pattern RE2 is asked to compile from here on."""
    import re2

    asked: list[str] = []
    compile_ = re2.compile

    def counted(pattern: Any, options: Any = None) -> Any:
        asked.append(pattern)
        return compile_(pattern, options)

    monkeypatch.setattr(re2, "compile", counted)
    return asked


@pytest.mark.parametrize("origin", ["hub", "store"])
def test_an_agent_from_a_registry_or_a_store_with_the_patterns_of_the_finding_is_refused_at_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, origin: Any
) -> None:
    """One rule's pattern ending in `x{1,99999}`: 13 s of `load_agent`, the interpreter held,
    and then refused for its patterns' size, a cap applied after the compile."""
    root = triage_with(tmp_path, "chest (pain|pressure|tightness)x{1,99999}")
    asked = compiles(monkeypatch)
    with cpu_time() as spent, pytest.raises(PatternsRefused) as refused:
        load_agent(root, origin=origin)
    assert spent() < CHECK_S
    assert asked == []  # nothing was compiled: not this pattern, and none of the agent's others
    (problem,) = refused.value.patterns
    assert problem.startswith(
        f"{RULES}: questions.urgency.labels.yes[5] (added0): too large for RE2 "
    )
    assert "more than 3,000 copies of its parts" in problem


@pytest.mark.parametrize("origin", ["hub", "store"])
def test_an_agents_size_cap_is_applied_before_any_of_its_patterns_is_compiled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, origin: Any
) -> None:
    """Each pattern within every bound of its own, and together past the 3,000 an agent's
    patterns come to on one input: refused by the cap, with no pattern compiled for it."""
    root = triage_with(tmp_path, "a{1,900}b", "c{1,900}d", "e{1,900}f")
    asked = compiles(monkeypatch)
    with pytest.raises(AgentValidationError) as refused:
        load_agent(root, origin=origin)
    assert not isinstance(refused.value, PatternsRefused)
    (problem,) = refused.value.problems
    assert problem.startswith("its patterns' size comes to 3,")
    assert asked == []
    # The same agent within the cap loads, each of its patterns compiled once.
    within = triage_with(tmp_path / "within", "a{1,900}b", "c{1,900}d")
    loaded = load_agent(within, origin=origin)
    assert loaded.bounded and len(asked) == len(authored_patterns(loaded))


def test_an_agent_the_deployment_owns_loads_the_same_patterns_as_before(tmp_path: Path) -> None:
    """On `re`, a count is compiled as a count: none of the bounds on what RE2 is written and
    compiled is an owned agent's."""
    root = triage_with(tmp_path, "x{1,99999}", TOWER, "\\w" * 90, "a{1,900}b", "c{1,900}d{1,900}")
    with cpu_time() as spent:
        loaded = load_agent(root)
    assert not loaded.bounded and spent() < CHECK_S


# -- the rewriting's parts ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("pattern", "size", "copies"),
    [
        ("a{1,50}", 50, 50),
        ("a{5,}", 5, 5),
        ("\\w+", 1, 1),
        ("x*", 1, 1),
        ("abc|de", 5, 5),
        ("(?:\\bno\\b ?){1,10}", 30, 50),
        ("^a$", 1, 3),
        ("\\b", 0, 1),
        ("(?:\\b){1,3001}", 0, 3_001),
        ("(?:){0,7}", 0, 7),
        ("(?:(?:\\b\\B)|(?:^\\b)){0,750}", 0, 3_000),
        ("(?:(?:a{1,10}){1,10}){1,10}", 1_000, 1_000),
        ("(?=a{99999})", 0, 1),
        ("", 0, 0),
    ],
)
def test_copies_counts_every_part_where_size_counts_what_reads_a_character(
    pattern: str, size: int, copies: int
) -> None:
    assert re2_syntax.size(pattern) == size
    assert re2_syntax.copies(pattern) == copies
    assert re2_syntax.copies(pattern) >= re2_syntax.size(pattern)


@pytest.mark.parametrize(
    ("pattern", "chars"),
    [
        ("abc", 0),
        ("[abc]", 0),
        ("[a-z]", 26),
        ("[a-zA-Z0-9_]", 62),
        ("[^a-z]", 26),
        (".", 0),
        ("\\w\\d\\s[\\w-]", 0),
        ("[\x00-\uffff]", 65_536),
        ("[\x80-\U0010ffff]", 65_408),  # counted to U+FFFF: past it, `re` compiles a range
        ("[\U00010000-\U0010ffff]", 0),
        ("[a-z]{1,50}", 26),  # once: a count is compiled as a count
        ("(?:[a-c]|[d-f])+", 6),
        ("(?i:[a-c])(?s:[d-f])", 6),
        ("x(?=[a-c])(?![d-f])(?<=[g-i])(?<![j-l])", 12),
        ("(?>[a-c])[d-f]*+[g-i]++", 9),
        ("([a-c])?(?(1)[d-f]|[g-i])(?(1)[j-l])", 12),
    ],
)
def test_class_chars_counts_what_re_walks_to_compile_a_class(pattern: str, chars: int) -> None:
    """Every range of every class, wherever the class stands: in a group, an alternative, a
    count, a lookaround, an atomic group, a conditional (all of which `re` compiles, and an
    owned agent may use)."""
    assert patterns.class_chars(pattern) == chars
    assert patterns.class_chars(pattern, I) == chars


def test_what_only_compiling_tells_is_still_told_on_either_engine() -> None:
    """Reading a pattern refuses what reading can tell; `re` and RE2 still refuse the rest when
    they compile it: `re` a lookbehind of no fixed width, RE2 counts inside each other."""
    wide = "(?<=a+)b"
    assert patterns.read_problem(wide) is None
    assert patterns.problem(wide) == (
        "invalid regular expression: look-behind requires fixed-width pattern"
    )
    nested = "(?:a{1,50}){1,50}"
    assert patterns.read_problem(nested, bounded=True) is None
    assert patterns.problem(nested, bounded=True) == (
        "repeats nested inside each other multiply past 1,000, the most RE2 (the engine agents "
        "from a registry or a store run on) allows (e.g. (?:a{1,50}){1,50}): use smaller counts"
    )
    # And reading tells what RE2 cannot run, with nothing compiled.
    said = patterns.read_problem("(?<=a)b", bounded=True)
    assert said is not None and said.startswith("uses a lookahead or lookbehind")


@pytest.mark.parametrize(
    ("pattern", "written"),
    [
        ("(?:){2,5}x", "x"),  # a count around nothing is nothing
        ("a{0}b", "b"),
        ("a{0,0}?b", "b"),
        ("a{2,}", "(?:a){2,}"),
        ("a{1200,}?", "(?:a){1000}(?:a){200}(?:a)*?"),
        ("a{1,2500}?", "(?:a){1}(?:a){0,1000}?(?:a){0,1000}?(?:a){0,499}?"),
        ("(?:\\b){2,2500}", "(?:\\b){2}(?:\\b){0,1000}(?:\\b){0,1000}(?:\\b){0,498}"),
    ],
)
def test_a_count_is_written_as_it_was(pattern: str, written: str) -> None:
    assert re2_syntax.translate(pattern) == written


def test_a_boundary_on_each_side_of_one_copy_is_written_as_around_the_character() -> None:
    around = re2_syntax.translate("\\b\u00e9\\b")
    assert re2_syntax.translate("\\b\u00e9{1}\\b") == around
    assert re2_syntax.translate("\\b(?:\u00e9){1}?\\b") == around


def test_the_characters_in_both_are_found_in_one_walk() -> None:
    """`_intersection` as it was, by complements merged and complemented again, gives the same
    ranges for the tables the rewriting uses and for ranges of every shape beside each other."""

    def as_it_was(a: re2_syntax.Ranges, b: re2_syntax.Ranges) -> re2_syntax.Ranges:
        complements = re2_syntax._complement(a) + re2_syntax._complement(b)
        return re2_syntax._complement(re2_syntax._merged(complements))

    merged = re2_syntax._merged
    tables = [
        re2_syntax._table(r"\w"),
        re2_syntax._table(r"\d"),
        re2_syntax._table(r"\s"),
        re2_syntax._non_ascii_word(),
        re2_syntax._not_non_ascii_word(),
        re2_syntax._cased()[1],
        re2_syntax._uncased(),
        re2_syntax._ASCII_WORD,
    ]
    edges = [0, 0x2F, 0x30, 0x39, 0x7F, 0xD7FF, 0xE000, 0xFFFF, 0x10FFFF]
    shapes: list[re2_syntax.Ranges] = [(), merged([(0, 0x10FFFF)]), merged([(5, 0xD7FF)])]
    shapes += [merged([(low, high)]) for low in edges for high in edges if low <= high]
    shapes += [merged([(low, low), (high, high)]) for low in edges for high in edges]
    shapes += [
        merged((code, code + 2) for code in range(0, 0x3000, step)) for step in (3, 4, 7, 64)
    ]
    for a in [*tables, *shapes]:
        for b in [*tables, *shapes]:
            assert re2_syntax._intersection(a, b) == as_it_was(a, b)
