# SPDX-License-Identifier: Apache-2.0
"""An approved agent must still respect its own registry's signed withdrawals offline."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mendari import Decision, load_agent
from mendari import log_format as fmt
from mendari.core.agent import Agent
from mendari.core.agent_store import AgentStore, OrgPins
from mendari.core.audit import AuditStore
from mendari.core.origin import MARKER, pulled_record
from mendari.core.spec import Outcome
from mendari.errors import AgentValidationError, HubError
from mendari.hub import client as hub
from mendari.hub import pull_log
from mendari.hub.client import fetch, pinned_in, pull
from mendari.hub.log import RegistryLog
from mendari.server.auth import Auth
from mendari.server.governance_routes import add_governance_routes
from tests.conftest import Registry
from tests.support.registry import BILL, TRIAGE, outside_agent
from tests.test_registry_acceptance import _client
from tests.test_registry_log import manual_turns, signing  # noqa: F401
from tests.test_registry_pull_log import (
    HEAD,
    KEY,
    KEYS,
    NOW,
    OTHER,
    PUBLISHER,
    RECALLS,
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


def approved(agent: Agent) -> Decision:
    return Decision(agent, origin_approval=lambda current: current.digest == agent.digest)


def held(decision: Decision) -> None:
    result = decision.decide(BILL)
    assert result.outcome is Outcome.HUMAN_REVIEW
    assert any("recalled by its registry" in reason for reason in result.reasons)
    assert not decision.vouched() and decision.automation_stopped()


def test_scoped_fetch_never_names_or_writes_a_machine_cache_entry(
    alternate: Recording, store: AuditStore, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def unexpected(*args: Any, **kwargs: Any) -> Path:
        pytest.fail("server-side fetch accessed the local machine's agent cache")

    # The agent loader compares the scratch folder to the trusted cache root
    # to establish its origin. No entry inside that root may be looked up.
    cache = tmp_path / "machine-cache"
    monkeypatch.setattr(hub, "agents_cache", lambda: cache)
    monkeypatch.setattr(hub, "_cached_at", unexpected)
    monkeypatch.setattr(hub, "_cache_lock", unexpected)
    monkeypatch.setattr(hub, "_publish", unexpected)
    with alternate.client() as client, pinned_in(OrgPins(store, "north", "author")):
        assert fetch(SUBJECT, client).agent_id == TRIAGE.id
        alternate.withdraw()
        with pytest.raises(pull_log.Withdrawn):
            fetch(SUBJECT, client)
    assert not cache.exists()


@pytest.mark.parametrize("legacy", [True, False])
@pytest.mark.parametrize("lost", [True, False])
def test_a_restored_machine_pin_cannot_clear_a_later_verified_withdrawal(
    alternate: Recording, legacy: bool, lost: bool
) -> None:
    path = hub._pins_path()
    with alternate.client() as client:
        if legacy:
            alternate.override = {KEYS: 404, HEAD: 404}
        agent = pull(SUBJECT, client)
        loaded = approved(agent)
        assert loaded.vouched()
        assert ("log_root" not in agent.pulled) == legacy
        before = path.read_bytes()
        alternate.override.clear()
        alternate.withdraw()
        with pytest.raises(pull_log.Withdrawn):
            fetch(SUBJECT, client)
        held(loaded)
        latest = path.read_bytes()
        if lost:
            path.unlink()
        else:
            path.write_bytes(before)
        assert not loaded.vouched()
        assert not approved(load_agent(cached(), origin="hub")).vouched()
        alternate.calls.clear()
        with pytest.raises(HubError, match="pinned state"):
            fetch(SUBJECT, client)
        assert not alternate.calls
        path.write_bytes(latest)
        held(loaded)
        with pytest.raises(pull_log.Withdrawn):
            fetch(SUBJECT, client)


@pytest.mark.parametrize("where", ["file", "sync"])
@pytest.mark.parametrize("stage", range(1, 7))
def test_local_log_pin_recovers_an_interrupted_commit_without_releasing_the_cached_agent(
    alternate: Recording, monkeypatch: pytest.MonkeyPatch, where: str, stage: int
) -> None:
    """Head then withdrawal list, with three durable replacements for each."""
    with alternate.client() as registry:
        loaded = approved(pull(SUBJECT, registry))
        assert loaded.vouched()
        alternate.withdraw()
        writes = synced = 0
        save, sync = hub._write_private, hub._sync_directory

        def after_write(path: Path, data: dict[str, Any]) -> None:
            nonlocal writes
            save(path, data)
            writes += 1
            if where == "file" and writes == stage:
                raise OSError("simulated interruption")

        def after_sync(fd: int) -> None:
            nonlocal synced
            sync(fd)
            synced += 1
            if where == "sync" and synced == stage:
                raise OSError("simulated interruption")

        with monkeypatch.context() as patch:
            patch.setattr(hub, "_write_private", after_write)
            patch.setattr(hub, "_sync_directory", after_sync)
            with pytest.raises(HubError, match="cannot be locked or saved"):
                fetch(SUBJECT, registry)
        assert not loaded.vouched()
        assert not approved(load_agent(cached(), origin="hub")).vouched()
        if stage in (1, 4):
            check_in_another_process(loaded.agent.digest, pending=True)
        # An ordinary subsequent pull finishes a prepared update under the lock.
        with pytest.raises(pull_log.Withdrawn):
            fetch(SUBJECT, registry)
        held(loaded)
        assert SUBJECT in dict(pins()["@log"]["withdrawals"]["entries"])


def test_losing_only_the_machine_companion_cannot_reset_trust(
    alternate: Recording,
) -> None:
    with alternate.client() as client:
        decision = approved(pull(SUBJECT, client))
        assert decision.vouched()
        witness = hub._pin_checkpoint(hub._pins_path(), URL)
        saved = witness.read_bytes()
        witness.unlink()
        assert not decision.vouched()
        alternate.calls.clear()
        with pytest.raises(HubError, match="pinned state"):
            fetch(SUBJECT, client)
        assert not alternate.calls and not witness.exists()
        witness.write_bytes(saved)
        assert decision.vouched()


@pytest.mark.parametrize("transition", ["introduction", "rollback", "fork", "initial"])
def test_restart_finishes_a_verified_transition_even_if_the_next_request_fails(
    alternate: Recording, transition: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = hub._pins_path()
    witness = hub._pin_checkpoint(path, URL)
    with alternate.client() as client:
        if transition != "initial":
            fetch(SUBJECT, client)
        if transition == "introduction":
            alternate.rotate()
        elif transition == "rollback":
            alternate.record(size=2)
        elif transition == "fork":
            alternate.fork()
        write = hub._write_private

        def crash(file: Path, value: dict[str, Any]) -> None:
            write(file, value)
            if file == witness and "pending" in value:
                raise OSError("stopped before pin replacement")

        with monkeypatch.context() as patch:
            patch.setattr(hub, "_write_private", crash)
            with pytest.raises(HubError, match="cannot be locked or saved"):
                fetch(SUBJECT, client)
        prepared = json.loads(witness.read_bytes())["pending"]["state"]
        # Recovery must precede HTTP, including when the registry no longer answers.
        alternate.override[HEAD] = 503
        alternate.calls.clear()
        with pytest.raises(HubError, match="fork" if transition == "fork" else "503"):
            fetch(SUBJECT, client)
        assert pins()["@log"] == prepared
        assert "pending" not in json.loads(witness.read_bytes())
        assert path.is_file()
        if transition == "fork":
            assert prepared["evidence"] and not alternate.calls
        elif transition == "rollback":
            assert prepared["rolled_back"]
        elif transition == "introduction":
            assert prepared["introductions"]
        else:
            assert not prepared["note"]


def test_recovery_preserves_other_registries_and_rejects_a_stale_pending_change(
    alternate: Recording, recorded: Recording, monkeypatch: pytest.MonkeyPatch
) -> None:
    with alternate.client() as client:
        decision = approved(pull(SUBJECT, client))
        path = hub._pins_path()
        marker = hub._pin_checkpoint(path, URL)
        alternate.record(when=NOW + 1)
        write = hub._write_private

        def crash(file: Path, value: dict[str, Any]) -> None:
            write(file, value)
            if file == marker and "pending" in value:
                raise OSError("stop")

        with monkeypatch.context() as patch:
            patch.setattr(hub, "_write_private", crash)
            with pytest.raises(HubError, match="saved"):
                fetch(SUBJECT, client)
        old = marker.read_bytes()
        with recorded.client(OTHER) as other:
            fetch(SUBJECT, other)
        unrelated = json.loads(path.read_bytes())[OTHER]
        assert not decision.vouched()
        fetch(SUBJECT, client)
        assert json.loads(path.read_bytes())[OTHER] == unrelated
        assert decision.vouched()
        alternate.withdraw()
        alternate.record(when=NOW + 2)
        with pytest.raises(pull_log.Withdrawn):
            fetch(SUBJECT, client)
        latest = path.read_bytes()
        marker.write_bytes(old)
        with pytest.raises(HubError, match="pinned state"):
            fetch(SUBJECT, client)
        assert path.read_bytes() == latest and not decision.vouched()


@pytest.mark.parametrize(
    "damage", ["cut", "registry", "root", "pending", "digest", "proof", "duplicate"]
)
def test_unusable_pin_recovery_evidence_never_overwrites_the_predecessor(
    alternate: Recording, monkeypatch: pytest.MonkeyPatch, damage: str
) -> None:
    path = hub._pins_path()
    marker = hub._pin_checkpoint(path, URL)
    with alternate.client() as client:
        agent = pull(SUBJECT, client)
        before = path.read_bytes()
        alternate.withdraw()
        save = hub._write_private

        def cut(file: Path, value: dict[str, Any]) -> None:
            save(file, value)
            if file == marker:
                raise OSError("interrupt")

        with monkeypatch.context() as patch:
            patch.setattr(hub, "_write_private", cut)
            with pytest.raises(HubError, match="saved"):
                fetch(SUBJECT, client)
        interrupted = json.loads(marker.read_bytes())
        if damage == "cut":
            marker.write_bytes(b"{")
        elif damage == "duplicate":
            marker.write_bytes(b'{"digest":null,' + marker.read_bytes()[1:])
        else:
            if damage == "proof":
                pending = interrupted["pending"]
                pending["proof"] = [ZERO]
                # Also check the actual consistency proof after the receipt check.
                pending["binding"] = pull_log._digest(
                    URL, [pending["previous"], interrupted["digest"], pending["proof"]]
                )
            else:
                interrupted[damage] = ZERO
            save(marker, interrupted)
        alternate.calls.clear()
        with pytest.raises(HubError, match="pinned state"):
            fetch(SUBJECT, client)
        assert alternate.calls == [] and path.read_bytes() == before
        assert not approved(agent).vouched()


def test_offline_verdict_does_not_use_files_replaced_during_its_read(
    alternate: Recording, monkeypatch: pytest.MonkeyPatch
) -> None:
    with alternate.client() as client:
        agent = pull(SUBJECT, client)
    original = hub._witness
    invoked = 0

    def moved(path: Path) -> dict[str, Any] | None:
        nonlocal invoked
        result = original(path)
        assert result is not None
        invoked += 1
        hub._write_private(path, result)
        return result

    decision = approved(agent)
    hub._machine_withdrawn.cache_clear()
    with monkeypatch.context() as patch:
        patch.setattr(hub, "_witness", moved)
        assert not decision.vouched()
    assert invoked == 1
    assert decision.vouched()


def test_a_legacy_build_holds_once_the_registry_root_is_observed_without_a_head(
    alternate: Recording,
) -> None:
    with alternate.client() as client:
        alternate.override = {KEYS: 404, HEAD: 404}
        decision = approved(pull(SUBJECT, client))
        assert decision.vouched()
        alternate.override = {HEAD: 503}
        with pytest.raises(HubError, match="503"):
            fetch(SUBJECT, client)
        assert pins()["@log"]["root"] and not pins()["@log"]["note"]
        assert not decision.vouched()
        alternate.override.clear()
        fetch(SUBJECT, client)
        assert decision.vouched()


def test_an_explicit_zero_port_names_the_same_registry_in_the_marker_and_pin() -> None:
    address = "https://REGISTRY.example:0/path/"
    assert hub._pin_url(hub._shown_url(address)) == hub._pin_url(address)


@pytest.mark.usefixtures("manual_turns", "release_agents")
def test_a_case_distinct_registry_version_never_replaces_withdraws_or_deletes_its_peer(
    registry: Registry, tmp_path: Path
) -> None:
    def version(text: str) -> Agent:
        return load_agent(
            outside_agent(
                tmp_path / ("upper" if text.endswith("RC") else "lower"),
                agent_id=TRIAGE.id,
                manifest=lambda m: m.update(version=text),
            )
        )

    upper, lower = version("1.0.0-RC"), version("1.0.0-rc")
    for agent in (upper, lower):
        assert registry.publish(agent).status_code == 201
    signer = RegistryLog(registry.operator).integrator()
    assert signer.turn().signed
    with _client(registry) as client:
        cached_upper = pull(upper.ref, client)
        path = cached_upper.root
        original = pulled_record(path)
        if path.with_name(lower.version).exists():
            with pytest.raises(HubError, match="version"):
                pull(lower.ref, client)
        else:
            assert pull(lower.ref, client).version == lower.version
        assert pulled_record(path) == original
        namespace, name = upper.id.split("/")
        registry.operator.recall_as_registry(
            namespace, name, lower.version, reason="synthetic recall", severity="high", by="op"
        )
        assert signer.turn().signed
        with pytest.raises(HubError):
            pull(lower.ref, client)
        assert pulled_record(path) == original and approved(cached_upper).vouched()
        registry.operator.delete(namespace, name, lower.version, reason="removed", by="op")
        assert signer.turn().signed
        with pytest.raises(HubError):
            pull(lower.ref, client)
        assert pulled_record(path) == original
        assert load_agent(path, origin="hub").ref == upper.ref
        assert fetch(upper.ref, client).verified.manifest["digest"] == upper.digest


def check_in_another_process(digest: str, *, pending: bool = False) -> None:
    """A fresh interpreter with just the cache and pins, no registry or in-memory holds."""
    child = """
