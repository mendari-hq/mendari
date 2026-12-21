# SPDX-License-Identifier: Apache-2.0
"""Agent archives (`.mendari`): an agent, byte for byte, with a signed list of its files. A
file is named `<namespace>-<name>-<version>.mendari`; nothing reads an archive by its name.

An archive is a deterministic gzip tar (sorted entries, zero mtimes, owner and mode fixed, gzip
mtime 0), so the same agent always gives the same bytes and the same archive digest. It holds:

- `mendari-agent.json`: the format, the agent's id, version and content digest, and every file
  with its SHA-256 and size;
- `mendari-agent.sig`: an Ed25519 signature over those exact manifest bytes, with the key id;
- `agent/...`: the agent's files (everything but hidden files and caches; evaluation reports and
  the rendered card included, so they are signed too, though the agent digest leaves them out).

`build` makes no archive of an agent that holds a site's cases that say what they are: cases
`mendari feedback export` or `mendari bulk dataset` wrote. They may be patient text. Each is marked
(`core/site_cases.py`), and those marks are looked for in every file the archive would hold, before
anything is signed (`refuse_site_cases`). So `mendari archive build` and `mendari push` stop there,
and a registry looks again at what it is sent (`hub/registry.py`), since a client need not have.

`verify` checks the whole archive before anything is written to disk: only regular files under
`agent/` (no link, device, FIFO or sparse file), every name a plain relative path (no empty, `.`,
`..` or hidden segment, so no absolute path and no traversal), size and count caps, every file
hash, and the signature by a key the caller trusts. The archive is read as a stream and the caps
hold while it is read, before the signature is checked: the gzip may expand to at most
`MAX_EXPANSION` times its size (or `EXPANSION_FLOOR` bytes) and `MAX_UNPACKED_BYTES` in all,
and a member is read only once its size fits, so a small archive (a gzip of zeros, sparse
members that declare gigabytes) never makes the reader hold more than the caps in memory.
`extract` then checks that every file lands inside the destination, writes the files and checks
that the agent loads with the digest the manifest names, as the origin its caller names (no
default: a registry and a puller load it as `hub`, on the engine its pullers run, ADR-0009).
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import io
import json
import tarfile
import unicodedata
import zlib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from mendari.core.agent import Agent, load_agent
from mendari.core.origin import Origin
from mendari.core.site_cases import WRITERS, marked_files
from mendari.errors import HubError

FORMAT = "mendari-agent/1"
MANIFEST = "mendari-agent.json"
SIGNATURE = "mendari-agent.sig"
MAX_ARCHIVE_BYTES = 100 * 1024 * 1024
MAX_FILE_BYTES = 50 * 1024 * 1024
MAX_FILES = 2000
MAX_UNPACKED_BYTES = MAX_ARCHIVE_BYTES * 4  # the tar stream the gzip expands to, in all
# The tar may be at most this many times the archive's size, or EXPANSION_FLOOR bytes. Shipped
# agents expand 10 to 17 times; a gzip of zeros, about 1,000 times.
MAX_EXPANSION = 100
EXPANSION_FLOOR = 64 * 1024 * 1024
_CHUNK = 64 * 1024
MAX_FILES_NAMED = 5  # the files a refusal of a site's cases names: the rest are counted


@dataclass(frozen=True)
class Verified:
    manifest: dict[str, Any]
    files: dict[str, bytes]  # path under the agent root -> content
    key_id: str
    sha256: str  # of the archive


# -- keys ---------------------------------------------------------------------------------------


def generate_key() -> tuple[bytes, bytes]:
    """A new publisher key pair as PEM (private, public)."""
    private = Ed25519PrivateKey.generate()
    private_pem = private.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    return private_pem, public_pem(private.public_key())


def public_pem(key: Ed25519PublicKey) -> bytes:
    return key.public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )


def load_private_key(pem: bytes) -> Ed25519PrivateKey:
    try:
        key = serialization.load_pem_private_key(pem, password=None)
    except (ValueError, TypeError):
        raise HubError("not a PEM private key") from None
    if not isinstance(key, Ed25519PrivateKey):
        raise HubError("publisher keys are Ed25519")
    return key


def load_public_key(pem: bytes) -> Ed25519PublicKey:
    try:
        key = serialization.load_pem_public_key(pem)
    except (ValueError, TypeError):
        raise HubError("not a PEM public key") from None
    if not isinstance(key, Ed25519PublicKey):
        raise HubError("publisher keys are Ed25519")
    return key


def key_id(key: Ed25519PublicKey) -> str:
    raw = key.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return "ed25519:" + hashlib.sha256(raw).hexdigest()[:16]


# -- build --------------------------------------------------------------------------------------


def agent_files(root: Path) -> list[Path]:
    return sorted(
        p
        for p in root.rglob("*")
        if p.is_file()
        and not any(
            part.startswith(".") or part == "__pycache__" for part in p.relative_to(root).parts
        )
    )


# What an archive's file is called when one is written. An archive is read from whatever file
# it is in.
EXTENSION = ".mendari"


def archive_name(agent: Agent) -> str:
    namespace, name = agent.id.split("/")
    return f"{namespace}-{name}-{agent.version}{EXTENSION}"


def refuse_site_cases(files: Mapping[str, bytes]) -> None:
    """A `HubError` when an agent's files (path -> content, as an archive holds them) hold a site's
    cases, as the commands that write them mark them, in any file and however it is laid out
    (`core/site_cases.py`). One line that names the first `MAX_FILES_NAMED` files with how many
    times each is marked, and counts the rest; never a case's id or text. A site's cases stay where
    the site keeps them: whether such an agent may ever be published is not this function's to
    decide, so nothing turns it off."""
    found = sorted(marked_files(files).items())
    if not found:
        return
    named, rest = found[:MAX_FILES_NAMED], found[MAX_FILES_NAMED:]
    where = ", ".join(f"{count} in {_shown(path)}" for path, count in named)
    if rest:
        others = "1 other file" if len(rest) == 1 else f"{len(rest)} other files"
        where += f", and {sum(count for _, count in rest)} more in {others}"
    raise HubError(
        f"the agent holds cases {WRITERS} wrote ({where}): a site's cases, "
        "which are never published. Keep the agent where those cases may be, or take them out "
        "before it is built or pushed."
    )


def _shown(path: str) -> str:
    """A file's path as one line of a message holds it: escaped when a character of it (a
    newline, say) would break the line."""
    return path if path.isprintable() else ascii(path)


def build(agent: Agent, key: Ed25519PrivateKey) -> bytes:
    """The archive's bytes (deterministic: the same agent and key give the same archive). An agent
    that holds a site's cases, or a model built from them, is a `HubError`
    (`refuse_site_cases`), raised on the bytes the archive would hold, before anything is
    signed."""
    files = {f.relative_to(agent.root).as_posix(): f.read_bytes() for f in agent_files(agent.root)}
    refuse_site_cases(files)
    manifest = {
        "format": FORMAT,
        "id": agent.id,
        "version": agent.version,
        "digest": agent.digest,
        "files": [
            {"path": path, "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}
            for path, data in files.items()
        ],
    }
    manifest_bytes = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()
    signature = {
        "algorithm": "Ed25519",
        "key_id": key_id(key.public_key()),
        "signature": base64.b64encode(key.sign(manifest_bytes)).decode(),
    }
    entries = [
        (MANIFEST, manifest_bytes),
        (SIGNATURE, json.dumps(signature, sort_keys=True).encode()),
    ]
    entries += [(f"agent/{path}", data) for path, data in files.items()]
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w", format=tarfile.USTAR_FORMAT) as tar:
        for name, data in entries:
            info = tarfile.TarInfo(name)
            info.size, info.mode, info.mtime = len(data), 0o644, 0
            info.uid = info.gid = 0
            info.uname = info.gname = ""
            tar.addfile(info, io.BytesIO(data))
    out = io.BytesIO()
    with gzip.GzipFile(fileobj=out, mode="wb", mtime=0, compresslevel=9) as gz:
        gz.write(raw.getvalue())
    return out.getvalue()


# -- verify and extract -------------------------------------------------------------------------


def verify(archive: bytes, trusted: Mapping[str, Ed25519PublicKey]) -> Verified:
    """Check an archive completely, in memory; `trusted` maps key ids to public keys."""
    if len(archive) > MAX_ARCHIVE_BYTES:
        raise HubError(f"the archive is larger than {MAX_ARCHIVE_BYTES} bytes")
    members = _read(archive)
    if MANIFEST not in members or SIGNATURE not in members:
        raise HubError("the archive has no manifest or no signature")
    manifest_bytes = members.pop(MANIFEST)
    try:
        signature = json.loads(members.pop(SIGNATURE))
        manifest = json.loads(manifest_bytes)
    except (ValueError, RecursionError):
        raise HubError("the archive's manifest or signature is not JSON") from None
    if not isinstance(signature, dict) or not isinstance(manifest, dict):
        raise HubError("the archive's manifest or signature is not a JSON object")
    if manifest.get("format") != FORMAT:
        raise HubError(f"unknown archive format {manifest.get('format')!r}")
    key = trusted.get(str(signature.get("key_id")))
    if key is None or signature.get("algorithm") != "Ed25519":
        raise HubError(
            f"the archive is signed by a key that is not trusted ({signature.get('key_id')})"
        )
    try:
        key.verify(
            base64.b64decode(str(signature.get("signature", "")), validate=True), manifest_bytes
        )
    except (InvalidSignature, ValueError):
        raise HubError("the archive's signature does not match its manifest") from None
    files = {name.removeprefix("agent/"): data for name, data in members.items()}
    entries = manifest.get("files", [])
    if not isinstance(entries, list) or not all(
        isinstance(entry, dict) and isinstance(entry.get("path"), str) for entry in entries
    ):
        raise HubError("the archive's manifest does not list its files")
    listed = {entry["path"]: entry for entry in entries}
    if len(listed) != len(entries):
        raise HubError("the archive's manifest lists a file more than once")
    if set(files) != set(listed):
        raise HubError("the archive's files are not the files its manifest lists")
    collision = _collision(files)
    if collision is not None:
        raise HubError(collision)
    for path, data in files.items():
        entry = listed[path]
        if (
            entry.get("size") != len(data)
            or entry.get("sha256") != hashlib.sha256(data).hexdigest()
        ):
            raise HubError(f"{path} does not match the manifest")
    digest = hashlib.sha256(archive).hexdigest()
    return Verified(manifest=manifest, files=files, key_id=str(signature["key_id"]), sha256=digest)


def extract(verified: Verified, dest: Path, *, origin: Origin) -> Agent:
    """Write a verified archive's agent to `dest` and load it as `origin` (required, so every
    caller chooses the engine it is checked on: `hub` for a registry's publish, a pull and
    `mendari archive verify`); its digest, id and version must be the ones the signed manifest
    names."""
    dest.mkdir(parents=True, exist_ok=True)
    root = dest.resolve()
    targets = {path: (root / path).resolve() for path in verified.files}
    for path, target in targets.items():
        if target == root or not target.is_relative_to(root):
            raise HubError(f"{path}: not a path inside the agent")
    for path, data in verified.files.items():
        target = targets[path]
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        except OSError as error:  # a file where a directory goes, a full disk, …
            raise HubError(f"{path}: cannot be written ({type(error).__name__})") from None
    agent = load_agent(dest, origin=origin)
    expected = (
        verified.manifest.get("id"),
        verified.manifest.get("version"),
        verified.manifest.get("digest"),
    )
    if (agent.id, agent.version, agent.digest) != expected:
        raise HubError("the extracted agent is not the agent the manifest names")
    return agent


class _Unpacked(io.RawIOBase):
    """The archive's gzip, decompressed as it is read and never past `limit` bytes."""

    def __init__(self, archive: bytes, limit: int):
        self._gzip = gzip.GzipFile(fileobj=io.BytesIO(archive), mode="rb")
        self._limit, self._read = limit, 0

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any) -> int:
        size = min(len(buffer), _CHUNK, self._limit - self._read + 1)
        data = self._gzip.read(size)
        self._read += len(data)
        if self._read > self._limit:
            raise HubError("the archive expands beyond the size cap")
        buffer[: len(data)] = data
        return len(data)


