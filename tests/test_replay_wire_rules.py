# SPDX-License-Identifier: Apache-2.0
"""The replay wire's reader (`core/replay_wire.py`, ADR-0040), each rule at its edge and each
refusal by its own name.

`tests/test_policy_replay.py` and `tests/test_replay_documents.py` hold that a malformed
document is refused; here each rule of the reader is shown to be the one that refuses it (a
refusal names its rule, never the document), each bound is tried at its value and the next past
it (bytes, depth, values, a string's bytes, the sums of a policy's parts), each lexical rule
before any tree is built, and each comparison of a stored record with its detached member
(`Stored.agrees`), one disagreement at a time. Every document is synthetic."""

from __future__ import annotations

import copy
import json
from collections.abc import Callable
from typing import Any

import jsonschema
import pytest
from pydantic import ValidationError

from mendari.core import replay
from mendari.core import replay_wire as grammar
from mendari.core.canonical import canonical
from mendari.core.replay_arithmetic import bits
from tests.test_policy_replay import member, wire

Change = Callable[[dict[str, Any]], object]


def refused_for(value: dict[str, Any] | bytes, rule: str) -> None:
    data = value if isinstance(value, bytes) else wire(value)
    with pytest.raises(ValueError) as refused:
        grammar.read(data)
    assert type(refused.value) is ValueError and str(refused.value) == rule
    assert replay.verify(data).status == "invalid"


def read(value: dict[str, Any]) -> grammar.Member:
    return grammar.read(wire(value))


def changed(change: Change) -> dict[str, Any]:
    value = member()
    change(value)
    return value


def facts(value: dict[str, Any]) -> dict[str, Any]:
    found: dict[str, Any] = value["facts"]
    return found


def policy(value: dict[str, Any]) -> dict[str, Any]:
    found: dict[str, Any] = value["facts"]["evaluation"]
    return found


def rule(**given: Any) -> dict[str, Any]:
    found = {
        "question": 0,
        "labels": [0],
        "min_confidence": bits(0.0),
        "min_probability": None,
        "min_score": None,
        "max_score": None,
        "order": [],
        "mass": None,
        "outcome": "BLOCK",
        "recommendation": 0,
        "priority": None,
    }
    return found | given


def one_rule(value: dict[str, Any], **given: Any) -> None:
    policy(value)["rules"] = [rule(**given)]
    value["observed"]["rule"] = None


def upstream(*positions: int, prefix: int | None = None) -> list[dict[str, Any]]:
    return [
        {"position": n, "prefix": prefix, "state": "settled", "version": "same"} for n in positions
    ]


def before_policy(value: dict[str, Any]) -> None:
    value["branch"] = "refused"
    facts(value).update(evaluation=None, rejections=1, outputs=[])
    value["observed"].update(rule=None, recommendation=None)
    value.pop("bindings", None)


def refused_then(change: Change) -> Change:
    """The member refused before policy, then `change` made to it."""

    def apply(value: dict[str, Any]) -> None:
        before_policy(value)
        change(value)

    return apply


def proposal(**given: Any) -> dict[str, Any]:
    found = {
        "action": 0,
        "effect": "contact",
        "allow_auto": True,
        "refusal": None,
        "disputed": False,
        "free_text": False,
    }
    return found | given


