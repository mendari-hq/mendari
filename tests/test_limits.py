# SPDX-License-Identifier: Apache-2.0
"""Rate limits, per-organization quotas and the daily cap per principal (server/limits.py,
ADR-0005, ADR-0008), on SQLite and Postgres.

`tests/conftest.py` turns limits off for every other test; each test here turns them on. Synthetic
data only."""

from __future__ import annotations

import json
import logging
import os
import random
import re
import threading
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from hypothesis import HealthCheck, given
from hypothesis import settings as property_settings
from hypothesis import strategies as st
from starlette.routing import Route
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from mendari import alerts as alerts_module
from mendari import cli, settings
from mendari.alerts import AlertSettings
from mendari.core import clock, tenancy
from mendari.core.audit import AuditStore, Counted
from mendari.core.decision import CallBudget, Decision
from mendari.errors import MendariError, ProviderError
from mendari.providers import llm
from mendari.server import auth as auth_module
from mendari.server import limits as limits_module
from mendari.server.app import create_app, error_response, quota_alert
from mendari.server.auth import permission_for
from mendari.server.limits import (
    DEFAULT_RATES,
    Limiter,
    LimitSettings,
    Rate,
    client_ip_source,
    limit_settings,
)
from mendari.standards.fhir_client import GuardedHttp
from tests.conftest import (
    FIXTURE_AGENTS,
    ROOT,
    calm_agent,
    encrypt_mode,
    hosted,
    launched,
    member,
    message,
    security_lines,
    signed_in,
    without_request_id,
)
from tests.support.chart_fixture import ORDERS_SERVICE, draft, order_hook
from tests.support.chart_fixture import order_sign as orders_twin
from tests.support.fixture_records import SHOWCASE
from tests.support.platform import BUNDLE, COMMUNICATION, PATIENT
from tests.test_auth import IDP, FakeIdp
from tests.test_backend_services import (
    PUBLIC_URL,
    RSA_KEY,
    STRANGER,
    Server,
    ask,
    assertion,
)
from tests.test_backend_services import on as backend_on

INBOX = "mendari-test/triage"  # the agent these tests decide with
DECIDE = f"/api/agents/{INBOX}/decide"
HOOK = "/cds-services/mendari-test.triage"
ROUTINE = "Can you send a refill for metformin to my pharmacy on Main Street?"
NO_STORE = "no-store"
# The triage fixture's providers that automate in open mode: its screen's canned agent (its
# policy's `automation_requires`), with its router's keyword rules or, in `AUTOMATING`, the
# deployment's LLM (`llm_answers`), a remote call that budgets and quotas count.
SCREENED = {"screen": "agent"}
AUTOMATING = {"router": "llm", "screen": "agent"}
CHECKED = {"screen": "checked"}  # its agent (`calm_agent`, a live service) checked by its rules


def sign_in_on(monkeypatch: pytest.MonkeyPatch, limits: str) -> None:
    monkeypatch.setenv("MENDARI_OIDC_ISSUER", IDP)
    monkeypatch.setenv("MENDARI_OIDC_CLIENT_ID", "mendari-org")
    encrypt_mode(monkeypatch)  # sign-in never runs PHI mode off
    monkeypatch.setenv("MENDARI_RATE_LIMITS", limits)


def service_key(db: str) -> dict[str, str]:
    with AuditStore(db) as store:
        made = store.create_api_key(name="ehr", role="service", org="default", created_by="t")
    return {"authorization": f"Bearer {made['key']}"}


def person(db: str, role: str = "admin", host: str = "mendari.test") -> dict[str, str]:
    with AuditStore(db) as store:
        return signed_in(store, role=role, host=host)


def buckets(db: str) -> list[str]:
    with AuditStore(db) as store, store._db.session(exclusive=False) as session:
        return [row["bucket"] for row in session.all("SELECT bucket FROM rate_limits")]


def assert_retry_after(answer: Any) -> int:
    assert answer.status_code == 429, answer.text
    assert re.fullmatch(r"[1-9]\d*", answer.headers["retry-after"])
    assert answer.headers["cache-control"] == NO_STORE
    return int(answer.headers["retry-after"])


def llm_answers(monkeypatch: pytest.MonkeyPatch) -> None:
    """The deployment's LLM endpoint, answered in place of the network: the triage fixture's
    router asks it for a team, and it answers the pharmacy, surely."""
    monkeypatch.setenv("LLM_BASE_URL", "https://llm.test/v1")
    monkeypatch.setenv("LLM_MODEL", "test-model")
    monkeypatch.setenv("LLM_API_KEY", "test-key")
    teams = {"front_desk": 0.01, "nurse": 0.01, "pharmacy": 0.97, "billing": 0.01}
    message = {"role": "assistant", "content": json.dumps({"destination": teams})}
    choice = {"index": 0, "finish_reason": "stop", "message": message}
    usage = {"prompt_tokens": 100, "completion_tokens": 10}
    answer = {"model": "test-model", "choices": [choice], "usage": usage}
    monkeypatch.setattr(llm, "post_json", lambda *_, **__: answer)


# -- settings -------------------------------------------------------------------------------------


def test_limits_are_on_with_sign_in_and_off_in_open_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MENDARI_RATE_LIMITS")
    assert limit_settings(sign_in=True).mode == "on"
    assert limit_settings(sign_in=False).mode == "off"  # every caller there is one principal
    assert limit_settings(sign_in=True).rates == DEFAULT_RATES
    assert {name: str(rate) for name, rate in DEFAULT_RATES.items()} == {
        "signin": "300/min:120",
        "token": "60/min",
        "token_failures": "10/10min",
        "decide": "600/min:100",
        "evaluate": "6/h",
        "export": "10/h",
        "label": "60/min:30",
        "store": "240/h:60",
    }
    monkeypatch.setenv("MENDARI_RATE_LIMITS", "log, decide=1200/min:200, evaluate=20/h")
    chosen = limit_settings(sign_in=False)
    assert chosen.mode == "log"
    assert chosen.rates["decide"] == Rate(1200, 60, 200)
    assert chosen.rates["evaluate"] == Rate(20, 3600, 20)
    monkeypatch.setenv("MENDARI_RATE_LIMITS", "decide=30/min")  # overrides alone: default mode
    assert limit_settings(sign_in=True).mode == "on"


@pytest.mark.parametrize(
    ("variable", "value", "problem"),
    [
        ("MENDARI_RATE_LIMITS", "sometimes", "one mode"),
        ("MENDARI_RATE_LIMITS", "on,log", "one mode"),
        ("MENDARI_RATE_LIMITS", "on,decide=fast", "must look like"),
        ("MENDARI_RATE_LIMITS", "on,decide=600/day", "must look like"),
        ("MENDARI_RATE_LIMITS", "on,read=600/min", "no limit named"),
        ("MENDARI_RATE_LIMITS", "on,decide=0/min", "at least one"),
        ("MENDARI_RATE_LIMITS", "on,decide=600/min:0", "at least one"),
        ("MENDARI_ORG_DAILY_LIMITS", "decisions=many", "must look like"),
        ("MENDARI_ORG_DAILY_LIMITS", "tokens=5", "must look like"),
        ("MENDARI_ORG_DAILY_LIMITS", "decisions=5,decisions=6", "at most once"),
        ("MENDARI_ORG_DAILY_LIMITS", "eval_decisions=5", "must look like"),
        ("MENDARI_ORG_DAILY_LIMITS", "eval_LLM=50", "must look like"),
        ("MENDARI_ORG_DAILY_LIMITS", "eval_llm=5,eval_llm=6", "at most once"),
        ("MENDARI_ORG_DAILY_LIMITS", "eval_llm=-1", "must look like"),
        ("MENDARI_PRINCIPAL_DAILY_LIMIT", "many", "non-negative integer"),
        ("MENDARI_PRINCIPAL_DAILY_LIMIT", "-1", "non-negative integer"),
    ],
)
def test_a_bad_setting_fails_at_startup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, variable: str, value: str, problem: str
) -> None:
    monkeypatch.setenv(variable, value)
    with pytest.raises(MendariError, match=problem):
        create_app(db_path=tmp_path / "bad.db")


def test_a_quota_alert_webhook_is_checked_at_startup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MENDARI_ORG_DAILY_LIMITS", "decisions=5000")
    monkeypatch.setenv("MENDARI_ALERT_WEBHOOK", "http://alerts.example.org/hook")
    with pytest.raises(MendariError, match="https"):
        create_app(db_path=tmp_path / "hook.db")


# -- the algorithm --------------------------------------------------------------------------------


def test_a_bucket_admits_its_burst_then_one_per_interval(store: AuditStore) -> None:
    start = 1_800_000_000_000
    take = store.rate_take
    assert [take("b", 1000, 3000, start) for _ in range(3)] == [None, None, None]
    assert take("b", 1000, 3000, start) == 1000  # the burst is used: room again in a second
    assert store.rate_peek("b", 1000, 3000, start) == 1000  # a peek counts nothing
    assert take("b", 1000, 3000, start + 999) == 1
    assert take("b", 1000, 3000, start + 1000) is None  # one interval later, one more
    assert take("b", 1000, 3000, start + 1000) == 1000
    assert take("other", 1000, 3000, start) is None  # buckets are independent
    # Once the bucket has refilled it is the same as no row, and a purge deletes it.
    store.rate_purge(start + 4000, 100)
    assert store.rate_peek("b", 1000, 3000, start + 4000) is None
    with store._db.session(exclusive=False) as session:
        assert session.all("SELECT bucket FROM rate_limits") == []


