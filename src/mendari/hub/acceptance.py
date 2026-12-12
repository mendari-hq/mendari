# SPDX-License-Identifier: Apache-2.0
"""An acceptance: the registry's counter-signature on a version it accepted (LP-19i, ADR-0015).

    {"format": "mendari.registry-acceptance/1", "agent": "site-a/inbox", "version": "1.0.0",
     "digest": "sha256:…", "archive_sha256": "<64 hex>",
     "publisher_key_id": "<the namespace key that signed the archive>",
     "key_id": "ed25519:<16 hex>", "at": "2026-11-10T12:00:00Z", "signature": "<base64>"}

The signature is Ed25519 over the canonical JSON of every other field (sorted keys, no spaces),
by the registry's own key (`MENDARI_REGISTRY_SIGNING_KEY`, `hub/yank.py` `registry_key`), as a
recall the registry makes is signed. The `format` is inside what is signed and is this record's
own, so no recall or checkpoint signature by the same key is ever an acceptance.

The registry writes one when a version becomes listed (`hub/registry.py`): a version written
straight into its database has none. A client that trusts the registry's key refuses a version
whose record is missing, does not verify, or names another agent, version, digest, archive or
publisher key (`hub/client.py`).

The keys a client trusts without first use ship in `registry_keys.json`, beside this module:

    {"format": "mendari.registry-keys/2",
     "keys": [{"key_id": "ed25519:<16 hex>", "public_key": "<base64, 32 bytes>",
               "log": {"origin": "<origin>", "keys": ["<verifier key>", ...]}}]}

`log` is optional, a registry root at size 1 (docs/spec/log.md section 7.4). At release add
the independently verified public verifier strings under the acceptance key they belong to.
Without it (including every /1 file), a log's root needs that key's signed introduction.

The acceptance key identifies the registry independently of its address. The log origin names
its signed notes. The file ships the Mendari registry's public key, made by its owner on
2026-11-15.
"""

from __future__ import annotations

import base64
import binascii
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from mendari import log_format as fmt
from mendari.core.checkpoint import key_id as raw_key_id
from mendari.core.checkpoint import load_public
from mendari.errors import HubError, MendariError, Unavailable
from mendari.hub import yank

FORMAT = "mendari.registry-acceptance/1"
KEYS_FORMAT = "mendari.registry-keys/2"
_OLD_KEYS_FORMAT = "mendari.registry-keys/1"
KEYS_FILE = Path(__file__).with_name("registry_keys.json")
# What an acceptance names: the version, exactly (`NAMED`), then who signed it and when.
NAMED = ("agent", "version", "digest", "archive_sha256", "publisher_key_id")
FIELDS = ("format", *NAMED, "key_id", "at")
_SHA = re.compile(r"[0-9a-f]{64}")


def _signed(fields: Mapping[str, Any]) -> bytes:
    return json.dumps(dict(fields), sort_keys=True, separators=(",", ":")).encode()


def sign(
    *,
    agent: str,
    version: str,
    digest: str,
    archive_sha256: str,
    publisher_key_id: str,
    key: Ed25519PrivateKey,
    at: str | None = None,
) -> dict[str, str]:
    """An acceptance of one version, signed with the registry's key."""
    fields = {
        "format": FORMAT,
        "agent": agent,
        "version": version,
        "digest": digest,
        "archive_sha256": archive_sha256,
        "publisher_key_id": publisher_key_id,
        "key_id": raw_key_id(key.public_key()),
        "at": at or yank.now(),
    }
    problem = shape_problem(fields)
    if problem:
        raise MendariError(f"not an acceptance: {problem}")
    signature = base64.b64encode(key.sign(_signed(fields))).decode("ascii")
    return {**fields, "signature": signature}


def shape_problem(record: Any) -> str | None:
    """Why `record` (without its signature) is not an acceptance's fields (None: it is)."""
    if not isinstance(record, Mapping):
        return "not a JSON object"
    if set(record) - {*FIELDS, "signature"} or not set(FIELDS) <= set(record):
        return f"its fields are {', '.join(FIELDS)} and signature"
    if not all(isinstance(record[name], str) and record[name] for name in FIELDS):
        return "its fields are text"
    if record["format"] != FORMAT:
        return f"not a {FORMAT} record"
    if not _SHA.fullmatch(record["archive_sha256"]):
        return "its archive_sha256 is a SHA-256"
    if yank.at(record) is None:
        return "its time is not a UTC time"
    return None


