# SPDX-License-Identifier: Apache-2.0
"""Check a migrated registry from a clean client using only its public read endpoints.

Give the client the signed checkpoint taken with old writers stopped. Keep the first
report outside the deployment. Pass it back with --previous after a scheduled turn.
"""

from __future__ import annotations

import argparse
import base64
import json
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import httpx

from mendari import log_format as fmt
from mendari.core import clock
from mendari.errors import HubError, MendariError
from mendari.hub import acceptance, pull_log
from mendari.hub import checkpoint as signed
from mendari.hub.client import RegistryClient, fetch, pinned_in

LIMIT = 128 * 1024  # checkpoint, public head report or one bridge proof


class CheckFailed(HubError):
    """A local diagnosis containing no bytes from the network or caller."""


class _Fresh:
    """A single pull, with no ambient publisher keys, local cache or disk updates."""

    where = "this check"

    def __init__(self) -> None:
        self.pins: dict[str, dict[str, Any]] = {}

    def read(self) -> dict[str, Any]:
        return self.pins

    def compare_and_set(
        self, registry: str, expected: Mapping[str, Any], changes: Mapping[str, Any]
    ) -> bool:
        held = self.pins.setdefault(registry, {})
        if any(held.get(k) != v for k, v in expected.items()):
            return False
        held.update(changes)
        return True


def _document(path: Path) -> dict[str, Any]:
    with path.open("rb") as stream:
        raw = stream.read(LIMIT + 1)
    if len(raw) > LIMIT:
        raise ValueError("report too large")
    result = fmt.parsed(raw)
    if not isinstance(result, dict):
        raise ValueError("expected an object")
    return result


def _get(client: RegistryClient, route: str, **params: int) -> bytes:
    status, data = client.log_read(route, LIMIT, **params)
    if status != 200:
        raise CheckFailed(f"registry log {route} unavailable (HTTP {status})")
    return data


def _verify_bridge(data: bytes, note: str, head: fmt.Head, expected: str) -> None:
    item = fmt.parsed(data)
    if (
        not isinstance(item, dict)
        or set(item) != {"index", "leaf", "proof", "head"}
        or item["index"] != fmt.Number("0")
        or not isinstance(item["leaf"], str)
        or not isinstance(item["proof"], list)
        or len(item["proof"]) > fmt.MAX_INCLUSION_HASHES
        or not all(isinstance(digest, str) for digest in item["proof"])
    ):
        raise CheckFailed("invalid registry bridge response")
    if item["head"] != note:
        raise CheckFailed("registry head changed during the check, retry")
    leaf = base64.b64decode(item["leaf"], validate=True)
    proof = tuple(base64.b64decode(text, validate=True) for text in item["proof"])
    fmt.verify_inclusion(0, head.size, fmt.leaf_hash(leaf), proof, head.root)
    bridge = fmt.decoded(leaf, fmt.REGISTRY_LOG)
    if (
        not isinstance(bridge, fmt.Bridge)
        or bridge.origin != head.origin
        or bridge.head_hash != expected
    ):
        raise CheckFailed("the signed bridge does not name the final registry checkpoint")


