# SPDX-License-Identifier: Apache-2.0
"""The supply chain is pinned (threat model E5): every action by commit SHA, every image by
digest, every download by checksum, and the image and build backend from known versions. A tag
can be moved by whoever controls it; a SHA or a digest cannot. These tests keep new workflow
steps, services and images from slipping back to tags."""

from __future__ import annotations

import io
import json
import re
import shlex
import sys
import tomllib
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = sorted((ROOT / ".github" / "workflows").glob("*.yml"))
INFERNO = ROOT / "sandbox" / "inferno"
# The scripted Inferno suites' image and compose project (LP-23l): the CRD kit with the Bulk
# Data kit beside it, on their own lock.
SCRIPTED = INFERNO / "scripted"
COMPOSE_FILES = [
    ROOT / "docker-compose.yml",
    ROOT / "deploy" / "onprem" / "docker-compose.yml",
    ROOT / "deploy" / "site" / "docker-compose.yml",
    SCRIPTED / "docker-compose.yml",
]
# The installs an operator runs, whose Postgres CI is to test (`test_ci_tests_the_postgres_...`).
INSTALLS = [
    ROOT / "deploy" / "site" / "docker-compose.yml",
    ROOT / "deploy" / "onprem" / "docker-compose.yml",
]
# Each Dockerfile, with the least number of FROM lines it has (the engine's is multi-stage).
DOCKERFILES = {ROOT / "Dockerfile": 2, SCRIPTED / "Dockerfile": 1}
# Each Inferno image: its folder, the kit it builds from source (the one gem of its lock
# without a checksum: it is fetched by commit), and the Linux platforms its lock lists (the
# images CI builds, amd64, and a local run on Apple silicon, arm64).
INFERNO_IMAGES = {
    "scripted": (
        SCRIPTED,
        "davinci_crd_test_kit (0.15.0)",
        ["aarch64-linux", "aarch64-linux-gnu", "arm-linux", "x86-linux", "x86_64-linux"],
    ),
}

COMMIT_PIN = re.compile(r"^[\w.-]+/[\w./-]+@[0-9a-f]{40}$")
# The comment Dependabot keeps in step with the SHA, and the only way a reader sees the version.
USES_LINE = re.compile(r"^\s*(?:-\s+)?uses:\s+(\S+)(.*)$")
VERSION_COMMENT = re.compile(r"^\s+# v\d+\.\d+\.\d+\s*$")
DIGEST_PIN = re.compile(r"@sha256:[0-9a-f]{64}$")

# `docker run` options that take a value, and those that do not. An option in neither set fails
# the test, so the parser never silently mistakes an option's value for the image.
RUN_VALUE_OPTIONS = {
    "-v", "--volume", "-e", "--env", "--env-file", "--network", "--name", "-p", "--publish",
    "-w", "--workdir", "--entrypoint", "-u", "--user", "--platform", "--mount",
}  # fmt: skip
RUN_FLAGS = {"--rm", "-i", "-t", "-it", "-d", "--init", "--read-only"}
PUNCTUATION = ";&|()\n"


def _workflow(path: Path) -> dict[str, Any]:
    loaded = yaml.safe_load(path.read_text())
    assert isinstance(loaded, dict), path
    return loaded


def _steps(path: Path) -> Iterator[dict[str, Any]]:
    for job in _workflow(path)["jobs"].values():
        yield from job.get("steps", [])


def _scripts(path: Path) -> Iterator[str]:
    for step in _steps(path):
        if "run" in step:
            yield step["run"]


class _Script(io.StringIO):
    """A script as `shlex` reads it, but for a comment: shlex reads one with `readline`, which took
    its line's newline too, so the command on the next line was read as words of the commented
    one, unread (found in the eleventh fix round: `echo starting  # a note` and, on the next line,
    a `docker run` of another Postgres passed; `skopeo --version  # ...` in release.yml hid the
    build below it). The newline is left to end the command."""

    def readline(self, size: int | None = -1) -> str:  # type: ignore[override]  # typeshed's IOBase
        line = super().readline(-1 if size is None else size)
        if line.endswith("\n"):
            self.seek(self.tell() - 1)
            return line[:-1]
        return line


def _tokens(script: str) -> list[str]:
    """Shell words, with command separators as their own tokens (newlines included, since a
    newline ends a command unless escaped, a comment's too)."""
    lexer = shlex.shlex(
        _Script(script.replace("\\\n", " ")), posix=True, punctuation_chars=PUNCTUATION
    )
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    return list(lexer)


def _is_separator(token: str) -> bool:
    return set(token) <= set(PUNCTUATION)


def _docker_run_images(script: str) -> Iterator[str]:
    """The image each command of a script starts with a container tool's `run` or `create`
    (`docker run`, `docker container run`, `podman run`, `nerdctl run`...)."""
    for words in _commands(script):
        program, arguments = _program(words)
        if program in CONTAINER_TOOLS:
            if arguments[:1] == ["container"]:
                arguments = arguments[1:]
            if arguments[:1] in (["run"], ["create"]):
                yield _container_image(arguments[1:])


def _shell_name(text: str) -> str:
    """`$image` and `${image}` are the same variable (and `${a}b` stays apart from `$ab`)."""
    return re.sub(r"\$(?:\{(\w+)\}|(\w+))", lambda m: "${%s}" % (m[1] or m[2]), text)


def _skopeo_copies(script: str) -> Iterator[tuple[str, str]]:
    """The source and destination of each `skopeo copy`: its last two words."""
    tokens = _tokens(script)
    for i in range(len(tokens) - 1):
        if tokens[i] == "skopeo" and tokens[i + 1] == "copy":
            j = i + 2
            while j < len(tokens) and not _is_separator(tokens[j]):
                j += 1
            words = [word for word in tokens[i + 2 : j] if not word.startswith("-")]
            if len(words) >= 2:
                yield words[-2], words[-1]


def _docker_built_tags(script: str) -> set[str]:
    """Tags a script builds (`docker build -t`), or loads from an archive it built
    (`skopeo copy oci-archive:<file> docker-daemon:<tag>`; a registry source is not built)."""
    tokens = _tokens(script)
    tags: set[str] = {
        _shell_name(destination.removeprefix("docker-daemon:"))
        for source, destination in _skopeo_copies(script)
        if destination.startswith("docker-daemon:")
        and source.startswith(("oci-archive:", "docker-archive:"))
    }
    for i in range(len(tokens) - 1):
        if tokens[i] == "docker" and tokens[i + 1] == "build":
            j = i + 2
            while j < len(tokens) - 1 and not _is_separator(tokens[j]):
                if tokens[j] in ("-t", "--tag"):
                    tags.add(_shell_name(tokens[j + 1]))
                j += 1
    return tags


def test_the_workflows_and_files_are_there() -> None:
    names = {p.name for p in WORKFLOWS}
    assert {"ci.yml", "release.yml", "agents.yml", "conformance.yml", "terminology.yml"} <= names
    assert "images.yml" not in names  # images are published by release.yml, after its build
    assert all(p.exists() for p in COMPOSE_FILES)


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda p: p.name)
def test_every_action_is_pinned_to_a_commit_with_its_version(path: Path) -> None:
    pinned = 0
    for number, line in enumerate(path.read_text().splitlines(), 1):
        match = USES_LINE.match(line)
        if not match:
            continue
        ref, rest = match.groups()
        if ref.startswith("./"):
            continue  # a local action lives in this repository, at this commit
        assert COMMIT_PIN.match(ref), f"{path.name}:{number}: {ref} is not pinned to a commit"
        assert VERSION_COMMENT.match(rest), f"{path.name}:{number}: no '# vX.Y.Z' comment"
        pinned += 1
    # The line scan saw every step that uses an action (none hides in YAML flow style): each
    # but the local one (`uses: ./`, the repository's own action.yml, whose own steps
    # tests/test_ci_action.py holds to the same rule).
    jobs = _workflow(path)["jobs"].values()  # a job that calls a workflow `uses:` it too
    used = [held["uses"] for held in [*_steps(path), *jobs] if "uses" in held]
    assert pinned == sum(1 for action in used if not action.startswith("./")), path.name


def test_a_workflow_a_job_calls_is_pinned_as_an_action_is(tmp_path: Path) -> None:
    """A job that calls a workflow of another repository (`uses:` at the job's level) is pinned
    to a commit with its version, as an action is, and counted with the actions (the eighth
    re-check's finding 4: the count of `uses:` lines read only steps, so a pinned call failed it
    for the count, and the one-Postgres test did not read it)."""
    call = f"example/db-tests/.github/workflows/db.yml@{SHA}"
    workflow = tmp_path / "called.yml"
    workflow.write_text(f"on: push\njobs:\n  database-tests:\n    uses: {call}  # v1.0.0\n")
    test_every_action_is_pinned_to_a_commit_with_its_version(workflow)
    workflow.write_text("on: push\njobs:\n  database-tests:\n    uses: example/db/x.yml@v1\n")
    with pytest.raises(AssertionError, match="is not pinned to a commit"):
        test_every_action_is_pinned_to_a_commit_with_its_version(workflow)


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda p: p.name)
def test_checkouts_leave_no_credentials_behind(path: Path) -> None:
    # No workflow pushes, so no later step (or a compromised dependency) needs the token.
    for step in _steps(path):
        if step.get("uses", "").startswith("actions/checkout@"):
            assert step.get("with", {}).get("persist-credentials") is False, path.name


def test_every_workflow_installs_the_same_pinned_uv() -> None:
    versions = {
        step.get("with", {}).get("version")
        for path in WORKFLOWS
        for step in _steps(path)
        if step.get("uses", "").startswith("astral-sh/setup-uv@")
    }
    assert len(versions) == 1, versions
    (version,) = versions
    assert re.fullmatch(r"\d+\.\d+\.\d+", str(version)), version
    # The Dockerfile copies the same uv, so the image is built by the uv CI uses.
    assert f"ghcr.io/astral-sh/uv:{version}@sha256:" in (ROOT / "Dockerfile").read_text()


