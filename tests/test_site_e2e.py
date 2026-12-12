# SPDX-License-Identifier: Apache-2.0
"""The one-machine install, run for real with Docker, end to end (`deploy/site`):

    MENDARI_SITE_E2E=1 uv run pytest tests/test_site_e2e.py -n0 -p no:cacheprovider

Skipped unless asked for: it builds the engine's image from this copy of the repository and
runs the whole stack, which takes a few minutes and needs Docker with Compose. It uses a copy
of the template in a temporary folder, a Compose project name, a subnet and ports of its own
(never a real install's), a stand-in identity provider on the stack's own network, and
synthetic people; it removes its containers, network and volumes when it ends.

What it does, in order:

1. `./mendari-site install --answers ... --source <this repository>`: every secret generated,
   the settings checked as the server reads them, the database brought up to date, everything
   started and healthy behind the TLS front.
2. The front: https answers, plain http only redirects, another host name is not served, the
   scheduled jobs' routes are not reachable from outside, and no query string is logged.
3. The daily jobs ran: retention, the checkpoint, the drift check, the log's export and a
   backup.
4. A real sign-in through the identity provider: someone else belongs nowhere; the
   administrator the install named becomes the operator, and the System checks answer.
5. Installing again changes nothing: the settings file is the same, byte for byte.
   Then what adopting an agent needs, as installed: the organization's agent store answers,
   the System view says how to name a registry, and the administrator, as the deployment's
   operator, allows one agent's service at a public address the deployment's list does not
   name, and never an address inside.
6. A backup, more decisions, then a restore: the restored audit trail verifies with the head
   it had at the backup, all automation is held, and the hold is lifted from the command line.
   Before the restore, the jobs' export of the log (`backups/log/`) verifies on a copy with no
   database, by both verifiers; after it, the export of the old log is kept apart and the log
   under its new name exported anew.
7. Fail closed: with a secret missing from the settings, `start` refuses and what was serving
   still serves.
8. An upgrade to a new build of the image, at the same mark: asked first whether the database
   needs migrating (it does not), the audit trail verified read-only and checked for forks by
   the new version, a backup, the new version recorded and started in place of the one running,
   which is never stopped before; then a rollback to the image before, which first asks that
   image whether it opens the database.

A second test crosses a mark (ADR-0028): the released 0.2.0 (`mendari-engine/1`), pulled by
digest, then an upgrade to a build of this copy (`/5`), which stops what runs, backs up and
migrates, and opens the log under a name drawn for it. Then what going back takes: `rollback`
refuses and names that backup, resuming an interrupted upgrade preserves it, the daily
prune keeps it past its days, `rollback --restore` asks first and, answered, brings back 0.2.0
with that backup's data and takes the log's name out of .env (the restored database holds no
log). A second upgrade opens the log under a new name. A different backup is refused
before a rollback changes anything. An ordinary restore to a copy 0.2.0 cannot hold
is refused while that copy is still staged.
"""

from __future__ import annotations

import base64
import json
import os
import random
import re
import shutil
import socket
import stat
import subprocess
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from mendari import install
from mendari.server.origin import OWN_REQUEST
from tests.conftest import ROOT

pytestmark = [
    pytest.mark.skipif(
        os.environ.get("MENDARI_SITE_E2E") != "1",
        reason="runs the one-machine install with Docker: set MENDARI_SITE_E2E=1 to run it",
    ),
    pytest.mark.skipif(shutil.which("docker") is None, reason="Docker is not installed"),
]

SITE = ROOT / "deploy" / "site"
# The stand-in identity provider: a real OpenID Connect server with a scriptable sign-in form,
# the one CI's pilot check uses, by the same digest.
IDP_IMAGE = (
    "ghcr.io/navikt/mock-oauth2-server:6.0.4"
    "@sha256:47374fe063995d9b6d39ebb6ea21eb5f765025bf0aa08b61b08b439eb91adaf0"
)
IDP_NAME = "http://idp:8080"  # as the engine reaches it, and as its tokens name their issuer
ADA = ("ada", "ada@stmarys.example", "Ada L.")
BO = ("bo", "bo@stmarys.example", "Bo K.")
CLIENT_SECRET = "zq-e2e-client-secret"
DEMO = "mendari/portal-message-agent"
# The release before ADR-0028's migration (`mendari-engine/1`), as published: what an upgrade
# across that mark leaves, and what going back across it restores.
RELEASED = (
    "ghcr.io/mendari-hq/mendari-engine:v0.2.0"
    "@sha256:8e6168d9d982fc367f549dbf549fabd50a5356eb1a214ce1f0b84aca00fb403d"
)


