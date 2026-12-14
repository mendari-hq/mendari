# SPDX-License-Identifier: Apache-2.0
"""ADR-0034 across releases (its Test plan, 4): 0.3.1, the last release that admits a NUL byte in
a file an agent digest covers, beside this tree on one database and one registry. 0.3.1
writes `mendari-engine/3`; this tree, since ADR-0039's log, `/5`: what 0.3.1 wrote is read
here once this tree's named step has migrated the database (`bring_to_current`), and 0.3.1 is
fenced after it (ADR-0028: going back is a restore). `uv run pytest -m older`, with
`tests/test_older_releases.py` (`tests/support/older.py`: 0.3.1 from PyPI, pinned; ADR-0028,
point 5).

- **(a) A version 0.3.1 admitted with no NUL byte** keeps its name here: this tree serves it
  under the digest 0.3.1 computed; whoever wrote it, or added it from a registry, approves it on
  neither route (first review, F1); a job here and a report 0.3.1 made both count toward its
  promotion (F2); `mendari store verify` calls it intact and lists no NUL byte (F3). An author's
  benchmark and the window 0.3.1's server started stay the agent's here (second review, F8),
  shown on an agent from disk: a store version keeps no benchmark and records no deployment.
- **(b) A version 0.3.1 admitted with one** does not load here: its organization is not served
  it, the System view names it, and `store verify` lists it with the approval 0.3.1 gave it and
  calls it intact. 0.3.1, deployed again after the migration, is fenced.
- **(c) This tree's registry, served to 0.3.1 over HTTP:** 0.3.1 pulls a version under the
  digest this tree computes; the registry refuses 0.3.1's push of a version with one, naming the
  file, and takes it without; a site ticket 0.3.1 opens is reported and corrected here (first
  review, F4).
- **(d) A hold** 0.3.1 set holds this tree's decisions after the migration, by the one name
  both compute (second review, F3), on one set of files both serve from disk: a copy of the
  demo agent 0.3.1 bundles, so that the name compared is of the same files whatever either
  release bundles.

Each scenario records what it saw and asserts once, so a failure reports every number. Every
agent is a copy of a synthetic fixture; every message, dataset and site is synthetic."""

from __future__ import annotations

import base64
import contextlib
import functools
import json
import shutil
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

import pytest
import yaml
from fastapi.testclient import TestClient

from mendari import AuditStore, Decision, load_agent
from mendari.core.accounts import person_id
from mendari.core.agent_store import AgentStore
from mendari.core.audit import ENGINE_SCHEMA
from mendari.core.card import card_of
from mendari.errors import MendariError
from mendari.evals.harness import evaluation, resolve_dataset
from mendari.evals.monitoring import monitor, recorded_providers
from mendari.evals.share import shareable
from mendari.hub import site_signing
from mendari.hub.client import RegistryClient
from mendari.server.app import create_app
from tests.conftest import (
    CLINICAL_DIR,
    DASHBOARD,
    TRIAGE_DIR,
    encrypted_store,
    member,
    message,
)
from tests.support.collisions import covered
from tests.support.older import (
    RELEASES,
    Evidence,
    Installed,
    Reply,
    bring_to_current,
    bundled_by,
    current_command,
    install,
    older_command,
    older_engine,
    older_server,
    served_registry,
    verify_with_current,
)
from tests.support.registry import HTTPS
from tests.test_auth import IDP
from tests.test_store_uploads import _env

pytestmark = pytest.mark.older

BEFORE = "0.3.1"  # the last release that admits a covered NUL byte (ADR-0034, point 5)
ORG_A = "clinic-a"
UPLOADED = f"{ORG_A}/clinical-review"  # risk level 2: a governance approval is its route
PULLED = "mendari/inbox-router"  # from a registry: a registry approval is its route
HELD = {"notes/build.txt": b"made\0here"}  # a covered file that holds a NUL byte
# A copy of the demo agent 0.3.1 bundles, which both releases serve from disk (scenario d).
DEMO_COPY = "mendari-test/portal-message-copy"
DATASET = "examples"  # each fixture's own, of 12 cases: a job ends in a few slices
BENCHMARK = "evals/benchmark.json"  # an author's benchmark: an attestation, not covered
REFERENCE = "CAB-2026-12 (synthetic)"
# The demo agent automates a refill; held, a person decides it.
AUTOMATED = message("Please refill my lisinopril, I am running low.", subject="Refill")


