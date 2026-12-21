# SPDX-License-Identifier: Apache-2.0
"""Per-agent images (MENDARI_AGENTS) and the templates in deploy/: the one-machine install
(`deploy/site`: its compose file, its front, its daily jobs and the script that drives them),
the on-prem template, Kubernetes, and the sandbox at the repository's root."""

from __future__ import annotations

import hashlib
import io
import ipaddress
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tarfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml
from fastapi.testclient import TestClient

from mendari import install, settings
from mendari.core.db import Bounds
from mendari.errors import MendariError
from mendari.server.app import create_app

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / "deploy"
SITE = DEPLOY / "site"
GUIDE = ROOT / "docs" / "guides" / "install-at-your-site.md"
# What an install made in this copy adds to `deploy/site` (its `.gitignore`): this machine's
# own, never a template, and not text (a certificate's key, database dumps).
INSTALLED = (".env", "tls", "backups")
posix = pytest.mark.skipif(os.name == "nt", reason="the template's scripts are POSIX shell")


def templates() -> list[Path]:
    """Every file of the templates in `deploy/`, without what an install made there."""
    found = []
    for path in sorted(DEPLOY.rglob("*")):
        inside = path.relative_to(DEPLOY).parts
        installed = (
            len(inside) > 1
            and inside[0] == "site"
            and (inside[1] in INSTALLED or inside[1].startswith(".env."))
        )
        if path.is_file() and not installed:
            found.append(path)
    return found


def test_a_per_agent_server_serves_only_its_agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MENDARI_AGENTS", "mendari-test/clinical-review")
    client = TestClient(create_app(db_path=tmp_path / "a.db"))
    assert [p["id"] for p in client.get("/api/agents").json()] == ["mendari-test/clinical-review"]
    assert client.get("/api/agents/mendari-test/triage").status_code == 404


def test_an_agent_that_is_not_installed_fails_at_startup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MENDARI_AGENTS", "mendari-test/clinical-reveiw")  # a typo
    with pytest.raises(MendariError, match="clinical-reveiw"):
        create_app(db_path=tmp_path / "a.db")


def test_the_templates_parse_and_hold_no_secrets() -> None:
    compose = yaml.safe_load((DEPLOY / "onprem" / "docker-compose.yml").read_text())
    assert set(compose["services"]) == {"postgres", "migrate", "engine", "jobs"}
    manifests = list(yaml.safe_load_all((DEPLOY / "kubernetes" / "mendari.yaml").read_text()))
    kinds = [m["kind"] for m in manifests]
    assert kinds == ["ConfigMap", "Deployment", "Service", "CronJob"]
    upgrade = list(yaml.safe_load_all((DEPLOY / "kubernetes" / "migrate.yaml").read_text()))
    assert [m["kind"] for m in upgrade] == ["Job"]
    config = manifests[0]["data"]
    secret_names = {"MENDARI_PHI_KEY", "MENDARI_INPUT_HASH_KEY", "MENDARI_OIDC_CLIENT_SECRET"}
    assert not {"DATABASE_URL", *secret_names} & set(config)
    example = dict(
        line.split("=", 1)
        for line in (DEPLOY / "onprem" / ".env.example").read_text().splitlines()
        if line and not line.startswith("#")
    )
    for secret in ("POSTGRES_PASSWORD", *secret_names):
        assert example[secret] == "", secret


def env_example() -> dict[str, str]:
    """`deploy/onprem/.env.example`'s settings, as `.env` gives them to the engine."""
    return dict(
        line.split("=", 1)
        for line in (DEPLOY / "onprem" / ".env.example").read_text().splitlines()
        if line and not line.startswith("#")
    )


def test_every_deployment_gives_a_stop_its_wait_its_drain_and_ten_seconds_more() -> None:
    """A stop (ADR-0029): the engine gets the signal itself (`exec`: a shell before it would
    keep it, and the container be killed with no drain), and its container the drain and ten
    seconds more before it is killed; on Kubernetes, the wait before the signal too, while the
    pod leaves its Service (the engine takes no new connection from the signal)."""
    drain = settings.DEFAULT_DRAIN_S
    site = yaml.safe_load((SITE / "docker-compose.yml").read_text())["services"]["engine"]
    assert site["command"][-1].startswith("exec mendari serve")
    # The site's drain and grace period are its `.env`'s (re-check, R3): the compose file sets
    # neither over it, and the grace period's default is the default drain and ten seconds.
    assert "MENDARI_DRAIN_S" not in site["environment"]
    assert site["stop_grace_period"] == f"${{SITE_ENGINE_STOP_GRACE:-{drain + 10:g}s}}"
    onprem = yaml.safe_load((DEPLOY / "onprem" / "docker-compose.yml").read_text())
    engine = onprem["services"]["engine"]
    assert engine["command"][-1].startswith("exec mendari serve")
    onprem_drain = float(env_example().get("MENDARI_DRAIN_S") or drain)
    assert engine["stop_grace_period"] == f"{onprem_drain + 10:g}s"
    manifests = list(yaml.safe_load_all((DEPLOY / "kubernetes" / "mendari.yaml").read_text()))
    config, deployment = manifests[0]["data"], manifests[1]
    pod = deployment["spec"]["template"]["spec"]
    (container,) = pod["containers"]
    assert container["command"][-1].startswith("exec mendari serve")
    sleep, seconds = container["lifecycle"]["preStop"]["exec"]["command"]
    kube_drain = float(config.get("MENDARI_DRAIN_S", drain))
    assert sleep == "sleep" and pod["terminationGracePeriodSeconds"] == (
        int(seconds) + kube_drain + 10
    )


def test_every_container_on_kubernetes_runs_with_no_privilege_to_gain() -> None:
    """The engine, its daily jobs and the migration: the same image, held the same way, with no
    token for the cluster's API, which none of them calls."""
    pods = {}
    for file in ("mendari.yaml", "migrate.yaml"):
        for item in yaml.safe_load_all((DEPLOY / "kubernetes" / file).read_text()):
            spec = item.get("spec", {})
            spec = spec["jobTemplate"]["spec"] if item["kind"] == "CronJob" else spec
            if "template" in spec:
                pods[item["kind"]] = spec["template"]["spec"]
    assert set(pods) == {"Deployment", "CronJob", "Job"}
    for kind, pod in pods.items():
        assert pod["securityContext"]["runAsNonRoot"] is True, kind
        assert pod["securityContext"]["seccompProfile"] == {"type": "RuntimeDefault"}, kind
        assert pod["automountServiceAccountToken"] is False, kind
        for container in pod["containers"]:
            held = container["securityContext"]
            assert held["allowPrivilegeEscalation"] is False, kind
            assert held["capabilities"] == {"drop": ["ALL"]}, kind


def test_provider_experiments_are_documented_but_left_off_in_each_example() -> None:
    for path, separator in (
        (SITE / "docker-compose.yml", "="),
        (DEPLOY / "onprem" / ".env.example", "="),
        (DEPLOY / "kubernetes" / "mendari.yaml", ":"),
    ):
        text = path.read_text()
        for name, default in (
            ("MENDARI_PROVIDER_DRAW_WIDTH", "1"),
            ("MENDARI_PROVIDER_BREAKER", "off"),
        ):
            (line,) = [s.strip() for s in text.splitlines() if name in s]
            assert line.startswith("#"), (path, name)
            value = line.split(name, 1)[1].strip()
            assert value.startswith(separator)
            assert value[1:].strip().split()[0].strip('"') == default


def bounded_settings() -> dict[str, str]:
    """Service bounds and their defaults from the settings the deployment reads."""
    bounds = Bounds()
    return {
        "MENDARI_DB_LOCK_WAIT_S": f"{bounds.lock_s:g}",
        "MENDARI_DB_STATEMENT_S": f"{bounds.statement_s:g}",
        "MENDARI_DB_IDLE_S": f"{bounds.idle_s:g}",
        "MENDARI_DB_CONNECT_WAIT_S": f"{bounds.connect_s:g}",
        "MENDARI_DB_POOL": str(bounds.readers),
        "MENDARI_DB_WRITERS": str(bounds.writers),
        "MENDARI_DB_COUNTERS": str(bounds.counters),
        "MENDARI_DB_UNCHAINED": str(bounds.unchained),
        "MENDARI_THREADS": str(settings.DEFAULT_THREADS),
        "MENDARI_MAX_DECISIONS": str(settings.DEFAULT_MAX_DECISIONS),
        "MENDARI_MAX_DECISIONS_PER_ORG": str(settings.DEFAULT_MAX_DECISIONS // 2),
        "MENDARI_TURNS": "0",
        "MENDARI_DECISIONS_AT_WORK": str(settings.DEFAULT_DECISIONS_AT_WORK),
        "MENDARI_PROVIDER_DRAW_WIDTH": str(settings.provider_draw_width()),
        "MENDARI_DRAIN_S": f"{settings.DEFAULT_DRAIN_S:g}",
    }


def shown_defaults(text: str) -> dict[str, str]:
    """Service settings and defaults, including examples left commented out."""
    found = re.findall(r'(?m)^[ \t]*#?[ \t]*(MENDARI_[A-Z_]+)[:=][ \t]*"?([0-9.]+)"?', text)
    return {name: value for name, value in found if name in bounded_settings()}


def guide_rows() -> dict[str, str]:
    """Read the defaults in the operations guide's service bounds table."""
    guide = (ROOT / "docs" / "deploying-with-phi.md").read_text()
    table = guide.split("**Every wait is bounded**", 1)[1].split("How to choose them:", 1)[0]
    return dict(re.findall(r"(?m)^\| `(MENDARI_[A-Z_]+)` \| ([^|]+) \|", table))


def test_each_deployment_and_the_guide_show_every_bound_its_default_and_how_to_choose_it() -> None:
    """Each deployment and the operations guide must agree on every service bound."""
    defaults = bounded_settings()
    guide = guide_rows()
    assert set(guide) == set(defaults)
    for name, default in defaults.items():
        said = guide[name].strip()
        assert said.startswith("half" if name.endswith("_PER_ORG") else default), (name, said)
    text = (ROOT / "docs" / "deploying-with-phi.md").read_text()
    choose = text.split("How to choose them:", 1)[1].split("\n\n**", 1)[0]
    assert [name for name in defaults if f"`{name}`" not in choose] == []
    files = {
        "site": SITE / "docker-compose.yml",
        "onprem": DEPLOY / "onprem" / ".env.example",
        "kubernetes": DEPLOY / "kubernetes" / "mendari.yaml",
    }
    for where, path in files.items():
        text = path.read_text()
        assert shown_defaults(text) == defaults, where
        assert "deploying-with-phi.md" in text and "Limits and quotas" in text, where


def test_compose_trusts_x_forwarded_for_from_the_gateway_a_proxy_on_the_host_comes_from() -> None:
    """Docker's port publishing connects to the engine from the network's gateway, not from
    127.0.0.1: the network's gateway is fixed, and FORWARDED_ALLOW_IPS defaults to it (in the
    compose file and in .env.example), so sign-in limits and the log see each person's address."""
    compose = yaml.safe_load((DEPLOY / "onprem" / "docker-compose.yml").read_text())
    (network,) = compose["networks"]["default"]["ipam"]["config"]
    gateway = ipaddress.ip_address(network["gateway"])
    assert gateway in ipaddress.ip_network(network["subnet"]) and str(gateway) == "172.30.0.1"
    engine = compose["services"]["engine"]
    assert engine["ports"] == ["127.0.0.1:8000:8000"]
    assert engine["environment"]["FORWARDED_ALLOW_IPS"] == "${FORWARDED_ALLOW_IPS:-172.30.0.1}"
    example = dict(
        line.split("=", 1)
        for line in (DEPLOY / "onprem" / ".env.example").read_text().splitlines()
        if line and not line.startswith("#")
    )
    assert example["FORWARDED_ALLOW_IPS"] == str(gateway)


def test_only_the_sandbox_engine_answers_cds_hooks_from_the_network() -> None:
    """Open mode answers CDS Hooks on its own machine only (LP-23c), and `MENDARI_CDS_SANDBOX=1`
    lifts that for a sandbox on synthetic data. Only the compose sandbox's open engine sets it
    (Docker's port publishing reaches it from a gateway, never from loopback): not its signed-in
    engine (where the flag would stop startup), not the Inferno harness (its SMART and Bulk
    client suites call no hook), and nothing a site deploys from `deploy/` (the on-prem compose
    file and its example settings, Kubernetes, Vercel) nor the hosted site."""
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text())
    setting = "MENDARI_CDS_SANDBOX"
    flagged = {
        name
        for name, service in compose["services"].items()
        if setting in (service.get("environment") or {})
    }
    assert flagged == {"engine"}
    engine = compose["services"]["engine"]["environment"]
    assert engine[setting] == "1" and engine["MENDARI_PHI_MODE"] == "off"
    assert "MENDARI_OIDC_ISSUER" not in engine  # open mode: the flag stops startup with sign-in
    assert "MENDARI_OIDC_ISSUER" in compose["services"]["engine-signin"]["environment"]
    harnesses = sorted((ROOT / "sandbox" / "inferno").rglob("docker-compose.yml"))
    assert harnesses and not [path for path in harnesses if setting in path.read_text()]
    onprem = yaml.safe_load((DEPLOY / "onprem" / "docker-compose.yml").read_text())
    assert not any(setting in (s.get("environment") or {}) for s in onprem["services"].values())
    deployed = [*templates(), ROOT / "vercel.json", ROOT / "app.py", ROOT / "Dockerfile"]
    assert deployed and not [path for path in deployed if setting in path.read_text()]


def test_every_setting_the_templates_use_is_documented() -> None:
    """In the long reference or the README; the one-machine install's own settings (what its
    installer writes, what its compose file reads) in its one-page guide."""
    used = set()
    for path in templates():
        used |= set(re.findall(r"MENDARI_[A-Z_]+", path.read_text()))
    documented = (ROOT / "docs" / "deploying-with-phi.md").read_text() + (
        ROOT / "README.md"
    ).read_text()
    guide = GUIDE.read_text()
    assert sorted(s for s in used if s not in documented + guide) == []
    compose = (SITE / "docker-compose.yml").read_text()
    read = set(re.findall(r"\$\{([A-Z_]+)", compose))
    assert {"SITE_SUBNET", "SITE_PROXY_ADDRESS", "SITE_ENGINE_MEMORY"} <= read
    for name in sorted({*install.MANAGED, *read}):
        assert f"`{name}`" in guide, f"{name} is not in {GUIDE.relative_to(ROOT)}"


# -- the on-prem template: nothing passed over ----------------------------------------------------


def test_the_onprem_password_is_never_part_of_the_databases_address() -> None:
    """In the address, a password with `@`, `/` or `%` is read as part of it."""
    services = yaml.safe_load((DEPLOY / "onprem" / "docker-compose.yml").read_text())["services"]
    password = services["postgres"]["environment"]["POSTGRES_PASSWORD"]
    for name in ("migrate", "engine", "jobs"):
        given = services[name]["environment"]
        assert given["DATABASE_URL"] == "postgresql://mendari@postgres:5432/mendari", name
        assert given["PGPASSWORD"] == password, name


def test_the_onprem_services_restart_and_its_jobs_never_drop_a_failure() -> None:
    """Each service comes back with the machine. A daily job that fails is named on stderr and
    turns the jobs' container unhealthy; with CRON_SECRET the checkpoint is the engine's own
    route, so an audit trail that does not verify reaches the alert webhook."""
    compose = yaml.safe_load((DEPLOY / "onprem" / "docker-compose.yml").read_text())
    services = compose["services"]
    assert {name: s.get("restart") for name, s in services.items()} == {
        **dict.fromkeys(services, "unless-stopped"),
        "migrate": "no",  # once at each start, never again by itself
    }
    jobs = services["jobs"]
    loop = jobs["command"][-1]
    for job in ("mendari phi purge", "mendari audit checkpoint", "mendari monitor"):
        (line,) = [line for line in loop.splitlines() if job in line]
        assert "|| failed=" in line, line  # its exit code is kept
    assert "|| true" not in loop and "FAILED:$$failed" in loop
    assert "touch /tmp/jobs-failed" in loop and "rm -f /tmp/jobs-failed" in loop
    assert jobs["healthcheck"]["test"] == ["CMD-SHELL", "[ ! -e /tmp/jobs-failed ]"]
    asked = jobs["environment"]["CHECKPOINT_BY_THE_ENGINE"]
    assert "http://engine:8000/api/internal/checkpoint" in asked
    assert 'os.environ["CRON_SECRET"]' in asked and "sys.exit(0 if" in asked
    assert 'python -c "$$CHECKPOINT_BY_THE_ENGINE"' in loop
    compile(asked, "the checkpoint asked of the engine", "exec")  # it is Python, on one line
    example = (DEPLOY / "onprem" / ".env.example").read_text()
    assert "\nCRON_SECRET=\n" in example


# -- upgrading where the site's script does not: the order, and a step that migrates by name ------

# The order of an upgrade across a mark (ADR-0028, docs/operations/upgrades.md), as each template
# that does not run the site's script gives it: the older release stopped, a backup, the
# migration by name with the new release, then the new release started.
ORDER = (
    "Stop every engine of the older release",
    "Back the database up",
    "Migrate it by name",
    "Start the new release",
)


def in_order(text: str, *words: str) -> bool:
    """Whether each of `words` is in `text`, each after the one before it."""
    at = 0
    for word in words:
        at = text.find(word, at)
        if at == -1:
            return False
        at += len(word)
    return True


def test_an_upgrade_on_kubernetes_migrates_with_a_job_between_the_old_and_the_new() -> None:
    """An unchanged engine mark does not fence old jobs. Include those from the old template."""
    manifests = list(yaml.safe_load_all((DEPLOY / "kubernetes" / "mendari.yaml").read_text()))
    (deployment,) = [m for m in manifests if m["kind"] == "Deployment"]
    (cron,) = [m for m in manifests if m["kind"] == "CronJob"]
    (service,) = [m for m in manifests if m["kind"] == "Service"]
    daily = cron["spec"]["jobTemplate"]
    for template in (daily, daily["spec"]["template"]):
        labels = template["metadata"]["labels"]
        assert labels["app.kubernetes.io/component"] == "mendari-daily"
        assert not service["spec"]["selector"].items() <= labels.items()
    (engine,) = deployment["spec"]["template"]["spec"]["containers"]
    text = (DEPLOY / "kubernetes" / "migrate.yaml").read_text()
    (job,) = yaml.safe_load_all(text)
    assert job["metadata"]["name"] == "mendari-migrate"
    spec = job["spec"]
    # Never run again by itself: a migration that failed is read, not retried blindly.
    assert spec["backoffLimit"] == 0 and spec["template"]["spec"]["restartPolicy"] == "Never"
    (container,) = spec["template"]["spec"]["containers"]
    assert container["image"] == engine["image"]  # the release's image, set as the Deployment's
    assert container["command"] == ["sh", "-c", 'mendari migrate --db "$DATABASE_URL"']
    # The engine's configuration too: the log's origin, which the migration fixes for the life of
    # the database, comes from the deployment's address (ADR-0039).
    config = {"configMapRef": {"name": "mendari-config"}}
    assert container["envFrom"] == [config, {"secretRef": {"name": "mendari-secrets"}}]
    assert container["securityContext"] == engine["securityContext"]
    assert spec["template"]["spec"]["securityContext"] == {
        "runAsNonRoot": True,
        "runAsUser": 10001,
        "seccompProfile": {"type": "RuntimeDefault"},
    }
    # The order, where the Job is applied and where the templates are introduced.
    steps = (
        "kubectl patch cronjob mendari-daily",
        "kubectl scale deployment/mendari --replicas=0",
        "kubectl get jobs",
        "kubectl get pods",
        "pg_dump",
        "kubectl apply -f migrate.yaml",
        "kubectl wait --for=condition=complete job/mendari-migrate",
        "kubectl apply -f mendari.yaml",
    )
    readme = (DEPLOY / "README.md").read_text()
    for where in (text, readme):
        assert in_order(where, *steps), where[:200]
        assert "ownerReferences" in where and "both marks" in where
        assert "repair forward" in where and "start the older release again" not in where
    assert in_order(
        text,
        "kubectl apply -f mendari.yaml",
        "kubectl rollout status",
        "kubectl patch cronjob mendari-daily",
    )
    assert in_order(readme, *ORDER)
    assert "migrate.yaml" in (DEPLOY / "kubernetes" / "mendari.yaml").read_text()