def test_every_job_that_uses_cosign_installs_the_same_pinned_cosign() -> None:
    """The release signs with cosign and checks its signatures with it. The installer action is
    pinned by commit like every action; the cosign it installs is named beside it, one version
    in every job (Dependabot moves the action, not this: bump it by hand, CONTRIBUTING.md). The
    action carries a sha256 for one cosign only, the 3.1.5 it starts from: it checks that one
    against it, then with it verifies the version named here by the signature bundles published
    beside that version (Sigstore's, and one made with cosign's release key)."""
    installs = [
        step
        for path in WORKFLOWS
        for step in _steps(path)
        if step.get("uses", "").startswith("sigstore/cosign-installer@")
    ]
    assert len(installs) == 2  # the job that signs, and the job that verifies
    assert all(set(step["with"]) == {"cosign-release"} for step in installs)
    (version,) = {step["with"]["cosign-release"] for step in installs}
    assert re.fullmatch(r"v\d+\.\d+\.\d+", version), version
    # 3.1.6 is the first whose `cosign verify` takes only a signature for a signature.
    assert tuple(int(part) for part in version[1:].split(".")) >= (3, 1, 6)
    # No workflow gets cosign another way, and none runs it without installing it.
    for path in WORKFLOWS:
        for job in _workflow(path)["jobs"].values():
            steps = job.get("steps", [])
            runs_cosign = any(re.search(r"\bcosign\b", step.get("run", "")) for step in steps)
            checks_a_release = any("verify_release.py" in step.get("run", "") for step in steps)
            installed = any(step in installs for step in steps)
            assert installed == (runs_cosign or checks_a_release), path.name


def _workflow_images(path: Path) -> Iterator[tuple[str, set[str]]]:
    built: set[str] = set()
    for script in _scripts(path):
        built |= _docker_built_tags(script)
    for job in _workflow(path)["jobs"].values():
        for service in job.get("services", {}).values():
            yield service["image"], built
        if "container" in job:
            container = job["container"]
            yield (container if isinstance(container, str) else container["image"]), built
        for step in job.get("steps", []):
            uses, given = step.get("uses", ""), step.get("with", {})
            if uses.startswith("docker://"):
                yield uses.removeprefix("docker://"), built
            # Actions that pull an image of their own: their defaults are moving tags.
            if uses.startswith("docker/setup-qemu-action@"):
                yield given.get("image", "tonistiigi/binfmt:latest"), built
            if uses.startswith("docker/setup-buildx-action@"):
                options = dict(o.split("=", 1) for o in given.get("driver-opts", "").split())
                yield options.get("image", "moby/buildkit:buildx-stable-1"), built
            if "run" in step:
                for image in _docker_run_images(step["run"]):
                    yield image, built
                for source, _ in _skopeo_copies(step["run"]):
                    if source.startswith("docker://"):
                        yield source.removeprefix("docker://"), built


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda p: p.name)
def test_every_workflow_image_is_pinned_by_digest(path: Path) -> None:
    for image, built in _workflow_images(path):
        if _shell_name(image) in built:
            continue  # built from this repository's Dockerfile earlier in the same workflow
        assert DIGEST_PIN.search(image), f"{path.name}: {image} is not pinned by digest"


def test_the_image_parser_sees_the_images_it_should() -> None:
    # Guards the parser itself: the scan above must find the ZAP image and the services.
    images = {image for path in WORKFLOWS for image, _ in _workflow_images(path)}
    assert any(image.startswith("ghcr.io/zaproxy/zaproxy:") for image in images)
    assert any(image.startswith("postgres:") for image in images)
    assert "mendari-engine:ci" in images
    assert any(image.startswith("moby/buildkit:") for image in images)  # an action's own image
    assert list(_docker_run_images("docker run --rm --network host -v a:b img:1 cmd")) == ["img:1"]
    # Only a tag loaded from an archive counts as built here; a registry's never does.
    assert _docker_built_tags('skopeo copy oci-archive:/a.tar "docker-daemon:${image}"') == {
        "${image}"
    }
    assert _docker_built_tags("skopeo copy docker://postgres:16 docker-daemon:pg:16") == set()
    assert _shell_name("$image") == _shell_name("${image}") != _shell_name("${ima}ge")


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda p: p.name)
def test_every_sbom_generator_is_pinned_by_digest(path: Path) -> None:
    """BuildKit runs the generator an `--attest type=sbom` names on the finished image; its
    default is a moving tag."""
    for script in _scripts(path):
        if "type=sbom" not in script:
            continue
        generators = re.findall(r"type=sbom,generator=([^\s\",]+)", script)
        assert generators, f"{path.name}: an SBOM attestation without a pinned generator"
        for image in generators:
            assert DIGEST_PIN.search(image), f"{path.name}: {image} is not pinned by digest"


def test_the_release_attaches_an_sbom_from_a_pinned_generator() -> None:
    release = ROOT / ".github" / "workflows" / "release.yml"
    generators = [g for s in _scripts(release) for g in re.findall(r"generator=([^\s\",]+)", s)]
    assert len(generators) == 1 and generators[0].startswith(
        "docker.io/docker/buildkit-syft-scanner:"
    )


def _builders(path: Path, job: str) -> list[str]:
    steps = _workflow(path)["jobs"][job]["steps"]
    return [
        s["with"]["driver-opts"]
        for s in steps
        if s.get("uses", "").startswith("docker/setup-buildx-action@")
    ]


def test_ci_scans_the_sbom_from_the_releases_generator_and_builder() -> None:
    """CI's image-sbom job runs the release's SBOM scan on every change; it proves something
    only while it runs the same generator on the same builder (a bump changes both files)."""
    workflows = ROOT / ".github" / "workflows"
    found = {}
    for name in ("ci.yml", "release.yml"):
        found[name] = {
            g for s in _scripts(workflows / name) for g in re.findall(r"generator=([^\s\",]+)", s)
        }
    assert len(found["ci.yml"]) == 1 and found["ci.yml"] == found["release.yml"]
    assert _builders(workflows / "ci.yml", "image-sbom") == _builders(
        workflows / "release.yml", "images"
    )


@pytest.mark.parametrize("path", COMPOSE_FILES, ids=lambda p: str(p.relative_to(ROOT)))
def test_every_compose_image_is_pinned_by_digest(path: Path) -> None:
    services = yaml.safe_load(path.read_text())["services"]
    built = {s["image"] for s in services.values() if "build" in s and "image" in s}
    for name, service in services.items():
        image = service["image"]
        if image in built:
            continue  # this file builds it from the repository's Dockerfile
        if image.startswith("${"):
            continue  # the operator's own image; .env.example says to pin it by digest
        assert DIGEST_PIN.search(image), f"{path.name}: {name} uses {image}"


# Each image a workflow is meant to start, by its repository as the workflow writes it, and why.
# Started by a container tool, a job's `services:` or `container:`, an action, BuildKit (an SBOM's
# generator) or a compose file a workflow brings up; and each base an image a workflow or a
# compose file builds is built from, as its Dockerfile writes it (the eighth re-check's finding 4).
# Postgres is none of them: CI starts the installs' (`INSTALLS`), written as they write it. Any
# other image a workflow starts fails, so another Postgres, by any name, from any registry or
# mirror, or another build of it, fails (the seventh re-check's finding 8).
OTHER_IMAGES = {
    "python": "the engine image's base, Python on Debian (`Dockerfile`)",
    "ghcr.io/astral-sh/uv": "uv, whose binary the engine image's build copies (`Dockerfile`)",
    "ruby": "the scripted Inferno image's base (`sandbox/inferno/scripted/Dockerfile`)",
    "scratch": "no image: the sources image's empty base (`licenses/image/sources.Dockerfile`)",
    "edoburu/pgbouncer": "PgBouncer, in front of the test Postgres for the round trips' pooled run",
    "ghcr.io/zaproxy/zaproxy": "the ZAP scanner the security jobs run",
    "ghcr.io/navikt/mock-oauth2-server": "an OpenID provider for the sign-in tests",
    "docker.io/tonistiigi/binfmt": "QEMU, for the release's arm64 build",
    "moby/buildkit": "BuildKit, the builder buildx runs",
    "docker.io/docker/buildkit-syft-scanner": "the SBOM generator BuildKit runs on an image",
    "hapiproject/hapi": "HAPI FHIR, the sandboxes' FHIR server, on its own store",
    "smartonfhir/smart-launcher-2": "the SMART launcher of the sandbox",
    "redis": "Inferno's job queue, in the conformance sandbox",
    "infernocommunity/inferno-resource-validator": "Inferno's FHIR validator",
    "infernocommunity/fhirpath-service": "Inferno's FHIRPath service",
    "nginx": "the sandboxes' front",
}
# The tools that start a container, and their commands that start none and bind no name, which
# this test reads past; any other of their commands fails until the test reads it (the seventh
# re-check's finding 8: `docker container run` and `podman run` started an image unread).
CONTAINER_TOOLS = {"docker", "podman", "nerdctl"}
QUIET = {
    "logs", "exec", "ps", "inspect", "network", "stop", "rm", "rmi", "images", "push", "login",
    "logout", "volume", "version", "info", "cp", "kill", "wait",
}  # fmt: skip
# The commands of a tool's `image` group that start none and bind no name; its `build` is read as a
# build is, and its other commands as the tool's own of their names.
IMAGE_QUIET = {"ls", "list", "inspect", "rm", "remove", "prune", "history", "push"}
# A name is the job's own image only once a build the test reads binds it there (`_bound`). What
# else binds a name to an image fails until the test reads it (the ninth re-check's finding 2:
# `docker tag` and `docker image tag` bound the name of the engine image a workflow builds to
# another Postgres, which a `docker run` of that name then started unread). A `pull` binds the
# name it pulls, and a `save` writes an image out by its name for a `load` elsewhere: each fails
# where it names an image the job built, and starts nothing otherwise.
BINDS = {"tag", "load", "import", "commit"}
BY_NAME = {"pull", "save"}
# The shells GitHub runs a step's script with, by its own names for them: any other `shell:` runs
# the script through a program this test does not read (the ninth re-check's finding 2: a job's
# `defaults.run.shell` of `docker run ... {0}` started another Postgres unread).
GITHUB_SHELLS = {"bash", "sh", "pwsh", "python", "cmd", "powershell"}
# The commands of skopeo a workflow runs: a copy is read (`_copied`), and the others start nothing.
# A copy's options that take a value, and those that take none: any other fails, so that the two
# images a copy reads are never taken from an option's value.
SKOPEO_COMMANDS = {"copy", "inspect", "--version"}
SKOPEO_VALUE_OPTIONS = {
    "--override-arch", "--override-os", "--override-variant", "--digestfile", "--authfile",
    "--format",
}  # fmt: skip
SKOPEO_FLAGS = {"--all", "-a", "--quiet", "-q", "--preserve-digests"}
# Where a step's local action (`uses: ./...`) is read from: the repository's root.
REPOSITORY = ROOT
COMPOSE_QUIET = {"logs", "exec", "down", "ps", "config", "pull", "stop", "rm", "kill"}
COMPOSE_OPTIONS = {"-f", "--file", "-p", "--project-name", "--profile", "--env-file", "--ansi"}
# A compose command that starts containers or builds images: it names each file it reads with
# `-f` (the eighth re-check's finding 4: with none, Compose reads `compose.yaml` before
# `docker-compose.yml`, and `COMPOSE_FILE`, its documented behaviour).
COMPOSE_STARTS = ("up", "run", "create", "start")
COMPOSE_READS = (*COMPOSE_STARTS, "build")
# The options of a build (`docker build`, `docker buildx build`, `docker image build`) that take a
# value, and those that take none. Any other fails, so that no base is named where this test does
# not read it (`--build-context`, which can name an image, fails so).
BUILD_VALUE_OPTIONS = {
    "-f", "--file", "-t", "--tag", "--platform", "--build-arg", "--attest", "--output", "-o",
    "--target", "--label", "--progress", "--provenance", "--sbom", "--iidfile", "--metadata-file",
}  # fmt: skip
BUILD_FLAGS = {"--push", "--load", "--pull", "--no-cache", "-q", "--quiet", "--rm"}
# What moves a script to another folder, from which the files a compose command or a build reads
# would be others (the eighth re-check's finding 4: `cd deploy/pg-old && docker compose up -d`).
FOLDER_MOVERS = {"cd", "pushd", "popd"}
# Programs that start containers, clusters or databases otherwise, which no workflow runs; one
# that does fails until this test reads it. And Postgres's own programs that start a server, the
# runner's service managers, and its package managers, whose installs of Postgres are held to the
# client tools (`CLIENT_TOOLS`).
UNREAD_TOOLS = {
    "docker-compose", "kubectl", "buildah", "ctr", "crictl", "finch", "lima", "limactl",
    "colima", "minikube", "kind", "k3d", "helm", "vagrant", "runc", "lxc", "systemd-nspawn",
}  # fmt: skip
POSTGRES_SERVERS = {
    "postgres", "postmaster", "pg_ctl", "pg_ctlcluster", "pg_createcluster", "initdb",
    "pg_upgrade", "pg_basebackup",
}  # fmt: skip
SERVICE_MANAGERS = {"systemctl", "service", "launchctl", "rc-service", "supervisorctl"}
PACKAGE_MANAGERS = {
    "apt-get", "apt", "brew", "yum", "dnf", "apk", "snap", "port", "zypper", "pacman", "choco",
    "winget", "conda", "nix-env",
}  # fmt: skip
POSTGRES_CLIENTS = {"pg_dump", "pg_restore", "psql", "pg_isready", "echo"}
# What names Postgres in a workflow, case aside: its name, its programs, its package repository.
POSTGRES_WORD = re.compile(r"postgres|psql|\bpg_|pgdg|initdb|postmaster", re.IGNORECASE)
# The commands that install Postgres's client tools on the runner, which start no server: the
# PostgreSQL apt repository's own script, and the client of 16, as the jobs match the server.
CLIENT_TOOLS = {
    ("apt-get", "install -y postgresql-common"),
    ("apt.postgresql.org.sh", "-y"),
    ("apt-get", "install -y postgresql-client-16"),
}
# The words of a command before its program: the shell's, and those that run it otherwise.
SHELL_WORDS = {"if", "then", "else", "elif", "fi", "do", "done", "while", "until", "!", "{", "}"}
RUNNERS = {"sudo", "env", "time", "exec", "command", "nohup"}
# A connection's address, which names Postgres and starts nothing.
CONNECTION = re.compile(r"postgres(?:ql)?://[^\s'\"]+")
# The actions the workflows use, by repository, none of which starts a database (each image an
# action pulls is read where the action names it); one not here fails until a person adds it.
ACTIONS = {
    "actions/checkout", "actions/upload-artifact", "actions/download-artifact", "actions/cache",
    "actions/setup-node", "actions/setup-java", "actions/attest", "actions/upload-pages-artifact",
    "actions/deploy-pages", "astral-sh/setup-uv", "docker/login-action",
    "docker/setup-buildx-action", "docker/setup-qemu-action", "sigstore/cosign-installer",
    "pypa/gh-action-pypi-publish",
}  # fmt: skip


