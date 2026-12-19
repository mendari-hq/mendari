# SPDX-License-Identifier: Apache-2.0
"""People, organizations and memberships (LP-12, ADR-0008): the rules the store and the server
share. The records live in the audit store (`core/audit/`); memberships mode reads them
(`MENDARI_ACCOUNTS=memberships`), claims mode never does.

- A person is their identity provider's issuer and subject (`person_id`, hashed so it names
  nobody), with the e-mail address it verified, kept to match invitations: ASCII, compared
  without regard to the case of its letters (`normalise_email`).
- An organization is a record with an id of lower-case letters, digits and hyphens. `default`
  is reserved for the owner's existing data: only the bootstrap creates its record.
- A membership holds a set of roles: the server's roles, plus `agent_author` (which grants
  nothing until LP-20 gives it permissions) and `labeller` (which grants `label`, grading
  written output blind, ADR-0025, in memberships mode only).
- What the chain records of an e-mail address is a digest, keyed with the input-hash key
  (`MENDARI_INPUT_HASH_KEY`) when there is one, so the chain names nobody; without that key it
  is a plain SHA-256, which a dictionary of addresses could reverse.
"""

from __future__ import annotations

import hashlib
import hmac
import re
from collections.abc import Iterable

from mendari.core.phi import PhiPolicy, key_id
from mendari.core.tenancy import DEFAULT_ORG

ORG_ID = re.compile(r"[a-z0-9][a-z0-9-]{1,62}")
USER_ID = re.compile(r"user:[0-9a-f]{16}")  # `person_id`'s form
RESERVED_ORG = DEFAULT_ORG
# The server's roles for people and machines (server/auth.py `ROLES`, which a test keeps equal).
PERSON_ROLES = ("viewer", "reviewer", "service", "governance", "admin")
RESERVED_ROLES = ("agent_author", "labeller", "registry_reviewer")
# The reserved roles that grant something on a membership (server/auth.py `PERMISSIONS`):
# `labeller` (ADR-0025: a grader of written output) and, since LP-20f, `agent_author` (an
# organization's agent store).
GRANTING_RESERVED = ("labeller", "agent_author")
# The agent registry's reviewers (LP-19e, ADR-0015): a role that grants `registry_review` in one
# organization only, the one `MENDARI_REGISTRY_REVIEW_ORG` names, and is refused when given in
# any other (server/auth.py). Any administrator grants any membership role, so a role that
# counted everywhere would let every organization approve its own namespace.
REGISTRY_REVIEWER = "registry_reviewer"
REVIEW_ORG_ONLY = (REGISTRY_REVIEWER,)
MEMBERSHIP_ROLES = (*PERSON_ROLES, *RESERVED_ROLES)
ADMIN = "admin"
# Who grades written output (`label`), and the roles that administer an organization: a grading
# round assigns an item only to a labeller who holds none of them there (separation of duties,
# `core/written.py`).
LABELLER = "labeller"
CURATING = (ADMIN,)
INVITE_DAYS = 7
INVITE_MAX_DAYS = 30
# How long an ended invitation keeps the address it was made for (the owner's decision of
# 2026-12): retention then empties it (`core/audit/_retention.py` `erase_invitation_addresses`).
INVITE_ADDRESS_DAYS = 30
# Open requests to join one person may have at once (`AuditStore.request_access`): a bound on
# what any account that signs in can add to the chain.
OPEN_REQUESTS_MAX = 5
TOKEN_PREFIX = "ohi_"
_EMAIL_DIGEST_PREFIX = b"mendari-email\x00"
_EMAIL = re.compile(r"[^@\s]+@[^@\s]+")


class AccessRefused(ValueError):
    """A request to join that is not made (`AuditStore.request_access`), with the fixed `reason`
    the security log gives it: `unknown_organization`, `member` or `open_requests`."""

    def __init__(self, message: str, reason: str):
        self.reason = reason
        super().__init__(message)


class MembershipRefused(ValueError):
    """A membership change that is not made, with its fixed `reason`: `no_membership` (unknown,
    another organization's or ended), `last_admin` (it would leave the organization without an
    administrator who signed in) or `member` (the person, or the pending address, is already a
    member)."""

    def __init__(self, message: str, reason: str):
        self.reason = reason
        super().__init__(message)


def person_id(issuer: str, subject: str) -> str:
    """A signed-in person's id (`Principal.id`): their subject at their identity provider, which
    is stable and unique only together with the issuer, hashed so it names nobody."""
    digest = hashlib.sha256(f"{issuer}|{subject}".encode()).hexdigest()
    return f"user:{digest[:16]}"


def check_org_id(org: str) -> str:
    """`org` when it is an organization id; a `ValueError` otherwise."""
    if not is_org_id(org):
        raise ValueError(
            "an organization id is 2 to 63 lower-case letters, digits or hyphens, starting "
            "with a letter or digit"
        )
    return org


def is_org_id(org: str) -> bool:
    """Whether `org` can be an organization's id, and so have a record."""
    return isinstance(org, str) and ORG_ID.fullmatch(org) is not None


def check_roles(roles: Iterable[str]) -> list[str]:
    """The roles a membership may hold, sorted and each once; a `ValueError` for none or an
    unknown one."""
    chosen = sorted(set(roles))
    if not chosen:
        raise ValueError("a membership holds at least one role")
    for role in chosen:
        if role not in MEMBERSHIP_ROLES:
            raise ValueError(f"unknown role (one of {', '.join(MEMBERSHIP_ROLES)})")
    return chosen


def normalise_email(email: str) -> str:
    """An e-mail address as it is matched: trimmed, ASCII only, ASCII letters lower-cased. A
    `ValueError` for what is not one such address. Never case-folded: folding maps different
    mailboxes to one ("ß" to "ss", the Kelvin sign to "k"), and the match proves who someone
    is (an invitation, a pending membership); an internationalised address is refused."""
    if not isinstance(email, str):
        raise ValueError("an e-mail address is text")
    address = email.strip()
    if not address.isascii():
        raise ValueError("an e-mail address here is ASCII (an internationalised one is refused)")
    address = address.lower()
    if len(address) > 254 or not _EMAIL.fullmatch(address):
        raise ValueError("not an e-mail address")
    return address


def email_digest(policy: PhiPolicy, email: str) -> str:
    """What the chain records of an address: an HMAC under the input-hash key when there is one
    (`hmac-sha256:<key id>:<hex>`), else the plain `sha256:<hex>`."""
    address = normalise_email(email).encode()
    if not policy.hash_key:
        return "sha256:" + hashlib.sha256(_EMAIL_DIGEST_PREFIX + address).hexdigest()
    digest = hmac.new(policy.hash_key, _EMAIL_DIGEST_PREFIX + address, hashlib.sha256)
    return f"hmac-sha256:{key_id(policy.hash_key)}:{digest.hexdigest()}"


def name_digest(name: str) -> str:
    """What the chain records of an organization's name (ids and hashes only)."""
    return "sha256:" + hashlib.sha256(name.encode()).hexdigest()
