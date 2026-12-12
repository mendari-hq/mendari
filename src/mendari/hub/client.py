# SPDX-License-Identifier: Apache-2.0
"""The Hub client: log in, push, pull, search.

`pull` never uses an agent it has not verified:
1. the archive's SHA-256 is the one the registry recorded;
2. every file matches the signed manifest;
3. the signature is by a key of the agent's namespace;
4. the extracted agent loads with the signed digest, as one from a registry: on the bounded
   engine (RE2, the caps, the input limits and a CPU budget per decision) unless it is a copy of
   a bundled agent of this release (ADR-0009). An agent that does not load there is not cached.

Nothing the registry answers chooses where an agent is written: the namespace, name and version
must be an agent id and a semantic version before any cache path is built, the path must stay
inside the cache, and the signed manifest must name that id and version. A compromised registry
can refuse service, never delete or write outside the cache.

Every pull and fetch from a logged registry also checks section 10.6 of the log specification
(`hub/pull_log.py`). Even a cache hit uses the original archive and a locally computed digest.
A withdrawal refuses that version. A pull also marks this registry's cached copy recalled
or removes it on a confirmed deletion. The last head, introductions, authenticated withdrawals
and any evidence of a fork are pinned under `@log`. Only a registry with no trusted log
and explicit 404 answers on both log keys and head gets the legacy path with a warning.

A recalled version (a signed `mendari.yank/1` record, `hub/yank.py`) is never the latest. For
a legacy registry an exact version still pulls. `recall_of` shows the record and whether the
signature holds with a key this machine pinned (the namespace's, or the registry's own, pinned
on first use like them). A record that does not verify is still a recall: it only stops
automation, the safe direction.

A registry with a signing key counter-signs each version it accepts (a signed
`mendari.registry-acceptance/1` record, `hub/acceptance.py`), and `pull` checks it before the
archive is fetched. The registry's key is trusted when it is one shipped with this package
(`registry_keys.json`) or the one pinned for that registry on first use. Then a version whose
record is missing, does not verify, or names another agent, version, digest, archive or publisher
key is refused, and nothing is cached; so is a registry that published a key before and now
publishes none, or another. A registry that has never published a key (a local one) is pulled
from without that check, and the marker beside the agent records `accepted: null`; unless
`MENDARI_REGISTRY_COUNTERSIGNATURE` is `required` (every pull is counter-signed by a shipped or
pinned key) or `shipped` (by a shipped key only: nothing is trusted on first use).

Namespace keys are pinned on first use (per registry). An agent signed by a key that isn't pinned
is refused, unless the user accepts the new key, the way SSH treats a changed host key. A key the
registry lists as revoked (`revoked_at`) is trusted only for what was signed before then: a
version the registry received before (its `published_at`), or a recall whose signed time is
before; anything later, or with no time, is refused. The registry itself does the same: it takes
nothing from a revoked key and still verifies what the key signed before (ADR-0020).

Pulled agents are cached under `~/.cache/mendari/agents/<namespace>/<name>/<version>`, which is
on the agent search path, so `mendari test`, `Decision.from_hub` and the server find them like
any local agent. Credentials and pinned keys live in `~/.config/mendari` (files mode 0600,
written whole and moved in). Pins are filed per registry address, scheme and host in lower
case and without the default port; a pin file that is there and cannot be read is refused,
never read as empty.
`MENDARI_CONFIG_DIR` and `MENDARI_CACHE_DIR` move them.

A server that adds an agent for an organization from its console (`server/hub_routes.py`) has no
cache to keep: `fetch` makes the same checks as `pull`, by the same code, and hands back the
verified archive and the record of where it came from (`origin_record`), for the organization's
agent store to keep in the database. Its keys are pinned there too, per organization, not in
this machine's file (`pinned_in`), so they outlive the machine.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Any, Protocol

import httpx
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from mendari.core import clock, failpoints
from mendari.core.agent import Agent, load_agent
from mendari.core.https_only import is_https_or_local
from mendari.core.origin import MARKER, ORIGIN_FORMAT, pulled_record
from mendari.core.spec import MAX_VERSION_CHARS, is_agent_id, is_version
from mendari.errors import HubError, MendariError, Unavailable
from mendari.hub import acceptance, archive, pull_log
from mendari.retrying import READ_WITHIN, TRIES, Retrying, read_within

TIMEOUT = 60.0
# A version listing (including its cards) and a namespace are read before any archive.
MAX_LISTING_BYTES = 16 * 1024 * 1024
# httpx's timeout bounds each read of an answer, never the whole: an archive's read is held to
# the client's timeout and the time the largest archive (`archive.MAX_ARCHIVE_BYTES`) takes at
# this rate (256 KiB/s, 2 Mbit/s: a slow link, not a working registry's), 460 s at the defaults,
# so a registry that sends a byte a little inside each read's timeout cannot hold a pull for hours.
ARCHIVE_FLOOR_BYTES_PER_S = 256 * 1024
# What a pull asks of the registry's counter-signature (LP-19i): `optional` (unless set) pulls
# from a registry that has never shown this machine a key; `required` refuses one, so every
# pull is counter-signed by a shipped or pinned key; `shipped` also refuses a key that is not
# one shipped with this package, so a first contact trusts nothing it is merely shown.
COUNTERSIGNATURE_ENV = "MENDARI_REGISTRY_COUNTERSIGNATURE"
COUNTERSIGNATURE_MODES = ("optional", "required", "shipped")


def countersignature_mode() -> str:
    mode = os.environ.get(COUNTERSIGNATURE_ENV, "").strip().lower() or "optional"
    if mode not in COUNTERSIGNATURE_MODES:
        raise HubError(f"{COUNTERSIGNATURE_ENV} is one of {', '.join(COUNTERSIGNATURE_MODES)}")
    return mode


def config_dir() -> Path:
    return Path(os.environ.get("MENDARI_CONFIG_DIR") or Path.home() / ".config" / "mendari")


def cache_dir() -> Path:
    return Path(os.environ.get("MENDARI_CACHE_DIR") or Path.home() / ".cache" / "mendari")


def agents_cache() -> Path:
    """The registry cache: where `pull` writes an agent, `<namespace>/<name>/<version>`."""
    return cache_dir() / "agents"


def _read(path: Path) -> dict[str, Any]:
    try:
        data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
        return data
    except (OSError, ValueError):
        return {}


def _write_private(path: Path, data: dict[str, Any]) -> None:
    """Written whole beside the file (mode 0600), then moved in: a reader never finds half a
    file, and a write that is cut short leaves the old one."""
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, staged = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")  # 0600
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(staged, 0o600)
        os.replace(staged, path)
    except BaseException:
        Path(staged).unlink(missing_ok=True)
        raise


def _pins_path() -> Path:
    return config_dir() / "trusted_keys.json"


def _pin_checkpoint(path: Path, registry: str) -> Path:
    """One companion per normalized registry, separate from the replaceable pin file."""
    name = hashlib.sha256(registry.encode()).hexdigest()
    return path.with_name(f"registry-log-{name}.json")


def _sync_directory(descriptor: int) -> None:
    if sys.platform != "win32":
        os.fsync(descriptor)


def _save_synced(path: Path, data: dict[str, Any], directory: int) -> None:
    _write_private(path, data)
    _sync_directory(directory)


class Pins(Protocol):
    """Where pinned keys are kept, when it is not this machine's file: every registry's pins,
    by address. Compare and change only the pins a step used, including the absence of a
    pin (None). `where` tells a person where to find them after a refusal."""

    where: str

    def read(self) -> dict[str, Any]: ...

    def compare_and_set(
        self, registry: str, expected: Mapping[str, Any], changes: Mapping[str, Any]
    ) -> bool: ...


_PINS: ContextVar[Pins | None] = ContextVar("mendari_hub_pins", default=None)


@contextmanager
def pinned_in(pins: Pins) -> Iterator[None]:
    """Within this block, keys are pinned in `pins` and read from there, never this machine's
    file: a server pins for one organization in its database (`core/agent_store.py`), so a pin
    outlives the machine and one organization's is never another's."""
    token = _PINS.set(pins)
    try:
        yield
    finally:
        _PINS.reset(token)


def pinned_keys(pins: Pins, registry: str, namespace: str) -> list[str]:
    """The key ids `pins` holds for a namespace of a registry, sorted: what a changed key is
    refused against, for a refusal to show beside the new one."""
    held = _pins_of(pins.read(), registry).get(namespace, [])
    return sorted(str(key) for key in held) if isinstance(held, list) else []


def _pins_where() -> str:
    held = _PINS.get()
    return str(_pins_path()) if held is None else held.where


_PIN_WAIT_S = 10.0


@contextmanager
def _pin_lock(path: Path) -> Iterator[int]:
    """Lock a stable inode, never the file replaced at each write. No HTTP inside."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if sys.platform == "win32":
        descriptor = os.open(path.with_suffix(".lock"), os.O_RDWR | os.O_CREAT, 0o600)
    else:
        descriptor = os.open(path.parent, os.O_RDONLY)
    with _locked(descriptor, "registry pin state"):
        yield descriptor