# Each refusal of the reader, by the rule that names it.
REFUSALS: dict[str, tuple[str, Change]] = {
    "a branch the facts do not give": ("branch", lambda v: v.update(branch="refused")),
    "an unreadable source with a policy": ("branch", lambda v: facts(v).update(unreadable=1)),
    "no evaluation on the policy branch": (
        "branch",
        lambda v: facts(v).update(evaluation=None),
    ),
    "a duplicate output": ("duplicate", lambda v: facts(v).update(outputs=[0, 0])),
    "an earlier decision out of order": (
        "upstream order",
        lambda v: facts(v).update(upstream=upstream(1), after=[1]),
    ),
    "a prefix ahead of its decision": (
        "upstream prefix",
        lambda v: facts(v).update(upstream=upstream(0, prefix=1), after=[0]),
    ),
    "a prefix that names another prefix": (
        "upstream prefix",
        lambda v: facts(v).update(
            upstream=[*upstream(0, prefix=None), *upstream(1, prefix=0), *upstream(2, prefix=1)],
            after=[2],
        ),
    ),
    "earlier decisions and no link": ("after", lambda v: facts(v).update(upstream=upstream(0))),
    "a link to no earlier decision": (
        "after",
        lambda v: facts(v).update(upstream=upstream(0), after=[0, 5]),
    ),
    "the last earlier decision unlinked": (
        "unlinked ancestor",
        lambda v: facts(v).update(upstream=upstream(0, 1), after=[0]),
    ),
    "an output past the eighth": ("limits", lambda v: facts(v).update(outputs=[8])),
    "more than 2,048 limits": ("limits", lambda v: facts(v).update(limits=list(range(2049)))),
    "an action out of order": (
        "action order",
        lambda v: v["observed"]["actions"][0].update(position=1),
    ),
    "a binding before policy": (
        "no policy",
        refused_then(lambda v: v.update(bindings={"questions": [], "outputs": []})),
    ),
    "an output before policy": (
        "no policy",
        refused_then(lambda v: facts(v).update(outputs=[0])),
    ),
    "a rule before policy": (
        "no policy",
        refused_then(lambda v: v["observed"].update(rule=0)),
    ),
    "a recommendation before policy": (
        "no policy",
        refused_then(lambda v: v["observed"].update(recommendation=0)),
    ),
    "an output bound that is none": (
        "output binding",
        lambda v: v.update(
            bindings={"questions": [{"question": 0, "labels": [0, 1]}], "outputs": [1]}
        ),
    ),
    "a question bound that is not shown": (
        "question binding",
        lambda v: v.update(bindings={"questions": [], "outputs": [0]}),
    ),
    "a label bound past its question's": (
        "label binding",
        lambda v: (
            policy(v)["answers"][0].update(label=2),
            v.update(
                bindings={"questions": [{"question": 0, "labels": [0, 1, 2]}], "outputs": [0]}
            ),
        ),
    ),
    "a primary question past the questions": ("question", lambda v: policy(v).update(primary=1)),
    "a rule past the rules": ("rule", lambda v: v["observed"].update(rule=1)),
    "a recommendation past the labels": (
        "recommendation",
        lambda v: v["observed"].update(recommendation=2),
    ),
    "caps out of their kinds' order": (
        "cap order",
        lambda v: policy(v).update(
            caps=[{"kind": "repeat", "group": 0}, {"kind": "calibration", "group": 1}]
        ),
    ),
    "a review threshold over the automation threshold": (
        "threshold",
        lambda v: policy(v).update(review=bits(0.81)),
    ),
    "a label's threshold under the review threshold": (
        "label",
        lambda v: policy(v)["labels"][0].update(threshold=bits(0.49)),
    ),
    "a label past the labels": ("label", lambda v: policy(v)["labels"][0].update(label=2)),
    "a variant slot allowing nothing": (
        "variants",
        lambda v: policy(v)["variants"][0].update(allowed=[]),
    ),
    "an undeclared proposal with an effect": (
        "undeclared",
        lambda v: policy(v)["proposals"].append(proposal(action=None, refusal="undeclared")),
    ),
    "an undeclared proposal not refused": (
        "undeclared",
        lambda v: policy(v)["proposals"].append(proposal(action=None, effect=None)),
    ),
    "a declared proposal refused as undeclared": (
        "declaration",
        lambda v: policy(v)["proposals"][0].update(refusal="undeclared"),
    ),
    "a declared proposal with no effect": (
        "declaration",
        lambda v: policy(v)["proposals"][0].update(effect=None),
    ),
    "a declared proposal of an agent that declares none": (
        "declaration",
        lambda v: facts(v).update(declares_actions=False),
    ),
    "one action of two shapes": (
        "inconsistent action",
        lambda v: policy(v)["proposals"].append(proposal(allow_auto=False)),
    ),
    "an answer's label past its question's": (
        "answer",
        lambda v: (policy(v)["answers"][0].update(label=2), v.pop("bindings", None)),
    ),
    "a probability's label past its question's": (
        "answer",
        lambda v: (
            policy(v)["answers"][0]["probabilities"].append({"label": 2, "p": bits(0.0)}),
            v.pop("bindings", None),
        ),
    ),
    "an automated rule at clinical support": ("risk", lambda v: policy(v).update(risk=2)),
    "a rule's label past its question's": (
        "condition",
        lambda v: one_rule(v, labels=[2]),
    ),
    "a rule's recommendation past the labels": (
        "condition",
        lambda v: one_rule(v, recommendation=2),
    ),
    "a rule with nothing to match": ("empty", lambda v: one_rule(v, labels=[])),
    "a probability bound with a least confidence": (
        "probability",
        lambda v: one_rule(v, min_confidence=bits(0.5), min_probability=bits(0.8), order=[0]),
    ),
    "a probability bound with no label": (
        "probability",
        lambda v: one_rule(v, labels=[], min_score=bits(0.5), min_probability=bits(0.8)),
    ),
    "a probability bound of zero": (
        "probability",
        lambda v: one_rule(v, min_probability=bits(0.0), order=[0], mass=bits(0.9)),
    ),
    "an order with no probability bound": (
        "unexpected mass",
        lambda v: one_rule(v, order=[0]),
    ),
    "a mass with no probability bound": (
        "unexpected mass",
        lambda v: one_rule(v, mass=bits(0.9)),
    ),
    "a mass other than its operands'": (
        "mass",
        lambda v: policy(v)["rules"][0].update(mass=bits(0.7)),
    ),
}