def _repository(image: str) -> str:
    """An image's repository, as written: what is before its tag (`:...` after the last `/`) and
    its digest (`@...`)."""
    name = image.partition("@")[0]
    last = name.rsplit("/", 1)[-1]
    return name[: len(name) - len(last) + last.index(":")] if ":" in last else name


def _commands(script: str) -> list[list[str]]:
    """A script's commands, each as its words, split where the shell ends one."""
    found: list[list[str]] = [[]]
    for token in _tokens(script):
        if _is_separator(token):
            found.append([])
        else:
            found[-1].append(token)
    return [words for words in found if words]


def _program(words: list[str]) -> tuple[str, list[str]]:
    """A command's program, by its file's name, and its arguments: past the shell's own words,
    a variable's assignment, and `sudo`, `env` and the like with their options."""
    at = 0
    while at < len(words):
        if words[at] in SHELL_WORDS or re.fullmatch(r"[A-Za-z_]\w*=.*", words[at]):
            at += 1
        elif words[at] in RUNNERS:
            at += 1
            while at < len(words) and words[at].startswith("-"):
                at += 1
        else:
            return words[at].rsplit("/", 1)[-1], words[at + 1 :]
    return "", []


def _container_image(arguments: list[str]) -> str:
    """The image a `run` or `create` of a container tool starts: its first word past the
    options, each read as `RUN_VALUE_OPTIONS` or `RUN_FLAGS` says, or the test fails."""
    at = 0
    while arguments[at].startswith("-"):
        option = arguments[at]
        if option in RUN_VALUE_OPTIONS:
            at += 2
        elif option in RUN_FLAGS or "=" in option:
            at += 1
        else:
            pytest.fail(f"unknown docker run option {option!r}: add it to this test")
    return arguments[at]


def _compose_images(
    arguments: list[str], folder: Path, said: str, unknown: str
) -> Iterator[tuple[str, bool]]:
    """The images `docker compose ARGUMENTS` starts, each with whether the compose file builds
    it: every service of each file it names with `-f`, from `folder`, where its command starts
    containers (`COMPOSE_STARTS`); and where it starts or builds them (`COMPOSE_READS`), every
    base each service it builds is built from (`_built_from`), as images it starts. A command
    that starts none (`COMPOSE_QUIET`) is not read. One that reads a file and names none with
    `-f`, or runs where the folder is not known (`unknown`: the step moved, or its job or the
    workflow has a default folder), fails; so does any other command, option or file the test
    does not read."""
    files: list[str] = []
    at = 0
    while at < len(arguments) and arguments[at].startswith("-"):
        assert arguments[at] in COMPOSE_OPTIONS, f"compose option {arguments[at]!r}: read it here"
        if arguments[at] in ("-f", "--file"):
            files.append(arguments[at + 1])
        at += 2
    command = arguments[at] if at < len(arguments) else ""
    if command in COMPOSE_QUIET:
        return
    assert command in COMPOSE_READS, f"compose {command!r}: read it here"
    assert files, (
        f"{said}: names no compose file with -f, so which it reads is Compose's choice "
        "(`compose.yaml` before `docker-compose.yml`, or `COMPOSE_FILE`): name each, from the "
        "repository's root"
    )
    assert not unknown, (
        f"{said}: {unknown}, so the files it reads are not known: name them from the "
        "repository's root"
    )
    for name in files:
        path = folder / name
        compose = yaml.safe_load(path.read_text())
        assert "include" not in compose, f"{name}: an included file, which this test does not read"
        services = compose["services"]
        built = {held["image"] for held in services.values() if "build" in held and "image" in held}
        for service, held in services.items():
            assert "extends" not in held, f"{name}: {service} extends another, unread here"
            if "build" in held:
                build = held["build"]
                build = {"context": build} if isinstance(build, str) else build
                unread = set(build) - {"context", "dockerfile", "args", "target"}
                assert not unread, f"{name}: {service} builds with {sorted(unread)}, unread here"
                frontend = "BUILDKIT_SYNTAX" in str(build.get("args", ""))
                assert not frontend, f"{name}: {service} names BuildKit's frontend, unread here"
                context = path.parent / build.get("context", ".")
                said_ = f"{said}: {name}: {service}"
                for base in _built_from(context / build.get("dockerfile", "Dockerfile"), said_):
                    yield base, False
            if command not in COMPOSE_STARTS:
                continue
            if "image" in held or "build" in held:
                image = held.get("image", f"{name}:{service}")
                yield image, "build" in held or image in built  # one a service of the file builds
            else:
                pytest.fail(f"{name}: {service} names no image and builds none")


def _built_from(dockerfile: Path, said: str) -> list[str]:
    """The images a Dockerfile builds from: each `FROM` base but a stage of its own, and each image
    a `COPY --from=` or a `RUN --mount=...,from=` takes files from (the eighth re-check's finding
    4: an image a workflow built from another Postgres passed, as built). One written with a
    variable is given as written, and fails as no image the lists name. A parser directive that
    names the frontend BuildKit runs (`# syntax=`, an image), or another escape character
    (`# escape=`), which this reading does not follow, fails."""
    path = dockerfile.resolve()
    assert path.is_file(), f"{said}: builds from {dockerfile}, which this test cannot read"
    text = path.read_text()
    head = text.split("\nFROM", 1)[0] if not text.startswith("FROM") else ""
    directive = re.search(r"^#\s*(syntax|escape)\s*=", head, re.IGNORECASE | re.MULTILINE)
    assert directive is None, (
        f"{said}: {dockerfile} sets `{directive and directive[1]}`, unread here"
    )
    stages: set[str] = set()
    found: list[str] = []
    for line in text.replace("\\\n", " ").splitlines():
        words = line.split()
        instruction = words[0].upper() if words else ""
        options = [word for word in words[1:] if word.startswith("--")]
        if instruction == "FROM":
            rest = [word for word in words[1:] if not word.startswith("--")]
            found += [rest[0]] if rest[0] not in stages else []
            if len(rest) == 3 and rest[1].upper() == "AS":
                stages.add(rest[2])
        sources = [
            option.removeprefix("--from=") for option in options if option.startswith("--from=")
        ]
        sources += [
            part.removeprefix("from=")
            for option in options
            if option.startswith("--mount=")
            for part in option.removeprefix("--mount=").split(",")
            if part.startswith("from=")
        ]
        found += [source for source in sources if source not in stages and not source.isdigit()]
    return found


