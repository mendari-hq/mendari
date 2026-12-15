# SPDX-License-Identifier: Apache-2.0
"""Hostile input into the core's parsers of untrusted input (ADR-0031, section 2): an agent's
files, a decision's input and how deep it nests, patterns and templates, the ids of a workflow
run, sealed values, a signed checkpoint, a proposed action, a release token and the key set it
is checked against.

Each target is one parser, the input its boundary can receive, and the errors it documents
(`tests/support/parser_cases.py` `fuzz`): it returns or raises one of those, within a bound of
CPU. The inventory of every module of the package, and which of these files fuzzes it, is
`tests/support/fuzz_inventory.py`; the last test here holds it to `src/`."""

from __future__ import annotations

import ast
import base64
import contextlib
import datetime
import json
import shutil
import tempfile
from pathlib import Path
from typing import Any

import pytest
import yaml
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from hypothesis import strategies as st

from mendari import release_format
from mendari.core import (
    _improvement,
    actions,
    agent,
    agent_store,
    checkpoint,
    layout,
    layout_catalog,
    nesting,
    origin,
    patterns,
    phi,
    replay,
    replay_arithmetic,
    replay_wire,
    request_key,
    session_seal,
    telemetry,
    templates,
    text,
    workflow_runs,
)
from mendari.core.decision import Decision
from mendari.core.spec import Outcome
from mendari.errors import (
    AgentNotFoundError,
    AgentValidationError,
    InputRefused,
    MendariError,
    WorkflowRunConflict,
    WorkflowRunRefused,
)
from tests.conftest import TRIAGE_DIR, message
from tests.support import fuzz_inventory
from tests.support.parser_cases import (
    DEEPEST,
    JSON_BYTES_FORMS,
    JSON_FORMS,
    LONE,
    YAML_BYTES_FORMS,
    Nested,
    anything,
    fuzz,
    header_text,
    joined,
    json_bytes,
    json_values,
    keyed,
    shaped,
    wild_text,
    yaml_bytes,
)

KEY = bytes(range(32))
SIGNER = Ed25519PrivateKey.from_private_bytes(KEY)
PUBLIC = SIGNER.public_key()

# -- an agent's files -----------------------------------------------------------------------------


@fuzz(
    json_bytes | st.tuples(json_bytes, json_bytes).map(lambda parts: b"\n".join(parts)),
    agent_store.StoreError,
    examples=(
        *JSON_BYTES_FORMS,
        b'{"id":"review","input":{}}',
        b'{"input":{}}',
        b'{"input":{},"id":"one","id":"two"}',
        b'{"id":"same","input":{}}\n{"id":"same","input":{}}',
        b'{"input":{},"provenance":{"primary":{"decision":"review"}}}',
    ),
)
def test_improvement_document(raw: bytes) -> None:
    for kind in ("improvement", "upload"):
        try:
            with agent_store._dataset_evidence():
                _improvement.check_document(raw, kind)
                cases = list(_improvement.cases(raw, kind))
        except agent_store.StoreError as error:
            assert error.status == 409 and str(error) == agent_store._DATASET_UNAVAILABLE
            continue
        assert cases and all(isinstance(case["input"], dict) for case in cases)
        if kind == "improvement":
            assert len({case["id"] for case in cases}) == len(cases) <= _improvement.MAX_CASES


@fuzz(json_bytes, AgentValidationError, examples=JSON_BYTES_FORMS)
def test_parse_json(data: bytes) -> None:
    agent.parse_json(data, "agent.json", "the manifest")


@fuzz(yaml_bytes, AgentValidationError, examples=YAML_BYTES_FORMS)
def test_parse_yaml(data: bytes) -> None:
    agent.parse_yaml(data, "agent.yaml", "the manifest")


# A copy of the triage fixture, whose manifest each example rewrites: a whole agent but for it.
FOLDER = Path(tempfile.mkdtemp(prefix="mendari-fuzz-agent-"))
shutil.copytree(TRIAGE_DIR, FOLDER / "agent")
# Under an id no release bundles, so that it loads as a registry's or a store's agent too.
MANIFEST = {**yaml.safe_load((TRIAGE_DIR / "agent.yaml").read_text()), "id": "mendari-test/fuzzed"}


