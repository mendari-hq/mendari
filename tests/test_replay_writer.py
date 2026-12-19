# SPDX-License-Identifier: Apache-2.0
"""The first writer of `mendari-engine/6` (notes/plans/e6-engine-6.md, batch 4; ADR-0040): each
decision a store records keeps, in its own chained record, the replay member of the attempt that
committed (`policy_replay`, record `mendari.decision-record/2`), or a closed code that says it
could not. No error in capture loses or changes a paid decision: the record keeps `bounds`, and
the counter and the log line say why, by one closed cause, never by an exception's words."""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from mendari import AuditStore, Decision, __version__, load_agent
from mendari.core import clock, replay, replay_arithmetic, replay_capture, replay_wire, telemetry
from mendari.core.audit import _schema
from mendari.core.canonical import canonical
from mendari.core.decision import DecisionResult
from mendari.errors import StoreBusy
from mendari.evals.harness import load_dataset
from tests.conftest import DEMO_AGENT_DIR, message
from tests.support.confidence_agents import REFILL as TRIAGE_REFILL
from tests.support.otel_capture import Capture
from tests.support.released import postgres
from tests.support.replay_demo import projection
from tests.test_held_texts import MODES, writing
from tests.test_provider_accounting import reply
from tests.test_stops_moved import LETTER, REFILL, RUDE

BOUNDS = canonical({"format": replay_wire.FORMAT, "branch": "unavailable", "code": "bounds"})
NO_BASIS = canonical({"format": replay_wire.FORMAT, "branch": "unavailable", "code": "no_basis"})
CANARY = "PRIVATE-CANARY-7f3a"


def stored(store: AuditStore, decision_id: str) -> tuple[str, dict[str, Any]]:
    """A decision's record as the database keeps it: its text, and what it holds."""
    with store._db.snapshot() as db:
        row = db.one("SELECT record FROM decisions WHERE id = ?", (decision_id,))
    assert row is not None
    return str(row["record"]), json.loads(row["record"])


def member_of(store: AuditStore, decision_id: str) -> bytes:
    """The member's bytes as they stand in the stored record's text."""
    text, record = stored(store, decision_id)
    raw = canonical(record["policy_replay"])
    assert f'"policy_replay":{raw}' in text
    return raw.encode()


def scanned(store: AuditStore) -> tuple[dict[str, Any], list[Any]]:
    rows: list[Any] = []
    summary = store.replay_scan(org=None, all_orgs=True, emit=rows.append)
    return summary, rows


@pytest.fixture
def tally() -> Callable[[], dict[str, Any]]:
    """What the process has counted of decisions' members since the test started."""
    before = telemetry.replay_tally()

    def counted() -> dict[str, Any]:
        after = telemetry.replay_tally()
        counted = {
            "decisions": after["decisions"] - before["decisions"],
            "omitted": {
                cause: n - before["omitted"].get(cause, 0)
                for cause, n in after["omitted"].items()
                if n != before["omitted"].get(cause, 0)
            },
        }
        envelope = after["envelope"] - before["envelope"]
        return {**counted, "envelope": envelope} if envelope else counted

    return counted


def test_the_version_is_one_a_member_s_engine_takes() -> None:
    """A member names the engine that wrote it, as provenance (`replay_wire.ENGINE`): this
    release's version must be one, or every decision would be stored as `bounds`."""
    assert re.fullmatch(replay_wire.ENGINE, __version__)
    assert __version__.isascii() and len(__version__) <= 32


def test_the_store_s_own_words_are_the_wire_s() -> None:
    """The store writes the record's format and a direct call's omission without loading the
    reader (`core/audit/_schema.py`): the same text as `replay_wire` and capture make."""
    assert _schema.RECORD_FORMAT == replay_wire.RECORD
    assert _schema.NO_BASIS == NO_BASIS == replay_capture._unavailable("no_basis").decode()
    assert replay_capture.CAUSES == ("size", "arithmetic_profile", "inconsistent", "internal",
                                     "envelope")  # fmt: skip


