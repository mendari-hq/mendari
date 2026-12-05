# SPDX-License-Identifier: Apache-2.0
"""A JWT's validity window is read on the engine's clock (ADR-0031, section 1).

PyJWT checks `iat`, `nbf` and `exp` against its own read of the operating system's clock, which
`clock.override` does not move and the clock guard cannot see: a simulator that steps the wall
clock would have every token it mints refused as not yet valid, and tokens long expired
accepted. `standards/jwt_time.py` is `jwt.decode` with those three checks made on
`clock.epoch_s()`, and the three places that verify a token (an identity provider's id token, a
backend client's assertion, a CDS client's token) decode through it.

Two things are held here: with no override, the helper refuses and accepts exactly as the
library does, error for error and in its order (PyJWT itself is the oracle); and under an
override the three windows move with the engine's clock, at the helper and at each place.
Every key is made at run time and every claim is synthetic."""

from __future__ import annotations

import json
import os
import time
from datetime import UTC, datetime, timedelta
from typing import Any

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from hypothesis import example, given, settings
from hypothesis import strategies as st

from mendari.core import clock
from mendari.errors import AuthError
from mendari.server import backend_services, cds_clients
from mendari.standards import jwt_time, oidc
from tests.jwt_signers import DROP, TOKEN_URL, Signer, assertion, cds_token
from tests.support.parser_cases import parser_settings

KEY = Signer("ES384", "k1", ec.generate_private_key(ec.SECP384R1()))
PUBLIC = KEY.private.public_key()
ISSUER = "https://idp.example.test"
AUDIENCE = "mendari-synthetic-client"
LEEWAY = 60
DAY = 24 * 3600
REQUIRED = ["exp", "iss", "aud"]


def minted(**claims: Any) -> str:
    """A token signed by `KEY`: `iss`, `aud` and the claims given (`DROP` leaves one out),
    whatever they are: the signature is made over the claims as they stand, where `jwt.encode`
    would refuse to sign an issuer that is not text."""
    body = {"iss": ISSUER, "aud": AUDIENCE, **claims}
    kept = {name: value for name, value in body.items() if value is not DROP}
    headers = {"kid": KEY.kid, "typ": "JWT"}
    return jwt.api_jws.encode(json.dumps(kept).encode(), KEY.private, KEY.alg, headers)


def outcome(decode: Any, token: str, **options: Any) -> tuple[str, Any]:
    """What a decode does with a token: its claims, or the error's class and words."""
    try:
        return "claims", decode(token, PUBLIC, algorithms=[KEY.alg], **options)
    except (jwt.PyJWTError, TypeError, ValueError) as error:
        return type(error).__name__, str(error)


# Each claim's values, as offsets from now where it is a time: well inside the leeway, well
# outside it (never within seconds of an edge, where the two decodes' own instants could differ),
# and what is not a time at all.
MOMENTS = st.sampled_from([-DAY, -600, -30, 0, 30, 600, DAY])
NOT_A_TIME: st.SearchStrategy[Any] = st.sampled_from(
    ["soon", None, [], {}, float("nan"), float("inf"), "12", True]
)
TIMES = st.one_of(st.just(DROP), MOMENTS, NOT_A_TIME)