def test_an_upgrade_on_premises_migrates_by_name_before_the_engine_or_the_jobs_start() -> None:
    """The on-premises template migrates as the site's does: a step of its own, once at each
    start, which the engine and the jobs wait for (a migration that fails starts neither). Its
    header gives the order: the older release stopped and the database backed up first."""
    text = (DEPLOY / "onprem" / "docker-compose.yml").read_text()
    services = yaml.safe_load(text)["services"]
    migrate = services["migrate"]
    assert migrate["image"] == services["engine"]["image"]
    assert migrate["env_file"] == ".env"
    assert (
        migrate["environment"]["DATABASE_URL"] == services["engine"]["environment"]["DATABASE_URL"]
    )
    # The site's step: every store brought up to date, a new install's database left for the
    # engine to make, then the server built on it as at its start.
    assert migrate["command"] == ["python", "-m", "mendari.install", "migrate"]
    assert migrate["depends_on"] == {"postgres": {"condition": "service_healthy"}}
    for name in ("engine", "jobs"):
        assert services[name]["depends_on"] == {
            "postgres": {"condition": "service_healthy"},
            "migrate": {"condition": "service_completed_successfully"},
        }, name
    header = text.split("\nname:", 1)[0]
    assert in_order(
        header,
        "Stop every engine of the older release",
        "docker compose stop engine jobs",
        "Back the database up",
        "pg_dump",
        "Migrate it by name",
        "docker compose --env-file .env run --rm migrate",
        "Start the new release",
        "docker compose --env-file .env up -d",
    )


def test_the_sandbox_names_the_step_for_what_an_older_release_left_in_its_volumes() -> None:
    """`docker compose up --build` over the volumes of an older release: no server migrates its
    database when it starts (ADR-0028), the registry's no more than the engines', so the file gives
    each one's command, run by name with the new image, and sets nothing that says otherwise.
    Synthetic data only, one server to each database."""
    text = (ROOT / "docker-compose.yml").read_text()
    assert "MENDARI_MIGRATE" not in text
    services = yaml.safe_load(text)["services"]
    for name, db in (
        ("engine", "mendari.db"),
        ("engine-signin", "mendari.db"),
        ("registry", "registry.db"),
    ):
        run = f"run --rm --no-deps {name} mendari migrate --db /data/{db}"
        assert run in text, name
        assert "migrate" not in json.dumps(services[name].get("command", "")), name
    assert services["registry"]["command"] == [
        "mendari", "registry", "serve", "--host", "0.0.0.0", "--port", "8100",
        "--db", "/data/registry.db",
    ]  # fmt: skip


# -- the one-machine template (deploy/site) -------------------------------------------------------


def site_compose() -> dict[str, Any]:
    loaded: dict[str, Any] = yaml.safe_load((SITE / "docker-compose.yml").read_text())
    return loaded


LONG_RUNNING = ("postgres", "engine", "proxy", "jobs")
# In a profile of their own, which nothing starts but `mendari-site archive on` and `recover`.
ARCHIVING = ("archive", "recover")


def test_the_site_template_parses_and_holds_no_secret() -> None:
    compose = site_compose()
    services = compose["services"]
    assert set(services) == {*LONG_RUNNING, "migrate", *ARCHIVING}
    assert {name for name, service in services.items() if "profiles" in service} == set(ARCHIVING)
    # Every secret comes from .env, which the installer writes: none is in the template, and
    # without .env nothing starts, with a line that says what to run.
    text = (SITE / "docker-compose.yml").read_text()
    for name in ("MENDARI_IMAGE", "POSTGRES_PASSWORD", "CRON_SECRET", "SITE_HOST"):
        assert f"${{{name}:?run ./mendari-site install first, which writes .env}}" in text, name
    assert services["postgres"]["environment"]["POSTGRES_PASSWORD"].startswith("${")
    assert services["jobs"]["environment"]["PGPASSWORD"].startswith("${")
    assert services["jobs"]["environment"]["CRON_SECRET"].startswith("${")
    for name in ("engine", "migrate"):
        assert services[name]["env_file"] == ".env"
        assert services[name]["image"].startswith("${MENDARI_IMAGE:?")
        assert services[name]["environment"]["DATABASE_URL"] == (
            "postgresql://mendari:${POSTGRES_PASSWORD:?run ./mendari-site install first, "
            "which writes .env}@postgres:5432/mendari"
        )
    for path in templates():
        if SITE in path.parents:
            for secret in install.GENERATED:  # named, never given a value
                assert not re.search(rf"^{secret}=\S", path.read_text(), re.M), path
    # What an install makes here is never committed.
    ignored = (SITE / ".gitignore").read_text().split()
    assert {".env", ".env.*", "tls/", "backups/"} <= set(ignored)
    built = (ROOT / ".dockerignore").read_text().split()  # nor sent to an image build
    assert {"deploy/site/.env", "deploy/site/tls", "deploy/site/backups"} <= set(built)
    assert sorted(p.name for p in SITE.iterdir() if p.name not in INSTALLED) == [
        ".gitignore",
        "README.md",
        "archive.sh",
        "docker-compose.yml",
        "jobs.sh",
        "mendari-site",
        "pg_hba.conf",
        "proxy.conf",
        "restore.py",
        "upgrade.py",
    ]


def test_every_site_service_restarts_is_bounded_and_says_when_it_is_unwell() -> None:
    services = site_compose()["services"]
    for name in (*LONG_RUNNING, "archive"):
        service = services[name]
        assert service["restart"] == "unless-stopped", name
        assert service["deploy"]["resources"]["limits"]["memory"].startswith("${SITE_"), name
        assert service["logging"] == {
            "driver": "json-file",
            "options": {"max-size": "20m", "max-file": "5"},
        }, name
        assert service["healthcheck"]["test"], name
        assert "no-new-privileges:true" in service["security_opt"], name
    # The migration runs once at each start, never again by itself, and the engine waits for
    # it: a migration that fails starts no engine on that database.
    migrate = services["migrate"]
    assert migrate["restart"] == "no"
    assert migrate["command"] == ["python", "-m", "mendari.install", "migrate"]
    assert services["engine"]["depends_on"] == {
        "postgres": {"condition": "service_healthy"},
        "migrate": {"condition": "service_completed_successfully"},
    }
    assert services["proxy"]["depends_on"] == {"engine": {"condition": "service_healthy"}}
    # The engine drops every capability; so do the jobs.
    assert services["engine"]["cap_drop"] == ["ALL"] and services["jobs"]["cap_drop"] == ["ALL"]
    # The engine's liveness takes no thread and does no database work (ADR-0029); an engine
    # before 0.2.2, which a rollback runs under this file, has no such route and is asked
    # /api/health instead, as before.
    alive = services["engine"]["healthcheck"]["test"]
    assert alive[0] == "CMD-SHELL"
    assert "/api/health/live')\" || python" in alive[1] and alive[1].endswith("/api/health')\"")
    # A stop gives the engine its drain and ten seconds more, each set in `.env` where the rest
    # is: the engine's own settings come from it (`env_file`), and nothing here overrides it.
    engine = services["engine"]
    assert engine["env_file"] == ".env" and "MENDARI_DRAIN_S" not in engine["environment"]
    drain = int(settings.DEFAULT_DRAIN_S)
    assert engine["stop_grace_period"] == f"${{SITE_ENGINE_STOP_GRACE:-{drain + 10}s}}"
    # A day's jobs that failed turn their container unhealthy until a run passes, and so does
    # the log's export that failed, until one passes.
    assert ".jobs-status" in services["jobs"]["healthcheck"]["test"][1]
    assert ".log-status" in services["jobs"]["healthcheck"]["test"][1]
    assert ".archive-status" in services["jobs"]["healthcheck"]["test"][1]


def test_only_the_front_is_published_and_the_database_keeps_its_data_in_a_volume() -> None:
    compose = site_compose()
    services = compose["services"]
    published = {name: s["ports"] for name, s in services.items() if "ports" in s}
    assert published == {"proxy": ["${SITE_HTTPS_PORT:-443}:443", "${SITE_HTTP_PORT:-80}:80"]}
    # Its data in the volume; beside it only who may connect, read-only
    # (tests/test_continuous_archive.py).
    data, rules = services["postgres"]["volumes"]
    assert data == "postgres-data:/var/lib/postgresql/data" and rules["read_only"] is True
    assert set(compose["volumes"]) == {"postgres-data", "state"}
    # What the engine pulls from a registry, and the registry keys it pins, outlive an upgrade:
    # the installer points the engine at the state volume, which every engine container mounts.
    for name in ("engine", "migrate"):
        assert services[name]["volumes"] == ["state:/data"], name
    assert install.STATE_CACHE.startswith("/data/") and install.STATE_CONFIG.startswith("/data/")
    # The backups are on the host, in the install's folder, owned by whoever installed.
    assert "./backups:/backups:z" in services["jobs"]["volumes"]
    assert services["jobs"]["user"] == "${SITE_UID:-0}:${SITE_GID:-0}"
    # The images that are not the engine's are pinned by digest, and the jobs dump with the
    # database's own version.
    assert services["jobs"]["image"] == services["postgres"]["image"]
    assert "@sha256:" in services["postgres"]["image"] and "@sha256:" in services["proxy"]["image"]


def test_the_site_engine_trusts_forwarded_addresses_from_the_front_alone() -> None:
    compose = site_compose()
    (network,) = compose["networks"]["default"]["ipam"]["config"]
    subnet = re.fullmatch(r"\$\{SITE_SUBNET:-(.+)\}", network["subnet"])
    assert subnet is not None
    proxy = compose["services"]["proxy"]["networks"]["default"]["ipv4_address"]
    address = re.fullmatch(r"\$\{SITE_PROXY_ADDRESS:-(.+)\}", proxy)
    assert address is not None
    assert ipaddress.ip_address(address[1]) in ipaddress.ip_network(subnet[1])
    for name in ("engine", "migrate"):
        trusted = compose["services"][name]["environment"]["FORWARDED_ALLOW_IPS"]
        assert trusted == proxy, name  # that one address, and no other container's
    conf = (SITE / "proxy.conf").read_text()
    assert "proxy_set_header X-Forwarded-For $remote_addr;" in conf  # overwritten
    assert "$proxy_add_x_forwarded_for" not in conf  # never appended to what a client sent
    assert "proxy_set_header X-Forwarded-Proto $scheme;" in conf
    assert "proxy_set_header Host $http_host;" in conf


def servers(conf: str) -> list[str]:
    """Each `server { ... }` block of an nginx configuration, as text."""
    found, depth, start = [], 0, None
    for index, character in enumerate(conf):
        if character == "{":
            if depth == 0 and conf[:index].rstrip().endswith("server"):
                start = index
            depth += 1
        elif character == "}":
            depth -= 1
            if depth == 0 and start is not None:
                found.append(conf[start : index + 1])
                start = None
    return found


def test_the_front_serves_https_only_and_limits_sign_in_per_address() -> None:
    conf = "\n".join(
        line for line in (SITE / "proxy.conf").read_text().splitlines() if not line.startswith("#")
    )
    blocks = servers(conf)
    assert len(blocks) == 4
    health, plain, other, main = blocks
    assert "listen 127.0.0.1:8081;" in health  # asked from inside its own container only
    # Plain http serves nothing: it only sends the browser to https, at the public address.
    assert "listen 80 default_server;" in plain and "proxy_pass" not in plain
    assert "return 308 https://${SITE_HOST}:${SITE_HTTPS_PORT}$request_uri;" in plain
    # A name that is not the public address's is not served.
    assert "listen 443 ssl default_server;" in other and "return 421;" in other
    assert "proxy_pass" not in other
    assert "server_name ${SITE_HOST};" in main and "listen 443 ssl;" in main
    for block in (other, main):
        assert "ssl_protocols TLSv1.2 TLSv1.3;" in block
        assert "ssl_certificate     /etc/nginx/tls/fullchain.pem;" in block
        assert "ssl_certificate_key /etc/nginx/tls/privkey.pem;" in block
    assert conf.count("listen 80") == 1 and "listen 8000" not in conf
    # Sign-in and the EHR launch are limited per address, below Mendari's own limit; the
    # scheduled jobs' routes are not reachable from outside.
    assert "limit_req_zone $binary_remote_addr zone=mendari_signin:10m rate=2r/s;" in conf
    for location in ("/auth/", "/smart/"):
        inside = main.split(f"location {location} {{", 1)[1].split("}", 1)[0]
        assert "limit_req zone=mendari_signin burst=60 nodelay;" in inside, location
    internal = main.split("location /api/internal/ {", 1)[1].split("}", 1)[0]
    assert internal.split() == ["return", "404;"]
    assert "limit_req_status 429;" in conf and "server_tokens off;" in conf
    # The names filled in when the container starts are these two and no other: nginx's own
    # variables stay.
    proxy = site_compose()["services"]["proxy"]
    assert proxy["environment"]["NGINX_ENVSUBST_FILTER"] == "^SITE_"
    assert set(re.findall(r"\$\{(\w+)\}", conf)) == {"SITE_HOST", "SITE_HTTPS_PORT"}
    assert "./proxy.conf:/etc/nginx/templates/default.conf.template:ro,z" in proxy["volumes"]
    assert "./tls:/etc/nginx/tls:ro,z" in proxy["volumes"]


def test_no_log_of_the_site_holds_a_query_string_a_body_or_a_statement() -> None:
    """A sign-in callback's code and a search's values are in the query; a case's text is in a
    body, and in a statement's parameters."""
    conf = "\n".join(
        line for line in (SITE / "proxy.conf").read_text().splitlines() if not line.startswith("#")
    )
    (written,) = re.findall(r"log_format mendari ([^;]+);", conf)
    assert set(re.findall(r"\$\w+", written)) == {
        "$time_iso8601",
        "$remote_addr",
        "$request_method",
        "$uri",  # the path alone: never $request, $request_uri or $args
        "$status",
        "$request_time",
        "$upstream_status",
    }
    # Every server names the format itself, or writes nothing: one without would inherit the
    # image's own, which writes the whole request line.
    for block in servers(conf):
        assert re.findall(r"access_log ([^;]+);", block) in (["off"], ["/dev/stdout mendari"])
    assert re.findall(r"access_log ([^;]+);", conf).count("/dev/stdout mendari") == 3
    # An error's line names the whole request line: only what stops the front is written.
    assert re.findall(r"error_log ([^;]+);", conf) == ["/dev/stderr crit"]
    # The database's log holds no statement and no parameter.
    command = site_compose()["services"]["postgres"]["command"]
    for setting in (
        "log_statement=none",
        "log_min_error_statement=panic",
        "log_parameter_max_length_on_error=0",
    ):
        assert setting in command, setting
    # The engine's own log is tested where it is written (tests/test_security_log.py); the
    # template turns on nothing that adds to it.
    engine = site_compose()["services"]["engine"]
    assert "--access-log" not in " ".join(engine["command"]) and "MENDARI_DEBUG" not in str(engine)


# -- the daily jobs, run for real with stand-ins for the engine and the database's tools ----------

# What the jobs show the engine, made up for these tests and marked, to search their output for.
CRON = "zq-jobs-secret-0123456789abcdef"
# `wget`, as the jobs call it: writes down what it was asked (never the secret itself, only
# whether it was the right one) and answers from the files the test wrote.
WGET = """#!/bin/sh
url= ; auth=none ; post=GET ; shown=no ; out=- ; sent=
while [ $# -gt 0 ]; do
    case $1 in
    --header) [ "$2" = "Authorization: Bearer $EXPECTED_SECRET" ] && auth=ok || auth=wrong; shift ;;
    --post-data) post=POST; shift ;;
    --post-file) post=POST; sent=$2; shift ;;
    -O) out=$2; shift ;;
    -T) shift ;;
    -S) shown=yes ;;
    http*) url=$1 ;;
    esac
    shift
done
path=${url#http://engine.test}
printf '%s %s %s\\n' "$post" "$path" "$auth" >>"$CALLS"
name=$(printf '%s' "${path%%\\?*}" | tr '/' '_')
# What was posted from a file, kept in turn: $name.sent.1, .2, ...
if [ -n "$sent" ]; then
    n=1
    while [ -e "$ANSWERS/$name.sent.$n" ]; do n=$((n + 1)); done
    cp "$sent" "$ANSWERS/$name.sent.$n"
fi
[ "$out" = - ] || exec >"$out"
[ -f "$ANSWERS/$name.fail" ] && exit 8
if [ -f "$ANSWERS/$name.unknown" ]; then  # an engine that has no such route, behind its sign-in
    [ "$shown" = yes ] && printf '  HTTP/1.1 401 Unauthorized\\n' >&2
    printf 'wget: server returned error: HTTP/1.1 401 Unauthorized\\n' >&2
    exit 1
fi
if [ -f "$ANSWERS/$name.refused" ]; then  # the route there, the secret refused
    case $path in
    *daily=2*) code='422 Unprocessable Content' ;;
    *) code='401 Unauthorized' ;;
    esac
    [ "$shown" = yes ] && printf '  HTTP/1.1 %s\\n' "$code" >&2
    printf 'wget: server returned error: HTTP/1.1 %s\\n' "$code" >&2
    exit 1
fi
if [ -f "$ANSWERS/$name.notfound" ]; then  # an engine that has no such route
    [ "$shown" = yes ] && printf '  HTTP/1.1 404 Not Found\\n' >&2
    printf 'wget: server returned error: HTTP/1.1 404 Not Found\\n' >&2
    exit 1
fi
# Busy this many times more (ADR-0029): busybox's wget, refused, shows the status line alone.
if [ -s "$ANSWERS/$name.busy" ] && [ "$(cat "$ANSWERS/$name.busy")" -gt 0 ]; then
    echo $(($(cat "$ANSWERS/$name.busy") - 1)) >"$ANSWERS/$name.busy"
    [ "$shown" = yes ] && printf '  HTTP/1.1 503 Service Unavailable\\n' >&2
    printf 'wget: server returned error: HTTP/1.1 503 Service Unavailable\\n' >&2
    exit 1
fi
[ "$shown" = yes ] && printf '  HTTP/1.1 200 OK\\n  content-type: application/json\\n' >&2
n=1  # answers in turn, a file each ($name.1, $name.2, ...), then the file's own
while [ -e "$ANSWERS/$name.given.$n" ]; do n=$((n + 1)); done
if [ -f "$ANSWERS/$name.$n" ]; then
    : >"$ANSWERS/$name.given.$n"
    cat "$ANSWERS/$name.$n"
    exit 0
fi
if [ -s "$ANSWERS/$name.seq" ]; then  # answers in turn, one a line, then the file's own
    head -n 1 "$ANSWERS/$name.seq"
    tail -n +2 "$ANSWERS/$name.seq" >"$ANSWERS/$name.rest"
    mv "$ANSWERS/$name.rest" "$ANSWERS/$name.seq"
    exit 0
fi
[ -f "$ANSWERS/$name" ] && cat "$ANSWERS/$name"
exit 0
"""
PG_DUMP = """#!/bin/sh
[ -f "$ANSWERS/pg_dump.fail" ] && exit 1
while [ $# -gt 0 ]; do
    case $1 in --file) printf 'a dump\\n' >"$2"; shift ;; esac
    shift
done
"""
PG_RESTORE = """#!/bin/sh
[ -f "$ANSWERS/pg_restore.fail" ] && exit 1
exit 0
"""
# `psql`, asked whether the audit trail holds a fork: answers with what the test wrote.
PSQL = """#!/bin/sh
printf 'psql %s\\n' "$*" >>"$CALLS"
[ -f "$ANSWERS/psql.fail" ] && exit 1
[ -f "$ANSWERS/psql.rows" ] && cat "$ANSWERS/psql.rows"
exit 0
"""
# The jobs' fake sleep advances no clock. Give each backup a distinct second,
# including a second run before a wall-clock second has passed.
BACKUP_CLOCK = """#!/bin/sh
if [ "$*" = "-u +%Y%m%dT%H%M%SZ" ]; then
    tick=$(cat "$ANSWERS/tick" 2>/dev/null || echo 0)
    echo $((tick + 1)) >"$ANSWERS/tick"
    printf '20261128T%06dZ\\n' "$tick"
else
    exec /bin/date "$@"
fi
"""
# `sleep` that sleeps nothing, writes down how long it was asked to, and stops the daily loop at
# its call number $STOP_AFTER, when set.
SLEEP = """#!/bin/sh
printf '%s\\n' "$1" >>"$SLEPT"
[ -n "${STOP_AFTER:-}" ] && [ "$(wc -l <"$SLEPT")" -ge "$STOP_AFTER" ] && kill -TERM "$PPID"
exit 0
"""
# `hostname`, the jobs container's name as the lock records it.
HOSTNAME = """#!/bin/sh
echo jobs-host
"""
# `sync`, which writes down what of the log's folder is there when it is called.
SYNC = """#!/bin/sh
log=$BACKUPS/log
tile=no ; keys=no ; checkpoint=no ; lines=0
[ -n "$(find "$log/tile" -type f 2>/dev/null)" ] && tile=yes
[ -f "$log/log-keys.json" ] && keys=yes
[ -f "$log/checkpoint" ] && checkpoint=yes
[ -f "$log/heads.jsonl" ] && lines=$(wc -l <"$log/heads.jsonl" | tr -d ' ')
printf 'sync tile=%s keys=%s lines=%s checkpoint=%s\\n' "$tile" "$keys" "$lines" "$checkpoint" \\
    >>"$SYNCED"
printf '%s\\n' "$*" >>"$SYNCED.args"
"""
HELD = {
    "_api_internal_retention": '{"inputs":0,"notes":0}',
    "_api_internal_checkpoint": '{"ok":true,"recorded":true,"signed":true}',
    "_api_internal_monitor": (
        '{"organizations":1,"alerting":0,"delivered":0,"not_delivered":0,"not_reached":0,'
        '"left":0,"monitored":1}'
    ),
    "_api_internal_backup": '{"recorded":true}',
}


