# SPDX-License-Identifier: Apache-2.0
"""Generate E6 phase 0 observations into a NEW directory. See tests/contracts/README.md."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import zipfile
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))

from scripts.check_release import version_problems  # noqa: E402
from tests.support import http_inclusion, older  # noqa: E402

SUPPORT = ROOT / "tests" / "support"
TAG = "v0.5.0"
TAG_OBJECT = "58dddcfa45cf4754b0f6a4773a0f4ab03239e190"
COMMIT = "99732607858e146aa3134bd4bef9c67493974b1b"
TREE = "377e501b12f14915d9fe756be8c6a5ddec6ab91e"
# The existing Release dataclass, including URL, upload cutoff and engine mark.
PIN_SHA256 = "66f80ae3f629e5e16586e426555629564b897695287f60d8881bb979a5421483"
CONTRACTS = {
    "agent": ("engine and agent kit", "agent kit and engine", "both ways"),
    "decisions": ("engine", "audit reader", "both ways at the same mark"),
    "events": ("engine and registry", "store readers", "read earlier events"),
    "http": ("clients and servers", "servers and clients", "accept old requests and replies"),
}
Document = dict[str, Any]


def encode(value: Any) -> bytes:
    return (json.dumps(value, sort_keys=True, indent=2, allow_nan=False) + "\n").encode()


def compact(value: Any) -> bytes:
    """Large generated evidence, on one line."""
    return (
        json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n"
    ).encode()


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def stable(versions: Iterable[str]) -> str:
    """Publication evidence is an entry in the pinned releases, never the checkout version."""
    return max(
        (v for v in versions if re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", v)),
        key=lambda v: tuple(map(int, v.split("."))),
    )


def check_pin(release: older.Release) -> None:
    if _sha(encode(asdict(release))) != PIN_SHA256:
        raise ValueError("unrecognized release pin, review the predecessor")


def identity(root: Path = ROOT) -> Document:
    version = stable(older.RELEASES)
    release = older.RELEASES[version]
    check_pin(release)
    ref = f"refs/tags/v{version}"
    result = subprocess.run(
        ["git", "--no-replace-objects", "rev-parse", ref, f"{ref}^{{commit}}", f"{ref}^{{tree}}"],
        cwd=root,
        capture_output=True,
        text=True,
        timeout=15,
    )
    if result.returncode or result.stdout.splitlines() != [TAG_OBJECT, COMMIT, TREE]:
        raise ValueError("missing or different release tag, commit or tree")
    return {
        **asdict(release),
        "tag": TAG,
        "tag_object": TAG_OBJECT,
        "commit": COMMIT,
        "tree": TREE,
        "image_verification": "not checked",
    }


def verify_wheel(wheel: Path, release: older.Release) -> None:
    """The older-release cache's import/version check alone does not attest its bytes."""
    check_pin(release)
    if (
        wheel.name != release.wheel
        or wheel.is_symlink()
        or not wheel.is_file()
        or wheel.stat().st_size > 8 << 20
        or _sha(wheel.read_bytes()) != release.sha256
    ):
        raise ValueError("missing or changed release wheel")


def _site(env: Path) -> Path:
    return (
        env / "lib" / f"python{sys.version_info.major}.{sys.version_info.minor}" / "site-packages"
    )


def _verify_install(installed: older.Installed, source: Path) -> None:
    wheel = installed.folder / installed.release.wheel
    verify_wheel(wheel, installed.release)
    site = _site(installed.folder / "venv")
    # Match every installed application file to the already hash-checked archive.
    with zipfile.ZipFile(wheel) as archive:
        files = {n for n in archive.namelist() if n.startswith("mendari/") and not n.endswith("/")}
        actual = {
            p.relative_to(site).as_posix()
            for p in (site / "mendari").rglob("*")
            if p.is_file() and "__pycache__" not in p.parts
        }
        if not files or files != actual or any(n.startswith("tests/") for n in archive.namelist()):
            raise ValueError("unexpected installed wheel contents")
        for name in sorted(files):
            data = archive.read(name)
            landed = site / name
            if (
                landed.is_symlink()
                or landed.stat().st_size != len(data)
                or landed.read_bytes() != data
            ):
                raise ValueError("installed application differs from the wheel")
            tagged = (
                source / "agents" / name.removeprefix("mendari/_agents/")
                if name.startswith("mendari/_agents/")
                else source / "src" / name
            )
            if not tagged.is_file() or tagged.read_bytes() != data:
                raise ValueError("release wheel differs from tagged source")


def _extract(folder: Path) -> None:
    """The tag is pinned above. Extract only its regular source files, with no Git metadata."""
    archive = folder.parent / "tag.tar"
    subprocess.run(
        ["git", "--no-replace-objects", "archive", "--format=tar", f"--output={archive}", COMMIT],
        cwd=ROOT,
        check=True,
        timeout=60,
        stderr=subprocess.DEVNULL,
    )
    if archive.stat().st_size > 64 << 20:
        raise ValueError("oversize source archive")
    with tarfile.open(archive, "r:") as tar:
        for i, entry in enumerate(tar):
            if i > 4096 or Path(entry.name).is_absolute() or ".." in Path(entry.name).parts:
                raise ValueError("invalid source archive")
            if entry.isdir():
                continue
            if not entry.isfile() or entry.size > 16 << 20:
                raise ValueError("unexpected source archive member")
            stream = tar.extractfile(entry)
            if stream is None:
                raise ValueError("missing source archive member")
            dest = folder / entry.name
            dest.parent.mkdir(parents=True, exist_ok=True)
            with stream, dest.open("xb") as file:
                shutil.copyfileobj(stream, file)
            if entry.mode & 0o111:
                dest.chmod(0o755)