@settings(parser_settings, max_examples=max(300, int(os.environ.get("MENDARI_FUZZ_EXAMPLES", "0"))))
@given(
    iat=TIMES,
    nbf=TIMES,
    exp=TIMES,
    iss=st.sampled_from([ISSUER, "https://other.example.test", DROP, 7]),
    aud=st.sampled_from([AUDIENCE, "another", [AUDIENCE], [AUDIENCE, "another"], DROP, 7]),
    sub=st.sampled_from([DROP, "someone", 7]),
    jti=st.sampled_from([DROP, "j1", 7]),
    require=st.sampled_from([REQUIRED, ["iss", "aud", "exp", "iat", "jti"], []]),
    strict=st.booleans(),
)
# A token wrong in two ways, where the order of the checks decides which error comes out.
@example(DROP, DROP, -DAY, ISSUER, "another", DROP, DROP, REQUIRED, False)  # expired, audience
@example(DAY, DROP, DAY, "https://other.example.test", AUDIENCE, DROP, DROP, REQUIRED, True)
@example(DROP, DAY, DAY, ISSUER, AUDIENCE, 7, DROP, REQUIRED, False)  # not yet valid, subject
@example(DROP, DROP, -DAY, ISSUER, AUDIENCE, DROP, 7, REQUIRED, False)  # expired, id
@example(DROP, DROP, -DAY, DROP, AUDIENCE, DROP, DROP, [], False)  # expired, no issuer to check
@example(DROP, DROP, -DAY, ISSUER, DROP, DROP, DROP, [], False)  # expired, no audience to check
@example(DROP, DROP, DROP, ISSUER, "another", DROP, DROP, REQUIRED, False)  # no exp, audience
@example("soon", DROP, DAY, ISSUER, "another", DROP, DROP, REQUIRED, False)  # iat not a time
@example(DROP, "soon", -DAY, ISSUER, AUDIENCE, DROP, DROP, REQUIRED, False)  # nbf before exp
def test_with_no_override_the_helper_answers_as_the_library_does(
    iat: Any, nbf: Any, exp: Any, iss: Any, aud: Any, sub: Any, jti: Any, require: Any, strict: bool
) -> None:
    """A token wrong in any way, or in several, gets the library's own error, in the library's
    own order (its times before its issuer and audience), and a good one its claims."""
    now = int(time.time())
    times = {
        name: now + value if isinstance(value, int) and not isinstance(value, bool) else value
        for name, value in (("iat", iat), ("nbf", nbf), ("exp", exp))
    }
    token = minted(iss=iss, aud=aud, sub=sub, jti=jti, **times)
    ours = outcome(
        jwt_time.decode,
        token,
        audience=AUDIENCE,
        issuer=ISSUER,
        leeway=LEEWAY,
        require=require,
        strict_aud=strict,
    )
    theirs = outcome(
        jwt.decode,
        token,
        audience=AUDIENCE,
        issuer=ISSUER,
        leeway=LEEWAY,
        options={"require": require, "strict_aud": strict},
    )
    assert ours == theirs


def test_the_helper_is_given_a_token_s_times_only_once_its_signature_holds() -> None:
    """An expired token another key signed is refused for its signature, as before."""
    stranger = ec.generate_private_key(ec.SECP384R1())
    token = jwt.encode({"iss": ISSUER, "aud": AUDIENCE, "exp": 1}, stranger, algorithm="ES384")
    with pytest.raises(jwt.InvalidSignatureError):
        jwt_time.decode(
            token,
            PUBLIC,
            algorithms=["ES384"],
            audience=AUDIENCE,
            issuer=ISSUER,
            leeway=LEEWAY,
            require=["exp"],
        )


def a_day_ahead() -> Any:
    """The engine's clock one day ahead of the operating system's, the monotonic one as it is."""
    return clock.override(
        utc=lambda: datetime.now(UTC) + timedelta(days=1), monotonic=time.monotonic
    )


def decoded(token: str) -> dict[str, Any]:
    return jwt_time.decode(
        token,
        PUBLIC,
        algorithms=[KEY.alg],
        audience=AUDIENCE,
        issuer=ISSUER,
        leeway=LEEWAY,
        require=["exp", "iss", "aud"],
    )


def test_an_override_moves_the_three_windows() -> None:
    """The review's two cases (`probe_jwt_clock.py`), and `nbf`: a token minted on the engine's
    clock is accepted, where the library's own clock calls it not yet valid; one that expired a
    day ago by the engine's clock is refused, where the library's own clock still accepts it."""
    real = int(time.time())
    with a_day_ahead():
        issued = int(clock.epoch_s())
        fresh = minted(iat=issued, nbf=issued, exp=issued + 300)
        assert decoded(fresh)["exp"] == issued + 300
        with pytest.raises(jwt.ImmatureSignatureError):  # the library alone, on the OS clock
            jwt.decode(fresh, PUBLIC, algorithms=[KEY.alg], audience=AUDIENCE, leeway=LEEWAY)
        stale = minted(iat=real - 60, exp=real + 240)  # in its window on the OS clock
        assert jwt.decode(stale, PUBLIC, algorithms=[KEY.alg], audience=AUDIENCE)
        with pytest.raises(jwt.ExpiredSignatureError):
            decoded(stale)
        with pytest.raises(jwt.ImmatureSignatureError, match="iat"):
            decoded(minted(iat=issued + 600, exp=issued + 900))
        with pytest.raises(jwt.ImmatureSignatureError, match="nbf"):
            decoded(minted(nbf=issued + 600, exp=issued + 900))
        # The leeway holds on the engine's clock too, on both sides.
        assert decoded(minted(iat=issued + LEEWAY - 5, exp=issued - LEEWAY + 5))
    with pytest.raises(jwt.ImmatureSignatureError):  # the override ended: the OS clock again
        decoded(fresh)
    assert decoded(stale)["exp"] == real + 240


