# SPDX-License-Identifier: Apache-2.0
"""Hostile input for the parsers of untrusted input, and the one property each is held to
(ADR-0031, section 2).

**The property** (`fuzz`). A parser given anything its boundary can receive returns, or raises
the error it documents, and nothing else: never an `AttributeError`, `KeyError`, `TypeError`,
`IndexError`, `RecursionError`, `UnicodeError`, `ZeroDivisionError` or any other the caller was
not told of. It also ends: one input may cost at most `SLOW_S` of the test thread's CPU (a
pattern that takes thirteen seconds to check stops a server as surely as one that raises).

**The input** is what the boundary can really receive, not what is well-formed: raw bytes for a
file, any JSON value for a body, any text for a header or a query, and near-valid forms of the
parser's own format, which reach the code behind its first check. The forms the record names
are here by name: duplicate keys, deep nesting, huge integers, lone surrogates, `!!binary`,
NaN and Infinity.

**How much.** CI runs each target on `EXAMPLES` inputs, the same ones every time
(derandomized), beside the examples a target names itself and the committed corpus
(`tests/fixtures/fuzz/`, `tests/test_fuzz_corpus.py`). `MENDARI_FUZZ_EXAMPLES=<n>` runs `n` from
fresh seeds instead, for a sweep; a failure prints the input and how to run it again. An input
a sweep finds is minimized, committed to the corpus, and fixed.

Everything is synthetic, and nothing here reaches a network or a database of its own.
"""

from __future__ import annotations

import base64
import contextlib
import json
import os
import reprlib
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from starlette.requests import Request

from tests.support.timing import time_bound

SWEEP = int(os.environ.get("MENDARI_FUZZ_EXAMPLES", "0"))
EXAMPLES = 25
# The most of the test thread's CPU one input may cost a parser, in seconds: none takes a
# hundredth of it on any input it should take at all.
SLOW_S = 5.0
parser_settings = settings(
    max_examples=SWEEP or EXAMPLES,
    derandomize=not SWEEP,
    database=None,
    deadline=None,
    print_blob=True,
    suppress_health_check=[
        HealthCheck.too_slow,
        HealthCheck.data_too_large,
        HealthCheck.filter_too_much,
        HealthCheck.large_base_example,
    ],
)
# Every target, by name (`core.agent.parse_json`): what the corpus's inputs are run through.
TARGETS: dict[str, Callable[[Any], None]] = {}


def fuzz(
    strategy: st.SearchStrategy[Any],
    *documented: type[BaseException],
    examples: Iterable[Any] = (),
) -> Callable[[Callable[[Any], Any]], Callable[[], None]]:
    """A fuzz target: the test below is given hostile input (each of `examples` every time,
    then what `strategy` draws), calls its parser with it, and must return or raise one of the
    errors the parser documents (`documented`), within `SLOW_S` of this thread's CPU. It is
    named after its file and itself: `test_parse_json` in `test_fuzz_core_parsers.py` is
    `core.parse_json`."""

    def decorate(call: Callable[[Any], Any]) -> Callable[[], None]:
        def held(value: Any) -> None:
            value = built(value)
            began = time.thread_time()
            with contextlib.suppress(*documented):
                call(value)
            spent = time.thread_time() - began
            assert spent <= time_bound(SLOW_S), f"one input took {spent:.1f} s of CPU"

        suite = call.__module__.rpartition("test_fuzz_")[2].removesuffix("_parsers")
        name = f"{suite}.{call.__name__.removeprefix('test_')}"
        TARGETS[name] = held
        held.__name__ = call.__name__
        drawn = parser_settings(given(value=strategy)(held))
        forms = tuple(examples)

        def test() -> None:
            # The named forms first, by hand: Hypothesis writes an explicit example out to
            # report it, and a value nested thousands deep ends that with a `RecursionError`
            # of its own.
            for position, form in enumerate(forms):
                try:
                    held(form)
                except BaseException as error:
                    shown = reprlib.repr(form)
                    raise AssertionError(f"{name}, form {position} ({shown}): {error!r}") from error
            drawn()

        test.__name__ = test.__qualname__ = call.__name__
        test.__module__, test.__doc__ = call.__module__, call.__doc__
        return test

    return decorate


