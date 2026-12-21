# SPDX-License-Identifier: Apache-2.0
"""A server whose store may hold erased text again serves nothing (ADR-0042, `server/erasures.py`):
found before its first answer, found when the database is put back under it, and served again with
no restart. Real stores on SQLite and Postgres, real backups, the test's own clock."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import threading
from collections.abc import Callable, Iterator
from contextlib import closing, suppress
from pathlib import Path
from typing import Any

import pytest
from starlette.routing import Route
from starlette.testclient import TestClient

from mendari.cli import main
from mendari.core.db import Delete
from mendari.core.recovery import erasures as recovery_erasures
from mendari.core.recovery import journal, lane
from mendari.errors import JournalUnreachable, StoreBusy
from mendari.mcp import McpServer
from mendari.server import erasures
from mendari.server.app import create_app
from mendari.server.erasures import OPEN, OPEN_UNDER
from tests.conftest import DASHBOARD, POSTGRES_URL, encrypt_mode, encrypted_store
from tests.support.recovery_custodian import Line
from tests.test_data_lifetime_media import _backups
from tests.test_erasure_restore import Filled, by_hand, live, the_run, writer_agent
from tests.test_recovery_lane import (
    Stop,
    confirmation_lost,
    enrolled,
    line,
    operations,
    small,
    stopped_before_its_write,
    stops,
)

__all__ = ["enrolled", "line", "the_run", "writer_agent"]  # fixtures

PENDING, UNKNOWN = "erasures_pending", "erasures_unknown"


class Time:
    def __init__(self) -> None:
        self.now = 1000.0

    def later(self, seconds: float = erasures.EVERY_S + 1) -> None:
        self.now += seconds


@pytest.fixture
def time(clock_override: Callable[..., None]) -> Time:
    made = Time()
    clock_override(monotonic=lambda: made.now)
    return made


Server = Callable[[str], TestClient]


def unreachable(*_: Any) -> None:
    raise JournalUnreachable("synthetic")


def busy(*_: Any) -> None:
    raise StoreBusy("lock")


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch, line: Line, time: Time) -> Iterator[Server]:
    """The engine over a database, its journal reached as its settings would have it."""
    encrypt_mode(monkeypatch)
    monkeypatch.setattr(lane, "configured", line.lane)
    made: list[TestClient] = []

    def start(target: str) -> TestClient:
        made.append(TestClient(create_app(db_path=target), headers=DASHBOARD))
        return made[-1]

    yield start
    for client in made:
        guard(client)._store.close()


def guard(client: TestClient) -> erasures.ErasureGuard:
    found = client.app.state.erasures  # type: ignore[attr-defined]
    assert isinstance(found, erasures.ErasureGuard)
    return found


def state(client: TestClient) -> str:
    said = client.get("/api/health/ready").json()
    return str(said["checks"]["database"])


def refused(client: TestClient, case: str, code: str) -> None:
    said = client.get(f"/api/audit/{case}")
    assert said.status_code == 503 and code in said.text
    assert "retry-after" not in said.headers
    assert client.get("/api/health/live").status_code == 200
    assert client.get("/api/health").json()["status"] == "ok"
    assert client.get("/api/health/ready").status_code == 503 and state(client) == code


def test_an_erasure_asked_twice_under_one_key_is_recorded_and_made_once(
    enrolled: Filled, line: Line, server: Server, db_target: str
) -> None:
    app, headers = server(db_target), {"Idempotency-Key": "erased-once"}
    path, body = f"/api/audit/{enrolled.case}/erase", {"reason": "request"}
    first, again = (app.post(path, json=body, headers=headers) for _ in range(2))
    assert first.status_code == again.status_code == 200, first.text + again.text
    assert again.json() == {**first.json(), "replay": {"complete": True, "unavailable": {}}}
    assert [state for state, _ in operations(line)] == ["committed"]


def test_a_restored_store_is_refused_until_its_erasures_are_made_again(
    enrolled: Filled, line: Line, server: Server, db_target: str, tmp_path: Path, time: Time
) -> None:
    with _backups(db_target, tmp_path) as copies:
        by_hand("input")(enrolled)
        assert server(db_target).get(f"/api/audit/{enrolled.letter}").status_code == 200
        client = server(copies[0])
        refused(client, enrolled.case, PENDING)
        (checked,) = [
            one for one in client.get("/api/system/checks").json()["checks"]
            if one["key"] == "database"
        ]  # fmt: skip
        assert checked["state"] == "attention" and "mendari recovery erasures" in checked["action"]
        with encrypted_store(copies[0]) as restored:
            restored.recovery = line.lane()
            restored.recovery.recover(restored)
            assert live(restored) == live(enrolled.store)
        time.later()
        assert client.get(f"/api/audit/{enrolled.letter}").status_code == 200
        assert state(client) == "ok"


def test_every_route_is_refused_before_the_store_is_read(
    enrolled: Filled, server: Server, db_target: str, tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    """Whatever the app answers, one it gains tomorrow included: the list is of what is open."""
    with _backups(db_target, tmp_path) as copies:
        by_hand("input")(enrolled)
        client = server(copies[0])
        refused(client, enrolled.case, PENDING)

        def read(*_: Any, **__: Any) -> None:
            raise AssertionError("a refused request read the store")

        database = type(guard(client)._store._db)
        for name in ("snapshot", "session", "unchained"):
            monkeypatch.setattr(database, name, read)
        asked = 0
        for route in client.app.routes:  # type: ignore[attr-defined]
            if not isinstance(route, Route):
                continue
            path = "/".join(
                enrolled.case if part.startswith("{") else part for part in route.path.split("/")
            )
            if path in OPEN or path.startswith(OPEN_UNDER):
                continue
            for method in route.methods or ():
                said = client.request(method, path, json={})
                assert said.status_code == 503, f"{method} {path}"
                asked += 1
        assert asked > 80
        for path in ("/registry/v1/agents", "/no/such/page", "/api/health/", "/api/healthy"):
            assert client.get(path).status_code == 503, path
        fhir = client.get(f"/fhir/Task/{enrolled.case}").json()
        assert fhir["resourceType"] == "OperationOutcome"


def put_back(target: str, tmp_path: Path) -> Callable[[], None]:
    """Back up now; what it returns puts that backup over the same database, in use."""
    if not target.startswith("postgresql://"):
        made = tmp_path / "earlier.sqlite"
        with closing(sqlite3.connect(target)) as source, closing(sqlite3.connect(made)) as copy:
            source.backup(copy)

        def over() -> None:
            with closing(sqlite3.connect(made)) as copy, closing(sqlite3.connect(target)) as live:
                copy.backup(live)

        return over
    if shutil.which("pg_dump") is None or shutil.which("pg_restore") is None:
        if os.environ.get("CI"):
            pytest.fail("CI runs this: pg_dump and pg_restore must be installed")
        pytest.skip("pg_dump and pg_restore are not installed")
    schema, archive = target.rpartition("%3D")[2], tmp_path / "earlier.dump"
    subprocess.run(
        ["pg_dump", "--format=custom", f"--schema={schema}", f"--file={archive}", POSTGRES_URL],
        check=True,
    )

    def again() -> None:
        import psycopg

        with psycopg.connect(POSTGRES_URL, autocommit=True) as live:
            live.execute(f'DROP SCHEMA "{schema}" CASCADE')
        subprocess.run(
            ["pg_restore", "--no-owner", f"--dbname={POSTGRES_URL}", str(archive)], check=True
        )

    return again


def test_a_database_put_back_under_a_running_server_is_refused(
    enrolled: Filled, line: Line, server: Server, db_target: str, tmp_path: Path, time: Time
) -> None:
    """Found by the next request once the last answer is old, with the custodian away too: what
    it said before was of other events. Recovered in place, the same server goes on."""
    earlier = put_back(db_target, tmp_path)
    client = server(db_target)
    by_hand("input")(enrolled)
    assert client.get(f"/api/audit/{enrolled.letter}").status_code == 200
    enrolled.store.close()
    earlier()
    line.down = True
    time.later()
    refused(client, enrolled.case, UNKNOWN)
    line.down = False
    time.later()
    refused(client, enrolled.case, PENDING)
    with encrypted_store(db_target) as restored:
        restored.recovery = line.lane()
        assert restored.recovery.recover(restored).erased == 2
    time.later()
    assert client.get(f"/api/audit/{enrolled.case}").status_code == 200


@pytest.mark.parametrize("by", ["this server", "this server, and one after", "another process"])
def test_what_was_erased_since_the_last_look_is_missed_by_no_restore(
    enrolled: Filled, line: Line, server: Server, db_target: str, tmp_path: Path, time: Time,
    by: str,
) -> None:  # fmt: skip
    """The backup is of after the server's last look, so it has the event seen then: what the
    journal names is asked for too. The server's own erasure it knows with the custodian gone, and
    one it makes in the database put back, before it looks, does not take that one's place."""
    client = server(db_target)
    assert client.get(f"/api/audit/{enrolled.letter}").status_code == 200
    earlier = put_back(db_target, tmp_path)
    if by != "another process":
        said = client.post(f"/api/audit/{enrolled.case}/erase", json={"reason": "request"})
        assert said.status_code == 200
    else:
        by_hand("input")(enrolled)
    enrolled.store.close()
    earlier()
    if by == "this server, and one after":
        said = client.post(f"/api/audit/{enrolled.letter}/erase", json={"reason": "error"})
        assert said.status_code == 200
    line.down = by != "another process"
    time.later()
    refused(client, enrolled.case, UNKNOWN if line.down else PENDING)
    line.down = False
    time.later()
    refused(client, enrolled.case, PENDING)


