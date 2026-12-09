# SPDX-License-Identifier: Apache-2.0
"""What a decision's record sends under the chain's lock, by PHI mode, against the request's
body: the sealing's expansion (notes/plans/e3-completion.md, section 2.8, which bounds the
record's bytes by the request's body limit times it).

The record's one write (`Session.commit_with`) is caught on SQLite and its parameters' bytes
summed as the lock's ratchet sums them (`tests/support/round_trips.py`, `value_bytes`), for a
decision of the triage fixture on a synthetic message whose body, as a client sends it (JSON,
UTF-8, `ensure_ascii=False`), is about 1 KiB and about 1 MiB. The expansion is the bytes the
write grows by over the bytes the body grew by: per byte of the body the limit counts, not per
character. The message is written in three alphabets, since canonical JSON (`core/canonical.py`,
`ensure_ascii`) keeps each character past ASCII as a `\\uXXXX` escape: ASCII (one byte a
character, kept as one), a Latin accent (`é`: two bytes, kept as six) and a character past the
BMP (an emoji: four bytes, kept as a surrogate pair, twelve). Held here to the figures the plan
records, so that a change of the sealing that changes them is seen: `off` keeps the input as
canonical JSON (about 1 for ASCII, about 3 at worst), `hash` keeps none of it (about 0, its
digest alone), `encrypt` seals it (AES-GCM, base64: about 4/3 of `off`, so about 4 at worst).
The bound is the worst alphabet's (`WORST`)."""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from mendari import Agent, AuditStore, Decision, load_agent
from mendari.core.db import Insert, SqliteSession
from mendari.core.phi import PhiPolicy
from mendari.core.spec import MAX_OUTPUT_CHARS
from mendari.core.written import MAX_ITEMS, WrittenStore
from mendari.evals import resolve_dataset, written
from mendari.providers.judge import Judge
from tests.conftest import INPUT_HASH_KEY, PHI_KEY, ROOT, message
from tests.support.round_trips import parameters_of

MODES: dict[str, PhiPolicy] = {
    "off": PhiPolicy(),
    "hash": PhiPolicy(mode="hash", hash_key=INPUT_HASH_KEY),
    "encrypt": PhiPolicy(mode="encrypt", key=PHI_KEY, hash_key=INPUT_HASH_KEY),
}
SMALL, LARGE = 1024, 1024 * 1024  # the body's bytes, about
# A message's alphabet: the unit it repeats (one byte, two and four in UTF-8).
ALPHABETS = {"ascii": "Synthetic refill request. ", "latin": "é", "astral": "\U0001f48a"}
# The expansion each mode is held within (bytes written per byte of the body), by alphabet.
EXPANSION = {
    ("off", "ascii"): (0.95, 1.10),
    ("off", "latin"): (2.90, 3.10),
    ("off", "astral"): (2.90, 3.10),
    ("hash", "ascii"): (-0.01, 0.01),
    ("hash", "latin"): (-0.01, 0.01),
    ("hash", "astral"): (-0.01, 0.01),
    ("encrypt", "ascii"): (1.30, 1.45),
    ("encrypt", "latin"): (3.90, 4.10),
    ("encrypt", "astral"): (3.90, 4.10),
}
# The bound section 2.8 records for each mode: the worst alphabet's expansion, rounded up.
WORST = {"off": 3.0, "hash": 0.01, "encrypt": 4.0}


def body_bytes(inputs: Any) -> int:
    """The request's body as a client sends it: JSON, UTF-8, characters as they are."""
    return len(json.dumps(inputs, ensure_ascii=False).encode("utf-8"))


