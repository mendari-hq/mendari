# SPDX-License-Identifier: Apache-2.0
"""An agent digest names one set of files (ADR-0034, spec section 11).

The digest is framing 1: for each file the digest covers, in the order of its path's parts, the
path in UTF-8, a NUL byte, the content and a NUL byte, hashed into one SHA-256. A path never
holds a NUL byte, but a content can, and then the stream no longer says where a file ends: two
sets can share a stream, and so a name. The properties here hold the record's argument:

- over sets none of whose files holds a NUL byte, the stream has a left inverse (split it at its
  NUL bytes), so two such sets with one name are two inputs to SHA-256 with one output;
- every other set with such a set's stream (a file joined to the next, a content standing as a
  path: any regrouping of its stream) holds a NUL byte;
- whoever writes both sets can give any two agents one name, and both sides hold one.

So refusing the byte in a covered file leaves one set of files to each name, and renames no
agent: the vectors of spec section 11, and every agent in this tree,
are named here as every release from 0.1.0 to 0.3.1 named them (framing 1, which none
changed; `tests/test_older_digest.py` asks the latest release itself)."""

from __future__ import annotations

import tempfile
from collections.abc import Iterator, Mapping
from pathlib import Path, PurePosixPath

import pytest
import yaml
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from mendari.core.agent import agent_digest, digest_covers
from tests.conftest import DEMO_AGENT_DIR, ROOT
from tests.support.collisions import FIRST, LAST, files_of, framed, one_name, stream, write

PROPERTY = settings(
    max_examples=500,
    deadline=None,
    database=None,
    suppress_health_check=[HealthCheck.filter_too_much, HealthCheck.too_slow],
)

# A path's part: any character but `/` and NUL (and no lone surrogate, which no UTF-8 holds).
_PART = st.text(
    alphabet=st.characters(exclude_characters="/\x00", exclude_categories=["Cs"]),
    min_size=1,
    max_size=8,
).filter(lambda part: part not in (".", ".."))
PATH = st.lists(_PART, min_size=1, max_size=3).map("/".join)
# Contents with framing-like runs mixed in: a path, a byte that is no UTF-8, a separator.
_RUNS = st.sampled_from([b"agent.yaml", b"\xff", b"\x01", b"a/b", b"0", b"zz.bin"])
NUL_FREE = st.lists(st.one_of(st.binary(max_size=12), _RUNS), max_size=5).map(
    lambda parts: b"".join(parts).replace(b"\0", b"")
)
ANY_BYTES = st.lists(
    st.one_of(st.binary(max_size=12), st.sampled_from([b"\0", b"\0agent.yaml\0", b"\0x\0"])),
    max_size=5,
).map(b"".join)


def _files(paths: list[str]) -> bool:
    """Whether `paths` can be the files of one directory: none is another's directory."""
    names = set(paths)
    folders = {
        "/".join(path.split("/")[:i]) for path in paths for i in range(1, path.count("/") + 1)
    }
    return not names & folders


CLEAN_SETS = st.dictionaries(PATH, NUL_FREE, min_size=1, max_size=6).filter(
    lambda files: _files(list(files))
)
ANY_SETS = st.dictionaries(PATH, ANY_BYTES, min_size=1, max_size=6).filter(
    lambda files: _files(list(files))
)


def holds_nul(files: dict[str, bytes]) -> bool:
    return any(b"\0" in data for data in files.values())


def split(framing: bytes) -> list[tuple[bytes, bytes]]:
    """The stream read back at its NUL bytes: (path, content), file after file."""
    tokens = framing.split(b"\0")
    assert tokens[-1] == b"" and len(tokens) % 2 == 1, "not a stream of paths and contents"
    return [(tokens[i], tokens[i + 1]) for i in range(0, len(tokens) - 1, 2)]


def ordered(files: dict[str, bytes]) -> list[tuple[bytes, bytes]]:
    return [
        (path.encode(), files[path])
        for path in sorted(files, key=lambda path: PurePosixPath(path).parts)
    ]