# -- values -------------------------------------------------------------------------------------

LONE = "\ud800"  # half a character: JSON can carry it (`"\ud800"`), UTF-8 cannot
any_char = st.characters(exclude_categories=())  # lone surrogates included
wild_text = st.text(alphabet=any_char, max_size=60)
plain_text = st.text(max_size=80)
# About as many digits as a JSON number can bring a parser: Python reads no more than 4,300
# from text, so a longer one is hostile only as bytes (`JSON_BYTES_FORMS`), never as a value.
HUGE = 10**4000
numbers = (
    st.integers()
    | st.integers(min_value=10**400, max_value=10**450)
    | st.floats(allow_nan=True, allow_infinity=True)
    | st.sampled_from([HUGE, -HUGE, float("nan"), float("inf"), -0.0, 2**63, -(2**63) - 1])
)
scalars = st.none() | st.booleans() | numbers | wild_text
json_values = st.recursive(
    scalars,
    lambda inner: st.lists(inner, max_size=5) | st.dictionaries(wild_text, inner, max_size=5),
    max_leaves=25,
)


def nest(depth: int, kind: str) -> Any:
    """A value nested `depth` deep, built without recursion."""
    value: Any = "x"
    for _ in range(depth):
        value = [value] if kind == "list" else {"a": value}
    return value


@dataclass(frozen=True)
class Nested:
    """A value nested `depth` deep, by name: what a strategy draws and a report shows, where
    the value itself cannot be written out. `built` puts the value in its place."""

    depth: int
    kind: str


def built(value: Any, levels: int = 4) -> Any:
    """`value` with each `Nested` in its first few levels replaced by the value it names."""
    if isinstance(value, Nested):
        return nest(value.depth, value.kind)
    if levels and isinstance(value, (list, tuple)) and any(_names_one(item) for item in value):
        return type(value)(built(item, levels - 1) for item in value)
    if levels and isinstance(value, dict) and any(_names_one(item) for item in value.values()):
        return {key: built(item, levels - 1) for key, item in value.items()}
    return value


def _names_one(value: Any) -> bool:
    return isinstance(value, (Nested, list, tuple, dict))


def _deepest_read() -> int:
    """How deep a JSON text may nest and still be read by this interpreter."""
    low, high = 1, 400_000
    while low < high:
        middle = (low + high + 1) // 2
        try:
            json.loads("[" * middle + "]" * middle)
        except RecursionError:
            high = middle - 1
        else:
            low = middle
    return low


# The deepest value a JSON body can bring a parser here, less the few levels a target wraps it
# in: 986 on Python 3.11 and near 9,990 from 3.12, whose reader goes ten times deeper. Deeper
# than any limit a parser sets itself. A text nested deeper is hostile only as bytes, which the
# reader refuses (`JSON_BYTES_FORMS`): no value is made of it.
DEEPEST = _deepest_read() - 8
deep = st.builds(Nested, st.integers(1, DEEPEST), st.sampled_from(["list", "dict"]))
anything = json_values | deep
# The values a JSON body is most often wrong with, whatever its format: each target that takes
# a JSON value is given every one, every time.
JSON_FORMS: tuple[Any, ...] = (
    None,
    [],
    {},
    "",
    0,
    True,
    float("nan"),
    float("inf"),
    HUGE,
    LONE,
    {LONE: LONE},
    [None],
    {"": None},
    Nested(DEEPEST, "list"),
    Nested(DEEPEST, "dict"),
    Nested(400, "dict"),
)


