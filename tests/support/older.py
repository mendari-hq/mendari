# SPDX-License-Identifier: Apache-2.0
"""Released Mendari, from PyPI, against the current tree on one database (ADR-0028, point 5;
`tests/test_older_releases.py`).

**The releases** (`RELEASES`). Each named release is installed once into a virtual environment
of its own, in a cache directory kept between test sessions (`cache_dir`: `var/older-releases`,
or `MENDARI_OLDER_CACHE`), and reused while it still imports as that release. The install is
repeatable: the release's own wheel is downloaded from PyPI and checked against the sha256
pinned here before anything is installed, and its dependencies are resolved as of the moment
that wheel was uploaded (uv's `--exclude-newer`), from PyPI, from wheels only: a dependency
released later never changes what "0.1.2" means. Each release also adds the one before it
(`tests/test_older_releases_rule.py`).

**An older engine** (`OlderEngine`) runs in that environment's Python, as a long-lived child the
test steps one JSON line at a time (`older_driver.py`), each step with a time limit; **an older
server** (`OlderServer`) is that environment's `mendari serve`, with PHI mode and sign-in as the
release's own quickstart leaves them (open mode, PHI mode `off`, nothing set).

**The database** is read here directly, by no engine (`Snapshot`): every table's rows, the
schema's objects, each store's mark, and the chain's count of events and head, so that what an
older engine wrote, and what a refused transaction left, is counted whatever the mark says.

**The current tree** brings a database to its mark through one function, `bring_to_current`.
A scenario moves the database forward with `step`: `bring_to_current` unless
`MENDARI_OLDER_STEP=mark`, which raises the marks by hand instead (`raise_mark_by_hand`), as
ADR-0028's reviewers did to show what `main` does: the mark alone stops an engine that starts
afterwards and none that is running ("Raise the mark and nothing else", an alternative the ADR
rejects). Every database here is a scratch one, made for one test."""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import functools
import hashlib
import json
import os
import platform
import queue
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.request
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Any

import httpx

from mendari import AuditStore
from mendari.cli import build_parser
from mendari.errors import MendariError

ROOT = Path(__file__).resolve().parents[2]
DRIVER = Path(__file__).with_name("older_driver.py")
DEMO_AGENT = "mendari/portal-message-agent"
# How long one step of an older engine may take (the driver raises TimeoutError past it); a
# child that has not answered this much later still is killed.
STEP_SECONDS = 60.0
GRACE_SECONDS = 15.0
INSTALL_SECONDS = 900.0
SERVER_START_SECONDS = 120.0


@dataclass(frozen=True)
class Release:
    """A Mendari release on PyPI: its wheel (file name and address), the wheel's sha256, and
    when it was uploaded, all from https://pypi.org/pypi/mendari/<version>/json; and the mark its
    engine writes to its store (`core/db.py`), which every scenario checks against the database
    the release made. A release at an older mark than this tree's is fenced once the database is
    moved forward (ADR-0028); one at this tree's mark shares the database with it, both ways,
    which is what going back to it rests on."""

    version: str
    wheel: str
    url: str
    sha256: str
    uploaded: str  # RFC 3339, UTC: dependencies are resolved as of this moment
    mark: str  # the engine store's mark this release writes, as `ENGINE_SCHEMA.mark` names it