@pytest.mark.parametrize("by", ["this server", "another process"])
def test_a_custodian_that_stops_answering_as_a_put_back_is_found_hides_nothing(
    enrolled: Filled, line: Line, server: Server, db_target: str, tmp_path: Path, time: Time,
    monkeypatch: pytest.MonkeyPatch, by: str,
) -> None:  # fmt: skip
    """The journal was read, and its last event is in the store: an erasure made there once the
    database was back. The one made before is not."""
    client = server(db_target)
    other = encrypted_store(db_target)
    other.recovery = line.lane()
    store = other if by == "another process" else guard(client)._store
    assert client.get(f"/api/audit/{enrolled.letter}").status_code == 200
    (note,) = enrolled.notes(enrolled.case)
    earlier = put_back(db_target, tmp_path)
    store.erase_note(note, erased_by="operator", reason="error")
    enrolled.store.close()
    earlier()
    for case in (enrolled.letter, enrolled.case):  # two, so that the last is a later event
        store.erase_input(case, erased_by="operator", reason="request")
    finish = lane.ErasureLane.finish

    def then_down(self: lane.ErasureLane, of: Any) -> bool:
        line.down = True
        return finish(self, of)

    monkeypatch.setattr(lane.ErasureLane, "finish", then_down)
    guard(client).tend()
    other.close()
    time.later()
    assert client.get(f"/api/audit/{enrolled.letter}").status_code == 503