def free_port() -> int:
    """A port nothing listens on, on any address of this machine, IPv4 or IPv6: Docker publishes
    on both. Chosen below the range the system hands out by itself, where another process (a
    test server of someone else's run) could take it a moment later."""
    for _ in range(200):
        port = random.randint(20000, 29999)
        try:
            for family, every_address in ((socket.AF_INET, "0.0.0.0"), (socket.AF_INET6, "::")):
                with socket.socket(family) as sock:
                    sock.bind((every_address, port))
        except OSError:
            continue
        return port
    raise AssertionError("no free port between 20000 and 29999")


class Install:
    """A copy of the template in a folder of its own, driven through its script."""

    def __init__(self, folder: Path):
        self.folder = folder / "site"
        shutil.copytree(SITE, self.folder, ignore=shutil.ignore_patterns(".env", "tls", "backups"))
        self.project = f"mendari-e2e-{os.getpid()}"
        self.https, self.http, self.idp_port = free_port(), free_port(), free_port()
        self.base = f"https://localhost:{self.https}"
        self.environment = {
            **os.environ,
            "COMPOSE_PROJECT_NAME": self.project,
            # A subnet of its own: a real install on this machine keeps the template's.
            "SITE_SUBNET": "172.31.88.0/24",
            "SITE_PROXY_ADDRESS": "172.31.88.10",
        }
        self.clients: list[httpx.Client] = []
        self.answers = folder / "answers"
        self.answers.write_text(
            f"PUBLIC_URL={self.base}\n"
            f"HTTP_PORT={self.http}\n"
            f"OIDC_ISSUER={IDP_NAME}/e2e\n"
            "OIDC_CLIENT_ID=mendari\n"
            f"OIDC_CLIENT_SECRET={CLIENT_SECRET}\n"
            f"ADMIN_EMAIL={ADA[1]}\n"
            'ORGANIZATION="St Mary\'s Hospital"\n'
            "PATIENT_DATA=yes\n"
            "SELF_SIGNED=yes\n"
            "TIMEZONE=Europe/Paris\n"
        )

    def run(
        self, *command: str, timeout: int = 900, answer: str = ""
    ) -> subprocess.CompletedProcess[str]:
        """The script, its standard input `answer` (what a person or a script types)."""
        return subprocess.run(
            ["sh", str(self.folder / "mendari-site"), *command],
            env=self.environment,
            capture_output=True,
            text=True,
            input=answer,
            timeout=timeout,
            check=False,
        )

    def serves(self) -> bool:
        with httpx.Client(verify=False, timeout=10) as web:
            try:
                return web.get(f"{self.base}/api/health").status_code == 200
            except httpx.HTTPError:
                return False

    def engine_image(self) -> str:
        running = self.docker(
            "inspect", "--format", "{{.Config.Image}}", f"{self.project}-engine-1"
        )
        return running.stdout.strip()

    def backups(self) -> list[str]:
        return sorted(path.name for path in self.folder.glob("backups/mendari-*.dump"))

    def note(self) -> dict[str, str]:
        return install.parse((self.folder / "backups" / ".upgrade").read_text())

    def docker(self, *command: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["docker", *command], env=self.environment, capture_output=True, text=True, check=False
        )

    def settings(self) -> str:
        return (self.folder / ".env").read_text()

    def remove(self) -> None:
        for client in self.clients:
            client.close()
        self.docker("rm", "-f", f"{self.project}-idp")
        self.docker(
            "compose",
            "--project-directory",
            str(self.folder),
            "-f",
            str(self.folder / "docker-compose.yml"),
            "down",
            "--volumes",
            "--remove-orphans",
        )

    def start_identity_provider(self) -> None:
        started = self.docker(
            "run",
            "-d",
            "--name",
            f"{self.project}-idp",
            "--network",
            f"{self.project}_default",
            "--network-alias",
            "idp",
            "-p",
            f"127.0.0.1:{self.idp_port}:8080",
            "-e",
            'JSON_CONFIG={"interactiveLogin": true}',
            IDP_IMAGE,
        )
        assert started.returncode == 0, started.stderr
        here = f"http://127.0.0.1:{self.idp_port}"
        for _ in range(60):
            try:
                found = httpx.get(
                    f"{here}/e2e/.well-known/openid-configuration", headers={"Host": "idp:8080"}
                )
                if found.status_code == 200:
                    return
            except httpx.HTTPError:
                pass
            time.sleep(1)
        raise AssertionError("the stand-in identity provider did not start")

    def sign_in(self, person: tuple[str, str, str]) -> httpx.Client:
        """The browser's part of the OpenID Connect flow, through the TLS front: the engine's
        `/auth/login`, the provider's form, the engine's callback."""
        subject, email, name = person
        own = {OWN_REQUEST: "1"}  # as each request of the console says it is the console's
        http = httpx.Client(base_url=self.base, verify=False, headers=own, timeout=60)
        self.clients.append(http)  # closed with the install
        started = http.get("/auth/login")
        assert started.status_code in (302, 307), started.text[:200]
        authorize = started.headers["location"]
        assert authorize.startswith(f"{IDP_NAME}/e2e/authorize?"), authorize[:120]
        claims = {"sub": subject, "name": name, "email": email, "email_verified": True}
        signed = httpx.post(
            authorize.replace(IDP_NAME, f"http://127.0.0.1:{self.idp_port}", 1),
            headers={"Host": "idp:8080"},
            data={"username": subject, "claims": json.dumps(claims)},
            timeout=60,
        )
        assert signed.status_code in (302, 303), signed.text[:300]
        callback = signed.headers["location"]
        assert callback.startswith(f"{self.base}/auth/callback?"), callback[:120]
        done = http.get(callback)
        assert done.status_code in (302, 307), done.text[:300]
        return http


