# SPDX-License-Identifier: Apache-2.0
"""Hostile input into every parser of the log's format (`docs/spec/log.md`, ADR-0031 section 2):
canonical JSON, a leaf's time, entries, notes, verifier keys, introductions, key sets, receipts
whole and pending, an answer, recalled lists, tiles and bundles, and what a client and a pull are
served. Each returns or raises `LogRefused` with a code of the specification, and never repeats
what it was sent (`tests/support/parser_cases.py` `fuzz`)."""

from __future__ import annotations

import base64
import hashlib
import json
from typing import Any

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from hypothesis import strategies as st

from mendari import log_format
from mendari.core.log import archive_store, identity, s3
from mendari.hub import pull_log
from mendari.log_format import LogRefused
from tests.support.parser_cases import (
    JSON_BYTES_FORMS,
    JSON_FORMS,
    LONE,
    encoded,
    fuzz,
    joined,
    json_bytes,
    json_values,
    keyed,
    shaped,
    wild_text,
)

ORIGIN = "log.example/mendari/log"
CLOCK = 1_800_000_000_000
SIGNER = Ed25519PrivateKey.from_private_bytes(bytes(range(32)))
NEXT = Ed25519PrivateKey.from_private_bytes(bytes(range(1, 33)))
KEY = log_format.public_of(ORIGIN, SIGNER)
NEXT_KEY = log_format.public_of(ORIGIN, NEXT)
ENTRY = log_format.trust_entry(ORIGIN, "engine", 1, [log_format.key_text(KEY)])
REGISTRY = log_format.trust_entry(ORIGIN, "registry", 1, [log_format.key_text(KEY)])
TIME = "2026-12-09T08:00:00.000+00:00"
PAYLOAD = '{"agent":"acme/triage","archive_sha256":"x","org":"default","version":"1.0.0"}'
BRIDGE = log_format.encoded(log_format.Bridge(ORIGIN, 0, "", "0" * 64))


def event(log: str, subject: str, kind: str, org: str) -> bytes:
    hashed = log_format.event_hash("0" * 64, subject, kind, PAYLOAD, TIME)
    return log_format.encoded(
        log_format.EventLeaf(log, 1, TIME, org, subject, kind, 0, "0" * 64, hashed, bytes(16))
    )


LEAF = event("engine", "d-1", "decision.created", "default")
PUBLISHED = event("registry", "acme/triage@1.0.0", "agent.published", "acme")
NO_RECALLS = log_format.recalls_hash(())


def head(leaf: bytes, recalls: bytes | None = None) -> str:
    levels = log_format.tree_levels([log_format.leaf_hash(BRIDGE), log_format.leaf_hash(leaf)])
    made = log_format.Head(ORIGIN, 2, log_format.root_at(levels, 2), CLOCK, recalls)
    return log_format.signed(log_format.head_text(made), ORIGIN, [SIGNER])


HEAD = head(LEAF)
INTRODUCTION = log_format.signed(
    log_format.introduction_text(ENTRY, 3, NEXT_KEY, CLOCK), ORIGIN, [SIGNER, NEXT]
)
KEYS = {
    "format": "mendari.log-keys/1",
    "origin": ORIGIN,
    "kind": "engine",
    "root": {"from": 1, "keys": [log_format.key_text(KEY)]},
    "introductions": [INTRODUCTION],
}


def receipt(leaf: bytes, note: str) -> dict[str, Any]:
    return {
        "format": "mendari.log-receipt/1",
        "origin": ORIGIN,
        "index": 1,
        "leaf": base64.b64encode(leaf).decode(),
        "proof": [base64.b64encode(log_format.leaf_hash(BRIDGE)).decode()],
        "head": note,
        "event": {"payload": PAYLOAD},
        "answer": {"salt": "A" * 43},
    }


RECEIPT = receipt(LEAF, HEAD)
PENDING = {
    "format": "mendari.log-receipt/1",
    "status": "pending",
    "origin": ORIGIN,
    "subject": "d-1",
    "event_hash": "0" * 64,
    "answer": {"salt": "A" * 43},
    "url": "/api/log/receipts/d-1",
}
RECALLS = {
    "format": "mendari.registry-recalls/1",
    "origin": ORIGIN,
    "size": 2,
    "recalls": [{"version": "acme/triage@0.9.0", "index": 1, "event_hash": "0" * 64}],
}
CODES = {
    value for name, value in vars(log_format).items() if name.isupper() and value == name.lower()
}