RELEASES: dict[str, Release] = {
    release.version: release
    for release in (
        Release(
            version="0.1.2",
            wheel="mendari-0.1.2-py3-none-any.whl",
            url="https://files.pythonhosted.org/packages/06/96/"
            "3a58a1b6d0b936d0f8689278001b587d2fef93c1f85b2b09a90b2ea17b70/"
            "mendari-0.1.2-py3-none-any.whl",
            sha256="6c31cde310dbb656d70ba847835db29acf913d7605e3228ef3946462135027ab",
            uploaded="2026-11-28T01:14:12Z",
            mark="mendari-engine/1",
        ),
        Release(
            version="0.2.0",
            wheel="mendari-0.2.0-py3-none-any.whl",
            url="https://files.pythonhosted.org/packages/fc/c5/"
            "3ed96d3ea5fb026151e3103fa950c0839efe5dab3b1f5e7161783a5fbc4c/"
            "mendari-0.2.0-py3-none-any.whl",
            sha256="94fd097f251716df5f3369ef821e0e3d6835500735ef660afb76ae996d6ebd72",
            uploaded="2026-11-28T19:16:01Z",
            mark="mendari-engine/1",
        ),
        Release(
            version="0.2.1",
            wheel="mendari-0.2.1-py3-none-any.whl",
            url="https://files.pythonhosted.org/packages/13/75/"
            "8a8b6410720e66ce0f308086fe7875876f90ba14bf28e92ebd3092dcf40b/"
            "mendari-0.2.1-py3-none-any.whl",
            sha256="020cff3849173ae020a7988fbd1b05a1004c6d547c174b6eda080f8e660bc45a",
            uploaded="2026-11-29T10:55:10Z",
            mark="mendari-engine/2",
        ),
        Release(
            version="0.2.2",
            wheel="mendari-0.2.2-py3-none-any.whl",
            url="https://files.pythonhosted.org/packages/aa/ef/"
            "7bd3d2f23e1a0110541872d30ee0d23fa1fe2892bd6c9387275034d23fd3/"
            "mendari-0.2.2-py3-none-any.whl",
            sha256="1cc2c72d6984835cfa7e76d11e977fc3db106117737c6ee30f338d6bb56e3402",
            uploaded="2026-12-05T02:07:24Z",
            mark="mendari-engine/2",
        ),
        Release(
            version="0.3.0",
            wheel="mendari-0.3.0-py3-none-any.whl",
            url="https://files.pythonhosted.org/packages/62/37/"
            "410642eb48fdd97812170cfa4740919365f19c9cd1680795efa560e21f3e/"
            "mendari-0.3.0-py3-none-any.whl",
            sha256="0fadabfd0448451aeaf12213bca4726231f956e53311c5333072dd6853ef3698",
            uploaded="2026-12-05T16:30:24Z",
            mark="mendari-engine/3",
        ),
        Release(
            version="0.3.1",
            wheel="mendari-0.3.1-py3-none-any.whl",
            url="https://files.pythonhosted.org/packages/ff/a4/"
            "5fe846f618dc41367aee369eb3f42924c0e51c2055d47677e553e458032a/"
            "mendari-0.3.1-py3-none-any.whl",
            sha256="ba8138666773bd1723159ef873905d483c628eaf4aa74df31c4f6f1bc0b155e3",
            uploaded="2026-12-06T02:42:46Z",
            mark="mendari-engine/3",
        ),
        Release(
            version="0.3.2",
            wheel="mendari-0.3.2-py3-none-any.whl",
            url="https://files.pythonhosted.org/packages/8f/aa/"
            "9e2751350db90055fc2c34f173f09bae63a1b0ed0188ed117f4093b06b4d/"
            "mendari-0.3.2-py3-none-any.whl",
            sha256="0549c263ce4fde2fb931391c99f285aec8eab31f1e537c3a53e14b80e8c68f7b",
            uploaded="2026-12-07T05:44:19Z",
            mark="mendari-engine/3",
        ),
        Release(
            version="0.3.3",
            wheel="mendari-0.3.3-py3-none-any.whl",
            url="https://files.pythonhosted.org/packages/da/d5/"
            "3755d258be7c41533f4b76652ba2c67e0e6f7d8552fe56d6f8091b123d56/"
            "mendari-0.3.3-py3-none-any.whl",
            sha256="14a0a50eef7872b7405a240770742595e523a2b7422ee9ae37c99b6801bfcf44",
            uploaded="2026-12-08T00:10:39Z",
            mark="mendari-engine/3",
        ),
        Release(
            version="0.4.0",
            wheel="mendari-0.4.0-py3-none-any.whl",
            url="https://files.pythonhosted.org/packages/b2/72/"
            "eaa7b82ae87cada56a96913af55bf99a5aa4dbe4922bf32012144d0be02e/"
            "mendari-0.4.0-py3-none-any.whl",
            sha256="f9f8dc35e7b7988d1cacb2c52276e97358fe753fd55ff231edcc73c21159c745",
            uploaded="2026-12-09T01:16:52Z",
            mark="mendari-engine/4",
        ),
        Release(
            version="0.4.1",
            wheel="mendari-0.4.1-py3-none-any.whl",
            url="https://files.pythonhosted.org/packages/70/cd/"
            "17cf80bf14686e83f83afdebda66fd6f8236da96e08ebce120e9649c7467/"
            "mendari-0.4.1-py3-none-any.whl",
            sha256="3a64235808b8a0e69b44adcac3be999174d390ef40ae90567824fa629706b021",
            uploaded="2026-12-09T11:13:54Z",
            mark="mendari-engine/4",
        ),
        Release(
            version="0.4.2",
            wheel="mendari-0.4.2-py3-none-any.whl",
            url="https://files.pythonhosted.org/packages/51/c2/"
            "897e58014b85aebe7a36862abef63e9c4084d17ccde42456ecb8dd00c7be/"
            "mendari-0.4.2-py3-none-any.whl",
            sha256="060d5d47acce7849823ab865558ccd3623cc7ed080eca2bd6dad0a42bff58d12",
            uploaded="2026-12-10T02:10:14Z",
            mark="mendari-engine/4",
        ),
        Release(
            version="0.5.0",
            wheel="mendari-0.5.0-py3-none-any.whl",
            url="https://files.pythonhosted.org/packages/0c/cb/"
            "8cc347d0ddc6944bf564c21e961a1caeb5703c9554b7f5a633f90964936d/"
            "mendari-0.5.0-py3-none-any.whl",
            sha256="b40ca2c37da866bb396c67f8eb978f389b881d59a84e9f94cc4db08419847ecc",
            uploaded="2026-12-12T04:40:20Z",
            mark="mendari-engine/5",
        ),
        Release(
            version="0.5.1",
            wheel="mendari-0.5.1-py3-none-any.whl",
            url="https://files.pythonhosted.org/packages/d3/66/"
            "0966cb91789a1ef2f561a63d421d40a15fd2ac173c05a0d1a9cfbed967ed/"
            "mendari-0.5.1-py3-none-any.whl",
            sha256="04b335f3a5c91033e5cdc80e24357b309c8d03183f6d994cb9e6c34da67a212b",
            uploaded="2026-12-14T08:51:44Z",
            mark="mendari-engine/5",
        ),
    )
}

