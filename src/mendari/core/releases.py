# SPDX-License-Identifier: Apache-2.0
"""Release tokens: the engine's side of `mendari.release/1` (ADR-0037, section 4).

The format, its caps and its verifier are `mendari/release_format.py`, which a runner checks
tokens with too. Here the engine signs, with the deployment's release key
(`MENDARI_RELEASE_KEY`, read by `settings.release_settings`), and publishes its keys:

- **A token** is made for an answer that releases an action (`Releases.token`), addressed to
  the caller that asked (its `Principal.id`), from the releasing event's place on the chain
  (`rel`) and the arguments the caller holds (hashed with a random salt that is kept nowhere,
  so the chain gains nothing to guess at and a token is never made again from storage). A
  replay never carries one (`not_replayed`): asking again judges the stops now and makes a
  fresh one. Whether the action is checked `online` is the gate code's (`policy.check_of`).
- **The key set** (`Releases.published`) is `mendari.release-keys/1`: the current key, the next
  key once announced (`MENDARI_RELEASE_NEXT_KEY`), and the previous keys while their day lasts
  (`MENDARI_RELEASE_PREVIOUS_KEYS`), each with the introduction that brought it in.
- **Rotation** (`rotate`, the command `mendari release-key rotate`) makes a new seed and an
  introduction of its public key signed by the current key, and says what to set at each of
  its three steps: announce the next key everywhere; after at least the token's lifetime, the
  skew and the set's cache (125 s; 10 minutes for a rolling deploy), sign with it and keep the
  old key as a previous one; drop it after 30 days.

Nothing here keeps a token, a salt or a seed, and none reaches a log, a span or an error.
"""

from __future__ import annotations

import base64
import json
import secrets
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

from mendari import release_format
from mendari.core.policy import check_of
from mendari.core.spec import Effect
from mendari.release_format import PublicKey, ReleaseRefused, Trusted
from mendari.settings import ReleaseSettings

# How long a previous key stays published, so a runner that polls rarely can follow the chain of
# introductions (a runner away longer is pinned again by hand).
PREVIOUS_KEPT_DAYS = 30
# How long a client may keep the key set (`Cache-Control`).
KEY_SET_MAX_AGE_S = 60


@dataclass(frozen=True)
class Released:
    """Where an action was released, as a token names it: the releasing event's `seq` and
    `hash`, its time (`at`: the chained time of a first answer, the time the stops were read
    under the lock for a repeat), and the risk approval in force (`gov`; None: none)."""

    seq: int
    hash: str
    at: str
    gov: str | None = None


