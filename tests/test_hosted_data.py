# SPDX-License-Identifier: Apache-2.0
"""Hosted data protection (LP-08): nothing kept that cannot be protected or erased.

- The hosted site (`VERCEL`) runs `encrypt` unless told `hash`, and refuses `off`; elsewhere
  sign-in refuses `off` too, set or unset, and the EHR launch without sign-in needs a chosen
  mode (core/phi.py); and a database once kept under `hash` or `encrypt` never takes plaintext
  again.
- A decision recorded under `off` keeps its input inside its chained record. Once the mode is
  `hash` or `encrypt`, that input (and its answers' evidence) is shown only to a reader, and the
  read is chained, as a sealed one is; the audit list never carries it.
- One decision's kept input, evidence and notes are erased on request (`input.erased`).
- Retention runs on a schedule (`/api/internal/retention`, Vercel Cron with CRON_SECRET), keeps
  30 days unless told otherwise, and deletes everything only when asked on the command line.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import re
import secrets
import subprocess
import sys
from contextlib import nullcontext
from pathlib import Path
from typing import Any

import psycopg
import pytest
from fastapi.testclient import TestClient

from mendari import Agent, AuditStore, Decision, load_agent, log_format
from mendari import cli as cli_module
from mendari.cli import main
from mendari.core.agent_store import AgentStore
from mendari.core.db import Insert
from mendari.core.log.integrator import Integrator
from mendari.core.phi import PhiMode, PhiPolicy
from mendari.errors import MendariError, NoteError, StoreBusy
from mendari.server.app import create_app, mounted_routes
from mendari.settings import retention_days
from mendari.standards import audit_fhir
from tests.conftest import (
    CHART_DIR,
    INPUT_HASH_KEY,
    PHI_KEY,
    ROOT,
    encrypt_mode,
    hosted,
    message,
    security_lines,
    set_in_store,
    signed_in,
)
from tests.test_record_hygiene import (
    MRN,
    NAMED,
    ONSET,
    QUOTED,
    evidence,
    marked_bundle,
    quoting_agent,
)

SECRET = "my neighbour Rosalind Q. Example has chest pain"
URGENT = "Crushing chest pain since an hour, " + SECRET
CRON = "a-cron-secret-of-some-length-0123456789"


@pytest.fixture(scope="module")
def chart() -> Agent:
    """The fixture that reads a patient's FHIR record: decided with `quoting_agent`, whose
    answers' evidence quotes the record."""
    return load_agent(CHART_DIR)


def service(compose: str, name: str) -> str:
    """A service's block of docker-compose.yml: from its name to the next service's, or to the
    next top-level key."""
    found = re.search(rf"^  {name}:\n.*?(?=^  [a-z][\w-]*:\n|^\S)", compose, re.M | re.S)
    assert found is not None, name
    return found[0]


def policy(mode: PhiMode) -> PhiPolicy:
    return PhiPolicy(mode=mode, key=PHI_KEY, hash_key=INPUT_HASH_KEY)


def sign_in_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MENDARI_OIDC_ISSUER", "https://idp.example.org")
    monkeypatch.setenv("MENDARI_OIDC_CLIENT_ID", "mendari")


def chained(item: dict[str, Any], event: str) -> list[dict[str, Any]]:
    return [e for e in item["events"] if e["event"] == event]


# -- the start-up guard ----------------------------------------------------------------------


def test_the_hosted_site_refuses_plaintext_and_runs_encrypt_by_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VERCEL", "1")
    monkeypatch.setenv("MENDARI_PHI_MODE", "off")
    with pytest.raises(MendariError, match="keeps no input in plaintext") as refused:
        create_app(db_path=tmp_path / "a.db")
    assert "MENDARI_PHI_KEY" in str(refused.value) and "Preview" in str(refused.value)
    monkeypatch.delenv("MENDARI_PHI_MODE")  # the hosted default, encrypt, needs both keys
    for missing in ("MENDARI_PHI_KEY", "MENDARI_INPUT_HASH_KEY"):
        hosted(monkeypatch)
        monkeypatch.delenv(missing)
        with pytest.raises(MendariError, match="runs PHI mode encrypt unless told hash"):
            create_app(db_path=tmp_path / "a.db")
    hosted(monkeypatch)
    health = TestClient(create_app(db_path=tmp_path / "a.db")).get("/api/health").json()
    assert health["phi_mode"] == "encrypt"
    monkeypatch.setenv("MENDARI_PHI_MODE", "hash")  # allowed, with its key
    monkeypatch.delenv("MENDARI_PHI_KEY")
    health = TestClient(create_app(db_path=tmp_path / "b.db")).get("/api/health").json()
    assert health["phi_mode"] == "hash"