def _build_images(arguments: list[str], folder: Path, said: str, unknown: str) -> list[str]:
    """The images a build (`docker build`, `docker buildx build`, `docker image build`, past its
    command) builds from (`_built_from`): its Dockerfile, named with `-f` from `folder`, or its
    context's own. Each option is read as `BUILD_VALUE_OPTIONS` or `BUILD_FLAGS` says, or the
    test fails, and so does a build where the folder is not known (`unknown`)."""
    assert not unknown, f"{said}: {unknown}, so the Dockerfile it reads is not known"
    dockerfile, contexts, at = "", [], 0
    while at < len(arguments):
        option, _, value = arguments[at].partition("=")
        if not option.startswith("-"):
            contexts.append(arguments[at])
        elif option in BUILD_VALUE_OPTIONS:
            if not value:
                at += 1
                value = arguments[at]
            dockerfile = value if option in ("-f", "--file") else dockerfile
            assert not value.startswith("BUILDKIT_SYNTAX"), f"{said}: names BuildKit's frontend"
        elif option not in BUILD_FLAGS:
            pytest.fail(f"{said}: build option {option!r}: read it here")
        at += 1
    assert len(contexts) == 1, f"{said}: a build of {contexts}, not of one context"
    return _built_from(folder / (dockerfile or f"{contexts[0]}/Dockerfile"), said)


def _started(path: Path) -> Iterator[tuple[str, str]]:
    """Each image a workflow starts, with where it does, but those its job built: by a container
    tool, a job's `services:` or `container:`, an action (a local one's steps read as the job's
    own: `_steps_of`), BuildKit (an SBOM's generator), a registry copied from, or a compose file it
    brings up. Each job's steps are read in order, each script command by command (`_commands`):
    a name is the job's own image only once a build the test reads binds it in that job (`docker
    build -t`, or `skopeo copy` into Docker of an archive a build of the job wrote), never in
    another job, nor before (the ninth re-check's finding 2). Any other command that binds a name
    fails (`BINDS`, and `BY_NAME` of a name the job built), and so do a container tool's command
    the test does not read, a program it does not read (`UNREAD_TOOLS`), Postgres's server, a
    service manager, a package manager's install of Postgres beyond its client tools, and a shell
    other than GitHub's own (a step's, its job's or the workflow's `defaults.run`)."""
    workflow = _workflow(path)
    _held_to_github_s_shells(workflow, f"{path.name}: the workflow's defaults")
    for job_name, job in workflow["jobs"].items():
        where = f"{path.name}: {job_name}"
        _held_to_github_s_shells(job, f"{where}: the job's defaults")
        for image in _job_images(job):  # they start before any step
            yield image, where
        defaults = [
            f"{level}'s `defaults.run.working-directory`"
            for level, held in (("the workflow", workflow), ("the job", job))
            if "working-directory" in held.get("defaults", {}).get("run", {})
        ]
        built: set[str] = set()  # each name a build of the job has bound, so far
        archives: set[str] = set()  # each archive a build of the job has written, so far
        for step, at in _steps_of(job.get("steps", []), where):
            yield from _step_started(step, at, ", ".join(defaults), built, archives)


def _step_started(
    step: dict[str, Any], where: str, defaults: str, built: set[str], archives: set[str]
) -> Iterator[tuple[str, str]]:
    """The images a step starts (`_started`), in order: the action it uses, and its script's,
    command by command, each name it binds and each archive it writes added to its job's as it
    goes (`built`, `archives`)."""
    shell = step.get("shell")
    assert shell is None or shell in GITHUB_SHELLS, (
        f"{where}: runs a script through `{shell}`, which this test does not read"
    )
    uses, given = step.get("uses", ""), step.get("with", {})
    if uses.startswith("docker://"):
        yield uses.removeprefix("docker://"), where
    if uses.startswith("docker/setup-qemu-action@"):
        yield given.get("image", "tonistiigi/binfmt:latest"), where
    if uses.startswith("docker/setup-buildx-action@"):
        options = dict(o.split("=", 1) for o in given.get("driver-opts", "").split())
        yield options.get("image", "moby/buildkit:buildx-stable-1"), where
    folder = ROOT / step.get("working-directory", ".")
    script = step.get("run", "")
    for generator in re.findall(r"type=sbom,generator=([^\s\",]+)", script):
        yield generator, where
    moves = [" ".join(w) for w in _commands(script) if _program(w)[0] in FOLDER_MOVERS]
    unknown = f"`{moves[0]}` moves the step" if moves else defaults
    for words in _commands(script):
        program, arguments = _program(words)
        said = f"{where}: `{' '.join(words)}`"
        assert program not in UNREAD_TOOLS, f"{said}: a tool this test does not read"
        assert program not in POSTGRES_SERVERS, f"{said}: starts a Postgres of the runner"
        assert program not in SERVICE_MANAGERS, f"{said}: a service, which may be Postgres"
        if program in PACKAGE_MANAGERS and POSTGRES_WORD.search(" ".join(arguments)):
            assert (program, " ".join(arguments)) in CLIENT_TOOLS, f"{said}: not a client"
        if program in CONTAINER_TOOLS:
            for image, builds in _tool_images(arguments, folder, said, unknown, built):
                if not builds and _shell_name(image) not in built:
                    yield image, where
            built.update(_bound(arguments))
            archives.update(_written(arguments))
            continue
        if program == "skopeo":  # read, and held as any other command naming Postgres is
            yield from ((image, where) for image in _copied(arguments, said, built, archives))
        # A copy after another program (`xargs skopeo copy`), read as eb5628d5's scan of a script's
        # words read one, wherever its two words stood.
        for at in range(1, len(words) - 1):
            named = words[at].rsplit("/", 1)[-1] == "skopeo" and words[at + 1] == "copy"
            if program != "skopeo" and named:
                copied = _copied(words[at + 1 :], said, built, archives)
                yield from ((image, where) for image in copied)
        if POSTGRES_WORD.search(" ".join(words)) and program not in POSTGRES_CLIENTS:
            assert (program, " ".join(arguments)) in CLIENT_TOOLS, (
                f"{said}: names Postgres in a command this test does not read"
            )


def _held_to_github_s_shells(holder: dict[str, Any], where: str) -> None:
    """A workflow's or a job's `defaults.run.shell` is one of GitHub's own shells, or fails: any
    other runs every script of it through a program this test does not read."""
    shell = holder.get("defaults", {}).get("run", {}).get("shell")
    assert shell is None or shell in GITHUB_SHELLS, (
        f"{where}: runs its scripts through `{shell}`, which this test does not read"
    )


def _steps_of(
    steps: list[dict[str, Any]], where: str, seen: tuple[str, ...] = ()
) -> Iterator[tuple[dict[str, Any], str]]:
    """A job's steps as it runs them, each with where it is: a local action's (`uses: ./...`) read
    in its place, as the job's own (the ninth re-check's finding 2: a step's local action started
    another Postgres, passed over unread). One that is not composite, which runs code or an image
    this test does not read, fails, and so does one that uses itself."""
    for step in steps:
        uses = step.get("uses", "")
        if not (isinstance(uses, str) and uses.startswith("./")):
            yield step, where
            continue
        runs = _local_action(uses, where).get("runs", {})
        assert runs.get("using") == "composite", (
            f"{where}: {uses} runs {runs.get('using')!r}, which this test does not read"
        )
        assert uses not in seen, f"{where}: {uses} uses itself"
        yield from _steps_of(runs.get("steps", []), f"{where}: {uses}", (*seen, uses))


def _local_action(uses: str, where: str) -> dict[str, Any]:
    """A local action's `action.yml` (or `action.yaml`), from the repository's root; one this test
    cannot read fails."""
    folder = REPOSITORY / uses
    found = [folder / name for name in ("action.yml", "action.yaml") if (folder / name).is_file()]
    assert len(found) == 1, f"{where}: {uses}, a local action this test cannot read"
    loaded = yaml.safe_load(found[0].read_text())
    assert isinstance(loaded, dict), f"{where}: {uses}"
    return loaded


def _local_actions(path: Path) -> list[tuple[str, dict[str, Any]]]:
    """Each local action a workflow's steps use, with those its own steps use, as it is written."""
    found: dict[str, dict[str, Any]] = {}
    for job in _workflow(path)["jobs"].values():
        pending = [step.get("uses", "") for step in job.get("steps", [])]
        while pending:
            uses = pending.pop()
            if isinstance(uses, str) and uses.startswith("./") and uses not in found:
                found[uses] = _local_action(uses, path.name)
                pending += [s.get("uses", "") for s in found[uses].get("runs", {}).get("steps", [])]
    return sorted(found.items())


def _bound(arguments: list[str]) -> set[str]:
    """The names a container tool's command binds to an image the test reads: a build's tags
    (`build` or `image build`, its `-t` or `--tag`). A `buildx build` binds none: it loads its
    image into the tool only as its builder and options say."""
    if arguments[:1] == ["build"]:
        options = arguments[1:]
    elif arguments[:2] == ["image", "build"]:
        options = arguments[2:]
    else:
        return set()
    names = set()
    for at, word in enumerate(options):
        option, _, value = word.partition("=")
        if option in ("-t", "--tag"):
            names.add(_shell_name(value or options[at + 1]))
    return names


def _written(arguments: list[str]) -> set[str]:
    """The archives a build writes (`--output` or `-o`, its `dest=`), each as the shell names it: a
    build as `_tool_images` reads one (`build`, `buildx build`, `image build`)."""
    command = arguments[0] if arguments else ""
    if not (command == "build" or (command in ("buildx", "image") and arguments[1:2] == ["build"])):
        return set()
    found = set()
    for at, word in enumerate(arguments):
        option, _, value = word.partition("=")
        if option in ("-o", "--output"):
            given = value or (arguments[at + 1] if at + 1 < len(arguments) else "")
            found |= {
                _shell_name(part.removeprefix("dest="))
                for part in given.split(",")
                if part.startswith("dest=")
            }
    return found


def _copied(arguments: list[str], said: str, built: set[str], archives: set[str]) -> Iterator[str]:
    """What a skopeo command starts and binds: a copy's source from a registry (`docker://`) is an
    image it starts; a copy into Docker (`docker-daemon:`) binds its name to the image of an
    archive a build of the job wrote (`archives`), and to nothing else this test reads, or fails.
    A command of skopeo's this test does not read fails."""
    command = arguments[0] if arguments else ""
    assert command in SKOPEO_COMMANDS, f"{said}: a command of skopeo's this test does not read"
    if command != "copy":
        return
    images, at = [], 1
    while at < len(arguments):
        option = arguments[at].partition("=")[0]
        if not option.startswith("-"):
            images.append(arguments[at])
        elif option in SKOPEO_VALUE_OPTIONS and "=" not in arguments[at]:
            at += 1
        elif option not in SKOPEO_VALUE_OPTIONS | SKOPEO_FLAGS:
            pytest.fail(f"{said}: skopeo copy option {option!r}: read it here")
        at += 1
    assert len(images) == 2, f"{said}: a copy of {images}, not from one image to one"
    source, destination = images
    if source.startswith("docker://"):
        yield source.removeprefix("docker://")
    if destination.startswith("docker-daemon:"):
        kind, _, archive = source.partition(":")
        archive = _shell_name(archive.split(":")[0])
        assert kind in ("oci-archive", "docker-archive") and archive in archives, (
            f"{said}: binds a name to an image no build of the job wrote, which this test does "
            "not read"
        )
        built.add(_shell_name(destination.removeprefix("docker-daemon:")))


