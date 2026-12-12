# SPDX-License-Identifier: Apache-2.0
"""Request-scoped hosted archive work with synthetic credentials and an in-memory bucket."""

from __future__ import annotations

import base64
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from mendari import log_format as fmt
from mendari import settings
from mendari.cli import main
from mendari.core import clock
from mendari.core.audit import AuditStore
from mendari.core.log import s3
from mendari.core.log.heads import verifier_key
from mendari.errors import MendariError
from mendari.server.app import create_app
from tests.conftest import hosted, signed_in
from tests.support.log_http import KEY, ORIGIN, minis, signing
from tests.test_hosted_archive import MAPPING_KEY, Bucket
from tests.test_log_integrator import NEXT, chained
from tests.test_log_scheduled import CRON, SECRET

TOKEN = "fresh-synthetic-request-token"
JOB = "/api/internal/log"
BINDING = "/api/log/archive"
OIDC = {"x-vercel-oidc-token": TOKEN}
CONFIG = {
    "MENDARI_LOG_EXPORT_URL": "https://archive.example.org/history",
    "MENDARI_LOG_ARCHIVE_BUCKET": "archive-synthetic",
    "MENDARI_LOG_ARCHIVE_REGION": "us-east-2",
    "MENDARI_LOG_ARCHIVE_ACCOUNT": "123456789012",
    "MENDARI_LOG_ARCHIVE_PREFIX": "history",
    "MENDARI_LOG_ARCHIVE_ROLE_ARN": "arn:aws:iam::210987654321:role/writer",
    "MENDARI_LOG_ARCHIVE_ROOT": fmt.key_text(verifier_key(ORIGIN, KEY)),
    "MENDARI_LOG_ARCHIVE_MAPPING_KEY": base64.b64encode(MAPPING_KEY).decode(),
}


@pytest.fixture
def configured(monkeypatch: pytest.MonkeyPatch) -> tuple[Bucket, list[str]]:
    hosted(monkeypatch)
    signing(monkeypatch)
    monkeypatch.setenv("VERCEL_ENV", "production")
    monkeypatch.setenv("VERCEL_OIDC_TOKEN", "ambient-credential-never-used")
    monkeypatch.setenv("CRON_SECRET", CRON)
    for name, value in CONFIG.items():
        monkeypatch.setenv(name, value)
    bucket = Bucket()
    asked: list[str] = []

    @contextmanager
    def fake(**options: Any) -> Iterator[Bucket]:
        asked.append(options["oidc_token"])
        assert options["oidc_token"] == TOKEN
        assert options["account"] == "123456789012" and options["prefix"] == "history"
        assert clock.monotonic() < options["until"] <= clock.monotonic() + 300
        yield bucket

    monkeypatch.setattr(s3, "from_vercel", fake)
    return bucket, asked


