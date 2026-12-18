# SPDX-License-Identifier: Apache-2.0
"""Which thread holds the interpreter's lock while refusals come late (statement 5, the
critique's item 1; notes/plans/e3-trials/load-diagnostics.md, "Who holds the lock")?

    uv run python -m tests.support.load_job --part overload --move-callers \\
      --gil-samples DIRECTORY --py-spy PATH --json DIRECTORY/report.json

A diagnostic, never a trial: it reads no rule and judges nothing. With `--gil-samples` the late
refusal experiment (`--move-callers`, itself unjudged) also runs py-spy, pinned by hash in
`py_spy.txt` and installed apart from the project, against each server process in two windows
of the overload (`WINDOWS`): its start, where the late refusals were, and its steady seconds,
where almost none were. py-spy is asked for the lock's holder alone (`--gil`), by thread
(`--threads`), without stopping the server to read it (`--nonblocking`, so a stack may now and
then be torn; it changes no count of whose the lock was, and a window says how many were, `torn`).
A window that could not be read, and a sampler that stopped, are said under `harness` with each
window it left: none is lost unheard.

What a window records, for each server: the samples py-spy took of a thread holding the lock,
against `RATE` times its seconds; each thread's count and role (`ROLES`: the event loop, a worker
thread the app ran sync code on, a database pool's thread, an executor's, or another), and the
frames it most often held the lock in. A sample in which no thread held it is not written by
py-spy, nor is one it missed, so `held_share` is at most the lock's share held: the rest is
nobody's or unsampled, and is not told apart. py-spy's raw output has no times: a window records
when py-spy was launched and when it ended (`from_s`, `ended_s`), sampling began somewhere between,
and a window that may have missed the stretch it is for (`COVERS`), or reached beyond it
(`WITHIN`), says so under `harness`. `start`'s figures are of its whole two seconds, the late
refusals' 0.7 s among them.

The runs are never pooled with judged ones: each is an unjudged `--move-callers` run, under a
dispatch title of its own, its report and samples kept as an artifact no reader takes, and its
windows under `late_refusal_runs` (rule None), which neither trial's reader reads."""

from __future__ import annotations

import subprocess
import threading
import time
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from tests.support import late_refusal as first

# The title of its dispatches (`run-name` in load.yml).
TITLE = "load: GIL sampling"
REQUIREMENTS = Path(__file__).with_name("py_spy.txt")
# The interpreters the pinned py-spy reads (its `src/python_bindings` at v0.4.1: v3_12_0 and
# v3_13_0, the newest): the runner's and `.python-version`'s is one.
PYTHONS = ("3.12", "3.13")
# Samples a second. Each window's launch and length, in whole seconds (py-spy's `--duration`), from
# the start of the overload. py-spy samples only once it has attached, up to `ATTACH_S` after its
# launch on a busy runner, and its raw output has no times: so `start` is launched `ATTACH_S` before
# the late refusal experiment's first 0.7 s and lasts long enough to take them in whole (with about
# a second of the warm-up before them and some steady time after), and `steady` takes ten seconds
# of its steady ones, ending well before the move at 30 s.
RATE = 500
ATTACH_S = 1.0
WINDOWS: dict[str, tuple[float, int]] = {"start": (-ATTACH_S, 2), "steady": (10.0, 10)}
# The stretch of the experiment a window is for and must take in whole (`COVERS`), or must stay
# inside (`WITHIN`): a window that may not have is said under `harness`.
COVERS = {"start": first.WINDOWS["start"]}
WITHIN = {"steady": first.WINDOWS["steady"]}
# A thread's role, the first that any of its stacks shows, in this order.
ROLES = ("event loop", "worker", "pool", "executor", "other")
LEAVES = 5  # the frames kept of each thread
WAIT_S = 60  # beyond a window's length, before a py-spy that has not ended is stopped

Found = dict[str, Any]


def version() -> str:
    """The pinned py-spy's version."""
    for line in REQUIREMENTS.read_text().splitlines():
        if line.startswith("py-spy=="):
            return line.split("==", 1)[1].split()[0]
    raise ValueError(f"{REQUIREMENTS} pins no py-spy")