def manifest_bytes(value: Any) -> bytes:
    """A manifest as YAML, or as JSON where YAML will not write it (a lone surrogate)."""
    try:
        return yaml.safe_dump(value, allow_unicode=True).encode()
    except (UnicodeEncodeError, yaml.YAMLError, RecursionError):
        return b"spec_version: '0.4'\nname: \"\\ud800\"\n"


manifests = yaml_bytes | shaped(MANIFEST).map(manifest_bytes) | json_values.map(manifest_bytes)
ORIGINS = ("local", "hub", "store")


@fuzz(
    st.tuples(manifests, st.sampled_from(ORIGINS)),
    AgentValidationError,
    examples=(
        *((manifest_bytes(MANIFEST), where) for where in ORIGINS),  # the seed itself loads
        *((form, "hub") for form in YAML_BYTES_FORMS),
    ),
)
def test_load_agent(case: tuple[bytes, Any]) -> None:
    """A whole agent folder whose manifest is hostile, loaded as its own and as one from a
    registry or a store (checked as it will run, on the bounded engine)."""
    data, where = case
    (FOLDER / "agent" / "agent.yaml").write_bytes(data)
    agent.load_agent(FOLDER / "agent", origin=where)


# -- a decision's input ---------------------------------------------------------------------------


@fuzz(anything, examples=JSON_FORMS)
def test_shape_problem(value: Any) -> None:
    found = origin.shape_problem(value, "the reader")
    assert found is None or isinstance(found, str)


@fuzz(anything, examples=JSON_FORMS)
def test_long_text(value: Any) -> None:
    found = origin.long_text(value)
    assert found is None or isinstance(found, str)


@fuzz(anything, examples=JSON_FORMS)
def test_well_formed(value: Any) -> None:
    text.well_formed(value)


TRIAGE = Decision(agent.load_agent(TRIAGE_DIR))
inputs = (
    keyed("message", "body", "subject", "channel", "patient", "age")
    | shaped(message("I have crushing chest pain"))
    | st.fixed_dictionaries({"message": anything})
    | st.fixed_dictionaries({"message": st.fixed_dictionaries({"body": anything})})
)


@fuzz(
    inputs,
    InputRefused,
    examples=(
        {},
        {"message": None},
        {"message": {"body": LONE}},
        {"message": {"body": "x" * 200_000}},
        {"message": {"body": "hello", "more": Nested(DEEPEST, "list")}},
        {"message": {"body": "hello", "more": Nested(nesting.MAX_DEPTH - 2, "list")}},
        {LONE: {LONE: float("nan")}},
    ),
)
def test_decide(body: dict[str, Any]) -> None:
    """Any JSON object as a decision's input: decided, or refused as a decision (`BLOCK`), or,
    nested past the bound, refused before it is one and nothing of it kept (`InputRefused`).
    The input is the patient's, and nothing checked it before this."""
    result = Decision.decide(TRIAGE, body)
    assert isinstance(result.outcome, Outcome)


# -- how deep JSON from outside nests -------------------------------------------------------------


@fuzz(anything, examples=JSON_FORMS)
def test_too_deep(value: Any) -> None:
    """Any value: whether it nests past the bound, and what is shown of it, which never does."""
    assert isinstance(nesting.too_deep(value), bool)
    assert not nesting.too_deep(nesting.shown(value))


@fuzz(
    st.tuples(json_bytes, st.integers(1, 40)),
    examples=tuple((form, 3) for form in JSON_BYTES_FORMS),
)
def test_text_depth(case: tuple[bytes, int]) -> None:
    """A request body's bytes, whole and as they come in parts of any size: whether the text
    nests past the bound is told, and the same both ways."""
    data, size = case
    reader, told = nesting.TextDepth(), False
    for at in range(0, len(data), size):
        told = reader.fed(data[at : at + size], last=at + size >= len(data))
    assert told is nesting.text_too_deep(data)


@fuzz(anything, examples=JSON_FORMS)
def test_kept_text(value: Any) -> None:
    """A JSON text a store kept, whatever its depth (one from before the bound): read as a
    value no renderer refuses, and cut as a text to one every parser reads."""
    kept = json.dumps(value)
    assert not nesting.too_deep(nesting.loads(kept))
    assert not nesting.text_too_deep(nesting.shallow_text(kept))


