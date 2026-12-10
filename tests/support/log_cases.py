# SPDX-License-Identifier: Apache-2.0
"""The log's test vectors (`tests/vectors/log/`, `docs/spec/log.md` §13) as `mendari.log_format`
answers them: one function a file, which takes a case's `input` and returns its `output`, or
raises the `LogRefused` the case names. What each file's input and output hold is written in
`tests/vectors/log/README.md`, for any implementation."""

from __future__ import annotations

import base64
import functools
import json
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from mendari import log_format as lf

VECTORS = Path(__file__).resolve().parents[1] / "vectors" / "log"
LOGS = VECTORS / "logs"
SUMDB = VECTORS / "tree-sumdb.json"  # Go's, made apart (notes/plans/e5-log-vectors.md)


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def unb64(text: str) -> bytes:
    return base64.b64decode(text, validate=True)


def vector(name: str) -> dict[str, Any]:
    held: dict[str, Any] = json.loads((VECTORS / f"{name}.json").read_text(encoding="utf-8"))
    assert (held["format"], held["file"]) == ("mendari.log-vectors/1", name)
    return held


def entry_of(given: dict[str, Any]) -> lf.TrustEntry:
    return lf.trust_entry(given["origin"], given["kind"], given["from"], given["keys"])


def entry_shown(entry: lf.TrustEntry) -> dict[str, Any]:
    keys = [lf.key_text(key) for key in entry.keys]
    return {"origin": entry.origin, "kind": entry.kind, "from": entry.start, "keys": keys}


def head_shown(head: lf.Head) -> dict[str, Any]:
    shown = {
        "origin": head.origin,
        "size": head.size,
        "root": b64(head.root),
        "time": head.time,
    }
    return shown if head.recalls is None else {**shown, "recalls": b64(head.recalls)}


def canonical(given: dict[str, Any]) -> Any:
    return {"canonical": lf.canonical(unb64(given["json"]))}


def time(given: dict[str, Any]) -> Any:
    return {"ms": lf.ms(given["time"])}


def leaf_of(kind: str, given: dict[str, Any]) -> lf.EventLeaf | lf.Bridge | lf.KeyLeaf:
    if given["type"] == "bridge":
        return lf.Bridge(given["origin"], given["seq"], given["time"], given["head_hash"])
    if given["type"] == "key":
        return lf.KeyLeaf(given["introduction"])
    return lf.EventLeaf(
        log=kind,
        seq=given["seq"],
        time=given["time"],
        org=given["org"],
        subject=given["subject"],
        kind=given["kind"],
        org_prev=given["org_prev"],
        prev_hash=given["prev_hash"],
        event_hash=given["event_hash"],
        nonce=unb64(given["nonce"]),
    )


def leaf(given: dict[str, Any]) -> Any:
    if "entry" in given:
        return lf.decoded(unb64(given["entry"]), given["kind"])
    held = leaf_of(given["kind"], given["leaf"])
    entry = lf.encoded(held)
    assert lf.decoded(entry, given["kind"]) == held  # and back
    if "payload" in given:
        assert isinstance(held, lf.EventLeaf)
        payload = lf.parsed(given["payload"].encode())
        assert lf.stream_key(given["kind"], payload, held.subject) == held.org
        assert held.event_hash == lf.event_hash(
            held.prev_hash, held.subject, held.kind, given["payload"], held.time
        )
    return {"entry": b64(entry), "leaf_hash": lf.leaf_hash(entry).hex()}


@functools.cache
def ruled(size: int) -> list[list[bytes]]:
    """The tree of `size` leaves the tree files use: leaf i's hash is H(0x00 || u64(i))."""
    return lf.tree_levels([lf.leaf_hash(i.to_bytes(8, "big")) for i in range(size)])


def tree(given: dict[str, Any]) -> Any:
    return {"root": lf.root_at(ruled(given["size"]), given["size"]).hex()}


def inclusion(given: dict[str, Any]) -> Any:
    lf.verify_inclusion(
        given["index"],
        given["size"],
        bytes.fromhex(given["leaf_hash"]),
        [bytes.fromhex(p) for p in given["proof"]],
        bytes.fromhex(given["root"]),
    )
    return {"valid": True}


def consistency(given: dict[str, Any]) -> Any:
    lf.verify_consistency(
        given["first"],
        given["second"],
        [bytes.fromhex(p) for p in given["proof"]],
        bytes.fromhex(given["first_root"]),
        bytes.fromhex(given["second_root"]),
    )
    return {"valid": True}


