# SPDX-License-Identifier: Apache-2.0
"""What a request sent again is known by (ADR-0037, section 2): the key its `Idempotency-Key`
header carries, what is stored of that key, and the request's fingerprint.

Pure: no database, no clock and no settings, so each rule is measured by mutation with the gate
code (`scripts/check_mutants.py`). A key read wrongly, two requests that hash alike, or one
request that hashes two ways would do an effect twice, or answer one request with another's.
`core/idempotency.py` keeps the rows, and names all of this for its callers."""

from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import Mapping, Sequence
from typing import Any

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from mendari.errors import MendariError

# The label of the key derived for keys and fingerprints (HKDF's info).
INFO = b"mendari-idempotency/1"
# A key, as the header carries it: 1 to 255 printable ASCII characters.
MOST_KEY_CHARS = 255
_REFUSED_KEY = (
    "an Idempotency-Key is a quoted string (or a bare token) of 1 to 255 printable ASCII characters"
)


class KeyRefused(MendariError):
    """An `Idempotency-Key` header that is not one (ADR-0037, section 2, point 1): a `400` that
    repeats nothing it was sent."""


def parse_key(value: str) -> str:
    """The key an `Idempotency-Key` header carries: a Structured Field string (quoted, `\\"`
    and `\\\\` escaped) or, for older clients, a bare token; 1 to 255 printable ASCII
    characters. Anything else is `KeyRefused`, whose message repeats none of it."""
    text = value.strip(" \t")
    if text.startswith('"') and text.endswith('"'):
        inner, found, escaped = text[1:-1], [], False
        for char in inner:
            if escaped:
                if char not in '"\\':
                    raise KeyRefused(_REFUSED_KEY)
                found.append(char)
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                raise KeyRefused(_REFUSED_KEY)
            else:
                found.append(char)
        if escaped:
            raise KeyRefused(_REFUSED_KEY)
        text = "".join(found)
    elif '"' in text:
        raise KeyRefused(_REFUSED_KEY)
    if not 1 <= len(text) <= MOST_KEY_CHARS or not all(" " <= c <= "~" for c in text):
        raise KeyRefused(_REFUSED_KEY)
    return text


def derived_key(hash_key: bytes) -> bytes:
    """The key under which keys and fingerprints are hashed: HKDF-SHA-256 of the input hash
    key, info `mendari-idempotency/1`. Empty without a hash key (PHI mode `off`)."""
    if not hash_key:
        return b""
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=INFO).derive(hash_key)


def _framed(*fields: str | bytes) -> bytes:
    """Each field length-prefixed (8 bytes, big-endian), so no two lists frame alike."""
    out = bytearray()
    for part in fields:
        raw = part.encode() if isinstance(part, str) else part
        out += len(raw).to_bytes(8) + raw
    return bytes(out)


def _keyed(secret: bytes, label: str, *fields: str | bytes) -> str:
    message = _framed(label, *fields)
    if secret:
        return hmac.new(secret, message, hashlib.sha256).hexdigest()
    return hashlib.sha256(INFO + message).hexdigest()


def key_hash(secret: bytes, org: str, principal: str, key: str) -> str:
    """What is stored of a key (never the key): keyed by the derived key (`derived_key`), over
    the caller's organization, principal and key."""
    return _keyed(secret, "key", org, principal, key)


def canonical_body(body: bytes) -> bytes:
    """A body as its fingerprint reads it: canonical JSON (sorted keys, no spaces) where it is
    JSON, its bytes otherwise."""
    try:
        parsed = json.loads(body) if body else None
    except ValueError:
        return body
    return json.dumps(parsed, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def fingerprint(
    secret: bytes,
    method: str,
    route: str,
    path_params: Mapping[str, Any],
    query: Sequence[tuple[str, str]],
    body: bytes,
    *,
    binary: bool = False,
    ordered_values: bool = False,
) -> str:
    """A request's fingerprint (ADR-0037, section 2, point 3): its method, its route's
    template, its path parameters, its query and its body (`canonical_body`), keyed as a key
    is. Archive bytes never go through a JSON parser. Routes that bind repeated
    values in order sort only by name, leaving existing fingerprints unchanged."""
    params = json.dumps({k: str(v) for k, v in path_params.items()}, sort_keys=True)
    listed = json.dumps(
        sorted(query, key=lambda pair: pair[0]) if ordered_values else sorted(query)
    )
    return _keyed(
        secret,
        "fingerprint",
        method.upper(),
        route,
        params,
        listed,
        body if binary else canonical_body(body),
    )
