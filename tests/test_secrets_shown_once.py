# SPDX-License-Identifier: Apache-2.0
"""ADR-0029, point 3: a secret shown once is answered from the write that keeps it.

A one-time secret (an API key, a publisher token, a ticket's submission secret, an invitation's
token, an access token, a session's id) is in its creation's answer and nowhere else: the store
keeps its hash. A route that wrote it and then read the store again to answer could meet a busy
store there, the read tried again for ten seconds at most (`read_back`): the answer was then
`PartlyDone`, the write kept, and the secret, never shown, lost for good (its holder had to
revoke it and ask for another). A publisher token's mint read its row back, and a site's ticket
read itself back. Each route that answers such a secret answers from its own write transaction
now, and reads nothing after it.

- **Held by a machine** (`MADE`): every place in the package that makes a random value
  (`secrets.token_*`, or the engine's own draw of the same, `core/ids.py`) is listed, as a
  secret shown once in an answer, with the route that answers it, or as something else (an
  id, a nonce, a salt, a sign-in's state, a file's secret). A new one fails here until it is
  placed. What a seed can fix (`ids.seeded`, ADR-0031) is an id, a salt or a nonce, never a
  secret: `SEEDABLE`.
- **Each route that answers one**, with every session opened after the secret's row is written
  refused as busy: the answer still holds the secret. A session's id is answered in a cookie as
  its row is written, with no store call after it (`server/auth.py` `callback` and `by_records`,
  `server/smart_routes.py` `smart_callback`), which the sign-in tests reach through a real
  identity provider's flow only.

Each runs on SQLite and Postgres (`db_target`)."""

from __future__ import annotations

import ast
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from mendari.core.db import PostgresBackend, PostgresSession, SqliteBackend, SqliteSession
from mendari.errors import StoreBusy
from mendari.server.app import create_app
from tests.conftest import ROOT, Registry
from tests.test_registry_mount import World, served, sign_in_on
from tests.test_site_tickets import _post, _request, _site

PACKAGE = ROOT / "src" / "mendari"