@pytest.mark.parametrize("case", list(REFUSALS))
def test_each_rule_of_the_reader_refuses_by_its_own_name(case: str) -> None:
    name, change = REFUSALS[case]
    refused_for(changed(change), name)


def test_the_member_is_read() -> None:
    assert read(member()).facts.evaluation is not None


# Each edge of the reader's rules: the value at it reads; the one past it, refused by its name.
def questions_summing(total: int) -> list[int]:
    found = [255] * (total // 255)
    if total % 255:
        found.append(total % 255)
    return found


EDGES: dict[str, tuple[Change, Change, str]] = {
    "2,048 limits": (
        lambda v: facts(v).update(limits=list(range(2048))),
        lambda v: facts(v).update(limits=list(range(2049))),
        "limits",
    ),
    "the questions' labels sum to 16,384": (
        lambda v: policy(v).update(questions=questions_summing(16_384)),
        lambda v: policy(v).update(questions=questions_summing(16_385)),
        "limit",
    ),
    "the rules' labels sum to 8,192": (
        lambda v: (
            policy(v).update(rules=[rule(labels=[0] * 16)] * 512),
            v["observed"].update(rule=None),
        ),
        lambda v: (
            policy(v).update(rules=[rule(labels=[0] * 16)] * 511 + [rule(labels=[0] * 17)]),
            v["observed"].update(rule=None),
        ),
        "limit",
    ),
    "the variants allow 4,096": (
        lambda v: policy(v)["variants"][0].update(allowed=[0] * 4096),
        lambda v: policy(v)["variants"][0].update(allowed=[0] * 4097),
        "limit",
    ),
    "translations, limits and caps number 2,048": (
        lambda v: (
            policy(v).update(
                translated=list(range(1000)),
                caps=[{"kind": "calibration", "group": n} for n in range(48)],
            ),
            facts(v).update(limits=list(range(1000))),
        ),
        lambda v: (
            policy(v).update(
                translated=list(range(1000)),
                caps=[{"kind": "calibration", "group": n} for n in range(49)],
            ),
            facts(v).update(limits=list(range(1000))),
        ),
        "limit",
    ),
    "a review threshold equal to the automation threshold": (
        lambda v: policy(v).update(review=bits(0.8)),
        lambda v: policy(v).update(review=bits(0.8000000000000002)),
        "threshold",
    ),
    "a label's threshold equal to the review threshold": (
        lambda v: policy(v)["labels"][0].update(threshold=bits(0.5)),
        lambda v: policy(v)["labels"][0].update(threshold=bits(0.49999999999999994)),
        "label",
    ),
}


@pytest.mark.parametrize("case", list(EDGES))
def test_each_bound_of_the_reader_holds_at_its_edge(case: str) -> None:
    at, past, name = EDGES[case]
    read(changed(at))
    refused_for(changed(past), name)


def test_what_each_sum_counts_is_its_own() -> None:
    """Many caps and limits, few translations: the sum, not a difference, is held to 2,048."""

    def many(caps: int, translated: int) -> Change:
        return lambda v: (
            policy(v).update(
                translated=list(range(translated)),
                caps=[{"kind": "calibration", "group": n} for n in range(caps)],
            ),
            facts(v).update(limits=list(range(1000))),
        )

    refused_for(changed(many(1000, 49)), "limit")
    refused_for(changed(many(49, 1000)), "limit")


# -- what reads -----------------------------------------------------------------------------------


def test_a_rule_bound_by_scores_alone_reads() -> None:
    for bound in ("min_score", "max_score"):
        value = member()
        one_rule(value, labels=[], **{bound: bits(0.5)})
        read(value)


def test_proposals_refused_before_their_actions_were_named_read() -> None:
    """A composite's member and an undeclared proposal name no action and no effect."""
    for refusal in ("composite_member", "undeclared"):
        value = member()
        policy(value)["proposals"].append(proposal(action=None, effect=None, refusal=refusal))
        read(value)


def test_a_recommendation_no_answer_shows_is_bound_with_the_primary_question() -> None:
    value = member()
    policy(value)["questions"] = [3]
    value["observed"]["recommendation"] = 2
    value["bindings"] = {"questions": [{"question": 0, "labels": [0, 1, 2]}], "outputs": [0]}
    read(value)
    value["bindings"]["questions"][0]["labels"] = [0, 1]
    refused_for(value, "label binding")


def test_a_decision_with_no_recommendation_binds_only_what_its_answers_show() -> None:
    value = bound(member())
    value["observed"]["recommendation"] = None
    read(value)
    value["bindings"]["questions"][0]["labels"] = [0]
    refused_for(value, "label binding")


def test_a_failed_question_is_bound_with_no_label() -> None:
    value = member()
    policy(value)["questions"] = [2, 2]
    policy(value)["failures"] = [{"question": 1, "category": "timeout"}]
    value["bindings"] = {
        "questions": [{"question": 0, "labels": [0, 1]}, {"question": 1, "labels": []}],
        "outputs": [0],
    }
    read(value)
    value["bindings"]["questions"].pop()
    refused_for(value, "question binding")


# -- the revisions ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("format", "mendari.policy-replay/2"),
        ("policy", "mendari.policy/2"),
        ("arithmetic", "native"),
        ("spec", "0.3"),
    ],
)
def test_each_revision_another_reader_wrote_is_unsupported(key: str, value: str) -> None:
    data = member()
    data[key] = value
    with pytest.raises(grammar.Unsupported):
        read(data)
    assert replay.verify(wire(data)).status == "unsupported"