@contextmanager
def _cache_lock(target: Path) -> Iterator[None]:
    """One stable file per coordinate, shared by all registries. Never lock the directory:
    it can also be the pin directory. Only the final pin comparison nests inside this lock,
    never the reverse. Keep the full version, including its last dot and suffix."""
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        path = target.with_name(f".{target.name}.lock")
        if path.is_symlink():
            raise HubError("the registry cache entry cannot be locked through a link")
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(path, flags, 0o600)
        with _locked(descriptor, "registry cache entry"):
            # Versions are case-sensitive even on a volume where both spellings
            # open the same directory and the same lock. Compare the stored name
            # under that lock before a hit, replacement, withdrawal or removal.
            if target.exists() or target.is_symlink():
                with os.scandir(target.parent) as entries:
                    exact = any(
                        entry.name == target.name and not entry.is_symlink() for entry in entries
                    )
                if not exact:
                    raise HubError("the cached directory belongs to another version")
            yield
    except OSError:
        raise HubError(
            f"the registry cache entry at {target} cannot be locked or updated"
        ) from None


@contextmanager
def _locked(descriptor: int, what: str) -> Iterator[None]:
    """Take an exclusive lock on a fresh descriptor, released by closing it on every exit."""
    try:
        until = clock.monotonic() + _PIN_WAIT_S
        while True:
            try:
                if sys.platform == "win32":
                    import msvcrt

                    msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except (BlockingIOError, PermissionError):
                if clock.monotonic() >= until:
                    raise HubError(f"{what} is locked") from None
                clock.sleep(0.01)
        yield
    finally:
        os.close(descriptor)


def _witness(path: Path) -> dict[str, Any] | None:
    try:
        with path.open("rb") as stream:
            size = os.fstat(stream.fileno()).st_size
            if size > _OFFLINE_PIN_BYTES:
                raise ValueError
            data = stream.read(size + 1)
            if len(data) != size:
                raise ValueError
        saved = json.loads(data.decode(), object_pairs_hook=pull_log.unique_members)
        if not isinstance(saved, dict):
            raise ValueError
        return saved
    except FileNotFoundError:
        return None
    except (ValueError, OSError, RecursionError):
        raise HubError("the registry log's pinned state cannot be read") from None


def _checked_pins(path: Path, address: str, directory: int) -> dict[str, Any]:
    """Called with the pin lock. Complete only an interrupted update for this registry."""
    pins = _machine_pins(path)
    mine = _pins_of(pins, address)
    marker = _pin_checkpoint(path, address)
    pending = pull_log.recover(address, mine, _witness(marker), locked=True)
    if pending is not None:
        if mine.get(pull_log.PIN) != pending:
            pins[address] = {**mine, pull_log.PIN: pending}
            _save_synced(path, pins, directory)
        _save_synced(marker, pull_log.checkpoint(address, pending), directory)
    return pins


def _pull_pins(url: str) -> dict[str, Any]:
    if _PINS.get() is not None:
        return _pins_of(_read_pins(), url)
    path, address = _pins_path(), _pin_url(url)
    try:
        with _pin_lock(path) as directory:
            return _pins_of(_checked_pins(path, address, directory), address)
    except OSError:
        raise HubError(f"the pinned keys in {path} cannot be locked or saved") from None


def _compare_pins(url: str, expected: Mapping[str, Any], changes: Mapping[str, Any]) -> bool:
    """A durable comparison even without a write. Never replace another writer's pins
    with a snapshot read before a network request, for this registry or any other."""
    assert changes.keys() <= expected.keys()
    address = _pin_url(url)
    held = _PINS.get()
    if held is not None:
        return held.compare_and_set(address, expected, changes)
    path = _pins_path()
    try:
        with _pin_lock(path) as directory:
            pins = _checked_pins(path, address, directory)
            mine = _pins_of(pins, url)
            if any(mine.get(name) != value for name, value in expected.items()):
                return False
            if any(mine.get(name) != value for name, value in changes.items()):
                pins[address] = {**mine, **changes}
                if isinstance(changes, pull_log.LogChange):
                    marker = _pin_checkpoint(path, address)
                    intent = pull_log.prepared(address, mine.get(pull_log.PIN), changes)
                    _save_synced(marker, intent, directory)
                    _save_synced(path, pins, directory)
                    _save_synced(
                        marker, pull_log.checkpoint(address, changes[pull_log.PIN]), directory
                    )
                else:
                    if pull_log.PIN in changes:
                        raise HubError("the registry log requires a verified pin update")
                    _save_synced(path, pins, directory)
            return True
    except OSError:
        raise HubError(f"the pinned keys in {path} cannot be locked or saved") from None


def _pin(url: str, name: str, previous: Any, value: Any) -> None:
    if not _compare_pins(url, {name: previous}, {name: value}):
        raise HubError("the registry's pinned keys changed during verification, please try again")


def _read_pins() -> dict[str, Any]:
    """The pinned keys (`trusted_keys.json`, or where `pinned_in` says): nothing when the file
    is not there, and refused when it is there and cannot be read as one. A pin file read as
    empty would make this machine trust, as on first use, whatever a registry shows next."""
    held = _PINS.get()
    if held is not None:
        return held.read()
    return _machine_pins(_pins_path())


def _machine_pins(path: Path, limit: int = -1) -> dict[str, Any]:
    """Read exactly this machine file, even inside another caller's `pinned_in`."""
    try:
        with path.open("rb") as source:
            size = os.fstat(source.fileno()).st_size
            if 0 <= limit < size:
                raise HubError("the registry pin file is too large to check offline")
            data = source.read(size + 1)
            text = data.decode("utf-8") if len(data) == size else ""
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeDecodeError):
        text = ""
    try:
        pins = json.loads(text, object_pairs_hook=pull_log.unique_members)
    except (ValueError, RecursionError):
        pins = None
    if not isinstance(pins, dict) or not all(isinstance(held, dict) for held in pins.values()):
        raise HubError(
            f"the pinned keys in {path} cannot be read. Restore the file and its matching "
            "registry log checkpoints from a trusted backup. Do not remove it to reset trust"
        )
    return pins


