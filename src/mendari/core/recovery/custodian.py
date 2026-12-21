# SPDX-License-Identifier: Apache-2.0
"""Who keeps the recovery journal (ADR-0042): a machine the database's restore does not touch.

The custodian keeps signed batches and says where each lane ends. It is asked for four things:
to take a deployment on (`enrol`), what it holds of it (`trusted`), a lane's bytes from a place
on (`lane`, at most `PART_BYTES` an answer, so that a long lane over a slow link is many questions
and no one of them long), and
to add one batch at the end (`append`). It is never asked to change or delete one, and has no
call that does. A batch is taken only where its lane ends, so of two writers one is refused
(`Moved`) and reads again, and only under a fence no lower than the last. Once one lane is sealed
only the other's seal is taken, so whoever sends the first seal has stopped every writer.

`FolderCustodian` keeps it in a folder. The one-machine install runs it on a second machine,
behind `server/custodian.py`; used directly, it is the stand-in the tests have. Whoever can write
the folder can put it back to an earlier day: it is not write-once, and a store whose own record
of the generation is newer is the only one that notices. `HttpCustodian` is how a deployment
reaches one. A hosted bucket with Object Lock is described in the plan and not built.

Nothing here holds a text, an id or a reason: a journal has tags."""

from __future__ import annotations

import base64
import ipaddress
import json
import os
import re
import ssl
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlsplit

import httpx

from mendari.core import clock
from mendari.core.recovery import journal
from mendari.core.recovery.journal import (
    EMERGENCY,
    LANES,
    MAX_BATCH_BYTES,
    MAX_CUT_BYTES,
    ORDINARY,
    SEAL,
    START,
    JournalRefused,
    Mark,
    Trusted,
)
from mendari.errors import JournalUnreachable, MendariError
from mendari.retrying import read_within

TIMEOUT_S = 5.0  # of each wait on a custodian
WITHIN_S = 30.0  # of one question to it, from when it is sent to its answer's last byte
# How long a connection with nothing on it is used again, and how long the service keeps it. The
# first is well below the second: a question sent as the service closes is lost.
IDLE_S, SERVICE_IDLE_S = 2.0, 10
MAX_REFUSAL_BYTES = 1024
# On every answer of the service's, and on no other's: a proxy whose backend is away answers 404,
# and something else at the address may answer 200 to anything.
SIGN = ("X-Mendari-Custodian", "1")
PART_BYTES = 1 << 20  # of a lane, in one answer: a shorter one is its end


class Moved(Exception):
    """The lane no longer ends where the batch says, or a newer fence is in force: read again."""


class Ended(Exception):
    """The operation a batch ends has ended: the lane is as it would leave it, or better."""


class Custodian(Protocol):
    def enrol(self, trusted: bytes) -> None: ...

    def trusted(self, deployment: str, generation: int | None = None) -> bytes | None: ...

    def lane(self, deployment: str, generation: int, lane: str, begin: int = 0) -> bytes: ...

    def append(self, deployment: str, generation: int, batch: bytes) -> None: ...


def trusted_text(held: Trusted) -> bytes:
    keys = [
        {"algorithm": name, "public": base64.b64encode(held.root.keys[name]).decode()}
        for name in journal.ALGORITHMS
        if name in held.root.keys
    ]
    return journal.canonical(
        {
            "format": journal.TRUSTED,
            "deployment": held.deployment,
            "stores": dict(held.stores),
            "generation": held.generation,
            "fence": held.fence,
            "root": {"epoch": held.root.epoch, "keys": keys},
            "marks": {
                lane: {"entries": mark.entries, "head": mark.head}
                for lane, mark in held.marks.items()
            },
        }
    )


def opened(held: Trusted, generation: int) -> Trusted:
    """`held`'s deployment at the start of a generation: two empty lanes."""
    marks = {
        lane: Mark(0, journal.lane_start(held.deployment, held.stores, generation, lane))
        for lane in LANES
    }
    return Trusted(held.deployment, held.stores, generation, held.fence, held.root, marks)