def _tool_images(
    arguments: list[str], folder: Path, said: str, unknown: str, built: set[str]
) -> Iterator[tuple[str, bool]]:
    """The images a container tool's command starts, each with whether it is built there: a
    `run` or a `create`, as itself or under `container`; a compose file brought up; and what a
    build builds from (`docker build`, `buildx build`, `image build`: each base is an image it
    starts); none for a command that starts none and binds no name (`QUIET`, `IMAGE_QUIET`). A
    command that binds a name to an image no build the test reads made (`BINDS`), a `pull` or a
    `save` of a name the job built (`built`), any other command, and one that reads a file where
    the folder is not known (`unknown`) each fail."""
    if arguments[:1] == ["container"]:
        arguments = arguments[1:]
    if arguments[:1] == ["image"] and arguments[1:2] != ["build"]:
        if arguments[1:2] and arguments[1] in IMAGE_QUIET:
            return
        arguments = arguments[1:]  # `image tag`, `image pull`...: read as the tool's own
    command = arguments[0] if arguments else ""
    if command in ("run", "create"):
        yield _container_image(arguments[1:]), False
    elif command == "compose":
        yield from _compose_images(arguments[1:], folder, said, unknown)
    elif command == "build" or (command in ("buildx", "image") and arguments[1:2] == ["build"]):
        start = 1 if command == "build" else 2
        for base in _build_images(arguments[start:], folder, said, unknown):
            yield base, False
    elif command in BINDS:
        pytest.fail(f"{said}: binds a name to an image no build this test reads made")
    elif command in BY_NAME:
        named = {_shell_name(word) for word in arguments[1:] if not word.startswith("-")}
        assert not named & built, f"{said}: names an image the job built, binding or writing it"
    else:
        assert command in QUIET and command != "buildx", (
            f"{said}: a command of a container tool this test does not read"
        )


def _job_images(job: dict[str, Any]) -> Iterator[str]:
    """The images a job starts before its steps: its services' and its container's."""
    for service in job.get("services", {}).values():
        yield service["image"]
    if "container" in job:
        container = job["container"]
        yield container if isinstance(container, str) else container["image"]


def _named_otherwise(path: Path) -> list[str]:
    """Each place a workflow, or a local action it uses, names Postgres outside a script, a
    step's or a job's name, and a job's services (whose images `_started` reads): what is left
    must start nothing, a connection's address (`CONNECTION`), or the test fails. A `run` that is
    a mapping (a `defaults.run`, its `shell` and folder) is read here (the ninth re-check's
    finding 2)."""
    found = []

    def walk(value: object, where: str) -> None:
        if isinstance(value, dict):
            for key, held in value.items():
                script = key in ("run", "uses") and isinstance(held, str)  # read by `_started`
                if key in ("name", "services") or script:
                    continue
                if POSTGRES_WORD.search(str(key)):
                    found.append(f"{where}: {key}")
                walk(held, f"{where}.{key}")
        elif isinstance(value, list):
            for at, held in enumerate(value):
                walk(held, f"{where}[{at}]")
        elif isinstance(value, str) and POSTGRES_WORD.search(CONNECTION.sub("", value)):
            found.append(f"{where}: {value}")

    walk(_workflow(path), path.name)
    for uses, action in _local_actions(path):
        walk(action, f"{path.name}: {uses}")
    return found


def test_ci_tests_the_postgres_the_installs_ship() -> None:
    """CI's Postgres is the one the installs pin (`INSTALLS`), so the suite passes on the Postgres
    an operator runs; and each other image a workflow starts is one it is meant to start
    (`OTHER_IMAGES`, with why). The sixth re-check's finding 9: `coverage-run` started 16.15
    where the installs moved to 16.16. The seventh's finding 8: the test saw an image only named
    exactly `postgres` and started by `docker run` or `services:`, and eight other ways to start
    another Postgres passed (by its whole name, from a mirror or another registry, another build
    of it, by `docker container run` or `podman run`, the runner's own). It fails closed now:
    every image a workflow starts, by any tool, action or compose file, is accounted for, as
    written; every command that could start a Postgres or name one is read (`_started`), and so
    is every other place a workflow names one (`_named_otherwise`). The eighth's finding 4: it
    read a compose file Compose would not, and passed whatever a workflow built. A compose command
    that starts containers or builds names each file with `-f` from a folder the test knows (no
    `cd` or `pushd` in its step, no default folder for its job or workflow, none of Compose's own
    `COMPOSE_` variables set); every base of every image a workflow or a compose file builds is
    an image it starts (`_built_from`), and a frontend BuildKit would run for a build (`# syntax=`,
    `BUILDKIT_SYNTAX`) fails; and a job that calls a workflow of another repository
    calls an action of `ACTIONS`. The ninth's finding 2: three more ways in a workflow's own lines
    passed. So a name is the job's own image only once a build the test reads binds it in that
    job, and any other command that binds a name fails (`docker tag`, `image tag`, `load`,
    `import`, `commit`, a `pull` or `save` of a name the job built, a `skopeo copy` into Docker of
    what no build of the job wrote); a `shell:` other than GitHub's own fails, a step's, its job's
    or the workflow's `defaults.run`, which `_named_otherwise` reads too; and a local action's
    steps are read as the job's own, and one that is not composite fails. And a comment no longer
    hides the command on the line after it (found in the eleventh fix round). It reads a
    workflow's own lines and its local actions': a command run through another program (`bash
    -c`, `xargs`, a script the step runs) is not read, nor a program its lists do not name (a
    limit). Dependabot reads the compose files and none of CI's lines, so a pull request of its
    own that moves only the installs fails here until a person moves CI's lines with them
    (`.github/dependabot.yml` says so)."""
    shipped = {
        service["image"]
        for path in INSTALLS
        for service in yaml.safe_load(path.read_text())["services"].values()
        if _repository(service.get("image", "")) == "postgres"
    }
    # Compose's own variables change which file it reads, and what: none is set in a workflow, in
    # an `env:` at any level, a script's assignment, or a line written to `$GITHUB_ENV`.
    composing = [
        f"{path.name}: {each}"
        for path in WORKFLOWS
        for data in [_workflow(path), *(action for _, action in _local_actions(path))]
        for each in re.findall(r"\bCOMPOSE_[A-Z_]+", json.dumps(data))
    ]
    assert not composing, f"a workflow sets Compose's own variables: {composing}"
    assert len(shipped) == 1, shipped
    started = [(image, where) for path in WORKFLOWS for image, where in _started(path)]
    unknown = [
        f"{where}: {image}"
        for image, where in started
        if image not in shipped and _repository(image) not in OTHER_IMAGES
    ]
    assert not unknown, (
        f"CI starts {unknown}, which no list accounts for, and the installs pin {sorted(shipped)}: "
        "CI is to test the Postgres that ships, written as the installs write it. Bump them "
        "together, in one pull request: the new tag's multi-arch index digest (`docker buildx "
        "imagetools inspect postgres:16-alpine`), written as `postgres:16-alpine@sha256:<digest>` "
        "in every Postgres of .github/workflows/ and of "
        + " and ".join(str(path.relative_to(ROOT)) for path in INSTALLS)
        + " (CONTRIBUTING.md, 'Pinned actions and images'); or, for an image CI is meant to "
        "start that is no Postgres, name it in `OTHER_IMAGES` with why"
    )
    assert shipped <= {image for image, _ in started}  # CI starts the installs' Postgres
    named = [each for path in WORKFLOWS for each in _named_otherwise(path)]
    assert not named, f"a workflow names Postgres where this test does not read it: {named}"
    used = {
        held["uses"].partition("@")[0]
        for path in WORKFLOWS
        for held in [
            *_steps(path),
            *_workflow(path)["jobs"].values(),  # a job: a workflow it calls
            *(step for _, action in _local_actions(path) for step in action["runs"]["steps"]),
        ]
        if "uses" in held and not held["uses"].startswith(("./", "docker://"))
    }
    assert used <= ACTIONS, f"actions this test does not know start no database: {used - ACTIONS}"
    postgres_like = re.compile(r"postgres|pgvector|postgis|timescale|pgbase", re.IGNORECASE)
    assert not [name for name in OTHER_IMAGES if postgres_like.search(name)]