def one_of_ours(refused: LogRefused) -> None:
    assert refused.code in CODES
    assert refused.at is None or isinstance(refused.at, int)
    assert str(refused) in (refused.code, f"{refused.code} at {refused.at}")


def documents(valid: dict[str, Any]) -> st.SearchStrategy[bytes]:
    return json_bytes | shaped(valid).map(encoded) | keyed(*valid).map(encoded)


def cut(whole: bytes) -> st.SearchStrategy[bytes]:
    """Near-valid bytes of `whole`: cut, grown, or with one byte of it another."""
    places = st.integers(0, len(whole) - 1)
    return (
        places.map(lambda at: whole[:at])
        | st.binary(max_size=9).map(lambda more: whole + more)
        | st.tuples(places, st.integers(0, 255)).map(
            lambda t: whole[: t[0]] + bytes([t[1]]) + whole[t[0] + 1 :]
        )
    )


def near(whole: str) -> st.SearchStrategy[str]:
    return cut(whole.encode()).map(lambda data: data.decode("utf-8", "replace"))


NOTE_PIECES = (
    ORIGIN, "\n", "\n\n", "— ", "-", "+", " ", "time ", "from ", "after ", "kind registry",
    "recalls ", "0", "1", "18446744073709551616", "mendari.log-key/1", "mendari.log-root/1",
    "AAAA", "=", "\r", "\x00", "A" * 43 + "=", log_format.key_text(KEY), LONE,
)  # fmt: skip
notes = wild_text | near(HEAD) | near(INTRODUCTION) | joined(*NOTE_PIECES)
NOTE_FORMS = (
    HEAD, INTRODUCTION, "", "\n\n", "\n\n\n", LONE, "x" * 17_000, HEAD + "— a b\n", HEAD[:-1],
    HEAD + "\n" + HEAD, HEAD.replace("\n2\n", "\n" + "9" * 5000 + "\n"),
)  # fmt: skip

PUBLIC_PAIR = identity.expected(KEY, NEXT_KEY.public)
PUBLIC_ACCEPTANCE = base64.b64encode(NEXT_KEY.public).decode()
ROOT_NOTE = log_format.signed(log_format.root_text(ORIGIN, KEY, CLOCK), ORIGIN, [NEXT])
BOUND = {
    "log.origin": ORIGIN,
    "log.root": log_format.key_text(KEY),
    identity.ACCEPTANCE: PUBLIC_ACCEPTANCE,
    identity.EXPECTED: PUBLIC_PAIR,
    identity.INTRODUCTION: ROOT_NOTE,
}


@fuzz(
    wild_text | near(PUBLIC_PAIR) | json_bytes.map(lambda data: data.decode("utf-8", "replace")),
    LogRefused,
    examples=(PUBLIC_PAIR, PUBLIC_PAIR + " ", "[" * 2000, LONE, "x" * 17_000, "[null,null]"),
)
def test_first_key_commitment(value: str) -> None:
    first, acceptance = identity.registered(value)
    assert len(acceptance) == 32
    assert identity.expected(first, acceptance) == value


@fuzz(
    st.dictionaries(st.sampled_from(tuple(BOUND)), wild_text)
    | st.tuples(
        st.sampled_from(tuple(BOUND)), notes | near(PUBLIC_ACCEPTANCE) | near(ROOT_NOTE)
    ).map(lambda item: {**BOUND, item[0]: item[1]}),
    LogRefused,
    examples=(
        BOUND,
        {},
        {identity.ACCEPTANCE: PUBLIC_ACCEPTANCE},
        {**BOUND, identity.ACCEPTANCE: "=" * 44},
        {**BOUND, identity.INTRODUCTION: HEAD},
    ),
)
def test_registry_identity_records(meta: dict[str, str]) -> None:
    try:
        pair = identity.bound(meta)
    except LogRefused as exc:
        one_of_ours(exc)
        raise
    if pair is None:
        assert not {"log.root", identity.INTRODUCTION, identity.EXPECTED}.intersection(meta)
        return
    first, signer = pair
    assert identity.expected(first, signer) == meta[identity.EXPECTED]
    assert identity.acceptance_key(meta) in (None, signer)
    if "log.root" in meta:
        assert meta["log.root"] == log_format.key_text(first)
        assert log_format.root_entry(meta[identity.INTRODUCTION], signer).keys == (first,)