# -- patterns and templates -----------------------------------------------------------------------

# A pattern's own pieces, counted repeats of any size among them: `a{1,99999}` once took
# thirteen seconds to check (`tests/fixtures/fuzz/pattern-counted-repeat.json`).
PIECES: tuple[str, ...] = (
    *"()[]{}|*+?.^$\\-,:<>=!#Pabd019",
    "(?",
    "(?P<",
    "{9}",
    "{1,9}",
    "{0,}",
    "{1,99999}",
    "{999}",
    "{65535,}",
    "\\p{",
    "\\x",
)
PIECES += ("\\u", "(?i)", "(?=", "(?<!", "\\1", "[[:alpha:]]", "\\d", "\\b", "(?:", "[^", LONE)
regex_like = st.one_of(wild_text, joined(*PIECES, most=20))
PATTERN_FORMS: tuple[str, ...] = (
    "",
    "(",
    ")",
    "[",
    "(?P<a>x)(?P<a>y)",
    "\\",
    "a**",
    "(?<=a+)b",
    "\\p{Nope}",
)
PATTERN_FORMS += (
    "(a+)+$",
    "\\1",
    "(?i)" * 50,
    "(" * 500,
    "[" + "a-" * 500,
    LONE,
    "\x00",
    "a{9}{9}",
    "a{1,99999}",
    "[[]",
    "(a{1,999}){1,999}",
    "(?:a{1,99999}){1,99999}b",
)


@fuzz(st.tuples(regex_like, st.booleans()), examples=tuple((p, True) for p in PATTERN_FORMS))
def test_pattern_problem(case: tuple[str, bool]) -> None:
    found = patterns.problem(case[0], bounded=case[1])
    assert found is None or isinstance(found, str)


@fuzz(
    st.tuples(regex_like, wild_text),
    examples=tuple((p, "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaab" + LONE) for p in PATTERN_FORMS),
)
def test_pattern_search(case: tuple[str, str]) -> None:
    """A pattern that passed its check, run on any text, on the bounded engine."""
    pattern, subject = case
    if patterns.problem(pattern, bounded=True) is None:
        patterns.search(pattern, subject, bounded=True)


template_like = st.one_of(
    wild_text,
    joined(
        *("{", "}", "{{", "}}", "{priority}", "{priority!r}", "{priority:>9}", "{a.b}", "{a[0]}"),
        *("{0}", "{}", "{topic}", "{" + LONE + "}", "{" * 50, "x", "{topic", "topic}", "{:}"),
    ),
)
TEMPLATE_FORMS: tuple[str, ...] = (
    "",
    "{",
    "}",
    "{}",
    "{0}",
    "{topic!r}",
    "{topic:{topic}}",
    "{topic.__class__}",
)
TEMPLATE_FORMS += ("{topic[0]}", "{" * 5000, "{" + LONE + "}", "{{topic}}", "{ topic }", "{\x00}")


@fuzz(template_like, examples=TEMPLATE_FORMS)
def test_template_problems(template: str) -> None:
    assert isinstance(templates.template_problems(template, ("topic",)), list)
    templates.unknown_placeholders(template, ("topic",))


# -- a workflow run -------------------------------------------------------------------------------

ID = "00000000-0000-4000-8000-00000000000"
ids = st.sampled_from([ID + digit for digit in "0123456"])
id_like = st.one_of(ids, wild_text, ids.map(lambda i: f" {i}\n"), ids.map(str.upper))


@fuzz(
    st.lists(id_like, max_size=20),
    WorkflowRunRefused,
    examples=([""], [ID + "0"] * 17, [ID + "0\n"], [LONE], [ID + "0", " " + ID + "0 "]),
)
def test_named(after: list[str]) -> None:
    found = workflow_runs.named(after)
    assert len(set(found)) == len(found) <= len(after)