@PROPERTY
@given(CLEAN_SETS)
def test_a_set_with_no_nul_byte_is_read_back_from_its_stream(files: dict[str, bytes]) -> None:
    """The left inverse: split at its NUL bytes, the stream of a NUL-free set gives back its
    paths and contents, in order. Two such sets with one stream are one set."""
    assert split(stream(files)) == ordered(files)


@PROPERTY
@given(CLEAN_SETS, CLEAN_SETS)
def test_two_sets_with_no_nul_byte_never_share_a_stream(
    first: dict[str, bytes], second: dict[str, bytes]
) -> None:
    if first != second:
        assert stream(first) != stream(second)


@PROPERTY
@given(ANY_SETS, st.integers(min_value=0, max_value=5))
def test_a_file_joined_to_the_next_shares_the_stream_and_holds_a_nul_byte(
    files: dict[str, bytes], at: int
) -> None:
    """One file taking in the path and content of the file after it: the same stream, and a
    NUL byte in that file."""
    order = sorted(files, key=lambda path: PurePosixPath(path).parts)
    if at + 1 >= len(order):
        return
    first, second = order[at], order[at + 1]
    joined = {path: data for path, data in files.items() if path != second}
    joined[first] = files[first] + b"\0" + second.encode() + b"\0" + files[second]
    assert stream(joined) == stream(files)
    assert holds_nul(joined)


def regroupings(tokens: list[bytes]) -> Iterator[list[tuple[bytes, bytes]]]:
    """Every way to read `tokens` (a stream cut at its NUL bytes, the last one's empty tail
    dropped) as files, file after file: a path, then one or more tokens of content joined again
    by NUL bytes, until none is left."""
    if not tokens:
        yield []
        return
    for run in range(1, len(tokens)):
        content = b"\0".join(tokens[1 : 1 + run])
        for rest in regroupings(tokens[1 + run :]):
            yield [(tokens[0], content), *rest]


def as_files(grouping: list[tuple[bytes, bytes]]) -> dict[str, bytes] | None:
    """A grouping as a set of files, or None where it is none: a path that is not UTF-8, is
    empty, has an empty, `.` or `..` part, is given twice or is another's directory."""
    files: dict[str, bytes] = {}
    for path, content in grouping:
        try:
            name = path.decode()
        except UnicodeDecodeError:
            return None
        if name in files or any(part in ("", ".", "..") for part in name.split("/")):
            return None
        files[name] = content
    return files if _files(list(files)) else None


@PROPERTY
@given(CLEAN_SETS)
def test_every_other_set_with_a_nul_free_sets_stream_holds_a_nul_byte(
    files: dict[str, bytes],
) -> None:
    """Every regrouping of the stream into paths and contents (a file joined to the next, a
    content standing as a path, both at once), tried one by one, that is a set of files with the
    same stream is the set itself, or holds a NUL byte."""
    framing = stream(files)
    partners = 0
    for grouping in regroupings(framing.split(b"\0")[:-1]):
        partner = as_files(grouping)
        if partner is None or stream(partner) != framing:
            continue
        partners += 1
        assert partner == files or holds_nul(partner)
    assert partners >= 1  # the set itself, read back


# Paths of the construction's two agents: each sorts after FIRST (`A.bin`) and before LAST
# (`zz.bin`), as its first and last names must (an author picks names that do).
_INNER = (
    st.lists(
        st.text(alphabet="abcdefghijklmnopqrstuvwxyz._-", min_size=1, max_size=6).filter(
            lambda part: part not in (".", "..")
        ),
        min_size=1,
        max_size=3,
    )
    .filter(lambda parts: (FIRST,) < tuple(parts) < (LAST,))
    .map("/".join)
)
_AGENT = st.dictionaries(_INNER, ANY_BYTES, min_size=1, max_size=5).filter(
    lambda files: _files(list(files))
)


