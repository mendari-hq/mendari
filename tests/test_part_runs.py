# SPDX-License-Identifier: Apache-2.0
"""What the parts of one run of the suite saw, put together (`tests/support/part_runs.py`): a
part leaves its file, the files are held to be one run of the whole suite, and the whole run's
comparisons are made over them, as CI's job `test (3.12)` makes them."""

from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from tests import lock_ratchet
from tests.conftest import POSTGRES_URL
from tests.support import part_runs, suite_parts, writer_pin

ROOT = Path(__file__).resolve().parents[1]
COMMIT = "c" * 40
PARTS = 3
PYTHON = "3.12"


def a_run(part: int) -> part_runs.Run:
    """What part `part` of three saw: 10 tests collected, of which it kept `part + 1`, and one
    more in the last."""
    site = lock_ratchet.Site(statements=(1, "tests/a.py::b"))
    return {
        "commit": COMMIT,
        "part": part,
        "parts": PARTS,
        "attempt": 1,
        "python": PYTHON,
        "exitstatus": 0,
        "default": True,
        "collected": {"tests": 10, "sha256": "d" * 64},
        "kept": {1: 2, 2: 3, 3: 5}[part],
        "pins": {s: {"kinds": {}, "documents": {}, "values": {}} for s in writer_pin.STORES},
        "lock": {"sites": {"mendari.core.db:a": site.as_json()}, "other": 0},
    }


def leave(folder: Path, runs: list[part_runs.Run]) -> None:
    """Each run's file in a folder of its own, as the job's download puts them."""
    for at, run in enumerate(runs):
        place = folder / f"suite-part-{at}"
        place.mkdir(parents=True)
        (place / f"suite-part-{run['part']}.json").write_text(part_runs.sealed(run))


def test_every_part_once_is_one_run_whatever_order_the_files_are_in(tmp_path: Path) -> None:
    leave(tmp_path, [a_run(3), a_run(1), a_run(2)])
    runs, problems = part_runs.gather(tmp_path, PARTS, COMMIT, PYTHON)
    assert problems == []
    assert [run["part"] for run in runs] == [1, 2, 3]


def test_a_part_run_again_is_read_from_its_last_attempt(tmp_path: Path) -> None:
    """GitHub's "Re-run failed jobs" leaves a second file of the parts it ran, and "Re-run all
    jobs" of each: the last is read, wherever it lies. Two of one attempt are no re-run, and are
    refused."""
    again = {**a_run(2), "attempt": 10, "exitstatus": 0}
    again["pins"] = {**again["pins"], "told": "apart"}
    for order in ([a_run(1), a_run(2), a_run(3), again], [again, a_run(3), a_run(2), a_run(1)]):
        folder = tmp_path / str(order.index(again))
        leave(folder, order)
        runs, problems = part_runs.gather(folder, PARTS, COMMIT, PYTHON)
        assert problems == [] and runs == [a_run(1), again, a_run(3)]
    leave(tmp_path / "twice", [a_run(1), again, again, a_run(2), a_run(3)])
    assert part_runs.gather(tmp_path / "twice", PARTS, COMMIT, PYTHON)[1] == [
        "suite-part-2/suite-part-2.json: part 2 is there twice, of attempt 10"
    ]


def test_parts_all_run_on_another_python_are_refused(tmp_path: Path) -> None:
    """The check is named `test (3.12)`: parts that agree on another version are none of it."""
    leave(tmp_path, [{**a_run(part), "python": "3.13"} for part in (1, 2, 3)])
    problems = part_runs.gather(tmp_path, PARTS, COMMIT, PYTHON)[1]
    assert len(problems) == 3
    assert all(problem.endswith("it ran on Python 3.13, not 3.12") for problem in problems)