rows = st.lists(
    st.builds(
        workflow_runs.RunRow,
        id=ids,
        created_at=st.sampled_from(["2030-01-01", "2030-01-02", "", LONE]),
        outcome=st.sampled_from(list(Outcome)),
        review_status=st.sampled_from(["not_required", "pending", "resolved", "", LONE]),
        digest=st.sampled_from(["one", "another", ""]),
        after=st.lists(ids | wild_text, max_size=4).map(tuple),
        held_from=st.none() | st.sampled_from(list(Outcome)),
    ),
    max_size=8,
    unique_by=lambda row: row.id,  # a decision's id is its table's key: no store holds one twice
)


@fuzz(
    st.tuples(st.lists(ids, min_size=1, max_size=3).map(tuple), rows, st.booleans()),
    AgentNotFoundError,
    WorkflowRunConflict,
    WorkflowRunRefused,
)
def test_run_rows(case: tuple[tuple[str, ...], list[workflow_runs.RunRow], bool]) -> None:
    """A workflow run as a store may hold it once altered: decisions that follow themselves,
    each other, or ones that are not there. Ordering it ends and loses none; linking to it
    answers or refuses."""
    after, held, shadow = case
    ordered = workflow_runs.ordered(held)
    assert sorted(map(id, ordered)) == sorted(map(id, held))
    found = workflow_runs.link(after, ID + "0", held, digest="one", shadow=shadow)
    workflow_runs.caps(found)


# -- sealed values and signed statements ----------------------------------------------------------

SEALED = phi.seal_with(KEY, b"aad", {"a": 1})
sealed_like = st.one_of(
    wild_text,
    joined("v2:", "v1:", ":", phi.key_id(KEY), "A" * 20, "=", "é", "\x00", SEALED[:30], SEALED),
    st.tuples(st.integers(0, len(SEALED) - 1), st.characters()).map(
        lambda t: SEALED[: t[0]] + t[1] + SEALED[t[0] + 1 :]
    ),
    st.binary(max_size=80).map(lambda b: f"v2:{phi.key_id(KEY)}:" + base64.b64encode(b).decode()),
)
SEALED_FORMS: tuple[str, ...] = (
    "",
    "v2:",
    "v2::",
    f"v2:{phi.key_id(KEY)}:",
    SEALED[:-1],
    SEALED + "=",
    "v9:" + SEALED,
)
SEALED_FORMS += (SEALED.replace("v2", "v1"), LONE, "v2:" + "0" * 16 + ":" + "A" * 64)


@fuzz(sealed_like, MendariError, examples=SEALED_FORMS)
def test_open_with(token: str) -> None:
    phi.open_with([KEY], b"aad", token, "a sealed value")


ROW = session_seal.seal({"sub": "u1"}, secret="s" * 32, kind="user", row_key="k1")
stored_like = (
    anything
    | shaped(ROW)
    | st.fixed_dictionaries(
        {"sealed": sealed_like | st.binary(max_size=40).map(base64.b64encode).map(bytes.decode)}
    )
)


@fuzz(stored_like, session_seal.SealError, examples=(*JSON_FORMS, {"sealed": ""}, {"sealed": LONE}))
def test_unseal(stored: Any) -> None:
    """A session's stored row, which a writer to the database can change: opened, or refused."""
    session_seal.unseal(stored, secret="s" * 32, kind="user", row_key="k1")


public_like = wild_text | st.binary(max_size=64).map(lambda b: base64.b64encode(b).decode())


@fuzz(public_like, MendariError, examples=("", "ed25519:", "ed25519:" + "A" * 43, LONE, "=" * 44))
def test_load_public(shown: str) -> None:
    checkpoint.load_public(shown)


STATEMENT = checkpoint.sign("a" * 64, datetime.date(2030, 1, 1), SIGNER)
statement_like = (
    anything | shaped(STATEMENT) | keyed("format", "head", "date", "key_id", "signature")
)


@fuzz(statement_like, examples=JSON_FORMS)
def test_checkpoint_problem(statement: Any) -> None:
    found = checkpoint.problem(statement, PUBLIC)
    assert found is None or isinstance(found, str)


# -- a proposed action ----------------------------------------------------------------------------

proposal_like = st.tuples(
    wild_text | st.sampled_from(["send_reply", "", "a" * 65]) | anything, anything
)