# 16.15's digest, which main left behind, a commit, and another build of Postgres.
OLD = "@sha256:721873c34ceb9f8d8fc265984940dc982404c105f19ad51be9fdc5970a6080ea"
SHA = "0123456789abcdef0123456789abcdef01234567"
PGVECTOR = "pgvector/pgvector:pg16@sha256:" + "ab" * 32
INSTALLS_POSTGRES = (
    "postgres:16-alpine@sha256:f2f98726820d0342055351c6e9d36e705f5bfffb3dd53ff556325114b08afb6d"
)
# The key of a case below that holds the workflow's own keys, not its job's.
WORKFLOW_KEYS = "the workflow's own"
# Each way the seventh re-check (its `ci/repro_one_postgres.py`, finding 8) and the lead's list
# start another Postgres, or one of the runner's: a job added to CI's workflow, a step that runs a
# script or the job's own keys. The one-Postgres test fails each. `{compose}` is a compose file
# beside the workflow that starts 16.15.
ANOTHER_POSTGRES: dict[str, str | dict[str, Any]] = {
    "the installs' image by its whole name": f"docker run -d docker.io/library/postgres:16{OLD}",
    "by its name without the registry": f"docker run -d library/postgres:16-alpine{OLD}",
    "from a mirror of Docker Hub": f"docker run -d mirror.gcr.io/library/postgres:16{OLD}",
    "from another registry": f"docker run -d public.ecr.aws/docker/library/postgres:16{OLD}",
    "another build of Postgres": f"docker run -d pgvector/pgvector:pg16{OLD}",
    "16.15 by docker container run": f"docker container run -d postgres:16-alpine{OLD}",
    "16.15 by docker create": f"docker create postgres:16-alpine{OLD}",
    "16.15 by podman run": f"podman run -d postgres:16-alpine{OLD}",
    "16.15 by nerdctl run": f"sudo nerdctl run -d postgres:16-alpine{OLD}",
    "16.15 by a compose file brought up": "docker compose -f {compose} up -d",
    "a container started again by its name": "docker start mendari-pg",
    "a cluster's tool": "kubectl run pg --image=postgres:16",
    "the runner's own server installed": "sudo apt-get install -y postgresql",
    "the runner's own server started": "sudo systemctl start postgresql.service",
    "a server started by pg_ctl": "pg_ctl -D /tmp/data start",
    "a cluster started by pg_ctlcluster": "sudo pg_ctlcluster 16 main start",
    "a cluster made by initdb": "initdb -D /tmp/data",
    "16.15 as a job's service": {"services": {"pg": {"image": f"postgres:16-alpine{OLD}"}}},
    "16.15 as a job's container": {"container": f"postgres:16-alpine{OLD}"},
    "an action that sets up Postgres": {"steps": [{"uses": f"example/setup-postgres@{SHA}"}]},
    "Postgres named in a setting": {"env": {"DATABASE_IMAGE": "postgres:16"}},
    # The eighth re-check's (its `ci/repro_one_postgres8.py`, finding 4): Compose reading a file
    # the test did not, and an image built from another Postgres.
    "16.15 brought up by compose after cd into its folder": (
        "cd {folder} && docker compose -f compose.yml up -d"
    ),
    "16.15 brought up by compose in the job's default folder": {
        "defaults": {"run": {"working-directory": "deploy"}},
        "steps": [{"run": "docker compose -f docker-compose.yml up -d"}],
    },
    "16.15 brought up by compose in the workflow's default folder": {
        WORKFLOW_KEYS: {"defaults": {"run": {"working-directory": "deploy"}}},
        "steps": [{"run": "docker compose -f docker-compose.yml up -d"}],
    },
    "16.15 brought up by compose, its file named by COMPOSE_FILE": {
        "steps": [{"run": "docker compose up -d", "env": {"COMPOSE_FILE": "deploy/pg.yml"}}],
    },
    "COMPOSE_FILE written to GITHUB_ENV for a later step": (
        'echo "COMPOSE_FILE=deploy/pg.yml" >> "$GITHUB_ENV"'
    ),
    "16.15 in compose.yaml, which Compose reads before docker-compose.yml": "docker compose up -d",
    "an image built from 16.15, then run": (
        "docker build -t mendari-pg-old -f {dockerfile} {folder}\ndocker run -d mendari-pg-old"
    ),
    "an image built by buildx from 16.15": "docker buildx build -f {dockerfile} --load {folder}",
    "a compose service built from 16.15, brought up": "docker compose -f {built} up -d --build",
    "a compose service built from 16.15, built": "docker compose -f {built} build",
    "an image that copies files from 16.15": "docker build -t copies -f {copies} {folder}",
    "a build given another image as a context": (
        f"docker buildx build --build-context pg=docker-image://postgres:16{OLD} ."
    ),
    "a Dockerfile whose syntax directive names a frontend image": (
        "docker build -t frontend -f {frontend} {folder}"
    ),
    "a build whose argument names a frontend image": (
        f"docker build --build-arg BUILDKIT_SYNTAX=postgres:16{OLD} -t frontend ."
    ),
    # Each other way a build takes an image, or a reading of its Dockerfile this test does not
    # follow: a step's mount, an escape character, a compose build's argument or context.
    "an image that mounts files from 16.15 in a step of its build": (
        "docker build -t mounts -f {mounts} {folder}"
    ),
    "a Dockerfile whose escape character hides a copy from 16.15": (
        "docker build -t escaped -f {escaped} {folder}"
    ),
    "a compose service whose build argument names a frontend image": (
        "docker compose -f {composed_frontend} build"
    ),
    "a compose service built with another image as a context": (
        "docker compose -f {contexts} up -d --build"
    ),
    "a workflow of another repository, called by a job": {
        "uses": f"example/db-tests/.github/workflows/db.yml@{SHA}"
    },
    # The ninth re-check's (its `ci/repro_one_postgres9.py`, finding 2): a name bound to another
    # image, a shell, a local action. The engine's tag is one ci.yml builds in another job.
    "16.15 pulled, tagged as the engine image another job builds, and run by that name": (
        f"docker pull postgres:16-alpine{OLD}\ndocker tag postgres:16-alpine{OLD} mendari-engine:ci"
        "\ndocker run -d mendari-engine:ci"
    ),
    "16.15 tagged as the engine image this job built, and run by that name": (
        f"docker build -t mendari-engine:ci .\ndocker tag postgres:16-alpine{OLD} mendari-engine:ci"
        "\ndocker run -d mendari-engine:ci"
    ),
    "the same, tagged by docker image tag": (
        "docker build -t mendari-engine:ci .\n"
        f"docker image tag postgres:16-alpine{OLD} mendari-engine:ci\n"
        "docker run -d mendari-engine:ci"
    ),
    "an archive loaded over the engine image this job built": (
        "docker build -t mendari-engine:ci .\ndocker load -i /tmp/pg.tar\n"
        "docker run -d mendari-engine:ci"
    ),
    "an archive imported by the engine image's name": (
        "docker build -t mendari-engine:ci .\ndocker import /tmp/pg.tar mendari-engine:ci\n"
        "docker run -d mendari-engine:ci"
    ),
    "the same, by docker image import": "docker image import /tmp/pg.tar mendari-engine:ci",
    "a container committed by the engine image's name": (
        "docker commit mendari-pg mendari-engine:ci"
    ),
    "the engine image this job built, pulled again by its name": (
        "docker build -t mendari-engine:ci .\ndocker pull mendari-engine:ci\n"
        "docker run -d mendari-engine:ci"
    ),
    "the engine image this job built, written out by its name": (
        "docker build -t mendari-engine:ci .\ndocker save -o /tmp/engine.tar mendari-engine:ci"
    ),
    "the engine image another job builds, run here by its name": "docker run -d mendari-engine:ci",
    "a name run before the step that builds it": (
        "docker run -d mendari-engine:later\ndocker build -t mendari-engine:later ."
    ),
    "an archive no build of the job wrote, copied into Docker by skopeo": (
        "skopeo copy oci-archive:/tmp/pg.tar docker-daemon:mendari-engine:x\n"
        "docker run -d mendari-engine:x"
    ),
    "a command of skopeo's this test does not read": "skopeo sync --src docker --dest dir pg /tmp",
    "pgvector copied by skopeo, an option's value written after its two images": (
        f"skopeo copy docker://{PGVECTOR} docker://python:3.12 --digestfile /tmp/d"
    ),
    "16.15 copied by skopeo, an option's value written after its two images": (
        f"skopeo copy docker://postgres:16-alpine{OLD} docker://python:3.12 --digestfile /tmp/d"
    ),
    "pgvector copied by skopeo, run through xargs": (
        f"echo x | xargs skopeo copy docker://{PGVECTOR} docker://ghcr.io/example/pg:1"
    ),
    "Postgres named in a skopeo command that starts nothing": (
        f"skopeo inspect docker://postgres:16-alpine{OLD}"
    ),
    "a skopeo copy option this test does not read": (
        "skopeo copy --src-cert-dir /certs docker://python:3.12 docker://ghcr.io/example/py:1"
    ),
    "pgvector started by the step's shell": {
        "steps": [{"run": "pg_isready -h 127.0.0.1", "shell": f"docker run -d {PGVECTOR} {{0}}"}]
    },
    "pgvector started by the job's default shell": {
        "defaults": {"run": {"shell": f"docker run -d {PGVECTOR} {{0}}"}},
        "steps": [{"run": "pg_isready -h 127.0.0.1"}],
    },
    "pgvector started by the workflow's default shell": {
        WORKFLOW_KEYS: {"defaults": {"run": {"shell": f"docker run -d {PGVECTOR} {{0}}"}}},
        "steps": [{"run": "pg_isready -h 127.0.0.1"}],
    },
    "16.15 started by a local action the step uses": {"steps": [{"uses": "./.github/actions/pg"}]},
    "a local action that runs code this test does not read": {
        "steps": [{"uses": "./.github/actions/node"}]
    },
    "an action a local action uses that the test does not know": {
        "steps": [{"uses": "./.github/actions/setup"}]
    },
    # Found in the eleventh fix round: a comment hid the command on the line after it.
    "16.15 started on the line after a comment": (
        f"echo starting  # a note\ndocker run -d postgres:16-alpine{OLD}"
    ),
}  # fmt: skip
# What names Postgres and starts none, or starts the installs' own: each passes.
NAMED_AND_NOTHING_STARTED: dict[str, str | dict[str, Any]] = {
    "a connection's address in a setting": {
        "env": {"URL": "postgresql://postgres:mendari-test@localhost:5432/mendari_test"}
    },
    "the client tools installed": "sudo apt-get install -y postgresql-client-16",
    "the installs' Postgres, its password a variable's name": (
        f"docker run -d -e POSTGRES_PASSWORD=x {INSTALLS_POSTGRES}"
    ),
    "a client's check of it": "docker exec mendari-pg pg_isready -U postgres",
    "the engine built from the repository's Dockerfile, then run": (
        "docker build -t mendari-engine:x .\ndocker run --rm mendari-engine:x mendari demo"
    ),
    "a step that moves to another folder and reads no compose file or Dockerfile": (
        "cd hub && npm ci"
    ),
    "a compose command that starts nothing, its file not named": "docker compose logs --tail 200",
    "an image pulled by a name the job does not build, and the images listed": (
        "docker pull python:3.12\ndocker image ls\ndocker images"
    ),
    "the engine built and run in one job, by GitHub's own bash": {
        "steps": [
            {
                "run": "docker build -t mendari-engine:x .\n"
                "docker run --rm mendari-engine:x mendari demo",
                "shell": "bash",
            }
        ]
    },
    "an archive a build of the job wrote, copied into Docker and run": (
        "skopeo --version  # copies the archive into Docker\n"
        "docker buildx build --output type=oci,dest=/tmp/engine.tar .\n"
        "skopeo copy oci-archive:/tmp/engine.tar docker-daemon:mendari-engine:y\n"
        "docker run --rm mendari-engine:y mendari demo"
    ),
    "the installs' Postgres started by a local action the step uses": {
        "steps": [{"uses": "./.github/actions/installs-pg"}]
    },
}


# The local actions the cases use (`uses: ./.github/actions/<folder>`), each a composite one but
# `node`: one that starts 16.15, one that starts the installs' Postgres, one that runs JavaScript,
# and one that uses an action `ACTIONS` does not name.
LOCAL_ACTIONS = {
    "pg": (
        "name: A Postgres\ndescription: starts one\nruns:\n  using: composite\n  steps:\n"
        f"    - shell: bash\n      run: docker run -d --rm postgres:16-alpine{OLD}\n"
    ),
    "installs-pg": (
        "name: The installs' Postgres\ndescription: starts it\nruns:\n  using: composite\n"
        f"  steps:\n    - shell: bash\n      run: docker run -d --rm {INSTALLS_POSTGRES}\n"
    ),
    "node": "name: Code\ndescription: runs some\nruns:\n  using: node24\n  main: index.js\n",
    "setup": (
        "name: Setup\ndescription: uses another\nruns:\n  using: composite\n  steps:\n"
        f"    - uses: example/setup-postgres@{SHA}\n"
    ),
}


