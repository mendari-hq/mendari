# SPDX-License-Identifier: Apache-2.0
"""Each site `LOCK_EXEMPTIONS` lets send more than `LOCK_WRITE_BYTES` under the chain's lock,
sent the largest input its limits admit (notes/plans/e3-completion.md, section 2.8): its writes
are within its bound as the settings make it, and nothing is counted in `BYTES_OVER`. The body
limit is its default (`MENDARI_MAX_BODY_BYTES`, 4 MiB), so each write is past `LOCK_WRITE_BYTES`
and held to its own bound as it is sent (`_bytes_held`)."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from mendari import Agent, AuditStore, Decision, load_agent, settings
from mendari.core import db as db_module
from mendari.core import replay_capture, replay_wire
from mendari.core import written as written_store
from mendari.core.agent_store import AgentStore
from mendari.core.db import SqliteSession
from mendari.core.phi import PhiPolicy, key_id
from mendari.core.spec import MAX_OUTPUT_CHARS, MAX_OUTPUTS, Outcome
from mendari.core.written import MAX_CONTEXT_BYTES, MAX_ITEMS, MAX_ROUND_BYTES, WrittenStore
from mendari.errors import MendariError
from mendari.evals import resolve_dataset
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

RECORD = "mendari.core.audit._decisions:_Decisions.record"
DATASET = "mendari.core.agent_store:AgentStore.add_dataset"
ROUND = "mendari.core.written:WrittenStore.create_round"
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

    # The largest replay member capture makes, at the format's limits (`engine_six_bench`: 128
    # questions of 128 labels, 512 rules), sent as `Decision._record` sends one (ADR-0040;
    # notes/plans/e6-engine-6.md, section 5). Its reader refuses one past `MAX_BYTES` (capture
    # then keeps the omission `bounds`, `size`), so what a member adds is held to its bytes and
    # the keys around them: `REPLAY_MEMBER_BYTES`, 1 MiB and 1 KiB.
    member = _largest_member()
    assert 800_000 < len(member.data) <= replay_wire.MAX_BYTES and member.cause is None

    def written(outputs: dict[str, str], name: str, replay: Any = None) -> int:
        with AuditStore(str(tmp_path / f"{name}.db"), phi=MODES["encrypt"]) as store:
            result = replace(made, outputs=outputs)
            (sent,) = sent_by(lambda: store.record(result, inputs, replay=replay), monkeypatch)
        return sent

    largest, bare = written(texts, "texts", member), written({}, "bare")
    texts_only = written(texts, "texts-only")
    bound = bound_of(RECORD)
    print(f"record: {largest:,} bytes, its texts {texts_only - bare:,}, its bound {bound:,}")
    assert largest > db_module.LOCK_WRITE_BYTES  # held to its own bound, not the default
    assert largest <= bound, (largest, bound)
    assert texts_only - bare <= db_module.RECORD_BESIDE_INPUT_BYTES - 256 * 1024
    assert largest - texts_only <= len(member.data) + 1024
    assert db_module.REPLAY_MEMBER_BYTES == replay_wire.MAX_BYTES + 1024
    assert bare <= limit * db_module.SEALED_EXPANSION + 64 * 1024
    assert not db_module.BYTES_OVER


def _largest_member() -> replay_capture.Kept:
    """The member of the largest decision `engine_six_bench` makes at the format's limits, as
    capture makes it for a record (`replay_capture.recorded`): real keys, read by its reader."""
    from tests.support.engine_six_bench import capture_cases

    ((agent, result),) = capture_cases(demo=1, largest=1)["largest"]
    return replay_capture.recorded(agent, result)


def test_the_member_s_bytes_are_a_record_s_own_and_no_re_sealed_value_s() -> None:
    """A record's bound holds its member (`REPLAY_MEMBER_BYTES`, 1 MiB and 1 KiB for its two
    keys); a key rotation's part re-seals a kept input, which holds none."""
    assert db_module.REPLAY_MEMBER_BYTES == 1024 * 1024 + 1024
    body = settings.max_body_bytes() * db_module.SEALED_EXPANSION
    beside = db_module.RECORD_BESIDE_INPUT_BYTES
    assert db_module._record_bytes() == body + beside + db_module.REPLAY_MEMBER_BYTES
    assert db_module._reseal_bytes() == body + beside + db_module.RESEAL_SPARE_BYTES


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
        assert bound_of(site) == db_module._reseal_bytes()  # as before: no replay member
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
