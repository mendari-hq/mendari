# SPDX-License-Identifier: Apache-2.0
"""A single scheduled run's S3 archive (log specification §8.2).

Only explicit web identity, exchanged once per role. Botocore supplies STS, credentials
and S3 signer. Both services use the same bounded HTTP transport, with no SDK session, profile,
endpoint discovery, automatic retry or redirect. The run's owner closes it after use.

Object Lock protects versions. A successful PUT is only a receipt: inspect that version, then
inspect the current version, before acknowledging the write. On Conflict the caller checks the
winner and resumes its protocol. After an uncertain write it must read back before proceeding.
"""

from __future__ import annotations

import base64
import hashlib
import logging
import math
import re
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from email.utils import format_datetime, parsedate_to_datetime
from functools import wraps
from types import TracebackType
from typing import ParamSpec, Self, TypeVar
from urllib.parse import quote, urlencode
from xml.etree import ElementTree as ET

import httpx
from botocore.auth import S3SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.credentials import Credentials
from botocore.loaders import Loader
from botocore.model import ServiceModel
from botocore.parsers import QueryParser
from botocore.serialize import create_serializer

from mendari.core import clock
from mendari.retrying import READ_WITHIN, read_within

_MAX_OBJECT = 16 * 1024 * 1024
_MAX_XML = 64 * 1024
_MAX_LIST = 1024 * 1024
_REQUEST_S = 10.0
_SESSION = "mendari-archive"
_MUTABLE = {"checkpoint", "log-keys.json"}
_HEAD = re.compile(r"heads/[0-9]{20}-[0-9]{20}")
_PROGRESS = re.compile(r"private/progress/[0-9a-f]{64}/[0-9]{20}")
_NUMBER = r"(?:x[0-9]{3}/){0,6}[0-9]{3}(?:\.p/(?:[1-9]|[1-9][0-9]|1[0-9]{2}|2[0-4][0-9]|25[0-5]))?"
_TILE = re.compile(rf"(?:tile/[0-7]|org/[0-9a-f]{{32}})/{_NUMBER}")
_SEGMENT = re.compile(r"[a-zA-Z0-9_-][a-zA-Z0-9._-]*")
_ROLE = re.compile(r"arn:aws:iam::([0-9]{12}):role/(?:[\w+=,.@-]+/)*([\w+=,.@-]{1,64})", re.ASCII)
_ETAG = re.compile(r'"[a-zA-Z0-9._+-]{1,128}"')
_CHECKSUM = {"x-amz-checksum-mode": "ENABLED"}
# Use only the SDK's own models, never ~/.aws/models or AWS_DATA_PATH.
_MODELS = Loader(extra_search_paths=[Loader.BUILTIN_DATA_PATH], include_default_search_paths=False)
_REGIONS = frozenset(
    region
    for partition in _MODELS.load_data("partitions")["partitions"]
    if partition["id"] == "aws"
    for region in partition["regions"]
    if region != "aws-global"
)
_STS = ServiceModel(_MODELS.load_service_model("sts", "service-2")).operation_model(
    "AssumeRoleWithWebIdentity"
)


class ArchiveError(Exception):
    """The archive cannot be trusted or reached. Only a fixed code crosses this boundary."""


class Damaged(ArchiveError):
    """S3 was reached and answered for the object asked for, and the answer is no locked object of
    this archive: a delete marker, no lock, another checksum, too many bytes. To ask again later
    changes nothing. An outage, a refusal of access or a lost connection is never this."""


class Conflict(ArchiveError):
    """The conditional write lost or a later version is already current."""


@dataclass(frozen=True, slots=True, repr=False)
class Object:
    data: bytes
    etag: str
    version: str


@dataclass(frozen=True, slots=True, repr=False)
class _Reply:
    status: int
    headers: httpx.Headers
    data: bytes


@dataclass(frozen=True, slots=True, repr=False)
class _Session:
    signer: S3SigV4Auth
    expires: datetime


# The signer traces the session token in the canonical request, the parser the STS response,
# and httpx even at INFO logs the URL (a private bundle id). Leave unrelated callers alone.
_PRIVATE = ContextVar("mendari_archive", default=False)


def _visible(record: logging.LogRecord) -> bool:
    return not _PRIVATE.get()


