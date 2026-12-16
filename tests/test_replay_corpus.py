# SPDX-License-Identifier: Apache-2.0
"""The replay corpus (`tests/vectors/replay/`, `scripts/replay_corpus.py`): its index and files
hold, the sets it can make again here are what it holds, every case replays through the command
line as the specification says, and each negative control fails the check."""

from __future__ import annotations

import importlib.util
import json
import shutil
from collections.abc import Callable
from pathlib import Path
from types import ModuleType
from typing import Any
from unittest.mock import patch

import pytest

from mendari import __version__
from tests.conftest import ROOT
from tests.support.older import LATEST


def _script() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "replay_corpus", ROOT / "scripts" / "replay_corpus.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


corpus = _script()


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    copied = tmp_path / "replay"
    shutil.copytree(corpus.FOLDER, copied)
    return copied


def _reindex(folder: Path, edit: Callable[[dict[str, Any]], None] = lambda index: None) -> str:
    """The index made to list the folder's files as they are now (after `edit`), and its new
    digest: a control that gets past the digests must be caught by a later check."""
    index = json.loads((folder / corpus.INDEX).read_bytes())
    edit(index)
    for entry in index["sets"].values():
        for name, item in entry["files"].items():
            item["sha256"] = corpus.sha256((folder / name).read_bytes())
    data = corpus._pretty(index)
    (folder / corpus.INDEX).write_bytes(data)
    return str(corpus.sha256(data))


def _fails(folder: Path, pin: str, said: str, **options: Any) -> None:
    options = {"derive": (), "runner": None, **options}
    with pytest.raises(corpus.CorpusError, match=said):
        corpus.check(folder, pin, **options)


def test_the_corpus_holds_and_replays_with_no_historical_mismatch() -> None:
    report = corpus.check()
    assert report["files"] == 15 and report["derived"] >= 11
    assert report["historical_mismatches"] == 0 and report["policy_changes"] == 0
    assert report["legacy"] == 5 and report["rows"] == 2 * (600 + 3 + 4 + 4)
    assert report["no_policy"] == 4 and report["same"] == report["rows"] - 4
    # The order-sensitive case: recorded under one profile at seed 0 and replayed under the
    # other, a runtime difference, never a policy change.
    other = {corpus.LEFT: "compensated64-1", corpus.COMPENSATED: "left64-1"}[report["target"]]
    assert report["runtime_cases"] == [
        f"candidate/{other}/seed-0.jsonl:filled",
        f"candidate/{other}/seed-0.jsonl:below",
    ]


def test_the_reducers_are_the_adrs() -> None:
    from mendari.core import replay_arithmetic as math64

    # ADR-0040: [a, b, c, a] over 0.1, 0.2, 0.3 visited c, a, b sums high left to right.
    assert corpus.left64([0.3, 0.1, 0.2]) == 0.6000000000000001
    assert corpus.compensated64([0.3, 0.1, 0.2]) == 0.6
    assert corpus.left64([0.3, 0.2, 0.1]) == corpus.compensated64([0.3, 0.2, 0.1]) == 0.6
    for terms in ([0.1, 0.2, 0.3], [0.25], [0.7, 0.1, 0.1, 0.1], [1e-17, 0.5, 1e-17]):
        for profile, reduce in corpus.REDUCERS.items():
            assert reduce(terms) == math64.total(terms, profile), (profile, terms)


def test_a_mutated_old_case_fails(folder: Path) -> None:
    path = folder / LATEST.version / "auto.json"
    path.write_bytes(path.read_bytes().replace(b'"AUTO"', b'"BLOCK"', 1))
    _fails(folder, corpus.INDEX_SHA256, "auto.json: not the file the index lists")
    pin = _reindex(folder)
    _fails(folder, pin, "auto.json: not what the observation gives", derive=(LATEST.version,))


def test_candidate_version_cannot_rewrite_the_frozen_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests import test_policy_replay

    monkeypatch.setattr(test_policy_replay, "__version__", "9.9.9")
    name = f"{corpus.RELEASED}/{corpus.REFUSAL}.json"
    assert corpus.legacy_files()[name] == (corpus.FOLDER / name).read_bytes()


def test_a_mutated_candidate_fails_its_historical_replay(folder: Path) -> None:
    path = folder / "candidate" / "left64-1" / "fixtures.jsonl"
    path.write_bytes(path.read_bytes().replace(b'"outcome":"HUMAN_REVIEW"', b'"outcome":"AUTO"', 1))
    pin = _reindex(folder)
    _fails(folder, pin, "a historical result differs", runner=corpus.in_process)


def test_a_dropped_case_fails(folder: Path) -> None:
    path = folder / "candidate" / "compensated64-1" / "seed-2.jsonl"
    path.write_bytes(b"".join(path.read_bytes().splitlines(keepends=True)[:-1]))
    pin = _reindex(folder)
    _fails(folder, pin, "its members are not its listed cases")

    def unlist(index: dict[str, Any]) -> None:
        index["sets"]["candidate"]["files"]["candidate/compensated64-1/seed-2.jsonl"]["cases"].pop()

    pin = _reindex(folder, unlist)
    _fails(folder, pin, "not every case was replayed", runner=corpus.in_process)


