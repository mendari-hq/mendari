# SPDX-License-Identifier: Apache-2.0
"""The patterns of an agent the deployment does not own run on RE2, which never backtracks (plan
B11; core/patterns.py, core/re2_syntax.py): its rules and its input schema's `pattern`,
`patternProperties` and `additionalProperties` (and so `propertyNames`). Such an agent is here one
pulled from a registry whose digest is no bundled agent's (`tests/support/engine.py`). Every
agent the deployment owns runs on `re`, exactly as before. A pattern RE2 cannot run makes such
an agent invalid at load, saying what to write instead."""

from __future__ import annotations

import json
import re
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from jsonschema import Draft202012Validator

from mendari import AuditStore, Decision, load_agent
from mendari.core import caps, input_schema, patterns, re2_syntax
from mendari.core.agent import authored_patterns
from mendari.core.re2_syntax import translate
from mendari.core.registry import SearchPath, discover
from mendari.errors import AgentValidationError
from mendari.providers.rules import RulesProvider
from tests.conftest import DEMO_AGENT_DIR, FIXTURE_AGENTS, FIXTURE_NAMESPACE, ROOT
from tests.support.engine import RULES, SCHEMA, SORTER_ID, pulled, sorter
from tests.support.timing import time_bound

# Patterns that backtrack on `re` (seconds to hours on these texts), with a text that makes
# them: the classic shapes (ending `\Z`, and counting `+`, as a rule on RE2 must:
# `re2_syntax.each_match`), the probe's own slow pattern, and the last check's findings.
SLOW = [
    (r"(a+)+\Z", "a" * 9_999 + "!"),
    (r"(\w+\s?)+\Z", "word " * 1_999 + "!"),
    (r"(?:01){0,450}(?:01){0,450}(?:01){0,450}x", "01" * 5_000),  # size 2,701: under the cap
    (r"\bno\b.{0,300}\bno\b.{0,300}\bno\b.{0,300}\bfever\b", "no " * 3_333),
    (r"x.{0,1000}x.{0,1000}y", "x" * 10_000),
    (r"\d.{0,300}[a-z].{0,300}\d.{0,300}!", "0a" * 5_000),
    (r"\Bitis\s(?:\w{1,20}\s?){1,20}:", "arthritis " + "a" * 9_990),
    (r"(?:[a-z]\d)*x(?:\d[a-z])*\b", "x0" * 5_000),
    (r"(?:[ab][cd])*b?(?:[cd][ab])*!", "bc" * 5_000),
    ("[^\\W\\x00-ɏ]+\\s*[^\\W\\x00-ɏ]+!", "я" * 10_000),
    (r"[^.!?]+\?", "a" * 10_000),
]
IDS = [
    "nested",
    "words",
    "counts",
    "gaps",
    "x-gaps",
    "mixed-gaps",
    "suffix",
    "realigned",
    "optional-between",
    "cyrillic",
    "question",
]
# Each takes milliseconds, but `counts`: RE2's time is the text's length times the pattern's
# size (`re2_syntax.size`, capped by `core/caps.py`), and 2,700 counted copies take a tenth of a
# second on 10,000 characters.
LIMIT_S = time_bound(1.0)


def bounded_agent(
    base: Path,
    *,
    rules: Sequence[str] = (),
    schema: dict[str, Any] | None = None,
    agent_id: str = SORTER_ID,
    negatable: bool = False,
    negation_cues: Sequence[str] = (),
) -> Path:
    """The synthetic sorter under `base`, with `rules` as its billing patterns (each
    `negatable` as given, the agent's `negation_cues` these), its message up to 10,000
    characters, and `schema` merged into the message's schema. Loaded with `pulled`, it runs on
    the bounded engine; with `load_agent`, it is the deployment's own."""

    def billing(config: dict[str, Any]) -> None:
        if rules:
            config["questions"]["topic"]["labels"]["billing"] = [
                {"name": f"p{i}", "pattern": text, "weight": 8, "negatable": negatable}
                for i, text in enumerate(rules)
            ]
        if negation_cues:
            config["negation_cues"] = list(negation_cues)

    def message(document: dict[str, Any]) -> None:
        document["properties"]["message"]["maxLength"] = 10_000
        document["properties"]["message"].update(schema or {})

    return sorter(base, rules=billing, schema=message, agent_id=agent_id)


def billing_patterns(decision: Decision) -> list[Any]:
    """The compiled billing patterns of the fixture's rules provider."""
    provider = cast(RulesProvider, decision.providers["reader"])
    return [regex for _, regex in provider._compiled["topic"]["billing"]]


def timed(decision: Decision, inputs: dict[str, Any]) -> tuple[float, Any]:
    """The processor time one decision takes, and the decision."""
    started = time.process_time()
    result = decision.decide(inputs)
    return time.process_time() - started, result


# -- the engine ----------------------------------------------------------------------------------