@pytest.mark.parametrize(
    "version",
    [
        "0.0.1",
        "0.5.1",
        "0.5.2",
        "0.5.3",
        "0.6.0",
        "0.6.1",
        "10.20.30",
        "1.0.0a1",
        "1.0.0b2",
        "1.0.0rc12",
        "1.0." + "0" * 28,
    ],
)
def test_the_engines_version_is_provenance_and_never_a_gate(version: str) -> None:
    data = {**member(), "engine": version}
    assert read(data).engine == version
    report = replay.verify(wire(data), candidate=True)
    assert (report.status, report.candidate) == ("same", "same")


@pytest.mark.parametrize(
    "version",
    [
        "",
        "0.6",
        "0.6.0.1",
        "v0.6.0",
        "0.6.0 ",
        " 0.6.0",
        "0.6.0\n",
        "0.6.0.dev1",
        "0.6.0+local",
        "0.6.0c1",
        "0.6.0rc",
        "\N{ARABIC-INDIC DIGIT ONE}.0.0",
        "1.0." + "0" * 29,
        "a@b.example",
    ],
)
def test_an_engine_that_is_no_version_is_invalid(version: str) -> None:
    data = {**member(), "engine": version}
    with pytest.raises(ValidationError):
        read(data)
    assert replay.verify(wire(data)).status == "invalid"
    # Python's `$` also takes a final newline; JSON Schema's, as the reader's, does not.
    newline = version.endswith("\n")
    assert newline or not jsonschema.Draft202012Validator(grammar.schema()).is_valid(data)


@pytest.mark.parametrize("key", ["policy", "engine", "arithmetic", "spec"])
def test_a_revision_that_is_no_text_is_refused(key: str) -> None:
    data = member()
    data[key] = 1
    refused_for(data, "revision")


@pytest.mark.parametrize(
    ("data", "rule"),
    [
        (b'{"format":1}', "format"),
        (b"{}", "format"),
        (b'{"format":"x","a":1}', "canonical"),
        (b"[1]", "canonical"),
        (b'{"b":1,"a":2}', "canonical"),
        (b"0", "canonical"),
        (b"[" * 17 + b"]" * 17, "size"),
        (b" " * grammar.MAX_BYTES, "atom"),
        (b" " * (grammar.MAX_BYTES + 1), "size"),
    ],
)
def test_a_document_is_read_only_whole_canonical_and_bounded(data: bytes, rule: str) -> None:
    refused_for(data, rule)


# -- the lexical rules, before any tree ----------------------------------------------------------


def lexically(text: str, *, member: bool = True) -> str | bool:
    try:
        return grammar.bounds(text, member=member)
    except ValueError as refused:
        return str(refused)


@pytest.mark.parametrize(
    ("text", "said"),
    [
        ("0", False),
        ('"x"', False),
        ("null", False),
        ("[0,true,null]", False),
        ('{"format":1}', False),
        ("]", "delimiter"),
        ("[X]", "atom"),
        ("[0X]", "atom"),
        ("[01]", "atom"),
        ("[", "unfinished"),
        ('{"a":', "unfinished"),
        ("[" * 16 + "]" * 16, False),
        ("[" * 17 + "]" * 17, "depth"),
        ('["' + "x" * 256 + '"]', False),
        ('["' + "x" * 257 + '"]', "string"),
        ('["' + "é" * 128 + '"]', False),
        ('["' + "é" * 128 + 'x"]', "string"),
    ],
)
def test_each_lexical_rule_of_a_member(text: str, said: str | bool) -> None:
    assert lexically(text) == said