def _pin_url(url: str) -> str:
    """A registry's address as its pins are filed: scheme and host in lower case, without the
    scheme's default port or a trailing slash, so one registry has one set of pins however its
    address is typed."""
    from urllib.parse import urlsplit, urlunsplit

    parts = urlsplit(url)
    scheme, host = parts.scheme.lower(), (parts.hostname or "").lower()
    try:
        port = parts.port
    except ValueError:
        return url
    if ":" in host:
        host = f"[{host}]"
    if port is not None and port != {"https": 443, "http": 80}.get(scheme):
        host = f"{host}:{port}"
    return urlunsplit((scheme, host, parts.path.rstrip("/"), "", ""))


def _pins_of(pins: dict[str, Any], url: str) -> dict[str, Any]:
    """This registry's pins, filed under its address (`_pin_url`)."""
    mine = dict(pins.get(_pin_url(url), {}))
    if _REGISTRY_PIN in mine and not isinstance(mine[_REGISTRY_PIN], str):
        raise HubError("the registry's pinned key cannot be read")
    return mine


def _same_registry(source: object, current: object) -> bool:
    return (
        isinstance(source, str)
        and isinstance(current, str)
        and is_https_or_local(source)
        and is_https_or_local(current)
        and _pin_url(source) == _pin_url(current)
    )


def refreshed_origin(
    original: dict[str, Any], marker: Mapping[str, Any], digest: str
) -> dict[str, Any]:
    """Never adopt another build's provenance, even at the same cache coordinate."""
    if (
        _same_registry(original.get("registry"), marker.get("registry"))
        and original.get("digest") == marker.get("digest") == digest
        and original.get("archive_sha256") == marker.get("archive_sha256")
        and original.get("key_id") == marker.get("key_id")
        and original.get("log_root") in (None, marker.get("log_root"))
    ):
        if isinstance(marker.get("yank"), Mapping):
            original["yank"] = marker["yank"]
        if marker.get("accepted") is True:
            original["accepted"] = True
    return original


# The pin file and its separate per-registry checkpoint. Atomic replacement
# of either invalidates the cached verdict across processes.
_OFFLINE_PIN_BYTES = 64 * 1024 * 1024


def _identity(path: Path) -> tuple[int, ...]:
    try:
        info = path.stat()
    except FileNotFoundError:
        return ()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


@lru_cache(maxsize=128)
def _machine_withdrawn(
    path: Path,
    registry: str,
    subject: str,
    root: str | None,
    identity: tuple[int, ...],
    checkpoint_identity: tuple[int, ...],
) -> bool:
    marker = _pin_checkpoint(path, registry)
    pins = _pins_of(_machine_pins(path, _OFFLINE_PIN_BYTES), registry)
    witness = _witness(marker)
    if identity != _identity(path) or checkpoint_identity != _identity(marker):
        raise HubError("the registry pin changed during the check")
    pull_log.recover(registry, pins, witness, locked=False)
    return pull_log.withdrawn(pins.get(pull_log.PIN), subject, root)


def withdrawn(agent: Agent, origin: Mapping[str, Any]) -> bool:
    """Read the pin bound at load, never the current request's or a replacement's.
    No cache lock, directory walk or network lookup is needed for a decision."""
    if agent.cache_pins is None and agent.registry_withdrawn is None:
        return False  # a caller-supplied agent, outside the cache and the store
    registry, root = origin.get("registry"), origin.get("log_root")
    if (
        not isinstance(registry, str)
        or not is_https_or_local(registry)
        or origin.get("digest", agent.digest) != agent.digest
        or (root is not None and not isinstance(root, str))
    ):
        raise HubError("the agent's registry or digest cannot be verified")
    try:
        address = _pin_url(registry)
        if agent.registry_withdrawn is not None:
            return agent.registry_withdrawn(address, agent.ref)
        path = agent.cache_pins
        assert path is not None
        return _machine_withdrawn(
            path,
            address,
            agent.ref,
            root,
            _identity(path),
            _identity(_pin_checkpoint(path, address)),
        )
    except (OSError, ValueError):
        raise HubError("the registry withdrawal state cannot be read") from None


def login(url: str, token: str | None) -> dict[str, Any]:
    """Check the registry answers, then remember it (and the token) as the default."""
    url = url.rstrip("/")
    with RegistryClient(url) as registry:
        health = registry.health()
    credentials = _read(config_dir() / "credentials.json")
    credentials.setdefault("registries", {})[url] = {"token": token} if token else {}
    credentials["default"] = url
    _write_private(config_dir() / "credentials.json", credentials)
    return health


def default_registry() -> tuple[str, str | None]:
    """The registry to use (MENDARI_REGISTRY_URL, else the one logged into) and its token."""
    credentials = _read(config_dir() / "credentials.json")
    configured = os.environ.get("MENDARI_REGISTRY_URL", "").strip().rstrip("/")
    url = configured or credentials.get("default")
    if not url:
        raise HubError("no registry: `mendari login --registry URL` or MENDARI_REGISTRY_URL")
    saved = credentials.get("registries", {}).get(url, {})
    token = os.environ.get("MENDARI_REGISTRY_TOKEN") or saved.get("token")
    return str(url), token


class _Watched(httpx.BaseTransport):
    """`transport` (by default httpx's own), with the fail points of one attempt of a request to
    a registry around it (`upstream.registry.*`): inside the retries, so a failure planted
    there is what the same failure from the network is."""

    def __init__(self, transport: httpx.BaseTransport | None = None):
        self._transport = transport if transport is not None else httpx.HTTPTransport()

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        try:
            if failpoints.ENABLED:
                failpoints.hit("upstream.registry.before")
            response = self._transport.handle_request(request)
            if failpoints.ENABLED:
                failpoints.hit("upstream.registry.after")
        except httpx.TransportError:
            request.extensions[LOST] = True  # a try whose answer never came: it may be done
            raise
        return response

    def close(self) -> None:
        self._transport.close()


# Set on a request one of whose tries got no answer (`_Watched`): a refusal of a later try may
# be the registry refusing a write its lost try already did.
LOST = "mendari.answer_lost"
# A write not asked again after a lost answer: a ticket's one-time secret comes back in its
# first answer only, which no resend can give again.
_ONCE = ("/v1/tickets",)


def _registry_write(request: httpx.Request) -> bool:
    """Whether a write to a registry is given an idempotency key, and so asked again after a
    lost answer: each of its API's (`/v1/`) but a ticket's (`_ONCE`). The registry's routes key
    themselves (`server/idempotency.py`, `natural`): it does not replay a resend, it refuses it
    (a signed record's nonce, seen), so a refusal after a lost answer may mean the write was
    done (`RegistryClient._json`)."""
    path = request.url.path
    return "/v1/" in path and not path.endswith(_ONCE)


class _NoLatest(HubError):
    """An existing agent has no available version. Its signed list can still advance."""


class PublisherKeyChanged(HubError):
    """A locally detected change. Remote error text can never request key acceptance."""

    def __init__(self, namespace: str, key_id: str) -> None:
        self.key_id = key_id
        super().__init__(
            f"{namespace} is signed by {key_id}, which this machine has not seen before; "
            "if the publisher rotated their key, pull again with --accept-new-key"
        )