@pytest.mark.parametrize(("pattern", "text"), SLOW, ids=IDS)
def test_a_bounded_agents_rules_decide_slow_patterns_fast(
    tmp_path: Path, pattern: str, text: str
) -> None:
    agent = pulled(bounded_agent(tmp_path, rules=[pattern]))
    decision = Decision(agent)
    timed(decision, {"message": "warm"})  # translation tables, compiled once a process
    seconds, result = timed(decision, {"message": text[:9_990]})  # with the key: 9,997
    assert seconds < LIMIT_S, f"{seconds:.2f} s"
    assert not result.rejected


@pytest.mark.parametrize(("pattern", "text"), SLOW, ids=IDS)
def test_a_bounded_agents_schema_patterns_decide_slow_patterns_fast(
    tmp_path: Path, pattern: str, text: str
) -> None:
    schema = {"not": {"pattern": pattern}}  # runs the pattern on every message
    root = bounded_agent(tmp_path, schema=schema)
    document = json.loads((root / SCHEMA).read_text())
    document["properties"]["extra"] = {"type": "object", "patternProperties": {pattern: {}}}
    document["properties"]["names"] = {"type": "object", "propertyNames": {"pattern": pattern}}
    (root / SCHEMA).write_text(json.dumps(document, ensure_ascii=False))
    decision = Decision(pulled(root))
    timed(decision, {"message": "warm"})
    part = text[:3_300]  # the message and two keys: 9,900 characters, with the keys' names
    inputs = {"message": part, "extra": {part + "1": 1}, "names": {part + "2": 1}}
    seconds, result = timed(decision, inputs)
    assert seconds < LIMIT_S, f"{seconds:.2f} s"
    assert not any("characters" in problem for problem in result.schema_problems)


def test_the_same_patterns_stay_on_re_in_any_other_agent(tmp_path: Path) -> None:
    """The deployment's own agent. Never run on the slow texts: `re` would take minutes."""
    root = bounded_agent(tmp_path, rules=[p for p, _ in SLOW], agent_id="local/visit-sorter")
    agent = load_agent(root)
    assert not agent.bounded
    for text, _ in SLOW:
        assert type(patterns.compile(text, patterns.RULES_FLAGS)) is re.Pattern
    decision = Decision(agent)
    compiled = billing_patterns(decision)
    assert all(type(regex) is re.Pattern for regex in compiled)
    assert [regex.pattern for regex in compiled] == [p for p, _ in SLOW]
    assert decision.decide({"message": "a question?"}).answers["topic"].label == "billing"
    validator = input_schema.validator(agent.input_schema)
    assert type(validator) is Draft202012Validator


def test_a_bounded_agents_rules_run_on_re2(tmp_path: Path) -> None:
    agent = pulled(bounded_agent(tmp_path, rules=[r"\bbill(?:ing)?\b"]))
    decision = Decision(agent)
    assert all(type(regex) is not re.Pattern for regex in billing_patterns(decision))
    assert decision.decide({"message": "A BILLING question"}).answers["topic"].label == "billing"
    assert decision.decide({"message": "billings"}).answers["topic"].label == "other"


@pytest.mark.parametrize(
    ("pattern", "says"),
    [
        (r"pain(?= now)", "a lookahead or lookbehind"),
        (r"(?<=chest )pain", "a lookahead or lookbehind"),
        (r"(?<!no )pain", "a negative lookahead or lookbehind"),
        (r"pain(?! free)", "a negative lookahead or lookbehind"),
        (r"(\w)\1", "a back reference"),
        (r"(?P<a>x)(?P=a)", "a back reference"),
        (r"(a)?(?(1)b|c)", "a conditional group"),
        (r"(?>pain)", "an atomic group"),
        (r"pain++", "a possessive quantifier"),
    ],
)
def test_a_pattern_re2_cannot_run_makes_a_bounded_agent_invalid(
    tmp_path: Path, pattern: str, says: str
) -> None:
    root = bounded_agent(tmp_path, rules=[pattern])
    with pytest.raises(AgentValidationError) as raised:
        pulled(root)
    (problem,) = raised.value.problems
    assert problem.startswith(f"{RULES}: questions.topic.labels.billing[0] (p0): uses {says}")
    assert "RE2 (the engine agents from a registry or a store run on) does not have: " in problem
    root = bounded_agent(tmp_path / "schema", schema={"pattern": pattern})
    with pytest.raises(AgentValidationError) as raised:
        pulled(root)
    (problem,) = raised.value.problems
    assert problem.startswith(f"input schema: properties/message/pattern: uses {says}")
    # The same pattern, in an agent the deployment owns, loads as before.
    load_agent(bounded_agent(tmp_path / "local", rules=[pattern], agent_id="local/sorter"))


@pytest.mark.parametrize(
    ("pattern", "says"),
    [
        (r"(?:a{1,50}){1,50}", "repeats nested inside each other multiply past 1,000"),
        (r"[\s\S]{0,1000}" * 40, "too large for RE2"),
    ],
)
def test_a_pattern_re2_cannot_compile_is_named(tmp_path: Path, pattern: str, says: str) -> None:
    with pytest.raises(AgentValidationError) as raised:
        pulled(bounded_agent(tmp_path, rules=[pattern]))
    (problem,) = raised.value.problems
    assert says in problem


