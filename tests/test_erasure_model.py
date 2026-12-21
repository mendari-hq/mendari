# SPDX-License-Identifier: Apache-2.0
"""The recovery journal's erasures under histories drawn from seeds (`tests/sim/erasure_model.py`
says what runs, the five invariants and what is left out).

    uv run pytest tests/test_erasure_model.py                              # the seeds of the suite
    MENDARI_ERASURE_HISTORIES=3000 uv run pytest -n 6 tests/test_erasure_model.py   # many more
    MENDARI_ERASURE_SEEDS=41,977 uv run pytest tests/test_erasure_model.py  # these again

A history that breaks an invariant prints its seed and every step of it. Synthetic data."""

from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from mendari import Agent
from mendari.core.recovery import erasures, lane
from mendari.core.recovery.lane import ErasureLane
from mendari.core.recovery.records import Recorded
from mendari.evals.written import WrittenRun
from tests.conftest import POSTGRES_URL
from tests.sim.erasure_model import Parts, Violation, history, kept_history
from tests.test_erasure_restore import the_run, writer_agent

__all__ = ["the_run", "writer_agent"]  # fixtures

HERE = {"sqlite": 80, "postgres": 6}  # the suite's histories, on each database
GROUP = 10  # histories a test


def seeds(kind: str) -> list[list[int]]:
    named = os.environ.get("MENDARI_ERASURE_SEEDS", "")
    if named:
        return [[int(one)] for one in named.split(",")]
    count = int(os.environ.get("MENDARI_ERASURE_HISTORIES", "0")) or HERE[kind]
    first = int(os.environ.get("MENDARI_ERASURE_FROM", "0"))
    return [
        list(range(at, min(at + GROUP, first + count))) for at in range(first, first + count, GROUP)
    ]


CASES = [(kind, group) for kind in HERE for group in seeds(kind)]


@pytest.mark.parametrize("kind, group", CASES, ids=[f"{kind}-{group[0]}" for kind, group in CASES])
def test_no_history_breaks_an_invariant(
    kind: str, group: list[int], tmp_path: Path, triage_agent: Agent, writer_agent: Agent,
    the_run: WrittenRun,
) -> None:  # fmt: skip
    if kind == "postgres" and not POSTGRES_URL:
        pytest.skip("set MENDARI_TEST_DATABASE_URL to run the Postgres backend tests")
    parts = Parts(triage_agent, writer_agent, the_run)
    for seed in group:
        history(tmp_path / str(seed), kind, parts, seed)


@pytest.mark.parametrize("kind, group", CASES, ids=[f"{kind}-{group[0]}" for kind, group in CASES])
def test_no_restore_from_the_database_kept_breaks_one(
    kind: str, group: list[int], tmp_path: Path, triage_agent: Agent, writer_agent: Agent,
    the_run: WrittenRun,
) -> None:  # fmt: skip
    if kind == "postgres" and not POSTGRES_URL:
        pytest.skip("set MENDARI_TEST_DATABASE_URL to run the Postgres backend tests")
    parts = Parts(triage_agent, writer_agent, the_run)
    for seed in group:
        kept_history(tmp_path / str(seed), kind, parts, seed)


def test_a_fault_in_reading_the_database_kept_is_found(
    tmp_path: Path, triage_agent: Agent, writer_agent: Agent, the_run: WrittenRun,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    """An event is passed over where the row it is of was lost since."""
    whole = erasures._erasing

    def with_its_row(db: Any, after: int) -> Any:
        for event in whole(db, after):
            note = event[3].get("note_id")
            if note is None or db.all("SELECT id FROM notes WHERE id = ?", (note,)):
                yield event

    monkeypatch.setattr(erasures, "_erasing", with_its_row)
    parts = Parts(triage_agent, writer_agent, the_run)
    with pytest.raises(Violation, match=r"^K: "):
        for seed in range(60):
            kept_history(tmp_path / str(seed), "sqlite", parts, seed)


def test_a_search_for_what_the_backup_ended_at_is_found(
    tmp_path: Path, triage_agent: Agent, writer_agent: Agent, the_run: WrittenRun,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    """The last event both chains hold is searched for though it is known: an older page of the
    kept trail is then read, and it can be damaged."""
    whole = erasures.shared
    monkeypatch.setattr(erasures, "shared", lambda kept, mine, _=None: whole(kept, mine))
    parts = Parts(triage_agent, writer_agent, the_run)
    with pytest.raises(Violation, match=r"^[KE]: "):
        for seed in range(60):
            kept_history(tmp_path / str(seed), "sqlite", parts, seed)


def test_a_seed_is_a_history(
    tmp_path: Path, triage_agent: Agent, writer_agent: Agent, the_run: WrittenRun
) -> None:
    parts = Parts(triage_agent, writer_agent, the_run)
    once, again = (history(tmp_path / n, "sqlite", parts, 3).steps for n in ("once", "again"))
    assert once == again and len(once) > 50


# Rules taken away, each quick to find: the model can still fail. The proof with the
# faults two reviews found is in the plan (notes/plans/e7-erasure-after-restore.md).
PLANTED: dict[str, tuple[Any, str, Callable[..., Any]]] = {
    "what the renewals left out is not looked for": (
        ErasureLane,
        "_named",
        lambda since: list(since[0].operations),
    ),
    "what a stopped process left is never ended": (ErasureLane, "settle", lambda *_: 0),
    "a generation's number says whose journal a store is in": (
        lane,
        "_own",
        lambda row, _: 0 if row is None else row["generation"],
    ),
    "a process with no settings erases unheard": (Recorded, "opened", lambda *_: None),
}


@pytest.mark.parametrize("what", PLANTED)
def test_a_planted_fault_is_found(
    what: str, tmp_path: Path, triage_agent: Agent, writer_agent: Agent, the_run: WrittenRun,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    parts = Parts(triage_agent, writer_agent, the_run)
    owner, name, planted = PLANTED[what]
    monkeypatch.setattr(owner, name, staticmethod(planted))
    with pytest.raises(Violation, match=r"^[SLRN]: ") as found:
        for seed in range(100):
            history(tmp_path / str(seed), "sqlite", parts, seed)
    assert "begins: " in str(found.value) and f"seed {seed} on sqlite" in str(found.value)