def text_of(alphabet: str, size: int) -> str:
    """A synthetic message of `size` bytes, about, in UTF-8."""
    unit = ALPHABETS[alphabet]
    return unit * max(1, size // len(unit.encode("utf-8")))


def record_bytes(
    agent: Agent, phi: PhiPolicy, alphabet: str, size: int, folder: Path, monkeypatch: Any
) -> tuple[int, int]:
    """The request body's bytes and the parameter bytes of the record's one write, for a
    message of about `size` bytes in `alphabet`."""
    sent: list[int] = []
    original = SqliteSession.commit_with

    def caught(self: SqliteSession, inserts: Sequence[Insert], returning: str) -> Any:
        sent.append(sum(parameters_of(insert.params())[1] for insert in inserts))
        return original(self, inserts, returning)

    monkeypatch.setattr(SqliteSession, "commit_with", caught)
    inputs = message(text_of(alphabet, size))
    with AuditStore(str(folder / f"{alphabet}-{size}.db"), phi=phi) as store:
        store.record(Decision(agent)(inputs), inputs)
    monkeypatch.setattr(SqliteSession, "commit_with", original)
    (written,) = sent
    return body_bytes(inputs), written


@pytest.mark.parametrize("alphabet", sorted(ALPHABETS))
@pytest.mark.parametrize("mode", sorted(MODES))
def test_the_record_s_bytes_grow_with_the_body_by_the_mode_s_expansion(
    mode: str,
    alphabet: str,
    triage_agent: Agent,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    phi = MODES[mode]
    small_body, small = record_bytes(triage_agent, phi, alphabet, SMALL, tmp_path, monkeypatch)
    large_body, large = record_bytes(triage_agent, phi, alphabet, LARGE, tmp_path, monkeypatch)
    expansion = (large - small) / (large_body - small_body)
    least, most = EXPANSION[mode, alphabet]
    print(
        f"{mode}/{alphabet}: {small} bytes for a {small_body}-byte body, {large} for "
        f"{large_body}, expansion {expansion:.4f}"
    )
    assert least <= expansion <= most, (mode, alphabet, small, large, expansion)
    assert expansion <= WORST[mode], (mode, alphabet, expansion)


def test_the_worst_bound_is_the_worst_alphabet_s() -> None:
    """Section 2.8's bound for a mode is its worst alphabet's figure, not ASCII's."""
    for mode in MODES:
        worst = max(EXPANSION[mode, alphabet][1] for alphabet in ALPHABETS)
        assert worst - 0.11 <= WORST[mode] <= worst, mode


# -- a grading round's items (section 2.8's `WrittenStore.create_round` row) ---------------------

WRITTEN_MINI = ROOT / "tests" / "fixtures" / "mini-agents" / "written-mini"
# The bytes one item of a round keeps of the largest text the source admits (MAX_OUTPUT_CHARS
# characters, each past the BMP: twelve bytes of canonical JSON), by PHI mode, held within.
ITEM_BYTES = {"off": (96_000, 97_000), "encrypt": (128_000, 130_000)}


def item_bytes(mode: str, folder: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[int, int]:
    """The items a round of the written mini agent keeps, each the largest text the source admits,
    and the parameter bytes of its `written_items` inserts under the lock, summed."""
    agent = load_agent(WRITTEN_MINI)
    dataset = resolve_dataset(agent, "written")
    run = written.run(
        Decision(agent, origin_cap=False),
        dataset,
        "reply_quality",
        judge=Judge(agent, "reply_quality", mode="canned"),
    )
    largest = "\U0001f48a" * MAX_OUTPUT_CHARS
    run = dataclasses.replace(
        run, items=[dataclasses.replace(item, text=largest, context={}) for item in run.items]
    )
    sent: list[int] = []
    original = SqliteSession.commit_with

    def caught(self: SqliteSession, writes: Any, returning: str) -> Any:
        sent.extend(
            parameters_of(write.params())[1]
            for write in writes
            if isinstance(write, Insert) and write.table == "written_items"
        )
        return original(self, writes, returning)

    monkeypatch.setattr(SqliteSession, "commit_with", caught)
    phi = MODES[mode]
    with AuditStore(str(folder / f"round-{mode}.db"), phi=phi) as store:
        made = WrittenStore(store).create_round(
            "clinic-a", agent, "reply_quality", run, sample=len(run.items), created_by="ops"
        )
    monkeypatch.setattr(SqliteSession, "commit_with", original)
    return int(made["items"]), sum(sent)


@pytest.mark.parametrize("mode", sorted(ITEM_BYTES))
def test_a_round_s_items_are_bounded_by_the_largest_text_the_source_admits(
    mode: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A round keeps at most MAX_ITEMS items, each a text of at most MAX_OUTPUT_CHARS characters
    (an agent's answer is refused past its output's `max_chars`, at most that) and its context
    (at most `MAX_CONTEXT_BYTES`): what one item keeps of the largest text, here. A round's
    making is held to `MAX_ROUND_BYTES` in all (`tests/test_lock_exemption_bounds.py`)."""
    items, sent = item_bytes(mode, tmp_path, monkeypatch)
    each = sent / items
    least, most = ITEM_BYTES[mode]
    print(
        f"{mode}: {items} items, {sent} bytes, {each:.0f} an item, {MAX_ITEMS * each:,.0f} "
        f"for {MAX_ITEMS:,}"
    )
    assert least <= each <= most, (mode, items, sent)
