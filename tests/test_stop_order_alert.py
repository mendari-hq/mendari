# SPDX-License-Identifier: Apache-2.0
"""The nightly order check (ADR-0037, section 1, point 8): the scheduled checkpoint verifies the
chain, the stops' order with it, and says what it found (`server/scheduled_routes.py`,
`stops_passed`).

A finding on an event written before `mendari-engine/4` is `legacy`, a race a chain written
before this wave can hold: one security log line (`audit.order`, outcome `ok`, reason
`legacy`, the decisions' ids and a count), and no alert. A finding since (planted here by
moving where `legacy` ends, `_order.ORDERED_FROM`, as a legacy one is: this engine writes past
`/4`) is an error: the same line with outcome
`error`, and one critical `audit_order` alert to MENDARI_ALERT_WEBHOOK. A webhook that is not
usable posts nothing and says so. Either way the checkpoint is recorded: an order finding never
breaks the chain. Every message is synthetic."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import httpx
import pytest

from mendari import Decision
from mendari import alerts as alerts_module
from mendari.core.audit import ENGINE_SCHEMA, _order
from mendari.errors import MendariError
from mendari.server import scheduled_routes
from tests.conftest import encrypted_store, message, security_lines
from tests.test_held_texts import writing
from tests.test_signed_checkpoint import CRON, serving

REFILL = "Could you refill my lisinopril?"  # AUTO, with a contact released `automated`


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Each alert posted to the webhook, as sent."""
    posted: list[dict[str, Any]] = []

    def post(url: str, **kwargs: Any) -> httpx.Response:
        posted.append(json.loads(kwargs["content"]))
        return httpx.Response(204, request=httpx.Request("POST", url))

    monkeypatch.setattr(alerts_module, "post_within", post)
    return posted


def past_a_hold(tmp_path: Path) -> str:
    """A chain with a decision automated past a hold that covers it: made by a Decision that
    reads no hold (what a stale read amounts to). Its id."""
    store = encrypted_store(tmp_path / "a.db")
    store.hold_automation(
        org=None, agent_id=None, agent_digest=None, reason="a synthetic drill", set_by="test"
    )
    made = Decision.from_path(writing(tmp_path), store=store).decide(message(REFILL))
    assert made.outcome.value == "AUTO"
    return made.id


def checkpoint(client: Any, capsys: pytest.CaptureFixture[str]) -> tuple[Any, list[Any]]:
    capsys.readouterr()
    ran = client.get("/api/internal/checkpoint", headers={"authorization": f"Bearer {CRON}"})
    lines = security_lines(capsys.readouterr().out)
    return ran.json(), [line for line in lines if line.get("event") == "audit.order"]


def test_a_legacy_finding_is_logged_once_and_alerts_nobody(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    sent: list[dict[str, Any]],
) -> None:
    # This engine writes past the mark the order is held from (ADR-0037): legacy is planted by
    # moving where it ends past this engine's writes.
    monkeypatch.setattr(_order, "ORDERED_FROM", ENGINE_SCHEMA.version + 1)
    client = serving(tmp_path, monkeypatch)
    decided = past_a_hold(tmp_path)
    answer, (line,) = checkpoint(client, capsys)
    assert answer == {"ok": True, "recorded": True, "signed": True}
    assert (line["outcome"], line["reason"], line["ids"]) == ("ok", "legacy", [decided])
    assert line["count"] == 2  # the decision, and its contact released `automated`
    assert sent == []


def test_a_finding_since_engine_four_is_an_error_and_one_critical_alert(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    sent: list[dict[str, Any]],
) -> None:
    client = serving(tmp_path, monkeypatch)
    decided = past_a_hold(tmp_path)
    monkeypatch.setattr(_order, "ORDERED_FROM", 3)  # this engine's writes count as held to it
    answer, (line,) = checkpoint(client, capsys)
    assert answer == {"ok": True, "recorded": True, "signed": True}
    assert (line["outcome"], line["reason"], line["ids"]) == ("error", "past_stop", [decided])
    (alert,) = sent
    assert (alert["event"], alert["organization"]) == ("audit.order", None)
    (said,) = alert["alerts"]
    assert (said["severity"], said["kind"]) == ("critical", "audit_order")
    assert decided not in json.dumps(alert)  # the alert names no decision: the log does


def test_a_chain_with_no_finding_says_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    sent: list[dict[str, Any]],
) -> None:
    client = serving(tmp_path, monkeypatch)
    store = encrypted_store(tmp_path / "a.db")
    Decision.from_path(writing(tmp_path), store=store).decide(message(REFILL))
    monkeypatch.setattr(_order, "ORDERED_FROM", 3)
    answer, lines = checkpoint(client, capsys)
    assert answer["ok"] is True and lines == [] and sent == []


def test_an_unusable_webhook_posts_nothing_and_says_so(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
    sent: list[dict[str, Any]],
) -> None:
    client = serving(tmp_path, monkeypatch)
    decided = past_a_hold(tmp_path)
    monkeypatch.setattr(_order, "ORDERED_FROM", 3)

    def refused(webhook: str) -> None:
        raise MendariError("not a webhook this deployment may post to")

    monkeypatch.setattr(scheduled_routes, "check_webhook", refused)
    with caplog.at_level(logging.WARNING):
        answer, (line,) = checkpoint(client, capsys)
    assert answer["ok"] is True and sent == []
    assert (line["outcome"], line["ids"]) == ("error", [decided])
    assert "the alert webhook is not usable: no alert is posted" in caplog.text
