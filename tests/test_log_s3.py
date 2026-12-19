# SPDX-License-Identifier: Apache-2.0
"""The archive's AWS boundary, through the real signer, HTTP client and deadline.
Only the two in-memory AWS endpoints below exist. Even DNS is an error in these tests.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import re
import socket
import ssl
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import FrozenInstanceError
from datetime import UTC, datetime, timedelta
from fnmatch import fnmatchcase
from threading import Lock
from typing import Any
from urllib.parse import parse_qs

import httpcore
import httpx
import pytest

from mendari.core import clock
from mendari.core.log.s3 import (
    ArchiveError,
    Conflict,
    Damaged,
    Object,
    S3Archive,
    from_vercel,
)

BUCKET = "synthetic-locked-archive"
REGION = "us-east-2"
ACCOUNT = "0" * 12
WRITER = "1" * 12
ROLE = f"arn:aws:iam::{WRITER}:role/archive-writer"
SESSION = f"arn:aws:sts::{WRITER}:assumed-role/archive-writer/mendari-archive"
INSPECTOR = f"arn:aws:iam::{ACCOUNT}:role/mendari-archive-inspector"
TOKEN = "synthetic.oidc.token"
STS = f"sts.{REGION}.amazonaws.com"
S3 = f"{BUCKET}.s3.{REGION}.amazonaws.com"
PREFIX = "exports/one"
HEAD = "heads/" + "0" * 19 + "1-" + "0" * 19 + "2"
BUNDLE = "org/" + "a" * 32 + "/000.p/1"
VERSION = "v/+=3"
ETAG = '"f00ba4"'
DATA = b"synthetic object"
MISSING = b"<Error><Code>NoSuchKey</Code></Error>"
CREDENTIALS = f"""<AssumeRoleWithWebIdentityResponse xmlns="https://sts.amazonaws.com/doc/2011-06-15/">
  <AssumeRoleWithWebIdentityResult>
    <AssumedRoleUser><Arn>{SESSION}</Arn></AssumedRoleUser>
    <Credentials>
      <AccessKeyId>SYNTHETICACCESSKEY</AccessKeyId>
      <SecretAccessKey>synthetic-secret</SecretAccessKey>
      <SessionToken>private-session-token</SessionToken>
      <Expiration>2026-01-01T00:15:00Z</Expiration>
    </Credentials>
  </AssumeRoleWithWebIdentityResult>
