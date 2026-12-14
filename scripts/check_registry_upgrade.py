# SPDX-License-Identifier: Apache-2.0
"""Check a migrated registry from a clean client using only its public read endpoints.

Give the client the signed checkpoint taken with old writers stopped. For a release
use --release and --accepted twice. Keep the first report outside the deployment.
Repeat with --previous, --idle and --scheduled after a quiet signing turn.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import sys
from collections.abc import Mapping, Sequence
from datetime import date
from pathlib import Path
from typing import Any

import httpx

from mendari import log_format as fmt
from mendari.core import clock
from mendari.errors import HubError, MendariError
from mendari.hub import acceptance, pull_log, yank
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


def _digest(value: dict[str, Any]) -> str:
    return hashlib.sha256(fmt.written(value).encode()).hexdigest()


def _heartbeat(path: Path, note: str) -> None:
    """Match the operator's authenticated scheduler response to the public signed note."""
    report = _document(path)
    turn = report.get("registry")
    if (
        report.get("more") is not False
        or report.get("alert", True) is not None
        or not isinstance(turn, dict)
        or turn.get("signed") is not True
        or turn.get("more") is not False
        or turn.get("alert", True) is not None
        or turn.get("leaves") != fmt.Number("0")
        or turn.get("head_sha256") != hashlib.sha256(note.encode()).hexdigest()
    ):
        raise CheckFailed("the scheduled registry result does not confirm this idle heartbeat")


def _withdrawals(client: RegistryClient, old: fmt.Head, current: Mapping[str, str]) -> None:
    """A consistency proof covers leaves. Also authenticate the previous withdrawal set."""
    status, raw = client.log_read("recalls", fmt.MAX_RECALLS_BYTES, size=old.size)
    if status != 200:
        raise CheckFailed("previous registry withdrawals unavailable")
    saved = fmt.read_recalls(raw)
    if (
        saved.origin != old.origin
        or saved.size != old.size
        or fmt.recalls_hash(saved.recalls) != old.recalls
        or any(current.get(item.version) != item.event_hash for item in saved.recalls)
    ):
        raise CheckFailed("the signed withdrawal history is inconsistent")


def verify(
    client: RegistryClient,
    *,
    ref: str,
    checkpoint: Path,
    accepted: Path | None = None,
    previous: Path | Sequence[Path] | None = None,
    idle: bool = False,
    release: bool = False,
    scheduled: Path | None = None,
    extend: bool = False,
) -> dict[str, Any]:
    """Check the original acceptance key, initial root and a real version at one signed head."""
    history = (previous,) if isinstance(previous, Path) else tuple(previous or ())
    if idle and not history:
        raise CheckFailed("an idle heartbeat check needs a previous signed report")
    if extend and (not release or not history or idle or scheduled is not None):
        raise CheckFailed("an extension needs prior release evidence and cannot count as idle")
    if len(history) > 1 and not release:
        raise CheckFailed("multiple previous reports require a release check")
    if release and accepted is None:
        raise CheckFailed("a release check requires the pre-upgrade acceptance")
    if release and history and not extend and (not idle or scheduled is None):
        raise CheckFailed("the second release check needs an idle heartbeat and scheduled result")
    if scheduled is not None and not (release and idle):
        raise CheckFailed("scheduled evidence requires an idle release check")
    if not fmt._VERSION.fullmatch(ref):
        raise CheckFailed("give a listed namespace/name@version")
    statement = _document(checkpoint)
    earlier = _document(accepted) if accepted is not None else None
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
    if earlier is not None and earlier != record:
        raise CheckFailed("the pulled version differs from the earlier acceptance")
    if release:
        at = yank.at(record)
        if at is None or at.date() > date.fromisoformat(statement["date"]):
            raise CheckFailed("the version was accepted after the final checkpoint day")
    (held,) = pins.pins.values()
    state, recalls = pull_log._kept(held.get(pull_log.PIN))
    head = state.head
    if not pulled.accepted or state.entry != root or head is None:
        raise CheckFailed("the pull did not establish the expected signed history")
    _verify_bridge(_get(client, "entries/0"), state.note, head, statement["head"])
    identity: dict[str, Any] = {
        "origin": root.origin,
        "root": fmt.entry_hash(root).hex(),
        "bridge": statement["head"],
        "ref": ref,
        "archive_sha256": pulled.verified.sha256,
    }
    if release:
        identity["checkpoint_sha256"] = _digest(statement)
        identity["accepted_sha256"] = _digest(record)
    progress = "initial"
    previous_digest = None
    last: fmt.Head | None = None
    for path in history:
        saved = _document(path)
        old_note = saved["note"]
        if not isinstance(old_note, str):
            raise CheckFailed("a previous signed note is required")
        old = fmt.verify_head(old_note, root, state.introductions)
        if release and (
            any(saved.get(field) != expected for field, expected in identity.items())
            or saved.get("compared_archive") is not True
            or saved.get("progress") != ("initial" if last is None else "extension")
            or "previous_sha256" not in saved
            or saved["previous_sha256"] != previous_digest
            or saved.get("scheduled_heartbeat") is not False
            or saved.get("signed_ms") != fmt.Number(str(old.time))
            or saved.get("log_size") != fmt.Number(str(old.size))
        ):
            raise CheckFailed("the saved release history does not match this upgrade")
        if last is not None and (old.size <= last.size or old.time <= last.time):
            raise CheckFailed("the saved extension is out of order")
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
        if progress == "extension":
            _withdrawals(client, old, recalls.versions)
        # Check each retained note directly against today's head and current
        # withdrawals. Never trust an intermediate report's verdict alone.
        previous_digest, last = _digest(saved), old
    if idle and progress != "heartbeat":
        raise CheckFailed("the tree grew. Preserve the history and check an idle heartbeat later")
    if extend and progress != "extension":
        raise CheckFailed("an extension needs a larger signed tree")
    if scheduled is not None:
        _heartbeat(scheduled, state.note)
    if release:
        identity.update(scheduled_heartbeat=scheduled is not None, previous_sha256=previous_digest)
    return {
        **identity,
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
    parser.add_argument(
        "--previous",
        type=Path,
        action="append",
        help="prior report, repeated in order for every retained extension",
    )
    parser.add_argument(
        "--extend",
        action="store_true",
        help="record a verified extension while waiting for an idle interval",
    )
    parser.add_argument("--release", action="store_true", help="require cutover evidence")
    parser.add_argument("--scheduled", type=Path, help="authenticated idle signing job response")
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
                release=args.release,
                scheduled=args.scheduled,
                extend=args.extend,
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
