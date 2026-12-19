# SPDX-License-Identifier: Apache-2.0
"""The GIL sampling diagnostic (`tests/support/gil_samples.py`): py-spy, pinned, records which
thread held the interpreter's lock in the overload's start and steady windows. Here offline: what
it is asked, how its output is read, how the driver keeps its runs apart from judged ones, and
the workflow that runs it. Every sample here is written, none taken."""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any

import pytest
import yaml

from tests.support import gil_samples as gil
from tests.support import late_refusal as first
from tests.support import load_job as job
from tests.support.load_job import ROOT
from tests.test_late_refusal import _overload

# py-spy's raw output (`--format raw --threads --gil`): one line a distinct stack, its frames
# from the thread down, then how many samples had it.
LOOP = "thread (4101): MainThread;<module> (mendari/cli.py:10);run (asyncio/runners.py:118)"
TURN = f"{LOOP};run_forever (asyncio/base_events.py:641)"
WORKER = "AnyIO worker thread;run (threading.py:1012);run (anyio/_backends/_asyncio.py:967)"
RAW = "\n".join(
    [
        f"{TURN};_run_once (asyncio/base_events.py:1987);_run (asyncio/events.py:88);"
        "data_received (uvicorn/protocols/http/h11_impl.py:180) 30",
        f"{TURN};_run_once (asyncio/base_events.py:1949);select (selectors.py:468) 10",
        f"thread (4102): {WORKER};decide (mendari/server/routes.py:400) 25",
        f"thread (4103): {WORKER};execute (psycopg/cursor.py:97) 5",
        "thread (4104): pool-1-worker-0;run (threading.py:1012);"
        "worker (psycopg_pool/pool.py:575) 4",
        "thread (4105);run (threading.py:1012);answer (tests/support/load_server.py:290) 1",
        "",
    ]
)


def test_the_raw_output_is_read_by_thread_and_role() -> None:
    read = gil.summary(RAW, rate=100, seconds=1.0)
    assert read["samples"] == 75 and read["expected"] == 100
    assert read["held_share"] == 0.75
    assert read["by_role"] == {"event loop": 40, "worker": 30, "pool": 4, "other": 1}
    loop, *_ = read["by_thread"]
    assert (loop["thread"], loop["role"], loop["samples"]) == ("4101: MainThread", "event loop", 40)
    assert loop["leaves"] == [
        ["data_received (uvicorn/protocols/http/h11_impl.py:180)", 30],
        ["select (selectors.py:468)", 10],
    ]
    # Threads in the order of how long each held the lock, the busiest first.
    assert [each["samples"] for each in read["by_thread"]] == [40, 25, 5, 4, 1]
    assert read["by_thread"][-1]["thread"] == "4105"


def test_a_thread_is_the_event_loop_once_any_of_its_stacks_runs_it() -> None:
    lines = [
        "thread (7): MainThread;<module> (x.py:1);serve (uvicorn/server.py:60) 3",
        "thread (7): MainThread;<module> (x.py:1);_run_once (asyncio/base_events.py:1) 1",
    ]
    (only,) = gil.summary("\n".join(lines), rate=10, seconds=1.0)["by_thread"]
    assert only["role"] == "event loop" and only["samples"] == 4


@pytest.mark.parametrize(
    ("line", "role"),
    [
        ("thread (1): asyncio_0;run (threading.py:1) 1", "executor"),
        ("thread (1): ThreadPoolExecutor-0_0;run (threading.py:1) 1", "executor"),
        ("thread (1): Thread-3;getconn (psycopg_pool/pool.py:1) 1", "pool"),
        ("thread (1): AnyIO worker thread;run (threading.py:1) 1", "worker"),
        ("thread (1): Thread-9;run (threading.py:1) 1", "other"),
    ],
)
def test_each_role(line: str, role: str) -> None:
    (only,) = gil.summary(line, rate=10, seconds=1.0)["by_thread"]
    assert only["role"] == role


@pytest.mark.parametrize(
    "text",
    [
        "thread (1): MainThread;run (x.py:1)",  # no count
        "thread (1): MainThread;run (x.py:1) many",
        "run (x.py:1) 3",  # no thread: py-spy was not asked for --threads
    ],
)
def test_output_it_cannot_read_is_refused(text: str) -> None:
    with pytest.raises(ValueError):
        gil.summary(text, rate=10, seconds=1.0)


