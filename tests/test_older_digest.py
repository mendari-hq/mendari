# SPDX-License-Identifier: Apache-2.0
"""ADR-0034 across releases (its Test plan, 4): the latest published release beside this tree on
one database and one registry (`tests/support/older.py`'s `LATEST`, from PyPI, pinned; ADR-0028,
point 5, and its note of 2026-12-15). Both name an agent by one digest of one set of files, so
what one admitted, measured, published or held is the same agent's to the other. `uv run pytest
-m older`, with `tests/test_older_releases.py`.

- **(a) A version the release admitted** keeps its name here once the store migrates to this
  tree's mark (`mendari migrate`): this tree serves it under the digest the release computed;
  whoever wrote it, or added it from a registry, approves it on neither route (first review,
  F1); a job here and a report the release made both count toward its promotion (F2); `mendari
  store verify` calls it intact and lists no NUL byte (F3). The release, deployed again after
  it, is refused the store it cannot write: nothing changes. An author's benchmark and the
  window the release's server started stay the agent's here (second review, F8), shown on an
  agent from disk: a store version keeps no benchmark and records no deployment.
- **(b) This tree's registry, served to the release over HTTP:** the release pulls a version
  under the digest this tree computes and pushes one of its own; a site ticket it opens is
  reported and corrected here (first review, F4).
- **(c) A hold** the release set holds this tree's decisions, by the one name both compute
  (second review, F3), on one set of files both serve from disk: a copy of the demo agent the
  release bundles, so that the name compared is of the same files whatever either bundles.
  The store migrates between the two, and the release's decision after it is refused.

A version held before ADR-0034 with a NUL byte in a covered file, which a release up to 0.3.1
admitted, is made here as that release left it: `tests/test_nul_bytes.py`.

Each scenario records what it saw and asserts once, so a failure reports every number. Every
agent is a copy of a synthetic fixture; every message, dataset and site is synthetic."""

from __future__ import annotations

import base64
import contextlib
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
from mendari.core.audit import ENGINE_SCHEMA
from mendari.core.card import card_of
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
    LATEST,
    Evidence,
    Reply,
    bundled_by,
    current_command,
    older_command,
    older_engine,
    older_server,
    served_registry,
    verify_with_current,
)
from tests.support.registry import HTTPS
from tests.support.released import catalog, contents
from tests.test_auth import IDP
from tests.test_older_releases import installed
from tests.test_store_uploads import _env

pytestmark = pytest.mark.older

BEFORE = LATEST.version
ORG_A = "clinic-a"
UPLOADED = f"{ORG_A}/clinical-review"  # risk level 2: a governance approval is its route
PULLED = "mendari/inbox-router"  # from a registry: a registry approval is its route
# A copy of the demo agent the release bundles, which both serve from disk (scenario c).
DEMO_COPY = "mendari-test/portal-message-copy"
DATASET = "examples"  # each fixture's own, of 12 cases: a job ends in a few slices
BENCHMARK = "evals/benchmark.json"  # an author's benchmark: an attestation, not covered
REFERENCE = "CAB-2026-12 (synthetic)"
# The demo agent automates a refill; held, a person decides it.
AUTOMATED = message("Please refill my lisinopril, I am running low.", subject="Refill")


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


# -- (a) a version the release admitted ------------------------------------------------------------


def test_a_version_the_release_admitted_keeps_its_name_its_authors_and_its_reports(
    db_target: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The release admits two versions into `clinic-a`'s store, one uploaded by ada (a copy of the
    clinical-review fixture, risk level 2) and one bo pulled from this tree's registry (a copy of
    the triage fixture), and runs a job on each. This tree, deployed on the database, runs a job
    on each too, and promotes each on both reports (F2); it serves each under the digest the release
    computed; it refuses ada's governance approval of hers and bo's registry approval of his,
    and takes each from someone who wrote neither (F1); `store verify` calls both intact and
    lists no NUL byte (F3). Between the two the store migrates, by this tree's named step; the
    release, deployed again, is refused the newer mark and writes nothing."""
    release = installed()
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
    migrated = current_command("migrate", "--db", db_target)
    evidence.add(f"mendari migrate: exit {migrated.returncode}: {said(migrated)}")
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
    before_again = catalog(db_target), contents(db_target)
    with older_engine(release, tmp_path / "again") as engine:
        reopened = engine.step("open", target=db_target)
    evidence.add(f"{BEFORE}, deployed again: {reopened.summary()}")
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
        and migrated.returncode == 0
        and not reopened.ok
        and f"/{ENGINE_SCHEMA.version}" in (reopened.error or "")
        and (catalog(db_target), contents(db_target)) == before_again
        and chain.get("ok") is True
    ), f"versions {BEFORE} admitted, here:\n{evidence}"


def test_an_authors_benchmark_and_the_window_the_release_served_stay_the_agents_here(
    db_target: str, tmp_path: Path
) -> None:
    """(a), the second review's F8. The release measures a copy of the triage fixture and writes its
    benchmark, and the release's server serves the copy and decides twice, recording the build and
    providers it ran. This tree's monitoring compares that benchmark against them, as the release's
    own monitoring does, and its window starts where the release's server started; this tree's card
    shows the benchmark as the agent's own."""
    release = installed()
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