@pytest.mark.parametrize(
    ("text", "said"),
    [
        ('{"format":1}', True),
        ('{"a":{"format":1}}', False),
        ('["format"]', False),
        ("[" * 65 + "]" * 65, False),
        ("[" * 66 + "]" * 66, "depth"),
        ('["' + "x" * 300 + '"]', False),
        ('{"policy_replay":5}', "member"),
        ('{"policy_replay":{"a":"' + "x" * 257 + '"}}', "string"),
        ('{"policy_replay":' + "[" * 16 + "]" * 16 + "}", "member"),
        ('{"policy_replay":{"a":' + "[" * 15 + "]" * 15 + "}}", False),
        ('{"policy_replay":{"a":' + "[" * 16 + "]" * 16 + "}}", "depth"),
    ],
)
def test_each_lexical_rule_of_an_outer_document(text: str, said: str | bool) -> None:
    assert lexically(text, member=False) == said


def values(count: int) -> str:
    """A list of `count` values in all, the list itself one of them."""
    return "[" + ",".join(["0"] * (count - 1)) + "]"


def test_a_member_holds_at_most_100_000_values_and_an_outer_document_a_million() -> None:
    assert lexically(values(grammar.MAX_VALUES)) is False
    assert lexically(values(grammar.MAX_VALUES + 1)) == "values"
    assert lexically(values(grammar.MAX_VALUES + 1), member=False) is False
    assert lexically(values(1_000_000), member=False) is False
    assert lexically(values(1_000_001), member=False) == "values"


def past(text: str) -> str | None:
    """Which limit of a whole record a text is past, where that is all that is wrong with it."""
    try:
        grammar.bounds(text, member=False)
    except grammar.Outside as outside:
        return str(outside)
    except ValueError:
        return None
    raise AssertionError("within the limits")


def test_a_record_only_past_the_limits_is_told_from_a_malformed_one() -> None:
    deep, many, lone = "[" * 64 + "]" * 64, values(999_999), r'"\ud800"'
    for text, limit in (
        ('{"a":[' + deep + "]}", "depth"),
        ('{"a":' + many + ',"b":0}', "values"),
        ('{"a":' + lone + "}", "unicode"),
        ('{"' + r"\udfff" + '":0}', "unicode"),
        # The first one met is named, and what follows is still read to its end.
        ('{"a":[' + deep + '],"b":' + lone + "}", "depth"),
        ('{"a":' + lone + ',"b":[' + deep + "]}", "unicode"),
        ('{"a":' + lone + ',"b":' + many + "}", "unicode"),
        ('{"a":[' + deep + '],"b":' + many + "}", "depth"),
        ('{"a":' + many + ',"b":0,"c":[' + deep + "]}", "values"),
        ('{"a":' + lone + ',"policy_replay":{"a":"x"}}', "unicode"),
        ('{"input":' + many + ',"policy_replay":{"a":"x"}}', "values"),
    ):
        assert past(text) == limit, text[-60:]
    for text in (
        '{"a":[' + deep + "]",
        '{"a":[' + deep + "],?}",
        '{"a":' + lone + ',"policy_replay":0}',
        '{"a":' + lone + ',"policy_replay":{"a":"' + "x" * 257 + '"}}',
        '{"policy_replay":{"a":' + lone + "}}",
        '{"policy_replay":{"a":' + deep + "}}",
        '{"policy_replay":{"a":' + many + "}}",
    ):
        assert past(text) is None, text[-60:]


def test_a_members_own_limits_are_never_called_a_records() -> None:
    for text in ("[" * 17 + "]" * 17, values(grammar.MAX_VALUES + 1), r'["\ud800"]'):
        with pytest.raises(ValueError) as refused:
            grammar.bounds(text, member=True)
        assert not isinstance(refused.value, grammar.Outside)


