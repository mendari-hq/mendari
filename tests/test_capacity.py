# SPDX-License-Identifier: Apache-2.0
"""ADR-0029, points 6 and 7: slow model calls cannot starve the rest, and liveness has a route
of its own.

- The thread pool's size is set (`MENDARI_THREADS`, 40), and at most `MENDARI_MAX_DECISIONS`
  (32, never more than the threads less 8) pieces of work that call a model run at once, on
  every route that runs an agent or calls an agent's service. One more is refused at once with
  `503` and a `Retry-After`, before the rate limit and the daily cap, so it spends neither.
  Where there is more than one organization, each holds half the slots at most
  (`MENDARI_MAX_DECISIONS_PER_ORG`); CDS Hooks keep four slots of their own.
- `GET /api/health/live` is answered on the event loop, with no thread, no credential and no
  database.

The end-to-end tests run a real server (uvicorn, in a thread of this process) on the triage
fixture, its agent's service stalled: each decision waits in its model call, holding its thread,
until the test lets it go.
"""

from __future__ import annotations

import json
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from http.client import HTTPConnection
from pathlib import Path
from typing import Any

import anyio
import anyio.to_thread
import httpx
import pytest
import uvicorn
from fastapi import FastAPI
from fastapi.testclient import TestClient

from mendari import settings
from mendari.core.audit import AuditStore
from mendari.errors import MendariError
from mendari.providers.agent import AgentProvider
from mendari.server import guard
from mendari.server.app import create_app
from mendari.server.capacity import (
    CDS_SLOTS,
    ModelWork,
    Reserved,
    Seen,
    Slot,
    cds_slots,
    model_work,
)
from mendari.server.shared import mounted_routes
from tests.conftest import CALM_ANSWERS, CALM_URL, TRIAGE_DIR, message, security_lines
from tests.support.platform import COMMUNICATION, PATIENT
from tests.support.timing import time_bound

DECIDE = "/api/agents/mendari-test/triage/decide"
HOOK = "/cds-services/mendari-test.triage"
BOTH_ON_THE_SERVICE = {"screen": "agent", "router": "agent"}


# What "at once" is held to here: what is held (the slots, by work its stalled service keeps; the
# threads) is held until the test lets it go, so an answer that waited behind it would wait that
# long (30 s and more); a loaded machine takes a second or more for the round trip itself
# (re-check 3: 1.2 s at load 40), which half a second did not leave.
AT_ONCE_S = time_bound(10.0)


def hook_request() -> dict[str, Any]:
    refill = {**COMMUNICATION, "payload": [{"contentString": "a refill of my lisinopril"}]}
    return {
        "hook": "mendari-message-received",
        "hookInstance": str(uuid.uuid4()),  # independent work for each slot
        "context": {"communicationId": "msg-1", "patientId": "pat-1"},
        "prefetch": {"communication": refill, "patient": PATIENT},
    }


# -- the slots ---------------------------------------------------------------------------------


def test_cds_hooks_keep_four_slots_and_the_rest_share_the_others() -> None:
    work = ModelWork(32, per_org=None)
    shared = [work.take("default", kind="work") for _ in range(28)]
    assert all(isinstance(slot, Slot) and not slot.kept for slot in shared)
    assert work.take("default", kind="work") == "slots"  # the 29th: four are the hooks'
    hooks = [work.take("default", kind="cds") for _ in range(4)]
    assert all(isinstance(slot, Slot) and slot.kept for slot in hooks)
    assert work.held() == 32
    assert work.take("default", kind="cds") == "slots"  # the 33rd, whatever asks
    assert work.take("default", kind="work") == "slots"
    released = shared.pop()
    assert isinstance(released, Slot)
    work.release(released)
    taken = work.take("default", kind="cds")  # a hook takes a shared slot when its own are held
    assert isinstance(taken, Slot) and not taken.kept
    for slot in [*shared, *hooks, taken]:
        assert isinstance(slot, Slot)
        work.release(slot)
    assert work.held() == 0


@pytest.mark.parametrize(("total", "kept"), [(32, 4), (16, 4), (12, 3), (8, 2), (4, 1), (3, 0)])
def test_cds_hooks_keep_a_quarter_of_fewer_slots(total: int, kept: int) -> None:
    assert cds_slots(total) == kept <= CDS_SLOTS


def test_with_more_than_one_organization_each_holds_its_share() -> None:
    """One organization alone may take every slot. Once a second asks for work, each holds its
    share at most: the first keeps what it holds, and takes no more past the share."""
    alone = ModelWork(8, per_org=4)
    assert all(isinstance(alone.take("a", kind="work"), Slot) for _ in range(6))  # 8 less 2 kept
    several = ModelWork(8, per_org=4)
    assert all(isinstance(several.take("a", kind="work"), Slot) for _ in range(3))
    assert isinstance(several.take("b", kind="work"), Slot)  # now there are two
    assert isinstance(several.take("a", kind="work"), Slot)  # its fourth
    assert several.take("a", kind="work") == "org_share"
    assert isinstance(several.take("b", kind="work"), Slot)
    known = ModelWork(8, per_org=4, several=True)  # two organizations' records at start
    assert all(isinstance(known.take("a", kind="work"), Slot) for _ in range(4))
    assert known.take("a", kind="work") == "org_share"
    # The share's off value (MENDARI_MAX_DECISIONS_PER_ORG=0: None): one organization takes
    # every slot the routes share, however many there are.
    unshared = ModelWork(8, per_org=None, several=True)
    assert all(isinstance(unshared.take("a", kind="work"), Slot) for _ in range(6))
    assert unshared.take("a", kind="work") == "slots"


