# SPDX-License-Identifier: Apache-2.0
"""What `mendari.client` keeps of the engine's log and checks (ADR-0039, point 6; docs/spec/log.md
section 10.3; notes/plans/e5-log.md, phase 3):

- the state per origin (`LogHeads`, `~/.config/mendari/log-heads.json`): every sequence of the
  vectors' `client.json` gives, step by step, what the specification says, the state read back
  from the file before each step;
- against live engines, and a forked pair (two databases from one backup, both serving): a fork
  served to one client and exported for another (`fork`, both notes kept: `SplitView`); a head
  never exported (`stale_export`); a client kept on a fork past the exported size, given a head
  every 10 minutes while the export never passes it, told `stale_export` at the first export
  check more than `T` after the fork's first head; an honest export a minute behind, never told
  anything; a stolen retired key's introduction served by an engine (`fork` against the export's
  list, and its heads `missing_signature` to a client that holds the export's); a database rolled
  back past heads committed and not exported, integrated again after a restart (`fork` for a
  client that holds one of them);
- the pending receipt of an answer kept until its full one is checked against it, and the answer
  checked by its commitment;
- the trust entry from configuration only.

Every event, message and key is synthetic."""

from __future__ import annotations

import dataclasses
import json
import shutil
import time
from collections.abc import Iterator
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient

from mendari import log_format
from mendari.client import Client, LogCheckFailed, LogHeads, LogTrust, SplitView
from mendari.core.audit import AuditStore
from mendari.core.log import export as log_export
from mendari.core.log.integrator import Integrator
from mendari.server.app import create_app
from tests.conftest import message
from tests.support import log_cases
from tests.support.log_http import ACTIONS, REFILL, minis
from tests.support.log_tables import heads, put_back, taken, trusted
from tests.test_log_integrator import chained

KEY = bytes(range(32))
NEXT = bytes(range(32, 64))
THIEF = bytes(range(96, 128))
MINUTE = 60_000
T = log_format.EXPORT_EVERY_MS


# -- the state, over the vectors ------------------------------------------------------------------


@pytest.mark.parametrize("case", log_cases.vector("client")["cases"], ids=lambda case: case["name"])
def test_the_kept_state_gives_every_client_vector(tmp_path: Path, case: dict[str, Any]) -> None:
    entry = log_cases.entry_of(case["input"]["entry"])
    path = tmp_path / "log-heads.json"
    shown = []
    for step in case["input"]["steps"]:
        kept = LogHeads(path)  # read back from the file at every step
        proof = [log_cases.unb64(p) for p in step["proof"]]
        served = step.get("log_keys")
        log_keys = None if served is None else served.encode()
        if step["source"] == "engine":
            outcome = kept.head(
                entry,
                step["note"],
                step["clock"],
                proof=proof,
                log_keys=log_keys,
                newest=step["newest"],
            )
        elif step["source"] == "receipt":
            pending, own = log_cases.own_decision(step)
            outcome, _ = kept.receipt(
                entry,
                step["receipt"].encode(),
                step["clock"],
                proof=proof,
                log_keys=log_keys,
                pending=pending,
                answer=own,
            )
        else:
            assert log_keys is not None
            outcome = kept.export(entry, step["note"], log_keys, step["clock"], proof=proof)
        assert outcome.client == LogHeads(path).state(entry)  # what it keeps is what was said
        shown.append(log_cases.outcome_shown(outcome))
    assert shown == case["output"]["after"]


def test_the_state_file_is_its_owners_alone_and_holds_no_answer(tmp_path: Path) -> None:
    case = log_cases.vector("client")["cases"][0]
    entry = log_cases.entry_of(case["input"]["entry"])
    path = tmp_path / "mendari" / "log-heads.json"
    step = case["input"]["steps"][0]
    LogHeads(path).head(entry, step["note"], step["clock"], newest=True)
    assert path.stat().st_mode & 0o777 == 0o600
    held = json.loads(path.read_text())
    assert held["format"] == "mendari.client-log-heads/1"
    assert list(held["origins"]) == [entry.origin]


def test_the_state_is_kept_under_the_users_configuration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    assert LogHeads().path == tmp_path / ".config" / "mendari" / "log-heads.json"


# -- live engines --------------------------------------------------------------------------------