@fuzz(proposal_like, examples=tuple(("send_reply", form) for form in JSON_FORMS))
def test_action_shape(case: tuple[Any, Any]) -> None:
    """An action's name and arguments as an agent's answer or a caller's request brings them."""
    found = actions.shape_problem(*case)
    assert found is None or isinstance(found, str)
    listed = actions.proposals_problem([{"name": case[0], "arguments": case[1]}, case[1]])
    assert listed is None or isinstance(listed, str)
    actions.proposals_problem(case[1])


# -- a caller's trace -----------------------------------------------------------------------------

TRACE, SPAN = "4bf92f3577b34da6a3ce929d0e0e4736", "00f067aa0ba902b7"
traceparent_like = (
    wild_text
    | header_text
    | joined("00", "ff", "01", "-", TRACE, SPAN, "0" * 32, "0" * 16, " ", "\t", ",", "Z", most=9)
)
TRACEPARENT_FORMS: tuple[str, ...] = (
    "",
    f"00-{TRACE}-{SPAN}-01",
    f"00-{TRACE}-{SPAN}-01-more",
    f"01-{TRACE}-{SPAN}-01-more",  # a later version's: read as far as the first's goes
    f"ff-{TRACE}-{SPAN}-01",
    f"00-{'0' * 32}-{'0' * 16}-00",
    f"00-{TRACE}-{SPAN}-01, 00-{TRACE}-{SPAN}-01",
    "-" * 600,
    LONE,
    "\x00",
)


@fuzz(
    st.tuples(wild_text | st.sampled_from(["GET", "POST", "QUERY"]), traceparent_like),
    examples=tuple(("GET", form) for form in TRACEPARENT_FORMS),
)
def test_trace_context(case: tuple[str, str]) -> None:
    """A request's method and its `traceparent` header as a caller sends them: a trace to
    follow, or none; and what goes upstream of it is that header alone: its two ids and its
    flags, in the standard's first form, whatever else the caller's held."""
    method, sent = case
    found = telemetry.extract_trace_context(sent)
    passed: dict[str, str] = {}
    with telemetry.server_request(method, None, traceparent=sent, org=lambda: None):
        telemetry.inject_trace_headers(passed)
    assert (found is None) == (passed == {})
    if found is not None:
        assert set(passed) == {"traceparent"}
        assert passed["traceparent"].split("-") == ["00", *sent.strip(" \t").split("-")[1:4]]


# -- an idempotency key ---------------------------------------------------------------------------


@fuzz(
    st.tuples(header_text | wild_text, json_bytes),
    request_key.KeyRefused,
    examples=(('"a\\"b"', b"{}"), ('"', b""), ("x" * 256, b"\x00"), (LONE, b"[1, 2"), ("", b"")),
)
def test_idempotency_key(case: tuple[str, bytes]) -> None:
    """An `Idempotency-Key` header as a caller sends it, and a keyed request's body: a key of
    1 to 255 printable ASCII characters or `KeyRefused`, and a fingerprint either way."""
    sent, body = case
    key = request_key.parse_key(sent)
    assert 1 <= len(key) <= request_key.MOST_KEY_CHARS
    assert all(" " <= char <= "~" for char in key)
    assert len(request_key.fingerprint(b"", "POST", "/x", {}, [], body)) == 64


# -- a release token and its key set (ADR-0037, section 4) -------------------------------------

