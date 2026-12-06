# SPDX-License-Identifier: Apache-2.0
"""Every route that decides takes `after` and shadow mode, or refuses them (ADR-0030)."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from mendari import AuditStore
from mendari.core.audit import _canonical
from mendari.core.spec import Outcome
from mendari.core.workflow_runs import MAX_AFTER, MAX_RUN
from mendari.server import limits
from mendari.server.app import create_app
from mendari.server.shared import DECIDES, NOT_CALLERS
from tests.conftest import CLINICAL_DIR, TRIAGE_DIR, encrypt_mode, message
from tests.support.platform import COMMUNICATION, PATIENT
from tests.test_capacity import MODEL_WORK, sample
from tests.test_decide_op import TRIAGE, load, parameters

DECIDE = f"/api/agents/{TRIAGE}/decide"
FHIR_DECIDE = f"/api/agents/{TRIAGE}/fhir/decide"
DECIDE_OP = "/fhir/$decide"
HOOK = "/cds-services/mendari-test.triage"
SMART_DECIDE = "/api/smart/decide"
SCREENED = {"screen": "agent"}
REFILL = message("Can you send a refill for metformin to my pharmacy on Main Street?")
EMERGENCY = message("Crushing chest pain and my left arm is numb")


def make_client(tmp_path: Path, **kwargs: Any) -> tuple[TestClient, AuditStore]:
    db_path = tmp_path / "routes.db"
    app = create_app(
        db_path=db_path,
        agents_paths=[TRIAGE_DIR, CLINICAL_DIR],
        providers=SCREENED,
        **kwargs,
    )
    return TestClient(app, raise_server_exceptions=False), AuditStore(db_path)


def hook_body() -> dict[str, Any]:
    refill = {
        **COMMUNICATION,
        "payload": [{"contentString": "Can you send a refill for metformin to my pharmacy?"}],
    }
    return {
        "hook": "mendari-message-received",
        "hookInstance": str(uuid.uuid4()),
        "context": {"communicationId": "msg-1", "patientId": "pat-1"},
        "prefetch": {"communication": refill, "patient": PATIENT},
    }


def fhir_bundle() -> dict[str, Any]:
    refill = {
        **COMMUNICATION,
        "payload": [{"contentString": "Can you send a refill for metformin to my pharmacy?"}],
    }
    return {"communication": refill, "patient": PATIENT}


def test_DECIDES_is_the_daily_caps_routes_and_the_cds_hook() -> None:
    """RL4: `DECIDES` equals `limits._DECIDES` plus the CDS hook."""
    cds = ("POST", "/cds-services/{service_id}")
    assert cds in DECIDES
    for method, path in DECIDES:
        assert method == "POST"
        if (method, path) == cds:
            continue
        assert limits._DECIDES.match(sample(path)) is not None, path
    for method, path in MODEL_WORK:
        if limits._DECIDES.match(sample(path)) is not None:
            assert (method, path) in DECIDES


def test_every_route_running_an_agent_is_in_DECIDES_or_NOT_CALLERS() -> None:
    """RL4: every route in `MODEL_WORK` (`tests/test_capacity.py`) is classified in `DECIDES` or
    `NOT_CALLERS`, and never in both."""
    assert set(DECIDES).isdisjoint(NOT_CALLERS)
    assert set(DECIDES) | set(NOT_CALLERS) == set(MODEL_WORK)


@pytest.mark.parametrize(("route", "takes"), sorted(DECIDES.items()))
def test_each_route_takes_links_or_refuses_them_before_deciding(
    tmp_path: Path, route: tuple[str, str], takes: bool
) -> None:
    """H2: each route in `DECIDES` either links `after` / honours shadow mode or refuses them
    with 422 before anything is decided."""
    client, store = make_client(tmp_path)
    first = client.post(DECIDE, json=REFILL)
    assert first.status_code == 200
    first_id = first.json()["id"]
    _, path = route
    if takes:
        if path == "/api/agents/{namespace}/{name}/decide":
            ans = client.post(f"{DECIDE}?after={first_id}", json=REFILL)
            assert ans.status_code == 200, ans.text
            assert ans.json()["workflow_run"]["id"] == first_id
        elif path == "/api/agents/{namespace}/{name}/fhir/decide":
            ans = client.post(f"{FHIR_DECIDE}?after={first_id}", json=fhir_bundle())
            assert ans.status_code == 200, ans.text
            assert ans.json()["decision"]["workflow_run"]["id"] == first_id
        else:
            assert path == "/fhir/$decide"
            ans = client.post(
                f"{DECIDE_OP}?after={first_id}",
                json=parameters(TRIAGE, load("triage.json")),
            )
            assert ans.status_code == 200, ans.text
            decisions = store.query(limit=10)
            linked = [d for d in decisions if d["workflow_run_id"] == first_id]
            assert len(linked) == 1
    else:
        before = len(store.query(limit=50))
        url = HOOK if path == "/cds-services/{service_id}" else SMART_DECIDE
        body = hook_body() if url == HOOK else {"agent_id": TRIAGE, "focus": "Patient/pat-1"}
        for label, params, headers in (
            ("after_query", {"after": first_id}, {}),
            ("after_header", {}, {"X-Mendari-After": first_id}),
            ("shadow_query", {"shadow": "1"}, {}),
            ("shadow_header", {}, {"X-Mendari-Shadow": "true"}),
        ):
            refused = client.post(url, json=body, params=params, headers=headers)
            assert refused.status_code == 422, (route, label, refused.text)
            detail = refused.json()["detail"]
            assert "/decide" in detail and "/fhir/$decide" in detail
        assert len(store.query(limit=50)) == before


@pytest.mark.parametrize(
    ("query", "headers"),
    [
        ("?after=", {}),
        ("?after", {}),
        ("", {"X-Mendari-After": ""}),
        ("", {"X-Mendari-After": "   "}),
    ],
)
def test_an_empty_after_is_refused_not_read_as_no_link(
    tmp_path: Path, query: str, headers: dict[str, str]
) -> None:
    client, store = make_client(tmp_path)
    ans = client.post(f"{DECIDE}{query}", json=REFILL, headers=headers)
    assert ans.status_code == 422, ans.text
    assert ans.json()["detail"] == "after names an empty decision id"
    assert store.query(limit=10) == []


def test_after_sent_on_two_header_lines_takes_both(tmp_path: Path) -> None:
    """RL6: two `X-Mendari-After` header lines are both read (and comma-separated values too)."""
    client, _ = make_client(tmp_path)
    first = client.post(DECIDE, json=REFILL).json()["id"]
    branch_a = client.post(f"{DECIDE}?after={first}", json=REFILL).json()["id"]
    branch_b = client.post(f"{DECIDE}?after={first}", json=EMERGENCY).json()["id"]
    merged = client.post(
        DECIDE,
        json=REFILL,
        headers=[("X-Mendari-After", branch_a), ("X-Mendari-After", branch_b)],
    )
    assert merged.status_code == 200, merged.text
    body = merged.json()
    assert body["workflow_run"]["id"] == first
    assert body["workflow_run"]["after"] == [branch_a, branch_b]
    assert body["outcome"] == "HUMAN_REVIEW"
    # Comma-separated header line also splits into both ids.
    merged2 = client.post(
        DECIDE,
        json=REFILL,
        headers={"X-Mendari-After": f"{branch_a}, {branch_b}"},
    )
    assert merged2.status_code == 200, merged2.text
    assert merged2.json()["workflow_run"]["after"] == [branch_a, branch_b]


def test_a_shadow_yes_on_either_of_two_header_lines_is_shadow(tmp_path: Path) -> None:
    """TM1: `0` then `1` (or `1` then `0`) across header lines is shadow."""
    client, _ = make_client(tmp_path)
    for pair in ([("X-Mendari-Shadow", "0"), ("X-Mendari-Shadow", "1")],
                 [("X-Mendari-Shadow", "1"), ("X-Mendari-Shadow", "0")]):  # fmt: skip
        ans = client.post(DECIDE, json=REFILL, headers=pair)
        assert ans.status_code == 200, ans.text
        body = ans.json()
        assert body["outcome"] == "HUMAN_REVIEW"
        assert body["shadow"] == {"held_from": "AUTO"}


def test_a_shadow_yes_among_query_values_is_shadow(tmp_path: Path) -> None:
    """TM1: `?shadow=true&shadow=false` and `?shadow=false&shadow=true` are shadow."""
    client, _ = make_client(tmp_path)
    for query in ("?shadow=true&shadow=false", "?shadow=false&shadow=true"):
        ans = client.post(f"{DECIDE}{query}", json=REFILL)
        assert ans.status_code == 200, ans.text
        body = ans.json()
        assert body["outcome"] == "HUMAN_REVIEW"
        assert body["shadow"] == {"held_from": "AUTO"}


@pytest.mark.parametrize(
    ("query", "headers"),
    [
        ("?shadow=maybe&shadow=true", {}),
        ("?shadow=true&shadow=maybe", {}),
        ("?shadow=", {}),
        ("?shadow", {}),
        ("", {"X-Mendari-Shadow": ""}),
        ("", {"X-Mendari-Shadow": "maybe"}),
        ("", [("X-Mendari-Shadow", "true"), ("X-Mendari-Shadow", "maybe")]),
        ("", {"X-Mendari-Shadow": "1,"}),
        ("", {"X-Mendari-Shadow": "maybe, 1"}),
        ("?shadow=0,1", {}),
    ],
)
def test_a_shadow_value_neither_yes_nor_no_is_422_beside_any_other(
    tmp_path: Path, query: str, headers: Any
) -> None:
    """TM1, TL1, RB-2: any unrecognised or empty shadow value is 422, even beside a valid one."""
    client, store = make_client(tmp_path)
    ans = client.post(f"{DECIDE}{query}", json=REFILL, headers=headers)
    assert ans.status_code == 422, ans.text
    assert "maybe" not in ans.text
    assert store.query(limit=10) == []


def test_comma_folded_shadow_headers_are_read_per_rfc_9110(tmp_path: Path) -> None:
    """RB-2: proxies folding duplicate `X-Mendari-Shadow` lines with commas still work (`0, 1`
    is shadow; `0, 0` is live, including on routes that refuse shadow mode)."""
    client, _ = make_client(tmp_path)
    folded_yes = client.post(DECIDE, json=REFILL, headers={"X-Mendari-Shadow": "0, 1"})
    assert folded_yes.status_code == 200, folded_yes.text
    assert folded_yes.json()["shadow"] == {"held_from": "AUTO"}
    folded_no = client.post(DECIDE, json=REFILL, headers={"X-Mendari-Shadow": "0, 0"})
    assert folded_no.status_code == 200, folded_no.text
    assert folded_no.json()["outcome"] == "AUTO"
    assert "shadow" not in folded_no.json()
    cds_no = client.post(HOOK, json=hook_body(), headers={"X-Mendari-Shadow": "0, 0"})
    assert cds_no.status_code == 200, cds_no.text


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("1", True),
        ("true", True),
        ("True", True),
        ("YES", True),
        ("on", True),
        ("t", True),
        ("y", True),
        ("0", False),
        ("false", False),
        ("False", False),
        ("NO", False),
        ("off", False),
        ("f", False),
        ("n", False),
    ],
)
def test_todays_query_words_still_work_in_any_case(
    tmp_path: Path, value: str, expected: bool
) -> None:
    """TL1, VN4: every yes/no word works by query in any case."""
    client, _ = make_client(tmp_path)
    ans = client.post(f"{DECIDE}?shadow={value}", json=REFILL)
    assert ans.status_code == 200, ans.text
    body = ans.json()
    if expected:
        assert body["outcome"] == "HUMAN_REVIEW"
        assert body["shadow"] == {"held_from": "AUTO"}
    else:
        assert body["outcome"] == "AUTO"
        assert "shadow" not in body


@pytest.mark.parametrize(
    ("query", "headers", "expected"),
    [
        ("", {"X-Mendari-Shadow": "t"}, True),
        ("", {"X-Mendari-Shadow": "y"}, True),
        ("", {"X-Mendari-Shadow": " YES "}, True),
        ("?shadow=%20YES%20", {}, True),
        ("", {"X-Mendari-Shadow": " f "}, False),
        ("?shadow=%20OFF%20", {}, False),
    ],
)
def test_the_header_takes_the_query_s_words_and_every_value_is_stripped(
    tmp_path: Path, query: str, headers: dict[str, str], expected: bool
) -> None:
    """FL3, FL4, VN4: the header takes the query's words (including t, y) and strips whitespace."""
    client, _ = make_client(tmp_path)
    ans = client.post(f"{DECIDE}{query}", json=REFILL, headers=headers)
    assert ans.status_code == 200, ans.text
    body = ans.json()
    if expected:
        assert body["outcome"] == "HUMAN_REVIEW" and body["shadow"] == {"held_from": "AUTO"}
    else:
        assert body["outcome"] == "AUTO" and "shadow" not in body


