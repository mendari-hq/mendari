# SPDX-License-Identifier: Apache-2.0
"""A regression test for each fixed bug in live code that had none (survey §3.2, wave W12).

Each test names the commit that fixed its bug and fails if that fix is undone (each was run
with its fix taken out). The bugs in the dashboard's scripts are held in
`tests/browser/test_bug_history.py`. Everything is synthetic.

Not here, and why:
- 00ea584a (an evaluation report without a digest): `tests/test_chain_orgs.py` holds it.
- 2e954a12 (opentelemetry-api below 1.46): the bound was lifted since; nothing to hold.
- c1182b00 (code and display agreeing in the trial site's synthetic data) and 3a87397e (the
  agents-only change's audit items): the data and features they fixed are gone.
- The Hub's (`hub/`, Next.js) are held by its own tests, which CI's hub-site job runs on a
  build of the site against a seeded registry (`npm test`, `hub/tests/`):
  - 8e0efb1c (a `loading.tsx` streamed every page, so an unknown agent answered 200 and the
    policy's nonce was lost; the search results' headings): `smoke.spec.ts`, "an unknown agent
    is a 404 page" and `.results h3`; `headers.spec.ts`, the strict CSP on every page, the 404
    pages among them.
  - b405e05a (each share of cases as k of n): `figures.spec.ts` (`lib/figures.ts` against the
    3,003 figures Python prints, `tests/fixtures/shown.json`) and `smoke.spec.ts` (k of n with
    its interval, no bare percentage). Its leaderboard is gone from the Hub.
  - 23f56565 (unique row keys, critical labels named as on the card): the Hub's leaderboard it
    fixed is gone; what the registry serves for it, `critical_named`, is held by
    `tests/test_figures.py`.
"""

from __future__ import annotations

import ast
import copy
import json
import re
import shutil
import sqlite3
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml
from fastapi.testclient import TestClient

from mendari import Decision, load_agent
from mendari.core import card
from mendari.core.agent_store import AgentStore, StoreError
from mendari.core.audit import AuditStore
from mendari.core.origin import MARKER, ORIGIN_FORMAT
from mendari.core.registry import SearchPath, is_within, origin_of
from mendari.core.spec import Condition, Outcome
from mendari.evals.harness import evaluation, resolve_dataset
from mendari.hub import client as hub_client
from mendari.hub.archive import agent_files
from mendari.hub.registry import RegistryStore, create_registry_app
from mendari.server import pages
from mendari.server.app import create_app
from mendari.standards import terminology
from tests.conftest import ROOT, TRIAGE_DIR, message
from tests.support.registry import BILL, OUTSIDE_ID, outside_agent
from tests.test_registry_engine import outside_sorter

SRC = ROOT / "src" / "mendari"
INBOX = "mendari-test/triage"
DECIDE = f"/api/agents/{INBOX}/decide"
REFILL = "Hi, I need a refill on my lisinopril. I have about three pills left. Thanks"


# -- e1514c8e: an audit store closes every SQLite connection it opened --


