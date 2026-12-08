# SPDX-License-Identifier: Apache-2.0
"""What a runner trusts of a deployment's release tokens (ADR-0037, sections 4 and 7).

`Releases` holds the issuer's entry, pinned on first use from its published key set
(`GET /.well-known/mendari-release-keys`), or given; a key it does not know is accepted only
through introductions from one it pins (`release_format.follow`), and on an unknown key id the
set is read again at most once in `REFETCH_S`. Once it has checked a token, or was given the
entry, it expects one on every released answer: a token stripped on the way is refused
(`ReleaseDowngraded`), never taken for tokens off. A token's age is judged on the runner's
monotonic clock as well as its wall clock (`release_format.verify`'s `elapsed_s`)."""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from typing import Any

from mendari import release_format
from mendari.release_format import ReleaseRefused, Trusted

# The least time between two reads of the key set made for a key id the pin does not hold.
REFETCH_S = 60.0


class ReleaseDowngraded(ReleaseRefused):
    """A released answer without its token from an issuer whose tokens this client has seen: a
    token stripped on the way, refused rather than taken for tokens off."""

    def __init__(self) -> None:
        super().__init__("downgraded", "a released answer came without its token")


def _monotonic() -> float:
    return time.monotonic()


def _wall() -> float:
    return time.time()


def entry_of(published: Mapping[str, Any], issuer: str | None = None) -> Trusted:
    """The current entry of `issuer` (or of the one issuer the set names) in a published key
    set, as a runner pins it on first use."""
    if published.get("format") != release_format.KEYS_FORMAT:
        raise ReleaseRefused("format", f"not a {release_format.KEYS_FORMAT} document")
    issuers = published.get("issuers")
    if not isinstance(issuers, Mapping) or not issuers:
        raise ReleaseRefused("issuer", "the key set names no issuer")
    if issuer is None:
        if len(issuers) != 1:
            raise ReleaseRefused("issuer", "the key set names several issuers: pin one")
        issuer = str(next(iter(issuers)))
    entry = issuers.get(issuer)
    current = entry.get("current") if isinstance(entry, Mapping) else None
    if not isinstance(current, list) or not current:
        raise ReleaseRefused("issuer", "the key set does not name this issuer's keys")
    keys = {}
    for item in current:
        key = release_format.key_of(item.get("jwk") if isinstance(item, Mapping) else None)
        keys[release_format.key_id(key)] = key
    return Trusted(issuer, keys)


class Releases:
    """The release tokens of one deployment, as a runner checks them. `fetch` reads its
    published key set (None: tokens are off there); `pinned`, an entry given rather than
    pinned on first use, which says tokens are on there: every released answer must carry one."""

    def __init__(
        self,
        fetch: Callable[[], Mapping[str, Any] | None],
        *,
        pinned: Trusted | None = None,
    ) -> None:
        self._fetch = fetch
        self.pinned = pinned
        # A token from this issuer was checked, or its key given: one is expected from now on.
        self.seen = pinned is not None
        self._fetched_at: float | None = None

    def _pin(self) -> Trusted:
        if self.pinned is None:
            published = self._fetch()
            self._fetched_at = _monotonic()
            if published is None:
                raise ReleaseRefused("no_keys", "the deployment publishes no release keys")
            self.pinned = entry_of(published)
        return self.pinned

    def _follow(self) -> bool:
        """The key set read again, at most once in `REFETCH_S`, and the pin moved to its current
        entry through introductions. Whether it moved."""
        now = _monotonic()
        if self._fetched_at is not None and now - self._fetched_at < REFETCH_S:
            return False
        self._fetched_at = now
        published = self._fetch()
        if published is None or self.pinned is None:
            return False
        followed = release_format.follow(self.pinned, published)
        moved = set(followed.keys) != set(self.pinned.keys)
        self.pinned = followed
        return moved

    def check(
        self,
        token: str,
        *,
        audience: str,
        arrived: float,
        action_id: str,
        decision_id: str,
        name: str,
        arguments: Mapping[str, Any],
    ) -> dict[str, Any]:
        """The claims of `token`, once its signatures hold under the pinned entry (followed once
        for a key it does not hold), it is for `audience`, live on both clocks (`arrived`: this
        process's monotonic time when its answer came), and for this action, decision, name and
        arguments. A `ReleaseRefused` otherwise."""
        trusted = self._pin()
        elapsed = _monotonic() - arrived
        try:
            claims = release_format.verify(
                token, trusted, audience=audience, now=_wall(), elapsed_s=elapsed
            )
        except ReleaseRefused as refused:
            if refused.code not in ("unknown_key", "missing_signature") or not self._follow():
                raise
            claims = release_format.verify(
                token, self._pin(), audience=audience, now=_wall(), elapsed_s=elapsed
            )
        if claims["sub"] != action_id or claims["dec"] != decision_id:
            raise ReleaseRefused("other_action", "the token is for another action")
        if not release_format.arguments_match(claims, name, arguments):
            raise ReleaseRefused("other_arguments", "the token is for other arguments")
        self.seen = True
        return claims

    def missing(self) -> None:
        """A released answer came without a token: refused once tokens were seen here, or a key
        was pinned by hand."""
        if self.seen:
            raise ReleaseDowngraded()