for _name in (
    "botocore.auth",
    "botocore.parsers",
    "httpx",
    "httpcore.connection",
    "httpcore.http11",
):
    logging.getLogger(_name).addFilter(_visible)


_P = ParamSpec("_P")
_T = TypeVar("_T")


def _boundary(call: Callable[_P, _T]) -> Callable[_P, _T]:
    @wraps(call)
    def guarded(*args: _P.args, **kwargs: _P.kwargs) -> _T:
        token = _PRIVATE.set(True)
        try:
            return call(*args, **kwargs)
        except ArchiveError:
            raise
        except Exception:
            # Raise outside the handler: even __context__ must not carry an AWS request.
            pass
        finally:
            _PRIVATE.reset(token)
        raise ArchiveError("archive_unavailable")

    return guarded


def _require(condition: object) -> None:
    if not condition:
        raise ArchiveError("archive_invalid")


def _remaining(until: float) -> float:
    left = until - clock.monotonic()
    if left <= 0 or not math.isfinite(left):
        raise ArchiveError("archive_deadline")
    return min(left, _REQUEST_S)


def _checksum(data: bytes) -> str:
    return base64.b64encode(hashlib.sha256(data).digest()).decode("ascii")


def _instant(raw: str) -> datetime:
    _require(re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9:]{8}(?:\.[0-9]+)?(?:Z|\+00:00)", raw))
    return datetime.fromisoformat(raw)


def _safe_xml(data: bytes) -> str:
    # AWS sends UTF-8. No DTDs or entity expansion, including via another encoding.
    text = data.decode("utf-8")
    _require("<!" not in text and "\x00" not in text)
    return text


def _xml(data: bytes, name: str) -> ET.Element:
    root = ET.fromstring(_safe_xml(data))
    namespace = "{http://s3.amazonaws.com/doc/2006-03-01/}"
    if root.tag.startswith(namespace):
        for node in root.iter():
            _require(node.tag.startswith(namespace))
            node.tag = node.tag[len(namespace) :]
    _require(root.tag == name)
    return root


def _one(root: ET.Element, name: str) -> ET.Element:
    (item,) = root.findall(name)
    return item


def _value(root: ET.Element, name: str) -> str:
    item = _one(root, name)
    _require(len(item) == 0 and item.text)
    return item.text or ""


def _version(headers: httpx.Headers) -> str:
    version = headers["x-amz-version-id"]
    _require("x-amz-delete-marker" not in headers)
    _require(version.lower() != "null" and re.fullmatch(r"[A-Za-z0-9._+/=-]{1,1024}", version))
    return version


def _receipt(headers: httpx.Headers, digest: str) -> tuple[str, str]:
    version, etag = _version(headers), headers["etag"]
    _require(_ETAG.fullmatch(etag))
    _require(headers["x-amz-checksum-sha256"] == digest)
    _require(headers.get("x-amz-checksum-type", "FULL_OBJECT") == "FULL_OBJECT")
    return etag, version


def _protected(headers: httpx.Headers, data: bytes) -> Object:
    etag, version = _receipt(headers, _checksum(data))
    _require(headers["content-length"] == str(len(data)))
    _require(headers["x-amz-object-lock-mode"] == "COMPLIANCE")
    retained = _instant(headers["x-amz-object-lock-retain-until-date"])
    created = parsedate_to_datetime(headers["last-modified"])
    _require(format_datetime(created, usegmt=True) == headers["last-modified"])
    # A leap day has no sixth anniversary. Take March 1, never round down to February 28.
    if (created.month, created.day) == (2, 29):
        created = created.replace(month=3, day=1)
    _require(retained >= created.replace(year=created.year + 6) and retained > clock.utc_now())
    return Object(data, etag, version)


def _expected_role(arn: str, owner: str, *, inspector: bool) -> str:
    role = _ROLE.fullmatch(arn)
    if role is None or len(arn) > 2048 or (role[1] == owner) != inspector:
        raise ArchiveError("archive_identity")
    return f"arn:aws:sts::{role[1]}:assumed-role/{role[2]}/{_SESSION}"


