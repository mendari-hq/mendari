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
and saves each new head there with this machine's clock (`evidence.jsonl`) before either verifier
reads it. The API key comes from the environment (`MENDARI_LOG_READER_KEY`), never an argument,
and is not printed or saved. With `--receipt <decision id>` it also checks that decision's receipt.

**`coverage`** opens no connection. It replays the saved heads, and says the longest time what the
log held was in the operator's hands alone. Three timelines, each by one outside clock:

- `outside`: every head this follower saved;
- `archive`: the checkpoints it read from the export, and nothing the engine served;
- `store`: the heads of a whole export (checked by both verifiers), each at the time the store's
  own listing gives its object (`aws s3api list-object-versions`).

A head proves its first `size` leaves existed when it left the operator. So what was chained just
after a head was signed is uncovered until the next newer head is outside: a gap runs from the
earlier head's signed time (its arrival, where that is sooner) to the later one's arrival. The
operator's clock can make a gap longer, and hides at most as much of one as it ran ahead. The same
gap by the outside clock alone, arrival to arrival, is printed beside it.

Exit: 0 nothing wrong, 2 misused or no verdict, 20 refused by both verifiers (or by the one that
reads), 21 the verifiers disagree, 22 late (a head older than `--max-age`, a gap over
`--at-most`)."""

from __future__ import annotations

import argparse
import base64
import contextlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import IO
from urllib.parse import quote, urlsplit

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
MAX_LINE = 16 * 1_024 * 1_024  # of evidence: a note and the longest key document in base64
_DECISION = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")


class NoVerdict(Exception):
    """The check could not be made: nothing is said of the log."""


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
    except (OSError, ValueError, TypeError):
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


@dataclass(frozen=True)
class Observation:
    """One head as it left the operator: when, by this machine's clock; from the engine or its
    export; the note; the size of the head its proof is from (0: none kept); and what came with
    it."""

    received: int
    source: str
    note: str
    against: int = 0
    proof: tuple[bytes, ...] = ()
    log_keys: bytes | None = None

    def line(self) -> bytes:
        keys = None if self.log_keys is None else _b64(self.log_keys)
        document = {
            "received": self.received,
            "source": self.source,
            "note": self.note,
            "against": self.against,
            "proof": [_b64(hashed) for hashed in self.proof],
            "log_keys": keys,
        }
        return json.dumps(document).encode() + b"\n"


def _observation(line: bytes) -> Observation:
    said = json.loads(line)
    proof = tuple(base64.b64decode(held, validate=True) for held in said["proof"])
    keys = said["log_keys"]
    made = Observation(
        said["received"],
        said["source"],
        said["note"],
        said["against"],
        proof,
        None if keys is None else base64.b64decode(keys, validate=True),
    )
    whole = (made.received, made.against)
    if not all(type(number) is int and number >= 0 for number in whole):
        raise ValueError
    if made.source not in (ENGINE, EXPORT) or not isinstance(made.note, str):
        raise ValueError
    return made


def observations(path: Path) -> Iterator[Observation]:
    """The saved heads, in the order they were saved. A last line with no end is a save cut
    short, and is no observation. A clock that went back measures nothing."""
    try:
        with path.open("rb") as held:
            before, number = 0, 0
            while line := held.readline(MAX_LINE + 1):
                number += 1
                if len(line) > MAX_LINE:
                    raise NoVerdict(f"line {number} of the evidence is too long")
                if not line.endswith(b"\n"):
                    return
                try:
                    made = _observation(line)
                except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
                    raise NoVerdict(f"line {number} of the evidence is not a saved head") from None
                if made.received < before:
                    raise NoVerdict(
                        f"this machine's clock went back before line {number} of the evidence: "
                        "no interval across it can be measured"
                    )
                before = made.received
                yield made
    except OSError:
        raise NoVerdict("the evidence cannot be read") from None


# -- following ------------------------------------------------------------------------------------


class Engine:
    """The engine's log routes, each read within a cap and a time, with no redirect followed."""

    def __init__(self, url: str, key: str, transport: httpx.BaseTransport | None = None):
        parts = urlsplit(url)
        local = parts.hostname in ("127.0.0.1", "localhost", "::1")
        if parts.scheme != "https" and not (parts.scheme == "http" and local):
            raise NoVerdict("the engine is read over https:// (http:// on this machine alone)")
        if parts.username or parts.password or parts.query or parts.fragment:
            raise NoVerdict("the engine's address holds no credential, query or fragment")
        self.host = (parts.hostname, parts.port)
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
        equal, or the engine serves none in its form. The step it is given to then says so."""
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
    except httpx.HTTPError as error:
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

    def kept(self) -> tuple[int, int]:
        """The size of the head each verifier keeps (0: none yet)."""
        head = self.python.state(self.entry).head
        try:
            held = json.loads(self._state.read_bytes())["kept"]
        except FileNotFoundError:
            held = None
        except (OSError, ValueError, KeyError, TypeError):
            raise NoVerdict("the TypeScript verifier's state cannot be read") from None
        other = None
        if held is not None:
            note = base64.urlsafe_b64decode(held + "=" * (-len(held) % 4)).decode()
            other = head_in(note, self.entry)
        return (0 if head is None else head.size, 0 if other is None else other.size)

    def _save(self, seen: Observation) -> None:
        """Kept before any verifier reads it: a head that is refused is evidence too."""
        with self.evidence.open("ab+") as held:
            if held.tell():
                held.seek(-1, os.SEEK_END)
                if held.read(1) != b"\n":
                    raise NoVerdict(
                        "the evidence ends in a line cut short: remove that line, then run again"
                    )
            held.write(seen.line())
            held.flush()
            os.fsync(held.fileno())

    def observe(
        self, source: str, note: str, log_keys: bytes | None, clock: int, *, save: bool = True
    ) -> tuple[str, str]:
        """One head, given to each verifier with the proof from the head that one keeps. What
        each says."""
        head = head_in(note, self.entry)
        size = 0 if head is None else head.size
        mine, other = self.kept()
        proof = self.engine.proof(mine, size)
        apart = proof if other == mine else self.engine.proof(other, size)
        seen = Observation(clock, source, note, mine, proof, log_keys)
        if save:
            self._save(seen)
        try:
            if source == ENGINE:
                outcome = self.python.head(
                    self.entry,
                    note,
                    clock,
                    proof=proof,
                    log_keys=log_keys,
                    newest=True,
                    exported=self.exports,
                )
            else:
                outcome = self.python.export(self.entry, note, log_keys or b"", clock, proof=proof)
        except LogCheckFailed as failed:
            raise NoVerdict(str(failed)) from None
        return _said(outcome.code, outcome.at), self._node(source, seen, apart)

    def _node(self, source: str, seen: Observation, proof: tuple[bytes, ...]) -> str:
        with tempfile.TemporaryDirectory(dir=self.folder) as made:
            place = Path(made)
            note, keys = seen.note.encode("utf-8", "replace"), seen.log_keys
            (place / "proof").write_text(json.dumps({"proof": [_b64(held) for held in proof]}))
            given = ["--state", str(self._state), "--now", str(seen.received)]
            if source == ENGINE:
                (place / "head").write_bytes(note)
                given += ["--head", str(place / "head"), "--proof", str(place / "proof")]
                if keys is not None:
                    (place / "keys").write_bytes(keys)
                    given += ["--log-keys", str(place / "keys")]
            else:
                (place / "export").mkdir()
                (place / "export" / "checkpoint").write_bytes(note)
                (place / "export" / "log-keys.json").write_bytes(keys or b"")
                given += ["--export", str(place / "export")]
                given += ["--export-proof", str(place / "proof")]
            said, self.printed = self.node.run("follow", *given)
        return said

    def receipt(self, data: bytes, log_keys: bytes) -> tuple[str, str]:
        """A decision's receipt: its leaf, its payload and its place in the head it names. That
        head is compared with the one kept as any other is (`observe`)."""
        held = self.python.state(self.entry).introductions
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


def exported(where: str, engine: Engine, transport: httpx.BaseTransport | None = None) -> list[str]:
    """The export's `checkpoint`, then the `log-keys.json` that covers it, never through the
    engine: from a folder, or an https address on another host."""
    names = {"checkpoint": log_format.MAX_NOTE_BYTES, "log-keys.json": log_format.MAX_KEYS_BYTES}
    if "://" not in where:
        try:
            return [(Path(where) / name).read_text("utf-8", "replace") for name in names]
        except OSError:
            raise NoVerdict("the export holds no checkpoint that can be read") from None
    parts = urlsplit(where)
    if parts.scheme != "https" or (parts.hostname, parts.port) == engine.host:
        raise NoVerdict("an export is read over https://, from another host than the engine")
    with httpx.Client(transport=transport, timeout=TIMEOUT_S, follow_redirects=False) as http:
        found = []
        for name, cap in names.items():
            status, body = _read(http, f"{where.rstrip('/')}/{name}", cap)
            if status != 200:
                raise NoVerdict(f"the export served no {name} ({status})")
            found.append(body.decode("utf-8", "replace"))
    return found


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
        try:
            _engine(follower, args, found, clock)
        except NoVerdict as none:  # an engine that serves nothing does not put the export off
            found.none(str(none))
        if args.export is not None:
            try:
                _export(follower, args.export, found, clock, transport)
            except NoVerdict as none:
                found.none(str(none))
        kept = follower.kept()[0]
    print(f"kept: {kept or 'none'}")
    for line in follower.printed.splitlines():  # the TypeScript one's own measure of its waits
        if "uncovered" in line:
            print(line)
    return found.exit


def _engine(
    follower: Follower, args: argparse.Namespace, found: Verdicts, clock: Callable[[], int]
) -> None:
    for named in args.receipt:  # before the newest head: a receipt's is no newer
        _receipt(follower, named, found, clock)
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
    kept = follower.python.state(follower.entry)
    said = head_in(note, follower.entry)
    seen = follower.observe(ENGINE, note, _keys(follower), received, save=note != kept.note)
    valid = found.say(f"the engine's head{_size(said)}", seen)
    if said is None:
        return
    if kept.head is not None and said.size < kept.head.size:
        print(f"the engine serves a smaller head than it did: {said.size}, after {kept.head.size}")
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
    keys = _keys(follower)
    try:
        read = log_format.read_receipt(body)
        leaf = log_format.decoded(read.entry, follower.entry.kind)
        ours = isinstance(leaf, log_format.EventLeaf) and leaf.subject == named
    except LogRefused:
        ours = False
    if not ours:  # a receipt of another decision proves nothing of this one
        found.say(f"the receipt of {named}", ("event_hash", "event_hash"))
        return
    compared = follower.observe(
        ENGINE,
        read.note,
        keys,
        clock(),
        save=read.note != follower.python.state(follower.entry).note,
    )
    if found.say(f"the head of the receipt of {named}", compared):
        found.say(f"the receipt of {named}", follower.receipt(body, keys or b""))


def _export(
    follower: Follower,
    where: str,
    found: Verdicts,
    clock: Callable[[], int],
    transport: httpx.BaseTransport | None,
) -> None:
    note, keys = exported(where, follower.engine, transport)
    last = follower.folder / "last-checkpoint"
    fresh = not last.exists() or last.read_text("utf-8") != note
    received = clock()
    seen = follower.observe(EXPORT, note, keys.encode(), received, save=fresh)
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
    with an export; and how many did not, by what was said of each."""

    engine: tuple[Arrival, ...]
    export: tuple[Arrival, ...]
    heads: dict[int, Head]
    refused: dict[str, int]
    unproved: int