@fuzz(
    documents({"origin": ORIGIN, "note": HEAD}),
    LogRefused,
    examples=(*JSON_BYTES_FORMS, encoded({"origin": ORIGIN, "note": HEAD})),
)
def test_the_registry_head_envelope(data: bytes) -> None:
    note = pull_log._note(data, origin=ORIGIN)
    assert isinstance(note, str)
    assert log_format.parsed(data) == {"origin": ORIGIN, "note": note}


@fuzz(
    documents({"proof": [base64.b64encode(bytes(32)).decode()]}),
    LogRefused,
    examples=(*JSON_BYTES_FORMS, encoded({"proof": []})),
)
def test_the_registry_proof_envelope(data: bytes) -> None:
    proof = pull_log._proof(data, 123)
    assert len(proof) <= log_format.MAX_CONSISTENCY_HASHES
    assert all(len(item) == log_format.HASH_BYTES for item in proof)


@fuzz(
    st.binary(max_size=4096) | wild_text.map(lambda s: s.encode("utf-8", "surrogatepass")),
    s3.ArchiveError,
    examples=(b"<ListBucketResult/>", b"\x00", b"<not-a-list/>", b"<list"),
)
def test_archive_xml(data: bytes) -> None:
    # Use the same exception boundary as the S3 operations.
    tree = s3._boundary(s3._xml)(data, "ListBucketResult")
    assert tree.tag == "ListBucketResult"


@fuzz(st.binary(max_size=4096), archive_store.ArchiveRefused, examples=JSON_BYTES_FORMS)
def test_archive_private_records(data: bytes) -> None:
    from tests.test_hosted_archive import Bucket

    records = archive_store.Records(Bucket(), ORIGIN, bytes(32), lambda: None)
    original = {"value": base64.b64encode(data).decode()}
    sealed = records.seal("private/a", original)
    assert records.open("private/a", sealed) == original
    records.open("private/b", sealed)
    raise AssertionError("a record for one path passed at another")


@fuzz(json_bytes, LogRefused, examples=JSON_BYTES_FORMS)
def test_canonical(data: bytes) -> None:
    text = log_format.canonical(data)
    assert text.isascii() and log_format.canonical(text.encode()) == text


@fuzz(json_values.map(encoded), LogRefused, examples=[encoded({"org": "a"}), b"[]", b"1"])
def test_stream_key(data: bytes) -> None:
    payload = log_format.parsed(data)
    assert isinstance(log_format.stream_key("registry", payload, "namespace:a"), str)
    assert isinstance(log_format.stream_key("engine", payload, "d-1"), str)


@fuzz(
    wild_text | near(TIME) | joined("2026", "-", "02", "29", "T", ":", "60", ".", "000", "+00:00"),
    LogRefused,
    examples=(TIME, "", LONE, "0000-01-01T00:00:00.000+00:00", TIME + "\n", "٢" + TIME[1:]),
)
def test_time(text: str) -> None:
    assert isinstance(log_format.ms(text), int)


KEY_LEAF = log_format.encoded(log_format.KeyLeaf(INTRODUCTION))


@fuzz(
    st.binary(max_size=300) | cut(LEAF) | cut(BRIDGE) | cut(KEY_LEAF) | cut(PUBLISHED),
    LogRefused,
    examples=(LEAF, BRIDGE, KEY_LEAF, PUBLISHED, b"", b"\xff" * 4, b"\0" * 2000, b"\0" * 17_000),
)
def test_entry(entry: bytes) -> None:
    """An entry decoded writes back as it was: one entry a leaf."""
    for kind in ("engine", "registry"):
        try:
            leaf = log_format.decoded(entry, kind)
        except LogRefused as refused:
            assert refused.code == "leaf"
        else:
            assert log_format.encoded(leaf) == entry


@fuzz(notes, LogRefused, examples=NOTE_FORMS)
def test_head(note: str) -> None:
    for entry in (ENTRY, REGISTRY):
        try:
            found = log_format.verify_head(note, entry)
        except LogRefused as refused:
            one_of_ours(refused)
        else:
            assert log_format.head_text(found) == log_format.read_note(note).text


@fuzz(notes, LogRefused, examples=NOTE_FORMS)
def test_introduction(note: str) -> None:
    found = log_format.read_introduction(note)
    assert log_format.introduced(ENTRY, found).start == found.start


