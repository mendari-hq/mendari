# SPDX-License-Identifier: Apache-2.0
"""Each site `LOCK_EXEMPTIONS` lets send more than `LOCK_WRITE_BYTES` under the chain's lock,
sent the largest input its limits admit (notes/plans/e3-completion.md, section 2.8): its writes
are within its bound as the settings make it, and nothing is counted in `BYTES_OVER`. The body
limit is its default (`MENDARI_MAX_BODY_BYTES`, 4 MiB), so each write is past `LOCK_WRITE_BYTES`
and held to its own bound as it is sent (`_bytes_held`)."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from mendari import Agent, AuditStore, Decision, load_agent, settings
from mendari.core import db as db_module
from mendari.core import written as written_store
from mendari.core.agent_store import MAX_PARTS, AgentStore
from mendari.core.db import SqliteSession
from mendari.core.phi import PhiPolicy, key_id
from mendari.core.spec import MAX_OUTPUT_CHARS, MAX_OUTPUTS, Outcome
from mendari.core.written import MAX_CONTEXT_BYTES, MAX_ITEMS, MAX_ROUND_BYTES, WrittenStore
from mendari.errors import MendariError
from mendari.evals import resolve_dataset, store_jobs
from mendari.evals import written as written_eval
from mendari.providers.judge import Judge
from tests.conftest import INPUT_HASH_KEY
from tests.support.round_trips import parameters_of
from tests.test_agent_store import ORG_A, TRIAGE_DIR, files_of, renamed
from tests.test_record_bytes import (
    MODES,
    WRITTEN_MINI,
    body_bytes,
    message,
    text_of,
)
from tests.test_rotation import NEW, OLD, chained
from tests.test_store_jobs import _author, _copy, _dataset, _job
from tests.test_store_uploads import Store, store_world

RECORD = "mendari.core.audit._decisions:_Decisions.record"
DATASET = "mendari.core.agent_store:AgentStore.add_dataset"
ROUND = "mendari.core.written:WrittenStore.create_round"
PART = "mendari.core.agent_store:AgentStore.add_part"
KEEP = "mendari.evals.store_jobs:JobStore._keep"
INPUTS = "mendari.core.audit._rotation:_Rotation._apply_inputs"
DATASETS = "mendari.core.audit._rotation:_Rotation._rotate_datasets"


def sent_by(work: Callable[[], Any], monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """The parameter bytes of each list of writes `work` sends with a session's `COMMIT`, as the
    lock's bound counts them."""
    sent: list[int] = []
    original = SqliteSession.commit_with

    def caught(self: SqliteSession, writes: Any, returning: str) -> Any:
        sent.append(sum(parameters_of(write.params())[1] for write in writes))
        return original(self, writes, returning)

    monkeypatch.setattr(SqliteSession, "commit_with", caught)
    try:
        work()
    finally:
        monkeypatch.setattr(SqliteSession, "commit_with", original)
    return sent


def bound_of(site: str) -> int:
    bound = db_module.LOCK_EXEMPTIONS[site].bound()
    assert bound is not None, site
    return bound