def test_sign_in_refuses_plaintext_whatever_the_database(
    db_target: str,
    triage_agent: Agent,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Outside Vercel too, sign-in never starts under `off`, written out or left unset, with or
    without the EHR launch, on SQLite and Postgres alike (LP-08, the owner's choice of
    2026-10-07): people bring other people's cases, and an input kept in plaintext is never
    erased. Even a database only `off` has kept (an open sandbox's) is refused, before it is
    opened; `hash` or `encrypt` starts on it, without the plaintext warning."""
    Decision(triage_agent, store=AuditStore(db_target, phi=policy("off")))(message("refill please"))
    sign_in_env(monkeypatch)
    for chosen, launch in ((None, False), ("off", False), (" Off ", False), ("off", True)):
        if chosen is None:
            monkeypatch.delenv("MENDARI_PHI_MODE")
        else:
            monkeypatch.setenv("MENDARI_PHI_MODE", chosen)
        if launch:
            monkeypatch.setenv("MENDARI_SMART_CLIENT_ID", "mendari")
        with pytest.raises(MendariError) as refused:
            create_app(db_path=db_target)
        assert str(refused.value) == (
            "Sign-in is on, so inputs must be protected: set MENDARI_PHI_MODE=encrypt (with "
            "MENDARI_PHI_KEY and MENDARI_INPUT_HASH_KEY) or hash (with MENDARI_INPUT_HASH_KEY); "
            "off is for a local sandbox without sign-in (docs/deploying-with-phi.md)."
        )
    assert AuditStore(db_target, phi=policy("off")).protected is None  # refused before opening
    for protect in ("hash", "encrypt"):
        encrypt_mode(monkeypatch)
        if protect == "hash":
            monkeypatch.setenv("MENDARI_PHI_MODE", "hash")
            monkeypatch.delenv("MENDARI_PHI_KEY")
        with caplog.at_level(logging.WARNING, logger="mendari.phi"):
            health = TestClient(create_app(db_path=db_target)).get("/api/health").json()
        assert health["sign_in"] is True  # it started, with sign-in on
        assert "plaintext" not in caplog.text
    assert AuditStore(db_target, phi=policy("off")).protected == "hash"  # the first mode stays


def test_the_cli_refuses_sign_in_without_protection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """`mendari serve` refuses at startup, in one line, before it listens."""
    sign_in_env(monkeypatch)

    def listened(*args: object, **kwargs: object) -> None:
        raise AssertionError("the server started")

    monkeypatch.setattr(cli_module, "_run_server", listened)
    assert main(["serve", "--db", str(tmp_path / "a.db")]) == 1
    err = capsys.readouterr().err
    assert "Sign-in is on, so inputs must be protected" in err
    assert len(err.strip().splitlines()) == 1 and "Traceback" not in err
    assert not (tmp_path / "a.db").exists()


def test_an_ehr_launch_needs_a_chosen_mode_without_sign_in_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A launch fetches the patient's record from the EHR: real cases, whoever signs in. Without
    sign-in, `off` written out still starts, with a warning (refusing it is a later decision)."""
    monkeypatch.setenv("MENDARI_SMART_CLIENT_ID", "mendari")
    monkeypatch.delenv("MENDARI_PHI_MODE")
    with pytest.raises(MendariError, match="The EHR launch is on, so choose"):
        create_app(db_path=tmp_path / "a.db")
    monkeypatch.setenv("MENDARI_PHI_MODE", "off")  # written out: a local synthetic sandbox
    with caplog.at_level(logging.WARNING, logger="mendari.phi"):
        assert (
            TestClient(create_app(db_path=tmp_path / "a.db")).get("/api/health").status_code == 200
        )
    assert "the EHR launch is on and PHI mode is off: inputs are kept in plaintext" in caplog.text


def test_vercels_entrypoint_is_hosted_even_without_its_system_variables(tmp_path: Path) -> None:
    """The root `app.py`, which only Vercel loads, applies the hosted checks itself."""
    env = {k: v for k, v in os.environ.items() if k != "VERCEL"}
    env.update(DATABASE_URL=str(tmp_path / "a.db"), MENDARI_PHI_MODE="off")
    code = "import runpy; runpy.run_path('app.py')"
    ran = subprocess.run(
        [sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True
    )
    assert ran.returncode != 0 and "keeps no input in plaintext" in ran.stderr


def test_an_open_local_sandbox_still_starts_without_a_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("MENDARI_PHI_MODE")
    health = TestClient(create_app(db_path=tmp_path / "a.db")).get("/api/health").json()
    assert health["phi_mode"] == "off"


def test_a_protected_database_never_takes_plaintext_again(
    tmp_path: Path,
    triage_agent: Agent,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db = tmp_path / "a.db"
    assert AuditStore(db, phi=policy("off")).protected is None  # only `off` so far
    sealed = Decision(triage_agent, store=AuditStore(db, phi=policy("encrypt")))(message(SECRET))
    assert AuditStore(db, phi=policy("hash")).protected == "encrypt"  # the first mode stays
    off = AuditStore(db, phi=policy("off"))
    with pytest.raises(MendariError, match="first kept under PHI mode encrypt"):
        Decision(triage_agent, store=off)(message(SECRET))
    with pytest.raises(MendariError, match="never takes plaintext again"):
        off.record_feedback(sealed.id, rating="down", reporter="rn-2", note=SECRET)
    off.record_feedback(sealed.id, rating="up", reporter="rn-2")  # no text: allowed
    hashed = Decision(triage_agent).decide(message(SECRET))
    off.record(hashed, message(SECRET), store_input="hash")  # nothing of the input kept
    assert off.get(sealed.id) is not None and off.verify()["ok"] is True  # reading is fine
    assert SECRET not in json.dumps(off.query())
    monkeypatch.setenv("MENDARI_PHI_MODE", "off")
    with pytest.raises(MendariError, match="first kept under PHI mode encrypt"):
        create_app(db_path=db)
    decide = ["decide", triage_agent.id, "--db", str(db), "--text", SECRET]
    assert main(decide) == 1  # a command run without the deployment's settings
    assert "first kept under PHI mode encrypt" in capsys.readouterr().err
    assert SECRET not in json.dumps(AuditStore(db, phi=policy("encrypt")).query())


def test_the_refusal_comes_before_any_provider_and_sees_a_later_mark(
    tmp_path: Path, triage_agent: Agent, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "a.db"
    early = AuditStore(db, phi=policy("off"))  # a long-running store, opened before the mark
    Decision(triage_agent, store=early)(message("refill please"))  # synthetic, allowed: unmarked
    AuditStore(db, phi=policy("encrypt"))  # another process protects the database

    def ran(*args: object, **kwargs: object) -> None:
        raise AssertionError("the case reached the schema or a provider")

    monkeypatch.setattr(Decision, "validate", ran)
    with pytest.raises(MendariError, match="first kept under PHI mode encrypt"):
        Decision(triage_agent, store=early)(message(SECRET))
    assert SECRET not in json.dumps(early.query())


def test_the_signed_in_templates_choose_a_mode() -> None:
    """Every template with sign-in on runs `encrypt`; the compose sandbox's signed-in engine
    reads its keys from the shell or `.env` (never committed, never `${VAR:?}`, which would stop
    a plain `docker compose up` too). Only the open sandbox, with the EHR launch, runs `off`."""
    compose = (ROOT / "docker-compose.yml").read_text()
    engine, signin = service(compose, "engine"), service(compose, "engine-signin")
    assert "MENDARI_OIDC_ISSUER" not in engine and 'MENDARI_PHI_MODE: "off"' in engine
    assert "MENDARI_OIDC_ISSUER" in signin and "MENDARI_PHI_MODE: encrypt" in signin
    assert "MENDARI_PHI_KEY: ${MENDARI_PHI_KEY:-}" in signin
    assert "MENDARI_INPUT_HASH_KEY: ${MENDARI_INPUT_HASH_KEY:-}" in signin
    assert '"off"' not in signin and ":?" not in compose
    assert ".env" in (ROOT / ".gitignore").read_text().splitlines()
    assert "MENDARI_PHI_MODE=encrypt" in (ROOT / "deploy/onprem/.env.example").read_text()
    assert "MENDARI_PHI_MODE: encrypt" in (ROOT / "deploy/kubernetes/mendari.yaml").read_text()
    snippets = (ROOT / "scripts/check_doc_snippets.py").read_text()
    assert '"MENDARI_PHI_MODE"] = "encrypt"' in snippets and '= "off"' not in snippets


def test_the_signed_in_sandbox_resets_alone() -> None:
    """Starting the signed-in sandbox over removes its engine and volume only: `down -v` would
    also remove `mendari-data`, the open engine's database and the registry's agents. The volume's
    name follows the compose project's."""
    compose = (ROOT / "docker-compose.yml").read_text()
    assert "\nname: mendari\n" in compose and "  mendari-signin-data:\n" in compose
    assert "rm -sf engine-signin" in compose
    assert "docker volume rm mendari_mendari-signin-data" in compose
    assert "--profile signin down -v" not in compose
    # The README no longer describes the sandbox; it must not teach the reset that removes more.
    assert "--profile signin down -v" not in (ROOT / "README.md").read_text()


# -- decisions recorded under `off`, read under `encrypt` ------------------------------------


def test_a_legacy_input_opens_only_for_a_reader_and_the_read_is_chained(
    db_target: str, chart: Agent, monkeypatch: pytest.MonkeyPatch
) -> None:
    quoting_agent(monkeypatch)
    before = AuditStore(db_target, phi=policy("off"))
    result, _ = Decision(chart, store=before).decide_fhir(marked_bundle())
    before.close()
    store = AuditStore(db_target, phi=policy("encrypt"))
    hidden = store.get(result.id)
    assert hidden is not None and hidden["input_restricted"] is True
    assert hidden["record"]["input"] is None and NAMED not in evidence(hidden["record"])
    assert not chained(hidden, "input.read")
    shown = store.get(result.id, reader="Nurse Kim")
    assert shown is not None and shown["input_restricted"] is False
    assert shown["record"]["input"] is not None and QUOTED in evidence(shown["record"])
    assert [e["payload"]["reader"] for e in chained(shown, "input.read")] == ["Nurse Kim"]
    listed = store.withhold_inputs(store.query())
    assert listed[0]["input_restricted"] is True and listed[0]["record"]["input"] is None
    assert NAMED not in evidence(listed[0]["record"])
    assert store.verify()["ok"] is True  # nothing stored was changed
    store.close()


def test_under_off_a_record_still_carries_its_input(tmp_path: Path, chart: Agent) -> None:
    store = AuditStore(tmp_path / "a.db", phi=policy("off"))
    result, _ = Decision(chart, store=store).decide_fhir(marked_bundle())
    item = store.get(result.id)
    assert item is not None and item["record"]["input"] is not None
    assert "input_restricted" not in item and not chained(item, "input.read")
    assert store.withhold_inputs(store.query())[0]["record"]["input"] is not None


def test_the_server_gates_legacy_inputs_by_role(
    tmp_path: Path, triage_agent: Agent, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "a.db"
    decided = Decision(triage_agent, store=AuditStore(db, phi=policy("off")))(message(URGENT))
    encrypt_mode(monkeypatch)
    sign_in_env(monkeypatch)
    client = TestClient(create_app(db_path=db), base_url="https://mendari.test")
    people = AuditStore(db, phi=policy("encrypt"))
    viewer = signed_in(people, role="viewer")
    reviewer = signed_in(people, role="reviewer")
    for url in (f"/api/audit/{decided.id}", "/api/review", "/api/audit"):
        assert "Rosalind" not in client.get(url, headers=viewer).text, url
    for url in (f"/api/audit/{decided.id}", "/api/review"):
        assert "Rosalind" in client.get(url, headers=reviewer).text, url
    assert "Rosalind" not in client.get("/api/audit", headers=reviewer).text  # lists never
    item = client.get(f"/api/audit/{decided.id}", headers=viewer).json()
    readers = [e["payload"]["reader"] for e in chained(item, "input.read")]
    assert readers == ["reviewer@default.example.org"] * 2


def test_exporting_older_inputs_under_hash_is_logged_as_a_read(
    tmp_path: Path,
    triage_agent: Agent,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db = tmp_path / "a.db"
    before = AuditStore(db, phi=policy("off"))
    rated = Decision(triage_agent, store=before)(message(URGENT))
    before.record_feedback(rated.id, rating="down", reporter="rn-2")
    hosted(monkeypatch)
    monkeypatch.setenv("MENDARI_PHI_MODE", "hash")  # as the hosted site may run it
    sign_in_env(monkeypatch)
    client = TestClient(create_app(db_path=db), base_url="https://mendari.test")
    admin = signed_in(AuditStore(db, phi=policy("hash")), role="admin")
    capsys.readouterr()
    exported = client.get(f"/api/agents/{triage_agent.id}/feedback/export", headers=admin)
    assert exported.status_code == 200 and "Rosalind" in exported.text
    lines = security_lines(capsys.readouterr().out)
    assert [line["ids"] for line in lines if line["event"] == "phi.inputs.read"] == [[rated.id]]


# Marks planted in stored cases: an input's words, a note's, a record's date (a condition's
# onset), an answer's evidence (what the agent quoted of the record: `QUOTED`) and a resource's
# logical id (a medical record number).
INPUT_MARK = "ZZINPUTMARK"
NOTE_MARK = "ZZNOTEMARK"
READERS = {"person:reviewer", "person:admin"}  # who may read inputs (`read_input`)
# Read routes the sweep below leaves out, and why: neither serves a stored case.
NOT_SWEPT = {
    "/api/internal/retention": "the scheduled purge: its own tests, with its secret",
    "/api/internal/monitor": "the scheduled monitor: its own tests (test_monitor_cron.py)",
    "/api/internal/checkpoint": "the scheduled checkpoint: its own tests, with its secret",
    "/api/internal/log": "the scheduled integration: its own tests (test_log_scheduled.py)",
    "/api/audit/checkpoint": "the signed checkpoint: a hash and a day (test_signed_checkpoint.py)",
}
TILE = log_format.TILE_WIDTH
# Ids for the routes that read one fixed resource.
FIXED_IDS = {
    "/fhir/CodeSystem/{resource_id}": "audit-event",
    "/fhir/NamingSystem/{resource_id}": "decision-id",
    "/fhir/OperationDefinition/{resource_id}": "decide",
}


def marks(text: str) -> list[str]:
    found = [mark for mark in (INPUT_MARK, NOTE_MARK, ONSET, MRN) if mark in text]
    if QUOTED in text:
        found.append("evidence")
    return found


def input_reads(store: AuditStore) -> int:
    with store._db.session(exclusive=False) as db:
        row = db.one("SELECT COUNT(*) AS n FROM audit_events WHERE event = 'input.read'")
    return int(row["n"]) if row else 0


def test_no_route_shows_a_stored_case_but_to_a_reader_and_every_read_is_chained(
    db_target: str,
    chart: Agent,
    triage_agent: Agent,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Every read route (and FHIR search) but `NOT_SWEPT`, as every kind of principal that can
    read (people in each role, keys in each role, and no one; a Backend Services client holds a
    key's roles, and an EHR launch reads none of these), under `encrypt` with sign-in on, over
    decisions recorded under `off` before the switch and one sealed after it, with notes. Each
    read a reader is shown is chained and logged."""
    quoting_agent(monkeypatch)  # the chart's answers quote its record
    before = AuditStore(db_target, phi=policy("off"))
    off = Decision(triage_agent, store=before)
    message_off = off(message(f"Crushing chest pain, {INPUT_MARK}"))
    before.record_feedback(message_off.id, rating="down", reporter="rn-2", note=NOTE_MARK)
    lab_off, _ = Decision(chart, store=before).decide_fhir(marked_bundle())
    before.close()
    store = AuditStore(db_target, phi=policy("encrypt"))
    sealed = Decision(triage_agent, store=store)(message(f"Crushing chest pain, {INPUT_MARK} now"))
    store.resolve_review(sealed.id, final_label="nurse", reviewer="rn-1", note=NOTE_MARK)
    decisions = [message_off.id, lab_off.id, sealed.id]
    # The log (ADR-0039) integrated over them, so its routes answer: hashes and receipts only.
    integrator = Integrator(store, bytes(range(32)))
    while integrator.turn().more:
        pass
    with store._db.session(exclusive=False) as db:
        row = db.one("SELECT MAX(size) AS n FROM log_heads")
    size = int(row["n"]) if row else 0
    assert size > 0
    log_urls = {
        "/api/log/tile/{path:path}": "/api/log/"
        + log_format.tile_path(0, (size - 1) // TILE, size % TILE or TILE),
        "/api/log/proof/consistency": f"/api/log/proof/consistency?from=1&to={size}",
    }

    encrypt_mode(monkeypatch)
    sign_in_env(monkeypatch)
    # Release tokens on (a key made here): the key set is a read the sweep asks too.
    monkeypatch.setenv("MENDARI_RELEASE_KEY", base64.b64encode(secrets.token_bytes(32)).decode())
    app = create_app(db_path=db_target)
    # One client, entered once: without `with`, each of the sweep's requests starts an event
    # loop in a thread of its own.
    with TestClient(app, base_url="https://mendari.test") as client:
        who: dict[str, dict[str, str]] = {
            f"person:{role}": signed_in(store, role=role)
            for role in ("viewer", "governance", "reviewer", "admin")
        }
        keys: dict[str, dict[str, Any]] = {}
        for role in ("viewer", "service"):
            key = store.create_api_key(name=f"k-{role}", role=role, org="default", created_by="t")
            keys[role] = key
            who[f"key:{role}"] = {"authorization": f"Bearer {key['key']}"}
        who["anonymous"] = {}
        admin = who["person:admin"]
        found = {
            kind: [
                e["resource"]["id"]
                for e in client.get(f"/fhir/{kind}", headers=admin).json()["entry"]
            ]
            for kind in ("AuditEvent", "Provenance")
        }

        skip = ("/auth/", "/smart/", "/api/smart/", "/static", "/docs", "/redoc", "/favicon")
        urls: list[tuple[str, str]] = []
        for method, path in sorted(set(mounted_routes(app))):
            if not (method == "GET" or path.endswith("/_search")) or path in ("/", "/openapi.json"):
                continue
            if path.startswith(skip) or path in NOT_SWEPT:
                continue
            filled = [path.replace("{resource_id}", FIXED_IDS.get(path, "{resource_id}"))]
            if path in log_urls:
                filled = [log_urls[path]]
            if path == "/api/monitoring":
                filled = [f"{path}?agent_id={agent.id}" for agent in (triage_agent, chart)]
            if "{key_id}" in path:  # a key's history: one of the keys above
                filled = [path.replace("{key_id}", keys["service"]["id"])]
            if "{decision_id}" in path or "/Task/{resource_id}" in path:
                filled = [
                    path.replace("{decision_id}", d).replace("{resource_id}", d) for d in decisions
                ]
            for kind, ids in found.items():
                if f"/{kind}/{{resource_id}}" in path:
                    filled = [path.replace("{resource_id}", i) for i in ids[:6]]
            for agent in (triage_agent, chart):
                namespace, name = agent.id.split("/")
                if "{namespace}" in path:
                    filled += [
                        p.replace("{namespace}", namespace).replace("{name}", name) for p in filled
                    ]
            filled = [re.sub(r"\{[^}]+\}", "1", p) for p in filled if "{namespace}" not in p]
            urls += [(method, url) for url in dict.fromkeys(filled)]
        assert len(urls) > 40  # every read route, not a few

        problems: list[str] = []
        answered: set[str] = set()
        capsys.readouterr()
        for method, url in urls:
            for name, headers in who.items():
                count = input_reads(store)
                if method == "GET":
                    answer = client.get(url, headers=headers)
                else:
                    form = {**headers, "content-type": "application/x-www-form-urlencoded"}
                    answer = client.post(url, headers=form, content="")
                if answer.status_code == 200:
                    answered.add(url)
                logged = [
                    line
                    for line in security_lines(capsys.readouterr().out)
                    if line["event"] == "phi.inputs.read"
                ]
                shown = marks(answer.text)
                if shown and name not in READERS:
                    problems.append(f"{method} {url} showed {shown} to {name}")
                elif shown and input_reads(store) == count:
                    problems.append(
                        f"{method} {url} showed {shown} to {name} without a chained read"
                    )
                elif shown and not logged:
                    problems.append(f"{method} {url} showed {shown} to {name} without a log line")
        assert problems == []
        assert {url for _, url in urls} - answered == set()  # each answers someone: none is idle
        # The readers did see each case: the routes above are not all refusals.
        for decision_id in decisions:
            read = client.get(f"/api/audit/{decision_id}", headers=who["person:reviewer"]).text
            assert marks(read), decision_id
        assert store.verify(notes=True)["ok"] is True
        store.close()


def test_a_decision_rated_twice_is_logged_as_read_once(
    tmp_path: Path,
    triage_agent: Agent,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db = tmp_path / "a.db"
    store = AuditStore(db, phi=policy("encrypt"))
    rated = Decision(triage_agent, store=store)(message(URGENT))
    store.record_feedback(rated.id, rating="down", reporter="rn-1", note=SECRET)
    store.record_feedback(rated.id, rating="up", reporter="rn-2")
    encrypt_mode(monkeypatch)
    sign_in_env(monkeypatch)
    client = TestClient(create_app(db_path=db), base_url="https://mendari.test")
    reviewer = signed_in(store, role="reviewer")
    capsys.readouterr()
    listed = client.get("/api/feedback", headers=reviewer).json()
    assert len([item for item in listed if item["decision_id"] == rated.id]) == 2
    lines = security_lines(capsys.readouterr().out)
    read = [line for line in lines if line["event"] == "phi.inputs.read"]
    assert [(line["ids"], line["count"]) for line in read] == [([rated.id], 1)]


# -- erasing one decision's kept input -------------------------------------------------------


def test_erasing_a_kept_input_and_its_notes_keeps_the_chain(
    db_target: str, chart: Agent, triage_agent: Agent, monkeypatch: pytest.MonkeyPatch
) -> None:
    quoting_agent(monkeypatch)  # the chart's answers quote its record: sealed beside its input
    store = AuditStore(db_target, phi=policy("encrypt"))
    result, _ = Decision(chart, store=store).decide_fhir(marked_bundle())
    urgent = Decision(triage_agent, store=store)(message(URGENT))
    store.resolve_review(urgent.id, final_label="nurse", reviewer="rn-1", note=SECRET)
    for decision_id in (result.id, urgent.id):
        erased = store.erase_input(decision_id, erased_by="dpo@example.org", reason="request")
        assert erased["input"] is True
    assert len(erased["notes"]) == 1
    shown = store.get(urgent.id, reader="Nurse Kim")
    assert shown is not None and shown["record"]["input"] is None
    assert [e["note_status"] for e in chained(shown, "review.resolved")] == ["erased"]
    assert chained(shown, "input.erased")[0]["payload"] == {
        "reason": "request",
        "erased_by": "dpo@example.org",
        "org": "default",
    }
    lab = store.get(result.id, reader="Nurse Kim")
    assert lab is not None and NAMED not in evidence(lab["record"])
    with store._db.session(exclusive=False) as db:
        assert db.all("SELECT * FROM decision_inputs") == []
    assert store.verify(notes=True)["ok"] is True
    with pytest.raises(NoteError, match="keeps no input or note"):
        store.erase_input(urgent.id, erased_by="dpo@example.org", reason="request")
    store.close()


def test_what_the_chain_holds_is_said_to_remain(tmp_path: Path, triage_agent: Agent) -> None:
    db = tmp_path / "a.db"
    before = AuditStore(db, phi=policy("off"))
    legacy = Decision(triage_agent, store=before)(message(URGENT))
    noted = Decision(triage_agent, store=before)(message(URGENT))
    before.resolve_review(noted.id, final_label="nurse", reviewer="rn-1", note=SECRET)
    store = AuditStore(db, phi=policy("encrypt"))
    with pytest.raises(NoteError, match="keeps nothing apart from the chain"):
        store.erase_input(legacy.id, erased_by="dpo@example.org", reason="request")
    erased = store.erase_input(noted.id, erased_by="dpo@example.org", reason="request")
    assert (erased["input"], len(erased["notes"]), erased["still_in_chain"]) == (False, 1, True)
    fresh = Decision(triage_agent, store=store)(message(SECRET))
    erased = store.erase_input(fresh.id, erased_by="dpo@example.org", reason="request")
    assert erased["still_in_chain"] is False
    assert store.verify(notes=True)["ok"] is True


def test_what_cannot_be_erased_is_refused(tmp_path: Path, triage_agent: Agent) -> None:
    store = AuditStore(tmp_path / "a.db", phi=policy("encrypt"))
    with pytest.raises(NoteError, match="no decision"):
        store.erase_input("nope", erased_by="dpo@example.org", reason="request")
    kept = Decision(triage_agent, store=store)(message(SECRET))
    with pytest.raises(NoteError, match="the reason is one of"):
        store.erase_input(kept.id, erased_by="dpo@example.org", reason="because")
    with pytest.raises(NoteError, match="who erases"):
        store.erase_input(kept.id, erased_by=" ", reason="request")
    assert store.verify()["ok"] is True


def test_the_export_says_an_input_was_erased(tmp_path: Path, triage_agent: Agent) -> None:
    store = AuditStore(tmp_path / "a.db", phi=policy("encrypt"))
    decided = Decision(triage_agent, store=store)(message(SECRET))
    store.erase_input(decided.id, erased_by="dpo@example.org", reason="error")
    exported = list(audit_fhir.resources(store.iter_events()))
    erased = next(
        r
        for r in exported
        if r["resourceType"] == "AuditEvent" and r["subtype"][0]["code"] == "input.erased"
    )
    assert erased["action"] == "D" and "error" in json.dumps(erased["entity"])
    assert "dpo@example.org" in json.dumps(erased["agent"])


def test_admins_erase_through_the_api(
    tmp_path: Path, triage_agent: Agent, monkeypatch: pytest.MonkeyPatch
) -> None:
    encrypt_mode(monkeypatch)
    sign_in_env(monkeypatch)
    db = tmp_path / "a.db"
    client = TestClient(create_app(db_path=db), base_url="https://mendari.test")
    people = AuditStore(db, phi=policy("encrypt"))
    admin, reviewer = signed_in(people, role="admin"), signed_in(people, role="reviewer")
    decided = client.post(
        f"/api/agents/{triage_agent.id}/decide", json=message(SECRET), headers=admin
    ).json()
    path = f"/api/audit/{decided['id']}/erase"
    assert client.post(path, json={"reason": "request"}, headers=reviewer).status_code == 403
    assert client.post(path, json={"reason": "whim"}, headers=admin).status_code == 422
    assert (
        client.post("/api/audit/nope/erase", json={"reason": "request"}, headers=admin).status_code
        == 404
    )
    erased = client.post(path, json={"reason": "request"}, headers=admin)
    assert erased.status_code == 200 and erased.json()["erased_by"] == "admin@default.example.org"
    again = client.post(path, json={"reason": "request"}, headers=admin)
    assert again.status_code == 422 and "keeps no input" in again.json()["detail"]
    assert people.verify()["ok"] is True


def test_the_cli_erases(
    tmp_path: Path,
    triage_agent: Agent,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    encrypt_mode(monkeypatch)
    db = tmp_path / "a.db"
    decided = Decision(triage_agent, store=AuditStore(db, phi=policy("encrypt")))(message(SECRET))
    erase = ["phi", "erase", "--db", str(db), "--decision", decided.id, "--reason", "request"]
    assert main([*erase, "--by", "a person"]) == 1  # an identifier, as for notes
    assert main([*erase, "--by", "dpo@example.org"]) == 0
    assert f"decision {decided.id}: its input erased" in capsys.readouterr().out
    assert AuditStore(db, phi=policy("encrypt")).verify()["ok"] is True


# -- retention -------------------------------------------------------------------------------


def test_retention_keeps_30_days_unless_told_and_never_0_from_a_setting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert retention_days() == 30
    monkeypatch.setenv("MENDARI_RETENTION_DAYS", "90")
    assert retention_days() == 90
    for typo in ("0", "-1", "30d", "1.5", "36501", "1000000"):
        monkeypatch.setenv("MENDARI_RETENTION_DAYS", typo)
        with pytest.raises(MendariError, match="1 to 36500"):
            retention_days()


def test_purging_everything_is_asked_for_on_the_command_line(
    tmp_path: Path,
    triage_agent: Agent,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    encrypt_mode(monkeypatch)
    db = tmp_path / "a.db"
    store = AuditStore(db, phi=policy("encrypt"))
    urgent = Decision(triage_agent, store=store)(message(URGENT))
    store.resolve_review(urgent.id, final_label="nurse", reviewer="rn-1", note=SECRET)
    purge = ["phi", "purge", "--db", str(db)]
    monkeypatch.setenv("MENDARI_RETENTION_DAYS", "0")
    assert main(purge) == 1  # a setting never purges everything
    monkeypatch.delenv("MENDARI_RETENTION_DAYS")
    assert main(purge) == 0  # 30 days: today's input stays
    assert "0 stored input(s) deleted and 0 note(s) erased, older than 30 days" in (
        capsys.readouterr().out
    )
    assert main([*purge, "--days", "0"]) == 1
    assert "add --yes" in capsys.readouterr().err
    assert main([*purge, "--days", "-1", "--yes"]) == 1
    assert main([*purge, "--days", "1000000"]) == 1  # a date that far back does not exist
    assert main([*purge, "--days", "0", "--yes"]) == 0
    assert "1 stored input(s) deleted and 1 note(s) erased" in capsys.readouterr().out
    assert AuditStore(db, phi=policy("encrypt")).verify(notes=True)["ok"] is True


def test_retention_purges_in_batches_and_chains_a_summary(
    db_target: str, triage_agent: Agent, monkeypatch: pytest.MonkeyPatch
) -> None:
    set_in_store(monkeypatch, "PURGE_BATCH", 2)
    store = AuditStore(db_target, phi=policy("encrypt"))
    assert store.last_purge() is None
    decide = Decision(triage_agent, store=store)
    for n in range(5):
        urgent = decide(message(f"{URGENT} ({n})"))
        store.resolve_review(urgent.id, final_label="nurse", reviewer="rn-1", note=SECRET)
    with store._db.session(exclusive=True) as db:
        db.all("UPDATE decision_inputs SET created_at = '2020-01-01T00:00:00+00:00'")
        db.all("UPDATE notes SET created_at = '2020-01-01T00:00:00+00:00'")
    summary = store.purge(30, source="command")
    assert summary == {"retention_days": 30, "inputs": 5, "notes": 5, "source": "command"}
    last = store.last_purge()
    assert last is not None and {k: last[k] for k in summary} == summary and last["at"]
    assert store.purge(30, source="schedule")["inputs"] == 0  # nothing left; still recorded
    assert store.last_purge()["source"] == "schedule"  # type: ignore[index]
    assert store.verify(notes=True)["ok"] is True
    store.close()


def test_retention_purges_the_idempotency_keys_past_their_day(
    db_target: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ADR-0037, section 2, point 8: a key lives a day; the purge deletes those past it, in
    batches, and counts them in its summary; a key still in its day stays."""
    from mendari.core import idempotency
    from mendari.core.idempotency import KeyScope

    monkeypatch.setattr(idempotency, "PURGE_BATCH", 2)
    store = AuditStore(db_target, phi=policy("encrypt"))
    scope = KeyScope("default", "user:synthetic")
    for n, ttl in enumerate([-1.0] * 5 + [3600.0]):
        store.idempotency.reserve(
            scope,
            f"{n:064x}",
            fingerprint="f" * 64,
            route="POST /api/test",
            result_kind="decision",
            ids=(f"id-{n}",),
            lease_s=1.0,
            ttl_s=ttl,
        )
    summary = store.purge(30, source="command")
    assert summary["idempotency_keys"] == 5
    assert store.idempotency.look_up(scope, f"{5:064x}") is not None
    assert "idempotency_keys" not in store.purge(30, source="command")
    store.close()


def cron_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, secret: str | None = CRON
) -> TestClient:
    encrypt_mode(monkeypatch)
    sign_in_env(monkeypatch)
    if secret is not None:
        monkeypatch.setenv("CRON_SECRET", secret)
    return TestClient(create_app(db_path=tmp_path / "a.db"), base_url="https://mendari.test")


def test_the_scheduled_purge_runs_with_the_cron_secret_only(
    tmp_path: Path, triage_agent: Agent, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = cron_client(tmp_path, monkeypatch)
    store = AuditStore(tmp_path / "a.db", phi=policy("encrypt"))
    old = Decision(triage_agent, store=store)(message(SECRET))
    with store._db.session(exclusive=True) as db:
        db.all("UPDATE decision_inputs SET created_at = '2020-01-01T00:00:00+00:00'")
    new = Decision(triage_agent, store=store)(message(SECRET))
    route = "/api/internal/retention"
    assert client.get(route).status_code == 401  # no session, no secret
    wrong = {"authorization": "Bearer " + CRON[:-1] + "x"}
    assert client.get(route, headers=wrong).status_code == 401
    admin = signed_in(store, role="admin")
    assert client.get(route, headers=admin).status_code == 401  # a session is not the secret
    ran = client.get(route, headers={"authorization": f"Bearer {CRON}"})
    assert ran.status_code == 200
    assert ran.json() == {
        "retention_days": 30,
        "inputs": 1,
        "notes": 0,
        "source": "schedule",
        "store_files": 0,  # the agent store's files no version names (ADR-0038, point 6)
        "wal": "truncated",  # SQLite: the log folded in and cut, no reader in the way
    }
    purged, kept = store.get(old.id, reader="Nurse Kim"), store.get(new.id, reader="Nurse Kim")
    assert purged is not None and purged["record"]["input"] is None
    assert kept is not None and kept["record"]["input"] is not None
    assert store.verify()["ok"] is True
    health = client.get("/api/health", headers=admin).json()
    assert (health["retention_days"], health["retention_scheduled"]) == (30, True)
    assert health["last_purge"]["source"] == "schedule" and health["last_purge"]["inputs"] == 1
    assert "last_purge" not in client.get("/api/health").json()  # signed out: trimmed


def test_a_scheduled_purge_whose_store_files_fail_keeps_its_purge_and_says_so(
    tmp_path: Path, triage_agent: Agent, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The purge of the agent store's unnamed files runs after the kept inputs' purge has
    committed, and fails apart from it: the answer is that purge's summary with `store_files`
    `"failed"`, the run is recorded `partial` (`store_files`), never as a failed retention, and
    the purge's summary is chained."""
    client = cron_client(tmp_path, monkeypatch)
    store = AuditStore(tmp_path / "a.db", phi=policy("encrypt"))
    Decision(triage_agent, store=store)(message(SECRET))
    with store._db.session(exclusive=True) as db:
        db.all("UPDATE decision_inputs SET created_at = '2020-01-01T00:00:00+00:00'")

    def busy(self: AgentStore, **_: Any) -> int:
        raise StoreBusy("row")

    monkeypatch.setattr(AgentStore, "purge", busy)
    ran = client.get("/api/internal/retention", headers={"authorization": f"Bearer {CRON}"})
    assert ran.status_code == 200
    assert ran.json()["inputs"] == 1 and ran.json()["store_files"] == "failed"
    run = store.runs()["retention"]
    assert (run["outcome"], run["detail"]) == ("partial", "store_files")
    with store._db.session(exclusive=False) as db:
        chained = db.all("SELECT event FROM audit_events WHERE event = 'retention.purged'")
    assert len(chained) == 1
    assert store.verify()["ok"] is True


SWEEPS = {
    "later_notes": (AuditStore, "erase_later_notes"),
    "erased_datasets": (AgentStore, "erase_datasets"),
    "invitation_addresses": (AuditStore, "erase_invitation_addresses"),
    "store_uploads": (AgentStore, "purge_uploads"),
    "idle_jobs": (AgentStore, "end_idle_jobs"),
    "expired_access": (AuditStore, "purge_access"),
}
SAID = {
    "later_notes": "later note cleanup failed",
    "erased_datasets": "improvement dataset cleanup failed",
    "invitation_addresses": "invitation address cleanup failed",
    "store_uploads": "temporary upload cleanup failed",
    "idle_jobs": "idle evaluation job cleanup failed",
    "expired_access": "expired sign-in and token cleanup failed",
}


@pytest.mark.parametrize("failing", [*([name] for name in SWEEPS), list(SWEEPS)])
def test_manual_retention_reports_a_failed_sweep_without_its_contents(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    failing: list[str],
) -> None:
    """Each sweep runs whatever became of the other, and the failure names what failed."""
    encrypt_mode(monkeypatch)
    target = str(tmp_path / "quiet.db")
    with AuditStore(target, phi=policy("encrypt")):
        pass
    ran = []

    def sweep(name: str) -> Any:
        def run(self: Any, *_: Any) -> int:
            ran.append(name)
            if name in failing:
                raise StoreBusy("row", SECRET)
            return 2

        return run

    for name, (owner, method) in SWEEPS.items():
        monkeypatch.setattr(owner, method, sweep(name))
    assert main(["phi", "purge", "--db", target]) == 1
    said = capsys.readouterr()
    assert sorted(ran) == sorted(SWEEPS)
    assert {name for name in SWEEPS if SAID[name] in said.err} == set(failing)
    assert ("2 note(s) erased, written about" in said.out) is ("later_notes" not in failing)
    assert ("2 improvement dataset(s) erased" in said.out) is ("erased_datasets" not in failing)
    assert ("2 invitation address(es) erased" in said.out) is (
        "invitation_addresses" not in failing
    )
    assert ("2 temporary upload(s) removed" in said.out) is ("store_uploads" not in failing)
    assert ("2 evaluation job(s) failed, unfinished 30 days" in said.out) is (
        "idle_jobs" not in failing
    )
    assert ("2 expired sign-in or token row(s) removed" in said.out) is (
        "expired_access" not in failing
    )
    assert "retention completed" in said.err and "Nothing was changed" not in said.err
    assert SECRET not in said.out + said.err
    with AuditStore(target, phi=policy("encrypt")) as store:
        assert store.last_purge() and store.verify()["ok"]


@pytest.mark.parametrize("failing", list(SWEEPS))
@pytest.mark.parametrize("files_failed", [False, True])
def test_a_failed_sweep_preserves_the_completed_retention_summary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    files_failed: bool,
    failing: str,
) -> None:
    client = cron_client(tmp_path, monkeypatch)

    def busy(self: Any, *_: Any, **__: Any) -> int:
        raise StoreBusy("row")

    with monkeypatch.context() as patch:
        patch.setattr(*SWEEPS[failing], busy)
        if files_failed:
            patch.setattr(AgentStore, "purge", busy)
        response = client.get(
            "/api/internal/retention", headers={"authorization": f"Bearer {CRON}"}
        )
    assert response.status_code == 200 and response.json()[failing] == "failed"
    assert not (set(SWEEPS) - {failing}) & set(response.json())
    assert response.json()["store_files"] == ("failed" if files_failed else 0)
    with AuditStore(tmp_path / "a.db", phi=policy("encrypt")) as store:
        run = store.runs()["retention"]
        assert run["outcome"] == "partial"
        assert run["detail"] == (f"store_files:{failing}" if files_failed else failing)
        assert store.last_purge() and store.verify()["ok"]


def test_a_scheduled_retention_counts_the_idle_jobs_it_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The jobs the idle sweep failed are counted in the answer, apart from the uploads, and
    neither figure is chained."""
    client = cron_client(tmp_path, monkeypatch)
    monkeypatch.setattr(AgentStore, "end_idle_jobs", lambda self: 2)
    ran = client.get("/api/internal/retention", headers={"authorization": f"Bearer {CRON}"})
    assert ran.status_code == 200 and ran.json()["idle_jobs"] == 2
    assert "store_uploads" not in ran.json()
    with AuditStore(tmp_path / "a.db", phi=policy("encrypt")) as store:
        assert store.runs()["retention"]["outcome"] == "ok"
        summary = store.last_purge()
        assert summary and "idle_jobs" not in summary


def test_a_scheduled_purge_cut_in_its_sweeps_is_already_chained_and_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The host ends a call at its limit with no exception to catch. What is already kept as
    the first sweep starts is what such a cut leaves: the summary, and a `partial` run."""
    client = cron_client(tmp_path, monkeypatch)
    found: list[Any] = []

    def seen(self: AgentStore, **_: Any) -> int:
        with AuditStore(tmp_path / "a.db", phi=policy("encrypt")) as store:
            run = store.runs()["retention"]
            found.append((run["outcome"], run["detail"], store.last_purge() is not None))
        return 0

    monkeypatch.setattr(AgentStore, "purge", seen)
    auth = {"authorization": f"Bearer {CRON}"}
    assert client.get("/api/internal/retention", headers=auth).status_code == 200
    assert found == [("partial", "cleanup", True)]
    with AuditStore(tmp_path / "a.db", phi=policy("encrypt")) as store:
        run = store.runs()["retention"]
        assert (run["outcome"], run["detail"]) == ("ok", None)


@pytest.mark.parametrize("via", ["command", "schedule"])
@pytest.mark.parametrize("held", [False, True])
def test_retention_removes_expired_access_rows_whoever_holds_one(
    db_target: str,
    triage_agent: Agent,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    via: str,
    held: bool,
) -> None:
    """A held session or token row used to fail the run after its inputs were gone and before
    its summary was chained."""
    if held and not db_target.startswith("postgres"):
        pytest.skip("Postgres row locks")
    encrypt_mode(monkeypatch)
    sign_in_env(monkeypatch)
    monkeypatch.setenv("CRON_SECRET", CRON)
    rows = Insert(
        "smart_sessions",
        ("key_sha256", "kind", "expires_at", "data"),
        tuple((f"{n:064x}", "user", n, "{}") for n in (1, 2, 3)),
    )
    with AuditStore(db_target, phi=policy("encrypt")) as store:
        Decision(triage_agent, store=store)(message(SECRET))
        upload = AgentStore(store).begin_upload("org-a", by="user:a", size=3, sha256="a" * 64)
        assert upload["upload"]
        with store._db.session(exclusive=True) as db:
            for table in ("decision_inputs", "store_uploads"):
                db.all(f"UPDATE {table} SET created_at = '2020-01-01T00:00:00+00:00'")
        with store._db.unchained() as db:
            db.commit_with([rows], "")
        with psycopg.connect(db_target) if held else nullcontext() as owner:
            if owner is not None:
                owner.execute("SELECT 1 FROM smart_sessions WHERE expires_at = 1 FOR UPDATE")
            if via == "command":
                assert main(["phi", "purge", "--db", db_target]) == 0
                assert f"{3 - held} expired sign-in or token row(s)" in capsys.readouterr().out
            else:
                app = create_app(db_path=db_target)
                with TestClient(app, base_url="https://mendari.test") as client:
                    ran = client.get(
                        "/api/internal/retention", headers={"authorization": f"Bearer {CRON}"}
                    )
                assert ran.status_code == 200 and ran.json()["expired_access"] == 3 - held
                assert store.runs()["retention"]["outcome"] == "ok"
        summary = store.last_purge()
        assert summary and (summary["inputs"], summary["source"]) == (1, via)
        assert "expired_access" not in summary  # the chain holds no figure of these rows
        with store._db.snapshot() as db:
            assert len(db.all("SELECT 1 AS n FROM smart_sessions")) == held
            for table in ("decision_inputs", "store_uploads"):
                assert not db.all(f"SELECT 1 AS n FROM {table}")
        assert store.verify()["ok"]


def test_without_a_cron_secret_there_is_no_scheduled_purge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    client = cron_client(tmp_path, monkeypatch, secret=None)
    assert client.get("/api/internal/retention").status_code == 404
    assert (
        client.get("/api/internal/retention", headers={"authorization": "Bearer "}).status_code
        == 404
    )
    for wrong in ("short", f" {CRON}", f"{CRON}\n"):  # Vercel sends it as stored
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="mendari.phi"):
            client = cron_client(tmp_path, monkeypatch, secret=wrong)  # it still starts
        assert "CRON_SECRET is not used" in caplog.text
        assert client.get("/api/internal/retention").status_code == 404  # the purge is off
        admin = signed_in(AuditStore(tmp_path / "a.db", phi=policy("encrypt")), role="admin")
        assert client.get("/api/health", headers=admin).json()["retention_scheduled"] is False


def test_vercel_schedules_the_purge_the_monitor_and_the_checkpoint_daily(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The hosted schedule (LP-21n): each job once a day in an hour of its own, the purge two
    hours before the checkpoint, so the day's signed head covers what the purge chained even
    when a run starts late in its hour. The monitor is called three times, ten minutes apart
    (ADR-0028): each run goes on where the last stopped, a finished day does nothing, and each
    entry is once a day, as a plan that runs a job once a day takes it. Each is a route of the
    server's that runs with Vercel Cron's secret and refuses a request without it."""
    crons = list(json.loads((ROOT / "vercel.json").read_text())["schedules"].values())
    assert all(cron["requestMethod"] == "GET" for cron in crons)
    assert [(cron["path"], cron["schedule"]) for cron in crons] == [
        ("/api/internal/retention", "0 8 * * *"),
        ("/api/internal/monitor", "0 9 * * *"),
        ("/api/internal/monitor", "10 9 * * *"),
        ("/api/internal/monitor", "20 9 * * *"),
        ("/api/internal/checkpoint", "0 10 * * *"),
        ("/api/internal/log", "*/30 * * * *"),
    ]
    paths = {getattr(route, "path", "") for route in create_app(db_path=tmp_path / "b.db").routes}
    client = cron_client(tmp_path, monkeypatch)
    for cron in crons:
        assert cron["path"] in paths
        assert client.get(cron["path"]).status_code == 401  # without the secret: refused
        ran = client.get(cron["path"], headers={"authorization": f"Bearer {CRON}"})
        assert ran.status_code == 200  # with it: runs (a route the guard refused would not)