def log_answer(result: str, files: dict[str, bytes] | None = None) -> bytes:
    """What the engine's export route answers (`server/scheduled_routes.py`): a tar of what to
    write in backups/log, and the result's line."""
    held = io.BytesIO()
    with tarfile.open(fileobj=held, mode="w", format=tarfile.USTAR_FORMAT) as archive:
        for name, data in {**(files or {}), "result": f"{result}\n".encode()}.items():
            member = tarfile.TarInfo(name)
            member.size = len(data)
            archive.addfile(member, io.BytesIO(data))
    return held.getvalue()


def monitor_answer(left: int, monitored: int, not_delivered: int = 0, started: int = 1) -> str:
    """What the engine's monitor answers (`server/scheduled_routes.py`): the day's organizations
    `left` and `monitored`, the alerts it could not deliver, and how many organizations this
    call `started` (none: another run holds every one left)."""
    return (
        f'{{"organizations":{started},"alerting":0,"delivered":0,"not_delivered":{not_delivered},'
        f'"not_reached":{left},"left":{left},"monitored":{monitored},"retried":{{"delivered":0}}}}'
    )


# `nc`, as the jobs call it on a 503: the readiness route's whole answer, body included.
NC = """#!/bin/sh
IFS= read -r line
printf '%s %s %s\\n' "$3" "$4" "$line" >>"$ANSWERS/ready.asked"
[ ! -f "$ANSWERS/ready" ] || cat "$ANSWERS/ready"
"""


class Jobs:
    """`deploy/site/jobs.sh` in a folder of its own, with stand-ins on its PATH."""

    def __init__(self, folder: Path):
        self.backups = folder / "backups"
        self.answers = folder / "answers"
        self.tools = folder / "tools"
        for made in (self.backups, self.answers, self.tools):
            made.mkdir()
        tools = {"wget": WGET, "pg_dump": PG_DUMP, "pg_restore": PG_RESTORE, "sleep": SLEEP}
        tools["nc"] = NC
        tools.update(psql=PSQL, hostname=HOSTNAME, sync=SYNC, date=BACKUP_CLOCK)
        for name, script in tools.items():
            tool = self.tools / name
            tool.write_text(script)
            tool.chmod(0o755)
        for name, body in HELD.items():
            (self.answers / name).write_text(body)
        (self.answers / LOG_ROUTE).write_bytes(log_answer("none"))
        self.calls = folder / "calls"
        self.slept = folder / "slept"
        self.ready_asked = self.answers / "ready.asked"
        self.synced_at = folder / "synced"

    def run(
        self, *command: str, stop_after: int | None = None, **more: str
    ) -> subprocess.CompletedProcess[str]:
        self.calls.write_text("")
        self.synced_at.write_text("")
        environment = {
            "PATH": f"{self.tools}{os.pathsep}{os.environ['PATH']}",
            "CRON_SECRET": CRON,
            "EXPECTED_SECRET": CRON,
            "ENGINE_URL": "http://engine.test",
            "BACKUPS": str(self.backups),
            "BACKUP_KEEP_DAYS": "14",
            "PGDATABASE": "mendari",
            "CALLS": str(self.calls),
            "ANSWERS": str(self.answers),
            "SLEPT": str(self.slept),
            "SYNCED": str(self.synced_at),
            **({} if stop_after is None else {"STOP_AFTER": str(stop_after)}),
            **more,
        }
        return subprocess.run(
            ["sh", str(SITE / "jobs.sh"), *command],
            env=environment,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )

    def asked(self) -> list[str]:
        return self.calls.read_text().splitlines()

    def status(self) -> str:
        return (self.backups / ".jobs-status").read_text().strip()

    def dumps(self) -> list[str]:
        """Every file in backups/ but the jobs' own, the log's export and an upgrade's note: a
        partial one too."""
        kept = sorted(p.name for p in self.backups.iterdir())
        own = (".jobs-", ".log-", ".archive-", "log")
        return [name for name in kept if not name.startswith(own) and name != ".upgrade"]

    def synced(self) -> list[str]:
        """What of the log's folder was there at each `sync`, this run."""
        return self.synced_at.read_text().splitlines() if self.synced_at.exists() else []

    def sleeps(self) -> list[int]:
        return [int(line) for line in self.slept.read_text().split()] if self.slept.exists() else []


EVERY_JOB = [
    "GET /api/health/live none",  # the engine answers at all (ADR-0029): no thread, no database
    "GET /api/internal/retention ok",
    "GET /api/internal/checkpoint ok",
    "GET /api/internal/monitor ok",
    "POST /api/internal/log/export?daily=1 ok",  # the log's export, the daily run's
    "POST /api/internal/backup?outcome=ok ok",
]
MINUTE_LOG = "POST /api/internal/log/export?daily=0 ok"  # the log's export, every minute


@posix
def test_the_daily_jobs_ask_the_engine_with_their_secret_and_back_the_database_up(
    tmp_path: Path,
) -> None:
    jobs = Jobs(tmp_path)
    ran = jobs.run("once")
    assert ran.returncode == 0, ran.stderr
    assert jobs.asked() == EVERY_JOB  # in order, each with the jobs' secret
    assert jobs.status() == "ok"
    (dump,) = jobs.dumps()
    assert re.fullmatch(r"mendari-\d{8}T\d{6}Z\.dump", dump)
    assert stat.S_IMODE((jobs.backups / dump).stat().st_mode) == 0o600  # its owner's alone
    assert "the daily jobs passed" in ran.stdout and ran.stderr == ""
    assert CRON not in ran.stdout + ran.stderr
    # A backup now, by hand: the same, reported to the engine.
    again = jobs.run("backup")
    assert again.returncode == 0 and jobs.asked() == ["POST /api/internal/backup?outcome=ok ok"]
    # Backups past their days are dropped; the newer ones stay.
    old = jobs.backups / "mendari-20200101T000000Z.dump"
    old.write_text("an old dump")
    os.utime(old, (0, 0))
    jobs.run("backup")
    assert old.name not in jobs.dumps() and dump in jobs.dumps()


@posix
@pytest.mark.parametrize("state", ["erasures_pending", "erasures_unknown"])
def test_the_jobs_name_the_recovery_journal_and_do_not_call_the_engine_busy(
    tmp_path: Path, state: str
) -> None:
    """Its 503 does not lift by asking again (ADR-0042), and only the readiness body says it."""
    jobs = Jobs(tmp_path)
    for job in ("retention", "checkpoint", "monitor", "log_export", "backup"):
        (jobs.answers / f"_api_internal_{job}.busy").write_text("99")
    (jobs.answers / "ready").write_text(
        'HTTP/1.1 503 Service Unavailable\r\n\r\n{"status":"unready","checks":'
        f'{{"database":"{state}"}}}}'
    )
    ran = jobs.run("once")
    assert ran.returncode == 1 and jobs.status() == "failed"
    assert jobs.asked().count("GET /api/internal/retention ok") == 1
    assert jobs.asked().count("POST /api/internal/log/export?daily=1 ok") == 1
    assert "because of the recovery journal" in ran.stderr and "busy" not in ran.stderr
    assert "engine.test 80 GET /api/health/ready HTTP/1.0" in jobs.ready_asked.read_text()


@posix
def test_the_jobs_name_the_journals_custodian_where_it_is_why_nothing_is_erased(
    tmp_path: Path,
) -> None:
    """The engine serves on and is ready: only retention is refused, and may be asked again."""
    jobs = Jobs(tmp_path)
    for job in ("retention", "checkpoint"):
        (jobs.answers / f"_api_internal_{job}.busy").write_text("99")
    (jobs.answers / "ready").write_text(
        'HTTP/1.1 200 OK\r\n\r\n{"status":"ready","checks":'
        '{"database":"ok","agents":"ok","journal":"unavailable"}}'
    )
    ran = jobs.run("once")
    assert ran.returncode == 1 and "FAILED: retention" in ran.stderr
    said = ran.stderr.splitlines()
    assert sum("recovery journal takes no erasure" in one for one in said) == 4
    assert not any("busy" in one and "retention" in one for one in said)
    assert sum("busy" in one and "checkpoint" in one for one in said) == 4


@posix
def test_the_daily_jobs_ask_a_busy_engine_again_then_say_it_failed(tmp_path: Path) -> None:
    """An engine too busy now answers 503 (ADR-0029: nothing was done, ask again). busybox's
    wget shows no header of a refusal, so the jobs wait the longest Retry-After Mendari gives,
    3 s, and ask again, five times in all; then the job fails as before, and the rest run. A
    refusal of any other kind is not asked again."""
    for folder in ("once", "stays", "other"):
        (tmp_path / folder).mkdir()
    jobs = Jobs(tmp_path / "once")
    (jobs.answers / "_api_internal_checkpoint.busy").write_text("2")
    ran = jobs.run("once")
    assert ran.returncode == 0, ran.stderr
    checkpoint = "GET /api/internal/checkpoint ok"
    assert jobs.asked() == [*EVERY_JOB[:2], checkpoint, checkpoint, *EVERY_JOB[2:]]
    assert jobs.sleeps() == [3, 3] and jobs.status() == "ok"
    assert "the engine was busy (HTTP 503)" in ran.stderr and "FAILED" not in ran.stderr
    stays = Jobs(tmp_path / "stays")
    (stays.answers / "_api_internal_retention.busy").write_text("99")
    ran = stays.run("once")
    assert ran.returncode == 1 and stays.status() == "failed"
    assert stays.asked().count("GET /api/internal/retention ok") == 5
    assert stays.sleeps() == [3, 3, 3, 3]
    assert "retention: kept inputs past their retention were not deleted" in ran.stderr
    assert stays.asked()[-4:] == EVERY_JOB[2:]  # the other jobs ran
    other = Jobs(tmp_path / "other")
    (other.answers / "_api_internal_monitor.fail").write_text("")  # not a 503
    ran = other.run("once")
    assert ran.returncode == 1 and other.asked().count("GET /api/internal/monitor ok") == 1
    assert other.sleeps() == []


@posix
def test_a_retention_whose_store_files_failed_says_which_part_failed(tmp_path: Path) -> None:
    """The engine's retention answers `store_files` `"failed"` when the kept inputs were purged
    and the agent store's unnamed files were not (`server/scheduled_routes.py`): the jobs say the
    inputs were deleted and name the store's files as what failed."""
    jobs = Jobs(tmp_path)
    (jobs.answers / "_api_internal_retention").write_text(
        '{"inputs":1,"notes":0,"store_files":"failed"}'
    )
    ran = jobs.run("once")
    assert ran.returncode == 1 and jobs.status() == "failed"
    assert "retention: kept inputs and notes past their retention were deleted" in ran.stdout
    assert "the agent store's unnamed files were not deleted" in ran.stderr
    assert "kept inputs past their retention were not deleted" not in ran.stderr
    assert jobs.asked() == EVERY_JOB  # the other jobs ran


@posix
@pytest.mark.parametrize("files", ["0", '"failed"'])
@pytest.mark.parametrize(
    ("part", "said"),
    [
        ("later_notes", "later note cleanup failed"),
        ("erased_datasets", "improvement dataset cleanup failed"),
        ("invitation_addresses", "invitation address cleanup failed"),
        ("store_uploads", "temporary upload cleanup failed"),
        ("idle_jobs", "idle evaluation job cleanup failed"),
        ("expired_access", "expired sign-in and token cleanup failed"),
    ],
)
def test_the_daily_jobs_name_a_cleanup_failure(
    tmp_path: Path, files: str, part: str, said: str
) -> None:
    jobs = Jobs(tmp_path)
    (jobs.answers / "_api_internal_retention").write_text(
        f'{{"inputs":1,"notes":0,"{part}":"failed","store_files":{files}}}'
    )
    ran = jobs.run("once")
    assert ran.returncode == 1 and jobs.status() == "failed"
    assert said in ran.stderr
    assert ran.stderr.count("cleanup failed") == 1
    assert ("unnamed files were not deleted" in ran.stderr) is (files != "0")
    assert "kept inputs and notes past their retention were deleted" in ran.stdout
    assert jobs.asked() == EVERY_JOB


@posix
def test_the_daily_jobs_wait_for_an_engine_before_liveness_on_its_health(tmp_path: Path) -> None:
    """A rollback runs an engine before 0.2.2 under these jobs: it has no /api/health/live (it
    answers 404), and the jobs ask /api/health, as they did."""
    jobs = Jobs(tmp_path)
    (jobs.answers / "_api_health_live.fail").write_text("")
    ran = jobs.run("once")
    assert ran.returncode == 0, ran.stderr
    assert jobs.asked() == ["GET /api/health/live none", "GET /api/health none", *EVERY_JOB[1:]]


@posix
def test_the_backup_an_upgrade_keeps_for_going_back_is_never_dropped(tmp_path: Path) -> None:
    """Going back across a migration is a restore of the backup the upgrade made before it, which
    its note names (`backups/.upgrade`, ADR-0028): past its days it stays, and the others go."""
    jobs = Jobs(tmp_path)
    noted = jobs.backups / "mendari-20200101T000000Z.dump"
    other = jobs.backups / "mendari-20200102T000000Z.dump"
    for old in (noted, other):
        old.write_text("an old dump")
        os.utime(old, (0, 0))
    (jobs.backups / ".upgrade").write_text(f"from=a\nto=b\nbackup={noted.name}\n")
    ran = jobs.run("backup")
    assert ran.returncode == 0, ran.stderr
    assert noted.name in jobs.dumps() and other.name not in jobs.dumps()
    # No note, or one that names no backup: every backup past its days goes, as before.
    (jobs.backups / ".upgrade").write_text("from=a\nto=b\nbackup=\n")
    jobs.run("backup")
    assert noted.name not in jobs.dumps()


@posix
@pytest.mark.parametrize(
    ("broken", "said", "reported"),
    [
        # The audit trail does not verify: the engine answered, and said so.
        (
            {"_api_internal_checkpoint": '{"ok":false,"recorded":false,"signed":false}'},
            "checkpoint: THE AUDIT TRAIL DOES NOT VERIFY",
            "ok",
        ),
        (
            {"_api_internal_checkpoint.fail": ""},
            "checkpoint: the audit trail was not checked",
            "ok",
        ),
        ({"_api_internal_retention.fail": ""}, "retention: kept inputs past their retention", "ok"),
        (
            {"_api_internal_monitor": monitor_answer(0, 1, not_delivered=1)},
            "monitor: an alert could not be delivered",
            "ok",
        ),
        ({"_api_internal_monitor.fail": ""}, "monitor: the agents were not checked", "ok"),
        ({"pg_dump.fail": ""}, "backup: the database could not be backed up", "failed"),
        # Written, and not readable: it never takes a backup's name.
        ({"pg_restore.fail": ""}, "backup: the database could not be backed up", "failed"),
    ],
)
def test_a_daily_job_that_fails_is_said_and_never_stops_the_others(
    tmp_path: Path, broken: dict[str, str], said: str, reported: str
) -> None:
    jobs = Jobs(tmp_path)
    for name, body in broken.items():
        (jobs.answers / name).write_text(body)
    ran = jobs.run("once")
    assert ran.returncode == 1  # the run failed, and says so to whoever started it
    assert f"FAILED: {said}" in ran.stderr and "the daily jobs FAILED" in ran.stderr
    assert jobs.status() == "failed"  # the container is unhealthy until a run passes
    # Every other job still ran, and the backup was reported as it ended.
    assert jobs.asked() == [*EVERY_JOB[:5], f"POST /api/internal/backup?outcome={reported} ok"]
    assert len(jobs.dumps()) == (1 if reported == "ok" else 0)  # never a partial backup
    assert CRON not in ran.stdout + ran.stderr
    # The next run that passes clears it.
    for name in broken:
        (jobs.answers / name).unlink()
    for name, body in HELD.items():
        (jobs.answers / name).write_text(body)
    assert jobs.run("once").returncode == 0 and jobs.status() == "ok"


@posix
def test_the_monitor_is_called_until_none_is_left_and_says_how_many(tmp_path: Path) -> None:
    """The engine keeps the day (ADR-0028): each call goes on where the last stopped, so the
    jobs call it until it says none is left, and say how many organizations were checked."""
    jobs = Jobs(tmp_path)
    turns = [monitor_answer(5, 3), monitor_answer(2, 6), monitor_answer(0, 8)]
    (jobs.answers / "_api_internal_monitor.seq").write_text("\n".join(turns) + "\n")
    ran = jobs.run("once")
    assert ran.returncode == 0, ran.stderr
    assert jobs.asked() == [*EVERY_JOB[:3], *["GET /api/internal/monitor ok"] * 3, *EVERY_JOB[4:]]
    assert "monitor: the agents of 8 organization(s) were checked for drift today" in ran.stdout
    assert "every agent was checked" not in ran.stdout + ran.stderr