@PROPERTY
@given(_AGENT, _AGENT)
def test_any_two_agents_get_one_name_and_both_hold_a_nul_byte(
    p: dict[str, bytes], q: dict[str, bytes]
) -> None:
    """The construction (ADR-0034, Context): V1 is P with a first file that carries Q's stream,
    V2 is Q with a last file that carries P's. One stream, and a NUL byte on each side, so the
    refusal refuses both."""
    v1, v2 = one_name(p, q)
    assert stream(v1) == stream(v2)
    assert b"\0" in v1[FIRST] and b"\0" in v2[LAST]


# Spec section 11's vectors (`docs/spec/agent-manifest.md`): small sets, and what each is named.
VECTORS = {
    "one": (
        {"agent.yaml": b"id: example/one\n"},
        "sha256:cfbd27d73e8e769fb7b65edd4c3d23b6143d75093f11d19651362fbd5192239b",
    ),
    "two": (
        {"a": b"x", "b": b"y"},
        "sha256:938fbc10036622392fd65d18a55d15b7e80ee4a3583ca4fadda2d0c1f04efbe4",
    ),
    # The order compares part by part: `a/b` before `a-b`.
    "parts": (
        {"a-b": b"1", "a/b": b"2"},
        "sha256:fd53579792634227e992feb1f0f9a1e41c273de8b2ebadac1c8ec2f8267288e6",
    ),
}
# The one set of the vectors with a NUL byte: the same stream, and the same name, as "two".
JOINED = {"a": b"x\0b\0y"}
# The demo agent, at 8ac2ca50 and at 4c39222c (no file of it changed since v0.3.1).
DEMO = "sha256:6e3212db17ed3e7da91283a86bb4fd3163fb82788a2f7d4798b29cf79d52c629"


@pytest.mark.parametrize("name", sorted(VECTORS))
def test_the_specs_vectors(name: str, tmp_path: Path) -> None:
    files, digest = VECTORS[name]
    assert framed(files) == digest
    assert agent_digest(write(tmp_path / name, files)) == digest


def test_a_content_that_holds_a_nul_byte_shares_the_name_of_two_files() -> None:
    """Why the byte is refused: `{a: "x\\0b\\0y"}` is named as `{a: "x", b: "y"}` is."""
    assert framed(JOINED) == VECTORS["two"][1]


def test_the_demo_agent_at_the_commits_the_record_measured() -> None:
    if framed(_covered(DEMO_AGENT_DIR)) != DEMO:
        pytest.skip("the demo agent's files changed since 4c39222c: its name changed with them")
    assert agent_digest(DEMO_AGENT_DIR) == DEMO


def _the_specs_vectors() -> list[tuple[str, str]]:
    """Section 11's block of vectors as the spec writes it: each set's line, without what is said
    in brackets after it, and the digest written under it."""
    text = (ROOT / "docs" / "spec" / "agent-manifest.md").read_text(encoding="utf-8")
    lines = text.split("The vectors:\n\n```\n", 1)[1].split("\n```\n", 1)[0].splitlines()
    return [(lines[at].split("   (")[0], lines[at + 1].strip()) for at in range(0, len(lines), 2)]


def _as_written(files: Mapping[str, bytes]) -> str:
    """A set of files as the spec's block writes one: `path = "content"`, a newline written
    `\\n` and a NUL byte `\\0`."""

    def content(data: bytes) -> str:
        return data.decode().replace("\n", "\\n").replace("\0", "\\0")

    return ", ".join(f'{path} = "{content(data)}"' for path, data in files.items())


def test_the_spec_writes_the_vectors_checked_here() -> None:
    """Each set the spec's block names is one checked here, under the digest checked here, in
    the block's order; its last line is the demo agent's (below)."""
    written = _the_specs_vectors()
    sets = [VECTORS["one"], VECTORS["two"], (JOINED, VECTORS["two"][1]), VECTORS["parts"]]
    assert written[:-1] == [(_as_written(files), digest) for files, digest in sets]
    assert written[-1][1] == DEMO