def test_a_bounded_schema_may_not_hold_unevaluated_and_pattern_properties(
    tmp_path: Path,
) -> None:
    """jsonschema's `unevaluatedProperties` searches `patternProperties` with `re`."""
    schema = {"type": "object", "patternProperties": {"^x": {}}, "unevaluatedProperties": False}
    root = bounded_agent(tmp_path, schema={})
    document = json.loads((root / SCHEMA).read_text())
    document["properties"]["extra"] = schema
    (root / SCHEMA).write_text(json.dumps(document))
    with pytest.raises(AgentValidationError) as raised:
        pulled(root)
    (problem,) = raised.value.problems
    assert problem.startswith("input schema: properties/extra/unevaluatedProperties: ")
    load_agent(root)  # the same agent as the deployment's own: as before
    # Written down in the spec.
    pages = sorted((ROOT / "docs" / "spec").glob("agent-manifest*.md"))
    text = " ".join(" ".join(page.read_text().split()) for page in pages)
    assert "`unevaluatedProperties`" in text and "`unevaluatedItems`" in text


@pytest.mark.parametrize(
    ("pattern", "says", "never"),
    [
        (r"([a-z])\1", "e.g. (?:aa|bb) for ([ab])\\1", "write the group's pattern again"),
        (
            r"(?<!no )refill",
            "mark the rule negatable: true and list the word in negation_cues",
            "a class such as [^x]",
        ),
        (r"refill(?! now)", "say what must come there instead", "a class such as [^x]"),
    ],
)
def test_a_refused_pattern_says_what_to_write_instead(pattern: str, says: str, never: str) -> None:
    """The last check: "write the group's pattern again" turned `([a-z])\\1` into `[a-z][a-z]`,
    which matches "ab", and a negative lookbehind's advice never named negation_cues."""
    problem = patterns.problem(pattern, patterns.RULES_FLAGS, bounded=True)
    assert problem is not None and says in problem and never not in problem
    assert problem.endswith('(see "Patterns run on RE2" in docs/guides/authoring-an-agent.md)')


def test_a_deployment_without_bounded_agents_never_imports_re2(
    tmp_path: Path, prepare_child_store: Callable[[str | Path], None]
) -> None:
    """RE2, the rewriting and the caps are imported only for an agent the deployment does not
    own: the Vercel function (and every deployment until it runs one) loads none of them."""
    code = (
        "import sys, mendari.server.vercel, mendari.cli; "
        "print(sorted(m for m in ('re2', 'mendari.core.re2_syntax', 'mendari.core.caps') "
        "if m in sys.modules))"
    )
    target = tmp_path / "var" / "mendari.db"
    prepare_child_store(target)
    ran = subprocess.run(  # in a scratch folder: the entrypoint's app opens var/mendari.db there
        [sys.executable, "-c", code], cwd=tmp_path, capture_output=True, text=True, check=True
    )
    assert ran.stdout.strip() == "[]"
    with AuditStore(target, read_only=True) as store:
        assert store.verify()["ok"]


def test_a_bounded_agents_validator_checks_keys_and_texts_on_re2(tmp_path: Path) -> None:
    root = bounded_agent(tmp_path, schema={"pattern": r"^\S"})
    document = json.loads((root / SCHEMA).read_text())
    document["properties"]["codes"] = {
        "type": "object",
        "patternProperties": {r"^[a-z]+$": {"type": "integer"}},
        "propertyNames": {"pattern": r"^\w+$"},
        "additionalProperties": False,
    }
    (root / SCHEMA).write_text(json.dumps(document))
    agent = pulled(root)
    validator = input_schema.validator(agent.input_schema, bounded=True)
    assert type(validator) is not Draft202012Validator
    decision = Decision(agent)
    assert decision.validate({"message": "ok", "codes": {"ab": 1, "été": 2}}) == [
        "codes: has a field the schema does not allow"
    ]
    assert decision.validate({"message": " no"}) == [
        "message: does not match the pattern the schema requires"
    ]
    assert decision.validate({"message": "ok", "codes": {"ab": "x"}}) == [
        "codes/ab: must be of type integer"
    ]
    assert decision.validate({"message": "ok", "codes": {"a-b": 1}}) == [
        "codes: does not match the pattern the schema requires",  # propertyNames
        "codes: has fields the schema does not allow: a-b",
    ]
    messages = [e.message for e in validator.iter_errors({"message": "ok", "codes": {"A": 1}})]
    assert messages == ["'A' does not match any of the regexes: '^[a-z]+$'"]


def test_a_lone_surrogate_in_a_text_is_read_as_a_replacement_character(tmp_path: Path) -> None:
    agent = pulled(bounded_agent(tmp_path, rules=[r"bill.?\?"]))
    decision = Decision(agent)
    result = decision.decide({"message": "bill\ud800?"})
    assert result.answers["topic"].label == "billing"


# -- what the patterns mean ----------------------------------------------------------------------

