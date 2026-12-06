# SPDX-License-Identifier: Apache-2.0
"""A text planted in a request goes nowhere it may not (survey family B, wave W12).

About 35 bugs in the history were an echo: an error body, a log line, a URL, a chained record, a
shared report or a database's password repeating what a caller sent. The contract test holds
one marker per place against error answers (`tests/test_openapi_contract.py`), and
`tests/test_written_leaks.py` follows an agent's written texts; this is the property over a
caller's own text, drawn fresh for each example and planted where Hypothesis chooses: a
message's body or subject, a value of the wrong type, an item of a list where a text goes, a
value nested past what the schema reads, a key that is not shaped like a field name (one that
is, the reasons may name, `core/decision.py` `_where`), a review's or a rating's note. Each
example decides with it, asks a review and a rating, and then reads every report.

**Where it may be.** In the input as it is kept, and read back by those who may read inputs
(`GET /api/audit`, a decision, the review queue, the feedback export, which is inputs and
their ratings for whoever may export them): under PHI mode `off` in clear
(`decisions.record`, a note in `notes`), under `encrypt` sealed. **Where it may not**, in every
mode: an answer of 400 or more, a log record of any logger (its message and every field it
carries) or anything the process prints, and every report (the review summary, the statistics,
usage, deployments, evaluations, the committee packet, the validation brief, the FHIR exports
and searches, a decision as FHIR, the chain's verification, the
operator's checks and SLO, the administrative trail). Under `hash` and `encrypt` no row of
any table holds it in clear (a note is refused under `hash`, unread and unkept).

The search must find the marker where it may be, so an `off` run that finds it nowhere fails.
Everything here is synthetic.
"""

from __future__ import annotations

import logging
import sqlite3
import uuid
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from hypothesis import HealthCheck, Phase, given, settings
from hypothesis import strategies as st

from mendari.server.app import create_app
from tests.conftest import HASH_KEY_B64, TRIAGE_DIR, encrypt_mode

AGENT = "/api/agents/mendari-test/triage"
EXAMPLES = 12
# The aggregates and exports: none may hold a caller's text, whoever reads them.
REPORTS = (
    "/api/review/summary",
    "/api/stats",
    "/api/usage",
    "/api/deployments",
    "/api/evals",
    f"{AGENT}/committee-packet",
    f"{AGENT}/validation-brief",
    "/api/audit/export/fhir",
    "/api/audit/verify",
    "/api/audit/administrative",
    "/api/audit/administrative/export/fhir",
    "/fhir/Task",
    "/fhir/AuditEvent",
    "/fhir/Provenance",
    "/api/system/checks",
    "/api/system/slo",
)
# Where a text may be kept under `off`: the input in the decision's record, a note apart.
KEPT_IN_CLEAR = {("decisions", "record"), ("notes", "sealed")}  # `sealed`: in clear under `off`


@st.composite
def _planted(draw: st.DrawFn, marker: str) -> dict[str, Any]:
    """The triage fixture's input with the marker in one place a caller's text can go."""
    body = "synthetic routine refill question"
    where = draw(
        st.sampled_from(
            [
                "body",
                "subject",
                "body-wrong-type",
                "list",
                "deep",
                "key-root",
                "key-message",
                "channel",
            ]
        )
    )
    if where == "body":
        return {"message": {"body": f"{body} {marker}"}}
    if where == "subject":
        return {"message": {"body": body, "subject": marker}}
    if where == "body-wrong-type":
        return {"message": {"body": {"text": marker}}}
    if where == "list":
        return {"message": {"body": [marker, body]}}
    if where == "deep":
        return {"message": {"body": body, "extra": {"a": [{"b": marker}]}}}
    if where == "key-root":  # not shaped like a field name, so no reason names it
        return {"message": {"body": body}, f"#{marker} key": 1}
    if where == "key-message":
        return {"message": {"body": body, f"{marker}!": "x"}}
    return {"message": {"body": body, "channel": marker}}