class Releases:
    """The deployment's release key: it signs tokens and publishes the key set."""

    def __init__(self, settings: ReleaseSettings, *, issuer: str):
        self.issuer = issuer
        self.ttl_s = settings.ttl_s
        self._signer = release_format.ed25519_from_seed(settings.seed)
        self.current = self._signer.public_key()
        self.key_id = release_format.key_id(self.current)
        self.following = settings.following
        self.previous = settings.previous

    def token(
        self,
        released: Released,
        *,
        audience: str,
        org: str,
        action_id: str,
        decision_id: str,
        name: str,
        effect: str,
        arguments: Mapping[str, Any],
    ) -> str:
        """A release token for one action released at `released`, for `audience`."""
        salt = secrets.token_bytes(release_format.SALT_BYTES)
        iat = iat_of(released.at)
        claims = {
            "fmt": release_format.FORMAT,
            "iss": self.issuer,
            "aud": audience,
            "org": org,
            "sub": action_id,
            "dec": decision_id,
            "act": name,
            "eff": effect,
            "args": release_format.args_hash(salt, name, arguments),
            "salt": base64.urlsafe_b64encode(salt).rstrip(b"=").decode("ascii"),
            "rel": {"seq": released.seq, "hash": released.hash},
            "gov": released.gov,
            "chk": check_of(Effect(effect)),
            "iat": iat,
            "exp": iat + self.ttl_s,
            "jti": f"{action_id}:{iat}",
        }
        return release_format.sign(claims, [self._signer])

    def checked(self, token: Any, *, audience: str, now: float) -> dict[str, Any]:
        """A token this deployment signed for `audience`, live at `now`: under the current key,
        or a previous one while its day lasts (`until`, the day `published` stops listing it: a
        token made just before a rotation). A key left in the list past its day checks
        nothing: its tokens are an unknown key's."""
        today = datetime.fromtimestamp(now, UTC).date()
        previous = (item.key for item in self.previous if item.until >= today)
        refused: ReleaseRefused | None = None
        for key in (self.current, *previous):
            trusted = Trusted(self.issuer, {release_format.key_id(key): key})
            try:
                return release_format.verify(token, trusted, audience=audience, now=now)
            except ReleaseRefused as error:
                if error.code != "unknown_key":
                    raise
                refused = error
        assert refused is not None
        raise refused

    def published(self, today: date) -> dict[str, Any]:
        """The key set (`mendari.release-keys/1`): each key with the introduction that brought
        it in, the previous ones while their day lasts."""
        brought: dict[str, str] = {}
        intros = [item.introduction for item in self.previous]
        if self.following is not None:
            intros.append(self.following[1])
        for intro in intros:
            named = _named(intro)
            if named is not None:
                brought[release_format.key_id(named)] = intro

        def listed(key: PublicKey) -> tuple[PublicKey, str | None]:
            return key, brought.get(release_format.key_id(key))

        return release_format.key_set(
            self.issuer,
            [listed(self.current)],
            following=[] if self.following is None else [self.following],
            previous=[listed(item.key) for item in self.previous if item.until >= today],
        )


def _named(introduction: str) -> PublicKey | None:
    """The key an introduction names (its signature was checked when the setting was read)."""
    try:
        whole = json.loads(introduction)
        padded = whole["payload"] + "=" * (-len(whole["payload"]) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded))
        return release_format.key_of(payload["jwk"])
    except (ValueError, TypeError, KeyError, ReleaseRefused):
        return None


def iat_of(at: str) -> int:
    """An instant as a token's whole seconds since the epoch (floored)."""
    return int(datetime.fromisoformat(at).timestamp())


@dataclass(frozen=True)
class Rotation:
    """What `mendari release-key rotate` prints: the new seed, and what to set at each step."""

    seed: str
    following: str
    previous: str
    key_id: str


def rotate(settings: ReleaseSettings, *, issuer: str, now: datetime) -> Rotation:
    """A new release key and its introduction, signed by the current key: `following` is
    `MENDARI_RELEASE_NEXT_KEY` (step 1); `seed` goes into `MENDARI_RELEASE_KEY` and `previous`
    into `MENDARI_RELEASE_PREVIOUS_KEYS` at step 2, the old key with its introduction of the new
    one, kept `PREVIOUS_KEPT_DAYS` days (the list keeps the previous keys still in their day)."""
    signer = release_format.ed25519_from_seed(settings.seed)
    seed = secrets.token_bytes(32)
    new = release_format.ed25519_from_seed(seed).public_key()
    introduction = release_format.introduce(new, [signer], issuer=issuer, iat=int(now.timestamp()))
    until = (now + timedelta(days=PREVIOUS_KEPT_DAYS)).date()
    kept = [
        {
            "jwk": release_format.jwk_of(item.key),
            "introduction": item.introduction,
            "until": item.until.isoformat(),
        }
        for item in settings.previous
        if item.until >= now.date()
    ]
    kept.append(
        {
            "jwk": release_format.jwk_of(signer.public_key()),
            "introduction": introduction,
            "until": until.isoformat(),
        }
    )
    return Rotation(
        seed=base64.b64encode(seed).decode("ascii"),
        following=introduction,
        previous=json.dumps(kept[-8:], separators=(",", ":")),
        key_id=release_format.key_id(new),
    )