# (pattern, flags, text): RE2 finds a match exactly where `re` does.
SAME = [
    (r"\bfever\b", re.I, "No FEVER today"),
    (r"\bmarché\b", 0, "au marché"),
    (r"\bmarché\b", 0, "au marchés"),
    (r"\b(?:fébrile|été)\b", 0, "un été chaud"),
    (r"\bé+\b", 0, "x ééé y"),
    (r"\b\w+\b", 0, "ñandú"),
    (r"\Bitis\b", re.I, "arthritis"),
    (r"\w+", 0, "naïve"),
    (r"\d+", 0, "pulse ٣٢"),
    (r"\s", 0, "a\u00a0b"),
    (r"\S+", 0, "\u3000x"),
    (r"(?a)\w+", 0, "été"),
    (r"(?a)\bete\b", 0, "été ete"),
    (r"[^\W\d_]+", 0, "42 да"),
    ("[^\\W\\x00-ɏ]+", 0, "abc я"),
    (r"foo$", 0, "foo\n"),
    (r"foo$", 0, "foo\nbar"),
    (r"(?:pain|ache)$", re.I, "an Ache\n"),
    (r"(?m)^bar$", 0, "foo\nbar\nbaz"),
    (r"(?m)pain$\W", 0, "chest pain\nnow"),
    (r"x\Z", 0, "x\n"),
    (r"\Ax", 0, "yx"),
    (r"a{,3}b", 0, "aaab"),
    (r"(?:01){0,1400}x", 0, "0101x"),
    (r"a{1500}", 0, "a" * 1_499 + "b" + "a" * 1_500),
    (r"a{1200,}b", 0, "a" * 1_300 + "b"),
    (r"a{2,1500}?b", 0, "c" + "a" * 1_501 + "b"),
    (r"(?i)ΣΑΣ", 0, "σας"),
    (r"(?i)straße", 0, "STRAẞE"),
    (r"kelvin", re.I, "\u212aelvin"),
    (r"(?i:A)a", 0, "aA Aa"),
    (r"(?-i:A)b", re.I, "aB AB"),
    (r"(?s:a.b)", 0, "a\nb"),
    (r"a.b", 0, "a\nb"),
    (r"a[^b]c", 0, "a\nc"),
    (r"(?x) a \  b # comment", 0, "a b"),
    (r"[\]\-^]+", 0, "x-]^"),
    (r"(?:a|ab)(?:c|bcd)", 0, "abcd"),
    (r"x*?y", 0, "xxy"),
    # Case, as `re` ignores it (the last check's findings): RE2 folds no case of its own.
    (r"i", re.I, "\u0131"),  # the dotless i
    (r"(?a)k", re.I, "\u212a"),  # the Kelvin sign, with (?a): ASCII only, as in `re`
    (r"ilaç", re.I, "İLAÇ KULLANIYORUM"),
    (r"[iı]laç", re.I, "İLAÇ"),  # noqa: RUF001
    (r"ağrı", re.I, "BAŞ AĞRISI"),  # noqa: RUF001
    (r"ishal", re.I, "İSHAL VAR"),
    (r"\bkriz\b", re.I, "KRİZ"),
    (r"(?:^|\W)πόνο(?:\W|$)", re.I, "οι πόνοι στο στήθος"),  # noqa: RUF001
    (r"πόνο\W", re.I, "πόνοι"),
    (r"[^\W\d_]+", re.I, "1ι"),  # noqa: RUF001
    (r"\w", re.I, "\u0345"),
    (r"[^a]", re.I, "A"),
    (r"(?i)[^\Wk]", 0, "\u212a1"),
]


@pytest.mark.parametrize(("pattern", "flags", "text"), SAME)
def test_re2_matches_where_re_does(pattern: str, flags: int, text: str) -> None:
    expected = re.search(pattern, text, flags)
    found = patterns.compile(pattern, flags, bounded=True).search(text)
    assert (found and found.start()) == (expected and expected.start()), translate(pattern, flags)


# (pattern, flags, text, RE2's answer): what still differs, written down in core/re2_syntax.py
# and the guide: a letter or digit outside ASCII just outside the match, whatever the pattern
# names next to the boundary, or inside it, where the pattern allows one on both sides of it.
DIFFERENT = [
    (r"\bpie", 0, "épie", True),
    (r"\bma\b", 0, "mañana", True),
    (r"\bрак\b", re.I, "практика", True),  # cancer, inside "practice"  # noqa: RUF001
    (r"\bболь\b", re.I, "больница", True),  # noqa: RUF001
    (r"\bπόνο\b", re.I, "πόνος", True),  # noqa: RUF001
    (r"\bmarché\b", re.I, "marchéñ", True),
    (r"\w\B\D", 0, "ñÉ", False),
    (r"é\Bé", 0, "éé", False),
]


@pytest.mark.parametrize(("pattern", "flags", "text", "on_re2"), DIFFERENT)
def test_the_differences_left_are_the_ones_written_down(
    pattern: str, flags: int, text: str, on_re2: bool
) -> None:
    assert bool(re.search(pattern, text, flags)) is not on_re2
    assert bool(patterns.compile(pattern, flags, bounded=True).search(text)) is on_re2
    written = " ".join((ROOT / "src" / "mendari" / "core" / "re2_syntax.py").read_text().split())
    assert '`\\bpie` also matches in "épie", `\\bma\\b` inside "mañana"' in written
    assert '`\\bрак\\b` inside "практика"' in written  # noqa: RUF001
    # Inside the match too: the docstring once said a boundary was right wherever the character
    # just outside the match is in ASCII.
    assert '`\\w\\B\\D` does not match "ñÉ" and `é\\Bé` not "éé"' in written
    guide = " ".join((ROOT / "docs" / "guides" / "authoring-an-agent.md").read_text().split())
    assert '`\\w\\B\\D` does not match "ñÉ"' in guide