@pytest.mark.parametrize("text", [REFILL, LETTER, RUDE, "undeclared"])
def test_a_decision_s_record_keeps_its_member(
    db_target: str, tmp_path: Path, text: str, tally: Callable[[], dict[str, Any]]
) -> None:
    with AuditStore(db_target) as store:
        agent = load_agent(writing(tmp_path))
        made = Decision(agent, store=store).decide(message(text))
        raw = member_of(store, made.id)
        assert raw == replay_capture.from_attempt(agent, made)
        _, record = stored(store, made.id)
        assert record["record_format"] == replay_wire.RECORD
        assert replay.document(raw).status == "same"
        summary, rows = scanned(store)
        assert summary["counts"] == {"same": 1} and summary["exit"] == 0
        assert rows[0].report.authenticated
    assert tally() == {"decisions": 1, "omitted": {}}


def test_a_direct_record_says_it_had_no_basis(db_target: str, tmp_path: Path) -> None:
    """A store called without a member (a tool's own, a test's) keeps `no_basis`, and counts
    nothing: it is no decision of the deployment's."""
    before = telemetry.replay_tally()
    with AuditStore(db_target) as store:
        made = Decision(load_agent(writing(tmp_path))).decide(message(REFILL))
        store.record(made, message(REFILL))
        assert member_of(store, made.id) == NO_BASIS.encode()
        summary, rows = scanned(store)
        assert summary["counts"] == {"unavailable": 1}
        assert rows[0].evidence is None and rows[0].report.authenticated
    assert telemetry.replay_tally() == before


def test_the_store_takes_only_a_member_capture_made(db_target: str, tmp_path: Path) -> None:
    """`AuditStore.record` is public: it keeps, as a record's member, only what capture made and
    its reader took (`replay_capture.Kept`, which `recorded` alone makes), never bytes a caller
    gives it, a valid member's included, nor a cause in a caller's own words. Nothing is
    written, counted or said for a refused call."""
    before = telemetry.replay_tally()
    agent = load_agent(writing(tmp_path))
    made = Decision(agent).decide(message(REFILL))
    valid = replay_capture.from_attempt(agent, made)
    with AuditStore(db_target, phi=MODES["encrypt"]) as store:
        forged = canonical({"format": "x", "secret": CANARY}).encode()
        record: Any = store.record  # called as a caller outside the package may call it
        for given in (forged, valid, valid.decode(), None):
            for cause in (CANARY,) if given is None else (None, "size"):
                with pytest.raises(TypeError):
                    record(made, message(REFILL), replay=given, replay_cause=cause)
            if given is not None:
                with pytest.raises(TypeError):
                    record(made, message(REFILL), replay=given)
        with store._db.snapshot() as db:
            assert db.one("SELECT COUNT(*) AS n FROM decisions")["n"] == 0
    assert telemetry.replay_tally() == before
    with pytest.raises(TypeError):
        replay_capture.Kept(forged, None, seal=object())
    kept = replay_capture.recorded(agent, made)
    assert (kept.data, kept.cause) == (valid, None)
    with pytest.raises(AttributeError):
        setattr(kept, "data", forged)  # noqa: B010


def test_a_cause_outside_the_closed_list_is_counted_as_internal() -> None:
    """`telemetry.count_replay` is public too: a word it does not know is never said, in the
    tally, the metric or anywhere else; it counts as `internal`, a defect."""
    listener = Capture()
    before = telemetry.replay_tally()
    with telemetry.override(meter_provider=listener.meter_provider):
        telemetry.count_replay(f"{CANARY} 8b0cf90d")
    after = telemetry.replay_tally()
    assert after["decisions"] == before["decisions"] + 1
    assert after["omitted"]["internal"] == before["omitted"].get("internal", 0) + 1
    assert CANARY not in json.dumps(after)
    said = [m.attributes for m in listener.measurements]
    assert said == [{telemetry.REPLAY_CAUSE: "internal"}]


