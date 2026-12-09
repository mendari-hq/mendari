# SPDX-License-Identifier: Apache-2.0
"""`mendari.release/1`: a signed statement that an action was released (ADR-0037, section 4).

A release token is a JWS in the JSON General Serialization (RFC 7515, section 7.2.1), the only
JWS form that carries several signatures over one payload, so ADR-0035's hybrid (an ML-DSA-65
signature beside Ed25519) is born into it with no new version:

    {"payload": "<base64url>", "signatures": [{"protected": "<base64url>",
                                                "signature": "<base64url>"}]}

- **The payload** is canonical JSON (sorted keys, no spaces) of the claims (`CLAIMS`): the
  format and the issuer; the audience (the principal the token is for, by its stable opaque
  id, never a name); the organization, the action (`sub`), its decision (`dec`), its declared
  name (`act`) and effect (`eff`); a salted hash of the arguments (`args`, `salt`); the
  releasing event's place on the chain (`rel`: its `seq` and `hash`); the risk approval in
  force (`gov`); whether the action is checked `online` or `offline` (`chk`); `iat`, `exp`,
  `jti`.
- **Each signature's protected header** is `alg`, `kid` and `typ` (`mendari-release+jws`).
  Algorithms are named as RFC 9864 fully specifies them: `Ed25519` (never the polymorphic
  `EdDSA`), and `ML-DSA-65` with the empty FIPS 204 context, as JOSE fixes for that name. A key
  id names its algorithm: `ed25519:` or `mldsa65:`, then 16 hex of the SHA-256 of the raw
  public key.
- **What a verifier requires comes from the trusted entry, never from the token** (ADR-0035,
  point 3): the issuer's entry holds one key per algorithm (two at most), every key in it must
  sign, and a signature under a key id the entry does not hold is refused, not ignored. So a
  signature stripped from a hybrid token makes it fail.
- **Caps** (`MAX_*`): two signatures, each at most 4,500 base64url characters (ML-DSA-65's
  3,309 bytes are 4,412); a protected header of at most 512 bytes, a payload of at most 2,048
  (an introduction's, which names a whole key, 4,096), and a token of at most 16 KiB, above the
  sum of its parts at their caps.
- **Lifetime.** A token lives at most `MAX_TTL_S` (60 s); a verifier allows `SKEW_S` (5 s) of
  skew either way, and, given the time elapsed on its own monotonic clock since the answer
  arrived (`elapsed_s`), refuses a token older than its stated lifetime whatever its wall clock
  says.
- **Keys and their introductions.** An issuer publishes its keys as `mendari.release-keys/1`:
  its current entry, its next key once announced, and its previous keys, each with the
  introduction that brought it in. An introduction is a JWS of its own (`typ`
  `mendari-release-key+jws`), signed by the key before, that names the key after (`follow`):
  how a pinned key's successor, and later its ML-DSA companion, is trusted.

This module is the one verifier: the engine signs with it (`core/releases.py`) and a runner
checks with it, so the two cannot drift. It imports nothing of Mendari, only the standard
library and pyca/cryptography (an import contract holds it to that).
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, TypeAlias

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA65PrivateKey, MLDSA65PublicKey

FORMAT = "mendari.release/1"
TYP = "mendari-release+jws"
KEYS_FORMAT = "mendari.release-keys/1"
INTRODUCTION_FORMAT = "mendari.release-key/1"
INTRODUCTION_TYP = "mendari-release-key+jws"
# The algorithms, by their JOSE names (RFC 9864; ML-DSA-65 as IANA registers it), and the
# prefix of each one's key id.
ED25519 = "Ed25519"
ML_DSA_65 = "ML-DSA-65"
PREFIXES = {ED25519: "ed25519", ML_DSA_65: "mldsa65"}
KID = re.compile(r"\A(ed25519|mldsa65):[0-9a-f]{16}\Z")
# What a token may hold (ADR-0037, section 4, point 2).
MAX_SIGNATURES = 2
MAX_SIGNATURE_CHARS = 4500
MAX_PROTECTED_BYTES = 512
MAX_PAYLOAD_BYTES = 2048
# An introduction names a whole public key: ML-DSA-65's alone is 1,952 bytes (2,603 characters).
MAX_INTRODUCTION_BYTES = 4096
PAYLOAD_CAPS = {TYP: MAX_PAYLOAD_BYTES, INTRODUCTION_TYP: MAX_INTRODUCTION_BYTES}
MAX_TOKEN_BYTES = 16 * 1024
# A token's lifetime, and the skew a verifier allows (section 4, point 3).
MAX_TTL_S = 60
MIN_TTL_S = 10
SKEW_S = 5
CHECKS = ("offline", "online")
EFFECTS = ("read", "draft", "write", "contact", "order")
CLAIMS = frozenset(
    {
        "fmt", "iss", "aud", "org", "sub", "dec", "act", "eff", "args", "salt", "rel", "gov",
        "chk", "iat", "exp", "jti",
    }
)  # fmt: skip
ARGS_LABEL = b"mendari-release-args/1"
SALT_BYTES = 16
_HASH = re.compile(r"\A[0-9a-f]{64}\Z")
_B64URL = re.compile(r"\A[A-Za-z0-9_-]*\Z")
_TEXT_MAX = 300  # an id, a name, an issuer: anything longer is not one

PublicKey: TypeAlias = Ed25519PublicKey | MLDSA65PublicKey
PrivateKey: TypeAlias = Ed25519PrivateKey | MLDSA65PrivateKey


class ReleaseRefused(ValueError):
    """A token, an introduction or a key set that is not what this format allows, or that its
    trusted keys do not hold: `code` says why in one word, and the message never repeats what
    was sent."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class Trusted:
    """An issuer's trusted entry: its name, and its keys by key id, one per algorithm (two at
    most). Every key here must sign a token it accepts."""

    issuer: str
    keys: Mapping[str, PublicKey]

    def __post_init__(self) -> None:
        if not self.keys or len(self.keys) > MAX_SIGNATURES:
            raise ValueError(f"a trusted entry holds 1 to {MAX_SIGNATURES} keys")
        algorithms = [algorithm_of(key) for key in self.keys.values()]
        if len(set(algorithms)) != len(algorithms):
            raise ValueError("a trusted entry holds one key per algorithm")
        for kid, key in self.keys.items():
            if kid != key_id(key):
                raise ValueError("a trusted key is listed under its own key id")


