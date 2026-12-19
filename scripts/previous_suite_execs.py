# SPDX-License-Identifier: Apache-2.0
"""What every process of a previous-suite session executed, observed from the kernel.

A launch the tag's hook counted and of which no process reported (a shell whose text names a
Python and that never reached it) cannot be accepted by a report: a report shows what a Python
read, and its absence shows nothing. This module accepts such a launch only by what the kernel
saw every process under it execute. On the runner, a pinned bpftrace (`VERSION`, run as root)
prints, from before the session starts until after it ends:

- `fork`: each new process (a thread is none), with the process that made it, each by its pid
  and its start time (`start_boottime`, nanoseconds of boot time; `/proc`'s start time is the
  same in clock ticks, `TICK`);
- `exec`: each program a process executed, with the executable the kernel mapped (its name:
  for a `#!` script its interpreter, a symbolic link resolved) and the path it was asked to run;
- `exit`: each process's end;

and at its end how many of each it counted in the kernel. bpftrace prints `begin` before it
attaches those probes, so `start` returns only once a fork, an exec and an exit were printed,
running its marker until they are; the record is watched from the latest of the first instants
of each kind (`watching`). Fewer lines than counted (an event lost), no end (the observer died
or was killed), no instant from which every probe is seen attached, or an unreadable line is a
fault of the whole record. `read` keeps the processes the collector's own process made, and
those they made, by who made each, not by a parent a process is handed to when its own ends.
`stop` keeps what bpftrace printed (compressed) and said beside the run's report, and `kept`
derives the record from it again when the run is read.

The rule (`account`): a launch with no report is `no-python` only when the record is whole and
was watched from before the launch; the launch's process is in it, by its pid and start time
(the ledger's clock ticks), once; it executed something; no process it made, at any depth,
executed what `refused` names; and each of them ended before the record did. `refused`: a Python
(an executable or path named `python*` or `pypy*`, or any path in a `.venv`), a name the record
cannot show whole, the dynamic loader (`ld-*`, `ld.so`: it runs the program it is given, which
the kernel never executes), a program from no named file (a memfd, or a descriptor executed),
and a program that has another process, outside what the launch made, start one (`DELEGATES`:
a container's, systemd's, a remote shell's or a queue's client). Anything else refuses the
launch and says why. Not observed: what a program that is no Python read (a `sqlite3` or a
`psql`); a Python under another name (a hard link or a copy named otherwise) or a program that
embeds one; and a process outside what the launch made that acts for it by another way than a
program `DELEGATES` names (a daemon it writes to, a helper the kernel starts)."""

from __future__ import annotations

import gzip
import os
import re
import shutil
import signal
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any

Document = dict[str, Any]
FORMAT = "mendari.previous-suite-execs/1"
VERSION = "v0.27.1"
TICK = 10_000_000  # nanoseconds a clock tick: USER_HZ is 100 on every Linux the runners use
STRLEN = 256  # the longest string bpftrace prints here, its end included
NO_PYTHON = "no-python"
EVENTS = ("fork", "exec", "exit")
# A program the kernel ran as a Python, by its name or the path it was asked for.
PYTHON = re.compile(r"(?:python|pypy)", re.IGNORECASE)
# The dynamic loader (glibc's ld-linux*, musl's ld-musl*, ld.so): it runs the program it is given.
LOADER = re.compile(r"ld(?:-|\.so)")
# A program from no named file: a memfd's, or one executed by its descriptor (fexecve).
UNNAMED = re.compile(r"memfd:|/dev/fd/|/proc/[^/]+/fd/")
# Clients that have a process the launch did not make start a program for it.
DELEGATES = frozenset(
    {
        "at",
        "batch",
        "crictl",
        "ctr",
        "docker",
        "kubectl",
        "machinectl",
        "nerdctl",
        "podman",
        "ssh",
        "systemctl",
        "systemd-run",
    }
)
MARKER = "/bin/true"  # what `start` runs until every probe has printed a line
LAUNCHES = 5  # the most times one session's bpftrace is launched to have it begin
RAW_LIMIT = 1 << 30  # the most bytes of bpftrace's output a run's record is read again from