def keyed(*names: str) -> st.SearchStrategy[Any]:
    """Objects that use a format's own field names, with hostile values under them."""
    return st.dictionaries(st.sampled_from(names) | wild_text, json_values, max_size=len(names) + 2)


def shaped(valid: dict[str, Any]) -> st.SearchStrategy[Any]:
    """Near-valid forms of one well-formed record: a field dropped, one replaced by a hostile
    value, a key added, or the record wrapped."""
    names = sorted(valid)
    dropped = st.sampled_from(names).map(lambda n: {k: v for k, v in valid.items() if k != n})
    replaced = st.tuples(st.sampled_from(names), json_values).map(lambda t: {**valid, t[0]: t[1]})
    added = st.tuples(wild_text, json_values).map(lambda t: {**valid, t[0]: t[1]})
    return dropped | replaced | added | st.just([valid]) | st.just({"record": valid})


# -- bytes: a file, an archive, a body before anything read it -------------------------------------


def encoded(value: Any) -> bytes:
    """A JSON value as bytes, its lone surrogates and its NaN kept as a hostile sender keeps
    them."""
    return json.dumps(value).encode("utf-8", "surrogatepass")


def wire(value: Any) -> Any:
    """A value as it arrives in a JSON body: what `json.loads` makes of what a hostile sender
    wrote (NaN and lone surrogates read as Python reads them)."""
    return json.loads(encoded(value))


# JSON text no object of Python's is made from: a key twice, and the rest of the named forms.
JSON_BYTES_FORMS: tuple[bytes, ...] = (
    b"",
    b"NaN",
    b"[Infinity]",
    b'{"a": -Infinity}',
    b'"\\ud800"',
    b'{"\\ud800": 1}',
    b'{"a": 1, "a": 2}',
    b"\xff\xfe",
    b"\xef\xbb\xbf{}",
    b"1" * 5000,
    b"[" * 100_000,
    b'{"a":' * 50_000 + b"1" + b"}" * 50_000,
    b"[" * 3000 + b"]" * 3000,
    b"1e999",
    b"\x00",
)
json_bytes = (
    st.binary(max_size=200)
    | json_values.map(encoded)
    | json_values.map(lambda v: json.dumps(v, ensure_ascii=True).encode())
    | st.integers(1, 200_000).map(lambda n: b"[" * n + b"]" * n)
    | st.integers(1, 200_000).map(lambda n: b'{"a":' * n + b"1" + b"}" * n)
    | st.integers(1, 20_000).map(lambda n: b"1" * n)
    | st.sampled_from(JSON_BYTES_FORMS)
)
YAML_BYTES_FORMS: tuple[bytes, ...] = (
    b"a: !!binary aGVsbG8=",
    b"a: !!set {x, y}",
    b"a: !!omap [x: 1]",
    b"a: !!pairs [x: 1]",
    b"a: !!bool maybe",
    b"a: !!float ''",
    b"a: !!python/object:os.system x",
    b"a: !!timestamp x",
    b"a: 2024-02-30",
    b"a: .nan",
    b"a: .inf",
    b"a: 1e999",
    b"a: 1\na: 2",
    b"? [x]\n: 1",
    b'a: "\\ud800"',
    b"a: " + b"9" * 5000,
    b"[" * 100_000,
    b"a: &a [x]\nb: [*a, *a]\n" + b"".join(b"c%d: [*a, *a]\n" % n for n in range(2000)),
    b"a0: &a0 [x, x]\n"
    + b"".join(b"a%d: &a%d [*a%d, *a%d]\n" % (n, n, n - 1, n - 1) for n in range(1, 30)),
    b"\xff\xfe",
    b"%YAML 1.1\n---\n...",
    b"<<: *a",
    b"\x00",
)
yaml_tokens = st.sampled_from(
    [
        *("a: ", "- ", "!!binary ", "!!set ", "!!omap ", "!!pairs ", "!!bool maybe", "!!float ''"),
        *("&a ", "*a", "<<: ", "{", "}", "[", "]", ": ", "? ", "| ", "> ", "2024-02-30", "1e999"),
        *(".nan", ".inf", "0x" + "f" * 50, "9" * 5000, "\n", "  ", "\t", "'", '"', "#", "---"),
        *("...", "%YAML 1.1", "~", "!!python/object:os.system ", "!!timestamp x", LONE, "\x00"),
        *("\x85", "a" * 300),
    ]
)
yaml_bytes = (
    st.binary(max_size=200)
    | st.lists(yaml_tokens, max_size=40).map(lambda p: "".join(p).encode("utf-8", "replace"))
    | st.integers(1, 1500).map(lambda n: b"[" * n)  # past its depth, PyYAML takes a second
    | st.sampled_from(YAML_BYTES_FORMS)
)

