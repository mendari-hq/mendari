# SPDX-License-Identifier: Apache-2.0
"""What someone with no key of a log can make of its introductions (`docs/spec/log.md` §7.4).

An introduction names the hash of the entry it was made against, so of one signer's introductions
the lists that hold are those that start at one of its entries and go on in its order, up to
wherever they are cut. Here an honest signer turns its keys over (keys of both algorithms, keys
that come back), with the same keys on a log of the other kind and on another origin, and an
attacker serves a client anything made of those notes, of its own key's and of their lines. No
client is shown a fork or takes an introduction out of its place, and no head is accepted with
fewer signatures than the entry of an honest list asks for."""

from __future__ import annotations

import dataclasses
import functools
import itertools
import json
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA65PrivateKey
from hypothesis import given
from hypothesis import strategies as st

from mendari import log_format as lf

ORIGIN, ELSEWHERE = "log.example/mendari/log", "other.example/mendari/log"
NOW = 1_800_000_000_000
SIZE = 100  # of every head here: past every introduction
KEYS: dict[str, Ed25519PrivateKey | MLDSA65PrivateKey] = {
    **{name: Ed25519PrivateKey.from_private_bytes(name.encode() * 32) for name in "abct"},
    **{name: MLDSA65PrivateKey.from_seed_bytes(name.encode() * 32) for name in "xyu"},
}
HONEST, THIEF = "abcxy", "tu"
Turns = tuple[tuple[int, str], ...]


@dataclasses.dataclass(frozen=True)
class Signer:
    """A log's entries, its root first, and the introduction that made each of the others."""

    entries: tuple[lf.TrustEntry, ...]
    notes: tuple[str, ...]


def names_of(entry: lf.TrustEntry) -> list[str]:
    return [name for name in KEYS if lf.public_of(entry.origin, KEYS[name]) in entry.keys]


def introduction(entry: lf.TrustEntry, start: int, new: str, by: str) -> str:
    text = lf.introduction_text(entry, start, lf.public_of(entry.origin, KEYS[new]), NOW)
    return lf.signed(text, entry.origin, [KEYS[name] for name in by])


@functools.lru_cache(maxsize=256)
def signer(origin: str, kind: str, root: str, turns: Turns) -> Signer:
    texts = [lf.key_text(lf.public_of(origin, KEYS[name])) for name in root]
    entries, notes = [lf.trust_entry(origin, kind, 1, texts)], []
    for start, new in turns:
        by = "".join(dict.fromkeys([*names_of(entries[-1]), new]))
        notes.append(introduction(entries[-1], start, new, by))
        entries.append(lf.introduced(entries[-1], lf.read_introduction(notes[-1])))
    return Signer(tuple(entries), tuple(notes))


def served(root: lf.TrustEntry, notes: list[str]) -> bytes:
    document = {
        "format": "mendari.log-keys/1",
        "origin": root.origin,
        "kind": root.kind,
        "root": {"from": root.start, "keys": [lf.key_text(key) for key in root.keys]},
        "introductions": notes,
    }
    return json.dumps(document).encode()


def spliced(one: str, other: str, place: int) -> str:
    """One note with the line at `place` another's, its signature lines included."""
    lines, others = one.split("\n"), other.split("\n")
    lines[place % len(lines)] = others[place % len(others)]
    return "\n".join(lines)


def glued(one: str, other: str) -> str:
    """One note's text over both notes' signature lines."""
    return one + other.rpartition("\n\n")[2]


def countersigned(note: str, thief: str) -> str:
    """A note with the line of a key that is nobody's, over the note's own text: a list whose root
    is that key holds it, but for the entry it names."""
    return glued(note, lf.signed(lf.read_note(note).text, ORIGIN, [KEYS[thief]]))


@st.composite
def histories(draw: st.DrawFn) -> tuple[str, Turns]:
    root = draw(st.sampled_from(["a", "a", "ax", "x"]))
    starts = sorted(draw(st.sets(st.integers(2, 40), max_size=5)))
    return root, tuple((start, draw(st.sampled_from(HONEST))) for start in starts)


