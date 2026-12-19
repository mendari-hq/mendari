# SPDX-License-Identifier: Apache-2.0
"""The replay corpus (`tests/vectors/replay/`, `scripts/replay_corpus.py`): its index and files
hold, its candidate set is what this tree's writer stores, every case replays through the command
line as the specification says, a frozen set of the previous release tag cannot change, and each
negative control fails the check. Making a set with a real wheel is CI's job `policy-replay`;
here the wheel's run is this tree's writer, and what is refused before and after it is tested."""

from __future__ import annotations

import importlib.util
import inspect
import json
import os
import shutil
import subprocess
import sys
from collections import Counter, defaultdict
from collections.abc import Callable
from pathlib import Path
from types import ModuleType
from typing import Any, Literal, get_args, get_origin
from unittest.mock import patch

import pytest

from mendari import __version__
from tests.conftest import ROOT
from tests.support.older import LATEST


def _script(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # a dataclass finds its module there
    spec.loader.exec_module(module)
    return module


corpus = _script("replay_corpus")
writer = _script("replay_corpus_writer")
SAME_TAG = {"tag": "v0.0.0", "sets": []}
# What the store of one run counts: the demo, the trial's four and the fixtures.
STORE = {
    "verified": True,
    "decisions": 600 + 4 + 85,
    "scan": {"same": 683, "no_policy": 4, "unavailable": 2},
}


def _index(folder: Path = corpus.FOLDER) -> dict[str, Any]:
    index: dict[str, Any] = json.loads((folder / corpus.INDEX).read_bytes())
    return index


# The set this tree's wheel writes: `candidate`, or this version's own from its release commit
# until the next change to what a record holds.
CURRENT = corpus.current(_index(), __version__)


@pytest.fixture(scope="module")
def basis(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, str]:
    """The committed corpus with the current set as its candidate, and its index's digest: the
    same files, unless a release has frozen that set. Then the candidate is a copy beside it, since
    the release's tag requires the frozen one. The controls all start from it."""
    copied = tmp_path_factory.mktemp("corpus") / "replay"
    shutil.copytree(corpus.FOLDER, copied)
    if CURRENT == "candidate":
        return copied, corpus.INDEX_SHA256
    shutil.copytree(copied / CURRENT, copied / "candidate")
    index = _index(copied)
    entry = index["sets"][CURRENT]
    path = copied / "candidate" / corpus.EXPECTED
    path.write_text(path.read_text().replace(f'"{CURRENT}/', '"candidate/'))
    files = {f"candidate/{n.partition('/')[2]}": item for n, item in entry["files"].items()}
    index["sets"]["candidate"] = {**entry, "files": files, "frozen": False}
    (copied / corpus.INDEX).write_bytes(corpus._pretty(index))
    return copied, _reindex(copied)


@pytest.fixture
def folder(basis: tuple[Path, str], tmp_path: Path) -> Path:
    copied = tmp_path / "replay"
    shutil.copytree(basis[0], copied)
    return copied


@pytest.fixture
def pin(basis: tuple[Path, str]) -> str:
    return basis[1]


def _reindex(folder: Path, edit: Callable[[dict[str, Any]], None] = lambda index: None) -> str:
    """The index made to list the folder's files as they are now (after `edit`), and its new
    digest: a control that gets past the digests must be caught by a later check."""
    index = _index(folder)
    edit(index)
    for entry in index["sets"].values():
        for name, item in entry["files"].items():
            item["sha256"] = corpus.sha256((folder / name).read_bytes())
    data = corpus._pretty(index)
    (folder / corpus.INDEX).write_bytes(data)
    return str(corpus.sha256(data))


def _respecified(folder: Path, set_name: str = "candidate") -> str:
    """The folder's index and expected results written again from its files, as somebody who
    edits a record and then everything that speaks of it would."""
    index = _index(folder)
    entry = index["sets"][set_name]
    files = {name: (folder / name).read_bytes() for name in entry["files"]}
    ids = {name: item["cases"] for name, item in entry["files"].items()}
    expected = f"{set_name}/{corpus.EXPECTED}"
    (folder / expected).write_bytes(corpus.expected_of(files, ids))
    return _reindex(folder, lambda i: i["sets"][set_name].update(corpus.described(files)))


def _fails(folder: Path, pin: str, said: str, **options: Any) -> None:
    with pytest.raises(corpus.CorpusError, match=said):
        corpus.check(folder, pin, **{"runner": None, **options})


def _rows(entry: dict[str, Any]) -> int:
    """How many records a set of the index lists."""
    files = entry["files"].items()
    return sum(len(item["cases"]) for name, item in files if name.endswith(".jsonl"))


def test_the_corpus_holds_and_replays_with_no_mismatch_and_no_policy_change() -> None:
    report = corpus.check()
    made = {name: e for name, e in _index()["sets"].items() if name != corpus.LEGACY}
    sets = sorted(made)  # each made by a wheel, with the cases of its own time
    assert CURRENT in sets and report["files"] == 6 + len(sets) * (2 * 4 + 1)
    assert report["historical_mismatches"] == 0 and report["policy_changes"] == 0
    assert report["legacy"] == 5 and report["rows"] == sum(map(_rows, made.values()))
    branches = sum((Counter(e["coverage"]["branches"]) for e in made.values()), Counter())
    assert report["no_policy"] == branches["refused"] + branches["unreadable"]
    assert report["unavailable"] == branches["unavailable"] == len(sets) * 4
    assert report["same"] == branches["policy"]
    # The order-sensitive case: recorded under one profile at seed 0 and replayed under the
    # other, a runtime difference, never a policy change.
    other = {corpus.LEFT: "compensated64-1", corpus.COMPENSATED: "left64-1"}[report["target"]]
    assert report["runtime_cases"] == [
        f"{name}/{other}/seed-0.jsonl:{case}" for name in sets for case in ("filled", "below")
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


@pytest.mark.usefixtures("release_agents")
def test_the_current_set_is_what_this_trees_writer_stores(tmp_path: Path) -> None:
    """The quick form of what CI does with the built wheel: a change to what a decision's record
    holds fails here until the candidate set is made again (the README says how)."""
    found, store = writer.written(tmp_path / "corpus.db")
    profile = corpus.target_profile()
    seeds = [str(seed) for seed in corpus.SEEDS if str(seed) == os.environ.get("PYTHONHASHSEED")]
    for file in ("demo", "fixtures", *(f"seed-{seed}" for seed in seeds)):
        name = corpus._name(CURRENT, profile, file)
        kind = file.partition("-")[0]
        made = b"".join(row.record.encode() + b"\n" for row in found if row.file == kind)
        if made != (corpus.FOLDER / name).read_bytes():
            pytest.fail(f"{name}: not what this tree writes: make the candidate set again")
    assert store == STORE


def test_the_writer_refuses_to_run_from_the_source_tree() -> None:
    done = subprocess.run(
        [sys.executable, "-B", "-P", "-s", str(corpus.WRITER)],
        env={**os.environ, "PYTHONPATH": str(ROOT / "src")},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert done.returncode == 2 and not done.stdout
    assert "an installed wheel, not a source tree" in done.stderr


def _literals(annotation: Any) -> set[str]:
    """The closed list a field of the member's format takes, however it is wrapped."""
    if get_origin(annotation) is Literal:
        return set(get_args(annotation))
    return set().union(*(_literals(inner) for inner in get_args(annotation)), set())


def test_the_current_set_covers_every_code_cause_and_cap_the_format_has() -> None:
    """The lists are the format's own (`core/replay_wire.py`): a stop added to it has no record
    here until a fixture is written for it, and a frozen set can gain none."""
    from mendari.core import replay_wire as wire

    coverage = _index()["sets"][CURRENT]["coverage"]
    assert coverage["branches"] == {
        "policy": 2 * (600 + 8 + 79),
        "refused": 4,
        "unavailable": 4,
        "unreadable": 4,
    }
    assert coverage["omissions"] == {"bounds": 2, "no_basis": 2}
    step = wire.Step.model_fields
    assert coverage["reasons"].keys() == _literals(step["code"].annotation)
    assert coverage["causes"].keys() == _literals(step["causes"].annotation)
    assert coverage["caps"].keys() == _literals(wire.Cap.model_fields["kind"].annotation)


def test_the_fixtures_hold_every_kind_of_fact_the_policy_reads() -> None:
    from mendari.core import replay_wire as wire

    found: dict[str, set[Any]] = defaultdict(set)
    for line in corpus._lines((corpus.FOLDER / CURRENT / "left64-1/fixtures.jsonl").read_bytes()):
        facts = json.loads(line)["policy_replay"].get("facts")
        if facts is None or facts["evaluation"] is None:
            continue
        policy = facts["evaluation"]
        found["risk"].add(policy["risk"])
        found["holds"].update(policy["holds"])
        found["origin"].update(policy["origin"])
        found["category"].update(item["category"] for item in policy["failures"])
        found["state"].update(item["state"] for item in facts["upstream"])
        found["version"].update(item["version"] for item in facts["upstream"])
        found["allowed"].add((policy["governance"] or {}).get("allow_auto"))
        for proposal in policy["proposals"]:
            for key in ("effect", "refusal", "disputed", "free_text", "allow_auto"):
                found[key].add(proposal[key])
    fields = (
        (wire.Evaluation, "holds"),
        (wire.Evaluation, "origin"),
        (wire.Failure, "category"),
        (wire.Upstream, "state"),
        (wire.Upstream, "version"),
        (wire.Proposal, "effect"),
        (wire.Proposal, "refusal"),
    )
    for model, key in fields:
        assert found[key] - {None} == _literals(model.model_fields[key].annotation), key
    assert found["risk"] == set(range(5)) and found["allowed"] == {None, True, False}
    for key in ("disputed", "free_text", "allow_auto"):
        assert found[key] == {True, False}, key


def test_the_cases_the_script_names_are_the_writers() -> None:
    assert tuple(corpus.FIXTURES) == writer.FIXTURE_CASES
    assert corpus.TRIAL == writer.TRIAL
    decided = {case for case, said in corpus.FIXTURES.items() if said is None}
    assert decided == corpus.OMITTED.keys()


def test_a_fixture_decided_otherwise_than_the_specification_says_is_refused(folder: Path) -> None:
    """With every digest made again: a cap that never applied cannot be recorded as that cap's."""
    path = folder / "candidate" / "left64-1" / "fixtures.jsonl"
    lines = path.read_bytes().splitlines(keepends=True)
    at = list(corpus.FIXTURES).index("site-code")
    assert b'"code":"translated"' in lines[at]
    lines[at] = lines[at].replace(b'"code":"translated"', b'"code":"canned"')
    path.write_bytes(b"".join(lines))

    def described(index: dict[str, Any]) -> None:
        entry = index["sets"]["candidate"]
        entry.update(
            corpus.described({name: (folder / name).read_bytes() for name in entry["files"]})
        )

    _fails(folder, _reindex(folder, described), "site-code: not decided as the specification")


# An edited, missing or extra file.


def test_a_mutated_old_case_fails(folder: Path, pin: str) -> None:
    path = folder / corpus.LEGACY / "auto.json"
    path.write_bytes(path.read_bytes().replace(b'"AUTO"', b'"BLOCK"', 1))
    _fails(folder, pin, "auto.json: not the file the index lists")
    _fails(folder, _reindex(folder), "auto.json: not what the observation gives")


def test_candidate_version_cannot_rewrite_the_frozen_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests import test_policy_replay

    monkeypatch.setattr(test_policy_replay, "__version__", "9.9.9")
    name = f"{corpus.LEGACY}/{corpus.REFUSAL}.json"
    assert corpus.legacy_files()[name] == (corpus.FOLDER / name).read_bytes()


def test_an_edited_record_fails_at_each_layer(folder: Path, pin: str) -> None:
    name = "candidate/left64-1/demo.jsonl"
    path = folder / name
    edited = path.read_bytes().replace(b'"outcome":"HUMAN_REVIEW"', b'"outcome":"AUTO"')
    assert edited != path.read_bytes()
    path.write_bytes(edited)
    _fails(folder, pin, "demo.jsonl: not the file the index lists")
    _fails(folder, _reindex(folder), "expected.json is not what the specification gives")
    respecified = _respecified(folder)
    _fails(folder, respecified, "a historical result differs", runner=corpus.in_process)


@pytest.mark.parametrize(
    "name", ["0.5.2/shadow.json", "candidate/left64-1/seed-2.jsonl", "candidate/expected.json"]
)
def test_a_missing_file_fails(folder: Path, name: str, pin: str) -> None:
    (folder / name).unlink()
    _fails(folder, pin, "or lacks some")

    def unlist(index: dict[str, Any]) -> None:
        del index["sets"][name.split("/")[0]]["files"][name]

    said = "not what the observation gives" if name.startswith("0.5.2") else "not a whole set"
    _fails(folder, _reindex(folder, unlist), said)


def test_an_unlisted_file_fails(folder: Path, pin: str) -> None:
    (folder / "candidate" / "left64-1" / "extra.jsonl").write_bytes(b"{}\n")
    _fails(folder, pin, "files the index does not list")


def test_a_dropped_case_fails(folder: Path) -> None:
    name = "candidate/compensated64-1/seed-2.jsonl"
    path = folder / name
    path.write_bytes(b"".join(path.read_bytes().splitlines(keepends=True)[:-1]))
    _fails(folder, _reindex(folder), "its records are not its listed cases")

    def unlist(index: dict[str, Any]) -> None:
        index["sets"]["candidate"]["files"][name]["cases"].pop()

    _fails(folder, _reindex(folder, unlist), "its cases are not the corpus's")


def test_a_duplicated_case_fails(folder: Path) -> None:
    name = "candidate/left64-1/seed-0.jsonl"
    path = folder / name
    lines = path.read_bytes().splitlines(keepends=True)
    path.write_bytes(b"".join([*lines[:-1], lines[0]]))
    _fails(folder, _reindex(folder), "one decision is there twice")

    def twice(index: dict[str, Any]) -> None:
        cases = index["sets"]["candidate"]["files"][name]["cases"]
        cases[-1] = cases[0]

    _fails(folder, _reindex(folder, twice), "a case id is listed twice")


def test_an_edited_index_digest_fails(folder: Path, pin: str) -> None:
    index = _index(folder)
    index["sets"][corpus.LEGACY]["files"]["0.5.2/review.json"]["sha256"] = "0" * 64
    data = corpus._pretty(index)
    (folder / corpus.INDEX).write_bytes(data)
    _fails(folder, pin, "the index is not the one pinned")
    _fails(folder, corpus.sha256(data), "review.json: not the file the index lists")


def test_records_of_two_releases_fail(folder: Path) -> None:
    for path in folder.glob("candidate/*/seed-*.jsonl"):
        engine = b'"engine":"%s"' % __version__.encode()
        path.write_bytes(path.read_bytes().replace(engine, b'"engine":"0.0.1"'))
    _fails(folder, _reindex(folder), "more than one engine")


def test_an_omission_under_another_code_or_case_fails(folder: Path) -> None:
    path = folder / "candidate" / "left64-1" / "fixtures.jsonl"
    path.write_bytes(path.read_bytes().replace(b'"code":"bounds"', b'"code":"no_basis"'))

    def described(index: dict[str, Any]) -> None:
        entry = index["sets"]["candidate"]
        entry.update(
            corpus.described({name: (folder / name).read_bytes() for name in entry["files"]})
        )

    _fails(folder, _reindex(folder, described), "omitted-bounds: not stored as bounds")


# No policy change, whatever the set.


@pytest.fixture
def stricter(monkeypatch: pytest.MonkeyPatch) -> None:
    """A write needs a person, in the candidate only: the historical evaluator is untouched."""
    from mendari.core import policy, replay
    from mendari.core.spec import Effect

    installed = replay._candidate

    def changed(facts: Any, profile: str) -> dict[str, Any]:
        with patch.dict(policy.EFFECT_GATES, {Effect.WRITE: policy.Gate.PERSON}):
            return installed(facts, profile)

    monkeypatch.setattr(replay, "_candidate", changed)


@pytest.mark.usefixtures("stricter")
def test_a_policy_changed_in_the_candidate_fails(folder: Path, pin: str) -> None:
    _fails(
        folder,
        pin,
        "the candidate changes a policy result",
        runner=corpus.in_process,
    )


# One edit of the policy each, and the first fixture that refuses it: every one lets a decision be
# more automated, or an action be released, than the specification allows.
LOOSER = [
    ("_caps", "not label_policy.allow_auto", "False", "ordinal-zero"),
    ("_caps", "if failures:", "if False:", "failure-elsewhere"),
    ("_caps", "running not in allowed", "False", "variant-other"),
    ("_caps", "level <= MAX_AUTONOMOUS_RISK", "True", "risk-2"),
    ("_caps", "level in OVERRIDABLE_RISK", "True", "risk-4-approved"),
    ("_caps", " and governance.allow_auto", "", "risk-2-refused"),
    ("_cap", "if site_code:", "if False:", "site-code"),
    ("_cap", "for limit in not_offered:", "for limit in ():", "not-offered"),
    ("_cap", "if canned is not None:", "if False:", "canned"),
    ("_cap", "return Outcome.HUMAN_REVIEW", "return outcome", "on-hold"),
    ("lowered", "if result.outcome is Outcome.AUTO", "if False", "provider-capped"),
    ("_action_capped", "if result.outcome is Outcome.AUTO", "if False", "action-undeclared"),
    ("apply_policy", "blocks_to_person and was_block", "False", "block-unapproved"),
    ("apply_policy", "translated and was_block", "False", "block-site-code"),
    ("apply_policy", "limits and was_block", "False", "block-not-offered"),
    ("apply_policy", "canned is not None and was_block", "False", "block-canned"),
    ("apply_policy", "and recommendation is None", "and False", "no-recommendation"),
    (
        "apply_policy",
        "max(label_policy.auto_threshold, policy",
        "min(0.5, policy",
        "label-threshold",
    ),
    ("apply_policy", "primary.confidence >= auto_at", "True", "auto-under-threshold"),
    (
        "apply_policy",
        "primary.confidence < policy.thresholds.review",
        "False",
        "review-under-threshold",
    ),
    ("matches", "answer.confidence < condition.min_confidence", "False", "rule-under-confidence"),
    ("matches", "answer.value > condition.max_score", "False", "rule-over-score"),
    ("action_stops", "not item.spec.allow_auto", "False", "action-disabled"),
    ("action_stops", 'item.refusal == "invalid_arguments"', "False", "action-invalid"),
    (
        "action_stops",
        "vouched=vouched) is Gate.PERSON",
        "vouched=vouched) is None",
        "review-under-threshold",
    ),
    ("action_stops", "free_text=item.spec.free_text", "free_text=False", "origin-unapproved-words"),
    ("gate_of", "if not vouched:", "if False:", "origin-unapproved"),
    ("gate_of", "free_text and gate is Gate.AUTO", "False", "origin-unapproved-words"),
    ("gate_of", " or not agreed", "", "action-disputed"),
    ("gate_of", "not allow_auto", "False", "action-disabled-draft"),
    ("disposition", "if recommendation is None:", "if False:", "review-under-threshold"),
    ("disposition", 'if review == "pending":', "if False:", "ordinal-zero"),
    ("disposition", "if outcome is Outcome.BLOCK:", "if False:", "block-stands"),
]


@pytest.fixture(scope="module")
def fixtures_only(
    basis: tuple[Path, str], tmp_path_factory: pytest.TempPathFactory
) -> tuple[Path, dict[str, Any]]:
    """The candidate's fixtures alone, of one profile, with what they must give."""
    folder = tmp_path_factory.mktemp("fixtures")
    name = "candidate/left64-1/fixtures.jsonl"
    (folder / name).parent.mkdir(parents=True)
    (folder / name).write_bytes((basis[0] / name).read_bytes())
    expected = json.loads((basis[0] / "candidate" / corpus.EXPECTED).read_bytes())["cases"]
    (folder / "candidate" / corpus.EXPECTED).write_bytes(
        corpus._pretty({"cases": {name: expected[name]}})
    )
    return folder, _index(basis[0])["sets"]["candidate"]


def _replayed(fixtures: tuple[Path, dict[str, Any]]) -> None:
    folder, entry = fixtures
    corpus._replayed_set(folder, "candidate", entry, corpus.in_process, Counter())


def test_a_replay_that_stops_early_is_refused(
    fixtures_only: tuple[Path, dict[str, Any]],
) -> None:
    """What the command prints when it cannot read or judge a row, and when it dies."""
    folder, entry = fixtures_only
    for code, out in ((2, '{"status": "invalid"}\n'), (1, "")):
        with pytest.raises(corpus.CorpusError, match="not every case was replayed"):
            corpus._replayed_set(folder, "candidate", entry, lambda _, r=(code, out): r, Counter())


def test_the_fixtures_alone_replay(fixtures_only: tuple[Path, dict[str, Any]]) -> None:
    _replayed(fixtures_only)


@pytest.mark.parametrize(
    ("function", "old", "new", "case"), LOOSER, ids=[f"{f}-{o}" for f, o, _, _ in LOOSER]
)
def test_a_policy_made_looser_fails_on_the_fixture_of_that_stop(
    fixtures_only: tuple[Path, dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    function: str,
    old: str,
    new: str,
    case: str,
) -> None:
    """The policy's own code with one condition edited, where it is run from."""
    from mendari.core import decision, policy

    source = inspect.getsource(getattr(policy, function))
    assert source.count(old) == 1, "the policy's code moved: write this edit again"
    edited: dict[str, Any] = {}
    # The angle brackets say it is no file: without them coverage looks for one of that name.
    code = compile(source.replace(old, new), f"<{function}>", "exec")
    exec(code, vars(policy), edited)
    for module in (policy, decision):
        if hasattr(module, function):
            monkeypatch.setattr(module, function, edited[function])
    with pytest.raises(corpus.CorpusError, match=f"fixtures.jsonl {case}: a historical result"):
        _replayed(fixtures_only)


def test_a_record_with_another_decisions_member_fails(folder: Path) -> None:
    """Each member replays the same by itself; only the whole record says it is not its own."""
    path = folder / "candidate" / "left64-1" / "seed-2.jsonl"
    records = [json.loads(line) for line in path.read_bytes().splitlines()]
    records[3]["policy_replay"] = records[2]["policy_replay"]
    path.write_text("".join(corpus._canonical(record) + "\n" for record in records))
    _fails(
        folder,
        _respecified(folder),
        "shadow: the record does not replay as its member does",
        runner=corpus.in_process,
    )


# Privacy.


@pytest.mark.parametrize(
    ("planted", "said"),
    [
        (b',"salt":"AAAA"', "a word the corpus never holds"),
        (b',"z":"s\\u0061lt"', "a word the corpus never holds"),
        (b',"z":"CORPUS-PRIVATE-text"', "a word the corpus never holds"),
        (b',"token":"x"', "a key the corpus never holds"),
        (b',"note":"x"', "a key the corpus never holds"),
        (b',"input":{"n":1}', "holds an input"),
        (b',"evidence":["x"]', "holds evidence"),
    ],
)
def test_no_file_holds_input_notes_salts_or_tokens(folder: Path, planted: bytes, said: str) -> None:
    path = folder / corpus.LEGACY / "expected.json"
    data = path.read_bytes()
    path.write_bytes(data.replace(b'"cases": {', b'"cases": {"x": {"y": 0' + planted + b"},", 1))
    _fails(folder, _reindex(folder), said)


def test_no_file_holds_a_demo_message(folder: Path) -> None:
    from mendari.evals.harness import load_dataset

    dataset = load_dataset(ROOT / "agents/portal-message-agent/data/test.jsonl", name="test")
    text = dataset.records[7]["input"]["message"]["body"]
    with (folder / corpus.README).open("a") as appended:
        appended.write(text + "\n")

    def readme(index: dict[str, Any]) -> None:
        index["readme_sha256"] = corpus.sha256((folder / corpus.README).read_bytes())

    _fails(folder, _reindex(folder, readme), "holds a demo message's text")


def test_only_the_candidate_is_unfrozen_and_it_says_so(folder: Path) -> None:
    index = _index()
    frozen = {name: entry["frozen"] for name, entry in index["sets"].items()}
    assert frozen[LATEST.version] is True  # the release tested against has its set
    assert [name for name, held in frozen.items() if not held] in ([], ["candidate"])
    assert (
        "**A candidate set is unreleased and not frozen.**"
        in (corpus.FOLDER / corpus.README).read_text()
    )

    def freeze(index: dict[str, Any]) -> None:
        index["sets"]["candidate"]["frozen"] = True

    _fails(folder, _reindex(folder, freeze), "the candidate is not")


# The previous release tag.


def _git(root: Path, *args: str) -> None:
    identity = ("-c", "user.name=t", "-c", "user.email=t@example.org", "-c", "tag.gpgSign=false")
    subprocess.run(
        ["git", *identity, "-c", "commit.gpgSign=false", *args],
        cwd=root,
        check=True,
        capture_output=True,
    )


@pytest.fixture
def tagged(tmp_path: Path, basis: tuple[Path, str]) -> tuple[Path, Path]:
    """A repository whose last release, v9.0.0, tagged this corpus, and one commit since."""
    root = tmp_path / "repository"
    held = root / corpus.FOLDER.relative_to(ROOT)
    shutil.copytree(basis[0], held)
    _git(root, "init", "--quiet")
    _git(root, "add", ".")
    _git(root, "commit", "--quiet", "-m", "release")
    _git(root, "tag", "v9.0.0")
    _git(root, "commit", "--quiet", "--allow-empty", "-m", "next")
    return root, held


def _frozen(folder: Path) -> list[str]:
    return sorted(name for name, entry in _index(folder)["sets"].items() if entry["frozen"])


def test_a_set_of_the_previous_tag_is_unchanged(tagged: tuple[Path, Path], pin: str) -> None:
    root, held = tagged
    report = corpus.check(held, pin, runner=None, root=root)
    assert report["previous"] == {"tag": "v9.0.0", "sets": _frozen(held)}
    assert corpus.LEGACY in _frozen(held)


def test_a_change_to_a_set_of_the_previous_tag_fails(tagged: tuple[Path, Path]) -> None:
    """With every digest made again, and the observation too: only the tag still says it."""
    root, held = tagged
    path = held / "0.5.2" / "auto.json"
    path.write_bytes(path.read_bytes().replace(b'"AUTO"', b'"BLOCK"', 1))
    reindexed = _reindex(held)
    changed = {f"0.5.2/{file.name}": file.read_bytes() for file in (held / "0.5.2").iterdir()}
    with patch.object(corpus, "legacy_files", lambda: changed):
        _fails(held, reindexed, "0.5.2/auto.json: changed since v9.0.0 froze it", root=root)


def test_a_set_of_the_previous_tag_cannot_be_dropped_thawed_or_extended(
    tagged: tuple[Path, Path], pin: str
) -> None:
    root, held = tagged
    index, files = corpus.verified(held, pin)
    said = "0.5.2: v9.0.0 froze it, and its files are not all here"
    entry = index["sets"]["0.5.2"]
    for other in (
        None,
        {**entry, "frozen": False},
        {**entry, "files": {**entry["files"], "0.5.2/extra.json": {}}},
        {**entry, "files": dict(list(entry["files"].items())[1:])},
    ):
        sets = {name: entry for name, entry in index["sets"].items() if name != "0.5.2"}
        if other is not None:
            sets["0.5.2"] = other
        with pytest.raises(corpus.CorpusError, match=said):
            corpus.unchanged({"sets": sets}, files, root)


def test_the_candidate_of_the_previous_tag_may_change(tagged: tuple[Path, Path], pin: str) -> None:
    root, held = tagged
    index, files = corpus.verified(held, pin)
    moved = {name: data + b"x" if "candidate" in name else data for name, data in files.items()}
    assert corpus.unchanged(index, moved, root)["sets"] == _frozen(held)


def test_a_release_is_compared_with_the_tag_before_its_own(tagged: tuple[Path, Path]) -> None:
    root, _ = tagged
    _git(root, "tag", "v9.1.0")
    assert corpus.previous_tag(root) == "v9.0.0"


def test_a_clone_without_tags_fails(tagged: tuple[Path, Path], pin: str) -> None:
    root, held = tagged
    _git(root, "tag", "-d", "v9.0.0")
    _fails(held, pin, "git describe failed", root=root)


def test_one_set_of_one_tag_is_retired_and_nothing_else() -> None:
    """0.5.2's tag held the legacy set of the release before it, which its own replaced."""
    assert {tag: sorted(sets) for tag, sets in corpus.RETIRED.items()} == {"v0.5.2": ["0.5.1"]}
    with patch.dict(corpus.RETIRED, clear=True):
        index, files = corpus.verified(corpus.FOLDER, corpus.INDEX_SHA256)
        with (
            patch.object(corpus, "previous_tag", lambda root: "v0.5.2"),
            pytest.raises(corpus.CorpusError, match=r"0\.5\.1: v0\.5\.2 froze it"),
        ):
            corpus.unchanged(index, files)


# Making a set with a wheel (`--make`) and comparing one with it (`--compare`).


@pytest.fixture
def wheel(tmp_path: Path) -> Path:
    path = tmp_path / f"mendari-{__version__}-py3-none-any.whl"
    path.write_bytes(b"a wheel's bytes")
    return path


@pytest.fixture
def runs(basis: tuple[Path, str], monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The wheel's two runs on each profile, as the committed candidate says they went: the
    interpreters asked for, in order. A test changes what they give through `corpus.emitted`."""
    started: list[str] = []
    index, files = corpus.verified(*basis)
    listed = index["sets"]["candidate"]["files"]

    def environment(wheel: Any, python: str, folder: Path) -> Path:
        started.append(python)
        return Path(python)

    def emitted(interpreter: Path, seed: int, home: Path) -> Any:
        minor = int(str(interpreter).rpartition(".")[2])
        profile = corpus.profile_of("cpython", 3, minor)
        rows = []
        for file in ("demo", f"seed-{seed}", "fixtures"):
            name = corpus._name("candidate", profile, file)
            for case, line in zip(listed[name]["cases"], files[name].splitlines(), strict=True):
                digest = corpus.sha256(line)
                kind = file.partition("-")[0]
                rows.append(
                    {"file": kind, "case": case, "record": line.decode(), "record_sha256": digest}
                )
        head = {
            "engine": __version__,
            "python": ["cpython", 3, minor],
            "profile": profile,
            "seed": str(seed),
            "store": {**STORE},
        }
        return head, rows

    monkeypatch.setattr(corpus, "environment", environment)
    monkeypatch.setattr(corpus, "emitted", emitted)
    return started


def test_the_candidate_is_made_again_byte_for_byte(
    folder: Path, pin: str, wheel: Path, runs: list[str]
) -> None:
    before = {path: path.read_bytes() for path in folder.rglob("*") if path.is_file()}
    pythons = ["3.11", "3.12", "3.13"]
    assert corpus.make("candidate", wheel, None, pythons, folder) == pin
    assert {path: path.read_bytes() for path in folder.rglob("*") if path.is_file()} == before
    report = corpus.compare("current", wheel, None, pythons, folder=folder, index_sha256=pin)
    assert report["set"] == "candidate" and len(report["same"]) == 8
    assert runs == pythons * 2


NEXT = "99.0.0"  # a version with no set yet


@pytest.fixture
def released(wheel: Path, runs: list[str], monkeypatch: pytest.MonkeyPatch) -> tuple[Path, str]:
    """That version's wheel and its digest: it writes the candidate's records as its own."""
    path = wheel.with_name(f"mendari-{NEXT}-py3-none-any.whl")
    path.write_bytes(b"the release's bytes")
    now = corpus.emitted

    def at_version(*args: Any) -> Any:
        head, rows = now(*args)
        for row in rows:
            row["record"] = row["record"].replace(f'"engine":"{__version__}"', f'"engine":"{NEXT}"')
            row["record_sha256"] = corpus.sha256(row["record"].encode())
        return {**head, "engine": NEXT}, rows

    monkeypatch.setattr(corpus, "emitted", at_version)
    return path, corpus.sha256(path.read_bytes())


def test_a_release_freezes_its_set_and_its_wheel_is_compared_with_it(
    folder: Path,
    released: tuple[Path, str],
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
) -> None:
    """Batch 7's command, then batch 8's."""
    version, (path, digest) = NEXT, released
    pythons = ["3.11", "3.13"]
    frozen = _frozen(folder)
    pin = corpus.make(version, path, f"sha256:{digest}", pythons, folder)
    corpus.verified(folder, pin)
    assert _frozen(folder) == sorted([*frozen, version]) == sorted(_index(folder)["sets"])
    assert not (folder / "candidate").exists()
    with patch.object(corpus, "unchanged", lambda *_: SAME_TAG):
        report = corpus.check(folder, pin, runner=corpus.in_process)
    sets = _index(folder)["sets"]
    made = [entry for name, entry in sets.items() if name != corpus.LEGACY]
    assert report["rows"] == sum(map(_rows, made)) and report["policy_changes"] == 0

    options = {"folder": folder, "index_sha256": pin}
    for named in (version, "current"):
        report = corpus.compare(named, path, digest, pythons, **options)
        assert report["set"] == version and report["sha256"] == digest
    # The published wheel writes one other byte: requirement 7 stays open.
    now = corpus.emitted

    def other(*args: Any) -> Any:
        head, rows = now(*args)
        record = rows[0]["record"].replace('"latency_ms":0.0', '"latency_ms":1.0')
        rows[0].update(record=record, record_sha256=corpus.sha256(record.encode()))
        return head, rows

    with (
        patch.object(corpus, "emitted", other),
        pytest.raises(corpus.CorpusError, match="not what the wheel writes"),
    ):
        corpus.compare(version, path, digest, pythons, **options)

    request.getfixturevalue("stricter")  # a frozen set refuses a policy change as a candidate does
    # This set by itself: the check stops at the first set that differs, and there may be others.
    with pytest.raises(corpus.CorpusError, match=r"^99\.0\.0/.*the candidate changes a policy"):
        corpus._replayed_set(folder, version, sets[version], corpus.in_process, Counter())
    with (
        patch.object(corpus, "unchanged", lambda *_: SAME_TAG),
        pytest.raises(corpus.CorpusError, match="the candidate changes a policy"),
    ):
        corpus.check(folder, pin, runner=corpus.in_process)


def test_a_frozen_set_and_a_new_candidate_are_checked_together(
    folder: Path, wheel: Path, released: tuple[Path, str]
) -> None:
    """`main` after a release, once what a record holds changes: both sets replay and cover."""
    version, (path, digest) = NEXT, released
    pythons = ["3.11", "3.13"]
    corpus.make(version, path, digest, pythons, folder)
    now = corpus.emitted

    def at_this_version(*args: Any) -> Any:
        head, rows = now(*args)
        for row in rows:
            row["record"] = row["record"].replace(f'"engine":"{NEXT}"', f'"engine":"{__version__}"')
            row["record_sha256"] = corpus.sha256(row["record"].encode())
        return {**head, "engine": __version__}, rows

    with patch.object(corpus, "emitted", at_this_version):
        pin = corpus.make("candidate", wheel, None, pythons, folder)
    sets = _index(folder)["sets"]
    assert {version, "candidate"} < sets.keys()
    assert corpus.current(_index(folder), version) == "candidate"
    with patch.object(corpus, "unchanged", lambda *_: SAME_TAG):
        report = corpus.check(folder, pin, runner=corpus.in_process)
    assert report["rows"] == sum(_rows(e) for name, e in sets.items() if name != corpus.LEGACY)


def test_a_releases_set_is_made_again_until_its_tag(
    tagged: tuple[Path, Path], released: tuple[Path, str]
) -> None:
    """A release commit may still change after its set is made; once tagged, its set may not."""
    root, held = tagged
    given = (NEXT, *released, ["3.11", "3.13"], held, root)
    pin = corpus.make(*given)
    (held / NEXT / corpus.EXPECTED).write_bytes(b"{}\n")  # what a change would leave behind
    assert corpus.make(*given) == pin
    assert corpus.verified(held, pin)
    _git(root, "add", ".")
    _git(root, "commit", "--quiet", "-m", "the release")
    _git(root, "tag", f"v{NEXT}")
    with pytest.raises(corpus.CorpusError, match="is released and frozen"):
        corpus.make(*given)
    _git(root, "tag", "-d", f"v{NEXT}")
    _git(root, "tag", "-d", "v9.0.0")
    with pytest.raises(corpus.CorpusError, match="git describe failed"):  # a clone without tags
        corpus.make(*given)


def test_a_wheel_is_checked_before_anything_is_installed(
    folder: Path, pin: str, wheel: Path, runs: list[str]
) -> None:
    digest = corpus.sha256(wheel.read_bytes())
    renamed = wheel.with_name(f"mendari-{__version__}.zip")
    old = wheel.with_name(f"mendari-{corpus.LEGACY}-py3-none-any.whl")
    for copied in (renamed, old):
        copied.write_bytes(wheel.read_bytes())
    for args, said in (
        (("candidate", wheel, "0" * 64), "nothing was installed"),
        (("candidate", renamed, None), "not a wheel of Mendari"),
        (("candidate", wheel.with_name("mendari-9.9.9-py3-none-any.whl"), None), "cannot be read"),
        (("9.9.9", wheel, digest), "not 9.9.9's"),
        (("latest", wheel, digest), "by a release's version"),
        ((__version__, wheel, None), "takes the wheel's --sha256"),
    ):
        with pytest.raises(corpus.CorpusError, match=said):
            corpus.compare(*args, ["3.12"], folder=folder, index_sha256=pin)
        with pytest.raises(corpus.CorpusError, match=said):
            corpus.make(*args, ["3.12"], folder)
    with pytest.raises(corpus.CorpusError, match="no set that a wheel"):
        corpus.compare(corpus.LEGACY, old, digest, ["3.12"], folder=folder, index_sha256=pin)
    assert runs == []


def test_one_profile_is_part_of_a_set_only_when_it_is_said(
    folder: Path, pin: str, wheel: Path, runs: list[str]
) -> None:
    report = corpus.compare(
        "candidate", wheel, None, ["3.13"], partial=True, folder=folder, index_sha256=pin
    )
    assert report["same"] == sorted(corpus.names_of("candidate", [corpus.COMPENSATED]))
    with pytest.raises(corpus.CorpusError, match="both profiles"):
        corpus.compare("candidate", wheel, None, ["3.13"], folder=folder, index_sha256=pin)
    with pytest.raises(corpus.CorpusError, match="both profiles"):
        corpus.make("candidate", wheel, None, ["3.13"], folder)
    assert corpus.verified(folder, pin)


@pytest.mark.parametrize(
    ("what", "said"),
    [
        ("profile", "another arithmetic or hash seed"),
        ("seed", "another arithmetic or hash seed"),
        ("engine", "not the version its name says"),
        ("store", "does not verify"),
        ("digest", "not the record its event chained"),
        ("case", "not the corpus's"),
        ("order", "two runs of the wheel wrote other bytes"),
    ],
)
def test_a_run_that_is_not_what_was_asked_is_refused(
    folder: Path,
    wheel: Path,
    runs: list[str],
    monkeypatch: pytest.MonkeyPatch,
    what: str,
    said: str,
) -> None:
    now = corpus.emitted

    def altered(interpreter: Path, seed: int, home: Path) -> Any:
        head, rows = now(interpreter, seed, home)
        if what == "store":
            head["store"]["verified"] = False
        elif what == "digest":
            rows[3]["record_sha256"] = "0" * 64
        elif what == "case":
            rows.pop()
        elif what == "order" and seed:  # what a hash seed changed where none should
            record = rows[0]["record"].replace('"latency_ms":0.0', '"latency_ms":1.0')
            rows[0].update(record=record, record_sha256=corpus.sha256(record.encode()))
        elif what != "order":
            head[what] = "other"
        return head, rows

    monkeypatch.setattr(corpus, "emitted", altered)
    before = {path: path.read_bytes() for path in folder.rglob("*") if path.is_file()}
    with pytest.raises(corpus.CorpusError, match=said):
        corpus.make("candidate", wheel, None, ["3.11", "3.12"], folder)
    assert {path: path.read_bytes() for path in folder.rglob("*") if path.is_file()} == before


def test_the_command_takes_a_wheel_to_make_or_compare(
    wheel: Path, runs: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    given = ["--compare", "current", "--wheel", str(wheel), "--python", "3.12"]
    assert corpus.main([*given, "--partial"]) == 0
    assert json.loads(capsys.readouterr().out)["set"] == CURRENT
    assert corpus.main(given) == 1
    assert "both profiles" in capsys.readouterr().err
    for wrong in (
        ["--make", "candidate"],
        ["--check", "--wheel", str(wheel)],
        ["--check", "--partial"],
        ["--make", "candidate", "--wheel", str(wheel), "--partial"],
    ):
        with pytest.raises(SystemExit):
            corpus.main(wrong)
