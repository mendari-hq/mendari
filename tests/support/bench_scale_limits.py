# SPDX-License-Identifier: Apache-2.0
"""Local engineering stop conditions. Sampling is not process-tree qualification."""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import threading
import time
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import astuple, dataclass
from pathlib import Path

MIB = 1024**2
POLL_SECONDS = 0.5


@dataclass(frozen=True)
class Limits:
    rss_mib: int
    scratch_mib: int
    reserve_mib: int
    worker_seconds: int

    def __post_init__(self) -> None:
        if not all(type(value) is int and 0 < value < 2**31 for value in astuple(self)):
            raise ValueError("invalid engineering limits")


class Stopped(RuntimeError):
    """Only fixed, public reason codes enter a failure record."""


def group_rss_bytes(group: int) -> int:
    """RSS of this private process group, including Node while it runs. No command lines."""
    rows = subprocess.run(
        ["/bin/ps", "-A", "-o", "pgid=,rss="],
        env={"LC_ALL": "C"},
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=3,
        check=True,
    ).stdout
    return 1024 * sum(
        int(rss) for pgid, rss in (line.split() for line in rows.splitlines()) if int(pgid) == group
    )


def process_peak_bytes(pid: int) -> int:
    """The most one running process has held. Linux keeps that figure (`VmHWM`). Elsewhere only
    what it holds now can be read, so a qualifying run needs Linux."""
    status = Path(f"/proc/{pid}/status")
    if status.exists():
        line = next(x for x in status.read_text().splitlines() if x.startswith("VmHWM:"))
        return int(line.split()[1]) * 1024
    return process_rss_bytes(pid)


def process_rss_bytes(pid: int) -> int:
    found = subprocess.run(
        ["/bin/ps", "-o", "rss=", "-p", str(pid)],
        env={"LC_ALL": "C"},
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=3,
        check=True,
    ).stdout
    return 1024 * int(found)


def _scratch(root: Path) -> int:
    """Logical file sizes, including SQLite sidecars, exports, the build and sort runs."""
    size = 0
    with os.scandir(root) as entries:
        for entry in entries:
            # A worker may have finished a run, closed a WAL or renamed an export file.
            with suppress(FileNotFoundError):
                if entry.is_dir(follow_symlinks=False):
                    size += _scratch(Path(entry.path))
                else:
                    size += entry.stat(follow_symlinks=False).st_size
    return size


def follow_parent() -> None:
    """A worker's: end with everything it started once the process that asked for it is gone. One
    killed outright reaps nobody, and what it left would write beside the next start's worker."""
    parent = os.getppid()

    def watch() -> None:
        while os.getppid() == parent:
            time.sleep(0.2)
        if os.getpgrp() == os.getpid():
            os.killpg(os.getpid(), signal.SIGKILL)
        os.kill(os.getpid(), signal.SIGKILL)

    threading.Thread(target=watch, daemon=True).start()


class Guard:
    def __init__(self, root: Path, limits: Limits, held: tuple[int, ...] = ()):
        self.root = root
        self.limits = limits
        self.held = held  # descriptors each worker keeps open as long as it lives
        self.postgres: Callable[[], tuple[int, int]] | None = None
        self.peak_scratch = 0
        self.min_free: int | None = None
        self.peak_group = 0

    def preflight(self) -> None:
        """Room for what is left of the allowance, beside the reserve: what this run already
        keeps has been taken from the free space."""
        self.check()
        left = self.limits.scratch_mib * MIB - self.peak_scratch
        required = left + self.limits.reserve_mib * MIB
        if self.min_free is None or self.min_free < required:
            raise Stopped("disk-reserve")

    def check(self, *, reserving: int = 0) -> None:
        free = shutil.disk_usage(self.root).free
        scratch = _scratch(self.root)
        if self.postgres is not None:
            server_bytes, server_free = self.postgres()
            free = min(free, server_free)
            scratch += server_bytes
        self.min_free = free if self.min_free is None else min(self.min_free, free)
        self.peak_scratch = max(self.peak_scratch, scratch)
        if free < self.limits.reserve_mib * MIB + reserving:
            raise Stopped("disk-reserve")
        if scratch + reserving > self.limits.scratch_mib * MIB:
            raise Stopped("scratch-limit")

    def check_rss(self, peak: int) -> None:
        if peak > self.limits.rss_mib * MIB:
            raise Stopped("rss-limit")

    def observations(self) -> dict[str, int | None]:
        return {
            "peak_scratch_bytes": self.peak_scratch,
            "minimum_free_bytes": self.min_free,
            "sampled_group_rss_bytes": self.peak_group,
        }

    def run(self, args: Sequence[str], *, cwd: Path, env: dict[str, str], request: bytes) -> bytes:
        """A real wall deadline and sampled reserves. Reap the worker on every exit path.

        Only this child's session is signalled. A Node verifier or compiler in the same
        group must not outlive the worker and keep the private clone or export open.
        """
        until = time.monotonic() + self.limits.worker_seconds
        with subprocess.Popen(
            args,
            cwd=cwd,
            env=env,
            start_new_session=True,
            pass_fds=self.held,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        ) as process:
            try:
                data: bytes | None = request
                while True:
                    left = until - time.monotonic()
                    if left <= 0:
                        raise Stopped("worker-timeout")
                    try:
                        out, _ = process.communicate(data, timeout=min(left, POLL_SECONDS))
                    except subprocess.TimeoutExpired:
                        data = None  # communicate resumes the same input and output pipes
                        if time.monotonic() >= until:
                            raise Stopped("worker-timeout") from None
                        rss = group_rss_bytes(process.pid)
                        self.peak_group = max(self.peak_group, rss)
                        self.check_rss(rss)
                        self.check()
                        continue
                    if process.returncode:
                        raise Stopped("worker-failed")
                    return out
            except BaseException:
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
                process.wait()
                raise