import json, sys
from mendari import Decision
from mendari.core.spec import Outcome
decision = Decision.from_path(sys.argv[1], origin_approval=lambda a: a.digest == sys.argv[2])
answer = decision.decide(json.loads(sys.argv[3]))
assert answer.outcome is Outcome.HUMAN_REVIEW, answer.outcome
assert any(sys.argv[4] in reason for reason in answer.reasons)
"""
    subprocess.run(
        [
            sys.executable,
            "-c",
            child,
            str(cached()),
            digest,
            json.dumps(BILL),
            "withdrawal state could not be verified" if pending else "recalled by its registry",
        ],
        check=True,
        timeout=30,
    )


@pytest.mark.parametrize("change", ["deletion", "same digest", "other build"])
def test_a_loaded_agent_keeps_its_own_withdrawal_without_its_directory(
    alternate: Recording, recorded: Recording, change: str, tmp_path: Path
) -> None:
    with alternate.client("https://REGISTRY.example:443/") as client:
        agent = pull(SUBJECT, client)
        loaded = approved(agent)
        offline = Decision.from_hub(SUBJECT, origin_approval=lambda a: a.digest == agent.digest)
        assert loaded.decide(BILL).outcome is offline.decide(BILL).outcome is Outcome.AUTO
        original = agent.pulled
        saved = shutil.copytree(cached(), tmp_path / "before")
        alternate.withdraw("delete" if change == "deletion" else "yank")
        if change == "deletion":
            alternate.served[VERSION]["deleted"] = {"reason": "removed"}
        with pytest.raises(HubError, match="recalled"):
            pull(SUBJECT, client)
    if change == "deletion":
        assert not cached().exists()
    else:
        # Another registry can publish the same files under its own keys.
        other = recorded if change == "other build" else Recording(load_agent(saved))
        with other.client(OTHER) as client:
            replacement = pull(SUBJECT, client)
        assert replacement.pulled["registry"] == OTHER and approved(replacement).vouched()
        assert (agent.digest == replacement.digest) == (change == "same digest")
    for decision in (loaded, offline):
        held(decision)
        assert decision.agent.pulled["registry"] == original["registry"]
        assert decision.agent.pulled["digest"] == agent.digest
    # A backup restored without the recall marker is still this registry's version.
    if cached().exists():
        shutil.rmtree(cached())
    saved.rename(cached())
    held(Decision.from_hub(SUBJECT, origin_approval=lambda a: a.digest == agent.digest))


@pytest.mark.usefixtures("manual_turns", "release_agents")
def test_a_latest_pull_with_no_available_version_still_learns_the_signed_list(
    registry: Registry, store: AuditStore, tmp_path: Path
) -> None:
    """An empty latest listing is neither a withdrawal proof nor a reason to skip it."""
    first = load_agent(outside_agent(tmp_path / "latest", agent_id=TRIAGE.id))
    assert registry.publish(first).status_code == 201
    signer = RegistryLog(registry.operator).integrator()
    assert signer.turn().signed
    agents = AgentStore(store, scratch=tmp_path / "stored")
    seen: list[str] = []
    with _client(registry, seen=seen) as client:
        machine = approved(pull(first.id, client))
        with pinned_in(OrgPins(store, "north", "author")):
            agents.admit_pulled("north", fetch(first.id, client), by="author")
        north = approved(agents.load("north", first.digest))
        assert machine.vouched() and north.vouched()
        namespace, name = first.id.split("/")
        registry.operator.recall_as_registry(
            namespace, name, first.version, reason="synthetic recall", severity="high", by="op"
        )
        assert signer.turn().signed
        seen.clear()
        with pytest.raises(HubError, match="every version") as missing:
            pull(first.id, client)
        assert missing.value.status == 404 and north.vouched()
        held(machine)
        with (
            pinned_in(OrgPins(store, "north", "author")),
            pytest.raises(HubError, match="every version"),
        ):
            fetch(first.id, client)
        held(north)
        assert sum("/v1/log/recalls" in path for path in seen) == 2
        assert not any("archive" in path or "receipts" in path for path in seen)
        with pytest.raises(pull_log.Withdrawn) as refused:
            fetch(first.ref, client)
        assert refused.value.status == 409


@pytest.mark.usefixtures("manual_turns", "release_agents")
def test_a_successful_latest_pull_holds_an_older_cached_version(
    registry: Registry, tmp_path: Path
) -> None:
    first = load_agent(outside_agent(tmp_path / "first", agent_id=TRIAGE.id))
    second = load_agent(
        outside_agent(
            tmp_path / "second", agent_id=TRIAGE.id, manifest=lambda m: m.update(version="1.1.0")
        )
    )
    assert registry.publish(first).status_code == 201
    signer = RegistryLog(registry.operator).integrator()
    assert signer.turn().signed
    with _client(registry) as client:
        loaded = approved(pull(first.ref, client))
        assert loaded.decide(BILL).outcome is Outcome.AUTO
        assert registry.publish(second).status_code == 201
        namespace, name = first.id.split("/")
        registry.operator.recall_as_registry(
            namespace, name, first.version, reason="synthetic recall", severity="high", by="op"
        )
        assert signer.turn().signed
        with hub._cache_lock(cached()):
            current = pull(first.id, client)
            assert (
                current.digest == second.digest
                and approved(current).decide(BILL).outcome is Outcome.AUTO
            )
    held(loaded)
    held(Decision.from_hub(first.ref, origin_approval=lambda a: a.digest == first.digest))
    check_in_another_process(first.digest)


def test_a_cache_lock_timeout_cannot_leave_the_withdrawn_version_usable(
    alternate: Recording, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(hub, "_PIN_WAIT_S", 0)
    with alternate.client() as client:
        loaded = approved(pull(SUBJECT, client))
        assert loaded.decide(BILL).outcome is Outcome.AUTO
        before = (cached() / MARKER).read_bytes()
        alternate.withdraw()
        with hub._cache_lock(cached()):
            with pytest.raises(HubError, match=r"cache.*locked"):
                pull(SUBJECT, client)
            assert (cached() / MARKER).read_bytes() == before
            assert pins()["@log"]["note"] == alternate.served[HEAD]["note"]
            check_in_another_process(loaded.agent.digest)
            held(loaded)
    held(approved(load_agent(cached(), origin="hub")))
    monkeypatch.setenv("MENDARI_CONFIG_DIR", str(hub.config_dir() / "another"))
    held(loaded)  # the pin source was bound at load, too


def test_store_withdrawals_are_scoped_to_the_organization_that_verified_them(
    alternate: Recording, store: AuditStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agents = AgentStore(store, scratch=tmp_path / "first")
    with alternate.client() as client:
        machine = approved(pull(SUBJECT, client))
        for org in ("north", "south"):
            with pinned_in(OrgPins(store, org, "author")):
                agents.admit_pulled(org, fetch(SUBJECT, client), by="author")
        alternate.override = {KEYS: 404, HEAD: 404}
        with pinned_in(OrgPins(store, "west", "author")):
            agents.admit_pulled("west", fetch(SUBJECT, client), by="author")
        alternate.override.clear()
        digest = machine.agent.digest
        north = approved(agents.load("north", digest))
        south = approved(agents.load("south", digest))
        assert north.decide(BILL).outcome is south.decide(BILL).outcome is Outcome.AUTO
        with monkeypatch.context() as patch:
            # Each decision reads its row, but identical bytes need no second signature check.
            patch.setattr(pull_log, "_kept", lambda _: pytest.fail("rechecked an unchanged pin"))
            assert north.vouched() and south.vouched()
        alternate.withdraw()
        with pinned_in(OrgPins(store, "north", "author")), pytest.raises(HubError, match="fetch"):
            pull(SUBJECT, client)
        with (
            pinned_in(OrgPins(store, "north", "author")),
            pytest.raises(HubError, match="recalled"),
        ):
            fetch(SUBJECT, client)
        with pinned_in(OrgPins(store, "south", "author")):
            held(north)
        assert machine.vouched() and south.vouched()
        restarted = AgentStore(store, scratch=tmp_path / "second")
        held(approved(restarted.load("north", digest)))
        assert approved(restarted.load("south", digest)).vouched()
        with pytest.raises(HubError, match="recalled"):
            fetch(SUBJECT, client)
        assert pulled_record(cached())["yank"] is None
        held(machine)
        assert south.vouched() and approved(restarted.load("south", digest)).vouched()
        assert approved(agents.load("west", digest)).vouched()  # no log in this scope
        with store._db.session(exclusive=True) as db:
            db.all("UPDATE store_pins SET value = 'null' WHERE org = 'north' AND name = '@log'")
        assert not north.vouched() and south.vouched()
        if store._db.kind == "sqlite":  # SQLite can also hold bytes in a TEXT field.
            with store._db.session(exclusive=True) as db:
                db.all(
                    "UPDATE store_pins SET value = ? WHERE org = 'north' AND name = '@log'",
                    (b"{}",),
                )
            assert not north.vouched() and south.vouched()


@pytest.mark.parametrize("damage", ["missing", "earlier", "all pins"])
def test_losing_a_scoped_pin_does_not_clear_a_withdrawal_on_restart(
    alternate: Recording, store: AuditStore, tmp_path: Path, damage: str
) -> None:
    agents = AgentStore(store, scratch=tmp_path / "before")
    with alternate.client() as client:
        for org in ("north", "south"):
            with pinned_in(OrgPins(store, org, "author")):
                fetched = fetch(SUBJECT, client)
                agents.admit_pulled(org, fetched, by="author")
        digest = fetched.meta["digest"]
        north = approved(agents.load("north", digest))
        south = approved(agents.load("south", digest))
        assert north.vouched() and south.vouched()
        alternate.withdraw()
        with (
            pinned_in(OrgPins(store, "north", "author")),
            pytest.raises(HubError, match="recalled"),
        ):
            fetch(SUBJECT, client)
        held(north)
        assert south.vouched()
    with store._db.session(exclusive=True) as db:
        if damage == "earlier":
            # A valid list signed before the withdrawal. Its signature alone is insufficient.
            db.all(
                "UPDATE store_pins SET value = (SELECT value FROM store_pins "
                "WHERE org = 'south' AND name = '@log') WHERE org = 'north' AND name = '@log'"
            )
        elif damage == "missing":
            db.all("DELETE FROM store_pins WHERE org = 'north' AND name = '@log'")
        else:
            db.all("DELETE FROM store_pins WHERE org = 'north'")
    restarted = AgentStore(store, scratch=tmp_path / "after")
    for decision in (north, approved(restarted.load("north", digest))):
        assert not decision.vouched()
        assert decision.decide(BILL).outcome is Outcome.HUMAN_REVIEW
    assert south.vouched() and approved(restarted.load("south", digest)).vouched()
    with pytest.raises(HubError, match="pin"):
        OrgPins(store, "north", "author").read()


def test_governance_reports_a_withdrawal_learned_without_replacing_cached_files(
    alternate: Recording, store: AuditStore
) -> None:
    with alternate.client() as registry:
        agent = pull(SUBJECT, registry)
        app = FastAPI()
        add_governance_routes(
            app,
            Auth(None, store),
            store,
            agents={agent.id: agent},
            agent_or_404=lambda _: agent,
            promoted_here=dict,
            forget_holds=lambda: None,
        )
        with TestClient(app) as client:
            path = "/api/registry-approvals"
            params = {"agent_id": agent.id}
            assert client.get(path, params=params).json()["recalled"] is False
            alternate.withdraw()
            with pytest.raises(HubError, match="recalled"):
                fetch(SUBJECT, registry)
            held(approved(agent))
            assert agent.pulled["yank"] is None
            assert client.get(path, params=params).json()["recalled"] is True
            (hub.config_dir() / "trusted_keys.json").unlink()
            assert client.get(path, params=params).status_code == 503


@pytest.mark.parametrize("rename", ["previous", "agent"])
def test_an_interrupt_at_either_rename_preserves_the_original_cache(
    alternate: Recording, recorded: Recording, rename: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    with recorded.client() as client:
        pull(SUBJECT, client)
    before = pulled_record(cached())
    original = Path.rename
    interrupted = False

    def interrupt(source: Path, destination: Path) -> Path:
        nonlocal interrupted
        result = original(source, destination)
        if not interrupted and (
            (rename == "previous" and source == cached())
            or (rename == "agent" and destination == cached())
        ):
            interrupted = True
            raise KeyboardInterrupt
        return result

    with alternate.client(OTHER) as client, monkeypatch.context() as patch:
        patch.setattr(Path, "rename", interrupt)
        with pytest.raises(KeyboardInterrupt):
            pull(SUBJECT, client)
    assert interrupted
    assert pulled_record(cached()) == before
    assert load_agent(cached(), origin="hub").digest == TRIAGE.digest


@pytest.mark.parametrize("existing", [True, False])
def test_failure_loading_the_published_build_rolls_back_the_whole_copy(
    alternate: Recording, recorded: Recording, existing: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    if existing:
        with recorded.client() as client:
            pull(SUBJECT, client)
    before = pulled_record(cached())

    def refuse_final_load(root: Path, **kwargs: Any) -> Agent:
        assert root == cached() and pulled_record(root)["registry"] == OTHER
        raise AgentValidationError(SUBJECT, ["failed final load"])

    with alternate.client(OTHER) as client:
        with monkeypatch.context() as patch:
            patch.setattr(hub, "load_agent", refuse_final_load)
            with pytest.raises(AgentValidationError, match="failed final load"):
                pull(SUBJECT, client)
        assert pulled_record(cached()) == before
        if existing:
            assert load_agent(cached(), origin="hub").digest == TRIAGE.digest
        else:
            assert not cached().exists()
        assert pull(SUBJECT, client).digest == alternate.payload["digest"]


def test_a_replacement_cannot_lend_its_recall_or_counter_signature(
    alternate: Recording, recorded: Recording, tmp_path: Path
) -> None:
    # A legacy installation that gains a log follows that registry, even when
    # another registry publishes the same files. Neither can speak for the other.
    alternate.override.update({KEYS: 404, HEAD: 404, KEY: 404})
    with alternate.client() as client:
        original = approved(pull(SUBJECT, client))
        before = original.agent.pulled
        assert original.vouched() and before["accepted"] is None
        for other in (
            recorded,
            Recording(load_agent(shutil.copytree(cached(), tmp_path / "copy"))),
        ):
            with other.client(OTHER if other is recorded else "https://mirror.example") as mirror:
                replacement = approved(pull(SUBJECT, mirror))
                other.withdraw()
                with pytest.raises(HubError, match="recalled"):
                    pull(SUBJECT, mirror)
                held(replacement)
                assert original.agent.pulled == before
                assert original.decide(BILL).outcome is Outcome.AUTO
        alternate.override.clear()
        alternate.withdraw()
        with pytest.raises(HubError, match="recalled"):
            fetch(SUBJECT, client)
        held(original)


def test_an_interrupted_list_write_is_not_clearance(
    alternate: Recording, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Even if the list write fails, the new commitment has reached the disk."""
    with alternate.client() as client:
        decision = approved(pull(SUBJECT, client))
        assert decision.vouched()
        alternate.withdraw()
        write = hub._write_private

        def before_list(path: Path, data: dict[str, Any]) -> None:
            if path == hub._pins_path() and "withdrawals" in data[URL]["@log"]:
                raise OSError("full")
            write(path, data)

        with monkeypatch.context() as patch:
            patch.setattr(hub, "_write_private", before_list)
            with pytest.raises(HubError, match="cannot be locked or saved"):
                pull(SUBJECT, client)
        assert pins()["@log"]["note"] == alternate.served[HEAD]["note"]
        assert pulled_record(cached())["yank"] is None
        assert not decision.vouched()
        assert (
            approved(load_agent(cached(), origin="hub")).decide(BILL).outcome
            is Outcome.HUMAN_REVIEW
        )
        with pytest.raises(HubError, match="recalled"):
            fetch(SUBJECT, client)
        held(decision)