@dataclass
class Engine:
    """One engine over its own database: its app, its test client and its database."""

    target: str
    app: Any
    http: TestClient

    def store(self) -> AuditStore:
        return AuditStore(self.target)

    def events(self, count: int, *, key: bytes = KEY) -> None:
        """`count` events chained, integrated, and a head signed over them."""
        with self.store() as store:
            if count:
                chained(store, count)
            integrator = Integrator(store, key)
            while integrator.turn().more:
                pass

    def export(self, folder: Path) -> None:
        with self.store() as store:
            log_export.export(store, folder)


class Clock:
    """The clients' clock, set by the test: from now, as the heads the engines sign are."""

    def __init__(self) -> None:
        self.now = int(time.time() * 1000)

    def __call__(self) -> int:
        return self.now


@pytest.fixture
def engines(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, Any]]:
    """Two engines from one backup: A, and B on a copy of A's database, both serving."""
    monkeypatch.delenv("MENDARI_LOG_KEY", raising=False)  # each test turns its own integrator
    first = tmp_path / "a.db"
    with AuditStore(str(first)) as store:
        chained(store, 20)
        integrator = Integrator(store, KEY)
        while integrator.turn().more:
            pass
    second = tmp_path / "b.db"
    shutil.copyfile(first, second)
    agents = minis(tmp_path)
    with ExitStack() as stack:
        served = {}
        for name, path in (("a", first), ("b", second)):
            app = create_app(db_path=str(path), agents_paths=agents)
            http = stack.enter_context(TestClient(app))
            served[name] = Engine(str(path), app, http)
        yield served


class Served(httpx.BaseTransport):
    """An engine's test client as a transport of this httpx (Starlette's answers in its own)."""

    def __init__(self, http: TestClient):
        self.http = http

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        transport: Any = self.http._transport  # looked up at each call: a test may swap it
        served = transport.handle_request(request)
        served.read()
        return httpx.Response(served.status_code, headers=served.headers, content=served.content)


def client_of(
    engine: Engine, tmp_path: Path, clock: Clock, *, export: Path | str | None, name: str = "c"
) -> Client:
    entry = trusted(engine.target, KEY)
    return Client(
        "http://testserver",
        transport=Served(engine.http),
        log=LogTrust(entry, export=None if export is None else str(export)),
        log_state=tmp_path / f"{name}-log-heads.json",
        log_clock=clock,
    )


def test_a_fork_served_to_one_client_and_exported_for_another_is_found(
    engines: dict[str, Engine], tmp_path: Path
) -> None:
    a, b = engines["a"], engines["b"]
    a.events(5)
    b.events(5)  # the same size, another history
    folder = tmp_path / "b-export"
    b.export(folder)
    clock = Clock()
    on_a = client_of(a, tmp_path, clock, export=folder)
    kept = on_a.log_head()
    assert kept.size == 26
    with pytest.raises(SplitView) as split:
        on_a.check_export()
    evidence = split.value.evidence
    assert evidence is not None
    assert len(evidence.heads) == 2 and evidence.heads[1] == (folder / "checkpoint").read_text()
    assert log_cases.shows_two_histories(evidence, trusted(a.target, KEY))
    # From then on everything of that origin is `fork`, before any other check, until cleared.
    with pytest.raises(SplitView):
        on_a.log_head()
    # The client on B, whose export it is, is told nothing.
    on_b = client_of(b, tmp_path, clock, export=folder, name="b")
    on_b.log_head()
    assert on_b.check_export().verified


def test_a_head_never_exported_is_stale_after_t(engines: dict[str, Engine], tmp_path: Path) -> None:
    a = engines["a"]
    folder = tmp_path / "export"
    a.export(folder)  # 21 leaves
    a.events(3)
    clock = Clock()
    client = client_of(a, tmp_path, clock, export=folder)
    client.log_head()
    assert not client.check_export().verified  # 24 is not exported yet: not verified, not stale
    clock.now += T + 1
    with pytest.raises(LogCheckFailed) as stale:
        client.check_export()
    assert (stale.value.code, stale.value.at) == ("stale_export", 24)