class Keys:
    """An identity provider's key set, served with no network."""

    def get_json(self, url: str) -> dict[str, Any]:
        return {"keys": [KEY.jwk]}


def id_token(**claims: Any) -> dict[str, Any]:
    token = minted(nonce="n1", **claims)
    return oidc.verify_id_token(
        token,
        issuer=ISSUER,
        audience=AUDIENCE,
        nonce="n1",
        jwks_uri="https://idp.example.test/keys",
        http=Keys(),  # type: ignore[arg-type]
    )


def test_an_id_token_s_window_is_read_on_the_engine_s_clock() -> None:
    real = int(time.time())
    assert id_token(iat=real, exp=real + 300)["nonce"] == "n1"
    with a_day_ahead():
        issued = int(clock.epoch_s())
        assert id_token(iat=issued, nbf=issued, exp=issued + 300)["exp"] == issued + 300
        with pytest.raises(AuthError, match="ExpiredSignatureError"):
            id_token(iat=real - 60, exp=real + 240)
        with pytest.raises(AuthError, match="ImmatureSignatureError"):
            id_token(iat=issued + 600, exp=issued + 900)


def client_assertion(**claims: Any) -> tuple[dict[str, Any], str, int]:
    def client_for(client_id: str) -> dict[str, Any]:
        return {"client_id": client_id, "jwks": [KEY.jwk]}

    signed = assertion(KEY, "a" * 24, **claims)
    return backend_services.verify_assertion(signed, audience=TOKEN_URL, client_for=client_for)


def test_a_client_assertion_s_window_is_read_on_the_engine_s_clock() -> None:
    real = int(time.time())
    assert client_assertion()[2] == pytest.approx(real + 120, abs=5)
    with a_day_ahead():
        issued = int(clock.epoch_s())
        assert client_assertion(iat=issued, nbf=issued, exp=issued + 120)[2] == issued + 120
        with pytest.raises(backend_services._Refused, match="expired"):
            client_assertion()  # minted on the OS clock: a day old on the engine's
        with pytest.raises(backend_services._Refused, match="not-yet-valid"):
            client_assertion(iat=issued + 600, exp=issued + 700)
        with pytest.raises(backend_services._Refused, match="not-yet-valid"):
            client_assertion(nbf=issued + 600, exp=issued + 700)


EHR = "https://ehr.example.test"
SERVICE = "https://mendari.test/cds-services/synthetic"


def cds_call(**claims: Any) -> cds_clients.CdsCaller:
    client = cds_clients.CdsClient(
        id="ehr", title="A synthetic EHR", iss=EHR, org="default", fhir_servers=(), jwks=(KEY.jwk,)
    )
    return cds_clients.verify(
        cds_token(KEY, EHR, SERVICE, **claims),
        audience=SERVICE,
        now=clock.epoch_s(),
        clients={EHR: client},
        keys=lambda found, kid: found.jwks or (),
        claim=lambda value, until: True,
    )


def test_a_cds_token_s_window_is_read_on_the_engine_s_clock() -> None:
    assert cds_call().client.id == "ehr"
    with a_day_ahead():
        issued = int(clock.epoch_s())
        assert cds_call(iat=issued, nbf=issued, exp=issued + 300).client.id == "ehr"
        with pytest.raises(cds_clients.CdsRefused, match="expired"):
            cds_call()  # minted on the OS clock: a day old on the engine's
        with pytest.raises(cds_clients.CdsRefused, match="not_yet_valid"):
            cds_call(iat=issued + 600, exp=issued + 900)
        with pytest.raises(cds_clients.CdsRefused, match="not_yet_valid"):
            cds_call(iat=issued, nbf=issued + 600, exp=issued + 300)