# -- the releases, installed --------------------------------------------------------------------


def cache_dir() -> Path:
    """Where the releases' environments are kept between sessions."""
    chosen = os.environ.get("MENDARI_OLDER_CACHE", "").strip()
    return Path(chosen) if chosen else ROOT / "var" / "older-releases"


@dataclass(frozen=True)
class Installed:
    """A release installed in an environment of its own."""

    release: Release
    folder: Path

    @property
    def version(self) -> str:
        return self.release.version

    @property
    def python(self) -> Path:
        return self.folder / "venv" / "bin" / "python"

    @property
    def mendari(self) -> Path:
        return self.folder / "venv" / "bin" / "mendari"


def _environment_name(release: Release) -> str:
    """One environment for each release, Python (to its patch: a venv points at its
    interpreter) and machine."""
    python = ".".join(str(part) for part in sys.version_info[:3])
    return f"mendari-{release.version}-py{python}-{sys.platform}-{platform.machine()}"


@contextlib.contextmanager
def _locked(path: Path) -> Iterator[None]:
    """One process at a time (pytest-xdist's workers install the same release)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _imports_as(installed: Installed) -> bool:
    """Whether the environment is whole: its Python runs and imports the release itself."""
    if not installed.python.exists() or not installed.mendari.exists():
        return False
    try:
        found = subprocess.run(
            [str(installed.python), "-I", "-c", "import mendari; print(mendari.__version__)"],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return found.returncode == 0 and found.stdout.strip() == installed.version


def _run(command: list[str], *, cwd: Path, what: str) -> None:
    environment = {
        name: value
        for name, value in os.environ.items()
        if name not in ("VIRTUAL_ENV", "PYTHONPATH", "PYTHONHOME")
    }
    done = subprocess.run(
        command,
        cwd=cwd,
        env=environment,
        capture_output=True,
        text=True,
        timeout=INSTALL_SECONDS,
        check=False,
    )
    if done.returncode != 0:
        raise AssertionError(f"{what} failed ({done.returncode}):\n{done.stdout}\n{done.stderr}")


def _download(release: Release, wheel: Path) -> None:
    """The release's wheel from PyPI, kept only if its sha256 is the pinned one."""
    partial = wheel.with_name(wheel.name + ".part")
    with urllib.request.urlopen(release.url, timeout=120) as answer, partial.open("wb") as out:
        shutil.copyfileobj(answer, out)
    found = _sha256(partial)
    if found != release.sha256:
        partial.unlink()
        raise AssertionError(
            f"{release.wheel} from PyPI has sha256 {found}, not the pinned {release.sha256}: "
            "nothing was installed"
        )
    partial.replace(wheel)


