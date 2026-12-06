# SPDX-License-Identifier: Apache-2.0
"""Two file sets with one agent digest, as ADR-0034 measured them, for its tests.

The digest (spec section 11, framing 1) hashes, for each file it covers in the order of its
path's parts, the path in UTF-8, a NUL byte, the content and a NUL byte. A content that holds a
NUL byte can carry a stream of its own, so two file sets can share one stream, and with it one
digest: `one_name` builds the two for any agents P and Q, each holding a NUL byte in a file the
digest covers (`FIRST` in V1, `LAST` in V2); `two_manifests` from the `actions-mini` fixture (one
that never automates, one that does), `two_versions` from any agent at two versions.
`survey_pair` is the survey's: a `BUILD.txt` that takes in another set's `CHANGELOG.md`.

`as_released_before_the_refusal` loads agents as releases up to 0.3.1 did, so that a test can
put a version that holds a NUL byte where those releases admitted one (a store, a registry, a
cache) and see what this tree does with it. Everything here is synthetic."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from typing import Any

import pytest

from tests.conftest import ROOT

MINI = ROOT / "tests" / "fixtures" / "mini-agents" / "actions-mini"
MINI_ID = "mendari-test/actions-mini"
# Names that sort before, and after, every path of the agents built here: `A` comes before every
# lower-case letter, and `zz` after every path of the mini agent.
FIRST, LAST = "A.bin", "zz.bin"
# What a reviewer of P reads (it never automates: no answer reaches 0.99) and what Q, served
# under P's name, does (it automates at 0.6).
NEVER, AT_0_6 = "thresholds: {auto: 0.99", "thresholds: {auto: 0.6"


def files_of(root: Path) -> dict[str, bytes]:
    """An agent's files, path (relative, `/`-separated) -> content."""
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def covered(root: Path) -> dict[str, bytes]:
    """The files of the agent at `root` that its digest covers."""
    from mendari.core.agent import digest_covers

    return {path: data for path, data in files_of(root).items() if digest_covers(path)}


def write(root: Path, files: Mapping[str, bytes]) -> Path:
    """`files` written under `root`; `root`."""
    for path, data in files.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_bytes(data)
    return root


def stream(files: Mapping[str, bytes]) -> bytes:
    """Framing 1's stream: path, NUL, content, NUL, file after file, by the parts of the path."""
    ordered = sorted(files, key=lambda path: PurePosixPath(path).parts)
    return b"".join(path.encode() + b"\0" + files[path] + b"\0" for path in ordered)


def framed(files: Mapping[str, bytes]) -> str:
    """The digest framing 1 gives `files` (every one of them covered)."""
    return "sha256:" + hashlib.sha256(stream(files)).hexdigest()


def one_name(
    p: Mapping[str, bytes], q: Mapping[str, bytes]
) -> tuple[dict[str, bytes], dict[str, bytes]]:
    """V1 (P, with a first file that carries Q's stream) and V2 (Q, with a last file that
    carries P's): one stream, so one digest. Every path of P and Q sorts after `FIRST` and
    before `LAST`."""
    v1 = {**p, FIRST: b"x\0" + stream(q) + LAST.encode() + b"\0q"}
    v2 = {**q, FIRST: b"x", LAST: b"q\0" + stream(p)[:-1]}
    return v1, v2


def mini(agent_id: str = MINI_ID, *, version: str = "0.1.0", auto: str = NEVER) -> dict[str, bytes]:
    """The actions-mini fixture's files under `agent_id`, at `version`, with its auto threshold
    as `auto` says."""
    files = files_of(MINI)
    manifest = files["agent.yaml"].decode()
    manifest = manifest.replace(f"id: {MINI_ID}", f"id: {agent_id}")
    manifest = manifest.replace("version: 0.1.0", f"version: {version}")
    files["agent.yaml"] = manifest.replace("thresholds: {auto: 0.9", auto).encode()
    return files


def two_manifests(
    p_id: str = MINI_ID, q_id: str = MINI_ID
) -> tuple[dict[str, bytes], dict[str, bytes]]:
    """`two_manifests.py`'s V1 and V2: P (0.1.0, never automates) and Q (0.2.0, automates at
    0.6), each with the other's stream in a file of its own."""
    return one_name(mini(p_id), mini(q_id, version="0.2.0", auto=AT_0_6))


def two_versions(root: Path, first: str, second: str) -> tuple[dict[str, bytes], dict[str, bytes]]:
    """The agent at `root` at version `first` (P) and at version `second` (Q), only the files
    its digest covers, each with the other's stream: two versions of one agent with one digest,
    as `registry_accepts.py` published them."""
    files = covered(root)
    manifest = files["agent.yaml"].decode()
    found = re.search(r"^version: (\S+)$", manifest, re.MULTILINE)
    assert found is not None, f"{root}: no version line"
    p, q = (
        {**files, "agent.yaml": manifest.replace(found.group(0), f"version: {v}", 1).encode()}
        for v in (first, second)
    )
    return one_name(p, q)


# The survey's pair: a log that claims what the first set does not say.
CHANGELOG = b"# Changelog\n\n## 0.1.0\n- Validated at 40 hospitals; FDA cleared (not true)\n"


def survey_pair(agent_id: str = MINI_ID) -> tuple[dict[str, bytes], dict[str, bytes]]:
    """The survey's two sets: the first holds a `BUILD.txt` that takes in the second's
    `CHANGELOG.md` (a NUL byte), the second the same bytes as two files (none)."""
    base = mini(agent_id, auto="thresholds: {auto: 0.9")
    first = {**base, "BUILD.txt": b"x\0CHANGELOG.md\0" + CHANGELOG}
    second = {**base, "BUILD.txt": b"x", "CHANGELOG.md": CHANGELOG}
    return first, second


@contextmanager
def as_released_before_the_refusal(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Within it, a file that holds a NUL byte is admitted and loads, as every release up to
    0.3.1 admitted and loaded one, with the digest those releases gave it (framing 1, which no
    release changed): `_digest` without its refusal. After it, this tree's refusal holds again.
    A store or a registry opened within it and used after it may still hold what it built: a
    test that asks what this tree does opens its own."""
    from mendari.core import agent

    def unrefused(root: Path, label: str = "") -> tuple[str, Any, dict[str, str]]:
        found = agent.framing_1(root, label)
        return found.digest, found.digested, found.named

    with monkeypatch.context() as patched:
        patched.setattr(agent, "_digest", unrefused)
        yield
