# SPDX-License-Identifier: Apache-2.0
"""An engine's log checked from outside, by someone who does not trust its operator
(docs/operations/log-export.md, "Following a log from outside"; docs/spec/log.md section 10.3).

    uv run python scripts/check_engine_log.py follow --engine https://mendari.example.org \\
        --entry entry.json --folder followed [--export <folder or https address>]
    uv run python scripts/check_engine_log.py coverage --evidence followed/evidence.jsonl \\
        [--export <whole export> [--listing <the store's own listing>]]

**`follow`** reads the newest head, the log's keys and a consistency proof, and the export's
checkpoint, once each. It gives the same bytes to two verifiers that share no code
(`mendari.log_format`, and `verifiers/log` in Node), each with a state of its own in `--folder`,
and saves each new head there with this machine's clock (`evidence.jsonl`) before it asks the engine
anything more of it. A head whose keys or proof then did not come is asked about again by the next
runs, and stays unshown until they do. The API key comes from the environment
(`MENDARI_LOG_READER_KEY`), never an argument, and is not printed or saved. With
`--receipt <decision id>` it also checks that decision's receipt.

**`coverage`** opens no connection. It replays the saved heads, and says the longest time what the
log held was in the operator's hands alone. Three timelines, each by one outside clock:

- `outside`: every head this follower saved;
- `archive`: the checkpoints it read from the export, and nothing the engine served;
- `store`: the heads of a whole export (checked by both verifiers), each at the time the store's
  own listing gives its object (`aws s3api list-object-versions`), where the listing's size and
  ETag are those of the head's bytes.

A head proves its first `size` leaves existed when it left the operator. So what was chained just
after a head was signed is uncovered until the next newer head is outside: a gap runs from the
earlier head's signed time (its arrival, where that is sooner) to the later one's arrival. The
operator's clock can make a gap longer, and hides at most as much of one as it ran ahead. The same
gap by the outside clock alone, arrival to arrival, is printed beside it.

Exit: 0 nothing wrong, 2 misused or no verdict (a saved head never shown to extend the others, or
nothing saved), 20 refused by both verifiers (or by the one that
reads), 21 the verifiers disagree, 22 late (a head older than `--max-age`, a gap over
`--at-most`)."""

from __future__ import annotations

import argparse
import base64
import contextlib
import errno
import functools
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import IO
from urllib.parse import quote

import httpx

from mendari import log_format
from mendari.client import LogCheckFailed, LogHeads
from mendari.log_format import Client, Head, LogRefused, TrustEntry

ROOT = Path(__file__).resolve().parents[1]
VERIFIER = ROOT / "verifiers" / "log" / "dist" / "src" / "cli.js"
KEY = "MENDARI_LOG_READER_KEY"
VALID, NO_VERDICT, REFUSED, DISAGREE, LATE = 0, 2, 20, 21, 22
TIMEOUT_S = 30.0
VERIFIER_S = 3_600.0  # a whole export of millions of events; a head takes a tenth of a second
MAX_AGE_S = 7_200  # an engine that signs does so at least hourly (a heartbeat)
NEVER_STALE = 2**62  # a replay measures how late an export was, and refuses none for it
ENGINE, EXPORT = "engine", "export"
TIMELINES = ("outside", "archive", "store")
HEAD_CAP = log_format.MAX_HEAD_LINE_BYTES + 1_024
PROOF_CAP = (log_format.MAX_CONSISTENCY_HASHES + 1) * 64 + 64
ASKED_AGAIN = 16  # earlier heads a run asks about again, the oldest first
MAX_LINE = 16 * 1_024 * 1_024  # of evidence: a note and the longest key document in base64
_DECISION = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")


class NoVerdict(Exception):
    """The check could not be made: nothing is said of the log."""


@contextlib.contextmanager
def _local() -> Iterator[None]:
    """This machine's own failures (a full disk, a file that cannot be opened) are no verdict."""
    try:
        yield
    except OSError as error:
        name = errno.errorcode.get(error.errno or 0, type(error).__name__)
        raise NoVerdict(
            f"a file the check needs could not be read or written here ({name})"
        ) from None


def now_ms() -> int:
    return time.time_ns() // 1_000_000


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def _at(ms: int) -> str:
    try:
        return datetime.fromtimestamp(ms / 1_000, UTC).isoformat(timespec="milliseconds")
    except (OverflowError, ValueError, OSError):
        return f"{ms} ms"


def trust_entry(path: Path) -> TrustEntry:
    try:
        said = json.loads(path.read_bytes())
        if set(said) != {"origin", "kind", "from", "keys"}:
            raise ValueError
        entry = log_format.trust_entry(said["origin"], said["kind"], said["from"], said["keys"])
    except (OSError, ValueError, TypeError, RecursionError):
        raise NoVerdict("the trust entry cannot be read, or is not in its form") from None
    if entry.kind != log_format.ENGINE_LOG:
        raise NoVerdict("the trust entry is not an engine's log")
    return entry


def head_in(note: str, entry: TrustEntry) -> Head | None:
    """What a note says, unchecked (None: no head)."""
    try:
        return log_format.read_head(log_format.read_note(note).text, entry.kind)
    except LogRefused:
        return None


def _said(code: str | None, at: int | None) -> str:
    return "valid" if code is None else code if at is None else f"{code} at {at}"


# -- what was seen outside ------------------------------------------------------------------------


def _named(note: str) -> str:
    return hashlib.sha256(note.encode("utf-8", "surrogatepass")).hexdigest()