def test_nothing_sampled_is_read_as_nobody_holding_the_lock() -> None:
    read = gil.summary("", rate=100, seconds=2.0)
    assert (read["samples"], read["expected"], read["held_share"]) == (0, 200, 0.0)
    assert read["by_thread"] == [] and read["by_role"] == {}


def test_py_spy_is_asked_for_the_holder_alone_by_thread_without_stopping_the_server() -> None:
    asked = gil.command("/tool/py-spy", 4242, 10, Path("/out/steady-0.txt"))
    assert asked[:2] == ["/tool/py-spy", "record"]
    assert {"--gil", "--threads", "--nonblocking"} <= set(asked)
    pairs = dict(zip(asked[2::2], asked[3::2], strict=False))
    assert pairs["--pid"] == "4242" and pairs["--duration"] == "10"
    assert pairs["--rate"] == str(gil.RATE) and pairs["--format"] == "raw"
    assert asked[asked.index("--output") + 1] == "/out/steady-0.txt"
    assert "--subprocesses" not in asked and "--idle" not in asked


def test_the_windows_are_the_start_and_steady_seconds_and_never_reach_the_move() -> None:
    """py-spy begins sampling only once it has attached, at a time its raw output never says:
    `start` is launched early and long enough to take in the late refusals' whole stretch even
    when sampling begins `ATTACH_S` after the launch."""
    (start_at, start_s), (steady_at, steady_s) = gil.WINDOWS["start"], gil.WINDOWS["steady"]
    assert {"start": first.WINDOWS["start"]} == gil.COVERS
    assert {"steady": first.WINDOWS["steady"]} == gil.WITHIN
    assert gil.ATTACH_S >= 1.0
    lo, hi = gil.COVERS["start"]
    assert start_at + gil.ATTACH_S <= lo and start_at + start_s >= hi
    assert steady_at >= first.WINDOW_S and steady_at + steady_s + gil.ATTACH_S <= job.MOVE_S
    assert all(isinstance(seconds, int) for _, seconds in gil.WINDOWS.values())


@pytest.mark.parametrize(
    ("window", "launched", "ended", "said"),
    [
        ("start", -1.0, 1.1, None),  # sampled from -0.9 at the latest: it took in 0 to 0.7
        ("start", -1.0, 2.2, "may have missed part of 0.0 to 0.7 s"),  # from 0.2 at the latest
        ("start", -1.5, 0.6, "may have missed part of 0.0 to 0.7 s"),  # it ended by 0.5 at least
        ("start", -1.0, 1.05, None),
        ("steady", 10.0, 20.5, None),
        ("steady", 10.0, 30.5, "went beyond 0.7 to 30.0 s"),  # sampled past the move
        ("steady", 0.5, 20.0, "went beyond 0.7 to 30.0 s"),  # launched in the start
        ("other", 0.0, 99.0, None),  # a window with no stretch of its own is not checked
    ],
)
def test_a_window_whose_sampling_may_have_missed_its_stretch_is_said(
    window: str, launched: float, ended: float, said: str | None
) -> None:
    """When sampling began is known only to lie between py-spy's launch and its end less its
    seconds (count-based, its sampling takes at least that): a window that may not have taken in
    its stretch, or may have reached beyond it, says so under `harness`."""
    seconds = 2 if window == "start" else 10
    record = {"window": window, "server": 0, "from_s": launched, "ended_s": ended}
    found = gil.coverage({**record, "seconds": seconds})
    assert (found is None) if said is None else (found is not None and said in found)


# -- the tool, pinned and outside the product ------------------------------------------------


def test_py_spy_is_pinned_by_version_and_hash_and_is_no_dependency_of_the_project() -> None:
    lines = [x for x in gil.REQUIREMENTS.read_text().splitlines() if not x.startswith("#")]
    pinned = " ".join(line.rstrip("\\").strip() for line in lines)
    assert re.fullmatch(r"py-spy==\d+\.\d+\.\d+( --hash=sha256:[0-9a-f]{64})+", pinned.strip())
    assert gil.version() == "0.4.1"
    for where in ("pyproject.toml", "uv.lock"):
        assert "py-spy" not in (ROOT / where).read_text(), where


