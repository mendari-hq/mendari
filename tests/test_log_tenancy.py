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
from mendari.core.audit import AuditStore
from mendari.server.app import create_app
from tests.conftest import encrypt_mode, message
from tests.support.log_http import ACTIONS, KEY, REFILL, integrated, minis
from tests.support.log_tables import trusted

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
        served = site.get("/api/log/stream", org)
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
        named = site.get("/api/log/stream", org, org=other)
        assert named.status_code == 200 and named.json()["org"] == org
        # Paged: from a leaf on, as many as asked, and the rest after.
        first = document["leaves"][0]["index"]
        later = site.get("/api/log/stream", org, **{"from": first + 1, "limit": 2}).json()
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
        assert site.get(f"/api/log/tile/entries/000.p/{width}", org).status_code == 404
        # Its own entries, in its own bundle, each the leaf the tile's hash is of.
        mine = [i for i in range(head.size) if _org_at(site, org, i, hashes)]
        bundle = site.get(f"/api/log/tile/org/000.p/{len(mine)}", org)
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
    served = site.get("/api/log/stream", org).json()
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
