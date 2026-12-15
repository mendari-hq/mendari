# SPDX-License-Identifier: Apache-2.0
"""Automation holds (`AuditStore.hold_automation`): one switch that sends to a person every
decision it covers that would have been automated, set and lifted without a redeploy, chained in
the audit trail. A hold only ever lowers automation, and changes nothing else about a decision."""

from __future__ import annotations

from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from mendari import Agent
from mendari.cli import main
from mendari.core import failpoints
from mendari.core.audit import AuditStore
from mendari.core.decision import Outcome
from mendari.core.policy import apply_policy
from mendari.errors import ReviewError, StoreBusy
from mendari.providers import Answer, ProviderInfo
from mendari.server import serving
from mendari.server.app import create_app
from tests.conftest import message
from tests.support.platform import COMMUNICATION, PATIENT

INBOX = "mendari-test/triage"  # the agent these tests decide with
DECIDE = f"/api/agents/{INBOX}/decide"
REFILL = "Hi, I need a refill on my lisinopril. I have about three pills left. Thanks"
CHEST = "Crushing chest pain for 30 minutes, going down my left arm."
# The triage fixture's providers that automate (its policy's `automation_requires`): its screen's
# canned agent, which automates without sign-in, as a live one does.
SCREENED = {"screen": "agent"}
INFO = ProviderInfo(slot="test", variant="test", type="test")


def answered(team: str, confidence: float) -> dict[str, Answer]:
    """The triage fixture's answers: `team` at `confidence`, nothing urgent and nothing
    abusive, each surely."""

    def one(question: str, label: str, sure: float) -> Answer:
        return Answer(question, label, sure, {label: sure}, INFO)

    return {
        "destination": one("destination", team, confidence),
        "urgency": one("urgency", "no", 0.95),
        "abusive": one("abusive", "no", 0.95),
    }


def _id(hold: dict[str, Any] | None) -> str | None:
    return None if hold is None else str(hold["id"])


def test_a_hold_covers_what_it_names_and_nothing_else(db_target: str) -> None:
    with AuditStore(db_target) as store:
        agent = store.hold_automation(
            org="a", agent_id=INBOX, agent_digest=None, reason="checking", set_by="ops"
        )
        assert _id(store.hold_for(INBOX, "sha256:x", "a")) == agent["id"]
        assert store.hold_for(INBOX, "sha256:x", "b") is None  # another organization
        assert store.hold_for("mendari-test/clinical-review", "sha256:x", "a") is None
        digest = store.hold_automation(
            org="b", agent_id=INBOX, agent_digest="sha256:" + "1" * 64, reason="v", set_by="ops"
        )
        assert _id(store.hold_for(INBOX, "sha256:" + "1" * 64, "b")) == digest["id"]
        assert store.hold_for(INBOX, "sha256:" + "2" * 64, "b") is None  # another version
        everywhere = store.hold_automation(
            org=None, agent_id=None, agent_digest=None, reason="all", set_by="cli"
        )
        assert _id(store.hold_for("x/y", "sha256:z", "c")) == everywhere["id"]
        assert [h["id"] for h in store.holds("a")] == [agent["id"], everywhere["id"]]

        assert not store.lift_hold(everywhere["id"], lifted_by="a admin", org="a")  # not its own
        assert store.lift_hold(everywhere["id"], lifted_by="cli", org=None)
        assert store.lift_hold(agent["id"], lifted_by="a admin", org="a")
        assert not store.lift_hold(agent["id"], lifted_by="a admin", org="a")  # already lifted
        assert store.hold_for(INBOX, "sha256:x", "a") is None
        assert store.verify()["ok"] is True
        with store._db.session(exclusive=False) as db:
            events = [r["event"] for r in db.all("SELECT event FROM audit_events ORDER BY seq")]
        assert events.count("automation.held") == 3 and events.count("automation.lifted") == 2