@posix
def test_the_monitor_is_called_a_bounded_number_of_times_and_a_day_left_short_is_said(
    tmp_path: Path,
) -> None:
    jobs = Jobs(tmp_path)
    (jobs.answers / "_api_internal_monitor").write_text(monitor_answer(4, 9))
    ran = jobs.run("once")
    assert ran.returncode == 1  # a day the runs could not finish is the operator's to know
    asked = [call for call in jobs.asked() if call.startswith("GET /api/internal/monitor")]
    assert len(asked) == 6  # MONITOR_CALLS, then it stops
    assert (
        "FAILED: monitor: the agents of 9 organization(s) were checked for drift today, and 4 "
        "were not, after 6 calls" in ran.stderr
    )
    assert jobs.status() == "failed"
    assert jobs.sleeps() == []  # each call started some: the next goes on at once


@posix
def test_the_monitor_waits_for_organizations_another_run_holds(tmp_path: Path) -> None:
    """A call that starts no organization while some are left: another run holds them. A claim
    is taken again once it is five minutes old (a run that crashed left it), so the jobs wait a
    minute before each call that follows, five minutes in all at most, instead of spending
    their calls at once and reporting the day short."""
    jobs = Jobs(tmp_path)
    turns = [
        monitor_answer(3, 2, started=2),
        monitor_answer(3, 2, started=0),
        monitor_answer(3, 2, started=0),
        monitor_answer(0, 5, started=3),  # the claims were taken again
    ]
    (jobs.answers / "_api_internal_monitor.seq").write_text("\n".join(turns) + "\n")
    ran = jobs.run("once")
    assert ran.returncode == 0, ran.stderr
    assert jobs.sleeps() == [60, 60]  # after each call that started none, and only then
    monitor = [call for call in jobs.asked() if call.startswith("GET /api/internal/monitor")]
    assert len(monitor) == 4
    assert "the agents of 5 organization(s) were checked for drift today, and none is left" in (
        ran.stdout
    )
    # Held for good: a minute between calls, five minutes in all, then the day is said short.
    (tmp_path / "held").mkdir()
    held = Jobs(tmp_path / "held")
    (held.answers / "_api_internal_monitor").write_text(monitor_answer(3, 2, started=0))
    stuck = held.run("once")
    assert stuck.returncode == 1
    assert held.sleeps() == [60] * 5
    assert len([c for c in held.asked() if c.startswith("GET /api/internal/monitor")]) == 6
    assert (
        "FAILED: monitor: the agents of 2 organization(s) were checked for drift today, and 3 "
        "were not, after 6 calls" in stuck.stderr
    )


@posix
def test_the_jobs_loop_exports_the_log_every_minute_and_runs_the_day_when_it_is_due(
    tmp_path: Path,
) -> None:
    """A restart of the machine does not run the day's jobs again, nor send an alert twice: they
    wait for what is left of the day since the last run, and the log is exported every minute
    meanwhile (ADR-0039, point 6)."""
    jobs = Jobs(tmp_path)
    assert jobs.run("once").returncode == 0
    ran = jobs.run("daily", stop_after=3)  # the stand-in `sleep` stops the loop at its third
    assert jobs.sleeps() == [60, 60, 60]
    told = re.search(r"the next run is in (\d+) s", ran.stdout)
    assert told is not None and 86300 < int(told.group(1)) <= 86400
    assert jobs.asked() == [MINUTE_LOG] * 3  # the log only: the day is not due
    # With no run on record the day's jobs run at once, then the log each minute.
    (tmp_path / "fresh").mkdir()
    fresh = Jobs(tmp_path / "fresh")
    fresh.run("daily", stop_after=3)
    assert fresh.sleeps() == [60, 60, 60]
    assert fresh.asked() == [*EVERY_JOB, MINUTE_LOG, MINUTE_LOG]


LOG_ROUTE = "_api_internal_log_export"
JOBS_SECRET = "zq-jobs-secret-0123456789abcdef"


def engine_answer(target: str, sent: bytes, daily: bool = False) -> bytes:
    """The real engine's answer to what jobs.sh sent (its scheduled route, on `target`)."""
    with pytest.MonkeyPatch.context() as patched:
        patched.setenv("CRON_SECRET", JOBS_SECRET)
        app = create_app(db_path=target)
        with TestClient(app) as client:
            answer = client.post(
                f"/api/internal/log/export?daily={int(daily)}",
                content=sent,
                headers={"authorization": f"Bearer {JOBS_SECRET}"},
            )
    assert answer.status_code == 200, answer.text
    return answer.content


def logged(target: str, count: int) -> None:
    """`count` events chained, and a head signed over every one."""
    from mendari.core.audit import AuditStore
    from mendari.core.log.integrator import Integrator
    from tests.test_log_integrator import chained

    with AuditStore(target) as store:
        chained(store, count)
        integrator = Integrator(store, bytes(range(32)))
        while integrator.turn().more:
            pass


@posix
def test_the_log_is_written_to_backups_as_the_engine_answers_and_verifies(
    tmp_path: Path,
) -> None:
    from mendari import log_format
    from tests.support.log_tables import trusted

    target = str(tmp_path / "engine.db")
    logged(target, 300)
    jobs = Jobs(tmp_path)
    (jobs.answers / f"{LOG_ROUTE}.1").write_bytes(engine_answer(target, b""))
    ran = jobs.run("log")
    assert ran.returncode == 0, ran.stderr
    assert jobs.asked() == [MINUTE_LOG]
    assert (jobs.answers / f"{LOG_ROUTE}.sent.1").read_bytes() == b""  # no export yet
    folder = jobs.backups / "log"
    assert re.search(r"log: appended \S+ 301 \S+ \d+", ran.stdout), ran.stdout  # the head line
    assert (jobs.backups / ".log-status").read_text().strip() == "ok"
    files = {
        str(path.relative_to(folder)): path.read_bytes()
        for path in folder.rglob("*")
        if path.is_file()
    }
    assert "result" not in files and "append" not in files  # the answer's own, not the folder's
    report = log_format.verify_log(files, trusted(target, bytes(range(32))))
    assert (report.leaves, report.heads) == (301, 1)
    # Then: what it sends is the last line exported and the keys, and the folder only grows.
    before = (folder / "heads.jsonl").read_bytes()
    logged(target, 300)
    sent = before.splitlines(keepends=True)[-1] + (folder / "log-keys.json").read_bytes()
    (jobs.answers / f"{LOG_ROUTE}.2").write_bytes(engine_answer(target, sent))
    again = jobs.run("log")
    assert again.returncode == 0, again.stderr
    assert (jobs.answers / f"{LOG_ROUTE}.sent.2").read_bytes() == sent
    assert (folder / "heads.jsonl").read_bytes().startswith(before)
    files = {
        str(path.relative_to(folder)): path.read_bytes()
        for path in folder.rglob("*")
        if path.is_file()
    }
    assert log_format.verify_log(files, trusted(target, bytes(range(32)))).heads == 2
    # Nothing new: nothing said, nothing written.
    (jobs.answers / f"{LOG_ROUTE}.3").write_bytes(
        engine_answer(
            target,
            (folder / "heads.jsonl").read_bytes().splitlines(keepends=True)[-1]
            + (folder / "log-keys.json").read_bytes(),
        )
    )
    quiet = jobs.run("log")
    assert quiet.returncode == 0 and "log:" not in quiet.stdout + quiet.stderr


@posix
def test_a_refused_export_is_said_and_marks_the_jobs_unhealthy(tmp_path: Path) -> None:
    jobs = Jobs(tmp_path)
    (jobs.answers / LOG_ROUTE).write_bytes(log_answer("refused fork 26"))
    ran = jobs.run("log")
    assert ran.returncode == 1
    assert "FAILED: log: THE LOG'S EXPORT WAS REFUSED (fork at 26)" in ran.stderr
    assert "incident-runbook" in ran.stderr
    assert (jobs.backups / ".log-status").read_text().strip() == "failed"
    assert not (jobs.backups / "log" / "checkpoint").exists()
    # The next export that passes makes the container well again.
    (jobs.answers / LOG_ROUTE).write_bytes(log_answer("none"))
    assert jobs.run("log").returncode == 0
    assert (jobs.backups / ".log-status").read_text().strip() == "ok"


@posix
def test_an_export_that_would_change_a_written_file_writes_nothing(tmp_path: Path) -> None:
    jobs = Jobs(tmp_path)
    folder = jobs.backups / "log"
    (folder / "tile" / "0").mkdir(parents=True)
    (folder / "tile" / "0" / "000.p").mkdir()
    (folder / "tile" / "0" / "000.p" / "3").write_bytes(b"a" * 96)
    (folder / "heads.jsonl").write_text('{"note":"the one before"}\n')
    (folder / "checkpoint").write_text("the one before")
    answer = log_answer(
        "appended engine.example/log 3 AAAA 1",
        {
            "tile/0/000.p/3": b"b" * 96,
            "log-keys.json": b"{}",
            "checkpoint": b"a new one",
            "append": b'{"note":"a new one"}\n',
        },
    )
    (jobs.answers / LOG_ROUTE).write_bytes(answer)
    ran = jobs.run("log")
    assert ran.returncode == 1 and "tile/0/000.p/3" in ran.stderr
    assert (folder / "tile" / "0" / "000.p" / "3").read_bytes() == b"a" * 96
    assert (folder / "heads.jsonl").read_text() == '{"note":"the one before"}\n'
    assert (folder / "checkpoint").read_text() == "the one before"
    assert not (folder / "log-keys.json").exists()


@posix
def test_a_folder_of_another_log_is_kept_apart_and_a_new_one_begun(tmp_path: Path) -> None:
    """After `mendari log reopen` (a restore): the engine signs a log of another name, so the
    export of the old one is kept as it is, beside, and the new one exported anew."""
    jobs = Jobs(tmp_path)
    folder = jobs.backups / "log"
    folder.mkdir()
    (folder / "heads.jsonl").write_text('{"note":"the old log"}\n')
    (jobs.answers / f"{LOG_ROUTE}.1").write_bytes(log_answer("another-log"))
    files = {"log-keys.json": b"{}", "checkpoint": b"new", "append": b'{"note":"new"}\n'}
    (jobs.answers / f"{LOG_ROUTE}.2").write_bytes(log_answer("appended o 1 AAAA 1", files))
    ran = jobs.run("log")
    assert ran.returncode == 0, ran.stderr
    (kept,) = [p for p in jobs.backups.iterdir() if p.name.startswith("log-before-")]
    assert (kept / "heads.jsonl").read_text() == '{"note":"the old log"}\n'
    assert (folder / "heads.jsonl").read_text() == '{"note":"new"}\n'
    assert (jobs.answers / f"{LOG_ROUTE}.sent.2").read_bytes() == b""  # asked anew
    assert f"kept as backups/{kept.name}" in ran.stderr  # the operator's to know


@posix
def test_one_export_at_a_time_and_a_lock_a_killed_run_left_is_taken(tmp_path: Path) -> None:
    """The loop's export and one run by hand (`jobs.sh log`) never write the folder together:
    the second waits a minute for the first, then fails; a lock that names no holder and is older
    than twice the export's patience was left by a run that was killed, and is taken."""
    jobs = Jobs(tmp_path)
    lock = jobs.backups / ".log-lock"
    lock.mkdir()
    held = jobs.run("log")
    assert held.returncode == 1 and "another export held backups/log" in held.stderr
    assert jobs.sleeps() == [1] * 60 and jobs.asked() == []
    assert (jobs.backups / ".log-status").read_text().strip() == "failed"
    left = lock.stat().st_mtime - 32 * 60
    os.utime(lock, (left, left))
    taken = jobs.run("log")
    assert taken.returncode == 0, taken.stderr
    assert jobs.asked() == [MINUTE_LOG] and not lock.exists()


@posix
def test_a_folder_set_apart_after_a_restore_is_said_on_stderr(tmp_path: Path) -> None:
    """Setting the old export apart is the operator's to know: said where failures are."""
    jobs = Jobs(tmp_path)
    folder = jobs.backups / "log"
    folder.mkdir()
    (folder / "heads.jsonl").write_text('{"note":"the old log"}\n')
    (jobs.answers / f"{LOG_ROUTE}.1").write_bytes(log_answer("another-log"))
    ran = jobs.run("log")
    assert ran.returncode == 0, ran.stderr
    assert "holds the export of another log" in ran.stderr and "kept as backups/" in ran.stderr


@posix
def test_a_torn_last_line_is_said_as_such_and_nothing_is_asked(tmp_path: Path) -> None:
    """A crash or a full disk in the middle of the line's append leaves it with no end: the jobs
    say so, with the runbook's repair, and send nothing the engine would refuse as malformed."""
    jobs = Jobs(tmp_path)
    folder = jobs.backups / "log"
    folder.mkdir()
    (folder / "heads.jsonl").write_bytes(b'{"note":"whole"}\n{"note":"localhost/mendari/lo')
    ran = jobs.run("log")
    assert ran.returncode == 1
    assert "FAILED: log: backups/log/heads.jsonl ends in a torn line" in ran.stderr
    assert "incident-runbook" in ran.stderr and "REFUSED" not in ran.stderr
    assert jobs.asked() == []
    assert (jobs.backups / ".log-status").read_text().strip() == "failed"
    assert (folder / "heads.jsonl").read_bytes().endswith(b"/lo")  # never cut by the jobs


@posix
def test_a_file_cut_short_is_said_as_such_and_nothing_is_written(tmp_path: Path) -> None:
    jobs = Jobs(tmp_path)
    folder = jobs.backups / "log"
    (folder / "tile" / "0" / "000.p").mkdir(parents=True)
    (folder / "tile" / "0" / "000.p" / "3").write_bytes(b"")  # renamed in, lost to a power cut
    (folder / "heads.jsonl").write_text('{"note":"the one before"}\n')
    answer = log_answer(
        "same engine.example/log 3 AAAA 1",
        {"tile/0/000.p/3": b"b" * 96, "log-keys.json": b"{}", "checkpoint": b"the one before"},
    )
    (jobs.answers / LOG_ROUTE).write_bytes(answer)
    ran = jobs.run("log")
    assert ran.returncode == 1
    assert "tile/0/000.p/3 in backups/log is cut short" in ran.stderr
    assert "would change" not in ran.stderr
    assert (folder / "tile" / "0" / "000.p" / "3").read_bytes() == b""


@posix
def test_the_folder_reaches_the_disk_in_the_specs_order(tmp_path: Path) -> None:
    """The tiles and the keys are synced before the line that covers them, the line before
    `checkpoint`; and an export that changes nothing syncs nothing."""
    jobs = Jobs(tmp_path)
    folder = jobs.backups / "log"
    folder.mkdir()
    (folder / "heads.jsonl").write_text('{"note":"the one before"}\n')
    files = {
        "tile/0/000.p/3": b"b" * 96,
        "log-keys.json": b"{}",
        "checkpoint": b"a new one",
        "append": b'{"note":"a new one"}\n',
    }
    (jobs.answers / f"{LOG_ROUTE}.1").write_bytes(
        log_answer("appended engine.example/log 3 AAAA 1", files)
    )
    ran = jobs.run("log")
    assert ran.returncode == 0, ran.stderr
    assert jobs.synced() == [
        "sync tile=yes keys=yes lines=1 checkpoint=no",
        "sync tile=yes keys=yes lines=2 checkpoint=no",
        "sync tile=yes keys=yes lines=2 checkpoint=yes",
    ]
    files.pop("append")
    (jobs.answers / f"{LOG_ROUTE}.2").write_bytes(
        log_answer("same engine.example/log 3 AAAA 1", files)
    )
    again = jobs.run("log")
    assert again.returncode == 0, again.stderr
    assert jobs.synced() == []


@posix
def test_the_line_is_appended_after_a_sync_even_when_this_run_wrote_no_tile(
    tmp_path: Path,
) -> None:
    """Tiles an earlier run renamed in and was killed before it synced (`docker compose stop`)
    are there with the bytes this run would write: the line that covers them is still appended
    only after a sync, never carried down to the disk with them by the same one. Each sync is of
    the folder's filesystem only."""
    jobs = Jobs(tmp_path)
    folder = jobs.backups / "log"
    (folder / "tile" / "0" / "000.p").mkdir(parents=True)
    (folder / "tile" / "0" / "000.p" / "3").write_bytes(b"b" * 96)
    (folder / "log-keys.json").write_bytes(b"{}")
    (folder / "heads.jsonl").write_text('{"note":"the one before"}\n')
    files = {
        "tile/0/000.p/3": b"b" * 96,
        "log-keys.json": b"{}",
        "checkpoint": b"a new one",
        "append": b'{"note":"a new one"}\n',
    }
    (jobs.answers / LOG_ROUTE).write_bytes(
        log_answer("appended engine.example/log 3 AAAA 1", files)
    )
    ran = jobs.run("log")
    assert ran.returncode == 0, ran.stderr
    assert jobs.synced() == [
        "sync tile=yes keys=yes lines=1 checkpoint=no",
        "sync tile=yes keys=yes lines=2 checkpoint=no",
        "sync tile=yes keys=yes lines=2 checkpoint=yes",
    ]
    scoped = (tmp_path / "synced.args").read_text().splitlines()
    assert scoped == [f"-f {folder}"] * 3


@posix
def test_the_jobs_loop_takes_at_once_a_lock_a_recreated_container_left(tmp_path: Path) -> None:
    """The loop is the jobs container's first process, and the only one that exports but a run by
    hand in the same container: a lock that names another container (the one `compose up`
    recreated) was left by a container gone, and the loop takes it at once. A run by hand still
    waits for it."""
    jobs = Jobs(tmp_path)
    assert jobs.run("once").returncode == 0  # the day is not due: the loop exports the log
    lock = jobs.backups / ".log-lock"
    lock.mkdir()
    (lock / "holder").write_text("an-older-container 1 46349044\n")
    held = jobs.run("log")
    assert held.returncode == 1 and "another export held backups/log" in held.stderr
    jobs.slept.unlink()
    jobs.run("daily", stop_after=1)
    assert jobs.sleeps() == [60] and jobs.asked() == [MINUTE_LOG] and not lock.exists()


@posix
def test_a_lock_whose_holder_is_gone_is_taken_at_once_and_a_live_ones_is_not(
    tmp_path: Path,
) -> None:
    """The lock names its holder (this machine's name, its process): one left by a run killed
    with its container (a restart) is taken at once; one whose holder lives is waited for, and
    taken only past the export's own patience, never from a slow export."""
    jobs = Jobs(tmp_path)
    lock = jobs.backups / ".log-lock"
    lock.mkdir()
    gone = subprocess.run(["sh", "-c", "echo $$"], capture_output=True, text=True, check=True)
    (lock / "holder").write_text(f"jobs-host {gone.stdout.strip()} -\n")
    taken = jobs.run("log")
    assert taken.returncode == 0, taken.stderr
    assert jobs.sleeps() == [] and jobs.asked() == [MINUTE_LOG] and not lock.exists()
    # A live holder, eleven minutes in (an export may wait PATIENCE, fifteen): waited for.
    lock.mkdir()
    (lock / "holder").write_text(f"jobs-host {os.getpid()} -\n")
    left = lock.stat().st_mtime - 11 * 60
    os.utime(lock, (left, left))
    held = jobs.run("log")
    assert held.returncode == 1 and "another export held backups/log" in held.stderr
    assert jobs.asked() == [] and lock.exists()
    # Past twice the patience it is taken, whoever holds it.
    left = lock.stat().st_mtime - 32 * 60
    os.utime(lock, (left, left))
    assert jobs.run("log").returncode == 0 and not lock.exists()