</AssumeRoleWithWebIdentityResponse>""".encode()
NS = "http://s3.amazonaws.com/doc/2006-03-01/"
VERSIONING = f"""<VersioningConfiguration xmlns="{NS}">
<Status>Enabled</Status></VersioningConfiguration>""".encode()
LOCK = f"""<ObjectLockConfiguration xmlns="{NS}"><ObjectLockEnabled>Enabled</ObjectLockEnabled>
<Rule><DefaultRetention><Mode>COMPLIANCE</Mode><Years>6</Years></DefaultRetention></Rule>
</ObjectLockConfiguration>""".encode()


def checksum(data: bytes) -> str:
    return base64.b64encode(hashlib.sha256(data).digest()).decode()


def metadata(data: bytes = DATA) -> dict[str, str]:
    return {
        "Content-Length": str(len(data)),
        "ETag": ETAG,
        "x-amz-version-id": VERSION,
        "x-amz-checksum-sha256": checksum(data),
        "x-amz-checksum-type": "FULL_OBJECT",
        "x-amz-object-lock-mode": "COMPLIANCE",
        "x-amz-object-lock-retain-until-date": "2031-06-01T00:00:00.000Z",
        "Last-Modified": "Sun, 01 Jun 2025 00:00:00 GMT",
    }


def page(names: list[str], *, after: str | None = None, more: bool = False) -> bytes:
    items = "".join(f"<Contents><Key>{PREFIX}/{name}</Key></Contents>" for name in names)
    cursor = f"<StartAfter>{PREFIX}/{after}</StartAfter>" if after else ""
    next_page = "<NextContinuationToken>opaque</NextContinuationToken>" if more else ""
    return f"""<ListBucketResult xmlns="{NS}"><Name>{BUCKET}</Name><Prefix>{PREFIX}/heads/</Prefix>
    <KeyCount>{len(names)}</KeyCount><MaxKeys>2</MaxKeys>{cursor}
    <IsTruncated>{str(more).lower()}</IsTruncated>{items}{next_page}</ListBucketResult>""".encode()


class AWS:
    def __init__(self) -> None:
        self.calls: list[httpx.Request] = []
        self.now = 0.0
        self.utc = datetime(2026, 1, 1, tzinfo=UTC)
        self.trickle = ""
        self.waits: list[float | None] = []
        self.answer: Callable[[httpx.Request], httpx.Response] = self.normal

    def normal(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == STS:
            role = parse_qs(request.content.decode())["RoleArn"][0]
            if role != ROLE:
                assumed = (
                    f"arn:aws:sts::{ACCOUNT}:assumed-role/{role.rsplit('/', 1)[1]}/mendari-archive"
                )
                answer = (
                    CREDENTIALS.replace(SESSION.encode(), assumed.encode())
                    .replace(b"SYNTHETICACCESSKEY", b"INSPECTORACCESSKEY")
                    .replace(b"private-session-token", b"private-inspector-token")
                )
                return httpx.Response(200, content=answer)
            return httpx.Response(200, content=CREDENTIALS)
        if request.url.path == "/":
            if request.method == "HEAD":
                return httpx.Response(200, headers={"x-amz-bucket-region": REGION})
            if "versioning" in request.url.params:
                return httpx.Response(200, content=VERSIONING)
            if "object-lock" in request.url.params:
                return httpx.Response(200, content=LOCK)
            return httpx.Response(200, content=page([]))
        headers = metadata()
        if request.method == "PUT":
            return httpx.Response(
                200,
                headers={
                    "x-amz-version-id": VERSION,
                    "x-amz-checksum-sha256": checksum(request.content),
                    "ETag": ETAG,
                },
            )
        body = DATA if request.method == "GET" else b""
        return httpx.Response(200, headers=headers, content=body)

    def reply(self, status: int = 200, data: bytes = b"", **headers: str) -> None:
        self.answer = lambda _: httpx.Response(status, content=data, headers=headers)

    def open(self, **overrides: Any) -> S3Archive:
        settings: dict[str, Any] = dict(
            bucket=BUCKET,
            region=REGION,
            account=ACCOUNT,
            prefix=PREFIX,
            role_arn=ROLE,
            oidc_token=TOKEN,
            until=30.0,
        )
        return from_vercel(**(settings | overrides))


class Wire(httpcore.NetworkStream):
    """One HTTP/1.1 exchange. Split the response inside the status line or body on demand."""

    def __init__(self, aws: AWS, host: str) -> None:
        self.aws = aws
        self.host = host
        self.sent = b""
        self.received: bytes | None = None

    def start_tls(
        self,
        ssl_context: ssl.SSLContext,
        server_hostname: str | None = None,
        timeout: float | None = None,
    ) -> Wire:
        assert ssl_context.verify_mode == ssl.CERT_REQUIRED and ssl_context.check_hostname
        assert self.host == server_hostname
        return self

    def write(self, buffer: bytes, timeout: float | None = None) -> None:
        self.sent += buffer

    def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        self.aws.waits.append(timeout)
        if self.received is None:
            head, data = self.sent.split(b"\r\n\r\n", 1)
            line, *fields = head.decode().split("\r\n")
            method, path, _ = line.split()
            headers = httpx.Headers(dict(s.split(": ", 1) for s in fields))
            assert headers["host"] == self.host
            assert int(headers.get("content-length", "0")) == len(data)
            call = httpx.Request(
                method, "https://" + self.host + path, headers=headers, content=data
            )
            self.aws.calls.append(call)
            response = self.aws.answer(call)
            response.headers["connection"] = "close"
            lines = [f"HTTP/1.1 {response.status_code} Response"]
            lines.extend(f"{k}: {v}" for k, v in response.headers.items())
            reply = ("\r\n".join(lines) + "\r\n\r\n").encode()
            self.received = reply + response.content
            if self.aws.trickle == "body":
                max_bytes = len(reply)
        if self.aws.trickle:
            self.aws.now += 0.25
            if self.aws.trickle == "headers" or not self.received.startswith(b"HTTP/1.1"):
                max_bytes = 1
        sent, self.received = self.received[:max_bytes], self.received[max_bytes:]
        return sent

    def close(self) -> None:
        pass


@pytest.fixture()
def aws(monkeypatch: pytest.MonkeyPatch) -> Iterator[AWS]:
    endpoint = AWS()

    def connect_tcp(self: object, host: str, port: int, *args: Any, **kwargs: Any) -> Wire:
        if host not in {STS, S3} or port != 443:
            pytest.fail("unexpected endpoint")
        return Wire(endpoint, host)

    def forbidden(*args: Any, **kwargs: Any) -> None:
        pytest.fail("real network attempted")

    monkeypatch.setattr(socket, "getaddrinfo", forbidden)
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(httpcore.SyncBackend, "connect_tcp", connect_tcp)
    with clock.override(utc=lambda: endpoint.utc, monotonic=lambda: endpoint.now):
        yield endpoint


@pytest.fixture()
def archive(aws: AWS) -> Iterator[S3Archive]:
    with aws.open() as store:
        store.check()
        aws.calls.clear()
        yield store


def test_only_explicit_identity_and_fixed_regional_endpoints(
    aws: AWS, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    for key in (
        "AWS_PROFILE",
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "VERCEL_OIDC_TOKEN",
        "AWS_WEB_IDENTITY_TOKEN_FILE",
        "AWS_SHARED_CREDENTIALS_FILE",
        "AWS_CONFIG_FILE",
        "AWS_CA_BUNDLE",
        "SSL_CERT_FILE",
    ):
        monkeypatch.setenv(key, "ambient")
    for key in ("AWS_ENDPOINT_URL", "AWS_ENDPOINT_URL_S3", "AWS_ENDPOINT_URL_STS", "HTTPS_PROXY"):
        monkeypatch.setenv(key, "https://wrong.invalid")
    with aws.open() as store:
        store.check()
        result = store.get(BUNDLE, limit=len(DATA))
        assert result == Object(DATA, ETAG, VERSION)
        assert result is not None
        with pytest.raises(FrozenInstanceError):
            setattr(result, "data", b"")  # noqa: B010
        assert DATA.decode() not in repr(result)
    sts, inspector, bucket, versioning, lock, fetched = aws.calls
    assert sts.url.host == STS and sts.method == "POST" and not sts.url.query
    assert "authorization" not in sts.headers
    assert parse_qs(sts.content.decode()) == {
        "Action": ["AssumeRoleWithWebIdentity"],
        "Version": ["2011-06-15"],
        "WebIdentityToken": [TOKEN],
        "RoleArn": [ROLE],
        "DurationSeconds": ["900"],
        "RoleSessionName": ["mendari-archive"],
    }
    assert inspector.url == sts.url and inspector.method == "POST"
    assert "authorization" not in inspector.headers
    assert parse_qs(inspector.content.decode()) == parse_qs(sts.content.decode()) | {
        "RoleArn": [INSPECTOR],
    }
    assert bucket.method == "HEAD" and bucket.url.path == "/"
    assert "versioning" in versioning.url.params
    assert "object-lock" in lock.url.params
    assert fetched.url.path == f"/{PREFIX}/{BUNDLE}"
    assert fetched.headers["x-amz-checksum-mode"] == "ENABLED"
    for call in aws.calls[2:]:
        assert call.url.host == S3
        assert call.headers["x-amz-expected-bucket-owner"] == ACCOUNT
        inspecting = call in (versioning, lock)
        token = "private-inspector-token" if inspecting else "private-session-token"
        key = "INSPECTORACCESSKEY" if inspecting else "SYNTHETICACCESSKEY"
        assert call.headers["x-amz-security-token"] == token
        auth = call.headers["authorization"]
        assert auth.startswith(f"AWS4-HMAC-SHA256 Credential={key}/")
        assert f"/{REGION}/s3/aws4_request" in auth
        assert "x-amz-expected-bucket-owner" in auth
        assert "x-amz-security-token" in auth
        assert TOKEN not in str(call.headers)
        assert call.headers["x-amz-content-sha256"] == hashlib.sha256(call.content).hexdigest()
    for secret in (BUCKET, BUNDLE, ROLE, TOKEN, "private-session-token", "SYNTHETICACCESSKEY"):
        assert secret not in caplog.text


@pytest.mark.parametrize(
    "settings",
    [
        {"bucket": "bad.example"},
        {"bucket": "bad/evil"},
        {"bucket": "alias-s3alias"},
        {"bucket": "bad--x-s3"},
        {"region": "us-east-1.invalid"},
        {"region": "xx-fake-1"},
        {"account": "1"},
        {"prefix": ""},
        {"prefix": "../escape"},
        {"prefix": "/"},
        {"prefix": "one//two"},
        {"prefix": "unsafe*"},
        {"role_arn": "arn:aws:iam::wrong"},
        {"role_arn": ROLE.replace(WRITER, ACCOUNT)},
        {"role_arn": ROLE + "*"},
        {"inspector_role_arn": ROLE},
        {"inspector_role_arn": ""},
        {"inspector_role_arn": INSPECTOR + "*"},
        {"oidc_token": ""},
        {"oidc_token": "supplied\nline"},
        {"oidc_token": "a" * 20001},
        {"until": 0},
        {"until": float("nan")},
        {"until": float("inf")},
    ],
)
def test_fails_before_credentials_or_network(aws: AWS, settings: dict[str, Any]) -> None:
    with pytest.raises(ArchiveError):
        aws.open(**settings)
    assert not aws.calls


@pytest.mark.parametrize(
    "old,new",
    [
        (b"private-session-token", b""),
        (b"synthetic-secret", b""),
        (b"SYNTHETICACCESSKEY", b""),
        (SESSION.encode(), b"different-identity"),
        (b"2026", b"2025"),
        (b"2026", b"invalid"),
        (b"<Credentials>", b"<Wrong>"),
    ],
)
def test_incomplete_or_expired_sts_session_is_refused(aws: AWS, old: bytes, new: bytes) -> None:
    aws.reply(200, CREDENTIALS.replace(old, new))
    with pytest.raises(ArchiveError):
        aws.open()
    assert len(aws.calls) == 1


@pytest.mark.parametrize("where", ["sts", "s3"])
@pytest.mark.parametrize("status", [301, 307, 403, 429, 503])
def test_no_redirect_or_retry_or_remote_detail(
    aws: AWS, where: str, status: int, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    store = aws.open() if where == "s3" else None
    aws.calls.clear()
    aws.reply(status, b"private-error-message", location="https://wrong.invalid")
    with pytest.raises(ArchiveError) as error:
        if store is None:
            aws.open()
        else:
            with store:
                store.check()
    assert len(aws.calls) == 1
    assert error.value.__context__ is None and error.value.__cause__ is None
    for secret in (TOKEN, BUCKET, "private-error-message", "private-session-token"):
        assert secret not in str(error.value) + caplog.text


@pytest.mark.parametrize(
    "operation,old,new",
    [
        ("versioning", b"Enabled", b"Suspended"),
        ("versioning", b"Enabled", b""),
        ("object-lock", b"Enabled", b"Disabled"),
        ("object-lock", b"COMPLIANCE", b"GOVERNANCE"),
        ("object-lock", b"<Years>6", b"<Years>5"),
        ("object-lock", b"<Years>6", b"<Years>6.5"),
        ("object-lock", b"<Years>6</Years>", b"<Days>3000</Days>"),
        ("object-lock", b"<Mode>", b"<Days>1</Days><Mode>"),
        ("object-lock", b"<Mode>", b"<DefaultEventHold/><Mode>"),
        ("object-lock", b"<Mode>", b"<Mode>GOVERNANCE</Mode><Mode>"),
        ("object-lock", b"</Rule>", b""),
    ],
)
def test_default_must_be_fixed_years_in_compliance(
    aws: AWS, operation: str, old: bytes, new: bytes
) -> None:
    with aws.open() as store:

        def answer(request: httpx.Request) -> httpx.Response:
            if operation in request.url.params:
                original = VERSIONING if operation == "versioning" else LOCK
                return httpx.Response(200, content=original.replace(old, new))
            return aws.normal(request)

        aws.answer = answer
        with pytest.raises(ArchiveError):
            store.check()


def test_wrong_region_fails_before_inspection(aws: AWS) -> None:
    with aws.open() as store:
        aws.reply(200, b"", **{"x-amz-bucket-region": "us-east-1"})
        with pytest.raises(ArchiveError):
            store.check()
    assert [call.method for call in aws.calls] == ["POST", "POST", "HEAD"]


def test_only_a_missing_key_is_absent(aws: AWS, archive: S3Archive) -> None:
    aws.reply(404, MISSING)
    assert archive.get(HEAD, limit=1024) is None
    for body, headers in [
        (b"", {}),
        (b"invalid", {}),
        (b"<Error><Code>NoSuchBucket</Code></Error>", {}),
        (MISSING, {"x-amz-delete-marker": "true"}),
        (MISSING, {"x-amz-version-id": VERSION}),
        (MISSING.replace(b"</Error>", b"<Key>different</Key></Error>"), {}),
    ]:
        aws.reply(404, body, **headers)
        with pytest.raises(ArchiveError) as refused:
            archive.get(HEAD, limit=1024)
        # Only a version hidden behind a marker says something of the object itself.
        assert isinstance(refused.value, Damaged) is bool(headers)
    for status in (403, 500, 503):
        aws.reply(status, MISSING)
        with pytest.raises(ArchiveError) as refused:
            archive.get(HEAD, limit=1024)
        assert not isinstance(refused.value, Damaged)


@pytest.mark.parametrize(
    "header,value",
    [
        ("x-amz-delete-marker", "true"),
        ("x-amz-version-id", "null"),
        ("x-amz-version-id", None),
        ("x-amz-checksum-sha256", "invalid"),
        ("x-amz-checksum-sha256", None),
        ("x-amz-checksum-type", "COMPOSITE"),
        ("x-amz-object-lock-mode", "GOVERNANCE"),
        ("x-amz-object-lock-mode", None),
        ("x-amz-object-lock-retain-until-date", None),
        ("x-amz-object-lock-retain-until-date", "2031-05-31T23:59:59Z"),
        ("x-amz-object-lock-retain-until-date", "2031-06-01T00:00:00"),
        ("Last-Modified", None),
        ("Last-Modified", "invalid"),
        ("ETag", None),
        ("ETag", "*"),
        ("Content-Encoding", "gzip"),
    ],
)
def test_unsafe_object_is_never_a_hit_or_a_miss(
    aws: AWS, archive: S3Archive, header: str, value: str | None
) -> None:
    fields = metadata()
    if value is None:
        del fields[header]
    else:
        fields[header] = value

    def answer(request: httpx.Request) -> httpx.Response:
        response = httpx.Response(200, content=DATA)
        response.headers = httpx.Headers(fields)  # httpx would decode what it is told is gzip
        return response

    aws.answer = answer
    with pytest.raises(Damaged) as refused:
        archive.get(BUNDLE, limit=100)
    assert refused.value.__context__ is None and refused.value.__cause__ is None
    aws.reply(200, DATA, **metadata())
    with pytest.raises(Damaged):
        archive.get(BUNDLE, limit=len(DATA) - 1)


def test_six_years_is_a_calendar_anniversary_and_must_still_be_in_force(
    aws: AWS, archive: S3Archive
) -> None:
    fields = metadata()
    fields["Last-Modified"] = "Wed, 01 Jan 2020 00:00:00 GMT"
    fields["x-amz-object-lock-retain-until-date"] = "2026-01-01T00:00:00Z"
    aws.reply(200, DATA, **fields)
    with pytest.raises(ArchiveError):
        archive.get(HEAD, limit=100)
    fields["x-amz-object-lock-retain-until-date"] = "2026-01-01T00:00:01Z"
    aws.reply(200, DATA, **fields)
    assert archive.get(HEAD, limit=100) == Object(DATA, ETAG, VERSION)


@pytest.mark.parametrize(
    "name",
    [
        "root.json",
        HEAD,
        "tile/0/000.p/1",
        BUNDLE,
        "private/prepare/start",
        "checkpoint",
        "log-keys.json",
    ],
)
def test_create_is_conditional_and_checks_the_written_version_then_current(
    aws: AWS, archive: S3Archive, name: str
) -> None:
    assert archive.create(name, DATA) == Object(DATA, ETAG, VERSION)
    put, written, current = aws.calls
    assert [call.method for call in aws.calls] == ["PUT", "HEAD", "HEAD"]
    assert put.headers["if-none-match"] == "*" and "if-match" not in put.headers
    assert "if-none-match" in put.headers["authorization"]
    assert put.headers["x-amz-checksum-sha256"] == checksum(DATA)
    assert put.headers["x-amz-sdk-checksum-algorithm"] == "SHA256"
    assert put.content == DATA
    assert not any("object-lock" in field for field in put.headers)
    assert written.url.params["versionId"] == VERSION and not current.url.query
    for call in (written, current):
        assert call.headers["x-amz-checksum-mode"] == "ENABLED"
    for call in aws.calls:
        assert call.url.path == f"/{PREFIX}/{name}"
        assert call.headers["x-amz-expected-bucket-owner"] == ACCOUNT


def test_only_two_replacements_with_one_strong_etag(aws: AWS, archive: S3Archive) -> None:
    for name, etag in [
        (HEAD, ETAG),
        ("root.json", ETAG),
        (BUNDLE, ETAG),
        ("checkpoint", "*"),
        ("checkpoint", "unquoted"),
        ("checkpoint", '"one", "two"'),
        ("checkpoint", ""),
    ]:
        with pytest.raises(ArchiveError):
            archive.replace(name, DATA, etag=etag)
    assert not aws.calls
    for name in ("checkpoint", "log-keys.json"):
        assert archive.replace(name, DATA, etag=ETAG) == Object(DATA, ETAG, VERSION)
        put = aws.calls[-3]
        assert put.headers["if-match"] == ETAG and "if-none-match" not in put.headers
        assert "if-match" in put.headers["authorization"]


@pytest.mark.parametrize("status", [409, 412])
def test_conflicts_never_retry(aws: AWS, archive: S3Archive, status: int) -> None:
    code = "ConditionalRequestConflict" if status == 409 else "PreconditionFailed"
    aws.reply(status, f"<Error><Code>{code}</Code></Error>".encode())
    with pytest.raises(Conflict):
        archive.create(HEAD, DATA)
    with pytest.raises(Conflict):
        archive.replace("checkpoint", DATA, etag=ETAG)
    assert [request.method for request in aws.calls] == ["PUT", "PUT"]


@pytest.mark.parametrize("index", [1, 2, 3])
@pytest.mark.parametrize(
    "field,value",
    [
        ("x-amz-version-id", "null"),
        ("x-amz-checksum-sha256", "wrong"),
        ("ETag", ""),
        ("x-amz-checksum-sha256", None),
    ],
)
def test_each_confirmation_must_agree(
    aws: AWS, archive: S3Archive, index: int, field: str, value: str | None
) -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        response = aws.normal(request)
        if len(aws.calls) == index:
            if value is None:
                del response.headers[field]
            else:
                response.headers[field] = value
        return response

    aws.answer = answer
    with pytest.raises(ArchiveError):
        archive.create(HEAD, DATA)
    assert len(aws.calls) == index


@pytest.mark.parametrize("index", [2, 3])
@pytest.mark.parametrize(
    "field,value",
    [
        ("x-amz-object-lock-mode", "GOVERNANCE"),
        ("x-amz-version-id", "different"),
        ("x-amz-object-lock-retain-until-date", "2029-01-01T00:00:00Z"),
        ("Content-Length", "9"),
        ("ETag", '"different"'),
    ],
)
def test_a_different_or_unlocked_version_never_acknowledges_a_write(
    aws: AWS, archive: S3Archive, index: int, field: str, value: str
) -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        response = aws.normal(request)
        if len(aws.calls) == index:
            response.headers[field] = value
        return response

    aws.answer = answer
    with pytest.raises(ArchiveError):
        archive.replace("checkpoint", DATA, etag=ETAG)
    assert len(aws.calls) == index


def test_heads_listing_is_one_bounded_ordered_page(aws: AWS, archive: S3Archive) -> None:
    second, third = HEAD[:-1] + "3", HEAD[:-1] + "4"
    aws.reply(200, page([second, third], after=HEAD, more=True))
    assert archive.list_heads(after=HEAD, limit=2) == [second, third]
    assert len(aws.calls) == 1
    listing = aws.calls[0]
    assert listing.method == "GET" and listing.url.path == "/"
    assert dict(listing.url.params) == {
        "list-type": "2",
        "prefix": f"{PREFIX}/heads/",
        "max-keys": "2",
        "start-after": f"{PREFIX}/{HEAD}",
    }
    aws.reply(200, page([], after=third))
    assert archive.list_heads(after=third, limit=2) == []


def test_a_later_progress_query_is_confined_to_one_head_and_one_key(
    aws: AWS, archive: S3Archive
) -> None:
    folder = "private/progress/" + "f" * 64 + "/"
    current = folder + f"{2:020d}"
    later = folder + f"{4:020d}"
    for names, expected in (([later], True), ([], False)):
        listing = page(names, after=current).replace(b"/heads/", b"/" + folder.encode())
        aws.reply(200, listing.replace(b"<MaxKeys>2", b"<MaxKeys>1"))
        assert archive.later_progress(current) is expected
        assert dict(aws.calls[-1].url.params) == {
            "list-type": "2",
            "prefix": f"{PREFIX}/{folder}",
            "max-keys": "1",
            "start-after": f"{PREFIX}/{current}",
        }
    with pytest.raises(ArchiveError, match="archive_invalid"):
        archive.later_progress("private/progress/")
    bad = page([current], after=current).replace(b"/heads/", b"/" + folder.encode())
    aws.reply(200, bad.replace(b"<MaxKeys>2", b"<MaxKeys>1"))
    with pytest.raises(ArchiveError, match="archive_invalid"):
        archive.later_progress(current)


def test_stream_expiry_is_reported_as_a_deadline_instead_of_a_size_failure(
    aws: AWS, archive: S3Archive, monkeypatch: pytest.MonkeyPatch
) -> None:
    def delayed() -> Iterator[bytes]:
        aws.now += 60.0
        yield b"x"

    @contextmanager
    def stream(*args: Any, **kwargs: Any) -> Iterator[httpx.Response]:
        yield httpx.Response(200, content=delayed())

    monkeypatch.setattr(archive._client, "stream", stream)
    with pytest.raises(ArchiveError, match="archive_deadline"):
        archive.get(BUNDLE, limit=100)


@pytest.mark.parametrize(
    "names",
    [
        ["heads/1-2"],
        [BUNDLE],
        [HEAD],
        [HEAD[:-1] + "1"],
        [HEAD + "x"],
        [HEAD[:-1] + "4", HEAD[:-1] + "3"],
        [HEAD[:-1] + "3"] * 2,
        [HEAD[:-1] + str(i) for i in (3, 4, 5)],
    ],
)
def test_bad_head_names_and_order_are_an_error(
    aws: AWS, archive: S3Archive, names: list[str]
) -> None:
    aws.reply(200, page(names, after=HEAD))
    with pytest.raises(ArchiveError):
        archive.list_heads(after=HEAD, limit=2)


@pytest.mark.parametrize(
    "name",
    [
        "",
        "/checkpoint",
        "log-keys.json?other",
        "a/../checkpoint",
        "private//name",
        "private/x%2Fy",
        "tile/entries/000",
        "tile/entries/000.p/1",
        "org/user/000",
        "heads/1-2",
        "heads.jsonl",
    ],
)
def test_paths_cannot_escape_or_publish_entry_bundles(
    aws: AWS, archive: S3Archive, name: str
) -> None:
    with pytest.raises(ArchiveError):
        archive.create(name, DATA)
    with pytest.raises(ArchiveError):
        archive.get(name, limit=10)
    assert not aws.calls


def test_no_unbounded_work(aws: AWS, archive: S3Archive) -> None:
    for limit in (-1, 0, 1001):
        with pytest.raises(ArchiveError):
            archive.list_heads(limit=limit)
    with pytest.raises(ArchiveError):
        archive.list_heads(after=BUNDLE)
    with pytest.raises(ArchiveError):
        archive.create(HEAD, b"0" * (16 * 1024 * 1024 + 1))
    assert not aws.calls
    with pytest.raises(ArchiveError):
        archive.get(BUNDLE, limit=len(DATA) - 1)
    aws.reply(200, b"0" * 1_100_000)
    with pytest.raises(ArchiveError):
        archive.list_heads(limit=2)


@pytest.mark.parametrize("stage", ["sts", "s3"])
@pytest.mark.parametrize("trickle", ["headers", "body"])
def test_the_whole_read_shares_the_deadline(aws: AWS, stage: str, trickle: str) -> None:
    store = aws.open(until=1) if stage == "s3" else None
    if store is not None:
        store.check()
    aws.trickle = trickle
    aws.waits.clear()
    with pytest.raises(ArchiveError):
        if store is None:
            aws.open(until=1)
        else:
            with store:
                store.get(BUNDLE, limit=100)
    assert aws.waits == [1, 0.75, 0.5, 0.25]


def test_no_request_after_the_deadline(aws: AWS, archive: S3Archive) -> None:
    def late(request: httpx.Request) -> httpx.Response:
        aws.now = 30.0
        return aws.normal(request)

    aws.answer = late
    with pytest.raises(ArchiveError):
        archive.create(HEAD, DATA)
    with pytest.raises(ArchiveError):
        archive.check()
    assert [request.method for request in aws.calls] == ["PUT"]


def test_explicit_inspector_and_no_fallback_to_the_writer(aws: AWS) -> None:
    special = INSPECTOR.replace("mendari-archive-inspector", "audit/inspector")
    with aws.open(inspector_role_arn=special) as store:
        store.check()
    assert parse_qs(aws.calls[1].content.decode())["RoleArn"] == [special]
    aws.calls.clear()
    aws.reply(200, CREDENTIALS)  # writer credentials sent in place of the inspector's
    with pytest.raises(ArchiveError):
        aws.open()
    assert [call.url.host for call in aws.calls] == [STS, STS]


def test_expired_credentials_cannot_send_or_refresh(aws: AWS, archive: S3Archive) -> None:
    aws.utc = datetime(2026, 1, 1, 0, 15, tzinfo=UTC)
    with pytest.raises(ArchiveError):
        archive.get(BUNDLE, limit=100)
    assert not aws.calls


def test_check_runs_before_any_data_access_and_again_after_a_failed_check(aws: AWS) -> None:
    with aws.open(prefix=PREFIX + "/") as store:
        assert store.list_heads(limit=2) == []
        assert [c.method for c in aws.calls[2:]] == ["HEAD", "GET", "GET", "GET"]
        assert "start-after" not in aws.calls[-1].url.params
        aws.reply(403)
        with pytest.raises(ArchiveError):
            store.check()
        aws.answer = aws.normal
        aws.calls.clear()
        assert store.get(HEAD, limit=100)
        assert [c.method for c in aws.calls] == ["HEAD", "GET", "GET", "GET"]
        assert aws.calls[-1].url.path == f"/{PREFIX}/{HEAD}"
    with pytest.raises(ArchiveError):
        store.get(HEAD, limit=100)
    assert len(aws.calls) == 4


def test_february_29_never_rounds_down_to_a_shorter_period(aws: AWS, archive: S3Archive) -> None:
    fields = metadata()
    fields["Last-Modified"] = "Thu, 29 Feb 2024 12:00:00 GMT"
    fields["x-amz-object-lock-retain-until-date"] = "2030-03-01T11:59:59Z"
    aws.reply(200, DATA, **fields)
    with pytest.raises(ArchiveError):
        archive.get(HEAD, limit=100)
    fields["x-amz-object-lock-retain-until-date"] = "2030-03-01T12:00:00Z"
    aws.reply(200, DATA, **fields)
    assert archive.get(HEAD, limit=100)


def test_the_second_role_and_checks_share_the_first_deadline(aws: AWS) -> None:
    def late(request: httpx.Request) -> httpx.Response:
        aws.now += 0.5
        return aws.normal(request)

    aws.answer = late
    with pytest.raises(ArchiveError):
        aws.open(until=1.0)
    assert [r.url.host for r in aws.calls] == [STS, STS]
    assert aws.waits == [1.0, 0.5]


@pytest.mark.parametrize("stage", ["sts", "configuration", "error", "object"])
def test_actual_bytes_are_capped_without_a_declared_length(aws: AWS, stage: str) -> None:
    def over(request: httpx.Request) -> httpx.Response:
        response = httpx.Response(403 if stage == "error" else 200, content=b"x" * 65537)
        del response.headers["content-length"]
        return response

    store = aws.open() if stage != "sts" else None
    if store is not None:
        store.check()
    aws.answer = over
    with pytest.raises(ArchiveError, match="archive_limit") as refused:
        if store is None:
            aws.open()
        else:
            with store:
                if stage == "configuration":

                    def config(request: httpx.Request) -> httpx.Response:
                        return aws.normal(request) if request.method == "HEAD" else over(request)

                    aws.answer = config
                    store.check()
                else:
                    store.get(HEAD, limit=100)
    assert isinstance(refused.value, Damaged) is (stage != "error")


@pytest.mark.parametrize(
    "old,new",
    [
        (b"<KeyCount>0", b"<KeyCount>1"),
        (b"<MaxKeys>2", b"<MaxKeys>20"),
        (BUCKET.encode(), b"other-bucket"),
        (b"/heads/", b"/org/"),
        (b"<IsTruncated>false", b"<IsTruncated>true"),
        (b"<KeyCount>", b"<CommonPrefixes/><KeyCount>"),
        (b"<KeyCount>", b"<NextContinuationToken>hidden</NextContinuationToken><KeyCount>"),
        (b"<KeyCount>", b"<ContinuationToken>hidden</ContinuationToken><KeyCount>"),
        (b"<KeyCount>", b"<StartAfter>hidden</StartAfter><KeyCount>"),
        (b"<KeyCount>", b"<KeyCount>0</KeyCount><KeyCount>"),
        (b"<ListBucketResult ", b"<!DOCTYPE hidden><ListBucketResult "),
        (b"</ListBucketResult>", b""),
    ],
)
def test_a_bad_listing_cannot_hide_heads_as_an_empty_page(
    aws: AWS, archive: S3Archive, old: bytes, new: bytes
) -> None:
    aws.reply(200, page([]).replace(old, new))
    with pytest.raises(ArchiveError):
        archive.list_heads(limit=2)


def test_an_invalid_current_version_is_a_fault_not_a_retryable_conflict(
    aws: AWS, archive: S3Archive
) -> None:
    def corrupted(request: httpx.Request) -> httpx.Response:
        response = aws.normal(request)
        if len(aws.calls) == 3:
            response.headers["x-amz-version-id"] = "null"
        return response

    aws.answer = corrupted
    with pytest.raises(ArchiveError) as refused:
        archive.create("checkpoint", DATA)
    assert not isinstance(refused.value, Conflict)


class Versions:
    """One versioned key. An interleaving is controlled at the HTTP boundary, without sleeps."""

    def __init__(self) -> None:
        self.versions: dict[str, Object] = {}
        self.lost = False
        self.instead: Callable[[httpx.Request], httpx.Response] | None = None

    def __call__(self, call: httpx.Request) -> httpx.Response:
        latest = next(reversed(self.versions.values()), None)
        if call.method == "PUT":
            if call.headers.get("if-none-match") == "*":
                accepted = latest is None
            else:
                accepted = latest is not None and call.headers.get("if-match") == latest.etag
            if not accepted:
                return httpx.Response(
                    412, content=b"<Error><Code>PreconditionFailed</Code></Error>"
                )
            number = str(len(self.versions) + 1)
            obj = Object(call.content, f'"etag-{number}"', number)
            self.versions[obj.version] = obj
            if self.lost:
                self.lost = False
                raise httpcore.ReadError("synthetic private failure after durable PUT")
        else:
            if latest is None:
                return httpx.Response(404, content=MISSING)
            obj = self.versions[call.url.params.get("versionId", latest.version)]
        headers = metadata(obj.data) | {"ETag": obj.etag, "x-amz-version-id": obj.version}
        if call.method == "PUT":
            headers["Content-Length"] = "0"
        body = obj.data if call.method == "GET" else b""
        return httpx.Response(200, headers=headers, content=body)


def test_two_writers_cannot_create_twice_or_replace_a_newer_checkpoint(
    aws: AWS, archive: S3Archive
) -> None:
    with aws.open() as other:
        other.check()
        aws.calls.clear()
        versions = Versions()
        aws.answer = versions
        assert archive.get("checkpoint", limit=100) is other.get("checkpoint", limit=100) is None
        first = archive.create("checkpoint", DATA)
        with pytest.raises(Conflict):
            other.create("checkpoint", b"other")
        assert other.get("checkpoint", limit=100) == first
        winner = other.replace("checkpoint", b"new", etag=first.etag)
        with pytest.raises(Conflict):
            archive.replace("checkpoint", b"stale", etag=first.etag)
        assert archive.get("checkpoint", limit=100) == winner
        assert list(versions.versions.values()) == [first, winner]
        assert sum(r.method == "PUT" for r in aws.calls) == 4


def test_lost_receipt_delivers_no_exception_detail_and_no_blind_replay(
    aws: AWS, archive: S3Archive, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    versions = Versions()
    versions.lost = True
    aws.answer = versions
    with pytest.raises(ArchiveError) as failed:
        archive.create(BUNDLE, DATA)
    assert failed.value.__cause__ is None and failed.value.__context__ is None
    assert "synthetic private failure" not in repr(failed.value) + caplog.text
    assert len(aws.calls) == 1 and len(versions.versions) == 1
    with pytest.raises(Conflict):
        archive.create(BUNDLE, b"other")
    assert archive.get(BUNDLE, limit=100) == versions.versions["1"]
    assert len(versions.versions) == 1


def test_a_second_writer_advancing_between_the_two_checks_is_a_conflict(
    aws: AWS, archive: S3Archive
) -> None:
    with aws.open() as other:
        other.check()
        versions = Versions()

        def race(request: httpx.Request) -> httpx.Response:
            if request.method == "HEAD" and "versionId" not in request.url.params:
                aws.answer = versions
                other.replace("checkpoint", b"newer", etag=versions.versions["1"].etag)
            return versions(request)

        aws.answer = race
        with pytest.raises(Conflict):
            archive.create("checkpoint", DATA)
        assert archive.get("checkpoint", limit=100) == versions.versions["2"]
        assert len(versions.versions) == 2


def test_a_missing_conditional_target_is_a_conflict_only_for_a_genuine_missing_key(
    aws: AWS, archive: S3Archive
) -> None:
    aws.reply(404, MISSING)
    with pytest.raises(Conflict):
        archive.replace("checkpoint", DATA, etag=ETAG)
    for body, headers in [
        (MISSING, {"x-amz-delete-marker": "true"}),
        (b"<Error><Code>NoSuchBucket</Code></Error>", {}),
    ]:
        aws.reply(404, body, **headers)
        with pytest.raises(ArchiveError) as failed:
            archive.replace("checkpoint", DATA, etag=ETAG)
        assert not isinstance(failed.value, Conflict)
    assert [r.method for r in aws.calls] == ["PUT"] * 3


# Structural checks on the templates, not an IAM simulator. Exercise effective permissions in
# the separate, authorized deployment rehearsal before publishing any archive.
def policy(name: str) -> dict[str, dict[str, Any]]:
    from tests.conftest import ROOT

    raw = (ROOT / "deploy" / "archive" / f"{name}.json").read_text()
    assert not re.search(r"[0-9]{12}", raw)
    doc = json.loads(raw)
    assert doc["Version"] == "2012-10-17"
    statements = {part["Sid"]: part for part in doc["Statement"]}
    assert len(statements) == len(doc["Statement"])
    return statements


@pytest.mark.parametrize("role", ["writer", "inspector"])
def test_only_one_production_vercel_identity_can_assume_the_role(role: str) -> None:
    (trust,) = policy(role + "-trust").values()
    account = "<WRITER_ACCOUNT>" if role == "writer" else "<ARCHIVE_ACCOUNT>"
    issuer = "oidc.vercel.com/<TEAM_SLUG>"
    assert trust["Effect"] == "Allow" and trust["Action"] == "sts:AssumeRoleWithWebIdentity"
    assert trust["Principal"] == {"Federated": f"arn:aws:iam::{account}:oidc-provider/{issuer}"}
    assert trust["Condition"] == {
        "StringEquals": {
            issuer + ":aud": "https://vercel.com/<TEAM_SLUG>",
            issuer + ":sub": "owner:<TEAM_SLUG>:project:<PROJECT_NAME>:environment:production",
        }
    }


def test_bucket_and_writer_allow_only_the_required_operations() -> None:
    bucket, writer = policy("bucket-policy"), policy("writer-policy")
    expected = {
        "s3:ListBucket",
        "s3:GetObject",
        "s3:GetObjectVersion",
        "s3:GetObjectRetention",
        "s3:PutObject",
    }
    for doc in (writer, bucket):
        fence = doc["DenyWriterOtherActions"]
        assert fence["Effect"] == "Deny" and set(fence["NotAction"]) == expected
        allowed = [
            s
            for s in doc.values()
            if s["Effect"] == "Allow"
            and (doc is writer or s["Principal"] == {"AWS": "<WRITER_ROLE_ARN>"})
        ]
        assert {action for s in allowed for action in s["Action"]} == expected
    for statement in writer.values():
        if statement["Effect"] == "Allow":
            assert statement["Condition"]["StringEquals"] == {
                "s3:ResourceAccount": "<ARCHIVE_ACCOUNT>",
                "aws:RequestedRegion": "<REGION>",
            }
    inspector = policy("inspector-policy")
    checks = {"s3:GetBucketVersioning", "s3:GetBucketObjectLockConfiguration"}
    (inspect,) = [s for s in inspector.values() if s["Effect"] == "Allow"]
    assert set(inspect["Action"]) == checks and inspect["Resource"] == "arn:aws:s3:::<BUCKET>"
    assert set(inspector["DenyOtherActions"]["NotAction"]) == checks
    assert bucket["DenyWriterOtherActions"]["Principal"] == {"AWS": "<WRITER_ROLE_ARN>"}
    assert bucket["DenyAnyBlindWrite"]["Condition"] == {
        "Null": {"s3:if-match": "true", "s3:if-none-match": "true"}
    }
    assert bucket["DenyWildcardReplacement"]["Condition"] == {"StringEquals": {"s3:if-match": "*"}}
    immutable = bucket["RequireCreateOnly"]
    assert immutable["Condition"] == {"StringNotEquals": {"s3:if-none-match": "*"}}
    base = "arn:aws:s3:::<BUCKET>/<PREFIX>/"
    for name in (
        HEAD,
        BUNDLE,
        "private/prepare/start",
        "tile/0/000",
        "root.json",
        "checkpoint",
        "log-keys.json",
    ):
        covered = any(fnmatchcase(base + name, pattern) for pattern in immutable["Resource"])
        assert covered == (name not in ("checkpoint", "log-keys.json"))
    for name in (
        "RequireCreateOnly",
        "DenyAnyBlindWrite",
        "DenyWildcardReplacement",
        "DenyExplicitRetention",
        "DenyCopy",
    ):
        assert bucket[name]["Principal"] == "*"
        assert bucket[name]["Action"] == "s3:PutObject" and bucket[name]["Effect"] == "Deny"


def test_the_public_origin_and_an_organization_reader_are_disjoint() -> None:
    statements = policy("bucket-policy")
    grants = [
        s
        for s in statements.values()
        if s["Effect"] == "Allow" and s["Principal"] != {"AWS": "<WRITER_ROLE_ARN>"}
    ]
    assert len(grants) == 2
    for grant in grants:
        assert grant["Principal"] == {"Service": "cloudfront.amazonaws.com"}
        assert grant["Condition"]["StringEquals"]["AWS:SourceArn"] == (
            "arn:aws:cloudfront::<ARCHIVE_ACCOUNT>:distribution/<DISTRIBUTION_ID>"
        )
    reads = statements["PublicObjectsThroughOneOrigin"]
    assert reads["Action"] == "s3:GetObject"
    base = "arn:aws:s3:::<BUCKET>/<PREFIX>/"
    for name in (HEAD, "tile/0/000", "tile/7/000.p/1", "root.json", "checkpoint", "log-keys.json"):
        assert any(fnmatchcase(base + name, pattern) for pattern in reads["Resource"])
    for name in (BUNDLE, "private/prepare/start", "tile/entries/000", "heads.jsonl"):
        assert not any(fnmatchcase(base + name, pattern) for pattern in reads["Resource"])
    assert base + "tile/entries/*" in statements["DenyWholeTreeBundles"]["Resource"]
    assert statements["DenyWholeTreeBundles"]["Effect"] == "Deny"
    lists = statements["PublicListsThroughOneOrigin"]
    assert lists["Action"] == "s3:ListBucket"
    exact = {"s3:prefix": ["<PREFIX>/heads/", "<PREFIX>/tile/"]}
    assert lists["Condition"]["StringEquals"]["s3:prefix"] == exact["s3:prefix"]
    deny = statements["DenyPrivateListings"]
    assert deny["Effect"] == "Deny" and "s3:ListBucket" in deny["Action"]
    assert deny["Condition"] == {
        "ArnNotEquals": {"aws:PrincipalArn": "<WRITER_ROLE_ARN>"},
        "StringNotEquals": exact,
    }
    (trust,) = policy("organization-reader-trust").values()
    assert trust["Principal"] == {"AWS": "<TENANT_PRINCIPAL_ARN>"}
    assert trust["Action"] == "sts:AssumeRole"
    assert trust["Condition"] == {"StringEquals": {"sts:ExternalId": "<EXTERNAL_ID>"}}
    reader = policy("organization-reader")
    (grant,) = [s for s in reader.values() if s["Effect"] == "Allow"]
    assert grant["Resource"] == base + "org/<BUNDLE_ID>/*"
    assert set(grant["Action"]) == {"s3:GetObject", "s3:GetObjectRetention"}
    assert reader["DenyOtherPrefixes"]["NotResource"] == grant["Resource"]
    assert set(reader["DenyOtherActions"]["NotAction"]) == set(grant["Action"])


def test_object_lock_template_is_fixed_compliance() -> None:
    from tests.conftest import ROOT

    lock = json.loads((ROOT / "deploy/archive/object-lock.json").read_text())
    assert lock == {
        "ObjectLockEnabled": "Enabled",
        "Rule": {"DefaultRetention": {"Years": 6, "Mode": "COMPLIANCE"}},
    }


def test_private_data_is_fenced_even_from_incidental_grants() -> None:
    bucket = policy("bucket-policy")
    writer = "<WRITER_ROLE_ARN>"
    base = "arn:aws:s3:::<BUCKET>/<PREFIX>/"
    private, org = bucket["DenyOtherPrivateReads"], bucket["DenyOtherOrganizationReads"]
    for deny in (org, private):
        assert deny["Principal"] == "*" and deny["Effect"] == "Deny"
        assert set(deny["Action"]) >= {"s3:GetObject", "s3:GetObjectVersion"}
    assert private["Resource"] == base + "private/*"
    assert private["Condition"] == {"ArnNotEquals": {"aws:PrincipalArn": writer}}
    assert org["Resource"] == base + "org/*"
    assert org["Condition"] == {
        "ArnNotLike": {
            "aws:PrincipalArn": [
                writer,
                "arn:aws:iam::<ARCHIVE_ACCOUNT>:role/mendari-archive-readers/*",
            ]
        }
    }


def recorded(aws: AWS) -> dict[str, Versions]:
    """A bucket of versioned objects behind the endpoint."""
    held: dict[str, Versions] = {}
    lock = Lock()

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.host == STS or (
            request.url.path == "/" and "list-type" not in request.url.params
        ):
            return aws.normal(request)
        with lock:
            if request.url.path != "/":
                name = request.url.path.removeprefix(f"/{PREFIX}/")
                key = held.setdefault(name, Versions())
                return (key.instead or key)(request)
            query = request.url.params
            at = query.get("start-after", "").removeprefix(f"{PREFIX}/")
            limit = int(query["max-keys"])
            folder = query["prefix"].removeprefix(f"{PREFIX}/")
            paths = sorted(
                key for key in held if key.startswith(folder) and key > at and held[key].versions
            )
            listing = page(paths[:limit], after=at or None, more=len(paths) > limit)
            listing = listing.replace(
                f"<Prefix>{PREFIX}/heads/".encode(), f"<Prefix>{PREFIX}/{folder}".encode()
            )
            return httpx.Response(
                200, content=listing.replace(b"<MaxKeys>2", f"<MaxKeys>{limit}".encode())
            )

    aws.answer = answer
    return held


DAMAGES: dict[str, dict[str, str | None]] = {
    "no lock": {"x-amz-object-lock-mode": None},
    "another checksum": {"x-amz-checksum-sha256": checksum(b"other")},
    "a delete marker": {"x-amz-delete-marker": "true"},
    "too large": {},
}


@pytest.mark.parametrize("how", [*DAMAGES, "no answer"])
def test_what_s3_holds_in_place_of_an_old_object_stops_publication(
    aws: AWS, tmp_path: Any, how: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Through the HTTP client, as S3 says it: a version under a lock cannot be erased, so a lost
    object is a delete marker and a replaced one is a later version. Only an unanswered read may
    heal by itself."""
    from mendari.core.audit import AuditStore
    from mendari.core.log.archive_checks import Checks
    from mendari.core.log.archive_store import ArchiveRefused
    from mendari.core.log.hosted import Archive
    from mendari.core.log.integrator import Integrator
    from tests.support.archive_growth import memory
    from tests.support.log_tables import trusted
    from tests.test_hosted_archive import MAPPING_KEY
    from tests.test_log_integrator import KEY, chained

    month = CREDENTIALS.replace(b"2026-01-01", b"2026-02-01")
    monkeypatch.setattr(f"{__name__}.CREDENTIALS", month)
    held = recorded(aws)
    target = str(tmp_path / "application.db")
    with (
        clock.override(utc=lambda: aws.utc, monotonic=lambda: aws.now, chain_uses_clock=True),
        AuditStore(target) as store,
    ):
        root = trusted(target, KEY)

        @contextmanager
        def opened() -> Iterator[Archive]:
            with aws.open() as objects:
                yield Archive(
                    objects, root, mapping_key=MAPPING_KEY, until=30, memory=memory(store)
                )

        for _ in range(2):
            chained(store, 3, orgs=("first",))
            assert Integrator(store, KEY).turn().signed
        with opened() as archive:
            archive.bootstrap()
            assert archive.publish(store).heads == 2
            full = archive.check(store).full
        first = held[min(name for name in held if name.startswith("heads/"))]

        def damaged(call: httpx.Request) -> httpx.Response:
            if how == "no answer":
                return httpx.Response(503)
            answer = Versions.__call__(first, call)
            if how == "a delete marker":
                return httpx.Response(404, content=MISSING, headers={"x-amz-delete-marker": "true"})
            if how == "too large":
                return httpx.Response(200, headers=answer.headers, content=b"x" * 100_000)
            for name, value in DAMAGES[how].items():
                if value is None:
                    del answer.headers[name]
                else:
                    answer.headers[name] = value
            return answer

        first.instead = damaged
        aws.utc += timedelta(days=8)
        chained(store, 1, orgs=("first",))
        assert Integrator(store, KEY).turn().signed
        refused: type[Exception] = ArchiveError if how == "no answer" else ArchiveRefused
        with opened() as archive:
            assert archive.publish(store).heads == 1
            with pytest.raises(refused):
                archive.check(store)
        chained(store, 1, orgs=("first",))
        assert Integrator(store, KEY).turn().signed
        for _ in range(3):
            with opened() as archive:
                assert archive.awaiting_publication(store)
                with pytest.raises(refused):
                    archive.publish(store)
        kept = memory(store).load()
        assert kept == Checks(full=full) if how != "no answer" else kept.stopped
        assert len([name for name in held if name.startswith("heads/")]) == 3
        first.instead = None
        with opened() as archive:
            assert archive.publish(store).heads == 1
        assert not memory(store).load().stopped


