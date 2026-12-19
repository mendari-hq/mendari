# SPDX-License-Identifier: Apache-2.0
"""Request-scoped hosted archive work with synthetic credentials and an in-memory bucket."""

from __future__ import annotations

import base64
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from mendari import log_format as fmt
from mendari import settings
from mendari.cli import main
from mendari.core import clock
from mendari.core.audit import AuditStore
from mendari.core.log import archive_session, s3
from mendari.core.log import hosted as archive_writer
from mendari.core.log.heads import verifier_key
from mendari.core.log.integrator import Integrator
from mendari.errors import MendariError, StoreBusy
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
        # The operator recovery command can use up to 840 s of the role's 900 s.
        assert clock.monotonic() < options["until"] <= clock.monotonic() + 840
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


def test_an_unpublished_head_gets_the_budget_before_more_work_is_signed(
    db_target: str,
    tmp_path: Path,
    configured: tuple[Bucket, list[str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bucket, _ = configured
    with (
        TestClient(create_app(db_path=db_target, agents_paths=minis(tmp_path))) as client,
        AuditStore(db_target) as store,
    ):
        chained(store, 4)
        assert Integrator(store, KEY, origin=ORIGIN).turn().signed
        chained(store, 1)

        def exhausted(self: archive_writer.Archive, store: AuditStore) -> archive_writer.Published:
            return archive_writer.Published(0, True, 0, None)

        with monkeypatch.context() as patch:
            patch.setattr(archive_writer.Archive, "publish", exhausted)
            first = client.get(JOB, headers={**SECRET, **OIDC}).json()
        assert not first["signed"] and first["more"] and first["alert"] is None
        assert first["archive"] == {
            "heads": 0,
            "more": True,
            "size": 0,
            "behind": 5,
            "full_check": None,
        }
        assert not bucket.list_heads()
        with store._db.snapshot() as db:
            assert len(db.all("SELECT size FROM log_heads")) == 1
        next_run = client.get(JOB, headers={**SECRET, **OIDC}).json()
        assert next_run["signed"] and not next_run["more"]
        assert next_run["archive"].pop("full_check")["size"] == 6
        assert next_run["archive"] == {"heads": 2, "more": False, "size": 6, "behind": 0}
        assert len(bucket.list_heads()) == 2 and store.verify()["ok"]


def test_nothing_is_signed_while_the_archive_is_not_checked_up_to_its_checkpoint(
    db_target: str,
    tmp_path: Path,
    configured: tuple[Bucket, list[str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The row is lost, as at the first run after an upgrade. A run whose time ends in the walk
    signs nothing. One that ends the walk signs, and says when the whole was checked."""
    bucket, _ = configured
    walk = archive_writer.Archive._walk
    app = create_app(db_path=db_target, agents_paths=minis(tmp_path))
    with TestClient(app) as client, AuditStore(db_target) as store:
        for _ in range(3):
            chained(store, 2)
            first = client.get(JOB, headers={**SECRET, **OIDC}).json()
            assert first["signed"] and first["archive"]["full_check"]["size"] == 3
        with store._db.session(exclusive=False) as db:
            assert db.all("DELETE FROM settings WHERE name LIKE ? RETURNING name", ("%.checks",))
        chained(store, 2)

        def late(*args: Any, **options: Any) -> Any:
            raise s3.ArchiveError("archive_deadline")

        heads = len(bucket.list_heads())
        with monkeypatch.context() as patch:
            patch.setattr(archive_writer.Archive, "_walk", late)
            cut = client.get(JOB, headers={**SECRET, **OIDC}).json()
        assert not cut["signed"] and cut["more"] and cut["alert"] is None
        assert cut["archive"]["full_check"] is None and len(bucket.list_heads()) == heads
        assert store.runs()["archive"]["outcome"] == "partial"
        assert archive_writer.Archive._walk is walk
        done = client.get(JOB, headers={**SECRET, **OIDC}).json()
        assert done["signed"] and not done["more"]
        assert done["archive"]["full_check"]["size"] == 7
        assert 0 <= done["archive"]["full_check"]["age_s"] < 60
        began = str(store.runs()["archive"]["detail"]).split(":")[3]
        assert int(began) > 1_700_000_000


def test_a_fault_the_full_check_finds_is_alerted_and_stops_the_signer(
    db_target: str, tmp_path: Path, configured: tuple[Bucket, list[str]]
) -> None:
    bucket, _ = configured
    app = create_app(db_path=db_target, agents_paths=minis(tmp_path))
    with TestClient(app) as client, AuditStore(db_target) as store:
        for _ in range(2):
            chained(store, 2)
            assert client.get(JOB, headers={**SECRET, **OIDC}).json()["signed"]
        first = bucket.list_heads()[0]
        note = bucket.objects.pop(first)
        # A clock that goes on: a heartbeat in the millisecond of the head before it waits.
        ahead = clock.utc_now() + timedelta(days=8) - timedelta(seconds=time.monotonic())
        with clock.override(
            utc=lambda: ahead + timedelta(seconds=time.monotonic()), monotonic=time.monotonic
        ):
            found = client.get(JOB, headers={**SECRET, **OIDC}).json()
            assert found["alert"] == "log.untrusted"
            assert store.runs()["archive"]["detail"] == "untrusted"
            heads = len(bucket.list_heads())
            again = client.get(JOB, headers={**SECRET, **OIDC}).json()
            assert again["alert"] == "log.untrusted" and not again["signed"]
            assert len(bucket.list_heads()) == heads
            bucket.objects[first] = note
            healed = client.get(JOB, headers={**SECRET, **OIDC}).json()
        assert healed["signed"] and healed["alert"] is None
        assert healed["archive"]["full_check"]["age_s"] < 60


@pytest.mark.parametrize(
    ("error", "alert", "detail"),
    [
        (s3.Damaged("archive_invalid"), "log.untrusted", "untrusted"),
        (s3.ArchiveError("archive_unavailable"), "log.failed", "unavailable"),
    ],
)
def test_an_old_object_s3_refuses_stops_the_signer_at_the_run_that_finds_it(
    db_target: str,
    tmp_path: Path,
    configured: tuple[Bucket, list[str]],
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
    alert: str,
    detail: str,
) -> None:
    """S3 says a hidden or replaced object, or one it does not serve, by an error. Each run once
    signed and published one more head above it, with no end."""
    bucket, _ = configured
    app = create_app(db_path=db_target, agents_paths=minis(tmp_path))
    with TestClient(app) as client, AuditStore(db_target) as store:
        for _ in range(2):
            chained(store, 2)
            assert client.get(JOB, headers={**SECRET, **OIDC}).json()["signed"]
        first, get = bucket.list_heads()[0], bucket.get

        def refusing(path: str, *, limit: int) -> Any:
            if path == first:
                raise error
            return get(path, limit=limit)

        ahead = clock.utc_now() + timedelta(days=8) - timedelta(seconds=time.monotonic())
        with clock.override(
            utc=lambda: ahead + timedelta(seconds=time.monotonic()), monotonic=time.monotonic
        ):
            with monkeypatch.context() as patch:
                patch.setattr(bucket, "get", refusing)
                for again in range(5):
                    said = client.get(JOB, headers={**SECRET, **OIDC}).json()
                    assert said["alert"] == alert and said["signed"] is not bool(again)
                    assert store.runs()["archive"]["detail"] == detail
                    assert len(bucket.list_heads()) == 3
            healed = client.get(JOB, headers={**SECRET, **OIDC}).json()
        assert healed["signed"] and healed["alert"] is None
        assert healed["archive"]["full_check"]["age_s"] < 60


@pytest.mark.parametrize("lost", [False, True])
def test_a_run_another_overtakes_answers_more_and_no_alert(
    db_target: str,
    tmp_path: Path,
    configured: tuple[Bucket, list[str]],
    monkeypatch: pytest.MonkeyPatch,
    lost: bool,
) -> None:
    """Another run publishes while this one reads what its signature extends, or leaves its row in
    place of this one's (`lost`). Nothing is wrong with the archive."""
    bucket, _ = configured
    app = create_app(db_path=db_target, agents_paths=minis(tmp_path))
    with TestClient(app) as client, AuditStore(db_target) as store:
        chained(store, 2)
        assert client.get(JOB, headers={**SECRET, **OIDC}).json()["signed"]
        log = settings.log_settings()
        assert log.archive is not None
        until = clock.monotonic() + 60
        anchor, recall = archive_writer.Archive.anchor, archive_writer.Archive._recall
        others: list[dict[str, Any]] = []

        def overtaken(self: archive_writer.Archive) -> Any:
            monkeypatch.setattr(archive_writer.Archive, "anchor", anchor)

            def between(this: archive_writer.Archive) -> Any:
                said = recall(this)
                monkeypatch.setattr(archive_writer.Archive, "_recall", recall)
                chained(store, 2)
                others.append(client.get(JOB, headers={**SECRET, **OIDC}).json())
                return said

            if lost:
                with archive_session.session(log.archive, TOKEN, until, store) as other:  # type: ignore[arg-type]
                    row = other._memory
                    assert row is not None
                    old = row.load()
                    others.append(client.get(JOB, headers={**SECRET, **OIDC}).json())
                    row.doubt(old)
            else:
                monkeypatch.setattr(archive_writer.Archive, "_recall", between)
            return anchor(self)

        chained(store, 1)
        monkeypatch.setattr(archive_writer.Archive, "anchor", overtaken)
        said = client.get(JOB, headers={**SECRET, **OIDC}).json()
        assert [other["signed"] for other in others] == [True]
        assert said["alert"] is None and said["more"] and not said["signed"]
        assert said["archive"]["behind"] == 0 and not said["archive"]["more"]
        assert store.runs()["archive"]["outcome"] == "ok"
        assert len(bucket.list_heads()) == 2
        chained(store, 1)
        after = client.get(JOB, headers={**SECRET, **OIDC}).json()
        assert after["signed"] and not after["more"] and after["alert"] is None
        assert len(bucket.list_heads()) == 3


def test_no_archive_credentials_or_network_before_authentication(
    db_target: str, tmp_path: Path, configured: tuple[Bucket, list[str]]
) -> None:
    bucket, asked = configured
    app = create_app(db_path=db_target, agents_paths=minis(tmp_path))
    with TestClient(app) as client, AuditStore(db_target) as store:
        assert client.get(JOB, headers=OIDC).status_code == 401
        assert client.get(BINDING, headers=OIDC).status_code == 404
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


def test_a_busy_binding_read_is_retryable_without_contacting_storage(
    db_target: str,
    tmp_path: Path,
    configured: tuple[Bucket, list[str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MENDARI_OIDC_ISSUER", "https://idp.example.org")
    monkeypatch.setenv("MENDARI_OIDC_CLIENT_ID", "mendari-org")

    def busy(*args: Any) -> None:
        raise StoreBusy("connection")

    monkeypatch.setattr(archive_session, "binding", busy)
    app = create_app(db_path=db_target, agents_paths=minis(tmp_path))
    with TestClient(app) as client, AuditStore(db_target) as store:
        who = signed_in(store, role="admin", org="north", host="testserver")
        response = client.get(BINDING, headers=who)
        assert response.status_code == 503 and int(response.headers["Retry-After"]) > 0
        assert "could not be verified" not in response.text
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
        assert client.get(BINDING, headers=admins["north"]).status_code == 200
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


def test_the_client_and_an_operator_verify_the_copy_after_rotation_without_a_database(
    db_target: str,
    configured: tuple[Bucket, list[str]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import io

    import httpx

    from mendari.client import Client, LogTrust
    from tests.test_log_client import Served

    bucket, _ = configured
    monkeypatch.setattr("sys.stdin", io.StringIO(TOKEN + "\n"))
    log = settings.log_settings()
    assert log.archive is not None
    with TestClient(create_app(db_path=db_target, agents_paths=minis(tmp_path))) as client:
        with AuditStore(db_target) as store:
            chained(store, 7)
        assert client.get(JOB, headers={**SECRET, **OIDC}).json()["signed"]
        monkeypatch.setenv("MENDARI_LOG_NEXT_KEY", base64.b64encode(NEXT).decode())
        assert main(["log", "rotate-key", "--archive-token-stdin", "--db", db_target]) == 0
    monkeypatch.delenv("MENDARI_LOG_NEXT_KEY")
    monkeypatch.setenv("MENDARI_LOG_KEY", base64.b64encode(NEXT).decode())
    paths: list[str] = []

    def public(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        assert "authorization" not in request.headers
        return httpx.Response(200, content=bucket.read(request.url.path.removeprefix("/history/")))

    with TestClient(create_app(db_path=db_target, agents_paths=minis(tmp_path / "new"))) as client:
        with AuditStore(db_target) as store:
            chained(store, 1)
        reply = client.get(JOB, headers={**SECRET, **OIDC}).json()
        assert reply["signed"] and reply["archive"]["heads"] == 2
        reader = Client(
            "http://testserver",
            transport=Served(client),
            log=LogTrust(log.archive.root, export=log.archive.url),
            log_state=tmp_path / "client.json",
            export_transport=httpx.MockTransport(public),
        )
        assert reader.log_head().size == 10
        assert reader.check_export().verified
        assert paths == ["/history/checkpoint", "/history/log-keys.json"]
    monkeypatch.delenv("MENDARI_LOG_KEY")
    monkeypatch.setattr("sys.stdin", io.StringIO(TOKEN + "\n"))
    directory = tmp_path / "archive"
    args = ["log", "restore-archive", "--archive-token-stdin", "--dir", str(directory)]
    assert main(args) == 0
    answer = capsys.readouterr()
    assert "10 leaves and 3 heads" in answer.out and TOKEN not in answer.out + answer.err
    assert main(args) != 0


def test_a_database_writer_cannot_reassign_a_tenant_binding(
    db_target: str,
    configured: tuple[Bucket, list[str]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, asked = configured
    monkeypatch.setenv("MENDARI_OIDC_ISSUER", "https://idp.example.org")
    monkeypatch.setenv("MENDARI_OIDC_CLIENT_ID", "mendari-org")
    with (
        TestClient(create_app(db_path=db_target, agents_paths=minis(tmp_path))) as client,
        AuditStore(db_target) as store,
    ):
        north = signed_in(store, role="admin", org="north", host="testserver")
        south = signed_in(store, role="admin", org="south", host="testserver")
        chained(store, 3, orgs=("north", "south"))
        assert client.get(JOB, headers={**SECRET, **OIDC}).json()["signed"]
        before = client.get(BINDING, headers=north).json()
        assert before["archive"]["count"] == 2
        with store._db.session(exclusive=False) as db:
            rows = db.all(
                "SELECT name, value FROM settings WHERE name LIKE ? AND name NOT LIKE ?",
                ("log.archive.%", "%.checks"),
            )
            assert len(rows) == 2 and before["archive"]["bundle_id"] not in str(rows)
            for i, row in enumerate(rows):
                db.all(
                    "UPDATE settings SET value = ? WHERE name = ?",
                    (rows[1 - i]["value"], row["name"]),
                )
        for who in (north, south):
            assert client.get(BINDING, headers=who).status_code == 503
        assert asked == [TOKEN]
        assert client.get(JOB, headers={**SECRET, **OIDC}).json()["signed"]
        assert client.get(BINDING, headers=north).json() == before
        assert asked == [TOKEN, TOKEN]
