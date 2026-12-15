# SPDX-License-Identifier: Apache-2.0
"""No planted key or credential reaches anything the deployment says or writes (E7, section 3).

Every secret the package reads (`secret_key` and `credential` in
`tests/contracts/secret_settings.json`, `tests/test_secret_settings.py`) is given a value drawn
here, at random, for this run alone. Each is then searched for, in every encoding a value takes
on its way out (`ENCODINGS`), in:

- a server on SQLite with all of them set: a sign-in, a decision, an error, a refused sign-in,
  a refused scheduled job, readiness and health, as a person and as nobody: every answer's body
  and headers, every log line and logger record, and every span and measurement;
- the command line in a child process with a clean environment: `audit verify`, `phi rotate
  --check`, `migrate --check` and an argument no command takes, on that server's database;
- a sealed value that does not open, a key that is malformed and a start that is refused, with
  each exception's whole chain and traceback;
- every file the test, the server and the child wrote.

What a failure says is counts, the surface, the setting's class and the encoding: never a
value, nor the setting's name. The controls at the end leak each encoding on purpose, through
a server's answer, its log and a file, and the same search finds every one.

Everything is synthetic, drawn at run time, and nothing reaches a network.
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
import os
import secrets
import subprocess
import sys
import tempfile
import traceback
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519
from fastapi import FastAPI, Request
from fastapi.responses import PlainTextResponse
from fastapi.testclient import TestClient

from mendari import alerts as alerts_module
from mendari import settings
from mendari.core import checkpoint, phi, telemetry
from mendari.errors import MendariError
from mendari.server import auth as auth_module
from mendari.server.app import create_app
from mendari.standards.fhir_client import GuardedHttp
from tests.conftest import calm_agent
from tests.support.child_env import measured
from tests.support.otel_capture import Capture
from tests.test_auth import CHECKED, CLIENT, IDP, INBOX, ROUTINE, FakeIdp, sign_in
from tests.test_monitor_cron import Webhook
from tests.test_secret_settings import SETTINGS, secrets_read

ROOT = Path(__file__).resolve().parents[1]
DECIDE = f"/api/agents/{INBOX}/decide"
HOST = "https://mendari.test"
OWN = {"x-mendari-request": "1"}  # the dashboard's own request header (conftest's DASHBOARD)
# What each value is: 32 random bytes in base64, which the engine reads as a key; a PEM private
# key; an address whose password or path is the secret; or a token.
KEYS_32 = {
    "MENDARI_PHI_KEY",
    "MENDARI_PHI_READ_KEYS",
    "MENDARI_INPUT_HASH_KEY",
    "MENDARI_CHECKPOINT_KEY",
    "MENDARI_RELEASE_KEY",
    "MENDARI_LOG_KEY",
    "MENDARI_LOG_NEXT_KEY",
    "MENDARI_REGISTRY_LOG_KEY",
    "MENDARI_REGISTRY_LOG_NEXT_KEY",
    "MENDARI_REGISTRY_SIGNING_KEY",
    "MENDARI_LOG_ARCHIVE_MAPPING_KEY",
}
PEM_KEYS = {"MENDARI_BULK_PRIVATE_KEY"}
ADDRESSES = {
    "DATABASE_URL": "postgresql://mendari:{}@127.0.0.1:9/mendari",
    "DATABASE_URL_UNPOOLED": "postgresql://mendari:{}@127.0.0.1:9/mendari",
    "MENDARI_ALERT_WEBHOOK": "https://hooks.example.test/services/{}",
}
# A setting whose presence turns on what a test server cannot run: the hosted log archive (its
# other settings, Vercel production). It is planted where a start is refused instead.
START_REFUSED = {"MENDARI_LOG_ARCHIVE_MAPPING_KEY"}
# The settings beside the secrets that make the server use them: sign-in, PHI mode `encrypt`,
# the log's names, the registry mounted, and an agent service the bearer goes to.
BESIDE = {
    "MENDARI_PHI_MODE": "encrypt",
    "MENDARI_OIDC_ISSUER": IDP,
    "MENDARI_OIDC_CLIENT_ID": CLIENT,
    "MENDARI_OIDC_ROLE_MAP": "clinicians=reviewer",
    "MENDARI_PUBLIC_URL": HOST,
    "MENDARI_LOG_ORIGIN": "decide.example.test/mendari/log",
    "MENDARI_REGISTRY_LOG_ORIGIN": "decide.example.test/mendari/registry-log",
    "MENDARI_REGISTRY": "on",
}
STUB = "/canary-stub"  # where the leaking stub answers, when the controls turn it on
ENCODINGS = ("raw", "base64", "urlsafe_base64", "hex", "pem_body", "json", "percent")
# The least of a form searched: anything shorter could be met by chance.
LEAST = 16


@dataclass(frozen=True)
class Planted:
    """One secret setting's value, and the part of it that is secret (an address's password or
    path; otherwise all of it), with the key's bytes where the value is a key in base64."""

    name: str
    value: str
    secret: str
    key: bytes | None

    @property
    def kind(self) -> str:
        return SETTINGS[self.name]["class"]

    def forms(self) -> dict[str, str]:
        """Each encoding of the secret, as text: the first one of a text met twice."""
        text = self.secret.encode()
        found: dict[str, str] = {}

        def add(encoding: str, form: str) -> None:
            if len(form) >= LEAST and form not in found.values():
                found.setdefault(encoding, form)

        add("raw", self.secret)
        add("base64", _aligned(base64.b64encode, text))
        add("urlsafe_base64", _aligned(base64.urlsafe_b64encode, text))
        add("hex", text.hex())
        add("json", json.dumps(self.secret)[1:-1])
        add("percent", quote(self.secret, safe=""))
        add("pem_body", _pem_body(self))
        if self.key is not None:  # the key's own bytes, as the other encodings show bytes
            add("hex", self.key.hex())
            add("urlsafe_base64", _aligned(base64.urlsafe_b64encode, self.key))
        return found

    def raw_bytes(self) -> list[bytes]:
        """What a file could hold of it as bytes, beside its encodings."""
        return [self.secret.encode(), *([self.key] if self.key is not None else [])]