# -- (b) this tree's registry, served to the release -----------------------------------------------


def test_this_trees_registry_served_to_the_release_names_and_takes_its_agents_and_tickets(
    db_target: str, tmp_path: Path
) -> None:
    """This tree's registry, on the database, served over HTTP. The release pulls a version this
    tree published, under the digest this tree computes, and publishes one of its own. A site's
    ticket it opens (its signature, its client) is reported here, and corrected here: the
    correction supersedes the report, and the agent's tickets count both, under that version and
    digest (F4)."""
    release = installed()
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
        taken = older_command(release, cli, *push)
        evidence.add(f"{BEFORE} mendari push: exit {taken.returncode}: {said(taken)}")
        operator = registry.operator
        theirs = (
            operator.version(namespace, name, "0.2.0")["digest"] if not taken.returncode else ""
        )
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
        and taken.returncode == 0
        and theirs == load_agent(pushed).digest
        and issued["ticket"]["digest"] == first.digest
        and listed
        == sorted([("0.1.0", None, corrected["id"]), ("0.1.0", shared["id"], None)], key=str)
        and grouped == [("0.1.0", first.digest, 2, 0)]
        and checked["ok"] is True
        and checked["nul_bytes"] == []
    ), f"this tree's registry, served to {BEFORE}:\n{evidence}"


# -- (c) a hold set by either release --------------------------------------------------------------


def test_a_hold_the_release_set_holds_this_trees_decisions_by_the_one_name_both_compute(
    db_target: str, tmp_path: Path
) -> None:
    """Both serve one set of files from disk: a copy of the demo agent the release bundles, under
    an id of its own, so that neither serves the agent it bundles. The release's server automates
    a refill with it, recording the build it ran, and the release holds that build (`mendari
    automation hold --digest`, the name it computed). This tree's decision of the same refill
    waits for a person, on that hold, once the store has migrated to this tree's mark; lifted
    here, this tree automates the refill again. The release's decision after it is refused the
    newer mark and writes nothing. The chain verifies."""
    release = installed()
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
    migrated = current_command("migrate", "--db", db_target)
    evidence.add(f"mendari migrate: exit {migrated.returncode}: {said(migrated)}")
    here = json.loads(current_command(*decide, env=found).stdout)
    lifted = current_command("automation", "lift", held_there["id"], "--db", db_target, env=found)
    free = json.loads(current_command(*decide, env=found).stdout)
    ours = str(free["agent"]["digest"])
    before_again = catalog(db_target), contents(db_target)
    again = older_command(release, cli, *decide, env=found)
    evidence.add(f"{BEFORE}, after this tree lifted it: exit {again.returncode}: {said(again)}")
    for who, answer in (
        (f"{BEFORE}'s server", first.json()),
        (f"this tree, under {BEFORE}'s hold {held_there['id']}", here),
        (f"this tree, after it lifted that hold (exit {lifted.returncode})", free),
    ):
        evidence.add(f"{who}: {answer.get('outcome')} {answer.get('reasons')}")
    verified = verify_with_current(db_target)
    evidence.add(f"the chain, verified by this tree: {verified.get('ok')}")
    assert (
        first.json()["outcome"] == "AUTO"
        and theirs == ours
        and here["outcome"] == "HUMAN_REVIEW"
        and f"automation is on hold: hold {held_there['id']}" in here["reasons"]
        and lifted.returncode == 0
        and free["outcome"] == "AUTO"
        and migrated.returncode == 0
        and again.returncode != 0
        and f"/{ENGINE_SCHEMA.version}" in said(again)
        and (catalog(db_target), contents(db_target)) == before_again
        and verified.get("ok") is True
    ), f"a hold set by either release:\n{evidence}"
