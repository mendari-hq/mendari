# SPDX-License-Identifier: Apache-2.0
"""The proof split over jobs compares as strictly as one capture, and no rerun hides a failure."""

from __future__ import annotations

import copy
import gzip
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from scripts import check_previous_layout as qualification
from scripts import previous_suite as collector
from scripts import previous_suite_evidence as evidence
from scripts import previous_suite_execs as execs

from tests import test_previous_layout as layouts
from tests import test_previous_suite as sample
from tests.support.previous_suite import digest

Document = dict[str, Any]
COMMIT = "c" * 40
LATER = "mendari-engine/7"  # the mark of a tree that raised it past the release's
REASON = "the pooler is Postgres's"
RUN = {
    "GITHUB_RUN_ID": "49776946310",
    "GITHUB_RUN_ATTEMPT": "1",
    "GITHUB_RUN_NUMBER": "1",
    "GITHUB_SHA": COMMIT,
}
MACHINE = {
    "python": "3.12.16",
    "build": "3.12.16 (main)",
    "git": "git version 2.51.0",
    "uv": "uv 0.13.6",
    "node": "v24.11.0",
    "sqlite": "3.50.4",
    "architecture": "x86_64",
    "system": "Ubuntu 24.04",
    "pg_dump": "16.16",
    "image_os": "ubuntu26",
    "image_version": "20261214.1",
}


def _write(path: Path, data: Any) -> None:
    path.write_text(json.dumps(data, sort_keys=True))