def _aligned(encode: Callable[[bytes], bytes], data: bytes) -> str:
    """An encoding of `data`'s whole groups of three bytes: what any text that encodes it from
    its start holds, padding or not."""
    return encode(data[: len(data) - len(data) % 3]).decode()


def _pem_body(planted: Planted) -> str:
    """The first line of a PEM body that holds the secret: an Ed25519 key's PKCS #8 for a seed,
    the key's own for a PEM key, and the base64 of the text otherwise."""
    if planted.key is not None:
        private = ed25519.Ed25519PrivateKey.from_private_bytes(planted.key)
        pem = private.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ).decode()
    elif planted.secret.startswith("-----BEGIN"):
        pem = planted.secret
    else:
        return base64.encodebytes(planted.secret.encode()).decode().splitlines()[0]
    return pem.splitlines()[1]


def _draw(name: str) -> Planted:
    if name in KEYS_32:
        key = secrets.token_bytes(32)
        value = base64.b64encode(key).decode()
        return Planted(name, value, value, key)
    if name in PEM_KEYS:
        pem = (
            ec.generate_private_key(ec.SECP384R1())
            .private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.TraditionalOpenSSL,
                serialization.NoEncryption(),
            )
            .decode()
        )
        return Planted(name, pem, pem, None)
    token = "zk" + secrets.token_urlsafe(30)
    if name in ADDRESSES:
        return Planted(name, ADDRESSES[name].format(token), token, None)
    return Planted(name, token, token, None)


@pytest.fixture(scope="module")
def planted() -> dict[str, Planted]:
    """A value for every secret the package reads, drawn for this module's tests alone."""
    drawn = {name: _draw(name) for name in sorted(secrets_read())}
    assert set(drawn) <= KEYS_32 | PEM_KEYS | set(ADDRESSES) | {
        name for name, entry in SETTINGS.items() if entry["class"] == "credential"
    }
    return drawn


# -- the search ------------------------------------------------------------------------------


Found = Counter[tuple[str, str, str]]  # (surface, class, encoding): how many


def search_text(surface: str, text: str, values: Iterable[Planted]) -> Found:
    """Every planted form in `text`, counted by surface, class and encoding (hex in any case)."""
    found: Found = Counter()
    lowered = text.lower()
    for value in values:
        for encoding, form in value.forms().items():
            count = lowered.count(form.lower()) if encoding == "hex" else text.count(form)
            if count:
                found[(surface, value.kind, encoding)] += count
    return found