def test_a_slot_reserved_before_sign_in_is_claimed_or_given_back_as_one_taken() -> None:
    """The guard reserves before sign-in and claims once the organization is known: the
    count of slots, the hooks' kept ones and each organization's share come out as `take`'s."""
    work = ModelWork(8, per_org=3)  # two kept for CDS Hooks, six shared
    reserved = [r for r in (work.reserve("work") for _ in range(6)) if isinstance(r, Reserved)]
    assert len(reserved) == 6 and not any(r.kept for r in reserved)
    assert work.reserve("work") == "slots"  # refused before any organization is known
    hook = work.reserve("cds")
    assert isinstance(hook, Reserved) and hook.kept
    work.cancel(hook)
    first = [work.claim(r, "a") for r in reserved[:3]]
    assert all(isinstance(slot, Slot) for slot in first)
    assert isinstance(work.claim(reserved[3], "b"), Slot)
    assert work.claim(reserved[4], "a") == "org_share"
    work.cancel(reserved[5])
    assert work.held() == 4
    taken = [work.take("c", kind="work") for _ in range(3)]
    assert [isinstance(t, Slot) for t in taken] == [True, True, False]  # 4 held + 2 free of 6
    for slot in [*first, *taken]:
        if isinstance(slot, Slot):
            work.release(slot)
    assert work.held() == 1


def test_work_of_an_organization_at_its_share_is_refused_before_it_reserves() -> None:
    """The credential's last organization (`Seen`) refuses work before sign-in when that
    organization holds its share, so its work beyond the share holds none of the slots the
    others need; it never admits: with no hint, or one wrong, `claim` holds the share."""
    work = ModelWork(8, per_org=2)  # six shared
    slots = [work.take(org, kind="work") for org in ("a", "a", "b")]
    assert all(isinstance(slot, Slot) for slot in slots)
    assert work.reserve("work", likely="a") == "org_share"
    assert work.held() == 3  # nothing reserved
    unhinted = work.reserve("work")
    hinted_wrong = work.reserve("work", likely="b")
    assert isinstance(unhinted, Reserved) and isinstance(hinted_wrong, Reserved)
    assert work.claim(unhinted, "a") == "org_share"  # sign-in says a: its share holds
    assert isinstance(work.claim(hinted_wrong, "b"), Slot)
    alone = ModelWork(8, per_org=2)  # one organization so far: no share holds yet
    assert isinstance(alone.take("a", kind="work"), Slot)
    assert isinstance(alone.take("a", kind="work"), Slot)
    assert isinstance(alone.reserve("work", likely="a"), Reserved)
    known = ModelWork(8, per_org=2, several=True)  # reservations count until claimed
    first, second = known.reserve("work", likely="a"), known.reserve("work", likely="a")
    assert isinstance(first, Reserved) and isinstance(second, Reserved)
    assert known.reserve("work", likely="a") == "org_share"
    known.cancel(first)
    third = known.reserve("work", likely="a")
    assert isinstance(third, Reserved)
    assert isinstance(known.claim(second, "a"), Slot)
    assert isinstance(known.claim(third, "a"), Slot)
    assert known.reserve("work", likely="a") == "org_share"
    assert known._pending == {} and known.held() == 2


def test_a_credentials_organization_is_kept_by_digest_and_forgotten_past_its_most() -> None:
    seen = Seen(most=2)
    assert seen.of(None) is None and seen.of("Bearer x") is None
    seen.saw("Bearer x", "a")
    seen.saw("Bearer y", "b")
    seen.saw(None, "c")
    assert (seen.of("Bearer x"), seen.of("Bearer y")) == ("a", "b")
    assert all(b"Bearer" not in key for key in seen._orgs)
    seen.saw("Bearer x", "c")  # a credential known: kept, its organization updated
    assert seen.of("Bearer x") == "c"
    seen.saw("Bearer z", "d")  # a third: every one forgotten, then this one kept
    assert (seen.of("Bearer x"), seen.of("Bearer y"), seen.of("Bearer z")) == (None, None, "d")


def test_no_bound_refuses_nothing() -> None:
    work = ModelWork(0, per_org=None)
    slots = [work.take("a", kind="work") for _ in range(200)]
    assert all(isinstance(slot, Slot) for slot in slots) and work.held() == 200


def test_a_share_holds_with_no_bound_on_the_work_at_once() -> None:
    """The work at once off (`MENDARI_MAX_DECISIONS=0`) and a share set: no bound on all of it
    together, and each organization holds its share at most once there is more than one, as
    with a bound. A hook takes no kept slot then: there are none to keep."""
    work = ModelWork(0, per_org=3)
    alone = [work.take("a", kind="work") for _ in range(5)]  # one organization alone: no share
    assert all(isinstance(slot, Slot) for slot in alone)
    assert isinstance(work.take("b", kind="cds"), Slot)  # a second asks
    assert work.take("a", kind="work") == "org_share"  # the first holds five, past its three
    taken = [work.take("b", kind=kind) for kind in ("work", "cds")]
    assert all(isinstance(slot, Slot) and not slot.kept for slot in taken)
    assert work.take("b", kind="work") == "org_share"
    for slot in [*alone, *taken]:
        assert isinstance(slot, Slot)
        work.release(slot)
    assert work.held() == 1


# -- the settings ------------------------------------------------------------------------------