@fuzz(notes, LogRefused, examples=NOTE_FORMS)
def test_root_introduction(note: str) -> None:
    assert log_format.root_entry(note, KEY.public).start == 1


@fuzz(
    wild_text | near(log_format.key_text(KEY)) | joined(ORIGIN, "+", "00000000", "AQ==", ":"),
    LogRefused,
    examples=(log_format.key_text(KEY), "", "++", "a+b+c", LONE, "é+00000000+AQ=="),
)
def test_verifier_key(text: str) -> None:
    assert log_format.key_text(log_format.read_key(text)) == text


@fuzz(
    documents(KEYS) | notes.map(lambda note: encoded({**KEYS, "introductions": [note]})),
    LogRefused,
    examples=(encoded(KEYS), *map(encoded, JSON_FORMS[:11]), b"x" * 270_000),
)
def test_log_keys(data: bytes) -> None:
    assert log_format.checked_keys(data, ENTRY).root == ENTRY


ANSWER = {"id": "d-1", "actions": [{"release": "x"}], "outputs": {}, "confidence": 1.0}
answers = documents(ANSWER) | shaped({"decision": ANSWER, "task": {}}).map(encoded)


@fuzz(answers, LogRefused, examples=JSON_BYTES_FORMS)
def test_answer(body: bytes) -> None:
    for route in log_format.ROUTES:
        try:
            view = log_format.answer_view(route, body)
        except LogRefused as refused:
            assert refused.code == "malformed"
        else:
            assert len(log_format.answer_commitment(bytes(32), view)) == 64


@fuzz(wild_text | st.text("AB-_=+/ ", max_size=50), LogRefused, examples=("A" * 43, "", LONE))
def test_salt(text: str) -> None:
    assert len(log_format.read_salt(text)) == 32


@fuzz(
    st.tuples(documents(RECEIPT), documents(PENDING) | st.none(), answers | st.none()),
    LogRefused,
    examples=(
        (encoded(RECEIPT), None, None),
        (encoded(RECEIPT), encoded(PENDING), None),
        (encoded(RECEIPT), None, encoded(ANSWER)),
        (encoded(PENDING), None, None),
        (b"x" * 33_000, None, None),
        *((form, form, form) for form in JSON_BYTES_FORMS),
    ),
)
def test_receipt(case: tuple[bytes, bytes | None, bytes | None]) -> None:
    sent, pending, body = case
    answer = None if body is None else log_format.Answer(log_format.ROUTES[0], body)
    proved = log_format.verify_receipt(sent, ENTRY, pending=pending, answer=answer)
    assert proved.index == 1


@fuzz(documents(RECALLS), LogRefused, examples=(encoded(RECALLS), *JSON_BYTES_FORMS))
def test_recalls(data: bytes) -> None:
    listed = log_format.read_recalls(data)
    assert len(log_format.recalls_hash(listed.recalls)) == 32


ENTRIES = log_format.entries_bundle([BRIDGE, LEAF])
ORG_ENTRIES = log_format.org_bundle([(1, LEAF), (7, LEAF)])


@fuzz(
    st.binary(max_size=200) | cut(ENTRIES) | cut(ORG_ENTRIES),
    LogRefused,
    examples=(ENTRIES, ORG_ENTRIES, b"", b"\xff\xff"),
)
def test_bundles(data: bytes) -> None:
    try:
        records = log_format.read_org_bundle(data, 2)
    except LogRefused as refused:
        assert refused.code == "tiles"
    else:
        assert log_format.org_bundle(records) == data
    log_format.read_entries(data, 0, [log_format.leaf_hash(BRIDGE), log_format.leaf_hash(LEAF)])


LOG = {
    "log-keys.json": encoded({**KEYS, "introductions": []}),
    "heads.jsonl": encoded({"note": HEAD}) + b"\n",
    "checkpoint": HEAD.encode(),
    "tile/0/000.p/2": log_format.leaf_hash(BRIDGE) + log_format.leaf_hash(LEAF),
    "tile/entries/000.p/2": ENTRIES,
}


@fuzz(
    st.tuples(st.sampled_from(sorted(LOG)), json_bytes | st.binary(max_size=200)).map(
        lambda t: {**LOG, t[0]: t[1]}
    )
    | st.sampled_from(sorted(LOG)).flatmap(
        lambda path: cut(LOG[path]).map(lambda data: {**LOG, path: data})
    ),
    LogRefused,
    examples=(LOG, {}, *({k: v for k, v in LOG.items() if k != path} for path in LOG)),
)
def test_directory(files: dict[str, bytes]) -> None:
    report = log_format.verify_log(files, ENTRY)
    assert (report.leaves, report.heads, report.streams) == (2, 1, 1)