def test_a_hold_needs_a_reason_and_a_digest_its_agent(tmp_path: Path) -> None:
    with AuditStore(tmp_path / "h.db") as store:
        for reason in ("", " ", "x" * 201):
            with pytest.raises(Exception, match="reason"):
                store.hold_automation(
                    org="a", agent_id=None, agent_digest=None, reason=reason, set_by="ops"
                )
        with pytest.raises(Exception, match="names its agent"):
            store.hold_automation(
                org="a", agent_id=None, agent_digest="sha256:" + "1" * 64, reason="r", set_by="o"
            )


@pytest.mark.parametrize("confidence", [0.99, 0.7, 0.3])
def test_a_hold_only_ever_lowers_automation(triage_agent: Agent, confidence: float) -> None:
    answers = answered("pharmacy", confidence)
    running = {"screen": "agent", "router": "rules"}
    free = apply_policy(triage_agent.manifest, answers, {}, None, running)
    held = apply_policy(triage_agent.manifest, answers, {}, None, running, hold="hold abc")
    expected = Outcome.HUMAN_REVIEW if free.outcome is Outcome.AUTO else free.outcome
    assert held.outcome is expected
    assert (held.recommendation, held.priority) == (free.recommendation, free.priority)
    if free.outcome is Outcome.AUTO:
        assert "automation is on hold: hold abc" in held.reasons


def test_holding_and_lifting_over_http_takes_effect_at_once(tmp_path: Path) -> None:
    client = TestClient(create_app(db_path=tmp_path / "h.db", providers=SCREENED))
    assert client.post(DECIDE, json=message(REFILL)).json()["outcome"] == "AUTO"
    hold = client.post("/api/holds", json={"agent_id": INBOX, "reason": "a missed emergency"})
    assert hold.status_code == 201, hold.text
    held = client.post(DECIDE, json=message(REFILL)).json()
    assert held["outcome"] == "HUMAN_REVIEW" and held["recommendation"] == "pharmacy"
    assert f"automation is on hold: hold {hold.json()['id']}" in held["reasons"]
    emergency = client.post(DECIDE, json=message(CHEST)).json()  # rules still decide priority
    assert (emergency["outcome"], emergency["priority"]) == ("HUMAN_REVIEW", "stat")
    assert client.get("/api/holds").json()[0]["reason"] == "a missed emergency"
    assert client.get("/api/health").json()["holds"] == 1
    other = client.post("/api/agents/mendari-test/clinical-review/examples")  # unrelated: unheld
    assert other.status_code in (200, 405)
    assert client.delete(f"/api/holds/{hold.json()['id']}").status_code == 204
    assert client.post(DECIDE, json=message(REFILL)).json()["outcome"] == "AUTO"
    assert client.delete(f"/api/holds/{hold.json()['id']}").status_code == 404


def test_a_hold_on_an_unknown_agent_is_refused(tmp_path: Path) -> None:
    client = TestClient(create_app(db_path=tmp_path / "u.db"))
    answer = client.post("/api/holds", json={"agent_id": "mendari/nope", "reason": "typo"})
    assert answer.status_code == 404