def test_the_pinned_py_spy_reads_the_runners_python() -> None:
    gil_job = _workflow()["jobs"]["gil-sampling"]
    (setup,) = [s for s in gil_job["steps"] if "setup-uv" in s.get("uses", "")]
    assert setup["with"]["python-version"] in gil.PYTHONS
    # `uv sync` builds the servers' environment on the interpreter `.python-version` names.
    assert (ROOT / ".python-version").read_text().strip() in gil.PYTHONS
    # The interpreter the servers run on is the one py-spy is pinned for.
    load = _workflow()["jobs"]["load"]["steps"]
    (ordinary,) = [s for s in load if "setup-uv" in s.get("uses", "")]
    assert setup == ordinary


# -- the driver --------------------------------------------------------------------------------


def test_sampled_runs_are_kept_apart_from_judged_ones(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    taken: list[Any] = []

    class Sampled:
        def __init__(self, py_spy: str, pids: list[int], began: float, folder: Path) -> None:
            taken.append((py_spy, pids, began, folder))

        def start(self) -> None: ...

        def join(self) -> dict[str, Any]:
            return {"py_spy": gil.version(), "windows": {}, "samples": [], "harness": []}

    monkeypatch.setattr(gil, "Sampler", Sampled)
    found, asked, offers = _overload(
        monkeypatch, tmp_path, move_callers=True, gil_samples=tmp_path, py_spy="/tool/py-spy"
    )
    ((py_spy, pids, began, folder),) = taken
    assert (py_spy, pids, folder) == ("/tool/py-spy", [4242], tmp_path)
    # The stream's own start, and the move 30 s after it, as the job computes it: `moved_at`
    # less 30 is not always that start in floating point (243.91260471 + 30 - 30 is not).
    (_, (stream_began, _)) = offers[3]
    assert began == stream_began and asked["moved_at"] == began + job.MOVE_S
    assert found["failures"] == [] and found["gil_sampling"]["py_spy"] == "0.4.1"
    # Never a judged run, nor one of a trial's: neither reader takes it.
    assert found["late_refusal_runs"]["rule"] is None and "late_refusal_trial" not in found
    path = tmp_path / "reports" / "gil.json"
    path.parent.mkdir()
    path.write_text(json.dumps({"commit": "c", "baseline": "b", "parts": {"overload": found}}))
    with pytest.raises(SystemExit, match="no report of the rule"):
        first.reports([tmp_path / "reports"])
    plain, _, _ = _overload(monkeypatch, tmp_path, move_callers=True)
    assert "gil_sampling" not in plain and len(taken) == 1


@pytest.mark.parametrize(
    "more",
    [
        ["--part", "overload", "--gil-samples", "out"],  # not with the experiment
        ["--part", "orgs", "--gil-samples", "out", "--py-spy", "p"],
        ["--part", "overload", "--move-callers", "--gil-samples", "out"],  # no py-spy given
        ["--part", "overload", "--move-callers", "--py-spy", "p"],  # nowhere to keep them
    ],
)
def test_sampling_is_asked_only_of_the_experiment(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], more: list[str]
) -> None:
    monkeypatch.setenv("MENDARI_TEST_DATABASE_URL", "unused")
    monkeypatch.setattr(job, "overload", lambda *_: pytest.fail("it ran"))
    with pytest.raises(SystemExit) as stopped:
        job.main(more)
    assert stopped.value.code == 2 and "--gil-samples" in capsys.readouterr().err


def test_a_window_py_spy_could_not_sample_is_said_and_raises_nothing(tmp_path: Path) -> None:
    """A py-spy that fails (no permission to read the server, a Python it does not know) leaves
    its error in the report, and the run goes on."""
    tool = tmp_path / "py-spy"
    tool.write_text("#!/bin/sh\necho 'Permission denied (os error 13)' >&2\nexit 1\n")
    tool.chmod(0o755)
    sampler = gil.Sampler(
        str(tool), [1], time.perf_counter(), tmp_path, windows={"start": (0.0, 1)}
    )
    sampler.start()
    found = sampler.join()
    (record,) = found["samples"]
    assert record["exit"] == 1 and "Permission denied" in record["error"]
    assert found["harness"] == ["py-spy did not sample server 0 in the window start"]


