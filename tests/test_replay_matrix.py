# SPDX-License-Identifier: Apache-2.0
"""What a replay rebuilds, and what it names as not rebuilt, under each PHI mode (ADR-0037,
section 2, point 7): a keyed `/decide` sent again after its decision was held for a person,
after a person reviewed it, after its content was erased, and a database first written under
`off` read under another mode. Every message is synthetic."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient

from mendari import AuditStore
from mendari.server.app import create_app
from tests.conftest import DEMO_AGENT_DIR, HASH_KEY_B64, PHI_KEY_B64, message
from tests.test_held_texts import MODES

AGENT = "mendari/portal-message-agent"
DECIDE = f"/api/agents/{AGENT}/decide"
LETTER = "Synthetic: could you refill my lisinopril, please? I have a few days left."
# What a replay of a held decision leaves out, by mode: under `off` its held texts and its
# held action's arguments are plain notes, and rebuilt; under `encrypt` they are sealed, and a
# replay never opens one; under `hash` they were never kept. Its answers' evidence is in the
# chained record under `off` only.
HELD: dict[str, dict[str, str]] = {
    "off": {},
    "encrypt": {"evidence": "sealed", "actions.arguments": "sealed", "outputs": "sealed"},
    "hash": {"evidence": "not_kept", "actions.arguments": "not_kept", "outputs": "not_kept"},
}


# What a replay says of a held action's arguments once a person reviewed the decision.
REVIEWED_ARGUMENTS = {"off": "not_kept", "encrypt": "sealed", "hash": "not_kept"}


def phi_env(monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    monkeypatch.setenv("MENDARI_PHI_MODE", mode)
    if mode != "off":
        monkeypatch.setenv("MENDARI_INPUT_HASH_KEY", HASH_KEY_B64)
    if mode == "encrypt":
        monkeypatch.setenv("MENDARI_PHI_KEY", PHI_KEY_B64)


@pytest.fixture
def held_line(
    db_target: str, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> Iterator[tuple[TestClient, AuditStore, str]]:
    mode = request.param
    phi_env(monkeypatch, mode)
    with (
        TestClient(create_app(db_path=db_target, agents_paths=[DEMO_AGENT_DIR])) as client,
        AuditStore(db_target, phi=MODES[mode]) as store,
    ):
        hold = client.post("/api/holds", json={"reason": "a drill", "agent_id": AGENT})
        assert hold.status_code == 201, hold.text
        yield client, store, mode


def keyed(client: TestClient, key: str) -> Any:
    return client.post(DECIDE, json=message(LETTER), headers={"Idempotency-Key": key})


@pytest.mark.parametrize("held_line", list(MODES), indirect=True)
def test_a_held_decision_s_replay_names_what_its_mode_did_not_keep(
    held_line: tuple[TestClient, AuditStore, str],
) -> None:
    client, _, mode = held_line
    once = keyed(client, "matrix-held")
    assert once.status_code == 200, once.text
    first = once.json()
    assert first["outcome"] == "HUMAN_REVIEW"
    again = keyed(client, "matrix-held")
    assert again.status_code == 200 and again.headers["Idempotent-Replayed"] == "true"
    replay = again.json()
    assert replay["id"] == first["id"] and replay["outcome"] == first["outcome"]
    assert replay["reasons"] == first["reasons"]
    assert replay["replay"] == {"complete": not HELD[mode], "unavailable": HELD[mode]}
    assert [(a["id"], a["disposition"]) for a in replay["actions"]] == [
        (a["id"], a["disposition"]) for a in first["actions"]
    ]
    if mode == "off":  # rebuilt as first answered
        assert replay["outputs"] == first["outputs"]
        assert [a["arguments"] for a in replay["actions"]] == [
            a["arguments"] for a in first["actions"]
        ]
    else:
        assert "outputs" not in replay
        assert all(a["arguments"] == {} for a in replay["actions"])


@pytest.mark.parametrize("held_line", list(MODES), indirect=True)
def test_once_a_person_reviewed_it_a_replay_carries_no_held_text(
    held_line: tuple[TestClient, AuditStore, str],
) -> None:
    client, store, mode = held_line
    first = keyed(client, "matrix-reviewed").json()
    store.resolve_review(
        first["id"],
        final_label="refill",
        reviewer="synthetic reviewer",
        texts={name: "withhold" for name in first.get("outputs") or {"acknowledgement": ""}},
        deny_actions=[a["id"] for a in first["actions"] if a["disposition"] == "held"],
    )
    replay = keyed(client, "matrix-reviewed").json()
    assert replay["id"] == first["id"]
    assert replay["replay"]["complete"] is False
    assert replay["replay"]["unavailable"]["outputs"] == "reviewed"
    assert "outputs" not in replay
    # Its action's arguments: what the mode keeps of them, and under `off` no longer the plain
    # note once a person gave their verdict (ADR-0037's table).
    assert first["actions"]
    assert replay["replay"]["unavailable"]["actions.arguments"] == REVIEWED_ARGUMENTS[mode]
    assert all(a["arguments"] == {} for a in replay["actions"])


@pytest.mark.parametrize("held_line", ["encrypt"], indirect=True)
def test_a_decision_whose_content_was_erased_is_410(
    held_line: tuple[TestClient, AuditStore, str],
) -> None:
    client, store, _ = held_line
    first = keyed(client, "matrix-erased").json()
    store.erase_input(first["id"], erased_by="synthetic eraser", reason="request")
    gone = keyed(client, "matrix-erased")
    assert gone.status_code == 410
    assert gone.json()["error"] == "KeyGone"
    assert "Idempotent-Replayed" not in gone.headers


@pytest.mark.parametrize("held_line", ["encrypt", "off"], indirect=True)
def test_an_erasure_retry_never_erases_a_later_note_or_rebuilds_the_input(
    held_line: tuple[TestClient, AuditStore, str],
) -> None:
    client, store, mode = held_line
    decision = keyed(client, "before-erasure").json()["id"]
    path = f"/api/audit/{decision}/erase"
    header = {"Idempotency-Key": "erase-once"}
    body = {"reason": "request"}
    first = client.post(path, json=body, headers=header)
    assert first.status_code == 200, first.text
    erased = first.json()
    assert erased["notes"] and erased["input"] == (mode == "encrypt")
    assert erased["still_in_chain"] == (mode == "off")
    mismatch = client.post(path, json={"reason": "error"}, headers=header)
    assert mismatch.status_code == 422 and mismatch.json()["error"] == "KeyMismatch"
    feedback = store.record_feedback(decision, rating="up", reporter="staff", note="later")
    later = feedback["note_ref"]["id"]
    again = client.post(path, json=body, headers=header)
    assert again.status_code == 200 and again.headers["Idempotent-Replayed"] == "true"
    assert {k: v for k, v in again.json().items() if k != "replay"} == erased
    assert "later" not in again.text and later not in again.text
    with store._db.session(exclusive=False) as db:
        rows = db.all("SELECT id, erased_at FROM notes WHERE decision_id = ?", (decision,))
        ids = db.one("SELECT ids FROM idempotency_keys WHERE result_kind = 'erase'")["ids"]
    assert {row["id"]: row["erased_at"] for row in rows} == {
        **dict.fromkeys(erased["notes"], erased["erased_at"]),
        later: None,
    }
    assert store.replay_erasure(ids.split(), "another-org") is None
    assert store.replay_erasure([], "default") is None
    assert store.verify(notes=True)["ok"]
    if mode == "encrypt":
        assert keyed(client, "before-erasure").status_code == 410
    fresh = client.post(path, json=body, headers={"Idempotency-Key": "erase-new"})
    assert fresh.status_code == 200 and fresh.json()["notes"] == [later]
    assert fresh.json()["input"] is False
    for h, expected in [(header, erased), ({"Idempotency-Key": "erase-new"}, fresh.json())]:
        replayed = client.post(path, json=body, headers=h)
        assert {k: v for k, v in replayed.json().items() if k != "replay"} == expected
    with store._db.session(exclusive=True) as db:
        db.all(
            "UPDATE idempotency_keys SET ids = ? WHERE result_kind = 'erase' AND ids = ?",
            (ids[:-64] + "0" * 64, ids),
        )
    assert client.post(path, json=body, headers=header).status_code == 410


@pytest.mark.parametrize("held_line", ["encrypt"], indirect=True)
def test_an_input_only_erasure_can_be_replayed_without_a_note_timestamp(
    held_line: tuple[TestClient, AuditStore, str],
) -> None:
    client, store, _ = held_line
    decision = keyed(client, "one-input").json()["id"]
    store.purge_notes(0)
    path = f"/api/audit/{decision}/erase"
    header = {"Idempotency-Key": "just-input"}
    first = client.post(path, headers=header, json={"reason": "error"})
    assert first.status_code == 200 and first.json()["notes"] == [] and first.json()["input"]
    again = client.post(path, headers=header, json={"reason": "error"})
    assert again.status_code == 200 and again.headers["Idempotent-Replayed"] == "true"
    assert {k: v for k, v in again.json().items() if k != "replay"} == first.json()
    assert store.verify(notes=True)["ok"]


@pytest.mark.parametrize("mode", ["encrypt", "hash"])
def test_a_plain_note_an_off_period_left_is_not_opened_outside_off(
    db_target: str, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    """A database first run under `off`, then under another mode: the earlier period's plain
    notes are not opened by a replay (`not_kept`), as a reader would open them."""
    phi_env(monkeypatch, "off")
    with TestClient(create_app(db_path=db_target, agents_paths=[DEMO_AGENT_DIR])) as client:
        assert client.post("/api/holds", json={"reason": "a drill", "agent_id": AGENT}).is_success
        first = keyed(client, "matrix-off").json()
    # A key's hash is keyed by the mode's hash key, so a new hash key forgets the keys: what
    # the period after reads is the store's replay itself.
    with AuditStore(db_target, phi=MODES[mode]) as store:
        replay = store.replay_decision(first["id"])
    assert replay is not None and not replay.gone
    assert replay.replayed()["id"] == first["id"]
    assert replay.unavailable == {"actions.arguments": "not_kept", "outputs": "not_kept"}
    assert "outputs" not in replay.replayed()


def test_a_new_hash_key_forgets_the_keys(db_target: str, monkeypatch: pytest.MonkeyPatch) -> None:
    phi_env(monkeypatch, "off")
    with TestClient(create_app(db_path=db_target, agents_paths=[DEMO_AGENT_DIR])) as client:
        first = keyed(client, "matrix-rotated").json()
    phi_env(monkeypatch, "hash")
    with TestClient(create_app(db_path=db_target, agents_paths=[DEMO_AGENT_DIR])) as client:
        again = keyed(client, "matrix-rotated")
    assert again.status_code == 200 and "Idempotent-Replayed" not in again.headers
    assert again.json()["id"] != first["id"]


@pytest.mark.parametrize("held_line", list(MODES), indirect=True)
def test_a_review_key_keeps_verdicts_after_a_later_outcome_and_note_erasure(
    held_line: tuple[TestClient, AuditStore, str],
) -> None:
    client, store, mode = held_line
    result = keyed(client, "for-review").json()
    decision = result["id"]
    path = f"/api/review/{decision}"
    key = {"Idempotency-Key": "reviewed-once"}
    note = None if mode == "hash" else "synthetic review note"
    body = {
        "final_label": "refill",
        "reviewer": "reviewer",
        "note": note,
        "texts": {"acknowledgement": "withhold"},
        "deny_actions": [a["id"] for a in result["actions"] if a["disposition"] == "held"],
    }
    once = client.post(path, json=body, headers=key)
    assert once.status_code == 200, once.text
    assert (
        client.post(
            f"/api/audit/{decision}/outcome", json={"final_label": "appointment", "source": "ehr"}
        ).status_code
        == 200
    )

    def retry() -> dict[str, Any]:
        again = client.post(path, json=body, headers=key)
        assert again.status_code == 200 and again.headers["Idempotent-Replayed"] == "true"
        answer: dict[str, Any] = again.json()
        for field in (
            "reviewer",
            "resolved_at",
            "id",
            "final_label",
            "human_override",
            "outputs",
            "actions",
        ):
            assert answer[field] == once.json()[field]
        return answer

    replay = retry()
    assert replay["note"] == (note if mode == "off" else None)
    assert replay["replay"]["unavailable"] == ({"note": "sealed"} if mode == "encrypt" else {})
    if note:
        store.erase_input(decision, erased_by="synthetic", reason="request")
        after = retry()
        assert after["note"] is None and after["replay"]["unavailable"] == {"note": "erased"}
    assert client.post(path, json={**body, "final_label": "other"}, headers=key).status_code == 422
    with store._db.snapshot() as db:
        assert db.one("SELECT COUNT(*) AS n FROM audit_events WHERE event = 'review.resolved'") == {
            "n": 1
        }
        assert "synthetic review note" not in str(db.all("SELECT * FROM idempotency_keys"))
    assert store.verify()["ok"]


@pytest.mark.parametrize("held_line", list(MODES), indirect=True)
def test_a_feedback_key_replays_the_original_rating_and_cannot_supersede_a_correction(
    held_line: tuple[TestClient, AuditStore, str],
) -> None:
    client, store, mode = held_line
    result = keyed(client, "for-feedback").json()
    decision = result["id"]
    path = f"/api/audit/{decision}/feedback"
    headers = {"Idempotency-Key": "first-feedback"}
    note = None if mode == "hash" else "synthetic feedback note"
    one = {
        "rating": "down",
        "reporter": "reviewer",
        "note": note,
        "expected": {"question": "request", "label": "appointment"},
    }
    once = client.post(path, json=one, headers=headers)
    assert once.status_code == 200, once.text
    latest = client.post(
        path,
        json={"rating": "up", "reporter": "reviewer"},
        headers={"Idempotency-Key": "correction-feedback"},
    )
    assert latest.status_code == 200 and latest.json()["replaces"] == once.json()["id"]
    replay = client.post(path, json=one, headers=headers)
    assert replay.status_code == 200 and replay.headers["Idempotent-Replayed"] == "true"
    for field in (
        "id",
        "decision_id",
        "feedback_id",
        "created_at",
        "reporter",
        "rating",
        "expected",
        "replaces",
    ):
        assert replay.json()[field] == once.json()[field]
    assert replay.json()["note"] == (note if mode == "off" else None)
    assert replay.json()["replay"]["unavailable"] == (
        {"note": "sealed"} if mode == "encrypt" else {}
    )
    if note:
        store.erase_input(decision, erased_by="synthetic", reason="request")
        again = client.post(path, json=one, headers=headers)
        assert again.json()["replay"]["unavailable"] == {"note": "erased"}
        assert note not in again.text
    with store._db.snapshot() as db:
        assert db.one("SELECT id FROM feedback WHERE superseded_by IS NULL") == {
            "id": latest.json()["id"]
        }
        assert db.one("SELECT COUNT(*) AS n FROM feedback") == {"n": 2}
        assert "synthetic feedback note" not in str(db.all("SELECT * FROM idempotency_keys"))
    assert store.verify()["ok"]