# (pattern, flags, text, where `re` matches): a `$` (not multi-line) with more of the pattern
# after it, in the same sequence, after the group or alternatives holding it, or in the next copy
# of a count. Each matched elsewhere on RE2, or nowhere.
DOLLAR_THEN_MORE = [
    (r"pain$\W", 0, "chest pain\n", 6),
    (r"[a-z]$\Z", 0, "a\n", None),
    (r"(?:pain|ache)$\s", re.I, "an Ache\n", 3),
    (r"(?:fever$|cough)\b", re.I, "fever\n", 0),
    (r"(?:\s$){2}", 0, " \n", 0),
]


@pytest.mark.parametrize(("pattern", "flags", "text", "on_re"), DOLLAR_THEN_MORE)
def test_a_dollar_with_more_of_the_pattern_after_it_is_refused_on_re2(
    tmp_path: Path, pattern: str, flags: int, text: str, on_re: int | None
) -> None:
    """`re`'s `$` stops before a newline that ends the text without taking it, and what follows
    it matches from there; RE2's can only take that newline, so `pain$\\W` found "chest pain\\n"
    in `re` and not on RE2, and `[a-z]$\\Z` found "a\\n" on RE2 and not in `re`. Such a pattern
    makes an agent on the bounded engine invalid, saying what to write instead; a `$` that ends
    the pattern, or a multi-line one, means the same on both (`SAME`). The same pattern, in an
    agent the deployment owns, loads as before."""
    found = re.search(pattern, text, flags)
    assert (found and found.start()) == on_re
    problem = patterns.problem(pattern, flags, bounded=True)
    assert problem is not None
    assert problem.startswith("uses $ with more of the pattern after it, which RE2 (the engine ")
    assert "end the pattern with \\Z" in problem
    with pytest.raises(AgentValidationError) as raised:
        pulled(bounded_agent(tmp_path, rules=[pattern]))
    assert raised.value.problems == [f"{RULES}: questions.topic.labels.billing[0] (p0): {problem}"]
    load_agent(bounded_agent(tmp_path / "local", rules=[pattern], agent_id="local/sorter"))


def test_ignoring_case_matches_what_re_matches_for_every_class() -> None:
    """Every class `re` has, and letters case relates, with case ignored, on every character
    case relates and a sample of the rest: RE2 matches exactly the characters `re` matches."""
    every = "".join(chr(c) for c in range(0x3000) if not 0xD800 <= c <= 0xDFFF)
    every += "\u212a\u017f\u1fbe\u1e9e\U00010400\U00010428\U0001e900"
    for pattern in [
        r"\w",
        r"\W",
        r"\d",
        r"\D",
        r"\s",
        r"\S",
        r"[^\W\d_]",
        r"[\w-]",
        r"[^\s\d]",
        r"[a-z]",
        r"[^a-z]",
        r"[K]",
        r"[^ı]",  # noqa: RUF001
        r"i",
        r"I",
        r"ı",  # noqa: RUF001
        r"İ",
        r"ß",
        r"σ",  # noqa: RUF001
        r"ς",
        r"\u0345",
        r"µ",
        r".",
    ]:
        for flags in (re.I, re.I | re.A):
            expected = {m.start() for m in re.finditer(pattern, every, flags)}
            found = patterns.compile(pattern, flags, bounded=True)
            assert {m.start() for m in found.finditer(every)} == expected, (pattern, flags)


def maintained_agents() -> list[Any]:
    """The agents the deployment owns that the engine's tests read: the bundled demo agent and
    the test fixtures' agents (by their namespace, whatever else their folder holds)."""
    found = discover([SearchPath(FIXTURE_AGENTS, "maintained")]).agents
    fixtures = [agent for agent in found if agent.id.startswith(f"{FIXTURE_NAMESPACE}/")]
    return [*fixtures, load_agent(DEMO_AGENT_DIR)]


def maintained_cases() -> list[tuple[str, str, int, list[str]]]:
    """Every maintained pattern, with the texts of its agent's datasets and examples."""
    agents = maintained_agents()
    cases = []
    for agent in agents:
        texts: list[str] = []
        for path in sorted((agent.root / "data").glob("*.jsonl")):
            for line in path.read_text().splitlines():
                if line.strip():
                    texts += strings(json.loads(line))
        texts = sorted(set(texts))
        cases += [
            (agent.id, where, flags, [pattern, *texts])
            for where, pattern, flags in authored_patterns(agent)
        ]
    return cases


def strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [s for item in value.values() for s in strings(item)]
    if isinstance(value, list):
        return [s for item in value for s in strings(item)]
    return []