def replayed(seen: Iterable[Observation], entry: TrustEntry) -> Replayed:
    """Each saved head verified and compared with the one its proof is from, at its own time. A
    head whose proof shows nothing (`consistency`: the engine may only have served none) counts
    for nothing, and is counted apart. A late export is measured here, never refused for it."""
    client = Client(entry)
    accepted: dict[int, tuple[str, Head]] = {}
    arrived: dict[str, list[Arrival]] = {ENGINE: [], EXPORT: []}
    refused: dict[str, int] = {}
    unproved = 0
    for one in seen:
        # The proof is from the head the follower kept then: one it lost a step after is compared
        # through the same head, itself accepted here.
        # One kept by a follower that kept nothing yet is compared with the heads here where one is
        # of its size, and with none otherwise: whether they are one history is then not shown.
        claimed = head_in(one.note, entry)
        base = one.against or (0 if claimed is None else claimed.size)
        note, head = accepted.get(base, ("", None))
        if head is None and (one.against or accepted):
            unproved += 1
            continue
        client = replace(client, note=note, head=head)
        outcome = (
            log_format.client_head(
                client, one.note, one.received, proof=one.proof, log_keys=one.log_keys, newest=True
            )
            if one.source == ENGINE
            else log_format.client_export(
                client,
                one.note,
                one.log_keys or b"",
                one.received,
                proof=one.proof,
                every=NEVER_STALE,
            )
        )
        client = replace(outcome.client, uncovered=())
        if outcome.code in (log_format.CONSISTENCY, log_format.TOO_LARGE):
            unproved += 1
        elif outcome.code is not None:
            refused[outcome.code] = refused.get(outcome.code, 0) + 1
        else:
            said = head_in(one.note, entry)
            assert said is not None  # it was verified
            accepted.setdefault(said.size, (one.note, said))
            arrived[one.source].append(Arrival(one.received, said.size, said.time))
    heads = {size: head for size, (_, head) in accepted.items()}
    return Replayed(tuple(arrived[ENGINE]), tuple(arrived[EXPORT]), heads, refused, unproved)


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
            if part in ("", ".", "..") or path.is_symlink():
                raise KeyError(name)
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