def files_in(archive: bytes) -> dict[str, bytes]:
    """An archive's agent files (path -> content), read as `verify` reads them, within the same
    limits, without checking its signature: what `RegistryStore.verify` counts of an archive it
    holds already (ADR-0034), whatever key signed it since. A `HubError` for bytes that are no
    archive."""
    prefix = "agent/"
    return {
        name.removeprefix(prefix): data
        for name, data in _read(archive).items()
        if name.startswith(prefix)
    }


def named(archive: bytes) -> tuple[str, str]:
    """The agent id and version an archive's manifest names, read as `verify` reads it, within
    the same limits, without checking its signature: what `RegistryStore.purge_archives` keys
    an archive it holds already by (the one version row that can name it, `verify` tying the
    archive to that id and version). A `HubError` for bytes that are no archive, or a manifest
    that names no agent and version."""
    manifest_bytes = _read(archive).get(MANIFEST)
    try:
        manifest = None if manifest_bytes is None else json.loads(manifest_bytes)
    except (ValueError, RecursionError):
        manifest = None
    if not isinstance(manifest, dict):
        raise HubError("the archive has no manifest")
    agent_id, version = manifest.get("id"), manifest.get("version")
    if not isinstance(agent_id, str) or not isinstance(version, str):
        raise HubError("the archive's manifest names no agent and version")
    return agent_id, version