def document(given: dict[str, Any], name: str) -> bytes:
    """A JSON document of an input, with the spaces after it that `<name>_bytes` asks for."""
    data: bytes = given[name].encode()
    return data.ljust(given.get(f"{name}_bytes", 0))


def note(given: dict[str, Any]) -> Any:
    head = lf.verify_head(given["note"], entry_of(given["entry"]))
    if "clock" in given:
        lf.check_clock(head, given["clock"])
    return head_shown(head)


def keys(given: dict[str, Any]) -> Any:
    if "root_introduction" in given:
        acceptance = unb64(given["acceptance_key"])
        return {"entry": entry_shown(lf.root_entry(given["root_introduction"], acceptance))}
    entry = entry_of(given["entry"])
    introductions: tuple[lf.Introduction, ...] = ()
    if given["log_keys"] is not None:
        introductions = lf.checked_keys(document(given, "log_keys"), entry).introductions
    if "note" in given:
        return head_shown(lf.verify_head(given["note"], entry, introductions))
    return {"entry": entry_shown(lf.entry_in_force(entry, introductions, given["size"]))}


def answer(given: dict[str, Any]) -> Any:
    body, salt = unb64(given["body"]), lf.read_salt(given["salt"])
    made = lf.answer_commitment(salt, lf.answer_view(given["route"], body))
    if "answer_sha256" in given and made != given["answer_sha256"]:
        raise lf.LogRefused(lf.ANSWER)
    return {"answer_sha256": made}


def own_decision(given: dict[str, Any]) -> tuple[bytes | None, lf.Answer | None]:
    """The pending receipt and the answer an input gives with a receipt."""
    pending, answered = given.get("pending"), given.get("answer")
    own = None
    if answered is not None:
        salt = answered.get("salt")
        own = lf.Answer(
            answered["route"],
            unb64(answered["body"]),
            None if salt is None else lf.read_salt(salt),
        )
    return None if pending is None else pending.encode(), own


def receipt(given: dict[str, Any]) -> Any:
    pending, own = own_decision(given)
    entry = entry_of(given["entry"])
    proved = lf.verify_receipt(given["receipt"].encode(), entry, pending=pending, answer=own)
    return {
        "index": proved.index,
        "size": proved.head.size,
        "subject": proved.leaf.subject,
        "kind": proved.leaf.kind,
        "event_hash": proved.leaf.event_hash,
    }


def evidence_shown(evidence: lf.ForkEvidence | None) -> dict[str, Any] | None:
    if evidence is None:
        return None
    if evidence.lists:
        return {"introductions": [list(side) for side in evidence.lists]}
    shown: dict[str, Any] = {"notes": list(evidence.heads)}
    if evidence.proof:
        shown["proof"] = [b64(p) for p in evidence.proof]
    if evidence.held:
        shown["held"] = list(evidence.held)
    return shown


def evidence_of(shown: dict[str, Any]) -> lf.ForkEvidence:
    """The evidence a state shows."""
    if "introductions" in shown:
        return lf.ForkEvidence(lists=tuple(tuple(side) for side in shown["introductions"]))
    proof = tuple(unb64(p) for p in shown.get("proof", []))
    return lf.ForkEvidence(tuple(shown["notes"]), proof, tuple(shown.get("held", [])))


def _valid_from(entry: lf.TrustEntry, notes: Sequence[str]) -> list[lf.Introduction]:
    introductions = [lf.read_introduction(held) for held in notes]
    for introduction in introductions:
        entry = lf.introduced(entry, introduction)
    return introductions


def _verified(note: str, entry: lf.TrustEntry, held: Sequence[lf.Introduction]) -> lf.Head | None:
    try:
        return lf.verify_head(note, entry, held)
    except lf.LogRefused:
        return None


def shows_two_histories(evidence: lf.ForkEvidence, entry: lf.TrustEntry) -> bool:
    """Whether evidence convinces someone who holds the trust entry and nothing of the client's
    (§10.3, "Whoever holds the trust entry checks it so")."""
    if evidence.lists:
        ours, theirs = ([i.text for i in _valid_from(entry, side)] for side in evidence.lists)
        both = min(len(ours), len(theirs))
        return ours[:both] != theirs[:both]
    held = _valid_from(entry, evidence.held)
    own = [_verified(evidence.heads[0], entry, held[:n]) for n in range(len(held) + 1)]
    kept = next((head for head in own if head is not None), None)
    served = _verified(evidence.heads[1], entry, held)
    if kept is None or served is None:
        return False
    if kept.size == served.size:
        return (kept.root, kept.recalls) != (served.root, served.recalls)
    first, second = sorted((kept, served), key=lambda head: head.size)
    shown = lf._roots_shown(first.size, second.size, evidence.proof, first.root)
    return len(shown) == 2 and shown[0] != first.root and shown[1] == second.root