@dataclass(frozen=True)
class _Held:
    """A generation as a custodian holds it: what it vouches for, each lane's length in bytes,
    the operations with an intent and no end, and the lanes that are sealed."""

    trusted: Trusted
    sizes: dict[str, int]
    open: frozenset[str]
    sealed: frozenset[str]

    @classmethod
    def blank(cls, trusted: Trusted) -> _Held:
        return cls(trusted, dict.fromkeys(LANES, 0), frozenset(), frozenset())

    def after(self, batch: journal.Batch, size: int) -> _Held:
        """What it holds once `batch` is kept: `Moved` where that is not where its lane ends,
        `Ended` where it ends an operation that is not open. Two ends of one would be a lane no
        reader takes, and the process that asked and the one that finishes for it can both be
        there."""
        held = self.trusted
        mark = held.marks[batch.lane]
        if (batch.first, batch.predecessor) != (mark.entries, mark.head):
            raise Moved
        types = [kind for kind, _ in batch.entries]
        if batch.fence < held.fence or batch.lane in self.sealed:
            raise Moved
        if self.sealed and types != [SEAL]:
            # One that read the first seal's fence: under it, the other lane's seal is to be the
            # first (a reader takes no seal whose fence is not above the lane's last).
            raise Moved
        if (mark.entries == 0 and batch.lane == ORDINARY) != (START in types):
            raise JournalRefused(journal.START, batch.lane, batch.first)
        if batch.end > journal.MAX_LANE_ENTRIES:
            raise JournalRefused(journal.BOUND, batch.lane)
        opened_now = set(self.open)
        for kind, operation in batch.entries:
            if kind == journal.INTENT:
                opened_now.add(operation)
            elif kind in (journal.COMMITTED, journal.ABORTED):
                if operation not in opened_now:
                    raise Ended
                opened_now.remove(operation)
        marks = {**held.marks, batch.lane: Mark(batch.end, batch.head)}
        trusted = Trusted(
            held.deployment, held.stores, held.generation, batch.fence, held.root, marks
        )
        return _Held(
            trusted,
            {**self.sizes, batch.lane: self.sizes[batch.lane] + size},
            frozenset(opened_now),
            self.sealed | ({batch.lane} if types == [SEAL] else set()),
        )


def _synced(path: Path) -> None:
    handle = os.open(path, os.O_RDONLY)
    try:
        os.fsync(handle)
    finally:
        os.close(handle)