def copy_off_script() -> str:
    """The nightly copy of the log's folder off the machine, as docs/operations/log-export.md
    shows it."""
    text = (ROOT / "docs" / "operations" / "log-export.md").read_text()
    part = text.split("## Copying it off the machine", 1)[1]
    found = re.search(r"```bash\n(#!/bin/sh\n.*?)```", part, re.S)
    assert found is not None, "the copy's script is in the guide"
    return found.group(1)


def copy_off(
    tmp_path: Path, site: Path, copy: Path
) -> Callable[..., subprocess.CompletedProcess[str]]:
    """The guide's nightly copy from `site` to `copy`, with `mendari` a stand-in that writes
    down the folder it verified and exits `verify` (0 by default)."""
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "mendari").write_text(
        '#!/bin/sh\necho "mendari $*" >>"$VERIFIED"\nexit "${VERIFY_RC:-0}"\n'
    )
    (tools / "mendari").chmod(0o755)
    script = copy_off_script()
    script = script.replace(
        "SITE=mendari-host:/srv/mendari/deploy/site/backups/log", f"SITE={site}"
    )
    script = script.replace("COPY=/srv/mendari-copies/log", f"COPY={copy}")

    def nightly(verify: int = 0) -> subprocess.CompletedProcess[str]:
        environment = {
            "PATH": f"{tools}{os.pathsep}{os.environ['PATH']}",
            "VERIFIED": str(tmp_path / "verified"),
            "VERIFY_RC": str(verify),
        }
        return subprocess.run(
            ["sh", "-c", script], env=environment, capture_output=True, text=True, check=False
        )

    return nightly


def folder_of(path: Path) -> dict[str, bytes]:
    """Every file under `path`, by its path there."""
    return {
        found.relative_to(path).as_posix(): found.read_bytes()
        for found in sorted(path.rglob("*"))
        if found.is_file()
    }


@posix
@pytest.mark.skipif(shutil.which("rsync") is None, reason="rsync is not installed here")
def test_the_documented_copy_off_the_machine_installs_nothing_it_has_not_checked(
    tmp_path: Path,
) -> None:
    """The nightly copy changes the copy only once the site's folder, staged beside it, extends
    the copy's and verifies: a site with no export yet is passed over; a torn line (a power cut
    on the site) is never installed, and once the runbook repaired it the copy goes on; a key
    document cut on the site is refused; a restore's new log is refused, and none of its tiles
    reaches the copy."""
    site, copy = tmp_path / "site", tmp_path / "copy" / "log"
    site.mkdir()
    nightly = copy_off(tmp_path, site, copy)
    empty = nightly()
    assert empty.returncode == 0, empty.stderr
    assert "no head exported yet" in empty.stdout
    (site / "tile" / "0").mkdir(parents=True)
    (site / "tile" / "0" / "000").write_bytes(b"OLD0")
    (site / "heads.jsonl").write_text('{"note":"one"}\n')
    (site / "checkpoint").write_text("one")
    keys = {"format": "mendari.log-keys/1", "introductions": ["root", "rotated-in"]}
    (site / "log-keys.json").write_text(json.dumps(keys))
    assert nightly().returncode == 0
    night_one = folder_of(copy)
    # A torn line on the site: refused by the check of the staged folder, never installed.
    with (site / "heads.jsonl").open("a") as heads_file:
        heads_file.write('{"note":"o\\n2\\nBB')
    torn = nightly(verify=1)
    assert torn.returncode == 1 and "the copy is kept as it was" in torn.stderr
    assert folder_of(copy) == night_one
    # Repaired as the runbook says (the torn line cut), then a new head appended: taken.
    whole = (site / "heads.jsonl").read_text().rsplit("\n", 1)[0] + "\n"
    (site / "heads.jsonl").write_text(whole + '{"note":"two"}\n')
    assert nightly().returncode == 0
    assert (copy / "heads.jsonl").read_text() == '{"note":"one"}\n{"note":"two"}\n'
    night_three = folder_of(copy)
    # A key document cut on the site: refused, the copy's kept.
    (site / "log-keys.json").write_text(json.dumps({**keys, "introductions": ["root"]}))
    cut = nightly()
    assert cut.returncode == 1 and "log-keys.json" in cut.stderr
    assert folder_of(copy) == night_three
    (site / "log-keys.json").write_text(json.dumps(keys))
    # A restore: the old log set aside on the site, a new one begun. Refused, and none of the
    # new log's files mixed into the copy.
    site.rename(tmp_path / "log-before-x")
    (site / "tile" / "0").mkdir(parents=True)
    (site / "tile" / "0" / "000").write_bytes(b"NEW0")
    (site / "tile" / "0" / "001").write_bytes(b"NEW1")
    (site / "heads.jsonl").write_text('{"note":"new"}\n')
    (site / "checkpoint").write_text("new")
    (site / "log-keys.json").write_text(json.dumps(keys))
    restored = nightly()
    assert restored.returncode == 1 and "does not extend the copy's" in restored.stderr
    assert folder_of(copy) == night_three
    assert not [p for p in copy.parent.iterdir() if p.name != "log"]  # nothing left staged


@posix
@pytest.mark.skipif(shutil.which("rsync") is None, reason="rsync is not installed here")
def test_the_documented_copy_off_the_machine_never_takes_a_rewritten_head(tmp_path: Path) -> None:
    """The guide's nightly copy keeps what the last one held: a heads.jsonl rewritten on the
    machine is refused and said, a changed tile never replaces the copy's, and lines appended and
    new files are taken."""
    site, copy = tmp_path / "site", tmp_path / "copy" / "log"
    (site / "tile" / "0").mkdir(parents=True)
    (site / "tile" / "0" / "000").write_bytes(b"a" * 64)
    (site / "heads.jsonl").write_text('{"note":"one"}\n')
    (site / "checkpoint").write_text("one")
    (site / "log-keys.json").write_text("{}")
    nightly = copy_off(tmp_path, site, copy)

    first = nightly()
    assert first.returncode == 0, first.stderr
    assert (copy / "heads.jsonl").read_text() == '{"note":"one"}\n'
    assert (copy / "tile" / "0" / "000").read_bytes() == b"a" * 64
    # A night later: a line appended and a new tile, both taken.
    with (site / "heads.jsonl").open("a") as heads_file:
        heads_file.write('{"note":"two"}\n')
    (site / "tile" / "0" / "001").write_bytes(b"c" * 64)
    assert nightly().returncode == 0
    assert (copy / "heads.jsonl").read_text() == '{"note":"one"}\n{"note":"two"}\n'
    assert (copy / "tile" / "0" / "001").exists()
    # Root on the machine rewrites heads.jsonl and a tile: refused, said, the copy as it was.
    (site / "heads.jsonl").write_text('{"note":"forged"}\n')
    (site / "tile" / "0" / "000").write_bytes(b"b" * 64)
    forged = nightly()
    assert forged.returncode == 1
    assert "does not extend the copy's" in forged.stderr
    assert (copy / "heads.jsonl").read_text() == '{"note":"one"}\n{"note":"two"}\n'
    assert (copy / "tile" / "0" / "000").read_bytes() == b"a" * 64
    assert (tmp_path / "verified").read_text().count("mendari log verify --dir") == 2


@posix
@pytest.mark.parametrize("answer", ["notfound", "unknown"])
def test_an_engine_that_exports_no_log_is_passed_over_quietly(tmp_path: Path, answer: str) -> None:
    """A rollback runs an engine before 0.5.0 under these jobs: it has no such route, and answers
    404, or 401 as it asks to sign in for a route it does not know (0.2.0 does), and 401 again
    to the question only an engine with the route answers 422."""
    jobs = Jobs(tmp_path)
    (jobs.answers / f"{LOG_ROUTE}.{answer}").write_text("")
    ran = jobs.run("log")
    assert ran.returncode == 0 and ran.stdout + ran.stderr == ""
    assert not (jobs.backups / "log").exists() or not any((jobs.backups / "log").iterdir())
    assert jobs.run("once").returncode == 0 and jobs.status() == "ok"


@posix
def test_an_engine_that_refuses_the_secret_for_the_log_fails_the_export(tmp_path: Path) -> None:
    """An engine with the route that answers 401 refused the secret: said, and unhealthy."""
    jobs = Jobs(tmp_path)
    (jobs.answers / f"{LOG_ROUTE}.refused").write_text("")
    ran = jobs.run("log")
    assert ran.returncode == 1
    assert "the engine refused the jobs' secret for the log's export" in ran.stderr
    assert (jobs.backups / ".log-status").read_text().strip() == "failed"
    assert jobs.asked() == [
        "POST /api/internal/log/export?daily=0 ok",
        "POST /api/internal/log/export?daily=2 none",
    ]


@posix
def test_the_fork_check_before_an_upgrade_is_read_only_and_fails_on_a_fork(
    tmp_path: Path,
) -> None:
    """Two events chained after the same one: a version whose start gives the chain its unique
    index cannot take such a database (the incident runbook), so an upgrade asks first."""
    jobs = Jobs(tmp_path)
    clean = jobs.run("forks")
    assert clean.returncode == 0 and "no fork in the audit trail" in clean.stdout
    (asked,) = jobs.asked()
    assert "BEGIN READ ONLY; SELECT 1 FROM audit_events GROUP BY prev_hash" in asked
    assert asked.rstrip().endswith("ROLLBACK;") and "ON_ERROR_STOP=1" in asked
    (jobs.answers / "psql.rows").write_text("1\n")
    forked = jobs.run("forks")
    assert forked.returncode == 1 and "THE AUDIT TRAIL HOLDS A FORK" in forked.stderr
    (jobs.answers / "psql.fail").write_text("")
    unread = jobs.run("forks")  # a database that cannot be asked is not a database that passed
    assert unread.returncode == 1 and "could not be read for forks" in unread.stderr
    # An upgrade runs both checks before anything is stopped or migrated: the order of its
    # calls is tested below (test_an_upgrade_that_migrates_...).


@posix
def test_the_restored_database_takes_the_live_ones_place_in_one_transaction(
    tmp_path: Path,
) -> None:
    """Both names change together. A lost acknowledgement still needs independent readback."""
    jobs = Jobs(tmp_path)
    ran = jobs.run("swap", "mendari_restore_1", "mendari_before_1", "123-42", "123-43")
    assert ran.returncode == 0, ran.stderr
    (asked,) = jobs.asked()
    assert "--single-transaction" in asked and "ON_ERROR_STOP=1" in asked
    assert in_order(
        asked,
        "pg_advisory_xact_lock",
        "pg_control_system()",
        "123-42",
        "123-43",
        'ALTER DATABASE "mendari" RENAME TO "mendari_before_1"',
        'ALTER DATABASE "mendari_restore_1" RENAME TO "mendari"',
    )


@posix
def test_the_jobs_take_only_the_names_a_restore_makes(tmp_path: Path) -> None:
    jobs = Jobs(tmp_path)
    for command in (
        ["restore-into", "mendari; DROP DATABASE mendari", "mendari-20261124T000000Z.dump"],
        ["restore-into", "mendari_restore_1", "../../etc/passwd"],
        ["restore-into", "mendari_restore_1", "other.dump"],
        ["swap", "Mendari", "mendari_before_1"],
        ["swap", "mendari_restore_1", "mendari_before_1"],
        ["swap", "mendari_restore_1", "mendari_before_1", "12-34", "12-34"],
        ["swap", "mendari_restore_1", "mendari_before_1", "12-34", "12-35'"],
        ["swap", "mendari_restore_1", 'x" OWNER TO postgres; --'],
        ["drop", "a b"],
        ["drop", ""],
        ["nonsense"],
    ):
        ran = jobs.run(*command)
        assert ran.returncode == 2, command
        assert jobs.asked() == [] and jobs.dumps() == []


# -- the script: what it refuses before it touches anything ---------------------------------------

# `docker`, as the script calls it: answers that it is there, writes down what it was asked,
# and does nothing; asked to start the services, it fails as $UP_FAILS says, when set.
DOCKER = """#!/bin/sh
printf '%s\\n' "$*" >>"$CALLS"
case "$*" in
*"compose version"*|info) exit 0 ;;
*" ps "*) exit 0 ;;
*" up -d"*) [ -z "${UP_FAILS:-}" ] || { printf '%s\\n' "$UP_FAILS" >&2; exit 1; } ;;
esac
exit 0
"""


class Script:
    """A copy of the template in a folder of its own, with a stand-in `docker` on its PATH."""

    def __init__(self, folder: Path, *, docker: bool = True):
        self.site = folder / "site"
        shutil.copytree(SITE, self.site, ignore=shutil.ignore_patterns(*INSTALLED))
        self.tools = folder / "tools"
        self.tools.mkdir()
        self.calls = folder / "calls"
        self.calls.write_text("")
        self.system = f"/usr/bin{os.pathsep}/bin"
        if docker:
            tool = self.tools / "docker"
            tool.write_text(DOCKER)
            tool.chmod(0o755)
        elif shutil.which("docker", path=self.system):
            # A machine with Docker among the system's own tools (a CI runner): every one of
            # them but that, by link, so the script finds no Docker here either.
            bare = folder / "system"
            bare.mkdir()
            for directory in ("/bin", "/usr/bin"):
                for found in Path(directory).iterdir():
                    link = bare / found.name
                    if not found.name.startswith("docker") and not link.is_symlink():
                        link.symlink_to(found)
            self.system = str(bare)

    def run(self, *command: str, stdin: str = "", **more: str) -> subprocess.CompletedProcess[str]:
        # Only the stand-in and the system's own tools: never a real Docker.
        environment = {
            "PATH": f"{self.tools}{os.pathsep}{self.system}",
            "CALLS": str(self.calls),
            "HOME": str(self.site.parent),
            "TMPDIR": str(self.site.parent),
            **more,
        }
        return subprocess.run(
            ["sh", str(self.site / "mendari-site"), *command],
            env=environment,
            capture_output=True,
            text=True,
            input=stdin,
            timeout=60,
            check=False,
        )

    def docker_calls(self) -> list[str]:
        return self.calls.read_text().splitlines()

    def installed(self, **values: str) -> None:
        settings = {"MENDARI_IMAGE": "mendari-engine:site-0123456789ab", **values}
        (self.site / ".env").write_text("".join(f"{k}={v}\n" for k, v in settings.items()))


@posix
def test_the_scripts_are_posix_shell_that_can_be_run() -> None:
    for name in ("mendari-site", "jobs.sh", "archive.sh"):
        script = SITE / name
        lines = script.read_text().splitlines()
        assert lines[0] == "#!/bin/sh" and lines[1] == "# SPDX-License-Identifier: Apache-2.0"
        assert os.access(script, os.X_OK), f"{name} is not executable"
        checked = subprocess.run(["sh", "-n", str(script)], capture_output=True, text=True)
        assert checked.returncode == 0, checked.stderr
        text = script.read_text()
        assert "[[" not in text and "function " not in text  # nothing a POSIX shell lacks
        assert "set -eu" in text or "set -u" in text


@posix
def test_the_script_lists_its_commands_and_refuses_one_it_does_not_have(tmp_path: Path) -> None:
    script = Script(tmp_path)
    helped = script.run("help")
    assert helped.returncode == 0 and script.run().stdout == helped.stdout
    commands = re.findall(r"^  \./mendari-site (\w+)", helped.stdout, re.M)
    assert commands == [
        "install",
        "status",
        "start",
        "stop",
        "upgrade",
        "rollback",
        "backup",
        "restore",
        "verify",
        "hold",
        "holds",
        "lift",
        "logs",
        "forget",
        "archive",
        "recover",
    ]
    text = (SITE / "mendari-site").read_text()
    for command in commands:  # each listed command is one the script runs
        assert re.search(rf"^{command}\) cmd_{command}\b", text, re.M), command
    assert helped.stdout.rstrip().endswith("--no-start.")  # the whole of its head, and no more
    unknown = script.run("destroy")
    assert unknown.returncode == 1 and "no command 'destroy'" in unknown.stderr
    assert script.docker_calls() == []


@posix
def test_the_script_says_what_is_missing_before_it_touches_anything(tmp_path: Path) -> None:
    bare = Script(tmp_path / "bare", docker=False)
    ran = bare.run("install")
    assert ran.returncode == 1 and "Docker is not installed" in ran.stderr
    assert sorted(p.name for p in bare.site.iterdir()) == sorted(
        p.name for p in SITE.iterdir() if p.name not in INSTALLED
    )  # nothing was made
    script = Script(tmp_path / "docker")
    for command in ("status", "start", "stop", "backup", "verify", "holds", "rollback", "upgrade"):
        ran = script.run(command)
        assert ran.returncode == 1, command
        assert "there is no .env here yet: run ./mendari-site install" in ran.stderr, command
    assert script.docker_calls() == []
    # A settings file its reader cannot read stops everything, install included.
    script.installed()
    if os.geteuid() != 0:
        (script.site / ".env").chmod(0)
        for command in ("install", "start", "upgrade", "backup"):
            ran = script.run(command)
            assert ran.returncode == 1 and "cannot be read by you" in ran.stderr, command
        assert "never made again over it" in script.run("install").stderr
        (script.site / ".env").chmod(0o600)
        # Docker was asked whether it is there, and for nothing else.
        assert set(script.docker_calls()) <= {"compose version", "info"}


@posix
@pytest.mark.parametrize(
    ("command", "said"),
    [
        (["install", "--image", "ghcr.io/mendari-hq/mendari-engine:v0.1.0"], "by its digest"),
        (["upgrade", "--image", "mendari-engine:latest"], "by its digest"),
        (["install", "--answers"], "--answers needs a file"),
        (["install", "--answers", "/nowhere/answers"], "cannot be read"),
        (["install", "--source", "/nowhere/mendari"], "there is no folder /nowhere/mendari"),
        (["install", "--force"], "no option --force"),
        (["upgrade", "--force"], "no option --force"),
        (["hold"], "say why, in a few words"),
        (["lift"], "name the hold"),
        (["restore"], "name the backup to restore"),
        (["restore", "backups/other.sql"], "is not a backup this install made"),
        (["restore", "backups/mendari-20261124T000000Z.dump"], "there is no mendari-2026"),
        (["forget"], "name a database a restore kept"),
        (["forget", "mendari"], "name a database a restore kept"),
        (["forget", "postgres"], "name a database a restore kept"),
    ],
)
def test_the_script_refuses_what_it_cannot_do_safely(
    tmp_path: Path, command: list[str], said: str
) -> None:
    script = Script(tmp_path)
    script.installed()
    ran = script.run(*command)
    assert ran.returncode == 1 and said in ran.stderr, ran.stderr
    # Nothing was run in a container, started, stopped or pulled for it.
    touched = ("run ", "up ", "stop", "pull", "build", "exec ")
    assert not [
        call
        for call in script.docker_calls()
        if call.startswith(touched) or any(f" {word}" in call for word in touched)
    ], script.docker_calls()
    assert (script.site / ".env").read_text() == "MENDARI_IMAGE=mendari-engine:site-0123456789ab\n"


@posix
def test_a_restore_asks_first_and_does_nothing_without_the_word(tmp_path: Path) -> None:
    script = Script(tmp_path)
    script.installed()
    (script.site / "backups").mkdir()
    (script.site / "backups" / "mendari-20261124T000000Z.dump").write_text("a dump")
    ran = script.run("restore", "backups/mendari-20261124T000000Z.dump", stdin="yes\n")
    assert ran.returncode == 1 and "not restored. Nothing was changed." in ran.stderr
    assert "Type the word restore to go on" in ran.stdout
    assert "is kept beside it" in ran.stdout  # what it will do, said before it is done
    assert not [call for call in script.docker_calls() if " stop" in call or " run " in call]