def test_the_threads_and_the_slots_have_their_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("THREADS", "MAX_DECISIONS", "MAX_DECISIONS_PER_ORG", "DRAIN_S"):
        monkeypatch.delenv(f"MENDARI_{name}", raising=False)
    threads = settings.threads()
    assert (threads, settings.max_decisions(threads)) == (40, 32)
    assert settings.max_decisions_per_org(32, 40) == 16
    assert settings.drain_s() == 30.0
    monkeypatch.setenv("MENDARI_THREADS", "20")
    assert settings.max_decisions(settings.threads()) == 12  # never more than the threads less 8
    monkeypatch.setenv("MENDARI_MAX_DECISIONS", "0")
    assert settings.max_decisions(20) == 0 and settings.max_decisions_per_org(0, 20) is None
    monkeypatch.setenv("MENDARI_MAX_DECISIONS_PER_ORG", "0")
    assert settings.max_decisions_per_org(12, 20) is None  # no share


@pytest.mark.parametrize(
    ("given", "share"),
    [
        ({}, 16),
        ({"MENDARI_MAX_DECISIONS": "0"}, None),  # no bound on the work: none on a share of it
        ({"MENDARI_MAX_DECISIONS_PER_ORG": "0"}, None),
        ({"MENDARI_MAX_DECISIONS": "0", "MENDARI_MAX_DECISIONS_PER_ORG": "0"}, None),
        # No bound on all the work at once, and each organization's share bounded all the same.
        ({"MENDARI_MAX_DECISIONS": "0", "MENDARI_MAX_DECISIONS_PER_ORG": "8"}, 8),
        ({"MENDARI_MAX_DECISIONS": "0", "MENDARI_MAX_DECISIONS_PER_ORG": "32"}, 32),
        ({"MENDARI_THREADS": "20", "MENDARI_MAX_DECISIONS_PER_ORG": "12"}, 12),
    ],
)
def test_every_combination_that_means_something_starts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, given: dict[str, str], share: int | None
) -> None:
    for name in ("THREADS", "MAX_DECISIONS", "MAX_DECISIONS_PER_ORG"):
        monkeypatch.delenv(f"MENDARI_{name}", raising=False)
    for name, value in given.items():
        monkeypatch.setenv(name, value)
    with TestClient(create_app(db_path=tmp_path / "starts.db")) as client:
        assert client.get("/api/health/live").status_code == 200
        assert client.app.state.model_work.per_org == share  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    ("given", "said"),
    [
        ({"MENDARI_THREADS": "8"}, "MENDARI_THREADS is a whole number, 9 to 1000"),
        ({"MENDARI_MAX_DECISIONS": "33"}, "MENDARI_MAX_DECISIONS is a whole number, 0 (no bound) "
         "to 32: MENDARI_THREADS (40) less the 8 kept for everything that calls no model"),
        # A share larger than the work it is a share of could never be reached: it means nothing.
        ({"MENDARI_MAX_DECISIONS_PER_ORG": "40"}, "MENDARI_MAX_DECISIONS_PER_ORG is a whole "
         "number, 0 (no share) to 32: the work at once it is a share of (MENDARI_MAX_DECISIONS, "
         "32 here)"),
        ({"MENDARI_THREADS": "20", "MENDARI_MAX_DECISIONS_PER_ORG": "16"}, "MENDARI_MAX_DECISIONS"
         "_PER_ORG is a whole number, 0 (no share) to 12: the work at once it is a share of "
         "(MENDARI_MAX_DECISIONS, 12 here)"),
        # With no bound on the work at once, a share is still never more than that work could be.
        ({"MENDARI_MAX_DECISIONS": "0", "MENDARI_MAX_DECISIONS_PER_ORG": "33"}, "MENDARI_MAX_"
         "DECISIONS_PER_ORG is a whole number, 0 (no share) to 32: what MENDARI_MAX_DECISIONS may "
         "be, MENDARI_THREADS (40) less the 8 kept for everything that calls no model"),
        ({"MENDARI_DRAIN_S": "soon"}, "MENDARI_DRAIN_S is a number of seconds, 0 (no bound) to "
         "3600"),
    ],
)  # fmt: skip
def test_a_setting_out_of_range_stops_startup_naming_itself(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, given: dict[str, str], said: str
) -> None:
    for name in ("THREADS", "MAX_DECISIONS", "MAX_DECISIONS_PER_ORG"):
        monkeypatch.delenv(f"MENDARI_{name}", raising=False)
    for name, value in given.items():
        monkeypatch.setenv(name, value)
    with pytest.raises(MendariError) as refused:
        create_app(db_path=tmp_path / "bad.db")
    assert str(refused.value) == said


# -- which routes are work that calls a model --------------------------------------------------

# Every route that runs an agent or calls an agent's service (ADR-0029), and the hooks apart.
MODEL_WORK = {
    ("POST", "/api/agents/{namespace}/{name}/decide"): "work",
    ("POST", "/api/agents/{namespace}/{name}/fhir/decide"): "work",
    ("POST", "/api/agents/{namespace}/{name}/evals"): "work",
    ("POST", "/fhir/$decide"): "work",
    ("POST", "/api/smart/decide"): "work",
    ("POST", "/api/store/jobs/{job_id}/advance"): "work",
    ("POST", "/api/store/versions/{digest}/tests"): "work",
    ("GET", "/api/store/versions/{digest}/proposed-tests"): "work",
    ("POST", "/api/connections/{namespace}/{name}/check"): "work",
    ("POST", "/cds-services/{service_id}"): "cds",
}