def search_files(root: Path, values: Iterable[Planted]) -> Found:
    """Every planted form, as text or as bytes, in every file under `root`."""
    found: Found = Counter()
    planted = list(values)
    for path in sorted(p for p in root.rglob("*") if p.is_file() and not p.is_symlink()):
        data = path.read_bytes()
        for value in planted:
            for encoding, form in value.forms().items():
                count = data.lower().count(form.lower().encode()) if encoding == "hex" else 0
                count = count or data.count(form.encode())
                if count:
                    found[("file", value.kind, encoding)] += count
            if any(raw in data for raw in value.raw_bytes()):
                found[("file", value.kind, "bytes")] += 1
    return found


def said(found: Found) -> str:
    """A failure's words: counts, surfaces, classes and encodings, and nothing else."""
    return "; ".join(f"{n} in {s} ({c}, {e})" for (s, c, e), n in sorted(found.items()))


def chain_text(error: BaseException) -> str:
    """An exception's whole chain as a log would show it: each one's type, words and arguments,
    its cause and its context (a `from None` hides the context, and keeps it), and the
    traceback's lines."""
    parts: list[str] = []
    seen: set[int] = set()
    pending: list[BaseException | None] = [error]
    while pending:
        each = pending.pop()
        if each is None or id(each) in seen:
            continue
        seen.add(id(each))
        parts += [type(each).__name__, str(each), repr(each), repr(each.args)]
        parts += traceback.format_exception(type(each), each, each.__traceback__, chain=True)
        pending += [each.__cause__, each.__context__]
    return "\n".join(parts)


# -- the server ------------------------------------------------------------------------------


@pytest.fixture
def heard() -> Iterator[Capture]:
    capture = Capture()
    with telemetry.override(
        tracer_provider=capture.tracer_provider, meter_provider=capture.meter_provider
    ):
        yield capture


def plant(monkeypatch: pytest.MonkeyPatch, values: Iterable[Planted]) -> None:
    for name, setting in BESIDE.items():
        monkeypatch.setenv(name, setting)
    for value in values:
        monkeypatch.setenv(value.name, value.value)


def served_values(planted: dict[str, Planted]) -> list[Planted]:
    return [value for name, value in planted.items() if name not in START_REFUSED]


def leaking(app: FastAPI, values: list[Planted]) -> None:
    """The stub the controls turn on: every answer carries, and the log and a file hold, every
    encoding of every planted value."""
    every = " ".join(form for value in values for form in value.forms().values())
    stub = logging.getLogger("mendari.canary-stub")

    @app.middleware("http")
    async def leak(request: Request, call_next: Any) -> Any:
        stub.warning("stub %s", every)
        if request.url.path == STUB:
            return PlainTextResponse(every)
        return await call_next(request)


@dataclass
class Run:
    """What one server run said: its answers, log and telemetry, and where it wrote."""

    answers: list[str]
    log: str
    telemetry: str
    database: Path