def test_every_maintained_pattern_means_the_same_on_re2() -> None:
    """The agents the deployment owns stay on `re`; their patterns, rewritten for RE2, find the
    same first match in every text of their datasets (and match themselves where they did).
    Every one runs on RE2: a lookaround (or anything else RE2 cannot run) in the demo agent or
    a test fixture's agent fails here."""
    cases = maintained_cases()
    differ, refused, compared = [], [], 0
    for agent_id, where, flags, (pattern, *texts) in cases:
        problem = patterns.problem(pattern, flags, bounded=True)
        if problem:
            refused.append((agent_id, where, problem))
            continue
        compared += 1
        expected = re.compile(pattern, flags)
        found = patterns.compile(pattern, flags, bounded=True)
        for text in texts:
            a, b = expected.search(text), found.search(text)
            if (a and a.start()) != (b and b.start()):
                differ.append((agent_id, where, text[:60]))
    assert refused == [] and differ == []
    assert compared == len(cases) > 40
    # Each agent's patterns are among them.
    assert {agent_id for agent_id, *_ in cases} == {agent.id for agent in maintained_agents()}


# -- parity with `re`: an empty text, a scoped `(?a:...)`, and match after match ------------------

# A `\B` that may be met in an empty text: `re` finds no `\B` there (before Python 3.14), RE2 did,
# so each matched "" on RE2 only, and a schema's `pattern: "\\B"` let an empty value through.
EMPTY_TEXT_NON_BOUNDARY = [r"\B", r"a*\B", r"\Ba*", r"x?\B", r"^\B$", r"\B\Z", r"(?:\B)", r"\B|x"]
# Beside a character the pattern must match there, it is met in no empty text.
NON_BOUNDARY_BESIDE_A_CHARACTER = [r"\Bitis", r"\w\B\w", r"(?:\B)?x", r"x*\Bx", r"(?:a\B|b)c"]


@pytest.mark.parametrize("pattern", EMPTY_TEXT_NON_BOUNDARY)
def test_a_non_boundary_an_empty_text_may_meet_is_refused_on_re2(
    tmp_path: Path, pattern: str
) -> None:
    assert re.search(pattern, "") is None or sys.version_info >= (3, 14)
    problem = patterns.problem(pattern, bounded=True)
    assert problem is not None and problem.startswith("uses \\B where the text may be empty")
    assert "\\Bitis" in problem
    with pytest.raises(AgentValidationError, match="where the text may be empty"):
        pulled(bounded_agent(tmp_path, schema={"pattern": pattern}))


@pytest.mark.parametrize("pattern", NON_BOUNDARY_BESIDE_A_CHARACTER)
def test_a_non_boundary_beside_a_character_runs_on_re2(pattern: str) -> None:
    assert patterns.problem(pattern, bounded=True) is None
    for text in ["", "x", "xx", "itis", "arthritis", "ab c", "ac", "bc", "aac"]:
        assert patterns.search(pattern, text, bounded=True) is (
            re.search(pattern, text) is not None
        )


# Classes `(?a:...)` makes match more than they do in Unicode: `re`'s search skips to where a
# match may begin by the class read as Unicode, and its match reads it as ASCII, so
# `re.search(r"(?a:\S)", "\xa0")` found nothing and RE2 (ASCII throughout) matched.
SCOPED_ASCII = [
    (r"(?a:\S)", "\xa0"),
    (r"(?a:\W)", "é"),
    (r"(?a:\D)", "٣"),
    (r"(?a:[\S])", "\u3000"),
    (r"(?a:[^\s])", "\x85"),
    (r"(?a:[^x\s])", "\xa0"),
    (r"(?a:x|\S)", "\xa0"),
    (r"(?:(?a:\S))", "\x1c"),
]


@pytest.mark.parametrize(("pattern", "text"), SCOPED_ASCII)
def test_a_class_a_scoped_ascii_widens_is_refused_on_re2(pattern: str, text: str) -> None:
    assert re.search(pattern, text) is None and re.compile(pattern).match(text) is not None
    problem = patterns.problem(pattern, bounded=True)
    assert problem is not None and "inside (?a:...)" in problem and "(?a) at the start" in problem


@pytest.mark.parametrize(
    "pattern",
    [
        *(r"(?a)\S", r"(?a)[^\s]", r"(?a:\s)", r"(?a:\w)", r"(?a:\d)", r"(?a:[^\S])"),
        # Classes whose categories, weighed together, are narrower in ASCII or the same.
        *(r"(?a:[^\W\d])", r"(?a:[\S\s])", r"(?a:[^\W\s])", r"(?a:[\w\W])"),
    ],
)
def test_ascii_for_the_whole_pattern_or_a_class_it_narrows_runs_on_re2(pattern: str) -> None:
    assert patterns.problem(pattern, bounded=True) is None
    found = patterns.compile(pattern, bounded=True)
    for character in ["\xa0", "\x85", "\x1c", "\u3000", "é", "٣", "a", " ", "_", "7"]:
        assert (found.search(character) is None) is (re.search(pattern, character) is None)


def _reader(cues: Sequence[str], window: int) -> RulesProvider:
    """A rules provider with only what `_matches` reads: its negation cues and window."""
    provider = object.__new__(RulesProvider)
    provider.rules = cast(Any, SimpleNamespace(negation_window=window))
    cue = "|".join(map(re.escape, cues))
    provider._negation = re.compile(rf"\b(?:{cue})\b", re.I)
    return provider


