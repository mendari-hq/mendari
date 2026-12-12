# SPDX-License-Identifier: Apache-2.0
"""The package rebuilds to the same bytes (scripts/check_rebuild.py): CI builds every commit's
sdist and wheel twice and fails if a file differs, and a release compares the files it will
publish with such a rebuild before it publishes them. These tests hold the comparison, what the
second build changes, and that the release builds as the check rebuilds. The builds themselves
run in CI (job `rebuild`): they download the build backend, and no test here does."""

from __future__ import annotations

import gzip
import importlib.util
import io
import os
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"


def _script() -> Any:
    path = ROOT / "scripts" / "check_rebuild.py"
    spec = importlib.util.spec_from_file_location("check_rebuild", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


check = _script()
EPOCH = 1795892818  # a commit's time


def _sdist(folder: Path, *, time: int = EPOCH, files: dict[str, bytes] | None = None) -> None:
    """A source distribution as the backend writes one: one time, one owner, fixed modes."""
    held = files or {"mendari-9.9.9/PKG-INFO": b"Name: mendari\n", "mendari-9.9.9/a.py": b"a = 1\n"}
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as archive:
        for name, content in held.items():
            member = tarfile.TarInfo(name)
            member.size, member.mtime, member.mode = len(content), time, 0o644
            archive.addfile(member, io.BytesIO(content))
    folder.mkdir(parents=True, exist_ok=True)
    with (
        open(folder / "mendari-9.9.9.tar.gz", "wb") as out,
        gzip.GzipFile(fileobj=out, mode="wb", mtime=time) as compressed,
    ):
        compressed.write(raw.getvalue())


def _wheel(folder: Path, *, mode: int = 0o644, files: dict[str, bytes] | None = None) -> None:
    held = files or {"mendari/__init__.py": b"__version__ = '9.9.9'\n", "mendari/a.py": b"a = 1\n"}
    folder.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(folder / "mendari-9.9.9-py3-none-any.whl", "w") as archive:
        for name, content in held.items():
            entry = zipfile.ZipInfo(name, date_time=(2026, 11, 28, 19, 6, 58))
            entry.external_attr = (0o100000 | mode) << 16
            archive.writestr(entry, content)


def _built(folder: Path) -> Path:
    _sdist(folder)
    _wheel(folder)
    (folder / ".gitignore").write_text("*")  # uv leaves one beside what it builds
    return folder


# -- the comparison --------------------------------------------------------------------------------


def test_two_builds_of_the_same_bytes_do_not_differ(tmp_path: Path) -> None:
    first, second = _built(tmp_path / "first"), _built(tmp_path / "second")
    assert check.differences(first, second) == []
    assert sorted(check.distributions(first)) == [
        "mendari-9.9.9-py3-none-any.whl",
        "mendari-9.9.9.tar.gz",
    ]


def test_a_file_that_differs_is_named_with_the_entries_that_differ(tmp_path: Path) -> None:
    first, second = _built(tmp_path / "first"), _built(tmp_path / "second")
    _sdist(second, time=EPOCH + 60)  # the clock reached the archive
    _wheel(second, mode=0o600)  # the umask reached the archive
    found = check.differences(first, second)
    wheel, sdist = (line for line in found if not line.startswith("  "))
    one, other = check.distributions(first), check.distributions(second)
    name = "mendari-9.9.9-py3-none-any.whl"
    assert wheel == f"{name}: sha256 {one[name]} in {first}, {other[name]} in {second}"
    assert sdist.startswith("mendari-9.9.9.tar.gz: sha256 ")
    assert [line for line in found if line.startswith("  ")] == [
        "  mendari/__init__.py: mode 100644 / mode 100600",
        "  mendari/a.py: mode 100644 / mode 100600",
        f"  mendari-9.9.9/PKG-INFO: time {EPOCH} / time {EPOCH + 60}",
        f"  mendari-9.9.9/a.py: time {EPOCH} / time {EPOCH + 60}",
    ]


def test_content_an_entry_missing_and_another_order_are_each_said(tmp_path: Path) -> None:
    first, second = _built(tmp_path / "first"), _built(tmp_path / "second")
    files = {"mendari-9.9.9/PKG-INFO": b"Name: mendari\n", "mendari-9.9.9/a.py": b"a = 2\n"}
    _sdist(second, files={**files, "mendari-9.9.9/stray.py": b""})
    explained = check.explain(first / "mendari-9.9.9.tar.gz", second / "mendari-9.9.9.tar.gz")
    assert explained[0] == f"only in {second}: mendari-9.9.9/stray.py"
    assert explained[1].startswith("mendari-9.9.9/a.py: sha256 ") and len(explained) == 2

    _wheel(
        second,
        files={"mendari/a.py": b"a = 1\n", "mendari/__init__.py": b"__version__ = '9.9.9'\n"},
    )
    name = "mendari-9.9.9-py3-none-any.whl"
    assert check.explain(first / name, second / name) == ["the same entries, in another order"]


def test_a_long_list_of_entries_is_cut(tmp_path: Path) -> None:
    many = {f"mendari-9.9.9/{number:02}.py": b"" for number in range(30)}
    _sdist(tmp_path / "first", files=many)
    _sdist(tmp_path / "second", files=many, time=EPOCH + 1)
    explained = check.explain(
        tmp_path / "first" / "mendari-9.9.9.tar.gz", tmp_path / "second" / "mendari-9.9.9.tar.gz"
    )
    assert len(explained) == check.SHOWN + 1 and explained[-1] == f"and {30 - check.SHOWN} more"


def test_a_file_only_one_build_made_and_a_folder_with_none_fail(tmp_path: Path) -> None:
    first, second = _built(tmp_path / "first"), tmp_path / "second"
    _sdist(second)
    assert check.differences(first, second) == [f"mendari-9.9.9-py3-none-any.whl: only in {first}"]
    empty = tmp_path / "empty"
    empty.mkdir()
    assert check.differences(empty, empty) == [f"no wheel or sdist in {empty} or {empty}"]


# -- what is built, and how ------------------------------------------------------------------------


def _git(folder: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.org", *args],
        cwd=folder, capture_output=True, text=True, check=True,
    ).stdout.strip()  # fmt: skip


def test_what_is_built_is_what_the_commit_holds_and_nothing_of_the_working_tree(
    tmp_path: Path,
) -> None:
    repository = tmp_path / "repository"
    (repository / "src").mkdir(parents=True)
    (repository / "src" / "a.py").write_text("a = 1\n")
    (repository / ".gitignore").write_text("ignored/\n")
    _git(repository, "init", "-q")
    _git(repository, "add", ".")
    _git(repository, "commit", "-q", "-m", "one", "--date", "2026-11-28T19:06:58+00:00")
    (repository / "src" / "a.py").write_text("a = 2\n")  # changed, and not committed
    (repository / "untracked.py").write_text("")
    (repository / "ignored").mkdir()
    (repository / "ignored" / "cache").write_text("")
    check.export(repository, tmp_path / "out" / "source")
    exported = sorted(
        str(path.relative_to(tmp_path / "out"))
        for path in (tmp_path / "out").rglob("*")
        if path.is_file()
    )
    assert exported == ["source/.gitignore", "source/src/a.py"]
    assert (tmp_path / "out" / "source" / "src" / "a.py").read_text() == "a = 1\n"
    sha, epoch = check.commit(repository)
    assert sha == _git(repository, "rev-parse", "HEAD")
    assert epoch == int(_git(repository, "log", "-1", "--format=%ct"))


def test_the_second_build_changes_what_must_not_reach_the_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source"
    (source / "src").mkdir(parents=True)
    (source / "src" / "a.py").write_text("a = 1\n")
    ran: list[dict[str, Any]] = []

    def build(argv: list[str], **given: Any) -> Any:
        ran.append({"argv": argv, **given})
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(check.subprocess, "run", build)
    monkeypatch.setenv("TZ", "UTC")
    monkeypatch.setenv("SOURCE_DATE_EPOCH", "1")  # whatever this machine sets is replaced
    before = (source / "src" / "a.py").stat().st_mtime
    check.build(source, tmp_path / "first", EPOCH)
    check.build(source, tmp_path / "second", EPOCH, elsewhere=True)
    first, second = ran
    # The release's own command, in the source, both times.
    assert first["argv"] == ["uv", "build", "--out-dir", str(tmp_path / "first")]
    assert second["argv"] == ["uv", "build", "--out-dir", str(tmp_path / "second")]
    assert first["cwd"] == second["cwd"] == source
    assert first["env"]["SOURCE_DATE_EPOCH"] == second["env"]["SOURCE_DATE_EPOCH"] == str(EPOCH)
    # The first as this machine is set up, with the usual umask.
    assert first["env"]["TZ"] == "UTC" and first["umask"] == 0o022
    assert (source / "src" / "a.py").stat().st_mtime in (before, check.MOVED_TO)
    # The second elsewhere: another zone, locale and umask, and every file's time moved.
    assert {key: second["env"][key] for key in check.ELSEWHERE} == {
        "TZ": "Pacific/Kiritimati",
        "LC_ALL": "C",
        "LANG": "C",
    }
    assert second["umask"] == 0o077
    assert (source / "src" / "a.py").stat().st_mtime == check.MOVED_TO == 978307200
    assert os.environ["TZ"] == "UTC"  # this process is as it was


def test_a_build_that_fails_stops_the_check_with_what_it_said(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fails(argv: list[str], **given: Any) -> Any:
        return subprocess.CompletedProcess(argv, 2, "", "error: no such backend")

    monkeypatch.setattr(check.subprocess, "run", fails)
    with pytest.raises(SystemExit, match=r"the build failed in .*\nerror: no such backend"):
        check.build(tmp_path, tmp_path / "out", EPOCH)


@pytest.fixture
def builds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[tuple[Path, bool]]:
    """`main` on stand-ins: the commit is not exported, and a build writes a small sdist and
    wheel, the same each time unless a test says otherwise."""
    made: list[tuple[Path, bool]] = []

    def build(source: Path, out: Path, epoch: int, *, elsewhere: bool = False) -> None:
        assert source.is_dir() and epoch == EPOCH
        made.append((out, elsewhere))
        _built(out)

    monkeypatch.setattr(check, "commit", lambda root=ROOT: ("c" * 40, EPOCH))
    monkeypatch.setattr(check, "export", lambda root, destination: destination.mkdir(parents=True))
    monkeypatch.setattr(check, "build", build)
    monkeypatch.setattr(check, "check_backend", lambda source: None)
    return made


def test_the_check_builds_twice_in_folders_of_another_name_and_depth(
    builds: list[tuple[Path, bool]], capsys: pytest.CaptureFixture[str]
) -> None:
    assert check.main([]) == 0
    (first, as_release), (second, elsewhere) = builds
    assert (as_release, elsewhere) == (False, True)
    assert first.name == second.name == "dist" and first.parent != second.parent
    assert len(second.parts) > len(first.parts)
    out = capsys.readouterr().out.splitlines()
    assert out[0] == f"commit {'c' * 40}, SOURCE_DATE_EPOCH={EPOCH} (2026-11-28T19:06:58Z)"
    assert out[1].startswith("ok  mendari-9.9.9-py3-none-any.whl  sha256:")
    assert out[2].startswith("ok  mendari-9.9.9.tar.gz  sha256:")
    assert out[3] == (
        "ok  the same bytes, built twice: the second build elsewhere (TZ=Pacific/Kiritimati, "
        "LC_ALL=C, LANG=C, umask 077, every source file's time moved)"
    )
    assert not first.exists()  # what it built is gone with the run


def test_files_already_built_are_compared_with_one_rebuild_made_elsewhere(
    tmp_path: Path, builds: list[tuple[Path, bool]], capsys: pytest.CaptureFixture[str]
) -> None:
    """As a release does: `dist/` is what it will publish, built in its checkout."""
    dist = _built(tmp_path / "dist")
    assert check.main(["--against", str(dist)]) == 0
    assert [elsewhere for _, elsewhere in builds] == [True]
    assert f"ok  the same bytes, as {dist} holds them" in capsys.readouterr().out

    _sdist(dist, files={"mendari-9.9.9/PKG-INFO": b"Name: mendari\n", "mendari-9.9.9/left.py": b""})
    assert check.main(["--against", str(dist)]) == 1
    said = capsys.readouterr()
    assert "differs  mendari-9.9.9.tar.gz  sha256:" in said.out
    assert "ok  mendari-9.9.9-py3-none-any.whl  sha256:" in said.out
    assert f"differs:   only in {dist}: mendari-9.9.9/left.py" in said.err
    assert "the same bytes" not in said.out


# -- CI and the release ----------------------------------------------------------------------------

# How a release builds: the words the check rebuilds with.
RELEASE_BUILD = f'SOURCE_DATE_EPOCH="$({" ".join(check.EPOCH)})" {" ".join(check.BUILD)}'


def test_a_release_builds_as_the_check_rebuilds_and_compares_before_it_hands_the_files_on() -> None:
    assert RELEASE_BUILD == 'SOURCE_DATE_EPOCH="$(git log -1 --format=%ct)" uv build'
    release = yaml.safe_load((WORKFLOWS / "release.yml").read_text())
    steps = release["jobs"]["build"]["steps"]
    runs = [step.get("run", "") for step in steps]
    built = runs.index(RELEASE_BUILD)
    assert runs[built + 1] == "python3 scripts/check_rebuild.py --against dist"
    assert not {"if", "continue-on-error", "env"} & (set(steps[built]) | set(steps[built + 1]))
    (handed_on,) = [
        i for i, step in enumerate(steps) if step.get("uses", "").startswith("actions/upload-")
    ]
    assert built + 1 < handed_on and steps[handed_on]["with"]["path"] == "dist/"
    # The variable is this one step's: no other build in the workflow, and no job, sets it.
    text = (WORKFLOWS / "release.yml").read_text()
    assert text.count("SOURCE_DATE_EPOCH") == 1 and text.count("uv build") == 1


def test_ci_rebuilds_every_change() -> None:
    ci = yaml.safe_load((WORKFLOWS / "ci.yml").read_text())
    job = ci["jobs"]["rebuild"]
    assert not {"if", "continue-on-error", "permissions", "needs"} & set(job)
    assert not any({"if", "continue-on-error"} & set(step) for step in job["steps"])
    assert [step["run"] for step in job["steps"] if "run" in step] == [
        "python3 scripts/check_rebuild.py"
    ]
    # With the release's uv and Python, and nothing kept from an earlier run.
    (setup,) = [step for step in job["steps"] if step.get("uses", "").startswith("astral-sh/")]
    builds = yaml.safe_load((WORKFLOWS / "release.yml").read_text())["jobs"]["build"]["steps"]
    (releases,) = [step for step in builds if step.get("uses", "").startswith("astral-sh/")]
    assert setup["uses"] == releases["uses"]
    assert setup["with"] == {**releases["with"], "enable-cache": False}


def test_the_backend_that_makes_the_build_repeatable_is_pinned() -> None:
    """hatchling builds reproducibly unless told otherwise: nothing in pyproject.toml tells it
    otherwise, and its version does not move by itself."""
    import tomllib

    project = tomllib.loads((ROOT / "pyproject.toml").read_text())
    assert project["build-system"]["build-backend"] == "hatchling.build"
    pins = project["build-system"]["requires"]
    assert any(pin.startswith("hatchling==") for pin in pins)
    assert "reproducible" not in project["tool"]["hatch"].get("build", {})


def test_rebuild_refuses_a_build_dependency_left_to_the_resolver(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Even two byte-identical builds today can drift when an unpinned dependency updates."""
    project = tmp_path / "pyproject.toml"
    project.write_text('[build-system]\nrequires = ["backend==1.0"]\n')

    def resolved(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert kwargs["input"].strip() == "backend==1.0"
        return subprocess.CompletedProcess(argv, 0, "backend==1.0\nhelper==2.0\n", "")

    monkeypatch.setattr(check.subprocess, "run", resolved)
    with pytest.raises(SystemExit, match=r"helper==2\.0"):
        check.check_backend(tmp_path)


def test_rebuild_rejects_a_range_even_if_it_resolves_to_the_current_version(
    tmp_path: Path,
) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["backend==1.0", "helper>=2.0"]\n'
    )
    with pytest.raises(SystemExit, match=r"helper>=2\.0"):
        check.check_backend(tmp_path)


def test_rebuild_checks_the_exported_commit_before_any_build(
    builds: list[tuple[Path, bool]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def refused(source: Path) -> None:
        assert source.is_dir() and source != ROOT
        raise SystemExit("unpinned dependency")

    monkeypatch.setattr(check, "check_backend", refused)
    with pytest.raises(SystemExit, match="unpinned dependency"):
        check.main([])
    assert builds == []