@dataclass(frozen=True)
class Given:
    """What came with a saved head: the size of the head its proof is from (0: none kept), the
    proof, the log's keys, and whether it was served as the newest."""

    against: int
    proof: tuple[bytes, ...]
    log_keys: bytes | None
    newest: bool = True

    def line(self, note: str) -> bytes:
        document = {
            "of": _named(note),
            "against": self.against,
            "proof": [_b64(hashed) for hashed in self.proof],
            "log_keys": None if self.log_keys is None else _b64(self.log_keys),
            "newest": self.newest,
        }
        return json.dumps(document).encode() + b"\n"


@dataclass(frozen=True)
class Observation:
    """One head as it left the operator: when, by this machine's clock; from the engine or its
    export; the note; and what the engine then gave with it (None: nothing came yet). The two are
    saved apart, the head first: no answer, or none, can undo that it was seen."""

    received: int
    source: str
    note: str
    given: Given | None = None

    def line(self) -> bytes:
        document = {"received": self.received, "source": self.source, "note": self.note}
        return json.dumps(document).encode() + b"\n"


def _whole_number(value: object) -> int:
    if type(value) is not int or value < 0:
        raise ValueError
    return value


def _record(line: bytes) -> Observation | tuple[str, Given]:
    said = json.loads(line)
    if "of" in said:
        keys = said["log_keys"]
        if not isinstance(said["of"], str) or type(said["newest"]) is not bool:
            raise ValueError
        return said["of"], Given(
            _whole_number(said["against"]),
            tuple(base64.b64decode(held, validate=True) for held in said["proof"]),
            None if keys is None else base64.b64decode(keys, validate=True),
            said["newest"],
        )
    made = Observation(_whole_number(said["received"]), said["source"], said["note"])
    if made.source not in (ENGINE, EXPORT) or not isinstance(made.note, str):
        raise ValueError
    return made


def _records(path: Path) -> Iterator[tuple[int, Observation | tuple[str, Given]]]:
    """The evidence's lines, numbered. A last line with no end is a save cut short, and is none."""
    try:
        with path.open("rb") as held:
            number = 0
            while line := held.readline(MAX_LINE + 1):
                number += 1
                if len(line) > MAX_LINE:
                    raise NoVerdict(f"line {number} of the evidence is too long")
                if not line.endswith(b"\n"):
                    return
                try:
                    made = _record(line)
                except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
                    raise NoVerdict(f"line {number} of the evidence is not a saved head") from None
                yield number, made
    except OSError:
        raise NoVerdict("the evidence cannot be read") from None


def observations(path: Path) -> Iterator[Observation]:
    """The saved heads, each once what came with it did, then those nothing ever came with. A
    clock that went back measures nothing."""
    waiting: dict[str, list[Observation]] = {}
    before = 0
    for number, made in _records(path):
        if isinstance(made, Observation):
            if made.received < before:
                raise NoVerdict(
                    f"this machine's clock went back before line {number} of the evidence: "
                    "no interval across it can be measured"
                )
            before = made.received
            waiting.setdefault(_named(made.note), []).append(made)
            continue
        of, given = made
        if of not in waiting:
            raise NoVerdict(f"line {number} of the evidence is of no head saved before it")
        for head in waiting.pop(of):
            yield replace(head, given=given)
    for heads in waiting.values():
        yield from heads


# -- following ------------------------------------------------------------------------------------


def _address(url: str, what: str) -> httpx.URL:
    """An address as `httpx` reads it, which is what connects to it."""
    try:
        parts = httpx.URL(url)
    except (httpx.InvalidURL, ValueError):
        raise NoVerdict(f"{what} is no address") from None
    named = re.fullmatch(rb"[A-Za-z0-9._:-]+", parts.raw_host)
    if named is None or not (parts.port is None or 0 < parts.port < 65_536):
        raise NoVerdict(f"{what} is no address")
    if parts.userinfo or "?" in url or "#" in url:
        raise NoVerdict(f"{what} holds no credential, query or fragment")
    return parts


def _host(parts: httpx.URL) -> bytes:
    """A host's one name, whatever its letters' case, its last dot or its port."""
    return parts.raw_host.lower().rstrip(b".")


class Engine:
    """The engine's log routes, each read within a cap and a time, with no redirect followed."""

    def __init__(self, url: str, key: str, transport: httpx.BaseTransport | None = None):
        parts = _address(url, "the engine's address")
        local = parts.host in ("127.0.0.1", "localhost", "::1")
        if parts.scheme != "https" and not (parts.scheme == "http" and local):
            raise NoVerdict("the engine is read over https:// (http:// on this machine alone)")
        if not (key.isascii() and key.isprintable()):
            raise NoVerdict(f"what {KEY} holds is no API key")
        self.host = _host(parts)
        self._http = httpx.Client(
            base_url=f"{url.rstrip('/')}/api/log/",
            headers={"Authorization": f"Bearer {key}"},
            transport=transport,
            timeout=TIMEOUT_S,
            follow_redirects=False,
        )

    def close(self) -> None:
        self._http.close()

    def get(self, path: str, cap: int) -> tuple[int, bytes]:
        return _read(self._http, path, cap)

    def proof(self, kept: int, size: int) -> tuple[bytes, ...]:
        """The proof between two sizes, the smaller first: none where one is not known, they are
        equal, or the engine serves none in its form. The step it is given to then says so. No
        answer at all is `NoVerdict`."""
        if 0 in (kept, size) or kept == size:
            return ()
        first, second = sorted((kept, size))
        status, body = self.get(f"proof/consistency?from={first}&to={second}", PROOF_CAP)
        if status != 200:
            return ()
        try:
            said = json.loads(body)["proof"]
            return tuple(base64.b64decode(held, validate=True) for held in said)
        except (ValueError, KeyError, TypeError, RecursionError):
            return ()