def test_a_client_kept_on_a_fork_past_the_exported_size_is_told_within_t(
    engines: dict[str, Engine], tmp_path: Path
) -> None:
    """The export never passes the fork's start (A's, at 21), while B serves the client a head
    every 10 minutes: each replaces the last, and the first is what goes stale."""
    a, b = engines["a"], engines["b"]
    folder = tmp_path / "a-export"
    a.export(folder)
    clock = Clock()
    client = client_of(b, tmp_path, clock, export=folder)
    first_fork_head = None
    told = None
    for _ in range(12):
        b.events(1)
        head = client.log_head()
        if first_fork_head is None:
            first_fork_head = (head.size, clock.now)
        try:
            client.check_export()
        except LogCheckFailed as failed:
            told = (failed.code, failed.at, clock.now)
            break
        clock.now += 10 * MINUTE
    assert first_fork_head is not None and told is not None
    code, at, when = told
    assert (code, at) == ("stale_export", first_fork_head[0])
    assert T < when - first_fork_head[1] <= T + 10 * MINUTE


def test_an_honest_export_a_minute_behind_tells_nothing(
    engines: dict[str, Engine], tmp_path: Path
) -> None:
    a = engines["a"]
    folder = tmp_path / "export"
    clock = Clock()
    client = client_of(a, tmp_path, clock, export=folder)
    a.export(folder)
    for _ in range(90):  # an hour and a half of heads, a minute apart
        a.events(1)
        client.log_head()
        clock.now += MINUTE
        result = client.check_export()  # the export is a minute behind: compared, never stale
        assert result.code is None
        a.export(folder)
    assert client.check_export().verified


def test_a_stolen_retired_keys_introduction_is_refused(
    engines: dict[str, Engine], tmp_path: Path
) -> None:
    """A rotates its key; B, a copy from before it, is signed by a thief of the retired key, who
    introduces a key of their own against the same entry."""
    a, b = engines["a"], engines["b"]
    clock = Clock()
    before = client_of(a, tmp_path, clock, export=None, name="before")
    before.log_head()  # its last head predates the rotation
    with a.store() as store:
        chained(store, 2)
        assert Integrator(store, KEY, NEXT).turn(introduce=True).introduced
    with b.store() as store:
        chained(store, 2)
        assert Integrator(store, KEY, THIEF).turn(introduce=True).introduced
    folder = tmp_path / "a-export"
    a.export(folder)
    # A client that takes B's list of keys first: the export's is another history of lists.
    served = client_of(b, tmp_path, clock, export=folder, name="before")
    served.log_head()  # B's list taken with its head
    with pytest.raises(SplitView) as split:
        served.check_export()
    assert split.value.evidence is not None and len(split.value.evidence.lists) == 2
    # A client that holds the export's list: B's heads are signed by no key it accepts.
    holder = client_of(b, tmp_path, clock, export=folder, name="holder")
    holder_on_a = client_of(a, tmp_path, clock, export=folder, name="holder")
    holder_on_a.check_export()
    with pytest.raises(LogCheckFailed) as unsigned:
        holder.log_head(keys=False)
    assert unsigned.value.code == "missing_signature"


def test_a_database_rolled_back_past_heads_not_exported_is_a_fork(
    engines: dict[str, Engine], tmp_path: Path
) -> None:
    a = engines["a"]
    folder = tmp_path / "export"
    a.export(folder)
    early = taken(a.target)
    a.events(4)
    clock = Clock()
    client = client_of(a, tmp_path, clock, export=folder)
    held = client.log_head()
    assert held.size == 25 and heads(a.target)[-1].size == 25
    put_back(a.target, early)  # past the head the client holds, never exported
    a.events(4)  # an integrator started anew: the same events, other leaves
    with pytest.raises(SplitView) as split:
        client.log_head()
    evidence = split.value.evidence
    assert evidence is not None and evidence.heads[0] != evidence.heads[1]


# -- receipts ------------------------------------------------------------------------------------


def test_a_pending_receipt_is_kept_until_its_full_one_is_checked(
    engines: dict[str, Engine], tmp_path: Path
) -> None:
    a = engines["a"]
    clock = Clock()
    client = client_of(a, tmp_path, clock, export=None)
    case = message(REFILL)
    answer = client.decide(ACTIONS, case)
    decision_id = answer.body["id"]
    assert answer.body["receipt"]["status"] == "pending"
    state = tmp_path / "c-log-heads.json"
    assert decision_id in state.read_text()
    assert "lisinopril" not in state.read_text()  # the answer is kept as its commitment
    assert client.log_receipt(decision_id) is None  # 202: still pending, still kept
    assert decision_id in state.read_text()
    a.events(0)
    full = client.log_receipt(decision_id)
    assert full is not None and full["index"] > 0
    assert decision_id not in state.read_text()  # checked against it, then dropped


