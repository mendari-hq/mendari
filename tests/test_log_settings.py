# SPDX-License-Identifier: Apache-2.0
"""The log's settings (ADR-0039; `settings.log_settings`, `settings.log_origin`): each rule a
setting is held to, each default, and a key never shown.

Every key here is a synthetic seed."""

from __future__ import annotations

import base64
import re

import pytest

from mendari import settings
from mendari.errors import MendariError
from tests.conftest import hosted

KEY = base64.b64encode(bytes(range(32))).decode()
NEXT = base64.b64encode(bytes(range(32, 64))).decode()
NAMES = (
    "MENDARI_LOG_KEY",
    "MENDARI_LOG_NEXT_KEY",
    "MENDARI_LOG_BATCH_MS",
    "MENDARI_LOG_LAG_ALERT_S",
    "MENDARI_LOG_ORIGIN",
    "MENDARI_PUBLIC_URL",
)


@pytest.fixture(autouse=True)
def unset(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in NAMES:
        monkeypatch.delenv(name, raising=False)


def test_unset_the_tree_is_built_and_nothing_signed_every_200_ms() -> None:
    said = settings.log_settings()
    assert (said.key, said.next_key, said.batch_ms) == (None, None, 200)
    assert said.lag_alert_s == 300  # five minutes behind, and `log.lagging` is alerted


@pytest.mark.parametrize(
    ("value", "s"), [("60", 60), ("86400", 86_400), ("172800", 172_800), (" 900 ", 900)]
)
def test_the_lags_bound_is_60_s_to_two_days(
    monkeypatch: pytest.MonkeyPatch, value: str, s: int
) -> None:
    monkeypatch.setenv("MENDARI_LOG_LAG_ALERT_S", value)
    assert settings.log_settings().lag_alert_s == s


def test_a_hosted_lags_bound_is_past_its_daily_integration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The hosted log is integrated by a job that runs once a day: a bound of five minutes would
    page every day. Its default is 25 hours, and what is set is taken as anywhere."""
    hosted(monkeypatch)
    assert settings.log_settings().lag_alert_s == 90_000
    monkeypatch.setenv("MENDARI_LOG_LAG_ALERT_S", "3600")
    assert settings.log_settings().lag_alert_s == 3_600


@pytest.mark.parametrize("value", ["59", "172801", "0", "-1", "1.5", "soon"])
def test_a_lags_bound_past_its_bounds_stops_the_server(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("MENDARI_LOG_LAG_ALERT_S", value)
    with pytest.raises(
        MendariError, match="MENDARI_LOG_LAG_ALERT_S is a whole number, 60 to 172800"
    ):
        settings.log_settings()


def test_the_log_s_name_is_held_beside_the_key_only_when_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`origin` is MENDARI_LOG_ORIGIN as set (None unset): never one drawn, which would name no
    log the database holds."""
    assert settings.log_settings().origin is None
    monkeypatch.setenv("MENDARI_LOG_ORIGIN", "decide.example.org/mendari/log")
    assert settings.log_settings().origin == "decide.example.org/mendari/log"


def test_a_key_without_the_log_s_name_stops_the_server(monkeypatch: pytest.MonkeyPatch) -> None:
    """A key signs only the log MENDARI_LOG_ORIGIN names (ADR-0039, point 12): set without it, it
    would sign nothing while the deployment showed a key. Refused at start, saying what to set and
    that it is set before the upgrade that opens the log, whose migration names the log from it."""
    monkeypatch.setenv("MENDARI_LOG_KEY", KEY)
    with pytest.raises(MendariError) as refused:
        settings.log_settings()
    said = str(refused.value)
    assert "MENDARI_LOG_ORIGIN" in said and "before the upgrade that opens the log" in said
    assert KEY not in said
    monkeypatch.setenv("MENDARI_LOG_ORIGIN", "decide.example.org/mendari/log")
    assert settings.log_settings().origin == "decide.example.org/mendari/log"


def test_each_key_is_an_ed25519_seed_and_never_shown(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MENDARI_LOG_KEY", f"  {KEY} ")
    monkeypatch.setenv("MENDARI_LOG_NEXT_KEY", NEXT)
    monkeypatch.setenv("MENDARI_LOG_ORIGIN", "decide.example.org/mendari/log")
    said = settings.log_settings()
    assert (said.key, said.next_key) == (bytes(range(32)), bytes(range(32, 64)))
    shown = repr(said) + str(said)
    assert KEY not in shown and repr(said.key) not in shown and repr(said.next_key) not in shown


@pytest.mark.parametrize(
    "value",
    [
        base64.b64encode(bytes(31)).decode(),
        base64.b64encode(bytes(33)).decode(),
        KEY[:-1],  # not base64: its padding cut
        KEY.replace("A", "*", 1),
        "x",
    ],
)
@pytest.mark.parametrize("name", ["MENDARI_LOG_KEY", "MENDARI_LOG_NEXT_KEY"])
def test_a_key_of_another_form_stops_the_server(
    monkeypatch: pytest.MonkeyPatch, name: str, value: str
) -> None:
    monkeypatch.setenv("MENDARI_LOG_KEY", KEY)
    monkeypatch.setenv(name, value)
    with pytest.raises(MendariError, match=f"{name} must be 32 random bytes in base64"):
        settings.log_settings()


@pytest.mark.parametrize("key", [None, KEY])
def test_the_next_key_is_set_only_beside_another(
    monkeypatch: pytest.MonkeyPatch, key: str | None
) -> None:
    """Alone, there is no key it could be introduced by; beside itself, it introduces nothing."""
    if key is not None:
        monkeypatch.setenv("MENDARI_LOG_KEY", key)
    monkeypatch.setenv("MENDARI_LOG_NEXT_KEY", KEY)
    with pytest.raises(MendariError, match="set only beside MENDARI_LOG_KEY, and to another key"):
        settings.log_settings()


@pytest.mark.parametrize(("value", "ms"), [("50", 50), ("1000", 1_000), (" 200 ", 200)])
def test_a_batch_is_50_to_1000_ms(monkeypatch: pytest.MonkeyPatch, value: str, ms: int) -> None:
    monkeypatch.setenv("MENDARI_LOG_BATCH_MS", value)
    assert settings.log_settings().batch_ms == ms


@pytest.mark.parametrize("value", ["49", "1001", "0", "-50", "200.5", "fast"])
def test_a_batch_past_its_bounds_stops_the_server(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("MENDARI_LOG_BATCH_MS", value)
    with pytest.raises(MendariError, match="MENDARI_LOG_BATCH_MS is a whole number, 50 to 1000"):
        settings.log_settings()


@pytest.mark.parametrize(
    ("public", "origin"),
    [
        (None, "localhost/mendari/log"),
        ("https://decide.example.org", "decide.example.org/mendari/log"),
        (
            "https://user:secret@Decide.Example.org:8443/base/",
            "decide.example.org:8443/mendari/log",
        ),
        # No origin starts with `mendari.` (section 7.1): a name under the host's own.
        ("https://mendari.example.org", "log.mendari.example.org/mendari/log"),
    ],
)
def test_an_origin_is_the_public_hosts_by_default(
    monkeypatch: pytest.MonkeyPatch, public: str | None, origin: str
) -> None:
    """With 8 hex digits of its own: two databases opened alike, staging and production, never
    share a name, nor so a head that verifies in both."""
    if public is not None:
        monkeypatch.setenv("MENDARI_PUBLIC_URL", public)
    said = settings.log_origin()
    assert re.fullmatch(re.escape(origin) + "/[0-9a-f]{8}", said), said
    assert len({settings.log_origin() for _ in range(20)}) == 20


def test_a_default_origin_past_255_bytes_names_the_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Drawn from MENDARI_PUBLIC_URL, nobody set MENDARI_LOG_ORIGIN: the refusal names both."""
    monkeypatch.setenv("MENDARI_PUBLIC_URL", "https://" + "a" * 240 + ".example.org")
    with pytest.raises(MendariError) as refused:
        settings.log_origin()
    said = str(refused.value)
    assert "MENDARI_PUBLIC_URL" in said and "set MENDARI_LOG_ORIGIN" in said, said


def test_an_origin_given_is_taken_as_it_is(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MENDARI_PUBLIC_URL", "https://decide.example.org")
    monkeypatch.setenv("MENDARI_LOG_ORIGIN", " site.example.org/decisions ")
    assert settings.log_origin() == "site.example.org/decisions"


@pytest.mark.parametrize(
    "value", ["mendari.example.org/log", "a b", "a+b", "\N{GREEK SMALL LETTER ALPHA}", "x" * 256]
)
def test_an_origin_of_another_form_is_refused(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("MENDARI_LOG_ORIGIN", value)
    with pytest.raises(MendariError, match="MENDARI_LOG_ORIGIN must be the log's name"):
        settings.log_origin()