# One ring buffer for the machine, at its most (4,096 pages, 16 MiB): a session starts thousands of
# processes, and one lost line refuses every launch the record would have accepted. A process's
# exit is its group's last thread's (`signal->live` falls to 0 before the tracepoint fires), so a
# process whose main thread ended while another ran on, and could still exec, is not yet ended.
PROGRAM = f"""config = {{ max_strlen = {STRLEN}; perf_rb_pages = 4096 }}

BEGIN {{ printf("begin\\t%llu\\n", nsecs); }}

fentry:vmlinux:wake_up_new_task
/ args.p->pid == args.p->tgid /
{{
  @fork = count();
  printf("fork\\t%llu\\t%d\\t%llu\\t%d\\t%llu\\n", nsecs,
    curtask->tgid, curtask->group_leader->start_boottime,
    args.p->tgid, args.p->start_boottime);
}}

tracepoint:sched:sched_process_exec
{{
  @exec = count();
  printf("exec\\t%llu\\t%d\\t%llu\\t%s\\t%s\\n", nsecs,
    curtask->tgid, curtask->start_boottime,
    str(curtask->mm->exe_file->f_path.dentry->d_name.name), str(args.filename));
}}

tracepoint:sched:sched_process_exit
/ curtask->signal->live.counter == 0 /
{{
  @exit = count();
  printf("exit\\t%llu\\t%d\\t%llu\\n", nsecs, curtask->tgid, curtask->group_leader->start_boottime);
}}

END {{
  printf("end\\t%llu\\n", nsecs);
  print(@fork); print(@exec); print(@exit);
  clear(@fork); clear(@exec); clear(@exit);
}}
"""


@dataclass
class Observer:
    """A running bpftrace and where it writes."""

    process: subprocess.Popen[bytes]
    out: Path
    streams: tuple[IO[bytes], IO[bytes]]


def _attached(text: str) -> bool:
    """Whether the output shows each probe fire: a whole line of each kind of event."""
    lines = text.split("\n")[:-1]
    return all(any(line.startswith(f"{kind}\t") for line in lines) for kind in EVENTS)


def start(binary: str, folder: Path, wait: float = 120.0) -> Observer:
    """bpftrace as root (`sudo -n`), printing to `folder/execs.txt`, once every probe has printed
    a line: `begin` comes before they are attached, so the marker runs until they have.

    Its one file mounts itself before it runs, and at times opens that folder too early ("open
    dir error", run 50514837290). One that ended with nothing printed watched nothing, so it is
    launched again, `LAUNCHES` times in all; one that had begun is not."""
    script = folder / "execs.bt"
    script.write_text(PROGRAM, encoding="utf-8")
    out = folder / "execs.txt"
    streams = (out.open("xb"), (folder / "execs.err").open("xb"))

    def launched() -> Observer:
        process = subprocess.Popen(
            ["sudo", "-n", binary, "-B", "line", str(script)],
            stdin=subprocess.DEVNULL,
            stdout=streams[0],
            stderr=streams[1],
        )
        return Observer(process, out, streams)

    observer = launched()
    launches = 1
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        if observer.process.poll() is not None:
            if out.stat().st_size or launches == LAUNCHES:
                break
            observer = launched()
            launches += 1
        text = out.read_text(encoding="utf-8", errors="replace")
        if text.startswith("begin\t"):
            if _attached(text):
                return observer
            subprocess.run([MARKER], stdin=subprocess.DEVNULL, check=False)
        time.sleep(0.2)
    _end(observer)
    raise ValueError("the exec observer did not begin")


def _end(observer: Observer) -> None:
    """Ends bpftrace: SIGINT, so that its END prints the counts; killed if it does not end."""
    try:
        if observer.process.poll() is None:
            observer.process.send_signal(signal.SIGINT)  # sudo hands it on
        observer.process.wait(timeout=120)
    except subprocess.TimeoutExpired:
        observer.process.kill()  # the record then has no end, and is refused
        observer.process.wait()
    finally:
        for stream in observer.streams:
            stream.close()


def raw(stem: Path) -> tuple[Path, Path]:
    """Where what the observer printed and said is kept, beside the run's report."""
    return stem.with_name(f"{stem.name}.execs.txt.gz"), stem.with_name(f"{stem.name}.execs.err")