def test_a_duplicated_case_fails(folder: Path) -> None:
    path = folder / "candidate" / "left64-1" / "seed-0.jsonl"
    lines = path.read_bytes().splitlines(keepends=True)
    path.write_bytes(b"".join([*lines, lines[0]]))

    def twice(index: dict[str, Any]) -> None:
        cases = index["sets"]["candidate"]["files"]["candidate/left64-1/seed-0.jsonl"]["cases"]
        cases.append(cases[0])

    pin = _reindex(folder, twice)
    _fails(folder, pin, "a case id is listed twice")


def test_a_gate_constant_changed_in_the_candidate_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    from mendari.core import policy, replay
    from mendari.core.spec import Effect

    installed = replay._candidate

    def stricter(facts: Any, profile: str) -> dict[str, Any]:
        # A write needs a person, in the candidate only: the historical evaluator is untouched.
        with patch.dict(policy.EFFECT_GATES, {Effect.WRITE: policy.Gate.PERSON}):
            return installed(facts, profile)

    monkeypatch.setattr(replay, "_candidate", stricter)
    _fails(
        corpus.FOLDER,
        corpus.INDEX_SHA256,
        "the candidate changes a policy result",
        runner=corpus.in_process,
    )


def test_an_edited_index_digest_fails(folder: Path) -> None:
    index = json.loads((folder / corpus.INDEX).read_bytes())
    item = index["sets"][LATEST.version]["files"][f"{LATEST.version}/review.json"]
    item["sha256"] = "0" * 64
    data = corpus._pretty(index)
    (folder / corpus.INDEX).write_bytes(data)
    _fails(folder, corpus.INDEX_SHA256, "the index is not the one pinned")
    _fails(folder, corpus.sha256(data), "review.json: not the file the index lists")


def test_an_unlisted_file_fails(folder: Path) -> None:
    (folder / "candidate" / "left64-1" / "extra.jsonl").write_bytes(b"{}\n")
    _fails(folder, corpus.INDEX_SHA256, "files the index does not list")


@pytest.mark.parametrize(
    ("planted", "said"),
    [
        (b',"salt":"AAAA"', "a word the corpus never holds"),
        (b',"token":"x"', "a key the corpus never holds"),
        (b',"input":{"n":1}', "holds an input"),
        (b',"evidence":["x"]', "holds evidence"),
    ],
)
def test_no_file_holds_input_notes_salts_or_tokens(folder: Path, planted: bytes, said: str) -> None:
    path = folder / LATEST.version / "expected.json"
    data = path.read_bytes()
    path.write_bytes(data.replace(b'"cases": {', b'"cases": {"x": {"y": 0' + planted + b"},", 1))
    pin = _reindex(folder)
    _fails(folder, pin, said)


def test_no_file_holds_a_demo_message(folder: Path) -> None:
    from mendari.evals.harness import load_dataset

    dataset = load_dataset(ROOT / "agents/portal-message-agent/data/test.jsonl", name="test")
    text = dataset.records[7]["input"]["message"]["body"]
    with (folder / corpus.README).open("a") as appended:
        appended.write(text + "\n")

    def readme(index: dict[str, Any]) -> None:
        index["readme_sha256"] = corpus.sha256((folder / corpus.README).read_bytes())

    pin = _reindex(folder, readme)
    _fails(folder, pin, "holds a demo message's text")


def test_the_candidate_set_is_unfrozen_and_says_so() -> None:
    index = json.loads((corpus.FOLDER / corpus.INDEX).read_bytes())
    assert LATEST.version == corpus.RELEASED
    observation = ROOT / "tests" / "contracts" / "releases" / LATEST.version / "decisions.json"
    assert observation == corpus.OBSERVATION
    assert set(index["sets"]) == {LATEST.version, "candidate"}
    assert index["sets"][LATEST.version]["frozen"] is True
    assert index["sets"]["candidate"]["frozen"] is False
    assert (
        "**The candidate set is unreleased and not frozen.**"
        in (corpus.FOLDER / corpus.README).read_text()
    )
    assert index["coverage"]["branches"] == {"policy": 1218, "refused": 2, "unreadable": 2}


def _another_engine(folder: Path) -> None:
    """The trial's kept files, as a release before this one left them."""
    for path in folder.glob("candidate/*/seed-*.jsonl"):
        path.write_bytes(
            path.read_bytes().replace(b'"engine":"%s"' % __version__.encode(), b'"engine":"0.0.1"')
        )


def test_writing_never_keeps_a_trial_of_another_release(
    folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(corpus, "FOLDER", folder)
    monkeypatch.setenv("PYTHONHASHSEED", "1")  # no seed of the corpus: every trial set is kept
    assert corpus.write([]) == corpus.INDEX_SHA256
    _another_engine(folder)
    before = {path: path.read_bytes() for path in folder.rglob("*") if path.is_file()}
    with pytest.raises(corpus.CorpusError, match=r"left64/1, seed 0.*--python"):
        corpus.write([])
    assert {path: path.read_bytes() for path in folder.rglob("*") if path.is_file()} == before


def test_a_corpus_of_two_releases_fails(folder: Path) -> None:
    _another_engine(folder)
    pin = _reindex(folder)
    _fails(folder, pin, "more than one engine")