# The modules of routes, none of which runs an agent or calls an agent's service.
CALLS_NO_MODEL_MODULES = {
    "action_routes",  # the release key set, an online action's start and its receipt
    "app",  # the review queue
    "audit_routes",
    "auth",
    "feedback_routes",
    "governance_routes",
    "health_routes",
    "log_routes",  # the log's receipts, heads, keys, proofs, streams and tiles (ADR-0039)
    "hub_routes",
    "pages",
    "registry_routes",
    "scheduled_routes",
    "system_routes",
    "written_routes",  # clinicians' grades: the judge runs in `mendari written eval`
}
# In the modules that serve work that calls a model, the routes that call none, by handler. A
# new route is placed in one of these, or in MODEL_WORK: the test below fails until it is.
CALLS_NO_MODEL = {
    "agent_routes": {
        "acknowledge_notice",
        "agent_datasets",
        "agent_detail",
        "agent_examples",
        "agent_validation_brief",
        "committee_packet",
        "deployments",
        "list_agents",
        "list_evals",
        "monitoring",
        "notice",
    },
    "connection_routes": {
        "clear_connection",
        "get_connection",
        "list_connections",
        "set_connection",
    },
    "decide_routes": {"authorize_action", "cds_discovery", "cds_feedback"},
    "fhir_routes": {
        "endpoint",  # the searches
        "fhir_audit_event",
        "fhir_code_system",
        "fhir_metadata",
        "fhir_naming_system",
        "fhir_operation_definition",
        "fhir_provenance",
        "fhir_task",
        "fhir_task_version",
    },
    "smart_routes": {
        "smart_callback",
        "smart_focus",
        "smart_launch",
        "smart_logout",
        "smart_patient",
        "smart_session",
    },
    "store_routes": {
        "add_dataset",
        "add_store_key",
        "begin_upload",
        "build_improvement",
        "copy_agent",
        "decide_proposed_test",  # a person's choice: what was decided is read, not asked again
        "edit_version",
        "finish_upload",
        "make_job",  # a job runs in its slices (`advance_job`)
        "promote_version",
        "retire_promotion",
        "revoke_store_key",
        "store_agent",
        "store_agents",
        "store_comparison",
        "store_dataset",
        "store_datasets",
        "store_job",
        "store_jobs",
        "store_keys",
        "store_promotions",
        "store_version",
        "store_version_file",
        "upload_archive",
        "upload_part",
        "withdraw_version",
    },
}


