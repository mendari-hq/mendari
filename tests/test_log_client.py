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
from tests.support.log_tables import direct, heads, notes, put_back, taken, trusted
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


# -- the re-check of phase 3 -----------------------------------------------------------------------


def swapped_answers(
    engine: Engine, monkeypatch: pytest.MonkeyPatch, change: Any, *, ending: str = "/decide"
) -> None:
    """The engine's answers to the routes ending in `ending`, changed by `change` (their JSON)."""
    transport: Any = engine.http._transport  # Starlette's, typed on its own httpx
    original = transport.handle_request

    def swapped(request: Any) -> Any:
        served = original(request)
        if not request.url.path.endswith(ending):
            return served
        served.read()
        return httpx.Response(served.status_code, json=change(json.loads(served.content)))

    monkeypatch.setattr(transport, "handle_request", swapped)


def test_another_entry_for_a_log_in_the_same_file_leaves_its_state_alone(
    engines: dict[str, Engine], tmp_path: Path
) -> None:
    """A second tool on the machine configured with another entry for the same log (a wrong
    `from`, a later one) is refused, and changes nothing: the first's evidence of a fork stays."""
    a, b = engines["a"], engines["b"]
    a.events(5)
    b.events(5)
    folder = tmp_path / "b-export"
    b.export(folder)
    clock = Clock()
    on_a = client_of(a, tmp_path, clock, export=folder)
    on_a.log_head()
    with pytest.raises(SplitView):
        on_a.check_export()
    state = tmp_path / "c-log-heads.json"
    held = state.read_bytes()
    entry = trusted(a.target, KEY)
    keys = [log_format.key_text(key) for key in entry.keys]
    later = log_format.trust_entry(entry.origin, entry.kind, 2, keys)
    second = Client(
        "http://testserver",
        transport=Served(a.http),
        log=LogTrust(later),
        log_state=state,
        log_clock=clock,
    )
    with pytest.raises(LogCheckFailed) as refused:
        second.log_head()
    assert refused.value.code == "another_entry"
    with pytest.raises(LogCheckFailed):
        second.log_heads.state(later)
    answer = second.decide(ACTIONS, message(REFILL))
    assert answer.status == 200 and answer.log_failure is not None
    assert answer.log_failure.code == "another_entry"
    assert state.read_bytes() == held
    with pytest.raises(SplitView):
        on_a.log_head()