@posix
@pytest.mark.parametrize(
    ("docker_said", "plainly"),
    [
        (
            "Error response from daemon: Ports are not available: exposing port TCP "
            "0.0.0.0:443 -> 127.0.0.1:0: listen tcp 0.0.0.0:443: bind: address already in use",
            "A port this deployment listens on (8443 for https, 8080 for http) is in use by "
            "something else on this machine.",
        ),
        (
            "Error response from daemon: driver failed programming external connectivity: "
            "Bind for 0.0.0.0:80 failed: port is already allocated",
            "A port this deployment listens on",
        ),
        (
            "failed to create network mendari-onsite_default: Error response from daemon: "
            "invalid pool request: Pool overlaps with other one on this address space",
            "The private network range this deployment uses is taken on this machine. Add "
            "SITE_SUBNET and SITE_PROXY_ADDRESS",
        ),
        ('service "migrate" didn\'t complete successfully: exit 1', ""),
    ],
)
def test_when_docker_cannot_start_the_services_the_reason_is_said_last_and_plainly(
    tmp_path: Path, docker_said: str, plainly: str
) -> None:
    """A port taken by another web server is the usual first failure on a hospital's machine:
    what Docker said is the last thing on the screen, with what it means."""
    script = Script(tmp_path)
    script.installed(SITE_HTTPS_PORT="8443", SITE_HTTP_PORT="8080")
    ran = script.run("start", UP_FAILS=docker_said)
    assert ran.returncode == 1
    said = ran.stderr.strip().splitlines()
    assert said[-1].startswith("mendari-site: Mendari did not come up.")
    after = ran.stderr.split("What Docker said last:", 1)[1]
    assert docker_said in ran.stdout and docker_said in after  # as it came, and again at the end
    if plainly:
        assert plainly in after
    else:
        assert "A port" not in after and "private network" not in after
    # The steps before it ran in order, and nothing was left behind.
    calls = script.docker_calls()
    order = [
        next(i for i, c in enumerate(calls) if word in c) for word in ("check", "migrate", "up -d")
    ]
    assert order == sorted(order)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["calls", "site", "tools"]


# -- the upgrade, the rollback and the restore: what runs, in what order, and what is left -------

# `docker` for `Site`: it keeps which services run and whether the database exists (a JSON file,
# $DOCKER_STATE), answers each step as it would answer, and writes down each call with what it
# read on its standard input, the engine image it runs (a `docker run`'s own; for Compose, the
# shell's MENDARI_IMAGE before .env's, as Compose reads them) and the image .env named then. The
# installer's `image` command changes .env as `install.set_image` does; a backup is a file in
# backups/. A rule of the state's `rules` answers instead each call whose command holds its
# `when` (and that runs its `image`, when it names one).
SITE_DOCKER = r"""
import json
import os
import sys
from pathlib import Path

ARGS = sys.argv[1:]
STATE = Path(os.environ["DOCKER_STATE"])
state = json.loads(STATE.read_text())
SITE = Path(state["site"])
SERVICES = ["engine", "jobs", "postgres", "proxy"]
LOST = False
DRAWN = "site.example/mendari/log/{:08x}"  # the log's names an upgrade adds, one drawn a time


def settings():
    pairs = (line.partition("=") for line in (SITE / ".env").read_text().splitlines())
    return {name: value for name, _, value in pairs if name}


def engine_image():
    if ARGS[0] == "run":  # the installer, in a container of the image named
        return ARGS[ARGS.index("python") - 1]
    return os.environ.get("MENDARI_IMAGE") or settings().get("MENDARI_IMAGE", "")


def done(status=0, out="", err=""):
    STATE.write_text(json.dumps(state))
    if LOST:
        sys.exit(1)
    sys.stdout.write(out)
    sys.stderr.write(err)
    sys.exit(status)


words = ARGS[1:] if ARGS[0] == "compose" else ARGS
while words and words[0] in ("--project-directory", "-f"):
    words = words[2:]
command = " ".join(words)
read = sys.stdin.read() if words[0] in ("run", "exec") else ""
image = engine_image()
state["calls"].append(
    {"line": command, "image": image, "env": settings().get("MENDARI_IMAGE", ""), "stdin": read}
)
if command.endswith("-T migrate"):
    note = SITE / "backups" / ".upgrade"
    state["note_at_migration"] = note.read_text() if note.exists() else None
if command.startswith("stop ") or "jobs upgrade-backup " in command:
    stage = "stop" if command.startswith("stop ") else "backup"
    state[f"running_at_{stage}"] = state["running"]
    state[f"pending_at_{stage}"] = {
        f.name: f.read_text() for f in (SITE / "backups").glob(".*-pending")
    }
if "jobs swap " in command:
    pending = SITE / "backups" / ".restore-pending"
    state["intent_at_swap"] = pending.read_text() if pending.exists() else None
for rule in state["rules"]:
    # "after": the rule holds only once an earlier call's command held these words.
    earlier = rule.get("after") is None or any(
        rule["after"] in call["line"] for call in state["calls"][:-1]
    )
    if rule["when"] in command and rule.get("image", image) == image and earlier:
        if rule.get("committed"):
            LOST = True
            break
        if "settings" in rule:
            values = {**settings(), **rule["settings"]}
            (SITE / ".env").write_text("".join(f"{k}={v}\n" for k, v in values.items()))
        if "marks" in rule:
            state["marks"] = rule["marks"]
        done(rule.get("status", 0), rule.get("out", ""), rule.get("err", ""))
if ARGS[0] == "compose":
    verb, rest = words[0], words[1:]
    named = [word for word in rest if not word.startswith("-")]
    if verb == "ps" and named:
        service = named[-1]
        if "-a" in rest and service == "postgres" and state["database"]:
            done(out="c-postgres\n")
        if service in state["running"] or (
            "-a" in rest and service in state.get("nonrunning", {})
        ):
            done(out=f"c-{service}\n")
    elif verb == "up":
        state["running"] = sorted(set(state["running"]) | set(named or SERVICES))
        if "engine" in (named or SERVICES):
            state["serving_image"] = state.get("started_image", image)
    elif verb == "stop":
        state["running"] = [s for s in state["running"] if s not in (named or SERVICES)]
        state["running"].extend(state.get("survivors", []))
    elif verb in ("run", "exec"):
        while rest[0].startswith("-"):
            rest = rest[2:] if rest[0] in ("-e", "-v") else rest[1:]
        service, asked = rest[0], " ".join(rest[1:])
        if service == "engine" and "api/health/ready" in asked and "journal" in asked:
            done(out=state.get("journal", "ok") + "\n")
        if service == "engine" and "api/health/ready" in asked and "checks" in asked:
            done(out=state.get("database_check", "ok") + "\n")
        if service == "engine" and "api/health/ready" in asked:
            done(out=state.get("readiness", "ready") + "\n")
        if service == "jobs" and asked.startswith("check-stopped "):
            done(out=state["database_id"] + "\n")
        if service == "jobs" and (asked.endswith("backup") or asked.startswith("upgrade-backup ")):
            if asked.startswith("upgrade-backup ") and rest[2] != state["database_id"]:
                done(status=1)
            state["backups"] += 1
            suffix = "-after-0.5.0" if rest[-1] == "rollback" else ""
            name = f"mendari-20261128T{state['backups']:06d}Z{suffix}.dump"
            (SITE / "backups" / name).write_text(f"synthetic dump {state['backups']}")
            state["copies"][name] = state["marks"]
            done(out=f"{name}\n" if asked.startswith("upgrade-backup ") else f"backup: {name}\n")
        if service == "jobs" and asked.startswith("restore-into "):
            state["restored"] = state["copies"].get(rest[-1], state["marks"])
            state["restored_name"] = rest[-2]
            state["staged_id"] = "123-43"
            state["copy_origin"] = settings().get("MENDARI_LOG_ORIGIN", "original.example/log")
        if service == "jobs" and asked.startswith("swap "):
            state["kept_marks"], state["marks"] = state["marks"], state["restored"]
            state["kept_id"] = state["database_id"]
            state["kept_name"] = rest[3]
            state["database_id"] = state["staged_id"]
            state.pop("restored_name")
            state["sessions"] = True
        if "restore.py cut" in asked or "restore.py inspect" in asked:
            # Use the actual evidence reader on disposable rows. Substitute
            # only the Postgres catalog and connection boundary.
            import contextlib
            import sqlite3
            sys.path.insert(0, str(SITE))
            import restore
            os.environ.update(settings())
            class Rows:
                def one(self, sql, args=()):
                    return self.conn.execute(sql, args).fetchone()
                def all(self, sql, args=()):
                    return self.conn.execute(sql, args).fetchall()
            @contextlib.contextmanager
            def snapshot(name=""):
                db = Rows()
                db.conn = c = sqlite3.connect(":memory:")
                c.row_factory = sqlite3.Row
                db.marks = state["restored"] if name else state["marks"]
                db.history = state.get("copy_history" if name else "history", "unsigned")
                key = state["staged_id"] if name else state["database_id"]
                replaced = name.startswith("mendari_before_")
                if replaced:  # what the swap put aside: no event of the restore
                    key, db.marks = state["kept_id"], state["kept_marks"]
                c.executescript('''
                    CREATE TABLE pg_database(datname, oid);
                    CREATE TABLE settings(name, value);
                    CREATE TABLE hub_meta(key, value);
                    CREATE TABLE audit_events(seq, event, payload, hash, decision_id);
                    CREATE TABLE decisions(id);
                    CREATE TABLE decision_inputs(decision_id);
                    CREATE TABLE notes(id, decision_id, sealed);
                    CREATE TABLE written_rounds(id, state);
                    CREATE TABLE written_items(id, round_id, body, erased_at);
                    INSERT INTO decisions VALUES('d-1'), ('d-2');
                    INSERT INTO decision_inputs VALUES('d-2');
                    CREATE TABLE hub_events(seq, hash);
                    CREATE TABLE log_leaves(leaf, seq);
                    CREATE TABLE log_heads(note);
                    CREATE TABLE automation_holds(
                        id, org, agent_id, agent_digest, lifted_at, reason);
                    CREATE TABLE smart_sessions(kind);
                    CREATE TABLE audit_checkpoints(seq, hash);
                    INSERT INTO log_leaves VALUES(0, 7);
                ''')
                if int(db.marks.split(".")[1]) >= 4:
                    source = ("copy_registry_origin" if name or "kept_name" in state
                              else "live_registry_origin")
                    c.execute("INSERT INTO hub_meta VALUES('log.origin',?)",
                              (state.get(source, "registry.example/auto"),))
                for label in ["restored", "kept"]:
                    if label + "_name" in state:
                        identity = state["kept_id" if label == "kept" else "staged_id"]
                        c.execute("INSERT INTO pg_database VALUES(?,?)",
                                  (state[label + "_name"], identity.split("-")[1]))
                def event(seq, kind="", on="", salt=0, **payload):
                    digest = f"{salt}{seq:063x}"
                    c.execute("INSERT INTO audit_events VALUES(?,?,?,?,?)",
                              (seq, kind, json.dumps(payload), digest, on))
                if replaced:
                    if not state.get("unrelated"):
                        event(7)
                    # An input erased after the backup, as the replaced database holds it.
                    if state.get("erased_since"):
                        event(8, "input.erased", "d-1", 1, reason="request", erased_by="dpo")
                    else:
                        event(8, "decision.reviewed", "d-1", 1)
                        if not state.get("lost_since"):  # a row gone, and no event of it
                            c.execute("INSERT INTO decision_inputs VALUES('d-1')")
                    # A table of it whose rows cannot be read, or the audit trail itself.
                    if state.get("damaged"):
                        c.execute(f"DROP TABLE {state['damaged']}")
                    try:
                        yield db, key, "", False
                    finally:
                        c.close()
                    return
                event(7)
                if not state.get("erased_again"):
                    c.execute("INSERT INTO decision_inputs VALUES('d-1')")
                fresh = state["opens_log"] and not db.marks.startswith(state["writers"][image][0])
                if image not in state.get("logless", []) and not fresh:
                    origin = state.get("new_origin", state["copy_origin"])
                    c.execute("INSERT INTO settings VALUES('log.origin',?)", (origin,))
                if state.get("enrolled"):
                    c.execute("INSERT INTO settings VALUES('recovery.enrolment','{}')")
                if state.get("reopened"):
                    event(8, "log.reopened", previous=state["copy_origin"], origin=origin)
                if state.get("hold_event"):
                    event(9, "automation.held", id="f" * 16, reason=restore.REASON)
                if state.get("held"):
                    c.execute("INSERT INTO automation_holds VALUES(?, NULL, NULL, NULL, NULL, ?)",
                              ("f" * 16, restore.REASON))
                if state.get("sessions"):
                    c.execute("INSERT INTO smart_sessions VALUES('member')")
                if state.get("ended"):
                    event(10, "sessions.ended", reason=restore.REASON, kinds=restore.KINDS)
                last = 10
                if state.get("erased_again"):
                    last = 11
                    event(11, state.get("again_kind", "input.erased"), "d-1", reason="request",
                          erased_by=state.get("again_by", "mendari:restore"))
                if state.get("checkpoint"):
                    c.execute("INSERT INTO audit_checkpoints VALUES(?, ?)",
                              (last, f"{last:064x}"))
                try:
                    yield db, key, "", not name
                finally:
                    c.close()
            def marks_of(db):
                if db.history != "unsigned":
                    raise restore.Refused("registry")
                return db.marks
            restore.site.snapshot = snapshot
            restore.marks_of = marks_of
            try:
                restore.main(*rest[rest.index("/restore.py") + 1:])
            except restore.Refused as exc:
                done(status=1, err=str(exc))
            done()
        if service == "jobs" and asked == "forks":
            done(out="no fork in the audit trail\n")
        if service == "migrate" or "mendari migrate --db" in asked:
            engine, registry = state["writers"][image].split(".")
            if state["marks"].endswith(".0"):
                registry = "0"
            state["marks"] = f"{engine}.{registry}"
            if "mendari migrate --db" in asked:
                for arg in ARGS:
                    if arg.startswith("MENDARI_LOG_ORIGIN="):
                        state["new_origin"] = arg.split("=", 1)[1]
            done(out=state["migrate_says"])
        if "upgrade.py probe" in asked:
            import runpy
            probe = runpy.run_path(str(SITE / "upgrade.py"))
            identities = " ".join(probe["commitments"](settings()))
            database, marks = state["database_id"], state["marks"]
            history = state.get("history", "unsigned")
            if "engine" not in state["running"]:
                history = state.get("history_stopped", history)
            if rest[-1].startswith("mendari_restore_"):
                database, marks = "123-43", state.get("copy_marks", state["restored"])
                history = state.get("copy_history", "unsigned")
            writer = state["writers"][image].replace(".", " ")
            fresh = "fresh" if state["opens_log"] and not marks.startswith(writer[0]) else "keep"
            if image in state.get("logless", []):
                fresh = "none"
            # The installed release comes from the image, independent
            # of the reference and the two marks in the database.
            version = state.get("versions", {}).get(image)
            if version is None:
                version = {"5 3": "0.5.0", "5 4": "0.5.1"}.get(writer, "0.4.2")
            request = probe["request_identity"](settings())
            done(out=f"site/3 {database} {marks.replace('.', ' ')} {writer} {fresh} "
                 f"{identities} {history} {version} {request}\n")
        if "audit verify" in asked:
            done(out='{"ok": true, "events": 7, "head": "a1b2"}\n')
        if "log reopen --new-log" in asked:
            state["reopened"] = asked
            new = next(a.split("=", 1)[1] for a in ARGS if a.startswith("MENDARI_LOG_ORIGIN="))
            state["new_origin"] = new
            done(out=f"The log is now {new}.\n\n  MENDARI_LOG_ORIGIN={new}\n\n")
        if "automation hold" in asked:
            state["held"] = state["hold_event"] = True
        if "access end-sessions" in asked:
            state["sessions"], state["ended"] = False, True
        if "recovery erasures --apply" in asked:
            state["erased_again"] = True
        if "recovery erasures --check" in asked and "--from" not in asked:
            found = "ok" if state.get("enrolled") else "off (not_enrolled)"
            begun = "journal begun after the backup\n" if state.get("begun_after") else ""
            if state.get("untold"):
                begun = "it cannot be told whether the journal was begun after the backup\n"
            done(out=f"recovery journal: {found}\n{begun}")
        no_trail = state.get("damaged") == "audit_events"
        if "recovery erasures --check" in asked and (state.get("unrelated") or no_trail):
            done(status=2, err="erasures_unknown")
        if "recovery erasures --check" in asked and state.get("put_back"):
            done(out="the database given with --from was itself restored since the backup\n")
        if "recovery erasures --check" in asked:
            said = {
                "quiet": "the database given with --from ends where the backup does\n",
                "damaged": "it is damaged: some of its rows cannot be read\n",
                "uncounted": "retention erased texts of round r-1, and which cannot be told\n",
                "lost_since": "1 item(s) kept here are not in it, and no event there names them\n",
            }
            done(out="".join(line for name, line in said.items() if state.get(name)))
        if "audit checkpoint" in asked:
            state["checkpoint"] = True
elif ARGS[0] == "inspect":
    if ARGS[-2] == "{{.Image}}":
        ref = state.get("serving_image", settings()["MENDARI_IMAGE"])
        done(out=state.get("ids", {}).get(ref, ref.split("@")[-1]) + "\n")
    if ARGS[-2] == "{{.State.Status}}":
        service = ARGS[-1][2:]
        status = "running" if service in state["running"] else "exited"
        done(out=state.get("nonrunning", {}).get(service, status) + "\n")
    done(out="healthy\n" if ARGS[-1][2:] in state["running"] else "exited\n")
elif ARGS[:2] == ["image", "inspect"]:
    ref = ARGS[-1]
    identity = state.get("ids", {}).get(ref, ref.split("@")[-1])
    done(out=identity + "\n")
elif ARGS[0] == "run":
    if "/site/restore.py" in ARGS:
        STATE.write_text(json.dumps(state))
        args = ARGS[ARGS.index("/site/restore.py") + 1 :]
        os.execv(sys.executable, [sys.executable, "-B", str(SITE / "restore.py"), *args])
    if "/site/upgrade.py" in ARGS:  # Run the real record writer and verifier, offline.
        STATE.write_text(json.dumps(state))
        args = ARGS[ARGS.index("/site/upgrade.py") + 1 :]
        cut = {"prepare": ".upgrade", "renew": ".upgrade-pending"}.get(args[0])
        if state.get("cut_publication") and args[0] == "prepare" or (
            state.get("cut_renewal") and args[0] == "renew"
        ):
            import runpy
            replace = os.replace
            def interrupted(source, dest):
                if Path(dest).name == cut:
                    os._exit(91)
                replace(source, dest)
            os.replace = interrupted
            sys.argv = [str(SITE / "upgrade.py"), *args]
            runpy.run_path(sys.argv[0], run_name="__main__")
        os.execv(sys.executable, [sys.executable, "-B", str(SITE / "upgrade.py"), *args])
    installer = ARGS[ARGS.index("mendari.install") + 1 :]
    if installer[0] == "image":
        values = settings()
        now, before = values.get("MENDARI_IMAGE", ""), values.get("MENDARI_IMAGE_PREVIOUS", "")
        new = before if "--back" in installer else installer[installer.index("--image") + 1]
        if new != now:
            values["MENDARI_IMAGE"], values["MENDARI_IMAGE_PREVIOUS"] = new, now
            (SITE / ".env").write_text("".join(f"{k}={v}\n" for k, v in values.items()))
            state["marks"] = state.get("marks_at_switch", state["marks"])
        done(out=f"image: {new}\n")
    if installer[0] == "added":  # what a release after the install brought (the log's)
        values = settings()
        fresh = "--fresh-origin" in installer  # the migration opens the log: a name anew
        said = ""
        if not values.get("MENDARI_LOG_KEY"):
            import base64
            values["MENDARI_LOG_KEY"] = base64.b64encode(bytes([9]) * 32).decode()
            said += "added MENDARI_LOG_KEY (the log's key): generated\n"
        if fresh or not values.get("MENDARI_LOG_ORIGIN"):
            state["drawn"] = state.get("drawn", 0) + 1
            values["MENDARI_LOG_ORIGIN"] = DRAWN.format(state["drawn"])
            said += f"added MENDARI_LOG_ORIGIN (the log's name): {values['MENDARI_LOG_ORIGIN']}\n"
        if not said:
            done(out="nothing to add: the settings hold every one this version reads\n")
        (SITE / ".env").write_text("".join(f"{k}={v}\n" for k, v in values.items()))
        done(out=said)
    if installer[0] == "log-origin":
        values = settings()
        values["MENDARI_LOG_ORIGIN"] = installer[installer.index("--origin") + 1]
        (SITE / ".env").write_text("".join(f"{k}={v}\n" for k, v in values.items()))
        done(out=f"MENDARI_LOG_ORIGIN={values['MENDARI_LOG_ORIGIN']}\n")
done()
"""