class RegistryClient:
    def __init__(
        self,
        url: str,
        token: str | None = None,
        transport: httpx.BaseTransport | None = None,
        *,
        timeout: float = TIMEOUT,
        pull_deadline: float | None = None,
    ):
        self.url = url.rstrip("/")
        self._timeout = timeout
        self._pull_deadline = pull_deadline
        if not is_https_or_local(self.url):
            # Before any request: a token is never sent in clear, nor to an address that
            # carries credentials of its own.
            raise HubError(
                "a registry is reached over https (http only on this machine, and no user or "
                "password in the address): `mendari login --registry https://...` or "
                "MENDARI_REGISTRY_URL"
            )
        headers = {"authorization": f"Bearer {token}"} if token else {}
        # A registry too busy now (ADR-0029: a 503 with a Retry-After) is asked again. Each write
        # but a ticket's carries an idempotency key (ADR-0037, section 7), so one whose answer
        # was lost is asked again too: the registry keys each of its writes on what it carries
        # (a signed record's nonce, an archive's digest), and does not replay a resend yet: it
        # refuses it, never doing it twice. A refusal after a lost answer therefore says the
        # write may already be done (`_json`).
        # Every answer read within the timeout in all, not each read (an archive within its own
        # bound, `archive`).
        # All reads of a reserved pull share one budget. A transport sleep and
        # a fresh read timeout could outlast the lease, so leave recovery of
        # a refused read to a new attempt of the same keyed operation.
        tries = TRIES if pull_deadline is None else 1
        self._http = read_within(
            httpx.Client(
                base_url=self.url,
                headers=headers,
                timeout=timeout,
                follow_redirects=False,
                transport=Retrying(_Watched(transport), keys=_registry_write, tries=tries),
            ),
            timeout,
            clock.monotonic,
        )

    def __enter__(self) -> RegistryClient:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def close(self) -> None:
        self._http.close()

    def _get(self, path: str, **params: Any) -> Any:
        response = self._http.get(
            path, params={k: v for k, v in params.items() if v not in (None, "")}
        )
        return self._json(response)

    def _bounded(
        self,
        path: str,
        cap: int,
        what: str,
        *,
        params: Mapping[str, str | int] | None = None,
        bound_s: float | None = None,
    ) -> httpx.Response:
        """Read a pull's inputs within a byte cap and a total time bound. Request identity
        encoding so no decompressor can allocate an unbounded chunk before the cap is tested.
        An error from a log route is identified by its status alone, its body never read."""
        limit = self._timeout if bound_s is None else bound_s
        now = clock.monotonic()
        if self._pull_deadline is not None:
            limit = min(limit, self._pull_deadline - now)
            if limit <= 0:
                raise httpx.ReadTimeout("the registry pull timed out")
        deadline = now + limit
        with self._http.stream(
            "GET",
            path,
            params=params,
            headers={"accept-encoding": "identity"},
            extensions={READ_WITHIN: limit},
        ) as response:
            status = response.status_code
            if clock.monotonic() > deadline:
                raise HubError(f"the registry's {what} took longer than {limit:g} s")
            if what == "log" and status != 200:
                return httpx.Response(status, request=response.request)
            if response.headers.get("content-encoding", "identity").lower() != "identity":
                raise HubError(f"the registry's {what} has an unexpected content encoding")
            data = bytearray()
            for chunk in response.iter_bytes():
                if len(data) + len(chunk) > cap:
                    raise HubError(f"the registry's {what} is larger than {cap} bytes (too_large)")
                if clock.monotonic() > deadline:
                    raise HubError(f"the registry's {what} took longer than {limit:g} s")
                data += chunk
            return httpx.Response(status, content=bytes(data), request=response.request)

    def _listing(self, path: str, *, missing: bool = False) -> dict[str, Any]:
        response = self._bounded(path, MAX_LISTING_BYTES, "listing")
        if missing and response.status_code == 404:
            return {}
        value = self._json(response)
        if response.status_code != 200 or not isinstance(value, dict) or not value:
            raise HubError("the registry's listing is not a JSON object with fields")
        return value

    def log_read(self, route: str, cap: int, **params: str | int) -> tuple[int, bytes]:
        """A log route's status and original JSON bytes. Never relay response text."""
        try:
            response = self._bounded(f"/v1/log/{route}", cap, "log", params=params)
        except httpx.TimeoutException:
            raise HubError("registry log refused: too_slow") from None
        except httpx.HTTPError:
            raise HubError("the registry's log could not be read") from None
        return response.status_code, response.content

    def _json(self, response: httpx.Response) -> Any:
        if response.status_code >= 400:
            try:
                body = response.json()
            except (ValueError, RecursionError):
                body = None
            # A proxy's or a hostile registry's error page need not be an object.
            detail = body.get("detail") if isinstance(body, dict) else None
            status = response.status_code
            message = f"the registry answered HTTP {status}" + (f": {detail}" if detail else "")
            if response.request.extensions.get(LOST):
                message += (
                    "; an earlier try's answer was lost, so this may already be done: check "
                    "the registry before trying again"
                )
            raise HubError(message, status if status in (404, 409, 410) else 422)
        try:
            return response.json(object_pairs_hook=pull_log.unique_members)
        except (ValueError, RecursionError):  # a captive portal or a proxy's page
            raise HubError(
                f"the registry at {_shown_url(self.url)} answered with something that is not "
                "JSON: check the registry's address"
            ) from None

    def health(self) -> dict[str, Any]:
        try:
            return dict(self._get("/v1/health"))
        except httpx.HTTPError as error:
            raise HubError(
                f"could not reach the registry at {self.url} ({type(error).__name__})"
            ) from None

    def namespace(self, namespace: str) -> dict[str, Any]:
        return self._listing(f"/v1/namespaces/{namespace}")

    def agent(self, namespace: str, name: str) -> dict[str, Any]:
        """An agent as the registry lists it: its versions, the recalled ones apart, and its
        newest version that is not recalled (`latest`, null when every version is)."""
        return self._listing(f"/v1/agents/{namespace}/{name}")

    def version(self, namespace: str, name: str, version: str | None = None) -> dict[str, Any]:
        if version:
            return self._listing(f"/v1/agents/{namespace}/{name}/{version}")
        latest = self.agent(namespace, name).get("latest")
        if not isinstance(latest, dict):
            raise _NoLatest(
                f"every version of {namespace}/{name} is recalled: pull an exact version to "
                "read why",
                404,
            )
        return dict(latest)

    def registry_key(self) -> dict[str, Any] | None:
        """The registry's own public key (which signs the recalls it makes), or None."""
        return self._listing("/v1/registry-key", missing=True) or None

    def yank(
        self,
        namespace: str,
        name: str,
        version: str,
        *,
        reason: str,
        severity: str,
        key: Ed25519PrivateKey,
    ) -> dict[str, Any]:
        """Recall a version this namespace published, signed with one of its keys."""
        from mendari.hub import yank

        meta = self.version(namespace, name, version)
        record = yank.sign(
            agent=f"{namespace}/{name}",
            version=version,
            digest=str(meta["digest"]),
            archive_sha256=str(meta["archive_sha256"]),
            reason=reason,
            severity=severity,
            signer="publisher",
            key=key,
            key_id=archive.key_id(key.public_key()),
        )
        response = self._http.post(
            f"/v1/agents/{namespace}/{name}/{version}/yank", json={"record": record}
        )
        return dict(self._json(response))

    def archive(self, namespace: str, name: str, version: str) -> bytes:
        """The archive's bytes, read as they come and refused past `archive.MAX_ARCHIVE_BYTES`
        (what `archive.verify` takes) or once the whole read has taken longer than the client's
        timeout and that size at `ARCHIVE_FLOOR_BYTES_PER_S`: a registry cannot make a pull hold
        more in memory, nor hold it for longer by sending a byte at a time."""
        path = f"/v1/agents/{namespace}/{name}/{version}/archive"
        bound_s = self._timeout + archive.MAX_ARCHIVE_BYTES / ARCHIVE_FLOOR_BYTES_PER_S
        response = self._bounded(path, archive.MAX_ARCHIVE_BYTES, "archive", bound_s=bound_s)
        if response.status_code != 200:
            self._json(response)
            raise HubError(f"the registry answered HTTP {response.status_code}")
        return response.content

    def search(self, **filters: Any) -> list[dict[str, Any]]:
        return list(self._get("/v1/search", **filters))

    def submit(self, submission: Mapping[str, Any], secret: str) -> dict[str, Any]:
        """Send a signed `mendari.site-submission/1` (LP-22f) with its ticket's one-time secret
        as the bearer credential (never a publisher token)."""
        from pydantic import ValidationError

        from mendari.hub.site_reports import Submission

        try:  # the path is built from it: only a submission's own agent id and version
            agent = Submission.model_validate(dict(submission)).report.agent
        except ValidationError:
            raise MendariError("not a signed site submission (mendari eval --share-out)") from None
        namespace, name = agent.id.split("/")
        path = f"/v1/agents/{namespace}/{name}/{agent.version}/reports"
        response = self._http.post(
            path, json=dict(submission), headers={"authorization": f"Bearer {secret}"}
        )
        return dict(self._json(response))

    def request_ticket(self, record: Mapping[str, Any]) -> dict[str, Any]:
        """Send a signed `mendari.site-ticket-request/1` (LP-22e): the ticket and its one-time
        submission secret come back."""
        return dict(self._json(self._http.post("/v1/tickets", json={"record": dict(record)})))

    def add_key(self, namespace: str, public_pem: bytes) -> str:
        body = {"public_pem": public_pem.decode()}
        response = self._http.post(f"/v1/namespaces/{namespace}/keys", json=body)
        return str(self._json(response)["key_id"])

    def publish_evaluation(self, record: Mapping[str, Any]) -> dict[str, Any]:
        """Send a signed publisher evaluation (ADR-0020: `mendari push --evaluate`, `mendari
        eval --publish`) with this namespace's publisher token: the registry's answer names its
        id and whether it re-ran it."""
        from mendari.hub.evaluations import parse

        agent = parse(record).agent  # the path is built from it: only the record's own agent
        namespace, name = agent.id.split("/")
        response = self._http.post(
            f"/v1/agents/{namespace}/{name}/{agent.version}/evaluations", json=dict(record)
        )
        return dict(self._json(response))

    def evaluations(self, namespace: str, name: str, version: str) -> dict[str, Any]:
        """A version's live publisher evaluations, with the registry's figures."""
        return dict(self._get(f"/v1/agents/{namespace}/{name}/{version}/evaluations"))

    def evaluation_record(
        self, namespace: str, name: str, version: str, evaluation_id: str
    ) -> dict[str, Any]:
        """One publisher evaluation as the registry stores it: the signed record, to check
        against the namespace's key (`evaluations.signature_holds`)."""
        if not is_agent_id(f"{namespace}/{name}") or not is_version(version):
            raise HubError(f"{namespace}/{name}@{version} is not namespace/name@version")
        if len(evaluation_id) != 64 or not set(evaluation_id) <= set("0123456789abcdef"):
            raise HubError("an evaluation's id is 64 hex digits")
        path = f"/v1/agents/{namespace}/{name}/{version}/evaluations/{evaluation_id}"
        return dict(self._get(path))

    def evaluation(self, namespace: str, name: str, version: str | None = None) -> dict[str, Any]:
        """An agent's published evaluation as its page shows it (`mendari.agent-evaluation/1`):
        of its newest version, or of `version`."""
        return dict(self._get(self._evaluation_path(namespace, name), version=version))

    @staticmethod
    def _evaluation_path(namespace: str, name: str) -> str:
        if not is_agent_id(f"{namespace}/{name}"):  # a path is built from it
            raise HubError(f"{namespace}/{name} is not namespace/name")
        return f"/v1/agents/{namespace}/{name}/evaluation"

    def evaluation_url(self, namespace: str, name: str) -> str:
        """The address of that answer at this registry."""
        return f"{self.url}{self._evaluation_path(namespace, name)}"

    def badge_url(self, namespace: str, name: str) -> str:
        """The address of an agent's evaluation badge at this registry: the image a README
        shows (`hub/badge.py`)."""
        return self.evaluation_url(namespace, name).removesuffix("/evaluation") + "/badge.svg"

    def push(self, agent: Agent, key: Ed25519PrivateKey) -> dict[str, Any]:
        namespace, name = agent.id.split("/")
        data = archive.build(agent, key)
        # Sent and answered within the client's timeout and the archive at the slow link's rate:
        # each try is held to its bound in all, its upload included (`read_within`).
        bound_s = self._timeout + len(data) / ARCHIVE_FLOOR_BYTES_PER_S
        response = self._http.put(
            f"/v1/agents/{namespace}/{name}/{agent.version}",
            content=data,
            headers={"content-type": "application/octet-stream"},
            extensions={READ_WITHIN: bound_s},
        )
        return dict(self._json(response))