def verify(
    client: RegistryClient,
    *,
    ref: str,
    checkpoint: Path,
    accepted: Path | None = None,
    previous: Path | None = None,
    idle: bool = False,
) -> dict[str, Any]:
    """Check the original acceptance key, initial root and a real version at one signed head."""
    if idle and previous is None:
        raise CheckFailed("an idle heartbeat check needs a previous signed report")
    if not fmt._VERSION.fullmatch(ref):
        raise CheckFailed("give a listed namespace/name@version")
    statement = _document(checkpoint)
    authority = acceptance.authorities().get(statement.get("key_id", ""))
    if authority is None or authority.log is None or signed.problem(statement, authority.key):
        raise CheckFailed("the checkpoint does not verify under a shipped registry identity")
    root = authority.log
    public = authority.key.public_bytes_raw()
    if client.registry_key() != {
        "key_id": statement["key_id"],
        "public_key": base64.b64encode(public).decode(),
    }:
        raise CheckFailed("the registry acceptance key changed")
    introduction = pull_log._note(_get(client, "root"))
    if fmt.root_entry(introduction, public) != root:
        raise CheckFailed("the introduced log differs from the shipped root")
    pins = _Fresh()
    with pinned_in(pins):
        pulled = fetch(ref, client)
    # A registry can change between our initial key read and the pull. The pull's
    # own trust-on-first-use policy must never substitute a new acceptance key.
    checked_version = pulled.meta.get("checked")
    record = checked_version.get("accepted") if isinstance(checked_version, dict) else None
    if (
        not isinstance(record, dict)
        or acceptance.problem(record, authority.key, statement["key_id"])
        or f"{pulled.agent_id}@{pulled.version}" != ref
        or acceptance.names_problem(
            record,
            agent=pulled.agent_id,
            version=pulled.version,
            digest=pulled.meta.get("digest"),
            archive_sha256=pulled.verified.sha256,
            publisher_key_id=pulled.verified.key_id,
        )
    ):
        raise CheckFailed("the pulled version does not match the original acceptance key")
    if accepted is not None and _document(accepted) != record:
        raise CheckFailed("the pulled version differs from the earlier acceptance")
    (held,) = pins.pins.values()
    state, _ = pull_log._kept(held.get(pull_log.PIN))
    head = state.head
    if not pulled.accepted or state.entry != root or head is None:
        raise CheckFailed("the pull did not establish the expected signed history")
    _verify_bridge(_get(client, "entries/0"), state.note, head, statement["head"])
    progress = "initial"
    if previous is not None:
        old_note = _document(previous)["note"]
        old = fmt.verify_head(old_note, root, state.introductions)
        if head.time <= old.time or head.size < old.size:
            raise CheckFailed("a newer signed head is required")
        proof: tuple[bytes, ...] = ()
        if head.size != old.size:
            reply = _get(client, "proof/consistency", **{"from": old.size, "to": head.size})
            proof = pull_log._proof(reply, head.size)
        prior = fmt.Client(root, old_note, old, state.introductions)
        checked = fmt.client_head(prior, state.note, clock.epoch_ms(), proof=proof, newest=True)
        if checked.code is not None or checked.client.head != head:
            raise CheckFailed("the new head does not extend the previous signed history")
        progress = "heartbeat" if old.size == head.size else "extension"
        if idle and progress != "heartbeat":
            raise CheckFailed("the tree grew. Check an idle heartbeat in a quiet interval")
    return {
        "origin": root.origin,
        "root": fmt.entry_hash(root).hex(),
        "bridge": statement["head"],
        "ref": ref,
        "archive_sha256": pulled.verified.sha256,
        "compared_archive": accepted is not None,
        "progress": progress,
        "log_size": head.size,
        "signed_ms": head.time,
        "note": state.note,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--registry", required=True)
    parser.add_argument("--ref", required=True, help="a listed namespace/name@version")
    parser.add_argument("--checkpoint", type=Path, required=True)
    parser.add_argument("--accepted", type=Path, help="require the pre-upgrade acceptance record")
    parser.add_argument("--previous", type=Path, help="also require a newer, consistent head")
    parser.add_argument(
        "--idle", action="store_true", help="require a heartbeat over the same tree"
    )
    args = parser.parse_args()
    try:
        with RegistryClient(args.registry) as client:
            report = verify(
                client,
                ref=args.ref,
                checkpoint=args.checkpoint,
                accepted=args.accepted,
                previous=args.previous,
                idle=args.idle,
            )
    except (CheckFailed, fmt.LogRefused) as refused:
        print(f"Registry upgrade check failed ({refused})", file=sys.stderr)
        return 1
    except (
        MendariError,
        httpx.InvalidURL,
        httpx.HTTPError,
        OSError,
        ValueError,
        KeyError,
        TypeError,
        RecursionError,
    ) as exc:
        # Never echo a remote response, local path, credentials or a malformed URL.
        print(f"Registry upgrade check failed ({type(exc).__name__})", file=sys.stderr)
        return 1
    print(json.dumps(report, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