def test_no_server_to_sample_is_said(tmp_path: Path) -> None:
    sampler = gil.Sampler("/tool/py-spy", [], time.perf_counter(), tmp_path, windows={})
    sampler.start()
    assert sampler.join()["harness"] == ["py-spy was given no server process to sample"]


def test_a_window_sampled_is_read_from_its_file(tmp_path: Path) -> None:
    tool = tmp_path / "py-spy"
    tool.write_text(
        '#!/bin/sh\nwhile [ $# -gt 0 ]; do [ "$1" = --output ] && out=$2; shift; done\n'
        f"cat > \"$out\" <<'EOF'\n{RAW}EOF\n"
    )
    tool.chmod(0o755)
    sampler = gil.Sampler(
        str(tool), [1], time.perf_counter(), tmp_path, windows={"start": (0.0, 1)}
    )
    sampler.start()
    found = sampler.join()
    (record,) = found["samples"]
    assert (record["window"], record["server"], record["exit"]) == ("start", 0, 0)
    assert record["samples"] == 75 and (tmp_path / record["file"]).exists()
    assert record["from_s"] <= record["ended_s"]
    assert found["harness"] == []


def _writing(tmp_path: Path, printed: str) -> str:
    """A py-spy that writes, as its output, what `printf` makes of `printed`."""
    tool = tmp_path / "py-spy"
    tool.write_text(
        '#!/bin/sh\nwhile [ $# -gt 0 ]; do [ "$1" = --output ] && out=$2; shift; done\n'
        f"printf '{printed}' > \"$out\"\n"
    )
    tool.chmod(0o755)
    return str(tool)


def test_a_torn_stack_is_counted_and_its_window_kept(tmp_path: Path) -> None:
    """Run 3 and 4 of the first dispatch (50186513172): `--nonblocking` read one stack of each
    while its thread changed it, and wrote bytes that are no UTF-8. The window was lost with
    nothing said. A torn stack is still its thread's sample: counted, and how many were torn
    recorded."""
    torn = (
        r"thread (3599): AnyIO worker thread;\372\251\247\260 (\360\231\266\200);"
        r"pipeline (psycopg/connection.py:447) 1\n"
    )
    whole = r"thread (4102): AnyIO worker thread;decide (mendari/server/routes.py:400) 25\n"
    sampler = gil.Sampler(
        _writing(tmp_path, whole + torn),
        [1],
        time.perf_counter(),
        tmp_path,
        windows={"start": (0.0, 1)},
    )
    sampler.start()
    found = sampler.join()
    (record,) = found["samples"]
    assert (record["samples"], record["torn"]) == (26, 1)
    assert {each["thread"] for each in record["by_thread"]} == {
        "3599: AnyIO worker thread",
        "4102: AnyIO worker thread",
    }
    assert found["harness"] == []


@pytest.mark.parametrize(
    ("torn", "no_utf8"),
    [
        (b"\x1c\x01", 0),
        (b"\x0b", 0),
        (b"\x0c", 0),
        (b"\xc2\x85", 0),
        (b"\xe2\x80\xa8", 0),
        (b"\xff\x1c", 1),
    ],
)
def test_a_line_ends_only_at_a_newline(torn: bytes, no_utf8: int) -> None:
    """Characters `str.splitlines` would end a line at, inside a torn stack, keep it one line:
    the window keeps its other samples and the torn one is its thread's."""
    raw = (
        b"thread (1): AnyIO worker thread;a (x.py:1) 5\n"
        b"thread (2): AnyIO worker thread;" + torn + b"garbled (y.py:2) 1\n"
    )
    found = gil.read(raw, 1)
    assert "unread" not in found
    assert found["samples"] == 6
    assert found["torn"] == no_utf8


def test_py_spys_error_that_is_no_utf8_is_kept_and_stops_nothing(tmp_path: Path) -> None:
    tool = tmp_path / "py-spy"
    tool.write_text("#!/bin/sh\nprintf 'denied \\377\\376' >&2\nexit 1\n")
    tool.chmod(0o755)
    sampler = gil.Sampler(
        str(tool), [1, 2], time.perf_counter(), tmp_path, windows={"start": (0.0, 1)}
    )
    sampler.start()
    found = sampler.join()
    assert [each["server"] for each in found["samples"]] == [0, 1]
    assert all(each["error"].startswith("denied ") for each in found["samples"])
    assert found["harness"] == [
        "py-spy did not sample server 0 in the window start",
        "py-spy did not sample server 1 in the window start",
    ]


