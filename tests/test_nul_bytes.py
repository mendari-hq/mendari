# SPDX-License-Identifier: Apache-2.0
"""A NUL byte in a file the agent digest covers (ADR-0034): refused wherever a digest is
computed, and counted, read only, where one is held already.

- **Wherever a digest is computed** (`core/agent.py` `_digest`): an agent from disk, a store's
  upload, copy and edit and a pull into a store, a registry's publish, an archive extracted, a
  pull fetched and a pull cached. Each is refused naming the file, with nothing written or
  cached; the record's reproductions are among them. The PHI check of an upload still answers
  first. A file the digest leaves out (the top-level `evals/`, a `DECISION_CARD.md`, a hidden
  entry) names nothing and may hold one. A path that is not UTF-8 is refused naming it (on
  Linux: macOS makes no such file).
- **What is held already.** A store version a release up to 0.3.1 admitted with one loads
  nowhere here: it is left out of what its organization is served and named by the System view,
  a job on it fails and a new one is refused, and so is its promotion. `mendari store verify`
  lists it with each approval in force under its digest, and reports it intact: `ok` and the
  exit status stay about integrity alone. `mendari registry verify` lists each version whose
  archive holds one, and the registry counter-signs none after the fact (`_not_genuine`).
- **Framing 1 past the refusal** is taken by `_digest`, which refuses, and by the count of
  `AgentStore.verify`, and by nothing else (a structural test).

Rows and archives that hold one are made here as releases up to 0.3.1 admitted them
(`tests/support/collisions.py`). Everything is synthetic."""

from __future__ import annotations

import ast
import base64
import json
import logging
import os
import re
import sys
import threading
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from mendari.cli import main
from mendari.core import tenancy
from mendari.core.agent import (
    _not_utf8_problem,
    agent_digest,
    framing_1,
    load_agent,
    nul_byte_problem,
)
from mendari.core.agent_store import AgentStore, PhiRejected, StoreError
from mendari.core.audit import AuditStore
from mendari.errors import AgentValidationError, HubError
from mendari.hub import archive, yank
from mendari.hub.client import RegistryClient, agents_cache, fetch, pull
from mendari.hub.registry import REVIEWER, RegistryStore
from mendari.server import serving as serving_module
from mendari.server.app import create_app
from tests.conftest import DASHBOARD, ROOT, Registry
from tests.support.collisions import (
    FIRST,
    LAST,
    MINI_ID,
    as_released_before_the_refusal,
    covered,
    mini,
    survey_pair,
    two_manifests,
    write,
)
from tests.support.registry import HTTPS
from tests.test_phi_detect import _WIDE_LINE
from tests.test_store_jobs import _dataset, _job
from tests.test_store_promotion import _promote, _report
from tests.test_store_uploads import Store, agent_dir, store_world

ORG_A, ORG_B = "clinic-a", "clinic-b"
HELD = {"notes/build.txt": b"made\0here"}  # a covered file that holds a NUL byte
REFUSED = r"notes/build\.txt: holds a NUL byte"


def refused(path: str) -> str:
    """The refusal's words for `path`, as a pattern."""
    return f"{re.escape(path)}: holds a NUL byte"


@pytest.fixture
def agents(store: AuditStore, tmp_path: Path) -> Iterator[AgentStore]:
    yield AgentStore(store, scratch=tmp_path / "scratch")


@pytest.fixture
def world(db_target: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Store]:
    yield from store_world(db_target, tmp_path, monkeypatch)


def _client(registry: Registry, seen: list[str] | None = None) -> RegistryClient:
    """The real client, its requests answered by the registry under test; `seen` collects the
    paths it asked."""

    def handle(request: httpx.Request) -> httpx.Response:
        path = request.url.raw_path.decode()
        if seen is not None:
            seen.append(path)
        answer = registry.client.request(request.method, path, content=request.content)
        return httpx.Response(answer.status_code, content=answer.content)

    return RegistryClient("https://registry.example", transport=httpx.MockTransport(handle))