@st.composite
def altered(draw: st.DrawFn, ours: Signer, others: list[Signer]) -> bytes:
    """A key document as someone with no key of the log may make one."""
    foreign = [note for other in others for note in other.notes]
    entries = [*ours.entries, *(entry for other in others for entry in other.entries)]
    entries += [signer(ORIGIN, "engine", thief, ()).entries[0] for thief in THIEF]
    foreign += [countersigned(note, thief) for note in ours.notes for thief in THIEF]
    for entry in ours.entries:
        new, start = draw(st.sampled_from(THIEF)), entry.start + draw(st.integers(1, 9))
        foreign.append(introduction(entry, start, new, new))
    pool = st.sampled_from([*ours.notes, *foreign])
    notes = list(
        ours.notes[draw(st.integers(0, len(ours.notes))) :] if draw(st.booleans()) else ours.notes
    )
    for _ in range(draw(st.integers(0, 4))):
        at = draw(st.integers(0, max(len(notes) - 1, 0)))
        change = draw(st.sampled_from(["drop", "turn", "repeat", "add", "line", "glue", "char"]))
        if change == "add" or not notes:
            notes.insert(at, draw(pool))
        elif change == "drop":
            del notes[at]
        elif change == "turn":
            notes.insert(draw(st.integers(0, len(notes) - 1)), notes.pop(at))
        elif change == "repeat":
            notes.insert(draw(st.integers(0, len(notes))), notes[at])
        elif change == "line":
            notes[at] = spliced(notes[at], draw(pool), draw(st.integers(0, 9)))
        elif change == "glue":
            notes[at] = glued(notes[at], draw(pool))
        else:
            place = draw(st.integers(0, len(notes[at]) - 1))
            letter = draw(st.sampled_from("0123456789abAB=+ \n"))
            notes[at] = notes[at][:place] + letter + notes[at][place + 1 :]
    root = draw(st.sampled_from([ours.entries[0], ours.entries[0], *entries]))
    if draw(st.integers(0, 4)) == 0:
        root = dataclasses.replace(root, start=draw(st.integers(1, 41)))
    if draw(st.integers(0, 4)) == 0:
        root = dataclasses.replace(root, keys=draw(st.sampled_from(entries)).keys)
    if draw(st.integers(0, 4)) == 0:
        root = dataclasses.replace(root, origin=ORIGIN, kind="engine")
    return served(root, notes)


def texts(introductions: tuple[lf.Introduction, ...] | list[lf.Introduction]) -> list[str]:
    return [held.text for held in introductions]


def check_accepted(data: bytes, entry: lf.TrustEntry, ours: Signer) -> bool:
    """Whether a document holds against an entry: then it starts at one of the signer's entries,
    no later than that one, and goes on as the signer did, to that entry at least."""
    try:
        held = lf.checked_keys(data, entry)
    except lf.LogRefused:
        return False
    first = ours.entries.index(held.root)
    said = [lf.read_note(note).text for note in ours.notes]
    assert texts(held.introductions) == said[first : first + len(held.introductions)]
    assert first <= ours.entries.index(entry) <= first + len(held.introductions)
    return True