@pytest.fixture
def connections(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[sqlite3.Connection]]:
    """Every SQLite connection opened while the test runs."""
    opened: list[sqlite3.Connection] = []
    connect = sqlite3.connect

    def counted(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        connection = connect(*args, **kwargs)
        opened.append(connection)
        return connection

    monkeypatch.setattr(sqlite3, "connect", counted)
    yield opened


def _is_closed(connection: sqlite3.Connection) -> bool:
    try:
        connection.execute("SELECT 1")
    except sqlite3.ProgrammingError:
        return True
    return False


def test_an_audit_store_closes_every_connection_it_opened(
    tmp_path: Path, connections: list[sqlite3.Connection], triage_agent: Any
) -> None:
    """e1514c8e: Python 3.13 warns of an unclosed connection; the suite's `warnings=error` held it
    only where the collector ran. Closing a store closes every connection it opened, in reading,
    writing and verifying."""
    with AuditStore(tmp_path / "audit.db") as store:
        result = Decision(triage_agent, store=store).decide(message(REFILL))
        assert store.get(result.id) is not None
        assert store.verify()["ok"]
    assert connections and all(_is_closed(c) for c in connections)


# -- 13f20b91: an asset's URL changes with its content --


def test_an_assets_stamp_follows_its_content(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """13f20b91: a deploy that changes a module must change the URL the page asks for, or a
    browser or CDN serves the old one. Only the changed module's stamp moves."""
    folder = tmp_path / "dashboard"
    shutil.copytree(pages.DASHBOARD_DIR, folder)
    monkeypatch.setattr(pages, "DASHBOARD_DIR", folder)
    monkeypatch.setattr(pages, "VENDOR_DIR", folder / "vendor")

    def stamps() -> dict[str, str]:
        found = re.findall(
            r'"/static/([\w.-]+\.(?:js|css))\?v=([0-9a-f]+)"', pages.versioned_page("index.html")
        )
        return dict(found)

    before = stamps()
    assert {"charts.js", "main.js"} <= before.keys()
    with (folder / "charts.js").open("a", encoding="utf-8") as module:
        module.write("\n// one more line\n")
    after = stamps()
    assert after["charts.js"] != before["charts.js"]
    assert {k: v for k, v in after.items() if k != "charts.js"} == {
        k: v for k, v in before.items() if k != "charts.js"
    }


# -- 9278ddde: a rule with no confidence floor shows none --


@pytest.mark.parametrize(
    ("condition", "shown"),
    [
        (Condition(question="urgency", labels=["yes"]), "urgency is yes"),
        (Condition(question="urgency", labels=["yes"], min_confidence=0.0), "urgency is yes"),
        (
            Condition(question="urgency", labels=["yes"], min_confidence=0.8),
            "urgency is yes (p ≥ 0.80)",
        ),
    ],
)
def test_a_rule_without_a_confidence_floor_shows_none(condition: Condition, shown: str) -> None:
    """9278ddde: the card printed "(p ≥ 0.00)" for every rule that set no floor."""
    assert card._condition(condition).replace("`", "") == shown


# -- c0076e91: the Brier score squares by multiplying --


@pytest.mark.parametrize(
    ("module", "function"),
    [("evals/metrics.py", "brier"), ("evals/stats.py", "brier_reliability")],
)
def test_the_brier_score_squares_by_multiplying(module: str, function: str) -> None:
    """c0076e91: `** 2` calls the platform's `pow`, whose last bit differs between platforms, so
    a report's hash did too. The Brier functions square with a multiply."""
    tree = ast.parse((SRC / module).read_text(encoding="utf-8"))
    (found,) = [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == function]
    powers = [n for n in ast.walk(found) if isinstance(n, ast.BinOp) and isinstance(n.op, ast.Pow)]
    assert not powers, ast.unparse(powers[0])


# -- 02dcc108: a compose default an empty value can turn off --


def test_the_sandboxs_cds_clients_can_be_turned_off_with_an_empty_value() -> None:
    """02dcc108: `${X:-default}` puts the default back for an empty value, so `X=` could not turn
    the sandbox's registered client off; `${X-default}` keeps an empty value empty."""
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    said = [
        service["environment"]["MENDARI_CDS_CLIENTS"]
        for service in compose["services"].values()
        if "${MENDARI_CDS_CLIENTS" in str(service.get("environment", {}).get("MENDARI_CDS_CLIENTS"))
    ]
    assert said and all(value.startswith("${MENDARI_CDS_CLIENTS-") for value in said), said


# -- aaae9d02: a recall's severity is one of four words; an evaluation measures the agent --


@pytest.mark.parametrize("severity", ["<script>alert(1)</script>", 3, None, ["high"], "HIGH"])
def test_a_recall_of_an_unknown_severity_is_named_unknown(tmp_path: Path, severity: Any) -> None:
    """aaae9d02: the reason repeated a registry's severity as it came, any text at all."""
    agent = outside_sorter(tmp_path)
    record = {"format": ORIGIN_FORMAT, "yank": {"severity": severity, "reason": "synthetic"}}
    (agent.root / MARKER).write_text(json.dumps(record))
    result = Decision(agent, origin_approval=lambda _: True).decide(BILL)
    assert result.outcome is Outcome.HUMAN_REVIEW
    assert "automation is on hold: recalled by its registry (unknown)" in result.reasons
    assert not any("script" in reason for reason in result.reasons)


def test_an_evaluation_over_http_measures_a_pulled_agents_own_policy(tmp_path: Path) -> None:
    """aaae9d02: the evaluation route capped an agent from a registry as serving does, so its
    report showed no automation at all; `mendari eval` and the route measure the agent's own
    policy (`origin_cap=False`), and serving still holds it."""
    outside_agent(tmp_path / "pulled")
    client = TestClient(
        create_app(db_path=tmp_path / "e.db", agents_paths=[SearchPath(tmp_path / "pulled", "hub")])
    )
    report = client.post(f"/api/agents/{OUTSIDE_ID}/evals", json={"dataset": "test", "limit": 5})
    assert report.status_code == 200, report.text[:300]
    assert report.json()["decisions"]["outcome_counts"]["AUTO"] > 0
    served = client.post(f"/api/agents/{OUTSIDE_ID}/decide", json=BILL).json()
    assert served["outcome"] == "HUMAN_REVIEW"


# -- 5c71601d: a registry search by risk over a version with no risk recorded --


@pytest.mark.parametrize("risk", [{}, {"risk": None}, {"risk": {}}])
def test_a_search_by_risk_passes_over_a_version_with_none_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, risk: dict[str, Any]
) -> None:
    """5c71601d: `?risk=` read `item["risk"]["level"]`, a KeyError (500) on a version stored
    before risk was recorded."""
    item = {"id": "someone/old", "agent_name": "Old", "summary": "", "questions": [], **risk}
    monkeypatch.setattr(RegistryStore, "latest", lambda self, viewer=None: [item])
    with TestClient(create_registry_app(tmp_path / "registry.db")) as client:
        answer = client.get("/v1/search", params={"risk": 2})
    assert (answer.status_code, answer.json()) == (200, [])


# -- 95651089: the registry's app closes the store it opened, and only that --


def test_the_registry_app_closes_the_store_it_opened_and_no_other(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """95651089: the app left its own store's Postgres pool to the collector."""
    closed: list[RegistryStore] = []
    close = RegistryStore.close

    def counted(self: RegistryStore) -> None:
        closed.append(self)
        close(self)

    monkeypatch.setattr(RegistryStore, "close", counted)
    with TestClient(create_registry_app(tmp_path / "own.db")) as client:
        assert client.get("/v1/health").status_code == 200
    assert len(closed) == 1
    given = RegistryStore(tmp_path / "given.db")
    with TestClient(create_registry_app(store=given)) as client:
        assert client.get("/v1/health").status_code == 200
    assert closed[1:] == []  # the mounting engine's store is the engine's to close
    given.close()


# -- 5bdc9650: a hold set while one is being read is not forgotten --


def test_a_hold_set_while_holds_are_being_read_takes_effect_at_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """5bdc9650: a decision that read "no hold" just before a hold was set here kept that answer
    in the cache after the hold cleared it, so the next decisions automated for a few seconds."""
    client = TestClient(create_app(db_path=tmp_path / "h.db", providers={"screen": "agent"}))
    reading, proceed = threading.Event(), threading.Event()
    hold_for = AuditStore.hold_for

    def slow(self: AuditStore, *args: Any, **kwargs: Any) -> Any:
        found = hold_for(self, *args, **kwargs)
        if not reading.is_set():  # the first read: it waits while the hold is set
            reading.set()
            assert proceed.wait(30)
        return found

    monkeypatch.setattr(AuditStore, "hold_for", slow)
    first: list[Any] = []
    worker = threading.Thread(
        target=lambda: first.append(client.post(DECIDE, json=message(REFILL)))
    )
    worker.start()
    assert reading.wait(30)
    hold = client.post("/api/holds", json={"agent_id": INBOX, "reason": "set meanwhile"})
    proceed.set()
    worker.join(30)
    assert hold.status_code == 201, hold.text
    assert first[0].status_code == 200  # it read before the hold: it may automate
    after = client.post(DECIDE, json=message(REFILL)).json()
    assert after["outcome"] == "HUMAN_REVIEW"
    assert f"automation is on hold: hold {hold.json()['id']}" in after["reasons"]


# -- 97ab95ea: a benchmark the card cannot read is not shown, never a crash --


@pytest.fixture(scope="module")
def triage_report() -> dict[str, Any]:
    """An evaluation report of the triage fixture, as a benchmark is published."""
    agent = load_agent(TRIAGE_DIR)
    report = evaluation(Decision(agent), resolve_dataset(agent, "test")).report
    assert card._shown(report) == (report, None)  # the card shows it as it is
    return report


@pytest.mark.parametrize("agent_block", [None, "1.0.0", ["1.0.0"]])
def test_a_benchmark_without_its_agent_block_is_not_shown(
    triage_report: dict[str, Any], agent_block: Any
) -> None:
    """97ab95ea: the shape check skipped the block naming the version a benchmark was measured
    on, so one without it made the card (and the agent's detail route) fail."""
    benchmark = copy.deepcopy(triage_report)
    if agent_block is None:
        del benchmark["agent"]
    else:
        benchmark["agent"] = agent_block
    shown, problem = card._shown(benchmark)
    assert shown is None and problem is not None and problem.startswith("not an evaluation report")


# -- d414386d: the store's scratch folder is named by the digest it holds --


def test_a_loaded_versions_folder_is_named_by_the_stored_digest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """d414386d: the folder a version is written to took its name from the caller's digest
    (CodeQL's path injection). However the row is found, the folder is named by the row's."""
    store = AuditStore(tmp_path / "s.db")
    agents = AgentStore(store, scratch=tmp_path / "scratch")
    files = {p.relative_to(TRIAGE_DIR).as_posix(): p.read_bytes() for p in agent_files(TRIAGE_DIR)}
    stored = agents.put("clinic-a", files, by="user-1", source="upload")
    with pytest.raises(StoreError):
        agents.load("clinic-a", "../../outside")
    found = agents.version
    monkeypatch.setattr(agents, "version", lambda org, digest: found(org, stored.digest))
    agent = agents.load("clinic-a", "../../outside")
    assert agent.digest == stored.digest
    made = [p.name for p in (tmp_path / "scratch").iterdir()]
    assert made == [stored.digest.replace(":", "-")]
    assert not (tmp_path / "outside").exists()
    store.close()


# -- f9935581: a folder is told by the file it is, not by how its path is spelt --


def test_a_pulled_agents_folder_is_told_by_the_file_it_is_however_its_path_is_spelt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """f9935581: on a volume that ignores case, an agent in the registry cache reached through
    another spelling of its path was taken for a local one (so neither capped nor bounded)."""
    cache = tmp_path / "Cache"
    (cache / "someone" / "sorter").mkdir(parents=True)
    other = tmp_path / "CACHE" / "someone" / "sorter"
    if not other.exists():
        pytest.skip("this volume tells case apart: one folder has one spelling")
    monkeypatch.setattr(hub_client, "agents_cache", lambda: cache)
    assert origin_of(cache / "someone" / "sorter") == "hub"
    assert origin_of(other) == "hub"
    assert is_within(other, cache) and origin_of(tmp_path) == "local"


def test_a_folder_spelt_another_way_resolve_keeps_is_told_by_the_file_it_is(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """f9935581, on any volume: the test above needs one that ignores case (CI's do not). Here
    the second spelling is a link that `resolve` is made to leave as it is, as it leaves a
    spelling in another case or under a second name for the same volume: only the file it is
    (`samefile`) tells the folder."""
    cache = tmp_path / "cache"
    (cache / "someone" / "sorter").mkdir(parents=True)
    alias = tmp_path / "alias"
    alias.symlink_to(cache, target_is_directory=True)
    other = alias / "someone" / "sorter"
    monkeypatch.setattr(hub_client, "agents_cache", lambda: cache)
    monkeypatch.setattr(Path, "resolve", lambda self, strict=False: self.absolute())
    assert not other.is_relative_to(cache)  # the spelling alone says nothing
    assert origin_of(other) == "hub"
    assert is_within(other, cache) and is_within(alias, cache)
    assert origin_of(tmp_path) == "local" and not is_within(tmp_path / "elsewhere", cache)


# -- a1811d29: no markdown Mendari publishes looks like an HTML tag --


def test_no_published_terminology_text_looks_like_an_html_tag() -> None:
    """a1811d29: the HL7 validator warns on markdown holding `<kind>:<id>`, read as a tag."""
    tag = re.compile(r"<[A-Za-z/!][^>]*>")
    published = terminology.resources([]) + terminology.sandbox_resources()
    texts = [
        (resource["resourceType"], resource.get("id"), key, value)
        for resource in published
        for key, value in resource.items()
        if key in ("description", "purpose", "copyright") and isinstance(value, str)
    ]
    assert texts
    assert [t for t in texts if tag.search(t[3])] == []


# -- 65b6f232 (as the survey names it): every operation has an id of its own --


@pytest.mark.parametrize("registry", [False, True])
def test_every_operation_id_is_unique(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registry: bool
) -> None:
    """A second route under one operationId makes generated clients drop one of them."""
    if registry:
        monkeypatch.setenv("MENDARI_REGISTRY", "on")
    document = create_app(db_path=tmp_path / "o.db", agents_paths=[TRIAGE_DIR]).openapi()
    ids = [
        operation["operationId"]
        for path in document["paths"].values()
        for operation in path.values()
        if isinstance(operation, dict) and "operationId" in operation
    ]
    assert ids and len(ids) == len(set(ids)), sorted(i for i in ids if ids.count(i) > 1)
