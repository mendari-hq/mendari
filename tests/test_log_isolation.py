# SPDX-License-Identifier: Apache-2.0
"""What each caller of a served engine learns of its log, and what it cannot (docs/spec/log.md
section 12; docs/engineering-standard.md, statement 6): nobody signed in, a key that is not one, a
log reader's key (a viewer's), a decide-scoped one, a FHIR-scoped one, a reviewer and an
administrator of one organization, while another organization decides in the same tree.

`tests/test_log_tenancy.py` holds what each route serves; this file asks the real `mendari serve`
with sign-in on, every route by every caller, and looks for the other organization in each answer.
Every message, agent, person and key is synthetic."""

from __future__ import annotations

import base64
import json
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from mendari import log_format
from tests.support.log_http import REFILL
from tests.support.log_tables import direct
from tests.support.served_engine import Served

UNKNOWN = "00000000-0000-4000-8000-000000000000"
READERS = ("service", "reader", "reviewer", "admin")
SCOPED = ("decides", "fhir")


class Told:
    """The served engine, north's and south's decisions in it, and what south's are known by."""

    def __init__(self, engine: Served):
        self.engine = engine
        self.north = engine.decide("north", REFILL)["id"]
        self.before = engine.size()
        self.south = [engine.decide("south", REFILL)["id"] for _ in range(2)]
        self.after = engine.size()
        self.north_again = engine.decide("north", REFILL)["id"]
        self.size = engine.size()
        with direct(engine.target) as db:
            rows = db.all(
                "SELECT e.hash, e.decision_id FROM log_leaves l JOIN audit_events e "
                "ON e.seq = l.seq WHERE l.org = 'south'"
            )
        self.events = [row[0] for row in rows]
        # An entry holds each in a form of its own: text in an answer, bytes in a bundle.
        texts = {"south", *self.south, *self.events, *(row[1] for row in rows)}
        self.marks = [text.encode() for text in texts] + [bytes.fromhex(h) for h in self.events]

    def get(self, path: str, who: str | None) -> httpx.Response:
        return self.engine.get(f"/api/log/{path}", who)

    def paths(self) -> dict[str, str]:
        """One address of each route, all of which answer an administrator of north but `entries`
        (the whole tree's, open mode's alone)."""
        leaves = self.get("stream?limit=1024", "admin:north").json()["leaves"]
        return {
            "head": "head",
            "keys": "keys",
            "receipt": f"receipts/{self.north}",
            "proof": f"proof/consistency?from={self.before}&to={self.size}",
            "tile": f"tile/0/000.p/{self.size}",
            "stream": "stream?limit=1024",
            "archive": "archive",
            "bundle": f"tile/org/000.p/{len(leaves)}",
            "entries": f"tile/entries/000.p/{self.size}",
        }


@pytest.fixture
def told(
    db_target: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    prepare_child_store: Callable[[str | Path], None],
) -> Iterator[Told]:
    engine = Served(db_target, tmp_path, monkeypatch, prepare_child_store)
    try:
        engine.start()
        yield Told(engine)
    finally:
        engine.close()


def _said(answer: httpx.Response) -> tuple[int, Any, dict[str, str]]:
    """An answer without what names the request: its status, body and headers."""
    body = answer.json()
    body.pop("request_id", None)
    apart = ("date", "x-request-id", "content-length")
    return answer.status_code, body, {k: v for k, v in answer.headers.items() if k not in apart}


def _entries(name: str, answer: httpx.Response) -> list[bytes]:
    """The entries an answer carries, which its text holds in base64."""
    if name == "bundle":
        width = int(answer.url.path.rpartition("/")[2])
        return [entry for _, entry in log_format.read_org_bundle(answer.content, width)]
    if name == "receipt":
        return [base64.b64decode(answer.json()["leaf"])]
    if name == "stream":
        return [base64.b64decode(leaf["leaf"]) for leaf in answer.json()["leaves"]]
    return []


def test_each_route_answers_those_it_is_for_and_names_no_other_organization(told: Told) -> None:
    paths = told.paths()
    anyones = {"head", "keys", "receipt", "proof", "tile"}
    expected = {
        **{who: dict.fromkeys(anyones, 200) for who in ("service", "reader", "reviewer")},
        "admin": {**dict.fromkeys(paths, 200), "entries": 404},
        # It asked for no decision here, and is told no more of north's than of one unknown.
        "decides": {"receipt": 404},
        "fhir": {},
    }
    followed = False
    for role, answers in expected.items():
        for name, path in paths.items():
            answer = told.get(path, f"{role}:north")
            assert answer.status_code == answers.get(name, 403), (role, name, answer.text)
            assert answer.headers["cache-control"] == "no-store"
            held = answer.content + repr(sorted(answer.headers.items())).encode()
            if answer.status_code == 200:
                entries = _entries(name, answer)
                assert bool(entries) == (name in ("receipt", "stream", "bundle"))
                for entry in entries:
                    # Its `prev_hash` is the event before it in the deployment's one chain,
                    # whoever's: a hash, which no route answers for (the test below).
                    leaf = log_format.decoded(entry, log_format.ENGINE_LOG)
                    assert isinstance(leaf, log_format.EventLeaf) and leaf.org == "north"
                    before = bytes.fromhex(leaf.prev_hash)
                    followed |= leaf.prev_hash in told.events
                    held = held.replace(before, b"") + entry.replace(before, b"")
            for mark in told.marks:
                assert mark not in held, (role, name)
    assert followed  # the one thing of south's that north is given