# -- keys -----------------------------------------------------------------------------------------


def algorithm_of(key: PublicKey | PrivateKey) -> str:
    """The JOSE name of a key's algorithm."""
    if isinstance(key, Ed25519PublicKey | Ed25519PrivateKey):
        return ED25519
    if isinstance(key, MLDSA65PublicKey | MLDSA65PrivateKey):
        return ML_DSA_65
    raise TypeError("a release key is Ed25519 or ML-DSA-65")


def _raw(key: PublicKey) -> bytes:
    return key.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)


def key_id(key: PublicKey) -> str:
    """`ed25519:` or `mldsa65:`, then 16 hex of the SHA-256 of the raw public key."""
    return f"{PREFIXES[algorithm_of(key)]}:{hashlib.sha256(_raw(key)).hexdigest()[:16]}"


def ed25519_from_seed(seed: bytes) -> Ed25519PrivateKey:
    """An Ed25519 signing key from its 32-byte seed."""
    if len(seed) != 32:
        raise ValueError("an Ed25519 seed is 32 bytes")
    return Ed25519PrivateKey.from_private_bytes(seed)


def jwk_of(key: PublicKey) -> dict[str, str]:
    """A public key as a JWK: `OKP`/`Ed25519` (RFC 8037, with RFC 9864's algorithm name), or
    `AKP`/`ML-DSA-65` (the JOSE specification for ML-DSA), with its key id."""
    raw = _b64(_raw(key))
    if algorithm_of(key) == ED25519:
        return {"kty": "OKP", "crv": "Ed25519", "x": raw, "alg": ED25519, "kid": key_id(key)}
    return {"kty": "AKP", "alg": ML_DSA_65, "pub": raw, "kid": key_id(key)}


