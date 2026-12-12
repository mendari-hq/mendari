# SPDX-License-Identifier: Apache-2.0
"""The scripted sandbox launch (sandbox/smart_launch.py). The launch itself runs against the real
compose stack in the CI job `sandbox-e2e`, on the bundled demo agent. Here, besides it, the test
fixtures stand for other kinds of agent: the triage fixture another message agent, the
chart-summary fixture one about a patient, its order-sign twin one about some orders of a type
(`tests/support/chart_fixture.py`), and the clinical-review fixture one with no FHIR mapping."""

from __future__ import annotations

import base64
import json
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest

from mendari import retrying
from mendari.cli import main
from mendari.core.agent import Agent, load_agent
from mendari.errors import MendariError
from mendari.retrying import Retrying
from mendari.sandbox import DEMO_AGENT, smart_launch
from mendari.sandbox.code_systems import SANDBOX_TAG
from tests.conftest import CHART_DIR, CLINICAL_DIR, DEMO_AGENT_DIR, TRIAGE_DIR
from tests.support.chart_fixture import CHART_ID, order_sign
from tests.support.fixture_records import ICD10PCS, LOINC, ORDERS, cases
from tests.test_smart import (
    DECIDE_BODY,
    REGISTERED,
    TENANT_A,
    TENANT_B,
    full_launch,
    signed_site,
    tenant,
)

TRIAGE_ID = "mendari-test/triage"
# What the order-sign twin's search for its work asks for: its own order codes (ICD-10-PCS).
CHECKED = ",".join(f"{ICD10PCS}|{code}" for code in sorted(ORDERS))


def twin(base: Path) -> Agent:
    """The chart-summary fixture's order-sign twin: its focus is a ServiceRequest whose code is
    one of its code set `checked_orders`."""
    return load_agent(order_sign(base))


def test_the_launch_value_is_what_the_launcher_decodes() -> None:
    """smart-launcher-v2's codec: a base64url JSON array (launch type, patient, provider,
    encounter, skip login, skip auth, ..., client type, PKCE)."""
    value = smart_launch.launch_value("p-1", "pr-1")
    fields = json.loads(base64.urlsafe_b64decode(value + "=" * (-len(value) % 4)))
    assert fields[:6] == [0, "p-1", "pr-1", "NONE", 1, 1]  # provider-ehr, skip login and consent
    assert fields[14:16] == [0, 1]  # a public client; PKCE when the client sends a challenge
    assert "=" not in value


def test_a_patient_with_a_work_item_is_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[dict[str, Any]] = []

    def get(url: str, **kwargs: Any) -> httpx.Response:
        seen.append({"url": url, **kwargs})
        entry = {
            "resource": {"resourceType": "ServiceRequest", "subject": {"reference": "Patient/42"}}
        }
        return httpx.Response(200, json={"entry": [entry]}, request=httpx.Request("GET", url))

    monkeypatch.setattr(smart_launch, "get_within", get)
    assert smart_launch.find_patient("http://fhir:8080/fhir/", twin(tmp_path)) == "42"
    assert seen[0]["url"] == "http://fhir:8080/fhir/ServiceRequest"
    assert seen[0]["headers"]["cache-control"] == "no-cache"  # HAPI caches searches
    with pytest.raises(MendariError, match="mendari-test/clinical-review has no FHIR mapping"):
        smart_launch.find_patient("http://fhir:8080/fhir", load_agent(CLINICAL_DIR))