def test_only_a_lone_surrogate_or_a_long_record_is_read_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The writer reads a record again for the reader's limits only where it can be past them
    (`_decisions._outside`): longer than 2,000,000 characters, or holding a lone surrogate. A
    pair, as any character past the BMP is escaped (a patient's emoji), is one length test."""
    from mendari.core.audit import _decisions

    def refused(text: str, *, member: bool) -> bool:
        raise replay_wire.Outside("read again")

    monkeypatch.setattr(replay_wire, "bounds", refused)
    pair = canonical({"body": "\U0001f48a refill"})
    assert "\\ud83d\\udc8a" in pair
    assert not _decisions._outside(pair)
    for lone in ('{"body":"\\ud83d"}', '{"body":"\\udc8a"}', '{"body":"\\udc8a\\ud83d"}'):
        assert _decisions._outside(lone), lone


def _too_small(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(replay_wire, "MAX_BYTES", 64)


def _native(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(replay_arithmetic, "native_profile", lambda: replay_arithmetic.NATIVE)


def _missing(monkeypatch: pytest.MonkeyPatch) -> None:
    def lost(*_: Any) -> Any:
        raise KeyError(CANARY)

    monkeypatch.setattr(replay_capture, "_caps", lost)


def _defect(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*_: Any) -> Any:
        raise RuntimeError(CANARY)

    monkeypatch.setattr(replay_capture, "_caps", broken)


@pytest.mark.parametrize(
    ("cause", "plant"),
    [
        ("size", _too_small),
        ("arithmetic_profile", _native),
        ("inconsistent", _missing),
        ("internal", _defect),
    ],
)
def test_a_fault_in_capture_records_the_decision_with_its_cause(
    db_target: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    tally: Callable[[], dict[str, Any]],
    cause: str,
    plant: Any,
) -> None:
    """The decision is recorded, as it would have been, with `bounds`; the cause is counted and
    said, and nothing else is: not the exception's words, not the decision's id."""
    agent = load_agent(writing(tmp_path))
    expected = Decision(agent).decide(message(LETTER))
    with AuditStore(db_target) as store:
        plant(monkeypatch)
        with caplog.at_level(logging.WARNING):
            made = Decision(agent, store=store).decide(message(LETTER))
        monkeypatch.undo()
        assert member_of(store, made.id) == BOUNDS.encode()
        assert (made.outcome, made.recommendation, made.reasons) == (
            expected.outcome,
            expected.recommendation,
            expected.reasons,
        )
        assert [a.disposition for a in made.actions or ()] == [
            a.disposition for a in expected.actions or ()
        ]
        assert made.event_hash and store.verify()["ok"]
        summary, rows = scanned(store)
        assert summary["counts"] == {"unavailable": 1} and rows[0].evidence is None
    said = [r.getMessage() for r in caplog.records if "replay" in r.getMessage()]
    assert said and all(cause in line for line in said)
    assert not any(CANARY in line or made.id in line for line in caplog.messages)
    assert tally() == {"decisions": 1, "omitted": {cause: 1}}


def test_a_record_past_the_reader_s_limits_is_kept_and_counted(
    db_target: str, tally: Callable[[], dict[str, Any]], caplog: pytest.LogCaptureFixture
) -> None:
    """An input of 1,000,001 zeros (about 2 MB, within the default body limit): the record
    holds its member, but the reader cannot hold the record. The writer counts `envelope`, and
    the scan tells it from a damaged record by its digest (`unavailable`, evidence `envelope`).

    SQLite only: its 2 MB input is sent under the chain's lock, which on Postgres the lock's
    ratchet holds the record's site to what the suite's records send (a member each, as section
    5 of the plan allows), not to the largest body (`tests/test_lock_exemption_bounds.py`, on
    SQLite too). Whether the writer finds the envelope is the same text on either database, and
    the scan's `envelope` on Postgres is `tests/test_replay_scan.py`'s."""
    if postgres(db_target):
        pytest.skip("a 2 MB record under the lock: held to its bound on SQLite, not ratcheted")
    agent = load_agent(DEMO_AGENT_DIR)
    zeros = {
        "message": {"subject": "synthetic", "body": "refill please"},
        "padding": [0] * 1_000_001,
    }
    with AuditStore(db_target) as store, caplog.at_level(logging.WARNING):
        made = Decision(agent, store=store, origin_cap=False).decide(zeros)
        raw = member_of(store, made.id)
        assert raw == replay_capture.from_attempt(agent, made)
        summary, rows = scanned(store)
        assert summary["counts"] == {"unavailable": 1}
        assert rows[0].evidence == "envelope" and rows[0].report.authenticated
    # Kept, so not omitted: counted apart, and said so.
    assert tally() == {"decisions": 1, "omitted": {}, "envelope": 1}
    assert telemetry.replay_tally()["omitted"].get("envelope") is None
    assert any("kept in a record a reader cannot hold whole" in m for m in caplog.messages)
    assert not any(made.id in line for line in caplog.messages)


def test_a_record_retried_after_a_lost_commit_is_counted_once(
    db_target: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tally: Callable[[], dict[str, Any]],
) -> None:
    """A write busy after its own COMMIT committed: whether the decision answers with that
    commit or a later try meets it, its member is counted once, and every try sent the same."""
    with AuditStore(db_target) as store:
        engine = Decision(load_agent(writing(tmp_path)), store=store)
        record, write = store.record, store._write
        sent: list[bytes] = []

        def sending(*args: Any, **kwargs: Any) -> str:
            sent.append(kwargs["replay"].data)
            return record(*args, **kwargs)

        def lost(*args: Any, **kwargs: Any) -> Any:
            written = write(*args, **kwargs)
            if len(sent) == 1:
                raise StoreBusy("statement")  # after the COMMIT, which committed
            return written

        monkeypatch.setattr(store, "record", sending)
        monkeypatch.setattr(store, "_write", lost)
        made = engine.decide(message(REFILL))
        assert sent and set(sent) == {member_of(store, made.id)}
    assert tally() == {"decisions": 1, "omitted": {}}


@pytest.mark.parametrize("where", ["commit", "session"])
def test_a_paid_decision_busy_after_its_own_commit_is_counted_once(
    db_target: str,
    triage_agent: Any,
    monkeypatch: pytest.MonkeyPatch,
    tally: Callable[[], dict[str, Any]],
    where: str,
) -> None:
    """A decision whose model calls were paid for (so its try carries its usage, `attempt`),
    refused as busy after its own COMMIT committed, on its last try: it answers with that commit
    and is never tried again (`Decision._record`), and its member is counted once, as sent.
    `commit`: the refusal comes from the COMMIT's reply, which the write absorbs. `session`: it
    leaves the store's session after the write confirmed its commit (`attempt.confirmed`)."""
    from mendari.core import failpoints
    from tests.test_provider_settlement import at_record_commit
    from tests.test_usage_ledger import gateway

    gateway(monkeypatch, reply)
    monkeypatch.setattr("mendari.core.decision.retried", lambda work, **kwargs: work())
    with AuditStore(db_target) as store:
        subject = Decision(triage_agent, providers={"router": "llm"}, store=store)
        record, write = store.record, store._write
        sent: list[bytes] = []

        def sending(*args: Any, **kwargs: Any) -> str:
            sent.append(kwargs["replay"].data)
            return record(*args, **kwargs)

        def confirmed_then_busy(*args: Any, **kwargs: Any) -> Any:
            write(*args, **kwargs)
            assert kwargs["attempt"].confirmed is not None
            raise StoreBusy("statement")

        monkeypatch.setattr(store, "record", sending)
        points = {}
        if where == "commit":
            points = at_record_commit("db.commit.after", StoreBusy("statement"))
        else:
            monkeypatch.setattr(store, "_write", confirmed_then_busy)
        with failpoints.install(points):
            made = subject(TRIAGE_REFILL)
        assert made.usage and made.event_hash
        assert sent == [member_of(store, made.id)]
        assert len(store.query()) == 1 and store.verify()["ok"]
    assert tally() == {"decisions": 1, "omitted": {}}


def _decided(result: DecisionResult) -> str:
    """What a decision decided, without what each run draws anew (its ids, its time, its
    latency) or what a store adds to its answer (the salt, the chained hash)."""
    answer = result.to_dict()
    for transient in ("id", "created_at", "latency_ms", "answer_salt", "event_hash"):
        answer.pop(transient, None)
    for action in answer.get("actions", []):
        action.pop("id", None)
    return canonical([answer, result.outputs])


@pytest.mark.parametrize("shadow", [False, True])
def test_the_600_demo_decisions_keep_600_members_and_the_same_answers(
    db_target: str, shadow: bool, tally: Callable[[], dict[str, Any]]
) -> None:
    """Each answer is the one the same case gets with no store (whose 600 answers
    `tests/test_policy_replay.py` holds to those measured before any replay code existed):
    recording the member changes no outcome. Every member is the attempt's, and a scan of the
    store replays each one the same."""
    agent = load_agent(DEMO_AGENT_DIR)
    dataset = load_dataset(agent.path("data/test.jsonl"), name="test")
    assert len(dataset.records) == 600

    def frozen() -> Any:
        return clock.override(
            utc=lambda: datetime(2026, 12, 12, 8, 1, 2, tzinfo=UTC), monotonic=lambda: 0.0
        )

    with frozen():
        alone = Decision(agent, origin_cap=False)
        expected = [_decided(alone.decide(row["input"], shadow=shadow)) for row in dataset.records]
    made: list[DecisionResult] = []
    with AuditStore(db_target) as store, frozen():
        engine = Decision(agent, store=store, origin_cap=False)
        made = [engine.decide(row["input"], shadow=shadow) for row in dataset.records]
        members = [member_of(store, decided.id) for decided in made]
        summary, rows = scanned(store)
    assert [_decided(decided) for decided in made] == expected
    assert sum(decided.outcome.value == "AUTO" for decided in made) == (0 if shadow else 326)
    assert members == [projection(agent, decided) for decided in made]
    assert summary["rows"] == 600 and summary["counts"] == {"same": 600}
    assert summary["exit"] == 0 and all(row.report.authenticated for row in rows)
    assert tally() == {"decisions": 600, "omitted": {}}


def test_a_store_written_by_decide_replays_every_branch(
    db_target: str, tmp_path: Path, tally: Callable[[], dict[str, Any]]
) -> None:
    """Policy, a refused input, an unreadable one, a shadow decision, one of a workflow run and
    one under a hold: each scans `same` or `no_policy`, and none `invalid` or `unavailable`."""
    with AuditStore(db_target, phi=MODES["encrypt"]) as store:
        agent = load_agent(writing(tmp_path))
        plain = Decision(agent, store=store)
        held = Decision(agent, store=store, hold_source=lambda _: CANARY)
        first = plain.decide(message(LETTER))
        plain.decide(message(REFILL), after=[first.id])
        plain.decide(message(REFILL), rejected=(CANARY,))
        plain.decide(message(REFILL), unreadable=((CANARY, "not_fetched"),))
        plain.decide(message(RUDE), shadow=True)
        held.decide(message(REFILL))
        summary, rows = scanned(store)
    assert summary["rows"] == 6 and summary["exit"] == 0
    assert set(summary["counts"]) <= {"same", "no_policy"}
    assert summary["counts"].get("no_policy") == 2
    assert all(row.report.authenticated and row.evidence is None for row in rows)
    assert tally() == {"decisions": 6, "omitted": {}}


def test_the_health_details_give_the_share_omitted() -> None:
    """What the operator's checks are shown: since this process started, how many decisions it
    recorded, how many by each cause without a member and their share, and how many kept their
    member in a record a reader cannot hold whole (`envelope`, not omitted)."""
    tally = telemetry.replay_tally()
    assert set(tally) == {"decisions", "omitted", "omitted_share", "envelope"}
    assert set(tally["omitted"]) <= set(replay_capture.CAUSES) - {"envelope"}
    total = sum(tally["omitted"].values())
    assert tally["omitted_share"] == (
        round(total / tally["decisions"], 6) if tally["decisions"] else 0.0
    )