def then_put_back(asking: erasures.ErasureGuard, restored: Any) -> Callable[[], lane.Status]:
    """Its next question, with another database put in the store's place once it is answered."""
    question = asking._question

    def asked() -> lane.Status:
        found = question()
        asking._store = restored
        return found

    return asked


@pytest.mark.parametrize("beside", [False, True])
def test_a_database_put_where_an_empty_one_was_is_asked_about(
    enrolled: Filled, line: Line, server: Server, db_target: str, tmp_path: Path, time: Time,
    monkeypatch: pytest.MonkeyPatch, beside: bool,
) -> None:  # fmt: skip
    """A store with no event has none to look for: the first it has may be its own, or a put-back
    database's. The request asks the journal, and does not wait for the thread to; nor does a
    turn that asked of the empty one (`beside`) answer for what was put there since."""
    with _backups(db_target, tmp_path) as copies:
        by_hand("input")(enrolled)
        with encrypted_store(str(tmp_path / "fresh.db")) as fresh:
            fresh.recovery = line.lane()
            fresh.recovery.recover(fresh)
            asking = erasures.ErasureGuard(fresh, fresh.recovery)
            asking._thread = threading.current_thread()
            assert asking.refusal() is None
            with encrypted_store(copies[0]) as restored:
                if beside:
                    monkeypatch.setattr(asking, "_question", then_put_back(asking, restored))
                    asking.tend()
                asking._store = restored
                time.later()
                assert asking.refusal() == PENDING


def test_the_thread_asks_the_journal_as_often_as_a_request_looks() -> None:
    assert erasures.TEND_S <= erasures.EVERY_S