def test_an_agents_work_is_found_by_what_its_mapping_focuses_on(tmp_path: Path) -> None:
    """The search for a patient is the agent's own FHIR focus: the bundled demo agent's and
    another message agent's are Communications, an agent about a patient's the Patient; one
    whose mapping says which of a type count, by a code set, also asks for those codes, so it
    never takes another agent's orders, and one that takes every order of the type asks for no
    code."""
    assert smart_launch.focus_search(load_agent(DEMO_AGENT_DIR)) == ("Communication", {})
    assert smart_launch.focus_search(load_agent(TRIAGE_DIR)) == ("Communication", {})
    assert smart_launch.focus_search(load_agent(CHART_DIR)) == ("Patient", {})
    assert smart_launch.focus_search(twin(tmp_path)) == ("ServiceRequest", {"code": CHECKED})
    every = order_sign(
        tmp_path, {"focus_where": None}, agent_id="mendari-test/every-order", folder="every-order"
    )
    assert smart_launch.focus_search(load_agent(every)) == ("ServiceRequest", {})


def test_an_order_patient_is_found_beside_other_synthetic_orders(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Other synthetic orders are tagged ServiceRequests too, and come first here (lab orders,
    coded in LOINC): the order-sign twin's launch still finds a patient with one of its orders
    (the search names its codes), and a message agent's search is as before."""
    labs = [_lab_order(f"lab-{n}", f"Patient/lab-patient-{n}") for n in (1, 2)]
    checked = [
        resource
        for case in cases("examples")[:2]
        for resource in case.resources()
        if resource["resourceType"] == "ServiceRequest"
    ]
    orders = [*labs, *checked]
    tag = f"{SANDBOX_TAG['system']}|{SANDBOX_TAG['code']}"
    asked: list[dict[str, str]] = []

    def get(url: str, *, params: dict[str, str], **_: Any) -> httpx.Response:
        asked.append(params)
        found = [
            o
            for o in orders
            if url.endswith(f"/{o['resourceType']}")
            and params["_tag"] == tag
            and all(_coded(o.get("code"), params[name]) for name in params if name == "code")
        ]
        entries = [{"resource": o} for o in found[: int(params["_count"])]]
        return httpx.Response(200, json={"entry": entries}, request=httpx.Request("GET", url))

    monkeypatch.setattr(smart_launch, "get_within", get)
    found = smart_launch.find_patient("http://fhir:8080/fhir", twin(tmp_path))
    assert found == checked[0]["subject"]["reference"].rsplit("/", 1)[-1]
    assert asked[0]["code"] == CHECKED
    with pytest.raises(MendariError):  # no Communication here
        smart_launch.find_patient("http://fhir:8080/fhir", load_agent(TRIAGE_DIR))
    assert "code" not in asked[1]


def _lab_order(order_id: str, subject: str) -> dict[str, Any]:
    """A synthetic lab order (an INR, coded in LOINC), tagged as the sandbox tags what it seeds:
    none of the order-sign twin's."""
    return {
        "resourceType": "ServiceRequest",
        "id": order_id,
        "meta": {"tag": [SANDBOX_TAG]},
        "status": "active",
        "intent": "order",
        "code": {"coding": [{"system": LOINC, "code": "6301-6"}], "text": "INR"},
        "subject": {"reference": subject},
    }


def _coded(concept: Any, wanted: str) -> bool:
    """Whether a CodeableConcept holds one of the `system|code` pairs a token search asks for (a
    comma is "or")."""
    pairs = {(system, code) for system, _, code in (t.partition("|") for t in wanted.split(","))}
    return any(
        (coding.get("system"), coding.get("code")) in pairs
        for coding in (concept or {}).get("coding", [])
    )


def test_the_launch_reads_its_session_as_the_dashboard_does(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After the callback, every call sends the launch cookie and Mendari's own request header:
    the script sends no Fetch Metadata, and without the header its reads would be refused as
    another site's link (server/origin.py)."""
    engine, launcher = "http://engine.test", "http://launcher.test"
    sent: list[tuple[str, str, dict[str, str]]] = []
    session = {"active": True, "patient": "1", "fhir_user": "Practitioner/1", "launch_id": "1" * 16}
    monkeypatch.setattr(retrying, "_pause", lambda seconds: None)
    keys: list[str] = []
    decision = {"id": "d-1", "outcome": "AUTO", "recommendation": "routine", "input_issues": []}

    def answer(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        sent.append((request.method, path, dict(request.headers)))
        if path == "/smart/launch":
            started = {"location": f"{launcher}/authorize", "set-cookie": "mendari_launch=b"}
            return httpx.Response(302, headers=started)
        if path == "/authorize":
            return httpx.Response(302, headers={"location": f"{engine}/smart/callback?code=c"})
        if path == "/smart/callback":
            return httpx.Response(302, headers={"location": "/", "set-cookie": "mendari_smart=s"})
        if path == "/api/smart/session":
            return httpx.Response(200, json=session if len(sent) < 6 else {"active": False})
        if path == "/api/smart/focus":
            return httpx.Response(200, json=[{"ref": "Communication/2"}])
        if path == "/api/smart/decide":
            keys.append(request.headers["idempotency-key"])
            assert request.headers["x-mendari-launch"] == session["launch_id"]
            assert request.extensions[retrying.READ_KEYED_BYTES] == retrying.MAX_ANSWER_BYTES
            if len(keys) == 1:
                raise httpx.ReadError("synthetic lost reply")
            return httpx.Response(200, json={"decision": decision})
        return httpx.Response(204)  # the logout

    real = httpx.Client
    monkeypatch.setattr(  # the launch's own client, its transport answered here
        smart_launch.httpx,
        "Client",
        lambda **kw: real(**{**kw, "transport": Retrying(httpx.MockTransport(answer))}),
    )
    done = smart_launch.run(
        engine=engine,
        launcher=launcher,
        fhir="",
        agent=load_agent(DEMO_AGENT_DIR),
        patient="1",
    )
    assert done["session_ended"] and done["decided"][0]["decision_id"] == "d-1"
    calls = [(method, path, headers) for method, path, headers in sent if path.startswith("/api/")]
    assert len(keys) == 2 and keys[0] == keys[1] and uuid.UUID(keys[0]).version == 4
    assert all(
        "idempotency-key" not in headers for _, path, headers in sent if path != "/api/smart/decide"
    )
    assert [path for _, path, _ in calls] == [
        "/api/smart/session", "/api/smart/focus", "/api/smart/decide",
        "/api/smart/decide", "/api/smart/logout", "/api/smart/session",
    ]  # fmt: skip
    for _, _, headers in calls:
        assert (headers["cookie"], headers["x-mendari-request"]) == ("mendari_smart=s", "1")


def test_the_cli_fails_unless_something_was_decided_and_the_session_ended(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    result: dict[str, Any] = {
        "patient": "1",
        "fhir_user": None,
        "work_items": 1,
        "session_ended": True,
        "decided": [{"focus": "Communication/2", "input_issues": 1}],
    }
    launched: list[str] = []

    def run(**kwargs: Any) -> dict[str, Any]:
        launched.append(kwargs["agent"].id)
        return result

    monkeypatch.setattr(smart_launch, "run", run)
    args = ["sandbox", "smart-launch", "--engine", "e", "--launcher", "l", "--fhir", "f"]
    args += ["--agent", TRIAGE_ID]
    assert main(args) == 0
    assert main([*args, "--strict"]) == 1  # a US Core issue
    assert "did not conform to US Core" in capsys.readouterr().err
    result["decided"] = []
    assert main(args) == 1
    # With no agent named, the launch is the bundled demo agent's; a folder names its agent.
    monkeypatch.setenv("MENDARI_AGENTS_PATH", str(DEMO_AGENT_DIR.parent))
    assert main(args[:-2]) == 1
    assert main([*args[:-1], str(CHART_DIR)]) == 1
    assert launched == [TRIAGE_ID, TRIAGE_ID, TRIAGE_ID, DEMO_AGENT, CHART_ID]


@pytest.mark.parametrize("db_target", ["sqlite", "postgres"], indirect=True)
def test_who_asked_reads_the_chain_as_the_expected_organization(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`--expect-org` reads the engine's own store as that organization: a launch's decision
    names the EHR's issuer and subject there, and nobody as any other organization. Both
    backends."""
    a, b = tenant(TENANT_A), tenant(TENANT_B)
    app = signed_site(db_target, monkeypatch, REGISTERED, a, b)
    assert full_launch(app, a).status_code == 302
    decided = app.post("/api/smart/decide", json=DECIDE_BODY)
    assert decided.status_code == 200, decided.text
    decision = decided.json()["decision"]["id"]
    assert smart_launch.who_asked(db_target, "clinic-a", [decision]) == [f"{TENANT_A}|clinician-1"]
    for other in ("clinic-b", "default"):
        assert smart_launch.who_asked(db_target, other, [decision]) == [None]


@pytest.mark.parametrize(
    ("actor", "named"),
    [
        ("http://launcher/v/r4/fhir|b4d27c82", True),
        ("http://launcher|sub-1", True),
        ("clinician@pilot.example.org", False),  # an email: not what the launcher sends
        ("http://launcher/v/r4/fhir|", False),
        ("http://launcher.evil/v/r4/fhir|sub", False),
        ("http://other/v/r4/fhir|sub", False),
        ("open mode", False),
        (None, False),
    ],
)
def test_the_launchers_user_is_named_by_issuer_and_subject(actor: str | None, named: bool) -> None:
    assert smart_launch.names_launcher_user(actor, "http://launcher/") is named


def test_the_cli_fails_unless_each_decision_is_the_organizations_and_names_its_user(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seen: dict[str, Any] = {}
    result: dict[str, Any] = {
        "patient": "1",
        "fhir_user": "Practitioner/sandbox-clinician",
        "work_items": 2,
        "session_ended": True,
        "decided": [
            {"focus": "Communication/2", "decision_id": "d-1", "input_issues": 0},
            {"focus": "Communication/3", "decision_id": "d-2", "input_issues": 0},
        ],
        "org": "pilot",
        "requested_by": ["http://launcher/v/r4/fhir|abc", "http://launcher/v/r4/fhir|abc"],
    }

    def run(**kwargs: Any) -> dict[str, Any]:
        seen.update(kwargs)
        return result

    monkeypatch.setattr(smart_launch, "run", run)
    args = ["sandbox", "smart-launch", "--engine", "e", "--launcher", "http://launcher"]
    args += ["--fhir", "f", "--expect-org", "pilot", "--db", "/data/mendari.db"]
    args += ["--agent", TRIAGE_ID]
    assert main(args) == 0
    assert (seen["expect_org"], seen["db"]) == ("pilot", "/data/mendari.db")
    result["requested_by"] = [None, "key k-1"]
    assert main(args) == 1
    err = capsys.readouterr().err
    assert "d-1 is not pilot's or names nobody" in err
    assert "d-2 names 'key k-1', not <issuer>|<subject>" in err


def test_expecting_an_organization_needs_the_engines_database() -> None:
    """Refused before anything is sent: the check would have nothing to read."""
    with pytest.raises(MendariError, match="database"):
        smart_launch.run(
            engine="http://e",
            launcher="http://l",
            fhir="http://f",
            agent=load_agent(DEMO_AGENT_DIR),
            expect_org="o",
        )


# -- a launch from the EHR's own launch URL (Inferno's SMART client suite, LP-23l) -------------

INFERNO_FHIR = "http://nginx/custom/smart_client_stu2_2/fhir"
LAUNCH_URL = f"http://engine:8000/smart/launch?iss={INFERNO_FHIR}&launch=abc123"


def _ehr_launch(sent: list[tuple[str, str, dict[str, str]]]) -> Any:
    """The engine and an EHR (Inferno's mock SMART server) that authorizes at once, as httpx
    transports see them."""
    session = {"active": True, "patient": "smart-patient-1", "scope": "launch patient/*.rs"}

    def answer(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        sent.append((request.method, str(request.url), dict(request.headers)))
        if path == "/smart/launch":
            started = {
                "location": "http://nginx/auth/authorize?x=1",
                "set-cookie": "mendari_launch=b",
            }
            return httpx.Response(302, headers=started)
        if path == "/auth/authorize":
            callback = "http://engine:8000/smart/callback?code=c&state=s"
            return httpx.Response(302, headers={"location": callback})
        if path == "/smart/callback":
            return httpx.Response(302, headers={"location": "/", "set-cookie": "mendari_smart=s"})
        if path == "/api/smart/session":
            ended = any(p.endswith("/api/smart/logout") for _, p, _ in sent)
            return httpx.Response(200, json={"active": False} if ended else session)
        if path == "/api/smart/patient":
            return httpx.Response(200, json={"id": "smart-patient-1", "gender": "female"})
        return httpx.Response(204)  # the logout

    return answer


def test_a_launch_from_the_ehrs_launch_url_reads_the_patient_with_its_token_and_logs_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The EHR made the launch URL (its own `iss` and `launch`): the script opens it as it is,
    follows the EHR's authorize endpoint back to the callback with the binding cookie, reads
    the patient in context (the engine reads the EHR's FHIR server with the launch's token)
    and logs out."""
    sent: list[tuple[str, str, dict[str, str]]] = []
    real = httpx.Client
    monkeypatch.setattr(  # the launch's own client, its transport answered here
        smart_launch.httpx,
        "Client",
        lambda **kw: real(**{**kw, "transport": Retrying(httpx.MockTransport(_ehr_launch(sent)))}),
    )
    done = smart_launch.from_launch_url(LAUNCH_URL, engine="http://engine:8000/")
    assert done == {
        "patient": "smart-patient-1",
        "scope": "launch patient/*.rs",
        "patient_read": True,
        "session_ended": True,
    }
    assert sent[0][1] == LAUNCH_URL  # opened as the EHR made it, nothing added
    callback = next(headers for _, url, headers in sent if "/smart/callback" in url)
    assert callback["cookie"] == "mendari_launch=b"
    reads = [(m, url.split("8000")[-1]) for m, url, _ in sent if "/api/" in url]
    assert reads == [
        ("GET", "/api/smart/session"), ("GET", "/api/smart/patient"),
        ("POST", "/api/smart/logout"), ("GET", "/api/smart/session"),
    ]  # fmt: skip


@pytest.mark.parametrize(
    "url",
    [
        "http://elsewhere:8000/smart/launch?iss=x&launch=y",
        "http://engine:8000/api/smart/decide?x=1",
        "http://engine:8000/smart/launch",  # no iss, no launch
    ],
)
def test_only_the_engines_own_launch_path_is_opened(url: str) -> None:
    with pytest.raises(MendariError, match="not http://engine:8000/smart/launch"):
        smart_launch.from_launch_url(url, engine="http://engine:8000")


def test_the_cli_takes_a_launch_url_instead_of_the_launcher(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    launched = {"patient": "1", "scope": "launch", "patient_read": True, "session_ended": True}
    seen: dict[str, Any] = {}

    def fake(url: str, *, engine: str) -> dict[str, Any]:
        seen.update(url=url, engine=engine)
        return launched

    monkeypatch.setattr(smart_launch, "from_launch_url", fake)
    args = ["sandbox", "smart-launch", "--engine", "http://engine:8000", "--launch-url", LAUNCH_URL]
    assert main(args) == 0 and seen == {"url": LAUNCH_URL, "engine": "http://engine:8000"}
    launched["patient_read"] = False
    assert main(args) == 1
    assert "the patient in context was not read" in capsys.readouterr().err
    # Without a launch URL, the launcher and the FHIR base are still needed.
    assert main(["sandbox", "smart-launch", "--engine", "e", "--launcher", "l"]) != 0
    assert "--launcher and --fhir, or --launch-url" in capsys.readouterr().err