def destination(
    bucket: str,
    region: str,
    account: str,
    prefix: str,
    role_arn: str,
    inspector_role_arn: str | None,
) -> tuple[str, str, str, str]:
    """Validate the destination without credentials or a network connection."""
    _require(re.fullmatch(r"[a-z0-9][a-z0-9-]{1,61}[a-z0-9]", bucket))
    _require(not bucket.startswith(("xn--", "sthree-", "amzn-s3-demo-")))
    _require(not bucket.endswith(("-s3alias", "--ol-s3", "--x-s3", "--table-s3")))
    _require(region in _REGIONS and re.fullmatch("[0-9]{12}", account))
    prefix = prefix.removesuffix("/")
    _require(len(prefix) <= 256 and all(_SEGMENT.fullmatch(s) for s in prefix.split("/")))
    if inspector_role_arn is None:
        inspector_role_arn = f"arn:aws:iam::{account}:role/mendari-archive-inspector"
    writer = _expected_role(role_arn, account, inspector=False)
    inspector = _expected_role(inspector_role_arn, account, inspector=True)
    return prefix, inspector_role_arn, writer, inspector


class S3Archive:
    """One target. Check once before concurrent reads and conditional writes.
    Only the inspector can read bucket configuration in the owner's account.
    The writer cannot assume that role."""

    @_boundary
    def __init__(
        self,
        bucket: str,
        region: str,
        account: str,
        prefix: str,
        *,
        role_arn: str,
        oidc_token: str,
        until: float,
        inspector_role_arn: str | None = None,
    ) -> None:
        _remaining(until)
        prefix, inspector_role_arn, writer, inspector = destination(
            bucket, region, account, prefix, role_arn, inspector_role_arn
        )
        _require(4 <= len(oidc_token) <= 20000 and re.fullmatch(r"[a-zA-Z0-9._-]+", oidc_token))
        self._bucket, self._account, self._prefix = bucket, account, prefix + "/"
        self._region, self._until = region, until
        self._url = f"https://{bucket}.s3.{region}.amazonaws.com/"
        self._checked = False
        self._client = read_within(
            httpx.Client(trust_env=False, follow_redirects=False, timeout=_REQUEST_S),
            _REQUEST_S,
            clock.monotonic,
        )
        try:
            self._writer: _Session | None = self._assume(role_arn, oidc_token, writer)
            self._inspector: _Session | None = self._assume(
                inspector_role_arn, oidc_token, inspector
            )
        except BaseException:
            self.close()
            raise

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        trace: TracebackType | None,
    ) -> None:
        self.close()

    @_boundary
    def close(self) -> None:
        self._writer = self._inspector = None
        self._client.close()

    def _exchange(
        self, method: str, url: str, headers: dict[str, str], data: bytes, limit: int
    ) -> _Reply:
        try:
            return self._transfer(method, url, headers, data, limit)
        except (httpx.TimeoutException, TimeoutError):
            # The socket may have been clamped by either the operation timeout
            # or the whole invocation. Drop request details before raising.
            pass
        _remaining(self._until)
        raise ArchiveError("archive_unavailable")

    def _transfer(
        self, method: str, url: str, headers: dict[str, str], data: bytes, limit: int
    ) -> _Reply:
        left = _remaining(self._until)
        with self._client.stream(
            method, url, headers=headers, content=data, timeout=left, extensions={READ_WITHIN: left}
        ) as response:
            _remaining(self._until)
            fields = response.headers
            found = response.status_code == 200
            refused = Damaged if found else ArchiveError
            cap = limit if found else _MAX_XML
            if fields.get("content-encoding", "identity") != "identity":
                raise refused("archive_invalid")
            stated = int(fields.get("content-length", "0")) if method != "HEAD" else 0
            if not 0 <= stated <= cap:
                raise refused("archive_invalid")
            body = bytearray()
            for part in response.iter_raw():
                if clock.monotonic() >= self._until:
                    raise ArchiveError("archive_deadline")
                if len(body) + len(part) > cap:
                    raise refused("archive_limit")
                body.extend(part)
            _remaining(self._until)
            return _Reply(response.status_code, fields, bytes(body))

    def _assume(self, role: str, oidc_token: str, expected: str) -> _Session:
        request = create_serializer("query").serialize_to_request(
            {
                "RoleArn": role,
                "RoleSessionName": _SESSION,
                "WebIdentityToken": oidc_token,
                "DurationSeconds": 900,
            },
            _STS,
        )
        response = self._exchange(
            "POST",
            f"https://sts.{self._region}.amazonaws.com/",
            request["headers"],
            urlencode(request["body"]).encode("ascii"),
            _MAX_XML,
        )
        _require(response.status == 200)
        _safe_xml(response.data)
        result = QueryParser(timestamp_parser=_instant).parse(
            {"status_code": 200, "headers": response.headers, "body": response.data},
            _STS.output_shape,
        )
        _require(result["AssumedRoleUser"]["Arn"] == expected)
        held = result["Credentials"]
        key, secret, token = held["AccessKeyId"], held["SecretAccessKey"], held["SessionToken"]
        _require(all(re.fullmatch(r"[!-~]+", field) for field in (key, secret, token)))
        expires = held["Expiration"]
        _require(expires > clock.utc_now())
        return _Session(S3SigV4Auth(Credentials(key, secret, token), "s3", self._region), expires)

    def _s3(
        self,
        method: str,
        key: str = "",
        *,
        query: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
        data: bytes = b"",
        limit: int = _MAX_XML,
        inspect: bool = False,
    ) -> _Reply:
        _remaining(self._until)
        session = self._inspector if inspect else self._writer
        if session is None or session.expires <= clock.utc_now():
            raise ArchiveError("archive_identity")
        url = self._url + key
        if query:
            url += "?" + urlencode(query, quote_via=quote)
        fields = {"x-amz-expected-bucket-owner": self._account, "Accept-Encoding": "identity"}
        request = AWSRequest(method=method, url=url, headers=fields | (headers or {}), data=data)
        session.signer.add_auth(request)
        reply = self._exchange(method, url, dict(request.headers.items()), data, limit)
        if reply.status == 200:
            return reply
        if method == "PUT" and reply.status in (409, 412):
            raise Conflict("archive_conflict")
        # A concurrent disappearance can also fail an If-Match with 404. A delete marker,
        # a missing bucket or an unrecognized response is never a benign missing key.
        if reply.status == 404 and key and (method == "GET" or "If-Match" in (headers or {})):
            if "x-amz-delete-marker" in reply.headers or "x-amz-version-id" in reply.headers:
                raise Damaged("archive_invalid")
            error = _xml(reply.data, "Error")
            _require(_value(error, "Code") == "NoSuchKey")
            _require(error.find("Key") is None or _value(error, "Key") == key)
            if method == "PUT":
                raise Conflict("archive_conflict")
            return reply
        raise ArchiveError("archive_unavailable")

    @_boundary
    def check(self) -> None:
        """Check owner (signed expected-owner on every operation), region and fixed defaults."""
        self._checked = False
        _require(self._s3("HEAD").headers["x-amz-bucket-region"] == self._region)
        versioning = self._s3("GET", query={"versioning": ""}, inspect=True)
        _require(_value(_xml(versioning.data, "VersioningConfiguration"), "Status") == "Enabled")
        config = self._s3("GET", query={"object-lock": ""}, inspect=True)
        lock = _xml(config.data, "ObjectLockConfiguration")
        _require(_value(lock, "ObjectLockEnabled") == "Enabled")
        retention = _one(_one(lock, "Rule"), "DefaultRetention")
        _require(len(retention) == 2 and _value(retention, "Mode") == "COMPLIANCE")
        years = _value(retention, "Years")
        _require(re.fullmatch(r"[0-9]+", years) and int(years) >= 6)
        self._checked = True

    def _key(self, path: str) -> str:
        _require(len(path) + len(self._prefix) <= 1024)
        _require(
            path in _MUTABLE
            or path == "root.json"
            or _HEAD.fullmatch(path)
            or _TILE.fullmatch(path)
            or (path.startswith("private/") and all(_SEGMENT.fullmatch(s) for s in path.split("/")))
        )
        if not self._checked:
            self.check()
        return self._prefix + path

    @_boundary
    def get(self, path: str, *, limit: int) -> Object | None:
        """The current locked bytes, or None only for S3's NoSuchKey without a delete marker.
        `Damaged` where S3 holds something else under that name."""
        _require(0 <= limit <= _MAX_OBJECT)
        reply = self._s3("GET", self._key(path), headers=_CHECKSUM, limit=limit)
        if reply.status == 404:
            return None
        try:
            return _protected(reply.headers, reply.data)
        except Exception:
            # Raise outside the handler, as `_boundary` does.
            pass
        raise Damaged("archive_invalid")

    @_boundary
    def create(self, path: str, data: bytes) -> Object:
        return self._put(path, data, {"If-None-Match": "*"})

    @_boundary
    def replace(self, path: str, data: bytes, *, etag: str) -> Object:
        _require(path in _MUTABLE and _ETAG.fullmatch(etag))
        return self._put(path, data, {"If-Match": etag})

    def _put(self, path: str, data: bytes, condition: dict[str, str]) -> Object:
        _require(isinstance(data, bytes) and len(data) <= _MAX_OBJECT)
        key = self._key(path)
        digest = _checksum(data)
        headers = condition | {
            "x-amz-checksum-sha256": digest,
            "x-amz-sdk-checksum-algorithm": "SHA256",
            "x-amz-server-side-encryption": "AES256",
            "Cache-Control": "no-store",
        }
        put = self._s3("PUT", key, headers=headers, data=data, limit=0)
        etag, version = _receipt(put.headers, digest)
        written = self._s3("HEAD", key, query={"versionId": version}, headers=_CHECKSUM)
        result = _protected(written.headers, data)
        _require(result.etag == etag and result.version == version)
        latest = self._s3("HEAD", key, headers=_CHECKSUM)
        if _version(latest.headers) != version:
            _require(path in _MUTABLE)
            raise Conflict("archive_conflict")
        _require(_protected(latest.headers, data) == result)
        return result

    @_boundary
    def list_heads(self, *, after: str | None = None, limit: int = 100) -> list[str]:
        """One ordered page of relative heads/... names. Continue after the last until empty."""
        return self._list("heads/", _HEAD, after, limit)

    @_boundary
    def later_progress(self, after: str) -> bool:
        """Check one head's private receipt prefix for a later acknowledged page."""
        _require(_PROGRESS.fullmatch(after))
        return bool(self._list(after.rsplit("/", 1)[0] + "/", _PROGRESS, after, 1))

    def _list(
        self, folder: str, pattern: re.Pattern[str], after: str | None, limit: int
    ) -> list[str]:
        _require(1 <= limit <= 1000)
        prefix = self._prefix + folder
        params = {"list-type": "2", "prefix": prefix, "max-keys": str(limit)}
        if after is not None:
            _require(pattern.fullmatch(after))
            params["start-after"] = self._prefix + after
        if not self._checked:
            self.check()
        root = _xml(self._s3("GET", query=params, limit=_MAX_LIST).data, "ListBucketResult")
        _require(_value(root, "Name") == self._bucket and _value(root, "Prefix") == prefix)
        _require(_value(root, "MaxKeys") == str(limit) and root.find("CommonPrefixes") is None)
        _require(root.find("ContinuationToken") is None)
        if after is not None:
            _require(_value(root, "StartAfter") == params["start-after"])
        else:
            _require(root.find("StartAfter") is None)
        names: list[str] = []
        for item in root.findall("Contents"):
            key = _value(item, "Key")
            name = key.removeprefix(self._prefix)
            _require(key.startswith(prefix) and pattern.fullmatch(name) and name > (after or ""))
            names.append(name)
            after = name
        _require(_value(root, "KeyCount") == str(len(names)) and len(names) <= limit)
        more = _value(root, "IsTruncated")
        if more == "true":
            _require(names and _value(root, "NextContinuationToken"))
        else:
            _require(more == "false" and root.find("NextContinuationToken") is None)
        return names


def from_vercel(
    *,
    bucket: str,
    region: str,
    account: str,
    prefix: str,
    role_arn: str,
    oidc_token: str,
    until: float,
    inspector_role_arn: str | None = None,
) -> S3Archive:
    """Call only after cron authentication, with trusted settings and the runtime OIDC token.
    No environment, request header, profile or token file is consulted here. The writer's role
    is in a different account from the bucket owner. The inspector defaults to the owner's
    mendari-archive-inspector role. Use as a context manager for one run.
    """
    return S3Archive(
        bucket,
        region,
        account,
        prefix,
        role_arn=role_arn,
        oidc_token=oidc_token,
        until=until,
        inspector_role_arn=inspector_role_arn,
    )