def test_a_record_of_the_largest_body_and_texts_is_within_its_bound(
    triage_agent: Agent, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The body the limit admits, every character past the BMP (the worst alphabet), sealed
    under `encrypt` (the worst mode), with the most texts a decision may hold, each of the most
    characters, past the BMP. What the texts add is held to `RECORD_BESIDE_INPUT_BYTES`."""
    limit = settings.max_body_bytes()
    inputs = message(text_of("astral", limit - 64))
    assert limit - 256 <= body_bytes(inputs) <= limit
    made = replace(Decision(triage_agent)(inputs), outcome=Outcome.HUMAN_REVIEW)
    texts = {f"text_{k}": "\U0001f48a" * MAX_OUTPUT_CHARS for k in range(MAX_OUTPUTS)}

    def written(outputs: dict[str, str], name: str) -> int:
        with AuditStore(str(tmp_path / f"{name}.db"), phi=MODES["encrypt"]) as store:
            result = replace(made, outputs=outputs)
            (sent,) = sent_by(lambda: store.record(result, inputs), monkeypatch)
        return sent

    largest, bare = written(texts, "texts"), written({}, "bare")
    bound = bound_of(RECORD)
    print(f"record: {largest:,} bytes, its texts {largest - bare:,}, its bound {bound:,}")
    assert largest > db_module.LOCK_WRITE_BYTES  # held to its own bound, not the default
    assert largest <= bound, (largest, bound)
    assert largest - bare <= db_module.RECORD_BESIDE_INPUT_BYTES - 256 * 1024
    assert bare <= limit * db_module.SEALED_EXPANSION + 64 * 1024
    assert not db_module.BYTES_OVER


def largest_dataset(limit: int) -> bytes:
    """JSON Lines of the triage fixture's first case, as many times as fit in `limit` bytes,
    each with its own id and the longest body its schema takes, past the BMP (the worst alphabet;
    few values, so the PHI detector reads it through)."""
    case = json.loads((TRIAGE_DIR / "data" / "test.jsonl").read_bytes().splitlines()[0])
    lines: list[bytes] = []
    for k in range(limit):
        case["id"] = f"largest-{k:05d}"
        case["input"]["message"]["body"] = "\U0001f48a" * 5_000
        line = json.dumps(case, ensure_ascii=False).encode("utf-8") + b"\n"
        if sum(map(len, lines)) + len(line) > limit:
            return b"".join(lines)
        lines.append(line)
    raise AssertionError("unreachable")


def test_a_dataset_of_the_largest_body_is_within_its_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dataset as large as the body the limit admits, in the worst alphabet, sealed under
    `encrypt`: its one write, sent with its `COMMIT`."""
    limit = settings.max_body_bytes()
    raw = largest_dataset(limit)
    assert limit - 64 * 1024 <= len(raw) <= limit
    with AuditStore(str(tmp_path / "dataset.db"), phi=MODES["encrypt"]) as store:
        agents = AgentStore(store, scratch=tmp_path / "scratch")
        stored = agents.put(ORG_A, files_of(renamed(tmp_path)), by="user-1", source="upload")
        (sent,) = sent_by(
            lambda: agents.add_dataset(
                ORG_A, raw, by="user-1", name="largest", digest=stored.digest
            ),
            monkeypatch,
        )
    bound = bound_of(DATASET)
    print(f"dataset: {len(raw):,} bytes, sent as {sent:,}, its bound {bound:,}")
    assert db_module.LOCK_WRITE_BYTES < sent <= bound, (sent, bound)
    assert not db_module.BYTES_OVER


def test_a_round_of_the_most_bytes_it_keeps_is_within_its_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A round's making sends what it keeps (its texts and contexts as kept, its ledger and its
    header: refused past `MAX_ROUND_BYTES` before the lock) and, beside it, each item's ids and
    the round's row, event and usage. Measured on rounds of one item and of every item of the
    largest text the source admits under `encrypt`: what an item and what a round send beside
    what they keep. `MAX_ITEMS` items with `MAX_ROUND_BYTES` kept are within the site's bound;
    a round past `MAX_ROUND_BYTES` is refused, and nothing is written."""
    largest = "\U0001f48a" * MAX_OUTPUT_CHARS
    beside: dict[int, int] = {}
    with AuditStore(str(tmp_path / "round.db"), phi=MODES["encrypt"]) as store:
        rounds = WrittenStore(store)
        for sample in (1, None):
            made: dict[str, Any] = {}

            def make(sample: int | None = sample, made: dict[str, Any] = made) -> None:
                made.update(made_round(rounds, largest, sample))

            (sent,) = sent_by(make, monkeypatch)
            beside[int(made["items"])] = sent - kept_by(store, str(made["round"]))
        (one, each_round), (items, all_items) = sorted(beside.items())
        assert items > one
        each = (all_items - each_round) / (items - one)
        held = kept_by(store, str(made["round"]))
        monkeypatch.setattr(written_store, "MAX_ROUND_BYTES", held - 1)
        with pytest.raises(MendariError, match="a round keeps at most"):
            made_round(rounds, largest, None)
        assert len(rounds.rounds("clinic-a")) == 2
    bound = bound_of(ROUND)
    worst = MAX_ROUND_BYTES + MAX_ITEMS * each + (each_round - each)
    print(f"round: {each:,.0f} bytes an item beside its text, {worst:,.0f} at most, {bound:,}")
    assert MAX_ROUND_BYTES < worst <= bound, (worst, bound)
    assert not db_module.BYTES_OVER


def kept_by(store: AuditStore, round_id: str) -> int:
    """What a round keeps, as `MAX_ROUND_BYTES` counts it: its items' bodies, its ledger and
    its header."""
    with store._db.session(exclusive=False) as db:
        bodies = db.all("SELECT body FROM written_items WHERE round_id = ?", (round_id,))
        row = db.one("SELECT ledger, header FROM written_rounds WHERE id = ?", (round_id,))
    assert row is not None
    texts = [str(found["body"]) for found in bodies] + [str(row["ledger"]), str(row["header"])]
    return sum(len(text.encode("utf-8")) for text in texts)


def made_round(rounds: WrittenStore, text: str, sample: int | None) -> dict[str, Any]:
    """A round of the written mini agent's run, each output `text`: `sample` of them (all, if
    None)."""
    agent = load_agent(WRITTEN_MINI)
    run = written_eval.run(
        Decision(agent, origin_cap=False),
        resolve_dataset(agent, "written"),
        "reply_quality",
        judge=Judge(agent, "reply_quality", mode="canned"),
    )
    run = replace(run, items=[replace(item, text=text, context={}) for item in run.items])
    return rounds.create_round(
        "clinic-a",
        agent,
        "reply_quality",
        run,
        sample=len(run.items) if sample is None else sample,
        created_by="ops",
    )


def test_a_context_past_its_bound_is_refused(tmp_path: Path) -> None:
    """An output's context past `MAX_CONTEXT_BYTES` (as JSON) makes no round."""
    agent = load_agent(WRITTEN_MINI)
    run = written_eval.run(
        Decision(agent, origin_cap=False),
        resolve_dataset(agent, "written"),
        "reply_quality",
        judge=Judge(agent, "reply_quality", mode="canned"),
    )
    wide = {"note": "x" * MAX_CONTEXT_BYTES}
    run = replace(run, items=[replace(run.items[0], context=wide), *run.items[1:]])
    with AuditStore(str(tmp_path / "context.db"), phi=MODES["encrypt"]) as store:
        rounds = WrittenStore(store)
        with pytest.raises(MendariError, match="context is past 65,536 bytes"):
            rounds.create_round(
                "clinic-a", agent, "reply_quality", run, sample=len(run.items), created_by="ops"
            )
        assert rounds.rounds("clinic-a") == []