def test_a_weighted_take_counts_all_or_nothing(store: AuditStore) -> None:
    """`cost` requests at once (a CDS order hook's draft orders): the same as `cost` single
    takes when they fit, nothing counted when they do not, and never more than the burst."""
    start = 1_800_000_000_000
    take = store.rate_take
    assert take("w", 1000, 3000, start, cost=2) is None
    assert take("w", 1000, 3000, start, cost=2) == 1000  # one left: two do not fit, none count
    assert take("w", 1000, 3000, start) is None  # the one left
    assert take("w", 1000, 3000, start + 1999, cost=2) == 1
    assert take("w", 1000, 3000, start + 2000, cost=2) is None  # two intervals, two more
    # More than the burst never fits, even in an empty bucket, and is not counted.
    assert take("big", 1000, 3000, start, cost=4) == 1000
    assert store.rate_peek("big", 1000, 3000, start) is None
    assert take("big", 1000, 3000, start, cost=3) is None


class _Gcra:
    """The model `rate_take` holds to, on one bucket: admitted when, with it, the bucket runs
    at most `tolerance` ahead of now; each admitted request moves `tat` one interval on."""

    def __init__(self, interval: int, tolerance: int):
        self.interval, self.tolerance = interval, tolerance
        self.tat: int | None = None

    def take(self, now: int, cost: int) -> int | None:
        step = self.interval * cost
        tat = now if self.tat is None else max(self.tat, now)
        wait = tat + step - self.tolerance - now  # more than the burst: always over 0
        if wait > 0:
            return wait
        self.tat = tat + step
        return None


def _within_the_rate(admitted: list[tuple[int, int]], rate: Rate) -> bool:
    """Whether every run of admitted requests (time, how many) holds `count` a `seconds` past
    the burst: from the first's time to the last's, at most `count * span / seconds` more."""
    for first in range(len(admitted)):
        taken = 0
        for last in range(first, len(admitted)):
            taken += admitted[last][1]
            span = admitted[last][0] - admitted[first][0]
            if (taken - rate.burst) * rate.seconds * 1000 > span * rate.count:
                return False
    return True


@pytest.mark.skipif(
    "MENDARI_TEST_DATABASE_URL" not in os.environ, reason="set MENDARI_TEST_DATABASE_URL"
)
def test_a_pool_opening_a_connection_leaves_the_random_state_the_properties_watch() -> None:
    """`tests/conftest.py` gives the pool a generator of its own: the pool's thread opened a
    connection while a property here drew its inputs, and Hypothesis failed the property."""
    import psycopg_pool.base
    from psycopg_pool import ConnectionPool

    # Which generator the pool draws from, not whether the process's state moved meanwhile:
    # any other thread of this worker may draw from `random` while this test runs.
    drawing = vars(psycopg_pool.base)["random"]
    assert getattr(drawing, "__self__", None) is not random._inst
    assert isinstance(getattr(drawing, "__self__", None), random.Random)
    drawn = {ConnectionPool._jitter(3600.0, -0.05, 0.0) for _ in range(20)}
    assert len(drawn) > 1 and all(3420.0 <= age <= 3600.0 for age in drawn)


_bucket_names = iter(range(10**9))


@property_settings(
    max_examples=60,
    deadline=None,
    database=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],  # a bucket of its own each
)
@given(
    count=st.integers(min_value=1, max_value=3_000),  # an interval of a third of a ms and up
    seconds=st.sampled_from([1, 2, 7, 60]),
    burst=st.integers(min_value=1, max_value=5),
    data=st.data(),
)
def test_a_bucket_is_its_model_and_never_admits_more_than_its_rate(
    store: AuditStore, count: int, seconds: int, burst: int, data: st.DataObject
) -> None:
    """The store's statement against the model (`_Gcra`), take by take, and what both admit
    against the rate: never more than `count` a `seconds` past the burst, over any span."""
    rate = Rate(count, seconds, burst)
    gaps = st.integers(min_value=0, max_value=2 * rate.interval_ms)
    takes = data.draw(st.lists(st.tuples(gaps, st.integers(1, 3)), min_size=1, max_size=40))
    model, bucket = _Gcra(rate.interval_ms, rate.tolerance_ms), f"model-{next(_bucket_names)}"
    now, admitted = 1_800_000_000_000, []
    for gap, cost in takes:
        now += gap
        answer = store.rate_take(bucket, rate.interval_ms, rate.tolerance_ms, now, cost)
        expected = model.take(now, cost)
        assert answer == expected, (now, cost)
        if answer is None:
            admitted.append((now, cost))
    assert _within_the_rate(admitted, rate)


def test_a_rate_that_does_not_divide_its_period_admits_no_more_than_it_says(
    store: AuditStore,
) -> None:
    """`700/s:1`: an interval of 1.43 ms, rounded to 1, admitted 1,000 a second (10,000 in 10 s
    where 7,001 is the most). Rounded up, to 2: 500, never more than 700 a second."""
    rate = Rate(700, 1, 1)
    assert (rate.interval_ms, Rate(3, 1, 1).interval_ms, Rate(2, 1, 1).interval_ms) == (2, 334, 500)
    assert all(r.interval_ms * r.count == r.seconds * 1000 for r in DEFAULT_RATES.values())
    start, admitted = 1_800_000_000_000, []
    for now in range(start, start + 1000):
        while store.rate_take("dense", rate.interval_ms, rate.tolerance_ms, now) is None:
            admitted.append((now, 1))
    assert len(admitted) == 500 and _within_the_rate(admitted, rate)


def test_a_purge_by_an_instance_whose_clock_runs_ahead_gives_no_bucket_its_burst_again(
    store: AuditStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two instances, one clock 200 ms ahead of the other's (`10/s:2`, 200 ms of burst): the
    one ahead purges every hundred takes, and a bucket just emptied on its clock is still full
    on the other's. Purged only once empty for `PURGE_MARGIN_MS`, it keeps its count: the
    slower instance admits its burst at one instant, never more, however often the other
    purges (it admitted 10 in five purges)."""
    settings_ = LimitSettings(mode="on", rates={"decide": Rate(10, 1, 2)})
    slow, fast = Limiter(store, settings_), Limiter(store, settings_)
    now = [1_900_000_000_000]
    monkeypatch.setattr(limits_module, "_now_ms", lambda: now[0])
    admitted = 0
    for _ in range(5):
        now[0] = 1_900_000_000_000
        admitted += sum(slow.hit("decide", "victim") is None for _ in range(3))
        now[0] = 1_900_000_000_000 + 200
        for other in range(limits_module.PURGE_EVERY):
            fast.hit("decide", f"other{other}")
    assert admitted == 2
    # Once empty for the margin, a bucket is purged.
    now[0] += limits_module.PURGE_MARGIN_MS + 1_000
    for other in range(limits_module.PURGE_EVERY):
        fast.hit("decide", f"later{other}")
    with store._db.session(exclusive=False) as session:
        assert session.one("SELECT bucket FROM rate_limits WHERE bucket = 'decide|victim'") is None


def test_sixteen_threads_never_exceed_the_limit(db_target: str) -> None:
    """160 attempts on one bucket from 16 threads, each through its own connection, against
    20 an hour (no refill during the test): exactly 20 are admitted."""
    store = AuditStore(db_target)
    rate = Rate(20, 3600, 20)
    admitted: list[bool] = []
    lock = threading.Lock()

    def attempt() -> None:
        for _ in range(10):
            now = int(time.time() * 1000)
            ok = store.rate_take("hot", rate.interval_ms, rate.tolerance_ms, now) is None
            with lock:
                admitted.append(ok)

    threads = [threading.Thread(target=attempt) for _ in range(16)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    store.close()
    assert len(admitted) == 160 and sum(admitted) == 20


def test_two_app_instances_share_one_count(db_target: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Serverless instances and replicas share nothing in memory: the count is in the database."""
    sign_in_on(monkeypatch, "on,decide=3/min")
    first = TestClient(create_app(db_path=db_target))
    second = TestClient(create_app(db_path=db_target))
    key = service_key(db_target)
    answers = [
        instance.post(DECIDE, json=message(ROUTINE), headers=key).status_code
        for instance in (first, second, first)
    ]
    assert answers == [200, 200, 200]
    assert_retry_after(second.post(DECIDE, json=message(ROUTINE), headers=key))
    assert_retry_after(first.post(DECIDE, json=message(ROUTINE), headers=key))
    # Another principal has its own bucket.
    other = person(db_target, host="testserver")
    assert first.post(DECIDE, json=message(ROUTINE), headers=other).status_code == 200


# -- refusals -------------------------------------------------------------------------------------


def test_a_refused_request_calls_no_provider_and_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sign_in_on(monkeypatch, "on,decide=1/min")
    db = str(tmp_path / "refused.db")
    client = TestClient(create_app(db_path=db))
    key = service_key(db)
    decided: list[str] = []
    real = Decision.decide

    def counted(self: Decision, *args: Any, **kwargs: Any) -> Any:
        decided.append(self.agent.id)
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Decision, "decide", counted)
    assert client.post(DECIDE, json=message(ROUTINE), headers=key).status_code == 200
    with AuditStore(db) as store:
        before = (len(store.query(limit=500)), store.verify()["events"])
    for route in (DECIDE, f"/api/agents/{INBOX}/fhir/decide", "/fhir/$decide"):
        assert_retry_after(client.post(route, json=message(ROUTINE), headers=key))
    assert decided == [INBOX]  # the agent ran once, for the request admitted
    with AuditStore(db) as store:
        assert (len(store.query(limit=500)), store.verify()["events"]) == before
        assert store.verify()["ok"]


