# SPDX-License-Identifier: Apache-2.0
"""Offline release-layout qualification uses the released inventory and raw phase reports."""

from __future__ import annotations

import ast
import copy
import json
import os
import platform
from collections import Counter
from pathlib import Path
from typing import Any

import pytest
from scripts import check_contracts, check_layout_suite, check_provenance
from scripts import check_previous_layout as qualification
from scripts import previous_suite as collector
from scripts import previous_suite_evidence as jobs

import mendari
from tests import test_previous_suite as sample
from tests.support import layout_hook, signed_crossing, writer_pin
from tests.support.e6_fixture_inventory import AUDIT, MEMORY, REGISTRY
from tests.support.previous_suite import digest

TRIALS = qualification.ROOT / "notes/plans/e6-trials"
MARK = "mendari-engine/6"  # the released engine's, and this tree's
# The last release before this mark, whose crossing to it and proofs at its own two layouts stay as
# they were recorded. Nothing here is made again.
CROSSED: dict[str, Any] = {
    "tag": "v0.5.2",
    "commit": "78deca9089889ac4dfa856f52879fe4f69db2b14",
    "version": "0.5.2",
    "writers": {"engine": "mendari-engine/5", "registry": "mendari-registry/4"},
    "image": "ghcr.io/mendari-hq/mendari-engine:v0.5.2"
    "@sha256:62e0c1aac34c8ad82e5fc295f3532854da68077bb197d9d625b521cfa58cacc5",
}


def _release() -> dict[str, Any]:
    release = collector.release()
    digest = check_provenance.IMAGE_DIGEST
    image = f"ghcr.io/mendari-hq/mendari-engine:{release['tag']}@{digest}"
    return {**release, "image": image}


@pytest.mark.parametrize("which", ["crossed", "pinned"])
def test_the_signed_return_is_bound_to_the_release_and_its_writer_marks(which: str) -> None:
    """The release's own proof, at its own marks, is bound to it, and stands for no other: a
    same-mark rehearsal is never carried forward as proof of a signed migration, which the next
    test holds."""
    root = qualification.ROOT
    release = CROSSED if which == "crossed" else _release()
    evidence = check_contracts.read(
        TRIALS / f"released-{release['version']}" / "signed-layout.json"
    )
    assert evidence["format"] == "mendari.signed-layout-rehearsal/1"
    assert evidence["tag"] == release["tag"] and evidence["commit"] == release["commit"]
    engine, registry = (
        int(release["writers"][name].split("/")[1]) for name in ("engine", "registry")
    )
    postgres = check_contracts.read(root / "tests/baselines/postgres.json")["image"]
    seen: set[str] = set()
    assert evidence["runs"]
    for run in evidence["runs"]:
        assert run["version"] == release["version"]
        assert run["image"] == release["image"] and run["postgres"] == postgres
        # `/5` had two layouts and went to the second and back. `/6` has one.
        assert run["layouts"] == [
            [[engine, revision, False], [registry, 0, False]]
            for revision in ((0, 1, 0) if which == "crossed" else (0, 0, 0))
        ]
        if which == "pinned":
            assert run["refused"] == ["audit verify", "migrate"]
        assert len(run["dumps_sha256"]) == 2 and len(run["contents_sha256"]) == 3
        for fingerprint in run["dumps_sha256"] + run["contents_sha256"]:
            assert collector.SHA256.fullmatch(fingerprint) and fingerprint not in seen
            seen.add(fingerprint)
        assert len(run["events"]) == 3
        for name in ("audit_events", "hub_events"):
            before, during, after = (step[name] for step in run["events"])
            assert 0 < before < during < after


def _crossing(release: dict[str, Any]) -> dict[str, Any] | None:
    saved = signed_crossing.path(release["version"])
    return check_contracts.read(saved) if saved.exists() else None