def command(py_spy: str, pid: int, seconds: int, out: Path) -> list[str]:
    """py-spy asked for `seconds` of the lock's holder in process `pid`, by thread, into `out`."""
    return [
        py_spy,
        "record",
        "--pid",
        str(pid),
        "--duration",
        str(seconds),
        "--rate",
        str(RATE),
        "--format",
        "raw",
        "--output",
        str(out),
        "--gil",
        "--threads",
        "--nonblocking",
    ]


def _role(name: str, frames: Sequence[str]) -> str:
    """What one stack of a thread named `name` was doing."""
    if any(f.startswith(("_run_once (", "run_forever (")) for f in frames):
        return "event loop"
    if name.startswith("AnyIO worker thread"):
        return "worker"
    if any("psycopg_pool/" in f for f in frames):
        return "pool"
    if name.startswith(("ThreadPoolExecutor", "asyncio_")):
        return "executor"
    return "other"


def _thread(frame: str) -> tuple[str, str]:
    """The thread's label (its id, and its name where py-spy gives one) and its name."""
    if not frame.startswith("thread (") or ")" not in frame:
        raise ValueError(f"a stack without its thread (py-spy not asked for --threads): {frame!r}")
    tid, _, rest = frame.removeprefix("thread (").partition(")")
    name = rest.removeprefix(":").strip()
    return (f"{tid}: {name}" if name else tid), name


def summary(text: str, rate: int, seconds: float) -> Found:
    """py-spy's raw output of one window, read: each line a stack from its thread down, and how
    many samples had it. A line ends only where py-spy ends one, at a newline: a torn stack can
    hold any other character a line could otherwise be split at."""
    counts: Counter[str] = Counter()
    roles: dict[str, str] = {}
    leaves: defaultdict[str, Counter[str]] = defaultdict(Counter)
    for line in text.split("\n"):
        if not line.strip():
            continue
        stack, _, count = line.rpartition(" ")
        if not stack or not count.isdigit():
            raise ValueError(f"a line py-spy's raw format does not make: {line!r}")
        thread, *frames = stack.split(";")
        label, name = _thread(thread)
        counts[label] += int(count)
        role = _role(name, frames)
        known = roles.get(label, role)
        roles[label] = min(known, role, key=ROLES.index)
        leaves[label][frames[-1] if frames else "(no frame)"] += int(count)
    taken = counts.total()
    expected = round(rate * seconds)
    by_role: Counter[str] = Counter()
    for label, n in counts.items():
        by_role[roles[label]] += n
    return {
        "samples": taken,
        "expected": expected,
        "held_share": round(taken / expected, 3) if expected else 0.0,
        "by_role": {role: by_role[role] for role in ROLES if by_role[role]},
        "by_thread": [
            {
                "thread": label,
                "role": roles[label],
                "samples": n,
                "leaves": [[leaf, k] for leaf, k in leaves[label].most_common(LEAVES)],
            }
            for label, n in counts.most_common()
        ],
    }


def read(raw: bytes, seconds: float) -> Found:
    """One window's file, read: `--nonblocking` may tear a stack as its thread changes it, and
    a torn stack can hold bytes that are no UTF-8 (two of the first dispatch's ten runs, one
    line in about 2,000 each). Such a line is still its thread's sample: it is counted, its
    unreadable bytes replaced, and how many lines were torn so is said (`torn`). Output py-spy's
    raw format does not make is not read at all, and why is kept (`unread`)."""
    torn = 0
    for line in raw.split(b"\n"):
        try:
            line.decode("utf-8")
        except UnicodeDecodeError:
            torn += 1
    try:
        found = summary(raw.decode("utf-8", errors="replace"), RATE, seconds)
    except ValueError as error:
        return {"unread": str(error)[:500]}
    return found | {"torn": torn}