def ci_with(tmp_path: Path, job: str | dict[str, Any]) -> list[Path]:
    """The workflows, CI's with one job more: a step that runs `job`, or a job of `job`'s keys.
    Beside them, in `{folder}`: a compose file that starts 16.15 (`{compose}`), a Dockerfile that
    builds from it (`{dockerfile}`), a compose file whose service is built from that
    (`{built}`), a Dockerfile that copies files from 16.15 (`{copies}`), one whose syntax
    directive names an image for BuildKit's frontend (`{frontend}`), one that mounts files from
    16.15 in a step (`{mounts}`), one whose escape character hides a copy from 16.15 in a line
    this test reads as another (`{escaped}`), and compose files whose service is built with a
    frontend named in its arguments (`{composed_frontend}`) or another image as a context
    (`{contexts}`), each from a Dockerfile of the installs' Postgres (`{clean}`)."""
    files = {
        "compose": ("compose.yml", f"services:\n  pg:\n    image: postgres:16{OLD}\n"),
        "dockerfile": ("Dockerfile", f"FROM postgres:16-alpine{OLD}\n"),
        "built": ("built.yml", "services:\n  pg:\n    build: .\n"),
        "copies": (
            "Copies.Dockerfile",
            f"FROM {INSTALLS_POSTGRES}\nCOPY --from=postgres:16-alpine{OLD} /usr/local /opt\n",
        ),
        "frontend": (
            "Frontend.Dockerfile",
            f"# syntax=postgres:16-alpine{OLD}\nFROM {INSTALLS_POSTGRES}\n",
        ),
        "mounts": (
            "Mounts.Dockerfile",
            f"FROM {INSTALLS_POSTGRES}\n"
            f"RUN --mount=type=bind,from=postgres:16-alpine{OLD},target=/old ls /old\n",
        ),
        "escaped": (
            "Escaped.Dockerfile",
            f"# escape=`\nFROM {INSTALLS_POSTGRES}\n"
            f"COPY `\n    --from=postgres:16-alpine{OLD} /a /b\n",
        ),
        "clean": ("Clean.Dockerfile", f"FROM {INSTALLS_POSTGRES}\n"),
        "composed_frontend": (
            "frontend.yml",
            "services:\n  app:\n    build:\n      context: .\n      dockerfile: Clean.Dockerfile\n"
            f"      args:\n        BUILDKIT_SYNTAX: postgres:16-alpine{OLD}\n",
        ),
        "contexts": (
            "contexts.yml",
            "services:\n  app:\n    build:\n      context: .\n      dockerfile: Clean.Dockerfile\n"
            f"      additional_contexts:\n        pg: docker-image://postgres:16-alpine{OLD}\n",
        ),
    }
    named: dict[str, Path] = {"folder": tmp_path}
    for key, (name, text) in files.items():
        named[key] = tmp_path / name
        named[key].write_text(text)
    # The repository's own action, which ci.yml uses (`uses: ./`), and the local actions the cases
    # use, read from `tmp_path` as the repository's root (`REPOSITORY`).
    (tmp_path / "action.yml").write_text((ROOT / "action.yml").read_text())
    for folder, text in LOCAL_ACTIONS.items():
        (tmp_path / ".github" / "actions" / folder).mkdir(parents=True, exist_ok=True)
        (tmp_path / ".github" / "actions" / folder / "action.yml").write_text(text)
    keys: dict[str, Any] = (
        {"steps": [{"run": job.format(**named)}]} if isinstance(job, str) else dict(job)
    )
    workflow = keys.pop(WORKFLOW_KEYS, {})  # the workflow's own, beside its jobs
    extra = yaml.safe_dump(
        {"extra": {"runs-on": "ubuntu-24.04", "steps": [{"run": "true"}], **keys}}
    )
    copy = tmp_path / "ci.yml"
    ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text()
    lines = "".join(f"  {line}\n" for line in extra.splitlines())
    copy.write_text(ci + lines + (yaml.safe_dump(workflow) if workflow else ""))
    return [copy if path.name == "ci.yml" else path for path in WORKFLOWS]


@pytest.mark.parametrize("case", [*ANOTHER_POSTGRES, *NAMED_AND_NOTHING_STARTED])
def test_another_postgres_started_any_way_fails_and_a_mention_that_starts_none_passes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """The one-Postgres test fails closed (the seventh re-check's finding 8): each way a workflow
    could start another Postgres, or the runner's own, fails it, by any tool, registry, mirror or
    build, in a job's services or container, a compose file it brings up, or an action; and what
    names Postgres and starts none (a connection's address, the client tools, a variable's name)
    passes, beside the installs' own Postgres."""
    job = {**ANOTHER_POSTGRES, **NAMED_AND_NOTHING_STARTED}[case]
    monkeypatch.setattr(sys.modules[__name__], "WORKFLOWS", ci_with(tmp_path, job))
    monkeypatch.setattr(sys.modules[__name__], "REPOSITORY", tmp_path)
    if case in NAMED_AND_NOTHING_STARTED:
        test_ci_tests_the_postgres_the_installs_ship()
        return
    with pytest.raises((AssertionError, pytest.fail.Exception)):
        test_ci_tests_the_postgres_the_installs_ship()


@pytest.mark.parametrize("path", DOCKERFILES, ids=lambda p: str(p.relative_to(ROOT)))
def test_every_dockerfile_base_is_pinned_by_digest(path: Path) -> None:
    stages: set[str] = set()
    froms = 0
    for line in path.read_text().splitlines():
        words = line.split()
        if words[:1] == ["FROM"]:
            froms += 1
            image = words[1]
            assert image in stages or DIGEST_PIN.search(image), line
            if len(words) == 4 and words[2].upper() == "AS":
                stages.add(words[3])
        if words[:1] == ["COPY"] and words[1].startswith("--from="):
            source = words[1].removeprefix("--from=")
            assert source in stages or DIGEST_PIN.search(source), line
    assert froms >= DOCKERFILES[path]


def _gem_specs(lock: str, section: str, indent: int) -> list[str]:
    """The lines a Gemfile.lock section lists at one indent: each gem's `name (version)`, with
    its checksum in CHECKSUMS."""
    block = lock.split(f"\n{section}\n", 1)[1].split("\n\n", 1)[0]
    return [line.strip() for line in block.splitlines() if re.match(rf"^ {{{indent}}}\S", line)]


@pytest.mark.parametrize("image", INFERNO_IMAGES)
def test_the_inferno_image_takes_the_kit_by_commit_and_every_gem_by_checksum(image: str) -> None:
    """The Inferno kits publish no image and their own Dockerfiles pin nothing (LP-23 reuses this
    pattern): each kit's source is fetched by commit SHA and checked against it, Bundler is
    checked against its sha256 before it is installed, and every gem is installed from
    Mendari's Gemfile.lock, whose CHECKSUMS Bundler checks (a changed sha256 fails the build),
    frozen."""
    folder, kit, platforms_wanted = INFERNO_IMAGES[image]
    dockerfile = (folder / "Dockerfile").read_text()
    commit = re.search(r"^ARG KIT_COMMIT=([0-9a-f]{40})$", dockerfile, re.M)
    assert commit is not None
    for line in (
        'git fetch --quiet --depth 1 "$KIT_REPOSITORY" "$KIT_COMMIT"',
        'test "$(git rev-parse HEAD)" = "$KIT_COMMIT"',
        'echo "${BUNDLER_SHA256}  /tmp/bundler.gem" | sha256sum -c -',
        "gem install --local --no-document /tmp/bundler.gem",
        "BUNDLE_FROZEN=true",
        "COPY Gemfile.lock ./Gemfile.lock",
    ):
        assert line in dockerfile, line
    assert re.search(r"^ARG BUNDLER_SHA256=[0-9a-f]{64}$", dockerfile, re.M)
    assert "gem install bundler" not in dockerfile  # never an unchecked download
    bundler = re.search(r"^ARG BUNDLER_VERSION=(\S+)$", dockerfile, re.M)
    assert bundler is not None
    lock = (folder / "Gemfile.lock").read_text()
    assert lock.rstrip().endswith(f"BUNDLED WITH\n   {bundler[1]}")
    gems = _gem_specs(lock, "GEM\n  remote: https://rubygems.org/\n  specs:", 4)
    listed = _gem_specs(lock, "CHECKSUMS", 2)
    checked = dict(line.rsplit(" sha256=", 1) for line in listed if " sha256=" in line)
    assert len(gems) > 100 and set(gems) == set(checked)
    assert all(re.fullmatch(r"[0-9a-f]{64}", digest) for digest in checked.values())
    # The gems without a checksum: the kit itself, fetched by commit above, and inferno_core,
    # its release checked against its sha256 before two pins move (`INFERNO_CORE_SHA256`).
    assert [line for line in listed if " sha256=" not in line] == [kit, "inferno_core (1.6.0)"]
    assert re.search(r"^ARG INFERNO_CORE_SHA256=[0-9a-f]{64}$", dockerfile, re.M)
    assert 'echo "${INFERNO_CORE_SHA256}  $gem" | sha256sum -c -' in dockerfile
    platforms = lock.split("\nPLATFORMS\n", 1)[1].split("\n\n", 1)[0].split()
    assert platforms == platforms_wanted and all("linux" in p for p in platforms)


def test_the_scripted_image_adds_the_bulk_kit_to_the_crd_kits_gemfile() -> None:
    """The scripted image's changes to the CRD kit: its Gemfile gains the Bulk Data kit at one
    version, which the lock holds with its checksum, and a loader in lib/ (Inferno loads only
    lib/*.rb) registers its suites; and it names inferno_core by path, its release with two pins
    moved to fixed releases (`tests/test_inferno_setup.py`)."""
    dockerfile = (SCRIPTED / "Dockerfile").read_text()
    assert "COPY Gemfile ./Gemfile" in dockerfile
    assert "COPY lib/mendari_kits.rb lib/mendari_kits.rb" in dockerfile
    gemfile = (SCRIPTED / "Gemfile").read_text()
    assert "\ngemspec\n\ngem 'bulk_data_test_kit', '0.14.0'\n" in gemfile
    lock = (SCRIPTED / "Gemfile.lock").read_text()
    assert "\n  bulk_data_test_kit (= 0.14.0)\n" in lock  # DEPENDENCIES
    assert re.search(r"^  bulk_data_test_kit \(0\.14\.0\) sha256=[0-9a-f]{64}$", lock, re.M)
    assert re.search(r"^    inferno_core \(1\.6\.0\)$", lock, re.M)
    loader = (SCRIPTED / "lib" / "mendari_kits.rb").read_text()
    assert [line for line in loader.splitlines() if line.startswith("require")] == [
        "require 'bulk_data_test_kit'"
    ]