@pytest.mark.parametrize("change", ["omitted", "changed hash"])
def test_a_pin_cannot_forget_a_withdrawal_on_rotation_or_a_later_signed_change(
    alternate: Recording, change: str
) -> None:
    with alternate.client() as client:
        decision = approved(pull(SUBJECT, client))
        alternate.withdraw()
        with pytest.raises(HubError, match="recalled"):
            fetch(SUBJECT, client)
        alternate.rotate()
        with pytest.raises(HubError, match="recalled"):
            fetch(SUBJECT, client)
        held(decision)
        # A larger, consistent tree with a dishonest new commitment. Neither
        # omission nor changing the event bound to an existing name is an extension.
        alternate.add("agent.accepted", {"agent": TRIAGE.id})
        if change == "omitted":
            alternate.listed.clear()
        else:
            alternate.listed = [fmt.Recall(SUBJECT, 3, ZERO)]
        alternate.record()
        with pytest.raises(HubError, match="recalls at"):
            pull(SUBJECT, client)
        assert pulled_record(cached())["yank"] is None
        held(decision)
        held(approved(load_agent(cached(), origin="hub")))


def test_a_later_pull_resolves_an_interrupted_head_before_replacing_it(
    alternate: Recording,
) -> None:
    """A signed set may change again while someone is still reading the first."""
    with alternate.client() as client:
        decision = approved(pull(SUBJECT, client))
        alternate.withdraw()
        first = alternate.served[RECALLS]
        alternate.override[RECALLS] = 503
        with pytest.raises(HubError, match="503"):
            fetch(SUBJECT, client)
        assert not decision.vouched()
        alternate.add("agent.accepted", {"agent": TRIAGE.id})
        alternate.listed.append(fmt.Recall("elsewhere/other@1.0.1+test", 4, alternate.previous))
        alternate.record(when=NOW + 1)

        def old_list() -> httpx.Response:
            del alternate.override[RECALLS]
            return httpx.Response(200, json=first)

        alternate.override[RECALLS] = old_list
        with pytest.raises(HubError, match="recalled"):
            fetch(SUBJECT, client)
        # Only the two fields the note commits to survive, and just one cumulative set.
        kept = pins()["@log"]["withdrawals"]
        assert kept == {
            "note": alternate.served[HEAD]["note"],
            "entries": [[item.version, item.event_hash] for item in alternate.listed],
        }
        held(decision)