def test_the_spec_names_the_demo_agent_as_its_manifest_does() -> None:
    """The demo agent's line names it by its id and version, and the releases that bundle it."""
    if framed(_covered(DEMO_AGENT_DIR)) != DEMO:
        pytest.skip("the demo agent's files changed since 4c39222c: its name changed with them")
    manifest = yaml.safe_load((DEMO_AGENT_DIR / "agent.yaml").read_text(encoding="utf-8"))
    assert _the_specs_vectors()[-1][0] == (
        f"the demo agent {manifest['id']} {manifest['version']}, as Mendari 0.3.0 and 0.3.1 "
        "bundle it"
    )


def _covered(root: Path) -> dict[str, bytes]:
    return {path: data for path, data in files_of(root).items() if digest_covers(path)}


AGENT_ROOTS = sorted(
    manifest.parent.relative_to(ROOT).as_posix()
    for folder in ("agents", "src/mendari/templates", "tests/fixtures")
    for manifest in (ROOT / folder).rglob("agent.yaml")
)


def test_every_agent_root_in_the_tree_is_found() -> None:
    """The demo agent, the template, the three fixture agents and the two mini agents."""
    assert len(AGENT_ROOTS) >= 7 and "agents/portal-message-agent" in AGENT_ROOTS


@pytest.mark.parametrize("root", AGENT_ROOTS)
def test_every_agent_in_the_tree_is_named_by_framing_1(root: str) -> None:
    """Each agent here is named as every release from 0.1.0 to 0.3.1 named it: the digest is
    framing 1 of the files it covers, recomputed here apart from the engine."""
    assert agent_digest(ROOT / root) == framed(_covered(ROOT / root))


@PROPERTY
@given(
    st.dictionaries(
        st.lists(
            st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789-_", min_size=1, max_size=6),
            min_size=1,
            max_size=3,
        ).map("/".join),
        NUL_FREE,
        min_size=1,
        max_size=5,
    ).filter(lambda files: _files(list(files)))
)
@example(files={"evals": b""})  # drawn: a top-level file named `evals`, which is left out
def test_the_engine_names_a_set_with_no_nul_byte_by_framing_1(files: dict[str, bytes]) -> None:
    """On disk (lower-case paths, which no filesystem folds together): what the engine hashes is
    framing 1's stream of the files the digest covers."""
    covered = {path: data for path, data in files.items() if digest_covers(path)}
    with tempfile.TemporaryDirectory() as scratch:
        assert agent_digest(write(Path(scratch) / "agent", files)) == framed(covered)


@pytest.mark.parametrize(
    ("files", "covered"),
    [
        ({"a": b"x", "evals": b"y"}, {"a": b"x"}),
        ({"a": b"x", "evals/report.json": b"{}"}, {"a": b"x"}),
        ({"a": b"x", "b/evals": b"y"}, {"a": b"x", "b/evals": b"y"}),
    ],
)
def test_the_digest_leaves_out_the_top_level_evals_a_file_as_a_folder(
    files: dict[str, bytes], covered: dict[str, bytes], tmp_path: Path
) -> None:
    """Every release leaves out a path whose first part is `evals` (`_attestation`): the
    top-level folder, or a top-level file of that name; an `evals` deeper in is covered."""
    assert agent_digest(write(tmp_path / "agent", files)) == framed(covered)


def test_the_construction_on_the_mini_agent() -> None:
    from tests.support.collisions import two_manifests

    v1, v2 = two_manifests()
    assert framed(v1) == framed(v2) and v1["agent.yaml"] != v2["agent.yaml"]
    assert [path for path, data in v1.items() if b"\0" in data] == [FIRST]
    assert [path for path, data in v2.items() if b"\0" in data] == [LAST]