def test_an_upload_part_of_the_largest_body_is_within_its_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A part as large as the body the limit admits, with the largest number a part takes:
    the part and its key (`PART_KEY_BYTES`)."""
    limit = settings.max_body_bytes()
    part = b"\xff" * limit
    with AuditStore(str(tmp_path / "part.db")) as store:
        agents = AgentStore(store)
        upload = agents.begin_upload(
            ORG_A, by="user-1", size=len(part), sha256=hashlib.sha256(part).hexdigest()
        )["upload"]
        (sent,) = sent_by(lambda: agents.add_part(ORG_A, upload, MAX_PARTS - 1, part), monkeypatch)
    bound = bound_of(PART)
    print(f"part: {sent:,} bytes, its bound {bound:,}")
    assert bound == limit + db_module.PART_KEY_BYTES and sent > db_module.LOCK_WRITE_BYTES
    assert sent <= bound, (sent, bound)
    assert not db_module.BYTES_OVER


def compact(value: Any) -> str:
    """As the job keeps it: canonical JSON, no spaces."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Store]:
    """On SQLite, as each case of this file: a test's largest input is not a figure of the lock's
    ratchet, which holds what the suite's ordinary jobs send (`tests/baselines/`)."""
    yield from store_world(str(tmp_path / "jobs.db"), tmp_path, monkeypatch)


