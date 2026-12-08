# SPDX-License-Identifier: Apache-2.0
"""The opening read takes only typed ids (ADR-0037, section 1, point 1).

A decision's record reads, in the message that takes the chain's lock, the stops that could
change what it writes (`core/audit/_write.py`, `opening_read`, `Stops`). That read carries no
parameters (it travels in `BEGIN`'s message), so every value it names is an inline literal,
and `literal` takes only what it can prove harmless: a mark's name (the store's own settings),
an organization's id (`core/accounts.py`'s `ORG_ID`), an agent's id (the manifest's rule) and
an agent's digest (`sha256:` and 64 hex digits). Anything else is a `ValueError`, so no
request's text reaches the statement. An organization the tenancy names in another form (an
OIDC claim, a SMART registration's) goes as its bytes in hex (`org_literal`), never refused."""

from __future__ import annotations

import sqlite3

import pytest

from mendari.core.audit._write import Stops, literal, opening_read, org_literal

DIGEST = "sha256:" + "ab" * 32
AGENT = "mendari-test/actions-mini"
ORG = "default"

# Each kind, a value it takes, and values it refuses: a quote, a comment, a space, a semicolon,
# a value of another kind, and one too long or empty.
TAKEN = {
    "setting": ["writer", "phi.key_id:0a1b", "hash_epoch:deadbeef"],
    "org": ["default", "a1", "clinic-north", "x" * 63],
    "agent": [AGENT, "a/b", "a-1/b-2"],
    "digest": [DIGEST, "sha256:" + "0" * 64],
}
REFUSED = {
    "setting": ["writer'", "Writer", "a b", "x;--"],
    "org": ["", "a", "Default", "o'rg", "org'--", "x" * 64, "a b", "a;b", AGENT, "-a"],
    "agent": ["", "a", "A/b", "a/b'", "a/b c", "a/b/c", "a/b;--", "/b", ORG, DIGEST],
    "digest": [
        "",
        "sha256:" + "AB" * 32,
        "sha256:" + "ab" * 31,
        "sha256:" + "ab" * 33,
        "sha256:" + "zz" * 32,
        "md5:" + "ab" * 32,
        "ab" * 32,
        DIGEST + "'",
        AGENT,
    ],
}


@pytest.mark.parametrize(("kind", "value"), [(k, v) for k, vs in TAKEN.items() for v in vs])
def test_a_typed_id_is_taken_as_a_quoted_literal(kind: str, value: str) -> None:
    assert literal(value, kind) == f"'{value}'"  # type: ignore[arg-type]


@pytest.mark.parametrize(("kind", "value"), [(k, v) for k, vs in REFUSED.items() for v in vs])
def test_anything_but_a_typed_id_is_refused(kind: str, value: str) -> None:
    with pytest.raises(ValueError, match="never other text"):
        literal(value, kind)  # type: ignore[arg-type]


def test_a_kind_it_does_not_know_is_refused() -> None:
    with pytest.raises(ValueError):
        literal("default", "text")  # type: ignore[arg-type]


def stops(**given: object) -> Stops:
    fields: dict[str, object] = {
        "org": ORG,
        "agent_id": AGENT,
        "agent_digest": DIGEST,
        "hold": True,
        "registry": True,
        "approval": True,
    }
    return Stops(**{**fields, **given})  # type: ignore[arg-type]


@pytest.mark.parametrize("kind", ["sqlite", "postgres"])
def test_the_opening_read_names_each_stop_only_by_its_typed_ids(kind: str) -> None:
    read = opening_read(kind, protected=False, retired=None, epoch=None, stops=stops())
    for value in (ORG, AGENT, DIGEST):
        assert f"'{value}'" in read
    for fact in ("stop_hold", "stop_registry", "stop_approval", "stop_approval_expires"):
        assert f"AS {fact}" in read
    assert "?" not in read and "%s" not in read  # no parameters: the lock's own message


# Organizations the tenancy can name outside `ORG_ID`'s form: an OIDC organization claim (any
# non-blank text) and a SMART registration's (`[^\s,=]{1,100}`), quotes and backslashes too.
OTHER_ORGS = [
    "Acme_Health",
    "Acme:Health",
    "Default",
    "o'rg",
    "o'rg'--",
    "a\\b",
    "klinik-ü",
    "x" * 100,
]


@pytest.mark.parametrize("org", OTHER_ORGS)
@pytest.mark.parametrize("kind", ["sqlite", "postgres"])
def test_an_organization_in_another_form_is_named_by_its_bytes(org: str, kind: str) -> None:
    """The tenancy's organization need not be an `ORG_ID` (an OIDC claim, a SMART EHR's
    registration): it goes as its UTF-8 bytes in hex, which the database decodes, so no
    character of it is read as SQL, and the decision is read, not refused."""
    named = org_literal(org, kind)
    assert org.encode().hex() in named and "'" + org not in named
    assert named.count("'") == (6 if kind == "postgres" else 2)
    read = opening_read(kind, protected=False, retired=None, epoch=None, stops=stops(org=org))
    assert named in read and "?" not in read


@pytest.mark.parametrize("org", OTHER_ORGS)
def test_sqlite_decodes_the_organization_s_bytes_to_the_same_text(org: str) -> None:
    with sqlite3.connect(":memory:") as db:
        (found,) = db.execute(f"SELECT {org_literal(org, 'sqlite')}").fetchone()
    assert found == org


def test_an_organization_in_id_form_stays_a_quoted_literal() -> None:
    assert org_literal(ORG, "postgres") == org_literal(ORG, "sqlite") == f"'{ORG}'"


@pytest.mark.parametrize("org", ["", None, 7])
def test_no_organization_at_all_is_refused(org: object) -> None:
    with pytest.raises(ValueError, match="never other text"):
        org_literal(org, "postgres")  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "given",
    [
        {"agent_id": "a/b' OR 1=1 --"},
        {"agent_digest": "sha256:" + "ab" * 31 + "'x"},
        {"agent_digest": "a synthetic text"},
    ],
)
def test_a_stop_named_by_anything_else_is_refused_before_a_statement_is_made(
    given: dict[str, str],
) -> None:
    with pytest.raises(ValueError, match="never other text"):
        opening_read("postgres", protected=False, retired=None, epoch=None, stops=stops(**given))


def test_each_stop_is_read_only_where_it_is_asked_for() -> None:
    """A write that cannot automate reads no hold and no risk approval; one of an agent from
    no registry reads no registry approval: each costs its subquery only where it can change
    what is written."""
    plain = opening_read("sqlite", protected=False, retired=None, epoch=None)
    assert (
        "stop_" not in plain
        and opening_read("sqlite", protected=False, retired=None, epoch=None, stops=None) == plain
    )
    none = stops(hold=False, registry=False, approval=False)
    assert "stop_" not in opening_read(
        "sqlite", protected=False, retired=None, epoch=None, stops=none
    )
    only_hold = opening_read(
        "sqlite",
        protected=False,
        retired=None,
        epoch=None,
        stops=stops(registry=False, approval=False),
    )
    assert "AS stop_hold" in only_hold
    assert "stop_registry" not in only_hold and "stop_approval" not in only_hold
    only_registry = opening_read(
        "sqlite", protected=False, retired=None, epoch=None, stops=stops(hold=False, approval=False)
    )
    assert "AS stop_registry" in only_registry and "stop_hold" not in only_registry