def _published_as_released_before(
    registry: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> str:
    """V1 of `two_manifests` published as a registry up to 0.3.1 accepted it: its digest."""
    v1, _ = two_manifests()
    with as_released_before_the_refusal(monkeypatch):
        held = load_agent(write(tmp_path / "v1", v1))
        published = registry.publish(held)
    assert published.status_code == 201, published.text
    return held.digest


# -- wherever a digest is computed --------------------------------------------------------------


def test_an_agent_from_disk_whose_covered_file_holds_a_nul_byte_does_not_load(
    tmp_path: Path,
) -> None:
    """Refused naming the file wherever its digest is asked for: loaded, or only named
    (`agent_digest`, which a bundled agent's check asks)."""
    root = write(tmp_path / "held", {**mini(), **HELD})
    with pytest.raises(AgentValidationError, match=REFUSED):
        load_agent(root)
    with pytest.raises(AgentValidationError, match=REFUSED):
        agent_digest(root)


def test_the_reproductions_are_refused_and_a_partner_without_one_keeps_its_name(
    tmp_path: Path,
) -> None:
    """`two_manifests.py`'s V1 and V2 (one name; one never automates, the other automates at
    0.6) are each refused naming its file, so no approval of one reaches the other. Of the
    survey's pair, the set with the NUL byte is refused, and the other loads under the name both
    had."""
    v1, v2 = two_manifests()
    for name, files, path in (("v1", v1, FIRST), ("v2", v2, LAST)):
        with pytest.raises(AgentValidationError, match=refused(path)):
            load_agent(write(tmp_path / name, files))
    assert framing_1(tmp_path / "v1").digest == framing_1(tmp_path / "v2").digest
    first, second = survey_pair()
    with pytest.raises(AgentValidationError, match=refused("BUILD.txt")):
        load_agent(write(tmp_path / "first", first))
    kept = load_agent(write(tmp_path / "second", second))
    assert kept.digest == framing_1(tmp_path / "first").digest


def test_a_file_the_digest_leaves_out_may_hold_a_nul_byte(
    agents: AgentStore, tmp_path: Path
) -> None:
    """An attestation about the agent (its evaluation reports, its card) and a hidden entry are
    not part of what the digest names: the agent loads under its name, and the store keeps none
    of them."""
    clean = mini(f"{ORG_A}/inbox")
    left_out = {"evals/report.bin": b"\0", "DECISION_CARD.md": b"a\0b", ".cache/x": b"\0"}
    named = load_agent(write(tmp_path / "clean", clean)).digest
    assert load_agent(write(tmp_path / "left-out", {**clean, **left_out})).digest == named
    stored = agents.put(ORG_A, {**clean, **left_out}, by="ada", source="upload")
    assert stored.digest == named
    assert sorted(item["path"] for item in agents.version(ORG_A, stored.digest)["files"]) == sorted(
        clean
    )


@pytest.mark.skipif(sys.platform == "darwin", reason="APFS makes no file whose name is not UTF-8")
def test_a_path_that_is_not_utf8_is_refused_naming_it(tmp_path: Path) -> None:
    """A Linux filesystem holds a name that is not UTF-8, which the digest cannot name: refused
    with the name's bytes escaped, never a bare `UnicodeEncodeError`."""
    root = write(tmp_path / "agent", mini())
    with open(os.path.join(os.fsencode(root), b"notes-\xff.txt"), "wb") as handle:
        handle.write(b"x")
    with pytest.raises(AgentValidationError, match=r"notes-\\xff\.txt: its path is not UTF-8"):
        load_agent(root)


@pytest.mark.parametrize(
    ("path", "shown"),
    [
        # A byte that is not UTF-8, as a filesystem's name reads it (`surrogateescape`).
        ("notes-\udcff.txt", r"notes-\xff.txt"),
        # With a character that does not print: each escaped once, the byte's as before.
        ("notes-\udcff\t.txt", r"notes-\xff\t.txt"),
        # A lone surrogate that no byte reads as, alone and beside one that does.
        ("notes-\ud800.txt", r"notes-\ud800.txt"),
        ("x\ud800\udcfe", r"x\ud800\xfe"),
        # A backslash of the name's own, told from an escape.
        ("a\\b-\udcfe", r"a\\b-\xfe"),
    ],
)
def test_a_path_that_is_not_utf8_is_named_with_each_character_escaped_once(
    path: str, shown: str
) -> None:
    """On every platform: the words the refusal names a path with (macOS makes no such file, so
    the test above runs only where one can be made)."""
    assert _not_utf8_problem(path) == f"{shown}: its path is not UTF-8"


def test_an_agent_with_a_binary_file_the_digest_covers_does_not_load(tmp_path: Path) -> None:
    """What loaded up to 0.3.2 and loads nowhere now: an image among the files the digest covers
    (a PNG holds NUL bytes in its first chunk). Kept in the top-level `evals/`, which the digest
    leaves out, the agent loads under the name it has without it."""
    png = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
    with pytest.raises(AgentValidationError, match=refused("docs/logo.png")):
        load_agent(write(tmp_path / "covered", {**mini(), "docs/logo.png": png}))
    plain = load_agent(write(tmp_path / "plain", mini())).digest
    attested = load_agent(write(tmp_path / "attested", {**mini(), "evals/logo.png": png}))
    assert attested.digest == plain


def test_a_store_refuses_a_version_whose_covered_file_holds_a_nul_byte(
    agents: AgentStore, store: AuditStore
) -> None:
    """An upload, a copy and an edit (`put`), and an upload that passes every check of the
    console (`admit`): each refused naming the file, and nothing written."""
    clean = mini(f"{ORG_A}/inbox")
    first = agents.put(ORG_A, clean, by="ada", source="upload")
    held = {**clean, **HELD}
    events = store.verify()["events"]
    for source, parent in (("upload", None), ("copy", None), ("edit", first.digest)):
        with pytest.raises(StoreError, match=REFUSED):
            agents.put(ORG_A, held, by="ada", source=source, parent=parent)
    with pytest.raises(StoreError, match=REFUSED):
        agents.admit(ORG_A, held, by="ada", source="upload")
    assert store.verify()["events"] == events
    assert [version["digest"] for version in agents.versions(ORG_A)] == [first.digest]


def test_the_phi_check_answers_first_for_an_upload_that_holds_both(agents: AgentStore) -> None:
    """A UTF-16 file without a mark holds NUL bytes: refused for what reads as a person's details,
    as before (`tests/test_phi_detect.py`), never for the byte."""
    wide = _WIDE_LINE.encode("utf-16-le")
    assert b"\0" in wide
    files = {**mini(f"{ORG_A}/inbox"), "notes.txt": wide}
    with pytest.raises(PhiRejected):
        agents.admit(ORG_A, files, by="ada", source="upload")


def test_a_pull_into_a_store_refuses_one(
    registry: Registry,
    agents: AgentStore,
    store: AuditStore,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A version a registry up to 0.3.1 accepted with one, verified by `fetch` and offered to an
    organization's store: refused naming the file, and nothing written."""
    _published_as_released_before(registry, tmp_path, monkeypatch)
    fetched = fetch(f"{MINI_ID}@0.1.0", _client(registry))
    events = store.verify()["events"]
    with pytest.raises(StoreError, match=refused(FIRST)):
        agents.admit_pulled(ORG_A, fetched, by="ada")
    assert store.verify()["events"] == events and agents.versions(ORG_A) == []


def test_registry_publish_refuses_a_covered_nul_byte_and_verify_lists_one_held_already(
    registry: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A publish of V1 or V2 is refused naming its file, as the extracted agent does not load; a
    version a registry up to 0.3.1 accepted with one is listed by `verify`, which still calls
    the chain intact. A NUL byte in a file the digest leaves out is published, and not listed."""
    v1, v2 = two_manifests()
    with as_released_before_the_refusal(monkeypatch):
        agents = [load_agent(write(tmp_path / name, f)) for name, f in (("v1", v1), ("v2", v2))]
    assert agents[0].digest == agents[1].digest
    for agent, named in zip(agents, (FIRST, LAST), strict=True):
        answer = registry.publish(agent)
        assert answer.status_code == 422, answer.text
        assert f"{named}: holds a NUL byte" in answer.json()["detail"]
    reported = mini(version="0.3.0")
    attested = load_agent(write(tmp_path / "attested", {**reported, "evals/run.bin": b"\0"}))
    assert registry.publish(attested).status_code == 201
    with as_released_before_the_refusal(monkeypatch):
        assert registry.publish(agents[0]).status_code == 201
    found = registry.operator.verify(nul_bytes=True)
    assert found["ok"], found
    assert found["nul_bytes"] == [
        {"agent": MINI_ID, "version": "0.1.0", "digest": agents[0].digest, "path": FIRST}
    ]


def test_a_refusal_names_the_file_and_never_a_folder_of_the_server(
    agents: AgentStore, registry: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The load refuses where a version comes in, and its words go to whoever sent the files:
    the file and the rule, never the scratch folder the files were written to, a path of the
    server's (`without_folder`). Nor for a manifest that is missing. A stored version that does
    not load names none either: its words are what a job on it keeps (300 characters at
    most), whole."""
    said = f"the agent does not load: {nul_byte_problem('notes/build.txt')}"
    with pytest.raises(StoreError) as uploaded:
        agents.put(ORG_A, {**mini(f"{ORG_A}/inbox"), **HELD}, by="ada", source="upload")
    assert str(uploaded.value) == said
    with pytest.raises(StoreError) as missing:
        agents.put(ORG_A, {"notes/readme.txt": b"no manifest"}, by="ada", source="upload")
    assert str(missing.value) == (
        "the agent does not load: agent.yaml not found in the agent's folder"
    )
    v1, _ = two_manifests()
    with as_released_before_the_refusal(monkeypatch):
        agent = load_agent(write(tmp_path / "v1", v1))
        held = agents.put(ORG_A, {**mini(f"{ORG_A}/kept"), **HELD}, by="ada", source="upload")
    answer = registry.publish(agent)
    assert answer.status_code == 422, answer.text
    assert answer.json()["detail"] == f"the agent does not load: {nul_byte_problem(FIRST)}"
    with pytest.raises(StoreError) as loaded:
        agents.load(ORG_A, held.digest)
    assert str(loaded.value) == said and len(said) <= 300


def test_a_publisher_evaluation_of_a_version_held_already_names_the_file_and_no_folder(
    registry: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A version a registry up to 0.3.1 accepted with one: an evaluation of it extracts its
    archive to a scratch folder of the registry's, which refuses it, naming the file alone."""
    _published_as_released_before(registry, tmp_path, monkeypatch)
    namespace, name = MINI_ID.split("/")
    found = registry.operator.version(namespace, name, "0.1.0", REVIEWER)
    with pytest.raises(HubError) as refused_there:
        registry.operator._archived(namespace, found, tmp_path / "scratch" / "agent")
    assert str(refused_there.value) == (
        f"version: its archive does not load ({nul_byte_problem(FIRST)})"
    )


def test_an_archive_extracted_refuses_one(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Signed by a key that is trusted, and still refused once extracted (`mendari archive
    verify`, a registry's publish and every pull extract one and load what it holds)."""
    private, _ = archive.generate_key()
    key = archive.load_private_key(private)
    v1, _ = two_manifests()
    with as_released_before_the_refusal(monkeypatch):
        data = archive.build(load_agent(write(tmp_path / "v1", v1)), key)
    verified = archive.verify(data, {archive.key_id(key.public_key()): key.public_key()})
    with pytest.raises(AgentValidationError, match=refused(FIRST)):
        archive.extract(verified, tmp_path / "extracted", origin="hub")


def test_a_pull_refuses_one_fetched_with_nothing_cached_and_one_cached_before(
    registry: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A version a registry up to 0.3.1 serves with one: refused once extracted, with nothing
    cached. A copy a release up to 0.3.1 cached: refused as it is loaded, with nothing fetched
    again (the registry's key and the version's record are read first, as for every pull)."""
    digest = _published_as_released_before(registry, tmp_path, monkeypatch)
    seen: list[str] = []
    client = _client(registry, seen)
    target = agents_cache() / "mendari-test" / "actions-mini" / "0.1.0"
    with pytest.raises(AgentValidationError, match=refused(FIRST)):
        pull(MINI_ID, client)
    assert not target.exists()
    with as_released_before_the_refusal(monkeypatch):
        assert pull(MINI_ID, client).digest == digest
    assert target.is_dir()
    seen.clear()
    with pytest.raises(AgentValidationError, match=refused(FIRST)):
        pull(MINI_ID, client)
    assert seen and not any(path.endswith("/archive") for path in seen)


# -- what is held already -----------------------------------------------------------------------


def test_a_store_version_held_already_loads_nowhere_here(
    world: Store,
    db_target: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Two versions of `clinic-a/inbox-router` a release up to 0.3.1 admitted with a NUL byte:
    one promoted on a report of its own, a job made on the other. Then this tree, deployed on
    the database: the promoted one is left out of what `clinic-a` is served, and the System
    view's Agents check names it; the job fails, a new one is refused, and so is the other's
    promotion; both stay listed in the store; `store verify` lists both, intact."""
    files = {**covered(agent_dir(world.tmp)), **HELD}
    author = world.as_(ORG_A, "agent_author")
    with as_released_before_the_refusal(monkeypatch):
        kept: AgentStore = world.client.app.state.agent_store  # type: ignore[attr-defined]
        promoted = kept.put(ORG_A, files, by="author-a", source="upload")
        more = {**files, "notes/more.txt": b"more"}
        other = kept.put(ORG_A, more, by="author-a", source="upload")
        report = _report(world, promoted.digest)
        made = _promote(world, promoted.digest, [report])
        assert made.status_code == 201, made.text
        dataset = _dataset(world, other.digest).json()
        job = _job(world, version=other.digest, dataset={"id": dataset["id"]})
    monkeypatch.setenv("MENDARI_OPERATOR_ORG", ORG_A)  # its administrators reach the System view
    with TestClient(create_app(db_path=db_target), base_url=HTTPS, headers=DASHBOARD) as client:
        served = client.get("/api/agents", headers=world.as_(ORG_A, "viewer"))
        assert served.status_code == 200, served.text
        assert promoted.agent_id not in {agent["id"] for agent in served.json()}
        checks = client.get("/api/system/checks", headers=world.as_(ORG_A, "admin"))
        assert checks.status_code == 200, checks.text
        (named,) = [check for check in checks.json()["checks"] if check["key"] == "agents"]
        assert named["state"] == "attention", named
        assert f"did not load and is not served: {promoted.agent_id}" in named["detail"], named
        advanced = client.post(f"/api/store/jobs/{job['id']}/advance", headers=author)
        assert advanced.status_code == 200 and advanced.json()["state"] == "failed", advanced.text
        # Its error whole: the refusal's words, with no folder of the server's to cut them.
        assert advanced.json()["error"] == (
            f"the agent does not load: {nul_byte_problem('notes/build.txt')}"
        )
        again = client.post(
            "/api/store/jobs",
            json={"version": other.digest, "dataset": {"id": dataset["id"]}},
            headers=author,
        )
        assert again.status_code == 422 and re.search(REFUSED, again.json()["detail"]), again.text
        promotion = client.post(
            "/api/store/promotions",
            json={"version": other.digest, "reports": [report], "reference": "CAB-2026-12"},
            headers=world.as_(ORG_A, "governance"),
        )
        assert promotion.status_code == 422, promotion.text
        assert re.search(REFUSED, promotion.json()["detail"]), promotion.text
        listed = client.get("/api/store/agents", headers=author).json()
        assert {v["digest"] for lineage in listed for v in lineage["versions"]} == {
            promoted.digest,
            other.digest,
        }
    capsys.readouterr()  # the servers' request log
    assert main(["store", "verify", "--db", db_target]) == 0
    found = json.loads(capsys.readouterr().out)
    assert found["ok"] and found["problems"] == []
    assert sorted(v["digest"] for v in found["nul_bytes"]["versions"]) == sorted(
        [promoted.digest, other.digest]
    )


def _promoted_held(world: Store, org: str, monkeypatch: pytest.MonkeyPatch) -> str:
    """`org`'s `inbox-router`, admitted with a NUL byte and promoted on a report of its own, as
    a release up to 0.3.1 did: its digest."""
    files = {**covered(agent_dir(world.tmp, f"{org}/inbox-router")), **HELD}
    with as_released_before_the_refusal(monkeypatch):
        kept: AgentStore = world.client.app.state.agent_store  # type: ignore[attr-defined]
        held = kept.put(org, files, by=f"author-{org}", source="upload")
        made = _promote(world, held.digest, [_report(world, held.digest, org=org)], org=org)
    assert made.status_code == 201, made.text
    return held.digest


def test_another_organizations_version_left_out_is_logged_with_why_and_listed_by_store_verify(
    world: Store,
    db_target: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The System view is the operator's organization's (ADR-0008): it names what that
    organization is served, and never another's. Another organization's promoted version that
    holds one is left out of what that organization is served, and the server's log says which
    version, of whom, and why, naming the file; `mendari store verify` lists it with its
    organization."""
    digest = _promoted_held(world, ORG_B, monkeypatch)
    monkeypatch.setenv("MENDARI_OPERATOR_ORG", ORG_A)
    caplog.set_level(logging.WARNING, logger="mendari.providers")
    with TestClient(create_app(db_path=db_target), base_url=HTTPS, headers=DASHBOARD) as client:
        served = client.get("/api/agents", headers=world.as_(ORG_B, "viewer"))
        assert served.status_code == 200, served.text
        assert f"{ORG_B}/inbox-router" not in {agent["id"] for agent in served.json()}
        checks = client.get("/api/system/checks", headers=world.as_(ORG_A, "admin"))
        assert checks.status_code == 200, checks.text
    (named,) = [check for check in checks.json()["checks"] if check["key"] == "agents"]
    assert ORG_B not in f"{named['detail']} {named['action']}", named
    (logged,) = [
        record.getMessage()
        for record in caplog.records
        if record.name == "mendari.providers" and "is not served" in record.getMessage()
    ]
    said = f"the agent does not load: {nul_byte_problem('notes/build.txt')}"
    assert logged == (
        f"promoted store version {digest} of {ORG_B} ({ORG_B}/inbox-router) is not served: {said!r}"
    )
    capsys.readouterr()  # the servers' request log
    assert main(["store", "verify", "--db", db_target]) == 0
    listed = json.loads(capsys.readouterr().out)["nul_bytes"]["versions"]
    assert [(v["org"], v["digest"], v["path"]) for v in listed] == [
        (ORG_B, digest, "notes/build.txt")
    ]


def test_what_was_left_out_is_never_that_of_a_read_a_promotion_overtook(
    world: Store, db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A request reads `clinic-a`'s promoted versions, and the one that holds a NUL byte is slow
    to fail. Meanwhile a version of the same agent that loads is promoted, and the System view
    reads what `clinic-a` is served now: the agent, served. The slow read then ends with the
    agent left out: what it found is not kept (a promotion overtook it), so the System view
    goes on saying what is served, never that the agent was left out."""
    held = _promoted_held(world, ORG_A, monkeypatch)
    clean = {**covered(agent_dir(world.tmp, f"{ORG_A}/inbox-router")), "notes/fixed.txt": b"ok"}
    kept: AgentStore = world.client.app.state.agent_store  # type: ignore[attr-defined]
    fixed = kept.put(ORG_A, clean, by=f"author-{ORG_A}", source="upload")
    report = _report(world, fixed.digest)
    monkeypatch.setenv("MENDARI_OPERATOR_ORG", ORG_A)
    monkeypatch.setattr(serving_module, "HOLD_SECONDS", 3600.0)  # kept until forgotten
    entered, release = threading.Event(), threading.Event()
    app = create_app(db_path=db_target)
    store: AgentStore = app.state.agent_store
    load = store.load

    def slow(org: str, digest: str) -> Any:
        if digest == held and not entered.is_set():
            entered.set()
            assert release.wait(30), "the test never let the slow read end"
        return load(org, digest)

    monkeypatch.setattr(store, "load", slow)
    with TestClient(app, base_url=HTTPS, headers=DASHBOARD) as client:
        viewer, admin = world.as_(ORG_A, "viewer"), world.as_(ORG_A, "admin")

        def agents_check() -> dict[str, Any]:
            checks = client.get("/api/system/checks", headers=admin)
            assert checks.status_code == 200, checks.text
            (found,) = [check for check in checks.json()["checks"] if check["key"] == "agents"]
            return dict(found)

        reading: list[Any] = []
        reader = threading.Thread(
            target=lambda: reading.append(client.get("/api/agents", headers=viewer))
        )
        reader.start()
        try:
            assert entered.wait(30), "the read never reached the version that holds one"
            promoted = client.post(
                "/api/store/promotions",
                json={"version": fixed.digest, "reports": [report], "reference": "CAB-2026-12"},
                headers=world.as_(ORG_A, "governance"),
            )
            assert promoted.status_code == 201, promoted.text
            while_it_reads = agents_check()
        finally:
            release.set()
            reader.join(30)
        assert not reader.is_alive() and reading[0].status_code == 200, reading
        once_it_ended = agents_check()
        served = client.get("/api/agents", headers=viewer).json()
    assert f"{ORG_A}/inbox-router" in {agent["id"] for agent in served}
    states = (while_it_reads["state"], once_it_ended["state"])
    assert states == ("ok", "ok"), (while_it_reads, once_it_ended)


def test_store_verify_lists_a_version_held_already_with_its_approvals_and_calls_it_intact(
    agents: AgentStore, store: AuditStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A version a release up to 0.3.1 admitted with a NUL byte: listed with the file, and each
    approval in force under its digest (a registry approval at any risk level, a governance
    approval at 2 or 3), never one revoked or expired, nor one of another digest. Its files
    hash to its digest, so nothing is reported corrupt."""
    v1, _ = two_manifests(f"{ORG_A}/inbox", f"{ORG_B}/inbox")
    with as_released_before_the_refusal(monkeypatch):
        held = agents.put(ORG_A, v1, by="ada", source="upload")
    clean = agents.put(ORG_B, mini(f"{ORG_B}/other"), by="bo", source="upload")
    later = (datetime.now(UTC) + timedelta(days=30)).isoformat()
    earlier = (datetime.now(UTC) - timedelta(days=1)).isoformat()
    with tenancy.acting_for(ORG_A):
        in_force = store.approve_registry_agent(
            agent_id=held.agent_id,
            agent_digest=held.digest,
            registry="https://registry.example",
            approver="rn",
            reference="CAB-1",
        )
        governed = store.approve_automation(
            agent_id=held.agent_id,
            agent_digest=held.digest,
            risk_level=2,
            approver="rn",
            reference="CAB-2",
            expires_at=later,
        )
        store.approve_automation(
            agent_id=held.agent_id,
            agent_digest=held.digest,
            risk_level=3,
            approver="rn",
            reference="CAB-3",
            expires_at=earlier,
        )
        revoked = store.approve_registry_agent(
            agent_id="clinic-a/elsewhere",
            agent_digest=held.digest,
            registry="https://registry.example",
            approver="rn",
            reference="CAB-4",
        )
        assert store.revoke_registry_approval(revoked["id"], revoked_by="rn")
    with tenancy.acting_for(ORG_B):
        store.approve_registry_agent(
            agent_id=clean.agent_id,
            agent_digest=clean.digest,
            registry="https://registry.example",
            approver="rn",
            reference="CAB-5",
        )
    found = agents.verify()
    assert found["ok"] and found["problems"] == [] and found["versions"] == 2
    assert found["nul_bytes"]["versions"] == [
        {
            "org": ORG_A,
            "agent_id": f"{ORG_A}/inbox",
            "version": "0.1.0",
            "digest": held.digest,
            "path": FIRST,
        }
    ]
    assert found["nul_bytes"]["approvals"] == sorted(
        [
            {
                "kind": "governance",
                "id": governed["id"],
                "org": ORG_A,
                "agent_id": held.agent_id,
                "digest": held.digest,
            },
            {
                "kind": "registry",
                "id": in_force["id"],
                "org": ORG_A,
                "agent_id": held.agent_id,
                "digest": held.digest,
            },
        ],
        key=lambda approval: (approval["kind"], approval["id"]),
    )


def test_store_verify_on_the_command_line_exits_on_integrity_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    target = str(tmp_path / "audit.db")
    v1, _ = two_manifests(f"{ORG_A}/inbox", f"{ORG_B}/inbox")
    with AuditStore(target) as audit, as_released_before_the_refusal(monkeypatch):
        held = AgentStore(audit, scratch=tmp_path / "scratch").put(
            ORG_A, v1, by="ada", source="upload"
        )
    assert main(["store", "verify", "--db", target]) == 0
    captured = capsys.readouterr()
    found = json.loads(captured.out)
    assert found["ok"] and [v["digest"] for v in found["nul_bytes"]["versions"]] == [held.digest]
    assert "1 version holds a NUL byte" in captured.err and "ADR-0034" in captured.err


def test_registry_verify_on_the_command_line_lists_them(
    registry: Registry,
    db_target: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    digest = _published_as_released_before(registry, tmp_path, monkeypatch)
    assert main(["registry", "verify", "--db", db_target]) == 0
    out = capsys.readouterr().out
    assert "registry chain verified" in out
    assert f"{MINI_ID}@0.1.0 {digest}: {FIRST} holds a NUL byte" in out


def test_registry_verify_on_the_command_line_shows_no_word_of_the_database_raw(
    registry: Registry,
    db_target: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A version that holds one, whose row a writer of the database changed since: its version
    and digest given escape sequences a terminal acts on. The chain no longer verifies (exit 1),
    and the listing still names the version, every word of it escaped as the rest of the
    command line prints a registry's words, none sent to the terminal as it is."""
    _published_as_released_before(registry, tmp_path, monkeypatch)
    namespace, name = MINI_ID.split("/")
    with RegistryStore(db_target) as operator, operator._db.session(exclusive=True) as db:
        (row,) = db.all("SELECT metadata FROM hub_versions WHERE namespace = ?", (namespace,))
        metadata = {**json.loads(row["metadata"]), "digest": "sha256:\x1b]0;planted\x07"}
        db.all(
            "UPDATE hub_versions SET version = ?, metadata = ? WHERE namespace = ? AND name = ?",
            ("0.1.0\x1b[2J", json.dumps(metadata), namespace, name),
        )
    capsys.readouterr()
    assert main(["registry", "verify", "--db", db_target]) == 1
    out = capsys.readouterr().out
    assert "\x1b" not in out and "\x07" not in out, out
    assert f"{MINI_ID}@0.1.0\\x1b[2J sha256:\\x1b]0;planted\\x07: {FIRST} holds a NUL byte" in out


def test_only_the_count_reads_the_files_of_every_archive(
    registry: Registry,
    db_target: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`mendari registry verify` asks for the count of the versions that hold one, which reads
    the files of every archive the registry holds. A checkpoint and a counter-signature verify
    the chain first and ask for none: they read no archive's files for a listing nobody
    reads."""
    _published_as_released_before(registry, tmp_path, monkeypatch)
    read: list[int] = []
    files_in = archive.files_in

    def counted(data: bytes) -> dict[str, bytes]:
        read.append(len(data))
        return files_in(data)

    monkeypatch.setattr(archive, "files_in", counted)
    monkeypatch.setenv(yank.KEY_ENV, base64.b64encode(bytes(range(32))).decode())
    with RegistryStore(db_target) as operator:
        assert "nul_bytes" not in operator.verify()
        operator.checkpoint()
        operator.countersign(by="operator")
    assert read == []
    assert main(["registry", "verify", "--db", db_target]) == 0
    assert len(read) == 1 and f"{FIRST} holds a NUL byte" in capsys.readouterr().out


def test_the_registry_counter_signs_no_version_that_holds_one_after_the_fact(
    registry: Registry, db_target: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Published with one while the registry had no signing key, as a registry up to 0.3.1
    accepted it: given a key since, the registry counter-signs the version beside it and skips
    this one, saying why (`_not_genuine`, which approving a namespace's claim asks too)."""
    _published_as_released_before(registry, tmp_path, monkeypatch)
    clean = load_agent(write(tmp_path / "clean", mini(version="0.3.0")))
    assert registry.publish(clean).status_code == 201
    monkeypatch.setenv(yank.KEY_ENV, base64.b64encode(bytes(range(32))).decode())
    with RegistryStore(db_target) as operator:
        done = operator.countersign(by="operator")
    assert done["signed"] == [f"{MINI_ID}@0.3.0"]
    assert done["skipped"] == [f"{MINI_ID}@0.1.0: {nul_byte_problem(FIRST)}"]


# -- framing 1 past the refusal -----------------------------------------------------------------


def _scopes(tree: ast.AST) -> Iterator[tuple[str, ast.AST]]:
    """Every node of a module with the function (or class and method) it is in: `""` at module
    level."""

    def walk(node: ast.AST, scope: str) -> Iterator[tuple[str, ast.AST]]:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                inner = f"{scope}.{child.name}" if scope else child.name
                yield inner, child
                yield from walk(child, inner)
            else:
                yield scope, child
                yield from walk(child, scope)

    yield from walk(tree, "")


def test_framing_1_past_the_refusal_is_taken_by_the_digest_and_the_count_alone() -> None:
    """Every digest the engine computes passes through `_digest`, which refuses: the one other
    reader of framing 1 is the count of the versions a store holds already, so that one listed
    is never called corrupt. A new path that computed a digest past the refusal (a call, an
    alias, a name given as text, or a second NUL-framed hash) fails here."""
    taken: set[tuple[str, str]] = set()
    framed: set[tuple[str, str]] = set()
    for module in sorted((ROOT / "src" / "mendari").rglob("*.py")):
        where = module.relative_to(ROOT / "src" / "mendari").as_posix()
        for scope, node in _scopes(ast.parse(module.read_text(encoding="utf-8"), str(module))):
            if (
                (isinstance(node, ast.Name) and node.id == "framing_1")
                or (isinstance(node, ast.Attribute) and node.attr == "framing_1")
                or (isinstance(node, ast.Constant) and node.value == "framing_1")
            ):
                taken.add((where, scope))
            if isinstance(node, ast.ImportFrom) and any(
                alias.name == "framing_1" for alias in node.names
            ):
                assert all(alias.asname is None for alias in node.names), where
                taken.add((where, f"import in {scope or 'the module'}"))
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "update"
                and len(node.args) == 1
                and isinstance(node.args[0], ast.Constant)
                and node.args[0].value == b"\0"
            ):
                framed.add((where, scope))
    assert taken == {
        ("core/agent.py", "_digest"),
        ("core/agent_store.py", "AgentStore.verify"),
        ("core/agent_store.py", "import in the module"),
    }
    assert framed == {("core/agent.py", "framing_1")}