# -- text: a header, a query value, a token --------------------------------------------------------


def joined(*pieces: str, most: int = 12) -> st.SearchStrategy[str]:
    """Texts made of a format's own pieces, in any order: near-valid forms of it."""
    return st.lists(st.sampled_from(pieces), max_size=most).map("".join)


def b64(value: Any) -> str:
    return base64.urlsafe_b64encode(encoded(value)).decode().rstrip("=")


jwt_like = st.one_of(
    wild_text,
    st.tuples(json_values, json_values, st.binary(max_size=20)).map(
        lambda t: f"{b64(t[0])}.{b64(t[1])}.{base64.urlsafe_b64encode(t[2]).decode().rstrip('=')}"
    ),
    st.tuples(
        keyed("alg", "kid", "typ", "crit", "jku", "x5u"),
        keyed("iss", "aud", "exp", "iat", "nbf", "nonce", "sub", "jti"),
    ).map(lambda t: f"{b64(t[0])}.{b64(t[1])}.c2ln"),
    joined("a", ".", "..", "=", "-", "_", "eyJhbGciOiJub25lIn0", "e30", "\x00", "é", most=8),
)
JWT_FORMS: tuple[str, ...] = (
    "",
    ".",
    "..",
    "a.b.c",
    "e30.e30.",
    "eyJhbGciOiJub25lIn0.e30.",
    f"{b64({'alg': 'ES384', 'kid': 'k', 'typ': 'JWT'})}.{b64({'iss': 'i', 'exp': HUGE})}.c2ln",
    f"{b64([1])}.{b64('x')}.c2ln",
    f"{b64({'alg': LONE})}.{b64({LONE: 1})}.c2ln",
    base64.urlsafe_b64encode(b"[" * 50_000).decode() + ".e30.c2ln",
    "Bearer a.b.c",
    "\ud800.\ud800.\ud800",
)
url_like = st.one_of(
    wild_text,
    joined(
        *("http", "https", "://", ":", "/", "//", "@", "?", "#", "[", "]", "::1", "localhost"),
        *("a.test", "%", "%zz", "\\", " ", "\t", "\n", "é", "٣", "65536", "-1", "80", "Patient"),
        *("_history", "1", ".", "..", "user:pw@", "\x00", "|", "$", ",", "urn:uuid:", "x" * 300),
    ),
)
URL_FORMS: tuple[str, ...] = (
    "",
    "https://",
    "https://a.test:65536/",
    "https://a.test:-1",
    "https://[::1",
    "https://user:pw@a.test/",
    "http://a.test\\@b.test",
    "https://a.test/%zz",
    "//a.test",
    "https://٣.test",
    "Patient/1/_history/",
    "https://a.test/Patient/1?x=1",
    "Patient/1 ",
    " Patient/1",
    "Patient /1",
    "Patient/1\n",
    "Patient/1\t2",
    "https://a.test /Patient/1",
    "\x00",
    LONE,
    "https://" + "a" * 5000,
)
date_like = st.one_of(
    wild_text,
    joined(
        *("eq", "ne", "gt", "lt", "ge", "le", "sa", "eb", "ap", "2024", "0000", "9999", "-", "02"),
        *("13", "30", "31", "00", "T", ":", "24", "60", "61", ".", "999999", "Z", "+", "14:00"),
        *("99:99", "23:59", "٣", " "),
    ),
)
DATE_FORMS: tuple[str, ...] = (
    "",
    "2024-02-30",
    "0000-00-00",
    "9999-12-31T23:59:60Z",
    "2024-01-01T24:00:00Z",
    "2024-01-01T00:00:00+99:99",
    "gt",
    "eq2024-13",
    "\u0662\u0660\u0662\u0664-\u0660\u0661-\u0660\u0661",  # a date in Arabic-Indic digits
    "2024-01-01T00:00:00." + "9" * 400 + "Z",
    "Wed, 21 Oct 2099 07:28:00 GMT",
    "Wed, 21 Oct 2015 07:28:00",
    "inf",
    "nan",
    "-inf",
    "1e400",
    "9" * 400,
)
header_bytes = st.binary(max_size=60).filter(lambda b: b"\n" not in b and b"\r" not in b)
header_text = st.one_of(
    st.text(alphabet=st.characters(min_codepoint=32, max_codepoint=255), max_size=40),
    date_like.map(lambda t: t.encode("latin-1", "replace").decode("latin-1")),
)