def test_new_writer_marks_are_released_only_with_the_signed_crossing_of_these_very_marks() -> None:
    release, now = collector.release(), signed_crossing.sources()
    evidence = _crossing(release)
    why = signed_crossing.problem(evidence, release, writer_pin.marks(), mendari.__version__, now)
    assert not why, f"{why} tests/support/signed_crossing.py has the command."

    newer = {**release["writers"], "engine": "mendari-engine/99"}
    made = {
        "writers": {"from": release["writers"], "to": newer},
        "candidate": {"sources_sha256": now},
    }

    def problem(proof: dict[str, Any] | None, marks: dict[str, str], version: str) -> str:
        return signed_crossing.problem(proof, release, marks, version, now)

    # The release commit of new marks needs it. Until then the version is the release's.
    assert "require the signed migration" in problem(None, newer, "99.0.0")
    assert not problem(None, newer, release["version"])
    assert not problem(None, release["writers"], "99.0.0")
    assert not problem(made, newer, "99.0.0")
    # A proof of other marks is none, at any commit; one made before a store's migration
    # changed is refused at the release commit.
    for version in (release["version"], "99.0.0"):
        assert "other writer marks" in problem(
            made, {**newer, "engine": "mendari-engine/98"}, version
        )
    stale = {**made, "candidate": {"sources_sha256": {**now, "src/mendari/core/db.py": "0" * 64}}}
    assert "changed since" in problem(stale, newer, "99.0.0")
    assert not problem(stale, newer, release["version"])


# What code calls the parts that migrate, recognise or fence a store: the marks, their migrations
# and catalogs, the flag that asks for a migration and the column a chained row's mark is in.
MOVES = frozenset(
    {
        *("ENGINE_SCHEMA", "REGISTRY_SCHEMA", "LOG_OPENED_AT", "Baseline", "AfterDDL", "_migrate"),
        *("migrate_database", "found_layouts", "schema_snapshot"),
        *("POSTGRES_CATALOG", "SQLITE_CATALOG"),
    }
)


def _moves(source: str) -> bool:
    """Whether the code (not a comment or a docstring) names one of them."""
    for node in ast.walk(ast.parse(source)):
        match node:
            case ast.Name(id=name) | ast.Attribute(attr=name) | ast.FunctionDef(name=name):
                found = name in MOVES
            case ast.alias(name=name):
                found = name in MOVES
            case ast.keyword(arg="migrate") | ast.Constant(value="writer"):
                found = True
            case _:
                found = False
        if found:
            return True
    return False


def test_the_signed_crossing_is_bound_to_every_file_that_migrates_or_fences_a_store() -> None:
    root = qualification.ROOT
    found = {
        path.relative_to(root).as_posix()
        for path in sorted((root / "src/mendari").rglob("*.py"))
        if _moves(path.read_text())
    }
    bound, apart = set(signed_crossing.SOURCES), set(signed_crossing.APART)
    assert not bound & apart and all(signed_crossing.APART.values())
    assert found - bound == apart, "bind it in SOURCES, or say in APART why the proof may not"
    # The engine's hook and flag, the mark each chained row names, and the command that was run.
    for name in ("core/audit/_base.py", "core/audit/_chain.py", "core/audit/_write.py", "cli.py"):
        assert f"src/mendari/{name}" in bound
    release, now = collector.release(), signed_crossing.sources()
    newer = {**release["writers"], "engine": "mendari-engine/99"}
    for name in signed_crossing.SOURCES:
        made = {
            "writers": {"from": release["writers"], "to": newer},
            "candidate": {"sources_sha256": {**now, name: "0" * 64}},
        }
        assert "changed since" in signed_crossing.problem(made, release, newer, "99.0.0", now)