def test_the_api_reference_lists_after_and_shadow_on_the_routes_that_take_them(
    tmp_path: Path,
) -> None:
    """FL4: `/openapi.json` lists `after` (array of strings) and `shadow` (string, never bool)
    on every route in `DECIDES` that takes them."""
    client, _ = make_client(tmp_path)
    spec = client.get("/openapi.json").json()
    for (method, path), takes in DECIDES.items():
        if not takes:
            continue
        op = spec["paths"][path][method.lower()]
        params = {p["name"]: p for p in op.get("parameters", []) if p.get("in") == "query"}
        assert "after" in params and "shadow" in params, (path, params)
        # shadow is declared as text, never boolean (anyOf string|null or string).
        shadow_schema = params["shadow"]["schema"]
        types = {
            s.get("type")
            for s in shadow_schema.get("anyOf", [shadow_schema])
            if isinstance(s, dict)
        }
        assert "string" in types and "boolean" not in types, (path, shadow_schema)
        after_schema = params["after"]["schema"]
        after_types = {
            s.get("type") for s in after_schema.get("anyOf", [after_schema]) if isinstance(s, dict)
        }
        assert "array" in after_types, (path, after_schema)


def test_a_shadow_no_on_a_route_that_refuses_decides_as_before(tmp_path: Path) -> None:
    """RL7: `X-Mendari-Shadow: 0` or `?shadow=false` on a CDS Hooks call decides normally."""
    client, _ = make_client(tmp_path)
    for params, headers in (({}, {"X-Mendari-Shadow": "0"}), ({"shadow": "false"}, {})):
        ans = client.post(HOOK, json=hook_body(), params=params, headers=headers)
        assert ans.status_code == 200, ans.text
        assert "cards" in ans.json()