def test_nobody_signed_in_learns_that_the_log_is_there_and_no_more(told: Told) -> None:
    """No route of the log says anything but that a credential is needed: not whether a decision
    is there, nor how many, nor which routes are."""
    paths = [*told.paths().values(), f"receipts/{UNKNOWN}", "no-such-route"]
    said = {json.dumps(_said(told.get(path, None))) for path in paths}
    assert len(said) == 1 and '[401, {"error": "AuthError"' in said.pop()
    wrong = {"Authorization": "Bearer not-a-key"}
    said = {
        json.dumps(_said(httpx.get(f"{told.engine.base}/api/log/{path}", headers=wrong)))
        for path in paths
    }
    assert len(said) == 1 and "[401, " in said.pop()
    # The engine's health, to nobody and to a scoped key: never the log's lag, or a count.
    for who in (None, "decides:north", "fhir:north"):
        health = told.engine.get("/api/health", who).json()
        assert set(health) == {"status", "version", "sign_in"}


def test_another_organization_s_decision_is_told_as_one_that_is_not_there(told: Told) -> None:
    for role in (*READERS, *SCOPED):
        unknown = _said(told.get(f"receipts/{UNKNOWN}", f"{role}:north"))
        assert unknown[0] == (403 if role == "fhir" else 404)
        for asked in told.south:
            assert _said(told.get(f"receipts/{asked}", f"{role}:north")) == unknown
            for event in (told.events[-1], "0" * 64):  # an event it has, and one nobody has
                named = told.get(f"receipts/{asked}?event={event}", f"{role}:north")
                assert _said(named) == unknown
        # South's event asked of north's own decision: no more than an event nobody has.
        mine, none = (
            _said(told.get(f"receipts/{told.north}?event={event}", f"{role}:north"))
            for event in (told.events[-1], "0" * 64)
        )
        assert mine == none and mine[0] == unknown[0]
    # A stream asked for by another's name is the caller's own.
    own = told.get("stream?limit=1024", "admin:north").json()
    assert told.get("stream?limit=1024&org=south", "admin:north").json() == own
    assert told.get("stream?limit=1024&org=nobody", "admin:north").json() == own


def test_a_decide_scoped_key_reads_its_own_decisions_receipts_and_no_head(told: Told) -> None:
    """It may prove its own decision's leaf, and a receipt carries the head it is proved in: so
    it learns the tree's size then, and no more of the log."""
    asked = told.engine.decide("north", REFILL, "decides")
    receipt = told.get(f"receipts/{asked['id']}", "decides:north")
    assert receipt.status_code == 200, receipt.text
    assert told.get("head", "decides:north").status_code == 403


def test_what_an_organization_does_learn_of_the_others_is_their_count_together(told: Told) -> None:
    """The leak the specification states (section 12) and this log's format cannot hide: one tree
    for the deployment, so each size and each index counts every organization's events. Held here
    so that it is neither forgotten nor grows: how many, together, between two of its own events;
    never whose, what or of which organization."""
    leaves = told.get("stream?limit=1024", "admin:north").json()["leaves"]
    mine = [leaf["index"] for leaf in leaves]
    others = sum(1 for index in range(told.before, told.after) if index not in mine)
    assert others == told.after - told.before > 0
    with direct(told.engine.target) as db:
        chained = db.all("SELECT COUNT(*) FROM log_leaves WHERE org = 'south'")[0][0]
        before = db.all(
            "SELECT COUNT(*) FROM log_leaves WHERE org = 'south' AND leaf < ?", (told.before,)
        )[0][0]
    assert others == chained - before
    # A reader of no stream learns the same from two heads, and a tile's hashes say no more.
    note = told.get("head", "reader:north").json()["note"]
    head = log_format.read_head(log_format.read_note(note).text, log_format.ENGINE_LOG)
    assert head.size == told.size
    tile = told.get(f"tile/0/000.p/{told.size}", "reader:north").content
    assert len(tile) == told.size * log_format.HASH_BYTES