def pull(
    ref: str,
    client: RegistryClient,
    *,
    accept_new_key: bool = False,
    registry_keys: Path | None = None,
) -> Agent:
    """Verify and cache a version. A logged pull checks the original archive on every pull,
    even when the cache marker names the same version and digest. A scoped pin store uses
    `fetch`: its trust and withdrawals must never change the shared machine cache."""
    if _PINS.get() is not None:
        raise HubError("use fetch with scoped registry pins, outside the machine cache")
    agent_id, wanted = _coordinate(ref)

    def cache_for(version: str) -> Path:
        return _cached_at(agents_cache(), agent_id, version)

    result = _download(agent_id, wanted, client, accept_new_key, registry_keys, cache_for)
    assert isinstance(result, Agent)
    return result


@dataclass(frozen=True)
class Fetched:
    """A version as `fetch` verified it: the agent and version, the registry's record of it,
    its archive checked (`archive.Verified`: its files and the signed manifest), whether the
    registry's counter-signature was checked (true, or None for a registry with no key), and
    the record of where it came from (`origin_record`)."""

    agent_id: str
    version: str
    meta: dict[str, Any]
    verified: archive.Verified
    accepted: bool | None
    origin: dict[str, Any]


class FetchSelection(Protocol):
    """A store pull fixes its selected version before any dependent pin changes."""

    @property
    def version(self) -> str | None: ...

    def bind(self, metadata: Mapping[str, Any]) -> None: ...


def fetch(
    ref: str,
    client: RegistryClient,
    *,
    accept_new_key: bool = False,
    registry_keys: Path | None = None,
    selection: FetchSelection | None = None,
) -> Fetched:
    """Verify as for `pull`, without using the machine's cache. Logged withdrawals refuse
    the fetch itself. For a legacy registry the caller still checks the recall in `meta`."""
    agent_id, wanted = _coordinate(ref)
    result = _download(agent_id, wanted, client, accept_new_key, registry_keys, None, selection)
    assert isinstance(result, Fetched)
    return result


_RECORDED = ("key_id", "archive_sha256", "digest")
_PULL_TRIES = 5


def _registry_version(value: str) -> bool:
    """Three ASCII numbers and an optional '-' or '+' suffix (log spec §10.6).
    Bound the entire token before splitting it. A suffix may contain dashes but
    never a second plus, so check the plus form first."""
    if not 5 <= len(value) <= MAX_VERSION_CHARS or not value.isascii():
        return False
    numbers, marker, suffix = value.partition("+")
    if not marker:
        numbers, marker, suffix = value.partition("-")
    if marker and (not suffix or not all(c.isalnum() or c in ".-" for c in suffix)):
        return False
    fields = numbers.split(".")
    return len(fields) == 3 and all(n.isdigit() for n in fields)