RELEASER = Ed25519PrivateKey.from_private_bytes(bytes(range(1, 33)))
NEXT_RELEASER = Ed25519PrivateKey.from_private_bytes(bytes(range(2, 34)))
RELEASE_ISSUER = "https://mendari.test"
RELEASE_TRUSTED = release_format.Trusted(
    RELEASE_ISSUER, {release_format.key_id(RELEASER.public_key()): RELEASER.public_key()}
)
RELEASE_NOW = 1_800_000_000
RELEASE_SALT = bytes(16)
RELEASE_CLAIMS = {
    "fmt": release_format.FORMAT,
    "iss": RELEASE_ISSUER,
    "aud": "key k-1",
    "org": "default",
    "sub": "a-1",
    "dec": "d-1",
    "act": "send_template",
    "eff": "contact",
    "args": release_format.args_hash(RELEASE_SALT, "send_template", {"template": "received"}),
    "salt": base64.urlsafe_b64encode(RELEASE_SALT).rstrip(b"=").decode(),
    "rel": {"seq": 7, "hash": "a" * 64},
    "gov": None,
    "chk": "online",
    "iat": RELEASE_NOW,
    "exp": RELEASE_NOW + 60,
    "jti": f"a-1:{RELEASE_NOW}",
}
RELEASE_TOKEN = release_format.sign(RELEASE_CLAIMS, [RELEASER])
INTRODUCTION = release_format.introduce(
    NEXT_RELEASER.public_key(), [RELEASER], issuer=RELEASE_ISSUER, iat=RELEASE_NOW
)
KEY_SET = release_format.key_set(
    RELEASE_ISSUER,
    [(NEXT_RELEASER.public_key(), INTRODUCTION)],
    previous=[(RELEASER.public_key(), None)],
)
token_like = (
    wild_text
    | anything
    | shaped(json.loads(RELEASE_TOKEN)).map(json.dumps)
    | keyed("payload", "signatures").map(json.dumps)
    | st.just(RELEASE_TOKEN).map(lambda token: token[:-8] + "AAAAAAAA")
)
RELEASE_FORMS: tuple[Any, ...] = (
    RELEASE_TOKEN,
    INTRODUCTION,
    "",
    "{}",
    '{"payload": "", "signatures": []}',
    RELEASE_TOKEN.encode(),
    b"\xff",
    LONE,
    "x" * (release_format.MAX_TOKEN_BYTES + 1),
    *JSON_FORMS,
)


@fuzz(token_like, release_format.ReleaseRefused, examples=RELEASE_FORMS)
def test_release_token(token: Any) -> None:
    """A release token as a runner sends it back to start an action: its claims, checked, or
    `ReleaseRefused` with one word of why."""
    found = release_format.verify(
        token, RELEASE_TRUSTED, audience="key k-1", now=RELEASE_NOW, elapsed_s=1.0
    )
    assert found["iss"] == RELEASE_ISSUER and found["aud"] == "key k-1"
    assert isinstance(release_format.arguments_match(found, "send_template", {}), bool)


@fuzz(token_like, release_format.ReleaseRefused, examples=RELEASE_FORMS)
def test_release_introduction(introduction: Any) -> None:
    """An introduction as a key set publishes it: the key it names, once the key before
    signed it, or `ReleaseRefused`; and the issuer it names, read before it is verified."""
    with contextlib.suppress(release_format.ReleaseRefused):
        assert isinstance(release_format.introduction_issuer(introduction), str)
    named = release_format.introduced(introduction, RELEASE_TRUSTED)
    assert release_format.key_id(named) == release_format.key_id(NEXT_RELEASER.public_key())


jwk_like = (
    anything
    | shaped(release_format.jwk_of(RELEASER.public_key()))
    | keyed("kty", "crv", "alg", "kid", "x", "pub")
)
key_set_like = (
    anything
    | shaped(KEY_SET)
    | st.tuples(
        st.sampled_from(["current", "next", "previous"]),
        st.lists(st.fixed_dictionaries({"jwk": jwk_like, "introduction": token_like}), max_size=3),
    ).map(
        lambda part: {
            **KEY_SET,
            "issuers": {RELEASE_ISSUER: {**KEY_SET["issuers"][RELEASE_ISSUER], part[0]: part[1]}},
        }
    )
)


@fuzz(key_set_like, release_format.ReleaseRefused, examples=(KEY_SET, *JSON_FORMS))
def test_release_key_set(published: Any) -> None:
    """A published key set as a runner fetches it: the issuer's current entry, reached from
    the pinned key through introductions, or `ReleaseRefused` (pin it again by hand)."""
    if not isinstance(published, dict):
        published = {"format": release_format.KEYS_FORMAT, "issuers": published}
    followed = release_format.follow(RELEASE_TRUSTED, published)
    assert followed.issuer == RELEASE_ISSUER and followed.keys


@fuzz(jwk_like, release_format.ReleaseRefused, examples=JSON_FORMS)
def test_release_key(jwk: Any) -> None:
    """A key as a key set lists it: a public key under its own key id, or `ReleaseRefused`."""
    key = release_format.key_of(jwk)
    assert jwk["kid"] == release_format.key_id(key)


