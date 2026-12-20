# SPDX-License-Identifier: Apache-2.0
"""What a soak's service keeps of its callers, without a server: the witness it is compared with,
and which unanswered decisions it asks for again."""

from __future__ import annotations

import http.client
import json
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.responses import PlainTextResponse

from mendari.server.sessions import Lifetime
from tests.support import bench_data as bench
from tests.support import bench_data_http as http_bench
from tests.support import bench_scale_service
from tests.support.bench_data_fixture import Scenario
from tests.support.bench_scale_service import SIGN_IN_S, Ledger, Service, agreed
from tests.support.bench_scale_soak import Unfit, preflight
from tests.support.e7_soak_plan import Offer, Plan


@pytest.fixture
def ledger(tmp_path: Path) -> Iterator[Ledger]:
    made = Ledger(tmp_path / "witness.db")
    yield made
    made.close()


def test_the_witness_finds_what_is_lost_twice_or_unexplained(ledger: Ledger) -> None:
    for n in range(3):
        ledger.decided(f"k{n}", 0, 0, None)
        ledger.decided(f"k{n}", 0, 0, f"d{n}")
    ledger.store([("decision.created", f"d{n}") for n in range(3)])
    ledger.act("feedback.recorded", "d0")
    assert not agreed(ledger.compare())  # the store lacks that act
    ledger.store([("feedback.recorded", "d0")])
    found = ledger.compare()
    assert agreed(found) and found["decisions"] == 3
    ledger.store([("decision.created", "d2")])
    found = ledger.compare()
    assert found["duplicates"] == 1 and not agreed(found)


@pytest.mark.parametrize(
    ("answered", "stored", "wrong"),
    [("d1", [], "lost"), (None, [], "unanswered"), ("d1", ["d1", "d2"], "unexplained")],
)
def test_each_difference_is_named(
    ledger: Ledger, answered: str | None, stored: list[str], wrong: str
) -> None:
    ledger.decided("k", 0, 0, answered)
    ledger.store([("decision.created", name) for name in stored])
    found = ledger.compare()
    assert found[wrong] == 1 and not agreed(found)
    assert [k for k in ("lost", "unanswered", "unexplained", "duplicates") if found[k]] == [wrong]


@pytest.fixture
def service(tmp_path: Path) -> Iterator[Service]:
    engine, registry = (Scenario(bench.Recipe(profile, 200, 41)) for profile in bench.PROFILES)
    made = Service(
        str(tmp_path / "unused.db"),
        "unused",
        engine,
        registry,
        tmp_path,
        processes=1,
        jobs=False,
        reserve_bytes=0,
    )
    made.people[0, "reviewer"] = {}
    yield made
    made.ledger.close()


def decision(service: Service) -> Any:
    return service.dispatch(Offer(0, 0, 0, "decision", 0))