def test_output_it_cannot_read_is_said_and_the_next_window_still_sampled(tmp_path: Path) -> None:
    sampler = gil.Sampler(
        _writing(tmp_path, r"not a stack\n"),
        [1],
        time.perf_counter(),
        tmp_path,
        windows={"start": (0.0, 1), "steady": (0.0, 1)},
    )
    sampler.start()
    found = sampler.join()
    assert [each["window"] for each in found["samples"]] == ["start", "steady"]
    assert all("a line py-spy's raw format" in each["unread"] for each in found["samples"])
    assert found["harness"] == [
        "py-spy's output of server 0 in the window start could not be read",
        "py-spy's output of server 0 in the window steady could not be read",
    ]


def test_a_sampler_that_stops_says_why_and_each_window_it_left(tmp_path: Path) -> None:
    sampler = gil.Sampler(
        str(tmp_path / "no-py-spy"),
        [1, 2],
        time.perf_counter(),
        tmp_path,
        windows={"start": (0.0, 1), "steady": (0.0, 1)},
    )
    sampler.start()
    found = sampler.join()
    assert found["samples"] == []
    (stopped, *left) = found["harness"]
    assert stopped.startswith("the sampler stopped: FileNotFoundError")
    assert left == [
        f"server {server} recorded nothing in the window {window}"
        for window in ("start", "steady")
        for server in (0, 1)
    ]


# -- the workflow ------------------------------------------------------------------------------


def _workflow() -> dict[Any, Any]:
    loaded = yaml.safe_load((ROOT / ".github/workflows/load.yml").read_text())
    assert isinstance(loaded, dict)
    return loaded


def test_sampling_runs_by_hand_under_its_own_title_and_artifact() -> None:
    workflow = _workflow()
    triggers = workflow["on"] if "on" in workflow else workflow[True]
    assert "gil_sampling" not in triggers["workflow_call"]["inputs"]
    assert triggers["workflow_dispatch"]["inputs"]["gil_sampling"]["default"] is False
    assert f"inputs.gil_sampling && '{gil.TITLE}'" in workflow["run-name"]
    sampled = workflow["jobs"]["gil-sampling"]
    assert sampled["if"] == "github.event_name == 'workflow_dispatch' && inputs.gil_sampling"
    assert "permissions" not in sampled
    load = workflow["jobs"]["load"]["steps"]
    (at,) = [i for i, step in enumerate(load) if "--part overload" in step.get("run", "")]
    assert sampled["steps"][:at] == load[:at]  # the same checkout, database and install
    tool, script = sampled["steps"][at]["run"], sampled["steps"][at + 1]["run"]
    assert "--require-hashes" in tool and str(gil.REQUIREMENTS.relative_to(ROOT)) in tool
    assert "uv sync" not in tool and "uv add" not in tool  # never into the project's environment
    assert "kernel.yama.ptrace_scope=0" in tool
    assert "--part overload --move-callers --gil-samples gil-samples" in script
    assert '--py-spy "$RUNNER_TEMP/py-spy/bin/py-spy"' in script
    (kept,) = [step for step in sampled["steps"] if "upload-artifact" in step.get("uses", "")]
    assert kept["if"] == "always()"
    assert kept["with"]["name"] == "gil-samples-${{ github.run_attempt }}-${{ matrix.repeat }}"
    assert kept["with"]["path"] == "gil-samples/"
    # Read by no rule: no job reads these, and no reader's pattern takes them.
    jobs = str(workflow["jobs"])
    assert "pattern: gil-samples" not in jobs and "'pattern': 'gil-samples" not in jobs


def test_no_artifact_pattern_takes_another_experiments_reports() -> None:
    names = {
        name: [
            step["with"]["name"]
            for step in each["steps"]
            if "upload-artifact" in step.get("uses", "")
        ]
        for name, each in _workflow()["jobs"].items()
    }
    patterns = [
        step["with"]["pattern"].rstrip("*")
        for each in _workflow()["jobs"].values()
        for step in each["steps"]
        if "download-artifact" in step.get("uses", "")
    ]
    for pattern in patterns:
        takes = {
            job_name for job_name, kept in names.items() if any(n.startswith(pattern) for n in kept)
        }
        assert len(takes) == 1, (pattern, takes)