def test_a_full_receipt_that_is_not_the_pending_ones_is_refused_and_the_pending_one_kept(
    engines: dict[str, Engine], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    a = engines["a"]
    clock = Clock()
    client = client_of(a, tmp_path, clock, export=None)
    first = client.decide(ACTIONS, message(REFILL))
    other = client.decide(ACTIONS, message("Please refill my lisinopril again."))
    a.events(0)
    served = a.http.get(f"/api/log/receipts/{other.body['id']}").json()
    route = f"/api/log/receipts/{first.body['id']}"
    transport: Any = a.http._transport  # Starlette's, typed on its own httpx
    original = transport.handle_request

    def swapped(request: Any) -> Any:
        if request.url.path == route:
            return httpx.Response(200, json=served)
        return original(request)

    monkeypatch.setattr(transport, "handle_request", swapped)
    with pytest.raises(LogCheckFailed) as refused:
        client.log_receipt(first.body["id"])
    assert refused.value.code == "event_hash"
    assert first.body["id"] in (tmp_path / "c-log-heads.json").read_text()


def test_a_full_receipt_in_the_answer_is_checked_against_the_answer(
    engines: dict[str, Engine], tmp_path: Path
) -> None:
    """Asked with `Prefer: wait` where a head covers the leaf in time: checked at once, by the
    bytes received and the salt, and nothing is kept."""
    a = engines["a"]
    client = client_of(a, tmp_path, Clock(), export=None)
    answer = client.decide(ACTIONS, message(REFILL))
    a.events(0)
    full = a.http.get(answer.body["receipt"]["url"]).json()
    checked = client.check_answer(answer, receipt=full)
    assert checked.leaf.subject == answer.body["id"]
    tampered = json.loads(answer.content)
    tampered["confidence"] = 0.5 if tampered.get("confidence") != 0.5 else 0.25
    altered = dataclasses.replace(answer, content=json.dumps(tampered).encode())
    with pytest.raises(LogCheckFailed) as refused:
        client.check_answer(altered, receipt=full)
    assert refused.value.code == "answer"


# -- the trust entry ------------------------------------------------------------------------------


def test_the_trust_entry_is_configuration_never_the_engines(
    engines: dict[str, Engine], tmp_path: Path
) -> None:
    a = engines["a"]
    plain = Client("http://testserver", transport=Served(a.http))
    with pytest.raises(LogCheckFailed) as unset:
        plain.log_head()
    assert unset.value.code == "no_trust_entry"
    # An entry of another key: the engine's heads verify by no key it trusts.
    other = log_format.public_of(
        trusted(a.target, KEY).origin, Ed25519PrivateKey.from_private_bytes(NEXT)
    )
    entry = log_format.trust_entry(
        other.name, log_format.ENGINE_LOG, 1, [log_format.key_text(other)]
    )
    wrong = Client(
        "http://testserver",
        transport=Served(a.http),
        log=LogTrust(entry),
        log_state=tmp_path / "wrong.json",
    )
    with pytest.raises(LogCheckFailed) as refused:
        wrong.log_head()
    # The engine's key document starts from another key (`keys`), or its heads verify by none.
    assert refused.value.code in ("keys", "missing_signature", "signature")


def test_an_export_is_read_from_its_url_checkpoint_first(
    engines: dict[str, Engine], tmp_path: Path
) -> None:
    """A site's published export, over HTTP: `checkpoint`, then `log-keys.json` (which only grows,
    and is written before the checkpoint it covers: what one snapshot would give)."""
    a = engines["a"]
    folder = tmp_path / "export"
    a.export(folder)
    asked: list[str] = []

    def published(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.path)
        found = folder / request.url.path.removeprefix("/log/")
        if not found.is_file():
            return httpx.Response(404)
        return httpx.Response(200, content=found.read_bytes())

    clock = Clock()
    client = Client(
        "http://testserver",
        transport=Served(a.http),
        log=LogTrust(trusted(a.target, KEY), export="https://backups.example.org/log/"),
        log_state=tmp_path / "url.json",
        log_clock=clock,
        export_transport=httpx.MockTransport(published),
    )
    client.log_head()
    assert client.check_export().verified
    assert asked == ["/log/checkpoint", "/log/log-keys.json"]