class FolderCustodian:
    """A folder: `<deployment>/<generation>/` with a file a lane and `state.json`, which says
    where each ends. A batch is on the disk before the state says so: one a stop left past the
    state is taken in if it is whole, and cut off if it is not, since nobody was told of it."""

    def __init__(self, folder: str | Path):
        self.folder = Path(folder)

    def _home(self, deployment: str) -> Path:
        if not journal._ID.fullmatch(deployment):
            raise JournalRefused(journal.MALFORMED)
        return self.folder / deployment

    @contextmanager
    def _alone(self, deployment: str) -> Iterator[Path]:
        import fcntl

        home = self._home(deployment)
        home.mkdir(parents=True, exist_ok=True, mode=0o700)
        with (home / "lock").open("a") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            yield home

    def _generations(self, home: Path) -> list[int]:
        if not home.is_dir():
            return []
        return sorted(
            int(path.name)
            for path in home.iterdir()
            if path.name.isdigit() and (path / "state.json").is_file()
        )

    def _write(self, home: Path, held: _Held) -> None:
        place = home / f"{held.trusted.generation:08d}"
        place.mkdir(exist_ok=True, mode=0o700)
        said = {
            "trusted": json.loads(trusted_text(held.trusted)),
            "bytes": held.sizes,
            "open": sorted(held.open),
            "sealed": sorted(held.sealed),
        }
        fresh = place / "state.new"
        with fresh.open("wb") as out:
            os.fchmod(out.fileno(), 0o600)
            out.write(journal.canonical(said))
            out.flush()
            os.fsync(out.fileno())
        fresh.replace(place / "state.json")
        _synced(place)
        _synced(home)

    def _read(self, home: Path, generation: int) -> _Held:
        try:
            said = json.loads((home / f"{generation:08d}" / "state.json").read_bytes())
            return _Held(
                journal.read_trusted(journal.canonical(said["trusted"])),
                {lane: int(said["bytes"][lane]) for lane in LANES},
                frozenset(map(str, said["open"])),
                frozenset(map(str, said["sealed"])),
            )
        except (ValueError, KeyError, TypeError):
            raise JournalRefused(journal.MALFORMED) from None

    def _settled(self, home: Path, generation: int) -> _Held:
        """The state, once what a stop left past it is taken in or cut off (under the lock)."""
        held = self._read(home, generation)
        for lane in LANES:
            path = home / f"{generation:08d}" / f"{lane}.jsonl"
            size = path.stat().st_size if path.exists() else 0
            if size <= held.sizes[lane]:
                continue
            with path.open("r+b") as file:
                file.seek(held.sizes[lane])
                line = file.readline(MAX_BATCH_BYTES + 2)
                with suppress(JournalRefused, Moved, Ended):
                    held = held.after(journal.check_batch(line, held.trusted), len(line))
                file.truncate(held.sizes[lane])
                os.fsync(file.fileno())
            self._write(home, held)
        return held

    def _data(
        self, home: Path, held: _Held, lane: str, begin: int = 0, most: int | None = None
    ) -> bytes:
        path = home / f"{held.trusted.generation:08d}" / f"{lane}.jsonl"
        left = max(0, held.sizes[lane] - begin)
        if not left or not path.exists():
            return b""
        with path.open("rb") as file:
            file.seek(begin)
            return file.read(left if most is None else min(left, most))

    def enrol(self, trusted: bytes) -> None:
        """A deployment's first generation. Again the same: nothing. Another root for a
        deployment already here is refused."""
        asked = journal.read_trusted(trusted)
        if asked != opened(asked, 1) or asked.fence != 1:
            raise JournalRefused(journal.MALFORMED)
        with self._alone(asked.deployment) as home:
            if self._generations(home):
                first = self._read(home, 1).trusted
                if (first.root, first.stores) != (asked.root, asked.stores):
                    raise Moved
                return
            self._write(home, _Held.blank(asked))

    def trusted(self, deployment: str, generation: int | None = None) -> bytes | None:
        if not self._generations(self._home(deployment)):
            return None
        with self._alone(deployment) as home:
            known = self._generations(home)
            wanted = known[-1] if generation is None else generation
            return trusted_text(self._settled(home, wanted).trusted) if wanted in known else None

    def lane(self, deployment: str, generation: int, lane: str, begin: int = 0) -> bytes:
        if lane not in LANES:
            raise JournalRefused(journal.LANE)
        with self._alone(deployment) as home:
            if generation not in self._generations(home):
                raise JournalRefused(journal.GENERATION)
            return self._data(home, self._settled(home, generation), lane, begin, PART_BYTES)

    def append(self, deployment: str, generation: int, batch: bytes) -> None:
        """Keep `batch` at its lane's end, on the disk when this returns. One already kept (its
        answer was lost) is nothing. A generation is opened by the first batch of the next one,
        once both lanes of the last are sealed."""
        with self._alone(deployment) as home:
            known = self._generations(home)
            if not known:
                raise JournalRefused(journal.DEPLOYMENT)
            held = self._settled(home, known[-1])
            if generation == known[-1] + 1 and held.sealed == set(LANES):
                held = _Held.blank(opened(held.trusted, generation))
            elif generation != known[-1]:
                raise Moved
            told = journal.check_batch(batch, held.trusted)
            size = held.sizes[told.lane]
            if told.first < held.trusted.marks[told.lane].entries:
                if batch in self._data(home, held, told.lane).splitlines(keepends=True):
                    return
                raise Moved
            after = held.after(told, len(batch))
            place = home / f"{generation:08d}"
            if not place.exists():
                place.mkdir(mode=0o700)
                _synced(home)
            path = place / f"{told.lane}.jsonl"
            if generation not in known:  # what a stop left of one nobody was told of
                path.unlink(missing_ok=True)
            handle = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
            with os.fdopen(handle, "r+b") as out:
                if out.seek(0, os.SEEK_END) != size:  # cut under the custodian
                    raise JournalRefused(journal.TRUNCATED, told.lane, told.first)
                out.write(batch)
                out.flush()
                os.fsync(out.fileno())
            _synced(place)
            self._write(home, after)


def custodian_url(url: str) -> str:
    """An https address of another machine: this machine's own is no custodian (the owner's
    decision 3), since its loss or its snapshot takes the journal and the database together."""
    said = "MENDARI_RECOVERY_CUSTODIAN is the https address of a custodian on another machine"
    try:
        parts = urlsplit(url.strip())
        host, _ = parts.hostname or "", parts.port
    except ValueError:
        raise MendariError(said) from None
    plain = not (parts.username or parts.password or parts.query or parts.fragment)
    try:
        address: Any = ipaddress.ip_address(host)
    except ValueError:
        address = None
    here = (
        host == "localhost"
        or host.endswith(".localhost")
        or (address is not None and (address.is_loopback or address.is_unspecified))
    )
    if parts.scheme != "https" or not host or here or not plain or parts.path.strip("/"):
        raise MendariError(said)
    return url.strip().rstrip("/")