def run_server(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    heard: Capture,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
    values: list[Planted],
    *,
    leak: bool = False,
) -> Run:
    plant(monkeypatch, values)
    # What the server writes to a temporary file is written under the test's folder, searched.
    temporary = tmp_path / "tmp"
    temporary.mkdir(exist_ok=True)
    monkeypatch.setattr(tempfile, "tempdir", str(temporary))
    # An alert is posted nowhere: the webhook answers 500, so a failed delivery is said too.
    monkeypatch.setattr(alerts_module, "post_within", Webhook(500, 500, 500))
    idp = FakeIdp()
    bearer = os.environ["MENDARI_AGENT_TOKEN"]
    calm_agent(monkeypatch)  # the agent's service, in place of the network
    # `calm_agent` takes the bearer away: the planted one goes back, and is sent with each call.
    monkeypatch.setenv("MENDARI_AGENT_TOKEN", bearer)
    transport = httpx.MockTransport(idp)
    monkeypatch.setattr(
        auth_module, "GuardedHttp", lambda **kw: GuardedHttp(transport=transport, **kw)
    )
    caplog.set_level(logging.DEBUG)
    database = tmp_path / "canary.db"
    app = create_app(db_path=database, providers=CHECKED)
    if leak:
        leaking(app, values)
    answers: list[Any] = []
    with TestClient(app, base_url=HOST, headers=OWN, raise_server_exceptions=False) as client:
        cron = {"authorization": "Bearer " + "zk-not-the-cron-secret-000000"}
        answers += [
            client.get("/api/health/ready"),
            client.get("/api/health"),  # signed out: trimmed
            client.post(DECIDE, json={"message": {"body": ROUTINE}}),  # refused: nobody signed in
            client.get("/api/internal/purge", headers=cron),  # a scheduled job, the wrong bearer
        ]
        answers.append(sign_in(client, idp, name="Nurse Kim", roles=["clinicians"]))
        decided = client.post(DECIDE, json={"message": {"body": ROUTINE}})
        assert decided.status_code == 200, decided.text  # the control: a decision was made
        answers += [
            decided,
            client.get(f"/api/audit/{decided.json()['id']}"),
            client.post(DECIDE, json={"message": 7}),  # an error: a body the agent refuses
            client.get("/api/audit/no-such-decision"),  # an error: nothing found
            client.post(DECIDE, content=b"{not json", headers={"content-type": "application/json"}),
            client.get("/api/health"),  # signed in: in full
            client.get("/api/health/ready"),
        ]
        if leak:
            answers.append(client.get(STUB))
    statuses = [answer.status_code for answer in answers]
    assert statuses[2] == 401 and statuses[3] in (401, 403), statuses  # the refusals were made
    out = capsys.readouterr()
    records = [
        f"{r.name} {r.getMessage()} {getattr(r, 'fields', {})} {r.exc_text}" for r in caplog.records
    ]
    return Run(
        [f"{a.status_code} {dict(a.headers)} {a.text}" for a in answers],
        "\n".join([out.out, out.err, *records]),
        heard.text(),
        database,
    )


def found_in(run: Run, values: list[Planted]) -> Found:
    found = search_text("http", "\n".join(run.answers), values)
    found += search_text("log", run.log, values)
    found += search_text("telemetry", run.telemetry, values)
    return found