hashes = st.lists(st.binary(min_size=32, max_size=32), max_size=70)


@fuzz(st.tuples(notes, documents(KEYS) | st.none(), hashes), examples=[(HEAD, encoded(KEYS), [])])
def test_client(case: tuple[str, bytes | None, list[bytes]]) -> None:
    """What an engine or an export serves a client gives an outcome, never an error: the state
    after it, and a code where something was wrong."""
    note, log_keys, proof = case
    client = log_format.Client(ENTRY)
    for _ in range(2):
        outcome = log_format.client_head(client, note, CLOCK, proof=proof, log_keys=log_keys)
        assert outcome.code is None or outcome.code in CODES
        client = outcome.client
    outcome = log_format.client_export(client, note, log_keys or b"", CLOCK, proof=proof)
    assert outcome.code is None or outcome.code in CODES


@fuzz(
    st.tuples(documents(RECEIPT), documents(KEYS) | st.none(), hashes),
    examples=[(encoded(RECEIPT), None, []), (encoded(RECEIPT), encoded(KEYS), []), (b"x", b"", [])],
)
def test_client_receipt(case: tuple[bytes, bytes | None, list[bytes]]) -> None:
    sent, log_keys, proof = case
    client = log_format.Client(ENTRY)
    for _ in range(2):
        outcome, proved = log_format.client_receipt(
            client, sent, CLOCK, proof=proof, log_keys=log_keys
        )
        assert outcome.code is None or outcome.code in CODES
        assert (proved is None) == (outcome.code is not None)
        client = outcome.client


ARCHIVE = b"an archive"
REGISTRY_HEAD = head(PUBLISHED, NO_RECALLS)
NONE_RECALLED = encoded({**RECALLS, "recalls": []})
PULL = (REGISTRY_HEAD, NONE_RECALLED, encoded(receipt(PUBLISHED, REGISTRY_HEAD)))


@fuzz(
    st.tuples(notes | st.just(PULL[0]), documents(RECALLS) | st.just(PULL[1]), documents(RECEIPT)),
    examples=[PULL, (PULL[0], PULL[1], b""), (PULL[0], b"[]", b"")],
)
def test_pull(case: tuple[str, bytes, bytes]) -> None:
    note, recalls, served = case
    digest = hashlib.sha256(ARCHIVE).hexdigest()
    pull = log_format.Pull("acme/triage@1.0.0", note, (), recalls, served, ARCHIVE, digest)
    outcome = log_format.verify_pull(log_format.Client(REGISTRY), pull, CLOCK)
    assert outcome.code is None or outcome.code in CODES


@fuzz(
    st.lists(st.tuples(st.integers(0, 3), st.binary(max_size=20) | cut(LEAF), wild_text, hashes)),
    LogRefused,
    examples=[[(1, LEAF, PAYLOAD, [log_format.leaf_hash(BRIDGE)])], [(1, LEAF, LONE, [])]],
)
def test_stream(served: list[tuple[int, bytes, str, list[bytes]]]) -> None:
    leaves = [log_format.StreamLeaf(i, entry, text, tuple(p)) for i, entry, text, p in served]
    assert log_format.verify_stream(HEAD, ENTRY, "default", leaves) == len(leaves)


def test_the_valid_forms_the_fuzzers_start_from_are_valid() -> None:
    """Else every target would be refused at its first check, and fuzz nothing behind it."""
    assert log_format.verify_head(HEAD, ENTRY).size == 2
    assert len(log_format.checked_keys(json.dumps(KEYS).encode(), ENTRY).introductions) == 1
    assert log_format.verify_receipt(encoded(RECEIPT), ENTRY).leaf.subject == "d-1"
    assert log_format.verify_log(LOG, ENTRY).leaves == 2
    assert log_format.client_head(log_format.Client(ENTRY), HEAD, CLOCK).code is None
    pull = log_format.Pull("acme/triage@1.0.0", PULL[0], (), PULL[1], PULL[2], ARCHIVE, "")
    assert log_format.verify_pull(log_format.Client(REGISTRY), pull, CLOCK).code == "artifact"