ORDER_HOOK = ORDERS_SERVICE  # the chart fixture's order-sign twin
# The triage fixture's hook, its message prefetched: one decision a request.
HOOK_REQUEST = {
    "hook": "mendari-message-received",
    "hookInstance": "d1577c69-dfbe-44ad-ba6d-3e05e953b2ea",
    "context": {"communicationId": "msg-1", "patientId": "pat-1"},
    "prefetch": {"communication": COMMUNICATION, "patient": PATIENT},
}


def with_orders(tmp_path: Path) -> list[Path]:
    """What a server serves here beside the bundled fixtures: the chart fixture's order-sign
    twin (`tests/support/chart_fixture.py`), which decides each draft order it checks."""
    return [orders_twin(tmp_path / "twin"), FIXTURE_AGENTS]


def order_sign(orders: int) -> dict[str, Any]:
    """An order-sign request for the order-sign twin: `orders` copies of the synthetic showcase
    record's order as draft orders, each its own id, with the patient's chart prefetched."""
    order = draft(SHOWCASE)
    body = order_hook(SHOWCASE, *({**order, "id": f"sr{i}"} for i in range(orders)))
    body["hookInstance"] = str(uuid.uuid4())  # each call here spends new decisions
    return body


def decisions_in(db: str) -> int:
    with AuditStore(db) as store:
        return len(store.query(limit=500))


def test_an_order_hook_counts_one_decision_per_draft_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One order-sign request decides each draft order: each is one decision against the
    limit, all counted before the first is made, and a refused request decides none."""
    sign_in_on(monkeypatch, "on,decide=5/h")
    db = str(tmp_path / "orders.db")
    client = TestClient(create_app(db_path=db, agents_paths=with_orders(tmp_path)))
    key = service_key(db)
    three = client.post(ORDER_HOOK, json=order_sign(3), headers=key)
    assert three.status_code == 200, three.text
    assert len(three.json()["cards"]) == decisions_in(db) == 3
    # Two left: the guard takes one for the request, the other two orders do not fit.
    refused = client.post(ORDER_HOOK, json=order_sign(3), headers=key)
    assert assert_retry_after(refused) > 60 and refused.json()["error"] == "RateLimited"
    assert decisions_in(db) == 3  # the refused request decided nothing
    # One left: the other two orders were not charged.
    assert client.post(DECIDE, json=message(ROUTINE), headers=key).status_code == 200
    assert_retry_after(client.post(DECIDE, json=message(ROUTINE), headers=key))


def test_an_order_hook_decides_at_most_fifty_orders_a_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sign_in_on(monkeypatch, "on")
    db = str(tmp_path / "cap.db")
    served = with_orders(tmp_path)
    client = TestClient(create_app(db_path=db, agents_paths=served))
    key = service_key(db)
    over = client.post(ORDER_HOOK, json=order_sign(51), headers=key)
    assert over.status_code == 400, over.text
    assert without_request_id(over.json(), over) == {
        "error": "CdsHooksError",
        "detail": "51 draft orders to decide; at most 50 in one request",
    }
    assert decisions_in(db) == 0
    assert client.post(ORDER_HOOK, json=order_sign(50), headers=key).status_code == 200
    assert decisions_in(db) == 50
    # Under a decide limit whose burst is smaller, the burst is the most one request may decide.
    monkeypatch.setenv("MENDARI_RATE_LIMITS", "on,decide=600/min:4")
    db = str(tmp_path / "burst.db")
    client = TestClient(create_app(db_path=db, agents_paths=served))
    key = service_key(db)
    over = client.post(ORDER_HOOK, json=order_sign(5), headers=key)
    assert over.status_code == 400 and "at most 4 in one request" in over.json()["detail"]
    assert decisions_in(db) == 0
    # The refused request was one decide request all the same: three of the four are left.
    assert client.post(ORDER_HOOK, json=order_sign(3), headers=key).status_code == 200


def test_each_refusal_says_when_to_retry_in_the_routes_own_shape(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sign_in_on(monkeypatch, "on,decide=1/min")
    db = str(tmp_path / "shapes.db")
    client = TestClient(create_app(db_path=db))
    key = service_key(db)
    # The limit counts before the body is looked at: an empty body uses the request too.
    assert client.post(DECIDE, json={}, headers=key).status_code == 200  # a recorded BLOCK
    api = client.post(DECIDE, json=message(ROUTINE), headers=key)
    assert 55 <= assert_retry_after(api) <= 60
    assert without_request_id(api.json(), api) == {
        "error": "RateLimited",
        "detail": f"too many requests (decide: 1/min); retry in {api.headers['retry-after']} s",
    }
    fhir = client.post("/fhir/$decide", json={"resourceType": "Parameters"}, headers=key)
    assert_retry_after(fhir)
    assert fhir.headers["content-type"].startswith("application/fhir+json")
    issue = fhir.json()["issue"][0]
    assert fhir.json()["resourceType"] == "OperationOutcome" and issue["code"] == "throttled"
    hooks = client.post(HOOK, json={}, headers=key)
    assert assert_retry_after(hooks) and hooks.json()["error"] == "RateLimited"


def test_a_daily_budget_or_quota_says_retry_after_midnight() -> None:
    for code in ("budget_exhausted", "quota_exhausted"):
        answer = error_response("/api/x", 429, ProviderError(code))
        seconds = int(answer.headers["retry-after"])
        assert abs(seconds - clock.seconds_until_tomorrow()) <= 1 and 1 <= seconds <= 25 * 3600
        assert answer.headers["cache-control"] == NO_STORE
    assert "retry-after" not in error_response("/api/x", 502, ProviderError("timeout")).headers


def test_log_mode_counts_and_never_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`log` is the shadow mode (CI's ZAP scan, a first week in production): the limiter runs,
    says once what it would refuse, and refuses nothing."""
    sign_in_on(monkeypatch, "log,decide=2/min")
    db = str(tmp_path / "log.db")
    client = TestClient(create_app(db_path=db))
    key = service_key(db)
    capsys.readouterr()
    answers = [client.post(DECIDE, json={}, headers=key).status_code for _ in range(5)]
    assert answers == [200] * 5
    reached = [e for e in security_lines(capsys.readouterr().out) if e["event"] == "ratelimit.hit"]
    assert len(reached) == 1 and reached[0]["reason"] == "decide:log_mode"
    assert reached[0]["outcome"] == "ok" and reached[0]["actor"].startswith("key:")
    assert [b.partition(":")[0] for b in buckets(db)] == ["decide|key"]  # counted all the same


def test_open_mode_has_no_limits_unless_turned_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("MENDARI_RATE_LIMITS")
    db = str(tmp_path / "open.db")
    client = TestClient(create_app(db_path=db))
    assert all(client.post(DECIDE, json={}).status_code == 200 for _ in range(3))
    assert buckets(db) == []


# -- keys and addresses ---------------------------------------------------------------------------


def signing_in(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    limits: str,
    *,
    address: str = "203.0.113.5",
    wrap: bool = False,
) -> tuple[TestClient, FakeIdp]:
    idp = FakeIdp()
    sign_in_on(monkeypatch, limits)
    transport = httpx.MockTransport(idp)
    monkeypatch.setattr(
        auth_module, "GuardedHttp", lambda **kw: GuardedHttp(transport=transport, **kw)
    )
    app: Any = create_app(db_path=tmp_path / "signin.db")
    if wrap:  # uvicorn's own proxy handling, as `mendari serve` runs it
        app = ProxyHeadersMiddleware(app, trusted_hosts="198.51.100.1")
    return TestClient(app, base_url=PUBLIC_URL, client=(address, 50000)), idp


def logins(client: TestClient, forwarded: list[str | None]) -> list[int]:
    return [
        client.get(
            "/auth/login",
            headers={"x-forwarded-for": f} if f else {},
            follow_redirects=False,
        ).status_code
        for f in forwarded
    ]