@contextmanager
def tagged() -> Iterator[tuple[Path, older.Installed, Document]]:
    meta = identity()
    with tempfile.TemporaryDirectory() as name:
        root = Path(name).resolve() / "source"
        _extract(root)
        if version_problems(TAG, root=root):
            raise ValueError("inconsistent tagged release or changelog")
        meta["lock_sha256"] = _sha((root / "uv.lock").read_bytes())
        meta["layout_hook"] = (root / "tests" / "support" / "next_layout.py").exists()
        installed = older.install(older.RELEASES[meta["version"]])
        _verify_install(installed, root)
        # The wheel has no test suite. Use exactly the tag's lock for the source
        # interpreter and the extra test dependencies needed by the wheel probe.
        cache = subprocess.check_output(["uv", "cache", "dir"], text=True, timeout=15).strip()
        subprocess.run(
            [
                "uv",
                "sync",
                "--quiet",
                "--frozen",
                "--no-install-project",
                "--python",
                sys.executable,
            ],
            cwd=root,
            env=older.child_environment(root.parent, UV_CACHE_DIR=cache),
            timeout=older.INSTALL_SECONDS,
            check=True,
        )
        yield root, installed, meta


def _run(
    python: Path, args: list[str], *, name: str, documents: Document | None = None
) -> Document:
    """Use a fresh home and database for each interpreter. Never echo a failed probe's output."""
    with tempfile.TemporaryDirectory() as scratch:
        folder = Path(scratch).resolve()
        done = subprocess.run(
            [str(python.absolute()), "-I", "-B", *args],
            cwd=folder,
            env=older.child_environment(folder),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=180,
        )
        path = folder / "observed.json"
        if done.returncode or not path.is_file() or path.stat().st_size > 1 << 20:
            raise ValueError(f"{name} probe failed or returned no bounded observation")
        result: Document = json.loads(path.read_bytes())
        if documents is not None:
            openapi = folder / "openapi.json"
            if not openapi.is_file() or openapi.stat().st_size > 8 << 20:
                raise ValueError(f"{name} probe returned no bounded OpenAPI documents")
            documents.update(json.loads(openapi.read_bytes()))
        return result


def observe(
    root: Path, installed: older.Installed | None = None, documents: Document | None = None
) -> Document:
    """The observation. `documents` gets the OpenAPI operations its HTTP digests commit to."""
    source = root != ROOT
    version = tomllib.loads((root / "pyproject.toml").read_text())["project"]["version"]
    mode = "wheel" if installed else "tag" if source else "candidate"
    args = [str(SUPPORT / "contract_probe.py"), str(root), mode, version]
    python = root / ".venv" / "bin" / "python" if source else Path(sys.executable)
    if installed:
        args.append(str(_site(root / ".venv")))
        python = installed.python
    return _run(python, args, name=mode, documents=documents)


def candidate(documents: Document | None = None) -> Document:
    return observe(ROOT, documents=documents)


def predecessor(documents: Document | None = None) -> Document:
    with tagged() as (root, installed, meta):
        first = observe(root, installed, documents)
        if encode(first) != encode(observe(root, installed)):
            raise ValueError("two clean wheel observations disagree")
        if encode(first) != encode(observe(root)):
            raise ValueError("tagged source and wheel observations disagree")
        layout = {
            trial: _run(
                root / ".venv/bin/python",
                [str(SUPPORT / "next_layout.py"), str(root), trial],
                name=f"tagged SQLite {trial}",
            )
            for trial in ("inert", "control")
        }
    meta["writers"] = {kind: first["events"][kind]["mark"] for kind in ("engine", "registry")}
    index = {
        "historical": first.pop("historical"),
        "format": "mendari.contract-observations/1",
        "release": meta,
        "layout": layout,
        "contracts": {
            surface: {
                "producer": producer,
                "consumer": consumer,
                "direction": direction,
                "evidence": "observations",
                "sha256": _sha(encode(first[surface])),
            }
            for surface, (producer, consumer, direction) in CONTRACTS.items()
        },
    }
    return {"index": index, **first}


def write(folder: Path, documents: Document) -> None:
    folder.mkdir(parents=True, exist_ok=False)
    for name, document in documents.items():
        if name not in {*CONTRACTS, "index", "openapi"}:
            raise ValueError("unrecognized contract file")
        with (folder / f"{name}.json").open("xb") as handle:
            handle.write(encode(document))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("producer", choices=("candidate", "predecessor"))
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument(
        "--documents",
        type=Path,
        metavar="FILE",
        help="with predecessor: also write its OpenAPI operations to this new file",
    )
    args = parser.parse_args()
    if args.documents and args.producer != "predecessor":
        parser.error("the candidate's OpenAPI operations are in its output directory")
    if any(path and os.path.lexists(path) for path in (args.out, args.documents)):
        parser.error("output already exists")
    documents: Document = {}
    try:
        if args.producer == "candidate":
            observed = candidate(documents)
            write(args.out, {**observed, "openapi": http_inclusion.fold(documents)})
        else:
            write(args.out, predecessor(documents))
            if args.documents:
                with args.documents.open("xb") as handle:
                    handle.write(compact(http_inclusion.fold(documents)))
    except (ValueError, OSError, subprocess.SubprocessError, AssertionError) as exc:
        parser.error(str(exc) if type(exc) is ValueError else "contract capture failed")


if __name__ == "__main__":
    main()
