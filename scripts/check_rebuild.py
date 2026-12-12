# SPDX-License-Identifier: Apache-2.0
"""The package rebuilds to the same bytes. Standard library only; it runs `git` and `uv`.

A release's sdist and wheel are built from the tagged commit and from nothing else, so anyone can
build them again and compare. This builds the commit checked out (`HEAD`: the files git tracks
there, never the working tree) twice and fails if any file differs:

- once as a release builds it: `BUILD`, with `SOURCE_DATE_EPOCH` set to the commit's time
  (`EPOCH`), the two words release.yml's build step is made of (tests/test_rebuild.py);
- once elsewhere: in a folder of another name and depth, every source file's time moved, under
  another time zone, another locale and another umask (`ELSEWHERE`), and some seconds later.

Nothing else is needed. The build backend (hatchling, pinned in pyproject.toml) sorts the
entries, gives each the same owner and a mode that does not depend on the umask, and stamps every
one with `SOURCE_DATE_EPOCH`; without that variable it stamps 2020-02-02, which is how 0.2.1 and
the releases before it were built (they rebuild to the same bytes with the variable unset).

    python3 scripts/check_rebuild.py                  # build HEAD twice and compare
    python3 scripts/check_rebuild.py --against dist   # compare files already built (a release's
                                                      # `dist/`) with one build made elsewhere
"""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import subprocess
import sys
import tarfile
import tempfile
import time
import tomllib
import zipfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
# How a release builds (release.yml, job `build`): this command, in the checkout, with
# SOURCE_DATE_EPOCH set to what EPOCH prints.
BUILD = ("uv", "build")
EPOCH = ("git", "log", "-1", "--format=%ct")
# The second build's surroundings. None of them may reach the files.
ELSEWHERE = {"TZ": "Pacific/Kiritimati", "LC_ALL": "C", "LANG": "C"}
ELSEWHERE_UMASK = 0o077
USUAL_UMASK = 0o022
MOVED_TO = 978307200  # 2001-01-01T00:00:00Z: the time each source file of the second build gets
SHOWN = 8  # how many entries of a differing archive are listed


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=root, capture_output=True, text=True, check=True
    ).stdout.strip()


def commit(root: Path = ROOT) -> tuple[str, int]:
    """The commit checked out and its time, the build's SOURCE_DATE_EPOCH."""
    return _git(root, "rev-parse", "HEAD"), int(_git(root, *EPOCH[1:]))


def export(root: Path, destination: Path) -> None:
    """The files git tracks at HEAD, written to `destination`: no `.git`, nothing untracked,
    nothing ignored."""
    destination.mkdir(parents=True)
    tarball = destination.parent / f"{destination.name}.tar"
    subprocess.run(
        ["git", "archive", "--format=tar", f"--output={tarball}", "HEAD"], cwd=root, check=True
    )
    with tarfile.open(tarball) as archive:
        archive.extractall(destination, filter="data")
    tarball.unlink()


def check_backend(source: Path) -> None:
    """Check the complete build environment, including dependencies of the backend.

    The sdist contains pyproject.toml and no uv.lock. An isolated frontend therefore
    has only build-system.requires to constrain its resolver. Resolve for every
    supported platform, including dependencies conditional on a Python version.
    """
    with (source / "pyproject.toml").open("rb") as stream:
        pins = tomllib.load(stream)["build-system"]["requires"]
    for pin in pins:
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]*==[0-9]+(?:\.[0-9]+)*", pin):
            raise SystemExit(f"expected an exact build dependency pin, got {pin}")
    resolved = subprocess.run(
        [
            "uv",
            "pip",
            "compile",
            "--universal",
            "--python-version",
            "3.11",
            "--no-header",
            "--no-annotate",
            "--no-config",
            "-",
        ],
        input="\n".join(pins) + "\n",
        cwd=source,
        capture_output=True,
        text=True,
        timeout=120,
    )
    if resolved.returncode:
        raise SystemExit(f"could not resolve the pinned build environment:\n{resolved.stderr}")
    missing = sorted(set(resolved.stdout.splitlines()) - set(pins))
    if missing:
        raise SystemExit(
            "pin every build dependency in build-system.requires, including " + ", ".join(missing)
        )


def build(source: Path, out: Path, epoch: int, *, elsewhere: bool = False) -> None:
    """Run the release's build in `source`, writing to `out`. `elsewhere` changes what must not
    matter."""
    environment = {**os.environ, "SOURCE_DATE_EPOCH": str(epoch)}
    if elsewhere:
        environment.update(ELSEWHERE)
        for path in source.rglob("*"):
            os.utime(path, (MOVED_TO, MOVED_TO))
    ran = subprocess.run(
        [*BUILD, "--out-dir", str(out)],
        cwd=source,
        env=environment,
        umask=ELSEWHERE_UMASK if elsewhere else USUAL_UMASK,
        capture_output=True,
        text=True,
    )
    if ran.returncode != 0:
        raise SystemExit(f"the build failed in {source}:\n{ran.stdout}{ran.stderr}")