def test_the_signed_crossing_names_the_platform_docker_ran_and_not_this_pythons(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Linux calls it aarch64, and a Docker daemon need not run on this machine's processor."""
    docker = tmp_path / "docker"
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    for machine, ran in (("aarch64", "arm64"), ("arm64", "amd64"), ("x86_64", "amd64")):
        monkeypatch.setattr(platform, "machine", lambda machine=machine: machine)
        docker.write_text(f'#!/bin/sh\n[ "$1 $2" = "image inspect" ] && echo linux/{ran}\n')
        docker.chmod(0o755)
        assert signed_crossing.ran_on("released", "candidate") == f"linux/{ran}"
    docker.write_text('#!/bin/sh\nfor last; do :; done\necho "linux/$last"\n')
    with pytest.raises(AssertionError, match="one platform"):
        signed_crossing.ran_on("arm64", "amd64")


@pytest.mark.parametrize("which", ["crossed", "pinned"])
def test_the_signed_crossing_fenced_refused_and_restored_the_release_at_each_layout(
    which: str,
) -> None:
    """What proved 0.5.2's stores across to `/6`, as it was recorded, and the same of the pinned
    release once this tree's marks are past its."""
    release = CROSSED if which == "crossed" else _release()
    evidence = _crossing(release)
    if evidence is None:
        assert which == "pinned"
        assert writer_pin.marks() == release["writers"] or (
            mendari.__version__ == release["version"]
        )
        return
    assert evidence["format"] == signed_crossing.FORMAT
    assert (evidence["tag"], evidence["commit"]) == (release["tag"], release["commit"])
    baseline = check_contracts.read(qualification.ROOT / "tests/baselines/postgres.json")
    assert evidence["image"] == release["image"] and evidence["postgres"] == baseline["image"]
    assert evidence["writers"]["from"] == release["writers"]
    if which == "crossed":
        assert evidence["writers"]["to"] == _release()["writers"]
    assert evidence["platform"] in ("linux/amd64", "linux/arm64")
    candidate = evidence["candidate"]
    assert candidate["signed"] is False and candidate["image_digest"].startswith("sha256:")
    assert set(candidate["sources_sha256"]) == set(signed_crossing.SOURCES)

    def numbers(writers: dict[str, str]) -> list[int]:
        return [int(writers[name].split("/")[1]) for name in ("engine", "registry")]

    old, new = numbers(evidence["writers"]["from"]), numbers(evidence["writers"]["to"])
    seen: set[str] = set()
    newest = qualification.newest(release["writers"]["engine"])
    assert newest == (which == "crossed")
    assert [run["revision"] for run in evidence["runs"]] == list(range(newest + 1))
    for run in evidence["runs"]:
        its_own = [[old[0], run["revision"], False], [old[1], 0, False]]
        assert run["layouts"] == [its_own, [[new[0], 0, False], [new[1], 0, False]], its_own]
        assert run["versions"] == [release["version"], candidate["version"], release["version"]]
        assert run["fenced"] == {"engine": "WriterFenced", "registry": "recorded"}
        assert run["refused"] == ["audit verify", "migrate"]
        for fingerprint in (run["dump_sha256"], *run["contents_sha256"]):
            assert collector.SHA256.fullmatch(fingerprint) and fingerprint not in seen
            seen.add(fingerprint)
        for name in ("audit_events", "hub_events"):
            before, newer, returned = (step[name] for step in run["events"])
            assert 0 < before < newer and before < returned


def test_release_controls_distinguish_a_new_catalog_from_a_broken_expansion() -> None:
    """The tag's own two write tests on each template, the same on both databases."""
    release = collector.release()
    controls = check_contracts.read(
        TRIALS / f"released-{release['version']}" / "published-controls.json"
    )
    assert controls["format"] == jobs.CONTROLS and controls["release"] == release
    assert controls["cases"] == {
        f"{backend}-{mode}": jobs.expected_control(mode)
        for backend in ("sqlite", "postgres")
        for mode in jobs.MODES
    }
    templates = controls["templates"]
    assert set(templates) == {f"{b}-{m}" for b in jobs.BACKENDS for m in jobs.MODES}
    assert all(collector.SHA256.fullmatch(found) for found in templates.values())
    for backend in jobs.BACKENDS:
        # At equal marks the proposed layout is the one this tree makes itself.
        assert templates[f"{backend}-normal"] == templates[f"{backend}-proposed"]
        assert len({templates[f"{backend}-{mode}"] for mode in jobs.MODES}) == 3


def test_supplemental_command_results_cannot_stand_in_for_the_full_release_suite() -> None:
    """0.5.2's commands, seen by a hook put beside its tag. 0.6.0 ships the hook and these tests, so
    its own suite holds them (`check_layout_suite.py`)."""
    folder = TRIALS / f"released-{CROSSED['version']}"
    required = set(check_layout_suite.SHARED_COMMANDS) | set(check_layout_suite.MOUNTED_COMMANDS)
    for revision in (0, 1):
        trial = check_contracts.read(folder / f"commands-layout-{revision}.json")
        assert trial["whole"] is False and trial["problems"] == []
        assert trial["nodes"].keys() == required
        for fixture in trial["fixtures"].values():
            assert not fixture["children"] and not fixture["opens"] and not fixture["catalogs"]
        assert trial["assignments"] == dict.fromkeys(required, "subprocess")
        assert trial["cohorts"] == {"subprocess": len(required)}
        template = trial["template"]
        assert template["stores"]["engine-sqlite"]["layout"] == ("1" if revision else None)
        assert template["stores"]["registry-sqlite"]["layout"] is None
        counts: Counter[str] = Counter()
        opens: Counter[str] = Counter()
        for row in trial["nodes"].values():
            collector._check_readings(row)
            counts.update(row["catalogs"])
            opens.update(row["opens"])
        assert trial["opens"] == dict(opens)
        assert trial["prepared"] == sum(row["prepared"] for row in trial["nodes"].values())
        collector._catalogs(trial["catalogs"], template, counts)
        check_layout_suite.check_command_stores(trial)
        check_layout_suite.check_mounted_workers(trial)
        result = qualification.observations(trial)
        assert result["child_reports"] == 8 and result["children_without_reports"] == 5
        assert set(result["nodes_without_child_reports"]) == set(check_layout_suite.SHARED_COMMANDS)


def test_checker_requires_the_exact_installed_layout_of_both_stores() -> None:
    assert qualification.newest(CROSSED["writers"]["engine"]) == 1
    assert qualification.newest(MARK) == 0
    for paired in (False, True):
        document = qualification.expected(paired)
        assert document["engine"]["layout"] is None
        assert document["registry"]["layout"] is None
        for store in document.values():
            assert ("postgres" in store) is paired
        for key, value in (
            ("layout", "1"),
            ("mark", "mendari-engine/5"),
            ("sqlite", {"objects": {}}),
        ):
            wrong = copy.deepcopy(document)
            wrong["engine"][key] = value
            with pytest.raises(ValueError, match="catalog"):
                qualification.catalogs(wrong, paired)
        qualification.catalogs(document, paired)
        with pytest.raises(ValueError, match="catalog"):
            qualification.catalogs(document, not paired)


def _write(path: Path, data: Any) -> None:
    path.write_text(json.dumps(data, sort_keys=True))


def _cell(folder: Path, expanded: bool = False) -> dict[str, Any]:
    folder.mkdir()
    reference = sample.session(collect=True)
    run = sample.on_the_template() if expanded else sample.session()
    run["warnings"] = []
    if expanded:
        layout = run["layout"]
        template = layout["template"]
        template["stores"]["registry-sqlite"] = {**sample.ENGINE, "mark": "mendari-registry/4"}
        registry = "sqlite registry template"
        layout["catalogs"][registry] = {
            **layout["catalogs"][sample.CATALOG],
            "marks": {"hub_meta": ["mendari-registry/4"]},
        }
        first = layout["nodes"][sample.FIRST]
        first["opens"][registry] = first["catalogs"][registry] = layout["opens"][registry] = 2
    else:
        template = None
    _write(folder / "collection.json", reference)
    for index in (1, 2):
        _write(folder / f"run-{index}.json", run)
    summary = collector.compare(reference, [run, copy.deepcopy(run)], workers=0, layout=template)
    _write(folder / "summary.json", summary)
    return run


def test_the_recheck_rebuilds_each_session_and_uses_only_the_tagged_exceptions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _cell(tmp_path / "ordinary")
    trial = tmp_path / "expanded"
    run = _cell(trial, True)
    wanted = run["layout"]["template"]
    # The candidate has changed its exception list since publication. It cannot pick
    # the exceptions used when judging the predecessor's own reports.
    monkeypatch.setattr(layout_hook, "declared", lambda: {sample.FIRST: ("exact-schema", "new")})
    monkeypatch.setattr(qualification, "witnesses", lambda *_: {})
    arguments: dict[str, Any] = {
        "modules": [sample.MODULE],
        "workers": 0,
        "postgres": False,
        "wanted": wanted,
        "declarations": digest({}),
    }

    def read() -> dict[str, Any]:
        return qualification.pair(tmp_path / "ordinary", trial, **arguments)

    found = read()
    assert found["passed"] == 1 and found["skipped"] == 1
    assert len(found["observations"]) == 2
    assert found["observations"][1]["template_opens"] == {"sqlite engine": 2, "sqlite registry": 2}
    arguments["declarations"] = digest(layout_hook.declared())
    with pytest.raises(ValueError, match="exception"):
        read()
    arguments["declarations"] = digest({})
    arguments["postgres"] = True
    with pytest.raises(ValueError, match="database"):
        read()
    arguments["postgres"] = False
    broken = copy.deepcopy(run)
    broken["controller_returncode"] = -9
    _write(trial / "run-2.json", broken)
    with pytest.raises(ValueError, match="unfinished"):
        read()
    _write(trial / "run-2.json", run)
    ordinary = tmp_path / "ordinary" / "summary.json"
    fake = json.loads(ordinary.read_bytes())
    fake["passed"] = 20
    _write(ordinary, fake)
    with pytest.raises(ValueError, match="summary"):
        read()


def test_fresh_child_coverage_cannot_be_inferred_from_a_parent_open() -> None:
    report = sample.on_the_template()["layout"]
    node = report["nodes"][sample.FIRST]
    node.update(children=3, observed_children=1)
    report["assignments"][sample.FIRST] = "subprocess"
    report["declared"][sample.FIRST] = ["subprocess", "Runs a reader"]
    record = qualification.observations(report)
    assert record["launches"] == 3 and record["child_reports"] == 1
    assert record["children_without_reports"] == 2
    assert record["nodes_without_child_reports"] == [sample.FIRST]
    assert record["unreported_launches"] == [
        {
            "reasons": ["Runs a reader"],
            "launches": 2,
            "shared": 0,
            "owners": 1,
            "nodes": 1,
        }
    ]
    node["observed_children"] = 3
    assert qualification.observations(report)["nodes_without_child_reports"] == []
    assert qualification.observations(report)["unreported_launches"] == []


def test_a_nested_fixture_launch_is_counted_once_and_charged_to_every_user() -> None:
    report = sample.on_the_template()["layout"]
    fixture = copy.deepcopy(report["nodes"][sample.SECOND])
    report["fixtures"] = {
        "outer": {**fixture, "fixtures": ["inner"]},
        "inner": {**fixture, "children": 4, "observed_children": 1},
    }
    for n, node in enumerate((sample.FIRST, sample.SECOND)):
        report["nodes"][node]["fixtures"] = ["outer", "inner"]
        report["declared"][node] = ["subprocess", f"Declared {n}"]
    result = qualification.observations(report)
    assert result["children_without_reports"] == 3
    assert result["nodes_without_child_reports"] == sorted((sample.FIRST, sample.SECOND))
    assert result["unreported_launches"] == [
        {
            "reasons": ["Declared 0", "Declared 1"],
            "launches": 3,
            "shared": 3,
            "owners": 1,
            "nodes": 2,
        }
    ]
    report["declared"].pop(sample.FIRST)
    with pytest.raises(ValueError, match="undeclared"):
        qualification.observations(report)
    for node in report["nodes"].values():
        node["fixtures"] = []
    with pytest.raises(ValueError, match="orphan"):
        qualification.observations(report)


def test_each_writing_witness_has_to_pass_on_its_own_prepared_store() -> None:
    records = {}
    for node, backend, store in (
        (MEMORY, "sqlite", "engine"),
        (AUDIT, "sqlite", "engine"),
        (REGISTRY, "sqlite", "registry"),
        (AUDIT.replace("[sqlite]", "[postgres]"), "postgres", "engine"),
        (REGISTRY.replace("[sqlite]", "[postgres]"), "postgres", "registry"),
    ):
        records[node] = {
            **sample.on_the_template()["layout"]["nodes"][sample.FIRST],
            "opens": {f"{backend} {store} template": 1},
            "prepared": 1,
        }
    report: dict[str, Any] = {
        "nodes": records,
        "fixtures": {},
        "assignments": dict.fromkeys(records, "ordinary-store"),
    }
    assert len(qualification.witnesses(report, True)) == 5
    assert len(qualification.witnesses(report, False)) == 3
    changes: list[dict[str, Any]] = [{"outcome": "skipped"}, {"prepared": 0}, {"opens": {}}]
    for node in records:
        for change in changes:
            broken = copy.deepcopy(report)
            broken["nodes"][node].update(change)
            with pytest.raises(ValueError, match="witness"):
                qualification.witnesses(broken, True)
    report["assignments"][MEMORY] = "exact-schema"
    with pytest.raises(ValueError, match="witness"):
        qualification.witnesses(report, False)


def test_a_different_interpreter_cannot_supply_the_ordinary_comparison(tmp_path: Path) -> None:
    normal = tmp_path / "ordinary"
    _cell(normal)
    trial = tmp_path / "expanded"
    expanded = _cell(trial, True)
    for filename in ("collection", "run-1", "run-2"):
        path = normal / f"{filename}.json"
        raw = json.loads(path.read_text())
        raw["source"]["environment_sha256"] = "e" * 64
        _write(path, raw)
    with pytest.raises(ValueError, match="different interpreters"):
        qualification.pair(
            normal,
            trial,
            modules=[sample.MODULE],
            workers=0,
            postgres=False,
            wanted=expanded["layout"]["template"],
            declarations=digest({}),
        )