@pytest.mark.parametrize("image", INFERNO_IMAGES)
def test_the_inferno_kit_validates_without_a_terminology_server(image: str) -> None:
    """No resource Inferno validates goes to tx.fhir.org, the kits' default
    (sandbox/inferno/README.md, "What leaves the machine"): each image puts
    offline_terminology.rb last in the kit's lib/, where Inferno loads it at boot, after the
    kits, and the override takes the terminology server from every validator of every suite,
    group and test. It requires every other file in lib/ first, whichever kits the image
    carries."""
    folder = INFERNO_IMAGES[image][0]
    copies = [
        line.split()[1:]
        for line in (folder / "Dockerfile").read_text().splitlines()
        if line.split()[:1] == ["COPY"]
    ]
    (target,) = [words[-1] for words in copies if words[0] == "offline_terminology.rb"]
    assert re.fullmatch(r"lib/zz_[\w.-]+\.rb", target), target  # last in name order
    loaded = [words[-1] for words in copies if words[-1].startswith("lib/")]
    assert max(loaded) == target
    override = (folder / "offline_terminology.rb").read_text()
    assert "Dir.glob(File.join(__dir__, '*.rb')).sort.each do |path|" in override
    assert "require_relative path unless File.realpath(path) == File.realpath(__FILE__)" in (
        override
    )
    kinds = re.search(r"^\[(.+)\]\.each do \|kind\|$", override, re.M)
    assert kinds is not None
    entities = {f"Inferno::Entities::{kind}" for kind in ("TestSuite", "TestGroup", "Test")}
    assert {kind.strip() for kind in kinds[1].split(",")} == entities
    assert "kind.descendants.each do |runnable|" in override
    assert "validator.validation_context { txServer nil }" in override


def _no_way_out(services: dict[str, Any]) -> None:
    """What a compose file of Inferno's may not give a service: another network's address, a
    file of settings or secrets, a host's name; and what it publishes binds this machine."""
    for name, service in services.items():
        assert not {"network_mode", "env_file", "secrets", "extra_hosts"} & set(service), name
        for port in service.get("ports", []):
            assert isinstance(port, str) and port.startswith("127.0.0.1:"), (name, port)


def _inferno_urls(services: dict[str, Any], name: str) -> dict[str, Any]:
    """Each URL Inferno's service `name` is configured with names a service of the file, or this
    machine; INFERNO_HOST is the internal nginx."""
    loopback = {"127.0.0.1", "localhost", "::1"}
    environment = services[name]["environment"]
    urls = {key: urlsplit(str(value)) for key, value in environment.items() if "://" in value}
    assert {"INFERNO_HOST", "FHIR_REFERENCE_SERVER"} <= set(urls), name
    for key, url in urls.items():
        assert url.hostname in set(services) | loopback, (name, key, url.geturl())
    assert urls["INFERNO_HOST"].geturl() == "http://nginx"
    return urls


def test_the_scripted_harness_reaches_only_its_own_services() -> None:
    """The scripted suites' project (sandbox/inferno/scripted): the same rules, with the Bulk
    client suite's reference server this project's own HAPI (`fhir`), the web app and its worker
    on one database (a named volume) with one INFERNO_HOST, and one engine, for the SMART and
    Bulk clients: open, PHI mode off, nothing that signs in, and the agent its image bundles
    alone, with nothing of the checkout mounted."""
    services = yaml.safe_load((SCRIPTED / "docker-compose.yml").read_text())["services"]
    _no_way_out(services)
    for name in ("inferno", "worker"):
        urls = _inferno_urls(services, name)
        assert urls["FHIR_REFERENCE_SERVER"].geturl() == "http://fhir:8080/fhir"
        assert services[name]["volumes"] == ["inferno-data:/opt/inferno/data"]
    assert services["inferno"]["environment"] == services["worker"]["environment"]
    assert services["fhir"]["profiles"] == ["bulk"]
    engine = services["engine"]
    assert engine["build"] == {"context": "../../.."}  # the repository's own Dockerfile
    assert set(engine["environment"]) == {
        "MENDARI_PHI_MODE",
        "MENDARI_AGENTS",
        "MENDARI_PUBLIC_URL",
        "MENDARI_FHIR_ALLOWED_SERVERS",
        "MENDARI_SMART_CLIENT_ID",
        "MENDARI_SMART_SCOPES",
    }
    assert engine["environment"]["MENDARI_PHI_MODE"] == "off"
    assert engine["environment"]["MENDARI_AGENTS"] == "mendari/portal-message-agent"
    assert "volumes" not in engine  # the image's own agent: nothing of the checkout
    assert urlsplit(engine["environment"]["MENDARI_PUBLIC_URL"]).port == 8000
    assert [name for name in services if name.startswith("engine")] == ["engine"]


def test_the_image_installs_exactly_the_lock() -> None:
    dockerfile = (ROOT / "Dockerfile").read_text()
    assert "uv sync --frozen --no-dev --no-editable" in dockerfile
    assert "pip install" not in dockerfile


def test_the_kubernetes_template_says_to_deploy_by_digest() -> None:
    template = (ROOT / "deploy" / "kubernetes" / "mendari.yaml").read_text()
    assert "Deploy by digest" in template
    env_example = (ROOT / "deploy" / "onprem" / ".env.example").read_text()
    assert "Pin a pulled image by digest" in env_example


def _downloads(script: str) -> Iterator[str]:
    """The files a script downloads with curl or wget (fetches to stdout or /dev/null, such as
    health probes, are reads, not downloads)."""
    tokens = _tokens(script)
    for i, token in enumerate(tokens):
        if token not in ("curl", "wget"):
            continue
        j = i + 1
        while j < len(tokens) and not _is_separator(tokens[j]):
            word = tokens[j]
            if word in ("-o", "--output", "-O", "--output-document") and j + 1 < len(tokens):
                if token == "curl" and word == "-O":
                    pytest.fail("curl -O names the file after the URL; use -o <path>")
                if tokens[j + 1] not in ("/dev/null", "-"):
                    yield tokens[j + 1]
                j += 1
            elif word == ">" and j + 1 < len(tokens) and tokens[j + 1] != "/dev/null":
                yield tokens[j + 1]
            elif word.startswith(">") and word != ">/dev/null" and len(word) > 1:
                yield word[1:]
            j += 1
        if token == "wget" and "-O" not in tokens[i:j] and "--output-document" not in tokens[i:j]:
            pytest.fail("wget without -O: say where the download goes, then check its sha256")
        if j + 1 < len(tokens) and tokens[j] == "|" and tokens[j + 1] in ("sh", "bash", "sudo"):
            pytest.fail("a download piped into a shell runs whatever the server sends")


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda p: p.name)
def test_every_download_is_checked_against_a_pinned_sha256(path: Path) -> None:
    for script in _scripts(path):
        lines = script.splitlines()
        for target in _downloads(script):
            first = next(i for i, line in enumerate(lines) if target in line)
            assert any(
                re.search(r"\b(sha256sum|shasum -a 256)\b.*(-c|--check)\b", line) and target in line
                for line in lines[first + 1 :]
            ), f"{path.name}: {target} is downloaded without a sha256 check after it"


def test_the_download_scan_finds_the_validator() -> None:
    ci = ROOT / ".github" / "workflows" / "ci.yml"
    found = {target for script in _scripts(ci) for target in _downloads(script)}
    # And `$file`: each FHIR package scripts/fhir_packages.lock pins, in a loop over its lines.
    assert found == {"var/validator/validator_cli.jar", "$file"}
    assert list(_downloads("curl -sf http://127.0.0.1:8000/api/health > /dev/null")) == []


def test_the_python_side_is_pinned() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())
    # The build backend is not in uv.lock, so it is pinned where every frontend reads it.
    assert all("==" in req for req in project["build-system"]["requires"])
    # FastAPI 0.132 made JSON routes refuse other content types (part of the CSRF defence).
    assert "fastapi>=0.132" in project["project"]["dependencies"]
    # CI's audit tool comes from the lock, with its own dependencies, not from a fresh resolve.
    assert any(dep.startswith("pip-audit==") for dep in project["dependency-groups"]["dev"])
    assert 'name = "pip-audit"' in (ROOT / "uv.lock").read_text()
    ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text()
    assert "uv run --frozen pip-audit" in ci and "uvx" not in ci


def test_dependabot_watches_every_manifest() -> None:
    config = yaml.safe_load((ROOT / ".github" / "dependabot.yml").read_text())
    covered: dict[str, set[str]] = {}
    for update in config["updates"]:
        dirs = update.get("directories") or [update["directory"]]
        covered.setdefault(update["package-ecosystem"], set()).update(dirs)
        assert update["schedule"]["interval"] == "monthly"
        assert update["open-pull-requests-limit"] <= 3
        assert update.get("groups"), update["package-ecosystem"]
        assert update["cooldown"]["default-days"] >= 7, update["package-ecosystem"]
    assert covered["uv"] == {"/"}
    assert covered["github-actions"] == {"/"}
    assert covered["docker"] == {"/"}
    assert covered["docker-compose"] == {"/", "/deploy/onprem", "/deploy/site"}
    # Every package.json in the repository (a vendored package included) has an npm entry. Not
    # in the folders git ignores that hold copies: mutmut's (`mutants/`) copies src/ and tests/.
    ignored = {"node_modules", ".venv", ".git", "var", ".next", "mutants"}
    manifests = {
        "/" + str(p.parent.relative_to(ROOT))
        for p in ROOT.glob("**/package.json")
        if not ignored & set(p.relative_to(ROOT).parts)
    }
    assert manifests and manifests <= covered["npm"], manifests - covered.get("npm", set())


def test_dependabot_branches_get_no_vercel_preview() -> None:
    # A preview would also create a Neon branch, and Dependabot's own runs cannot clean it up.
    vercel = json.loads((ROOT / "vercel.json").read_text())
    assert vercel["git"]["deploymentEnabled"] == {"dependabot/**": False}


def test_the_secret_scan_is_pinned_in_one_place() -> None:
    """The gitleaks image every scan runs (scripts/secret_scan.sh) is pinned by digest there, and no
    workflow runs another (Dependabot does not see it: bump it by hand)."""
    script = (ROOT / "scripts" / "secret_scan.sh").read_text()
    (image,) = re.findall(r'^image="([^"]+)"$', script, re.M)
    assert image.startswith("ghcr.io/gitleaks/gitleaks:") and DIGEST_PIN.search(image)
    for path in WORKFLOWS:
        assert "gitleaks/gitleaks" not in path.read_text(), path.name
