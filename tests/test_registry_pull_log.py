# SPDX-License-Identifier: Apache-2.0
"""The registry pull trial (ADR-0039 point 10). A signed recording served by HTTP, independent
of the registry implementation. The archive, its publisher, the acceptance and the log are real,
made here with the fixture agent and fresh keys. Replaying a recording needs none of the keys."""

from __future__ import annotations

import base64
import hashlib
import json
import logging
from collections.abc import Callable, Iterator
from contextlib import nullcontext
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from mendari import cli
from mendari import log_format as fmt
from mendari.core import clock
from mendari.core.agent_store import OrgPins
from mendari.core.audit import AuditStore
from mendari.core.origin import MARKER, pulled_record
from mendari.errors import HubError
from mendari.hub import acceptance, archive, yank
from mendari.hub import client as hub
from mendari.hub.client import RegistryClient, fetch, pinned_in, pull
from tests.conftest import postgres_target
from tests.support.registry import TRIAGE

URL = "https://registry.example"
ORIGIN = "registry.example/mendari/registry-log"
SUBJECT = f"{TRIAGE.id}@{TRIAGE.version}"
NS = TRIAGE.id.split("/")[0]
AGENT = f"/v1/agents/{TRIAGE.id}"
VERSION = f"{AGENT}/{TRIAGE.version}"
ARCHIVE = f"{VERSION}/archive"
PUBLISHER = f"/v1/namespaces/{NS}"
KEY = "/v1/registry-key"
KEYS = "/v1/log/keys"
ROOT = "/v1/log/root"
HEAD = "/v1/log/head"
PROOF = "/v1/log/proof/consistency"
RECALLS = "/v1/log/recalls"
RECEIPTS = "/v1/log/receipts"
AGE = "MENDARI_REGISTRY_MAX_HEAD_AGE_S"
TIME = "2026-01-02T03:04:05.000+00:00"
NOW = fmt.ms(TIME) + 86_400_000
ZERO = "0" * 64


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class Recording:
    def __init__(self) -> None:
        self.publisher = Ed25519PrivateKey.generate()
        self.acceptance = Ed25519PrivateKey.generate()
        self.log = Ed25519PrivateKey.generate()
        self.key = fmt.public_of(ORIGIN, self.log)
        self.root = fmt.trust_entry(ORIGIN, "registry", 1, [fmt.key_text(self.key)])
        self.calls: list[str] = []
        self.before: dict[str, Callable[[], Any]] = {}
        self.override: dict[str, Any] = {}
        self.served: dict[str, Any] = {
            KEY: yank.registry_public(self.acceptance),
            PUBLISHER: {
                "keys": [
                    {
                        "key_id": archive.key_id(self.publisher.public_key()),
                        "public_pem": archive.public_pem(self.publisher.public_key()).decode(),
                    }
                ]
            },
            ROOT: {
                "note": fmt.signed(fmt.root_text(ORIGIN, self.key, NOW), ORIGIN, [self.acceptance])
            },
        }
        self.offer(archive.build(TRIAGE, self.publisher))
        self.payload = {
            "agent": TRIAGE.id,
            "version": TRIAGE.version,
            "digest": TRIAGE.digest,
            "archive_sha256": sha(self.served[ARCHIVE]),
            "source_sha256": sha(b"immutable synthetic row"),
        }
        self.entries = [fmt.encoded(fmt.Bridge(ORIGIN, 0, "", ZERO))]
        self.previous = ZERO
        self.add(fmt.AGENT_PUBLISHED, self.payload)
        self.add("agent.accepted", {"agent": TRIAGE.id})
        self.listed: list[fmt.Recall] = []
        self.introductions: list[str] = []
        self.signer = self.log
        self.receipts: dict[tuple[int, int], dict[str, Any]] = {}
        self.record()

    def offer(self, data: bytes, digest: str = TRIAGE.digest) -> None:
        """Make even a different archive and digest agree with the counter-signature."""
        accepted = acceptance.sign(
            agent=TRIAGE.id,
            version=TRIAGE.version,
            digest=digest,
            archive_sha256=sha(data),
            publisher_key_id=archive.key_id(self.publisher.public_key()),
            key=self.acceptance,
        )
        meta = {
            "version": TRIAGE.version,
            "key_id": accepted["publisher_key_id"],
            "digest": digest,
            "archive_sha256": sha(data),
            "published_at": TIME,
            "checked": {"accepted": accepted},
        }
        self.served.update({AGENT: {"latest": meta}, VERSION: meta, ARCHIVE: data})

    def add(self, kind: str, payload: dict[str, str]) -> None:
        index = len(self.entries)
        hashed = fmt.event_hash(self.previous, SUBJECT, kind, json.dumps(payload), TIME)
        leaf = fmt.EventLeaf(
            "registry",
            index,
            TIME,
            NS,
            SUBJECT,
            kind,
            index - 1,
            self.previous,
            hashed,
            bytes([index]) * fmt.NONCE_BYTES,
        )
        self.entries.append(fmt.encoded(leaf))
        self.previous = hashed

    def withdraw(self, cause: str = "yank") -> None:
        self.add(
            fmt.AGENT_YANKED,
            {
                "agent": TRIAGE.id,
                "version": TRIAGE.version,
                "cause": cause,
                "source_sha256": sha(b"withdrawn"),
            },
        )
        self.listed.append(fmt.Recall(SUBJECT, len(self.entries) - 1, self.previous))
        self.record()

    def rotate(self) -> str:
        self.signer = Ed25519PrivateKey.generate()
        text = fmt.introduction_text(
            self.root, len(self.entries) + 1, fmt.public_of(ORIGIN, self.signer), NOW
        )
        note = fmt.signed(text, ORIGIN, [self.log, self.signer])
        self.entries.append(fmt.encoded(fmt.KeyLeaf(note)))
        self.introductions = [note]
        self.record()
        return note

    def record(self, *, size: int | None = None, when: int = NOW) -> str:
        size = size or len(self.entries)
        self.levels = fmt.tree_levels(list(map(fmt.leaf_hash, self.entries)))
        listed = [recall for recall in self.listed if recall.index < size]
        self.head = fmt.Head(
            ORIGIN, size, fmt.root_at(self.levels, size), when, fmt.recalls_hash(listed)
        )
        note = fmt.signed(fmt.head_text(self.head), ORIGIN, [self.signer])
        self.served[KEYS] = {
            "format": fmt.KEYS_FORMAT,
            "origin": ORIGIN,
            "kind": "registry",
            "root": {"from": 1, "keys": [fmt.key_text(self.key)]},
            "introductions": list(self.introductions),
        }
        self.served[HEAD] = {"origin": ORIGIN, "note": note}
        self.served[RECALLS] = {
            "format": fmt.RECALLS_FORMAT,
            "origin": ORIGIN,
            "size": size,
            "recalls": list(map(asdict, listed)),
        }
        self.receipts[size, when] = {
            "format": fmt.RECEIPT_FORMAT,
            "origin": ORIGIN,
            "index": 1,
            "leaf": b64(self.entries[1]),
            "head": note,
            "proof": list(map(b64, fmt.inclusion_proof(self.levels, 1, size))),
            "event": {"payload": json.dumps(self.payload)},
        }
        return note

    def fork(self) -> str:
        self.entries.pop()
        self.add("agent.accepted", {"agent": TRIAGE.id, "changed": "yes"})
        return self.record()

    def handle(self, request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        path = request.url.path
        params = dict(request.url.params)
        self.calls.append(path)
        action = self.before.pop(path, None)
        if action:
            action()
        if path in self.override:
            answer = self.override[path]
        elif path == PROOF:
            assert set(params) == {"from", "to"}
            start, end = int(params["from"]), int(params["to"])
            assert 0 < start < end <= len(self.entries)
            answer = {"proof": list(map(b64, fmt.consistency_proof(self.levels, start, end)))}
        elif path == RECEIPTS:
            assert set(params) == {"version", "size", "time"} and params["version"] == SUBJECT
            answer = self.receipts.get((int(params["size"]), int(params["time"])), 404)
        else:
            assert params == ({"size": str(self.head.size)} if path == RECALLS else {})
            answer = self.served[path]
        if callable(answer):
            return answer()
        if isinstance(answer, int):
            return httpx.Response(answer, json={"detail": "never print a log response"})
        if isinstance(answer, bytes):
            return httpx.Response(200, content=answer)
        return httpx.Response(200, json=answer)

    def client(self, url: str = URL) -> RegistryClient:
        return RegistryClient(url, transport=httpx.MockTransport(self.handle))

    def shipped(self, path: Path, *, signer: Ed25519PrivateKey | None = None) -> Path:
        key = {
            **yank.registry_public(signer or self.acceptance),
            "log": {"origin": ORIGIN, "keys": [fmt.key_text(self.key)]},
        }
        path.write_text(json.dumps({"format": "mendari.registry-keys/2", "keys": [key]}))
        return path


@pytest.fixture
def recorded(monkeypatch: pytest.MonkeyPatch) -> Recording:
    monkeypatch.delenv(AGE, raising=False)
    monkeypatch.setattr(clock, "epoch_ms", lambda: NOW)
    return Recording()


def pins() -> dict[str, Any]:
    return json.loads((hub.config_dir() / "trusted_keys.json").read_text())[URL]


def cached() -> Path:
    return hub.agents_cache() / TRIAGE.id / TRIAGE.version


def test_first_use_then_cache_and_fetch_check_the_actual_bytes(
    recorded: Recording, monkeypatch: pytest.MonkeyPatch
) -> None:
    verified: list[fmt.Pull] = []
    check = fmt.verify_pull

    def checked(state: fmt.Client, data: fmt.Pull, *args: Any, **kwargs: Any) -> fmt.Outcome:
        outcome = check(state, data, *args, **kwargs)
        if outcome.code is None:
            verified.append(data)
        return outcome

    monkeypatch.setattr(fmt, "verify_pull", checked)
    # A legitimate second encoding of exactly the same files. Recreating the archive
    # from the cache would lose this header and fail to bind the bytes actually served.
    different = bytearray(recorded.served[ARCHIVE])
    different[4] ^= 1
    recorded.offer(bytes(different))
    recorded.payload["archive_sha256"] = sha(bytes(different))
    recorded.entries = recorded.entries[:1]
    recorded.previous = ZERO
    recorded.add(fmt.AGENT_PUBLISHED, recorded.payload)
    first = recorded.record()
    with recorded.client() as client:
        assert pull(TRIAGE.id, client).digest == TRIAGE.digest
        assert pulled_record(cached())["accepted"] is True
        assert recorded.calls.index(KEYS) < recorded.calls.index(HEAD)
        assert recorded.calls.index(RECALLS) < recorded.calls.index(RECEIPTS)
        assert ROOT in recorded.calls
        assert pins()["@log"]["note"] == first
        assert pull(SUBJECT, client).digest == TRIAGE.digest
        assert fetch(TRIAGE.id, client).verified.sha256 == sha(bytes(different))
    assert recorded.calls.count(ARCHIVE) == recorded.calls.count(HEAD) == 3
    assert [(item.version, item.archive, item.digest) for item in verified] == [
        (SUBJECT, bytes(different), TRIAGE.digest)
    ] * 3


def test_only_explicit_absence_allows_the_legacy_cache_until_a_log_is_known(
    recorded: Recording, caplog: pytest.LogCaptureFixture
) -> None:
    recorded.override = {KEYS: 404, HEAD: 404}
    with recorded.client() as client, caplog.at_level(logging.WARNING):
        assert pull(TRIAGE.id, client).digest == TRIAGE.digest
        assert pull(SUBJECT, client).digest == TRIAGE.digest
        assert recorded.calls.count(ARCHIVE) == 1
        assert recorded.calls.count(KEYS) == recorded.calls.count(HEAD) == 2
        assert "no log" in caplog.text and "never print" not in caplog.text
        assert "@log" not in pins()
        recorded.override.clear()
        fetch(SUBJECT, client)
        recorded.override = {KEYS: 404, HEAD: 404}
        with pytest.raises(HubError, match="log"):
            pull(TRIAGE.id, client)


@pytest.mark.parametrize(
    "keys, head",
    [(404, 200), (200, 404), (503, 404), (404, 503), (200, 503), (302, 404), (401, 404)],
)
def test_incomplete_or_pending_log_never_falls_back(
    recorded: Recording, keys: int, head: int
) -> None:
    recorded.override = {path: code for path, code in [(KEYS, keys), (HEAD, head)] if code != 200}
    with recorded.client() as client, pytest.raises(HubError, match="log") as error:
        pull(TRIAGE.id, client)
    assert "never print" not in str(error.value)
    assert ARCHIVE not in recorded.calls and not cached().exists()


@pytest.mark.parametrize("cause", ["delete", "yank"])
def test_a_withdrawal_binds_both_clients_even_when_the_listing_hides_it(
    recorded: Recording, cause: str
) -> None:
    with recorded.client() as client:
        pull(SUBJECT, client)
        before = (cached() / MARKER).read_bytes()
        recorded.withdraw(cause)
        recorded.calls.clear()
        for download in (pull, fetch):
            with pytest.raises(HubError, match="recalled"):
                download(SUBJECT, client)
        assert RECEIPTS not in recorded.calls and ARCHIVE not in recorded.calls
        assert (cached() / MARKER).read_bytes() == before
        assert pins()["@log"]["note"] == recorded.served[HEAD]["note"]
        # The older view, quite consistent and within the age limit, hides the withdrawal.
        recorded.record(size=3)
        for _ in range(2):
            with pytest.raises(HubError, match="rolled_back at 3"):
                pull(SUBJECT, client)
        assert recorded.calls.count(PROOF) >= 3
        assert pins()["@log"]["rolled_back"] is True


def test_a_fresh_head_and_a_list_omitting_a_withdrawal_disagree(recorded: Recording) -> None:
    recorded.withdraw()
    recorded.served[RECALLS]["recalls"] = []
    with recorded.client() as client, pytest.raises(HubError, match="recalls at 4"):
        fetch(SUBJECT, client)
    assert pins()["@log"]["note"] == recorded.served[HEAD]["note"]


def test_equivocation_is_sticky_even_before_version_lookup_and_across_url_spellings(
    recorded: Recording, monkeypatch: pytest.MonkeyPatch
) -> None:
    with recorded.client() as client:
        ours = recorded.record()
        fetch(TRIAGE.id, client)
        # A second signed commitment for the same tree, different recalled set.
        other = replace(recorded.head, recalls=b"x" * 32)
        theirs = fmt.signed(fmt.head_text(other), ORIGIN, [recorded.log])
        recorded.served[HEAD]["note"] = theirs
        with pytest.raises(HubError, match="fork at 3"):
            pull(TRIAGE.id, client)
    saved = pins()
    assert saved["@log"]["evidence"]["heads"] == [ours, theirs]
    recorded.calls.clear()
    with recorded.client("https://REGISTRY.example:443/") as client:
        for ref in ("bad", f"{TRIAGE.id}@", "x" * 64 + "/b@1.2.3", "a/b@\u0661.\u0662.\u0663"):
            with pytest.raises(HubError, match="namespace/name"):
                pull(ref, client)
        for bad in (
            "0",
            "-1",
            "299",
            "21601",
            "NaN",
            "inf",
            "5_000",
            "300.5",
            "\uff19\uff19\uff19",
        ):
            monkeypatch.setenv(AGE, bad)
            with pytest.raises(HubError, match=AGE):
                fetch(SUBJECT, client)
        monkeypatch.delenv(AGE)
        for download in (fetch, pull):
            with pytest.raises(HubError, match="fork"):
                download(TRIAGE.id, client)
    assert not recorded.calls and saved == pins()


def test_an_unsigned_bad_proof_can_be_repaired_but_a_proven_fork_is_kept(
    recorded: Recording,
) -> None:
    with recorded.client() as client:
        ours = recorded.record()
        fetch(SUBJECT, client)
        recorded.fork()
        recorded.add("agent.accepted", {"agent": TRIAGE.id})
        theirs = recorded.record()
        proofs: list[list[str]] = [["!"], [b64(b"x" * 32)], []]
        for proof in proofs:
            recorded.override[PROOF] = {"proof": proof}
            with pytest.raises(HubError, match="consistency"):
                fetch(SUBJECT, client)
            assert pins()["@log"]["evidence"] is None
        recorded.override.clear()
        with pytest.raises(HubError, match="fork at 4"):
            fetch(SUBJECT, client)
        evidence = pins()["@log"]["evidence"]
        assert evidence["heads"] == [ours, theirs]
        assert evidence["proof"] == list(map(b64, fmt.consistency_proof(recorded.levels, 3, 4)))


@pytest.mark.parametrize(
    "age,delta,expected",
    [
        (None, -21_600_000, None),
        ("21600", -21_600_001, "stale"),
        ("300", -300_001, "stale"),
        ("300", -300_000, None),
        (None, 600_000, None),
        (None, 600_001, "time"),
    ],
)
def test_clock_bounds(
    recorded: Recording,
    monkeypatch: pytest.MonkeyPatch,
    age: str | None,
    delta: int,
    expected: str | None,
) -> None:
    if age is not None:
        monkeypatch.setenv(AGE, age)
    recorded.record(when=NOW + delta)
    with recorded.client() as client:
        if expected is None:
            assert fetch(SUBJECT, client).accepted
        else:
            with pytest.raises(HubError, match=f"{expected} at 3"):
                pull(SUBJECT, client)
            assert not pins().get("@log", {}).get("note") and not cached().exists()


def test_a_signed_receipt_must_name_this_archive_and_the_digest_computed_here(
    recorded: Recording,
) -> None:
    with recorded.client() as client:
        pull(SUBJECT, client)
        before = (cached() / MARKER).read_bytes()
        replacement = bytearray(recorded.served[ARCHIVE])
        replacement[4] ^= 1  # legal gzip, same files, publisher signature and digest
        recorded.offer(bytes(replacement))
        for download in (pull, fetch):
            with pytest.raises(HubError, match="artifact at 1"):
                download(SUBJECT, client)
        assert (cached() / MARKER).read_bytes() == before
        recorded.offer(bytes(replacement), digest="sha256:" + ZERO)
        with pytest.raises(HubError, match=r"digest|build|artifact"):
            fetch(SUBJECT, client)


def test_log_does_not_replace_a_counter_signature(recorded: Recording) -> None:
    recorded.served[VERSION]["checked"]["accepted"]["signature"] = b64(b"x" * 64)
    with recorded.client() as client, pytest.raises(HubError, match="counter-signature"):
        pull(SUBJECT, client)
    assert ARCHIVE not in recorded.calls


def test_receipt_selects_the_heartbeat_seen_even_when_another_is_available(
    recorded: Recording,
) -> None:
    recorded.before[RECEIPTS] = lambda: recorded.record(when=NOW + 1)
    with recorded.client() as client:
        fetch(SUBJECT, client)
        assert pins()["@log"]["note"] == recorded.receipts[3, NOW]["head"]
        recorded.override[RECEIPTS] = recorded.receipts[3, NOW]
        with pytest.raises(HubError, match="inclusion at 1"):
            pull(SUBJECT, client)
        assert pins()["@log"]["note"] == recorded.receipts[3, NOW + 1]["head"]
        recorded.override[RECEIPTS] = 404
        with pytest.raises(HubError, match="404"):
            fetch(SUBJECT, client)


def test_the_shipped_log_belongs_to_the_presented_acceptance_key(
    recorded: Recording, tmp_path: Path
) -> None:
    shipped = recorded.shipped(tmp_path / "keys.json")
    recorded.override[ROOT] = 404
    with recorded.client() as client:
        assert fetch(SUBJECT, client, registry_keys=shipped).accepted
        assert ROOT not in recorded.calls
    with recorded.client("https://another.example") as client:
        recorded.override.update({KEYS: 404, HEAD: 404})
        with pytest.raises(HubError, match="log"):
            fetch(SUBJECT, client, registry_keys=shipped)
        # A listing of a different acceptance key does not confer trust.
        recorded.shipped(shipped, signer=Ed25519PrivateKey.generate())
        recorded.override = {ROOT: 404}
        with pytest.raises(HubError, match="log"):
            fetch(SUBJECT, client, registry_keys=shipped)
        assert ROOT in recorded.calls


def test_only_an_acceptance_signature_can_introduce_the_root_and_it_cannot_be_replaced(
    recorded: Recording,
) -> None:
    recorded.override[ROOT] = {
        "note": fmt.signed(fmt.root_text(ORIGIN, recorded.key, NOW), ORIGIN, [recorded.log])
    }
    with recorded.client() as client:
        with pytest.raises(HubError, match="missing_signature"):
            fetch(SUBJECT, client)
        recorded.override.clear()
        fetch(SUBJECT, client)
        other = Ed25519PrivateKey.generate()
        recorded.served[ROOT]["note"] = fmt.signed(
            fmt.root_text(ORIGIN, fmt.public_of(ORIGIN, other), NOW), ORIGIN, [recorded.acceptance]
        )
        recorded.signer = other
        recorded.record()
        recorded.served[KEYS]["root"]["keys"] = [fmt.key_text(fmt.public_of(ORIGIN, other))]
        with pytest.raises(HubError, match="keys"):
            pull(TRIAGE.id, client, accept_new_key=True)
        recorded.override[KEY] = 404
        with pytest.raises(HubError, match="publishes none"):
            fetch(SUBJECT, client)


def test_rotation_is_kept_even_if_the_head_never_arrives_and_a_second_history_is_evidence(
    recorded: Recording,
) -> None:
    with recorded.client() as client:
        fetch(SUBJECT, client)
        first = recorded.rotate()
        recorded.override[HEAD] = 503
        with pytest.raises(HubError, match="503"):
            pull(SUBJECT, client)
        assert pins()["@log"]["introductions"] == [first]
        recorded.override.clear()
        rotated = recorded.signer
        recorded.signer = recorded.log
        recorded.introductions.clear()
        recorded.record()  # a shortened list and the retired key
        with pytest.raises(HubError, match="missing_signature at 4"):
            fetch(TRIAGE.id, client)
        recorded.signer = rotated
        recorded.record()
        assert fetch(TRIAGE.id, client).accepted
        recorded.entries.pop()
        second = recorded.rotate()
        with pytest.raises(HubError, match="fork"):
            fetch(SUBJECT, client)
        assert pins()["@log"]["evidence"]["lists"] == [[first], [second]]


@pytest.mark.parametrize("path", [RECALLS, RECEIPTS, ARCHIVE])
def test_an_accepted_head_survives_a_later_http_failure(recorded: Recording, path: str) -> None:
    recorded.override[path] = 503
    with recorded.client() as client:
        with pytest.raises(HubError, match="503"):
            pull(SUBJECT, client)
        assert pins()["@log"]["note"] == recorded.served[HEAD]["note"]
        recorded.override.clear()
        recorded.record(size=2)
        with pytest.raises(HubError, match="rolled_back"):
            fetch(SUBJECT, client)
        assert not cached().exists()


@pytest.mark.parametrize(
    "path, value, code",
    [
        (HEAD, [], "malformed"),
        (HEAD, {"note": 5, "origin": ORIGIN}, "malformed"),
        (HEAD, b'{"note":"never print","note":"twice","origin":"x"}', "malformed"),
        (ROOT, {"note": 2}, "malformed"),
        (KEYS, b"[", "malformed"),
        (RECALLS, b'{ "recalls": "never print" }', "malformed"),
        (RECEIPTS, b'{"format":"never print"}', "malformed"),
        pytest.param(RECEIPTS, b"x" * (fmt.MAX_RECEIPT_BYTES + 1), "too_large", id="oversize"),
    ],
)
def test_untrusted_documents_are_refused_without_echo(
    recorded: Recording,
    path: str,
    value: Any,
    code: str,
) -> None:
    recorded.override[path] = value
    with recorded.client() as client, pytest.raises(HubError, match=code) as problem:
        pull(SUBJECT, client)
    assert "never print" not in str(problem.value)
    assert not cached().exists()


def test_the_log_is_read_with_a_size_and_a_total_time_limit(
    recorded: Recording, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[int] = []
    now = [0.0]

    def parts() -> Iterator[bytes]:
        for n in range(100):
            sent.append(n)
            now[0] += 5
            yield b"x" * 1024

    with recorded.client() as client:
        monkeypatch.setattr(clock, "monotonic", lambda: now[0])
        recorded.override[KEYS] = lambda: httpx.Response(200, content=parts())
        with pytest.raises(HubError, match=r"too_slow|longer than"):
            fetch(SUBJECT, client)
        assert len(sent) == 13
        sent.clear()
        recorded.override.clear()
        recorded.override[RECEIPTS] = lambda: httpx.Response(200, content=parts())
        monkeypatch.setattr(fmt, "MAX_RECEIPT_BYTES", 1024)
        with pytest.raises(HubError, match="too_large"):
            fetch(SUBJECT, client)
        assert len(sent) == 2


@pytest.mark.parametrize("backend", ["cli", "sqlite", "postgres"])
@pytest.mark.parametrize("legacy", [False, True], ids=["same head", "legacy fallback"])
def test_another_client_keeping_a_withdrawal_during_the_last_read_prevents_success(
    recorded: Recording,
    tmp_path: Path,
    backend: str,
    legacy: bool,
) -> None:
    """The losing client must check even a no-op against durable state. A second pull made
    inside the last HTTP read also proves no lock is held over it."""
    org = backend != "cli"
    target = (
        postgres_target() if backend == "postgres" else nullcontext(str(tmp_path / "audit.sqlite"))
    )
    with target as database, AuditStore(database) as store:

        def download() -> None:
            with recorded.client() as client:
                if org:
                    with pinned_in(OrgPins(store, "north", "user:ada")):
                        fetch(SUBJECT, client)
                else:
                    fetch(SUBJECT, client)

        if legacy:
            recorded.override = {KEYS: 404, HEAD: 404}
        else:
            download()

        def concurrent() -> None:
            recorded.override.clear()
            recorded.withdraw()
            with pytest.raises(HubError, match="recalled"):
                download()
            if legacy:
                recorded.override = {KEYS: 404, HEAD: 404}
            else:
                recorded.record(size=3)

        recorded.before[ARCHIVE] = concurrent
        with pytest.raises(HubError, match=r"log|state|rolled_back"):
            download()
        state = OrgPins(store, "north", "user:ada").read()[URL] if org else pins()
        assert state["@log"]["note"] == recorded.receipts[4, NOW]["head"]
        if org:
            assert not (hub.config_dir() / "trusted_keys.json").exists()
            with recorded.client() as client, pinned_in(OrgPins(store, "south", "user:ada")):
                assert fetch(SUBJECT, client).accepted


def test_cli_reports_the_refusal_and_never_marks_the_agent(
    recorded: Recording, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    recorded.record(when=NOW - fmt.MAX_HEAD_AGE_MS - 1)
    monkeypatch.setattr(cli, "_registry_client", lambda _: recorded.client())
    assert cli.main(["pull", SUBJECT]) != 0
    assert "stale at 3" in capsys.readouterr().err
    assert not cached().exists()


def test_a_racing_heartbeat_cannot_erase_evidence_seen_only_once(recorded: Recording) -> None:
    """The other pull advances K between the read of the pins and the fork's write.
    Retain K *and* the evidence. A fresh read alone would get the honest history."""
    with recorded.client() as client:
        ours = recorded.record()
        fetch(SUBJECT, client)
        original = recorded.entries.copy()
        theirs = recorded.fork()
        recorded.entries = original
        newer = recorded.record(when=NOW + 1)

        def advance() -> None:
            with recorded.client() as other:
                fetch(SUBJECT, other)
            recorded.override[HEAD] = once

        def once() -> httpx.Response:
            recorded.override.pop(HEAD)
            return httpx.Response(200, json={"origin": ORIGIN, "note": theirs})

        recorded.before[HEAD] = advance
        with pytest.raises(HubError, match="fork"):
            pull(SUBJECT, client)
        assert pins()["@log"]["note"] == newer
        assert pins()["@log"]["evidence"]["heads"] == [ours, theirs]
        recorded.calls.clear()
        with pytest.raises(HubError, match="fork"):
            fetch(TRIAGE.id, client)
        assert recorded.calls == []


def test_an_unsigned_log_or_a_changed_shipped_root_cannot_reset_trust(
    recorded: Recording, tmp_path: Path
) -> None:
    with recorded.client() as client:
        recorded.override[KEY] = 404
        with pytest.raises(HubError, match="log"):
            fetch(SUBJECT, client)
        recorded.override.clear()
        fetch(SUBJECT, client)
        before = pins()
        recorded.key = fmt.public_of(ORIGIN, Ed25519PrivateKey.generate())
        shipped = recorded.shipped(tmp_path / "changed.json")
        with pytest.raises(HubError, match="root"):
            pull(SUBJECT, client, registry_keys=shipped)
        assert pins() == before


def test_signed_bad_heartbeat_cannot_follow_a_kept_head(recorded: Recording) -> None:
    with recorded.client() as client:
        fetch(SUBJECT, client)
        before = pins()
        recorded.served[HEAD]["origin"] = "another"
        with pytest.raises(HubError, match="origin"):
            fetch(SUBJECT, client)
        recorded.served[HEAD]["origin"] = ORIGIN
        note = recorded.served[HEAD]["note"]
        recorded.served[HEAD]["note"] = note.replace(f"time {NOW}", f"time {NOW + 1}")
        with pytest.raises(HubError, match="signature at 3"):
            pull(TRIAGE.id, client)
        assert before == pins()


def test_a_legacy_unsigned_pull_cannot_race_the_first_acceptance_key(recorded: Recording) -> None:
    recorded.override.update({HEAD: 404, KEYS: 404, KEY: 404})

    def first() -> None:
        recorded.override.pop(KEY)
        with recorded.client() as client:
            fetch(SUBJECT, client)
        recorded.override[KEY] = 404

    recorded.before[ARCHIVE] = first
    with recorded.client() as client, pytest.raises(HubError, match="publishes none"):
        pull(SUBJECT, client)
    assert not cached().exists()


def test_a_bad_state_never_downgrades_to_first_use(recorded: Recording) -> None:
    with recorded.client() as client:
        fetch(SUBJECT, client)
        good = pins()
        recorded.calls.clear()
        path = hub.config_dir() / "trusted_keys.json"
        log = good["@log"]
        for bad in (
            None,
            {},
            {"note": "damaged"},
            {**log, "note": None},
            {**log, "rolled_back": "no"},
            {**log, "uncovered": []},
            {**log, "introductions": [{}]},
            {**log, "other": True},
            {**log, "note": log["note"].replace(f"time {NOW}", f"time {NOW + 1}")},
        ):
            path.write_text(json.dumps({URL: {**good, "@log": bad}}))
            with pytest.raises(HubError, match="state"):
                pull(SUBJECT, client)
        path.write_text(
            '{"https://registry.example":' + json.dumps(good) + ',"https://registry.example":{}}'
        )
        with pytest.raises(HubError, match="cannot be read"):
            fetch(SUBJECT, client)
        assert not recorded.calls


@pytest.mark.parametrize(
    "answer",
    [
        [],
        {"keys": 5},
        {"keys": [None]},
        {"keys": [{"public_pem": 7, "key_id": {}}]},
        {"keys": [{"key_id": "no pem"}]},
    ],
)
def test_hostile_namespace_documents_fail_closed(recorded: Recording, answer: Any) -> None:
    recorded.override[PUBLISHER] = answer
    with recorded.client() as client, pytest.raises(HubError):
        fetch(SUBJECT, client)
    assert ARCHIVE not in recorded.calls


@pytest.mark.parametrize("error", [httpx.ReadTimeout, httpx.ConnectError])
def test_log_network_failures_have_no_fallback_or_response_text(
    recorded: Recording,
    error: type[httpx.HTTPError],
) -> None:
    def fail() -> None:
        raise error("never print")

    recorded.before[RECALLS] = fail
    with recorded.client() as client, pytest.raises(HubError, match="log") as refused:
        fetch(SUBJECT, client)
    assert "never print" not in str(refused.value)
    assert pins()["@log"]["note"] == recorded.served[HEAD]["note"]


def test_log_proof_has_a_cap_and_every_member_is_a_hash(recorded: Recording) -> None:
    with recorded.client() as client:
        fetch(SUBJECT, client)
        recorded.add("agent.accepted", {"agent": TRIAGE.id})
        recorded.record()
        for malformed in (b"{", {"proof": [b64(b"short")]}, {"proof": "wrong"}, {"proof": [2]}):
            recorded.override[PROOF] = malformed
            with pytest.raises(HubError, match="consistency"):
                pull(SUBJECT, client)
        recorded.override[PROOF] = {"proof": ["!"] * 65}
        with pytest.raises(HubError, match="too_large at 4"):
            fetch(SUBJECT, client)
        recorded.override.clear()
        assert fetch(SUBJECT, client).accepted
        recorded.add("agent.accepted", {"agent": TRIAGE.id})
        recorded.record()
        assert fetch(SUBJECT, client).accepted
        assert pins()["@log"]["uncovered"] == [[3, NOW], [5, NOW]]


def test_the_last_check_rejects_a_head_that_aged_during_the_download(
    recorded: Recording, monkeypatch: pytest.MonkeyPatch
) -> None:
    def later() -> None:
        monkeypatch.setattr(clock, "epoch_ms", lambda: NOW + fmt.MAX_HEAD_AGE_MS + 1)

    recorded.before[ARCHIVE] = later
    with recorded.client() as client, pytest.raises(HubError, match="stale at 3"):
        pull(SUBJECT, client)
    assert not cached().exists()
    assert pins()["@log"]["note"] == recorded.served[HEAD]["note"]


def test_concurrent_first_heads_are_compared_before_retrying_the_network(
    recorded: Recording,
) -> None:
    """A second client saw another root at our very first size. A network retry by itself
    would lose the only response with the conflicting root."""
    ours = recorded.record()
    original = recorded.entries.copy()
    theirs = recorded.fork()
    recorded.entries = original
    recorded.record()

    def first() -> None:
        with recorded.client() as other:
            fetch(SUBJECT, other)
        recorded.override[HEAD] = once

    def once() -> httpx.Response:
        recorded.override.pop(HEAD)
        return httpx.Response(200, json={"origin": ORIGIN, "note": theirs})

    recorded.before[HEAD] = first
    with recorded.client() as client, pytest.raises(HubError, match="fork"):
        fetch(SUBJECT, client)
    assert pins()["@log"]["evidence"]["heads"] == [ours, theirs]


def test_a_racing_rotation_cannot_hide_two_signed_introductions(recorded: Recording) -> None:
    with recorded.client() as client:
        fetch(SUBJECT, client)
        theirs = recorded.rotate()
        alternate = recorded.served[KEYS]
        recorded.entries.pop()
        ours = recorded.rotate()

        def race() -> None:
            with recorded.client() as other:
                fetch(SUBJECT, other)
            recorded.override[KEYS] = once

        def once() -> httpx.Response:
            recorded.override.pop(KEYS)
            return httpx.Response(200, json=alternate)

        recorded.before[KEYS] = race
        with pytest.raises(HubError, match="fork"):
            fetch(SUBJECT, client)
        assert pins()["@log"]["evidence"]["lists"] == [[ours], [theirs]]


def test_a_new_publisher_pin_does_not_overwrite_another_pulls_log(
    recorded: Recording, monkeypatch: pytest.MonkeyPatch
) -> None:
    with recorded.client() as client:
        fetch(SUBJECT, client)
        extra = Ed25519PrivateKey.generate().public_key()
        recorded.served[PUBLISHER]["keys"].append(
            {"key_id": archive.key_id(extra), "public_pem": archive.public_pem(extra).decode()}
        )
        write = hub._compare_pins

        def while_writing(url: str, old: Any, changes: Any) -> bool:
            if NS in changes:
                recorded.withdraw()
                with recorded.client() as other, pytest.raises(HubError, match="recalled"):
                    fetch(SUBJECT, other)
            return write(url, old, changes)

        monkeypatch.setattr(hub, "_compare_pins", while_writing)
        with pytest.raises(HubError, match="recalled"):
            fetch(SUBJECT, client, accept_new_key=True)
        assert pins()["@log"]["note"] == recorded.served[HEAD]["note"]
        assert archive.key_id(extra) in pins()[NS]


def test_a_legacy_cache_hit_rechecks_absence_before_marking_it(recorded: Recording) -> None:
    recorded.override = {KEYS: 404, HEAD: 404}
    with recorded.client() as client:
        pull(SUBJECT, client)
        before = (cached() / MARKER).read_bytes()

        def first() -> None:
            recorded.override.clear()
            recorded.withdraw()
            with recorded.client() as other, pytest.raises(HubError, match="recalled"):
                fetch(SUBJECT, other)
            recorded.override = {KEYS: 404, HEAD: 404}

        recorded.before[HEAD] = first
        with pytest.raises(HubError, match="log"):
            pull(SUBJECT, client)
        assert (cached() / MARKER).read_bytes() == before


def test_a_locked_or_unwritable_file_cannot_lose_the_saved_head(
    recorded: Recording,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with recorded.client() as client:
        fetch(SUBJECT, client)
        previous = pins()
        path = hub.config_dir() / "trusted_keys.json"
        monkeypatch.setattr(hub, "_PIN_WAIT_S", 0)
        with hub._pin_lock(path), pytest.raises(HubError, match="locked"):
            fetch(SUBJECT, client)

        def full(*args: Any) -> None:
            raise OSError("no space left")

        recorded.record(when=NOW + 1)
        monkeypatch.setattr(hub, "_write_private", full)
        with pytest.raises(HubError, match="saved"):
            fetch(SUBJECT, client)
        assert previous == pins()


def test_changed_pins_are_retried_a_bounded_number_of_times(
    recorded: Recording,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with recorded.client() as client:
        fetch(SUBJECT, client)
        recorded.calls.clear()
        monkeypatch.setattr(hub, "_compare_pins", lambda *_: False)
        with pytest.raises(HubError, match="changed repeatedly"):
            fetch(SUBJECT, client)
        assert recorded.calls.count(HEAD) == hub._PULL_TRIES


def test_logged_metadata_cannot_resurrect_a_recalled_version(recorded: Recording) -> None:
    recorded.served[VERSION]["yank"] = {"reason": "withdrawn"}
    with recorded.client() as client, pytest.raises(HubError, match="recalled"):
        pull(SUBJECT, client)
    assert ARCHIVE not in recorded.calls


def test_no_unbounded_decompression_or_duplicate_member_in_metadata(
    recorded: Recording,
) -> None:
    recorded.override[KEYS] = lambda: httpx.Response(
        200, headers={"content-encoding": "gzip"}, content=iter([b"never inflate"])
    )
    with recorded.client() as client:
        with pytest.raises(HubError, match="encoding"):
            fetch(SUBJECT, client)
        recorded.override.clear()
        recorded.override[VERSION] = (
            b'{"digest":"another",' + json.dumps(recorded.served[VERSION]).encode()[1:]
        )
        with pytest.raises(HubError, match="JSON"):
            pull(SUBJECT, client)
    assert not cached().exists()


def test_the_published_digest_is_not_taken_from_the_counter_signature(recorded: Recording) -> None:
    wrong = "sha256:" + ZERO
    recorded.offer(recorded.served[ARCHIVE], digest=wrong)
    recorded.payload["digest"] = wrong
    recorded.entries = recorded.entries[:1]
    recorded.previous = ZERO
    recorded.add(fmt.AGENT_PUBLISHED, recorded.payload)
    recorded.record()
    with recorded.client() as client, pytest.raises(HubError, match="artifact at 1"):
        fetch(SUBJECT, client)


def test_another_download_with_the_same_signed_files_is_an_artifact_error(
    recorded: Recording,
) -> None:
    replacement = bytearray(recorded.served[ARCHIVE])
    replacement[4] ^= 1
    recorded.override[ARCHIVE] = bytes(replacement)
    with recorded.client() as client, pytest.raises(HubError, match="artifact at 1"):
        pull(SUBJECT, client)
    assert not cached().exists()


def test_a_false_publication_receipt_preempts_a_failing_archive_endpoint(
    recorded: Recording,
) -> None:
    receipt = recorded.receipts[3, NOW]
    receipt["event"] = {"payload": "{}"}
    recorded.override[ARCHIVE] = 503
    with recorded.client() as client, pytest.raises(HubError, match="event_hash at 1"):
        fetch(SUBJECT, client)
    assert ARCHIVE not in recorded.calls
    assert pins()["@log"]["note"] == receipt["head"]


def test_an_organization_does_not_read_a_broken_pin_as_a_new_log(store: AuditStore) -> None:
    held = OrgPins(store, "north", "user:test")
    held.write({URL: {"@log": {"note": "to be corrupted"}}})
    with store._db.session(exclusive=True) as db:
        db.all("UPDATE store_pins SET value = ? WHERE name = '@log'", ('{"note":',))
    with pytest.raises(HubError, match="cannot be read"):
        held.read()


def test_only_a_confirmed_deletion_can_purge_a_logged_cache_entry(recorded: Recording) -> None:
    """A listing alone is unsigned. A signed withdrawal plus an explicit deletion removes
    the cached copy as before. An uncorroborated deletion must not remove anything."""
    with recorded.client() as client:
        pull(SUBJECT, client)
        recorded.served[VERSION]["deleted"] = {"reason": "removed"}
        with pytest.raises(HubError, match="deleted"):
            pull(SUBJECT, client)
        assert cached().exists()
        recorded.withdraw("delete")
        with pytest.raises(HubError, match="recalled"):
            pull(SUBJECT, client)
        assert not cached().exists()
        assert pins()["@log"]["note"] == recorded.served[HEAD]["note"]


def test_a_logged_deletion_never_purges_another_registrys_cache(recorded: Recording) -> None:
    with recorded.client("https://elsewhere.example") as other:
        pull(SUBJECT, other)
    recorded.served[VERSION]["deleted"] = {"reason": "removed"}
    recorded.withdraw("delete")
    with recorded.client() as client, pytest.raises(HubError, match="recalled"):
        pull(SUBJECT, client)
    assert cached().exists()


def test_a_receipt_without_the_event_cannot_authorize_an_archive(recorded: Recording) -> None:
    del recorded.receipts[3, NOW]["event"]
    with recorded.client() as client, pytest.raises(HubError, match="malformed"):
        pull(SUBJECT, client)
    assert PUBLISHER not in recorded.calls and ARCHIVE not in recorded.calls


def test_the_log_cannot_override_the_accepted_bytes_or_digest(recorded: Recording) -> None:
    with recorded.client() as client:
        original = recorded.served[ARCHIVE]
        replacement = bytearray(original)
        replacement[4] ^= 1
        recorded.offer(bytes(replacement))
        recorded.override[ARCHIVE] = original  # only the receipt agrees
        with pytest.raises(HubError, match="not the one the registry recorded"):
            fetch(SUBJECT, client)
        recorded.offer(original, "sha256:" + ZERO)
        with pytest.raises(HubError, match="not the build the registry counter-signed"):
            fetch(SUBJECT, client)


def test_corrupt_key_pins_are_never_trusted_on_first_use(recorded: Recording) -> None:
    with recorded.client() as client:
        fetch(SUBJECT, client)
        good = pins()
        for name in ("@registry", NS):
            path = hub.config_dir() / "trusted_keys.json"
            path.write_text(json.dumps({URL: {**good, name: None}}))
            with pytest.raises(HubError, match="cannot be read"):
                fetch(SUBJECT, client)


def test_a_request_too_slow_even_to_send_the_headers_is_refused(
    recorded: Recording,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [0.0]

    def slow() -> None:
        now[0] = hub.TIMEOUT + 1

    recorded.before[KEYS] = slow
    monkeypatch.setattr(clock, "monotonic", lambda: now[0])
    with recorded.client() as client, pytest.raises(HubError, match="took longer"):
        fetch(SUBJECT, client)
    assert HEAD not in recorded.calls