@pytest.mark.parametrize("name", [*CONFIG, "MENDARI_LOG_KEY"])
def test_half_an_archive_configuration_never_runs_an_unanchored_signer(
    configured: tuple[Bucket, list[str]],
    name: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(name)
    with pytest.raises(MendariError):
        settings.log_settings()


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("MENDARI_LOG_EXPORT_URL", "http://archive.example.org"),
        ("MENDARI_LOG_EXPORT_URL", "https://secret@archive.example.org/x"),
        ("MENDARI_LOG_EXPORT_URL", "https://archive.example.org/?key=bad"),
        ("MENDARI_LOG_ARCHIVE_MAPPING_KEY", base64.b64encode(KEY).decode()),
        ("MENDARI_LOG_ARCHIVE_MAPPING_KEY", "not-a-valid-key"),
        ("MENDARI_LOG_ARCHIVE_ROOT", fmt.key_text(verifier_key("another.example/log", KEY))),
        ("MENDARI_LOG_ARCHIVE_ACCOUNT", "000"),
        ("MENDARI_LOG_ARCHIVE_PREFIX", "../another"),
        ("MENDARI_LOG_ARCHIVE_ROLE_ARN", "arn:aws:iam::123456789012:role/writer"),
    ],
)
def test_archive_settings_reject_confused_identities_and_paths(
    configured: tuple[Bucket, list[str]], name: str, value: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(name, value)
    with pytest.raises(MendariError) as refused:
        settings.log_settings()
    assert value not in str(refused.value)


def test_no_archive_credentials_or_network_before_authentication(
    db_target: str, tmp_path: Path, configured: tuple[Bucket, list[str]]
) -> None:
    bucket, asked = configured
    app = create_app(db_path=db_target, agents_paths=minis(tmp_path))
    with TestClient(app) as client, AuditStore(db_target) as store:
        assert client.get(JOB, headers=OIDC).status_code == 401
        assert client.get(BINDING, headers=OIDC).status_code == 403
        assert not asked and not bucket.checked
        missing = client.get(JOB, headers=SECRET)
        assert missing.json()["alert"] == "log.failed"
        assert not asked and not bucket.checked
        assert client.get("/api/log/head").status_code == 404
        assert store.runs()["archive"]["outcome"] == "failed"
        chained(store, 3)
        response = client.get(JOB, headers={**SECRET, **OIDC})
        assert response.status_code == 200, response.text
        assert asked == [TOKEN]
        assert response.json()["signed"] and not response.json()["more"]
        archived = response.json()["archive"]
        assert archived["heads"] == 1 and archived["size"] == 4 and archived["behind"] == 0
        assert bucket.read("checkpoint").decode() == client.get("/api/log/head").json()["note"]
        assert store.runs()["archive"]["outcome"] == "ok"
        for secret in [TOKEN, CONFIG["MENDARI_LOG_ARCHIVE_MAPPING_KEY"]]:
            assert secret not in response.text + repr(settings.log_settings()) + str(store.runs())
        del bucket.objects["root.json"]
        chained(store, 1)
        refused = client.get(JOB, headers={**SECRET, **OIDC}).json()
        assert refused["alert"] and not refused["signed"]
        assert len(bucket.list_heads()) == 1
        assert store.verify()["ok"]


@pytest.mark.parametrize("value", ["preview", "development", ""])
def test_a_preview_never_activates_the_production_archive(
    configured: tuple[Bucket, list[str]],
    value: str,
    monkeypatch: pytest.MonkeyPatch,
    db_target: str,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("VERCEL_ENV", value)
    with pytest.raises(MendariError, match="production"):
        create_app(db_path=db_target, agents_paths=minis(tmp_path))
    assert not configured[1]


def test_only_the_current_administrator_can_read_their_binding(
    db_target: str,
    tmp_path: Path,
    configured: tuple[Bucket, list[str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MENDARI_OIDC_ISSUER", "https://idp.example.org")
    monkeypatch.setenv("MENDARI_OIDC_CLIENT_ID", "mendari-org")
    bucket, asked = configured
    app = create_app(db_path=db_target, agents_paths=minis(tmp_path))
    with TestClient(app) as client, AuditStore(db_target) as store:
        admins = {
            org: signed_in(store, role="admin", org=org, host="testserver")
            for org in ("north", "south", "empty")
        }
        viewer = signed_in(store, role="viewer", org="north", host="testserver")
        chained(store, 3, orgs=("north", "south"))
        assert client.get(BINDING, headers=OIDC).status_code == 401
        assert client.get(BINDING, headers={**viewer, **OIDC}).status_code == 403
        assert not asked
        assert client.get(JOB, headers={**SECRET, **OIDC}).json()["signed"]
        assert client.get(BINDING, headers=admins["north"]).status_code == 503
        assert asked == [TOKEN]
        north = client.get(BINDING, headers={**admins["north"], **OIDC})
        south = client.get(BINDING, headers={**admins["south"], **OIDC})
        assert north.status_code == 200 and "no-store" in north.headers["cache-control"]
        assert north.json()["archive"]["count"] == 2
        assert south.json()["archive"]["count"] == 1
        assert north.json()["archive"]["bundle_id"] != south.json()["archive"]["bundle_id"]
        assert (
            client.get(
                BINDING, params={"org": "south"}, headers={**admins["north"], **OIDC}
            ).status_code
            == 422
        )
        assert client.get(BINDING, headers={**admins["empty"], **OIDC}).json() == {"archive": None}
        assert not any("north" in path or "south" in path for path in bucket.objects)


def test_rotation_cannot_skip_the_archive_when_an_operator_uses_the_command(
    db_target: str,
    configured: tuple[Bucket, list[str]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import io

    monkeypatch.setenv("MENDARI_LOG_NEXT_KEY", base64.b64encode(NEXT).decode())
    with AuditStore(db_target) as store:
        chained(store, 1)
    args = ["log", "rotate-key", "--db", db_target]
    assert main(args) != 0
    assert "archive" in capsys.readouterr().err
    assert not configured[1]
    monkeypatch.setattr("sys.stdin", io.StringIO(TOKEN + "\n"))
    assert main([*args, "--archive-token-stdin"]) != 0  # uninitialized archive
    assert TOKEN not in capsys.readouterr().err
    assert configured[1] == [TOKEN]