def _registry_agent(agent_id: str) -> bool:
    return (
        len(agent_id) <= 127
        and is_agent_id(agent_id)
        and all(len(part) <= 63 for part in agent_id.split("/"))
    )


def _coordinate(ref: str) -> tuple[str, str]:
    if not isinstance(ref, str) or len(ref) > 127 + 1 + MAX_VERSION_CHARS:
        raise HubError("a registry reference is namespace/name[@version]")
    agent_id, at, wanted = ref.partition("@")
    if not _registry_agent(agent_id) or (at and not _registry_version(wanted)):
        raise HubError(f"{ref!r} is not namespace/name[@version]")
    return agent_id, wanted


def _download(
    agent_id: str,
    wanted: str,
    client: RegistryClient,
    accept_new_key: bool,
    registry_keys: Path | None,
    cache_for: Callable[[str], Path] | None,
    selection: FetchSelection | None = None,
) -> Agent | Fetched:
    """Check all caller inputs before a sticky fork, and a sticky fork before any request.
    A concurrent change calls for a new head *and* a fresh proof against the new pins.
    Only a local pull supplies a cache. A server fetch gives no filesystem destination."""
    max_age = pull_log.max_age_ms()
    mode = countersignature_mode()
    authorities = acceptance.authorities(registry_keys)
    pending = None
    for _ in range(_PULL_TRIES):
        pins = _pull_pins(client.url)
        log = pull_log.PullLog(client, pins, _compare_pins, max_age)
        try:
            if pending is not None:
                log.resume(pending)
            return _attempt(
                client,
                agent_id,
                wanted,
                log,
                authorities,
                mode,
                accept_new_key,
                cache_for,
                selection,
            )
        except pull_log.Moved as moved:
            pending = moved.with_traceback(None)
    raise HubError("the registry log state changed repeatedly during verification, try again")


def _attempt(
    client: RegistryClient,
    agent_id: str,
    wanted: str,
    log: pull_log.PullLog,
    authorities: Mapping[str, acceptance.Authority],
    mode: str,
    accept_new_key: bool,
    cache_for: Callable[[str], Path] | None,
    selection: FetchSelection | None = None,
) -> Agent | Fetched:
    namespace, name = agent_id.split("/")
    # A pin comparison can restart this loop inside a single request.
    # That retry, too, must ask for the version already selected.
    selected = selection.version if selection is not None else None
    try:
        meta = client.version(namespace, name, selected or wanted or None)
    except _NoLatest:
        # An unsigned empty listing cannot withdraw a build. Verify the actual list
        # before returning the original 404, even though there is no archive to pull.
        log.read(None, _authority(client, agent_id, mode, authorities))
        log.recheck()
        raise
    version = meta.get("version") if isinstance(meta, dict) else None
    if (
        not isinstance(version, str)
        or not _registry_version(version)
        or (selected is None and wanted and version != wanted)
    ):
        raise HubError(f"the registry answered a version that is not one of {agent_id}")
    subject = f"{agent_id}@{version}"
    if not all(isinstance(meta.get(field), str) and meta[field] for field in _RECORDED):
        raise HubError(f"the registry's record of {subject} is incomplete")
    if selection is not None:
        selection.bind(meta)
    target = None if cache_for is None else cache_for(version)
    authority = _authority(client, subject, mode, authorities)
    deleted = meta.get("deleted")
    try:
        log.read(subject, authority)
    except pull_log.Withdrawn:
        if target is not None:
            assert authority is not None  # a signed log requires a trusted registry key
            _withdraw_cached(target, log, agent_id, meta, authority)
        if isinstance(deleted, Mapping):
            raise HubError(f"registry log refused: recalled ({subject} was deleted)", 410) from None
        raise
    if isinstance(deleted, Mapping):
        if log.transcript is None:
            if target is None:
                log.recheck()
            else:
                _withdraw_cached(target, log, agent_id, meta, None)
        # A listing alone cannot remove a cached copy, even on the legacy path.
        raise HubError(f"{subject} was deleted from the registry: {deleted.get('reason')}", 410)
    accepted = _accepted(agent_id, meta, authority)
    logged = log.transcript is not None
    if logged and meta.get("yank") is not None:
        raise HubError("the registry reports this version as recalled")
    if not logged and target is not None and target.is_dir():
        with _cache_lock(target):
            marker = pulled_record(target)
            if marker.get("archive_sha256") == meta["archive_sha256"]:
                agent = load_agent(target, origin="hub")
                if (
                    agent.digest == meta["digest"] == marker.get("digest")
                    and marker.get("key_id") == meta["key_id"]
                    and marker.get("log_root") is None
                    and _same_registry(marker.get("registry"), client.url)
                ):
                    log.recheck()
                    updated = _write_origin(target, client, namespace, meta, accepted)
                    return replace(agent, origin_record=updated)

    verified, data = _verified(
        client,
        agent_id,
        version,
        meta,
        accepted,
        accept_new_key,
        log,
        pin_signer_only=selection is not None,
    )
    marked = {**meta, "archive_sha256": verified.sha256}
    if target is not None:
        target.parent.mkdir(parents=True, exist_ok=True)
    if logged or target is not None:
        # Load the signed files themselves. Neither the registry, the signed manifest nor a
        # cache marker supplies the digest for the log. A fetch stages outside the cache.
        with tempfile.TemporaryDirectory(dir=target.parent if target else None) as scratch:
            staged = Path(scratch) / "agent"
            agent = archive.extract(verified, staged, origin="hub")
            with _cache_lock(target) if target is not None else nullcontext():
                log.finish(data, agent.digest)
                if accepted and agent.digest != meta["digest"]:
                    raise HubError("the agent is not the build the registry counter-signed")
                if target is not None:
                    _write_origin(staged, client, namespace, marked, accepted, log.root)
                    return _publish(staged, target)
    else:
        log.recheck()
    origin = origin_record(client, namespace, marked, accepted)
    return Fetched(agent_id, version, dict(meta), verified, accepted, origin)


def _publish(staged: Path, target: Path) -> Agent:
    """Under the coordinate lock, retire the old directory whole and load our own build.
    Keep the old copy until the last load succeeds. On failure the staging directory's
    cleanup removes the rejected build instead, after the lock is released."""
    previous = staged.with_name("previous")
    try:
        if target.exists():
            target.rename(previous)
        staged.rename(target)
        return load_agent(target, origin="hub")
    except BaseException:
        if not staged.exists() and target.exists():
            target.rename(staged)
        if previous.exists():
            previous.rename(target)
        raise


def _verified(
    client: RegistryClient,
    agent_id: str,
    version: str,
    meta: Mapping[str, Any],
    accepted: bool | None,
    accept_new_key: bool,
    log: pull_log.PullLog,
    *,
    pin_signer_only: bool = False,
) -> tuple[archive.Verified, bytes]:
    """A version's archive, downloaded and checked: its SHA-256 is the one the registry
    recorded, every file matches the signed manifest, the signature is by a key of its
    namespace this machine trusts, and it is the agent and version the registry named (and,
    where the registry counter-signed, signed by the key it counter-signed)."""
    namespace, name = agent_id.split("/")
    # Signed when the registry received it (it takes nothing from a revoked key): a key revoked
    # since still verifies it, one revoked before does not.
    keys = _trusted_keys(
        client,
        namespace,
        meta["key_id"],
        signed_at=meta.get("published_at"),
        accept_new_key=accept_new_key,
        pin_signer_only=pin_signer_only,
    )
    data = client.archive(namespace, name, version)
    downloaded = hashlib.sha256(data).hexdigest()
    if downloaded != meta["archive_sha256"]:
        log.check_archive(downloaded)
        raise HubError("the downloaded archive is not the one the registry recorded")
    verified = archive.verify(data, keys)
    if (verified.manifest.get("id"), verified.manifest.get("version")) != (agent_id, version):
        raise HubError(f"the archive is not {agent_id}@{version}, which the registry named")
    if accepted and verified.key_id != meta["key_id"]:
        raise HubError("the archive is not signed by the key the registry counter-signed")
    return verified, data