def test_a_renewal_cut_anywhere_is_finished_by_the_server_itself(
    enrolled: Filled, line: Line, server: Server, db_target: str, time: Time,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    """No restore was made and nothing is lacking: the next turn goes on, and neither this server
    nor another one refuses a request meanwhile."""
    by_hand("input")(enrolled)
    by_hand("round")(enrolled)
    by_hand("held texts and arguments")(enrolled)
    monkeypatch.setattr(lane, "_batches", small(lane._batches))
    client, other = server(db_target), server(db_target)
    for one in (client, other):
        assert one.get(f"/api/audit/{enrolled.letter}").status_code == 200
    mine = enrolled.store.recovery
    assert mine is not None
    came: list[str] = []
    for at in range(20):
        with monkeypatch.context() as patch:
            patch.setattr(lane, "FULL", 1)
            stops(patch, mine, at)
            try:
                mine.renew(enrolled.store)
            except Stop:
                came.append("cut")
            else:
                came.append("whole")
        time.later()
        guard(other).tend()
        for one in (other, client):
            assert one.get(f"/api/audit/{enrolled.letter}").status_code == 200
        assert mine.status(enrolled.store).state == "ok"
        if came[-1] == "whole":
            break
    assert came == ["cut"] * 6 + ["whole"]  # two seals, three batches and the store's row


@pytest.mark.parametrize("what", ["custodian", "busy store"])
def test_what_does_not_answer_in_a_renewal_stops_no_request(
    what: str, enrolled: Filled, line: Line, server: Server, db_target: str, time: Time,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    by_hand("input")(enrolled)
    client = server(db_target)
    assert client.get(f"/api/audit/{enrolled.letter}").status_code == 200
    mine = enrolled.store.recovery
    assert mine is not None
    with monkeypatch.context() as patch:
        patch.setattr(lane, "FULL", 1)
        stops(patch, mine, 2)
        with pytest.raises(Stop):
            mine.renew(enrolled.store)
    with monkeypatch.context() as cut:
        cut.setattr(lane.ErasureLane, "finish", unreachable if what == "custodian" else busy)
        time.later()
        with suppress(StoreBusy):  # as the thread does, whose next turn tries again
            guard(client).tend()
        assert client.get(f"/api/audit/{enrolled.letter}").status_code == 200
    time.later()
    guard(client).tend()
    assert client.get(f"/api/audit/{enrolled.letter}").status_code == 200
    assert mine.status(enrolled.store) == lane.Status("ok", "", 2)


def test_a_custodian_that_stops_answering_within_a_renewal_stops_no_request(
    enrolled: Filled, line: Line, server: Server, db_target: str, time: Time,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    """It said that the generation is sealed, and nothing more: the store was not found to lack
    anything, and the server goes on as with a custodian that never answered."""
    by_hand("input")(enrolled)
    client = server(db_target)
    assert client.get(f"/api/audit/{enrolled.letter}").status_code == 200
    mine = enrolled.store.recovery
    assert mine is not None
    with monkeypatch.context() as patch:
        patch.setattr(lane, "FULL", 1)
        stops(patch, mine, 2)
        with pytest.raises(Stop):
            mine.renew(enrolled.store)
    finish = lane.ErasureLane.finish

    def then_down(self: lane.ErasureLane, store: Any) -> bool:
        line.down = True
        return finish(self, store)

    with monkeypatch.context() as cut:
        cut.setattr(lane.ErasureLane, "finish", then_down)
        time.later()
        guard(client).tend()
        assert client.get(f"/api/audit/{enrolled.letter}").status_code == 200
    line.down = False
    time.later()
    guard(client).tend()
    assert mine.status(enrolled.store) == lane.Status("ok", "", 2)


@pytest.mark.parametrize("how", ["done", "cut after its seals"])
def test_a_renewal_beside_a_servers_first_question_refuses_no_request(
    enrolled: Filled, line: Line, server: Server, db_target: str, how: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    """The server read a refusal to tell the journal of, and the generation it would say it in
    ended first: it asks again, and the next generation has the refusal."""
    stopped_before_its_write(enrolled.store, enrolled.case)
    mine = enrolled.store.recovery
    assert mine is not None
    found = mine.follow()
    assert found is not None
    mine._keep_refused(enrolled.store, [{"operation": one.operation} for one in found.operations])
    put = lane.ErasureLane._put

    def then_ended(self: lane.ErasureLane, *given: Any) -> None:
        monkeypatch.setattr(lane.ErasureLane, "_put", put)
        if how == "done":
            assert mine._next(enrolled.store, found)
        else:
            mine._seal(found)
        put(self, *given)

    monkeypatch.setattr(lane.ErasureLane, "_put", then_ended)
    assert server(db_target).get(f"/api/audit/{enrolled.letter}").status_code == 200
    assert enrolled.case in live(enrolled.store)["input"]


def test_a_turns_old_answer_takes_the_place_of_no_newer_one(
    enrolled: Filled, server: Server, db_target: str, time: Time, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The thread asked before a request did, and is heard after it: what it was told then does
    not refuse a store found well since."""
    asking = guard(server(db_target))
    question = asking._question

    def then_a_request() -> lane.Status:
        monkeypatch.setattr(asking, "_question", question)
        time.later()
        assert asking.refusal() is None
        return lane.Status("erasures_unknown", "not_enrolled")

    monkeypatch.setattr(asking, "_question", then_a_request)
    asking.tend()
    assert asking.refusal() is None


def test_of_a_turn_and_a_request_that_ask_at_once_neither_is_believed_over_the_other(
    enrolled: Filled, server: Server, db_target: str, time: Time, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The request asked first and was told last: the turn's answer can be the older one, and it
    asks again."""
    asking = guard(server(db_target))
    question, beside = asking._question, threading.Event()
    turns: list[threading.Thread] = []

    def the_turns() -> lane.Status:
        beside.set()
        return lane.Status("erasures_unknown", "not_enrolled")

    def the_requests() -> lane.Status:
        time.later()
        monkeypatch.setattr(asking, "_question", the_turns)
        turns.append(threading.Thread(target=asking.tend))
        turns[0].start()  # it waits for the request's lock with its answer
        assert beside.wait(30)
        time.later()
        monkeypatch.setattr(asking, "_question", question)
        return question()

    monkeypatch.setattr(asking, "_question", the_requests)
    asking._status = None
    assert asking.refusal() is None
    turns[0].join(30)
    assert asking.code is None


def test_a_retention_run_on_a_restored_store_does_not_have_it_served(
    enrolled: Filled, line: Line, server: Server, db_target: str, tmp_path: Path, time: Time,
    capsys: pytest.CaptureFixture[str],
) -> None:  # fmt: skip
    """The schedule's own command, beside an engine that refuses: its erasures are the journal's
    last, and the store has them."""
    with _backups(db_target, tmp_path) as copies:
        by_hand("input")(enrolled)
        client = server(copies[0])
        refused(client, enrolled.case, PENDING)
        assert main(["phi", "purge", "--db", copies[0], "--days", "0", "--yes"]) == 0
        capsys.readouterr()
        time.later()
        refused(client, enrolled.case, PENDING)
        with encrypted_store(copies[0]) as restored:
            restored.recovery = line.lane()
            restored.recovery.recover(restored)
        time.later()
        assert client.get(f"/api/audit/{enrolled.case}").status_code == 200


def test_a_database_put_back_as_a_late_erasure_is_finished_is_refused(
    enrolled: Filled, line: Line, server: Server, db_target: str, tmp_path: Path, time: Time,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    """The item is erased, and the backup is back before the journal hears of it: what it is
    told names nothing that backup could have."""
    earlier = put_back(db_target, tmp_path)
    confirmation_lost(enrolled.store, line, enrolled.case)
    enrolled.store.close()
    monkeypatch.setattr(lane, "ERASE_PREPARED_S", -1)
    again = recovery_erasures.apply

    def then_put_back(*args: Any, **given: Any) -> Any:
        made = again(*args, **given)
        earlier()
        return made

    with monkeypatch.context() as patch:
        patch.setattr(recovery_erasures, "apply", then_put_back)
        client = server(db_target)
        said = client.get(f"/api/audit/{enrolled.case}")
    assert said.status_code == 503
    time.later(erasures.LACKING_S + 1)
    refused(client, enrolled.case, PENDING)
    with encrypted_store(db_target) as restored:
        restored.recovery = line.lane()
        assert restored.recovery.recover(restored).erased == 2
    time.later()
    assert client.get(f"/api/audit/{enrolled.case}").status_code == 200


def test_a_renewal_cut_beside_an_erasure_never_ended_refuses_no_request(
    enrolled: Filled, line: Line, server: Server, db_target: str, time: Time,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    """Asked for and never made: no restore was made, and the store lacks nothing. It has its
    time to end, sealed or not, and is then made by the server that goes on with the renewal."""
    client = server(db_target)
    assert client.get(f"/api/audit/{enrolled.letter}").status_code == 200
    stopped_before_its_write(enrolled.store, enrolled.case)
    mine = enrolled.store.recovery
    assert mine is not None
    found = mine.follow()
    assert found is not None
    mine._seal(found)
    for one in (client, server(db_target)):
        time.later()
        guard(one).tend()
        assert one.get(f"/api/audit/{enrolled.letter}").status_code == 200
        assert enrolled.case in live(enrolled.store)["input"]
    monkeypatch.setattr(lane, "ERASE_PREPARED_S", -1)
    time.later()
    guard(client).tend()
    assert client.get(f"/api/audit/{enrolled.letter}").status_code == 200
    assert enrolled.case not in live(enrolled.store)["input"]
    assert mine.status(enrolled.store) == lane.Status("ok", "", 2)


def test_a_journal_lost_with_a_store_it_never_marked_is_refused(
    enrolled: Filled, server: Server, db_target: str, tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    monkeypatch.setattr(lane, "configured", Line(tmp_path / "emptied").lane)
    with enrolled.store._db.unchained([]) as db:
        db.commit_with([Delete("settings", ("name",), ((lane.ENROLMENT,),))], "")
    refused(server(db_target), enrolled.case, UNKNOWN)


def test_a_custodian_that_stops_answering_stops_erasures_and_not_the_server(
    enrolled: Filled, line: Line, server: Server, db_target: str, time: Time
) -> None:
    client = server(db_target)
    line.down = True
    refused(client, enrolled.case, UNKNOWN)  # it never answered this server
    line.down = False
    time.later()
    assert client.get(f"/api/audit/{enrolled.case}").status_code == 200
    line.down = True
    time.later()
    guard(client).tend()
    assert client.get(f"/api/audit/{enrolled.case}").status_code == 200 and state(client) == "ok"
    said = client.post(f"/api/audit/{enrolled.case}/erase", json={"reason": "request"})
    assert said.status_code == 503 and "Nothing was erased" in said.text
    assert enrolled.case in live(enrolled.store)["input"]


@pytest.mark.parametrize("instead", [(404, b"404 page not found"), (200, b"<html></html>")])
def test_what_answers_in_the_custodians_place_stops_no_request(
    enrolled: Filled, line: Line, server: Server, db_target: str, time: Time,
    instead: tuple[int, bytes],
) -> None:  # fmt: skip
    """And the System view says that erasures are refused meanwhile."""
    client = server(db_target)

    def database() -> dict[str, Any]:
        checks = client.get("/api/system/checks").json()["checks"]
        (found,) = [one for one in checks if one["key"] == "database"]
        return dict(found)

    def journal() -> str:
        time.later()
        return str(client.get("/api/health/ready").json()["checks"]["journal"])

    assert client.get(f"/api/audit/{enrolled.case}").status_code == 200
    assert database()["state"] == "ok" and journal() == "ok"
    line.instead = instead
    time.later()
    guard(client).tend()
    assert client.get(f"/api/audit/{enrolled.case}").status_code == 200 and state(client) == "ok"
    said = database()
    assert said["state"] == "attention" and "every erasure is refused" in said["detail"]
    assert "does not answer" in said["detail"] and journal() == "unavailable"
    line.instead = None
    time.later()
    guard(client).tend()
    assert database()["state"] == "ok" and journal() == "ok"


def test_a_full_journal_is_said_while_the_store_is_served(
    enrolled: Filled,
    line: Line,
    server: Server,
    db_target: str,
    time: Time,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Every erasure is refused, and nothing else: readiness, the System view and the command say
    so, with the setting that helps, until a renewal has made room."""
    client = server(db_target)

    def says() -> tuple[str, str]:
        time.later()
        guard(client).tend()
        ready = client.get("/api/health/ready").json()
        checks = client.get("/api/system/checks").json()["checks"]
        (found,) = [one for one in checks if one["key"] == "database"]
        assert ready["status"] != "unready" and ready["checks"]["database"] == "ok"
        assert client.get(f"/api/audit/{enrolled.case}").status_code == 200
        return ready["checks"]["journal"], found["detail"]

    assert says()[0] == "ok"
    by_hand("note")(enrolled)
    with monkeypatch.context() as full:
        full.setattr(lane, "ROOM", journal.MAX_LANE_ENTRIES - 2)
        state, detail = says()
        assert state == "unavailable" and "MENDARI_RECOVERY_HORIZON_DAYS" in detail
        said = client.post(f"/api/audit/{enrolled.case}/erase", json={"reason": "request"})
        assert said.status_code == 503 and "Nothing was erased" in said.text
        capsys.readouterr()
        assert main(["recovery", "erasures", "--check", "--db", db_target]) == 0
        printed = capsys.readouterr()
        assert "recovery journal: ok (full)" in printed.out
        assert "MENDARI_RECOVERY_HORIZON_DAYS" in printed.err
    assert says()[0] == "ok"


def test_settings_taken_away_are_not_a_store_with_no_journal(
    enrolled: Filled, server: Server, db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(lane, "configured", lambda: None)
    refused(server(db_target), enrolled.case, UNKNOWN)


def test_the_tools_of_mcp_are_refused_too(
    enrolled: Filled, line: Line, db_target: str, tmp_path: Path, time: Time
) -> None:
    call = {
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "review_queue", "arguments": {}},
    }  # fmt: skip
    with _backups(db_target, tmp_path) as copies:
        by_hand("input")(enrolled)
        with encrypted_store(copies[0]) as restored:
            restored.recovery = line.lane()
            tools = McpServer(restored)
            said = tools.handle(call)
            assert said is not None and said["result"]["isError"] and PENDING in json.dumps(said)
            restored.recovery.recover(restored)
            time.later()
            said = tools.handle(call)
            assert said is not None and not said["result"].get("isError")


def test_the_servers_thread_asks_and_ends_with_it(
    enrolled: Filled, server: Server, db_target: str
) -> None:
    client = server(db_target)
    with client:
        thread = guard(client)._thread
        assert thread is not None and thread.name == erasures.THREAD
        assert client.get(f"/api/audit/{enrolled.case}").status_code == 200
    assert not thread.is_alive()


def test_the_upkeep_finishes_what_a_stopped_process_left(
    enrolled: Filled, line: Line, server: Server, db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An erasure asked for whose process stopped before its transaction: made by the server, and
    once its time to end has passed, before the server's first answer."""

    def stopped(*_: Any) -> None:
        raise OSError("synthetic")

    with monkeypatch.context() as cut:
        cut.setattr(type(enrolled.store), "_append_many", stopped)
        with pytest.raises(OSError):
            enrolled.store.erase_input(enrolled.case, erased_by="operator", reason="request")
    client = server(db_target)
    guard(client).tend()
    assert client.get(f"/api/audit/{enrolled.letter}").status_code == 200
    assert enrolled.case in live(enrolled.store)["input"]  # it has its time to end
    monkeypatch.setattr(lane, "ERASE_PREPARED_S", -1)
    with monkeypatch.context() as cut:  # the journal read, and gone before the erasure's end
        cut.setattr(lane.ErasureLane, "settle", unreachable)
        refused(server(db_target), enrolled.case, UNKNOWN)
    assert server(db_target).get(f"/api/audit/{enrolled.letter}").status_code == 200
    assert enrolled.case not in live(enrolled.store)["input"]


def test_a_first_question_still_unanswered_refuses_who_waits_for_it(
    enrolled: Filled, server: Server, db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    asking = guard(server(db_target))
    monkeypatch.setattr(erasures, "FIRST_WAIT_S", 0.01)
    with asking._lock:
        assert asking.refusal() == UNKNOWN
    assert asking.refusal() is None


def test_without_a_journal_nothing_is_in_front_of_a_request(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    encrypt_mode(monkeypatch)
    app = create_app(db_path=db_target)
    assert app.state.erasures is None
    assert not [
        one for one in app.user_middleware
        if getattr(one.kwargs.get("handle"), "__self__", None).__class__ is erasures.ErasureGuard
    ]  # fmt: skip