def request_with(
    headers: list[tuple[bytes, bytes]], query: bytes = b"", client: Any = ("127.0.0.1", 1)
) -> Request:
    """A request as the server meets one, with nothing checked: its header lines, its query
    string and its connection's address."""
    scope = {"type": "http", "method": "GET", "scheme": "https", "path": "/", "server": None}
    return Request({**scope, "headers": headers, "query_string": query, "client": client})


# -- FHIR -----------------------------------------------------------------------------------------

FHIR_TYPES = ["Patient", "Bundle", "Parameters", "Communication", "Task", "Observation"]
FHIR_TYPES += ["OperationOutcome", "DocumentReference", "MedicationRequest", "Nope", ""]
FHIR_NAMES = ["resourceType", "id", "entry", "resource", "contained", "parameter", "name"]
FHIR_NAMES += ["valueString", "part", "identifier", "system", "value", "subject", "reference"]
FHIR_NAMES += ["meta", "profile", "text", "div", "status", "extension", "url", "payload"]
FHIR_NAMES += ["contentString", "sent", "issue", "type", "birthDate", "telecom", "link"]
FHIR_NAMES += ["fullUrl", "request", "method", "search", "mode", "content", "attachment"]
FHIR_NAMES += ["data", "contentType", "valueReference", "valueCode", "resourceType"]
fhir_like = (
    st.recursive(
        scalars,
        lambda inner: (
            st.lists(inner, max_size=4)
            | st.dictionaries(
                st.sampled_from(FHIR_NAMES) | wild_text,
                inner | st.sampled_from(FHIR_TYPES),
                max_size=6,
            )
        ),
        max_leaves=30,
    )
    | deep
)
FHIR_FORMS: tuple[Any, ...] = (
    *JSON_FORMS,
    {"resourceType": "Bundle", "entry": [{"resource": None}, None, 5, {"resource": {}}]},
    {"resourceType": "Bundle", "entry": {"resource": {"resourceType": "Patient"}}},
    {"resourceType": "Patient", "contained": [{"resourceType": "Patient", "contained": [5]}]},
    {"resourceType": "Parameters", "parameter": [{"name": LONE, "resource": [1]}, None]},
    {"resourceType": ["Patient"]},
    {"resourceType": "Patient", "id": HUGE, "birthDate": float("nan")},
    {"resourceType": "Bundle", "entry": [{"resource": Nested(DEEPEST, "dict")}]},
    [{"resourceType": "Patient"}, None, "x"],
    {"patient": {"resourceType": "Patient"}, "notes": None},
)