def key_of(jwk: Any) -> PublicKey:
    """The public key a JWK holds, as `jwk_of` writes it; its `kid` must be the key's own."""
    if not isinstance(jwk, Mapping):
        raise ReleaseRefused("key", "a release key is a JWK object")
    try:
        if jwk.get("alg") == ED25519 and jwk.get("kty") == "OKP" and jwk.get("crv") == "Ed25519":
            raw = _unb64(jwk.get("x"), 64)
            key: PublicKey = Ed25519PublicKey.from_public_bytes(raw)
        elif jwk.get("alg") == ML_DSA_65 and jwk.get("kty") == "AKP":
            key = MLDSA65PublicKey.from_public_bytes(_unb64(jwk.get("pub"), 2700))
        else:
            raise ReleaseRefused("algorithm", "a release key is Ed25519 or ML-DSA-65")
    except ValueError as error:
        if isinstance(error, ReleaseRefused):
            raise
        raise ReleaseRefused("key", "a release key's bytes are not a key") from None
    if jwk.get("kid") != key_id(key):
        raise ReleaseRefused("key", "a release key is listed under another key id")
    return key


# -- the signed form ------------------------------------------------------------------------------


def canonical(value: Any) -> bytes:
    """JSON as the payload and the protected header take it: sorted keys, no spaces."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _unb64(text: Any, most: int) -> bytes:
    """base64url with no padding, at most `most` characters; a `ReleaseRefused` otherwise."""
    if not isinstance(text, str) or len(text) > most or not _B64URL.match(text):
        raise ReleaseRefused("malformed", "a part is not base64url within its cap")
    try:
        return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except (binascii.Error, ValueError):
        raise ReleaseRefused("malformed", "a part is not base64url") from None


def _sign(payload: Mapping[str, Any], keys: Sequence[PrivateKey], typ: str) -> str:
    if not keys or len(keys) > MAX_SIGNATURES:
        raise ValueError(f"a statement is signed by 1 to {MAX_SIGNATURES} keys")
    encoded = _b64(canonical(dict(payload)))
    if len(encoded) > _chars(PAYLOAD_CAPS[typ]):
        raise ValueError("the payload is larger than its cap")
    signatures = []
    for key in keys:
        header = {"alg": algorithm_of(key), "kid": key_id(key.public_key()), "typ": typ}
        protected = _b64(canonical(header))
        signed = f"{protected}.{encoded}".encode("ascii")
        # ML-DSA-65 signs with the empty FIPS 204 context, as JOSE fixes for its name.
        signatures.append({"protected": protected, "signature": _b64(key.sign(signed))})
    return json.dumps({"payload": encoded, "signatures": signatures}, separators=(",", ":"))


def _chars(size: int) -> int:
    """How many base64url characters (no padding) `size` bytes take."""
    return -(-size * 4 // 3)


def _opened(token: Any, trusted: Trusted, typ: str) -> dict[str, Any]:
    """The payload of `token`, once every cap holds and every key of `trusted` signed it under
    `typ` (and no other key did); a `ReleaseRefused` otherwise."""
    if isinstance(token, bytes):
        try:
            token = token.decode("utf-8")
        except UnicodeDecodeError:
            raise ReleaseRefused("malformed", "a token is UTF-8 JSON") from None
    if not isinstance(token, str) or len(token) > MAX_TOKEN_BYTES:
        raise ReleaseRefused("too_large", f"a token is text of at most {MAX_TOKEN_BYTES} bytes")
    if not token.isascii():  # base64url and JSON's punctuation: no other character is one's
        raise ReleaseRefused("malformed", "a token is ASCII JSON")
    try:
        whole = json.loads(token)
    except (ValueError, RecursionError):
        raise ReleaseRefused("malformed", "a token is a JSON object") from None
    if not isinstance(whole, dict) or set(whole) != {"payload", "signatures"}:
        raise ReleaseRefused("malformed", "a token holds `payload` and `signatures` only")
    signatures = whole["signatures"]
    if not isinstance(signatures, list) or not 1 <= len(signatures) <= MAX_SIGNATURES:
        raise ReleaseRefused("signatures", f"a token carries 1 to {MAX_SIGNATURES} signatures")
    encoded = whole["payload"]
    # A cap in characters is one in bytes: `_chars(n)` characters decode to at most n bytes.
    payload_bytes = _unb64(encoded, _chars(PAYLOAD_CAPS[typ]))
    seen: set[str] = set()
    for item in signatures:
        if not isinstance(item, dict) or set(item) != {"protected", "signature"}:
            raise ReleaseRefused("malformed", "a signature holds `protected` and `signature`")
        header_bytes = _unb64(item["protected"], _chars(MAX_PROTECTED_BYTES))
        signature = _unb64(item["signature"], MAX_SIGNATURE_CHARS)
        header = _object(header_bytes, "a protected header")
        if set(header) != {"alg", "kid", "typ"} or header["typ"] != typ:
            raise ReleaseRefused("malformed", "a protected header holds alg, kid and typ")
        kid, alg = header["kid"], header["alg"]
        if not isinstance(kid, str) or not KID.match(kid) or alg not in PREFIXES:
            raise ReleaseRefused("algorithm", "a signature names an algorithm and its key id")
        if not kid.startswith(PREFIXES[alg] + ":"):
            raise ReleaseRefused("algorithm", "a key id names another algorithm")
        key = trusted.keys.get(kid)
        if key is None:
            raise ReleaseRefused("unknown_key", "a signature is under a key not trusted here")
        if algorithm_of(key) != alg or kid in seen:
            raise ReleaseRefused("algorithm", "a signature's algorithm is not its key's")
        seen.add(kid)
        signed = f"{item['protected']}.{encoded}".encode("ascii")
        try:
            key.verify(signature, signed)
        except InvalidSignature:
            raise ReleaseRefused("signature", "a signature does not hold") from None
    if seen != set(trusted.keys):
        raise ReleaseRefused("missing_signature", "a key the issuer's entry holds did not sign")
    return _object(payload_bytes, "the payload")


def _object(data: bytes, what: str) -> dict[str, Any]:
    try:
        found = json.loads(data)
    except (ValueError, RecursionError):
        raise ReleaseRefused("malformed", f"{what} is a JSON object") from None
    if not isinstance(found, dict):
        raise ReleaseRefused("malformed", f"{what} is a JSON object")
    return found


# -- release tokens -------------------------------------------------------------------------------


def args_hash(salt: bytes, name: str, arguments: Mapping[str, Any]) -> str:
    """`args`: base64url of the SHA-256 over the length-prefixed fields `ARGS_LABEL`, `salt`,
    the action's canonical name and the canonical JSON of its arguments."""
    digest = hashlib.sha256()
    for field in (ARGS_LABEL, salt, name.encode("utf-8"), canonical(dict(arguments))):
        digest.update(len(field).to_bytes(8, "big"))
        digest.update(field)
    return _b64(digest.digest())