# (pattern, text, what is said): matches `re` and RE2 started in other places, so that a negation
# cue could come before every match on one and not on the other (the survey's cases): an empty
# match (`re` looks again at the same place, RE2 a character on), a count of what may match
# nothing (RE2 ends it elsewhere), and a `$` (`re` stops before a newline that ends the text).
EACH_MATCH = [
    (r"\b(?:|no\.)", "no.", "may match no characters at all"),
    (r"(?:K|^|\W)*", ".K", "may match no characters at all"),
    (r"(?:(?:.)??)+\W|\w", "xxx noxbut ", "repeats something that may match no"),
    (r"(?:(?: )*(?:\W)??){0,2}\s", ".  ", "repeats something that may match no"),
    (r"a$|\n", "no a\n", "uses $ in a rule"),
]


@pytest.mark.parametrize(("pattern", "text", "says"), EACH_MATCH)
def test_a_rule_whose_matches_re2_would_start_elsewhere_is_refused(
    tmp_path: Path, pattern: str, text: str, says: str
) -> None:
    flags = patterns.RULES_FLAGS
    on_re, on_re2 = re.compile(pattern, flags), patterns.compile(pattern, flags, bounded=True)
    assert {m.start() for m in on_re.finditer(text)} != {m.start() for m in on_re2.finditer(text)}
    assert patterns.problem(pattern, flags, bounded=True) is None  # it runs, alone
    problem = re2_syntax.each_match(pattern, flags)
    assert problem is not None and problem.startswith(says)
    cues = ["no", "but"]
    with pytest.raises(AgentValidationError) as raised:
        pulled(bounded_agent(tmp_path, rules=[pattern], negatable=True, negation_cues=cues))
    assert raised.value.problems == [f"{RULES}: questions.topic.labels.billing[0] (p0): {problem}"]
    local = tmp_path / "local"
    load_agent(bounded_agent(local, rules=[pattern], agent_id="local/sorter", negatable=True))
    # A schema reads only whether a pattern matches, where the two engines agree.
    assert patterns.problem(pattern, bounded=True) is None


@pytest.mark.parametrize(
    "pattern", [r"pain$", r"invoice$", *(pattern for pattern, _, _ in EACH_MATCH)]
)
@pytest.mark.parametrize(
    ("negatable", "cues"), [(False, ["no", "but"]), (True, []), (False, [])], ids=str
)
def test_a_rule_that_reads_no_negation_cue_keeps_what_re2_reads_alike(
    tmp_path: Path, pattern: str, negatable: bool, cues: list[str]
) -> None:
    """A rule not negatable, or an agent with no negation cues, reads only whether the pattern
    matches at all (`_matches` returns at the first match), where RE2 and `re` agree: such a
    rule loads, as it did before the check of where each match starts."""
    agent = pulled(
        bounded_agent(tmp_path, rules=[pattern], negatable=negatable, negation_cues=cues)
    )
    assert agent.bounded
    flags = patterns.RULES_FLAGS
    found = patterns.compile(pattern, flags, bounded=True)
    reader = _reader(cues or ["no"], 40)
    if not cues:
        reader._negation = None
    for text in ["", "my invoice", "my invoice\n", "invoice\ninvoice", "pain\n", "no.", ".K"]:
        assert (found.search(text) is None) is (re.search(pattern, text, flags) is None)
        on_re = re.compile(pattern, flags)
        assert reader._matches(found, text, negatable) is reader._matches(on_re, text, negatable)


def test_a_negatable_rule_in_quotes_is_read_as_the_provider_reads_it(tmp_path: Path) -> None:
    """`negatable: "true"` is negatable to the provider (pydantic reads it so), and so to the
    check: the check never reads a rule as reading no cue where the provider reads one."""

    def quoted(config: dict[str, Any]) -> None:
        config["negation_cues"] = ["no"]
        config["questions"]["topic"]["labels"]["billing"] = [
            {"name": "p0", "pattern": "pain$", "weight": 8, "negatable": "true"}
        ]

    with pytest.raises(AgentValidationError, match=r"uses \$ in a rule"):
        pulled(sorter(tmp_path, rules=quoted))


@pytest.mark.parametrize(("negatable", "checked"), [(True, True), ("yes", True), ("maybe", False)])
def test_the_check_reads_negatable_as_the_provider_does(negatable: Any, checked: bool) -> None:
    """A value the provider reads as a truth value is read so; one it refuses (`"maybe"`) is
    left to the provider, which says what is wrong with it."""
    rule = {"name": "p", "pattern": "pain$", "weight": 1, "negatable": negatable}
    rules = {"negation_cues": ["no"], "questions": {"q": {"labels": {"a": [rule]}}}}
    assert bool(caps.rules_problems(RULES, rules)) is checked