def _reviewed(folder: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The recorded inventory and skip list, of the synthetic session's own outcomes."""
    reference = sample.session(collect=True)
    (results,) = sample.session()["reports"].values()
    results[sample.SECOND][0][2] = digest(f"Skipped: {REASON}")
    for backend in evidence.BACKENDS:
        source = {**reference["source"], "postgres_configured": backend == "paired"}
        _write(
            folder / f"{backend}-recorded.json",
            {
                "source_sha256": digest(source),
                "collection_sha256": digest(reference["collection"]),
                "results_sha256": digest(results),
            },
        )
    skips = folder / "skips.json"
    entry = {"tests": 1, "sha256": digest([sample.SECOND])}
    _write(skips, {key: {REASON: entry} for key in evidence.BACKENDS})
    monkeypatch.setattr(evidence, "recorded", lambda backend: folder / f"{backend}-recorded.json")
    monkeypatch.setattr(collector, "reviewed_skips", lambda: skips)
    monkeypatch.setattr(collector, "BEFORE_THE_TAG", {})
    return skips


@pytest.fixture
def proof(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Document:
    """Every cell, sealed as its job would, from the small synthetic sessions."""
    monkeypatch.setattr(evidence, "head", lambda: COMMIT)
    monkeypatch.setattr(evidence, "machine", lambda root: dict(MACHINE))
    for name, value in RUN.items():
        monkeypatch.setenv(name, value)
    downloads = tmp_path / "downloads"
    downloads.mkdir()
    made = tmp_path / "made"
    made.mkdir()
    why = digest(f"Skipped: {REASON}")
    _reviewed(tmp_path, monkeypatch)
    seals: dict[str, str] = {}
    wanted: Document = {}
    for backend in evidence.BACKENDS:
        for fixtures in evidence.FIXTURES:
            whole = made / f"{backend}-{fixtures}"
            run = layouts._cell(whole, fixtures == "expanded")
            if fixtures == "expanded":
                wanted[backend] = run["layout"]["template"]
            for number in (1, 2):
                cell = f"{backend}-{fixtures}-{number}"
                folder = downloads / evidence.artifact(cell)
                folder.mkdir()
                for name in ("collection", f"run-{number}"):
                    text = (whole / f"{name}.json").read_text()
                    document = json.loads(
                        text.replace(f'"skipped", "{"a" * 64}"', f'"skipped", "{why}"')
                    )
                    document["source"]["postgres_configured"] = backend == "paired"
                    _write(folder / f"{name}.json", document)
                seals[cell] = evidence.seal(folder, cell, tmp_path)
    prepared = downloads / evidence.artifact("prepare")
    prepared.mkdir()
    for backend in evidence.BACKENDS:
        for mode in evidence.MODES:
            _write(prepared / f"{backend}-{mode}.json", {"template": f"{backend}-{mode}"})
    controls = {
        f"{backend}-{mode}": dict(evidence.expected_control(mode))
        for backend in ("sqlite", "postgres")
        for mode in evidence.MODES
    }
    _write(
        prepared / "controls.json",
        {
            "format": evidence.CONTROLS,
            "release": collector.release(),
            "templates": evidence.template_digests(prepared),
            "cases": controls,
        },
    )
    seals["prepare"] = evidence.seal(prepared, "prepare", tmp_path)
    monkeypatch.setattr(
        qualification, "template", lambda path, postgres: wanted[path.name.partition("-")[0]]
    )
    return {"downloads": downloads, "seals": seals, "out": tmp_path / "reports"}


def _gather(proof: Document) -> Document:
    return evidence.gather(
        proof["downloads"], proof["seals"], proof["out"], modules=[sample.MODULE], workers=0
    )


def _reseal(proof: Document, cell: str, name: str, change: Any) -> None:
    """What a job would have sealed had it seen this itself: only the comparison can refuse it."""
    folder = proof["downloads"] / evidence.artifact(cell)
    document = json.loads((folder / name).read_text())
    change(document)
    _write(folder / name, document)
    (folder / evidence.SEAL).unlink()
    proof["seals"][cell] = evidence.seal(folder, cell, folder)


def test_the_jobs_evidence_becomes_the_four_pairs_one_capture_writes(proof: Document) -> None:
    found = _gather(proof)
    out = proof["out"]
    assert {path.name for path in out.iterdir()} == {
        *(f"{b}-{f}" for b in evidence.BACKENDS for f in evidence.FIXTURES),
        "sqlite-proposed.json",
        "paired-proposed.json",
    }
    for backend in evidence.BACKENDS:
        base, trial = (
            json.loads((out / f"{backend}-{f}/summary.json").read_text()) for f in evidence.FIXTURES
        )
        assert (base["fixtures"], trial["fixtures"]) == ("ordinary", "template")
        assert base["repetitions"] == trial["repetitions"] == 2
        assert base["results_sha256"] == trial["results_sha256"]
    assert found["run"]["earlier_attempts"] == [] and found["run"]["earlier_dispatches"] == 0
    assert found["seals"] == proof["seals"]
    assert found["cells"]["paired-expanded-2"]["run-2.json"]
    assert set(evidence.CELLS) == set(proof["seals"])


def test_a_pair_keeps_what_the_exec_observer_printed_beside_each_run(proof: Document) -> None:
    """The independent check reads each run from the pair's folder, and derives its record of what
    was executed again from the observer's output: without it there, it refuses every run on a
    template."""
    text, root = "begin\t1\nend\t2\n", (5, 6)
    for number in (1, 2):
        cell = f"sqlite-expanded-{number}"
        folder = proof["downloads"] / evidence.artifact(cell)
        printed, said = execs.raw(folder / f"run-{number}")
        printed.write_bytes(gzip.compress(text.encode()))
        said.write_text("")
        record = execs.read(text, root)
        _reseal(
            proof, cell, f"run-{number}.json", lambda run, record=record: run.update(execs=record)
        )
    _gather(proof)
    for number in (1, 2):
        run = collector.read_run(proof["out"] / "sqlite-expanded", number, evidence.LIMIT)
        assert run["execs"]["root"] == list(root)


@pytest.mark.parametrize(
    "change",
    ["bytes", "added", "removed", "seal", "missing", "extra", "swapped", "link", "unsealed"],
)
def test_evidence_is_what_its_own_job_sealed(proof: Document, change: str) -> None:
    folder = proof["downloads"] / evidence.artifact("paired-expanded-2")
    if change == "bytes":
        (folder / "run-2.json").write_text("{}")
    elif change == "added":
        (folder / "notes.txt").write_text("more")
    elif change == "removed":
        (folder / "run-2.json").unlink()
    elif change == "seal":
        seal = folder / evidence.SEAL
        seal.write_text(seal.read_text() + " ")
    elif change == "missing":
        for path in folder.iterdir():
            path.unlink()
        folder.rmdir()
    elif change == "extra":
        (proof["downloads"] / evidence.artifact("paired-expanded-3")).mkdir()
    elif change == "swapped":
        other = proof["downloads"] / evidence.artifact("paired-expanded-1")
        folder.rename(folder.with_name("aside"))
        other.rename(folder)
        folder.with_name("aside").rename(other)
    elif change == "link":
        (folder / "run-2.json").rename(proof["downloads"].parent / "elsewhere.json")
        (folder / "run-2.json").symlink_to(proof["downloads"].parent / "elsewhere.json")
    else:
        proof["seals"]["paired-expanded-2"] = ""
    with pytest.raises(ValueError):
        _gather(proof)
    assert not proof["out"].exists()


def test_a_later_attempt_says_so_and_never_borrows_an_earlier_one_s_evidence(
    proof: Document, monkeypatch: pytest.MonkeyPatch
) -> None:
    """GitHub's "re-run failed jobs" would keep the passed run and replace the failed one."""
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "3")
    monkeypatch.setenv("GITHUB_RUN_NUMBER", "5")
    with pytest.raises(ValueError, match="attempt"):
        _gather(proof)
    now = evidence.identity()
    assert now["earlier_attempts"] == [1, 2] and now["earlier_dispatches"] == 4
    said = evidence.announcement(now)
    assert "attempt 3" in said and "1, 2" in said and "49776946310" in said
    assert "4 earlier" in said and "remain part of the record" in said
    assert "earlier attempt" not in evidence.announcement({**now, "earlier_attempts": []})
    # Renaming the artifact does not move it to this attempt: its seal names its own.
    for cell in evidence.CELLS:
        old = proof["downloads"] / evidence.artifact(cell).replace("-3-", "-1-", 1)
        old.rename(proof["downloads"] / evidence.artifact(cell))
    with pytest.raises(ValueError, match="attempt"):
        _gather(proof)


@pytest.mark.parametrize("name", list(RUN))
def test_evidence_without_the_run_s_own_identity_is_refused(
    proof: Document, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    for value in ("", "0", "-1", "x; echo"):
        monkeypatch.setenv(name, value)
        with pytest.raises(ValueError):
            evidence.identity()


def _other_outcome(run: Document) -> None:
    run["reports"]["local"][sample.SECOND] = sample.PASSED


def _failed(run: Document) -> None:
    run["reports"]["local"][sample.FIRST][1][1] = "failed"


def _warned(run: Document) -> None:
    run["warnings"] = [sample.WARNING]


def _exited(run: Document) -> None:
    run["controller_returncode"] = 1


@pytest.mark.parametrize("change", [_other_outcome, _failed, _warned, _exited])
@pytest.mark.parametrize("fixtures", ["ordinary", "expanded"])
def test_a_pair_over_two_jobs_is_compared_as_strictly_as_in_one(
    proof: Document, change: Any, fixtures: str
) -> None:
    _reseal(proof, f"paired-{fixtures}-2", "run-2.json", change)
    with pytest.raises(ValueError):
        _gather(proof)


def test_both_jobs_of_a_pair_collect_the_same_inventory(proof: Document) -> None:
    """One capture has a single inventory. Two jobs each have their own, and they are equal."""

    def reorder(document: Document) -> None:
        document["collection"]["selected"].reverse()

    _reseal(proof, "sqlite-ordinary-2", "collection.json", reorder)
    with pytest.raises(ValueError, match="inventor"):
        _gather(proof)


def test_a_skip_nobody_reviewed_is_refused_however_uniform(
    proof: Document, monkeypatch: pytest.MonkeyPatch
) -> None:
    """All eight sessions skip the same test. Only the reviewed list can tell it is one more."""
    _write(proof["out"].parent / "skips.json", {key: {} for key in evidence.BACKENDS})
    with pytest.raises(ValueError, match="reviewed") as refused:
        _gather(proof)
    assert sample.SECOND in str(refused.value)
    assert not proof["out"].exists()


@pytest.mark.parametrize("problem", ["one more", "fewer", "another reason", "another test"])
@pytest.mark.parametrize("backend", evidence.BACKENDS)
def test_skips_are_held_to_the_reviewed_tests_and_reasons(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, backend: str, problem: str
) -> None:
    _reviewed(tmp_path, monkeypatch)
    (results,) = sample.session()["reports"].values()
    skipped = results[sample.SECOND]
    skipped[0][2] = digest(f"Skipped: {REASON}")
    collector.check_outcomes(results, backend, evidence.recorded(backend))
    if problem == "one more":
        results[sample.FIRST] = copy.deepcopy(skipped)
    elif problem == "fewer":
        results[sample.SECOND] = sample.PASSED
    elif problem == "another reason":
        skipped[0][2] = digest("Skipped: pg_dump and pg_restore are not installed")
    else:
        results[sample.FIRST], results[sample.SECOND] = skipped, sample.PASSED
    with pytest.raises(ValueError, match="reviewed"):
        collector.check_outcomes(results, backend, evidence.recorded(backend))


def test_the_outcomes_must_also_be_the_recorded_ones(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same test and reason skipped in its body is another outcome than at its setup."""
    _reviewed(tmp_path, monkeypatch)
    (results,) = sample.session()["reports"].values()
    why = digest(f"Skipped: {REASON}")
    results[sample.SECOND] = [["setup", "passed"], ["call", "skipped", why], ["teardown", "passed"]]
    with pytest.raises(ValueError, match="recorded inventory"):
        collector.check_outcomes(results, "sqlite", evidence.recorded("sqlite"))


@pytest.mark.parametrize("backend", evidence.BACKENDS)
def test_only_what_the_tag_itself_answers_may_differ_from_the_recorded_outcomes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, backend: str
) -> None:
    """CI recorded the named test as skipped before the tag existed. With the tag it must pass."""
    _reviewed(tmp_path, monkeypatch)
    why = "no tag holds a pin"
    named = {collector.release()["version"]: {sample.FIRST: why}}
    monkeypatch.setattr(collector, "BEFORE_THE_TAG", named)
    (results,) = sample.session()["reports"].values()
    results[sample.SECOND][0][2] = digest(f"Skipped: {REASON}")
    path = evidence.recorded(backend)
    before = [["setup", "passed"], ["call", "skipped", digest(f"Skipped: {why}")]]
    before.append(["teardown", "passed"])
    document = json.loads(path.read_text())
    document["results_sha256"] = digest({**results, sample.FIRST: before})
    _write(path, document)
    kept = copy.deepcopy(results)
    collector.check_outcomes(results, backend, path)
    assert results == kept, "the outcomes compared are not changed"

    with pytest.raises(ValueError, match="with the release's tag this test must pass"):
        collector.as_recorded({**results, sample.FIRST: before})
    with pytest.raises(ValueError, match="with the release's tag this test must pass"):
        collector.as_recorded({sample.SECOND: results[sample.SECOND]})
    # Its other words, another release's entry, or any other test that differs, is refused.
    for other in ({sample.FIRST: f"{why} "}, {}):
        monkeypatch.setattr(collector, "BEFORE_THE_TAG", {next(iter(named)): other})
        with pytest.raises(ValueError, match="recorded inventory"):
            collector.check_outcomes(results, backend, path)
    monkeypatch.setattr(collector, "BEFORE_THE_TAG", {"0.5.2": {sample.FIRST: why}})
    with pytest.raises(ValueError, match="recorded inventory"):
        collector.check_outcomes(results, backend, path)


def test_what_the_tag_answers_is_named_for_the_pinned_release_alone() -> None:
    assert set(collector.BEFORE_THE_TAG) <= {collector.release()["version"]}


def test_the_released_skip_list_is_whole_and_names_every_paired_test() -> None:
    """Its counts are the recorded CI reports', less what the tag itself answers. No skip there is
    for want of a server or pooler."""
    skips = json.loads(collector.reviewed_skips().read_text())
    answered = len(collector.BEFORE_THE_TAG.get(collector.release()["version"], {}))
    for backend in evidence.BACKENDS:
        recorded = json.loads(evidence.recorded(backend).read_text())
        assert (
            sum(row["tests"] for row in skips[backend].values()) == recorded["skipped"] - answered
        )
    nodes = []
    for reason, row in skips["paired"].items():
        assert row["tests"] == len(row["nodes"]) and row["sha256"] == digest(row["nodes"])
        assert "MENDARI_TEST" not in reason and "pooled path" not in reason
        nodes += row["nodes"]
    assert len(set(nodes)) == len(nodes)


def test_a_new_releases_skip_list_is_made_only_from_the_outcomes_ci_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reviewed = _reviewed(tmp_path, monkeypatch)
    folders = {}
    for backend in evidence.BACKENDS:
        folders[backend] = tmp_path / f"{backend}-cell"
        folders[backend].mkdir()
        for name, document in (
            ("collection", sample.session(collect=True)),
            ("run-1", sample.session()),
        ):
            document["source"]["postgres_configured"] = backend == "paired"
            for cases in document["reports"].values():
                cases[sample.SECOND][0][2] = digest(f"Skipped: {REASON}")
            _write(folders[backend] / f"{name}.json", document)
    made = evidence.skips(folders, [], 0)
    assert made.pop("format") == evidence.SKIPS
    assert made["paired"][REASON].pop("nodes") == [sample.SECOND]
    assert made == json.loads(reviewed.read_text())

    def skipped(reason: str) -> None:
        run = json.loads((folders["paired"] / "run-1.json").read_text())
        run["reports"]["local"][sample.SECOND][0][2] = digest(f"Skipped: {reason}")
        _write(folders["paired"] / "run-1.json", run)
        (results,) = run["reports"].values()
        recorded = json.loads(evidence.recorded("paired").read_text())
        _write(evidence.recorded("paired"), {**recorded, "results_sha256": digest(results)})

    # A reason no test or list spells out is asked for, and never guessed.
    unknown = f"version {1.5}: synthetic and \N{SNOWMAN}"
    skipped(unknown)
    with pytest.raises(ValueError, match=f"--reason.*{sample.SECOND}"):
        evidence.skips(folders, [], 0)
    assert unknown in evidence.skips(folders, [unknown], 0)["paired"]
    # A run that is not the recorded one makes no list, whatever it skipped.
    recorded = json.loads(evidence.recorded("sqlite").read_text())
    _write(evidence.recorded("sqlite"), {**recorded, "results_sha256": "0" * 64})
    with pytest.raises(ValueError, match="outcomes differ"):
        evidence.skips(folders, [unknown], 0)


@pytest.mark.parametrize("key", evidence.COMPARED)
def test_a_program_missing_everywhere_is_not_one_kind_of_machine(
    proof: Document, monkeypatch: pytest.MonkeyPatch, key: str
) -> None:
    monkeypatch.setattr(evidence, "machine", lambda root: {**MACHINE, key: "missing"})
    for cell in evidence.CELLS[1:]:
        _reseal(proof, cell, "collection.json", lambda document: None)
    with pytest.raises(ValueError, match=f"missing.*{key}"):
        _gather(proof)


@pytest.mark.parametrize("key", ["python", "sqlite", "architecture", "system", "pg_dump"])
def test_no_run_may_come_from_another_kind_of_machine(
    proof: Document, monkeypatch: pytest.MonkeyPatch, key: str
) -> None:
    monkeypatch.setattr(evidence, "machine", lambda root: {**MACHINE, key: "other"})
    _reseal(proof, "paired-expanded-1", "run-1.json", lambda document: None)
    with pytest.raises(ValueError, match="machine"):
        _gather(proof)


def test_a_refusal_names_the_runner_images_the_runs_were_made_on(
    proof: Document, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Run 50126359530: its jobs landed on two runner images, and Node differed between them."""
    newer = {**MACHINE, "node": "v24.24.0", "image_version": "20261214.36.1"}
    monkeypatch.setattr(evidence, "machine", lambda root: newer)
    _reseal(proof, "sqlite-expanded-1", "run-1.json", lambda document: None)
    with pytest.raises(ValueError) as refused:
        _gather(proof)
    assert str(refused.value) == (
        "the runs were made on different machines: node. The runs landed on more than one "
        "runner image (GitHub rolls a new one out over days): "
        "ubuntu26 20261214.1, ubuntu26 20261214.36.1."
    )


def test_a_refusal_on_one_runner_image_says_so(
    proof: Document, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(evidence, "machine", lambda root: {**MACHINE, "git": "git version 3"})
    _reseal(proof, "paired-expanded-2", "run-2.json", lambda document: None)
    with pytest.raises(ValueError) as refused:
        _gather(proof)
    assert str(refused.value) == (
        "the runs were made on different machines: git. "
        "Every run was on the runner image ubuntu26 20261214.1."
    )


def test_the_machine_record_names_the_runner_image(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # What the image is named comes from the environment alone: no program is asked here, so
    # this test starts no process (a layout run fails a test that starts one unnamed).
    monkeypatch.setattr(evidence, "_said", lambda command: "missing")
    monkeypatch.setenv("ImageOS", "ubuntu26")
    monkeypatch.setenv("ImageVersion", "20261214.36.1")
    found = evidence.machine(tmp_path)
    assert (found["image_os"], found["image_version"]) == ("ubuntu26", "20261214.36.1")
    monkeypatch.delenv("ImageOS")
    assert evidence.machine(tmp_path)["image_os"] == "missing"


def test_a_newer_runner_image_is_told_and_not_refused(
    proof: Document, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(evidence, "machine", lambda root: {**MACHINE, "image_version": "2"})
    _reseal(proof, "paired-expanded-1", "run-1.json", lambda document: None)
    assert _gather(proof)["runner_images"] == ["2", "20261214.1"]


@pytest.mark.parametrize(
    "change",
    [
        *("accepted", "absent", "another template", "other failure", "own layout refused"),
        *("later", "later accepted", "later unnamed"),
    ],
)
def test_the_controls_are_judged_again_from_their_record(
    proof: Document, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    if change.startswith("later"):
        monkeypatch.setattr(evidence, "MARK", LATER)

    def alter(document: Document) -> None:
        for backend in ("sqlite", "postgres"):
            document["cases"][f"{backend}-normal"] = dict(evidence.expected_control("normal"))
        case = document["cases"]["postgres-required"]
        if change == "accepted":
            case.update(evidence.expected_control("proposed"))
        elif change == "absent":
            del document["cases"]["postgres-required"]
        elif change == "another template":
            document["templates"]["paired-required"] = "0" * 64
        elif change == "own layout refused":  # at equal marks the release takes this tree's
            document["cases"]["sqlite-normal"].update(evidence.expected_control("required"))
        elif change == "later accepted":  # the fence let the release write a store at a later mark
            document["cases"]["sqlite-normal"].update(evidence.expected_control("proposed"))
        elif change == "later unnamed":  # it failed there, but not for the mark
            document["cases"]["sqlite-normal"]["newer"] = False
        elif change == "other failure":
            case["mismatch"] = False

    _reseal(proof, "prepare", "controls.json", alter)
    if change == "later":  # refused by its mark: what a working proof needs across marks
        _gather(proof)
        return
    with pytest.raises(ValueError, match="control"):
        _gather(proof)


def test_each_control_names_what_the_published_reader_must_do(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    passed = {
        "engine": "passed",
        "registry": "passed",
        "mismatch": False,
        "newer": False,
        "returncode": 0,
    }
    assert evidence.expected_control("proposed") == passed
    # The release and this tree write one mark, so it passes on this tree's own layout.
    assert evidence.MARK == collector.release()["writers"]["engine"] == "mendari-engine/6"
    assert evidence.expected_control("normal") == passed
    for mode in ("nullable", "required"):
        assert evidence.expected_control(mode) == {
            "engine": "failed",
            "registry": "passed",
            "mismatch": True,
            "newer": False,
            "returncode": 1,
        }
    # A release behind this tree's mark refuses it, by the mark and not by its catalog.
    monkeypatch.setattr(evidence, "MARK", LATER)
    assert evidence.expected_control("normal") == {
        **passed,
        "engine": "failed",
        "newer": True,
        "returncode": 1,
    }
    assert evidence.expected_control("proposed") == passed


@pytest.mark.parametrize("change", ["", "python", "collection"])
def test_the_runner_has_the_interpreter_dependencies_and_tests_of_the_recorded_inventory(
    tmp_path: Path, change: str
) -> None:
    """Before an hour of tests. The record is the candidate's own CI report of the same tree."""
    reference = sample.session(collect=True)
    path = tmp_path / "recorded.json"
    _write(
        path,
        {
            "source_sha256": digest(reference["source"]),
            "collection_sha256": digest(reference["collection"]),
        },
    )
    if change == "python":
        reference["source"]["python"] = "3.12.3"
    elif change == "collection":
        reference["collection"]["selected"].reverse()
    else:
        collector.check_recorded(reference, path)
        return
    with pytest.raises(ValueError, match=r"recorded inventory"):
        collector.check_recorded(reference, path)


def test_the_recorded_inventory_is_there_for_the_release_and_both_backends() -> None:
    for backend, kind in (("sqlite", "sqlite"), ("paired", "postgres")):
        recorded = json.loads(evidence.recorded(backend).read_text())
        assert recorded["backend"] == kind and recorded["mode"] == "ordinary"
        assert collector.SHA256.fullmatch(recorded["source_sha256"])


@pytest.mark.parametrize("case", ["ordinary", "expanded", "failed", "skipped", "no match"])
def test_one_repetition_keeps_its_evidence_and_claims_no_pair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    skips = _reviewed(tmp_path, monkeypatch)
    if case == "skipped":
        _write(skips, {"sqlite": {}, "paired": {}})
    reference = sample.session(collect=True)
    run = sample.on_the_template() if case == "expanded" else sample.session()
    for cases in run["reports"].values():
        cases[sample.SECOND][0][2] = digest(f"Skipped: {REASON}")
    if case == "failed":
        run["reports"]["local"][sample.FIRST][1][1] = "failed"
    seen: list[str] = []

    def observe(root: Path, out: Path, workers: int, **options: Any) -> Document:
        seen.append(out.name)
        result = copy.deepcopy(reference if options.get("collect") else run)
        _write(out, result)
        return result

    monkeypatch.setattr(collector, "_run", observe)
    monkeypatch.setattr(collector, "checkout", lambda root: [sample.MODULE])
    monkeypatch.setattr(collector, "template", lambda named: copy.deepcopy(sample.LAYOUT))
    recorded = evidence.recorded("sqlite")
    if case == "no match":
        _write(recorded, {**json.loads(recorded.read_text()), "collection_sha256": "0" * 64})
    out = tmp_path / "evidence"
    arguments: Document = {
        "repetition": 2,
        "inventory": recorded,
        "layout": "file#digest" if case == "expanded" else "",
    }
    if case in ("failed", "skipped", "no match"):
        with pytest.raises(ValueError):
            collector.capture(tmp_path / "tag", out, 0, **arguments)
        assert seen == ["collection.json", "run-2.json"][: 1 if case == "no match" else 2]
        assert not (out / "summary.json").exists()
        return
    told = collector.capture(tmp_path / "tag", out, 0, **arguments)
    assert seen == ["collection.json", "run-2.json"]
    assert sorted(path.name for path in out.iterdir()) == seen
    assert told["format"] != "mendari.previous-suite/1" and told["repetition"] == 2
    for wrong in (
        {"repetition": 3},
        {"repetition": 1, "ordinary": recorded},
        {"pooler": True},
        # The recorded Postgres outcomes are those through a pooler.
        {"postgres": True, "inventory": recorded},
    ):
        with pytest.raises(ValueError):
            collector.capture(tmp_path / "tag", tmp_path / "other", 0, **wrong)


def test_a_failed_job_still_seals_what_it_has(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name, value in RUN.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(evidence, "head", lambda: COMMIT)
    monkeypatch.setattr(evidence, "_said", lambda command: "missing")  # no checkout to ask
    folder = tmp_path / "never-started"
    seal = evidence.seal(folder, "paired-ordinary-1", tmp_path / "no-checkout")
    record = json.loads((folder / evidence.SEAL).read_text())
    assert collector.SHA256.fullmatch(seal)
    assert record["files"] == {} and record["cell"] == "paired-ordinary-1"
    assert record["run"]["run_id"] == 49776946310 and record["run"]["attempt"] == 1
    assert record["machine"]["python"] == "missing"
    with pytest.raises(ValueError):
        evidence.seal(folder, "paired-ordinary-9", tmp_path)


@pytest.mark.parametrize("later", [False, True])
def test_controls_run_the_tags_two_write_tests_on_each_backend_and_template(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, later: bool
) -> None:
    if later:
        monkeypatch.setattr(evidence, "MARK", LATER)
    url = "postgresql://postgres:example@127.0.0.1:5432/mendari_test"
    monkeypatch.setenv("MENDARI_TEST_DATABASE_URL", url)
    for backend in evidence.BACKENDS:
        for mode in evidence.MODES:
            _write(tmp_path / f"{backend}-{mode}.json", {"mode": mode})
    real = subprocess.run
    calls: list[str] = []
    weakened = ""

    def simulate(command: list[str], **options: Any) -> Any:
        if command[0] != str(tmp_path / "tag/.venv/bin/python"):
            return real(command, **options)
        env = options["env"]
        path = Path(env["MENDARI_TEST_LAYOUT"].partition("#")[0])
        mode = path.stem.removeprefix("paired-")
        backend = "postgres" if "[postgres]" in command[-1] else "sqlite"
        calls.append(f"{backend}-{mode}")
        assert options["cwd"] == tmp_path / "tag"
        assert command[-2:] == evidence.control_nodes(backend)
        wanted = evidence.expected_control(mode)
        refused = wanted["returncode"] == 1 and mode != weakened
        nodes = {
            command[-2]: {"outcome": "failed" if refused else "passed"},
            command[-1]: {"outcome": "passed"},
        }
        _write(Path(env["MENDARI_TEST_LAYOUT_REPORT"]), {"nodes": nodes})
        newer = "(schema mendari-engine/7; this release reads mendari-engine/6)"
        newer = f"This database was made by a newer Mendari {newer}: run that release"
        text = (newer if wanted["newer"] else evidence.REFUSED) if refused else "2 passed"
        return SimpleNamespace(returncode=int(refused), stdout=text)

    monkeypatch.setattr(subprocess, "run", simulate)
    record = evidence.controls(tmp_path / "tag", tmp_path)
    assert calls == [f"{b}-{m}" for b in ("sqlite", "postgres") for m in evidence.MODES]
    assert url not in json.dumps(record) and "example" not in json.dumps(record)
    for mode in ("required", *(["normal"] if later else [])):
        weakened = mode
        (tmp_path / "controls.json").unlink()
        with pytest.raises(ValueError, match="control"):
            evidence.controls(tmp_path / "tag", tmp_path)
        assert (tmp_path / "controls.json").is_file()  # what was seen is kept, then refused


# -- the reviewed rerun --------------------------------------------------------------------------


@pytest.mark.parametrize("passes", [1, 2, 3, None])
def test_the_runner_runs_that_test_again_alone_and_keeps_every_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, passes: int | None
) -> None:
    """In the same job, checkout and settings, serially, up to three times, stopping at a pass."""
    rule = sample.move_rule(monkeypatch)
    _reviewed(tmp_path, monkeypatch)
    why = digest(f"Skipped: {REASON}")
    reference = sample.session(collect=True)
    run = sample.failing(sample.session(distributed=True), worker="gw0")
    run["reports"]["gw1"][sample.SECOND][0][2] = why
    cases = run["reports"]["gw1"]
    run["workers"]["gw1"] = sample.observe.witness(
        "gw1", sample.SOURCE, sample.COLLECTION, cases, 0
    )
    answers = [sample.attempt(False) for _ in range(3)]
    if passes is not None:
        answers[passes - 1] = sample.attempt(True)
    seen: list[tuple[str, int, Document]] = []

    def observe(root: Path, out: Path, workers: int, **options: Any) -> Document:
        seen.append((out.name, workers, options))
        if options.get("collect"):
            result = reference
        elif options.get("alone"):
            result = answers[len(seen) - 3]
        else:
            result = run
        _write(out, result)
        return copy.deepcopy(result)

    monkeypatch.setattr(collector, "_run", observe)
    monkeypatch.setattr(collector, "checkout", lambda root: [sample.MODULE])
    out = tmp_path / "evidence"
    arguments: Document = {"repetition": 1, "inventory": evidence.recorded("sqlite")}
    tried = 3 if passes is None else passes
    names = [f"run-1.rerun-{n}.json" for n in range(1, tried + 1)]
    if passes is None:
        with pytest.raises(ValueError, match="each of its 3 attempts"):
            collector.capture(tmp_path / "tag", out, 2, **arguments)
    else:
        told = collector.capture(tmp_path / "tag", out, 2, **arguments)
        assert told["rerun"] == {
            "node": rule.node,
            "release": rule.release,
            "reason": rule.reason,
            "attempts": ["failed"] * (passes - 1) + ["passed"],
        }
    assert [name for name, _, _ in seen] == ["collection.json", "run-1.json", *names]
    assert seen[1][1] == 2 and seen[1][2].get("rerun") is True
    for _, workers, options in seen[2:]:
        assert workers == 0 and options["alone"] == rule.node and options["rerun"] is True
        assert {k: options.get(k) for k in ("postgres", "pooler", "layout")} == {
            k: seen[1][2].get(k) for k in ("postgres", "pooler", "layout")
        }
    assert sorted(path.name for path in out.iterdir()) == sorted(
        ["collection.json", "run-1.json", *names]
    )


def test_the_runner_runs_nothing_again_for_a_failure_the_rule_does_not_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sample.move_rule(monkeypatch)
    _reviewed(tmp_path, monkeypatch)
    run = sample.failing(sample.session(), text=sample.late(line=345))
    seen: list[str] = []

    def observe(root: Path, out: Path, workers: int, **options: Any) -> Document:
        seen.append(out.name)
        result = sample.session(collect=True) if options.get("collect") else run
        _write(out, result)
        return copy.deepcopy(result)

    monkeypatch.setattr(collector, "_run", observe)
    monkeypatch.setattr(collector, "checkout", lambda root: [sample.MODULE])
    with pytest.raises(ValueError):
        collector.capture(tmp_path / "tag", tmp_path / "evidence", 0, repetition=1)
    assert seen == ["collection.json", "run-1.json"]


def _rerun_in(proof: Document, cell: str, attempts: list[Document]) -> None:
    """A cell whose run failed in the way the rule names, with the attempts its job made."""
    folder = proof["downloads"] / evidence.artifact(cell)
    number = cell[-1]
    run = json.loads((folder / f"run-{number}.json").read_text())
    failing = sample.failing(run)
    if "layout" in run:
        failing["layout"]["nodes"][sample.FIRST]["outcome"] = "failed"
    _write(folder / f"run-{number}.json", failing)
    for index, found in enumerate(attempts, 1):
        found["source"] = run["source"]
        if "layout" in run:
            found["layout"] = {
                "format": "mendari.layout-run/1",
                "template": run["layout"]["template"],
                "whole": False,
                "problems": [],
                "assignments": {sample.FIRST: run["layout"]["assignments"][sample.FIRST]},
                "nodes": {sample.FIRST: run["layout"]["nodes"][sample.FIRST]},
                "fixtures": {},
                "declared": {},
            }
            found["children"] = sample.no_children()
        _write(folder / f"run-{number}.rerun-{index}.json", found)
    (folder / evidence.SEAL).unlink()
    proof["seals"][cell] = evidence.seal(folder, cell, folder)


@pytest.mark.parametrize("cell", ["sqlite-ordinary-2", "paired-expanded-1"])
def test_a_cell_rerun_by_the_rule_is_compared_with_its_attempts_and_says_so(
    proof: Document, monkeypatch: pytest.MonkeyPatch, cell: str
) -> None:
    rule = sample.move_rule(monkeypatch)
    _rerun_in(proof, cell, [sample.attempt(False), sample.attempt(True)])
    found = _gather(proof)
    backend, fixtures, number = cell.split("-")
    pair = proof["out"] / f"{backend}-{fixtures}"
    assert (pair / f"run-{number}.rerun-1.json").is_file()
    assert (pair / f"run-{number}.rerun-2.json").is_file()
    summary = json.loads((pair / "summary.json").read_text())
    record = {
        "node": rule.node,
        "release": rule.release,
        "reason": rule.reason,
        "attempts": ["failed", "passed"],
    }
    assert summary["reruns"][int(number) - 1] == record
    assert found["reruns"] == {f"{backend}-{fixtures}": summary["reruns"]}
    other = json.loads((proof["out"] / f"{backend}-ordinary/summary.json").read_text())
    if fixtures == "expanded":
        assert other["results_sha256"] == summary["results_sha256"]
    if fixtures == "ordinary":
        # The independent check rebuilds the cell from the same files, and refuses it without them.
        arguments = ([sample.MODULE], 0, backend == "paired", None, "")
        qualification._cell(pair, *arguments)
        (pair / f"run-{number}.rerun-2.json").unlink()
        with pytest.raises(ValueError):
            qualification._cell(pair, *arguments)


@pytest.mark.parametrize("problem", ["no attempts", "three failed", "an attempt too many"])
def test_a_cell_that_claims_a_rerun_pass_without_its_attempts_is_refused(
    proof: Document, monkeypatch: pytest.MonkeyPatch, problem: str
) -> None:
    sample.move_rule(monkeypatch)
    attempts = {
        "no attempts": [],
        "three failed": [sample.attempt(False) for _ in range(3)],
        "an attempt too many": [sample.attempt(False) for _ in range(3)] + [sample.attempt(True)],
    }[problem]
    _rerun_in(proof, "paired-ordinary-1", attempts)
    with pytest.raises(ValueError):
        _gather(proof)
    assert not proof["out"].exists()