@pytest.mark.parametrize(
    "damage", ["event", "shape", "signature", "lost", "another root", "limit", "null", "directory"]
)
def test_unreadable_or_replaced_pins_never_clear_a_logged_copy(
    alternate: Recording, recorded: Recording, monkeypatch: pytest.MonkeyPatch, damage: str
) -> None:
    with alternate.client() as client:
        decision = approved(pull(SUBJECT, client))
        assert decision.vouched()
        alternate.withdraw()
        with pytest.raises(HubError, match="recalled"):
            fetch(SUBJECT, client)
    held(decision)
    path = hub._pins_path()
    saved = pins()
    proof = saved["@log"]["withdrawals"]
    if damage == "lost":
        path.unlink()
    elif damage == "directory":
        path.parent.rename(path.parent.with_name("former-config"))
        path.parent.write_text("not a directory")
    elif damage == "limit":
        monkeypatch.setattr(hub, "_OFFLINE_PIN_BYTES", 1)
        path.write_bytes(path.read_bytes() + b" ")
    else:
        if damage == "event":
            proof["entries"][0][1] = ZERO
        elif damage == "shape":
            proof["entries"] = None
        elif damage == "signature":
            proof["note"] += "invalid"
        elif damage == "null":
            saved["@log"] = None
        else:
            with recorded.client(OTHER) as other:
                fetch(SUBJECT, other)
            saved = json.loads(path.read_text())[OTHER]
        hub._write_private(path, {URL: saved})
    assert not decision.vouched()
    assert approved(load_agent(cached(), origin="hub")).decide(BILL).outcome is Outcome.HUMAN_REVIEW
    if damage in ("event", "shape", "signature"):
        alternate.calls.clear()
        with alternate.client() as client, pytest.raises(HubError, match="pinned state"):
            fetch(SUBJECT, client)
        assert alternate.calls == []