def test_a_pattern_re_refuses_is_left_to_the_check_that_says_why() -> None:
    assert re2_syntax.each_match("(", patterns.RULES_FLAGS) is None
    assert patterns.problem("(", patterns.RULES_FLAGS, bounded=True) is not None
    assert re2_syntax.each_match(r"(?:no )?pain(?m:$)", patterns.RULES_FLAGS) is None
    # One RE2 cannot run at all is told that first, not that it may match nothing.
    assert re2_syntax.each_match(r"(?=pain)", patterns.RULES_FLAGS) is None


# A `\B` beside what RE2 cannot run at all: the author is told of that first, not of the `\B`
# alone, whose fix would leave a pattern still refused.
@pytest.mark.parametrize(
    ("pattern", "says"),
    [
        (r"\B(?!x)", "negative lookahead"),
        (r"(?=x)\B", "lookahead"),
        (r"a++\B", "possessive quantifier"),
        (r"(?>a)\B", "atomic group"),
    ],
)
def test_what_re2_cannot_run_is_said_before_a_non_boundary(pattern: str, says: str) -> None:
    problem = patterns.problem(pattern, bounded=True)
    assert problem is not None and says in problem and "\\B where" not in problem


# What each refusal suggests writing instead is itself accepted, alone and as a rule.
@pytest.mark.parametrize(
    "pattern", [r"a*b", r"[\s,]*pain", r"a+", r"\bpain", r"pain\Z", r"pain\n?\Z", r"\Bitis"]
)
def test_what_a_refusal_suggests_is_accepted(pattern: str) -> None:
    flags = patterns.RULES_FLAGS
    assert patterns.problem(pattern, flags, bounded=True) is None
    assert re2_syntax.each_match(pattern, flags) is None


def test_every_maintained_rule_starts_its_matches_where_re_does() -> None:
    rules = [
        (agent_id, where, pattern)
        for agent_id, where, flags, (pattern, *_) in maintained_cases()
        if flags == patterns.RULES_FLAGS
    ]
    assert len(rules) > 40
    assert [r for r in rules if re2_syntax.each_match(r[2], patterns.RULES_FLAGS)] == []


# Generated patterns: the pieces that tell the engines apart (boundaries, anchors, the empty
# string, classes, a scoped ASCII), in sequences, alternatives and counts, as the survey drew them.
_ATOMS = st.sampled_from(
    [
        *(r"\b", r"\B", "$", "^", "", ".", "x", r"\W", "no", r"\.", " ", r"\w", r"\s", r"\n"),
        *(r"\Z", r"(?m:$)", r"(?m:^)", "a", r"[^x]", r"(?a:\S)", r"\d", "A", r"(?-i:a)"),
    ]
)
_QUANTIFIERS = st.sampled_from(["*", "+", "?", "*?", "??", "+?", "{0,2}", "{1,3}", "{2}"])
PATTERNS = st.recursive(
    _ATOMS,
    lambda inner: st.one_of(
        st.tuples(inner, inner).map("".join),
        st.tuples(inner, inner).map(lambda pair: f"(?:{pair[0]}|{pair[1]})"),
        st.tuples(inner, _QUANTIFIERS).map(lambda pair: f"(?:{pair[0]}){pair[1]}"),
    ),
    max_leaves=8,
)
# ASCII texts, in both cases (the rules fold case), and a newline: next to a letter or digit
# outside ASCII, a boundary is RE2's ASCII one where the pattern allows nothing there (a
# difference left, the module docstring's).
TEXTS = st.lists(
    st.sampled_from(["no", " ", ".", "x", "xx", "!", "but ", "\n", "a", "7", "A", "X", "NO"]),
    max_size=7,
).map("".join)
_DIFFERENTIAL = settings(max_examples=400, deadline=None, database=None)


@_DIFFERENTIAL
@given(pattern=PATTERNS, texts=st.lists(TEXTS, min_size=1, max_size=8))
def test_a_pattern_re2_runs_matches_the_texts_re_matches(pattern: str, texts: list[str]) -> None:
    """A schema's reading: whether a pattern matches, the empty text included."""
    if patterns.problem(pattern, bounded=True) is not None:
        return
    for text in ["", *texts]:
        assert patterns.search(pattern, text, bounded=True) is (
            re.search(pattern, text) is not None
        )


@_DIFFERENTIAL
@given(
    pattern=PATTERNS,
    texts=st.lists(TEXTS, min_size=1, max_size=8),
    window=st.sampled_from([1, 2, 3, 4, 40]),
)
def test_a_rule_re2_runs_starts_its_matches_where_re_does(
    pattern: str, texts: list[str], window: int
) -> None:
    """A rule's reading: where each match starts, one after another, and so whether a negation
    cue comes before every one (`RulesProvider._matches`)."""
    flags = patterns.RULES_FLAGS
    if patterns.problem(pattern, flags, bounded=True) or re2_syntax.each_match(pattern, flags):
        return
    on_re, on_re2 = re.compile(pattern, flags), patterns.compile(pattern, flags, bounded=True)
    reader = _reader(["no", "but"], window)
    for text in texts:
        starts = [m.start() for m in on_re.finditer(text)]
        assert [m.start() for m in on_re2.finditer(text)] == starts
        assert reader._matches(on_re2, text, True) is reader._matches(on_re, text, True)