def stop(observer: Observer, root: tuple[int, int], stem: Path) -> Document:
    """Ends bpftrace (its END prints the counts), keeps what it printed and said beside the
    run's report (`stem`, the report's path without `.json`) and reads what it printed."""
    _end(observer)
    printed, said = raw(stem)
    with (
        observer.out.open("rb") as source,
        printed.open("xb") as target,
        gzip.GzipFile(filename="", mode="wb", fileobj=target, mtime=0) as compressed,
    ):
        shutil.copyfileobj(source, compressed)
    shutil.copyfile(observer.out.with_suffix(".err"), said)
    return read(observer.out.read_text(encoding="utf-8", errors="replace"), root)


def kept(stem: Path, record: Any) -> None:
    """The run's record, derived again from the observer's output kept beside it, or why not."""
    printed, said = raw(stem)
    if not isinstance(record, dict) or not isinstance(record.get("root"), list):
        raise ValueError("a run's record of what was executed is not one")
    if any(path.is_symlink() or not path.is_file() for path in (printed, said)):
        raise ValueError("a run's record of what was executed: its observer's output is not kept")
    with gzip.open(printed, "rb") as source:
        text = source.read(RAW_LIMIT + 1)
    if len(text) > RAW_LIMIT:
        raise ValueError("a run's record of what was executed: its observer's output is too long")
    root = tuple(record["root"])
    if len(root) != 2 or read(text.decode("utf-8", errors="replace"), root) != record:
        raise ValueError(
            "a run's record of what was executed is not the one its observer's output gives"
        )


def own_process() -> tuple[int, int]:
    """This process by its pid and start time in clock ticks, from `/proc`."""
    raw = Path(f"/proc/{os.getpid()}/stat").read_bytes()
    return os.getpid(), int(raw[raw.rindex(b")") + 2 :].split()[19])


def _numbers(fields: list[str]) -> list[int]:
    if not all(field.isdigit() for field in fields):
        raise ValueError("not a number")
    return [int(field) for field in fields]