def test_a_cached_marker_must_still_name_the_loaded_digest_and_registry(
    alternate: Recording,
) -> None:
    with alternate.client() as client:
        decision = approved(pull(SUBJECT, client))
        assert decision.vouched()
    good = decision.agent.pulled
    for change in ({"digest": "sha256:" + ZERO}, {"registry": "https://["}, {"log_root": 1}):
        hub._write_private(cached() / MARKER, {**good, **change})
        assert decision.agent.pulled == good
        assert not approved(load_agent(cached(), origin="hub")).vouched()
    (cached() / MARKER).unlink()
    assert not approved(load_agent(cached(), origin="hub")).vouched()


def test_a_legacy_hit_cannot_transfer_publisher_trust_to_another_registry(
    alternate: Recording,
) -> None:
    alternate.override = {KEYS: 404, HEAD: 404}
    with alternate.client() as client:
        agent = pull(SUBJECT, client)
        original = agent.pulled
    alternate.override[PUBLISHER] = {"keys": []}
    with alternate.client(OTHER) as other, pytest.raises(HubError, match="not trusted"):
        pull(SUBJECT, other)
    assert pulled_record(cached()) == original


def test_an_unsigned_list_cannot_hold_an_approved_copy(alternate: Recording) -> None:
    with alternate.client() as client:
        agent = pull(SUBJECT, client)
        before = pins()
        alternate.served[RECALLS]["recalls"].append(
            {"version": SUBJECT, "event_hash": ZERO, "index": 1}
        )
        with pytest.raises(HubError, match="recalls at"):
            pull(SUBJECT, client)
    assert pins() == before and agent.pulled["yank"] is None
    assert approved(agent).decide(BILL).outcome is Outcome.AUTO