@pytest.fixture
def site(tmp_path: Path) -> Iterator[Install]:
    made = Install(tmp_path)
    try:
        yield made
    finally:
        made.remove()


def head(output: str) -> dict[str, Any]:
    """The audit trail's verification as `mendari audit verify` prints it."""
    found = re.search(r"\{\s*\"ok\".*?\}", output, re.S)
    assert found is not None, output
    verified: dict[str, Any] = json.loads(found.group(0))
    return verified


def test_the_one_machine_install_end_to_end(site: Install) -> None:
    # 1. One command.
    installed = site.run("install", "--answers", str(site.answers), "--source", str(ROOT))
    assert installed.returncode == 0, installed.stdout[-3000:] + installed.stderr[-3000:]
    settings = site.settings()
    values = install.parse(settings)
    assert stat.S_IMODE((site.folder / ".env").stat().st_mode) == 0o600
    assert values["MENDARI_IMAGE"].startswith("mendari-engine:site-")
    assert (values["MENDARI_ACCOUNTS"], values["MENDARI_OPERATOR_ORG"]) == (
        "memberships",
        "default",
    )
    told = installed.stdout + installed.stderr
    assert f"Mendari is set up in {site.folder}" in told and "Mendari is up." in told
    assert "Generated now, and never again: POSTGRES_PASSWORD" in told
    secrets = [values[name] for name in install.GENERATED] + [CLIENT_SECRET]
    assert not [secret for secret in secrets if secret in told]  # never printed
    assert (site.folder / "tls" / "SELF-SIGNED.txt").exists()

    # 2. The front.
    with httpx.Client(verify=False, timeout=30) as web:
        health = web.get(f"{site.base}/api/health")
        assert health.status_code == 200 and health.json()["sign_in"] is True
        signed_out = web.get(f"{site.base}/")
        assert signed_out.status_code == 302
        assert signed_out.headers["location"] == "/auth/login?next=/"  # to sign-in, here
        plain = web.get(f"http://localhost:{site.http}/api/health?x=zq-query")
        assert plain.status_code == 308
        assert plain.headers["location"] == f"{site.base}/api/health?x=zq-query"
        other = web.get(f"{site.base}/", headers={"Host": "other.example"})
        assert other.status_code == 421  # not this deployment's name
        jobs = {"Authorization": f"Bearer {values['CRON_SECRET']}"}
        assert web.get(f"{site.base}/api/internal/checkpoint", headers=jobs).status_code == 404
        web.get(f"{site.base}/auth/callback?code=zq-code&state=zq-state")
    logged = site.docker("logs", f"{site.project}-proxy-1")
    front = logged.stdout + logged.stderr
    assert '"GET /auth/callback" 400' in front and "zq-" not in front  # the path alone

    # 3. The daily jobs ran once the engine was up.
    status = site.folder / "backups" / ".jobs-status"
    for _ in range(90):
        if status.exists():
            break
        time.sleep(2)
    assert status.read_text().strip() == "ok", site.run("logs", "jobs").stdout[-4000:]
    (backup,) = sorted(site.folder.glob("backups/mendari-*.dump"))
    assert stat.S_IMODE(backup.stat().st_mode) == 0o600
    ran = site.run("logs", "jobs").stdout
    for job in ("retention:", "checkpoint: the audit trail verifies", "monitor:", "backup:"):
        assert job in ran, job
    shown = site.run("status").stdout
    assert "Readiness: ready" in shown and "Daily jobs: the last run passed" in shown

    # 4. A real sign-in.
    site.start_identity_provider()
    stranger = site.sign_in(BO)
    assert stranger.get("/api/auth/me").json()["principal"]["org"] is None
    assert stranger.get("/api/system/checks").status_code == 403
    operator = site.sign_in(ADA)
    me = operator.get("/api/auth/me").json()["principal"]
    assert (me["org"], me["roles"]) == ("default", ["admin"]) and "operate" in me["permissions"]
    checks = operator.get("/api/system/checks")
    assert checks.status_code == 200
    states = {check["key"]: check["state"] for check in checks.json()["checks"]}
    in_order = ("sign_in", "public_address", "client_address", "patient_data", "sealing_key")
    for key in (*in_order, "database", "checkpoint_signing", "scheduled_jobs", "backup", "limits"):
        assert states[key] == "ok", (key, states[key])
    assert states["operators"] == "attention"  # one administrator so far
    assert checks.json()["setup"] == {"fresh": True, "finished": False}
    assert not [secret for secret in secrets if secret in checks.text]
    assert operator.get("/api/audit/verify").json()["ok"] is True  # the deployment's own view
    # The first-administrator setting gave what it had to give: the same address under
    # another subject gets nothing.
    again = site.sign_in(("ada-again", ADA[1], "Someone else"))
    assert again.get("/api/auth/me").json()["principal"]["org"] is None

    # 5. Installing again changes nothing.
    second = site.run("install", "--answers", str(site.answers))
    assert second.returncode == 0, second.stdout[-3000:] + second.stderr[-3000:]
    assert "No secret was generated" in second.stdout
    assert site.settings() == settings

    # 5b. Adopting an agent needs no file after the install: the organization's agent store is
    # on, the System view says how to name a registry (none was given here: the stack has no
    # way out), and the administrator, as the deployment's operator, allows one agent's service
    # at a public address the deployment's list does not name. Never an address inside.
    adopting = site.sign_in(ADA)
    adopting.post("/api/notice/acknowledge")
    assert (values["MENDARI_AGENT_STORE"], values["MENDARI_REGISTRY_URL"]) == ("on", "")
    assert adopting.get("/api/hub").json() == {
        "registry": None,
        "add": {"available": False, "reason": "no_registry"},
    }
    [registry] = [
        check
        for check in adopting.get("/api/system/checks").json()["checks"]
        if check["key"] == "registry"
    ]
    assert registry["state"] == "not_set" and "./mendari-site install" in registry["action"]
    [mine] = [member for member in adopting.get("/api/auth/members").json() if member["you"]]
    given = adopting.put(
        f"/api/auth/members/{mine['id']}/roles", json={"roles": ["admin", "agent_author"]}
    )
    assert given.status_code == 200, given.text
    stored = adopting.get("/api/store/agents")
    assert stored.status_code == 200 and stored.json() == []  # the store answers its author
    connection = f"/api/connections/{DEMO}"
    as_installed = adopting.get(connection).json()
    assert as_installed["allowed_origins"] == [] and as_installed["may_allow_origin"] is True
    public = {"endpoint": "https://1.1.1.1/decide"}  # an address by its number: nothing is called
    assert adopting.put(connection, json=public).status_code == 422
    for inside in ("https://10.0.0.5/decide", "https://172.31.88.10/decide", "https://postgres/x"):
        kept_out = adopting.put(connection, json={"endpoint": inside, "allow_origin": True})
        assert kept_out.status_code == 422, (inside, kept_out.text)
    allowed = adopting.put(connection, json={**public, "allow_origin": True})
    assert allowed.status_code == 200, allowed.text
    assert allowed.json()["connection"]["origin_allowed_by"] == ADA[1]
    recorded = [item["event"] for item in adopting.get("/api/audit/administrative").json()["items"]]
    assert "agent_connection.origin_allowed" in recorded and "agent_connection.set" in recorded
    assert adopting.delete(connection).status_code == 204  # the demo agent answers as before

    # 6. Backup, then restore: the same audit trail head.
    operator = site.sign_in(ADA)
    operator.post("/api/notice/acknowledge")
    for n in range(3):
        body = {"message": {"body": f"Can I get a refill of my usual prescription? ({n})"}}
        assert operator.post(f"/api/agents/{DEMO}/decide", json=body).status_code == 200
    assert site.run("backup").returncode == 0
    newest = sorted(site.folder.glob("backups/mendari-*.dump"))[-1]
    at_backup = head(site.run("verify").stdout)
    assert at_backup["ok"] is True and at_backup["events"] > 0
    for n in range(2):
        body = {"message": {"body": f"I would like to book a visit next week. ({n})"}}
        assert operator.post(f"/api/agents/{DEMO}/decide", json=body).status_code == 200
    later = head(site.run("verify").stdout)
    assert later["events"] > at_backup["events"] and later["head"] != at_backup["head"]
    named_before = install.parse(site.settings())["MENDARI_LOG_ORIGIN"]
    # The log's export (ADR-0039, point 6): the jobs write backups/log every minute; asked now,
    # it holds a head over every decision, and verifies on a copy with no database.
    exported = exported_log(site)
    assert exported.leaves > later["events"] - at_backup["events"]
    restored = site.run("restore", f"backups/{newest.name}", "--yes")
    assert restored.returncode == 0, restored.stdout[-3000:] + restored.stderr[-3000:]
    # A new log of a new name, recorded in .env: the engines sign it, and only it (ADR-0039).
    # The following missing-key trial must restore the settings of the
    # recovered database. Reusing the original file brings back a retired
    # origin and the upgrade correctly refuses to change that binding.
    settings = site.settings()
    restored_values = install.parse(settings)
    named_now = restored_values["MENDARI_LOG_ORIGIN"]
    assert named_now != named_before and f"MENDARI_LOG_ORIGIN={named_now}" in restored.stdout
    assert restored_values == {**values, "MENDARI_LOG_ORIGIN": named_now}
    values = restored_values
    assert head(restored.stdout) == at_backup  # the trail as it was at the backup, verified
    assert "kept as mendari_before_" in restored.stdout
    holds = json.loads(site.run("holds").stdout)
    (hold,) = [h for h in holds if h["reason"] == "restored from a backup"]
    assert hold["org"] is None  # every organization, until someone lifts it
    assert site.run("lift", hold["id"]).returncode == 0
    assert json.loads(site.run("holds").stdout) == []
    kept = re.search(r"mendari_before_\d+", restored.stdout)
    assert kept is not None and site.run("forget", kept.group(0)).returncode == 0
    # The restored database's log has a new name: the export of the old one is kept apart, as it
    # was, and the new log exported anew.
    exported_log(site)
    (apart,) = sorted(site.folder.glob("backups/log-before-*"))
    assert (apart / "checkpoint").read_text().startswith(named_before + "\n")
    assert (site.folder / "backups" / "log" / "checkpoint").read_text().startswith(named_now + "\n")
    with httpx.Client(verify=False, timeout=30) as web:
        assert web.get(f"{site.base}/api/health").status_code == 200
    operator = site.sign_in(ADA)  # everyone signs in again
    assert operator.get("/api/system/checks").status_code == 200
    # The emergency stop, from the machine: it works with the engine stopped, and the engine
    # that starts afterwards holds every decision for a person.
    assert site.run("stop").returncode == 0
    with pytest.raises(httpx.HTTPError), httpx.Client(verify=False, timeout=5) as web:
        web.get(f"{site.base}/api/health")
    held = site.run("hold", "a drill; it's only a test")
    assert held.returncode == 0, held.stdout + held.stderr
    (drill,) = json.loads(site.run("holds").stdout)
    assert (drill["org"], drill["reason"]) == (None, "a drill; it's only a test")
    assert drill["set_by"].startswith("command line (")  # whoever ran the script
    assert site.run("start").returncode == 0
    operator = site.sign_in(ADA)
    seen = operator.get("/api/holds").json()
    assert [hold["id"] for hold in seen] == [drill["id"]]
    assert site.run("lift", drill["id"]).returncode == 0
    assert json.loads(site.run("holds").stdout) == []

    # 7. Fail closed: a secret missing from the settings.
    env = site.folder / ".env"
    env.write_text(
        "".join(line for line in settings.splitlines(True) if "MENDARI_PHI_KEY=" not in line)
    )
    env.chmod(0o600)
    refused = site.run("start")
    assert refused.returncode == 1
    assert "MENDARI_PHI_KEY" in refused.stdout + refused.stderr
    assert "nothing was started or changed" in refused.stderr
    again_install = site.run("install", "--answers", str(site.answers))
    assert again_install.returncode == 1  # never a new sealing key over the old one's data
    assert "no longer holds MENDARI_PHI_KEY" in again_install.stdout + again_install.stderr
    with httpx.Client(verify=False, timeout=30) as web:
        assert web.get(f"{site.base}/api/health").status_code == 200  # still serving
    env.write_text(settings)
    env.chmod(0o600)
    assert site.run("start").returncode == 0

    # 8. An upgrade to a new build at the same mark, and back: nothing to migrate, so the version
    # running serves until the new one takes its place.
    upgraded = site.run("upgrade", "--source", str(newer_source(site.folder.parent)))
    assert upgraded.returncode == 0, upgraded.stdout[-3000:] + upgraded.stderr[-3000:]
    steps = [
        "1 of 7. Whether the database needs migrating, asked of the new version (read-only)",
        "mendari-engine: /5, up to date",
        "2 of 7. The audit trail, checked with the new version, read-only",
        "no fork in the audit trail",
        "3 of 7. The settings this version adds, made where .env lacks them",
        "nothing to add",
        "4 of 7. The settings, read by the new version",
        "5 of 7. A backup, before anything changes",
        "6 of 7. Recording the new version",
        "7 of 7. Starting the new version in place of mendari-engine:site-",
        "Upgraded to mendari-engine:site-",
        "Nothing needed migrating",
        "./mendari-site rollback",
    ]
    places = [upgraded.stdout.index(step) for step in steps]
    assert places == sorted(places)  # each step, in order
    assert "Stopping the version running" not in upgraded.stdout
    assert not (site.folder / "backups" / ".upgrade").exists()  # nothing to go back across
    assert head(upgraded.stdout)["ok"] is True
    now = install.parse(site.settings())
    assert now["MENDARI_IMAGE"] != values["MENDARI_IMAGE"]
    assert now["MENDARI_IMAGE_PREVIOUS"] == values["MENDARI_IMAGE"]
    assert {k: v for k, v in now.items() if not k.startswith("MENDARI_IMAGE")} == {
        k: v for k, v in values.items() if not k.startswith("MENDARI_IMAGE")
    }  # no secret and no answer changed
    with httpx.Client(verify=False, timeout=30) as web:
        assert web.get(f"{site.base}/api/health").status_code == 200
    running = site.docker("inspect", "--format", "{{.Config.Image}}", f"{site.project}-engine-1")
    assert running.stdout.strip() == now["MENDARI_IMAGE"]
    back = site.run("rollback")
    assert back.returncode == 0, back.stdout[-3000:] + back.stderr[-3000:]
    # The build before writes the same mark, so it opens the database: no restore is asked for.
    assert "can open the database as it is now (read-only)" in back.stdout
    assert install.parse(site.settings())["MENDARI_IMAGE"] == values["MENDARI_IMAGE"]
    with httpx.Client(verify=False, timeout=30) as web:
        assert web.get(f"{site.base}/api/health").status_code == 200
    assert head(site.run("verify").stdout)["ok"] is True  # the trail holds through it all


