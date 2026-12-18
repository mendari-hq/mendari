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

and at its end how many of each it counted in the kernel. Fewer lines than counted (an event
lost), no end (the observer died or was killed) or an unreadable line is a fault of the whole
record. `read` keeps the processes the collector's own process made, and those they made, by
who made each, not by a parent a process is handed to when its own ends.

The rule (`account`): a launch with no report is `no-python` only when the record is whole and
began before the launch; the launch's process is in it, by its pid and start time (the ledger's
clock ticks), once; it executed something; no process it made, at any depth, executed a Python
(`is_python`: an executable or path named `python*` or `pypy*`, any path in a `.venv`, or a name
the record cannot show whole); and each of them ended before the record did. Anything else
refuses the launch and says why. What a program that is no Python read (a `sqlite3` or a
`psql`) is not observed. A Python under another name (a hard link or a copy named otherwise)
or a program that embeds one is not recognised by its name."""

from __future__ import annotations

import os
import re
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

# Each CPU's buffer at 16 MiB: a session starts thousands of processes, and one lost line refuses
# every launch the record would have accepted.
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
/ curtask->pid == curtask->tgid /
{{
  @exit = count();
  printf("exit\\t%llu\\t%d\\t%llu\\n", nsecs, curtask->tgid, curtask->start_boottime);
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


def start(binary: str, folder: Path, wait: float = 120.0) -> Observer:
    """bpftrace as root (`sudo -n`), printing to `folder/execs.txt`, once it has begun."""
    script = folder / "execs.bt"
    script.write_text(PROGRAM, encoding="utf-8")
    out = folder / "execs.txt"
    streams = (out.open("xb"), (folder / "execs.err").open("xb"))
    process = subprocess.Popen(
        ["sudo", "-n", binary, "-B", "line", str(script)],
        stdin=subprocess.DEVNULL,
        stdout=streams[0],
        stderr=streams[1],
    )
    observer = Observer(process, out, streams)
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline and process.poll() is None:
        if out.read_bytes().startswith(b"begin\t"):
            return observer
        time.sleep(0.2)
    stop(observer, (0, 0))
    raise ValueError("the exec observer did not begin")


def stop(observer: Observer, root: tuple[int, int]) -> Document:
    """Ends bpftrace (its END prints the counts) and reads what it printed."""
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
    return read(observer.out.read_text(encoding="utf-8", errors="replace"), root)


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
        "end": end,
        "faults": faults,
        "processes": sorted(processes, key=lambda p: (p["at"], p["process"])),
    }


def is_python(exe: str, path: str) -> bool:
    """Whether an execution ran a Python, by the executable the kernel mapped and the path it was
    asked to run; a name the record cannot show whole counts as one."""
    if not exe or not path or max(len(exe.encode()), len(path.encode())) >= STRLEN - 1:
        return True
    return any(PYTHON.match(name) for name in (exe, os.path.basename(path))) or ("/.venv/" in path)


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
            if is_python(ran["exe"], ran["path"]):
                return f"{ran['exe'] or 'an unnamed program'} ran under it ({ran['path']})"
        last = max([found["at"], *(ran["at"] for ran in found["execs"])])
        if not any(at >= last for at in found["exits"]):
            return "a process under it did not end before the record did"
        pending += by_maker.get((found["process"][0], found["process"][1]), [])
    return None