def test_application_archive_and_recovery_through_the_recorded_transport(
    aws: AWS, tmp_path: Any
) -> None:
    """Run publication, listing, conditional replay and recovery through the HTTP client."""
    from mendari.core.audit import AuditStore
    from mendari.core.log.hosted import Archive
    from mendari.core.log.integrator import Integrator
    from tests.support.log_tables import trusted
    from tests.test_hosted_archive import MAPPING_KEY
    from tests.test_log_integrator import KEY, NEXT, chained

    held = recorded(aws)
    target = str(tmp_path / "application.db")
    with (
        clock.override(utc=lambda: aws.utc, monotonic=lambda: aws.now, chain_uses_clock=True),
        AuditStore(target) as store,
    ):
        root = trusted(target, KEY)
        chained(store, 261, orgs=("first", "second", None))
        assert Integrator(store, KEY).turn().signed
        chained(store, 5, orgs=("first", "second"))
        assert Integrator(store, KEY, NEXT).turn(introduce=True).introduced
        with aws.open() as objects:
            writer = Archive(objects, root, mapping_key=MAPPING_KEY, until=30)
            writer.bootstrap()
            outcome = writer.publish(store)
            assert not outcome.more and outcome.heads == 2
    with aws.open() as again:
        reader = Archive(again, root, mapping_key=MAPPING_KEY, until=30)
        report = reader.restore(tmp_path / "copy")
        assert (report.leaves, report.heads, report.streams) == (268, 2, 2)
    assert len(held["checkpoint"].versions) == 2
    assert all(
        len(items.versions) <= 1
        for name, items in held.items()
        if name not in ("checkpoint", "log-keys.json")
    )


@pytest.mark.parametrize("cutoff", [False, True])
def test_read_timeout_at_cutoff_preserves_the_deadline_classification(
    aws: AWS, archive: S3Archive, monkeypatch: pytest.MonkeyPatch, cutoff: bool
) -> None:
    def delayed() -> Iterator[bytes]:
        yield b"x"
        aws.now += 60 if cutoff else 0.5
        raise httpx.ReadTimeout("synthetic timing detail")

    @contextmanager
    def stream(*args: Any, **kwargs: Any) -> Iterator[httpx.Response]:
        yield httpx.Response(200, content=delayed())

    monkeypatch.setattr(archive._client, "stream", stream)
    code = "archive_deadline" if cutoff else "archive_unavailable"
    with pytest.raises(ArchiveError, match=code) as caught:
        archive.get(BUNDLE, limit=100)
    assert not isinstance(caught.value, Damaged)
    assert caught.value.__context__ is None
