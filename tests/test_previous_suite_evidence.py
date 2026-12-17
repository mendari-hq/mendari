# SPDX-License-Identifier: Apache-2.0
"""The proof split over jobs compares as strictly as one capture, and no rerun hides a failure."""

from __future__ import annotations

import copy
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from scripts import check_previous_layout as qualification
from scripts import previous_suite as collector
from scripts import previous_suite_evidence as evidence

from tests import test_previous_layout as layouts
from tests import test_previous_suite as sample
from tests.support.previous_suite import digest

Document = dict[str, Any]
COMMIT = "c" * 40
RUN = {
    "GITHUB_RUN_ID": "49776946310",
    "GITHUB_RUN_ATTEMPT": "1",
    "GITHUB_RUN_NUMBER": "1",
    "GITHUB_SHA": COMMIT,
}
MACHINE = {
    "python": "3.12.16",
    "sqlite": "3.50.4",
    "architecture": "x86_64",
    "system": "Ubuntu 24.04",
    "pg_dump": "16.16",
    "image_version": "20261214.1",
}


def _write(path: Path, data: Any) -> None:
    path.write_text(json.dumps(data, sort_keys=True))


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
                    document = json.loads((whole / f"{name}.json").read_text())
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
        "sqlite-queue.json",
        "paired-queue.json",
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


@pytest.mark.parametrize("key", ["python", "sqlite", "architecture", "system", "pg_dump"])
def test_no_run_may_come_from_another_kind_of_machine(
    proof: Document, monkeypatch: pytest.MonkeyPatch, key: str
) -> None:
    monkeypatch.setattr(evidence, "machine", lambda root: {**MACHINE, key: "other"})
    _reseal(proof, "paired-expanded-1", "run-1.json", lambda document: None)
    with pytest.raises(ValueError, match="machine"):
        _gather(proof)


def test_a_newer_runner_image_is_told_and_not_refused(
    proof: Document, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(evidence, "machine", lambda root: {**MACHINE, "image_version": "2"})
    _reseal(proof, "paired-expanded-1", "run-1.json", lambda document: None)
    assert _gather(proof)["runner_images"] == ["2", "20261214.1"]


@pytest.mark.parametrize("change", ["accepted", "absent", "another template", "other failure"])
def test_the_controls_are_judged_again_from_their_record(proof: Document, change: str) -> None:
    def alter(document: Document) -> None:
        case = document["cases"]["postgres-required"]
        if change == "accepted":
            case.update(evidence.expected_control("queue"))
        elif change == "absent":
            del document["cases"]["postgres-required"]
        elif change == "another template":
            document["templates"]["paired-required"] = "0" * 64
        else:
            case["mismatch"] = False

    _reseal(proof, "prepare", "controls.json", alter)
    with pytest.raises(ValueError, match="control"):
        _gather(proof)


def test_each_control_names_what_the_published_reader_must_do() -> None:
    for mode in ("normal", "queue"):
        assert evidence.expected_control(mode) == {
            "engine": "passed",
            "registry": "passed",
            "mismatch": False,
            "returncode": 0,
        }
    for mode in ("nullable", "required"):
        assert evidence.expected_control(mode) == {
            "engine": "failed",
            "registry": "passed",
            "mismatch": True,
            "returncode": 1,
        }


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


@pytest.mark.parametrize("case", ["ordinary", "expanded", "failed", "no match"])
def test_one_repetition_keeps_its_evidence_and_claims_no_pair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    reference = sample.session(collect=True)
    run = sample.on_the_template() if case == "expanded" else sample.session()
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
    recorded = tmp_path / "recorded.json"
    _write(
        recorded,
        {
            "source_sha256": digest(reference["source"]),
            "collection_sha256": "0" * 64
            if case == "no match"
            else digest(reference["collection"]),
        },
    )
    out = tmp_path / "evidence"
    arguments: Document = {
        "repetition": 2,
        "inventory": recorded,
        "layout": "file#digest" if case == "expanded" else "",
    }
    if case in ("failed", "no match"):
        with pytest.raises(ValueError):
            collector.capture(tmp_path / "tag", out, 0, **arguments)
        assert seen == ["collection.json", "run-2.json"][: 1 if case == "no match" else 2]
        assert not (out / "summary.json").exists()
        return
    told = collector.capture(tmp_path / "tag", out, 0, **arguments)
    assert seen == ["collection.json", "run-2.json"]
    assert sorted(path.name for path in out.iterdir()) == seen
    assert told["format"] != "mendari.previous-suite/1" and told["repetition"] == 2
    for wrong in ({"repetition": 3}, {"repetition": 1, "ordinary": recorded}):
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


def test_controls_run_the_tags_two_write_tests_on_each_backend_and_template(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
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
        refused = mode in ("nullable", "required") and mode != weakened
        nodes = {
            command[-2]: {"outcome": "failed" if refused else "passed"},
            command[-1]: {"outcome": "passed"},
        }
        _write(Path(env["MENDARI_TEST_LAYOUT_REPORT"]), {"nodes": nodes})
        text = evidence.REFUSED if refused else "2 passed"
        return SimpleNamespace(returncode=int(refused), stdout=text)

    monkeypatch.setattr(subprocess, "run", simulate)
    record = evidence.controls(tmp_path / "tag", tmp_path)
    assert calls == [f"{b}-{m}" for b in ("sqlite", "postgres") for m in evidence.MODES]
    assert url not in json.dumps(record) and "example" not in json.dumps(record)
    (tmp_path / "controls.json").unlink()
    weakened = "required"
    with pytest.raises(ValueError, match="control"):
        evidence.controls(tmp_path / "tag", tmp_path)
    assert (tmp_path / "controls.json").is_file()  # what was seen is kept, then refused