def test_the_command_line_holds_every_organization_with_the_server_running(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(serving, "HOLD_SECONDS", 0.0)
    db = str(tmp_path / "cli.db")
    client = TestClient(create_app(db_path=db, providers=SCREENED))
    assert client.post(DECIDE, json=message(REFILL)).json()["outcome"] == "AUTO"
    assert main(["automation", "hold", "--all-orgs", "--reason", "incident 7", "--db", db]) == 0
    with AuditStore(db) as store:
        [hold] = store.holds(everyone=True)
    assert hold["org"] is None and hold["agent_id"] is None and hold["reason"] == "incident 7"
    assert hold["id"] in capsys.readouterr().out
    assert client.post(DECIDE, json=message(REFILL)).json()["outcome"] == "HUMAN_REVIEW"
    # A deployment's hold is lifted where it was set, never from one organization's API.
    assert client.delete(f"/api/holds/{hold['id']}").status_code == 404
    assert main(["automation", "list", "--db", db]) == 0
    assert hold["id"] in capsys.readouterr().out
    assert main(["automation", "lift", hold["id"], "--db", db]) == 0
    assert client.post(DECIDE, json=message(REFILL)).json()["outcome"] == "AUTO"
    assert main(["automation", "lift", hold["id"], "--db", db]) == 1


def test_fhir_and_cds_hooks_decisions_are_held_too(tmp_path: Path) -> None:
    client = TestClient(create_app(db_path=tmp_path / "f.db", providers=SCREENED))
    client.post("/api/holds", json={"reason": "every agent"})
    refill = {**COMMUNICATION, "payload": [{"contentString": REFILL}]}  # AUTO, but for the hold
    bundle = {"communication": refill, "patient": PATIENT}
    fhir = client.post(f"/api/agents/{INBOX}/fhir/decide", json=bundle).json()
    assert fhir["decision"]["outcome"] != "AUTO"
    cards = client.post(
        "/cds-services/mendari-test.triage",
        json={
            "hook": "mendari-message-received",
            "hookInstance": "d1577c69-dfbe-44ad-ba6d-3e05e953b2ea",
            "context": {"communicationId": "msg-1", "patientId": "pat-1"},
            "prefetch": bundle,
        },
    )
    assert cards.status_code == 200, cards.text
    assert "AUTO" not in cards.json()["cards"][0]["detail"].splitlines()[2]


def test_a_held_decision_keeps_the_other_reasons_it_went_to_a_person(
    triage_agent: Agent,
) -> None:
    answers = answered("pharmacy", 0.99)
    rules_only = {"screen": "rules", "router": "rules"}
    held = apply_policy(triage_agent.manifest, answers, {}, None, rules_only, hold="hold x")
    assert held.outcome is Outcome.HUMAN_REVIEW
    assert any(reason.startswith("automation requires screen") for reason in held.reasons)
    assert "automation is on hold: hold x" in held.reasons


def test_the_api_refuses_a_digest_it_does_not_serve(tmp_path: Path) -> None:
    client = TestClient(create_app(db_path=tmp_path / "d.db"))
    wrong = {"agent_id": INBOX, "agent_digest": "sha256:" + "0" * 64, "reason": "typo"}
    assert client.post("/api/holds", json=wrong).status_code == 422
    alone = {"agent_digest": "sha256:" + "0" * 64, "reason": "no agent"}
    assert client.post("/api/holds", json=alone).status_code == 422
    served = client.get(f"/api/agents/{INBOX}").json()["digest"]
    right = {"agent_id": INBOX, "agent_digest": served, "reason": "this version"}
    assert client.post("/api/holds", json=right).status_code == 201


def test_the_break_glass_refuses_a_database_that_is_not_the_servers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import sqlite3

    monkeypatch.delenv("DATABASE_URL", raising=False)
    missing = str(tmp_path / "nowhere.db")
    args = ["automation", "hold", "--all-orgs", "--reason", "incident"]
    assert main(args) == 1  # no --db, no DATABASE_URL
    assert main([*args, "--db", missing]) == 1
    assert not Path(missing).exists()  # nothing created
    other = tmp_path / "other.db"  # another application's database: left as it was
    with closing(sqlite3.connect(other)) as connection:  # closed: Python 3.13 warns otherwise
        connection.execute("CREATE TABLE things (id INTEGER)")
        connection.commit()
    assert main([*args, "--db", str(other)]) == 1
    assert "is not a Mendari database" in capsys.readouterr().err
    with closing(sqlite3.connect(other)) as connection:
        tables = {r[0] for r in connection.execute("SELECT name FROM sqlite_master")}
    assert tables == {"things"}
    text = tmp_path / "notes.txt"
    text.write_text("not a database")
    assert main([*args, "--db", str(text)]) == 1
    assert "cannot read" in capsys.readouterr().err
    empty = tmp_path / "empty.db"
    AuditStore(empty).close()
    assert main([*args, "--db", str(empty)]) == 0  # Mendari's, never used: held all the same
    assert f"held in {empty}" in capsys.readouterr().err

    db = str(tmp_path / "server.db")
    TestClient(create_app(db_path=db, providers=SCREENED)).post(DECIDE, json=message(REFILL))
    assert main([*args, "--agent", "mendari-test/triag", "--db", db]) == 1  # a typo
    assert main([*args, "--agent", INBOX, "--digest", "nonsense", "--db", db]) == 1
    unserved = "sha256:" + "0" * 64
    assert main([*args, "--agent", INBOX, "--digest", unserved, "--db", db]) == 1
    assert "never served" in capsys.readouterr().err
    assert main([*args, "--db", db]) == 0
    assert f"held in {db}" in capsys.readouterr().err


def test_a_database_url_is_shown_without_its_password() -> None:
    from mendari.cli import _shown

    for url, shown in [
        ("postgresql://u:s3cret@host:5432/db", "postgresql://u@host:5432/db"),
        ("postgresql://:onlypw@host/db", "postgresql://host/db"),
        (
            "postgresql://u@host/db?password=s3cret&sslmode=require",
            "postgresql://u@host/db?password=***&sslmode=require",
        ),
        (
            "postgresql://u:p%40ss@ep-x.neon.tech/db?sslmode=require",
            "postgresql://u@ep-x.neon.tech/db?sslmode=require",
        ),
        ("var/mendari.db", "var/mendari.db"),
    ]:
        assert _shown(url) == shown, url


def test_a_dsn_password_of_backslashes_is_masked_in_linear_time() -> None:
    """A quoted value that never closes, full of backslashes, took exponential time: the pattern
    let a backslash be read two ways (CodeQL py/redos), and fifty of them ran for minutes. A
    quoted value's two alternatives are disjoint now, so the scan is linear."""
    from mendari.cli import _LIBPQ_SECRET, _shown

    assert "(?:\\\\.|[^'\\\\])*" in _LIBPQ_SECRET.pattern  # an escape, or neither quote nor \\
    assert _shown("host=db password='" + "\\" * 5000) == "host=db password=***"
    assert _shown("host=db password='a\\'b' user=x") == "host=db password=*** user=x"


def test_no_command_prints_its_database_argument_as_given() -> None:
    """`--db` may be a URL with its password in it: a message names it through `_shown`
    (the operator's token command once printed the whole URL, password included)."""
    import mendari.cli

    source = Path(mendari.cli.__file__).read_text(encoding="utf-8")
    assert "{args.db}" not in source


def test_a_store_no_decision_has_used_yet_can_be_held(
    db_target: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """A backup made before the first decision, restored, is a Mendari store nothing has used:
    its mark and its chain are there, no decision, deployment or hold. Left unheld, it could
    start automating once served, so the break-glass holds it, as the one-machine install's
    restore asks. A database that holds no Mendari store is still refused, and nothing is made
    in it."""
    from tests.support.released import catalog, execute, postgres

    args = ["automation", "hold", "--all-orgs", "--reason", "restored from a backup"]
    if postgres(db_target):  # another application's tables in the database: no store of ours
        execute(db_target, "CREATE TABLE things (id INTEGER)")
        before = catalog(db_target)
        assert main([*args, "--db", db_target]) == 1
        assert "is not a Mendari database" in capsys.readouterr().err
        assert catalog(db_target) == before  # nothing made in it
        execute(db_target, "DROP TABLE things")
    AuditStore(db_target).close()  # the store, made and marked, and used by nothing
    assert main([*args, "--db", db_target]) == 0
    assert "held in" in capsys.readouterr().err
    with AuditStore(db_target) as store:
        (hold,) = store.holds(everyone=True)
        assert hold["org"] is None and hold["reason"] == "restored from a backup"
        assert store.verify()["ok"]


def test_the_break_glass_holds_only_an_organization_of_the_database(
    db_target: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """`--org` used to take any string: a hold on `Default` or a mistyped id chained, said it
    held and exited 0, and covered nobody. It holds the owner's organization (`default`, which
    open mode uses without a record), one with a record and one that keys or decisions name,
    even by an id no record can take; anything else is refused and nothing is chained."""
    with AuditStore(db_target) as store:
        store.create_organization(org="clinic-a", name="Clinic A", created_by="cli")
        store.create_api_key(name="k", role="viewer", org="clinic-b", created_by="Ada")
        store.create_api_key(name="k", role="viewer", org="Clinic_C", created_by="Ada")
        store.hold_automation(  # a hold alone does not make its organization known
            org="clinic-d", agent_id=None, agent_digest=None, reason="test", set_by="Ada"
        )
        events = store.verify()["events"]

    def hold(org: str) -> tuple[int, str]:
        code = main(["automation", "hold", "--org", org, "--reason", "r", "--db", db_target])
        return code, capsys.readouterr().err

    for malformed in ("Default", "default ", "Bad Org!!"):
        code, err = hold(malformed)
        assert code == 1 and f"--org {malformed!r}: an organization id is 2 to 63" in err
    for unknown in ("no-such-org", "clinic-d"):
        code, err = hold(unknown)
        assert code == 1 and f"has no organization {unknown}: `mendari access org list`" in err
    with AuditStore(db_target) as store:
        assert store.verify()["events"] == events  # nothing chained
    for known in ("default", "clinic-a", "clinic-b", "Clinic_C"):
        code, err = hold(known)
        assert code == 0 and err.startswith("held in "), (known, err)
    with AuditStore(db_target) as store:
        held = sorted(h["org"] for h in store.holds(everyone=True))
        assert held == ["Clinic_C", "clinic-a", "clinic-b", "clinic-d", "default"]
        assert store.verify()["ok"]


def test_the_break_glass_holds_an_organization_whatever_alone_names_it(
    db_target: str,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    triage_agent: Agent,
) -> None:
    """Each thing that makes an organization known without a record, alone: a live key, client,
    governance or registry approval, evaluation report or decision, or an EHR registration of
    this environment (before its first decision), each of which `mendari access check` lists. A
    revoked key alone does not, as `access check` does not count it. The hold never counts the
    database's rows (`organizations_in_use` runs a `GROUP BY` of every table, decisions too):
    under load each try would spend its statement bound on a scan and the hold fail busy."""
    from mendari import Decision
    from mendari.core import tenancy
    from tests.test_chain_orgs import jwks

    monkeypatch.setenv("MENDARI_FHIR_ALLOWED_SERVERS", "https://ehr.example.org")
    monkeypatch.setenv("MENDARI_SMART_EHRS", "https://ehr.example.org/fhir=by-ehr:decide")
    with AuditStore(db_target) as store:
        store.create_api_key(name="k", role="viewer", org="by-key", created_by="Ada")
        revoked = store.create_api_key(name="k", role="viewer", org="by-revoked", created_by="A")
        store.revoke_api_key(revoked["id"], revoked_by="Ada")
        store.register_client(
            name="c", role="viewer", org="by-client", created_by="Ada",
            scopes="system/Task.rs", jwks=jwks(),
        )  # fmt: skip
        with tenancy.acting_for("by-governance"):
            store.approve_automation(
                agent_id=INBOX, agent_digest="sha256:" + "d" * 64, risk_level=2, approver="cmo",
                reference="minutes", expires_at="2999-01-01T00:00:00+00:00",
            )  # fmt: skip
        with tenancy.acting_for("by-registry"):
            store.approve_registry_agent(
                agent_id=INBOX, agent_digest="sha256:" + "d" * 64, registry="https://registry.example.org",
                approver="cmo", reference="minutes",
            )  # fmt: skip
        with tenancy.acting_for("by-report"):
            store.save_report(
                {
                    "run": {"id": "r1", "created_at": "2026-10-07T00:00:00+00:00"},
                    "agent": {"id": INBOX},
                    "dataset": {"name": "d"},
                }
            )
        with tenancy.acting_for("by-decision"):
            inputs = message(REFILL)
            store.record(Decision(triage_agent)(inputs), inputs)
        listed = {entry["org"] for entry in store.organizations_in_use()}
    alone = ["by-key", "by-client", "by-governance", "by-registry", "by-report", "by-decision"]
    assert listed == set(alone)  # one table each; a revoked key names nobody

    def counted(_: AuditStore) -> list[dict[str, Any]]:
        raise AssertionError("the break-glass counted the database's rows")

    monkeypatch.setattr(AuditStore, "organizations_in_use", counted)

    def hold(org: str) -> tuple[int, str]:
        code = main(["automation", "hold", "--org", org, "--reason", "r", "--db", db_target])
        return code, capsys.readouterr().err

    code, err = hold("by-revoked")
    assert code == 1 and "has no organization by-revoked" in err
    for known in (*alone, "by-ehr"):
        code, err = hold(known)
        assert code == 0 and err.startswith("held in "), (known, err)
    with AuditStore(db_target) as store:
        assert sorted(h["org"] for h in store.holds(everyone=True)) == sorted([*alone, "by-ehr"])
        assert store.verify()["ok"]


def test_a_database_used_only_by_the_command_line_can_be_held(tmp_path: Path) -> None:
    """`mendari decide --db` records decisions without a deployment row: still the server's."""
    db = str(tmp_path / "cli.db")
    assert main(["decide", INBOX, "--text", REFILL, "--db", db]) == 0
    assert main(["automation", "hold", "--all-orgs", "--reason", "r", "--db", db]) == 0


def test_mendari_decide_with_a_database_honours_its_holds(tmp_path: Path) -> None:
    db = str(tmp_path / "server.db")
    TestClient(create_app(db_path=db, providers=SCREENED)).post(DECIDE, json=message(REFILL))
    with AuditStore(db) as store:
        store.hold_automation(org=None, agent_id=None, agent_digest=None, reason="r", set_by="t")
    chosen = [f"--provider={slot}={variant}" for slot, variant in SCREENED.items()]
    assert main(["decide", INBOX, "--text", REFILL, "--db", db, *chosen]) == 0
    with AuditStore(db) as store, store._db.session(exclusive=False) as session:
        rows = session.all("SELECT outcome FROM decisions ORDER BY created_at")
    assert [r["outcome"] for r in rows] == ["AUTO", "HUMAN_REVIEW"]


def test_a_hold_whose_cut_commit_committed_is_one_hold(tmp_path: Path) -> None:
    """ADR-0037, section 1: a hold's id is drawn once, by the route, outside its tries. Its
    commit is kept and its answer lost (`db.commit.after`, `StoreBusy`), and the route tries it
    again: the try meets the hold its earlier try committed, and answers that one. One hold,
    so lifting it lets automation run again."""
    client = TestClient(create_app(db_path=tmp_path / "once.db", providers=SCREENED))
    assert client.post(DECIDE, json=message(REFILL)).json()["outcome"] == "AUTO"
    armed: list[bool] = []
    cut: list[bool] = []

    def inserting(name: str, context: Any) -> None:
        # The hold's one write (ADR-0038), named by its last, the chain's insert: the route
        # chains nothing else.
        if "INSERT INTO audit_events" in str(context.get("sql", "")):
            armed.append(True)

    def lost_once(name: str, context: Any) -> None:
        if armed and not cut:  # the hold's own commit, its first
            cut.append(True)
            raise StoreBusy("statement")

    with failpoints.install({"db.statement.before": inserting, "db.commit.after": lost_once}):
        hold = client.post("/api/holds", json={"agent_id": INBOX, "reason": "a synthetic drill"})
    assert cut and hold.status_code == 201, hold.text
    listed = client.get("/api/holds").json()
    assert [found["id"] for found in listed] == [hold.json()["id"]]
    assert client.delete(f"/api/holds/{hold.json()['id']}").status_code == 204
    assert client.post(DECIDE, json=message(REFILL)).json()["outcome"] == "AUTO"


def test_a_hold_tried_again_with_its_id_is_answered_with_the_hold_it_made(
    db_target: str,
) -> None:
    with AuditStore(db_target) as store:
        given: dict[str, Any] = {
            "org": "a",
            "agent_id": INBOX,
            "agent_digest": None,
            "reason": "r",
            "set_by": "o",
        }
        first = store.hold_automation(**given, hold_id="0123456789abcdef")
        again = store.hold_automation(**given, hold_id="0123456789abcdef")
        assert again == first and [h["id"] for h in store.holds("a")] == [first["id"]]
        with pytest.raises(ReviewError, match="another hold"):  # the same id, another hold
            store.hold_automation(**{**given, "reason": "another"}, hold_id="0123456789abcdef")
        assert store.verify()["ok"] is True