@functools.cache
def before() -> Installed:
    return install(RELEASES[BEFORE])


def test_0_3_1_is_at_the_mark_before_this_trees() -> None:
    """ADR-0034 moved no mark (its point 5); ADR-0037's keys did: 0.3.1 writes the mark this
    tree's named step migrates from."""
    assert RELEASES[BEFORE].mark == "mendari-engine/3"
    assert ENGINE_SCHEMA.mark == "mendari-engine/5"


def copied(
    source: Path, agent_id: str, root: Path, version: str | None = None, **evaluated: str
) -> Path:
    """A copy at `root` of the fixture agent at `source`, named `agent_id` (at `version`), with
    `evaluated` set in its manifest's `evaluation`."""
    shutil.copytree(source, root)
    manifest = yaml.safe_load((root / "agent.yaml").read_text())
    manifest["id"] = agent_id
    if version is not None:
        manifest["version"] = version
    manifest["evaluation"].update(evaluated)
    (root / "agent.yaml").write_text(yaml.safe_dump(manifest, sort_keys=False))
    return root


def sent(files: Mapping[str, bytes]) -> dict[str, str]:
    """Files as a step of the older engine takes them: path to base64."""
    return {path: base64.b64encode(data).decode() for path, data in files.items()}


def answered(reply: Reply) -> Any:
    assert reply.ok, reply.summary()
    return reply.result


def person(subject: str) -> str:
    """The id of the person signed in at the test identity provider as `subject` (`member`)."""
    return person_id(IDP, subject)


def said(done: Any) -> str:
    """What a command printed, on one line."""
    return " ".join(f"{done.stdout} {done.stderr}".split())[:400]


@contextlib.contextmanager
def signed_in(
    target: str, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[TestClient, AuditStore]]:
    """This tree deployed on the database at `target` as a signed-in site runs it: memberships,
    PHI mode `encrypt`, the agent store on (`tests/test_store_uploads.py`), and `clinic-a`'s
    administrators reaching the System view. The client, and the store `member` signs in on."""
    _env(monkeypatch)
    monkeypatch.setenv("MENDARI_OPERATOR_ORG", ORG_A)
    app = create_app(db_path=target)
    with (
        TestClient(app, base_url=HTTPS, headers=DASHBOARD) as client,
        encrypted_store(target) as db,
    ):
        yield client, db


def job_here(client: TestClient, digest: str, headers: Mapping[str, str]) -> dict[str, Any]:
    """A job of this tree on the version `digest` and its own dataset, advanced to its end."""
    made = client.post(
        "/api/store/jobs",
        json={"version": digest, "dataset": {"name": DATASET}},
        headers=dict(headers),
    )
    assert made.status_code == 201, made.text
    job: dict[str, Any] = made.json()
    for _ in range(100):  # 12 cases: a few slices
        if job["state"] in ("done", "failed"):
            return job
        step = client.post(f"/api/store/jobs/{job['id']}/advance", headers=dict(headers))
        assert step.status_code == 200, step.text
        job = step.json()
    raise AssertionError(f"the job never finished: {job}")


# -- (a) a version 0.3.1 admitted with no NUL byte -------------------------------------------------