def problem(record: Any, public: Ed25519PublicKey, key_id: str) -> str | None:
    """Why `record` is not an acceptance signed with `public`, named `key_id` (None: it is)."""
    shape = shape_problem(record)
    if shape:
        return shape
    if record["key_id"] != key_id:
        return "it was signed with another key"
    fields = {name: record[name] for name in FIELDS}
    try:
        signature = base64.b64decode(str(record.get("signature", "")), validate=True)
        public.verify(signature, _signed(fields))
    except (binascii.Error, ValueError, InvalidSignature):
        return "its signature does not hold"
    return None


def names_problem(record: Mapping[str, Any], **named: Any) -> str | None:
    """Why a well-formed `record` is not about exactly this agent, version, digest, archive and
    publisher key (`NAMED`, each given by name; None: it is)."""
    assert set(named) == set(NAMED), sorted(named)
    other = [name for name in NAMED if record.get(name) != named[name]]
    return f"it names another {' and '.join(other)}".replace("_", " ") if other else None


@dataclass(frozen=True)
class Authority:
    """One registry's acceptance key and the log root shipped for that key, if any."""

    key: Ed25519PublicKey
    log: fmt.TrustEntry | None = None


def log_root(value: Any) -> fmt.TrustEntry:
    """A registry log root as shipped or pinned. Other kinds and later entries cannot be set."""
    if (
        not isinstance(value, dict)
        or set(value) != {"origin", "keys"}
        or not isinstance(value["origin"], str)
        or not isinstance(value["keys"], list)
    ):
        raise ValueError
    return fmt.trust_entry(value["origin"], fmt.REGISTRY_LOG, 1, value["keys"])


def permits_root(signer: Ed25519PublicKey, first: fmt.VerifierKey) -> bool:
    """A packaged authority can introduce only its original public root."""
    shipped = authorities().get(raw_key_id(signer))
    if shipped is None:
        return True
    return shipped.key.public_bytes_raw() == signer.public_bytes_raw() and (
        shipped.log is None or (shipped.log.origin == first.name and shipped.log.keys == (first,))
    )


def authorities(path: Path | None = None) -> dict[str, Authority]:
    """Read /1 or /2 whole. No duplicate members, extra fields, misfiled or repeated keys.
    The log entry is trusted only with the acceptance key in the very same record."""
    source = path or KEYS_FILE
    try:
        listing = fmt.parsed(source.read_bytes())
    except (OSError, ValueError):
        raise HubError(f"the registry keys file {source.name} cannot be read") from None
    if (
        not isinstance(listing, dict)
        or set(listing) != {"format", "keys"}
        or listing["format"] not in (_OLD_KEYS_FORMAT, KEYS_FORMAT)
        or not isinstance(listing["keys"], list)
    ):
        raise HubError(f"{source.name} is not a {KEYS_FORMAT} or {_OLD_KEYS_FORMAT} file")
    found: dict[str, Authority] = {}
    for entry in listing["keys"]:
        fields = {"key_id", "public_key"}
        if not isinstance(entry, dict) or not fields <= set(entry):
            raise HubError(f"{source.name}: each key needs its key_id and public_key")
        log = None
        if "log" in entry and listing["format"] == KEYS_FORMAT:
            fields.add("log")
            try:
                log = log_root(entry["log"])
            except ValueError:
                raise HubError(f"{source.name}: invalid registry log root") from None
        if set(entry) != fields or not isinstance(entry["public_key"], str):
            raise HubError(f"{source.name}: invalid registry key fields")
        try:
            key = load_public(entry["public_key"])
        except Unavailable:
            raise
        except MendariError:
            raise HubError(f"{source.name}: a public key is 32 bytes in base64") from None
        key_id = raw_key_id(key)
        if key_id != entry["key_id"] or key_id in found:
            raise HubError(f"{source.name}: a key is filed once, under its own id")
        found[key_id] = Authority(key, log)
    return found


def shipped_keys(path: Path | None = None) -> dict[str, Ed25519PublicKey]:
    """The acceptance keys shipped with this package, by id (both list versions)."""
    return {key_id: authority.key for key_id, authority in authorities(path).items()}
