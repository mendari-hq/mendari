# SPDX-License-Identifier: Apache-2.0
"""What a request sent again is known by (`core/request_key.py`, ADR-0037, section 2), each rule
at its edge and measured by mutation with the gate code: the key a header carries, its hash, and
a request's fingerprint. Each hash is compared with one made here from the rule as written, so
that a key reserved by one release is the same key to the next."""

from __future__ import annotations

import hashlib
import hmac
from typing import Any

import pytest

from mendari.core import idempotency, request_key
from mendari.core.request_key import (
    KeyRefused,
    canonical_body,
    derived_key,
    fingerprint,
    key_hash,
    parse_key,
)

SECRET = b"s" * 32


def hashed(secret: bytes, *fields: bytes) -> str:
    """Each field after its length in eight bytes, under the secret, or under the label alone."""
    message = b"".join(len(field).to_bytes(8, "big") + field for field in fields)
    if secret:
        return hmac.new(secret, message, hashlib.sha256).hexdigest()
    return hashlib.sha256(b"mendari-idempotency/1" + message).hexdigest()


@pytest.mark.parametrize(
    ("header", "key"),
    [
        ("k", "k"),
        ("abc-123", "abc-123"),
        ("a b", "a b"),
        (" \t~k~\t ", "~k~"),
        ('"k"', "k"),
        (' "abc 123"\t', "abc 123"),
        ('" k "', " k "),  # what is quoted is the key, its spaces too
        (r'"a\"b\\c"', r'a"b\c'),
        (r'"\"\""', '""'),
        (r"a\b", r"a\b"),  # an escape is the quoted form's alone
        ("x" * 255, "x" * 255),
        ('"' + "x" * 255 + '"', "x" * 255),
        ("XkX", "XkX"),
    ],
)
def test_a_key_is_a_bare_token_or_a_quoted_string(header: str, key: str) -> None:
    assert parse_key(header) == key


@pytest.mark.parametrize(
    "header",
    [
        "", " ", '"', '""', "x" * 256, '"' + "x" * 256 + '"',
        "caf\N{LATIN SMALL LETTER E WITH ACUTE}",
        "a\tb", "a\x1fb", "a\x7fb", '"a\x7fb"', "a\nb", "\nk", '"open', 'open"', 'a"b', '"a"b"',
        r'"a\qb"', r'"a\Xb"', '"a\\"', r'"a\\\"',
    ],
)  # fmt: skip
def test_anything_else_is_refused_in_words_that_repeat_none_of_it(header: str) -> None:
    with pytest.raises(KeyRefused) as refused:
        parse_key(header)
    assert str(refused.value) == (
        "an Idempotency-Key is a quoted string (or a bare token) of 1 to 255 printable ASCII "
        "characters"
    )


def test_the_key_hashes_are_made_under_is_derived_from_the_deployment_s() -> None:
    """HKDF-SHA-256 (RFC 5869) with no salt, its label `mendari-idempotency/1`: one block."""
    extracted = hmac.new(bytes(32), b"input hash key", hashlib.sha256).digest()
    derived = hmac.new(extracted, b"mendari-idempotency/1\x01", hashlib.sha256).digest()
    assert derived_key(b"input hash key") == derived
    assert derived_key(b"") == b""


@pytest.mark.parametrize("secret", [SECRET, b""])
def test_a_key_is_stored_as_the_hash_of_its_organization_its_principal_and_itself(
    secret: bytes,
) -> None:
    assert key_hash(secret, "org", "person", "k") == hashed(secret, b"key", b"org", b"person", b"k")
    moved = {key_hash(secret, *f) for f in [("ab", "c", "d"), ("a", "bc", "d"), ("a", "b", "cd")]}
    assert len(moved) == 3  # each field framed, so none runs into the next


@pytest.mark.parametrize(
    ("body", "read"),
    [
        (b"", b"null"),
        (b" null ", b"null"),
        (b'{"b": [1, 2], "a": {"d": 1, "c": true}}', b'{"a":{"c":true,"d":1},"b":[1,2]}'),
        (b'"\\u00e9"', "\N{LATIN SMALL LETTER E WITH ACUTE}".join('""').encode()),
        (b"{not json", b"{not json"),
        (b"\xff\x00", b"\xff\x00"),
    ],
)
def test_a_body_is_read_as_canonical_json_or_as_its_bytes(body: bytes, read: bytes) -> None:
    assert canonical_body(body) == read


def of(**changed: Any) -> str:
    """A request's fingerprint, with what `changed` says."""
    request: dict[str, Any] = {
        "secret": SECRET,
        "method": "post",
        "route": "/a/{y}/{x}",
        "path_params": {"y": 2, "x": "1"},
        "query": [("q", "2"), ("q", "1"), ("a", "3")],
        "body": b'{"b": 1, "a": 2}',
        **changed,
    }
    return fingerprint(**request)


PARAMS = b'{"x": "1", "y": "2"}'
SORTED = b'[["a", "3"], ["q", "1"], ["q", "2"]]'
KEPT = b'[["a", "3"], ["q", "2"], ["q", "1"]]'  # sorted by name alone


@pytest.mark.parametrize(
    ("changed", "query", "body"),
    [
        ({}, SORTED, b'{"a":2,"b":1}'),
        ({"secret": b""}, SORTED, b'{"a":2,"b":1}'),
        ({"ordered_values": True}, KEPT, b'{"a":2,"b":1}'),
        ({"binary": True}, SORTED, b'{"b": 1, "a": 2}'),  # an archive's bytes are never parsed
    ],
)
def test_a_request_s_fingerprint_is_the_hash_of_all_it_asks(
    changed: dict[str, Any], query: bytes, body: bytes
) -> None:
    fields = (b"fingerprint", b"POST", b"/a/{y}/{x}", PARAMS, query, body)
    assert of(**changed) == hashed(changed.get("secret", SECRET), *fields)


def test_the_rows_module_names_these_very_functions() -> None:
    """`core/idempotency.py` names them for its callers: one rule, whichever module names it."""
    for name in ("INFO", "MOST_KEY_CHARS", "KeyRefused", "_keyed", "canonical_body",
                 "derived_key", "fingerprint", "key_hash", "parse_key"):  # fmt: skip
        assert getattr(idempotency, name) is getattr(request_key, name), name