def test_a_version_0_3_1_admitted_with_no_nul_byte_keeps_its_name_its_authors_and_its_reports(
    db_target: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """0.3.1 admits two versions into `clinic-a`'s store, one uploaded by ada (a copy of the
    clinical-review fixture, risk level 2) and one bo pulled from this tree's registry (a copy of
    the triage fixture), and runs a job on each. This tree, deployed on the database, runs a job
    on each too, and promotes each on both reports (F2); it serves each under the digest 0.3.1
    computed; it refuses ada's governance approval of hers and bo's registry approval of his,
    and takes each from someone who wrote neither (F1); `store verify` calls both intact and
    lists no NUL byte (F3)."""
    release = before()
    evidence = Evidence()
    uploaded = copied(CLINICAL_DIR, UPLOADED, tmp_path / "uploaded")
    published = load_agent(copied(TRIAGE_DIR, PULLED, tmp_path / "published", version="0.1.0"))
    with served_registry(str(tmp_path / "registry.db")) as registry:
        with RegistryClient(registry.url, registry.token) as hub:
            hub.push(published, registry.key)
        with older_engine(release, tmp_path / BEFORE) as engine:
            answered(engine.step("open", target=db_target))
            mine = answered(
                engine.step("admit", org=ORG_A, files=sent(covered(uploaded)), by=person("ada"))
            )
            his = answered(
                engine.step(
                    "admit_pulled",
                    org=ORG_A,
                    ref=f"{PULLED}@0.1.0",
                    registry=registry.url,
                    by=person("bo"),
                )
            )
            theirs = {
                version["digest"]: answered(
                    engine.step(
                        "evaluate",
                        org=ORG_A,
                        digest=version["digest"],
                        by=person("cy"),
                        dataset=DATASET,
                    )
                )
                for version in (mine, his)
            }
    named = {UPLOADED: load_agent(uploaded).digest, PULLED: published.digest}
    evidence.add(
        f"{BEFORE} admitted {mine['agent_id']} {mine['digest']} and {his['agent_id']} "
        f"{his['digest']}; this tree names them {named}"
    )
    evidence.add(f"{BEFORE}'s jobs: {[(j['state'], j['report_id']) for j in theirs.values()]}")
    evidence.add(f"the database brought to this tree's mark: {bring_to_current(db_target)}")
    with signed_in(db_target, monkeypatch) as (client, db):
        author = member(db, org=ORG_A, roles=["agent_author"], sub="cy")
        governance = member(db, org=ORG_A, roles=["governance"], sub="dee")
        ada = member(db, org=ORG_A, roles=["governance"], sub="ada")
        bo = member(db, org=ORG_A, roles=["governance"], sub="bo")
        promoted: dict[str, Any] = {}
        for version in (mine, his):
            here = job_here(client, version["digest"], author)
            earlier = theirs[version["digest"]]
            for draft, current in ((here, earlier), (earlier, here)):
                compared = client.get(
                    "/api/store/comparisons",
                    params={"draft": draft["id"], "current": current["id"]},
                    headers=author,
                )
                assert compared.status_code == 200, compared.text
                assert compared.json()["dataset"]["paired"] == here["total"] == earlier["total"]
            reports = [earlier["report_id"], here["report_id"]]
            made = client.post(
                "/api/store/promotions",
                json={"version": version["digest"], "reports": reports, "reference": REFERENCE},
                headers=governance,
            )
            promoted[version["agent_id"]] = (here["state"], made.status_code, made.text[:200])
        evidence.add(f"this tree's jobs, and promotions on both reports: {promoted}")
        listed = client.get("/api/agents", headers=governance)
        assert listed.status_code == 200, listed.text
        served = {agent["id"]: agent["digest"] for agent in listed.json()}
        evidence.add(f"served here: { {agent_id: served.get(agent_id) for agent_id in named} }")
        governed = {"agent_id": UPLOADED, "reference": REFERENCE}
        pulled = {"agent_id": PULLED, "agent_digest": his["digest"], "reference": REFERENCE}
        own = [
            client.post("/api/governance", json=governed, headers=ada),
            client.post("/api/registry-approvals", json=pulled, headers=bo),
        ]
        others = [
            client.post("/api/governance", json=governed, headers=governance),
            client.post("/api/registry-approvals", json=pulled, headers=governance),
        ]
        evidence.add(f"approved by their authors: {[(a.status_code, a.text[:90]) for a in own]}")
        evidence.add(f"approved by another: {[(a.status_code, a.text[:90]) for a in others]}")
    verified = current_command("store", "verify", "--db", db_target)
    evidence.add(f"mendari store verify: exit {verified.returncode}: {said(verified)}")
    found = json.loads(verified.stdout) if verified.returncode == 0 else {}
    chain = verify_with_current(db_target)
    evidence.add(f"the chain, verified by this tree: {chain.get('ok')}")
    assert (
        mine["digest"] == named[UPLOADED]
        and his["digest"] == named[PULLED]
        and all(job["state"] == "done" for job in theirs.values())
        and {agent_id: shown[:2] for agent_id, shown in promoted.items()}
        == {UPLOADED: ("done", 201), PULLED: ("done", 201)}
        and all(served.get(agent_id) == digest for agent_id, digest in named.items())
        and [answer.status_code for answer in own] == [403, 403]
        and all("author" in answer.json()["detail"] for answer in own)
        and [answer.status_code for answer in others] == [201, 201]
        and found.get("ok") is True
        and found.get("problems") == []
        and found.get("versions") == 2
        and found.get("nul_bytes", {}).get("versions") == []
        and chain.get("ok") is True
    ), f"versions {BEFORE} admitted with no NUL byte, here:\n{evidence}"


def test_an_authors_benchmark_and_the_window_0_3_1_served_stay_the_agents_here(
    db_target: str, tmp_path: Path
) -> None:
    """(a), the second review's F8. 0.3.1 measures a copy of the triage fixture and writes its
    benchmark, and 0.3.1's server serves the copy and decides twice, recording the build and
    providers it ran. This tree's monitoring compares that benchmark against them, as 0.3.1's
    own monitoring does, and its window starts where 0.3.1's server started; this tree's card
    shows the benchmark as the agent's own."""
    release = before()
    evidence = Evidence()
    agents = tmp_path / "agents"
    root = copied(TRIAGE_DIR, "mendari-test/triage", agents / "triage", benchmark=BENCHMARK)
    (root / "evals").mkdir(exist_ok=True)
    cli = tmp_path / "cli"
    measured = older_command(
        release, cli, "eval", str(root), "--dataset", "test", "--out", str(root / BENCHMARK)
    )
    evidence.add(f"{BEFORE} measured it: exit {measured.returncode}")
    agent = load_agent(root)
    found = {"MENDARI_AGENTS_PATH": str(agents)}
    decided = []
    with older_server(release, db_target, tmp_path / "server", found) as server:
        for text in ("Please refill my lisinopril.", "Can I move my appointment to Friday?"):
            answer = server.http.post(f"/api/agents/{agent.id}/decide", json=message(text))
            assert answer.status_code == 200, answer.text
            decided.append(answer.json()["agent"]["digest"])
    with AuditStore(db_target, read_only=True) as store:
        report = monitor(store, agent, providers=recorded_providers(store, agent))
    benchmarked = json.loads((root / BENCHMARK).read_text())["agent"]["digest"]
    evidence.add(f"{BEFORE}'s benchmark names {benchmarked}; its server decided as {decided}")
    evidence.add(f"this tree names it {agent.digest}")
    evidence.add(
        f"this tree's monitoring: benchmark {report['benchmark']['reason'] or 'comparable'}, "
        f"since {report['configuration_since']}, "
        f"{report['last_7_days']['decisions']} decisions in its last 7 days"
    )
    theirs = older_command(
        release, cli, "monitor", "--agent", str(root), "--db", db_target, env=found
    )
    evidence.add(f"{BEFORE}'s monitoring: exit {theirs.returncode}: {said(theirs)}")
    card = card_of(agent)
    assert (
        measured.returncode == 0
        and benchmarked == agent.digest
        and decided == [agent.digest, agent.digest]
        and report["benchmark"]["comparable"] is True
        and report["benchmark"]["reason"] is None
        and report["configuration_since"] is not None
        and report["last_7_days"]["decisions"] == 2
        and theirs.returncode == 0
        and "No published benchmark." not in card
        and "This benchmark was measured on" not in card
    ), f"an author's benchmark and {BEFORE}'s window, here:\n{evidence}"


# -- (b) a version 0.3.1 admitted with one ---------------------------------------------------------


def test_a_version_0_3_1_admitted_with_a_nul_byte_loads_nowhere_here_and_is_counted(
    db_target: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """0.3.1 admits a copy of the clinical-review fixture with a NUL byte in a covered file, runs
    a job on it, promotes it on that report and approves it for automation: it serves it. This
    tree, deployed on the database, does not load it, naming the file: `clinic-a` is not served
    it and the System view names it. `store verify` lists it with 0.3.1's approval and calls it
    intact. 0.3.1, deployed again, serves it again."""
    release = before()
    evidence = Evidence()
    files = {**covered(copied(CLINICAL_DIR, UPLOADED, tmp_path / "held")), **HELD}
    with older_engine(release, tmp_path / BEFORE) as engine:
        answered(engine.step("open", target=db_target))
        held = answered(engine.step("admit", org=ORG_A, files=sent(files), by=person("ada")))
        digest = held["digest"]
        job = answered(
            engine.step("evaluate", org=ORG_A, digest=digest, by=person("ada"), dataset=DATASET)
        )
        answered(
            engine.step(
                "promote",
                org=ORG_A,
                digest=digest,
                approver=person("dee"),
                reports=[job["report_id"]],
            )
        )
        approval = answered(
            engine.step(
                "approve",
                org=ORG_A,
                agent_id=UPLOADED,
                digest=digest,
                risk_level=2,
                approver=person("dee"),
            )
        )
        served_before = answered(engine.step("served", org=ORG_A))
    evidence.add(
        f"{BEFORE} admitted {digest}, promoted it, approved it ({approval['id']}), and serves "
        f"{served_before}"
    )
    evidence.add(f"the database brought to this tree's mark: {bring_to_current(db_target)}")
    with signed_in(db_target, monkeypatch) as (client, db):
        viewer = member(db, org=ORG_A, roles=["viewer"], sub="eve")
        listed = client.get("/api/agents", headers=viewer)
        assert listed.status_code == 200, listed.text
        served_here = [agent["id"] for agent in listed.json() if agent["id"] == UPLOADED]
        admin = member(db, org=ORG_A, roles=["admin"], sub="fay")
        checks = client.get("/api/system/checks", headers=admin)
        assert checks.status_code == 200, checks.text
        (agents_check,) = [check for check in checks.json()["checks"] if check["key"] == "agents"]
    evidence.add(f"served here: {served_here or 'none'}; the System view: {agents_check}")
    try:
        with AuditStore(db_target, read_only=True) as store:
            AgentStore(store, scratch=tmp_path / "scratch").load(ORG_A, digest)
        refused = ""
    except MendariError as error:
        refused = str(error)
    evidence.add(f"loaded here: {refused or 'loaded'}")
    verified = current_command("store", "verify", "--db", db_target)
    evidence.add(f"mendari store verify: exit {verified.returncode}: {said(verified)}")
    found = json.loads(verified.stdout) if verified.returncode == 0 else {}
    with older_engine(release, tmp_path / "again") as engine:
        reopened = engine.step("open", target=db_target)
        served_again = engine.step("served", org=ORG_A) if reopened.ok else reopened
    evidence.add(f"{BEFORE}, deployed again: {served_again.summary()}")
    counted = found.get("nul_bytes", {})
    assert (
        served_before == {UPLOADED: {"digest": digest}}
        and not served_here
        and agents_check["state"] == "attention"
        and f"did not load and is not served: {UPLOADED}" in agents_check["detail"]
        and "notes/build.txt: holds a NUL byte" in refused
        and found.get("ok") is True
        and found.get("problems") == []
        and counted.get("versions")
        == [
            {
                "org": ORG_A,
                "agent_id": UPLOADED,
                "version": held["version"],
                "digest": digest,
                "path": "notes/build.txt",
            }
        ]
        and [(a["kind"], a["id"]) for a in counted.get("approvals", [])]
        == [("governance", approval["id"])]
        and not served_again.ok  # fenced: going back is a restore (ADR-0028)
    ), f"a version {BEFORE} admitted with a NUL byte, here and back:\n{evidence}"


# -- (c) this tree's registry, served to 0.3.1 -----------------------------------------------------


def test_this_trees_registry_served_to_0_3_1_names_refuses_and_takes_its_tickets(
    db_target: str, tmp_path: Path
) -> None:
    """This tree's registry, on the database, served over HTTP. 0.3.1 pulls a version this tree
    published, under the digest this tree computes. 0.3.1's push of a version with a NUL byte in
    a covered file is refused naming the file, and the same push without it is published. A
    site's ticket 0.3.1 opens (its signature, its client) is reported here, and corrected here:
    the correction supersedes the report, and the agent's tickets count both, under that version
    and digest (F4)."""
    release = before()
    evidence = Evidence()
    first = load_agent(copied(TRIAGE_DIR, PULLED, tmp_path / "first", version="0.1.0"))
    pushed = copied(TRIAGE_DIR, PULLED, tmp_path / "pushed", version="0.2.0")
    namespace, name = PULLED.split("/")
    with served_registry(db_target) as registry:
        with RegistryClient(registry.url, registry.token) as hub:
            hub.push(first, registry.key)
        cli = tmp_path / "cli"
        pull = older_command(release, cli, "pull", f"{PULLED}@0.1.0", "--registry", registry.url)
        evidence.add(f"{BEFORE} mendari pull: exit {pull.returncode}: {said(pull)}")
        login = older_command(
            release, cli, "login", "--registry", registry.url, "--token", registry.token
        )
        assert login.returncode == 0, said(login)
        key = tmp_path / "publisher.pem"
        key.write_bytes(registry.key_pem)
        push = ["push", str(pushed), "--key", str(key), "--registry", registry.url]
        (pushed / "notes").mkdir()
        (pushed / "notes" / "build.txt").write_bytes(HELD["notes/build.txt"])
        refused = older_command(release, cli, *push)
        (pushed / "notes" / "build.txt").write_bytes(b"made here")
        taken = older_command(release, cli, *push)
        evidence.add(f"{BEFORE} mendari push, with one: exit {refused.returncode}: {said(refused)}")
        evidence.add(f"{BEFORE} mendari push, without: exit {taken.returncode}: {said(taken)}")
        operator = registry.operator
        record = operator.register_site(org="north-health", name="North (synthetic)", by="user:1")
        made = site_signing.init_site(record["id"], directory=tmp_path / "site")
        operator.add_site_key(record["id"], made["public_pem"], made["proof"], org=None, by="o")
        operator.decide_site(record["id"], verify=True, by="user:2", note="ok", by_org=None)
        site = site_signing.Site(tmp_path / "site")
        report = shareable(evaluation(Decision(first), resolve_dataset(first, "test")).ledger)
        fields = {
            "agent": report["agent"],
            "configuration": {slot: p["variant"] for slot, p in report["providers"].items()},
            "remote_consent": report["remote_consent"],
            "commitment": site.commitment(json.dumps(report["dataset"]).encode()),
            "n": report["dataset"]["n"],
        }
        with older_engine(release, tmp_path / "site-engine") as engine:
            opened = engine.step(
                "ticket", registry=registry.url, site=str(tmp_path / "site"), fields=fields
            )
        evidence.add(f"{BEFORE} asked for a ticket: {opened.summary()}")
        issued = answered(opened)
        with RegistryClient(registry.url) as hub:
            shared = hub.submit(
                site.sign(
                    site_signing.SUBMISSION, {"ticket": issued["ticket"]["id"], "report": report}
                ),
                issued["submit_secret"],
            )
            again = hub.request_ticket(
                site.sign(site_signing.TICKET_REQUEST, {**fields, "supersedes": shared["id"]})
            )
            corrected = hub.submit(
                site.sign(
                    site_signing.SUBMISSION, {"ticket": again["ticket"]["id"], "report": report}
                ),
                again["submit_secret"],
            )
        evidence.add(f"reported here: {shared['id']}, corrected by {corrected['id']}")
        listed = sorted(
            (
                (r["version"], r.get("supersedes"), r.get("superseded_by"))
                for r in operator.reports(namespace, name)["reports"]
            ),
            key=str,
        )
        grouped = [
            (t["version"], t["digest"], t["reported"], t["unreported"])
            for t in operator.agent_tickets(namespace, name)
        ]
        evidence.add(f"reports: {listed}; tickets: {grouped}")
        checked = operator.verify(nul_bytes=True)
        evidence.add(f"registry verify: ok {checked['ok']}, nul_bytes {checked['nul_bytes']}")
    assert (
        pull.returncode == 0
        and first.digest in pull.stdout
        and refused.returncode != 0
        and "notes/build.txt: holds a NUL byte" in said(refused)
        and taken.returncode == 0
        and issued["ticket"]["digest"] == first.digest
        and listed
        == sorted([("0.1.0", None, corrected["id"]), ("0.1.0", shared["id"], None)], key=str)
        and grouped == [("0.1.0", first.digest, 2, 0)]
        and checked["ok"] is True
        and checked["nul_bytes"] == []
    ), f"this tree's registry, served to {BEFORE}:\n{evidence}"


# -- (d) a hold set by either release --------------------------------------------------------------


def test_a_hold_0_3_1_set_holds_this_trees_decisions_by_the_one_name_both_compute(
    db_target: str, tmp_path: Path
) -> None:
    """Both releases serve one set of files from disk: a copy of the demo agent 0.3.1 bundles,
    under an id of its own, so that neither serves the agent it bundles. 0.3.1's server automates
    a refill with it, recording the build it ran, and 0.3.1 holds that build (`mendari automation
    hold --digest`, the name it computed). The database is brought to this tree's mark: this
    tree's decision of the same refill waits for a person, on that hold; lifted here, this tree
    automates the refill again. 0.3.1, fenced since the migration, decides nothing. The chain
    verifies."""
    release = before()
    evidence = Evidence()
    agents = tmp_path / "agents"
    copied(bundled_by(release) / "portal-message-agent", DEMO_COPY, agents / "demo-copy")
    found = {"MENDARI_AGENTS_PATH": str(agents)}
    automated = tmp_path / "automated.json"
    automated.write_text(json.dumps(AUTOMATED))
    decide = ["decide", DEMO_COPY, "--input", str(automated), "--db", db_target]
    hold = ["automation", "hold", "--all-orgs", "--agent", DEMO_COPY, "--reason", "synthetic"]
    cli = tmp_path / "cli"
    with older_server(release, db_target, tmp_path / "server", found) as server:
        first = server.http.post(f"/api/agents/{DEMO_COPY}/decide", json=AUTOMATED)
    assert first.status_code == 200, first.text
    theirs = str(first.json()["agent"]["digest"])
    set_there = older_command(release, cli, *hold, "--digest", theirs, "--db", db_target, env=found)
    assert set_there.returncode == 0, said(set_there)
    held_there = json.loads(set_there.stdout)
    evidence.add(f"the database brought to this tree's mark: {bring_to_current(db_target)}")
    here = json.loads(current_command(*decide, env=found).stdout)
    lifted = current_command("automation", "lift", held_there["id"], "--db", db_target, env=found)
    free = json.loads(current_command(*decide, env=found).stdout)
    ours = str(free["agent"]["digest"])
    there = older_command(release, cli, *decide, env=found)
    for who, answer in (
        (f"{BEFORE}'s server", first.json()),
        (f"this tree, under {BEFORE}'s hold {held_there['id']}", here),
        (f"this tree, after it lifted that hold (exit {lifted.returncode})", free),
    ):
        evidence.add(f"{who}: {answer.get('outcome')} {answer.get('reasons')}")
    evidence.add(f"{BEFORE} after the migration: exit {there.returncode}: {said(there)}")
    verified = verify_with_current(db_target)
    evidence.add(f"the chain, verified by this tree: {verified.get('ok')}")
    assert (
        first.json()["outcome"] == "AUTO"
        and theirs == ours
        and here["outcome"] == "HUMAN_REVIEW"
        and f"automation is on hold: hold {held_there['id']}" in here["reasons"]
        and lifted.returncode == 0
        and free["outcome"] == "AUTO"
        and there.returncode != 0
        and verified.get("ok") is True
    ), f"a hold set by either release:\n{evidence}"