@pytest.mark.parametrize("winner", ["heartbeat", "larger tree", "list already saved"])
def test_another_head_cannot_discard_a_verified_list_before_the_retry(
    alternate: Recording, winner: str
) -> None:
    """The first client has pinned a head. Another advances the pin while its list
    is arriving, and then the registry goes offline. Either client may see the last list."""
    with alternate.client() as client:
        decision = approved(pull(SUBJECT, client))
        assert decision.vouched()
        alternate.withdraw()
        first = alternate.served[RECALLS]

        def once() -> httpx.Response:
            if winner == "larger tree":
                alternate.add("agent.accepted", {"agent": TRIAGE.id})
            alternate.record(when=NOW + 1)
            saved = winner == "list already saved"
            alternate.override[RECALLS] = first if saved else 503
            with (
                alternate.client() as other,
                pytest.raises(HubError, match="recalled" if saved else "503"),
            ):
                fetch(SUBJECT, other)
            alternate.override[KEYS] = 503  # no more material, even on a retry
            return httpx.Response(200, json=first)

        alternate.override[RECALLS] = once
        with pytest.raises(HubError, match="503"):
            fetch(SUBJECT, client)
        assert pins()["@log"]["note"] == alternate.served[HEAD]["note"]
        assert pulled_record(cached())["yank"] is None
        held(decision)
        held(approved(load_agent(cached(), origin="hub")))