def _read(http: httpx.Client, path: str, cap: int) -> tuple[int, bytes]:
    until = time.monotonic() + TIMEOUT_S
    try:
        with http.stream("GET", path) as response:
            if response.status_code not in (200, 202):
                return response.status_code, b""
            taken = bytearray()
            for part in response.iter_bytes():
                taken += part
                if len(taken) > cap or time.monotonic() > until:
                    raise NoVerdict("an answer was past its cap or its time")
            return response.status_code, bytes(taken)
    except (httpx.HTTPError, httpx.InvalidURL) as error:
        raise NoVerdict(f"an address could not be read ({type(error).__name__})") from None


def _refused_read(status: int) -> NoVerdict:
    if status in (401, 403):
        return NoVerdict(f"the engine refused the credential in {KEY} ({status})")
    return NoVerdict(f"the engine served no head ({status})")


class Node:
    """The TypeScript verifier's command line, on files in a folder of its own."""

    def __init__(self, cli: Path, entry: Path):
        if not cli.is_file():
            raise NoVerdict(
                "the TypeScript verifier is not built: npm ci && npm run build in verifiers/log"
            )
        self._cli, self._entry = str(cli), str(entry)

    def run(self, command: str, *given: str) -> tuple[str, str]:
        """Its verdict (`valid`, or a code with its place), and all it printed."""
        asked = ["node", self._cli, command, *given, "--entry", self._entry]
        try:
            ran = subprocess.run(
                asked, capture_output=True, text=True, timeout=VERIFIER_S, check=False
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise NoVerdict(
                f"the TypeScript verifier did not run ({type(error).__name__})"
            ) from None
        first = ran.stdout.partition("\n")[0]
        if ran.returncode == VALID and first.startswith("valid"):
            return "valid", ran.stdout
        if ran.returncode == REFUSED and first.startswith("refused: "):
            return first.removeprefix("refused: "), ran.stdout
        raise NoVerdict(f"the TypeScript verifier gave no verdict (exit {ran.returncode})")


class Follower:
    """Two clients of section 10.3, one a verifier, given the same heads."""

    def __init__(self, folder: Path, entry: TrustEntry, engine: Engine, node: Node, exports: bool):
        self.folder, self.entry, self.engine, self.node = folder, entry, engine, node
        self.exports = exports
        self.python = LogHeads(folder / "python.json")
        self._state = folder / "typescript.json"
        self.evidence = folder / "evidence.jsonl"
        self.printed = ""
        self.owed: dict[str, str] = {}  # the notes saved with nothing after them, oldest first
        if self.evidence.exists():
            for _, made in _records(self.evidence):
                if isinstance(made, Observation):
                    self.owed.setdefault(_named(made.note), made.note)
                else:
                    self.owed.pop(made[0], None)
            self._resumed()

    def _resumed(self) -> None:
        """A follower that lost its state would trust the next head it is served, whatever it
        followed before."""
        if self.kept() == (0, 0) and replayed(observations(self.evidence), self.entry).heads:
            raise NoVerdict(
                "this folder's evidence holds heads, and the verifiers' states that kept them are "
                "gone: put python.json and typescript.json back, or keep this folder as it is and "
                "follow in a new one"
            )

    def kept(self) -> tuple[int, int]:
        """The size of the head each verifier keeps (0: none yet)."""
        head = self._python().head
        try:
            held = json.loads(self._state.read_bytes())["kept"]
            other = None
            if held is not None:
                note = base64.urlsafe_b64decode(held + "=" * (-len(held) % 4)).decode()
                other = head_in(note, self.entry)
        except FileNotFoundError:
            other = None
        except (OSError, ValueError, KeyError, TypeError, RecursionError):
            raise NoVerdict("the TypeScript verifier's state cannot be read") from None
        return (0 if head is None else head.size, 0 if other is None else other.size)

    def _python(self) -> Client:
        try:
            return self.python.state(self.entry)
        except LogCheckFailed as failed:
            raise NoVerdict(str(failed)) from None

    def is_kept(self, note: str) -> bool:
        return note == self._python().note

    def _save(self, line: bytes) -> None:
        """One line of evidence, on the disk when this returns; none of it where it could not be."""
        with _local(), self.evidence.open("ab+", buffering=0) as held:
            end = held.tell()
            if end:
                held.seek(-1, os.SEEK_END)
                if held.read(1) != b"\n":
                    raise NoVerdict(
                        "the evidence ends in a line cut short: remove that line, then run again"
                    )
            try:
                left = memoryview(line)
                while left:
                    left = left[held.write(left) :]
                os.fsync(held.fileno())
            except OSError:
                with contextlib.suppress(OSError):
                    os.ftruncate(held.fileno(), end)
                raise

    def observe(
        self,
        source: str,
        note: str,
        clock: int,
        keys: Callable[[], bytes | None],
        *,
        save: bool = True,
        newest: bool = True,
    ) -> tuple[str, str]:
        """One head, given to each verifier with the log's keys and the proof from the head that
        one keeps. What each says. The head is saved before anything more is asked: one that is
        refused, or that the engine then says nothing of, is evidence too."""
        named = _named(note)
        if save and named not in self.owed:
            self._save(Observation(clock, source, note).line())
            self.owed[named] = note
        log_keys = keys()
        head = head_in(note, self.entry)
        size = 0 if head is None else head.size
        mine, other = self.kept()
        unreached: NoVerdict | None = None
        proof: tuple[bytes, ...] = ()
        try:
            proof = self.engine.proof(mine, size)
        except NoVerdict as none:
            unreached = none
        given = Given(mine, proof, log_keys, newest)
        if unreached is None and named in self.owed:
            self._save(given.line(note))
            del self.owed[named]
        apart = proof
        if other != mine:
            try:
                apart = self.engine.proof(other, size)
            except NoVerdict as none:
                apart, unreached = (), none
        # With no answer, each verifier still says what needs no proof: a signature that fails, a
        # fork at one size, an export that is late.
        try:
            if source == ENGINE:
                outcome = self.python.head(
                    self.entry,
                    note,
                    clock,
                    proof=proof,
                    log_keys=log_keys,
                    newest=newest,
                    exported=self.exports,
                )
            else:
                outcome = self.python.export(self.entry, note, log_keys or b"", clock, proof=proof)
        except LogCheckFailed as failed:
            raise NoVerdict(str(failed)) from None
        seen = Observation(clock, source, note, given)
        said = _said(outcome.code, outcome.at), self._node(seen, given, apart)
        unproved = _said(log_format.CONSISTENCY, size)
        if unreached is not None and unproved in said and set(said) <= {"valid", unproved}:
            raise unreached  # an engine that was not reached is not one that has no proof
        return said

    def _node(self, seen: Observation, given: Given, proof: tuple[bytes, ...]) -> str:
        with tempfile.TemporaryDirectory(dir=self.folder) as made:
            place = Path(made)
            note, keys = seen.note.encode("utf-8", "replace"), given.log_keys
            (place / "proof").write_text(json.dumps({"proof": [_b64(held) for held in proof]}))
            state = self._state if given.newest else place / "state"
            if not given.newest and self._state.exists():
                shutil.copyfile(self._state, state)
            asked = ["--state", str(state), "--now", str(seen.received)]
            if seen.source == ENGINE:
                (place / "head").write_bytes(note)
                asked += ["--head", str(place / "head"), "--proof", str(place / "proof")]
                if keys is not None:
                    (place / "keys").write_bytes(keys)
                    asked += ["--log-keys", str(place / "keys")]
            else:
                (place / "export").mkdir()
                (place / "export" / "checkpoint").write_bytes(note)
                (place / "export" / "log-keys.json").write_bytes(keys or b"")
                asked += ["--export", str(place / "export")]
                asked += ["--export-proof", str(place / "proof")]
            said, printed = self.node.run("follow", *asked)
            if given.newest:
                self.printed = printed
            elif said.startswith(log_format.ROLLED_BACK):
                # The command line takes every head for the newest. This one is an earlier one,
                # shown to be of the same history: the state is left as it was.
                return "valid"
            elif state.exists():
                os.replace(state, self._state)
        return said

    def receipt(self, data: bytes, log_keys: bytes) -> tuple[str, str]:
        """A decision's receipt: its leaf, its payload and its place in the head it names. That
        head is compared with the one kept as any other is (`observe`)."""
        held = self._python().introductions
        try:
            log_format.verify_receipt(data, self.entry, held)
            said = "valid"
        except LogRefused as refused:
            said = _said(refused.code, refused.at)
        with tempfile.TemporaryDirectory(dir=self.folder) as made:
            (Path(made) / "receipt").write_bytes(data)
            (Path(made) / "keys").write_bytes(log_keys)
            files = (str(Path(made) / "receipt"), "--log-keys", str(Path(made) / "keys"))
            return said, self.node.run("verify-receipt", *files)[0]


def exported(
    where: str, engine: Engine, transport: httpx.BaseTransport | None = None
) -> Callable[[str, int], bytes]:
    """What reads a file of the export within a cap, never through the engine: from a folder, or an
    https address on another host."""

    def copied(name: str, cap: int) -> bytes:
        try:
            with (Path(where) / name).open("rb") as held:
                return held.read(cap + 1)
        except (OSError, ValueError):
            raise NoVerdict(f"the export holds no {name} that can be read") from None

    if "://" not in where:
        return copied
    parts = _address(where, "the export's address")
    if parts.scheme != "https" or _host(parts) == engine.host:
        raise NoVerdict("an export is read over https://, from another host than the engine")

    def published(name: str, cap: int) -> bytes:
        with httpx.Client(transport=transport, timeout=TIMEOUT_S, follow_redirects=False) as http:
            status, body = _read(http, f"{where.rstrip('/')}/{name}", cap)
        if status != 200:
            raise NoVerdict(f"the export served no {name} ({status})")
        return body

    return published


@contextlib.contextmanager
def _alone(folder: Path) -> Iterator[None]:
    """One follower of a folder at a time."""
    import fcntl

    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (folder / "lock").open("w") as held:
        try:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise NoVerdict("another follower is using this folder") from None
        yield


@dataclass
class Verdicts:
    """What a run found, as it is printed; its exit is the gravest of them."""

    exit: int = VALID

    def say(self, what: str, said: tuple[str, str]) -> bool:
        """Both verifiers' verdicts on one thing: whether it is valid to both."""
        first, second = said
        if first != second:
            print(f"DISAGREE on {what}: python says {first}, typescript says {second}")
            self.exit = DISAGREE
        elif first != "valid":
            print(f"refused: {what}: {first}")
            self._worse(REFUSED)
        else:
            print(f"valid: {what}")
        return first == second == "valid"

    def late(self, said: str) -> None:
        print(f"late: {said}")
        if self.exit == VALID:
            self.exit = LATE

    def none(self, why: str) -> None:
        print(f"NO VERDICT: {why}", file=sys.stderr)
        if self.exit in (VALID, LATE):
            self.exit = NO_VERDICT

    def _worse(self, code: int) -> None:
        if self.exit != DISAGREE:
            self.exit = code


@_local()
def follow(
    args: argparse.Namespace,
    *,
    clock: Callable[[], int] = now_ms,
    transport: httpx.BaseTransport | None = None,
) -> int:
    key = os.environ.get(KEY, "").strip()
    if not key:
        raise NoVerdict(f"set {KEY} to an API key that may read the log: it is no argument")
    if any(not _DECISION.match(named) for named in args.receipt):
        raise NoVerdict("a receipt is asked for by a decision's id")
    folder = Path(args.folder)
    entry, node = trust_entry(Path(args.entry)), Node(Path(args.verifier), Path(args.entry))
    engine = Engine(args.engine, key, transport)
    found = Verdicts()
    with _alone(folder), contextlib.closing(engine):
        follower = Follower(folder, entry, engine, node, args.export is not None)
        kept = follower.kept()[0]  # a state that cannot be read is said before a head is asked for
        served = _tried(found, lambda: _engine(follower, args, found, clock))
        # An engine that serves nothing does not put the export off.
        if args.export is not None:
            _tried(found, lambda: _export(follower, args.export, found, clock, transport))
        if served:
            _tried(found, lambda: _again(follower, found, clock))
        with contextlib.suppress(NoVerdict):
            kept = follower.kept()[0]
    print(f"kept: {kept or 'none'}")
    for line in follower.printed.splitlines():  # the TypeScript one's own measure of its waits
        if "uncovered" in line:
            print(line)
    return found.exit


def _tried(found: Verdicts, step: Callable[[], None]) -> bool:
    """Whether a step came to an end: one that did not is said, and the next is taken."""
    try:
        with _local():
            step()
    except NoVerdict as none:
        found.none(str(none))
        return False
    return True


def _again(follower: Follower, found: Verdicts, clock: Callable[[], int]) -> None:
    """The heads of earlier runs the engine then said nothing more of, asked about again."""
    keys = functools.cache(lambda: _keys(follower))
    for note in list(follower.owed.values())[:ASKED_AGAIN]:
        seen = follower.observe(ENGINE, note, clock(), keys, save=False, newest=False)
        found.say(f"an earlier head{_size(head_in(note, follower.entry))}, asked again", seen)
    if follower.owed:
        raise NoVerdict(f"{len(follower.owed)} earlier heads are still to be asked about")


def _engine(
    follower: Follower, args: argparse.Namespace, found: Verdicts, clock: Callable[[], int]
) -> None:
    for named in args.receipt:  # before the newest head: a receipt's is no newer
        _tried(found, functools.partial(_receipt, follower, named, found, clock))
    status, body = follower.engine.get("head", HEAD_CAP)
    if status != 200:
        raise _refused_read(status)
    try:
        note = json.loads(body)["note"]
        if not isinstance(note, str):
            raise TypeError
    except (ValueError, KeyError, TypeError, RecursionError):
        raise NoVerdict("the engine's head is not in its form") from None
    received = clock()
    kept = follower.kept()[0]
    said = head_in(note, follower.entry)
    fresh = not follower.is_kept(note)
    seen = follower.observe(ENGINE, note, received, lambda: _keys(follower), save=fresh)
    valid = found.say(f"the engine's head{_size(said)}", seen)
    if said is None:
        return
    if said.size < kept:
        print(f"the engine serves a smaller head than it did: {said.size}, after {kept}")
    age = received - said.time
    if valid and age > args.max_age * 1_000:
        found.late(f"the newest head was signed {age} ms ago: the log is stale, or stopped")


def _size(head: Head | None) -> str:
    return "" if head is None else f" of {head.size}"


def _keys(follower: Follower) -> bytes | None:
    status, body = follower.engine.get("keys", log_format.MAX_KEYS_BYTES)
    return body if status == 200 else None


def _receipt(follower: Follower, named: str, found: Verdicts, clock: Callable[[], int]) -> None:
    status, body = follower.engine.get(
        f"receipts/{quote(named, safe='')}", log_format.MAX_RECEIPT_BYTES
    )
    if status == 202:
        print(f"pending: the receipt of {named}: no signed head covers it yet")
        return
    if status != 200:
        found.none(f"no receipt of {named} ({status})")
        return
    received = clock()
    read, ours = None, False
    with contextlib.suppress(LogRefused):
        read = log_format.read_receipt(body)
        leaf = log_format.decoded(read.entry, follower.entry.kind)
        ours = isinstance(leaf, log_format.EventLeaf) and leaf.subject == named
    keys = functools.cache(lambda: _keys(follower))
    valid = False
    if read is not None:  # whatever the rest of it is worth, its head is one the engine signed
        fresh = not follower.is_kept(read.note)
        compared = follower.observe(ENGINE, read.note, received, keys, save=fresh)
        valid = found.say(f"the head of the receipt of {named}", compared)
    if not ours:  # a receipt of another decision proves nothing of this one
        found.say(f"the receipt of {named}", ("event_hash", "event_hash"))
    elif valid:
        found.say(f"the receipt of {named}", follower.receipt(body, keys() or b""))


def _export(
    follower: Follower,
    where: str,
    found: Verdicts,
    clock: Callable[[], int],
    transport: httpx.BaseTransport | None,
) -> None:
    read = exported(where, follower.engine, transport)
    note = read("checkpoint", log_format.MAX_NOTE_BYTES).decode("utf-8", "replace")
    received = clock()
    last = follower.folder / "last-checkpoint"
    fresh = not last.exists() or last.read_text("utf-8") != note
    seen = follower.observe(
        EXPORT,
        note,
        received,
        lambda: read("log-keys.json", log_format.MAX_KEYS_BYTES),
        save=fresh,
    )
    last.write_text(note, "utf-8")
    found.say(f"the export's checkpoint{_size(head_in(note, follower.entry))}", seen)


# -- the longest time nothing outside covered the log ---------------------------------------------


@dataclass(frozen=True)
class Arrival:
    """A verified head outside the operator's hands, and when it got there by an outside clock."""

    received: int
    size: int
    signed: int

    @property
    def covers_to(self) -> int:
        """What was chained up to here was covered when it arrived. A signed time past the arrival
        is a signer's clock that ran ahead: the head existed when it arrived."""
        return min(self.signed, self.received)


@dataclass(frozen=True)
class Gap:
    before: Arrival
    until: int
    size: int | None = None  # the head that ended it; None: nothing has

    @property
    def ms(self) -> int:
        return max(self.until - self.before.covers_to, 0)

    @property
    def by_outside_clock(self) -> int:
        return max(self.until - self.before.received, 0)

    @property
    def grew(self) -> bool:
        return self.size is None or self.size > self.before.size


@dataclass(frozen=True)
class Timeline:
    """The gaps between one clock's arrivals, the last one open until `until`."""

    arrivals: tuple[Arrival, ...]
    gaps: tuple[Gap, ...]
    open: Gap | None

    @property
    def all(self) -> tuple[Gap, ...]:
        return self.gaps if self.open is None else (*self.gaps, self.open)


def timeline(arrivals: Iterable[Arrival], until: int) -> Timeline:
    """An arrival that covers nothing its earlier ones did not (a head seen again, or an older one
    that came later) ends no gap."""
    advanced: list[Arrival] = []
    gaps = []
    for arrival in sorted(arrivals, key=lambda held: held.received):
        if arrival.received > until + 1_000:  # a store's clock says whole seconds
            raise NoVerdict("a head arrived after the time the coverage is asked at")
        if advanced:
            newest = advanced[-1]
            if (arrival.size, arrival.covers_to) <= (newest.size, newest.covers_to):
                continue
            gaps.append(Gap(newest, arrival.received, arrival.size))
        advanced.append(arrival)
    return Timeline(tuple(advanced), tuple(gaps), Gap(advanced[-1], until) if advanced else None)


@dataclass(frozen=True)
class Replayed:
    """The saved heads, checked again: those that hold, by source; the newest, for a comparison
    with an export; how many were refused, by what was said of each; and how many were never shown
    to be of the others' history, nor of another."""

    engine: tuple[Arrival, ...]
    export: tuple[Arrival, ...]
    heads: dict[int, Head]
    refused: dict[str, int]
    unshown: int


def replayed(seen: Iterable[Observation], entry: TrustEntry) -> Replayed:
    """Each saved head verified and compared with the one its proof is from, at its own time, as
    the follower did: one the engine gave no proof of that holds is refused (`consistency`). A
    late export is measured here, never refused for it.

    A head counts for nothing, and is counted apart, where the comparison cannot be made: nothing
    ever came with it, or its proof is from a head that is not the newest here (a follower that lost
    its state, or heads that were left out). It is then held to the head of its own size alone."""
    client = Client(entry)
    accepted: dict[int, tuple[str, Head]] = {}
    arrived: dict[str, list[Arrival]] = {ENGINE: [], EXPORT: []}
    refused: dict[str, int] = {}
    unshown = newest = 0
    for one in seen:
        claimed = head_in(one.note, entry)
        size = 0 if claimed is None else claimed.size
        given = Given(0, (), None) if one.given is None else one.given
        compared = (
            one.given is not None
            and given.against >= newest
            and (given.against in accepted or (not accepted and given.against == 0))
        )
        note, head = accepted.get(given.against if compared else size, ("", None))
        if head is None and not compared:
            unshown += 1
            continue
        client = replace(client, note=note, head=head)
        outcome = (
            log_format.client_head(
                client,
                one.note,
                one.received,
                proof=given.proof,
                log_keys=given.log_keys,
                newest=given.newest,
            )
            if one.source == ENGINE or one.given is None
            else log_format.client_export(
                client,
                one.note,
                given.log_keys or b"",
                one.received,
                proof=given.proof,
                every=NEVER_STALE,
            )
        )
        client = replace(outcome.client, uncovered=())
        if outcome.code is None:
            assert claimed is not None  # it was verified
            accepted.setdefault(size, (one.note, claimed))
            arrived[one.source].append(Arrival(one.received, size, claimed.time))
            if one.source == ENGINE:
                newest = max(newest, size)
        elif compared or outcome.code == log_format.FORK:
            refused[outcome.code] = refused.get(outcome.code, 0) + 1
        else:
            unshown += 1
    heads = {size: head for size, (_, head) in accepted.items()}
    return Replayed(tuple(arrived[ENGINE]), tuple(arrived[EXPORT]), heads, refused, unshown)


class _Folder:
    """An export's files, each a regular file under it, as a verifier asks for them."""

    def __init__(self, folder: Path):
        self._folder = folder

    def __getitem__(self, name: str) -> bytes:
        with self(name) as held:
            return held.read()

    def __call__(self, name: str) -> IO[bytes]:
        path = self._folder
        for part in name.split("/"):
            path = path / part
            if part in ("", ".", ".."):
                raise KeyError(name)
            if path.is_symlink():  # what it leads to may change, and the copy does not hold it
                raise NoVerdict("the export's copy holds a link: copy the files themselves")
        if not path.is_file():
            raise KeyError(name)
        return path.open("rb")


def tree_root(hashes: Iterable[bytes]) -> bytes:
    """The root over leaf hashes (section 6.1), holding one hash a level."""
    edge: list[tuple[int, bytes]] = []
    for hashed in hashes:
        level = 0
        while edge and edge[-1][0] == level:
            hashed = log_format.node_hash(edge.pop()[1], hashed)
            level += 1
        edge.append((level, hashed))
    root = edge.pop()[1]
    while edge:
        root = log_format.node_hash(edge.pop()[1], root)
    return root


def _leaves(read: _Folder, size: int, count: int) -> Iterator[bytes]:
    """The first `count` leaf hashes of an export of `size`."""
    for number, width in log_format.tile_spans(size):
        tile = read[log_format.tile_path(0, number, width)]
        for place in range(width):
            if number * log_format.TILE_WIDTH + place == count:
                return
            yield tile[place * 32 : place * 32 + 32]


def stored_at(path: Path, notes: Mapping[str, str]) -> dict[str, int | None]:
    """When each head's object was stored, by the store's own clock: a listing as
    `aws s3api list-object-versions` (or `list-objects-v2`) prints it. A store gives whole
    seconds, so the end of the second is taken; of a name's versions, the latest. `None` for a name
    that is listed, but with no version whose `Size` and `ETag` are the head's own (the MD5 of its
    bytes, for an object put whole and not encrypted under a customer's key): what is under
    the name is then not shown to be the head."""
    found: dict[str, int | None] = {}
    try:
        said = json.loads(path.read_bytes())
        for item in [*said.get("Versions", []), *said.get("Contents", [])]:
            named = re.search(r"(?:\A|/)(heads/[0-9]{20}-[0-9]{20})\Z", item["Key"])
            if named is None or named[1] not in notes:
                continue
            at = datetime.fromisoformat(item["LastModified"])
            if at.tzinfo is None:
                raise ValueError
            before = found.setdefault(named[1], None)
            held = notes[named[1]].encode()
            digest = hashlib.md5(held, usedforsecurity=False).hexdigest()
            if item.get("Size") != len(held) or item.get("ETag", "").strip('"') != digest:
                continue
            ms = int(at.timestamp()) * 1_000 + 999
            found[named[1]] = ms if before is None else max(ms, before)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
        raise NoVerdict("the listing cannot be read, or is not a store's") from None
    return found


def _whole(
    folder: Path, entry: TrustEntry, node: Node, saved: Replayed, found: Verdicts
) -> dict[str, tuple[str, Head]]:
    """The heads of a whole export, by their objects' names in a store, where both verifiers accept
    it and it is the history the saved heads are of (none where it is not)."""
    read = _Folder(folder)
    try:
        report = log_format.verify_log(read, entry)
        said = "valid"
    except LogRefused as refused:
        said = _said(refused.code, refused.at)
    if not found.say("the export", (said, node.run("verify-dir", str(folder))[0])):
        return {}
    with read("heads.jsonl") as lines:
        notes = [json.loads(line)["note"] for line in lines]
    heads = {
        f"heads/{head.size:020d}-{head.time:020d}": (note, head)
        for note in notes
        if (head := head_in(note, entry)) is not None
    }
    size = report.leaves
    shared = [held for held in saved.heads if held <= size]
    if not shared:
        print("compared: no saved head is within the export")
        return heads
    newest = saved.heads[max(shared)]  # every other was compared with it, or through it
    if tree_root(_leaves(read, size, newest.size)) != newest.root:
        fork = f"{log_format.FORK} at {newest.size}"
        found.say("the export against the saved heads", (fork, fork))
        return {}
    print(f"compared: the export holds the saved head of {newest.size}")
    return heads


def _told(name: str, line: Timeline) -> None:
    def shown(gap: Gap) -> str:
        ended = "still open" if gap.size is None else f"a head of {gap.size}"
        return (
            f"{gap.ms} ms, from {_at(gap.before.covers_to)} (a head of {gap.before.size}) "
            f"to {_at(gap.until)} ({ended}); {gap.by_outside_clock} ms by the outside clock alone"
        )

    if not line.arrivals:
        print(f"{name}: no head: nothing is covered")
        return
    first = line.arrivals[0]
    print(
        f"{name}: {len(line.arrivals)} heads that cover more than the one before, the first at "
        f"{_at(first.received)} (a head of {first.size}): before that, nothing was covered"
    )
    print(f"{name}: longest: {shown(max(line.all, key=lambda gap: gap.ms))}")
    if growing := [gap for gap in line.gaps if gap.grew]:
        print(f"{name}: longest that added leaves: {shown(max(growing, key=lambda gap: gap.ms))}")
    if line.open is not None:
        print(f"{name}: now: {shown(line.open)}")


ASSUMES = """\
assumes: an interval is as right as the outside clock that measured it: this machine's (outside,
  archive), or the store's (store). Neither is compared with the other.
assumes: a listing is the store's own, made by someone the operator does not control. A head is
  taken for stored where the listing gives its name with the size and the ETag (MD5) of its bytes;
  no object is read.
assumes: each gap starts at a time the operator signed. A signer's clock that was behind makes it
  longer. One that ran ahead hides as much of it as it was ahead, and never the part after the
  head arrived.
assumes: an event is in the first head signed after it. One the operator held back from its log is
  seen only by whoever holds its pending receipt."""


def _bounds(given: Sequence[str]) -> dict[str, int]:
    bounds = {}
    for item in given:
        name, _, seconds = item.partition("=")
        if name not in TIMELINES or not re.fullmatch(r"[1-9][0-9]{0,9}", seconds):
            raise NoVerdict(f"--at-most is one of {', '.join(TIMELINES)}, =, and whole seconds")
        bounds[name] = int(seconds) * 1_000
    return bounds


@_local()
def coverage(args: argparse.Namespace, *, clock: Callable[[], int] = now_ms) -> int:
    if args.evidence is None and args.listing is None:
        raise NoVerdict("--evidence, or a whole --export with the store's --listing, is needed")
    if args.listing is not None and args.export is None:
        raise NoVerdict("--listing goes with the --export whose heads it lists")
    bounds = _bounds(args.at_most)
    until = clock() if args.until is None else _instant(args.until)
    entry = trust_entry(Path(args.entry))
    found = Verdicts()
    seen = () if args.evidence is None else observations(Path(args.evidence))
    saved = replayed(seen, entry)
    for code, count in sorted(saved.refused.items()):
        print(f"refused: {count} saved heads: {code}")
        found.exit = REFUSED
    if saved.unshown:
        found.none(
            f"{saved.unshown} saved heads were never shown to be of the others' history, and cover "
            "nothing: follow again, for the engine to be asked about them"
        )
    lines = {}
    if args.evidence is not None:
        lines["outside"] = timeline([*saved.engine, *saved.export], until)
        lines["archive"] = timeline(saved.export, until)
    if args.export is not None:
        node = Node(Path(args.verifier), Path(args.entry))
        heads = _whole(Path(args.export), entry, node, saved, found)
        if args.listing is not None:
            stored = stored_at(
                Path(args.listing), {name: note for name, (note, _) in heads.items()}
            )
            lines["store"] = timeline(
                [
                    Arrival(at, heads[name][1].size, heads[name][1].time)
                    for name, at in stored.items()
                    if at is not None
                ],
                until,
            )
            if missing := len(heads) - len(stored):
                print(f"store: {missing} of {len(heads)} heads are not in its listing")
            if other := sum(at is None for at in stored.values()):
                print(
                    f"store: {other} of {len(heads)} heads are listed without the size and the "
                    "ETag of their bytes, and count as not stored"
                )
    for name, line in lines.items():
        _told(name, line)
        if not line.arrivals and name != "archive":  # a follower may be given no export
            found.none(f"{name}: no head that holds: nothing is covered")
    for name, most in bounds.items():
        gaps = lines[name].all if name in lines else ()
        if not gaps:
            found.late(f"{name}: nothing covers the log")
        elif max(gap.ms for gap in gaps) > most:
            found.late(f"{name}: a gap is over {most // 1_000} s")
    print(ASSUMES)
    return found.exit


def _instant(text: str) -> int:
    try:
        at = datetime.fromisoformat(text)
        if at.tzinfo is None:
            raise ValueError
        return int(at.timestamp() * 1_000)
    except (ValueError, OverflowError):
        raise NoVerdict("--until is a time with its zone: 2026-01-31T12:00:00Z") from None


def parser() -> argparse.ArgumentParser:
    made = argparse.ArgumentParser(description="An engine's log checked from outside.")
    commands = made.add_subparsers(dest="command", required=True)
    following = commands.add_parser("follow", help="read the engine's newest head and check it")
    following.add_argument("--engine", required=True, help="the engine's address")
    following.add_argument("--folder", required=True, help="this follower's own folder")
    following.add_argument("--receipt", action="append", default=[], metavar="DECISION")
    following.add_argument(
        "--max-age", type=int, default=MAX_AGE_S, help=f"seconds (default: {MAX_AGE_S})"
    )
    covering = commands.add_parser("coverage", help="the longest time nothing outside covered")
    covering.add_argument("--evidence", help="a follower's evidence.jsonl")
    covering.add_argument("--listing", help="the store's listing of its objects, in JSON")
    covering.add_argument("--until", help="the time to measure to (default: now)")
    covering.add_argument(
        "--at-most", action="append", default=[], metavar="TIMELINE=SECONDS", help="exit 22 past it"
    )
    for command in (following, covering):
        command.add_argument("--entry", required=True, help="the log's root trust entry, in JSON")
        command.add_argument("--export", help="the log's export")
        command.add_argument("--verifier", default=str(VERIFIER), help="the built cli.js")
    return made


def main(argv: Sequence[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        return follow(args) if args.command == "follow" else coverage(args)
    except NoVerdict as none:
        print(f"NO VERDICT: {none}", file=sys.stderr)
        return NO_VERDICT


if __name__ == "__main__":
    sys.exit(main())