def test_a_job_of_the_most_cases_kept_by_its_last_slice_is_within_its_bound(
    world: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`JobStore._keep` sends a job's whole ledger again with each slice: a job of `MAX_CASES`
    cases, each the largest line a fixture job wrote and a latency of the longest a decision may
    take, kept by its last slice, is past `LOCK_WRITE_BYTES` and within `_keep`'s own bound, and
    nothing is counted in `BYTES_OVER`. The fixture's line is at most a quarter of
    `JOB_CASE_BYTES` (the room the bound keeps for a ledger of more questions and labels)."""
    assert store_jobs.MAX_CASES == db_module.JOB_CASES
    monkeypatch.setattr(store_jobs, "SLICE_SECONDS", 0.0)
    digest = _copy(world)
    dataset = _dataset(world, digest).json()
    ran = _job(world, version=digest, dataset={"id": dataset["id"]})
    for _ in range(4):  # a case a slice: its lines kept with the job until it is done
        advanced = world.client.post(f"/api/store/jobs/{ran['id']}/advance", headers=_author(world))
        assert advanced.status_code == 200, advanced.text
    job = _job(world, version=digest, dataset={"id": dataset["id"]})
    with world.db._db.session(exclusive=False) as db:
        row = db.one("SELECT lines, header FROM store_jobs WHERE id = ?", (ran["id"],))
    assert row is not None
    lines = json.loads(row["lines"])
    line = max(lines, key=lambda each: len(compact(each)))
    print(f"a fixture job's line: {len(compact(line)):,} bytes")
    assert len(compact(line)) * 4 <= db_module.JOB_CASE_BYTES
    latency = 270_000  # a decision's longest, in milliseconds
    before = store_jobs.MAX_CASES - 1
    with world.db._db.session(exclusive=True) as db:
        db.all(
            "UPDATE store_jobs SET claim = ?, lines = ?, latencies = ?, done = ? WHERE id = ?",
            ("the-claim", json.dumps([line] * before), json.dumps([latency] * before), before,
             job["id"]),
        )  # fmt: skip
    sent: list[int] = []
    held = db_module._bytes_held

    def caught(writes: Any, kind: str) -> None:
        sent.append(writes.bytes)
        held(writes, kind)

    monkeypatch.setattr(db_module, "_bytes_held", caught)
    agents = world.client.app.state.agent_store  # type: ignore[attr-defined]
    jobs = store_jobs.JobStore(agents, served=dict, decision_for=lambda *_: None)  # type: ignore[arg-type]
    whole = store_jobs._Whole([line], json.loads(row["header"]), [latency], ["case"])
    kept, _ = jobs._keep(ORG_A, job["id"], "the-claim", before, whole, {})
    assert kept
    bound = bound_of(KEEP)
    print(f"job: {max(sent):,} bytes for {store_jobs.MAX_CASES:,} cases, its bound {bound:,}")
    assert db_module.LOCK_WRITE_BYTES < max(sent) <= bound, (sent, bound)
    assert not db_module.BYTES_OVER


def test_a_rotation_re_seals_a_value_past_the_write_bound_alone_within_its_bound(
    triage_agent: Agent, tmp_path: Path
) -> None:
    """A kept input past `LOCK_WRITE_BYTES` once sealed is re-sealed by `mendari phi rotate` as a
    part of its own (notes/plans/e3-completion.md, section 2.8), with the real bound: its write,
    held as it is sent (`_bytes_held`, the same on both databases), is within its site's own
    bound (`LOCK_EXEMPTIONS`, `_reseal_bytes`), and nothing is counted in `BYTES_OVER`. The
    rotation's sites where a value can pass the bound are listed with that bound and one
    statement. On SQLite, as each case of this file, so that the largest value is no figure of
    the lock's ratchet."""
    db_target = str(tmp_path / "rotated.db")
    for site in (INPUTS, DATASETS):
        assert db_module.LOCK_EXEMPTIONS[site].statements == 1
        assert bound_of(site) == db_module._record_bytes() + db_module.RESEAL_SPARE_BYTES
    old = PhiPolicy(mode="encrypt", key=OLD, hash_key=INPUT_HASH_KEY)
    with AuditStore(db_target, phi=old) as store:
        made = Decision(triage_agent, store=store)(message("a" * 850_000))
    with AuditStore(db_target, phi=replace(old, key=NEW, read_keys=(OLD,))) as store:
        with store._db.session(exclusive=False) as db:
            row = db.one("SELECT ciphertext FROM decision_inputs WHERE decision_id = ?", (made.id,))
        assert row is not None and len(row["ciphertext"]) > db_module.LOCK_WRITE_BYTES
        rotated = store.rotate_phi(to=key_id(NEW))
        assert rotated["inputs"] == 1 and rotated["batches"] == 1
        assert [e["inputs"] for e in chained(store, "phi.rotated")] == [1]
        assert store.phi_check()["ready"] and store.verify()["ok"]
    assert not db_module.BYTES_OVER