def sign(claims: Mapping[str, Any], keys: Sequence[PrivateKey]) -> str:
    """A release token for `claims`, signed by each of `keys` (one per algorithm)."""
    _check_claims(claims)
    return _sign(claims, keys, TYP)


def verify(
    token: Any,
    trusted: Trusted,
    *,
    audience: str,
    now: float,
    elapsed_s: float | None = None,
) -> dict[str, Any]:
    """The claims of a release token that `trusted` signed for `audience`, live at `now` (the
    verifier's wall clock, in seconds since the epoch) within `SKEW_S`; with `elapsed_s` (the
    time elapsed on the verifier's own monotonic clock since the answer that carried it
    arrived), also no older than its stated lifetime. A `ReleaseRefused` otherwise."""
    claims = _opened(token, trusted, TYP)
    _check_claims(claims)
    if claims["iss"] != trusted.issuer:
        raise ReleaseRefused("issuer", "the token names another issuer")
    if claims["aud"] != audience:
        raise ReleaseRefused("audience", "the token is for another principal")
    if now > claims["exp"] + SKEW_S or (
        elapsed_s is not None and elapsed_s > claims["exp"] - claims["iat"]
    ):
        raise ReleaseRefused("expired", "the token has expired")
    if claims["iat"] > now + SKEW_S:
        raise ReleaseRefused("not_yet", "the token was made later than this clock says")
    return claims