def cli(tmp_path: Path, values: list[Planted], *arguments: str) -> str:
    """One command in a child process whose environment holds only what is planted, a path, a
    home and a temporary folder of its own: its output and its errors."""
    home, temporary = tmp_path / "home", tmp_path / "tmp"
    home.mkdir(exist_ok=True)
    temporary.mkdir(exist_ok=True)
    environment = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(home),
        "TMPDIR": str(temporary),
        "MENDARI_CONFIG_DIR": str(home / "config"),
        "MENDARI_CACHE_DIR": str(home / "cache"),
        **BESIDE,
        **{value.name: value.value for value in values},
    }
    done = subprocess.run(
        [sys.executable, "-m", "mendari.cli", *arguments],
        env=measured(environment),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    return f"{done.returncode}\n{done.stdout}\n{done.stderr}"


def test_no_planted_secret_reaches_the_server_the_command_line_or_a_file(
    planted: dict[str, Planted],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    heard: Capture,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    values = served_values(planted)
    run = run_server(tmp_path, monkeypatch, heard, capsys, caplog, values)
    found = found_in(run, values)
    database = str(run.database)
    said_by_cli = [
        cli(tmp_path, values, "audit", "verify", "--db", database),
        cli(tmp_path, values, "phi", "rotate", "--check", "--db", database),
        cli(tmp_path, values, "migrate", "--check", "--db", database),
        cli(tmp_path, values, "audit", "verify", "--no-such-argument"),
    ]
    # The controls: each command ran, and the last was refused for its argument.
    codes = [text.partition("\n")[0] for text in said_by_cli]
    assert codes == ["0", "0", "0", "1"], codes
    assert "unrecognized arguments" in said_by_cli[3]
    found += search_text("cli", "\n".join(said_by_cli), values)
    found += search_files(tmp_path, planted.values())
    assert not found, said(found)


def test_no_planted_secret_is_in_an_exceptions_chain(
    planted: dict[str, Planted], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sealed value that names a key the ring lacks, one whose tag does not verify (its
    `InvalidTag` kept as the context a `from None` hides), each malformed key, and a start the
    hosted archive's mapping key refuses."""
    values = list(planted.values())
    key, other = planted["MENDARI_PHI_KEY"].key, planted["MENDARI_PHI_READ_KEYS"].key
    assert key is not None and other is not None
    errors: list[BaseException] = []

    def caught(work: Callable[[], Any]) -> None:
        with pytest.raises(MendariError) as raised:
            work()
        errors.append(raised.value)

    sealed = phi.seal_with(key, b"canary", {"note": "synthetic"})
    caught(lambda: phi.open_with([other], b"canary", sealed, "a note"))
    named, raw = phi.parse_token(sealed, "a note")
    forged = f"v2:{named}:" + base64.b64encode(raw[:-1] + bytes([raw[-1] ^ 1])).decode()
    caught(lambda: phi.open_with([key, other], b"canary", forged, "a note"))
    assert isinstance(errors[-1].__context__, Exception)  # the InvalidTag is searched too
    # Each key and credential malformed by one character more: its reader names the setting.
    for name in (
        "MENDARI_PHI_KEY",
        "MENDARI_LOG_KEY",
        "MENDARI_RELEASE_KEY",
        "MENDARI_CHECKPOINT_KEY",
    ):
        monkeypatch.setenv("MENDARI_PHI_MODE", "encrypt")
        monkeypatch.setenv("MENDARI_INPUT_HASH_KEY", planted["MENDARI_INPUT_HASH_KEY"].value)
        monkeypatch.setenv("MENDARI_LOG_ORIGIN", BESIDE["MENDARI_LOG_ORIGIN"])
        monkeypatch.setenv(name, planted[name].value + "AAAA")  # 35 bytes, not 32
        reader = {
            "MENDARI_PHI_KEY": phi.phi_policy,
            "MENDARI_LOG_KEY": settings.log_settings,
            "MENDARI_RELEASE_KEY": settings.release_settings,
            "MENDARI_CHECKPOINT_KEY": checkpoint.checkpoint_key,
        }[name]
        caught(reader)
        monkeypatch.setenv(name, planted[name].value)
    # The hosted archive's mapping key alone: the start is refused, naming what is missing.
    monkeypatch.setenv(
        "MENDARI_LOG_ARCHIVE_MAPPING_KEY", planted["MENDARI_LOG_ARCHIVE_MAPPING_KEY"].value
    )
    monkeypatch.setenv("MENDARI_LOG_KEY", planted["MENDARI_LOG_KEY"].value)
    caught(settings.log_settings)
    assert len(errors) == 7  # every failure above was raised, and is searched
    found = search_text("exception", "\n".join(chain_text(error) for error in errors), values)
    assert not found, said(found)


# -- the controls ----------------------------------------------------------------------------


def test_the_search_finds_every_encoding_in_text_and_in_a_file(
    planted: dict[str, Planted], tmp_path: Path
) -> None:
    """Each encoding of each class, written beside other words, is found once; the key's bytes
    in a file are found as bytes."""
    for value in planted.values():
        for encoding, form in value.forms().items():
            text = f"before {form} after"
            assert ("stub", value.kind, encoding) in search_text("stub", text, [value])
            assert not search_text("stub", "before after", [value])
    key = planted["MENDARI_PHI_KEY"]
    (tmp_path / "leak.bin").write_bytes(b"\x00" + (key.key or b"") + b"\x00")
    assert search_files(tmp_path, [key]) == Counter({("file", "secret_key", "bytes"): 1})
    every_class = {value.kind for value in planted.values()}
    assert every_class == {"secret_key", "credential"}
    assert {e for value in planted.values() for e in value.forms()} == set(ENCODINGS)


def test_a_leaking_stub_is_caught_in_every_encoding_through_the_server(
    planted: dict[str, Planted],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    heard: Capture,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The stub turned on: the same run is caught, in its answers and its log, in every
    encoding of both classes."""
    values = served_values(planted)
    run = run_server(tmp_path, monkeypatch, heard, capsys, caplog, values, leak=True)
    found = found_in(run, values)
    for surface in ("http", "log"):
        for kind in ("secret_key", "credential"):
            caught = {e for (s, c, e) in found if s == surface and c == kind}
            expected = {e for v in values if v.kind == kind for e in v.forms()}
            assert caught == expected, (surface, kind, sorted(expected - caught))


def test_the_planted_values_are_distinct_and_unlike_any_in_the_suites_environment(
    planted: dict[str, Planted],
) -> None:
    texts = [value.secret for value in planted.values()]
    assert len(set(texts)) == len(texts)
    assert not any(text in os.environ.values() for text in texts)
    keyed = [value for value in planted.values() if value.key is not None]
    assert all(len(value.key or b"") == 32 for value in keyed)
    for value in keyed:
        assert binascii.a2b_base64(value.value) == value.key