# -- the inventory --------------------------------------------------------------------------------

SRC = Path(__file__).resolve().parents[1] / "src" / "mendari"


def test_every_module_of_the_package_is_on_the_inventory() -> None:
    """A module that is not on the reviewed list fails here: a new one is placed there, as a
    parser that a fuzz file calls or under the reason it reads no untrusted input."""
    found = {path.relative_to(SRC).as_posix() for path in SRC.rglob("*.py")}
    listed = fuzz_inventory.every_module()
    assert sorted(found - set(listed)) == [], "not on tests/support/fuzz_inventory.py"
    assert sorted(set(listed) - found) == [], "on the inventory, and not in src/"
    assert len(listed) == len(set(listed)), "a module is on the inventory twice"


def test_each_parser_on_the_inventory_is_called_by_a_target_of_its_file() -> None:
    """A parser on the list is one a target calls: a fuzz file that stops calling it fails
    here, and so does a module said to rest on a parser that no file fuzzes."""
    called: dict[str, set[str]] = {}
    for name in sorted(set(fuzz_inventory.FUZZED.values())):
        tree = ast.parse(Path(__file__).with_name(name).read_text())
        modules = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("mendari"):
                for item in node.names:
                    modules[item.asname or item.name] = f"{node.module}.{item.name}"
        called[name] = set()
        for test in tree.body:
            marked = isinstance(test, ast.FunctionDef) and any(
                isinstance(d, ast.Call) and ast.unparse(d.func) == "fuzz"
                for d in test.decorator_list
            )
            if marked:
                for node in ast.walk(test):
                    if isinstance(node, ast.Name) and node.id in modules:
                        called[name].add(modules[node.id])
    for module, name in fuzz_inventory.FUZZED.items():
        dotted = "mendari." + module.removesuffix(".py").replace("/", ".")
        assert any(found == dotted or found.startswith(dotted + ".") for found in called[name]), (
            f"{name} has no fuzz target that calls {dotted}"
        )
    for module, entry in {**fuzz_inventory.THROUGH, **fuzz_inventory.AFTER}.items():
        assert entry in fuzz_inventory.FUZZED, f"{module} rests on {entry}, which no file fuzzes"


@fuzz(
    wild_text | st.text("0123456789abcdef", min_size=16, max_size=16),
    ValueError,
    examples=["0" * 16, "8000000000000000", "7ff0000000000000", LONE],
)
def test_binary64_replay_operands(value: str) -> None:
    number = replay_arithmetic.real(value)
    assert replay_arithmetic.bits(number) == value


@fuzz(wild_text, examples=["0", "01", "-1", "0\n", "rehearsal"])
def test_layout_revisions_must_be_exactly_known(value: str) -> None:
    mark = "mendari-engine/5"
    manifest = layout.manifests()["sqlite", mark, 0]
    if value == "0":
        assert layout.recognize("sqlite", mark, value, manifest.objects) is manifest
    else:
        with pytest.raises(layout.LayoutError):
            layout.recognize("sqlite", mark, value, manifest.objects)


@fuzz(wild_text, UnicodeError, examples=["", "CREATE TABLE t (a TEXT)", "'x  y'", LONE])
def test_layout_census_keeps_each_definition_as_an_opaque_digest(value: str) -> None:
    row = {"kind": "table", "owner": "fixture", "name": "fixture", "definition": value}
    found = layout_catalog.census("sqlite", [row])
    assert list(found) == ["table fixture"] and len(found["table fixture"]) == 64


@fuzz(json_bytes, examples=JSON_BYTES_FORMS)
def test_detached_replay_documents(value: bytes) -> None:
    report = replay.verify(value, candidate=True)
    assert report.exit_code == 2
    assert report.status in ("invalid", "unsupported", "legacy", "unavailable")
    assert not report.authenticated


@fuzz(json_bytes, ValueError, examples=JSON_BYTES_FORMS)
def test_replay_wire(value: bytes) -> None:
    member = replay_wire.read(value)
    assert member.format == replay_wire.FORMAT
