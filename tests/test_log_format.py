# SPDX-License-Identifier: Apache-2.0
"""What the vectors of `docs/spec/log.md` do not pin of `mendari.log_format`: each cap at its
edge, the trust rule whatever the keys, introductions and the entry in force, the chain's
subjects within a leaf's cap, the tiles' names, the signer's rules of time, and what a client
keeps as evidence."""

from __future__ import annotations

import ast
import base64
import dataclasses
import datetime
import hashlib
import json
from collections.abc import Callable, Sequence
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA65PrivateKey
from hypothesis import assume, given
from hypothesis import strategies as st

from mendari import log_format as lf
from mendari import notices
from mendari.core import accounts
from mendari.hub import registry
from tests.conftest import ROOT
from tests.support import log_cases, log_points

ORIGIN = "log.example/mendari/log"
NOW = 1_800_000_000_000
ZERO = "0" * 64
TIME = "2026-12-09T08:00:00.000+00:00"
OLD, NEW, OTHER = (Ed25519PrivateKey.from_private_bytes(bytes([n]) * 32) for n in (1, 2, 3))
COMPANION = MLDSA65PrivateKey.from_seed_bytes(bytes([4]) * 32)


def text_of(key: Ed25519PrivateKey | MLDSA65PrivateKey, name: str = ORIGIN) -> str:
    return lf.key_text(lf.public_of(name, key))


ENTRY = lf.trust_entry(ORIGIN, "engine", 1, [text_of(OLD)])
BOTH = lf.trust_entry(ORIGIN, "engine", 1, [text_of(OLD), text_of(COMPANION)])


def refusal(call: Callable[..., Any], *given: Any, **named: Any) -> tuple[str, int | None]:
    with pytest.raises(lf.LogRefused) as refused:
        call(*given, **named)
    return refused.value.code, refused.value.at


def note_of(
    *keys: Ed25519PrivateKey | MLDSA65PrivateKey, size: int = 5, time: int = NOW, root: int = 7
) -> str:
    return lf.signed(
        lf.head_text(lf.Head(ORIGIN, size, bytes([root]) * 32, time)), ORIGIN, list(keys)
    )


def since(start: int, *keys: Ed25519PrivateKey | MLDSA65PrivateKey) -> lf.TrustEntry:
    """The entry of `keys` from `start` on."""
    return lf.trust_entry(ORIGIN, "engine", start, [text_of(key) for key in keys])


def introduction(
    new: Ed25519PrivateKey | MLDSA65PrivateKey,
    start: int,
    *by: Ed25519PrivateKey | MLDSA65PrivateKey,
    after: lf.TrustEntry = ENTRY,
) -> str:
    """The introduction of `new`, made against the entry `after` and signed `by` those keys."""
    text = lf.introduction_text(after, start, lf.public_of(after.origin, new), NOW)
    return lf.signed(text, after.origin, list(by))


def keys_of(*introductions: str, **changed: Any) -> bytes:
    root = {"from": 1, "keys": [text_of(OLD)]}
    document = {"format": "mendari.log-keys/1", "origin": ORIGIN, "kind": "engine", "root": root}
    return json.dumps({**document, "introductions": list(introductions), **changed}).encode()


def test_a_refusal_says_its_code_and_place_and_nothing_it_was_given() -> None:
    assert str(lf.LogRefused("leaf")) == "leaf"
    assert str(lf.LogRefused("leaf", 0)) == "leaf at 0"
    assert isinstance(lf.LogRefused("leaf"), ValueError)


# -- entries --------------------------------------------------------------------------------------


def event(**changed: Any) -> lf.EventLeaf:
    fields: dict[str, Any] = {
        "log": "engine",
        "seq": 7,
        "time": TIME,
        "org": "default",
        "subject": "d" * 36,
        "kind": "decision.created",
        "org_prev": 3,
        "prev_hash": "a" * 64,
        "event_hash": "b" * 64,
        "nonce": bytes(range(16)),
    }
    return lf.EventLeaf(**{**fields, **changed})


def test_a_decision_s_leaf_is_as_long_as_the_specification_says() -> None:
    assert len(lf.encoded(event())) == 222
    assert len(lf.encoded(event(org="o" * 63))) == 278


@pytest.mark.parametrize("field", ["time", "org", "subject", "kind"])
def test_a_text_of_an_entry_is_held_at_its_cap(field: str) -> None:
    leaf = event(**{field: "x" * 255})
    entry = lf.encoded(leaf)
    assert lf.decoded(entry, "engine") == leaf
    assert refusal(lf.encoded, event(**{field: "x" * 256})) == ("leaf", None)
    longer = entry.replace(b"\0\0\0\xff" + b"x" * 255, b"\0\0\1\0" + b"x" * 256)
    assert refusal(lf.decoded, longer, "engine") == ("leaf", None)
    assert refusal(lf.encoded, event(**{field: "\0"})) == ("leaf", None)
    assert refusal(lf.encoded, event(**{field: "\ud800"})) == ("leaf", None)


def test_an_entry_is_held_at_its_cap_and_a_key_leaf_at_its_own() -> None:
    within = event(time="t" * 255, org="o" * 255, subject="s" * 255, kind="")
    room = 1024 - len(lf.encoded(within))
    assert 0 < room < 255
    at_cap = event(time="t" * 255, org="o" * 255, subject="s" * 255, kind="k" * room)
    assert lf.decoded(lf.encoded(at_cap), "engine") == at_cap
    past = event(time="t" * 255, org="o" * 255, subject="s" * 255, kind="k" * (room + 1))
    assert refusal(lf.encoded, past) == ("leaf", None)
    overhead = len(lf.encoded(lf.KeyLeaf("")))
    key_leaf = lf.KeyLeaf("k" * (16_448 - overhead))
    assert len(lf.encoded(key_leaf)) == 16_448
    assert lf.decoded(lf.encoded(key_leaf), "registry") == key_leaf
    assert refusal(lf.encoded, lf.KeyLeaf(key_leaf.introduction + "k"))[0] == "leaf"
    assert refusal(lf.encoded, lf.KeyLeaf("\0")) == ("leaf", None)


def test_a_registry_event_s_stream_is_what_comes_before_its_agent_s_first_slash() -> None:
    for agent, stream in (("acme/triage", "acme"), ("acme/a/b", "acme"), ("acme", "acme")):
        assert lf.stream_key("registry", {"agent": agent}, "s") == stream


@pytest.mark.parametrize("changed", [{"prev_hash": "a" * 62}, {"event_hash": ""}, {"nonce": b"n"}])
def test_a_leaf_s_hashes_and_nonce_have_one_length(changed: dict[str, Any]) -> None:
    assert refusal(lf.encoded, event(**changed)) == ("leaf", None)


@pytest.mark.parametrize("field", ["seq", "org_prev"])
def test_a_leaf_s_numbers_are_of_eight_bytes(field: str) -> None:
    for number in (0, 2**64 - 1):
        leaf = event(**{field: number})
        assert lf.decoded(lf.encoded(leaf), "engine") == leaf
    for number in (-1, 2**64):
        assert refusal(lf.encoded, event(**{field: number})) == ("leaf", None)


@pytest.mark.parametrize("field", ["subject", "kind"])
def test_an_event_s_subject_and_kind_hold_no_separator(field: str) -> None:
    """One `event_hash` would fit two ways of telling them apart. No name or version the registry
    takes holds it (the engine's chain refuses it: `_SEPARATOR`, `core/audit/_chain.py`)."""
    assert refusal(lf.encoded, event(**{field: "a\x1fb"})) == ("leaf", None)
    for text in ("a\x1fb", "a\x1f", "\x1f"):
        assert not registry._NAME.match(text)
        assert not registry._VERSION.match("1.0.0-" + text)


def subjects_made() -> set[str]:
    """The prefix of each chain id the engine and the registry write as `<prefix>:<id>`: every
    f-string that starts so where a chained event is written, anywhere in the product."""
    found = set()
    for path in (ROOT / "src" / "mendari").rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute | ast.Name)):
                continue
            name = node.func.attr if isinstance(node.func, ast.Attribute) else node.func.id
            if name not in ("_append", "_append_many", "record_event"):
                continue
            for part in ast.walk(node):
                if isinstance(part, ast.JoinedStr) and isinstance(part.values[0], ast.Constant):
                    prefix, colon, _ = str(part.values[0].value).partition(":")
                    if colon and prefix.replace("_", "").isalpha():
                        found.add(prefix)
    return found


# The longest id each prefix is written with: a UUID (36), an organization or a namespace (63),
# a client's, a person's, a site's or a connection's own id.
UUID, NAMED = 36, 63
LONGEST = {
    "access": UUID, "agent_connection": UUID, "client": 24, "deployment": UUID, "eval": UUID,
    "governance": UUID, "hold": UUID, "invitation": UUID, "key": UUID, "membership": UUID,
    "namespace": NAMED, "org": NAMED, "registry_approval": UUID, "site": 16,
    "store_dataset": UUID, "store_job": UUID, "store_key": UUID, "store_version": UUID,
    "written": UUID,
}  # fmt: skip


def test_every_subject_the_code_makes_is_within_a_leaf_s_cap() -> None:
    """A new prefix is added to `LONGEST` with how long its ids are, and one no longer written is
    removed. A registry's version is the longest subject there is: 192 bytes."""
    assert subjects_made() == set(LONGEST)
    assert all(len(prefix) + 1 + longest <= 255 for prefix, longest in LONGEST.items())
    person = accounts.person_id("https://idp.example", "x" * 1000)
    assert len(notices.chain_id(person)) <= 255
    name, version = "n" * 63, "1.2.3-" + "r" * 58
    assert registry._NAME.match(name) and not registry._NAME.match(name + "n")
    assert registry._VERSION.match(version) and not registry._VERSION.match(version + "r")
    assert not registry._VERSION.match("\u0661.2.3")  # a digit of two bytes is no version's
    subject = registry._version_subject(name, name, version)
    assert len(subject.encode()) == 192
    leaf = event(log="registry", org=name, subject=subject)
    assert lf.decoded(lf.encoded(leaf), "registry") == leaf


# -- time -----------------------------------------------------------------------------------------