def _read(archive: bytes) -> dict[str, bytes]:
    limit = min(MAX_UNPACKED_BYTES, max(EXPANSION_FLOOR, MAX_EXPANSION * len(archive)))
    members: dict[str, bytes] = {}
    total = 0
    try:
        # A stream ("r|"): the tar is read once, front to back, as the gzip expands.
        with tarfile.open(fileobj=_Unpacked(archive, limit), mode="r|") as tar:
            for info in tar:
                if len(members) >= MAX_FILES:
                    raise HubError(f"the archive has more than {MAX_FILES} files")
                if not info.isreg() or _sparse(info):
                    raise HubError(f"{info.name}: only regular files are allowed")
                _check_name(info.name)
                if info.size > MAX_FILE_BYTES:
                    raise HubError(f"{info.name} is larger than {MAX_FILE_BYTES} bytes")
                total += info.size  # its data is still to come through the stream: refused now
                if total > limit:
                    raise HubError("the archive expands beyond the size cap")
                if info.name in members:
                    raise HubError(f"{info.name} appears twice")
                handle = tar.extractfile(info)
                members[info.name] = handle.read() if handle else b""
    except tarfile.TarError:
        raise HubError("the archive is not a valid tar") from None
    except (OSError, EOFError, zlib.error):
        raise HubError("the archive is not gzip") from None
    return members