def test_a_member_in_a_record_holds_at_most_its_bytes() -> None:
    def outer(size: int) -> str:
        """A record whose member is `size` bytes: strings of 250 and one to make up the rest."""
        strings = ['"' + "x" * 250 + '"'] * ((size - 8) // 253)
        inner = '{"a":[' + ",".join(strings) + "]}"
        rest = size - len(inner) - 1
        inner = '{"a":[' + ",".join([*strings, '"' + "x" * (rest - 2) + '"']) + "]}"
        return '{"policy_replay":' + inner + "}"

    at = outer(grammar.MAX_BYTES)
    assert len(at) - len('{"policy_replay":}') == grammar.MAX_BYTES
    assert lexically(at, member=False) is False
    assert lexically(outer(grammar.MAX_BYTES + 1), member=False) == "member size"


# -- a member as its writer makes it, told from its text (`_parsed`) -----------------------------


def told(data: bytes) -> bool:
    """Whether `read` takes this text whole without its checks before the tree."""
    return grammar._parsed(data) is not None


def padded(pad: Any) -> bytes:
    return wire({**member(), "pad": pad})


def nested(depth: int) -> Any:
    value: Any = 0
    for _ in range(depth):
        value = [value]
    return value


def zeros(count: int) -> bytes:
    """An object of one list of `count` zeros: `count + 2` values, and as many commas and
    opening brackets with one."""
    return b'{"a":[' + b",".join([b"0"] * count) + b"]}"


def test_a_member_as_its_writer_makes_it_is_read_without_the_checks_before_the_tree(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = wire(member())
    whole = grammar.Member.model_validate(grammar._checked(data))
    assert grammar._parsed(data) == json.loads(data)

    def unread(_: bytes) -> Any:
        pytest.fail("a member its text tells whole was checked again")

    monkeypatch.setattr(grammar, "_checked", unread)
    assert grammar.read(data) == whole


DEEP = b'{"a":' + b"[" * 5_000 + b"0" + b"]" * 5_000 + b"}"  # past what the parser reads


@pytest.mark.parametrize(
    "data",
    [
        padded("x" * 256),
        padded(nested(15)),  # 16 deep, the member's own object the first
        zeros(grammar.MAX_VALUES - 2),
    ],
)
def test_a_text_told_whole_at_each_limit_is_the_one_the_checks_give(data: bytes) -> None:
    assert told(data)
    assert grammar._parsed(data) == grammar._checked(data)


def test_a_text_past_what_its_commas_tell_is_left_to_the_checks_which_take_it() -> None:
    data = b'{"a":[' + b",".join([b"[]"] * 60_000) + b"]}"  # 60,002 values, 60,001 brackets
    assert not told(data)
    assert grammar._checked(data) == json.loads(data)


@pytest.mark.parametrize(
    ("data", "said"),
    [
        (padded("x" * 257), "string"),
        # An escaped quote: the text's pieces between quotes are each short, its string is not.
        (padded("e" * 200 + '"' + "e" * 200), "string"),
        (padded(chr(0xD800)), "unicode"),
        (padded(nested(16)), "size"),
        (DEEP, "size"),
        (padded(float("nan")), "atom"),
        (padded(float("inf")), "atom"),
        (padded(float("-inf")), "atom"),
        (zeros(grammar.MAX_VALUES - 1), "values"),
        (b'{"format": 1}', "atom"),
        (b'{"spec":1,"format":1}', "canonical"),
        (b'{"a":1,"a":1}', "canonical"),
        (b'["x"]', "canonical"),
        (b'"x"', "canonical"),
    ],
)
def test_a_text_not_told_whole_is_refused_by_the_checks_by_name(data: bytes, said: str) -> None:
    assert not told(data)
    refused_for(data, said)


def test_a_text_no_parser_reads_is_refused_as_its_reader_refuses_it() -> None:
    for data, refusal in ((b'{"a":"\xff"}', UnicodeDecodeError), (b'{"a":}', json.JSONDecodeError)):
        assert not told(data)
        with pytest.raises(refusal):
            grammar.read(data)


def test_a_value_more_than_its_commas_and_brackets_tell_is_never_taken() -> None:
    assert told(zeros(grammar.MAX_VALUES - 2))
    assert not told(zeros(grammar.MAX_VALUES - 1))
    assert lexically(zeros(grammar.MAX_VALUES - 2).decode()) is False
    assert lexically(zeros(grammar.MAX_VALUES - 1).decode()) == "values"


# -- a stored record and its member ---------------------------------------------------------------


def display(label: str, confidence: float, probabilities: dict[str, float]) -> dict[str, Any]:
    return {
        "label": label,
        "confidence": confidence,
        "probabilities": probabilities,
        "provider": {"slot": "s", "variant": "v", "type": "rules", "model": None},
        "evidence": [],
    }


def stored(projection: dict[str, Any]) -> dict[str, Any]:
    """A stored record that agrees with `member()`: question `p`, labels `a` and `b`."""
    return {
        "record_format": grammar.RECORD,
        "policy_replay": projection,
        "id": "00000000-0000-4000-8000-000000000001",
        "created_at": "2026-12-08T00:00:00+00:00",
        "agent": {"id": "x/y", "version": "1.0.0", "digest": projection["agent_digest"]},
        "outcome": "HUMAN_REVIEW",
        "recommendation": "a",
        "priority": "routine",
        "confidence": 0.9,
        "primary": "p",
        "answers": {"p": display("a", 0.9, {"a": 0.9, "b": 0.1})},
        "reasons": [],
        "rule": "r",
        "fallback": None,
        "errors": {},
        "latency_ms": 1.0,
        "cost_usd": None,
        "usage": {"input_tokens": 0, "output_tokens": 0},
        "input_hash": "h",
        "governance": None,
        "input_issues": [],
        "data_coverage": None,
        "site_codes": None,
        "ehr_declaration": None,
        "input": None,
        "written": {"o": {"state": "held"}},
    }


def bound(value: dict[str, Any]) -> dict[str, Any]:
    value["bindings"] = {"questions": [{"question": 0, "labels": [0, 1]}], "outputs": [0]}
    return value


def agrees(record: dict[str, Any]) -> bool:
    found = grammar.Stored.model_validate(record)
    return found.agrees(grammar.read(wire(record["policy_replay"])))


def documented(record: dict[str, Any]) -> str:
    return replay.document(wire(record)).status


def test_a_stored_record_agrees_with_its_member() -> None:
    record = stored(bound(member()))
    assert agrees(record) and documented(record) == "same"


@pytest.mark.parametrize("field", ["shadow", "written"])
def test_an_optional_field_is_absent_never_null(field: str) -> None:
    """A record of a decision that was not shadowed, and one with no outputs: the field is left
    out, and a record that holds it null is not one Mendari wrote."""
    projection = bound(member())
    record = stored(projection)
    if field == "written":
        del record["written"]
        projection["facts"]["outputs"] = projection["observed"]["outputs"] = []
        projection["bindings"]["outputs"] = []
    assert documented(record) == "same"
    assert documented({**record, field: None}) == "invalid"


def test_a_shadowed_record_agrees_with_its_held_outcome() -> None:
    projection = bound(member())
    projection["facts"]["shadow"] = True
    projection["observed"]["held_from"] = "HUMAN_REVIEW"
    record = stored(projection)
    assert not agrees(record)
    assert agrees({**record, "shadow": {"held_from": "HUMAN_REVIEW"}})
    assert not agrees({**record, "shadow": {"held_from": "AUTO"}})


def test_a_record_and_a_member_that_bind_unlike_names_disagree() -> None:
    record = stored(bound(member()))
    record["errors"] = {"z": "timeout"}  # a question the member does not show
    assert not agrees(record)
    record = stored(bound(member()))
    record["answers"]["p"]["probabilities"]["c"] = 0.0  # a label the member does not show
    assert not agrees(record)


def two_questions(*, answered: list[int], failed: list[int]) -> dict[str, Any]:
    """`member()` with questions 0 (primary) and 1, answered and failed as given."""
    value = member()
    found = policy(value)
    found["questions"] = [2, 2]
    answer = found["answers"][0]
    found["answers"] = [answer | {"question": n} for n in answered]
    found["failures"] = [{"question": n, "category": "timeout"} for n in failed]
    found["rules"][0]["question"] = 0
    value["bindings"] = {
        "questions": [
            {"question": 0, "labels": [0, 1] if 0 in answered else [0]},
            {"question": 1, "labels": [0, 1] if 1 in answered else []},
        ],
        "outputs": [0],
    }
    if 0 not in answered:
        found["rules"] = []
        value["observed"]["rule"] = None
    return value


def test_the_primary_question_is_the_same_on_both_sides() -> None:
    record = stored(two_questions(answered=[0, 1], failed=[]))
    record["answers"]["s"] = display("a", 0.9, {"a": 0.9, "b": 0.1})
    assert agrees(record)
    assert not agrees({**record, "primary": "s"})


def test_a_failed_question_is_the_same_on_both_sides() -> None:
    record = stored(two_questions(answered=[0], failed=[1]))
    record["errors"] = {"s": "timeout"}
    assert agrees(record) and documented(record) == "same"
    swapped = stored(two_questions(answered=[1], failed=[0]))
    swapped.update(errors={"p": "timeout"}, confidence=None, rule=None)
    swapped["answers"] = {"s": display("a", 0.9, {"a": 0.9, "b": 0.1})}
    projection = swapped["policy_replay"]
    projection["bindings"]["questions"][0]["labels"] = [0]
    record = stored(two_questions(answered=[0], failed=[1]))
    record.update(errors={"p": "timeout"}, answers={"s": record["answers"]["p"]})
    record["confidence"] = None
    assert not agrees(record)


def test_an_answered_question_is_the_same_on_both_sides() -> None:
    """Question `s` both answered and failed in the record; in the member the primary is
    answered and `s` failed: the counts are alike, the questions answered are not."""
    record = stored(two_questions(answered=[0], failed=[1]))
    record.update(errors={"s": "timeout"}, confidence=None)
    record["answers"] = {"s": display("a", 0.9, {"a": 0.9, "b": 0.1})}
    assert not agrees(record)


def test_a_recommendation_no_answer_shows_is_bound_on_both_sides() -> None:
    projection = member()
    policy(projection)["questions"] = [3]
    projection["observed"]["recommendation"] = 2
    projection["bindings"] = {"questions": [{"question": 0, "labels": [0, 1, 2]}], "outputs": [0]}
    record = stored(projection)
    record["recommendation"] = "c"
    assert agrees(record)
    record["recommendation"] = "b"
    assert not agrees(record)


@pytest.mark.parametrize(
    ("shown", "agreed"),
    [
        ({}, True),
        ({"value": None}, False),
        ({"confidence": 0.900001}, False),
        ({"probabilities": {"a": 0.9, "b": 0.100001}}, False),
    ],
)
def test_an_answer_shown_agrees_with_its_operands_to_six_places(
    shown: dict[str, Any], agreed: bool
) -> None:
    record = stored(bound(member()))
    record["answers"]["p"].update(shown)
    assert agrees(record) is agreed


@pytest.mark.parametrize(("value", "agreed"), [(0.123457, True), (0.1234567, False), (None, False)])
def test_a_score_shown_is_its_operand_rounded_to_six_places(value: Any, agreed: bool) -> None:
    answer = grammar.Answer(
        question=0, label=0, confidence=bits(0.9), score=bits(0.1234567), probabilities=[]
    )
    shown = grammar.DisplayAnswer.model_validate(display("a", 0.9, {}) | {"value": value})
    assert shown.agrees(answer, {"a": 0}) is agreed
    unscored = answer.model_copy(update={"score": None})
    assert not shown.agrees(unscored, {"a": 0})
    unshown = grammar.DisplayAnswer.model_validate(display("a", 0.9, {}))
    assert unshown.agrees(unscored, {"a": 0}) and not unshown.agrees(answer, {"a": 0})


def test_a_record_no_canonical_writer_made_is_invalid() -> None:
    record = stored(bound(member()))
    text = canonical(record)
    unsorted = json.dumps(dict(reversed(json.loads(text).items())), separators=(",", ":"))
    assert unsorted != text and replay.document(unsorted.encode()).status == "invalid"
    legacy = {"id": "1", "agent": {}, "answers": {}, "outcome": "AUTO", "reasons": []}
    assert replay.document(wire(legacy)).status == "legacy"
    assert replay.document(b'{"reasons":[],"outcome":"AUTO","id":"1","answers":{},"agent":{}}')
    for data in (b"[1]", b"0", b'"x"'):
        assert replay.document(data).status == "invalid", data
    assert replay.document(wire({**record, "record_format": 2})).status == "invalid"


def test_a_record_is_held_to_its_bounds_before_it_is_scanned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unscanned(text: str, *, member: bool) -> bool:
        pytest.fail("a record past its bounds was scanned")

    legacy = wire({"id": "1", "agent": {}, "answers": {}, "outcome": "AUTO", "reasons": []})
    monkeypatch.setattr(grammar, "MAX_RECORD", len(legacy))
    assert replay.document(legacy).status == "legacy"
    monkeypatch.setattr(grammar, "MAX_RECORD", len(legacy) - 1)
    monkeypatch.setattr(grammar, "bounds", unscanned)
    assert replay.document(legacy).status == "invalid"
    monkeypatch.setattr(grammar, "MAX_RECORD", len(legacy))
    assert replay.document(b"[" * 66 + b"]" * 66).status == "invalid"


def test_a_copy_of_a_member_is_never_changed_by_reading_it() -> None:
    value = member()
    before = copy.deepcopy(value)
    read(value)
    assert value == before


@pytest.mark.parametrize(("depth", "status"), [(64, "legacy"), (65, "legacy"), (66, "invalid")])
def test_a_record_nests_at_most_65_deep(depth: int, status: str) -> None:
    """A record's own bound of depth, deeper than a member's (16) and the reader's (64)."""
    nested = json.loads("[" * (depth - 1) + "]" * (depth - 1))
    legacy = {"id": "1", "agent": {}, "answers": {}, "outcome": "AUTO", "reasons": [], "x": nested}
    assert replay.document(wire(legacy)).status == status


@pytest.mark.parametrize("past", [json.loads("[" * 65 + "]" * 65), chr(0xD800)])
def test_a_record_past_a_limit_is_told_apart_only_for_its_authenticated_reader(past: Any) -> None:
    """A store's scan knows the bytes are the chain's. A detached record is refused as any other."""
    record = {"id": "1", "agent": {}, "answers": {}, "outcome": "AUTO", "reasons": []}
    assert replay.recorded(wire(record), candidate=False).status == "legacy"
    whole = wire({**record, "x": past})
    with pytest.raises(grammar.Outside):
        replay.recorded(whole, candidate=False)
    assert replay.document(whole).status == "invalid"
    for damaged in (whole[:-1], b"\xff"):
        assert replay.recorded(damaged, candidate=False).status == "invalid"


def test_a_record_shows_as_many_answers_as_the_member_holds() -> None:
    """A member that binds fewer questions than it answers (one `read` refuses, here built past
    it) never agrees with a record that shows only the questions bound."""
    projection = two_questions(answered=[0, 1], failed=[])
    projection["bindings"]["questions"].pop()
    unchecked = grammar.Member.model_validate_json(wire(projection))
    record = grammar.Stored.model_validate(stored(projection))
    assert not record.agrees(unchecked)