@given(st.datetimes(timezones=st.just(datetime.UTC)))
def test_ms_is_the_time_s_milliseconds_since_the_epoch(moment: datetime.datetime) -> None:
    moment = moment.replace(microsecond=moment.microsecond // 1000 * 1000)
    epoch = datetime.datetime(1970, 1, 1, tzinfo=datetime.UTC)
    text = moment.isoformat(timespec="milliseconds")
    assert lf.ms(text) == (moment - epoch) // datetime.timedelta(milliseconds=1)


def test_each_day_of_four_centuries_follows_the_one_before() -> None:
    day, last = datetime.date(1899, 12, 31), None
    while day < datetime.date(2301, 1, 2):
        found = lf.ms(f"{day.isoformat()}T00:00:00.000+00:00")
        assert last is None or found == last + 86_400_000, day
        last, day = found, day + datetime.timedelta(days=1)


@pytest.mark.parametrize(
    "text",
    [
        "", TIME + "\n", TIME[:-1], "2026-00-01T00:00:00.000+00:00",
        "2026-01-00T00:00:00.000+00:00", "2026-04-31T00:00:00.000+00:00",
        "1900-02-29T00:00:00.000+00:00", "2026-01-01T00:60:00.000+00:00",
        "2026-01-01 00:00:00.000+00:00", "2026-01-01T00:00:00.000-00:00",
        "0000-01-01T00:00:00.000+00:00", "0000-12-31T23:59:59.999+00:00",
        "\N{ARABIC-INDIC DIGIT TWO}026-01-01T00:00:00.000+00:00",
    ],
)  # fmt: skip
def test_a_time_in_another_form_is_refused(text: str) -> None:
    assert refusal(lf.ms, text) == ("time", None)


def test_a_head_s_time_is_the_latest_of_the_three() -> None:
    assert lf.head_time(30, 20, 10) == 30
    assert lf.head_time(10, 30, 20) == 30
    assert lf.head_time(20, 10, 30) == 30
    assert lf.head_time(20, None, None) == 20
    assert lf.head_time(10, 20, None) == 20
    assert lf.head_time(10, None, 20) == 20


def test_a_signer_holds_past_its_bound_and_signs_no_heartbeat_of_an_equal_time() -> None:
    assert not lf.signer_holds(NOW + 300_000, NOW)
    assert lf.signer_holds(NOW + 300_001, NOW)
    assert not lf.heartbeat_allowed(NOW, NOW)
    assert lf.heartbeat_allowed(NOW + 1, NOW)


# -- notes, keys and the trust rule ---------------------------------------------------------------


def test_a_key_s_names_are_the_specification_s() -> None:
    """C2SP's key id and verifier key, and Mendari's, computed here from §7.2 and §7.3."""
    for key, named, shown in (
        (OLD, b"\x01", b"\x01"),
        (COMPANION, b"mendari-mldsa65\n", b""),
    ):
        public = lf.public_of(ORIGIN, key)
        hint = hashlib.sha256(ORIGIN.encode() + b"\n" + named + public.public).digest()[:4]
        assert lf.key_hint(public) == hint
        body = base64.b64encode(shown + public.public).decode()
        prefix = "" if shown else "mendari-mldsa65:"
        assert lf.key_text(public) == f"{ORIGIN}+{hint.hex()}+{prefix}{body}"
        assert lf.read_key(lf.key_text(public)) == public
        digest = hashlib.sha256(public.public).hexdigest()[:16]
        assert lf.mendari_key_id(public) == f"{'ed25519' if shown else 'mldsa65'}:{digest}"


def test_a_verifier_key_in_any_other_form_is_malformed() -> None:
    whole = text_of(OLD)
    name, hint, body = whole.split("+", 2)
    short = base64.b64encode(b"\x01" + bytes(31)).decode()
    for algorithm, size in (("ed25519", 32), ("mldsa65", 1952)):
        for length in (size - 1, size + 1):  # under the key id those bytes give
            key = lf.VerifierKey(ORIGIN, algorithm, bytes(length))
            assert refusal(lf.read_key, lf.key_text(key)) == ("malformed", None)
        key = lf.VerifierKey(ORIGIN, algorithm, bytes(size))
        assert lf.read_key(lf.key_text(key)) == key
    other_type = base64.b64encode(b"\x02" + bytes(32)).decode()
    for text in (
        "", name, f"{name}+{hint}", f"+{hint}+{body}", f"{name}+00000000+{body}",
        f"{name}+{hint.upper()}+{body}", f"{name}+{hint}+{body}=", f"{name}+{hint}+{body} ",
        f"{name}+{hint}+{short}", f"{name}+{hint}+{other_type}", f"{name}+{hint}+mendari-mldsa65:",
        f"{name}+{hint}+mendari-mldsa65:{body}", f"{name}+{hint}+é", whole.replace("log.", "lög."),
        f"mendari.{whole}",
    ):  # fmt: skip
        assert refusal(lf.read_key, text) == ("malformed", None), text
    assert hint != hint.upper()


def test_a_trust_entry_holds_one_key_an_algorithm_under_its_origin() -> None:
    keys = [text_of(COMPANION), text_of(OLD)]
    assert lf.trust_entry(ORIGIN, "engine", 1, keys) == BOTH  # in whatever order
    assert lf.trust_entry(ORIGIN, "engine", 2**63 - 1, [text_of(OLD)]).start == 2**63 - 1
    for changed in (
        (ORIGIN, "engine", 1, []),
        (ORIGIN, "engine", 1, [text_of(OLD), text_of(NEW)]),
        (ORIGIN, "engine", 1, [text_of(OLD), text_of(NEW), text_of(COMPANION)]),
        (ORIGIN, "engine", 0, [text_of(OLD)]),
        (ORIGIN, "engine", 2**63, [text_of(OLD)]),
        (ORIGIN, "hub", 1, [text_of(OLD)]),
        (ORIGIN, "engine", 1, [text_of(OLD, "other.example/log")]),
        (ORIGIN, "engine", 1, [1]),
        ("log example", "engine", 1, [text_of(OLD)]),
    ):
        # The verifier's own configuration: no code of the page, which would be about the log.
        with pytest.raises(ValueError, match=r"^a trust entry that is not in its form$") as raised:
            lf.trust_entry(*changed)
        assert not isinstance(raised.value, lf.LogRefused), changed


def test_every_key_of_the_entry_signs_and_another_s_line_is_ignored() -> None:
    assert lf.verify_head(note_of(OLD), ENTRY).size == 5
    assert lf.verify_head(note_of(OLD, OTHER, COMPANION), ENTRY).size == 5
    assert lf.verify_head(note_of(OLD, COMPANION), BOTH).size == 5
    assert lf.verify_head(note_of(COMPANION, OTHER, OLD), BOTH).size == 5
    for signers in ((OTHER,), (COMPANION,)):
        assert refusal(lf.verify_head, note_of(*signers), ENTRY) == (
            "missing_signature",
            5,
        )
    for signers in ((OLD,), (COMPANION,), (OTHER,)):
        assert refusal(lf.verify_head, note_of(*signers), BOTH) == (
            "missing_signature",
            5,
        )


def forged(note: str, key: Ed25519PrivateKey | MLDSA65PrivateKey, length: int) -> str:
    """`note` with one more line, under `key`'s name and id, that `key` never made."""
    return note + lf.signature_line(lf.public_of(ORIGIN, key), bytes(length))


def test_a_known_key_s_failing_line_is_refused_beside_its_good_one() -> None:
    for note, entry in (
        (forged(note_of(OLD), OLD, 64), ENTRY),
        (forged(note_of(OLD), OLD, 1), ENTRY),
        (forged(note_of(OLD), COMPANION, 3309), BOTH),
        (forged(note_of(OLD, COMPANION), COMPANION, 9), BOTH),
    ):
        refused = refusal(lf.verify_head, note, entry)
        assert refused == ("signature", 5)
    assert lf.verify_head(forged(note_of(OLD), OTHER, 64), ENTRY).size == 5
    assert lf.verify_head(note_of(OLD, OLD), ENTRY).size == 5  # twice, and both hold


def test_the_points_refused_are_those_of_small_order_and_every_other_form_of_a_point() -> None:
    """The table is the curve's: the `y` of the 8 points whose order divides 8, from the group law
    in integers. Every encoding that leads to one is refused, and so is every `y` not reduced;
    beside them the points there are, the base point's multiples among them, are sound."""
    assert len(set(log_points.SMALL)) == 8
    assert all(log_points.times(8, point) == log_points.ZERO for point in log_points.SMALL)
    assert {y for _, y in log_points.SMALL} == lf._SMALL_ORDER
    assert lf._FIELD == log_points.P and len(log_points.SMALL_ENCODINGS) == 14
    for data, point in log_points.SMALL_ENCODINGS.items():
        assert log_points.decoded(data) == point and not lf._sound(data)
        assert not lf._sound(data + bytes(range(32)))  # a signature's first half
    for number in range(2**255 - 19, 2**255):
        assert not lf._sound(number.to_bytes(32, "little"))
        assert not lf._sound((number + 2**255).to_bytes(32, "little"))
    for n in range(1, 20):
        point = log_points.times(n, log_points.BASE)
        for small in log_points.SMALL:
            assert lf._sound(log_points.encoded(log_points.add(point, small)))
    for y in (2, lf._FIELD - 2):  # beside the table's edges, whether or not a point is there
        assert lf._sound(y.to_bytes(32, "little"))


def test_the_vectors_ed25519_in_integers_is_pyca_s() -> None:
    """`tests/support/log_points.py` makes the key pyca makes of a seed, and a signature that pyca
    verifies, under a key with a part of small order too where it is fitted to it."""
    for number in range(3):
        seed, text = bytes([number]) * 32, f"a head {number}"
        signer = log_points.scalar_of(seed)
        theirs = Ed25519PrivateKey.from_private_bytes(seed).public_key()
        assert signer.public == theirs.public_bytes_raw()
        theirs.verify(log_points.with_part(signer, text, 5, log_points.ZERO), text.encode())
        mixed = log_points.scalar_of(seed, log_points.EIGHTH)
        made = log_points.fitted(mixed, mixed.public, text)
        Ed25519PublicKey.from_public_bytes(mixed.public).verify(made, text.encode())


def test_a_missing_key_is_said_before_another_s_bad_line() -> None:
    """§7.5: every key is looked for first, whatever order the entry lists them in."""
    text = lf.head_text(lf.Head(ORIGIN, 5, bytes(32), NOW)) + "\n"
    for key, length in ((OLD, 64), (COMPANION, 3309)):
        note = forged(text, key, length)
        refused = refusal(lf.verify_head, note, BOTH)
        assert refused == ("missing_signature", 5)


def test_a_note_is_held_at_its_caps() -> None:
    four = note_of(OLD, OTHER, NEW, COMPANION)
    assert lf.verify_head(four, ENTRY).size == 5
    assert refusal(lf.verify_head, forged(four, OTHER, 64), ENTRY) == ("too_large", None)
    text = note_of(OLD)
    room = 16_384 - len(text.encode())
    line = "\N{EM DASH} x "
    size = room - len(line.encode()) - 1
    size -= size % 4
    name = "x" * (1 + room - len(line.encode()) - 1 - size)
    whole = text + "\N{EM DASH} " + name + " " + "A" * size + "\n"
    assert len(whole.encode()) == 16_384
    assert lf.verify_head(whole, ENTRY).size == 5
    longer = whole.replace(f" {name} ", f" {name}x ")
    assert refusal(lf.verify_head, longer, ENTRY) == ("too_large", None)
    assert refusal(lf.verify_head, longer + "\0", ENTRY) == ("too_large", None)
    assert refusal(lf.verify_head, longer + "\ud800", ENTRY) == ("malformed", None)


def test_a_note_s_text_ends_at_its_last_blank_line() -> None:
    line = "\N{EM DASH} x AAAAAAA=\n"
    assert lf.read_note("a\n\nb\n\n" + line).text == "a\n\nb\n"
    assert refusal(lf.read_note, "a\0\n\n" + line) == ("malformed", None)


def test_an_origin_is_held_at_its_cap() -> None:
    longest = "o" * 255
    key = lf.public_of(longest, OLD)
    entry = lf.trust_entry(longest, "engine", 1, [lf.key_text(key)])
    note = lf.signed(lf.head_text(lf.Head(longest, 1, bytes(32), NOW)), longest, [OLD])
    assert lf.verify_head(note, entry).origin == longest
    assert refusal(lf.read_head, f"{longest}o\n", "engine")[0] == "malformed"
    # Past the cap, in bytes, whatever it holds; a text that has no bytes is no text.
    for origin, code in (
        (longest + "o", "too_large"), ("mendari." + longest, "too_large"),
        (longest + "\0", "too_large"), ("é" * 128, "too_large"), ("é" * 127, "malformed"),
        (longest + "\ud800", "malformed"),
    ):  # fmt: skip
        text = lf.head_text(lf.Head(origin, 1, bytes(32), NOW))
        assert refusal(lf.read_head, text, "engine") == (code, None), origin


@pytest.mark.parametrize(
    "origin", ["", "a b", "a+b", "a\tb", "a\x7f", "é", "mendari.log/x", "mendari."]
)
def test_an_origin_in_another_form_is_malformed(origin: str) -> None:
    text = lf.head_text(lf.Head(origin, 1, bytes(32), NOW))
    assert refusal(lf.read_head, text, "engine") == ("malformed", None)


@pytest.mark.parametrize(
    "line",
    [
        "", "x", "- x AAAAAAA=", "\N{EM DASH}x AAAAAAA=", "\N{EM DASH} x",
        "\N{EM DASH} x AAAAAAA= ", "\N{EM DASH}  AAAAAAA=",
        "\N{EM DASH} a+b AAAAAAA=", "\N{EM DASH} x AAAAAA==",
        "\N{EM DASH} x AAAAAAA", "\N{EM DASH} x AAAA_AA=", "\N{EM DASH} x AAAAAAB=",
        "\N{EM DASH} x\r AAAAAAA=", "\N{EM DASH} x AAAAAAA=\r", "\N{EM DASH} x y AAAAAAA=",
    ],
)  # fmt: skip
def test_a_signature_line_in_another_form_is_malformed(line: str) -> None:
    assert refusal(lf.read_note, note_of(OLD) + line + "\n") == ("malformed", None)
    assert lf.read_note(note_of(OLD) + "\N{EM DASH} x AAAAAAA=\n").signatures[1] == (
        lf.Signature("x", bytes(4), bytes(1))
    )


def test_a_whole_number_is_held_at_its_bound() -> None:
    most = 2**63 - 1

    def text(size: object, time: object) -> str:
        return f"{ORIGIN}\n{size}\n{'A' * 43}=\ntime {time}\n"

    head = lf.read_head(text(most, most), "engine")
    assert (head.size, head.time) == (most, most)
    assert lf.read_head(text(1, 0), "engine").time == 0
    for size, time in ((most + 1, 1), (1, most + 1), ("9" * 5000, 1), (0, 1), ("1 ", 1), (1, "")):
        refused = refusal(lf.read_head, text(size, time), "engine")
        assert refused == ("malformed", None)


# -- introductions and the entry in force ---------------------------------------------------------


def test_the_entry_in_force_is_each_introduction_s_from_its_size() -> None:
    added = introduction(COMPANION, 10, OLD, COMPANION)
    replaced = introduction(NEW, 20, OLD, COMPANION, NEW, after=since(10, OLD, COMPANION))
    keys = lf.checked_keys(keys_of(added, replaced), ENTRY)
    assert (keys.origin, keys.kind, keys.root) == (ORIGIN, "engine", ENTRY)

    def held(size: int) -> tuple[int, list[str]]:
        entry = lf.entry_in_force(ENTRY, keys.introductions, size)
        return entry.start, [lf.key_text(key) for key in entry.keys]

    assert held(1) == held(9) == (1, [text_of(OLD)])
    assert held(10) == held(19) == (10, [text_of(OLD), text_of(COMPANION)])
    assert held(20) == held(10**9) == (20, [text_of(NEW), text_of(COMPANION)])
    assert refusal(lf.entry_in_force, ENTRY, keys.introductions, 0) == ("missing_signature", 0)


def test_a_later_entry_is_in_force_at_no_size_before_its_own() -> None:
    first = introduction(NEW, 10, OLD, NEW)
    second = introduction(OTHER, 20, NEW, OTHER, after=since(10, NEW))
    for listed in (first, second), (first,), ():
        read = [lf.read_introduction(note) for note in listed]
        assert lf.entry_in_force(since(10, NEW), read, 10) == since(10, NEW)
        refused = refusal(lf.entry_in_force, since(10, NEW), read, 9)
        assert refused == ("missing_signature", 9)


def test_a_verifier_that_holds_a_later_entry_refuses_what_is_before_it() -> None:
    later = lf.trust_entry(ORIGIN, "engine", 5, [text_of(OLD)])
    assert lf.verify_head(note_of(OLD, size=5), later).size == 5
    assert refusal(lf.verify_head, note_of(OLD, size=4), later) == (
        "missing_signature",
        4,
    )


def test_a_later_entry_is_one_the_document_s_introductions_make() -> None:
    later = since(10, NEW)
    first = introduction(NEW, 10, OLD, NEW)
    second = introduction(OTHER, 20, NEW, OTHER, after=later)
    keys = lf.checked_keys(keys_of(first, second), later)
    assert keys.root == ENTRY and [held.start for held in keys.introductions] == [10, 20]
    held = [lf.entry_in_force(later, keys.introductions, size) for size in (10, 19, 20)]
    assert held[:2] == [later, later]
    assert held[2] == lf.trust_entry(ORIGIN, "engine", 20, [text_of(OTHER)])

    def code(start: int, key: Ed25519PrivateKey, *listed: str, **changed: Any) -> str:
        entry = lf.trust_entry(ORIGIN, "engine", start, [text_of(key)])
        return refusal(lf.checked_keys, keys_of(*listed, **changed), entry)[0]

    assert code(10, NEW) == "keys"  # a list that ends before the entry
    assert code(10, OTHER, first, second) == code(11, NEW, first, second) == "keys"
    unsigned = introduction(OTHER, 20, OLD, OTHER, after=later)
    assert code(10, NEW, first, unsigned) == "missing_signature"
    assert code(10, OTHER, introduction(NEW, 10, NEW)) == "missing_signature"  # its check first
    root = {"from": 10, "keys": [text_of(OLD)]}  # no later than the root: they are compared first
    unsigned = introduction(NEW, 11, NEW, after=since(10, OLD))
    assert code(10, NEW, unsigned, root=root) == code(9, NEW, unsigned, root=root) == "keys"


def test_an_introduction_needs_the_entry_before_it_and_the_new_key() -> None:
    def code(*listed: str) -> str:
        return refusal(lf.checked_keys, keys_of(*listed), ENTRY)[0]

    good, made = introduction(NEW, 10, OLD, NEW), since(10, NEW)
    assert code(introduction(NEW, 10, OLD)) == "missing_signature"
    assert code(introduction(NEW, 10, NEW)) == "missing_signature"
    assert code(forged(introduction(NEW, 10, OLD), NEW, 64)) == "signature"
    assert code(forged(introduction(NEW, 10, NEW), OLD, 64)) == "signature"
    assert code(good, introduction(OTHER, 10, NEW, OTHER, after=made)) == "keys"
    assert code(good, introduction(OTHER, 9, OLD, OTHER, after=made)) == "keys"
    assert code(good, introduction(OTHER, 11, OLD, OTHER, after=made)) == "missing_signature"
    assert code(introduction(NEW, 1, OLD, NEW)) == "keys"  # no later than the root
    name = "other.example/log"
    elsewhere = lf.trust_entry(name, "engine", 1, [text_of(OLD, name)])
    assert code(introduction(NEW, 10, OLD, NEW, after=elsewhere)) == "origin"
    in_turn = (introduction(NEW, 10, OLD), introduction(OTHER, 9, OLD, OTHER))
    assert code(*in_turn) == "missing_signature"  # each in turn: the first one's fault first


def test_the_hash_of_an_entry_is_of_all_it_holds_and_of_nothing_else() -> None:
    def framed(text: str) -> bytes:
        return len(text.encode()).to_bytes(4, "big") + text.encode()

    last = 2**63 - 1
    for entry, start, keys in (
        (ENTRY, 1, [text_of(OLD)]),
        (BOTH, 1, [text_of(OLD), text_of(COMPANION)]),
        (since(last, COMPANION, OLD), last, [text_of(OLD), text_of(COMPANION)]),
    ):
        said = framed("mendari.log-entry/1") + framed(ORIGIN) + framed("engine")
        said += start.to_bytes(8, "big") + len(keys).to_bytes(4, "big")
        said += b"".join(framed(key) for key in keys)
        assert lf.entry_hash(entry) == hashlib.sha256(said).digest()


def test_an_introduction_holds_only_after_the_entry_it_was_made_against() -> None:
    """Its origin is compared before that, and who signed it after."""
    against = [since(2, OLD), since(1, NEW), BOTH, dataclasses.replace(ENTRY, kind="registry")]
    for entry in against:
        for by in ((OLD, NEW), (NEW,), (OTHER,)):
            made = lf.read_introduction(introduction(NEW, 10, *by, after=entry))
            assert made.after == lf.entry_hash(entry) != lf.entry_hash(ENTRY)
            assert refusal(lf.introduced, ENTRY, made) == ("keys", None)
    name = "other.example/log"
    elsewhere = lf.trust_entry(name, "engine", 1, [text_of(OLD, name)])
    made = lf.read_introduction(introduction(NEW, 10, OTHER, after=elsewhere))
    assert refusal(lf.introduced, ENTRY, made) == ("origin", None)
    good = lf.read_introduction(introduction(NEW, 10, OLD, NEW))
    assert lf.introduced(ENTRY, good) == since(10, NEW)


def test_an_introduction_s_text_in_another_form_is_malformed() -> None:
    text = lf.read_note(introduction(NEW, 10, OLD, NEW)).text
    made = base64.b64encode(lf.entry_hash(ENTRY)).decode()
    assert text.split("\n")[2:4] == ["from 10", f"after {made}"]
    assert lf.read_introduction(introduction(NEW, 10, OLD, NEW)).time == NOW
    at_the_epoch = lf.signed(text.replace(f"time {NOW}", "time 0"), ORIGIN, [OLD, NEW])
    assert lf.read_introduction(at_the_epoch).time == 0
    elsewhere = text.replace(text_of(NEW), text_of(NEW, "other.example/log"))
    for changed in (
        text.replace("mendari.log-key/1", "mendari.log-key/2"), text.replace("from 10", "from 0"),
        text.replace("from 10", "from 010"), text.replace("from 10", "to 10"),
        text.replace("time ", "at "), text + "more\n", text.replace(f"time {NOW}\n", ""),
        text.replace(text_of(NEW), "key"), text.replace(f"\n{ORIGIN}\n", "\na b\n"), elsewhere,
        text.replace("from 10", "10"), text.replace("time ", ""), text.replace("after ", ""),
        text.replace("after ", "after  "), text.replace("=\n", "\n", 1),
        text.replace("after ", "after AAAA"), text.replace(f"after {made}\n", ""),
        text.replace("log-key/1", "log-key/2").replace(f"\n{ORIGIN}\n", f"\n{'o' * 256}\n"),
    ):  # fmt: skip
        note = lf.signed(changed, ORIGIN, [OLD, NEW])
        assert refusal(lf.read_introduction, note) == ("malformed", None)


def test_a_key_document_is_held_to_its_members_and_its_caps() -> None:
    good = introduction(NEW, 10, OLD, NEW)

    def code(data: bytes, entry: lf.TrustEntry = ENTRY) -> str:
        return refusal(lf.checked_keys, data, entry)[0]

    changed: dict[str, Any]
    for changed in (
        {"format": "mendari.log-keys/2"}, {"more": 1}, {"origin": 1}, {"kind": "hub"},
        {"root": []}, {"root": {"from": 1}}, {"introductions": {}}, {"introductions": [1]},
        {"introductions": ["x"]}, {"root": {"from": 1, "keys": [], "more": 1}},
        {"root": {"from": 1.0, "keys": [text_of(OLD)]}}, {"root": {"from": 1, "keys": "x"}},
        {"root": {"from": "1", "keys": [text_of(OLD)]}}, {"root": {"from": 1, "keys": [1]}},
    ):  # fmt: skip
        assert code(keys_of(good, **changed)) == "malformed", changed
    assert code(b"[]") == "malformed"
    other = {"root": {"from": 1, "keys": [text_of(NEW)]}}
    assert code(keys_of(good, **other)) == "keys"
    assert code(keys_of(), lf.trust_entry(ORIGIN, "registry", 1, [text_of(OLD)])) == "origin"
    elsewhere = lf.trust_entry("a.b/c", "engine", 1, [text_of(OLD, "a.b/c")])
    assert code(keys_of(), elsewhere) == "origin"
    three = [text_of(OLD), text_of(NEW), text_of(OTHER)]
    assert code(keys_of(root={"from": 1, "keys": three})) == "too_large"
    most, signer, held = [], OLD, ENTRY
    for n in range(257):
        new = Ed25519PrivateKey.from_private_bytes(n.to_bytes(32))
        most.append(introduction(new, 10 + n, signer, new, after=held))
        signer, held = new, since(10 + n, new)
    assert len(lf.checked_keys(keys_of(*most[:256]), ENTRY).introductions) == 256
    assert code(keys_of(*most)) == "too_large"
    padded = keys_of(good)
    padded += b" " * (4 * 1024 * 1024 - len(padded))
    assert len(lf.checked_keys(padded, ENTRY).introductions) == 1
    assert code(padded + b" ") == "too_large"
    assert code(padded + b"{") == "too_large"  # before its form


def test_a_registry_s_root_introduction_is_held_by_its_acceptance_key() -> None:
    acceptance = lf.public_of(ORIGIN, OTHER).public
    text = lf.root_text(ORIGIN, lf.public_of(ORIGIN, OLD), NOW)
    entry = lf.root_entry(lf.signed(text, ORIGIN, [OTHER]), acceptance)
    assert entry == lf.trust_entry(ORIGIN, "registry", 1, [text_of(OLD)])
    at_the_epoch = lf.signed(text.replace(f"time {NOW}", "time 0"), ORIGIN, [OTHER])
    assert lf.root_entry(at_the_epoch, acceptance) == entry

    def code(changed: str, *signers: Ed25519PrivateKey) -> str:
        return refusal(lf.root_entry, lf.signed(changed, ORIGIN, signers), acceptance)[0]

    assert code(text, OLD) == "missing_signature"
    for before, after in (
        ("log-root/1", "log-root/2"), ("kind registry", "kind engine"), ("time ", "at "),
        (f"time {NOW}\n", ""), (f"time {NOW}\n", f"time {NOW}\nmore\n"),
        (text_of(OLD), text_of(OLD, "a.b/c")), (f"\n{ORIGIN}\n", "\na b\n"),
        ("kind registry", "registry"), ("time ", ""),
        (f"log-root/1\n{ORIGIN}\n", f"log-root/2\n{'o' * 256}\n"),
    ):  # fmt: skip
        assert code(text.replace(before, after), OTHER) == "malformed", after
    # The lines in their order: the kind before the key.
    long_key = text_of(OLD).replace("log.", "o" * 256)
    long_text = text.replace(text_of(OLD), long_key)
    assert code(long_text, OTHER) == "too_large"
    assert code(long_text.replace("kind registry", "kind engine"), OTHER) == "malformed"
    note = forged(text + "\n", OTHER, 64)
    assert refusal(lf.root_entry, note, acceptance) == ("signature", None)


# -- the tree -------------------------------------------------------------------------------------


@given(st.integers(1, 300), st.data())
def test_every_proof_made_verifies_and_only_for_its_place(size: int, data: Any) -> None:
    hashes = [lf.leaf_hash(i.to_bytes(8, "big")) for i in range(size)]
    levels = lf.tree_levels(hashes)
    root = lf.root_at(levels, size)
    index = data.draw(st.integers(0, size - 1))
    proof = lf.inclusion_proof(levels, index, size)
    lf.verify_inclusion(index, size, hashes[index], proof, root)
    other = data.draw(st.integers(0, size + 2))
    if other != index:
        refused = refusal(lf.verify_inclusion, other, size, hashes[index], proof, root)
        assert refused == ("inclusion", other)
    first = data.draw(st.integers(1, size))
    held = lf.root_at(levels, first)
    assert held == lf.root_at(lf.tree_levels(hashes[:first]), first)
    proof = lf.consistency_proof(levels, first, size)
    lf.verify_consistency(first, size, proof, held, root)
    for wrong in ([*proof, bytes(32)], [bytes(32), *proof]):
        refused = refusal(lf.verify_consistency, first, size, wrong, held, root)
        assert refused == ("consistency", size)


def test_a_tree_s_levels_end_at_its_root() -> None:
    one, other = lf.leaf_hash(b"1"), lf.leaf_hash(b"2")
    assert lf.tree_levels([one]) == [[one]]
    assert lf.tree_levels([one, other]) == [[one, other], [lf.node_hash(one, other)]]


def test_a_proof_between_equal_sizes_is_refused_even_where_its_hashes_lead_to_the_root() -> None:
    levels = lf.tree_levels([lf.leaf_hash(bytes([n])) for n in range(3)])
    root, path = lf.root_at(levels, 3), [levels[0][2], levels[1][0]]
    assert lf.node_hash(path[1], path[0]) == root
    lf.verify_consistency(3, 3, [], root, root)
    assert refusal(lf.verify_consistency, 3, 3, path, root, root) == ("consistency", 3)


def test_a_proof_is_held_at_its_cap_before_anything_else() -> None:
    """63 hashes for an inclusion proof, and 64 for a consistency proof, whose first is extra."""
    for count, code in ((63, "inclusion"), (64, "too_large")):
        proof = [bytes(32)] * count
        assert refusal(lf.verify_inclusion, 5, 1, bytes(32), proof, bytes(32)) == (code, 5)
    for count, code in ((64, "consistency"), (65, "too_large")):
        proof = [bytes(32)] * count
        assert refusal(lf.verify_consistency, 0, 1, proof, bytes(32), bytes(32)) == (code, 1)


def test_a_proof_is_of_a_leaf_and_a_tree_there_are() -> None:
    """From -1, or from 0 leaves, the shifts never end: a proof would lead to a root."""
    levels = lf.tree_levels([lf.leaf_hash(bytes([n])) for n in range(2)])
    (one, two), root = levels[0], lf.root_at(levels, 2)
    lf.verify_inclusion(1, 2, two, [one], root)
    assert refusal(lf.verify_inclusion, -1, 2, two, [one], root) == ("inclusion", -1)
    assert lf._roots_shown(1, 2, [two], one) == (one, root)
    assert lf._roots_shown(0, 2, [two], one) == ()
    for other in (two[:-1], two + b"\0"):
        assert lf._roots_shown(1, 2, [other], one) == ()


def test_a_proof_past_its_cap_shows_no_fork() -> None:
    """Between sizes near 2^63 a proof has 64 hashes, the cap; past 2^63 no head is."""
    proof = [bytes([n]) * 32 for n in range(65)]
    size = 2**64 - 1
    _, root = lf._roots_shown(3, size, proof, bytes(32))
    first, second = lf.Head(ORIGIN, 3, bytes(32), 0), lf.Head(ORIGIN, size, root, 0)
    assert lf._apart(first, second, proof) == "too_large"
    _, root = lf._roots_shown(3, size // 2, proof[:64], bytes(32))
    second = lf.Head(ORIGIN, size // 2, root, 0)
    assert lf._apart(first, second, proof[:64]) == "fork"


def test_a_proof_of_the_longest_kind_verifies() -> None:
    """A leaf at the far right of a tree of 2^63 - 1 leaves has 62 hashes, and is checked as any:
    the tree is built here along that one path only."""
    size = 2**63 - 1
    root, proof = bytes(32), [bytes([n]) * 32 for n in range(62)]
    for p in proof:
        root = lf.node_hash(p, root)
    lf.verify_inclusion(size - 1, size, bytes(32), proof, root)
    refused = refusal(lf.verify_inclusion, size - 2, size, bytes(32), proof, root)
    assert refused == ("inclusion", size - 2)


# -- tiles and bundles ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("number", "named"),
    [
        (0, "000"), (5, "005"), (67, "067"), (999, "999"), (1000, "x001/000"),
        (1_234_067, "x001/x234/067"), (10**9, "x001/x000/x000/000"),
    ],
)  # fmt: skip
def test_a_tile_is_named_in_groups_of_three_digits(number: int, named: str) -> None:
    assert lf.tile_path(0, number, 256) == f"tile/0/{named}"
    assert lf.tile_path(3, number, 255) == f"tile/3/{named}.p/255"
    assert lf.entries_path(number, 256) == f"tile/entries/{named}"
    assert lf.entries_path(number, 1) == f"tile/entries/{named}.p/1"
    assert lf.org_path("0" * 32, number, 7) == f"org/{'0' * 32}/{named}.p/7"


def test_the_tiles_of_a_count_are_its_full_ones_and_its_partial() -> None:
    assert list(lf.tile_spans(0)) == []
    assert list(lf.tile_spans(1)) == [(0, 1)]
    assert list(lf.tile_spans(256)) == [(0, 256)]
    assert list(lf.tile_spans(257)) == [(0, 256), (1, 1)]
    assert list(lf.tile_spans(1001)) == [(0, 256), (1, 256), (2, 256), (3, 233)]


def test_a_bundle_reads_back_what_was_written_and_nothing_else() -> None:
    entries = [b"", b"a", b"b" * 1000, b"c" * 16_448]
    bundle = lf.entries_bundle(entries)
    assert bundle[:5] == b"\0\0\0\1a"
    hashes = [lf.leaf_hash(entry) for entry in entries]
    assert lf.read_entries(bundle, 512, hashes) == entries
    assert refusal(lf.read_entries, bundle[:-1], 512, hashes) == ("tiles", 515)
    assert refusal(lf.read_entries, bundle + b"\0", 512, hashes) == ("tiles", 512)
    ends_empty = lf.entries_bundle([b"a", b""])  # cut in the middle of the empty one's length
    assert refusal(lf.read_entries, ends_empty[:-1], 512, hashes[1::-1]) == ("tiles", 513)
    changed = bundle.replace(b"\0\1a", b"\0\1b")
    for altered in (changed[:-1], changed + b"\0"):  # the entries first
        assert refusal(lf.read_entries, altered, 512, hashes) == ("tiles", 513)
    records = [(7, b"a"), (2**40, b"bc")]
    bundle = lf.org_bundle(records)
    assert bundle == bytes(7) + b"\7\0\1a" + (2**40).to_bytes(8, "big") + b"\0\2bc"
    assert lf.read_org_bundle(bundle, 2) == records
    for data, count in ((bundle[:-1], 2), (bundle + b"\0", 2), (bundle, 1), (bundle, 3)):
        refused = refusal(lf.read_org_bundle, data, count)
        assert refused == ("tiles", None)


# -- receipts and answers -------------------------------------------------------------------------

PAYLOAD = '{"org":"default","record_sha256":"00"}'


def log_of(*leaves: lf.EventLeaf) -> tuple[list[bytes], list[list[bytes]]]:
    entries = [lf.encoded(lf.Bridge(ORIGIN, 0, "", ZERO)), *map(lf.encoded, leaves)]
    return entries, lf.tree_levels([lf.leaf_hash(entry) for entry in entries])


def receipt_of(**changed: Any) -> dict[str, Any]:
    hashed = lf.event_hash(ZERO, "d-1", "decision.created", PAYLOAD, TIME)
    entries, levels = log_of(event(subject="d-1", prev_hash=ZERO, event_hash=hashed, org_prev=0))
    head = lf.Head(ORIGIN, 2, lf.root_at(levels, 2), NOW)
    whole = {
        "format": "mendari.log-receipt/1",
        "origin": ORIGIN,
        "index": 1,
        "leaf": base64.b64encode(entries[1]).decode(),
        "proof": [base64.b64encode(p).decode() for p in lf.inclusion_proof(levels, 1, 2)],
        "head": lf.signed(lf.head_text(head), ORIGIN, [OLD]),
        "event": {"payload": PAYLOAD},
        **changed,
    }
    return {name: value for name, value in whole.items() if value is not None}


def receipt_code(receipt: dict[str, Any], **given: Any) -> str:
    sent = json.dumps(receipt).encode()
    return refusal(lf.verify_receipt, sent, ENTRY, **given)[0]


def test_a_receipt_is_held_to_its_members_and_its_cap() -> None:
    sent = json.dumps(receipt_of()).encode()
    proved = lf.verify_receipt(sent, ENTRY)
    assert (proved.index, proved.head.size, proved.leaf.subject) == (1, 2, "d-1")
    assert proved.note == receipt_of()["head"] and proved.payload is not None
    padded = sent + b" " * (32 * 1024 - len(sent))
    assert lf.verify_receipt(padded, ENTRY).index == 1
    assert refusal(lf.verify_receipt, padded + b" ", ENTRY) == ("too_large", None)
    changed: dict[str, Any]
    for changed in (
        {"format": "mendari.log-receipt/2"}, {"origin": 1}, {"index": "1"}, {"index": 1.0},
        {"index": -1}, {"leaf": "="}, {"leaf": 1}, {"proof": "x"}, {"proof": ["AAAA"]},
        {"proof": [1]}, {"head": 1}, {"event": []}, {"event": {}}, {"event": {"payload": 1}},
        {"event": {"payload": PAYLOAD, "more": 1}}, {"answer": {}}, {"answer": {"salt": "AA"}},
        {"answer": {"salt": 1}}, {"answer": []}, {"status": "done"}, {"head": None},
    ):  # fmt: skip
        assert receipt_code(receipt_of(**changed)) == "malformed", changed


def test_a_receipt_s_payload_is_json_with_an_org_of_its_own_kind() -> None:
    """Hashes that hold over a payload that is no object, or whose `org` is a number."""
    for payload in ("[]", '{"org":1}', "{"):
        hashed = lf.event_hash(ZERO, "d-1", "decision.created", payload, TIME)
        entries, levels = log_of(event(subject="d-1", prev_hash=ZERO, event_hash=hashed))
        head = lf.Head(ORIGIN, 2, lf.root_at(levels, 2), NOW)
        receipt = receipt_of(
            leaf=base64.b64encode(entries[1]).decode(),
            head=lf.signed(lf.head_text(head), ORIGIN, [OLD]),
            event={"payload": payload},
        )
        assert receipt_code(receipt) == "malformed", payload
    assert receipt_code(receipt_of(event={"payload": "\0"})) == "malformed"


def test_a_receipt_s_index_is_checked_before_its_leaf() -> None:
    bridge = base64.b64encode(lf.encoded(lf.Bridge(ORIGIN, 0, "", ZERO))).decode()
    sent = json.dumps(receipt_of(leaf=bridge)).encode()
    assert refusal(lf.verify_receipt, sent, ENTRY) == ("leaf", 1)
    sent = json.dumps(receipt_of(leaf=bridge, index=2)).encode()  # the head's size
    assert refusal(lf.verify_receipt, sent, ENTRY) == ("inclusion", 2)
    sent = json.dumps(receipt_of(leaf="AAAA")).encode()
    assert refusal(lf.verify_receipt, sent, ENTRY) == ("leaf", 1)


def test_what_is_signed_after_a_rotation_is_checked_with_the_introductions() -> None:
    """A receipt, a stream and a pull whose head the new key signed."""
    note = introduction(NEW, 2, OLD, NEW)
    taken = lf.checked_keys(keys_of(note), ENTRY).introductions

    def by_new(signed: str) -> str:
        return lf.signed(lf.read_note(signed).text, ORIGIN, [NEW])

    sent = json.dumps(receipt_of(head=by_new(receipt_of()["head"]))).encode()
    assert lf.verify_receipt(sent, ENTRY, taken).index == 1
    assert refusal(lf.verify_receipt, sent, ENTRY) == ("missing_signature", 2)
    head, served = streamed()
    head = by_new(head)
    assert lf.verify_stream(head, ENTRY, "default", served, introductions=taken) == 3
    refused = refusal(lf.verify_stream, head, ENTRY, "default", served)
    assert refused == ("missing_signature", 4)
    listed = keys_of(introduction(NEW, 2, OLD, NEW, after=REGISTRY), kind="registry")
    code, client = pulled(5, lf.Client(REGISTRY), by=NEW, log_keys=listed)
    assert code is None and client.head is not None
    assert pulled(5, lf.Client(REGISTRY), by=NEW)[0] == "missing_signature"


def test_a_pending_receipt_kept_is_itself_held_to_its_form() -> None:
    leaf = lf.decoded(base64.b64decode(receipt_of()["leaf"]), "engine")
    assert isinstance(leaf, lf.EventLeaf)
    pending = {
        "format": "mendari.log-receipt/1",
        "status": "pending",
        "origin": ORIGIN,
        "subject": "d-1",
        "event_hash": leaf.event_hash,
        "url": "/api/log/receipts/d-1",
    }
    sent = json.dumps(receipt_of()).encode()
    assert lf.verify_receipt(sent, ENTRY, pending=json.dumps(pending).encode()).index == 1
    for changed in (
        {"format": "x"}, {"status": "done"}, {"origin": 1}, {"subject": 1}, {"url": 1},
        {"event_hash": leaf.event_hash.upper()}, {"event_hash": 1}, {"more": 1}, {"answer": 1},
    ):  # fmt: skip
        kept = json.dumps({**pending, **changed}).encode()
        assert receipt_code(receipt_of(), pending=kept) == "malformed", changed
    assert receipt_code(receipt_of(), pending=b" " * 32_769) == "too_large"


def answered(salts: dict[str, str | None], own: bytes | None) -> str | None:
    """The code a receipt and its answer give, where the log committed to the answer under the
    salt of 32 zeros, and each of the receipt, the pending one and the caller has the salt
    given (`None`: none)."""
    body = b'{"id": "d-1", "confidence": 1.0}'
    commitment = lf.answer_commitment(bytes(32), lf.answer_view(lf.ROUTES[0], body))
    payload = json.dumps({"answer_sha256": commitment, "org": "default"}, separators=(",", ":"))
    hashed = lf.event_hash(ZERO, "d-1", "decision.created", payload, TIME)
    entries, levels = log_of(event(subject="d-1", prev_hash=ZERO, event_hash=hashed))
    head = lf.signed(lf.head_text(lf.Head(ORIGIN, 2, lf.root_at(levels, 2), NOW)), ORIGIN, [OLD])
    held = {name: None if salt is None else {"salt": salt} for name, salt in salts.items()}
    receipt = receipt_of(
        leaf=base64.b64encode(entries[1]).decode(),
        head=head,
        event={"payload": payload},
        answer=held["receipt"],
    )
    pending = {
        "format": "mendari.log-receipt/1",
        "status": "pending",
        "origin": ORIGIN,
        "subject": "d-1",
        "event_hash": hashed,
        "url": "/",
        **({} if held["pending"] is None else {"answer": held["pending"]}),
    }
    try:
        lf.verify_receipt(
            json.dumps(receipt).encode(),
            ENTRY,
            pending=json.dumps(pending).encode(),
            answer=lf.Answer(lf.ROUTES[0], body, own),
        )
    except lf.LogRefused as refused:
        return refused.code
    return None


def test_an_answer_is_checked_with_the_caller_s_salt_then_the_receipt_s_then_the_pending() -> None:
    right, wrong = "A" * 43, "B" * 42 + "A"
    assert answered({"receipt": wrong, "pending": wrong}, bytes(32)) is None
    assert answered({"receipt": right, "pending": right}, b"\1" * 32) == "answer"
    assert answered({"receipt": right, "pending": wrong}, None) is None
    assert answered({"receipt": wrong, "pending": right}, None) == "answer"
    assert answered({"receipt": None, "pending": right}, None) is None
    assert answered({"receipt": None, "pending": None}, None) == "answer"


def test_the_view_is_what_the_route_s_answer_decided() -> None:
    decide, fhir, smart = lf.ROUTES
    body = b'{"id":"d","notice":1,"receipt":2,"replay":3,"outputs":{"a":1.0},"x":[]}'
    number = lf.Number("1.0")
    assert lf.answer_view(decide, body) == {
        "decision": {"id": "d", "x": []},
        "outputs": {"a": number},
    }
    for route in (fhir, smart):
        assert lf.answer_view(route, b'{"decision":{"id":"d","notice":1},"task":{}}') == {
            "decision": {"id": "d", "notice": lf.Number("1")},
            "outputs": {},
        }
        assert refusal(lf.answer_view, route, body) == ("malformed", None)
        assert refusal(lf.answer_view, route, b'{"decision":[]}') == ("malformed", None)
    with pytest.raises(ValueError, match=r"\Ano route whose answer can be checked\Z"):
        lf.answer_view("POST /fhir/$decide", body)
    actions = b'{"actions":[{"release":1,"id":"a"},2,{"nested":{"release":3}}],"release":4}'
    assert lf.written(lf.answer_view(decide, actions)) == (
        '{"decision":{"actions":[{"id":"a"},2,{"nested":{"release":3}}],"release":4},"outputs":{}}'
    )
    assert lf.written(lf.answer_view(decide, b'{"actions":{"release":1}}')) == (
        '{"decision":{"actions":{"release":1}},"outputs":{}}'
    )


# -- the client -----------------------------------------------------------------------------------


def tree_note(levels: list[list[bytes]], size: int, time: int = NOW) -> str:
    head = lf.Head(ORIGIN, size, lf.root_at(levels, size), time)
    return lf.signed(lf.head_text(head), ORIGIN, [OLD])


HONEST = lf.tree_levels([lf.leaf_hash(bytes([n])) for n in range(40)])
FORKED = lf.tree_levels([lf.leaf_hash(bytes([n, n > 9])) for n in range(40)])


def test_a_fork_keeps_both_notes_and_refuses_everything_after() -> None:
    kept = tree_note(HONEST, 20)
    client = lf.client_head(lf.Client(ENTRY), kept, NOW).client
    other = tree_note(FORKED, 30)
    shown = lf.consistency_proof(FORKED, 20, 30)
    outcome = lf.client_head(client, other, NOW, proof=shown)
    assert (outcome.code, outcome.at) == ("fork", 30)
    assert outcome.client.evidence == lf.ForkEvidence((kept, other), tuple(shown))
    assert outcome.client.head == client.head
    good = tree_note(HONEST, 30)
    proof = lf.consistency_proof(HONEST, 20, 30)
    assert lf.client_head(client, good, NOW, proof=proof).code is None
    for again in (
        lf.client_head(outcome.client, good, NOW, proof=proof),
        lf.client_export(outcome.client, kept, keys_of(), NOW),
    ):
        assert (again.client, again.code, again.at) == (outcome.client, "fork", None)


def test_two_lists_of_introductions_that_disagree_are_kept_as_evidence() -> None:
    one, other = introduction(NEW, 30, OLD, NEW), introduction(OTHER, 25, OLD, OTHER)
    note = tree_note(HONEST, 20)
    held = lf.client_head(lf.Client(ENTRY), note, NOW, log_keys=keys_of(one)).client
    assert [i.note for i in held.introductions] == [one]
    outcome = lf.client_export(held, note, keys_of(other), NOW)
    assert (outcome.code, outcome.at) == ("fork", None)
    assert outcome.client.evidence == lf.ForkEvidence(lists=((one,), (other,)))


def test_an_introduction_held_keeps_its_form_and_what_is_past_the_list_is_added() -> None:
    """Anyone can add a line to a note: what was signed is compared, and nothing held changes."""
    one = introduction(NEW, 25, OLD, NEW)
    two = introduction(OTHER, 30, NEW, OTHER, after=since(25, NEW))
    lined = one + "\N{EM DASH} anyone AAAAAAA=\n"
    note = tree_note(HONEST, 20)
    held = lf.client_head(lf.Client(ENTRY), note, NOW, log_keys=keys_of(one)).client
    for served, kept in (((lined,), [one]), ((lined, two), [one, two]), ((), [one])):
        outcome = lf.client_head(held, note, NOW, log_keys=keys_of(*served))
        assert outcome.code is None
        assert [i.note for i in outcome.client.introductions] == kept


def test_a_client_of_a_later_entry_holds_and_shows_only_what_is_past_it() -> None:
    later, one = since(5, NEW), introduction(NEW, 5, OLD, NEW)
    two = introduction(OTHER, 30, NEW, OTHER, after=later)
    rogue = introduction(COMPANION, 25, NEW, COMPANION, after=later)
    note = lf.signed(lf.read_note(tree_note(HONEST, 20)).text, ORIGIN, [NEW])
    held = lf.client_head(lf.Client(later), note, NOW, log_keys=keys_of(one, two)).client
    assert [i.note for i in held.introductions] == [two]
    cut = keys_of(two, root={"from": 2, "keys": [text_of(NEW)]})
    assert lf.client_head(held, note, NOW, log_keys=cut).code == "keys"  # it makes no such entry
    cut = keys_of(two, root={"from": 5, "keys": [text_of(NEW)]})
    assert lf.client_head(held, note, NOW, log_keys=cut) == lf.Outcome(held)
    outcome = lf.client_head(held, note, NOW, log_keys=keys_of(one, rogue))
    assert outcome.code == "fork"
    assert outcome.client.evidence == lf.ForkEvidence(lists=((two,), (rogue,)))


@given(st.integers(1, 40), st.integers(1, 40), st.data())
def test_no_proof_makes_a_fork_of_two_heads_of_one_tree(one: int, other: int, data: Any) -> None:
    """A proof is the server's and not signed: whatever it holds, the heads of one history are
    never evidence, and the right proof is taken after it."""
    hashes = st.sampled_from([node for level in (*HONEST, *FORKED) for node in level])
    client = lf.client_head(lf.Client(ENTRY), tree_note(HONEST, one), NOW).client
    note, right = tree_note(HONEST, other), lf.consistency_proof(HONEST, *sorted((one, other)))
    proof = data.draw(st.lists(hashes, max_size=8) | st.just([bytes(32)] * 65))
    if data.draw(st.booleans()) and right:
        proof = [*right]
        proof[data.draw(st.integers(0, len(right) - 1))] = data.draw(hashes)
    for outcome in (
        lf.client_head(client, note, NOW, proof=proof),
        lf.client_export(client, note, keys_of(), NOW, proof=proof),
    ):
        assert outcome.code in (None, "consistency", "too_large")
        assert outcome.code is None or outcome == lf.Outcome(client, outcome.code, other)
        assert outcome.client.evidence is None
        again = lf.client_head(outcome.client, note, NOW, proof=right)
        assert again.code is None


@given(st.integers(1, 39), st.data())
def test_a_proof_cut_into_other_lengths_shows_no_fork(first: int, data: Any) -> None:
    """A node's hash is of its two sides end to end: the same bytes cut elsewhere would lead to
    the larger head's root, and to another smaller one."""
    second = data.draw(st.integers(first + 1, 40))
    right = lf.consistency_proof(HONEST, first, second)
    assume(len(right) > 1)
    at, shift = data.draw(st.integers(0, len(right) - 2)), data.draw(st.integers(1, 63))
    assume(shift != 32)
    joined = right[at] + right[at + 1]
    proof = [*right[:at], joined[:shift], joined[shift:], *right[at + 2 :]]
    client = lf.client_head(lf.Client(ENTRY), tree_note(HONEST, first), NOW).client
    outcome = lf.client_head(client, tree_note(HONEST, second), NOW, proof=proof)
    assert outcome == lf.Outcome(client, "consistency", second)


@given(st.integers(11, 39), st.data())
def test_the_larger_tree_s_own_proof_shows_a_fork(first: int, data: Any) -> None:
    """Of two trees that part at leaf 10: from every smaller size but the powers of two, whose
    root the proof leaves out."""
    second = data.draw(st.integers(first + 1, 40))
    proof = lf.consistency_proof(FORKED, first, second)
    smaller, larger = tree_note(HONEST, first), tree_note(FORKED, second)
    code = "consistency" if first in (16, 32) else "fork"
    for kept, sent in ((smaller, larger), (larger, smaller)):
        client = lf.client_head(lf.Client(ENTRY), kept, NOW).client
        assert lf.client_head(client, sent, NOW, proof=proof).code == code
        # The smaller tree's proof does not lead to the larger head's root, and shows nothing.
        own = lf.consistency_proof(HONEST, first, second)
        assert lf.client_head(client, sent, NOW, proof=own).code == "consistency"


def test_one_size_and_root_with_other_recalls_is_a_fork() -> None:
    """The recalled versions are a function of the tree: two heads of one tree say one set."""

    def beat(recalls: int, time: int) -> str:
        head = lf.Head(ORIGIN, 20, lf.root_at(HONEST, 20), time, bytes([recalls]) * 32)
        return lf.signed(lf.head_text(head), ORIGIN, [OLD])

    kept, hidden = beat(1, NOW), beat(2, NOW + 1)
    client = lf.client_head(lf.Client(REGISTRY), kept, NOW).client
    assert lf.client_head(client, beat(1, NOW + 1), NOW).code is None
    listed = keys_of(kind="registry")
    for outcome in (
        lf.client_head(client, hidden, NOW),
        lf.client_export(client, hidden, listed, NOW),
    ):
        assert (outcome.code, outcome.at) == ("fork", 20)
        assert outcome.client.evidence == lf.ForkEvidence((kept, hidden))


def test_a_proof_that_fails_puts_no_stale_export_off() -> None:
    client = lf.client_head(lf.Client(ENTRY), tree_note(HONEST, 20), NOW).client
    ahead, right = tree_note(HONEST, 30), lf.consistency_proof(HONEST, 20, 30)
    for proof, code in (([], "consistency"), ([bytes(32)] * 65, "too_large")):
        due = lf.client_export(client, ahead, keys_of(), NOW + 3_600_000, proof=proof)
        assert due == lf.Outcome(client, code, 30)
        late = lf.client_export(client, ahead, keys_of(), NOW + 3_600_001, proof=proof)
        assert late == lf.Outcome(client, "stale_export", 20)
    covered = lf.client_export(client, ahead, keys_of(), NOW + 3_600_001, proof=right)
    assert (covered.code, covered.client.uncovered) == (None, ())


def test_a_refused_head_leaves_the_introductions_taken_with_it() -> None:
    listed = keys_of(introduction(NEW, 30, OLD, NEW))
    late = tree_note(HONEST, 20, NOW + 600_001)
    outcome = lf.client_head(lf.Client(ENTRY), late, NOW, log_keys=listed)
    assert (outcome.code, outcome.at) == ("time", 20)
    assert outcome.client.head is None and len(outcome.client.introductions) == 1
    bad = lf.client_head(lf.Client(ENTRY), late, NOW, log_keys=b"{}")
    assert (bad.client, bad.code) == (lf.Client(ENTRY), "malformed")


def test_the_head_kept_of_one_size_is_the_later_and_the_first_of_one_time() -> None:
    kept = tree_note(HONEST, 20)
    client = lf.client_head(lf.Client(ENTRY), kept, NOW).client
    assert client.note == kept
    again = lf.signed(lf.read_note(kept).text, ORIGIN, [OLD, OTHER])
    assert lf.client_head(client, again, NOW) == lf.Outcome(client)
    later = tree_note(HONEST, 20, NOW + 1)
    held = lf.client_head(client, later, NOW + 1).client
    assert held.note == later and held.head is not None and held.head.time == NOW + 1
    proof = lf.consistency_proof(HONEST, 20, 30)
    early = lf.client_head(held, tree_note(HONEST, 30), NOW + 1, proof=proof)
    assert (early.client, early.code, early.at) == (held, "time", 30)


def test_an_exported_head_that_forks_is_kept_as_evidence() -> None:
    kept, other = tree_note(HONEST, 20), tree_note(FORKED, 20)
    client = lf.client_head(lf.Client(ENTRY), kept, NOW).client
    outcome = lf.client_export(client, other, keys_of(), NOW)
    assert (outcome.code, outcome.at) == ("fork", 20)
    shown = lf.ForkEvidence((kept, other))
    assert outcome.client == dataclasses.replace(client, evidence=shown)
    assert lf.client_export(client, other, keys_of(), NOW, proof=[bytes(32)]) == outcome


def test_rolled_back_is_said_once_for_each_size_kept() -> None:
    def said(client: lf.Client, size: int, newest: bool = True) -> lf.Outcome:
        assert client.head is not None
        first, second = sorted((size, client.head.size))
        proof = lf.consistency_proof(HONEST, first, second)
        return lf.client_head(client, tree_note(HONEST, size), NOW, proof=proof, newest=newest)

    client = lf.client_head(lf.Client(ENTRY), tree_note(HONEST, 20), NOW).client
    assert said(client, 10, newest=False).code is None  # an older receipt's head
    older, proof = tree_note(HONEST, 10), lf.consistency_proof(HONEST, 10, 20)
    assert lf.client_head(client, older, NOW, proof=proof).code is None  # as where none is said
    first = said(client, 10)
    assert (first.code, first.at) == ("rolled_back", 10)
    assert first.client.head == client.head
    assert said(first.client, 10).code is None
    assert said(said(first.client, 20).client, 9).code is None
    grown = said(first.client, 30)
    assert grown.code is None and grown.client.rolled_back is False
    assert said(grown.client, 10).code == "rolled_back"


def test_an_export_check_before_any_head_takes_the_keys_and_no_more() -> None:
    listed = keys_of(introduction(NEW, 30, OLD, NEW))
    outcome = lf.client_export(lf.Client(ENTRY), tree_note(HONEST, 20), listed, NOW)
    assert outcome.code is None and outcome.client.head is None
    assert len(outcome.client.introductions) == 1


def test_an_exported_head_is_held_to_the_clock_and_its_signatures() -> None:
    client = lf.Client(ENTRY)
    late = lf.client_export(client, tree_note(HONEST, 20, NOW + 600_001), keys_of(), NOW)
    assert (late.client, late.code, late.at) == (client, "time", 20)
    unsigned = lf.client_export(client, note_of(OTHER), keys_of(), NOW)
    assert (unsigned.code, unsigned.at) == ("missing_signature", 5)
    other = lf.client_export(client, note_of(OLD), b"", NOW)
    assert other.code == "malformed"


def test_the_export_is_checked_against_the_interval_the_client_chose() -> None:
    client = lf.client_head(lf.Client(ENTRY), tree_note(HONEST, 20), NOW).client
    behind, proof = tree_note(HONEST, 10), lf.consistency_proof(HONEST, 10, 20)
    for clock, every, code in (
        (NOW + 3_600_000, None, None),
        (NOW + 3_600_001, None, "stale_export"),
        (NOW + 60_000, 60_000, None),
        (NOW + 60_001, 60_000, "stale_export"),
    ):
        given = {} if every is None else {"every": every}
        outcome = lf.client_export(client, behind, keys_of(), clock, proof=proof, **given)
        assert (outcome.code, outcome.at) == (code, None if code is None else 20)


DECIDED = lf.encoded(
    event(
        subject="d-1",
        org_prev=0,
        prev_hash=ZERO,
        event_hash=lf.event_hash(ZERO, "d-1", "decision.created", '{"org":"default"}', TIME),
    )
)


@dataclasses.dataclass(frozen=True)
class History:
    """What one signer says: a tree of 40 leaves with a decision at 1, and its introductions, each
    with the key it makes."""

    levels: list[list[bytes]]
    introductions: tuple[tuple[int, str, Ed25519PrivateKey], ...]

    def head(self, size: int, beat: int) -> str:
        made = [OLD, *(key for start, _, key in self.introductions if start <= size)]
        head = lf.Head(ORIGIN, size, lf.root_at(self.levels, size), NOW + size * 1000 + beat)
        return lf.signed(lf.head_text(head), ORIGIN, [made[-1]])

    def keys(self, listed: int) -> bytes:
        return keys_of(*[note for _, note, _ in self.introductions[:listed]])

    def receipt(self, size: int, beat: int) -> bytes:
        proof = lf.inclusion_proof(self.levels, 1, size)
        made = {
            "format": "mendari.log-receipt/1",
            "origin": ORIGIN,
            "index": 1,
            "leaf": base64.b64encode(DECIDED).decode(),
            "proof": [base64.b64encode(held).decode() for held in proof],
            "head": self.head(size, beat),
            "event": {"payload": '{"org":"default"}'},
        }
        return json.dumps(made).encode()


def history(parts: int, *turns: tuple[int, Ed25519PrivateKey]) -> History:
    """The leaves are one history's up to `parts`, and this one's own from it."""
    entries = [bytes([n, n >= parts]) for n in range(40)]
    entries[1] = DECIDED
    made, by, held = [], OLD, ENTRY
    for start, key in turns:
        made.append((start, introduction(key, start, by, key, after=held), key))
        by, held = key, since(start, key)
    return History(lf.tree_levels([lf.leaf_hash(entry) for entry in entries]), tuple(made))


ONE = history(40, (12, NEW), (26, OTHER))
TWO = history(14, (12, NEW), (30, OTHER))
SERVED = st.tuples(
    st.sampled_from(["head", "receipt", "export"]),
    st.integers(2, 40),
    st.integers(0, 999),
    st.integers(0, 2) | st.none(),
    st.booleans(),
)


def given_to(client: lf.Client, told: History, step: Any) -> lf.Outcome:
    """The client after a step one history serves it, with the larger head's own proof."""
    source, size, beat, listed, newest = step
    kept = size if client.head is None else client.head.size
    first, second = sorted((size, kept))
    proof = lf.consistency_proof(told.levels, first, second)
    keys, clock = None if listed is None else told.keys(listed), NOW + 100_000
    if source == "head":
        note = told.head(size, beat)
        return lf.client_head(client, note, clock, proof=proof, log_keys=keys, newest=newest)
    if source == "export":
        listing = told.keys(listed or 0)
        return lf.client_export(client, told.head(size, beat), listing, clock, proof=proof)
    sent = told.receipt(size, beat)
    outcome, proved = lf.client_receipt(client, sent, clock, proof=proof, log_keys=keys)
    assert (proved is None) == (outcome.code is not None)
    return outcome


@given(st.lists(SERVED, min_size=2, max_size=8))
def test_one_history_never_makes_a_fork_however_it_is_served(steps: list[Any]) -> None:
    """Heads, receipts and exports in any order, with lists of introductions that lag: an honest
    signer is never shown as two."""
    client = lf.Client(ENTRY)
    for step in steps:
        outcome = given_to(client, ONE, step)
        allowed = {None, "missing_signature"} | ({"rolled_back"} if step[0] == "head" else set())
        assert outcome.code in allowed
        client = outcome.client
        assert client.evidence is None


@given(st.lists(st.tuples(st.booleans(), SERVED), min_size=2, max_size=8))
def test_every_fork_s_evidence_convinces_whoever_holds_the_trust_entry(steps: list[Any]) -> None:
    client = lf.Client(ENTRY)
    for other, step in steps:
        outcome = given_to(client, TWO if other else ONE, step)
        if outcome.code == "fork":
            assert outcome.client.evidence is not None
            assert log_cases.shows_two_histories(outcome.client.evidence, ENTRY)
            return
        client = outcome.client
        assert client.evidence is None


def test_a_fork_after_a_rotation_keeps_the_introductions_it_is_checked_with() -> None:
    client = given_to(lf.Client(ENTRY), ONE, ("head", 20, 0, 1, True)).client
    outcome = given_to(client, TWO, ("receipt", 20, 0, None, False))
    assert (outcome.code, outcome.at) == ("fork", 20)
    heads = (ONE.head(20, 0), TWO.head(20, 0))
    held = (ONE.introductions[0][1],)
    assert outcome.client.evidence == lf.ForkEvidence(heads, held=held)
    for note in heads:  # neither is anything to the trust entry alone
        assert refusal(lf.verify_head, note, ENTRY) == ("missing_signature", 20)


def test_a_receipt_given_to_a_client_proves_its_leaf_only_where_its_head_is_taken() -> None:
    sent, clock = ONE.receipt(10, 0), NOW + 10_000
    outcome, proved = lf.client_receipt(lf.Client(ENTRY), sent, clock)
    assert proved == lf.verify_receipt(sent, ENTRY)
    assert outcome == lf.client_head(lf.Client(ENTRY), ONE.head(10, 0), clock)
    assert outcome.client.uncovered == ((10, clock),)
    held = outcome.client
    larger = ONE.receipt(11, 0)
    assert lf.client_receipt(held, larger, clock) == (lf.Outcome(held, "consistency", 11), None)
    ahead = lf.client_receipt(held, larger, NOW + 11_000 - 600_001)
    assert ahead == (lf.Outcome(held, "time", 11), None)
    assert lf.client_receipt(held, b"{}", clock) == (lf.Outcome(held, "malformed"), None)
    pending = json.dumps({"format": "mendari.log-receipt/1", "status": "pending"}).encode()
    assert lf.client_receipt(held, pending, clock) == (lf.Outcome(held, "pending"), None)
    for own in ({"pending": b"{}"}, {"answer": lf.Answer(lf.ROUTES[0], b"{}")}):
        refused, unproved = lf.client_receipt(held, sent, clock, **own)
        assert refused.code in ("malformed", "answer") and unproved is None


# -- an organization's stream ---------------------------------------------------------------------


def streamed() -> tuple[str, list[lf.StreamLeaf]]:
    """Three events of `default`, at indices 1, 2 and 3, under one head."""
    leaves, prev = [], ZERO
    for n in (1, 2, 3):
        hashed = lf.event_hash(prev, f"d-{n}", "decision.created", PAYLOAD, TIME)
        leaves.append(
            event(subject=f"d-{n}", prev_hash=prev, event_hash=hashed, org_prev=n - 1, seq=n)
        )
        prev = hashed
    entries, levels = log_of(*leaves)
    proofs = [tuple(lf.inclusion_proof(levels, n, 4)) for n in range(4)]
    served = [lf.StreamLeaf(n, entries[n], PAYLOAD, proofs[n]) for n in (1, 2, 3)]
    return tree_note(levels, 4), served


def test_a_stream_ends_at_its_first_leaf_or_the_first_asked_for() -> None:
    note, served = streamed()
    assert lf.verify_stream(note, ENTRY, "default", served) == 3
    assert lf.verify_stream(note, ENTRY, "default", served, asked=1) == 3
    assert lf.verify_stream(note, ENTRY, "default", served[1:], asked=2) == 2
    assert lf.verify_stream(note, ENTRY, "default", []) == 0

    def refused(leaves: list[lf.StreamLeaf], asked: int | None = None) -> tuple[str, int | None]:
        return refusal(lf.verify_stream, note, ENTRY, "default", leaves, asked=asked)

    assert refused(served[1:]) == ("org_walk", 2)
    assert refused(served[2:], asked=2) == ("org_walk", 3)
    assert refused(served, asked=2) == ("org_walk", 1)  # more than was asked for
    assert refused([], asked=2) == ("org_walk", None)
    assert refused(served[::-1]) == ("org_walk", 2)
    assert refused([served[0], *served]) == ("org_walk", 1)
    bridge = lf.encoded(lf.Bridge(ORIGIN, 0, "", ZERO))
    _, levels = log_of(*(lf.decoded(s.entry, "engine") for s in served))  # type: ignore[arg-type]
    first = lf.StreamLeaf(0, bridge, PAYLOAD, tuple(lf.inclusion_proof(levels, 0, 4)))
    assert refused([first, *served]) == ("leaf", 0)


# -- a registry's recalled list -------------------------------------------------------------------


def recalled(*versions: str, **changed: Any) -> bytes:
    listed = [{"version": v, "index": 1, "event_hash": ZERO} for v in versions]
    document = {"format": "mendari.registry-recalls/1", "origin": ORIGIN, "size": 5}
    return json.dumps({**document, "recalls": listed, **changed}).encode()


def test_the_recalled_list_s_hash_is_the_specification_s() -> None:
    listed = lf.read_recalls(recalled("a/b@1.0.0", "a/c@1.0.0"))
    label, lines = b"mendari.recalls/1", [f"a/{n}@1.0.0 {ZERO}".encode() for n in "bc"]
    framed = b"".join(len(line).to_bytes(4, "big") + line for line in lines)
    whole = len(label).to_bytes(4, "big") + label + (2).to_bytes(4, "big") + framed
    assert lf.recalls_hash(listed.recalls) == hashlib.sha256(whole).digest()


def test_a_recalled_list_is_held_to_its_form() -> None:
    longest = f"{'n' * 63}/{'m' * 63}@1.0.0-{'r' * 58}"
    assert lf.read_recalls(recalled(longest, "0/0@0.0.0+a.b-C")).size == 5
    first = {"version": "a/b@1.0.0", "index": 0, "event_hash": ZERO}
    least = lf.read_recalls(recalled(size=1, recalls=[first]))
    assert (least.size, least.recalls) == (1, (lf.Recall("a/b@1.0.0", 0, ZERO),))
    assert refusal(lf.read_recalls, recalled(size=0)) == ("malformed", None)
    for version in (
        longest + "r", "n" + longest, longest.replace("@", "m@"), "a/b@1.0", "a/b@1.0.0-",
        "a/b@1.0.0 ", "a/b@1.0.0\n", "a/b@1.0.0_x", "-a/b@1.0.0", "a/-b@1.0.0", "A/b@1.0.0",
        "a/é@1.0.0", "a/b@\N{ARABIC-INDIC DIGIT ONE}.0.0", "a/b", "/b@1.0.0", "a/@1.0.0",
    ):  # fmt: skip
        assert refusal(lf.read_recalls, recalled(version))[0] == "malformed", version
    good = {"version": "a/b@1.0.0", "index": 1, "event_hash": ZERO}
    changed: dict[str, Any]
    for changed in (
        {"format": "x"}, {"more": 1}, {"size": "5"}, {"origin": 1}, {"recalls": {}},
        {"recalls": [1]}, {"recalls": [{**good, "more": 1}]}, {"recalls": [{**good, "index": "1"}]},
        {"recalls": [{**good, "event_hash": "0"}]}, {"recalls": [{**good, "version": 1}]},
        {"recalls": [good, good]},
    ):  # fmt: skip
        assert refusal(lf.read_recalls, recalled(**changed))[0] == "malformed", changed
    padded = recalled()
    padded += b" " * (16 * 1024 * 1024 - len(padded))
    assert lf.read_recalls(padded).recalls == ()
    assert refusal(lf.read_recalls, padded + b" ") == ("too_large", None)
    assert refusal(lf.read_recalls, padded + b"{") == ("too_large", None)  # before its form


# -- a registry pull ------------------------------------------------------------------------------

REGISTRY = lf.trust_entry(ORIGIN, "registry", 1, [text_of(OLD)])
ARCHIVE = b"an archive"


def pulled(
    size: int,
    client: lf.Client,
    agent: str = "acme/triage",
    by: Ed25519PrivateKey = OLD,
    **changed: Any,
) -> tuple[str | None, lf.Client]:
    """What pulling `agent`'s 1.0.0 gives where the registry's newest head is of `size`: a roll
    back is said at that size."""
    digest = hashlib.sha256(ARCHIVE).hexdigest()
    payload = json.dumps(
        {"agent": agent, "version": "1.0.0", "archive_sha256": digest, "digest": digest}
    )
    subject, kind = f"{agent}@1.0.0", "agent.published"
    hashed = lf.event_hash(ZERO, subject, kind, payload, TIME)
    leaf = event(log="registry", subject=subject, kind=kind, org="acme", event_hash=hashed)
    leaf = dataclasses.replace(leaf, prev_hash=ZERO)
    entries, levels = log_of(leaf, *(event(log="registry", seq=n) for n in range(8, 12)))
    head = lf.Head(ORIGIN, size, lf.root_at(levels, size), NOW, lf.recalls_hash(()))
    note = lf.signed(lf.head_text(head), ORIGIN, [by])
    receipt = receipt_of(
        leaf=base64.b64encode(entries[1]).decode(),
        proof=[base64.b64encode(p).decode() for p in lf.inclusion_proof(levels, 1, size)],
        head=note,
        event={"payload": payload},
    )
    kept = size if client.head is None else client.head.size
    proof = () if kept == size else lf.consistency_proof(levels, *sorted((kept, size)))
    pull = lf.Pull(
        version=subject,
        note=note,
        proof=tuple(proof),
        recalls=recalled(size=size),
        receipt=json.dumps(receipt).encode(),
        archive=ARCHIVE,
        digest=digest,
    )
    outcome = lf.verify_pull(client, dataclasses.replace(pull, **changed), NOW)
    assert outcome.code != "rolled_back" or outcome.at == size
    return outcome.code, outcome.client


def test_a_registry_behind_the_kept_head_is_refused_every_time() -> None:
    """Not once, as a client of an engine is told: a second pull would take a list that may
    leave out a recall the kept head covers."""
    code, client = pulled(5, lf.Client(REGISTRY))
    assert code is None and client.head is not None and client.head.size == 5
    assert lf.read_note(client.note).text == lf.head_text(client.head)
    assert client.uncovered == ((5, NOW),)
    for _ in range(3):
        code, client = pulled(4, client)
        assert code == "rolled_back" and client.head is not None and client.head.size == 5
        assert client.rolled_back is True
        assert pulled(4, client, recalls=b"{")[0] == "rolled_back"  # before the list is read
    assert pulled(5, client)[0] is None


def test_a_pull_takes_the_registry_s_keys_and_refuses_after_a_fork() -> None:
    listed = keys_of(introduction(NEW, 30, OLD, NEW, after=REGISTRY), kind="registry")
    code, client = pulled(5, lf.Client(REGISTRY), log_keys=listed)
    assert code is None and len(client.introductions) == 1
    assert pulled(5, client, log_keys=b"")[0] == "malformed"
    other = keys_of(introduction(OTHER, 30, OLD, OTHER, after=REGISTRY), kind="registry")
    code, client = pulled(5, client, log_keys=other)
    assert code == "fork" and pulled(5, client) == ("fork", client)


def test_a_maximum_age_past_its_bounds_is_the_caller_s_mistake() -> None:
    """It is no code, and said before anything else: to a client that holds a fork too."""
    forked = lf.Client(REGISTRY, evidence=lf.ForkEvidence(("a", "b")))
    pull = lf.Pull("a/b@1.0.0", "", (), b"", b"", b"", "")
    for age in (300_000, 21_600_000):
        assert lf.verify_pull(forked, pull, NOW, max_age=age) == lf.Outcome(forked, "fork")
    for age in (299_999, 21_600_001, 0, -1):
        with pytest.raises(
            ValueError, match=r"^a maximum head age is from 300,000 to 21,600,000 ms$"
        ):
            lf.verify_pull(forked, pull, NOW, max_age=age)


def test_a_pull_of_no_version_or_by_an_engine_s_entry_is_the_caller_s_mistake() -> None:
    """As a maximum age is: no code, and before anything else, a fork held included."""
    evidence = lf.ForkEvidence(("a", "b"))
    good = lf.Pull("a/b@1.0.0", "", (), b"", b"", b"", "", log_keys=b"{")
    for client in (lf.Client(REGISTRY), lf.Client(REGISTRY, evidence=evidence)):
        code = "malformed" if client.evidence is None else "fork"
        assert lf.verify_pull(client, good, NOW) == lf.Outcome(client, code)
        for version in ("", "a/b", "a/b@1.0", "a@1.0.0", "a/b@c@1.0.0", "a/b@1.0.0\n", "A/b@1.0.0"):
            pull = dataclasses.replace(good, version=version)
            with pytest.raises(
                ValueError, match=r"^a version to pull is <namespace>/<name>@<version>$"
            ):
                lf.verify_pull(client, pull, NOW)
    for client in (lf.Client(ENTRY), lf.Client(ENTRY, evidence=evidence)):
        with pytest.raises(
            ValueError, match=r"^a pull is checked against the trust entry of a registry's log$"
        ):
            lf.verify_pull(client, good, NOW)


def test_a_head_that_adds_no_recall_costs_no_sort(monkeypatch: pytest.MonkeyPatch) -> None:
    """A registry signs a head an hour whatever happens: the recalls are sorted and hashed once for
    each set of them, not once for each head."""
    folder = log_cases.LOGS / "honest-recalls"
    files = log_cases.directory(folder)
    entry = log_cases.entry_of(json.loads((folder / "expect.json").read_bytes())["entry"])
    # Each head three times, including those on either side of new recalls.
    files["heads.jsonl"] = b"".join(line * 3 for line in files["heads.jsonl"].splitlines(True))
    hashed, made = lf.recalls_hash, list[list[int]]()

    def counted(held: Sequence[lf.Recall]) -> bytes:
        made.append([recall.index for recall in held])
        return hashed(held)

    monkeypatch.setattr(lf, "recalls_hash", counted)
    assert lf.verify_log(files, entry) == lf.LogReport(10, 21, 3)
    assert made == [[], [3, 2], [4, 3, 2], [8, 7, 6, 4, 3, 2]]


# -- a whole log, made to fail in one place -------------------------------------------------------


def exported(entries: list[bytes], *heads: tuple[int, int], listed: str = "") -> dict[str, bytes]:
    """An export directory of fewer than 256 entries, with a head of each size and time, signed
    by every key (a verifier ignores the ones its entry does not hold), and the introduction
    `listed`."""
    levels = lf.tree_levels([lf.leaf_hash(entry) for entry in entries])
    notes = [
        lf.signed(lf.read_note(tree_note(levels, size, time)).text, ORIGIN, [OLD, NEW])
        for size, time in heads
    ]
    return {
        "log-keys.json": keys_of(*filter(None, [listed])),
        "heads.jsonl": "".join(json.dumps({"note": note}) + "\n" for note in notes).encode(),
        "checkpoint": notes[-1].encode(),
        lf.tile_path(0, 0, len(entries)): b"".join(levels[0]),
        lf.entries_path(0, len(entries)): lf.entries_bundle(entries),
    }


def second(number: int, milli: int = 0) -> str:
    return f"2026-12-09T08:00:0{number}.{milli:03}+00:00"


def chain_of(*changes: dict[str, Any]) -> list[bytes]:
    """The entries of the bridge and of an event of `default` for each of `changes`, linked, a
    second apart."""
    entries = [lf.encoded(lf.Bridge(ORIGIN, 0, "", ZERO))]
    for n, changed in enumerate(changes, 1):
        linked = {"prev_hash": f"{n - 1:064x}", "event_hash": f"{n:064x}", "org_prev": n - 1}
        entries.append(lf.encoded(event(**{"seq": n, "time": second(n), **linked, **changed})))
    return entries


def test_a_log_is_refused_at_the_first_leaf_that_is_wrong() -> None:
    good = chain_of({}, {}, {})
    assert lf.verify_log(exported(good, (2, NOW), (4, NOW)), ENTRY) == lf.LogReport(4, 2, 1)
    for entries, refused in (
        (good[1:], ("bridge", 0)),
        ([*good[:2], b"\0\0\0\1x", good[3]], ("leaf", 2)),
        (chain_of({}, {"seq": 1}, {}), ("order", 2)),
        (chain_of({}, {"time": "x"}, {}), ("time", 2)),
    ):
        assert refusal(lf.verify_log, exported(entries, (len(entries), NOW)), ENTRY) == refused


def test_a_bundle_uses_the_whole_u16_length_before_applying_a_leafs_cap() -> None:
    entries = chain_of({}, {})
    entries[1] = bytes(65_535)
    files = exported(entries, (3, NOW))
    assert refusal(lf.verify_log, files, ENTRY) == ("leaf", 1)
    path = lf.entries_path(0, 3)
    files[path] = files[path][:-1]
    assert refusal(lf.verify_log, files, ENTRY) == ("tiles", 2)


def test_a_head_is_held_to_the_time_of_its_very_last_leaf() -> None:
    entries, last = chain_of({}, {}, {}), lf.ms(second(3))
    assert lf.verify_log(exported(entries, (4, last)), ENTRY).heads == 1
    assert refusal(lf.verify_log, exported(entries, (4, last - 1)), ENTRY) == ("time", 4)


def test_a_key_leaf_hides_no_time_and_is_missed_where_it_should_be() -> None:
    """The event after a key leaf is held to the time of the one before it, and so is a head
    whose last leaf is the key leaf."""
    note = introduction(NEW, 3, OLD, NEW)
    key_leaf = lf.encoded(lf.KeyLeaf(note))

    def rotated(*heads: tuple[int, int], time: str = second(2)) -> dict[str, bytes]:
        bridge, one, two = chain_of({}, {"time": time})
        return exported([bridge, one, key_leaf, two], *heads, listed=note)

    first = lf.ms(second(1))
    assert lf.verify_log(rotated((3, first), (4, NOW)), ENTRY) == lf.LogReport(4, 2, 1)
    early = rotated((4, NOW), time=second(0, 999))
    assert refusal(lf.verify_log, early, ENTRY) == ("time", 3)
    assert refusal(lf.verify_log, rotated((3, first - 1), (4, NOW)), ENTRY) == ("time", 3)
    unmade = exported(chain_of({}, {}, {}), (4, NOW), listed=note)
    assert refusal(lf.verify_log, unmade, ENTRY) == ("keys", 2)


@pytest.mark.parametrize(
    ("text", "fits"),
    [
        ("", True),
        ("a" * lf.MAX_TEXT_BYTES, True),  # exactly the cap
        ("a" * (lf.MAX_TEXT_BYTES + 1), False),  # one byte past it
        ("é" * (lf.MAX_TEXT_BYTES // 2), True),  # 254 bytes of two-byte characters
        ("é" * (lf.MAX_TEXT_BYTES // 2) + "é", False),  # 256 bytes, though 128 characters
        ("a\0b", False),  # U+0000, which text(s) never holds
        ("XX\0XX", False),
        ("\0", False),
        ("a\ud800b", False),  # a lone surrogate: no UTF-8 holds it
    ],
)
def test_a_leaf_text_is_utf8_without_nul_and_at_most_the_cap(text: str, fits: bool) -> None:
    """`leaf_text` (section 5.1): what a leaf's subject, kind or organization holds, each edge."""
    assert lf.leaf_text(text) is fits