def install(release: Release, cache: Path | None = None) -> Installed:
    """`release` in its own environment under `cache` (`cache_dir()`), installed now unless a
    whole one is there already. Repeatable: the wheel checked by its pinned sha256, every
    dependency from PyPI as a wheel, as of the wheel's upload (`--exclude-newer`). Writes
    `installed.json` (with how long the install took) once the environment is whole."""
    cache = cache or cache_dir()
    installed = Installed(release, cache / _environment_name(release))
    with _locked(cache / f"{installed.folder.name}.lock"):
        marker = installed.folder / "installed.json"
        if marker.exists() and _imports_as(installed):
            return installed
        uv = shutil.which("uv")
        if uv is None:
            raise AssertionError("uv is not on PATH: the older releases are installed with it")
        started = time.monotonic()
        shutil.rmtree(installed.folder, ignore_errors=True)
        installed.folder.mkdir(parents=True)
        wheel = installed.folder / release.wheel
        _download(release, wheel)
        venv = installed.folder / "venv"
        venv_command = ["venv", "--quiet", "--no-config", "--no-project", "--python"]
        _run(
            [uv, *venv_command, sys.executable, str(venv)],
            cwd=installed.folder,
            what=f"a virtual environment for {release.version}",
        )
        # From PyPI, wheels only, copied in (not linked to uv's cache, which may be pruned), as
        # of the release's upload.
        pip = ["pip", "install", "--quiet", "--no-config", "--python", str(installed.python)]
        repeatable = ["--default-index", "https://pypi.org/simple", "--no-build"]
        repeatable += ["--link-mode", "copy", "--exclude-newer", release.uploaded]
        _run(
            [uv, *pip, *repeatable, str(wheel)],
            cwd=installed.folder,
            what=f"installing {release.wheel}",
        )
        if not _imports_as(installed):
            raise AssertionError(f"{release.version} installed, but does not import as itself")
        seconds = round(time.monotonic() - started, 1)
        marker.write_text(
            json.dumps({"version": release.version, "sha256": release.sha256, "seconds": seconds})
        )
    return installed


# -- an older engine, stepped from here ---------------------------------------------------------


def child_environment(home: Path, **extra: str) -> dict[str, str]:
    """An older release's environment: none of this machine's or the suite's settings, a home
    of its own (its Hub config and cache in it), and `extra`."""
    environment = {
        "PATH": os.environ.get("PATH", os.defpath),
        "HOME": str(home),
        "MENDARI_CONFIG_DIR": str(home / "config"),
        "MENDARI_CACHE_DIR": str(home / "cache"),
    }
    if os.environ.get("TMPDIR"):
        environment["TMPDIR"] = os.environ["TMPDIR"]
    environment.update(extra)
    return environment


@dataclass(frozen=True)
class Reply:
    """One step's answer: its result, or the type and message of what it raised."""

    op: str
    ok: bool
    result: Any = None
    error_type: str | None = None
    error_message: str | None = None

    @property
    def error(self) -> str:
        return f"{self.error_type}: {self.error_message}" if not self.ok else ""

    def summary(self) -> str:
        return f"{self.op}: " + ("accepted" if self.ok else f"refused ({self.error})")


def _drain(stream: IO[str], into: queue.Queue[str | None] | list[str]) -> None:
    for line in stream:
        if isinstance(into, list):
            into.append(line)
        else:
            into.put(line)
    if not isinstance(into, list):
        into.put(None)


class OlderEngine:
    """An older release's engine (`older_driver.py`) in a process of its own, alive until
    `close`: each `step` sends one line and waits for one, at most its time limit and a grace.
    `env` is set besides, as `child_environment` takes it."""

    def __init__(self, installed: Installed, home: Path, env: Mapping[str, str] | None = None):
        self.version = installed.version
        home.mkdir(parents=True, exist_ok=True)
        self._lines: queue.Queue[str | None] = queue.Queue()
        self._errors: list[str] = []
        self.process = subprocess.Popen(
            [str(installed.python), "-I", str(DRIVER)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            cwd=home,
            env=child_environment(home, **(env or {})),
        )
        assert self.process.stdout is not None and self.process.stderr is not None
        for stream, into in (
            (self.process.stdout, self._lines),
            (self.process.stderr, self._errors),
        ):
            threading.Thread(target=_drain, args=(stream, into), daemon=True).start()

    def step(self, op: str, *, timeout: float = STEP_SECONDS, **arguments: Any) -> Reply:
        assert self.process.stdin is not None
        if self.process.poll() is not None:
            raise AssertionError(f"{self.version} exited before {op}:\n{self.stderr()}")
        self.process.stdin.write(json.dumps({"op": op, "timeout": timeout, **arguments}) + "\n")
        self.process.stdin.flush()
        try:
            line = self._lines.get(timeout=timeout + GRACE_SECONDS)
        except queue.Empty:
            self.process.kill()
            raise AssertionError(
                f"{self.version} gave no answer to {op} in {timeout + GRACE_SECONDS:g} s, and "
                f"was killed:\n{self.stderr()}"
            ) from None
        if line is None:
            raise AssertionError(f"{self.version} exited during {op}:\n{self.stderr()}")
        answer = json.loads(line)
        if answer["ok"]:
            return Reply(op, True, answer["result"])
        error = answer["error"]
        return Reply(op, False, error_type=error["type"], error_message=error["message"])

    def stderr(self) -> str:
        return "".join(self._errors[-60:])

    def close(self) -> None:
        if self.process.poll() is None:
            with contextlib.suppress(AssertionError, OSError, ValueError):
                self.step("exit", timeout=10)
            try:
                self.process.wait(timeout=GRACE_SECONDS)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=GRACE_SECONDS)
        for stream in (self.process.stdin, self.process.stdout, self.process.stderr):
            if stream is not None:
                with contextlib.suppress(OSError, ValueError):
                    stream.close()