def _withdraw_cached(
    target: Path,
    log: pull_log.PullLog,
    agent_id: str,
    meta: Mapping[str, Any],
    authority: acceptance.Authority | None,
) -> None:
    """A signed withdrawal is final for this registry and version. A legacy deletion
    (no log authority) can only hold automation. Neither listing supplies provenance."""
    from mendari.hub import yank

    client = log.registry
    with _cache_lock(target):
        if authority is None:
            log.recheck()
        origin = pulled_record(target)
        if not _same_registry(origin.get("registry"), client.url) or origin.get("log_root") not in (
            None,
            log.root,
        ):
            return
        # The signed list attests neither a reason nor a severity. Hold immediately,
        # before any optional publisher lookup, without discarding a previous reason.
        if not isinstance(origin.get("yank"), Mapping):
            reason = (
                "withdrawn in the registry's signed log"
                if authority is not None
                else "the registry reports a deletion (unverified)"
            )
            origin["yank"] = {"reason": reason}
            _write_private(target / MARKER, origin)
        if authority is None:
            return
        if isinstance(meta.get("deleted"), Mapping):
            log.recheck()
            # Remove the whole copy from the search path before deleting individual files.
            with tempfile.TemporaryDirectory(dir=target.parent) as scratch:
                target.rename(Path(scratch) / "withdrawn")
            return

    record = meta.get("yank")
    if not isinstance(record, Mapping) or yank.shape_problem(record):
        return
    if (record["agent"], record["version"], record["digest"], record["archive_sha256"]) != (
        agent_id,
        target.name,
        origin.get("digest"),
        origin.get("archive_sha256"),
    ):
        return
    key = authority.key
    if record["signer"] == "publisher":
        try:
            keys = _trusted_keys(
                client,
                agent_id.split("/")[0],
                record["key_id"],
                signed_at=record["at"],
                accept_new_key=False,
                pin_on_first_use=False,
            )
        except (HubError, httpx.HTTPError):
            return  # a failed lookup cannot undo the signed withdrawal
        if record["key_id"] not in keys:
            return
        key = keys[record["key_id"]]
    if yank.problem(record, key, archive.key_id(key)) is None:
        with _cache_lock(target):
            # A deletion or another registry's publication may have won during HTTP.
            if pulled_record(target) == origin:
                _write_private(target / MARKER, {**origin, "yank": record})


def _cached_at(cache: Path, agent_id: str, version: str) -> Path:
    """Where `cache` keeps this version of an agent, `<namespace>/<name>/<version>`: refused
    unless it stays inside the agent's own folder there, whatever the registry answered."""
    if not _registry_agent(agent_id) or not _registry_version(version):
        raise HubError("invalid registry cache coordinates")
    namespace, name = agent_id.split("/")
    root = cache.resolve()
    # All three names are individual components. Preserve the exact hierarchy
    # even when a link would stay inside the cache but point to another build.
    publisher = root / os.path.basename(namespace)
    agent = publisher / os.path.basename(name)
    target = agent / os.path.basename(version)
    if (
        publisher.is_symlink()
        or agent.is_symlink()
        or target.is_symlink()
        or target.resolve() != target
    ):
        raise HubError(f"the registry answered a version that is not one of {agent_id}")
    return target


def _write_origin(
    root: Path,
    client: RegistryClient,
    namespace: str,
    meta: Mapping[str, Any],
    accepted: bool | None = None,
    log_root: str | None = None,
) -> dict[str, Any]:
    """The verified marker (`core/origin.py` `pulled_record`), which holds `origin_record`.
    Written whole, then moved in."""
    record = origin_record(client, namespace, meta, accepted)
    if log_root is not None:
        # A cache may be moved apart from its pin file. OrgPins binds the
        # organization's versions to their pin through a separate setting.
        record["log_root"] = log_root
    _write_private(root / MARKER, record)
    return record


def origin_record(
    client: RegistryClient,
    namespace: str,
    meta: Mapping[str, Any],
    accepted: bool | None = None,
) -> dict[str, Any]:
    """Where a verified agent came from, as it is kept beside it (`mendari.origin/1`): the
    registry, the namespace and its publisher type, the signing key, the archive's SHA-256 and
    the digest, when it was pulled, the recall the registry served for it then, if any, and
    whether the registry's counter-signature was checked (`accepted`: true, or null for a
    registry with no key)."""
    return {
        "format": ORIGIN_FORMAT,
        "registry": _shown_url(client.url),
        "namespace": namespace,
        "publisher_type": meta.get("publisher_type"),
        "key_id": meta.get("key_id"),
        "archive_sha256": meta.get("archive_sha256"),
        "digest": meta.get("digest"),
        "pulled_at": clock.utc_iso("seconds"),
        "yank": meta.get("yank") if isinstance(meta.get("yank"), Mapping) else None,
        "accepted": accepted,
    }


def _shown_url(url: str) -> str:
    """A registry's URL as the marker records it: scheme, host, port and path, never a user,
    password, query or fragment."""
    from urllib.parse import urlsplit, urlunsplit

    parts = urlsplit(url)
    host = parts.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    netloc = f"{host}:{parts.port}" if parts.port is not None else host
    return urlunsplit((parts.scheme, netloc, parts.path, "", ""))


def recall_of(
    meta: Mapping[str, Any], client: RegistryClient, agent: Agent
) -> dict[str, Any] | None:
    """What the registry says recalls `agent` (None: nothing): its yank's severity, reason, signer
    and time, and whether the record's signature holds with a key this machine pinned and names
    exactly this agent, version and digest (`verified`, and `problem` when it does not); or that
    the version was deleted. A record that does not verify is still a recall: it only stops
    automation."""
    from mendari.hub import yank

    record = meta.get("yank")
    deleted = meta.get("deleted")
    if not isinstance(record, Mapping):
        if isinstance(deleted, Mapping):
            reason = str(deleted.get("reason", ""))
            return {
                "severity": "critical",
                "reason": reason,
                "signer": "registry",
                "at": deleted.get("at"),
                "verified": False,
                "problem": "the version was deleted (no signed record)",
                "deleted": True,
            }
        return None
    shown = {name: record.get(name) for name in ("severity", "reason", "signer", "at")}
    problem = yank.shape_problem(record)
    if problem is None and (record["agent"], record["version"], record["digest"]) != (
        agent.id,
        agent.version,
        agent.digest,
    ):
        problem = "it is about another agent, version or build"
    if problem is None:
        try:
            if record["signer"] == "publisher":
                namespace = agent.id.split("/")[0]
                keys = _trusted_keys(
                    client,
                    namespace,
                    str(record["key_id"]),
                    signed_at=str(record["at"]),
                    accept_new_key=False,
                )
                key = keys.get(str(record["key_id"]))
            else:
                key = _registry_key(client)
        except HubError as error:  # a key this machine has not pinned, say
            key, problem = None, str(error)
        if problem is None:
            problem = (
                "it is signed by a key this machine does not trust"
                if key is None
                else yank.problem(record, key, str(record["key_id"]))
            )
    return {**shown, "verified": problem is None, "problem": problem,
            "deleted": isinstance(deleted, Mapping)}  # fmt: skip