def test_sign_in_is_limited_per_address_with_a_page_that_says_when(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, idp = signing_in(tmp_path, monkeypatch, "on,signin=2/min")
    assert logins(client, [None, None]) == [302, 302]
    page = client.get("/auth/login", follow_redirects=False)
    assert_retry_after(page)
    assert page.headers["content-type"].startswith("text/html") and "Too many" in page.text
    assert idp.discovered == 1  # the refused sign-in fetched nothing
    other = TestClient(client.app, base_url=PUBLIC_URL, client=("203.0.113.6", 50000))
    assert logins(other, [None]) == [302]  # another address has its own bucket
    # A callback is not limited here (an unknown state costs one indexed delete); the edge
    # limits /auth/ per address.
    assert client.get("/auth/callback", params={"state": "x", "code": "y"}).status_code == 400


def test_a_forwarded_address_counts_only_where_it_is_trusted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Self-hosted without a trusted proxy: X-Forwarded-For is the caller's to write, so ignored.
    client, _ = signing_in(tmp_path / "a", monkeypatch, "on,signin=1/min")
    assert logins(client, ["192.0.2.1", "192.0.2.2"]) == [302, 429]
    # On Vercel, the platform sets it.
    hosted(monkeypatch)
    client, _ = signing_in(tmp_path / "b", monkeypatch, "on,signin=1/min")
    assert logins(client, ["192.0.2.1", "192.0.2.2", "192.0.2.1"]) == [302, 302, 429]
    assert logins(client, ["not an address"]) == [302]  # one shared bucket for junk
    assert logins(client, ["also junk"]) == [429]
    monkeypatch.delenv("VERCEL")
    monkeypatch.setenv("MENDARI_PHI_MODE", "off")  # off Vercel again: synthetic cases
    # Behind uvicorn's proxy handling: only from the proxy it trusts.
    proxied, _ = signing_in(
        tmp_path / "c", monkeypatch, "on,signin=1/min", address="198.51.100.1", wrap=True
    )
    assert logins(proxied, ["192.0.2.1", "192.0.2.2"]) == [302, 302]
    stranger, _ = signing_in(
        tmp_path / "d", monkeypatch, "on,signin=1/min", address="203.0.113.9", wrap=True
    )
    assert logins(stranger, ["192.0.2.1", "192.0.2.2"]) == [302, 429]


def test_bucket_keys_hold_no_secret(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An EHR launch's decisions count per principal (`ehr:<hash>`), like anyone's; a launch
    cookie that names no launch counts nowhere (the guard refuses it first)."""
    monkeypatch.setenv("MENDARI_SMART_CLIENT_ID", "mendari-app")
    monkeypatch.setenv("MENDARI_FHIR_ALLOWED_SERVERS", "https://ehr.example.org")
    monkeypatch.setenv("MENDARI_SMART_EHRS", "https://ehr.example.org/fhir=default:decide")
    client, _ = signing_in(tmp_path, monkeypatch, "on")
    db = str(tmp_path / "signin.db")
    key = service_key(db)
    session = person(db, "reviewer")
    launch = launched(AuditStore(db))
    junk = {"cookie": "__Host-mendari_smart=smart-session-cookie-value-0123456789"}
    client.get("/auth/login", follow_redirects=False)
    client.post(DECIDE, json={}, headers=key)
    client.post(DECIDE, json={}, headers=session)
    assert client.post("/api/smart/decide", json={}, headers=launch).status_code == 422
    assert client.post("/api/smart/decide", json={}, headers=junk).status_code == 401
    found = buckets(db)
    secrets = [
        key["authorization"].split()[1],
        session["cookie"].split("=", 1)[1],
        launch["cookie"].split("=", 1)[1],
        junk["cookie"].split("=", 1)[1],
    ]
    assert not [s for s in secrets if any(s in b or s[4:20] in b for b in found)]
    patterns = [
        r"signin\|ip:203\.0\.113\.5",
        r"decide\|key:[0-9a-f-]+",
        r"decide\|user:[0-9a-f]{16}",
        r"decide\|ehr:[0-9a-f]{16}",
    ]
    assert len(found) == len(patterns)
    for pattern in patterns:
        assert any(re.fullmatch(pattern, b) for b in found), (pattern, found)


# -- the token endpoint ---------------------------------------------------------------------------


@pytest.fixture
def limited_server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Server]:
    backend_on(monkeypatch)
    monkeypatch.setenv("MENDARI_RATE_LIMITS", "on,token_failures=2/10min,token=6/min")
    db = str(tmp_path / "token.db")
    with TestClient(create_app(db_path=db), base_url=PUBLIC_URL) as http:
        yield Server(http, db)


def test_failed_assertions_are_limited_per_address_and_client(limited_server: Server) -> None:
    server = limited_server
    client_id, other = server.register(), server.register()
    for _ in range(2):  # signed by a key the client did not register
        assert ask(server.http, assertion(STRANGER, client_id)).status_code == 401
    refused = ask(server.http, assertion(RSA_KEY, client_id))  # valid, but too many failures
    assert assert_retry_after(refused) > 60
    assert refused.json() == {
        "error": "temporarily_unavailable",
        "error_description": "too many token requests: retry later",
    }
    assert refused.headers["pragma"] == "no-cache"
    # Never the client alone: from here, another client is not affected.
    assert ask(server.http, assertion(RSA_KEY, other)).status_code == 200
    assert server.rows("oauth_tokens") == 1


def test_the_token_endpoint_is_limited_per_address_before_its_body(
    limited_server: Server,
) -> None:
    server = limited_server
    answers = [server.http.post("/auth/token").status_code for _ in range(6)]
    assert answers == [400] * 6
    refused = server.http.post("/auth/token", data={"grant_type": "client_credentials"})
    assert assert_retry_after(refused) and refused.json()["error"] == "temporarily_unavailable"


# -- every route ----------------------------------------------------------------------------------


EXPECTED_CLASSES = {
    ("GET", "/auth/login"): "signin",
    ("GET", "/smart/launch"): "signin",
    ("POST", "/auth/token"): "token",
    ("POST", "/api/smart/decide"): "decide",
    ("POST", "/api/notice/acknowledge"): "decide",  # what deciding asks first; chained once
    ("POST", "/api/agents/{namespace}/{name}/decide"): "decide",
    ("POST", "/api/agents/{namespace}/{name}/fhir/decide"): "decide",
    ("POST", "/api/agents/{namespace}/{name}/actions"): "decide",  # authorizing an action
    # An online action's start and its receipt (ADR-0037, section 5): its runner's, at the pace
    # of what it decides.
    ("POST", "/api/actions/{action_id}/start"): "decide",
    ("POST", "/api/actions/{action_id}/receipt"): "decide",
    ("POST", "/cds-services/{service_id}"): "decide",
    ("POST", "/cds-services/{service_id}/feedback"): "decide",  # a card's feedback (LP-23f)
    ("POST", "/fhir/$decide"): "decide",
    ("POST", "/api/agents/{namespace}/{name}/evals"): "evaluate",
    ("GET", "/api/audit/export/fhir"): "export",
    ("GET", "/api/audit/administrative/export/fhir"): "export",
    ("GET", "/api/agents/{namespace}/{name}/feedback/export"): "export",
    # The committee packet: every aggregate read about an agent in one document, made to keep.
    ("GET", "/api/agents/{namespace}/{name}/committee-packet"): "export",
    # A check of an agent's connection sends one request to its service (ADR-0021): counted per
    # person at a person's pace, as the console's reads of the deployment's registry are.
    ("POST", "/api/connections/{namespace}/{name}/check"): "label",
    # Setting an address looks its name up: a person's pace, as its check (re-check 4, R4-4).
    ("PUT", "/api/connections/{namespace}/{name}"): "label",
    # An operator's actions (the System view): each reads the whole chain or calls out, so they
    # are counted per person at a person's pace, as a labeller's are. Reading the checks is not.
    ("POST", "/api/system/audit/verify"): "label",
    ("POST", "/api/system/alerts/test"): "label",
    ("POST", "/api/system/ehr-check"): "label",
}
# What memberships mode adds (ADR-0008): a person's own three routes, counted per address as
# signing in is.
MEMBERSHIPS_CLASSES = {
    ("POST", "/api/auth/organization"): "signin",
    ("POST", "/api/auth/access-requests"): "signin",
    ("POST", "/api/auth/invitations/accept"): "signin",
    # A grader's routes over written output (ADR-0025), per person, as a labeller's.
    ("GET", "/api/written/labelling"): "label",
    ("GET", "/api/written/labelling/next"): "label",
    ("POST", "/api/written/labelling/{assignment_id}"): "label",
}


@pytest.mark.parametrize("accounts", ["claims", "memberships"])
def test_costly_routes_have_their_class_reads_none_and_one_call_of_each_passes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, accounts: str
) -> None:
    """Every route the app serves (Backend Services on), in each account mode: the class it
    counts against, from its permission and path, and with the default limits on, one call of
    each as an admin (the route matrix's other half: limits never change who may call what) is
    never a 429."""
    backend_on(monkeypatch)
    monkeypatch.setenv("MENDARI_ACCOUNTS", accounts)
    client, _ = signing_in(tmp_path, monkeypatch, "on")
    limiter = Limiter(AuditStore(tmp_path / "classes.db"), limit_settings(sign_in=True))
    routes = sorted(
        (method, route.path)
        for route in client.app.routes  # type: ignore[attr-defined]
        if isinstance(route, Route)
        for method in route.methods or ()
        if method != "HEAD"
    )
    classes = {r: limiter.classify(*r, permission_for(*r)) for r in routes}
    added = MEMBERSHIPS_CLASSES if accounts == "memberships" else {}
    limited = {r: c for r, c in classes.items() if c is not None}
    assert limited == EXPECTED_CLASSES | added
    if accounts == "memberships":
        with AuditStore(tmp_path / "signin.db") as store:
            admin = member(store, org="default", roles=["admin"], sub="lead")
    else:
        admin = person(str(tmp_path / "signin.db"))
    for method, path in routes:
        url = re.sub(r"\{[^}]+\}", "x", path)
        answer = client.request(method, url, headers=admin, follow_redirects=False)
        assert answer.status_code != 429, (method, path)


# -- organization quotas --------------------------------------------------------------------------


def test_each_organization_has_its_own_quota_and_evaluations_spend_their_own(
    store: AuditStore,
) -> None:
    reached: list[tuple[str, str, int]] = []
    budget = CallBudget(
        store,
        {"llm": None},
        org_limits={"decisions": 2, "llm": 1, "eval_llm": 1},
        on_quota_reached=lambda *args: reached.append(args),
    )
    with tenancy.acting_for("north"):
        budget.admit_decision()
        budget.admit_decision()
        with pytest.raises(ProviderError, match="quota_exhausted"):
            budget.admit_decision()
        budget.acquire("llm")
        with pytest.raises(ProviderError, match="quota_exhausted"):
            budget.acquire("llm")
        evaluation = budget.for_evaluation()
        evaluation.admit_decision()  # an evaluation's case is not one of its decisions
        evaluation.acquire("llm")  # its own quota, with the deployment's budget
        with pytest.raises(ProviderError, match="quota_exhausted"):
            evaluation.acquire("llm")
        evaluation.acquire("agent")  # no `eval_agent` quota: no limit
    with tenancy.acting_for("south"):
        budget.admit_decision()
        budget.for_evaluation().acquire("llm")  # its own evaluations, its own quota
    assert store.org_usage("north") == {"decisions": 2, "llm": 1, "eval_llm": 1}
    assert store.org_usage("south") == {"decisions": 1, "eval_llm": 1}
    assert store.usage("llm") == 3
    assert reached == [
        ("north", "decisions", 2),
        ("north", "llm", 1),
        ("north", "eval_llm", 1),
        ("south", "eval_llm", 1),
    ]  # once each, when reached


def test_a_count_given_back_is_taken_off_the_quota_and_the_budget_together(
    store: AuditStore,
) -> None:
    """The budget's count says what it counted (`Counted`): the day, the deployment's budget
    and the organization's quota. A call counted, as every call is before it is sent, and then
    given up at the deployment's own model account's rate limit by work that makes it again (an
    evaluation job's slice) gives that count back, from both in one transaction, so the call
    is counted once when it is made (re-check 5, R5-4)."""
    reached: list[tuple[str, str, int]] = []
    budget = CallBudget(
        store,
        {"llm": 10},
        org_limits={"eval_llm": 3},
        on_quota_reached=lambda *args: reached.append(args),
    ).for_evaluation()
    day = clock.today().isoformat()
    with tenancy.acting_for("north"):
        mine = Counted(day, "llm", ("north", "eval_llm"))
        assert [budget.acquire("llm") for _ in range(3)] == [mine] * 3
        with pytest.raises(ProviderError, match="quota_exhausted"):
            budget.acquire("llm")
        store.give_back_call(mine)
        assert store.org_usage("north") == {"eval_llm": 2} and store.usage("llm") == 2
        assert budget.acquire("llm") == mine  # the call, made: counted once
        assert store.org_usage("north") == {"eval_llm": 3} and store.usage("llm") == 3
        assert budget.acquire("agent") is None  # no budget and no quota count it: nothing to
    # The quota's hook hears each time the count reaches it: again once a count was given back.
    assert reached == [("north", "eval_llm", 3)] * 2
    # Another organization's count, and another day's, are not this one's to give back.
    store.give_back_call(Counted(day, None, ("south", "eval_llm")))
    store.give_back_call(Counted("2026-01-01", "llm", ("north", "eval_llm")))
    assert store.org_usage("north") == {"eval_llm": 3} and store.usage("llm") == 3
    assert store.org_usage("south") == {}
    # Nor below nothing: a count is given back once, by whoever holds it.
    for _ in range(5):
        store.give_back_call(mine)
    assert store.org_usage("north") == {"eval_llm": 0} and store.usage("llm") == 0


def test_a_count_made_just_before_midnight_is_given_back_on_its_own_day(
    store: AuditStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The count is made on one local day and given back on the next: it is taken off the day
    it was counted on, and the new day's counts stand."""
    from datetime import date

    budget = CallBudget(store, {"llm": 10}, org_limits={"llm": 5})
    with tenancy.acting_for("north"):
        monkeypatch.setattr(clock, "today", lambda: date(2026, 12, 3))
        late = budget.acquire("llm")
        monkeypatch.setattr(clock, "today", lambda: date(2026, 12, 4))
        budget.acquire("llm")
        assert late is not None and late.day == "2026-12-03"
        store.give_back_call(late)
        assert store.org_usage("north") == {"llm": 1} and store.usage("llm") == 1
        monkeypatch.setattr(clock, "today", lambda: date(2026, 12, 3))
        assert store.org_usage("north") == {"llm": 0} and store.usage("llm") == 0


def test_a_count_is_made_on_the_day_its_budget_read_whatever_day_it_is_a_moment_later(
    store: AuditStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Midnight falls between the budget's read of the day and the store's count. The count is
    made on the day the budget read, the one it names in what it counted (`Counted.day`), never
    on a day the store reads for itself a moment later: what is given back is then taken off
    the row the count is on."""
    from datetime import date

    days = iter([date(2026, 12, 3)])  # the budget's one read; midnight has passed at any later
    monkeypatch.setattr(clock, "today", lambda: next(days, date(2026, 12, 4)))
    budget = CallBudget(store, {"llm": 10}, org_limits={"llm": 5})
    with tenancy.acting_for("north"):
        counted = budget.acquire("llm")
    assert counted is not None and counted.day == "2026-12-03"
    assert store.org_usage("north") == {} and store.usage("llm") == 0  # nothing on the 4th
    store.give_back_call(counted)
    monkeypatch.setattr(clock, "today", lambda: date(2026, 12, 3))
    assert store.org_usage("north") == {"llm": 0} and store.usage("llm") == 0


def test_a_call_the_budget_refuses_spends_no_quota(store: AuditStore) -> None:
    """A remote call is counted against its organization's quota and the deployment's daily
    budget together, before it is made: refused by either, it is counted by neither. Before,
    the organization's count was committed first, so a call the budget then refused was never
    made and still spent the organization's quota."""
    budget = CallBudget(store, {"llm": 1}, org_limits={"llm": 5, "eval_llm": 5})
    with tenancy.acting_for("north"):
        budget.acquire("llm")  # counted by both
        for spending in (budget, budget.for_evaluation()):
            with pytest.raises(ProviderError, match="budget_exhausted"):
                spending.acquire("llm")
    assert store.org_usage("north") == {"llm": 1}
    assert store.usage("llm") == 1


def test_a_call_a_busy_store_refuses_spends_no_quota(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another writer holds today's row of the deployment's budget, stalled: the call is not
    made (`unavailable`), and its organization's quota is not spent either (Postgres: on
    SQLite the writer holds the whole database, which the quota's count waits for too)."""
    from tests.test_bounds import budget_row_held

    monkeypatch.setenv("MENDARI_DB_LOCK_WAIT_S", "0.3")
    with AuditStore(db_target) as store:
        budget = CallBudget(store, {"llm": 100}, org_limits={"llm": 5})
        with tenancy.acting_for("north"):
            budget.acquire("llm")
            with budget_row_held(store, db_target), pytest.raises(ProviderError) as refused:
                budget.acquire("llm")
        assert refused.value.code == "unavailable"
        assert store.org_usage("north") == {"llm": 1}


def test_every_quota_is_read_and_an_evaluation_s_large_quota_is_warned_about(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("MENDARI_ORG_DAILY_LIMITS", "decisions=5,llm=3,eval_llm=1,store_uploads=2")
    assert settings.org_daily_limits() == {
        "decisions": 5, "llm": 3, "eval_llm": 1, "store_uploads": 2,
    }  # fmt: skip
    monkeypatch.setenv("MENDARI_ORG_DAILY_LIMITS", "eval_llm=10")
    with caplog.at_level(logging.WARNING, logger="mendari.limits"):
        create_app(db_path=tmp_path / "a.db", budget_limits={"llm": 200})
    assert "eval_llm" not in caplog.text  # 10 of 200: fine
    monkeypatch.setenv("MENDARI_ORG_DAILY_LIMITS", "eval_llm=200")
    with caplog.at_level(logging.WARNING, logger="mendari.limits"):
        create_app(db_path=tmp_path / "b.db", budget_limits={"llm": 200})
    assert "eval_llm=200 in MENDARI_ORG_DAILY_LIMITS is not below" in caplog.text


def test_the_quota_alert_says_what_an_evaluation_quota_stops(
    store: AuditStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    posted: list[dict[str, Any]] = []

    def post(url: str, **kwargs: Any) -> httpx.Response:
        posted.append(json.loads(kwargs["content"]))
        return httpx.Response(204, request=httpx.Request("POST", url))

    monkeypatch.setattr(alerts_module, "post_within", post)
    alert = quota_alert(AlertSettings("https://alerts.example.org/hook"), store)
    alert("north", "eval_llm", 3)
    alert("north", "decisions", 5)
    evaluation, decisions = (sent["alerts"][0]["message"] for sent in posted)
    assert "evaluations make no more of these calls" in evaluation
    assert "human review" not in evaluation
    assert "decisions fall back to human review" in decisions


def test_an_evaluation_over_its_quota_never_lowers_a_live_decision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The organization's evaluations use up their LLM quota (3 calls, of the 5 the run needs):
    the calls left are not made, so the run is not kept (ADR-0029, point 4: its report would
    count them as answers that failed, re-check 2; it was kept, `200`), and its live decisions
    are automated as before."""
    llm_answers(monkeypatch)
    monkeypatch.setenv("MENDARI_ORG_DAILY_LIMITS", "decisions=10,llm=10,eval_llm=3")
    db = str(tmp_path / "quota.db")
    client = TestClient(create_app(db_path=db, providers=AUTOMATING))
    run = client.post(f"/api/agents/{INBOX}/evals", json={"dataset": "test", "limit": 5})
    assert run.status_code == 429, run.text
    assert run.json()["error"] == "EvaluationCut" and "retry-after" in run.headers
    assert "eval_llm in MENDARI_ORG_DAILY_LIMITS" in run.json()["detail"]  # what to raise
    assert client.get("/api/evals").json() == []  # nothing saved
    with AuditStore(db) as store:
        assert store.org_usage("default") == {"eval_llm": 3}
    outcomes = [client.post(DECIDE, json=message(ROUTINE)).json() for _ in range(2)]
    assert [o["outcome"] for o in outcomes] == ["AUTO", "AUTO"]
    assert all(not o["errors"] for o in outcomes)
    used = client.get("/api/health").json()["org_quotas"]["used_today"]
    assert used == {"decisions": 2, "llm": 2, "eval_llm": 3}


def test_over_its_quota_a_decision_falls_back_to_human_review_with_one_alert(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calm_agent(monkeypatch)  # the screen's agent, a live service: a remote call
    monkeypatch.setenv("MENDARI_ORG_DAILY_LIMITS", "decisions=2")
    monkeypatch.setenv("MENDARI_ALERT_WEBHOOK", "https://alerts.example.org/hook")
    posted: list[dict[str, Any]] = []

    def post(url: str, **kwargs: Any) -> httpx.Response:
        posted.append({"url": url, **kwargs, "json": json.loads(kwargs["content"])})
        return httpx.Response(204, request=httpx.Request("POST", url))

    monkeypatch.setattr(alerts_module, "post_within", post)
    db = str(tmp_path / "quota.db")
    client = TestClient(create_app(db_path=db, providers=CHECKED))
    # Evaluations never spend the decisions quota (only `eval_*`, unset here: no limit).
    run = client.post(f"/api/agents/{INBOX}/evals", json={"dataset": "test", "limit": 5})
    assert run.status_code == 200, run.text
    outcomes = [client.post(DECIDE, json=message(ROUTINE)).json() for _ in range(4)]
    assert [o["outcome"] for o in outcomes[:2]] == ["AUTO", "AUTO"]
    for over in outcomes[2:]:  # never automated: a person decides
        assert over["outcome"] in ("HUMAN_REVIEW", "ABSTAIN")
        # Its remote calls fail with the quota; its local providers still answer (the keyword
        # rules that check the screen's agent), and the policy holds it.
        assert set(over["errors"].values()) == {"quota_exhausted"}
        assert any("decisions quota is used up" in reason for reason in over["reasons"])
    assert [p["url"] for p in posted] == ["https://alerts.example.org/hook"]
    alert = posted[0]["json"]
    assert alert["organization"] == "default" and alert["alerts"][0]["kind"] == "quota_reached"
    assert ROUTINE not in str(alert)
    health = client.get("/api/health").json()
    assert health["org_quotas"] == {
        "daily_limits": {"decisions": 2},
        "used_today": {"decisions": 2},
    }
    with AuditStore(db) as store:
        assert {d["outcome"] for d in store.pending_reviews(None, limit=10)} <= {
            "HUMAN_REVIEW",
            "ABSTAIN",
        }
        assert len(store.pending_reviews(None, limit=10)) == 2


def test_a_quota_alert_that_fails_never_fails_the_decision(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv("MENDARI_ORG_DAILY_LIMITS", "decisions=1")
    monkeypatch.setenv("MENDARI_ALERT_WEBHOOK", "https://alerts.example.org/hook")

    def down(url: str, **_: Any) -> httpx.Response:
        raise httpx.ConnectError("down")

    monkeypatch.setattr(alerts_module, "post_within", down)
    client = TestClient(create_app(db_path=tmp_path / "down.db", providers=SCREENED))
    with caplog.at_level(logging.WARNING, logger="mendari.alerts"):
        assert client.post(DECIDE, json=message(ROUTINE)).json()["outcome"] == "AUTO"
    assert "an alert to the webhook failed (ConnectError)" in caplog.text
    with AuditStore(tmp_path / "down.db") as store:
        (sent,) = store.alert_deliveries()
    assert (sent["status"], sent["attempts"], sent["last_error"]) == ("pending", 1, "ConnectError")


# -- health and serving ---------------------------------------------------------------------------


def test_health_shows_the_limits_to_someone_signed_in_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sign_in_on(monkeypatch, "on,decide=1200/min:200")
    db = str(tmp_path / "health.db")
    client = TestClient(create_app(db_path=db))
    assert "rate_limits" not in client.get("/api/health").json()
    shown = client.get("/api/health", headers=person(db, "viewer", "testserver")).json()
    assert shown["rate_limits"]["mode"] == "on"
    assert shown["rate_limits"]["limits"]["decide"] == "1200/min:200"
    assert shown["rate_limits"]["client_ip_source"].startswith("the connection")
    assert shown["org_quotas"] == {"daily_limits": {}, "used_today": {}}


def test_health_shows_the_address_seen_and_whether_x_forwarded_for_gave_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The go-live check compares this with the browser's own address: behind a proxy that is
    not trusted (the compose network's gateway, say), everyone shows the proxy's address."""
    sign_in_on(monkeypatch, "on")
    db = str(tmp_path / "seen.db")
    app: Any = create_app(db_path=db)
    app = ProxyHeadersMiddleware(app, trusted_hosts="172.30.0.1")  # the compose gateway
    reader = person(db, "viewer", "testserver")

    def seen(peer: str, forwarded: str | None) -> tuple[str, bool]:
        headers = {**reader, **({"x-forwarded-for": forwarded} if forwarded else {})}
        health = TestClient(app, client=(peer, 40000)).get("/api/health", headers=headers)
        limits = health.json()["rate_limits"]
        return limits["client_ip"], limits["x_forwarded_for_used"]

    assert seen("172.30.0.1", "203.0.113.50") == ("203.0.113.50", True)
    assert seen("172.30.0.1", "198.51.100.9, 203.0.113.50") == ("203.0.113.50", True)
    assert seen("172.17.0.1", "203.0.113.50") == ("172.17.0.1", False)  # a proxy not trusted
    assert seen("203.0.113.7", None) == ("203.0.113.7", False)


def test_mendari_serve_trusts_forwarded_addresses_only_from_the_proxies_given(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ran: dict[str, Any] = {}
    monkeypatch.setenv("FORWARDED_ALLOW_IPS", "restored after the test")  # serve sets it
    monkeypatch.delenv("FORWARDED_ALLOW_IPS")

    def serves(server: Any, *_: Any, **__: Any) -> None:
        config = server.config  # what `mendari serve` gave uvicorn
        ran.update(
            proxy_headers=config.proxy_headers,
            forwarded_allow_ips=config.forwarded_allow_ips,
            access_log=config.access_log,
        )
        server.started = True

    monkeypatch.setattr("uvicorn.Server.run", serves)
    db = str(tmp_path / "serve.db")
    assert cli.main(["serve", "--db", db]) == 0
    assert ran["proxy_headers"] is True and ran["forwarded_allow_ips"] == "127.0.0.1"
    assert ran["access_log"] is False  # uvicorn's line has the query string; Mendari's has not
    assert client_ip_source() == "x-forwarded-for from 127.0.0.1, else the connection"
    cli.main(["serve", "--db", db, "--forwarded-allow-ips", "10.0.0.0/8"])
    assert ran["forwarded_allow_ips"] == "10.0.0.0/8"
    assert client_ip_source() == "x-forwarded-for from 10.0.0.0/8, else the connection"
    cli.main(["serve", "--db", db, "--no-proxy-headers"])
    assert ran["proxy_headers"] is False
    assert client_ip_source() == "the connection (x-forwarded-for not trusted)"
    monkeypatch.setenv("VERCEL", "1")
    assert client_ip_source() == "x-forwarded-for (set by Vercel)"


def test_the_api_reference_says_what_is_limited_only_when_limits_are_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sign_in_on(monkeypatch, "on")
    db = str(tmp_path / "docs.db")
    reader = person(db, host="testserver")
    schema = TestClient(create_app(db_path=db)).get("/openapi.json", headers=reader).json()
    paths = schema["paths"]
    assert (
        "Retry-After"
        in paths["/api/agents/{namespace}/{name}/decide"]["post"]["responses"]["429"]["headers"]
    )
    assert "429" in paths["/api/audit/export/fhir"]["get"]["responses"]
    assert "429" not in paths["/api/agents"]["get"]["responses"]  # reads are not limited here
    assert "**Rate limits.**" in schema["info"]["description"]
    assert "decisions 600/min:100" in schema["info"]["description"]
    monkeypatch.setenv("MENDARI_RATE_LIMITS", "log")
    db = str(tmp_path / "log.db")
    reader = person(db, host="testserver")
    schema = TestClient(create_app(db_path=db)).get("/openapi.json", headers=reader).json()
    assert "Rate limits" not in schema["info"]["description"]
    decide = schema["paths"]["/api/agents/{namespace}/{name}/decide"]["post"]
    assert "429" not in decide["responses"]


def in_words(rate: Rate) -> str:
    """A rate as the operator's guide words it: `300 a minute, 120 at once`, `10 in 10 minutes`."""
    windows = {60: "a minute", 3600: "an hour"}
    window = windows.get(rate.seconds, f"in {rate.seconds // 60} minutes")
    burst = f", {rate.burst} at once" if rate.burst != rate.count else ""
    return f"{rate.count} {window}{burst}"


def test_the_operator_guide_lists_every_default_limit() -> None:
    """The deploy guide's table of limits (§4) has a row for each default rate, as it words it:
    a class added to `DEFAULT_RATES` fails here until the guide lists it (a grader's, `label`).
    That class counts reads, so wherever the guide and SECURITY.md say reads are not limited,
    they name it."""
    guide = (ROOT / "docs" / "deploying-with-phi.md").read_text()
    part = guide[guide.index("## 4. Limits and quotas") :]
    part = part[: part.index("\n## ")]
    table = part[part.index("| What | Counted per | Default |") :].split("\n\n", 1)[0]
    defaults = [line.strip("| ").rsplit(" | ", 1)[-1] for line in table.splitlines()[2:]]
    assert sorted(defaults) == sorted(in_words(rate) for rate in DEFAULT_RATES.values())
    for text in (part, (ROOT / "SECURITY.md").read_text()):
        said = re.findall(r"Reads are not limited[^.]*\.", " ".join(text.split()))
        assert said and all("but for a labeller's" in sentence for sentence in said), said


def test_the_firewall_rule_starts_in_log_mode_on_signed_out_routes_only() -> None:
    """The edge layer (deploy/vercel/firewall-rules.json): per address, only where nobody has
    signed in yet, no persistent block, and in log mode until the owner enforces it."""
    rules = json.loads((ROOT / "deploy" / "vercel" / "firewall-rules.json").read_text())["rules"]
    assert len(rules) == 1  # Hobby allows one rate-limit rule
    mitigate = rules[0]["action"]["mitigate"]
    rate = mitigate["rateLimit"]
    assert mitigate["action"] == "rate_limit" and mitigate["actionDuration"] is None
    assert rate["action"] == "log" and rate["keys"] == ["ip"] and rate["window"] == 60
    paths = {
        (c["type"], c["op"], c["value"])
        for g in rules[0]["conditionGroup"]
        for c in g["conditions"]
    }
    assert paths == {("path", "pre", "/auth/"), ("path", "pre", "/smart/")}


def test_sign_in_allows_at_least_what_the_edge_does() -> None:
    """A hospital signs everyone in from one address: the app's own per-address sign-in limit
    is never the tighter layer, neither against the Vercel rule nor the nginx example."""
    rules = json.loads((ROOT / "deploy" / "vercel" / "firewall-rules.json").read_text())["rules"]
    vercel = rules[0]["action"]["mitigate"]["rateLimit"]
    nginx = (ROOT / "deploy" / "onprem" / "nginx-limits.conf").read_text()
    per_second = re.search(r"zone=mendari_signin:\S+ rate=(\d+)r/s", nginx)
    bursts = {int(b) for b in re.findall(r"limit_req zone=mendari_signin burst=(\d+)", nginx)}
    assert per_second is not None and bursts
    signin = DEFAULT_RATES["signin"]
    per_minute = signin.count * 60 // signin.seconds
    assert per_minute >= max(vercel["limit"], int(per_second.group(1)) * 60)
    assert signin.burst >= max(vercel["limit"], *bursts)


def test_over_its_quota_an_emergency_still_reaches_a_nurse_at_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Over quota, every provider used to fail, the emergency rule among them: the message went
    to a person at routine priority. Local providers now still answer."""
    llm_answers(monkeypatch)
    monkeypatch.setenv("MENDARI_ORG_DAILY_LIMITS", "decisions=1")
    client = TestClient(create_app(db_path=tmp_path / "q.db", providers=AUTOMATING))
    client.post(DECIDE, json=message(ROUTINE))
    chest = "Crushing chest pain for 30 minutes, going down my left arm."
    over = client.post(DECIDE, json=message(chest)).json()
    assert over["outcome"] == "HUMAN_REVIEW" and over["priority"] == "stat"
    assert over["recommendation"] == "nurse" and over["rule"] == "possible-emergency"


# -- the daily cap per principal (MENDARI_PRINCIPAL_DAILY_LIMIT, ADR-0008) ------------------------


def capped(monkeypatch: pytest.MonkeyPatch, cap: int, limits: str = "off") -> None:
    sign_in_on(monkeypatch, limits)
    monkeypatch.setenv("MENDARI_PRINCIPAL_DAILY_LIMIT", str(cap))


def key_id(headers: dict[str, str], db: str) -> str:
    with AuditStore(db) as store:
        [key] = [k for k in store.api_keys(None) if not k.get("revoked_at")]
    return f"key:{key['id']}"


def test_the_principal_cap_is_off_unless_set(monkeypatch: pytest.MonkeyPatch) -> None:
    from mendari import settings

    monkeypatch.delenv("MENDARI_PRINCIPAL_DAILY_LIMIT", raising=False)
    assert settings.principal_daily_limit() is None
    monkeypatch.setenv("MENDARI_PRINCIPAL_DAILY_LIMIT", " 0 ")
    assert settings.principal_daily_limit() == 0  # a cap of 0 admits nothing


def test_each_principal_has_its_own_daily_cap_shared_by_every_instance(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Counted in the database, per principal and local day; reads never count; once reached,
    `429` until midnight, whichever instance answers."""
    capped(monkeypatch, 2)
    first = TestClient(create_app(db_path=db_target))
    second = TestClient(create_app(db_path=db_target))
    key = service_key(db_target)
    assert [
        instance.post(DECIDE, json=message(ROUTINE), headers=key).status_code
        for instance in (first, second)
    ] == [200, 200]
    assert first.get("/api/audit", headers=key).status_code == 200  # a read: not counted
    refused = second.post(DECIDE, json=message(ROUTINE), headers=key)
    waited = assert_retry_after(refused)
    assert abs(waited - clock.seconds_until_tomorrow()) <= 5
    body = refused.json()
    assert body["error"] == "DailyCapReached" and "daily limit of 2" in body["detail"]
    other = person(db_target, "reviewer", host="testserver")
    assert first.post(DECIDE, json=message(ROUTINE), headers=other).status_code == 200
    with AuditStore(db_target) as store:
        assert store.principal_usage(key_id(key, db_target)) == 2


def test_a_capped_request_does_no_work_and_is_logged_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    capped(monkeypatch, 1)
    db = str(tmp_path / "capped.db")
    client = TestClient(create_app(db_path=db))
    key = service_key(db)
    decided: list[str] = []
    real = Decision.decide

    def counted(self: Decision, *args: Any, **kwargs: Any) -> Any:
        decided.append(self.agent.id)
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Decision, "decide", counted)
    assert client.post(DECIDE, json=message(ROUTINE), headers=key).status_code == 200
    with AuditStore(db) as store:
        before = (len(store.query(limit=500)), store.verify()["events"])
    capsys.readouterr()
    for route in (DECIDE, f"/api/agents/{INBOX}/fhir/decide", "/fhir/$decide", DECIDE):
        assert_retry_after(client.post(route, json=message(ROUTINE), headers=key))
    assert decided == [INBOX]  # the agent ran once, for the request admitted
    with AuditStore(db) as store:
        assert (len(store.query(limit=500)), store.verify()["events"]) == before
    reached = [
        line for line in security_lines(capsys.readouterr().out) if line["event"] == "quota.reached"
    ]
    assert [(line["reason"], line["actor"], line["count"]) for line in reached] == [
        ("principal_decisions", key_id(key, db), 1)
    ]  # once a day per principal, not once per refusal


def test_the_cap_answers_in_each_routes_own_shape(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    capped(monkeypatch, 0)
    db = str(tmp_path / "shape.db")
    client = TestClient(create_app(db_path=db, agents_paths=with_orders(tmp_path)))
    key = service_key(db)
    fhir = client.post("/fhir/$decide", json=message(ROUTINE), headers=key)
    assert_retry_after(fhir)
    assert fhir.json()["resourceType"] == "OperationOutcome"
    hook = client.post(ORDER_HOOK, json=order_sign(3), headers=key)
    assert_retry_after(hook)
    with AuditStore(db) as store:
        assert store.principal_usage(key_id(key, db)) == 0  # a cap of 0 writes nothing


def test_a_request_the_rate_limit_refuses_never_uses_the_day(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    capped(monkeypatch, 5, limits="on,decide=1/min")
    db = str(tmp_path / "order.db")
    client = TestClient(create_app(db_path=db))
    key = service_key(db)
    assert client.post(DECIDE, json=message(ROUTINE), headers=key).status_code == 200
    refused = client.post(DECIDE, json=message(ROUTINE), headers=key)
    assert_retry_after(refused)
    assert refused.json()["error"] == "RateLimited"
    with AuditStore(db) as store:
        assert store.principal_usage(key_id(key, db)) == 1
    # An order hook whose other draft orders the rate limit refuses in its route: none either.
    hooked = str(tmp_path / "order-hook.db")
    capped(monkeypatch, 5, limits="on,decide=5/h")
    client = TestClient(create_app(db_path=hooked, agents_paths=with_orders(tmp_path)))
    key = service_key(hooked)
    assert client.post(ORDER_HOOK, json=order_sign(3), headers=key).status_code == 200
    assert_retry_after(client.post(ORDER_HOOK, json=order_sign(3), headers=key))
    with AuditStore(hooked) as store:
        assert store.principal_usage(key_id(key, hooked)) == 3


def test_each_draft_order_counts_against_the_cap_all_or_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As against the organization's quota and the rate limit: one leaked key cannot spend the
    organization's day through order hooks either."""
    capped(monkeypatch, 5)
    db = str(tmp_path / "hook.db")
    client = TestClient(create_app(db_path=db, agents_paths=with_orders(tmp_path)))
    key = service_key(db)
    assert client.post(ORDER_HOOK, json=order_sign(3), headers=key).status_code == 200
    before = decisions_in(db)
    assert_retry_after(client.post(ORDER_HOOK, json=order_sign(3), headers=key))
    assert decisions_in(db) == before  # refused before any draft order was decided
    with AuditStore(db) as store:
        assert store.principal_usage(key_id(key, db)) == 3
    assert client.post(ORDER_HOOK, json=order_sign(2), headers=key).status_code == 200
    with AuditStore(db) as store:
        assert store.principal_usage(key_id(key, db)) == 5


def test_every_principal_kind_is_capped_on_the_routes_it_decides_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A person, an API key (on FHIR input), a Backend Services client (on FHIR), an EHR
    launch and a CDS client's own token (on CDS Hooks, LP-23b) each have their own cap; a
    request counts whatever it answers (a launch's empty body is a 422, a bare record on
    /fhir/$decide a 400: both count)."""
    from tests.test_cds_clients import entry, register
    from tests.test_cds_clients import token as cds_token

    capped(monkeypatch, 1)
    backend_on(monkeypatch)
    monkeypatch.setenv("MENDARI_SMART_CLIENT_ID", "mendari-app")
    register(monkeypatch, entry())  # the EHR's own tokens, its base the launch's
    monkeypatch.setenv("MENDARI_SMART_EHRS", "https://ehr.example.org/fhir=default:decide")
    db = str(tmp_path / "kinds.db")
    client = TestClient(create_app(db_path=db), base_url=PUBLIC_URL)
    with AuditStore(db) as store:
        made = store.register_client(
            name="ehr", role="service", org="default", created_by="t",
            scopes="https://mendari.co/fhir/scope/decide", jwks=[RSA_KEY.jwk],
        )  # fmt: skip
        token, _ = store.issue_token(made["client_id"], "https://mendari.co/fhir/scope/decide", 300)
        launch = launched(store, host="mendari.test")
    calls = [
        ("person", DECIDE, message(ROUTINE), person(db, "reviewer")),
        ("key", f"/api/agents/{INBOX}/fhir/decide", BUNDLE, service_key(db)),
        ("client", "/fhir/$decide", message(ROUTINE), {"authorization": f"Bearer {token}"}),
        ("launch", "/api/smart/decide", {}, launch),
    ]
    for who, path, body, headers in calls:
        first = client.post(path, json=body, headers=headers)
        assert first.status_code != 429, (who, first.text)  # counted, whatever it answers
        assert_retry_after(client.post(path, json=body, headers=headers))
    # A CDS client's token is good for one request (its jti): a fresh one each time.
    assert client.get("/api/health", headers=person(db, "admin")).json()["cds_clients"] == ["epic"]
    for answered in (200, 429):
        signed = cds(cds_token(path=HOOK))
        body = {**HOOK_REQUEST, "hookInstance": str(uuid.uuid4())}
        hooked = client.post(HOOK, json=body, headers=signed)
        assert hooked.status_code == answered, hooked.text
    assert_retry_after(hooked)
    with AuditStore(db) as store:
        assert store.principal_usage("cds:epic") == 1


def cds(sent: str) -> dict[str, str]:
    return {"authorization": f"Bearer {sent}"}


def test_only_what_decides_counts_against_the_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every route that needs a permission to decide is counted by the guard, counted by its
    route (CDS Hooks, per draft order), or does not decide: the notice's acknowledgement (which
    must stay possible at the cap, or a person could neither review nor give feedback), an
    action authorized for a decision made, and a CDS Hooks card's feedback (LP-23f), about one
    made."""
    from mendari.server.limits import DailyCap

    capped(monkeypatch, 0)
    backend_on(monkeypatch)
    monkeypatch.setenv("MENDARI_SMART_CLIENT_ID", "mendari-app")
    monkeypatch.setenv("MENDARI_FHIR_ALLOWED_SERVERS", "https://ehr.example.org")
    monkeypatch.setenv("MENDARI_SMART_EHRS", "https://ehr.example.org/fhir=default:decide")
    app = create_app(db_path=tmp_path / "routes.db")
    deciding = {
        (method, route.path)
        for route in app.routes
        if isinstance(route, Route)
        for method in route.methods or ()
        if permission_for(method, route.path) in ("decide", "launch_decide")
    }
    in_route = {("POST", "/cds-services/{service_id}")}
    not_decisions = {
        ("POST", "/api/notice/acknowledge"),
        # Authorizing an action for a decision already made and counted: no new decision.
        ("POST", "/api/agents/{namespace}/{name}/actions"),
        # Starting an action released for it, and reporting what it did (ADR-0037): likewise.
        ("POST", "/api/actions/{action_id}/start"),
        ("POST", "/api/actions/{action_id}/receipt"),
        ("POST", "/cds-services/{service_id}/feedback"),
    }
    counted = {r for r in deciding if DailyCap.counts(r[0], re.sub(r"\{[^}]+\}", "x", r[1]))}
    assert counted | in_route | not_decisions == deciding
    assert not counted & (in_route | not_decisions)
    monkeypatch.setenv("MENDARI_NOTICE_ACKNOWLEDGEMENT", "required")
    db = str(tmp_path / "notice.db")
    client = TestClient(create_app(db_path=db))
    reviewer = person(db, "reviewer", "testserver")
    assert client.post("/api/notice/acknowledge", json={}, headers=reviewer).status_code == 200
    assert client.get("/api/health", headers=reviewer).json()["principal_quota"]["used_today"] == 0


def test_a_clients_daily_cap_survives_a_key_set_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Replacing a client's keys (LP-12h) keeps its id, so its day's count carries across: a new
    key set is no way around the cap (a rotated API key, a new key, starts its own)."""
    from tests.test_backend_services import EC_KEY

    capped(monkeypatch, 1)
    backend_on(monkeypatch)
    db = str(tmp_path / "replaced.db")
    client = TestClient(create_app(db_path=db), base_url=PUBLIC_URL)
    decide_scope = "https://mendari.co/fhir/scope/decide"
    with AuditStore(db) as store:
        made = store.register_client(
            name="ehr", role="service", org="default", created_by="t", scopes=decide_scope,
            jwks=[RSA_KEY.jwk],
        )  # fmt: skip
    client_id = made["client_id"]

    def deciding(signer: Any) -> dict[str, str]:
        answer = ask(client, assertion(signer, client_id), decide_scope)
        assert answer.status_code == 200, answer.text
        return {"authorization": f"Bearer {answer.json()['access_token']}"}

    first = client.post("/fhir/$decide", json=message(ROUTINE), headers=deciding(RSA_KEY))
    assert first.status_code != 429
    body = {"jwks": {"keys": [EC_KEY.jwk]}}
    replaced = client.post(
        f"/api/auth/clients/{client_id}/keys", json=body, headers=person(db, host="mendari.test")
    )
    assert replaced.status_code == 200, replaced.text
    assert_retry_after(
        client.post("/fhir/$decide", json=message(ROUTINE), headers=deciding(EC_KEY))
    )
    with AuditStore(db) as store:
        assert store.principal_usage(f"client:{client_id}") == 1


def test_sixteen_threads_never_count_past_the_cap(db_target: str) -> None:
    store = AuditStore(db_target)
    admitted: list[int | None] = []

    def take() -> None:
        with AuditStore(db_target) as mine:
            for _ in range(5):
                admitted.append(mine.consume_principal("key:k1", daily_limit=30, cost=2))

    threads = [threading.Thread(target=take) for _ in range(16)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len([a for a in admitted if a is not None]) == 15  # 30 / 2, never one more
    assert store.principal_usage("key:k1") == 30


def test_health_shows_the_callers_own_cap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    capped(monkeypatch, 3)
    db = str(tmp_path / "health-cap.db")
    client = TestClient(create_app(db_path=db))
    key = service_key(db)
    client.post(DECIDE, json=message(ROUTINE), headers=key)
    assert client.get("/api/health", headers=key).json()["principal_quota"] == {
        "daily_limit": 3,
        "used_today": 1,
    }
    viewer = person(db, "viewer", "testserver")
    assert client.get("/api/health", headers=viewer).json()["principal_quota"] == {
        "daily_limit": 3,
        "used_today": 0,
    }
    monkeypatch.delenv("MENDARI_PRINCIPAL_DAILY_LIMIT")
    unset = TestClient(create_app(db_path=db))
    assert "principal_quota" not in unset.get("/api/health", headers=viewer).json()


def test_open_mode_has_no_principal_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("MENDARI_PRINCIPAL_DAILY_LIMIT", "0")
    with caplog.at_level(logging.WARNING, logger="mendari.limits"):
        client = TestClient(create_app(db_path=tmp_path / "open.db"))
    assert "ignored in open mode" in caplog.text
    assert client.post(DECIDE, json=message(ROUTINE)).status_code == 200