def bundled_by(installed: Installed) -> Path:
    """The folder of the agents an installed release bundles, as that release finds it: a copy
    of one, served to both releases from disk, is the one set of files each names."""
    found = subprocess.run(
        [
            str(installed.python),
            "-I",
            "-c",
            "from mendari.core.reference import bundled_dir; print(bundled_dir())",
        ],
        capture_output=True,
        text=True,
        timeout=STEP_SECONDS,
        check=False,
        env={"PATH": os.environ.get("PATH", os.defpath)},
    )
    folder = Path(found.stdout.strip())
    if found.returncode != 0 or not folder.is_dir():
        raise AssertionError(f"{installed.version} names no folder of bundled agents: {found}")
    return folder


@contextlib.contextmanager
def older_engine(
    installed: Installed, home: Path, env: Mapping[str, str] | None = None
) -> Iterator[OlderEngine]:
    engine = OlderEngine(installed, home, env)
    try:
        yield engine
    finally:
        engine.close()


def older_command(
    installed: Installed, home: Path, *arguments: str, env: Mapping[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    """One command of the older release's own `mendari`, as an operator runs it (with `env`
    set besides, as `child_environment` takes it)."""
    home.mkdir(parents=True, exist_ok=True)
    return subprocess.run(
        [str(installed.mendari), *arguments],
        capture_output=True,
        text=True,
        cwd=home,
        env=child_environment(home, **(env or {})),
        timeout=STEP_SECONDS + GRACE_SECONDS,
        check=False,
    )


# -- an older server -----------------------------------------------------------------------------


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


@dataclass(frozen=True)
class Answer:
    """A route's answer: its status, or None when the connection ended without one, with what
    it said. An older server whose write the database refused answers 500 (`InternalError`)."""

    route: str
    status: int | None
    detail: str

    @property
    def accepted(self) -> bool:
        return self.status is not None and self.status < 400

    def summary(self) -> str:
        return f"{self.route} {self.status or 'no answer'}" + (
            "" if self.accepted else f" ({self.detail[:160]})"
        )


class OlderServer:
    """The older release's `mendari serve` on `target`, on a free port of this machine, as its
    quickstart starts it (`mendari serve --db ...`): open mode, PHI mode `off`, nothing set but
    `env` (`MENDARI_AGENTS_PATH`, for one, to serve an agent from disk)."""

    def __init__(
        self, installed: Installed, target: str, home: Path, env: Mapping[str, str] | None = None
    ):
        self.version = installed.version
        home.mkdir(parents=True, exist_ok=True)
        self.port = free_port()
        self.base = f"http://127.0.0.1:{self.port}"
        self.log = home / "server.log"
        self._log = self.log.open("w")
        serve = ["serve", "--host", "127.0.0.1", "--port", str(self.port), "--db", target]
        self.process = subprocess.Popen(
            [str(installed.mendari), *serve],
            stdout=self._log,
            stderr=subprocess.STDOUT,
            cwd=home,
            env=child_environment(home, **(env or {})),
        )
        # A connection for each request: a server whose route raised answers 500 and closes
        # its connection, which a kept-alive client would reuse, and read as reset.
        self.http = httpx.Client(
            base_url=self.base,
            timeout=STEP_SECONDS,
            limits=httpx.Limits(max_keepalive_connections=0),
        )

    def wait_ready(self) -> None:
        deadline = time.monotonic() + SERVER_START_SECONDS
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                raise AssertionError(f"{self.version}'s server exited:\n{self.output()}")
            with contextlib.suppress(httpx.HTTPError):
                if self.http.get("/api/health", timeout=5).status_code == 200:
                    return
            time.sleep(0.2)
        raise AssertionError(f"{self.version}'s server did not answer:\n{self.output()}")

    def post(self, route: str, path: str, body: Mapping[str, Any]) -> Answer:
        try:
            answer = self.http.post(path, json=dict(body))
        except httpx.TransportError as error:
            return Answer(route, None, f"{type(error).__name__}: {error}")
        return Answer(route, answer.status_code, " ".join(answer.text.split()))

    def output(self) -> str:
        self._log.flush()
        return "".join(self.log.read_text(errors="replace").splitlines(keepends=True)[-60:])

    def stop(self) -> None:
        self.http.close()
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=GRACE_SECONDS)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=GRACE_SECONDS)
        self._log.close()


