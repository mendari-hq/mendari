# SPDX-License-Identifier: Apache-2.0
"""A JWT's validity window, read on the engine's clock (ADR-0031, section 1).

PyJWT checks a token's `iat`, `nbf` and `exp` against its own read of the operating system's
clock. `core.clock.override` does not move that read, and the guard that keeps every clock read
in `core/clock.py` (`tests/test_clock_source.py`) cannot see inside a library. Under an override
the two clocks would disagree: a token minted on the engine's clock a day ahead is refused as
not yet valid, and one that expired a day ago by the engine's clock is accepted.

`decode` is `jwt.decode` with those three checks made here, on `clock.epoch_s()`: the same
comparisons, the same leeway, the same errors, in the library's order (a token's times before
its issuer, audience, subject and id). With no override nothing a caller sees changes, and
PyJWT itself is the oracle that holds that (`tests/test_jwt_time.py`). It is the one place in
the package that calls `jwt.decode`: the three that verify a token (`standards/oidc.py`,
`server/backend_services.py`, `server/cds_clients.py`) decode through it, and the guard refuses
a call anywhere else.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import jwt

from mendari.core import clock

# The library's own time checks, off: `_times` makes them.
_NO_TIMES = {"verify_iat": False, "verify_nbf": False, "verify_exp": False}
# What the library checks after a token's times, in its order: issuer, audience, subject, id.
_NO_REST = {"verify_iss": False, "verify_aud": False, "verify_sub": False, "verify_jti": False}
# What those four raise. A claim that must be there and is not is among them: the library says
# so of an issuer or an audience it was asked to check, as it does, before a token's times, of
# a claim the caller requires.
_AFTER_TIMES = (
    jwt.InvalidIssuerError,
    jwt.InvalidAudienceError,
    jwt.exceptions.InvalidSubjectError,
    jwt.exceptions.InvalidJTIError,
    jwt.MissingRequiredClaimError,
)
_NOT_A_NUMBER = (ValueError, TypeError, OverflowError)


def decode(
    token: str,
    key: Any,
    *,
    algorithms: Sequence[str],
    audience: str,
    issuer: str,
    leeway: float,
    require: Sequence[str],
    strict_aud: bool = False,
    now: float | None = None,
) -> dict[str, Any]:
    """The claims of a signed token, as `jwt.decode` gives them, its `iat`, `nbf` and `exp`
    checked on the engine's clock: at `now` (seconds since the epoch) where the caller read it
    already, at `clock.epoch_s()` otherwise. Raises what `jwt.decode` raises."""
    at = clock.epoch_s() if now is None else now
    options: Any = {**_NO_TIMES, "require": list(require), "strict_aud": strict_aud}
    try:
        claims: dict[str, Any] = jwt.decode(
            token, key, algorithms=algorithms, audience=audience, issuer=issuer, options=options
        )
    except _AFTER_TIMES as later:
        # The library checks a token's times after the claims it requires and before the four:
        # a token out of its window and wrong in one of them is refused for its window. So the
        # same token's times are read first, with the four off: a required claim that is missing
        # fails this decode as it failed the first, and a token whose signature does not hold
        # never comes here.
        unchecked: Any = {**options, **_NO_REST}
        _times(jwt.decode(token, key, algorithms=algorithms, options=unchecked), at, leeway)
        raise later
    _times(claims, at, leeway)
    return claims


def _times(claims: dict[str, Any], now: float, leeway: float) -> None:
    """PyJWT's three checks (`_validate_iat`, `_validate_nbf`, `_validate_exp`, 2.15), word for
    word, against `now`."""
    if "iat" in claims:
        try:
            issued = int(claims["iat"])
        except _NOT_A_NUMBER:
            raise jwt.InvalidIssuedAtError("Issued At claim (iat) must be an integer.") from None
        if issued > now + leeway:
            raise jwt.ImmatureSignatureError("The token is not yet valid (iat)")
    if "nbf" in claims:
        try:
            begins = int(claims["nbf"])
        except _NOT_A_NUMBER:
            raise jwt.DecodeError("Not Before claim (nbf) must be an integer.") from None
        if begins > now + leeway:
            raise jwt.ImmatureSignatureError("The token is not yet valid (nbf)")
    if "exp" in claims:
        try:
            expires = int(claims["exp"])
        except _NOT_A_NUMBER:
            raise jwt.DecodeError("Expiration Time claim (exp) must be an integer.") from None
        if expires <= now - leeway:
            raise jwt.ExpiredSignatureError("Signature has expired")
