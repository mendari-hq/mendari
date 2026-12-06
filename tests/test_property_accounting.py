# SPDX-License-Identifier: Apache-2.0
"""What the deployment counts is what went out (survey family J, wave W12).

About 15 bugs in the history were accounting that drifted from what happened: a budget charged
for a call never sent, a quota left untouched by one that was, a charge counted twice, a limit of
0 that admitted one. One property holds them: over any run of decisions, by any organization,
under any daily budget, call quota and decision quota (none, 0, or a few), whatever the model's
gateway answers (a priced answer, an unpriced one, a server error, an answer that is not the
contract, a connection that fails, a timeout):

- each decision moves the deployment's budget, its organization's call quota, the usage
  ledger's calls and the decision's own meter by exactly the requests the gateway received for
  it, and its organization's decision count by one if it was admitted and none if not;
- so a call the budget or a quota refused moves no counter and reaches no gateway, and a
  decision its quota refused calls nothing;
- no count ever passes its limit;
- at the end, the ledger's calls, by organization, are the gateway's requests, by organization.

The triage fixture's `llm` variants on both slots share one call a decision (a batch), as in
`tests/test_usage_ledger.py`. A gateway that answers `429` or `529` is asked once more (a retry of
the same counted call, `providers/http.py`) and is left to that file. SQLite, in-process; nothing
leaves the process. Everything is synthetic.
"""

from __future__ import annotations

import itertools
import json
from collections import Counter
from datetime import date
from pathlib import Path
from typing import Any

import httpx
import pytest
from hypothesis import HealthCheck, Phase, given, settings
from hypothesis import strategies as st

from mendari import Agent, AuditStore, CallBudget, Decision
from mendari.core import clock, tenancy
from mendari.providers.llm import LlmProvider
from tests.conftest import message

LLM = {"router": "llm", "screen": "llm"}
MODEL = "openai/gpt-oss-120b"
ORGS = ("clinic-a", "clinic-b")
TODAY = "2026-10-08"
ANSWERS = ("priced", "unpriced", "server_error", "not_the_contract", "no_connection", "timeout")
LIMIT = st.one_of(st.none(), st.integers(min_value=0, max_value=4))


def _completion(request: httpx.Request, priced: bool) -> dict[str, Any]:
    schema = json.loads(request.content)["response_format"]["json_schema"]["schema"]
    content = {
        question: {label: 1 / len(spec["properties"]) for label in spec["properties"]}
        for question, spec in schema["properties"].items()
    }
    usage: dict[str, Any] = {"prompt_tokens": 300, "completion_tokens": 40}
    if priced:
        usage["cost"] = 0.0012
    said = {"role": "assistant", "content": json.dumps(content)}
    return {"model": MODEL, "choices": [{"index": 0, "message": said}], "usage": usage}


class Gateway:
    """A fake AI Gateway that answers each request as the run says, and counts what it got."""

    def __init__(self) -> None:
        self.answers: list[str] = []
        self.received: Counter[str] = Counter()
        self.org = ""

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.received[self.org] += 1
        answer = self.answers.pop(0) if self.answers else "priced"
        if answer == "no_connection":
            raise httpx.ConnectError("synthetic: no connection", request=request)
        if answer == "timeout":
            raise httpx.ReadTimeout("synthetic: no answer in time", request=request)
        if answer == "server_error":
            return httpx.Response(500, json={"error": "synthetic"})
        if answer == "not_the_contract":
            return httpx.Response(200, json={"model": MODEL, "choices": []})
        return httpx.Response(200, json=_completion(request, priced=answer == "priced"))


@pytest.fixture
def gateway(monkeypatch: pytest.MonkeyPatch) -> Gateway:
    monkeypatch.setattr(clock, "today", lambda: date.fromisoformat(TODAY))
    monkeypatch.setenv("AI_GATEWAY_API_KEY", "gw-test-key")
    monkeypatch.setenv("LLM_MODEL", MODEL)
    fake = Gateway()
    original = LlmProvider.__init__

    def init(self: LlmProvider, *args: Any, **kwargs: Any) -> None:
        kwargs["client"] = httpx.Client(transport=httpx.MockTransport(fake))
        original(self, *args, **kwargs)

    monkeypatch.setattr(LlmProvider, "__init__", init)
    return fake


def _counts(store: AuditStore, org: str) -> tuple[int, int, int, int]:
    """The deployment's llm budget, the organization's llm calls and decisions, and the usage
    ledger's llm calls for it, today."""
    used = store.org_usage(org)
    ledger = sum(row["calls"] for row in store.usage_ledger(org) if row["provider_type"] == "llm")
    return store.usage("llm"), used.get("llm", 0), used.get("decisions", 0), ledger


def test_every_counter_moves_by_exactly_the_requests_that_went_out(
    tmp_path: Path, triage_agent: Agent, gateway: Gateway
) -> None:
    runs = itertools.count()

    @settings(
        max_examples=40,
        deadline=None,
        database=None,
        derandomize=True,
        phases=(Phase.generate,),
        suppress_health_check=list(HealthCheck),
    )
    @given(
        budget=LIMIT,
        call_quota=LIMIT,
        decision_quota=LIMIT,
        asked=st.lists(st.tuples(st.sampled_from(ORGS), st.sampled_from(ANSWERS)), max_size=8),
    )
    def holds(
        budget: int | None,
        call_quota: int | None,
        decision_quota: int | None,
        asked: list[tuple[str, str]],
    ) -> None:
        gateway.received.clear()
        org_limits = {
            name: limit
            for name, limit in (("llm", call_quota), ("decisions", decision_quota))
            if limit is not None
        }
        with AuditStore(tmp_path / f"run-{next(runs)}.db") as store:
            counted = CallBudget(store, {"llm": budget}, org_limits=org_limits)
            deciding = Decision(triage_agent, providers=LLM, store=store, budget=counted)
            for org, answer in asked:
                gateway.org, gateway.answers = org, [answer]
                before, sent = _counts(store, org), gateway.received[org]
                with tenancy.acting_for(org):
                    result = deciding(message("synthetic: may I have a refill?"))
                after, went_out = _counts(store, org), gateway.received[org] - sent
                admitted = after[2] - before[2]
                assert went_out <= 1  # one call a decision: its two slots share it
                assert after[0] - before[0] == went_out, ("budget", answer, result.errors)
                if call_quota is not None:
                    assert after[1] - before[1] == went_out, ("call quota", answer)
                assert after[3] - before[3] == went_out, ("ledger", answer, result.errors)
                meter = result.usage.get("llm")  # none only when nothing went out
                assert (meter.calls if meter is not None else 0) == went_out, ("meter", answer)
                if decision_quota is not None:
                    assert admitted in (0, 1)
                    if not admitted:  # a decision its quota refused calls nothing
                        assert went_out == 0
                else:
                    assert admitted == 0
                for count, limit in ((after[0], budget), (after[1], call_quota)):
                    assert limit is None or count <= limit
                if decision_quota is not None:
                    assert after[2] <= decision_quota
            for org in ORGS:
                assert _counts(store, org)[3] == gateway.received[org]

    holds()