def stored_at(path: Path) -> dict[str, int]:
    """When each head's object was stored, by the store's own clock: a listing as
    `aws s3api list-object-versions` (or `list-objects-v2`) prints it. A store gives whole
    seconds, so the end of the second is taken; of a name's versions, the latest."""
    try:
        said = json.loads(path.read_bytes())
        found: dict[str, int] = {}
        for item in [*said.get("Versions", []), *said.get("Contents", [])]:
            named = re.search(r"(?:\A|/)(heads/[0-9]{20}-[0-9]{20})\Z", item["Key"])
            if named is None:
                continue
            at = datetime.fromisoformat(item["LastModified"])
            if at.tzinfo is None:
                raise ValueError
            ms = int(at.timestamp()) * 1_000 + 999
            found[named[1]] = max(ms, found.get(named[1], 0))
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
        raise NoVerdict("the listing cannot be read, or is not a store's") from None
    return found


def _whole(
    folder: Path, entry: TrustEntry, node: Node, saved: Replayed, found: Verdicts
) -> list[Head]:
    """The heads of a whole export both verifiers accept, which is the history the saved heads
    are of (none where it is not)."""
    read = _Folder(folder)
    try:
        report = log_format.verify_log(read, entry)
        said = "valid"
    except LogRefused as refused:
        said = _said(refused.code, refused.at)
    if not found.say("the export", (said, node.run("verify-dir", str(folder))[0])):
        return []
    with read("heads.jsonl") as lines:
        heads = [head_in(json.loads(line)["note"], entry) for line in lines]
    size = report.leaves
    shared = [held for held in saved.heads if held <= size]
    if not shared:
        print("compared: no saved head is within the export")
        return [head for head in heads if head is not None]
    newest = saved.heads[max(shared)]  # every other was compared with it, or through it
    if tree_root(_leaves(read, size, newest.size)) != newest.root:
        fork = f"{log_format.FORK} at {newest.size}"
        found.say("the export against the saved heads", (fork, fork))
        return []
    print(f"compared: the export holds the saved head of {newest.size}")
    return [head for head in heads if head is not None]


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
    if saved.unproved:
        print(f"unproved: {saved.unproved} saved heads had no proof that held, and cover nothing")
    lines = {}
    if args.evidence is not None:
        lines["outside"] = timeline([*saved.engine, *saved.export], until)
        lines["archive"] = timeline(saved.export, until)
    if args.export is not None:
        node = Node(Path(args.verifier), Path(args.entry))
        heads = _whole(Path(args.export), entry, node, saved, found)
        if args.listing is not None:
            stored = stored_at(Path(args.listing))
            names = {f"heads/{head.size:020d}-{head.time:020d}": head for head in heads}
            lines["store"] = timeline(
                [Arrival(stored[n], h.size, h.time) for n, h in names.items() if n in stored],
                until,
            )
            if missing := len(names.keys() - stored.keys()):
                print(f"store: {missing} of {len(names)} heads are not in its listing")
    for name, line in lines.items():
        _told(name, line)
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