def arguments_match(claims: Mapping[str, Any], name: str, arguments: Mapping[str, Any]) -> bool:
    """Whether the token is for this action's name and these arguments."""
    try:
        salt = _unb64(claims.get("salt"), _chars(SALT_BYTES))
    except ReleaseRefused:
        return False
    return claims.get("act") == name and claims.get("args") == args_hash(salt, name, arguments)


def _check_claims(claims: Mapping[str, Any]) -> None:
    """The claims' shape (`CLAIMS`, each of its kind); a `ReleaseRefused` otherwise."""
    if set(claims) != CLAIMS or claims["fmt"] != FORMAT:
        raise ReleaseRefused("format", f"not a {FORMAT} statement")
    for name in ("iss", "aud", "org", "sub", "dec", "act", "jti"):
        value = claims[name]
        if not isinstance(value, str) or not 0 < len(value) <= _TEXT_MAX:
            raise ReleaseRefused("format", f"`{name}` is text")
    if claims["gov"] is not None and not (
        isinstance(claims["gov"], str) and 0 < len(claims["gov"]) <= _TEXT_MAX
    ):
        raise ReleaseRefused("format", "`gov` is an approval's id, or null")
    if claims["eff"] not in EFFECTS or claims["chk"] not in CHECKS:
        raise ReleaseRefused("format", "`eff` and `chk` are codes")
    if not isinstance(claims["args"], str) or len(_unb64(claims["args"], 43)) != 32:
        raise ReleaseRefused("format", "`args` is a SHA-256 in base64url")
    if not isinstance(claims["salt"], str) or len(_unb64(claims["salt"], 22)) != SALT_BYTES:
        raise ReleaseRefused("format", f"`salt` is {SALT_BYTES} bytes in base64url")
    rel = claims["rel"]
    if not (
        isinstance(rel, dict)
        and set(rel) == {"seq", "hash"}
        and _whole(rel["seq"])
        and isinstance(rel["hash"], str)
        and _HASH.match(rel["hash"])
    ):
        raise ReleaseRefused("format", "`rel` is the releasing event's seq and hash")
    iat, exp = claims["iat"], claims["exp"]
    if not (_whole(iat) and _whole(exp)):
        raise ReleaseRefused("format", "`iat` and `exp` are whole seconds")
    if not 0 < exp - iat <= MAX_TTL_S:
        raise ReleaseRefused("lifetime", f"a token lives at most {MAX_TTL_S} s")