def test_a_decision_still_on_its_way_is_not_asked_for_again(
    service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Asked twice at once under one key, the engine refuses one of the two, and the sample
    would count a refusal the load never met."""
    sent: list[str] = []
    arrived, released = threading.Event(), threading.Event()

    def send(*args: Any, **_: Any) -> tuple[int, dict[str, str], bytes]:
        sent.append(args[5])
        arrived.set()
        assert released.wait(10)
        return 200, {}, json.dumps({"id": "d1", "outcome": "AUTO"}).encode()

    monkeypatch.setattr(service, "_send", send)
    replies: list[Any] = []
    caller = threading.Thread(target=lambda: replies.append(decision(service)))
    caller.start()
    assert arrived.wait(10)
    assert service.recover() == 0 and len(sent) == 1
    released.set()
    caller.join(10)
    assert replies[0].useful and service.recover() == 0 and len(sent) == 1
    assert service.ledger.unanswered() == []


def test_a_decision_whose_answer_never_came_is_asked_for_with_its_own_key(
    service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[str] = []

    def send(*args: Any, **_: Any) -> tuple[int, dict[str, str], bytes]:
        sent.append(args[5])
        if len(sent) <= 2:
            raise http.client.RemoteDisconnected("gone")
        return 200, {}, json.dumps({"id": "d1", "outcome": "AUTO"}).encode()

    monkeypatch.setattr(service, "_send", send)
    reply = decision(service)
    assert reply.status == 0 and not reply.useful
    assert service.recover() == 1  # still no answer
    assert service.recover() == 0 and len(set(sent)) == 1
    service.ledger.store([("decision.created", "d1")])
    assert agreed(service.ledger.compare())


def test_a_refused_decision_leaves_nothing_to_look_for(
    service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(service, "_send", lambda *_, **__: (503, {"Retry-After": "1"}, b"{}"))
    reply = decision(service)
    assert reply.status == 503 and reply.retry_after and not reply.useful
    assert service.recover() == 0 and service.ledger.compare()["decisions"] == 0


def test_people_sign_in_again_before_a_session_can_end(
    service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The holder's administrator asks only in the bursts, an hour apart: one session kept for
    the whole soak would be refused from the second burst on."""
    made: list[str] = []

    def person(_: Any, org: str, role: str) -> tuple[dict[str, str], str]:
        made.append(org)
        return {"cookie": f"c={len(made)}"}, role

    now = [1000.0]
    monkeypatch.setattr(http_bench, "_person", person)
    monkeypatch.setattr(
        bench_scale_service, "time", SimpleNamespace(monotonic=lambda: now[0], time=time.time)
    )
    monkeypatch.setattr(service, "store", None, raising=False)
    service.people = service._sign_in()
    before = dict(service.people)
    now[0] += SIGN_IN_S - 1
    service.keep_signed_in()
    assert service.people == before  # a session in use is kept, so its own writes are measured
    now[0] += 1
    service.keep_signed_in()
    assert service.people.keys() == before.keys()
    assert all(service.people[who] != before[who] for who in before)
    # The sample comes once a minute: never later than one more.
    assert Lifetime().idle > SIGN_IN_S + 2 * 60


def test_a_soak_that_would_not_fit_is_refused_before_its_hours() -> None:
    plan = Plan(100)  # 60 a second for six hours and a quarter, the bursts and their probes
    due = sum(plan.minute(i).count for i in range(plan.total_minutes))
    assert due > 60 * 3600 * 6
    needed = 2 * due * 5 // 4
    fits = preflight(plan, 1000, 2000, needed)
    assert fits == {
        "requests": due,
        "bytes_each": 2,
        "needed_bytes": needed,
        "room_bytes": needed,
    }
    with pytest.raises(Unfit) as refused:
        preflight(plan, 1000, 2000, needed - 1)
    assert refused.value.detail["needed_bytes"] == needed


def test_a_slow_page_is_timed_at_scale_and_given_up_on_in_development(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The first queue stage at a million events ended with no figure at all: its client gave up
    on a page after 30 seconds. At scale that page is a figure, held to its ceiling."""
    assert bench.Recipe.reply_seconds == 30
    for kind in (bench.ScaleRecipe, bench.QualifyingRecipe, bench.RehearsalRecipe):
        assert kind.reply_seconds == 600

    app = FastAPI()

    @app.get("/", response_class=PlainTextResponse)
    def slow() -> str:
        time.sleep(0.5)
        return "page"

    monkeypatch.setattr(bench.Recipe, "reply_seconds", 0.1)
    monkeypatch.setattr(bench.ScaleRecipe, "reply_seconds", 20)
    with (
        http_bench._serve(app) as url,
        http_bench._client(url, bench.Recipe("engine", 200, 41)) as brief,
        http_bench._client(url, bench.ScaleRecipe("engine", 100_000, 41)) as patient,
    ):
        with pytest.raises(httpx.ReadTimeout):
            brief.get("/")
        assert patient.get("/").text == "page"