OLD = "registry.example/mendari-engine:v1@sha256:" + "1" * 64
NEW = "registry.example/mendari-engine:v2@sha256:" + "2" * 64
# The live marks and each image's writers are independent of what a migration prints.
ACROSS = {OLD: "2.1", NEW: "3.2"}
MIGRATED = (
    "mendari-engine: migrated from /2 to /3\nmendari-registry: not in this database\n"
    "the database is up to date for Mendari 9.9.9\n"
)
UP_TO_DATE = "mendari-engine: /3, up to date\nmendari-registry: not in this database\n"
# The backup the upgrade from OLD to NEW made before it migrated, and noted for a rollback.
KEPT = "mendari-20261127T030000Z.dump"
BACKUP_CALL = "jobs.sh backup"  # the backup an upgrade makes, as the stand-in sees its call


class Site(Script):
    """The script on an installed deployment whose database exists and serves, against the
    stand-in `docker` above (`state` changes its answers)."""

    def __init__(self, folder: Path, *, image: str, previous: str = "", **state: Any):
        super().__init__(folder)
        (self.tools / "docker.py").write_text(SITE_DOCKER)
        wrapper = self.tools / "docker"
        wrapper.write_text(
            f'#!/bin/sh\nexec "{sys.executable}" "{self.tools / "docker.py"}" "$@"\n'
        )
        wrapper.chmod(0o755)
        self.backups = self.site / "backups"
        self.backups.mkdir()
        self.write_settings(image, previous)
        self.state = folder / "docker-state.json"
        self.state.write_text(
            json.dumps(
                {
                    "site": str(self.site),
                    "database": True,
                    "running": sorted(LONG_RUNNING),
                    "rules": [],
                    "marks": "3.0",
                    "writers": {OLD: "3.2", NEW: "3.2"},
                    "copies": {},
                    "database_id": "123-42",
                    "opens_log": False,
                    "migrate_says": UP_TO_DATE,
                    "backups": 0,
                    "calls": [],
                    **state,
                }
            )
        )

    def write_settings(self, image: str, previous: str = "") -> None:
        values = {"MENDARI_IMAGE": image, "MENDARI_IMAGE_PREVIOUS": previous}
        values["MENDARI_PUBLIC_URL"] = "https://mendari.example.org"
        (self.site / ".env").write_text("".join(f"{k}={v}\n" for k, v in values.items() if v))

    def run(self, *command: str, stdin: str = "", **more: str) -> subprocess.CompletedProcess[str]:
        return super().run(
            *command,
            stdin=stdin,
            DOCKER_STATE=str(self.state),
            PYTHONPATH=str(ROOT / "src"),
            **more,
        )

    def called(self) -> list[dict[str, str]]:
        found: list[dict[str, str]] = json.loads(self.state.read_text())["calls"]
        return found

    def lines(self) -> list[str]:
        return [call["line"] for call in self.called()]

    def checked_with(self, image: str) -> int:
        return next(
            i
            for i, call in enumerate(self.called())
            if "upgrade.py probe" in call["line"] and call["image"] == image
        )

    def running(self) -> list[str]:
        found: list[str] = json.loads(self.state.read_text())["running"]
        return found

    def settings(self) -> dict[str, str]:
        return install.parse((self.site / ".env").read_text())

    def note(self) -> dict[str, str]:
        return install.parse((self.backups / ".upgrade").read_text())

    def made(self) -> list[str]:
        return sorted(p.name for p in self.backups.glob("mendari-*.dump") if p.name != KEPT)


def first(lines: list[str], pattern: str) -> int:
    """Where the first call whose command matches `pattern` is in `lines`."""
    return next(i for i, line in enumerate(lines) if re.search(pattern, line))


STARTS = r"^up -d --remove-orphans$"  # every service started, or replaced, and waited for
BACKUP = (
    r"\bjobs\b.*\bbackup(?: [0-9]+-[0-9]+)?$"  # in the jobs' container, or in one of their image
)


def rolled_forward(folder: Path, **state: Any) -> Site:
    """A deployment an upgrade took from OLD to NEW across a migration, which OLD cannot open:
    the upgrade's note names the backup it made before it migrated, which is in backups/."""
    site = Site(folder, image=NEW, previous=OLD, writers=ACROSS, copies={KEPT: "2.0"}, **state)
    contents = b"the upgrade's backup"
    (site.backups / KEPT).write_bytes(contents)
    (site.backups / ".upgrade").write_text(
        f"from={OLD}\nto={NEW}\nbackup={KEPT}\nformat=2\n"
        f"from_id={OLD.split('@')[1]}\nto_id={NEW.split('@')[1]}\n"
        f"database=123-42\nbefore=2.0\nafter=3.0\nsha256={hashlib.sha256(contents).hexdigest()}\n"
        "engine_log=-.-\nregistry_log=-\nprior=-\n"
    )
    return site


@posix
def test_a_rollback_across_a_migration_names_the_backup_it_needs_and_changes_nothing(
    tmp_path: Path,
) -> None:
    site = rolled_forward(tmp_path)
    before = site.settings()
    refused = site.run("rollback")
    assert refused.returncode == 1
    assert f"./mendari-site rollback --restore backups/{KEPT}" in refused.stderr
    assert "no registry" in refused.stderr and "Nothing was changed" in refused.stderr
    assert site.settings() == before and site.running() == sorted(LONG_RUNNING)
    asked = [call["image"] for call in site.called() if "upgrade.py probe" in call["line"]]
    assert asked == [NEW, OLD]
    # The backup is gone (deleted by hand, or by the daily jobs of a release before this one):
    # said plainly, with what to do, and still nothing is changed.
    (site.backups / KEPT).unlink()
    for command in (["rollback"], ["rollback", "--restore", f"backups/{KEPT}", "--yes"]):
        gone = site.run(*command)
        assert gone.returncode == 1, command
        assert f"{KEPT}, which is no longer in backups/" in gone.stderr, command
        assert "put back the copy you keep off this machine" in gone.stderr, command
    assert site.settings() == before and site.running() == sorted(LONG_RUNNING)


@posix
def test_a_rollback_across_a_migration_asks_before_it_changes_anything(tmp_path: Path) -> None:
    """The question comes first: answered no (or interrupted), .env still names the version that
    serves. Answered on standard input, as a script would, the answer reaches the question: no
    container started before it reads what was meant for it."""
    site = rolled_forward(tmp_path)
    before = site.settings()
    declined = site.run("rollback", "--restore", f"backups/{KEPT}", stdin="no\n")
    assert declined.returncode == 1
    assert "Type the word restore to go on" in declined.stdout
    assert "not rolled back. Nothing was changed." in declined.stderr
    assert site.settings() == before
    assert not [line for line in site.lines() if "mendari.install image" in line]
    assert not [line for line in site.lines() if line.startswith(("stop", "up"))]
    done = site.run("rollback", "--restore", f"backups/{KEPT}", stdin="restore\n")
    assert done.returncode == 0, done.stdout[-2000:] + done.stderr[-2000:]
    assert [call["line"] for call in site.called() if call["stdin"]] == []
    now = site.settings()
    assert (now["MENDARI_IMAGE"], now["MENDARI_IMAGE_PREVIOUS"]) == (OLD, NEW)
    assert f"Back on {OLD}, on the database as it was before the upgrade" in done.stdout
    # OLD verifies the two stores and the trail in the staged copy before .env changes.
    lines = site.lines()
    swap = first(lines, r"^run .* jobs swap ")
    recorded = first(lines, "mendari.install image")
    checked = first(lines, "upgrade.py probe mendari_restore_")
    assert first(lines, r"^stop ") < checked < recorded < swap < first(lines, STARTS)
    assert site.called()[checked]["image"] == OLD and site.called()[checked]["env"] == NEW
    # A lost swap acknowledgement still leaves a choice of two catalogs.
    # Only the newer image can read both. It must confirm the mapping once
    # before every subsequent step uses the restored image.
    calls = site.called()
    assert all(call["env"] == OLD for call in calls[recorded + 1 :])
    assert "restore.py inspect" in calls[swap + 1]["line"]
    assert [i for i, call in enumerate(calls) if i > recorded and call["image"] != OLD] == [
        swap + 1
    ]
    assert calls[swap + 1]["image"] == NEW
    # What was done after the backup is read from the database the restore kept, with NEW: the
    # one release that opens it.
    kept = re.search(r"kept as (mendari_before_\d+)", done.stdout)
    assert kept is not None
    reading = (
        f"MENDARI_IMAGE={NEW} docker compose run --rm --no-deps -T engine sh -c 'mendari audit "
        "export --administrative --since 20261127T030000Z --db "
        f'"postgresql://mendari:$POSTGRES_PASSWORD@postgres:5432/{kept.group(1)}"\''
    )
    assert reading in done.stdout
    assert reading.replace("--administrative ", "") in done.stdout


@posix
def test_a_restore_says_what_erased_data_it_brings_back_and_what_still_holds_it(
    tmp_path: Path,
) -> None:
    """The backup holds what was erased after it was made. The question says so, and the last
    message names both copies that still do, with what ends each: the upgrade's own backup is
    the one the daily jobs never delete for its age."""
    site = rolled_forward(tmp_path)
    back = "erased since that backup is in the database again"
    declined = site.run("rollback", "--restore", f"backups/{KEPT}", stdin="no\n")
    assert back in " ".join(declined.stdout.split())
    done = site.run("rollback", "--restore", f"backups/{KEPT}", stdin="restore\n")
    assert done.returncode == 0, done.stdout[-2000:] + done.stderr[-2000:]
    told = " ".join(done.stdout.split())
    held = told.split("lists the hold;", 1)[1]
    assert f"backups/{KEPT} still holds what was erased" in held
    assert "No age expires it: the jobs keep it until another upgrade" in held
    # It may be deleted sooner: nothing that follows needs it.
    (site.backups / KEPT).unlink()
    again = site.run("rollback")
    assert again.returncode == 0, again.stdout[-2000:] + again.stderr[-2000:]
    assert site.settings()["MENDARI_IMAGE"] == NEW


@posix
def test_a_restore_of_a_daily_backup_says_when_that_backup_expires(tmp_path: Path) -> None:
    daily = "mendari-20261126T030000Z.dump"
    site = Site(tmp_path, image=NEW, writers=ACROSS, copies={daily: "3.0"})
    (site.backups / daily).write_bytes(b"a daily backup")
    declined = site.run("restore", f"backups/{daily}", stdin="no\n")
    asked = " ".join(declined.stdout.split())
    assert "What was erased since that backup is erased again before anything is served" in asked
    done = site.run("restore", f"backups/{daily}", "--yes")
    assert done.returncode == 0, done.stdout[-2000:] + done.stderr[-2000:]
    told = " ".join(done.stdout.split())
    assert f"backups/{daily} still holds what was erased" in told
    assert "The jobs delete it after BACKUP_KEEP_DAYS" in told and "No age expires it" not in told


@posix
@pytest.mark.parametrize(
    "failing",
    [
        "jobs restore-into",  # the backup could not be restored into a new database
        "audit verify --db",  # the restored audit trail does not verify
    ],
)
def test_a_rollback_whose_restore_stops_before_the_swap_starts_the_newer_version_again(
    tmp_path: Path, failing: str
) -> None:
    """Nothing of the database was replaced: the newer version, the one that opens it, is
    recorded again and started. The version before is never started on it."""
    site = rolled_forward(tmp_path, rules=[{"when": failing, "status": 1, "err": "it failed\n"}])
    ran = site.run("rollback", "--restore", f"backups/{KEPT}", "--yes")
    assert ran.returncode == 1
    now = site.settings()
    assert (now["MENDARI_IMAGE"], now["MENDARI_IMAGE_PREVIOUS"]) == (NEW, OLD)
    calls = site.called()
    started = [call for call in calls if call["line"].startswith("up")]
    assert [call["env"] for call in started] == [NEW]  # once, on NEW: never on OLD
    assert re.search(STARTS, started[0]["line"]) and site.running() == sorted(LONG_RUNNING)
    said = ran.stderr.strip().splitlines()[-1]
    assert "Nothing of the database was replaced" in said and f"{NEW} serves again" in said


@posix
@pytest.mark.parametrize(
    ("command", "failing", "held"),
    [
        ("rollback", "automation hold", False),
        ("rollback", "log reopen --new-log", False),
        ("rollback", "audit checkpoint", True),
        ("rollback", "up -d --remove-orphans", True),
        ("restore", "automation hold", False),
        ("restore", "up -d --remove-orphans", True),
    ],
)
def test_a_restore_that_stops_after_the_swap_starts_nothing_and_says_what_is_in_use(
    tmp_path: Path, command: str, failing: str, held: bool
) -> None:
    """Directions after a failure distinguish a pending restore from a verified start failure."""
    site = rolled_forward(tmp_path, rules=[{"when": failing, "status": 1, "err": "it failed\n"}])
    asked = ["rollback", "--restore"] if command == "rollback" else ["restore"]
    ran = site.run(*asked, f"backups/{KEPT}", "--yes")
    assert ran.returncode != 0
    lines = site.lines()
    after = lines[first(lines, r"^run .* jobs swap ") + 1 :]
    # Nothing started after the swap, but the start that failed; nothing recorded in .env.
    assert [line for line in after if line.startswith("up")] == (
        ["up -d --remove-orphans"] if failing.startswith("up") else []
    )
    assert not [line for line in after if "mendari.install image" in line]
    if command == "rollback":  # .env names the version the copy is for, not the newer one
        assert site.settings()["MENDARI_IMAGE"] == OLD
    told = ran.stderr
    (record,) = site.backups.glob(".restore-*.json")
    receipt = json.loads(record.read_text())
    assert receipt["plan"]["name"] == KEPT and receipt["plan"]["staged"] == "123-43"
    assert (receipt["progress"][-1]["hold"] != "-") is held
    if failing.startswith("up"):
        assert receipt["status"] == "verified" and "./mendari-site start" in told
        assert not (site.backups / ".restore-pending").exists()
    else:
        assert receipt["status"] == "pending" and "./mendari-site restore --resume" in told
        assert "./mendari-site start" not in told and site.run("start").returncode != 0
    assert "recorded again" not in told and "Nothing of the database was replaced" not in told


@posix
def test_a_restore_opens_a_new_log_with_the_engines_stopped_and_records_its_name(
    tmp_path: Path,
) -> None:
    """A restore opens a log of a new name on the copy (ADR-0039, point 12), saying every engine
    is stopped (step 1 stopped them), and writes the name it printed into .env, the one the
    engines sign once started: a name the database alone holds is never signed."""
    site = rolled_forward(tmp_path)
    ran = site.run("restore", f"backups/{KEPT}", "--yes")
    assert ran.returncode == 0, ran.stdout[-2000:] + ran.stderr[-2000:]
    lines = site.lines()
    reopened = first(lines, "log reopen --new-log")
    assert "--engines-stopped" in lines[reopened]
    recorded = first(lines, "mendari.install log-origin")
    assert reopened < recorded < first(lines, STARTS)
    reserved = site.settings()["MENDARI_LOG_ORIGIN"]
    assert f"-e MENDARI_LOG_ORIGIN={reserved}" in lines[reopened]
    assert reserved in json.loads(site.state.read_text())["intent_at_swap"]


def upgrading(folder: Path, **state: Any) -> Site:
    """A deployment on OLD, which an upgrade takes to NEW."""
    return Site(folder, image=OLD, **state)


@posix
def test_an_upgrade_that_migrates_stops_the_version_running_then_backs_up_and_keeps_it(
    tmp_path: Path,
) -> None:
    """Asked first, read-only, whether the database needs migrating: it does, so the version
    running is stopped before the backup (nothing is written between the backup and the
    migration), and the backup is durably noted for a rollback before migration starts."""
    site = upgrading(tmp_path, marks="2.0", writers=ACROSS, migrate_says=MIGRATED)
    ran = site.run("upgrade", "--image", NEW)
    assert ran.returncode == 0, ran.stdout[-2000:] + ran.stderr[-2000:]
    lines = site.lines()
    order = [
        site.checked_with(NEW),
        first(lines, "audit verify --db"),
        first(lines, r"jobs forks$"),
        first(lines, "mendari.install added"),
        first(lines, "mendari.install check"),
        first(lines, r"^stop proxy jobs engine$"),
        first(lines, BACKUP),
        first(lines, r"^run --rm -T migrate$"),
        first(lines, "mendari.install image"),
        first(lines, STARTS),
    ]
    assert order == sorted(order)
    # The checks and the migration ran on the new version; the backup in a container of its own.
    assert {
        site.called()[i]["image"] for i in (order[0], order[1], order[3], order[4], order[7])
    } == {NEW}
    assert re.search(r"^run .* jobs upgrade-backup 123-42$", lines[order[6]])
    assert order[6] < first(lines, "upgrade.py prepare") < order[7]
    (made,) = site.made()
    assert site.note().items() >= {"from": OLD, "to": NEW, "backup": made}.items()
    steps = re.findall(r"^== (\d) of (\d)\. ", ran.stdout, re.M)
    assert steps == [(str(n), "9") for n in range(1, 10)]
    assert "mendari-engine: migrated from /2 to /3" in ran.stdout
    # An .env from before the log gains its key and its name before the migration opens the
    # log (ADR-0039), with the new version's installer; the upgrade names what it added.
    gained = site.settings()
    assert gained["MENDARI_LOG_KEY"] and gained["MENDARI_LOG_ORIGIN"]
    assert "added MENDARI_LOG_KEY" in ran.stdout and gained["MENDARI_LOG_KEY"] not in ran.stdout
    told = ran.stdout[ran.stdout.index(f"Upgraded to {NEW}") :]
    assert f"backups/{made}" in told and "copy it off this machine" in told
    assert f"{OLD} cannot open it" in told


def site_state(site: Site, **changes: Any) -> None:
    """The stand-in `docker`'s answers changed, as the database a step left would answer."""
    state = json.loads(site.state.read_text())
    site.state.write_text(json.dumps({**state, **changes}))


@posix
def test_a_human_message_cannot_authorize_a_migration_or_open_a_log() -> None:
    script = (SITE / "mendari-site").read_text()
    assert install.LOG_OPENS in script
    assert "migrated from /" not in script and "case $asked" not in script