WRONG: dict[str, tuple[Callable[[part_runs.Run], object], str]] = {
    "another commit": (
        lambda run: run.update(commit="e" * 40),
        f"it ran at commit {'e' * 40}, not {COMMIT}",
    ),
    "another number of parts": (lambda run: run.update(parts=4), "it is of 4 parts, not 3"),
    "a part twice": (lambda run: run.update(part=1), "part 1 is there twice, of attempt 1"),
    "a part there is none of": (lambda run: run.update(part=4), "there is no part 4 of 3"),
    "a run that failed": (
        lambda run: run.update(exitstatus=1),
        "its run did not pass (exit status 1)",
    ),
    "a selection": (
        lambda run: run.update(default=False),
        "its run selected less than the part, or collected only",
    ),
    "no ratchet": (
        lambda run: run.update(lock=None),
        "its run counted no session under the chain's lock (MENDARI_LOCK_RATCHET)",
    ),
    "a ratchet that saw nothing": (
        lambda run: run["lock"].update(sites={}),
        "its run counted no session under the chain's lock (MENDARI_LOCK_RATCHET)",
    ),
    "another Python": (
        lambda run: run.update(python="3.13"),
        "it ran on Python 3.13, not 3.12",
    ),
    "other tests collected": (
        lambda run: run["collected"].update(sha256="f" * 64),
        "the parts did not collect the same tests",
    ),
    "a test no part kept": (
        lambda run: run.update(kept=2),
        "the parts kept 9 of the 10 tests collected",
    ),
    "a field missing": (lambda run: run.pop("kept"), "it does not hold what a part's run saw"),
}


@pytest.mark.parametrize("name", WRONG)
def test_files_that_are_not_one_run_of_the_whole_suite_are_refused(
    name: str, tmp_path: Path
) -> None:
    change, said = WRONG[name]
    second = a_run(2)
    change(second)
    leave(tmp_path, [a_run(1), second, a_run(3)])
    _, problems = part_runs.gather(tmp_path, PARTS, COMMIT, PYTHON)
    assert any(problem.endswith(said) for problem in problems), problems


def test_a_part_that_left_no_file_is_named(tmp_path: Path) -> None:
    leave(tmp_path, [a_run(1), a_run(3)])
    assert part_runs.gather(tmp_path, PARTS, COMMIT, PYTHON)[1] == ["part 2 of 3 left no file"]
    assert part_runs.gather(tmp_path / "none", PARTS, COMMIT, PYTHON)[1] == [
        f"part {part} of 3 left no file" for part in (1, 2, 3)
    ]


def test_a_file_that_is_damaged_is_refused(tmp_path: Path) -> None:
    """Cut short, empty, not text, a figure changed, another format, or a file that is none of
    a part's: each is said, and what it held is not read."""
    whole = part_runs.sealed(a_run(2))
    at = tmp_path / "suite-part-2.json"
    digest = "damaged: its digest is not that of what it holds"
    for text, said in (
        (whole[:-20].encode(), "damaged: it is not JSON"),
        (b"", "damaged: it is not JSON"),
        (b"\xff\xfe\x00", "damaged: it is not JSON"),
        (whole.replace('"kept": 3', '"kept": 4').encode(), digest),
        (b"[]", "it is not a mendari.suite-part/1 file"),
        (whole.replace("suite-part/1", "suite-part/2").encode(), "it is not a"),
    ):
        assert text != whole.encode()
        at.write_bytes(text)
        with pytest.raises(ValueError, match=said):
            part_runs.read(at)
    leave(tmp_path / "all", [a_run(part) for part in (1, 2, 3)])
    (tmp_path / "all" / "notes.txt").write_text("no part's")
    assert part_runs.gather(tmp_path / "all", PARTS, COMMIT, PYTHON)[1] == [
        "notes.txt: damaged: it is not JSON"
    ]


# -- small parts, really run -------------------------------------------------------------------