def _registry_key(client: RegistryClient) -> Ed25519PublicKey | None:
    """The registry's own key, pinned on first use (as namespace keys are); None when it has
    none or it changed since it was pinned."""
    return _published_key(client)[2]


def _published_key(
    client: RegistryClient,
) -> tuple[dict[str, Any] | None, Ed25519PublicKey | None, Ed25519PublicKey | None]:
    """What the registry publishes as its key (None: nothing); that key when it is the key its
    id names; and that key again when this machine pinned it (now, on first use, or before)."""
    from mendari.core.checkpoint import key_id as raw_key_id
    from mendari.core.checkpoint import load_public

    published = client.registry_key()
    if published is None:
        return None, None, None
    try:
        key = load_public(str(published.get("public_key", "")))
    except Unavailable:
        raise
    except MendariError:
        return published, None, None
    if raw_key_id(key) != published.get("key_id"):
        return published, None, None
    pins = _read_pins()
    mine = _pins_of(pins, client.url)
    pinned = mine.get(_REGISTRY_PIN)
    if pinned is None:
        _pin(client.url, _REGISTRY_PIN, None, published["key_id"])
    elif pinned != published["key_id"]:
        return published, key, None
    return published, key, key


def _authority(
    client: RegistryClient, version: str, mode: str, authorities: Mapping[str, acceptance.Authority]
) -> acceptance.Authority | None:
    """Trust the registry's key by its pin or by a matching shipped public key. Only that
    same shipped record can supply the log root. Never select one by hostname or id alone."""
    from mendari.core.checkpoint import public_text

    published, presented, key = _published_key(client)
    if published is None:
        if _pins_of(_read_pins(), client.url).get(_REGISTRY_PIN) is None:
            if mode != "optional":
                raise HubError(
                    f"{version} is refused: this registry publishes no signing key, and "
                    f"{COUNTERSIGNATURE_ENV}={mode} pulls only what a registry counter-signed"
                )
            return None
        raise HubError(
            f"{version} is refused: this registry published a signing key before and publishes "
            "none now, so its versions cannot be checked"
        )
    if presented is None:
        raise HubError(f"{version} is refused: the registry's signing key is not a key")
    shipped = authorities.get(str(published["key_id"]))
    if shipped is not None and public_text(shipped.key) == public_text(presented):
        return shipped  # trusted without first use, whatever was pinned
    elif mode == "shipped":
        raise HubError(
            f"{version} is refused: the registry's signing key is not one shipped with this "
            f"release of Mendari, and {COUNTERSIGNATURE_ENV}=shipped trusts no other"
        )
    if key is None:
        raise HubError(
            f"{version} is refused: the registry's signing key is not the one this machine "
            "pinned for it. If its operator confirms the new key, remove the registry's "
            f"'{_REGISTRY_PIN}' entry from {_pins_where()} and pull again"
        )
    return acceptance.Authority(key)


def _accepted(
    agent_id: str, meta: Mapping[str, Any], authority: acceptance.Authority | None
) -> bool | None:
    """The existing counter-signature check still precedes any cache or archive use."""
    if authority is None:
        return None
    version = f"{agent_id}@{meta.get('version')}"
    checked = meta.get("checked")
    record = checked.get("accepted") if isinstance(checked, Mapping) else None
    if record is None:
        raise HubError(
            f"{version} is not counter-signed by the registry, which has a signing key: "
            "refused (its operator counter-signs with `mendari registry countersign`)"
        )
    problem = acceptance.problem(record, authority.key, archive.key_id(authority.key))
    if problem is None:
        problem = acceptance.names_problem(
            record,
            agent=agent_id,
            version=meta.get("version"),
            digest=meta.get("digest"),
            archive_sha256=meta.get("archive_sha256"),
            publisher_key_id=meta.get("key_id"),
        )
    if problem:
        raise HubError(
            f"{version} is refused: the registry's counter-signature is not one: {problem}"
        )
    return True


_REGISTRY_PIN = "@registry"  # never a namespace (a namespace is letters, digits and dashes)


def _revoked_at(listed: Mapping[str, Any]) -> datetime | None:
    """When the registry says a listed key was revoked (None: it is live, or the registry is
    one from before `revoked_at`). A value that is not a UTC time is refused, never read as
    live."""
    from mendari.hub import yank

    value = listed.get("revoked_at")
    if value is None:
        return None
    when = yank.at({"at": value}) if isinstance(value, str) else None
    if when is None:
        raise HubError("the registry listed a key whose revoked_at is not a UTC time")
    return when


def _trusted_keys(
    client: RegistryClient,
    namespace: str,
    signer: str,
    *,
    signed_at: str | None,
    accept_new_key: bool,
    pin_on_first_use: bool = True,
    pin_signer_only: bool = False,
) -> dict[str, Ed25519PublicKey]:
    """The namespace's keys this machine trusts for what was signed at `signed_at`, pinning
    them the first time it sees them, except for an optional withdrawal detail lookup.
    A key the registry lists as revoked (`revoked_at`) is
    trusted only for what was signed strictly before it was revoked, as the registry itself
    keeps verifying what such a key signed before (`mendari registry revoke-key`, ADR-0020);
    for a `signed_at` that is missing or not a UTC time, never. Refused outright when `signer`
    is such a key."""
    from mendari.hub import yank

    listed = client.namespace(namespace).get("keys")
    if not isinstance(listed, list):
        raise HubError("the registry did not list the publisher's keys")
    found = {}
    for item in listed:
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("key_id"), str)
            or not isinstance(item.get("public_pem"), str)
            or not item["public_pem"].isascii()
            or item["key_id"] in found
        ):
            raise HubError("the registry listed a malformed or duplicate publisher key")
        key = archive.load_public_key(item["public_pem"].encode())
        if archive.key_id(key) != item["key_id"]:
            raise HubError("the registry listed a key under the wrong id")
        found[item["key_id"]] = key
    revoked = {k["key_id"]: _revoked_at(k) for k in listed}
    when = yank.at({"at": signed_at}) if isinstance(signed_at, str) else None
    untrusted = {
        key_id: at
        for key_id, at in revoked.items()
        if at is not None and (when is None or when >= at)
    }
    if signer in untrusted:
        raise HubError(
            f"{namespace} is signed by {signer}, which the registry lists as revoked since "
            f"{untrusted[signer].isoformat()}: nothing it signed after that is trusted"
            + ("" if when is not None else ", and when this was signed is not known")
        )
    pins = _read_pins()
    mine = _pins_of(pins, client.url)
    held = mine.get(namespace, [])
    if not isinstance(held, list) or not all(isinstance(item, str) for item in held):
        raise HubError("the publisher's pinned keys cannot be read")
    pinned = set(held)
    if pin_signer_only and signer not in found:
        raise HubError("the publisher did not list the selected signing key")
    if (not pinned and pin_on_first_use) or accept_new_key:
        # First use still pins the publisher's set. Approving a rotation on a
        # keyed fetch must not also approve other keys added during retries.
        pinned |= {signer} if pin_signer_only and pinned else set(found)
        _pin(client.url, namespace, mine.get(namespace), sorted(pinned))
    elif signer not in pinned:
        raise PublisherKeyChanged(namespace, signer)
    return {
        key_id: key for key_id, key in found.items() if key_id in pinned and key_id not in untrusted
    }