# Every place in the package that makes a random value, by file under src/mendari and function:
# what it is. A secret shown once names the route that answers it, which a test below holds.
SHOWN_ONCE = "a secret shown once, answered from its write"
MADE: dict[tuple[str, str], str] = {
    ("core/audit/_machines.py", "_insert_key"): (
        f"{SHOWN_ONCE}: an API key (`POST /api/auth/keys`, `.../rotate`), and the key's id"
    ),
    ("core/audit/_machines.py", "issue_token"): f"{SHOWN_ONCE}: an access token (`/auth/token`)",
    ("core/audit/_accounts.py", "create_invitation"): (
        f"{SHOWN_ONCE}: an invitation's token (`POST /api/auth/invitations`), and its id"
    ),
    ("hub/registry.py", "mint_token"): f"{SHOWN_ONCE}: a publisher token (`POST .../tokens`)",
    ("hub/sites.py", "request_ticket"): (
        f"{SHOWN_ONCE}: a ticket's submission secret (`POST /registry/v1/tickets`), and its id"
    ),
    ("server/auth.py", "callback"): f"{SHOWN_ONCE}: a session's id, in its cookie",
    ("server/auth.py", "by_records"): f"{SHOWN_ONCE}: a session's id, in its cookie",
    ("server/smart_routes.py", "smart_callback"): (
        f"{SHOWN_ONCE}: a launch's session id, in its cookie, and the launch's id"
    ),
    ("server/auth.py", "login"): "a sign-in's state and nonce: lost, the person signs in again",
    ("server/sessions.py", "bind"): "a sign-in's or a launch's binding cookie: lost, likewise",
    ("standards/smart.py", "begin"): "a launch's state and nonce: lost, the launch starts again",
    ("standards/oidc.py", "pkce"): "a sign-in's PKCE verifier, kept with its state",
    ("core/audit/_accounts.py", "_membership_made"): "an id",
    ("core/audit/_accounts.py", "request_access"): "an id",
    ("core/audit/_governance.py", "approve_automation"): "an id",
    ("core/audit/_governance.py", "hold_automation"): "an id",
    # a hold's id drawn once by a caller that tries it again (ADR-0037): one request, one hold
    ("cli.py", "cmd_automation_hold"): "an id",
    ("server/governance_routes.py", "hold_automation"): "an id",
    ("core/audit/_governance.py", "approve_registry_agent"): "an id",
    ("core/audit/_machines.py", "register_client"): "an id",
    ("core/audit/_operations.py", "record_deployment"): "an id",
    ("hub/registry.py", "review"): "an id",
    ("hub/site_reports.py", "accept_submission"): "an id",
    ("hub/sites.py", "register_site"): "an id",
    ("server/scheduled_routes.py", "monitor_each_organization"): "a run's id",
    ("core/audit/_notes.py", "_made_note"): "a note's salt",
    ("core/written.py", "record_grades"): "a salt",
    ("core/log/integrator.py", "_built"): "a nonce",
    ("core/log/archive_session.py", "project"): "a nonce",
    ("core/log/archive_checks.py", "_sealed"): "a nonce",
    ("core/log/archive_store.py", "mapping"): "an id",
    # an answer's salt (ADR-0039, point 5): drawn once for a decision, served only in its
    # answer's receipt, kept nowhere; the commitment it salts holds no secret of the deployment
    ("server/log_routes.py", "answering_of"): "a salt",
    ("core/decision.py", "_record"): "a salt",
    ("core/audit/_decisions.py", "record"): "a salt",
    # Per-table salt for grouping observations in the offline provider trial.
    ("providers/availability.py", "__init__"): "a salt",
    # the 8 hex digits of a log's default origin (ADR-0039, point 12): a name, no secret
    ("settings.py", "_origin_for"): "an id",
    ("core/phi.py", "seal_with"): "a nonce",
    ("core/session_seal.py", "seal"): "a nonce",
    ("hub/site_signing.py", "sign"): "a signed record's nonce",
    ("hub/site_signing.py", "init_site"): "a site's own secret, written to its file",
    ("install.py", "_key"): "the install's secrets, written to its `.env`",
    ("install.py", ""): "the install's secrets, written to its `.env`",
    ("core/ids.py", "token_bytes"): "the engine's own draw, for the places below that take it",
    # ADR-0037: no secret, and never seeded, so a simulation's records keep their draws.
    ("core/idempotency.py", "ids_claim"): "an idempotency key's claim: a reservation's own id",
    # a journal's, an erasure's or a generation's name in it (ADR-0042), kept there in clear
    ("core/recovery/lane.py", "_acknowledged"): "an id",
    ("core/recovery/lane.py", "enrol"): "an id",
    ("core/recovery/lane.py", "_intent"): "an id",
    ("core/recovery/lane.py", "_seal"): "an id",
    ("core/recovery/lane.py", "_start"): "an id",
    ("core/migration.py", "checked_targets"): (
        "a transaction-scoped advisory lock coordinate used to match two database connections"
    ),
    ("server/connection_routes.py", "check_id"): (
        "a connection check's id: its upstream keys' scope, never stored or shown"
    ),
    ("providers/upstream.py", "upstream_key"): (
        "a call's upstream key outside any decision: a scope of its own"
    ),
    # ADR-0037, section 4: from `secrets` itself, which no seed reaches.
    ("core/releases.py", "token"): "a release token's salt: no secret, its arguments hashed",
    ("core/releases.py", "rotate"): (
        "a new release key, printed once by `mendari release-key rotate` for its operator"
    ),
}
# What a place that draws through `core/ids.py` may be making: under a seed (a simulation's, a
# test's) its bytes are the same every run, so it is never a secret.
SEEDABLE = {"an id", "a note's salt", "a salt", "a nonce"}
# The engine's own draws of what `secrets` gives (`core/ids.py`), by the names a module calls
# them through.
IDS = {"ids", "engine_ids"}
DRAWS = {"token_hex", "token_bytes"}


def made(*, seedable: bool = False) -> set[tuple[str, str]]:
    """Every place in the package that calls `secrets.<anything>`, or takes the engine's own
    draw of the same (`ids.token_hex`, `ids.token_bytes`): (file, function). `seedable`: only
    the places that take the engine's draw, which a seed can fix."""
    found = set()
    for path in sorted(PACKAGE.rglob("*.py")):
        tree = ast.parse(path.read_text(), filename=str(path))
        owner: dict[int, str] = {}
        for function in ast.walk(tree):
            if isinstance(function, ast.FunctionDef | ast.AsyncFunctionDef):
                for node in ast.walk(function):
                    owner[id(node)] = function.name
        for node in ast.walk(tree):
            if not (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
            ):
                continue
            module, drawn = node.func.value.id, node.func.attr
            through_ids = module in IDS and drawn in DRAWS
            if through_ids or (module == "secrets" and not seedable):
                found.add((path.relative_to(PACKAGE).as_posix(), owner.get(id(node), "")))
    return found


def test_every_secret_the_package_makes_is_placed() -> None:
    assert made() == set(MADE), (made() - set(MADE), set(MADE) - made())


def test_what_a_seed_can_fix_is_an_id_a_salt_or_a_nonce_never_a_secret() -> None:
    """A place that draws through `core/ids.py` writes the same bytes each run under a seed:
    a secret shown once, a sign-in's state or a file's secret draws from `secrets` itself,
    which no seed reaches."""
    through_ids = made(seedable=True)
    assert through_ids  # the walk finds them
    assert {place: MADE[place] for place in through_ids if MADE[place] not in SEEDABLE} == {}