def coverage(record: Mapping[str, Any]) -> str | None:
    """Whether a window's sampling may have missed the stretch it is for, or reached beyond it.
    py-spy began sampling somewhere between its launch (`from_s`) and its end less its seconds
    (`ended_s`; counted in samples, its sampling takes about that long or longer, never less)."""
    window, server, seconds = record["window"], record["server"], record["seconds"]
    launched, ended = record["from_s"], record["ended_s"]
    if window in COVERS:
        lo, hi = COVERS[window]
        if ended - seconds > lo or launched + seconds < hi:
            return (
                f"py-spy may have missed part of {lo:.1f} to {hi:.1f} s in the window {window} "
                f"of server {server} (launched at {launched:.3f} s, ended at {ended:.3f} s)"
            )
    if window in WITHIN:
        lo, hi = WITHIN[window]
        if launched < lo or ended > hi:
            return (
                f"py-spy went beyond {lo:.1f} to {hi:.1f} s in the window {window} of server "
                f"{server} (launched at {launched:.3f} s, ended at {ended:.3f} s)"
            )
    return None


class Sampler:
    """py-spy run against each of `pids`, window after window, from a thread of its own: each
    window's output kept in `folder`, and read when the run has ended (`join`)."""

    def __init__(
        self,
        py_spy: str,
        pids: Sequence[int],
        began: float,
        folder: Path,
        windows: Mapping[str, tuple[float, int]] = WINDOWS,
    ) -> None:
        self.py_spy, self.pids, self.began, self.folder = py_spy, list(pids), began, folder
        self.windows = dict(windows)
        self.records: list[Found] = []
        self.stopped: str | None = None
        self.thread = threading.Thread(target=self._run, daemon=True)

    def start(self) -> None:
        self.folder.mkdir(parents=True, exist_ok=True)
        self.thread.start()

    def _run(self) -> None:
        """Each window in turn. Whatever stops it is kept for `join` to say: a thread that died
        unheard would lose every window after it with nothing said."""
        try:
            for window, (offset, seconds) in self.windows.items():
                self._window(window, offset, seconds)
        except Exception as error:  # said under `harness` by `join`, with each window it left
            self.stopped = f"{type(error).__name__}: {error}"

    def _window(self, window: str, offset: float, seconds: int) -> None:
        if (left := self.began + offset - time.perf_counter()) > 0:
            time.sleep(left)
        started = time.perf_counter() - self.began
        running = []
        try:
            for server, pid in enumerate(self.pids):
                out = self.folder / f"{window}-{server}.txt"
                asked = command(self.py_spy, pid, seconds, out)
                process = subprocess.Popen(
                    asked,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    errors="replace",
                )
                running.append((server, out, process))
        except BaseException:
            for _, _, started_process in running:  # none is left sampling unwaited
                started_process.kill()
                started_process.communicate()
            raise
        for server, out, process in running:
            try:
                _, err = process.communicate(timeout=seconds + WAIT_S)
            except subprocess.TimeoutExpired:
                process.kill()
                _, err = process.communicate()
            record: Found = {
                "window": window,
                "server": server,
                "from_s": round(started, 3),
                "ended_s": round(time.perf_counter() - self.began, 3),
                "seconds": seconds,
                "exit": process.returncode,
                "file": out.name,
            }
            if process.returncode == 0 and out.exists():
                record |= read(out.read_bytes(), seconds)
            else:
                record["error"] = (err or "")[-500:]
            self.records.append(record)

    def join(self) -> Found:
        """What every window recorded; what py-spy could not do is said under `harness`."""
        longest = sum(seconds + WAIT_S for _, seconds in self.windows.values())
        self.thread.join(longest + max(0.0, self.began - time.perf_counter()))
        harness = [] if self.pids else ["py-spy was given no server process to sample"]
        if self.stopped is not None:
            harness.append(f"the sampler stopped: {self.stopped}")
        records = list(self.records)
        for each in records:
            where = f"server {each['server']} in the window {each['window']}"
            if "error" in each:
                harness.append(f"py-spy did not sample {where}")
            elif "unread" in each:
                harness.append(f"py-spy's output of {where} could not be read")
            elif said := coverage(each):
                harness.append(said)
        if self.thread.is_alive():
            harness.append("py-spy was still sampling when the run ended")
        else:
            recorded = {(each["window"], each["server"]) for each in records}
            harness += [
                f"server {server} recorded nothing in the window {window}"
                for window in self.windows
                for server in range(len(self.pids))
                if (window, server) not in recorded
            ]
        return {
            "py_spy": version(),
            "rate": RATE,
            "windows": {name: {"from_s": o, "seconds": s} for name, (o, s) in self.windows.items()},
            "samples": records,
            "harness": harness,
        }