def _texts_of_rows(db: Path) -> list[tuple[str, str, str]]:
    """Every value of every table, as text: (table, column, value)."""
    found = []
    with sqlite3.connect(db) as connection:
        tables = [
            row[0]
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
        ]
        for table in tables:
            columns = [row[1] for row in connection.execute(f"PRAGMA table_info('{table}')")]
            for column in columns:
                for (value,) in connection.execute(f"SELECT \"{column}\" FROM '{table}'"):
                    if value is not None:
                        text = (
                            value.decode("utf-8", "replace")
                            if isinstance(value, bytes)
                            else str(value)
                        )
                        found.append((table, column, text))
    connection.close()
    return found


def _logged(records: list[logging.LogRecord]) -> str:
    """What the log records say: each message and every field each carries."""
    return "\n".join(f"{record.getMessage()} {record.__dict__!r}" for record in records)


@pytest.mark.parametrize("phi", ["off", "hash", "encrypt"])
def test_a_planted_text_reaches_no_log_no_error_no_report_and_no_row_it_may_not(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capfd: pytest.CaptureFixture[str],
    phi: str,
) -> None:
    if phi == "encrypt":
        encrypt_mode(monkeypatch)
    else:
        monkeypatch.setenv("MENDARI_PHI_MODE", phi)
        monkeypatch.setenv("MENDARI_INPUT_HASH_KEY", HASH_KEY_B64)
    caplog.set_level(logging.DEBUG)
    db = tmp_path / "audit.db"
    found_where_it_may: list[str] = []
    with TestClient(create_app(db_path=db, agents_paths=[TRIAGE_DIR])) as client:

        @settings(
            max_examples=EXAMPLES,
            deadline=None,
            database=None,
            derandomize=True,
            phases=(Phase.generate,),
            suppress_health_check=list(HealthCheck),
        )
        @given(st.data())
        def holds(data: st.DataObject) -> None:
            marker = (
                f"qsynth{uuid.uuid4().hex[:16]}z"  # fresh, so a row of an earlier one never counts
            )
            planted = data.draw(_planted(marker))
            caplog.clear()
            answers = []
            decided = client.post(f"{AGENT}/decide", json=planted)
            answers.append(decided)
            plain = client.post(f"{AGENT}/decide", json={"message": {"body": "synthetic refill"}})
            assert plain.status_code == 200, plain.text[:200]
            decision = plain.json()["id"]
            answers.append(
                client.post(
                    f"/api/audit/{decision}/feedback",
                    json={"rating": "down", "reporter": "synthetic-rater", "note": marker},
                )
            )
            # A label that is not one of the question's is refused (409) without echoing it;
            # then a review with a label of the agent's keeps its note (where notes are kept),
            # so the note goes on into the queue, the summary, the FHIR Tasks and the exports.
            answers.append(
                client.post(
                    f"/api/review/{decision}",
                    json={"final_label": marker, "reviewer": "synthetic-nurse", "note": marker},
                )
            )
            reviewed = client.post(
                f"/api/review/{decision}",
                json={"final_label": "nurse", "reviewer": "synthetic-nurse", "note": marker},
            )
            answers.append(reviewed)
            if phi != "hash":  # under `hash` a note is refused, unread and unkept
                assert reviewed.status_code == 200, reviewed.text[:200]
                assert reviewed.json()["final_label"] == "nurse"
            answers.append(client.get("/api/audit", params={"agent": marker}))
            for answer in answers:
                if answer.status_code >= 400:
                    assert marker not in answer.text, f"{answer.request.url}: {answer.text[:200]}"
            reports = [client.get(path) for path in REPORTS]
            reports.append(client.get(f"/api/audit/{decision}/fhir"))
            if decided.status_code == 200:
                reports.append(client.get(f"/api/audit/{decided.json()['id']}/fhir"))
            for report in reports:
                assert report.status_code < 500, report.request.url
                assert marker not in report.text, f"{report.request.url}: {marker}"
            assert marker not in _logged(caplog.records)
            out, err = capfd.readouterr()
            assert marker not in out and marker not in err
            rows = [(t, c) for t, c, value in _texts_of_rows(db) if marker in value]
            if phi == "off":
                assert set(rows) <= KEPT_IN_CLEAR, rows
                found_where_it_may.extend(f"{t}.{c}" for t, c in rows)
            else:
                assert not rows, rows

        holds()
    if phi == "off":  # the search finds what it looks for: an input, and a note kept apart
        assert {"decisions.record", "notes.sealed"} <= set(found_where_it_may)