def _whole(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


# -- keys and their introductions -----------------------------------------------------------------


def introduce(new: PublicKey, signers: Sequence[PrivateKey], *, issuer: str, iat: int) -> str:
    """An introduction: a statement, signed by the key(s) before, that names the key after
    (`new`), as ADR-0035, point 3 introduces an ML-DSA key beside a pinned Ed25519 key."""
    payload = {"fmt": INTRODUCTION_FORMAT, "iss": issuer, "jwk": jwk_of(new), "iat": iat}
    return _sign(payload, signers, INTRODUCTION_TYP)


def introduced(introduction: Any, by: Trusted) -> PublicKey:
    """The key `introduction` names, once every key of `by` signed it for `by`'s issuer."""
    payload = _opened(introduction, by, INTRODUCTION_TYP)
    if set(payload) != {"fmt", "iss", "jwk", "iat"} or payload["fmt"] != INTRODUCTION_FORMAT:
        raise ReleaseRefused("format", f"not a {INTRODUCTION_FORMAT} statement")
    if payload["iss"] != by.issuer or not _whole(payload["iat"]):
        raise ReleaseRefused("issuer", "the introduction names another issuer")
    return key_of(payload["jwk"])


def introduction_issuer(introduction: Any) -> str:
    """The issuer an introduction names, read before it is verified (to pick the entry that
    must have signed it): never trusted for anything else."""
    try:
        whole = json.loads(introduction) if isinstance(introduction, str | bytes) else {}
        payload = _object(_unb64(whole["payload"], _chars(MAX_INTRODUCTION_BYTES)), "the payload")
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
        raise ReleaseRefused("malformed", "an introduction is a signed statement") from None
    issuer = payload.get("iss")
    if not isinstance(issuer, str) or not 0 < len(issuer) <= _TEXT_MAX:
        raise ReleaseRefused("issuer", "an introduction names its issuer")
    return issuer


def key_set(
    issuer: str,
    current: Sequence[tuple[PublicKey, str | None]],
    *,
    following: Sequence[tuple[PublicKey, str]] = (),
    previous: Sequence[tuple[PublicKey, str | None]] = (),
) -> dict[str, Any]:
    """The published key set (`mendari.release-keys/1`) of one issuer: its current entry (one
    key per algorithm), its next key if one is announced, and its previous keys, each with the
    introduction that brought it in (None: a first key, pinned on first use)."""

    def listed(keys: Iterable[tuple[PublicKey, str | None]]) -> list[dict[str, Any]]:
        return [{"jwk": jwk_of(key), "introduction": intro} for key, intro in keys]

    return {
        "format": KEYS_FORMAT,
        "issuers": {
            issuer: {
                "current": listed(current),
                "next": listed(following),
                "previous": listed(previous),
            }
        },
    }


def follow(pinned: Trusted, published: Mapping[str, Any]) -> Trusted:
    """The issuer's current entry, as far as it can be trusted from `pinned`: a key `pinned`
    does not hold is accepted only through a chain of introductions from one it does, each
    signed by the key before (`introduced`). A `ReleaseRefused` when the current entry cannot
    be reached so (pin it again by hand)."""
    if published.get("format") != KEYS_FORMAT:
        raise ReleaseRefused("format", f"not a {KEYS_FORMAT} document")
    issuers = published.get("issuers")
    entry = issuers.get(pinned.issuer) if isinstance(issuers, Mapping) else None
    if not isinstance(entry, Mapping):
        raise ReleaseRefused("issuer", "the key set does not name this issuer")
    listed: list[Mapping[str, Any]] = []
    for part in ("previous", "current", "next"):
        found = entry.get(part)
        if not isinstance(found, list):
            raise ReleaseRefused("format", "a key set lists its keys")
        listed.extend(item for item in found if isinstance(item, Mapping))
    trusted: dict[str, PublicKey] = dict(pinned.keys)
    progressed = True
    while progressed:  # an introduction is trusted once the key before it is
        progressed = False
        for item in listed:
            key = key_of(item.get("jwk"))
            intro = item.get("introduction")
            if key_id(key) in trusted or not isinstance(intro, str):
                continue
            for kid, signer in list(trusted.items()):
                try:
                    named = introduced(intro, Trusted(pinned.issuer, {kid: signer}))
                except ReleaseRefused:
                    continue
                if key_id(named) == key_id(key):
                    trusted[key_id(key)] = key
                    progressed = True
                    break
    current = entry["current"]
    keys = {}
    for item in current:
        key = key_of(item.get("jwk") if isinstance(item, Mapping) else None)
        if key_id(key) not in trusted:
            raise ReleaseRefused("unknown_key", "a current key is not introduced by a pinned one")
        keys[key_id(key)] = key
    return Trusted(pinned.issuer, keys)