def exported_log(site: Install) -> Any:
    """`jobs.sh log` run now in the jobs' container, its folder copied off the machine and
    checked there by both verifiers, with the trust entry the settings make (MENDARI_LOG_KEY,
    MENDARI_LOG_ORIGIN): what an auditor given the folder and the entry does."""
    from mendari import log_format
    from mendari.core.log.heads import verifier_key

    for _ in range(30):  # the engine's integrator signs within a batch; a minute at most here
        ran = site.docker("exec", f"{site.project}-jobs-1", "sh", "/jobs.sh", "log")
        assert ran.returncode == 0, ran.stdout + ran.stderr
        if (
            "log: appended" in ran.stdout
            or (site.folder / "backups" / "log" / "checkpoint").exists()
        ):
            break
        time.sleep(2)
    values = install.parse(site.settings())
    seed = base64.b64decode(values["MENDARI_LOG_KEY"])
    key = verifier_key(values["MENDARI_LOG_ORIGIN"], seed)
    entry = log_format.trust_entry(key.name, log_format.ENGINE_LOG, 1, [log_format.key_text(key)])
    copy = site.folder.parent / f"copied-{time.monotonic_ns()}" / "log"
    shutil.copytree(site.folder / "backups" / "log", copy)
    said = {"origin": entry.origin, "kind": entry.kind, "from": entry.start}
    trust = copy.parent / "entry.json"
    trust.write_text(json.dumps({**said, "keys": [log_format.key_text(k) for k in entry.keys]}))
    verified = subprocess.run(
        ["uv", "run", "mendari", "log", "verify", "--dir", str(copy), "--entry", str(trust)],
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
        cwd=ROOT,
        env={k: v for k, v in os.environ.items() if not k.startswith(("DATABASE_URL", "MENDARI_"))},
    )
    assert verified.returncode == 0, verified.stdout + verified.stderr
    node, cli = shutil.which("node"), ROOT / "verifiers" / "log" / "dist" / "src" / "cli.js"
    if node is not None and cli.exists():
        second = subprocess.run(
            [node, str(cli), "verify-dir", str(copy), "--entry", str(trust)],
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
        )
        assert second.returncode == 0, second.stdout + second.stderr
    files = {str(p.relative_to(copy)): p.read_bytes() for p in copy.rglob("*") if p.is_file()}
    return log_format.verify_log(files, entry)