BACKEND = "postgres" if POSTGRES_URL else "sqlite"
NOTICE = f"tests/test_notice.py::test_a_new_notice_version_asks_again[{BACKEND}]"
HOLD = f"tests/test_hold.py::test_a_hold_covers_what_it_names_and_nothing_else[{BACKEND}]"


def part_run(part: int, workers: str, left: Path) -> subprocess.CompletedProcess[str]:
    """Part `part` of two of a suite of two tests, as CI runs a part of the whole one."""
    command = [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-n", workers]
    command += [suite_parts.OPTION, f"{part}/2", part_runs.OPTION, str(left), NOTICE, HOLD]
    env = {**os.environ, lock_ratchet.ENV: "check" if POSTGRES_URL else "off"}
    env["GITHUB_RUN_ATTEMPT"] = str(part)  # as if the second was run again
    env.pop(lock_ratchet.DIR_ENV, None)  # a run of its own, also when this suite runs under it
    return subprocess.run(command, cwd=ROOT, env=env, capture_output=True, text=True)


def test_parts_really_run_are_held_together_to_what_a_whole_run_is(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Two parts, one in a process and one under pytest-xdist, each with one of two tests. As they
    are, they are refused: they ran two named tests. Taken for parts of a whole run, they hold
    against a pin of just what the two wrote; and a pinned key that neither wrote, or that only
    one part wrote and then does not, fails."""
    runs = []
    for part, workers in ((1, "0"), (2, "2")):
        left = tmp_path / "left" / f"suite-part-{part}.json"
        left.parent.mkdir(exist_ok=True)
        ran = part_run(part, workers, left)
        assert ran.returncode == 0 and "1 passed" in ran.stdout, ran.stdout + ran.stderr
        run = part_runs.read(left)
        assert (run["part"], run["parts"], run["kept"], run["exitstatus"]) == (part, 2, 1, 0)
        assert run["commit"] == part_runs.head() and run["collected"]["tests"] == 2
        assert run["attempt"] == part
        assert run["default"] is False and (run["lock"] is not None) == bool(POSTGRES_URL)
        runs.append(run)
    command = [str(tmp_path / "left"), "--parts", "2", "--python", runs[0]["python"]]
    assert part_runs.main(command) == 1
    said = capsys.readouterr().out
    assert said.count("its run selected less than the part") == 2
    assert said.endswith(part_runs.AGAIN + "\n")

    def check(*held: part_runs.Run) -> tuple[int, str]:
        for run in held:
            run["default"] = True
            run["lock"] = run["lock"] or a_run(1)["lock"]
            path = tmp_path / "left" / f"suite-part-{run['part']}.json"
            path.write_text(part_runs.sealed(run))
        return part_runs.main(command), capsys.readouterr().out

    # A pin of what the two wrote, and no more.
    monkeypatch.setattr(writer_pin, "PINS", tmp_path / "pins")
    if not POSTGRES_URL:  # the made-up site above, which no baseline names
        monkeypatch.setattr(lock_ratchet, "BASELINE", tmp_path / "lock_ratchet.json")
        sites, _ = lock_ratchet.merged([a_run(1)["lock"]])
        lock_ratchet.write_baseline(lock_ratchet.BASELINE, sites)
    writer_pin.PINS.mkdir()
    seen, values = writer_pin.nothing_seen()
    for run in runs:
        writer_pin.merge(json.dumps(run["pins"]), seen, values)
    pins: dict[str, dict[str, Any]] = {}
    for store, mark in writer_pin.marks().items():
        pins[store] = {
            "mark": mark,
            **{
                section: {source: sorted(keys) for source, keys in found.items()}
                for section, found in seen[store].items()
            },
            "values": {
                source: {path: [json.loads(v) for v in held] for path, held in paths.items()}
                for source, paths in values[store].items()
            },
        }
        writer_pin.pin_path(mark).write_text(json.dumps(pins[store]))
    code, said = check(*runs)
    assert code == 0, said
    assert "2 parts, 2 tests collected, each in one part: the whole run's comparisons hold" in said
    assert "read: part 1 of attempt 1, part 2 of attempt 2" in said and part_runs.AGAIN not in said
    if POSTGRES_URL:  # the ratchet's stale figures, which only a whole run can tell
        assert "did not run: on a run of the whole suite, lower them with" in said

    # One part stops writing a key the other never wrote.
    kinds = [set(run["pins"]["engine"]["kinds"]) for run in runs]
    kind = "notice.acknowledged"
    (writer,) = [at for at, found in enumerate(kinds) if kind in found]
    stopped = copy.deepcopy(runs)
    key = stopped[writer]["pins"]["engine"]["kinds"][kind].pop()
    code, said = check(*stopped)
    assert code == 1
    assert f"{kind}: keys the pin holds and nothing written carried: [{key!r}]" in said
    assert "the whole run's comparisons FAIL" in said and said.endswith(part_runs.AGAIN + "\n")

    # A pinned key nothing wrote.
    pins["engine"]["kinds"][kind].append("left_out")
    writer_pin.pin_path(writer_pin.marks()["engine"]).write_text(json.dumps(pins["engine"]))
    code, said = check(*runs)
    assert code == 1
    assert f"{kind}: keys the pin holds and nothing written carried: ['left_out']" in said


def test_a_file_is_left_by_a_part_only(tmp_path: Path) -> None:
    left = tmp_path / "left.json"
    ran = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", part_runs.OPTION, str(left), NOTICE],
        cwd=ROOT, capture_output=True, text=True,
    )  # fmt: skip
    assert ran.returncode == pytest.ExitCode.USAGE_ERROR
    assert "--part-report is what a part of the suite leaves: give --suite-part" in ran.stderr
    assert not left.exists()


def test_the_lock_ratchet_is_judged_over_every_part(monkeypatch: pytest.MonkeyPatch) -> None:
    """The most any part saw of a site is the run's, and a site over its baseline in one fails
    it; a site no part ran is said."""
    monkeypatch.setattr(writer_pin, "against_pin", lambda *a, **k: (False, []))
    held = lock_ratchet.Baselines(
        statements={"mendari.core.db:a": 1, "mendari.core.db:gone": 1},
        bytes={"mendari.core.db:a": 0}, parameters={"mendari.core.db:a": 0},
        rows={"mendari.core.db:a": 0},
    )  # fmt: skip
    monkeypatch.setattr(lock_ratchet, "read_baselines", lambda path: held)
    runs = [a_run(1), a_run(2), a_run(3)]
    failed, lines = part_runs.compare(runs)
    assert not failed
    assert any("0 sites ran fewer statements" in x and "1 did not run" in x for x in lines), lines
    runs[1]["lock"]["sites"]["mendari.core.db:a"]["rows"] = [4, "tests/a.py::b"]
    failed, lines = part_runs.compare(runs)
    assert failed and any(line.startswith("ROWS  mendari.core.db:a: 4 rows") for line in lines)


def test_a_worker_that_said_nothing_is_not_a_run_that_passed(
    tmp_path: Path, pytestconfig: pytest.Config
) -> None:
    """Nor are workers that collected different tests: the file says the run did not pass."""

    class Node:
        workeroutput: dict[str, Any] = {}

    report = part_runs.Report(pytestconfig, tmp_path / "left.json", (1, 2))
    report.controls = True
    report.collected(["a", "b"], 1)
    report.collected(["b", "a"], 1)
    assert report._run(0)["exitstatus"] == 0
    report.pytest_testnodedown(Node(), None)
    assert report._run(0)["exitstatus"] == pytest.ExitCode.INTERNAL_ERROR
    assert report._run(1)["exitstatus"] == 1
    report.lost = 0
    report.collected(["a", "c"], 1)
    assert report._run(0)["exitstatus"] == pytest.ExitCode.INTERNAL_ERROR