@posix
@pytest.mark.parametrize("opens", [True, False])
def test_an_upgrade_whose_migration_opens_the_log_draws_its_name_anew(
    tmp_path: Path, opens: bool
) -> None:
    """A name .env holds may have named a log of this site before: an upgrade whose check says
    the migration opens the log draws the name anew before it (`added --fresh-origin`); one
    whose migration opens none keeps the name, which names the log the database holds."""
    site = upgrading(tmp_path, marks="2.0", writers=ACROSS, opens_log=opens, migrate_says=MIGRATED)
    held = "site.example/mendari/log/0ld0ld00"
    (site.site / ".env").write_text(
        (site.site / ".env").read_text()
        + f"MENDARI_LOG_KEY={'A' * 43}=\nMENDARI_LOG_ORIGIN={held}\n"
    )
    ran = site.run("upgrade", "--image", NEW)
    assert ran.returncode == 0, ran.stdout[-2000:] + ran.stderr[-2000:]
    (added,) = [line for line in site.lines() if "mendari.install added" in line]
    assert added.endswith("--fresh-origin") is opens
    assert (site.settings()["MENDARI_LOG_ORIGIN"] == held) is not opens


@posix
@pytest.mark.parametrize("failing", ["mendari.install check", BACKUP_CALL, "install image"])
def test_an_upgrade_that_stops_after_adding_settings_says_what_it_added(
    tmp_path: Path, failing: str
) -> None:
    """Once `added` wrote the log's key and name to .env, an upgrade that stops after it no
    longer says that nothing was changed: it says .env gained them, which the version running
    ignores."""
    site = upgrading(tmp_path, rules=[{"when": failing, "status": 1, "image": NEW}])
    if failing == BACKUP_CALL:
        site_state(site, rules=[{"when": failing, "status": 1}])
    ran = site.run("upgrade", "--image", NEW)
    assert ran.returncode == 1
    assert site.settings()["MENDARI_LOG_ORIGIN"]
    assert "Nothing was changed, and" not in ran.stderr, ran.stderr
    assert "Nothing was changed but the settings this version adds" in ran.stderr, ran.stderr


@posix
def test_no_log_is_opened_again_under_a_name_a_rolled_back_upgrade_opened_one_under(
    tmp_path: Path,
) -> None:
    """Upgrade across the log's migration (its log named A), roll back with a restore of the
    backup made before it (the version before opens no log, and the restored database holds
    none: .env forgets A), then upgrade again: the second log is named otherwise than A, so the
    key never signs two logs of one name."""
    site = upgrading(
        tmp_path,
        marks="2.0",
        writers=ACROSS,
        opens_log=True,
        migrate_says=MIGRATED,
        logless=[OLD],
    )
    ran = site.run("upgrade", "--image", NEW)
    assert ran.returncode == 0, ran.stdout[-2000:] + ran.stderr[-2000:]
    first_name = site.settings()["MENDARI_LOG_ORIGIN"]
    (made,) = site.made()
    back = site.run("rollback", "--restore", f"backups/{made}", "--yes")
    assert back.returncode == 0, back.stdout[-2000:] + back.stderr[-2000:]
    restored = site.settings()
    assert restored["MENDARI_IMAGE"] == OLD and "MENDARI_LOG_ORIGIN" not in restored
    assert restored["MENDARI_LOG_KEY"]  # the key stays: the version before ignores it
    assert stat.S_IMODE((site.site / ".env").stat().st_mode) == 0o600
    assert not list(site.site.glob(".env.*"))
    again = site.run("upgrade", "--image", NEW)
    assert again.returncode == 0, again.stdout[-2000:] + again.stderr[-2000:]
    second_name = site.settings()["MENDARI_LOG_ORIGIN"]
    assert second_name and second_name != first_name


@posix
def test_an_upgrade_with_nothing_to_migrate_never_stops_the_version_running(
    tmp_path: Path,
) -> None:
    """The same mark: the version running serves until the new one replaces it, as before
    ADR-0028, and the note an earlier upgrade left is kept."""
    site = upgrading(tmp_path)
    noted = f"from=a\nto={OLD}\nbackup={KEPT}\n"
    (site.backups / ".upgrade").write_text(noted)
    ran = site.run("upgrade", "--image", NEW)
    assert ran.returncode == 0, ran.stdout[-2000:] + ran.stderr[-2000:]
    lines = site.lines()
    assert not [line for line in lines if line.startswith("stop")]
    order = [
        site.checked_with(NEW),
        first(lines, "audit verify --db"),
        first(lines, r"jobs forks$"),
        first(lines, "mendari.install added"),
        first(lines, "mendari.install check"),
        first(lines, BACKUP),
        first(lines, "mendari.install image"),
        first(lines, STARTS),
    ]
    assert order == sorted(order)
    assert lines[order[5]] == "exec -T jobs /bin/sh /jobs.sh backup"  # in the jobs that run
    assert (site.backups / ".upgrade").read_text() == noted
    steps = re.findall(r"^== (\d) of (\d)\. ", ran.stdout, re.M)
    assert steps == [(str(n), "7") for n in range(1, 8)]
    assert "Nothing needed migrating" in ran.stdout


@posix
def test_an_upgrade_that_migrates_nothing_keeps_the_backup_a_rollback_needs(
    tmp_path: Path,
) -> None:
    # An interrupted image switch left the old .env over a fully migrated database.
    site = rolled_forward(tmp_path)
    original = site.note()
    site.write_settings(OLD, NEW)
    ran = site.run("upgrade", "--image", NEW)
    assert ran.returncode == 0, ran.stdout[-2000:] + ran.stderr[-2000:]
    assert site.note() == original
    assert len(site.made()) == 1
    refused = site.run("rollback")
    assert f"./mendari-site rollback --restore backups/{KEPT}" in refused.stderr


@posix
def test_an_upgrade_to_the_version_recorded_starts_it_when_it_does_not_serve(
    tmp_path: Path,
) -> None:
    """Run again after the new version did not come up, the upgrade finishes: what is not
    running is started. When it serves, there is nothing to do, and nothing is touched."""
    site = Site(tmp_path, image=NEW, previous=OLD, running=["postgres"])
    ran = site.run("upgrade", "--image", NEW)
    assert ran.returncode == 0, ran.stdout[-2000:] + ran.stderr[-2000:]
    assert f"Already on {NEW}, which is not serving: starting it." in ran.stdout
    assert "Nothing to do" not in ran.stdout
    lines = site.lines()
    assert first(lines, "mendari.install check") < first(lines, "^run --rm -T migrate$")
    assert first(lines, "^run --rm -T migrate$") < first(lines, STARTS)
    assert site.running() == sorted(LONG_RUNNING)
    calls = len(lines)
    again = site.run("upgrade", "--image", NEW)
    assert again.returncode == 0 and f"Already on {NEW}, and it serves. Nothing to do." in (
        again.stdout
    )
    assert not [line for line in site.lines()[calls:] if line.startswith(("up", "stop", "run"))]


@posix
@pytest.mark.parametrize("migrates", [True, False])
def test_when_the_new_version_does_not_come_up_the_upgrade_says_start(
    tmp_path: Path, migrates: bool
) -> None:
    """Its database and .env are the new version's: once what stopped it is put right, `start`
    starts it, losing nothing. Going back is named second, as what it is."""
    site = upgrading(
        tmp_path,
        marks="2.0" if migrates else "3.0",
        writers=ACROSS if migrates else {OLD: "3.2", NEW: "3.2"},
        migrate_says=MIGRATED if migrates else UP_TO_DATE,
        rules=[
            {"when": "up -d --remove-orphans", "status": 1, "err": "port is already allocated\n"}
        ],
    )
    ran = site.run("upgrade", "--image", NEW)
    assert ran.returncode == 1
    said = ran.stderr.strip().splitlines()[-1]
    assert "the new version did not come up" in said
    assert said.index("./mendari-site start") < said.index("./mendari-site rollback")
    if migrates:
        (made,) = site.made()
        assert f"./mendari-site rollback --restore backups/{made}" in said
    else:
        assert "--restore" not in said


@posix
def test_a_backup_failure_rechecks_both_marks_before_starting_the_version_before_again(
    tmp_path: Path,
) -> None:
    """A failed backup means no migration was attempted. A lost migration reply does not."""
    failing = "-T jobs upgrade-backup"
    site = upgrading(
        tmp_path,
        marks="2.0",
        writers=ACROSS,
        migrate_says=MIGRATED,
        rules=[{"when": failing, "status": 1, "err": "it failed\n"}],
    )
    ran = site.run("upgrade", "--image", NEW)
    assert ran.returncode == 1
    assert site.settings()["MENDARI_IMAGE"] == OLD
    started = [call for call in site.called() if re.search(STARTS, call["line"])]
    assert [call["image"] for call in started] == [OLD]
    assert site.running() == sorted(LONG_RUNNING)
    assert not (site.backups / ".upgrade").exists()
    assert f"{OLD} serves again" in ran.stderr.strip().splitlines()[-1]


# Both stores are due; the engine's migrates and the registry's then stops (each store migrates
# in its own transaction): what `migrate` printed before it failed.
ENGINE_ONLY = "mendari-engine: migrated from /1 to /3\n"
REGISTRY_MIGRATED = (
    "mendari-engine: /3, up to date\nmendari-registry: migrated from /1 to /2\n"
    "the database is up to date for Mendari 9.9.9\n"
)


@posix
def test_a_migration_that_stops_between_stores_starts_nothing_and_keeps_the_first_backup(
    tmp_path: Path,
) -> None:
    """The engine's store migrated and the registry's did not: the version before cannot open
    the engine's store any more, so it is not started on it, and the backup made before anything
    migrated is noted for going back. Run again, the upgrade finishes the registry's store and
    keeps that note. A new backup would hold a migrated engine the old image cannot open."""
    site = upgrading(
        tmp_path,
        marks="1.1",
        writers={OLD: "1.1", NEW: "3.2"},
        rules=[
            {
                "when": "-T migrate",
                "status": 1,
                "out": ENGINE_ONLY,
                "marks": "3.1",
                "err": "mendari-registry: the migration gave up waiting for hub_events\n",
            }
        ],
    )
    ran = site.run("upgrade", "--image", NEW)
    assert ran.returncode == 1
    [before] = site.made()
    assert site.note().items() >= {"from": OLD, "to": NEW, "backup": before}.items()
    assert not [call for call in site.called() if re.search(STARTS, call["line"])]
    assert "upgrade again" in ran.stderr and before in ran.stderr
    state = json.loads(site.state.read_text())
    state.update(rules=[], migrate_says=REGISTRY_MIGRATED)
    site.state.write_text(json.dumps(state))
    again = site.run("upgrade", "--resume")
    assert again.returncode == 0, again.stdout[-2000:] + again.stderr[-2000:]
    assert site.made() == [before]
    assert site.note().items() >= {"from": OLD, "to": NEW, "backup": before}.items()
    assert site.settings()["MENDARI_IMAGE"] == NEW


@posix
def test_going_back_to_a_newer_version_that_migrates_is_done_as_an_upgrade(tmp_path: Path) -> None:
    """After a rollback that restored a backup, .env names the older version and keeps the newer
    one as the version before. Going back to it opens the database (it reads an older schema),
    and migrates it: so it goes as an upgrade that migrates does, stopped first, backed up with
    nothing writing, the backup noted, never migrated under the version running."""
    site = Site(
        tmp_path, image=OLD, previous=NEW, marks="2.0", writers=ACROSS, migrate_says=MIGRATED
    )
    (site.backups / KEPT).write_text("the first upgrade's backup")
    (site.backups / ".upgrade").write_text(f"from={OLD}\nto={NEW}\nbackup={KEPT}\n")
    ran = site.run("rollback")
    assert ran.returncode == 0, ran.stdout[-2000:] + ran.stderr[-2000:]
    lines = site.lines()
    order = [
        site.checked_with(NEW),
        first(lines, "audit verify --db"),
        first(lines, r"jobs forks$"),
        first(lines, "mendari.install added"),
        first(lines, "mendari.install check"),
        first(lines, r"^stop proxy jobs engine$"),
        first(lines, BACKUP),
        first(lines, r"^run --rm -T migrate$"),
        first(lines, "mendari.install image"),
        first(lines, STARTS),
    ]
    assert order == sorted(order)  # the upgrade's checks, read-only, before anything stops
    assert {
        site.called()[i]["image"] for i in (order[0], order[1], order[3], order[4], order[7])
    } == {NEW}
    steps = re.findall(r"^== (\d) of (\d)\. ", ran.stdout, re.M)
    assert steps == [(str(n), "9") for n in range(1, 10)]
    (made,) = site.made()
    assert (
        site.note().items() >= {"from": OLD, "to": NEW, "backup": made}.items()
    )  # the backup going back needs
    now = site.settings()
    assert (now["MENDARI_IMAGE"], now["MENDARI_IMAGE_PREVIOUS"]) == (NEW, OLD)
    assert f"backups/{made}" in ran.stdout and "copy it off this machine" in ran.stdout


@posix
def test_a_rebuilt_image_does_not_inherit_another_images_rollback_authority(tmp_path: Path) -> None:
    site = rolled_forward(tmp_path)
    rebuilt = "mendari-engine:site-0123456789ab"
    site.write_settings(rebuilt, OLD)
    site_state(
        site,
        writers={**ACROSS, rebuilt: "3.2"},
        ids={rebuilt: "sha256:" + "0123456789ab" + "b" * 52},
    )
    refused = site.run("rollback", "--restore", f"backups/{KEPT}", "--yes")
    assert refused.returncode == 1 and "no matching backups/.upgrade" in refused.stderr
    assert site.settings()["MENDARI_IMAGE"] == rebuilt and site.running() == sorted(LONG_RUNNING)


def test_the_logs_settings_are_in_both_settings_tables() -> None:
    """The five settings of the engine's log (ADR-0039, point 4; read by `settings.log_settings`
    and `settings.log_origin`) each have their row in the operations guide's settings table, and
    the install guide's row for the key names the other four."""
    names = (
        settings.LOG_KEY,
        settings.LOG_NEXT_KEY,
        settings.LOG_BATCH_MS,
        settings.LOG_LAG_ALERT_S,
        settings.LOG_ORIGIN,
    )
    guide = (ROOT / "docs" / "deploying-with-phi.md").read_text()
    rows = set(re.findall(r"(?m)^\| `(MENDARI_LOG_[A-Z_]+)` \|", guide))
    assert rows == set(names)
    install = (ROOT / "docs" / "guides" / "install-at-your-site.md").read_text()
    first = f"| `{settings.LOG_KEY}`"
    (row,) = [line for line in install.splitlines() if line.startswith(first)]
    assert all(f"`{name}`" in row for name in names)


def test_the_release_keys_settings_are_in_both_settings_tables() -> None:
    """The four settings of the release key (ADR-0037, section 4, point 5; read by
    `settings.release_settings`) each have their row in the operations guide's settings table,
    and the install guide's row for the key names the other three."""
    names = (
        settings.RELEASE_KEY,
        settings.RELEASE_NEXT_KEY,
        settings.RELEASE_PREVIOUS_KEYS,
        settings.RELEASE_TTL_S,
    )
    guide = (ROOT / "docs" / "deploying-with-phi.md").read_text()
    rows = set(re.findall(r"(?m)^\| `(MENDARI_RELEASE_[A-Z_]+)` \|", guide))
    assert rows == set(names)
    install = (ROOT / "docs" / "guides" / "install-at-your-site.md").read_text()
    first = f"| `{settings.RELEASE_KEY}`"
    (row,) = [line for line in install.splitlines() if line.startswith(first)]
    assert all(f"`{name}`" in row for name in names)


HEAD_NOTE = "log.example/a\n7\nAAAA\ntime 1\n\n-- log.example/a AAAA\n"


@posix
@pytest.mark.skipif(shutil.which("jq") is None, reason="jq is not installed here")
@pytest.mark.parametrize(
    ("head", "note", "asked"),
    [
        (json.dumps({"note": HEAD_NOTE}), HEAD_NOTE, ["from=5&to=7", "from=6&to=7"]),
        # No head at all: the one way the follower is given none.
        (None, None, ["from=5&to=6"]),
        # Answers that are no head: `follow` is given each, to refuse, and the export.
        ("<html>maintenance</html>", "", ["from=5&to=6"]),
        ("", "", ["from=5&to=6"]),
        ("[]", "", ["from=5&to=6"]),
        ("{}", "null", ["from=5&to=6"]),
        # A second line that is no size goes neither into arithmetic nor into an address.
        *(
            (json.dumps({"note": f"o\n{size}\n"}), f"o\n{size}\n", ["from=5&to=6"])
            for size in ("[1-9]", "{8,9}", "8&to=9", "-1", "08", "9" * 19, "x[$(touch ran)]")
        ),
    ],
)
def test_the_documented_follower_checks_the_export_whatever_the_engine_answers(
    tmp_path: Path, head: str | None, note: str | None, asked: list[str]
) -> None:
    """The guide's follower (docs/operations/log-export.md), with `curl` and `node` stand-ins: an
    engine cannot put off the export's check by what it serves as its head."""
    text = (ROOT / "docs" / "operations" / "log-export.md").read_text()
    part = text.split("## Following a log from outside", 1)[1]
    found = re.search(r"```bash\n(#!/bin/sh\n.*?)```", part, re.S)
    assert found is not None, "the follower's script is in the guide"
    folder, tools, answers = (tmp_path / name for name in ("follow", "tools", "answers"))
    for made in (folder, tools, answers):
        made.mkdir()
    assert "cd /srv/mendari-follow\n" in found.group(1)
    script = found.group(1).replace("cd /srv/mendari-follow", f"cd {shlex.quote(str(folder))}")
    (folder / "kept.txt").write_text("5\n")
    if head is not None:
        (answers / "head").write_text(head)
    (answers / "keys").write_text("{}")
    (answers / "checkpoint").write_text(HEAD_NOTE.replace("\n7\n", "\n6\n"))
    (answers / "log-keys.json").write_text("{}")
    # curl: the answer named as the address's last part, or its exit for a refused request.
    (tools / "curl").write_text(
        '#!/bin/sh\nfor url; do :; done\necho "$url" >>"$ASKED"\n'
        'cat "$ANSWERS/${url##*/}" 2>/dev/null || exit 22\n'
    )
    (tools / "node").write_text('#!/bin/sh\necho "$*" >"$FOLLOWED"\nprintf "valid\\nkept: 6\\n"\n')
    for tool in ("curl", "node"):
        (tools / tool).chmod(0o755)
    environment = {
        "PATH": f"{tools}{os.pathsep}{os.environ['PATH']}",
        "ASKED": str(tmp_path / "asked"),
        "ANSWERS": str(answers),
        "FOLLOWED": str(tmp_path / "followed"),
    }
    run = subprocess.run(
        ["sh", "-c", script], env=environment, capture_output=True, text=True, check=False
    )
    assert run.returncode == 0, run.stderr
    assert run.stdout == "valid\nkept: 6\n"
    assert "integer" not in run.stderr and "number" not in run.stderr
    followed = (tmp_path / "followed").read_text()
    assert "--export new/export --export-proof new/export-proof" in followed
    assert ("--head new/head --proof new/proof" in followed) == (note is not None)
    if note is not None:
        assert (folder / "new" / "head").read_text() == note
    requests = (tmp_path / "asked").read_text().splitlines()
    proofs = [url.split("?", 1)[1] for url in requests if "/proof/consistency?" in url]
    assert proofs == asked
    assert (folder / "kept.txt").read_text() == "6\n"
    assert not (folder / "ran").exists()