def busy_once_written(monkeypatch: pytest.MonkeyPatch, table: str) -> list[str]:
    """Once a row of `table` is inserted, every session opened after (on both databases) meets a
    busy store: the list gets the kind of each session refused."""
    written: list[str] = []
    refused: list[str] = []
    inserting = re.compile(rf"\s*INSERT\s+INTO\s+{table}\b", re.IGNORECASE)
    for session_class in (SqliteSession, PostgresSession):
        real_all = session_class.all

        def all_(self: Any, sql: str, params: Any = (), _real: Any = real_all) -> Any:
            rows = _real(self, sql, params)
            if inserting.match(sql):
                written.append(table)
            return rows

        monkeypatch.setattr(session_class, "all", all_)
    for backend in (SqliteBackend, PostgresBackend):
        for name in ("session", "atomic", "snapshot"):
            real = getattr(backend, name)

            def method(
                self: Any, *args: Any, _real: Any = real, _name: str = name, **kw: Any
            ) -> Any:
                if written:
                    refused.append(_name)
                    raise StoreBusy("statement")
                return _real(self, *args, **kw)

            monkeypatch.setattr(backend, name, method)
    return refused


@pytest.fixture
def world(db_target: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[World]:
    sign_in_on(monkeypatch)
    monkeypatch.setenv("MENDARI_REGISTRY", "on")
    with served(db_target, tmp_path) as served_world:
        yield served_world


def test_a_publisher_token_is_answered_from_its_mint(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It read its row back after the mint: with the store busy from the mint on, the answer was
    `PartlyDone` after ten seconds, and the token, kept, never shown."""
    world.claim()
    admin = world.person("acme")
    with monkeypatch.context() as busy:
        busy.setattr("mendari.core.db.READ_BACK_S", 1.0)  # what it waited, shortened
        busy_once_written(busy, "hub_publisher_tokens")
        minted = world.http.post(
            "/api/registry/tokens", json={"namespace": "acme", "name": "ci"}, headers=admin
        )
    assert minted.status_code == 201, minted.text
    shown = minted.json()
    assert shown["token"].startswith("ohr_")
    assert (shown["namespace"], shown["org"], shown["name"]) == ("acme", "acme", "ci")
    assert shown["revoked_at"] is None and shown["last_used_day"] is None
    listed = world.http.get("/api/registry/tokens", headers=admin).json()
    assert [token["id"] for token in listed] == [shown["id"]]
    assert {k: v for k, v in listed[0].items()} == {k: v for k, v in shown.items() if k != "token"}


def test_api_keys_and_invitations_are_answered_from_their_writes(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    admin = world.person("acme")
    with monkeypatch.context() as busy:
        busy_once_written(busy, "api_keys")
        made_key = world.http.post(
            "/api/auth/keys", json={"name": "ehr", "role": "service"}, headers=admin
        )
    assert made_key.status_code == 201, made_key.text
    assert made_key.json()["key"].startswith("ohk_")
    with monkeypatch.context() as busy:
        busy_once_written(busy, "api_keys")
        rotated = world.http.post(
            f"/api/auth/keys/{made_key.json()['id']}/rotate", json={}, headers=admin
        )
    assert rotated.status_code in (200, 201), rotated.text
    assert rotated.json()["key"].startswith("ohk_")
    with monkeypatch.context() as busy:
        busy_once_written(busy, "invitations")
        invited = world.http.post(
            "/api/auth/invitations",
            json={"email": "ada@example.org", "roles": ["viewer"]},
            headers=admin,
        )
    assert invited.status_code == 201, invited.text
    assert "/invite#ohi_" in invited.json()["link"]


@pytest.fixture
def published(registry: Registry) -> Registry:
    """The registry, the fixture agent published to it (as `tests/test_site_tickets.py`)."""
    assert registry.publish().status_code == 201
    return registry


def test_a_site_s_ticket_is_answered_from_its_write(
    published: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It read the ticket back after its write: with the store busy then, the answer was
    `PartlyDone`, the ticket kept, and its submission secret never shown."""
    site = _site(published, tmp_path)
    with monkeypatch.context() as busy:
        busy_once_written(busy, "hub_tickets")
        answer = _post(published, _request(site))
    assert answer.status_code == 201, answer.text
    ticket, secret = answer.json()["ticket"], answer.json()["submit_secret"]
    assert secret and ticket["status"] == "open" and ticket["site"] == site.id
    assert "submit_sha256" not in ticket and "nonce" not in ticket
    with published.operator._db.session(exclusive=False) as db:
        row = db.one("SELECT id FROM hub_tickets WHERE id = ?", (ticket["id"],))
    assert row is not None


def test_an_access_token_is_answered_from_its_write(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.test_store_busy import PUBLIC_URL, RSA_KEY, BackendServer, ask, assertion, backend_on

    backend_on(monkeypatch)
    monkeypatch.setenv("MENDARI_RATE_LIMITS", "off")
    with TestClient(create_app(db_path=db_target), base_url=PUBLIC_URL) as http:
        client_id = BackendServer(http, db_target).register()
        with monkeypatch.context() as busy:
            busy_once_written(busy, "oauth_tokens")
            answer = ask(http, assertion(RSA_KEY, client_id), "system/*.rs")
    assert answer.status_code == 200, answer.text
    assert answer.json()["access_token"]