@contextlib.contextmanager
def older_server(
    installed: Installed, target: str, home: Path, env: Mapping[str, str] | None = None
) -> Iterator[OlderServer]:
    server = OlderServer(installed, target, home, env)
    try:
        server.wait_ready()
        yield server
    finally:
        server.stop()


# -- this tree's registry, served to an older client --------------------------------------------


@dataclass(frozen=True)
class ServedRegistry:
    """This tree's registry (`create_registry_app`) served over HTTP on a port of this machine,
    where an older release's client reaches it (`url`: http, which a client takes only on this
    machine), with its operator's store (as `mendari registry ...` opens it) and the `mendari`
    namespace's owned publisher token and key (its private key as PEM too, for an older
    `mendari push --key`)."""

    url: str
    operator: Any  # RegistryStore
    token: str
    key: Any  # Ed25519PrivateKey
    key_pem: bytes


@contextlib.contextmanager
def served_registry(target: str) -> Iterator[ServedRegistry]:
    """This tree's registry on the database at `target`, served by uvicorn in a thread of this
    process until the block ends, with the `mendari` namespace, its owned token and a key. Both
    of its stores (the operator's, as `mendari registry ...` opens one, and the one served) are
    opened before the thread starts and closed after it stops, and the thread starts only inside
    the block that stops it: a step that fails leaves nothing running and nothing open."""
    import uvicorn

    from mendari.hub import archive
    from mendari.hub.registry import RegistryStore, create_registry_app

    with contextlib.ExitStack() as opened:
        operator = opened.enter_context(RegistryStore(target))
        served = opened.enter_context(RegistryStore(target))
        app = create_registry_app(store=served)
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning"))
        thread = threading.Thread(target=server.run, daemon=True)
        try:
            thread.start()
            deadline = time.monotonic() + SERVER_START_SECONDS
            while not server.started:
                if not thread.is_alive() or time.monotonic() > deadline:
                    raise AssertionError("this tree's registry did not start")
                time.sleep(0.05)
            url = f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}"
            operator.create_namespace("mendari", "community", "Mendari")
            token = str(
                operator.mint_token(
                    "mendari", org="mendari", owner="operator", name="tests", days=90, by="operator"
                )["token"]
            )
            private, public = archive.generate_key()
            with httpx.Client(base_url=url, timeout=STEP_SECONDS) as http:
                added = http.post(
                    "/v1/namespaces/mendari/keys",
                    json={"public_pem": public.decode()},
                    headers={"authorization": f"Bearer {token}"},
                )
            assert added.status_code == 201, added.text
            yield ServedRegistry(url, operator, token, archive.load_private_key(private), private)
        finally:
            server.should_exit = True
            if thread.is_alive():
                thread.join(GRACE_SECONDS)


# -- the database, read by no engine -------------------------------------------------------------

# Each Mendari store's mark: the table and key column of its row `schema` (`core/db.py`).
STORES = {"mendari-engine": ("settings", "name"), "mendari-registry": ("hub_meta", "key")}


def is_postgres(target: str) -> bool:
    return target.startswith(("postgres://", "postgresql://"))


@contextlib.contextmanager
def _read(target: str) -> Iterator[Any]:
    """A connection that only reads `target`, as no engine opens it."""
    if is_postgres(target):
        import psycopg

        with psycopg.connect(target, autocommit=True) as served:
            yield served
        return
    uri = f"{Path(target).resolve().as_uri()}?mode=ro"
    local = sqlite3.connect(uri, uri=True, timeout=30, isolation_level=None)
    try:
        yield local
    finally:
        local.close()


