# SPDX-License-Identifier: Apache-2.0
"""One tree for the deployment, and each organization's own (ADR-0039, point 2; docs/spec/log.md
sections 8 and 10.5): an organization's routes serve only its own entries, payloads and stream;
the tiles carry hashes only, which any reader may have; the whole tree's entries are served only to
a caller that reads every organization's rows (open mode), as the audit routes are scoped.

Signed in with machine keys of two organizations. Every agent, message and key is synthetic."""

from __future__ import annotations

import base64
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from mendari import log_format
from mendari.core.audit import OFF_DECISION_KINDS, AuditStore
from mendari.core.log import receipts as receipts_module
from mendari.core.log.tiles import LEAVES
from mendari.server.app import create_app
from tests.conftest import encrypt_mode, message, signed_in
from tests.support.log_http import ACTIONS, KEY, REFILL, integrated, minis
from tests.support.log_tables import direct, trusted
from tests.test_log_integrator import chained

ORGS = ("north", "south")


class Site:
    def __init__(self, client: TestClient, target: str, keys: dict[str, dict[str, str]]):
        self.client, self.target, self.keys = client, target, keys

    def get(self, path: str, who: str, **params: Any) -> Any:
        return self.client.get(path, params=params, headers=self.keys[who])


@pytest.fixture
def site(tmp_path: Path, db_target: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[Site]:
    monkeypatch.setenv("MENDARI_OIDC_ISSUER", "https://idp.example.org")
    monkeypatch.setenv("MENDARI_OIDC_CLIENT_ID", "mendari-org")
    encrypt_mode(monkeypatch)
    app = create_app(db_path=db_target, agents_paths=minis(tmp_path))
    with TestClient(app) as client, AuditStore(db_target) as store:
        keys: dict[str, dict[str, str]] = {}
        for org in ORGS:
            for role in ("service", "viewer"):
                made = store.create_api_key(org=org, name=role, role=role, created_by="t")
                keys[f"{role}:{org}"] = {"Authorization": f"Bearer {made['key']}"}
            keys[org] = keys[f"viewer:{org}"]
            # An organization's stream and bundles hold its administrative events: its
            # administrators' (a person's session; no key is an administrator's).
            keys[f"admin:{org}"] = signed_in(store, role="admin", org=org, host="testserver")
        for _ in range(2):
            for org in ORGS:
                answered = client.post(
                    f"/api/agents/{ACTIONS}/decide",
                    json=message(REFILL),
                    headers=keys[f"service:{org}"],
                )
                assert answered.status_code == 200, answered.text
        integrated(db_target)
        yield Site(client, db_target, keys)


def head_of(site: Site, org: str) -> log_format.Head:
    served = site.get("/api/log/head", org)
    assert served.status_code == 200, served.text
    note = served.json()["note"]
    return log_format.verify_head(note, trusted(site.target, KEY))


def test_an_organization_s_stream_is_its_own_leaves_and_payloads_complete(site: Site) -> None:
    entry = trusted(site.target, KEY)
    for org in ORGS:
        served = site.get("/api/log/stream", f"admin:{org}")
        assert served.status_code == 200, served.text
        document = served.json()
        assert document["org"] == org
        leaves = [
            log_format.StreamLeaf(
                item["index"],
                base64.b64decode(item["leaf"]),
                item["payload"],
                tuple(base64.b64decode(hashed) for hashed in item["proof"]),
            )
            for item in document["leaves"]
        ]
        assert log_format.verify_stream(document["head"], entry, org, leaves) == len(leaves)
        assert len(leaves) >= 2 * 3  # two decisions, each with its actions
        other = ORGS[1 - ORGS.index(org)]
        assert other not in json.dumps(document)
        # Another organization's stream is not served to it, by any name: its own is.
        named = site.get("/api/log/stream", f"admin:{org}", org=other)
        assert named.status_code == 200 and named.json()["org"] == org
        # Paged: from a leaf on, as many as asked, and the rest after.
        first = document["leaves"][0]["index"]
        later = site.get(
            "/api/log/stream", f"admin:{org}", **{"from": first + 1, "limit": 2}
        ).json()
        assert [item["index"] for item in later["leaves"]] == [
            item["index"] for item in document["leaves"][1:3]
        ]


def test_the_tiles_carry_hashes_only_and_the_entries_only_the_organization_s_own(
    site: Site,
) -> None:
    head = head_of(site, "north")
    width = head.size % log_format.TILE_WIDTH
    assert head.size < log_format.TILE_WIDTH  # one partial tile a level
    for org in ORGS:
        tile = site.get(f"/api/log/tile/0/000.p/{width}", org)
        assert tile.status_code == 200, tile.text
        assert tile.headers["content-type"] == "application/octet-stream"
        assert len(tile.content) == width * log_format.HASH_BYTES
        hashes = [tile.content[at : at + 32] for at in range(0, len(tile.content), 32)]
        assert log_format.root_at(log_format.tree_levels(hashes), head.size) == head.root
        for name in (*ORGS, "decision.created", "default"):
            assert name.encode() not in tile.content
        # The whole tree's entries hold every organization's: not served to one.
        assert site.get(f"/api/log/tile/entries/000.p/{width}", f"admin:{org}").status_code == 404
        # Its own entries, in its own bundle, each the leaf the tile's hash is of.
        mine = [i for i in range(head.size) if _org_at(site, org, i, hashes)]
        bundle = site.get(f"/api/log/tile/org/000.p/{len(mine)}", f"admin:{org}")
        assert bundle.status_code == 200, bundle.text
        records = log_format.read_org_bundle(bundle.content, len(mine))
        assert [index for index, _ in records] == mine
        for index, entry in records:
            leaf = log_format.decoded(entry, log_format.ENGINE_LOG)
            assert isinstance(leaf, log_format.EventLeaf) and leaf.org == org
            assert log_format.leaf_hash(entry) == hashes[index]
        # A tile wider than the newest head, or a full one that is not there: none.
        assert site.get(f"/api/log/tile/0/000.p/{width + 1}", org).status_code == 404
        assert site.get("/api/log/tile/0/000", org).status_code == 404
        assert site.get("/api/log/tile/0/0", org).status_code == 404  # not in its form


def _org_at(site: Site, org: str, index: int, hashes: list[bytes]) -> bool:
    """Whether leaf `index` is `org`'s, by its own stream as served."""
    served = site.get("/api/log/stream", f"admin:{org}").json()
    return index in {item["index"] for item in served["leaves"]}


def test_open_mode_reads_every_organization_s_rows_and_so_the_whole_tree_s_entries(
    tmp_path: Path, db_target: str
) -> None:
    app = create_app(db_path=db_target, agents_paths=minis(tmp_path))
    with TestClient(app) as client:
        assert client.post(f"/api/agents/{ACTIONS}/decide", json=message(REFILL)).status_code == 200
        integrated(db_target)
        note = client.get("/api/log/head").json()["note"]
        head = log_format.verify_head(note, trusted(db_target, KEY))
        tile = client.get(f"/api/log/tile/0/000.p/{head.size}")
        bundle = client.get(f"/api/log/tile/entries/000.p/{head.size}")
        assert bundle.status_code == 200, bundle.text
        hashes = [tile.content[at : at + 32] for at in range(0, len(tile.content), 32)]
        entries = log_format.read_entries(bundle.content, 0, hashes)
        assert isinstance(log_format.decoded(entries[0], log_format.ENGINE_LOG), log_format.Bridge)


def test_a_reader_gets_no_administrative_event_from_any_log_route(site: Site) -> None:
    """An organization's leaves hold its administrative events (`key.created` names who made the
    key, its name, role and scope), which only its administrators read anywhere else
    (`/api/audit/administrative`). So its stream and its organization bundles are an
    administrator's: a reader (a viewer, a service key) gets neither, and nothing any log route
    serves it names an administrative event."""
    head = head_of(site, "north")
    administrative = [kind.encode() for kind in OFF_DECISION_KINDS]
    for who in ("viewer:north", "service:north"):
        assert site.get("/api/log/stream", who).status_code == 403
        assert site.get(f"/api/log/tile/org/000.p/{head.size}", who).status_code == 403
        assert site.get(f"/api/log/tile/entries/000.p/{head.size}", who).status_code == 403
        served = [
            site.get(path, who).content
            for path in (
                "/api/log/head",
                "/api/log/keys",
                f"/api/log/tile/0/000.p/{head.size}",
                f"/api/log/proof/consistency?from=1&to={head.size}",
            )
        ]
        for body in served:
            assert not any(kind in body for kind in administrative)
            assert b"created_by" not in body
    # The administrator reads the whole stream, the administrative events among its leaves.
    stream = site.get("/api/log/stream", "admin:north")
    assert stream.status_code == 200, stream.text
    kinds = {json.loads(item["payload"]).get("name") for item in stream.json()["leaves"]}
    assert kinds != {None}  # `key.created`'s payload names the key


def test_an_organization_s_bundles_are_read_by_their_place_past_the_first(
    tmp_path: Path, db_target: str
) -> None:
    """An organization of 700 event leaves, the deployment's among them: its bundles 0 and 1 are
    full and 2 is a partial of the rest, each record its own leaf in index order, as its stream
    says; each read by the leaves' places (`org_n`), a seek of the organization's index whatever
    the length of its history, never a count or an offset over all of it."""
    app = create_app(db_path=db_target, agents_paths=minis(tmp_path))
    with TestClient(app) as client, AuditStore(db_target) as store:
        chained(store, 700, orgs=("default", None))
        integrated(db_target)
        head = log_format.verify_head(
            client.get("/api/log/head").json()["note"], trusted(db_target, KEY)
        )
        mine: list[int] = []
        start = 0
        while True:
            page = client.get("/api/log/stream", params={"from": start, "limit": 1024}).json()
            if not page["leaves"]:
                break
            mine += [item["index"] for item in page["leaves"]]
            start = mine[-1] + 1
        assert len(mine) == 350
        got: list[int] = []
        for number, width in ((0, 256), (1, 94)):
            name = f"{number:03d}" if width == 256 else f"{number:03d}.p/{width}"
            bundle = client.get(f"/api/log/tile/org/{name}")
            assert bundle.status_code == 200, bundle.text
            records = log_format.read_org_bundle(bundle.content, width)
            got += [index for index, _ in records]
        assert got == mine
        assert client.get("/api/log/tile/org/001").status_code == 404  # not full
        assert client.get("/api/log/tile/org/002.p/1").status_code == 404
        assert head.size > mine[-1]
    if not db_target.startswith("postgres"):
        with direct(db_target) as db:
            for sql, params in (
                (receipts_module._LAST_PLACE, ("default", 10**6)),
                (
                    LEAVES + "WHERE l.org = ? AND l.org_n >= ? AND l.org_n < ? AND l.leaf < ? "
                    "ORDER BY l.leaf",
                    ("default", 256, 512, 10**6),
                ),
            ):
                plan = " ".join(str(row[-1]) for row in db.all(f"EXPLAIN QUERY PLAN {sql}", params))
                assert "log_leaves_org" in plan and "SCAN l" not in plan, plan