def test_an_unknown_shadow_value_on_a_route_that_refuses_is_422(tmp_path: Path) -> None:
    """TM1: an unrecognised shadow value on CDS Hooks or SMART decide is 422 before deciding."""
    client, store = make_client(tmp_path)
    for url, body in (
        (HOOK, hook_body()),
        (SMART_DECIDE, {"agent_id": TRIAGE, "focus": "Patient/pat-1"}),
    ):
        for params, headers in (({}, {"X-Mendari-Shadow": "enabled"}), ({"shadow": ""}, {})):
            ans = client.post(url, json=body, params=params, headers=headers)
            assert ans.status_code == 422, (url, params, headers, ans.text)
    assert store.query(limit=10) == []


def test_after_an_unknown_decision_is_404_and_records_nothing_and_spends_no_quota(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TN7: unknown `after` is 404, records nothing, spends no org quota, while the guard's
    per-principal daily cap still counts the request."""
    monkeypatch.setenv("MENDARI_ORG_DAILY_LIMITS", "decisions=1")
    monkeypatch.setenv("MENDARI_PRINCIPAL_DAILY_LIMIT", "2")
    monkeypatch.setenv("MENDARI_RATE_LIMITS", "off")
    monkeypatch.setenv("MENDARI_OIDC_ISSUER", "https://idp.example.org")
    monkeypatch.setenv("MENDARI_OIDC_CLIENT_ID", "mendari-org")
    encrypt_mode(monkeypatch)
    client, store = make_client(tmp_path)
    made = store.create_api_key(org="clinic-a", name="svc", role="service", created_by="admin")
    headers = {"Authorization": f"Bearer {made['key']}"}
    missing = str(uuid.uuid4())
    # Request 1: unknown `after` -> 404; records nothing; org quota untouched; guard counts 1 of 2.
    refused = client.post(f"{DECIDE}?after={missing}", json=REFILL, headers=headers)
    assert refused.status_code == 404, refused.text
    assert refused.json()["detail"] == "after[0] names no decision this agent may follow"
    assert store.query(limit=10) == []
    with store._db.session(exclusive=False) as db:
        assert db.all("SELECT * FROM org_usage") == []
    # Request 2: real decision succeeds (org quota 1 still available, principal cap 2 of 2).
    ok = client.post(DECIDE, json=REFILL, headers=headers)
    assert ok.status_code == 200, ok.text
    # Request 3: guard's per-principal daily cap (2) now refuses with 429
    # (proving request 1 counted against the principal cap).
    capped = client.post(DECIDE, json=REFILL, headers=headers)
    assert capped.status_code == 429, capped.text


def test_after_another_agents_decision_is_refused_as_an_unknown_one_is(tmp_path: Path) -> None:
    client, store = make_client(tmp_path)
    first = client.post(DECIDE, json=REFILL).json()["id"]
    unknown = str(uuid.uuid4())
    other_route = "/api/agents/mendari-test/clinical-review/decide"
    payload = {"text": "synthetic clinical note"}
    by_other = client.post(f"{other_route}?after={first}", json=payload)
    by_unknown = client.post(f"{other_route}?after={unknown}", json=payload)
    assert by_other.status_code == by_unknown.status_code == 404
    assert by_other.json()["error"] == by_unknown.json()["error"]
    assert by_other.json()["detail"].replace(first, "ID") == by_unknown.json()["detail"].replace(
        unknown, "ID"
    )
    assert len(store.query(limit=10)) == 1


def test_after_decisions_of_two_workflow_runs_is_409(tmp_path: Path) -> None:
    client, _ = make_client(tmp_path)
    run_a = client.post(DECIDE, json=REFILL).json()["id"]
    run_b = client.post(DECIDE, json=REFILL).json()["id"]
    conflict = client.post(f"{DECIDE}?after={run_a}&after={run_b}", json=REFILL)
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["error"] == "WorkflowRunConflict"


def test_after_17_decisions_or_a_full_workflow_run_is_422(tmp_path: Path) -> None:
    client, store = make_client(tmp_path)
    too_many = "&".join(f"after={uuid.uuid4()}" for _ in range(MAX_AFTER + 1))
    refused = client.post(f"{DECIDE}?{too_many}", json=REFILL)
    assert refused.status_code == 422, refused.text
    assert refused.json()["error"] == "WorkflowRunRefused"

    # Full run (MAX_RUN = 200 decisions).
    first = client.post(DECIDE, json=REFILL).json()
    last_id = first["id"]
    with store._db.session(exclusive=True) as db:
        for index in range(1, MAX_RUN):
            next_id = str(uuid.uuid4())
            stamp = f"2026-12-04T00:{index // 60:02d}:{index % 60:02d}.000+00:00"
            db.all(
                "INSERT INTO decisions (id, created_at, agent_id, agent_version, outcome, "
                "recommendation, priority, confidence, latency_ms, cost_usd, record, "
                "review_status, org, refused, provider_errors, workflow_run_id, after_ids, "
                "agent_digest, held_from) VALUES "
                "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    next_id,
                    stamp,
                    TRIAGE,
                    "1.0.0",
                    Outcome.AUTO.value,
                    "pharmacy",
                    "routine",
                    0.97,
                    1.0,
                    0.0,
                    "{}",
                    "not_required",
                    "default",
                    0,
                    0,
                    first["id"],
                    _canonical([last_id]),
                    first["agent"]["digest"],
                    None,
                ),
            )
            last_id = next_id
    full = client.post(f"{DECIDE}?after={last_id}", json=REFILL)
    assert full.status_code == 422, full.text
    assert full.json()["error"] == "WorkflowRunRefused"


def test_a_shadow_decide_after_a_live_decision_is_409(tmp_path: Path) -> None:
    client, _ = make_client(tmp_path)
    live = client.post(DECIDE, json=REFILL).json()["id"]
    conflict = client.post(f"{DECIDE}?after={live}", json=REFILL, headers={"X-Mendari-Shadow": "1"})
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["error"] == "WorkflowRunConflict"


def test_fhir_decide_and_the_decide_operation_take_after_and_shadow_mode(tmp_path: Path) -> None:
    client, store = make_client(tmp_path)
    # 1. /fhir/decide in shadow mode, then linked step in shadow mode.
    first_fhir = client.post(FHIR_DECIDE, json=fhir_bundle(), headers={"X-Mendari-Shadow": "1"})
    assert first_fhir.status_code == 200, first_fhir.text
    first_dec = first_fhir.json()["decision"]
    assert first_dec["outcome"] == "HUMAN_REVIEW"
    assert first_dec["shadow"] == {"held_from": "AUTO"}
    second_fhir = client.post(
        f"{FHIR_DECIDE}?after={first_dec['id']}&shadow=true", json=fhir_bundle()
    )
    assert second_fhir.status_code == 200, second_fhir.text
    second_dec = second_fhir.json()["decision"]
    assert second_dec["workflow_run"]["id"] == first_dec["id"]
    assert second_dec["shadow"] == {"held_from": "AUTO"}
    # 2. /fhir/$decide takes X-Mendari-Shadow (previously ignored!) and after.
    first_op = client.post(
        DECIDE_OP,
        json=parameters(TRIAGE, load("triage.json")),
        headers={"X-Mendari-Shadow": "1"},
    )
    assert first_op.status_code == 200, first_op.text
    op_records = [
        d for d in store.query(limit=20) if d["id"] not in (first_dec["id"], second_dec["id"])
    ]
    assert len(op_records) == 1
    op_first = op_records[0]
    assert op_first["outcome"] == "HUMAN_REVIEW"
    assert op_first["held_from"] == "AUTO"
    second_op = client.post(
        DECIDE_OP,
        json=parameters(TRIAGE, load("triage.json")),
        headers={"X-Mendari-Shadow": "1", "X-Mendari-After": op_first["id"]},
    )
    assert second_op.status_code == 200, second_op.text
    linked_ops = [d for d in store.query(limit=20) if d["workflow_run_id"] == op_first["id"]]
    assert len(linked_ops) == 1 and linked_ops[0]["held_from"] == "AUTO"
    # 3. Bad shadow on /fhir/$decide returns 422 OperationOutcome.
    bad = client.post(f"{DECIDE_OP}?shadow=maybe", json=parameters(TRIAGE, load("triage.json")))
    assert bad.status_code == 422
    assert bad.headers["content-type"].startswith("application/fhir+json")
    assert bad.json()["resourceType"] == "OperationOutcome"


# -- GET /api/workflow-runs/{decision_id} and followers=True (Task 7) ----------------------------


def test_a_workflow_run_reads_whole_from_any_of_its_decisions(tmp_path: Path) -> None:
    client, _ = make_client(tmp_path)
    first = client.post(DECIDE, json=REFILL).json()["id"]
    second = client.post(f"{DECIDE}?after={first}", json=EMERGENCY).json()["id"]
    third = client.post(f"{DECIDE}?after={second}", json=REFILL).json()["id"]

    from_first = client.get(f"/api/workflow-runs/{first}")
    from_second = client.get(f"/api/workflow-runs/{second}")
    from_third = client.get(f"/api/workflow-runs/{third}")
    for resp in (from_first, from_second, from_third):
        assert resp.status_code == 200, resp.text
    assert from_first.json() == from_second.json() == from_third.json()
    run = from_first.json()
    assert run["id"] == first
    assert run["agent_id"] == TRIAGE
    assert run["shadow"] is False
    assert run["truncated"] is False
    assert [d["id"] for d in run["decisions"]] == [first, second, third]
    assert run["decisions"][0]["after"] == []
    assert run["decisions"][1]["after"] == [first]
    assert run["decisions"][2]["after"] == [second]


def test_an_unknown_decision_is_404(tmp_path: Path) -> None:
    client, _ = make_client(tmp_path)
    missing = str(uuid.uuid4())
    resp = client.get(f"/api/workflow-runs/{missing}")
    assert resp.status_code == 404, resp.text
    assert resp.json()["detail"] == f"unknown decision {missing}"


def test_a_workflow_run_holds_no_input_and_no_record(tmp_path: Path) -> None:
    client, _ = make_client(tmp_path)
    marker = "synthetic-patient-phrase-98765"
    first = client.post(DECIDE, json=message(f"Can you send a refill? {marker}")).json()["id"]
    second = client.post(
        f"{DECIDE}?after={first}", json=message(f"Crushing chest pain {marker}")
    ).json()["id"]
    resp = client.get(f"/api/workflow-runs/{second}")
    assert resp.status_code == 200, resp.text
    assert marker not in resp.text
    run = resp.json()
    for step in run["decisions"]:
        assert "input" not in step
        assert "record" not in step
        assert set(step) == {
            "id",
            "created_at",
            "agent_version",
            "outcome",
            "recommendation",
            "priority",
            "review_status",
            "final_label",
            "human_override",
            "reviewer",
            "resolved_at",
            "after",
            "held_from",
        }


def test_a_scoped_credential_gets_the_guards_403(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """RL11, ADR-0004: a scoped credential reads no audit or workflow-run JSON route; it gets the
    guard's 403 and reads workflow runs through FHIR (`Task?group-identifier=`)."""
    monkeypatch.setenv("MENDARI_OIDC_ISSUER", "https://idp.example.org")
    monkeypatch.setenv("MENDARI_OIDC_CLIENT_ID", "mendari-org")
    encrypt_mode(monkeypatch)
    client, store = make_client(tmp_path)
    svc = store.create_api_key(org="clinic-a", name="svc", role="service", created_by="admin")
    viewer = store.create_api_key(org="clinic-a", name="v", role="viewer", created_by="admin")
    scoped = store.create_api_key(
        org="clinic-a",
        name="scoped",
        role="viewer",
        created_by="admin",
        scopes="system/Task.s",
    )
    first = client.post(
        DECIDE, json=REFILL, headers={"Authorization": f"Bearer {svc['key']}"}
    ).json()["id"]
    # Unscoped viewer reads it.
    ok = client.get(
        f"/api/workflow-runs/{first}", headers={"Authorization": f"Bearer {viewer['key']}"}
    )
    assert ok.status_code == 200, ok.text
    # Scoped credential gets the guard's 403, as for /api/audit/{id}.
    refused = client.get(
        f"/api/workflow-runs/{first}", headers={"Authorization": f"Bearer {scoped['key']}"}
    )
    audit_refused = client.get(
        f"/api/audit/{first}", headers={"Authorization": f"Bearer {scoped['key']}"}
    )
    assert refused.status_code == audit_refused.status_code == 403


def test_the_record_counts_followers_and_the_decide_operation_reads_back_without(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """RL2, TN1: `GET /api/audit/{id}` passes `followers=True` so a run's first decision carries
    `followed_by`; `/fhir/$decide`'s read-back calls `store.get` without counting followers."""
    from mendari.core.audit import _decisions as decisions_mod

    client, _ = make_client(tmp_path)
    alone = client.post(DECIDE, json=REFILL).json()["id"]
    first = client.post(DECIDE, json=REFILL).json()["id"]
    second = client.post(f"{DECIDE}?after={first}", json=REFILL).json()["id"]
    third = client.post(f"{DECIDE}?after={second}", json=REFILL).json()["id"]

    got_first = client.get(f"/api/audit/{first}")
    assert got_first.status_code == 200 and got_first.json()["followed_by"] == 2
    got_second = client.get(f"/api/audit/{second}")
    assert got_second.status_code == 200 and "followed_by" not in got_second.json()
    got_third = client.get(f"/api/audit/{third}")
    assert got_third.status_code == 200 and "followed_by" not in got_third.json()
    got_alone = client.get(f"/api/audit/{alone}")
    assert got_alone.status_code == 200 and "followed_by" not in got_alone.json()

    called = 0
    real_followed_by = decisions_mod._followed_by

    def counted_followed_by(*args: Any, **kwargs: Any) -> Any:
        nonlocal called
        called += 1
        return real_followed_by(*args, **kwargs)

    monkeypatch.setattr(decisions_mod, "_followed_by", counted_followed_by)
    op = client.post(DECIDE_OP, json=parameters(TRIAGE, load("triage.json")))
    assert op.status_code == 200, op.text
    assert called == 0


def test_the_review_queue_says_how_many_decisions_follow_a_first_decision(tmp_path: Path) -> None:
    """FL2, VN3: `GET /api/review` passes `followers=True` so a first decision waiting in the
    queue carries `followed_by`; standalone and linked decisions do not."""
    client, _ = make_client(tmp_path)
    alone = client.post(DECIDE, json=EMERGENCY).json()["id"]
    first = client.post(DECIDE, json=EMERGENCY).json()["id"]
    second = client.post(f"{DECIDE}?after={first}", json=REFILL).json()["id"]
    third = client.post(f"{DECIDE}?after={second}", json=REFILL).json()["id"]

    queue = client.get("/api/review").json()
    by_id = {entry["id"]: entry for entry in queue}
    assert by_id[first]["followed_by"] == 2
    assert "followed_by" not in by_id[alone]
    assert "followed_by" not in by_id[second]
    assert "followed_by" not in by_id[third]