@given(histories(), st.data())
def test_no_list_made_without_a_key_is_a_fork_or_out_of_the_signer_s_order(
    history: tuple[str, Turns], data: Any
) -> None:
    root, turns = history
    ours = signer(ORIGIN, "engine", root, turns)
    said = [lf.read_note(note).text for note in ours.notes]
    others = [signer(ORIGIN, "registry", root, turns), signer(ELSEWHERE, "engine", root, turns)]
    own = data.draw(st.integers(0, len(turns)), label="the trust entry")
    client = lf.Client(ours.entries[own])
    held = data.draw(st.none() | st.integers(own, len(turns)), label="the list held")
    head = lf.head_text(lf.Head(ORIGIN, SIZE, bytes(32), NOW))
    whole = lf.signed(head, ORIGIN, [KEYS[name] for name in names_of(ours.entries[-1])])
    if held is not None:
        listed = served(ours.entries[0], list(ours.notes[:held]))
        client = lf.client_head(client, whole, NOW, log_keys=listed).client
        assert texts(client.introductions) == said[own:held]
    for _ in range(data.draw(st.integers(1, 3), label="lists served")):
        document = data.draw(altered(ours, others))
        accepted = check_accepted(document, client.entry, ours)
        by = data.draw(st.sets(st.sampled_from(names_of(ours.entries[-1])), min_size=1))
        sent = lf.signed(head, ORIGIN, [KEYS[name] for name in sorted(by)])
        before = client
        if data.draw(st.booleans(), label="from an export"):
            outcome = lf.client_export(client, sent, document, NOW)
        else:
            outcome = lf.client_head(client, sent, NOW, log_keys=document)
        client = outcome.client
        assert outcome.code != "fork" and client.evidence is None
        taken = texts(client.introductions)
        assert taken == said[own : own + len(taken)]
        assert len(taken) >= len(before.introductions)
        if not accepted:
            assert outcome.code is not None and client == before
        if outcome.code is None:
            assert set(names_of(ours.entries[own + len(taken)])) <= by
    # Whatever it was served, it takes the honest list after, and the head of that.
    outcome = lf.client_head(client, whole, NOW, log_keys=served(ours.entries[0], list(ours.notes)))
    assert outcome.code is None and texts(outcome.client.introductions) == said[own:]


TURNED: list[tuple[str, Turns]] = [
    ("a", ((6, "x"), (12, "b"), (20, "c"))),  # a companion added, then the key replaced
    ("a", ((6, "b"), (12, "a"), (20, "b"))),  # a key that comes back
    ("a", ((6, "a"), (12, "a"), (20, "a"))),  # one key, introduced again
    ("ax", ((6, "y"), (12, "x"), (20, "b"))),
]


@pytest.mark.parametrize(("root", "turns"), TURNED)
def test_of_every_list_of_the_signer_s_notes_only_its_own_cut_hold(root: str, turns: Turns) -> None:
    """Each list of up to four of its notes and of those its keys signed for a log of the other
    kind, under each of its entries as the root, against each of its entries."""
    ours = signer(ORIGIN, "engine", root, turns)
    hub = signer(ORIGIN, "registry", root, turns)
    pool = [*ours.notes, *hub.notes]
    valid = {entry: set[tuple[int, tuple[str, ...]]]() for entry in ours.entries}
    for length in range(5):
        for listed in itertools.product(pool, repeat=length):
            for first, start in enumerate(ours.entries):
                document = served(start, list(listed))
                if not check_accepted(document, start, ours):
                    continue  # nor does it against a later entry: the same checks come first
                for entry in ours.entries:
                    if check_accepted(document, entry, ours):
                        valid[entry].add((first, listed))
    for own, entry in enumerate(ours.entries):
        assert valid[entry] == {
            (first, ours.notes[first:last])
            for first in range(own + 1)
            for last in range(own, len(ours.notes) + 1)
        }


@pytest.mark.parametrize(("root", "turns"), TURNED)
def test_no_root_of_another_key_leads_to_an_entry_of_the_signer(root: str, turns: Turns) -> None:
    """An attacker's key in the place of an entry's own, and its line on the notes that follow."""
    ours = signer(ORIGIN, "engine", root, turns)
    for thief, (first, entry) in itertools.product(THIEF, enumerate(ours.entries[:-1])):
        stolen = dataclasses.replace(entry, keys=(lf.public_of(ORIGIN, KEYS[thief]),))
        notes = [countersigned(ours.notes[first], thief), *ours.notes[first + 1 :]]
        assert check_accepted(served(entry, notes), ours.entries[first + 1], ours)
        for later in ours.entries[first + 1 :]:
            assert not check_accepted(served(stolen, notes), later, ours)
