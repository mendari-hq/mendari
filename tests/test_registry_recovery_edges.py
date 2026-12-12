# SPDX-License-Identifier: Apache-2.0
"""Registry pin recovery, competing pulls and publication of a verified cache entry."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from mendari import load_agent
from mendari import log_format as fmt
from mendari.core.origin import MARKER, pulled_record
from mendari.errors import HubError
from mendari.hub import client as hub
from mendari.hub import pull_log
from mendari.hub.client import fetch, pull
from tests.support.registry import TRIAGE
from tests.test_registry_pull_log import (
    ARCHIVE,
    HEAD,
    KEY,
    KEYS,
    NOW,
    OTHER,
    PROOF,
    PUBLISHER,
    RECALLS,
    ROOT,
    SUBJECT,
    URL,
    VERSION,
    ZERO,
    Recording,
    cached,
    pins,
)
from tests.test_registry_pull_log import (
    alternate as alternate,
)
from tests.test_registry_pull_log import (
    recorded as recorded,
)


def _pending(state: dict[str, Any], proof: tuple[bytes, ...] = ()) -> dict[str, Any]:
    """Bind the exact two snapshots so a failed checksum cannot mask a bad transition."""
    return pull_log.prepared(URL, pins().get("@log"), pull_log.LogChange(state, proof))


def _refused(recorded: Recording, journal: dict[str, Any]) -> None:
    path = hub._pins_path()
    marker = hub._pin_checkpoint(path, URL)
    original = path.read_bytes()
    marker.write_text(json.dumps(journal))
    interrupted = marker.read_bytes()
    recorded.calls.clear()
    with recorded.client() as client, pytest.raises(HubError, match="pinned state"):
        fetch(SUBJECT, client)
    assert recorded.calls == []
    assert path.read_bytes() == original and marker.read_bytes() == interrupted


def test_a_bad_reference_leaves_recovery_for_the_next_valid_pull(recorded: Recording) -> None:
    with recorded.client() as client:
        fetch(SUBJECT, client)
        previous = pins()["@log"]
        successor = {**previous, "note": recorded.record(when=NOW + 1)}
        marker = hub._pin_checkpoint(hub._pins_path(), URL)
        journal = _pending(successor)
        marker.write_text(json.dumps(journal))
        recorded.calls.clear()
        oversized = SUBJECT + "+" + "x" * 200
        with pytest.raises(HubError, match="namespace/name") as error:
            pull(oversized, client)
        assert oversized not in str(error.value) and not recorded.calls
        assert pins()["@log"] == previous and json.loads(marker.read_bytes()) == journal
        # Only the journal has the newer heartbeat. A retry may see the old one again.
        recorded.record(when=NOW)
        assert pull(SUBJECT, client).digest == TRIAGE.digest
        assert pins()["@log"] == successor and "pending" not in json.loads(marker.read_bytes())


def test_an_evaluation_lookup_is_confined_to_its_version(recorded: Recording) -> None:
    namespace, name = TRIAGE.id.split("/")
    path = f"{VERSION}/evaluations/{ZERO}"
    recorded.override[path] = 404
    with recorded.client() as client:
        with pytest.raises(HubError, match="namespace/name"):
            client.evaluation_url(namespace, "../other")
        with pytest.raises(HubError, match="namespace/name@version"):
            client.evaluation_record(namespace, name, "../other", ZERO)
        for invalid in (ZERO[:-1], ZERO[:-1] + "/"):
            with pytest.raises(HubError, match="64 hex digits"):
                client.evaluation_record(namespace, name, TRIAGE.version, invalid)
        assert not recorded.calls
        with pytest.raises(HubError) as missing:
            client.evaluation_record(namespace, name, TRIAGE.version, ZERO)
        assert missing.value.status == 404 and recorded.calls == [path]


def test_an_interrupted_first_head_recovers_before_the_next_request(
    recorded: Recording, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = hub._pins_path()
    marker = hub._pin_checkpoint(path, URL)
    replace = os.replace

    def full(source: str, destination: Path) -> None:
        if destination == path:
            raise OSError("no space for the pins")
        replace(source, destination)

    recorded.withdraw()
    with recorded.client() as client:
        recorded.override[HEAD] = 503
        with pytest.raises(HubError, match="503"):
            fetch(SUBJECT, client)
        root = pins()
        assert not root["@log"]["note"]
        recorded.override.clear()
        with monkeypatch.context() as patch:
            patch.setattr(os, "replace", full)
            with pytest.raises(HubError, match="cannot be locked or saved"):
                fetch(SUBJECT, client)
            journal = marker.read_bytes()
            pending = json.loads(journal)["pending"]
            assert pending["state"]["note"] == recorded.served[HEAD]["note"]
            assert pending["proof"] == []
            recorded.calls.clear()
            # The disk is still full on restart. Leave both files available for another try.
            with pytest.raises(HubError, match="cannot be locked or saved"):
                fetch(SUBJECT, client)
            assert not recorded.calls and pins() == root and marker.read_bytes() == journal
            assert not list(path.parent.glob(f".{path.name}.*"))

        recorded.override[KEYS] = 503
        with pytest.raises(HubError, match="503"):
            fetch(SUBJECT, client)
        assert pins()["@log"] == pending["state"]
        assert json.loads(marker.read_bytes()) == pull_log.checkpoint(URL, pending["state"])
        with pytest.raises(HubError, match="withdrawal list is unavailable"):
            pull_log.withdrawn(pins()["@log"], SUBJECT, None)
        recorded.override.clear()
        with pytest.raises(pull_log.Withdrawn):
            fetch(SUBJECT, client)
        assert pull_log.withdrawn(pins()["@log"], SUBJECT, None)
        assert ARCHIVE not in recorded.calls


@pytest.mark.parametrize("previous", ["legacy", "root only"])
def test_a_first_head_needs_a_kept_root_and_no_consistency_proof(
    recorded: Recording, previous: str
) -> None:
    with recorded.client() as client:
        fetch(SUBJECT, client)
    first = pins()["@log"]
    # The same signed head, presented before its root or with a proof from a missing head.
    prior = pins()
    proof: tuple[bytes, ...] = ()
    if previous == "legacy":
        del prior["@log"]
    else:
        prior["@log"].update(note="", uncovered=[])
        proof = (recorded.head.root,)
    hub._write_private(hub._pins_path(), {URL: prior})
    _refused(recorded, _pending(first, proof))


def test_an_ordinary_pin_write_cannot_undo_a_committed_withdrawal(recorded: Recording) -> None:
    with recorded.client() as client:
        fetch(SUBJECT, client)
        stale = pins()["@log"]
        recorded.withdraw()
        with pytest.raises(pull_log.Withdrawn):
            fetch(SUBJECT, client)
    committed = pins()
    # A writer of ordinary keys must compare its snapshot. Even a fresh snapshot gives
    # it no authority to replace the log without the verified transition and journal.
    with pytest.raises(HubError, match="changed during verification"):
        hub._pin(URL, "@log", stale, stale)
    with pytest.raises(HubError, match="verified pin update"):
        hub._pin(URL, "@log", committed["@log"], stale)
    assert pins() == committed
    assert pull_log.withdrawn(pins()["@log"], SUBJECT, None)


@pytest.mark.parametrize("change", ["older time", "smaller tree", "clear rollback"])
def test_a_pending_update_cannot_move_the_kept_head_back(recorded: Recording, change: str) -> None:
    with recorded.client() as client:
        fetch(SUBJECT, client)
        candidate = pins()["@log"]
        if change == "older time":
            candidate["note"] = recorded.record(when=NOW - 1)
        elif change == "smaller tree":
            candidate["note"] = recorded.record(size=2, when=NOW + 1)
            candidate["uncovered"] = [[2, NOW]]
        else:
            recorded.record(size=2)
            with pytest.raises(HubError, match="rolled_back"):
                fetch(SUBJECT, client)
            assert pins()["@log"]["rolled_back"]
    _refused(recorded, _pending(candidate))


@pytest.mark.parametrize("grow", [False, True])
def test_recovery_cannot_skip_an_outstanding_withdrawal_commitment(
    recorded: Recording, grow: bool
) -> None:
    recorded.withdraw()
    recorded.override[RECALLS] = 503
    with recorded.client() as client, pytest.raises(HubError, match="503"):
        fetch(SUBJECT, client)
    candidate = pins()["@log"]
    assert "withdrawals" not in candidate
    size = recorded.head.size
    # A signed note drops the commitment, either on a heartbeat or with a valid extension.
    recorded.listed.clear()
    if grow:
        recorded.add("agent.accepted", {"agent": TRIAGE.id})
        candidate["uncovered"].append([size + 1, NOW])
    candidate["note"] = recorded.record(when=NOW + 1)
    proof = tuple(fmt.consistency_proof(recorded.levels, size, size + 1)) if grow else ()
    _refused(recorded, _pending(candidate, proof))


@pytest.mark.parametrize(
    "damage",
    ["lost list", "signature", "event", "entries", "introductions", "uncovered", "extra field"],
)
def test_recovery_rechecks_the_signed_state_and_preserves_a_committed_withdrawal(
    recorded: Recording, damage: str
) -> None:
    recorded.withdraw()
    with recorded.client() as client, pytest.raises(pull_log.Withdrawn):
        fetch(SUBJECT, client)
    candidate = pins()["@log"]
    candidate["note"] = recorded.record(when=NOW + 1)
    known = candidate["withdrawals"]
    if damage == "lost list":
        del candidate["withdrawals"]
    elif damage == "signature":
        known["note"] = known["note"].replace(f"time {NOW}", f"time {NOW + 1}")
    elif damage == "event":
        known["entries"][0][1] = ZERO
    elif damage == "entries":
        known["entries"] = dict(known["entries"])
    elif damage == "introductions":
        candidate["introductions"] = {}
    elif damage == "uncovered":
        candidate["uncovered"] = []
    else:
        candidate["unexpected"] = True
    _refused(recorded, _pending(candidate))
    assert pull_log.withdrawn(pins()["@log"], SUBJECT, None)


@pytest.mark.parametrize("damage", ["missing state", "changed proof"])
def test_an_interrupted_update_must_bind_the_state_and_proof(
    recorded: Recording, damage: str
) -> None:
    with recorded.client() as client:
        fetch(SUBJECT, client)
        previous = pins()["@log"]
        recorded.record(when=NOW + 1)
        fetch(SUBJECT, client)
    # The pin itself was replaced. Even finishing just the checkpoint requires the binding.
    journal = pull_log.prepared(URL, previous, pull_log.LogChange(pins()["@log"], ()))
    if damage == "missing state":
        journal["pending"]["state"] = None
    else:
        journal["pending"]["proof"] = [ZERO]
    _refused(recorded, journal)


def test_only_an_absent_checkpoint_allows_first_use() -> None:
    assert pull_log.recover(URL, {}, None, locked=True) is None
    with pytest.raises(HubError, match="pinned state"):
        pull_log.recover(URL, {}, [], locked=True)


@pytest.mark.parametrize("damage", ["oversize", "grew", "non-object", "invalid pin encoding"])
def test_unreadable_machine_state_stops_a_pull_before_any_request(
    recorded: Recording, monkeypatch: pytest.MonkeyPatch, damage: str
) -> None:
    path = hub._pins_path()
    marker = hub._pin_checkpoint(path, URL)
    with recorded.client() as client:
        if damage == "non-object":
            # Without an existing log pin, mistaking JSON null for a missing file would
            # silently permit first use.
            recorded.override.update({KEYS: 404, HEAD: 404})
        fetch(SUBJECT, client)
        if damage == "oversize":
            monkeypatch.setattr(hub, "_OFFLINE_PIN_BYTES", marker.stat().st_size - 1)
        elif damage == "grew":
            # A valid JSON document even if a reader overlooks the change in size.
            stat = marker.stat()
            fstat = os.fstat

            def append(fd: int) -> os.stat_result:
                info = fstat(fd)
                if os.path.samestat(info, stat):
                    with marker.open("ab") as stream:
                        stream.write(b" ")
                return info

            monkeypatch.setattr(os, "fstat", append)
        elif damage == "non-object":
            assert "@log" not in pins()
            marker.write_text("null")
        else:
            path.write_bytes(b"\xff")
        before = path.read_bytes()
        recorded.calls.clear()
        with pytest.raises(HubError, match="cannot be read"):
            pull(SUBJECT, client)
        assert not recorded.calls and path.read_bytes() == before
        assert not cached().exists()


def test_a_losing_first_pull_cannot_switch_to_a_different_log_root(
    recorded: Recording, alternate: Recording, tmp_path: Path
) -> None:
    def first() -> None:
        with alternate.client() as client:
            fetch(SUBJECT, client, registry_keys=alternate.shipped(tmp_path / "keys.json"))

    recorded.before[ROOT] = first
    with recorded.client() as client, pytest.raises(HubError, match="pinned root changed"):
        pull(SUBJECT, client)
    assert recorded.calls[-1] == ROOT
    assert pins()["@log"]["note"] == alternate.served[HEAD]["note"]
    assert not cached().exists()


def test_a_bad_proof_on_resume_cannot_overwrite_a_concurrent_withdrawal(
    recorded: Recording,
) -> None:
    original = recorded.served[HEAD]

    def withdraw_first() -> None:
        recorded.withdraw()
        with recorded.client() as other, pytest.raises(pull_log.Withdrawn):
            fetch(SUBJECT, other)
        recorded.override[HEAD] = original
        recorded.override[PROOF] = {"proof": ["invalid"]}

    recorded.before[HEAD] = withdraw_first
    with recorded.client() as client:
        with pytest.raises(HubError, match="registry log refused: consistency"):
            pull(SUBJECT, client)
        assert recorded.calls[-1] == PROOF
        assert pull_log.withdrawn(pins()["@log"], SUBJECT, None)
        recorded.override.clear()
        with pytest.raises(pull_log.Withdrawn):
            pull(SUBJECT, client)
        assert ARCHIVE not in recorded.calls and not cached().exists()


def test_failed_staged_marker_write_discards_only_the_incoming_build(
    recorded: Recording, alternate: Recording, monkeypatch: pytest.MonkeyPatch
) -> None:
    with recorded.client() as client:
        pull(SUBJECT, client)
    target = cached()
    previous = pulled_record(target)
    siblings = set(target.parent.iterdir())
    replace = os.replace
    staged: list[Path] = []

    def refuse_marker(source: str, destination: Path) -> None:
        if Path(destination).name == MARKER:
            staged.append(destination.parent)
            assert json.loads(Path(source).read_bytes())["registry"] == OTHER
            assert destination.parent != target and pulled_record(target) == previous
            raise OSError("staged marker cannot be published")
        replace(source, destination)

    with alternate.client(OTHER) as client:
        with monkeypatch.context() as patch:
            patch.setattr(os, "replace", refuse_marker)
            with pytest.raises(HubError, match="cache entry"):
                pull(SUBJECT, client)
        assert len(staged) == 1 and not staged[0].exists()
        assert set(target.parent.iterdir()) == siblings
        assert pulled_record(target) == previous
        assert load_agent(target, origin="hub").digest == TRIAGE.digest
        assert pull(SUBJECT, client).digest == alternate.payload["digest"]
        assert pulled_record(target)["registry"] == OTHER
        assert set(target.parent.iterdir()) == siblings


def test_a_second_trusted_publisher_cannot_stand_in_for_the_archive_signer(
    recorded: Recording, alternate: Recording
) -> None:
    recorded.served[PUBLISHER]["keys"].extend(alternate.served[PUBLISHER]["keys"])
    signer = recorded.publisher
    recorded.publisher = alternate.publisher
    recorded.offer(recorded.served[ARCHIVE])
    with recorded.client() as client:
        with pytest.raises(HubError, match="not signed by the key the registry counter-signed"):
            pull(SUBJECT, client)
        assert not cached().exists()
        recorded.publisher = signer
        recorded.offer(recorded.served[ARCHIVE])
        assert pull(SUBJECT, client).digest == TRIAGE.digest


def test_registry_recall_details_cannot_clear_the_signed_withdrawal(recorded: Recording) -> None:
    with recorded.client("https://[2001:DB8::1]:443/") as client:
        agent = pull(SUBJECT, client)
    assert agent.pulled["registry"] == "https://[2001:db8::1]:443"
    recorded.withdraw()
    with recorded.client("https://[2001:db8::1]") as client:
        with pytest.raises(pull_log.Withdrawn):
            fetch(SUBJECT, client)
        assert hub.withdrawn(agent, agent.pulled)
        invalid = {**agent.pulled, "registry": "https://[2001:db8::1]:bad"}
        with pytest.raises(HubError, match="pinned state"):
            hub.withdrawn(agent, invalid)
        meta = {"yank": recorded.yank_record("registry")}
        shown = hub.recall_of(meta, client, agent)
        assert shown and shown["verified"] and shown["signer"] == "registry"
        recorded.override[KEY] = {**recorded.served[KEY], "public_key": "invalid"}
        shown = hub.recall_of(meta, client, agent)
        assert shown and not shown["verified"] and "does not trust" in shown["problem"]
        deleted = hub.recall_of({"deleted": {"reason": "removed"}}, client, agent)
        assert deleted and deleted["deleted"] and not deleted["verified"]
        assert deleted["severity"] == "critical" and deleted["reason"] == "removed"
        assert agent.pulled["yank"] is None and hub.withdrawn(agent, agent.pulled)