def decide(operator: httpx.Client, count: int, what: str) -> None:
    for n in range(count):
        body = {"message": {"body": f"{what} ({n})"}}
        assert operator.post(f"/api/agents/{DEMO}/decide", json=body).status_code == 200


def in_order(text: str, *words: str) -> None:
    """Each of `words` is in `text`, each after the one before it."""
    at = 0
    for word in words:
        found = text.find(word, at)
        assert found != -1, (word, text[at : at + 3000])
        at = found + len(word)


def test_an_upgrade_across_a_mark_and_back(site: Install) -> None:
    # 1. The release before the mark, as published, pulled by digest (here already, if pulled).
    installed = site.run("install", "--answers", str(site.answers), "--image", RELEASED)
    assert installed.returncode == 0, installed.stdout[-3000:] + installed.stderr[-3000:]
    status = site.folder / "backups" / ".jobs-status"
    for _ in range(90):
        if status.exists():
            break
        time.sleep(2)
    assert status.read_text().strip() == "ok"
    # The daily jobs' first backup: made before any decision, which 0.2.0 refuses to hold on.
    (unused,) = site.backups()
    site.start_identity_provider()
    operator = site.sign_in(ADA)
    operator.post("/api/notice/acknowledge")
    decide(operator, 3, "Can I get a refill of my usual prescription?")
    at_upgrade = head(site.run("verify").stdout)
    assert at_upgrade["ok"] is True

    # 2. The upgrade across the mark: what runs is stopped before the backup, which is noted.
    upgraded = site.run("upgrade", "--source", str(ROOT))
    assert upgraded.returncode == 0, upgraded.stdout[-3000:] + upgraded.stderr[-3000:]
    new = install.parse(site.settings())["MENDARI_IMAGE"]
    in_order(
        upgraded.stdout,
        "1 of 9. Whether the database needs migrating, asked of the new version (read-only)",
        "mendari-engine: /1, would be migrated to /5",
        install.LOG_OPENS,
        "2 of 9. The audit trail, checked with the new version, read-only",
        "no fork in the audit trail",
        "3 of 9. The settings this version adds, made where .env lacks them",
        "added MENDARI_LOG_KEY (the key that signs the log over the audit trail): generated",
        "added MENDARI_LOG_ORIGIN (the log's name, drawn anew): ",
        "4 of 9. The settings, read by the new version",
        f"5 of 9. Stopping the version running ({RELEASED})",
        "6 of 9. A backup, with nothing writing to the database",
        "7 of 9. The database, brought up to date by the new version",
        "mendari-engine: migrated from /1 to /5",
        "8 of 9. Recording the new version",
        "9 of 9. Starting the new version",
        f"Upgraded to {new}. It migrated the database: {RELEASED} cannot open it any more.",
        "copy it off this machine",
    )
    note = site.note()
    kept = note["backup"]
    assert (note["from"], note["to"]) == (RELEASED, new) and kept in site.backups()
    assert kept != unused and f"backups/{kept}" in upgraded.stdout
    assert site.engine_image() == new and site.serves()
    operator = site.sign_in(ADA)
    decide(operator, 2, "I would like to book a visit next week.")
    # The .env of a release before the log gained its key and name, and the new version signs
    # the log that name names (ADR-0039).
    gained = install.parse(site.settings())
    assert gained["MENDARI_LOG_KEY"] and gained["MENDARI_LOG_ORIGIN"]
    for _ in range(60):
        signed = operator.get("/api/log/head")
        if signed.status_code == 200:
            break
        time.sleep(2)
    assert signed.status_code == 200, signed.text
    assert signed.json()["origin"] == gained["MENDARI_LOG_ORIGIN"]

    # 3. Recreate the cut between migration and recording the new version.
    # The original build is still present. Resume must use that image and dump.
    assert site.run("stop").returncode == 0
    assert install.set_image(site.folder, None, back=True) == (RELEASED, new)
    backups = site.folder / "backups"
    (backups / ".upgrade-pending").hardlink_to(backups / ".upgrade")
    assert site.run("start").returncode == 1
    again = site.run("upgrade", "--resume")
    assert again.returncode == 0, again.stdout[-3000:] + again.stderr[-3000:]
    in_order(again.stdout, "1 of 9.", "mendari-engine: /5, up to date", f"Keeping backups/{kept}")
    assert install.LOG_OPENS not in again.stdout  # the log is open: its name stays
    assert "migrated from /" not in again.stdout
    assert install.parse(site.settings())["MENDARI_LOG_ORIGIN"] == gained["MENDARI_LOG_ORIGIN"]
    assert site.note() == note and site.serves() and site.engine_image() == new
    assert not (backups / ".upgrade-pending").exists()

    # 4. Going back: 0.2.0 cannot open the database, so the rollback names the noted backup and
    # changes nothing.
    refused = site.run("rollback")
    assert refused.returncode == 1
    assert f"./mendari-site rollback --restore backups/{kept}" in refused.stderr
    assert "Nothing was changed" in refused.stderr
    assert site.engine_image() == new and site.serves()

    # 5. The daily prune keeps the noted backup past its days, and drops the others.
    aside = site.folder.parent / unused
    shutil.copy2(site.folder / "backups" / unused, aside)
    month_ago = time.time() - 30 * 86400
    for name in (unused, kept):
        os.utime(site.folder / "backups" / name, (month_ago, month_ago))
    assert site.run("backup").returncode == 0
    assert kept in site.backups() and unused not in site.backups()
    shutil.copy(aside, site.folder / "backups" / unused)

    # 6. Asked first: answered no, nothing changes, and 0.2.1 still serves.
    declined = site.run("rollback", "--restore", f"backups/{kept}", answer="no\n")
    assert declined.returncode == 1 and "not rolled back. Nothing was changed." in declined.stderr
    assert install.parse(site.settings())["MENDARI_IMAGE"] == new
    assert site.engine_image() == new and site.serves()

    # 7. Answered on standard input: 0.2.0 again, on the backup's data, verified as it was at
    # the upgrade; what to re-apply is read from the kept database with the newer image.
    back = site.run("rollback", "--restore", f"backups/{kept}", answer="restore\n")
    assert back.returncode == 0, back.stdout[-3000:] + back.stderr[-3000:]
    assert head(back.stdout) == at_upgrade
    assert f"Back on {RELEASED}, on the database as it was before the upgrade" in back.stdout
    assert install.parse(site.settings())["MENDARI_IMAGE"] == RELEASED
    assert site.engine_image() == RELEASED and site.serves()
    # The restored database holds no log: the name the upgrade opened one under leaves .env.
    assert "MENDARI_LOG_ORIGIN" not in install.parse(site.settings())
    exports = [line.strip() for line in back.stdout.splitlines() if "mendari audit export" in line]
    assert len(exports) == 2 and "--administrative" in exports[0]
    assert all(line.startswith(f"MENDARI_IMAGE={new} docker compose run ") for line in exports)
    listed = subprocess.run(  # the decisions made after the backup, on 0.2.1
        ["sh", "-c", exports[1]],
        cwd=site.folder,
        env=site.environment,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    assert listed.returncode == 0, listed.stderr[-2000:]
    events = [json.loads(line) for line in listed.stdout.splitlines() if line.strip()]
    assert events and {event["resourceType"] for event in events} <= {"AuditEvent", "Provenance"}

    # 8. Across the mark again. A different readable backup, even of this
    # deployment, must never substitute for the one made with writers stopped.
    forward = site.run("upgrade", "--source", str(ROOT))
    assert forward.returncode == 0, forward.stdout[-3000:] + forward.stderr[-3000:]
    second = site.note()["backup"]
    assert second != kept and site.engine_image() == install.parse(site.settings())["MENDARI_IMAGE"]
    # The log opened again, under a name no log of this site had (ADR-0039, point 12).
    in_order(forward.stdout, install.LOG_OPENS, "added MENDARI_LOG_ORIGIN (the log's name, drawn")
    renamed = install.parse(site.settings())["MENDARI_LOG_ORIGIN"]
    assert renamed != gained["MENDARI_LOG_ORIGIN"]
    operator = site.sign_in(ADA)
    for _ in range(60):
        signed = operator.get("/api/log/head")
        if signed.status_code == 200:
            break
        time.sleep(2)
    assert signed.status_code == 200 and signed.json()["origin"] == renamed, signed.text
    unchanged = site.settings()
    wrong = site.run("rollback", "--restore", f"backups/{unused}", "--yes")
    assert wrong.returncode == 1 and f"backups/{second}" in wrong.stderr
    assert site.settings() == unchanged and site.serves()
    returned = site.run("rollback", "--restore", f"backups/{second}", "--yes")
    assert returned.returncode == 0, returned.stdout[-3000:] + returned.stderr[-3000:]
    assert site.engine_image() == RELEASED and site.serves()

    # 9. 0.2.0 cannot hold automation on the empty database. Refuse before swap.
    stopped = site.run("restore", f"backups/{unused}", "--yes")
    assert stopped.returncode != 0
    told = stopped.stderr
    assert "cannot hold automation on a never-used backup" in told
    assert "Nothing of the database was replaced" in told
    assert not (backups / ".restore-pending").exists()
    assert site.serves()
    assert install.parse(site.settings())["MENDARI_IMAGE"] == RELEASED
    assert site.run("verify").returncode == 0

    # 10. Finish with the upgrade's own backup and 0.2.0.
    finished = site.run("restore", f"backups/{second}", "--yes")
    assert finished.returncode == 0, finished.stdout[-3000:] + finished.stderr[-3000:]
    assert site.engine_image() == RELEASED and site.serves()
    assert "MENDARI_LOG_ORIGIN" not in install.parse(site.settings())


def newer_source(folder: Path) -> Path:
    """A copy of what the image is built from, with one line added to the README: the next
    version, as far as an image's identity goes."""
    newer = folder / "newer"
    newer.mkdir()
    for name in ("Dockerfile", ".dockerignore", "pyproject.toml", "uv.lock", "LICENSE", "NOTICE"):
        shutil.copy(ROOT / name, newer / name)
    (newer / "README.md").write_text((ROOT / "README.md").read_text() + "\nThe next build.\n")
    caches = shutil.ignore_patterns("__pycache__", "*.pyc")
    shutil.copytree(ROOT / "src", newer / "src", ignore=caches)
    shutil.copytree(ROOT / "agents", newer / "agents")
    (newer / "scripts").mkdir()
    shutil.copy(ROOT / "scripts" / "image_notices.py", newer / "scripts" / "image_notices.py")
    shutil.copytree(ROOT / "licenses" / "image", newer / "licenses" / "image")
    return newer