def _refusal(answer: httpx.Response, until: float) -> str:
    """The code a custodian refuses with; none where the answer is not one of a custodian's."""
    data = bytearray()
    for part in answer.iter_bytes():
        data += part
        if len(data) > MAX_REFUSAL_BYTES:
            return ""
        if clock.monotonic() > until:
            raise JournalUnreachable("the custodian's answer took too long")
    try:
        code = json.loads(data)["error"]
    except (ValueError, KeyError, TypeError, RecursionError):
        return ""
    return code if isinstance(code, str) and re.fullmatch(r"[a-z_]{1,32}", code) else ""


class HttpCustodian:
    """The custodian behind an address. One wait is at most `TIMEOUT_S`, a whole answer
    `WITHIN_S`; one that does not come, or is not one of a custodian's, is `JournalUnreachable`,
    never read as "nothing": each of the service's has its `SIGN`, which a proxy's page lacks. One
    that says what it holds cannot be read is `JournalRefused`, with
    the custodian's code."""

    def __init__(
        self,
        url: str,
        token: str,
        *,
        authority: str | None = None,
        client: httpx.Client | None = None,
    ):
        self._url, self._token = url, token
        if client is None:
            try:
                trust = ssl.create_default_context(cadata=authority)
            except ssl.SSLError:
                raise MendariError("MENDARI_RECOVERY_CA holds no certificate") from None
            client = read_within(
                httpx.Client(
                    verify=trust,
                    trust_env=False,
                    follow_redirects=False,
                    timeout=TIMEOUT_S,
                    limits=httpx.Limits(keepalive_expiry=IDLE_S),
                ),
                WITHIN_S,
                clock.monotonic,
            )
        self._client = client

    def _ask(self, method: str, path: str, most: int, body: bytes | None = None) -> bytes | None:
        headers = {"Authorization": f"Bearer {self._token}"}
        until = clock.monotonic() + WITHIN_S
        try:
            with self._client.stream(
                method, f"{self._url}/v1/{path}", headers=headers, content=body
            ) as answer:
                if answer.headers.get(SIGN[0]) != SIGN[1]:
                    raise JournalUnreachable(
                        f"what answers at the custodian's address is not one ({answer.status_code})"
                    )
                if answer.status_code == 404:
                    return None
                if answer.status_code == 409:
                    raise Moved
                if answer.status_code == 410:
                    raise Ended
                if answer.status_code == 401:
                    raise JournalUnreachable("the custodian refuses the token", "token")
                if answer.status_code == 422:
                    code = _refusal(answer, until)
                    if method == "GET" and code:  # what it holds, and not what it was sent
                        raise JournalRefused(code)
                    raise JournalUnreachable(f"the custodian refused what it was sent ({code})")
                if answer.status_code not in (200, 204):
                    raise JournalUnreachable(f"the custodian answered {answer.status_code}")
                data = bytearray()
                for part in answer.iter_bytes():
                    data += part
                    if len(data) > most:
                        raise JournalUnreachable("the custodian's answer is too long")
                    if clock.monotonic() > until:
                        raise JournalUnreachable("the custodian's answer took too long")
                return bytes(data)
        except (httpx.HTTPError, httpx.InvalidURL) as error:
            raise JournalUnreachable(
                f"the custodian did not answer ({type(error).__name__})"
            ) from None

    def _done(self, answer: bytes | None) -> bytes:
        if answer is None:
            raise JournalUnreachable("the custodian holds no such journal")
        return answer

    def enrol(self, trusted: bytes) -> None:
        deployment = journal.read_trusted(trusted).deployment
        self._done(self._ask("PUT", deployment, 0, trusted))

    def trusted(self, deployment: str, generation: int | None = None) -> bytes | None:
        which = "latest" if generation is None else str(generation)
        return self._ask("GET", f"{deployment}/{which}/trusted", MAX_CUT_BYTES)

    def lane(self, deployment: str, generation: int, lane: str, begin: int = 0) -> bytes:
        path = f"{deployment}/{generation}/{lane}?from={begin}"
        return self._done(self._ask("GET", path, PART_BYTES))

    def append(self, deployment: str, generation: int, batch: bytes) -> None:
        self._done(self._ask("POST", f"{deployment}/{generation}", 0, batch))


__all__ = [
    "EMERGENCY",
    "ORDINARY",
    "Custodian",
    "Ended",
    "FolderCustodian",
    "HttpCustodian",
    "Moved",
    "custodian_url",
    "opened",
    "trusted_text",
]