def every_route(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FastAPI:
    """A server with every route mounted: sign-in with organizations, the agent store, SMART and
    the registry."""
    monkeypatch.setenv("MENDARI_AGENT_STORE", "on")  # the store's routes, mounted
    monkeypatch.setenv("MENDARI_ACCOUNTS", "memberships")
    monkeypatch.setenv("MENDARI_OIDC_ISSUER", "https://idp.example.org")
    monkeypatch.setenv("MENDARI_OIDC_CLIENT_ID", "mendari")
    from tests.conftest import encrypt_mode

    encrypt_mode(monkeypatch)
    monkeypatch.setenv("MENDARI_SMART_CLIENT_ID", "mendari-smart")
    monkeypatch.setenv("MENDARI_PUBLIC_URL", "https://mendari.test")
    monkeypatch.setenv("MENDARI_REGISTRY", "on")
    return create_app(db_path=tmp_path / "routes.db")


def test_every_route_that_calls_a_model_takes_a_slot_and_no_other(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = every_route(tmp_path, monkeypatch)
    found = {
        (method, path): kind
        for method, path in mounted_routes(app)
        if (kind := model_work(method, sample(path))) is not None
    }
    assert found == MODEL_WORK


def test_every_other_route_is_one_known_to_call_no_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each route that takes no slot is known to call no model: its module serves none, or its
    handler is listed as calling none. A route added that is neither fails here until it is
    placed, in MODEL_WORK (and `model_work`'s pattern) or in CALLS_NO_MODEL."""
    from fastapi.routing import APIRoute

    unplaced = []
    for route in every_route(tmp_path, monkeypatch).routes:
        if not isinstance(route, APIRoute):
            continue
        module = route.endpoint.__module__.rsplit(".", 1)[-1]
        for method in route.methods or ():
            if (method, route.path) in MODEL_WORK or method == "HEAD":
                continue
            if module in CALLS_NO_MODEL_MODULES:
                continue
            if route.endpoint.__name__ not in CALLS_NO_MODEL.get(module, set()):
                unplaced.append((method, route.path, module, route.endpoint.__name__))
    assert unplaced == []


def sample(path: str) -> str:
    """A path the template matches: each parameter a word."""
    import re

    return re.sub(r"\{[^}]+\}", "x", path)


# -- end to end: a real server whose agent's service has stalled -------------------------------


@contextmanager
def serving(app: FastAPI) -> Iterator[str]:
    """`app` served by uvicorn on a port of this machine, in a thread of this process."""
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning", lifespan="off")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        assert time.monotonic() < deadline, "the server did not start"
        time.sleep(0.01)
    port = server.servers[0].sockets[0].getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(15)


def stalled_service(monkeypatch: pytest.MonkeyPatch) -> threading.Event:
    """The agent's service, stalled: every call waits until the returned event is set (or a
    minute, the test's own safety), then answers as a calm service does."""
    monkeypatch.setenv("MENDARI_AGENT_URL", CALM_URL)
    monkeypatch.delenv("MENDARI_AGENT_TOKEN", raising=False)
    release = threading.Event()

    def handler(request: httpx.Request) -> httpx.Response:
        release.wait(60)
        asked = [question["key"] for question in json.loads(request.content)["questions"]]
        answers = {key: CALM_ANSWERS[key] for key in asked}
        return httpx.Response(200, json={"model": "calm", "service_version": "2.0.0",
                                         "answers": answers})  # fmt: skip

    original = AgentProvider.__init__

    def init(self: AgentProvider, *args: Any, **kwargs: Any) -> None:
        kwargs["client"] = httpx.Client(transport=httpx.MockTransport(handler))
        original(self, *args, **kwargs)

    monkeypatch.setattr(AgentProvider, "__init__", init)
    return release


def held(app: FastAPI, count: int) -> None:
    """Wait until `count` slots are held."""
    deadline = time.monotonic() + 20
    while app.state.model_work.held() < count:
        assert time.monotonic() < deadline, app.state.model_work.held()
        time.sleep(0.02)


def in_background(call: Callable[[], Any]) -> tuple[threading.Thread, list[Any]]:
    answers: list[Any] = []

    def run() -> None:
        try:
            answers.append(call())
        except BaseException as error:  # the test reads it
            answers.append(error)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, answers


def timed(call: Callable[[], Any]) -> tuple[Any, float]:
    started = time.monotonic()
    answer = call()
    return answer, time.monotonic() - started


def test_a_33rd_piece_of_work_is_refused_at_once_and_the_rest_still_answers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """32 pieces of work hold the slots, their agent's service stalled: 28 decisions and 4
    hooks. A 29th decision was refused already (four slots are the hooks'); a 33rd anything is
    refused at once, with a `503` and a `Retry-After`; and liveness, the review queue and a
    hold answer meanwhile, on the eight threads kept for them (liveness on none)."""
    release = stalled_service(monkeypatch)
    app = create_app(
        db_path=tmp_path / "busy.db", agents_paths=[TRIAGE_DIR], providers=BOTH_ON_THE_SERVICE
    )
    with serving(app) as base, httpx.Client(base_url=base, timeout=90) as http:
        assert http.post("/api/holds", json={"reason": "warm"}).status_code == 201
        lifted = http.get("/api/holds").json()[0]["id"]
        assert http.delete(f"/api/holds/{lifted}").status_code in (200, 204)
        waiting = [
            in_background(lambda: http.post(DECIDE, json=message("a refill please")))
            for _ in range(28)
        ]
        held(app, 28)
        refused, took = timed(lambda: http.post(DECIDE, json=message("one more")))
        assert refused.status_code == 503 and refused.json()["error"] == "Overloaded", refused
        assert took < AT_ONCE_S, took
        hooks = [in_background(lambda: http.post(HOOK, json=hook_request())) for _ in range(4)]
        held(app, 32)
        for asked in (
            lambda: http.post(DECIDE, json=message("a 33rd")),
            lambda: http.post(HOOK, json=hook_request()),
        ):
            refused, took = timed(asked)
            assert refused.status_code == 503, refused.text
            assert refused.json()["error"] == "Overloaded"
            assert 1 <= int(refused.headers["retry-after"]) <= 3
            assert refused.headers["cache-control"] == "no-store"
            assert took < AT_ONCE_S, took
        for asked, status in (
            (lambda: http.get("/api/health/live"), 200),
            (lambda: http.get("/api/review"), 200),
            (lambda: http.post("/api/holds", json={"reason": "a recall"}), 201),
            (lambda: http.get("/api/health/ready"), 200),
        ):
            answer, took = timed(asked)
            assert answer.status_code == status, answer.text
            assert took < AT_ONCE_S, took  # behind the held slots, it would wait for them
        release.set()
        for thread, answers in [*waiting, *hooks]:
            thread.join(30)
            assert answers and answers[0].status_code == 200, answers
        assert app.state.model_work.held() == 0
    shed = [line for line in security_lines(capsys.readouterr().out) if line["event"] ==
            "decide.shed"]  # fmt: skip
    assert [(line["outcome"], line["reason"]) for line in shed] == [("limited", "slots")] * 3


@pytest.mark.parametrize("allowance", ["rate", "day"])
def test_a_refusal_for_want_of_a_slot_spends_nothing_of_the_rate_or_the_day(
    allowance: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With two slots, both held, six more decisions are refused: none of them took a token of
    the rate limit's bucket (a burst of five), nor a decision of the principal's day (five,
    signed in with a service key), so once the two have answered, three more are admitted and
    the fourth is limited."""
    from tests.test_limits import service_key, sign_in_on

    release = stalled_service(monkeypatch)
    monkeypatch.setenv("MENDARI_THREADS", "10")
    monkeypatch.setenv("MENDARI_MAX_DECISIONS", "2")
    database = str(tmp_path / f"{allowance}.db")
    headers: dict[str, str] = {}
    if allowance == "rate":
        monkeypatch.setenv("MENDARI_RATE_LIMITS", "on,decide=1/h:5")
    else:
        sign_in_on(monkeypatch, "off")
        monkeypatch.setenv("MENDARI_PRINCIPAL_DAILY_LIMIT", "5")
    app = create_app(db_path=database, agents_paths=[TRIAGE_DIR], providers=BOTH_ON_THE_SERVICE)
    if allowance == "day":
        headers = service_key(database)
    with serving(app) as base, httpx.Client(base_url=base, timeout=90, headers=headers) as http:
        waiting = [
            in_background(lambda: http.post(DECIDE, json=message("a refill please")))
            for _ in range(2)
        ]
        held(app, 2)
        refused = [http.post(DECIDE, json=message("one more")) for _ in range(6)]
        assert [answer.status_code for answer in refused] == [503] * 6
        release.set()
        for thread, answers in waiting:
            thread.join(30)
            assert answers and answers[0].status_code == 200
        after = [http.post(DECIDE, json=message("later")).status_code for _ in range(4)]
    assert after == [200, 200, 200, 429]
    assert app.state.model_work.held() == 0  # the one limited took a slot first, and gave it back


def test_while_every_slot_is_taken_work_is_refused_before_its_credential_is_looked_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With both slots held, more work sent with a key this process has seen sign in is refused
    on the event loop before sign-in: the key is never looked up again (`AuditStore.api_key`, a
    reader's connection that the work in the slots keeps busy: at twice the capacity such a
    refusal waited 90 ms at the median for one, the load job of E3's batch 8,
    `tests/support/load_job.py`), with an idempotency key or without (`mendari.client` sends
    one on every decision). A credential no key's is looked up, holding no slot meanwhile, and
    told it is wrong (401), not that the server is full. A replay, once the slots are free,
    reserves, gives its reservation back after sign-in, and is answered uncharged."""
    from tests.test_limits import service_key, sign_in_on

    release = stalled_service(monkeypatch)
    monkeypatch.setenv("MENDARI_THREADS", "10")
    monkeypatch.setenv("MENDARI_MAX_DECISIONS", "2")
    sign_in_on(monkeypatch, "off")
    database = str(tmp_path / "keys.db")
    app = create_app(db_path=database, agents_paths=[TRIAGE_DIR], providers=BOTH_ON_THE_SERVICE)
    headers = service_key(database)
    looked_up: list[str] = []
    api_key = AuditStore.api_key

    def counted(store: AuditStore, secret: str) -> dict[str, Any] | None:
        looked_up.append(secret)
        return api_key(store, secret)

    monkeypatch.setattr(AuditStore, "api_key", counted)
    cancelled: list[Reserved] = []
    cancel = ModelWork.cancel

    def counted_cancel(work: ModelWork, reserved: Reserved) -> None:
        cancelled.append(reserved)
        cancel(work, reserved)

    monkeypatch.setattr(ModelWork, "cancel", counted_cancel)
    with serving(app) as base, httpx.Client(base_url=base, timeout=90, headers=headers) as http:
        waiting = [
            in_background(lambda: http.post(DECIDE, json=message("a refill please")))
            for _ in range(2)
        ]
        held(app, 2)
        before = len(looked_up)
        refused, took = timed(lambda: http.post(DECIDE, json=message("one more")))
        assert refused.status_code == 503 and refused.json()["error"] == "Overloaded"
        assert 1 <= int(refused.headers["retry-after"]) <= 3
        assert took < AT_ONCE_S, took
        assert len(looked_up) == before  # no credential read
        keyed = {"idempotency-key": "k-" + "1" * 30}
        replayable = http.post(DECIDE, json=message("keyed"), headers=keyed)
        assert replayable.status_code == 503 and replayable.json()["error"] == "Overloaded"
        assert len(looked_up) == before  # keyed, as the client sends it: refused all the same
        stranger = {"authorization": "Bearer ohk_" + "x" * 40}
        assert http.post(DECIDE, json=message("who?"), headers=stranger).status_code == 401
        assert len(looked_up) == before + 1  # looked up, and told, holding no slot meanwhile
        assert app.state.model_work.held() == 2
        release.set()
        for thread, answers in waiting:
            thread.join(30)
            assert answers and answers[0].status_code == 200
        once = http.post(DECIDE, json=message("keyed"), headers=keyed)
        assert once.status_code == 200, once.text
        given_back = len(cancelled)
        again = http.post(DECIDE, json=message("keyed"), headers=keyed)
        assert again.status_code == 200 and again.headers["Idempotent-Replayed"] == "true"
        assert len(cancelled) == given_back + 1  # the replay's reservation, given back
    assert app.state.model_work.held() == 0 and app.state.model_work._shared == 0


def test_a_reservation_is_given_back_when_its_key_s_look_up_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A key this process has seen sign in reserves its slot before sign-in; when the look-up
    of its idempotency key then fails (a database error, not a busy store), the request fails
    and its reservation is given back as it ends: no slot is lost to it, and the work after it
    is served (batch 8's re-check: each such failure took a slot until the process restarted)."""
    from mendari.core.idempotency import IdempotencyKeys
    from tests.test_limits import service_key, sign_in_on

    stalled_service(monkeypatch).set()  # a calm service, answering at once
    monkeypatch.setenv("MENDARI_THREADS", "10")
    monkeypatch.setenv("MENDARI_MAX_DECISIONS", "2")
    sign_in_on(monkeypatch, "off")
    database = str(tmp_path / "keys.db")
    app = create_app(db_path=database, agents_paths=[TRIAGE_DIR], providers=BOTH_ON_THE_SERVICE)
    work = app.state.model_work
    headers = service_key(database)
    with serving(app) as base, httpx.Client(base_url=base, timeout=90, headers=headers) as http:
        assert http.post(DECIDE, json=message("first")).status_code == 200  # the key, seen
        look_up = IdempotencyKeys.look_up

        def failing(keys: IdempotencyKeys, *args: Any) -> Any:
            raise RuntimeError("the database failed")

        monkeypatch.setattr(IdempotencyKeys, "look_up", failing)
        for n in range(3):  # more failures than there are slots
            keyed = {"idempotency-key": f"k-{n}" + "1" * 30}
            try:  # an unhandled error: answered 500, or the connection reset
                failed = http.post(DECIDE, json=message("keyed"), headers=keyed).status_code
            except httpx.TransportError:
                failed = 500
            assert failed == 500
        assert (work.held(), work._shared, work._pending) == (0, 0, {})
        monkeypatch.setattr(IdempotencyKeys, "look_up", look_up)
        with httpx.Client(base_url=base, timeout=90, headers=headers) as fresh:  # none reset
            after = [fresh.post(DECIDE, json=message(f"after {n}")).status_code for n in range(2)]
    assert after == [200, 200]
    assert (work.held(), work._shared, work._pending) == (0, 0, {})


def test_credentials_no_key_s_hold_no_slot_while_they_are_looked_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A flood of credentials that are no key's, each stalled in its look-up, holds none of the
    slots: a signed-in organization's decision is served meanwhile, and each of them is told
    401 once looked up. (Before E3's batch 8 review, they reserved a shared slot each while
    signing in, outside every organization's share, and turned a signed-in organization away
    with a 503.)"""
    from tests.test_limits import service_key, sign_in_on

    monkeypatch.setenv("MENDARI_THREADS", "12")
    monkeypatch.setenv("MENDARI_MAX_DECISIONS", "2")
    sign_in_on(monkeypatch, "off")
    database = str(tmp_path / "strangers.db")
    app = create_app(db_path=database, agents_paths=[TRIAGE_DIR])
    headers = service_key(database)
    known = headers["authorization"].split(" ", 1)[1]
    let_go = threading.Event()
    stalled: list[str] = []
    api_key = AuditStore.api_key

    def slow_for_strangers(store: AuditStore, secret: str) -> dict[str, Any] | None:
        if secret != known:
            stalled.append(secret)
            let_go.wait(60)
        return api_key(store, secret)

    monkeypatch.setattr(AuditStore, "api_key", slow_for_strangers)
    with serving(app) as base, httpx.Client(base_url=base, timeout=90) as http:
        assert http.post(DECIDE, json=message("a refill please"), headers=headers).is_success

        def stranger(n: int) -> Callable[[], Any]:
            unknown = {"authorization": f"Bearer ohk_{n:040d}"}
            return lambda: http.post(DECIDE, json=message("who?"), headers=unknown)

        strangers = [in_background(stranger(n)) for n in range(4)]
        deadline = time.monotonic() + 20
        while len(stalled) < 4:
            assert time.monotonic() < deadline, stalled
            time.sleep(0.02)
        assert app.state.model_work._shared == 0  # four strangers signing in, no slot held
        served = http.post(DECIDE, json=message("a refill please"), headers=headers)
        assert served.status_code == 200, served.text
        let_go.set()
        for thread, answers in strangers:
            thread.join(30)
            assert answers and answers[0].status_code == 401, answers
    assert app.state.model_work.held() == 0


@pytest.mark.parametrize(
    ("headers", "credential"),
    [
        ({"authorization": "Bearer ohk_abc"}, "ohk_abc"),
        ({"authorization": "bearer  ohk_abc "}, "ohk_abc"),
        ({"authorization": "Bearer mat_abc"}, None),  # a token: its client's organization now
        ({"authorization": "Bearer a.b.c"}, None),  # a CDS client's token, new each call
        ({"authorization": "Basic ohk_abc"}, None),
        ({"cookie": "__Host-mendari_session=abc"}, None),  # a session: its person's choice
        ({}, None),
    ],
)
def test_only_an_api_key_is_kept_as_a_hint_of_its_organization(
    headers: dict[str, str], credential: str | None
) -> None:
    """The hint `reserve` refuses by is kept for API keys only, whose organization is fixed when
    the key is made. A session's organization follows its person's choice (`POST
    /api/auth/organization` keeps the session's id, and so its cookie), and the hint refuses
    before sign-in, where it could never learn the new one: a person who switched would be
    refused under the old organization's share for as long as that one held it."""
    from starlette.requests import Request

    scope = {
        "type": "http",
        "method": "POST",
        "path": DECIDE,
        "headers": [(name.encode(), value.encode()) for name, value in headers.items()],
    }
    assert guard.credential_of(Request(scope)) == credential


def test_a_person_who_switched_organizations_is_not_refused_by_the_old_ones_share() -> None:
    """The stale hint the review found, at the level of the slots: a session that signed in as
    `org-a` and then chose `org-b` would, keyed by its cookie, keep naming `org-a`, and be
    refused while `org-a` holds its share. Keyed by API keys only, a session has no hint: its
    work reserves nothing before sign-in and is held, after it, to `org-b`'s share."""
    work = ModelWork(32, per_org=16, several=True)
    seen = Seen()
    cookie = "__Host-mendari_session=abc"
    slots = [work.take("org-a", kind="work") for _ in range(16)]
    assert all(isinstance(slot, Slot) for slot in slots)
    seen.saw(cookie, "org-a")  # what keying the hint by a cookie did
    assert work.reserve("work", seen.of(cookie)) == "org_share"  # the defect, three of three
    assert seen.of(None) is None  # what the guard now asks for a session (`credential_of`)
    assert isinstance(work.take("org-b", kind="work"), Slot)  # after sign-in, as org-b


def test_a_slot_is_given_back_when_the_route_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A bug in the work (a `500`) gives its slot back, as an answer does."""
    from mendari.core.decision import Decision

    def broken(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("a bug")

    monkeypatch.setenv("MENDARI_THREADS", "10")
    monkeypatch.setenv("MENDARI_MAX_DECISIONS", "1")
    app = create_app(db_path=tmp_path / "bug.db", agents_paths=[TRIAGE_DIR])
    client = TestClient(app, raise_server_exceptions=False)
    monkeypatch.setattr(Decision, "decide", broken)
    for _ in range(3):  # one slot: each takes it in turn, so each gave it back
        assert client.post(DECIDE, json=message("a refill please")).status_code == 500
    assert app.state.model_work.held() == 0


def test_a_client_that_goes_away_leaves_its_slot_held_until_the_work_ends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A thread cannot be stopped: a client that gives up while its decision waits on the stalled
    service leaves the work running, so its slot stays held (the bound is on threads) until the
    work ends, and is given back then, its decision recorded."""
    release = stalled_service(monkeypatch)
    monkeypatch.setenv("MENDARI_THREADS", "10")
    monkeypatch.setenv("MENDARI_MAX_DECISIONS", "1")
    app = create_app(
        db_path=tmp_path / "gone.db", agents_paths=[TRIAGE_DIR], providers=BOTH_ON_THE_SERVICE
    )
    with serving(app) as base:
        impatient = HTTPConnection(base.removeprefix("http://"), timeout=30)
        body = json.dumps(message("a refill please"))
        impatient.request("POST", DECIDE, body, {"content-type": "application/json"})
        held(app, 1)  # its work has begun: it gives up then, however long that took
        impatient.close()
        time.sleep(0.5)  # for the server to see it go: a slot given back for that would show
        with httpx.Client(base_url=base, timeout=30) as http:
            assert app.state.model_work.held() == 1  # the work runs on without its client
            refused = http.post(DECIDE, json=message("one more"))
            assert refused.status_code == 503 and refused.json()["error"] == "Overloaded"
            release.set()
            deadline = time.monotonic() + 20
            while app.state.model_work.held():
                assert time.monotonic() < deadline, "the slot was never given back"
                time.sleep(0.02)
            assert http.post(DECIDE, json=message("now")).status_code == 200
            assert len(http.get("/api/audit").json()) == 2  # the one whose client left, too


def test_the_thread_pool_has_the_size_it_was_given(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MENDARI_THREADS", "24")
    with TestClient(create_app(db_path=tmp_path / "t.db")) as client:
        assert client.get("/api/review").status_code == 200
        portal = client.portal
        assert portal is not None
        size = portal.call(lambda: anyio.to_thread.current_default_thread_limiter().total_tokens)
    assert size == 24


def test_liveness_takes_no_thread_and_answers_while_every_thread_is_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every thread of the server's pool is held: liveness answers, a route that needs a thread
    (here `/api/health`) does not, until one is free."""
    monkeypatch.setenv("MENDARI_THREADS", "10")
    with TestClient(create_app(db_path=tmp_path / "live.db")) as client:
        assert client.get("/api/health/live").json()["status"] == "ok"
        assert client.get("/api/health").status_code == 200  # the pool has its size now
        portal = client.portal
        assert portal is not None
        release = threading.Event()
        for _ in range(10):
            portal.start_task_soon(anyio.to_thread.run_sync, release.wait, 30)
        time.sleep(0.2)
        live, took = timed(lambda: client.get("/api/health/live"))
        assert live.status_code == 200 and took < AT_ONCE_S, took  # a thread: up to 30 s
        assert client.head("/api/health/live").status_code == 200
        blocked, answers = in_background(lambda: client.get("/api/health"))
        blocked.join(0.5)
        assert blocked.is_alive() and answers == []  # it waits for a thread
        release.set()
        blocked.join(10)
        assert answers and answers[0].status_code == 200


def test_liveness_reads_no_credential_and_no_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The guard lets liveness through before anything it checks: with sign-in on, no
    credential is looked up, nothing is counted, and no database is read."""
    from tests.test_limits import sign_in_on

    sign_in_on(monkeypatch, "on")
    client = TestClient(create_app(db_path=tmp_path / "quiet.db"))

    def refused(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("liveness took a thread")

    monkeypatch.setattr(guard, "run_in_threadpool", refused)
    answer = client.get("/api/health/live", headers={"authorization": "Bearer not-a-key"})
    assert answer.status_code == 200 and answer.json()["status"] == "ok"


def test_pre_auth_overload_shed_answers_without_spawning_a_request_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A seen key refused for want of a slot answers directly on the event loop without
    spawning `to_its_threads_end` or touching the thread pool, and a failure before the
    spawned task starts still cancels any slot reserved beforehand."""
    from tests.test_limits import service_key, sign_in_on

    monkeypatch.setenv("MENDARI_THREADS", "10")
    monkeypatch.setenv("MENDARI_MAX_DECISIONS", "1")
    sign_in_on(monkeypatch, "off")
    database = str(tmp_path / "fast-shed.db")
    app = create_app(db_path=database, agents_paths=[TRIAGE_DIR])
    headers = service_key(database)
    with TestClient(app, raise_server_exceptions=False) as client:
        # Warm the process's `Seen` cache for this key.
        assert client.post(DECIDE, json=message("warm"), headers=headers).status_code == 200
        # Hold the sole slot so the next request from the seen key sheds pre-auth.
        held_slot = app.state.model_work.take("default", kind="work")
        assert isinstance(held_slot, Slot)
        try:
            task_calls = 0
            thread_calls = 0
            original_task = guard.to_its_threads_end
            original_thread = guard.run_in_threadpool

            async def counted_task(work: Any) -> None:
                nonlocal task_calls
                task_calls += 1
                await original_task(work)

            async def counted_thread(*args: Any, **kwargs: Any) -> Any:
                nonlocal thread_calls
                thread_calls += 1
                return await original_thread(*args, **kwargs)

            monkeypatch.setattr(guard, "to_its_threads_end", counted_task)
            monkeypatch.setattr(guard, "run_in_threadpool", counted_thread)
            shed = client.post(DECIDE, json=message("shed"), headers=headers)
            assert shed.status_code == 503 and shed.json()["error"] == "Overloaded"
            assert 1 <= int(shed.headers["retry-after"]) <= 3
            assert task_calls == 0 and thread_calls == 0
        finally:
            app.state.model_work.release(held_slot)

        # If task creation/entry fails after `pre_thread_refusal` reserved a slot,
        # the outer `finally` still cancels the reservation so no slot leaks.
        async def aborted_task(work: Any) -> None:
            raise RuntimeError("cancelled before task start")

        monkeypatch.setattr(guard, "to_its_threads_end", aborted_task)
        failed = client.post(DECIDE, json=message("aborted"), headers=headers)
        assert failed.status_code == 500
    assert app.state.model_work.held() == 0 and app.state.model_work._shared == 0