def state_shown(client: lf.Client) -> dict[str, Any]:
    kept = client.head
    return {
        "K": None if kept is None else {"size": kept.size, "time": kept.time},
        "I": [introduction.start for introduction in client.introductions],
        "U": [list(waiting) for waiting in client.uncovered],
        "fork": evidence_shown(client.evidence),
    }


def outcome_shown(outcome: lf.Outcome) -> dict[str, Any]:
    """The state after a step, with the code and the place it gave."""
    said = {"code": outcome.code, "at": outcome.at}
    given = {name: held for name, held in said.items() if held is not None}
    return {**state_shown(outcome.client), **given}


def after(client: lf.Client, step: dict[str, Any]) -> lf.Outcome:
    proof = [unb64(p) for p in step["proof"]]
    served = step.get("log_keys")
    log_keys = None if served is None else served.encode()
    if step["source"] == "engine":
        return lf.client_head(
            client,
            step["note"],
            step["clock"],
            proof=proof,
            log_keys=log_keys,
            newest=step["newest"],
        )
    if step["source"] == "receipt":
        pending, own = own_decision(step)
        outcome, proved = lf.client_receipt(
            client,
            step["receipt"].encode(),
            step["clock"],
            proof=proof,
            log_keys=log_keys,
            pending=pending,
            answer=own,
        )
        assert (proved is None) == (outcome.code is not None)
        return outcome
    assert step["source"] == "export" and log_keys is not None
    return lf.client_export(client, step["note"], log_keys, step["clock"], proof=proof)


def client(given: dict[str, Any]) -> Any:
    held = lf.Client(entry_of(given["entry"]))
    shown = []
    for step in given["steps"]:
        outcome = after(held, step)
        held = outcome.client
        shown.append(outcome_shown(outcome))
    return {"after": shown}


def stream(given: dict[str, Any]) -> Any:
    count = lf.verify_stream(
        given["note"],
        entry_of(given["entry"]),
        given["org"],
        [
            lf.StreamLeaf(
                served["index"],
                unb64(served["leaf"]),
                served["payload"],
                tuple(unb64(p) for p in served["proof"]),
            )
            for served in given["leaves"]
        ],
        asked=given["asked"],
    )
    return {"leaves": count}


def pulled(client: lf.Client, given: dict[str, Any]) -> lf.Outcome:
    pull = lf.Pull(
        version=given["version"],
        note=given["note"],
        proof=tuple(unb64(p) for p in given["proof"]),
        recalls=document(given, "recalls"),
        receipt=given["receipt"].encode(),
        archive=unb64(given["archive"]),
        digest=given["digest"],
        log_keys=given["log_keys"].encode() if "log_keys" in given else None,
    )
    if "max_age" not in given:
        return lf.verify_pull(client, pull, given["clock"])
    return lf.verify_pull(client, pull, given["clock"], max_age=given["max_age"])


def registry(given: dict[str, Any]) -> Any:
    held = lf.Client(entry_of(given["entry"]))
    if given["kept"] is not None:
        first = lf.client_head(held, given["kept"]["note"], given["kept"]["clock"])
        assert first.code is None
        held = first.client
    outcome = pulled(held, given)
    if outcome.code is not None:
        raise lf.LogRefused(outcome.code, outcome.at)
    return {"K": state_shown(outcome.client)["K"]}


def pulls(given: dict[str, Any]) -> Any:
    held = lf.Client(entry_of(given["entry"]))
    shown = []
    for step in given["steps"]:
        outcome = after(held, step) if "source" in step else pulled(held, step)
        held = outcome.client
        shown.append(outcome_shown(outcome))
    return {"after": shown}


FILES: dict[str, Callable[[dict[str, Any]], Any]] = {
    "canonical": canonical,
    "time": time,
    "leaf": leaf,
    "tree": tree,
    "inclusion": inclusion,
    "consistency": consistency,
    "note": note,
    "keys": keys,
    "answer": answer,
    "receipt": receipt,
    "client": client,
    "stream": stream,
    "registry": registry,
    "pulls": pulls,
}


def directory(folder: Path) -> dict[str, bytes]:
    """An export directory's files by their path in it (§8.2); `expect.json` is the case's."""
    return {
        path.relative_to(folder).as_posix(): path.read_bytes()
        for path in sorted(folder.rglob("*"))
        if path.is_file() and path != folder / "expect.json"
    }