def read(text: str, root: tuple[int, int]) -> Document:
    """The record of the processes `root` (a pid and its start in clock ticks) made, at any
    depth, with each one's maker, executions and ends; and the faults of the whole record."""
    faults: list[str] = []
    begin = end = None
    seen: dict[str, int] = dict.fromkeys(EVENTS, 0)
    first: dict[str, int] = {}  # the earliest instant of each kind of event
    counted: dict[str, int] = {}
    forks: list[tuple[int, tuple[int, int], tuple[int, int]]] = []
    execs: dict[tuple[int, int], list[Document]] = {}
    exits: dict[tuple[int, int], list[int]] = {}
    lines = text.split("\n")
    if lines[-1] != "":
        faults.append("the record ends part way through a line")
    for number, line in enumerate(lines[:-1]):
        fields = line.split("\t")
        kind = fields[0]
        try:
            if number == 0:
                if kind != "begin" or len(fields) != 2:
                    raise ValueError
                (begin,) = _numbers(fields[1:])
            elif kind == "fork" and len(fields) == 6 and end is None:
                at, maker, made_at, pid, started = _numbers(fields[1:])
                forks.append((at, (maker, made_at), (pid, started)))
            elif kind == "exec" and len(fields) == 6 and end is None:
                at, pid, started = _numbers(fields[1:4])
                found = {"at": at, "exe": fields[4], "path": fields[5]}
                execs.setdefault((pid, started), []).append(found)
            elif kind == "exit" and len(fields) == 4 and end is None:
                at, pid, started = _numbers(fields[1:])
                exits.setdefault((pid, started), []).append(at)
            elif kind == "end" and len(fields) == 2 and end is None:
                (end,) = _numbers(fields[1:])
            elif end is not None and (m := re.fullmatch(r"@(fork|exec|exit): ([0-9]+)", line)):
                counted[m[1]] = int(m[2])
                continue
            elif end is not None and line == "":
                continue
            else:
                raise ValueError
        except ValueError:
            faults.append(f"an unreadable line in the record (line {number + 1})")
            continue
        if kind in seen:
            seen[kind] += 1
            first[kind] = min(first.get(kind, at), at)
    # Each probe is attached once it fired: the record is watched from the last of them to fire.
    watching = max(first.values()) if len(first) == len(EVENTS) else None
    if watching is None:
        faults.append("the record never shows every probe attached")
    if begin is None:
        faults.append("the record does not begin")
    if end is None:
        faults.append("the record was cut short: the observer stopped before its end")
    for kind in EVENTS:
        if counted.get(kind) != seen[kind]:
            faults.append(
                f"the record lost {kind} events ({seen[kind]} printed of "
                f"{counted.get(kind, 'an unknown number')} counted)"
            )
    # The processes `root` made and those they made, by their maker.
    made: dict[tuple[int, int], list[tuple[int, tuple[int, int]]]] = {}
    for forked, by, process in forks:
        made.setdefault(by, []).append((forked, process))
    tops = [key for key in made if key[0] == root[0] and key[1] // TICK == root[1]]
    if len(tops) > 1:
        faults.append("two processes in the record are the collector's own")
    processes: list[Document] = []
    pending = [(key, top) for top in tops for key in made[top]]
    kept: set[tuple[int, int]] = set()
    while pending:
        (forked, key), by = pending.pop()
        if key in kept:
            faults.append("a process in the record was made twice")
            continue
        kept.add(key)
        processes.append(
            {
                "process": list(key),
                "maker": list(by),
                "at": forked,
                "execs": sorted(execs.get(key, []), key=lambda e: e["at"]),
                "exits": sorted(exits.get(key, [])),
            }
        )
        pending += [(below, key) for below in made.get(key, [])]
    return {
        "format": FORMAT,
        "root": list(root),
        "begin": begin,
        "watching": watching,
        "end": end,
        "faults": faults,
        "processes": sorted(processes, key=lambda p: (p["at"], p["process"])),
    }


def refused(exe: str, path: str) -> str | None:
    """Why an execution, by the executable the kernel mapped and the path it was asked to run,
    may have run a Python the record does not show as one; None when it cannot have."""
    names = (exe, os.path.basename(path))
    if not exe or not path or max(len(exe.encode()), len(path.encode())) >= STRLEN - 1:
        return "a name the record cannot show whole"
    if any(PYTHON.match(name) for name in names) or "/.venv/" in path:
        return "a Python"
    if any(LOADER.match(name) for name in names):
        return "the dynamic loader, which runs the program it is given"
    if UNNAMED.match(exe) or UNNAMED.match(path):
        return "a program from no named file"
    if any(name in DELEGATES for name in names):
        return "a program that has a process the launch did not make start one"
    return None


def account(record: Any, launch: Document) -> str | None:
    """None when the record shows that no process under the launch ran a Python (`no-python`);
    otherwise why it does not."""
    if not isinstance(record, dict) or record.get("format") != FORMAT:
        return "no record of what it executed"
    if record["faults"]:
        return f"the record of what it executed is not whole: {record['faults'][0]}"
    started = launch.get("process")
    if (
        not isinstance(started, list)
        or len(started) != 2
        or not all(type(n) is int for n in started)
    ):
        return "the ledger has no process with a start time for it"
    if record["begin"] is None or record["begin"] >= launch["at"]:
        return "the record began after it"
    if record["watching"] is None or record["watching"] >= launch["at"]:
        return "the record shows its observer watching only after it"
    pid, ticks = started
    tops = [
        p
        for p in record["processes"]
        if p["process"][0] == pid and p["process"][1] // TICK == ticks
    ]
    if len(tops) != 1:
        return "its process is not in the record" if not tops else "two processes match it"
    if not tops[0]["execs"]:
        return "the record shows its process execute nothing"
    by_maker: dict[tuple[int, int], list[Document]] = {}
    for found in record["processes"]:
        by_maker.setdefault((found["maker"][0], found["maker"][1]), []).append(found)
    pending = [tops[0]]
    while pending:
        found = pending.pop()
        for ran in found["execs"]:
            why = refused(ran["exe"], ran["path"])
            if why is not None:
                named = f"{ran['exe'] or 'an unnamed program'} ran under it ({ran['path']})"
                return named if why == "a Python" else f"{named}: {why}"
        last = max([found["at"], *(ran["at"] for ran in found["execs"])])
        if not any(at >= last for at in found["exits"]):
            return "a process under it did not end before the record did"
        pending += by_maker.get((found["process"][0], found["process"][1]), [])
    return None