def _rows(connection: Any, sql: str, params: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
    return [tuple(row) for row in connection.execute(sql, params).fetchall()]


def _cell(value: Any) -> Any:
    if isinstance(value, bytes | bytearray | memoryview):
        return bytes(value).hex()
    return value


@dataclass(frozen=True)
class Snapshot:
    """A database as it stands: each store's mark (None where the store is not there), every
    schema object by name (tables, columns, indexes, constraints, triggers), each table's rows
    (counted, and hashed whatever their order), and the chain's count of events and head."""

    marks: Mapping[str, str | None]
    objects: frozenset[str]
    rows: Mapping[str, int]
    digests: Mapping[str, str]
    events: int
    head: str | None

    def changed(self, after: Snapshot) -> dict[str, tuple[int, int]]:
        """The tables whose rows differ in `after` (written, updated or deleted): (rows before,
        rows after), by table."""
        return {
            table: (self.rows.get(table, 0), after.rows.get(table, 0))
            for table in sorted(set(self.digests) | set(after.digests))
            if self.digests.get(table) != after.digests.get(table)
        }


def snapshot(target: str) -> Snapshot:
    with _read(target) as connection:
        if is_postgres(target):
            tables = sorted(
                name
                for (name,) in _rows(
                    connection,
                    "SELECT table_name FROM information_schema.tables "
                    "WHERE table_schema = current_schema() AND table_type = 'BASE TABLE'",
                )
            )
            objects = {f"table:{name}" for name in tables}
            objects |= {
                f"column:{table}.{column}"
                for table, column in _rows(
                    connection,
                    "SELECT table_name, column_name FROM information_schema.columns "
                    "WHERE table_schema = current_schema()",
                )
            }
            objects |= {
                f"index:{name}"
                for (name,) in _rows(
                    connection,
                    "SELECT indexname FROM pg_catalog.pg_indexes "
                    "WHERE schemaname = current_schema()",
                )
            }
            objects |= {
                f"constraint:{table}.{name}:{'valid' if valid else 'not valid'}"
                for table, name, valid in _rows(
                    connection,
                    "SELECT c.relname, k.conname, k.convalidated FROM pg_catalog.pg_constraint k "
                    "JOIN pg_catalog.pg_class c ON c.oid = k.conrelid "
                    "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
                    "WHERE n.nspname = current_schema()",
                )
            }
            objects |= {
                f"trigger:{table}.{name}"
                for table, name in _rows(
                    connection,
                    "SELECT event_object_table, trigger_name FROM information_schema.triggers "
                    "WHERE trigger_schema = current_schema()",
                )
            }
        else:
            catalog = _rows(connection, "SELECT type, name, tbl_name FROM sqlite_master")
            tables = sorted(
                name
                for kind, name, _ in catalog
                if kind == "table" and not name.startswith("sqlite_")
            )
            objects = {f"{kind}:{table}.{name}" for kind, name, table in catalog}
            for table in tables:
                objects |= {
                    f"column:{table}.{row[1]}"
                    for row in _rows(connection, f'PRAGMA table_info("{table}")')
                }
        rows: dict[str, int] = {}
        digests: dict[str, str] = {}
        for table in tables:
            lines = sorted(
                json.dumps([_cell(value) for value in row], default=str)
                for row in _rows(connection, f'SELECT * FROM "{table}"')
            )
            rows[table] = len(lines)
            digests[table] = hashlib.sha256("\n".join(lines).encode()).hexdigest()
        marks: dict[str, str | None] = {}
        for store, (table, key) in STORES.items():
            found = (
                _rows(connection, f"SELECT value FROM {table} WHERE {key} = 'schema'")
                if table in tables
                else []
            )
            marks[store] = str(found[0][0]) if found else None
        head = None
        if "audit_events" in tables:
            newest = _rows(connection, "SELECT hash FROM audit_events ORDER BY seq DESC LIMIT 1")
            head = str(newest[0][0]) if newest else None
    return Snapshot(
        marks=marks,
        objects=frozenset(objects),
        rows=rows,
        digests=digests,
        events=rows.get("audit_events", 0),
        head=head,
    )


def chained_after(target: str, seq_after: int) -> list[dict[str, Any]]:
    """The chain's events after `seq_after`, oldest first, each with its payload."""
    with _read(target) as connection:
        mark = "%s" if is_postgres(target) else "?"
        found = _rows(
            connection,
            "SELECT seq, decision_id, event, payload FROM audit_events "
            f"WHERE seq > {mark} ORDER BY seq",
            (seq_after,),
        )
    return [
        {"seq": seq, "decision_id": decision, "event": event, "payload": json.loads(payload)}
        for seq, decision, event, payload in found
    ]


def last_seq(target: str) -> int:
    with _read(target) as connection:
        ((newest,),) = _rows(connection, "SELECT COALESCE(MAX(seq), 0) FROM audit_events")
    return int(newest)


def review_status(target: str, decision_id: str) -> str | None:
    with _read(target) as connection:
        mark = "%s" if is_postgres(target) else "?"
        found = _rows(
            connection, f"SELECT review_status FROM decisions WHERE id = {mark}", (decision_id,)
        )
    return str(found[0][0]) if found else None


# -- the current tree ----------------------------------------------------------------------------


@functools.cache
def current_commands() -> frozenset[str]:
    """The commands the installed `mendari` (this tree's) has."""
    for action in build_parser()._actions:
        if isinstance(action, argparse._SubParsersAction):
            return frozenset(action.choices)
    return frozenset()


def has_migrate() -> bool:
    return "migrate" in current_commands()


def current_mendari() -> Path:
    """This tree's `mendari`, installed beside the Python that runs the tests."""
    return Path(sys.executable).with_name("mendari")


def current_command(
    *arguments: str, env: Mapping[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    """One command of this tree's `mendari`, in this process's environment with `env` set
    besides (`MENDARI_AGENTS_PATH`, for one, as an older command or server takes it)."""
    return subprocess.run(
        [str(current_mendari()), *arguments],
        capture_output=True,
        text=True,
        timeout=STEP_SECONDS + GRACE_SECONDS,
        check=False,
        env=None if env is None else {**os.environ, **env},
    )


def bring_to_current(target: str) -> str:
    """Bring the database at `target` to this tree's mark, the way this tree does it, and say
    which way that was.

    - `migrate`: the installed `mendari` has the named step (ADR-0028, point 3: from the fence
      on), so `mendari migrate --db TARGET` runs, and must exit 0. It migrates every Mendari
      store in the database.
    - `open`: it has none (`main` before the fence), so the database is opened by this tree's
      engine, which is how `main` migrates: every writable open runs the migration hook, for
      the engine's store and, where it is there, the registry's. On `main` that hook has nothing
      to do, and the mark stays `mendari-engine/1`.
    """
    if has_migrate():
        done = current_command("migrate", "--db", target)
        if done.returncode != 0:
            raise AssertionError(
                f"mendari migrate exited {done.returncode}:\n{done.stdout}\n{done.stderr}"
            )
        return "migrate"
    AuditStore(target).close()
    if snapshot(target).marks["mendari-registry"] is not None:
        from mendari.hub.registry import RegistryStore

        RegistryStore(target).close()
    return "open"


def raise_mark_by_hand(target: str) -> dict[str, str]:
    """Raise each store's mark in the scratch database at `target` by one version, by hand, as
    ADR-0028's reviewers did: the row `schema` and nothing else. The marks it wrote, by store."""
    before = snapshot(target).marks
    raised: dict[str, str] = {}
    for store, mark in before.items():
        if mark is None:
            continue
        name, _, version = mark.partition("/")
        raised[store] = f"{name}/{int(version) + 1}"
    if is_postgres(target):
        import psycopg

        with psycopg.connect(target) as served, served.transaction():
            for store, mark in raised.items():
                table, key = STORES[store]
                served.execute(f"UPDATE {table} SET value = %s WHERE {key} = 'schema'", (mark,))
    else:
        local = sqlite3.connect(target, timeout=30, isolation_level=None)
        try:
            local.execute("BEGIN IMMEDIATE")
            for store, mark in raised.items():
                table, key = STORES[store]
                local.execute(f"UPDATE {table} SET value = ? WHERE {key} = 'schema'", (mark,))
            local.execute("COMMIT")
        finally:
            local.close()
    return raised


STEPS = ("migrate", "mark")


def chosen_step() -> str:
    """How a scenario moves the database forward (`MENDARI_OLDER_STEP`): `migrate` (the
    default: `bring_to_current`), or `mark` (`raise_mark_by_hand`, the reviewers' way)."""
    chosen = os.environ.get("MENDARI_OLDER_STEP", "").strip() or "migrate"
    if chosen not in STEPS:
        raise AssertionError(f"MENDARI_OLDER_STEP is {' or '.join(STEPS)}, not {chosen!r}")
    return chosen


def step(target: str) -> str:
    """Move the database at `target` forward (`chosen_step`), and say how."""
    if chosen_step() == "mark":
        raised = raise_mark_by_hand(target)
        return "mark raised by hand to " + ", ".join(sorted(raised.values()))
    return {"migrate": "mendari migrate", "open": "an open that migrates"}[bring_to_current(target)]


def verify_with_current(target: str) -> dict[str, Any]:
    """The chain verified by this tree's engine, read-only; a refusal to open, as its message."""
    try:
        with AuditStore(target, read_only=True) as store:
            checked: dict[str, Any] = store.verify()
    except MendariError as error:
        return {"ok": False, "refused": str(error)}
    return checked


@dataclass
class Evidence:
    """What a scenario saw, kept for its one assertion: the numbers a red run reports."""

    lines: list[str] = field(default_factory=list)

    def add(self, line: str) -> None:
        self.lines.append(line)

    def __str__(self) -> str:
        return "\n".join(f"  {line}" for line in self.lines)