def _collision(paths: Iterable[str]) -> str | None:
    """Two names that are one file on a case-insensitive or normalizing filesystem (macOS,
    Windows): equal once case-folded and NFC-normalized, or a file whose folded name is a
    folded directory of another file (`A` and `a/x.yaml`). Extracted, the last would overwrite
    the first, or the write would fail; a Linux registry accepts both."""
    files: dict[str, str] = {}
    for path in sorted(paths):
        folded = _folded(path)
        if folded in files:
            return f"{files[folded]} and {path} are one file {_FOLDED}"
        files[folded] = path
    for path in sorted(paths):
        parts = _folded(path).split("/")
        for depth in range(1, len(parts)):
            directory = "/".join(parts[:depth])
            if directory in files:
                return f"{files[directory]} is a file and a directory of {path} {_FOLDED}"
    return None


_FOLDED = "where case and Unicode normalization are not significant (macOS, Windows)"


def _folded(path: str) -> str:
    return unicodedata.normalize("NFC", unicodedata.normalize("NFC", path).casefold())


def _sparse(info: tarfile.TarInfo) -> bool:
    """A sparse member declares a size it does not hold (holes read as zeros)."""
    return (
        info.issparse()
        or info.type == tarfile.GNUTYPE_SPARSE
        or any(key.startswith("GNU.sparse.") for key in info.pax_headers)
    )


def _check_name(name: str) -> None:
    """`agent/` and then plain path segments. The raw name is split: a path library would read
    `agent//etc/x` as `agent/etc/x`, which `verify` then turns into `/etc/x`."""
    if name in (MANIFEST, SIGNATURE):
        return
    parts = name.split("/")
    if (
        parts[0] != "agent"
        or len(parts) < 2
        or "\\" in name
        or any(part == "" or part.startswith(".") for part in parts)
    ):
        raise HubError(f"{name}: not a path inside the agent")