def test_a_full_receipt_of_another_decision_is_refused_with_no_pending_one_kept(
    engines: dict[str, Engine], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A client that holds no pending receipt for the decision (another process made it) still
    holds the receipt to the decision it asked for, before its head is kept."""
    a = engines["a"]
    clock = Clock()
    maker = client_of(a, tmp_path, clock, export=None, name="maker")
    first = maker.decide(ACTIONS, message(REFILL))
    other = maker.decide(ACTIONS, message("Please refill my lisinopril again."))
    a.events(0)
    served = a.http.get(f"/api/log/receipts/{other.body['id']}").json()
    swapped_answers(a, monkeypatch, lambda _: served, ending=f"/receipts/{first.body['id']}")
    reader = client_of(a, tmp_path, clock, export=None, name="reader")
    entry = trusted(a.target, KEY)
    before = reader.log_heads.state(entry)
    with pytest.raises(LogCheckFailed) as refused:
        reader.log_receipt(first.body["id"])
    assert refused.value.code == "event_hash"
    assert reader.log_heads.state(entry) == before


@pytest.mark.parametrize(("member", "code"), [("subject", "event_hash"), ("origin", "origin")])
def test_a_pending_receipt_of_another_decision_or_log_is_not_kept_and_the_answer_is_given(
    engines: dict[str, Engine],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    member: str,
    code: str,
) -> None:
    a = engines["a"]
    client = client_of(a, tmp_path, Clock(), export=None)
    entry = trusted(a.target, KEY)
    other = client.decide(ACTIONS, message("Please refill my lisinopril again."))
    other_id = other.body["id"]
    kept = client.log_heads.pending(entry, other_id)
    assert kept is not None
    named = {"subject": other_id, "origin": "elsewhere.example/mendari/log"}[member]

    def renamed(body: dict[str, Any]) -> dict[str, Any]:
        body["receipt"][member] = named
        return body

    swapped_answers(a, monkeypatch, renamed)
    answer = client.decide(ACTIONS, message(REFILL))
    assert answer.status == 200 and isinstance(answer.body["id"], str)
    assert answer.log_failure is not None and answer.log_failure.code == code
    assert client.log_heads.pending(entry, other_id) == kept  # nothing filed over it
    assert client.log_heads.pending(entry, answer.body["id"]) is None


def test_a_replay_keeps_the_first_answers_commitment(
    engines: dict[str, Engine], tmp_path: Path
) -> None:
    """A replay's pending receipt carries no salt (spec 9.3): it never erases the commitment the
    first answer gave."""
    a = engines["a"]
    client = client_of(a, tmp_path, Clock(), export=None)
    entry = trusted(a.target, KEY)
    first = client.decide(ACTIONS, message(REFILL), key="probe-key-0001")
    kept = client.log_heads.pending(entry, first.body["id"])
    assert kept is not None and kept.answer_sha256 is not None
    again = client.decide(ACTIONS, message(REFILL), key="probe-key-0001")
    assert again.replayed and again.log_failure is None
    assert client.log_heads.pending(entry, first.body["id"]) == kept


@pytest.mark.parametrize("broken", ["corrupt", "pending", "read_only", "locked"])
def test_an_answer_the_engine_recorded_is_given_whatever_the_state_file(
    engines: dict[str, Engine], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, broken: str
) -> None:
    """The log's bookkeeping runs after the engine recorded the decision: what goes wrong in it is
    said on the answer (`log_failure`), never raised in place of an answer that was recorded."""
    from mendari.client import _logs

    a = engines["a"]
    entry = trusted(a.target, KEY)
    state = tmp_path / "c-log-heads.json"
    locked = None
    if broken == "corrupt":
        state.write_text("{not json")
    elif broken == "pending":  # a document in its form but for its pending receipts
        LogHeads(state).head(entry, notes(a.target)[-1], Clock()(), newest=True)
        held = json.loads(state.read_text())
        held["origins"][entry.origin]["pending"] = []
        state.write_text(json.dumps(held))
    elif broken == "read_only":
        state = tmp_path / "ro" / "sub" / "log-heads.json"
        (tmp_path / "ro").mkdir(mode=0o500)
    else:
        import fcntl

        monkeypatch.setattr(_logs, "LOCK_WAIT_S", 0.2)
        locked = open(tmp_path / ".c-log-heads.json.lock", "w")  # noqa: SIM115
        fcntl.flock(locked, fcntl.LOCK_EX)
    try:
        client = Client(
            "http://testserver",
            transport=Served(a.http),
            log=LogTrust(entry),
            log_state=state,
            log_clock=Clock(),
        )
        started = time.monotonic()
        answer = client.decide(ACTIONS, message(REFILL))
        assert time.monotonic() - started < 30
        assert answer.status == 200 and isinstance(answer.body["id"], str)
        assert answer.log_failure is not None and answer.log_failure.code == "state"
        if broken == "pending":
            a.events(0)
        with pytest.raises(LogCheckFailed) as refused:
            client.log_receipt(answer.body["id"]) if broken == "pending" else client.log_head()
        assert refused.value.code == "state"
    finally:
        if locked is not None:
            locked.close()
        if (tmp_path / "ro").exists():
            (tmp_path / "ro").chmod(0o700)
    with direct(a.target) as db:
        assert db.all("SELECT COUNT(*) FROM decisions")[0][0] == 1  # recorded once, and given


def test_the_pending_receipts_kept_are_bounded_and_those_dropped_counted(
    engines: dict[str, Engine], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mendari.client import _logs

    monkeypatch.setattr(_logs, "MAX_PENDING", 3)
    a = engines["a"]
    client = client_of(a, tmp_path, Clock(), export=None)
    entry = trusted(a.target, KEY)
    made = [client.decide(ACTIONS, message(f"refill {n}: lisinopril")).body["id"] for n in range(5)]
    kept = [ids for ids in made if client.log_heads.pending(entry, ids) is not None]
    assert kept == made[2:]
    held = json.loads((tmp_path / "c-log-heads.json").read_text())
    assert held["origins"][entry.origin]["dropped"] == 2


def test_with_no_export_configured_two_heads_wait_for_one_at_most(
    engines: dict[str, Engine], tmp_path: Path
) -> None:
    """With no export to check, the heads that wait for one are the first and the newest: once
    an export is configured, the first still goes stale, and a fork past it within `T`."""
    a = engines["a"]
    clock = Clock()
    client = client_of(a, tmp_path, clock, export=None)
    entry = trusted(a.target, KEY)
    sizes = []
    for _ in range(5):
        a.events(1)
        sizes.append(client.log_head().size)
        clock.now += MINUTE
    waiting = client.log_heads.state(entry).uncovered
    assert [size for size, _ in waiting] == [sizes[0], sizes[-1]]


class Endless(httpx.SyncByteStream):
    """An export host that sends without end: what it sent is counted."""

    def __init__(self) -> None:
        self.sent = 0

    def __iter__(self) -> Iterator[bytes]:
        while self.sent < 64 * 1024 * 1024:
            self.sent += 64 * 1024
            yield b"x" * (64 * 1024)


def test_an_export_is_read_no_further_than_its_caps(
    engines: dict[str, Engine], tmp_path: Path
) -> None:
    a = engines["a"]
    streams: list[Endless] = []

    def endless(request: httpx.Request) -> httpx.Response:
        streams.append(Endless())
        return httpx.Response(200, stream=streams[-1])

    client = Client(
        "http://testserver",
        transport=Served(a.http),
        log=LogTrust(trusted(a.target, KEY), export="https://backups.example.org/log/"),
        log_state=tmp_path / "url.json",
        log_clock=Clock(),
        export_transport=httpx.MockTransport(endless),
    )
    with pytest.raises(LogCheckFailed) as refused:
        client.check_export()
    assert refused.value.code == "too_large"
    assert len(streams) == 1 and streams[0].sent <= log_format.MAX_NOTE_BYTES + 64 * 1024
    # From a folder: a file past its cap is not read whole either.
    folder = tmp_path / "big"
    folder.mkdir()
    (folder / "checkpoint").write_bytes(b"x" * (log_format.MAX_NOTE_BYTES + 1))
    (folder / "log-keys.json").write_bytes(b"{}")
    local = client_of(a, tmp_path, Clock(), export=folder, name="local")
    with pytest.raises(LogCheckFailed) as big:
        local.check_export()
    assert big.value.code == "too_large"
    # An export is read from a folder or over HTTPS only.
    with pytest.raises(ValueError, match="https"):
        LogTrust(trusted(a.target, KEY), export="http://backups.example.org/log/")


# -- the focused re-check of phase 3's fixes ----------------------------------------------------


@pytest.mark.parametrize(
    ("how", "code"),
    [
        ("origin", "origin"),
        ("subject", "event_hash"),
        ("no_receipt", "malformed"),
        ("not_pending", "malformed"),
        ("not_a_receipt", "malformed"),
    ],
)
def test_a_refused_pending_receipt_refuses_its_decisions_later_checks(
    engines: dict[str, Engine],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    how: str,
    code: str,
) -> None:
    """An engine that mangles an answer's pending receipt (or leaves it out) does not have that
    decision checked later without it: the refusal is said on the answer and kept, and
    `log_receipt` and `check_answer` for the decision refuse with it."""
    a = engines["a"]
    client = client_of(a, tmp_path, Clock(), export=None)
    entry = trusted(a.target, KEY)

    def mangled(body: dict[str, Any]) -> dict[str, Any]:
        if how == "origin":
            body["receipt"]["origin"] = "elsewhere.example/log"
        elif how == "subject":
            body["receipt"]["subject"] = "not-this-one"
        elif how == "no_receipt":
            del body["receipt"]
        elif how == "not_pending":
            body["receipt"]["status"] = "included"
        else:
            body["receipt"] = "a receipt"
        return body

    swapped_answers(a, monkeypatch, mangled)
    answer = client.decide(ACTIONS, message(REFILL))
    monkeypatch.undo()
    assert answer.status == 200 and isinstance(answer.body["id"], str)
    assert answer.log_failure is not None and answer.log_failure.code == code
    assert client.log_heads.pending(entry, answer.body["id"]) is None
    a.events(0)
    with pytest.raises(LogCheckFailed) as later:
        client.log_receipt(answer.body["id"])
    assert later.value.code == code
    full = a.http.get(f"/api/log/receipts/{answer.body['id']}").json()
    with pytest.raises(LogCheckFailed) as checked:
        client.check_answer(answer, receipt=full)
    assert checked.value.code == code


def test_a_replay_that_carries_the_full_receipt_is_checked_against_the_pending_one(
    engines: dict[str, Engine], tmp_path: Path
) -> None:
    """A replay answered once a head covers the decision carries its full receipt: checked at
    once against the pending one kept (and its commitment), which is then no longer kept."""
    a = engines["a"]
    client = client_of(a, tmp_path, Clock(), export=None)
    entry = trusted(a.target, KEY)
    first = client.decide(ACTIONS, message(REFILL), key="probe-key-0002")
    assert client.log_heads.pending(entry, first.body["id"]) is not None
    a.events(0)
    again = client.decide(ACTIONS, message(REFILL), key="probe-key-0002")
    assert again.replayed and "status" not in again.body["receipt"]
    assert again.log_failure is None
    assert client.log_heads.pending(entry, first.body["id"]) is None


def test_a_wrong_entry_first_claims_nothing_and_the_right_one_works(
    engines: dict[str, Engine], tmp_path: Path
) -> None:
    """A tool configured with a wrong entry that runs first writes nothing for the log, neither
    from a failed step nor from `decide`: the correctly configured client on the same file then
    works."""
    a = engines["a"]
    state = tmp_path / "shared.json"
    wrong = trusted(a.target, THIEF)
    bad = Client(
        "http://testserver",
        transport=Served(a.http),
        log=LogTrust(wrong),
        log_state=state,
        log_clock=Clock(),
    )
    with pytest.raises(LogCheckFailed):
        bad.log_head()
    answer = bad.decide(ACTIONS, message(REFILL))
    assert answer.status == 200 and answer.log_failure is not None
    assert answer.log_failure.code in ("keys", "missing_signature", "signature")
    assert not state.exists() or wrong.origin not in json.loads(state.read_text())["origins"]
    good = Client(
        "http://testserver",
        transport=Served(a.http),
        log=LogTrust(trusted(a.target, KEY)),
        log_state=state,
        log_clock=Clock(),
    )
    good.log_head()
    kept = good.decide(ACTIONS, message("Please refill my lisinopril again."))
    assert kept.log_failure is None
    assert good.log_heads.pending(trusted(a.target, KEY), kept.body["id"]) is not None


def test_a_dropped_pending_receipt_is_said_and_its_decision_refused_later(
    engines: dict[str, Engine], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mendari.client import _logs

    monkeypatch.setattr(_logs, "MAX_PENDING", 1)
    a = engines["a"]
    client = client_of(a, tmp_path, Clock(), export=None)
    entry = trusted(a.target, KEY)
    first = client.decide(ACTIONS, message(REFILL))
    assert first.log_failure is None and first.log_dropped == ()
    second = client.decide(ACTIONS, message("Please refill my lisinopril again."))
    assert second.log_failure is None and second.log_dropped == (first.body["id"],)
    assert client.log_heads.dropped(entry) == 1
    a.events(0)
    with pytest.raises(LogCheckFailed) as unchecked:
        client.log_receipt(first.body["id"])
    assert unchecked.value.code == "dropped"
    assert client.log_receipt(second.body["id"]) is not None


def test_a_decide_after_a_fork_is_told_of_it(engines: dict[str, Engine], tmp_path: Path) -> None:
    """A process that only decides, on a file whose log holds the evidence of a fork another
    process found, is told on every answer, and nothing more is kept for that log."""
    a, b = engines["a"], engines["b"]
    a.events(5)
    b.events(5)
    folder = tmp_path / "b-export"
    b.export(folder)
    client = client_of(a, tmp_path, Clock(), export=folder)
    client.log_head()
    with pytest.raises(SplitView):
        client.check_export()
    other = client_of(a, tmp_path, Clock(), export=None)  # the same file, another process
    answer = other.decide(ACTIONS, message(REFILL))
    assert answer.status == 200 and isinstance(answer.log_failure, SplitView)
    assert answer.log_failure.evidence is not None
    assert other.log_heads.pending(trusted(a.target, KEY), answer.body["id"]) is None


class Trickle(httpx.SyncByteStream):
    """A host that sends a byte at a time, each as the clock says another second has passed."""

    def __init__(self, clock: list[float]) -> None:
        self.clock = clock
        self.sent = 0

    def __iter__(self) -> Iterator[bytes]:
        while self.sent < 64 * 1024:
            self.clock[0] += 1.0
            self.sent += 1
            yield b" "


@pytest.mark.parametrize("route", ["/api/log/head", "/api/log/keys", "export"])
def test_a_log_read_byte_by_byte_is_cut_off_at_the_clients_timeout(
    engines: dict[str, Engine], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    from mendari.client import _client

    clock = [0.0]
    monkeypatch.setattr(_client, "_monotonic", lambda: clock[0])
    a = engines["a"]
    served = Served(a.http)
    streams: list[Trickle] = []

    def trickled(request: httpx.Request) -> httpx.Response:
        if route == "export" or request.url.path == route:
            streams.append(Trickle(clock))
            return httpx.Response(200, stream=streams[-1])
        return served.handle_request(request)

    client = Client(
        "http://testserver",
        transport=httpx.MockTransport(trickled),
        log=LogTrust(trusted(a.target, KEY), export="https://backups.example.org/log/"),
        log_state=tmp_path / "slow.json",
        log_clock=Clock(),
        timeout_s=30,
        export_transport=httpx.MockTransport(trickled),
    )
    with pytest.raises(LogCheckFailed) as slow:
        client.check_export() if route == "export" else client.log_head()
    assert slow.value.code == "too_slow"
    assert len(streams) == 1 and streams[0].sent <= 32


class Flood(httpx.SyncByteStream):
    """A host that sends without end: what it sent is counted."""

    def __init__(self) -> None:
        self.sent = 0

    def __iter__(self) -> Iterator[bytes]:
        while self.sent < 64 * 1024 * 1024:
            self.sent += 64 * 1024
            yield b" " * (64 * 1024)


@pytest.mark.parametrize(
    ("route", "cap"),
    [
        ("/api/log/head", log_format.MAX_HEAD_LINE_BYTES),
        ("/api/log/keys", log_format.MAX_KEYS_BYTES),
        ("/api/log/receipts/", log_format.MAX_RECEIPT_BYTES),
        ("/api/log/proof/consistency", log_format.MAX_RECEIPT_BYTES),
    ],
)
def test_the_engines_log_routes_are_read_no_further_than_their_caps(
    engines: dict[str, Engine], tmp_path: Path, route: str, cap: int
) -> None:
    a = engines["a"]
    served = Served(a.http)
    streams: list[Flood] = []

    def flooded(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith(route):
            streams.append(Flood())
            return httpx.Response(200, stream=streams[-1])
        return served.handle_request(request)

    client = Client(
        "http://testserver",
        transport=httpx.MockTransport(flooded),
        log=LogTrust(trusted(a.target, KEY)),
        log_state=tmp_path / "flood.json",
        log_clock=Clock(),
    )
    if route == "/api/log/receipts/":
        answer = client.decide(ACTIONS, message(REFILL))
        a.events(0)
        with pytest.raises(LogCheckFailed) as refused:
            client.log_receipt(answer.body["id"])
        assert refused.value.code == "too_large"
    elif route == "/api/log/proof/consistency":
        client.log_head()
        a.events(3)
        with pytest.raises(LogCheckFailed) as refused:  # no proof read: not shown consistent
            client.log_head()
        assert refused.value.code == "consistency"
    else:
        with pytest.raises(LogCheckFailed) as refused:
            client.log_head()
        assert refused.value.code == "too_large"
    assert len(streams) == 1 and streams[0].sent <= cap + 64 * 1024


@pytest.mark.parametrize("step", ["head", "export"])
def test_two_clients_on_one_file_never_check_a_head_against_a_proof_for_another(
    engines: dict[str, Engine], tmp_path: Path, step: str
) -> None:
    """Another client of the file keeps a newer head between this one's proof and its step: the
    step sees the head it was asked against moved, and asks again, so an honest engine is never
    refused `consistency` nor `rolled_back`."""
    a = engines["a"]
    folder = tmp_path / "export"
    clock = Clock()
    one = client_of(a, tmp_path, clock, export=folder, name="shared")
    two = client_of(a, tmp_path, clock, export=folder, name="shared")
    a.events(2)
    one.log_head()
    a.events(3)
    a.export(folder)
    original = two._proof
    raced: list[int] = []

    def racing(kept: Any, size: int) -> list[bytes]:
        proof = original(kept, size)  # for the head `two` read before
        if not raced:
            a.events(2)
            raced.append(one.log_head().size)  # the other client keeps a newer one meanwhile
        return proof

    two._proof = racing  # type: ignore[method-assign]
    if step == "head":
        assert two.log_head().size == raced[0]
    else:
        two.check_export()
    assert raced


def test_an_engine_that_serves_no_head_yet_has_nothing_kept_and_says_so(
    engines: dict[str, Engine], tmp_path: Path
) -> None:
    """Before the log's first head (or where its head is no JSON of one), nothing is kept under
    the entry: the answer says why (`no_head`, `malformed`), and the file holds nothing."""
    a = engines["a"]
    served = Served(a.http)
    head: list[httpx.Response] = [httpx.Response(404, json={"detail": "no head is signed yet"})]

    def headless(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/log/head":
            return head[0]
        return served.handle_request(request)

    client = Client(
        "http://testserver",
        transport=httpx.MockTransport(headless),
        log=LogTrust(trusted(a.target, KEY)),
        log_state=tmp_path / "headless.json",
        log_clock=Clock(),
    )
    answer = client.decide(ACTIONS, message(REFILL))
    assert answer.status == 200 and answer.log_failure is not None
    assert answer.log_failure.code == "no_head"
    assert not (tmp_path / "headless.json").exists()
    head[0] = httpx.Response(200, content=b"not json")
    with pytest.raises(LogCheckFailed) as malformed:
        client.log_head()
    assert malformed.value.code == "malformed"


def test_a_step_whose_head_moves_at_every_try_ends(
    engines: dict[str, Engine], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mendari.client import _logs

    a = engines["a"]
    client = client_of(a, tmp_path, Clock(), export=None)

    def moved(*_: Any, **__: Any) -> Any:
        raise _logs.Moved()

    monkeypatch.setattr(client.log_heads, "head", moved)
    with pytest.raises(LogCheckFailed) as tries:
        client.log_head()
    assert tries.value.code == "state" and "5 tries" in str(tries.value)


def test_unchecked_decisions_not_in_their_form_are_state(
    engines: dict[str, Engine], tmp_path: Path
) -> None:
    a = engines["a"]
    client = client_of(a, tmp_path, Clock(), export=None)
    entry = trusted(a.target, KEY)
    answer = client.decide(ACTIONS, message(REFILL))
    state = tmp_path / "c-log-heads.json"
    held = json.loads(state.read_text())
    held["origins"][entry.origin]["unchecked"] = {answer.body["id"]: 7}
    held["origins"][entry.origin]["dropped"] = "many"
    state.write_text(json.dumps(held))
    assert client.log_heads.dropped(entry) == 0
    a.events(0)
    with pytest.raises(LogCheckFailed) as unusable:
        client.log_receipt(answer.body["id"])
    assert unusable.value.code == "state"
    held["origins"][entry.origin]["unchecked"] = []
    state.write_text(json.dumps(held))
    with pytest.raises(LogCheckFailed) as unusable:
        client.log_heads.refuse(entry, "another", "origin")
    assert unusable.value.code == "state"