def distributions(folder: Path) -> dict[str, str]:
    """Each wheel and sdist in `folder`, with its sha256 (uv also leaves a `.gitignore`
    there)."""
    return {
        path.name: hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(folder.iterdir())
        if path.name.endswith((".whl", ".tar.gz"))
    }


def entries(path: Path) -> dict[str, tuple[Any, ...]]:
    """An archive's entries, each with what a build could have written differently."""
    if path.name.endswith(".whl"):
        with zipfile.ZipFile(path) as wheel:
            return {
                info.filename: (
                    f"{info.file_size} bytes",
                    "{:04d}-{:02d}-{:02d}T{:02d}:{:02d}:{:02d}".format(*info.date_time),
                    f"mode {info.external_attr >> 16:o}",
                    f"crc {info.CRC:08x}",
                )
                for info in wheel.infolist()
            }
    with tarfile.open(path) as sdist:
        found = {}
        for member in sdist.getmembers():
            handle = sdist.extractfile(member)
            content = hashlib.sha256(handle.read()).hexdigest()[:12] if handle else "-"
            found[member.name] = (
                f"{member.size} bytes",
                f"time {member.mtime}",
                f"mode {member.mode:o}",
                f"owner {member.uid}:{member.gid} {member.uname}:{member.gname}",
                f"sha256 {content}",
            )
        return found


def explain(first: Path, second: Path) -> list[str]:
    """Why two archives of one name differ, entry by entry."""
    ours, theirs = entries(first), entries(second)
    lines = [f"only in {first.parent}: {name}" for name in sorted(set(ours) - set(theirs))]
    lines += [f"only in {second.parent}: {name}" for name in sorted(set(theirs) - set(ours))]
    for name in sorted(set(ours) & set(theirs)):
        if ours[name] != theirs[name]:
            changed = [
                f"{a} / {b}" for a, b in zip(ours[name], theirs[name], strict=True) if a != b
            ]
            lines.append(f"{name}: {', '.join(changed)}")
    if not lines:
        if list(ours) != list(theirs):
            return ["the same entries, in another order"]
        return ["the same entries: the archives differ in how they are compressed"]
    return [*lines[:SHOWN], *([f"and {len(lines) - SHOWN} more"] if len(lines) > SHOWN else [])]


def differences(first: Path, second: Path) -> list[str]:
    """What differs between the distributions of two folders: nothing, for one commit."""
    ours, theirs = distributions(first), distributions(second)
    found = [f"{name}: only in {first}" for name in sorted(set(ours) - set(theirs))]
    found += [f"{name}: only in {second}" for name in sorted(set(theirs) - set(ours))]
    for name in sorted(set(ours) & set(theirs)):
        if ours[name] != theirs[name]:
            found.append(f"{name}: sha256 {ours[name]} in {first}, {theirs[name]} in {second}")
            found += [f"  {line}" for line in explain(first / name, second / name)]
    if not ours and not theirs:
        found.append(f"no wheel or sdist in {first} or {second}")
    return found


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--against",
        type=Path,
        metavar="DIR",
        help="files already built from this commit (a release's dist/): build once more, "
        "elsewhere, and compare with them",
    )
    args = parser.parse_args(argv)
    sha, epoch = commit()
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))
    print(f"commit {sha}, SOURCE_DATE_EPOCH={epoch} ({stamp})")
    with tempfile.TemporaryDirectory(prefix="mendari-rebuild-") as scratch:
        work = Path(scratch)
        first = args.against
        second = work / "somewhere" / "else" / "again" / "dist"
        export(ROOT, second.parent / "source")
        check_backend(second.parent / "source")
        if first is None:
            export(ROOT, work / "first" / "source")
            first = work / "first" / "dist"
            build(work / "first" / "source", first, epoch)
        build(second.parent / "source", second, epoch, elsewhere=True)
        found = differences(first, second)
        differing = {line.split(":", 1)[0] for line in found}
        for name, digest in distributions(first).items():
            print(f"{'differs' if name in differing else 'ok'}  {name}  sha256:{digest}")
    for line in found:
        print(f"differs: {line}", file=sys.stderr)
    if found:
        return 1
    how = f"as {args.against} holds them" if args.against else "built twice"
    varied = ", ".join(f"{key}={value}" for key, value in ELSEWHERE.items())
    print(f"ok  the same bytes, {how}: the second build elsewhere ({varied}, umask "
          f"{ELSEWHERE_UMASK:03o}, every source file's time moved)")  # fmt: skip
    return 0


if __name__ == "__main__":
    sys.exit(main())
