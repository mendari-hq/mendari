# SPDX-License-Identifier: Apache-2.0
"""The workflows are safe to run on pull requests from forks, once the repository is public: no
trigger runs a fork's code with secrets or a write token, every token is read-only unless a job
publishes from its environment in a workflow only a person starts (the release jobs, whose
environments must have reviewers, and the docs deploy), no
expression is pasted into a shell script, and an agent directory a pull request names is data,
never code. Nothing is published on a tag push. A release signs and attests each image it
pushes by the digest of the archive it tested, and ends by checking what it published with no
credential at all. Also: every file has a code owner, the history is scanned for secrets, and
every commit of a pull request is signed off."""

from __future__ import annotations

import importlib.util
import json
import re
import subprocess
import tomllib
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml
from scripts.previous_suite_evidence import CELLS, COMPARED
from scripts.previous_suite_execs import VERSION as BPFTRACE

from tests.support import previous_suite
from tests.support.older import LATEST

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = sorted((ROOT / ".github" / "workflows").glob("*.yml"))

# Triggers that run in the base repository's context (its secrets, a write token) with code or
# text a fork controls. None is used, and a new one needs a deliberate change here.
UNSAFE_TRIGGERS = {"pull_request_target", "workflow_run", "issue_comment", "pull_request_review"}
# `workflow_call`: a workflow another of these calls runs in its caller's context, with its
# caller's trigger and token (ci.yml's job `load` calls load.yml, which a person may also start).
ALLOWED_TRIGGERS = {"push", "pull_request", "workflow_dispatch", "schedule", "workflow_call"}
# A schedule runs the default branch's own workflow and code, no one's input: only the weekly scan
# of every ref, the sweep of Neon preview branches no pull request needs, the weekly Inferno
# conformance run and the weekly HL7 validator run with a terminology server use one.
SCHEDULED = {"secrets.yml", "neon-preview-cleanup.yml", "conformance.yml", "terminology.yml"}
# The only write permissions, each on a job that publishes from its own environment in a
# workflow only a manual dispatch starts: the release workflow's publishing jobs (GUARDED below:
# their environments must have reviewers) and the docs deploy (`github-pages`, which allows only
# the default branch; no reviewer check).
ALLOWED_WRITES = {
    ("release.yml", "publish-pypi"): ({"id-token"}, "pypi"),
    ("release.yml", "publish-testpypi"): ({"id-token"}, "testpypi"),
    # The images, and beside each its signature and its provenance attestation (below).
    ("release.yml", "publish-images"): ({"packages", "id-token", "attestations"}, "ghcr"),
    ("docs.yml", "deploy"): ({"pages", "id-token"}, "github-pages"),
}
# Publishing jobs that must first check, through the API, that their environment has reviewers.
GUARDED = {"publish-pypi", "publish-testpypi", "publish-images"}
RELEASE = ROOT / ".github" / "workflows" / "release.yml"
PREVIOUS_SUITE = ROOT / ".github" / "workflows" / "previous-suite.yml"
# How a release builds its sdist and wheel: stamped with the tagged commit's time, as
# scripts/check_rebuild.py rebuilds them (tests/test_rebuild.py).
BUILD = 'SOURCE_DATE_EPOCH="$(git log -1 --format=%ct)" uv build'
SECRET = re.compile(r"\$\{\{[^}]*\bsecrets\.(\w+)")
EXPRESSION = re.compile(r"\$\{\{[^}]*\}\}")
SAME_REPOSITORY = "github.event.pull_request.head.repo.full_name == github.repository"


def _workflow(path: Path) -> dict[Any, Any]:
    loaded = yaml.safe_load(path.read_text())
    assert isinstance(loaded, dict), path
    return loaded


def _triggers(workflow: dict[Any, Any]) -> dict[str, Any]:
    on = workflow.get("on", workflow.get(True))  # YAML 1.1 reads a bare `on` as true
    if isinstance(on, str):
        return {on: None}
    if isinstance(on, list):
        return dict.fromkeys(on)
    assert isinstance(on, dict)
    return on


def _writes(permissions: Any) -> set[str]:
    if permissions in (None, {}):
        return set()
    assert isinstance(permissions, dict), f"permissions must be listed, not {permissions!r}"
    return {scope for scope, level in permissions.items() if level == "write"}


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda p: p.name)
def test_no_trigger_runs_fork_code_in_the_base_context(path: Path) -> None:
    triggers = set(_triggers(_workflow(path)))
    assert not triggers & UNSAFE_TRIGGERS, f"{path.name}: {triggers & UNSAFE_TRIGGERS}"
    assert triggers <= ALLOWED_TRIGGERS, f"{path.name}: review {triggers - ALLOWED_TRIGGERS}"
    assert ("schedule" in triggers) == (path.name in SCHEDULED), path.name


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda p: p.name)
def test_tokens_are_read_only_unless_a_protected_release_job_publishes(path: Path) -> None:
    workflow = _workflow(path)
    assert "permissions" in workflow, f"{path.name}: say what the token may do"
    assert _writes(workflow["permissions"]) == set(), f"{path.name}: write at workflow level"
    for name, job in workflow["jobs"].items():
        writes = _writes(job.get("permissions"))
        if not writes:
            continue
        allowed, environment = ALLOWED_WRITES.get((path.name, name), (set(), None))
        assert writes <= allowed, f"{path.name}:{name} writes {writes - allowed}"
        assert job.get("environment") == environment, f"{path.name}:{name} needs its environment"
        assert set(_triggers(workflow)) == {"workflow_dispatch"}, path.name


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda p: p.name)
def test_nothing_starts_on_a_tag_push(path: Path) -> None:
    push = _triggers(_workflow(path)).get("push") or {}
    assert "tags" not in push and "tags-ignore" not in push, path.name


def test_a_release_publishes_only_by_hand_after_its_build_from_a_guarded_environment() -> None:
    release = _workflow(RELEASE)
    assert set(_triggers(release)) == {"workflow_dispatch"}
    inputs = _triggers(release)["workflow_dispatch"]["inputs"]
    # No tag input: the run itself is on the tag (its `github.ref`, which the environments' `v*`
    # rule checks), and every job checks out that run's one commit.
    assert set(inputs) == {"publish", "target"}
    assert inputs["publish"] == {**inputs["publish"], "type": "boolean", "default": False}
    # A publishing run rehearses on TestPyPI unless PyPI is chosen.
    assert inputs["target"]["options"] == ["testpypi", "pypi"]
    assert inputs["target"]["default"] == "testpypi"
    jobs = release["jobs"]
    checkouts = [
        step["with"]
        for job in jobs.values()
        for step in job["steps"]
        if step.get("uses", "").startswith("actions/checkout@")
    ]
    assert len(checkouts) == len(jobs)
    assert all(checkout["ref"] == "${{ github.sha }}" for checkout in checkouts)
    assert "inputs.tag" not in RELEASE.read_text()
    publishing = {name for name, job in jobs.items() if _writes(job.get("permissions"))}
    assert publishing == GUARDED
    targets = {"publish-pypi": "pypi", "publish-images": "pypi", "publish-testpypi": "testpypi"}
    for name in publishing:
        job = jobs[name]
        # Images also wait for their corresponding source (test_images_are_pushed_only_...).
        extra = {"image-sources"} if name == "publish-images" else set()
        # PyPI goes last: a version there can never be replaced, so it waits for the images to
        # be pushed, signed and attested, and a failure before leaves nothing on PyPI.
        extra |= {"publish-images"} if name == "publish-pypi" else set()
        assert set(job["needs"]) == {"build", "images"} | extra, name
        assert job["if"] == (
            f"inputs.publish && inputs.target == '{targets[name]}' "
            "&& !github.event.repository.private"
        ), name
        steps = job["steps"]
        guard = next(i for i, step in enumerate(steps) if "check_release.py" in step.get("run", ""))
        assert (
            steps[guard]["run"]
            == f"python3 scripts/check_release.py environment {job['environment']}"
        )
        assert steps[guard]["env"] == {"GH_TOKEN": "${{ github.token }}"}
        # Only the checkout comes before the guard: nothing is downloaded or pushed until it passes.
        assert [step["uses"].split("@")[0] for step in steps[:guard]] == ["actions/checkout"], name
    build_steps = jobs["build"]["steps"]
    first = next(step for step in build_steps if "run" in step)
    # The run's ref and the version are checked first, before anything is built.
    assert first["run"] == 'python3 scripts/check_release.py version "$REF"'
    assert first["env"] == {"REF": "${{ github.ref }}"}
    build = [step.get("run", "") for step in build_steps]
    assert any("uv run pytest" in run for run in build)
    assert any("check_sdist.py" in run and "check_excluded.py" in run for run in build)
    images = "\n".join(step.get("run", "") for step in jobs["images"]["steps"])
    assert "mendari test" in images and 'check_excluded.py --image "$image"' in images
    # Built once for both architectures, and each architecture's image, from that archive, tested.
    assert "--platform linux/amd64,linux/arm64" in images and "type=oci" in images
    assert "for arch in amd64 arm64" in images and '--platform "linux/${arch}"' in images
    assert jobs["images"]["needs"] == "build"
    pushed = "\n".join(step.get("run", "") for step in jobs["publish-images"]["steps"])
    # The tested archives, as they are, each push reporting the digest it made.
    assert pushed.count("skopeo copy --all --digestfile /tmp/") == 2
    assert pushed.count('.digest "oci-archive:/tmp/') == 2
    assert "build" not in pushed
    # The rehearsal: TestPyPI serves the tested wheel byte for byte, and only Mendari comes from
    # it (its dependencies from PyPI, hash-checked from uv.lock).
    verify = jobs["verify-testpypi"]
    assert verify["needs"] == "publish-testpypi" and not _writes(verify.get("permissions"))
    checked = "\n".join(step.get("run", "") for step in verify["steps"])
    assert "--index-url https://test.pypi.org/simple/" in checked and "--no-deps" in checked
    assert 'cmp "$served"' in checked and "--require-hashes" in checked
    assert "mendari test mendari/portal-message-agent" in checked
    assert "extra-index-url" not in RELEASE.read_text()  # no name on TestPyPI stands in for one


def test_images_are_pushed_only_when_they_comply_and_with_their_source_first() -> None:
    """The owner's decision of 2026-10-07: images wait until they comply. Each image, for each
    architecture, is checked for its licences, notices and Debian's copyright files, and the SBOM
    BuildKit attached to it is scanned for its licences; any failure fails the job the publishing
    job needs. The source is collected from what the checks saw, and pushed before the image."""
    jobs = _workflow(RELEASE)["jobs"]
    images = "\n".join(step.get("run", "") for step in jobs["images"]["steps"])
    assert '--attest "type=sbom,generator=' in images
    loop = images[images.index("for arch in amd64 arm64") :]
    for command in (
        'check_image_licences.py --extract-sbom "/tmp/${NAME}.tar" --arch "$arch"',
        'check_image_licences.py --image "$image"',
        '--sbom "/tmp/sbom/${NAME}-${arch}.attestation.json"',
        '--sources-out "/tmp/sbom/${NAME}-${arch}.sources.json"',
    ):
        assert command in loop, command
    assert not any("continue-on-error" in step or "if" in step for step in jobs["images"]["steps"])
    uploads = [s["with"] for s in jobs["images"]["steps"] if "upload-artifact" in s.get("uses", "")]
    assert {
        "name": "sbom-${{ matrix.name }}",
        "path": "/tmp/sbom/",
        "retention-days": 90,
    } in uploads

    sources = jobs["image-sources"]
    assert sources["needs"] == "images" and not _writes(sources.get("permissions"))
    collected = "\n".join(step.get("run", "") for step in sources["steps"])
    assert (
        "scripts/image_sources.py --out /tmp/sources --sboms /tmp/sbom /tmp/sbom/*.sources.json"
        in collected
    )
    assert "-f licenses/image/sources.Dockerfile" in collected

    pushed = "\n".join(step.get("run", "") for step in jobs["publish-images"]["steps"])
    source = pushed.index('"docker://ghcr.io/${OWNER,,}/${NAME}:${TAG}-sources"')
    image = pushed.index('"docker://ghcr.io/${OWNER,,}/${NAME}:${TAG}"')
    assert source < image  # never an image without its source beside it
    assert "oci-archive:/tmp/sources/image-sources.tar" in pushed


def test_each_image_pushed_is_signed_and_attested_by_the_digest_of_the_tested_archive() -> None:
    """A tag can be moved between a push and a signature; a digest cannot. So what is signed
    and attested is the digest each tested archive names for itself (`check_release.py digest`),
    which the push must report having made, and nothing after the push names a tag. The three
    write permissions are on this one job, each for one thing it does, from the environment a
    reviewer approves."""
    jobs = _workflow(RELEASE)["jobs"]
    job = jobs["publish-images"]
    assert job["environment"] == "ghcr"
    assert job["permissions"] == {
        "contents": "read",
        "actions": "read",
        "packages": "write",
        "id-token": "write",
        "attestations": "write",
    }
    others = {name: _writes(j.get("permissions")) for name, j in jobs.items() if j is not job}
    assert {name for name, writes in others.items() if writes} == {
        "publish-pypi",
        "publish-testpypi",
    }
    assert all(writes <= {"id-token"} for writes in others.values())  # trusted publishing, only

    steps = job["steps"]
    assert not any({"if", "continue-on-error"} & set(step) for step in steps)
    order = [step.get("id") or step.get("uses", "").split("@")[0] or step["name"] for step in steps]
    login, push = order.index("docker/login-action"), order.index("push")
    (sign,) = [i for i, step in enumerate(steps) if "cosign sign" in step.get("run", "")]
    attest = [i for i, name in enumerate(order) if name == "actions/attest"]
    assert order.index("sigstore/cosign-installer") < login < push < sign < attest[0] < attest[1]
    assert attest[1] == len(steps) - 1

    pushing = steps[push]["run"]
    for line in (
        'sources_digest="$(python3 scripts/check_release.py digest '
        '/tmp/sources/image-sources.tar)"',
        'digest="$(python3 scripts/check_release.py digest "/tmp/image/${NAME}.tar")"',
        'for pushed in "/tmp/sources.digest ${sources_digest}" "/tmp/image.digest ${digest}"; do',
        'if [ "$(cat "$reported")" != "$tested" ]; then',
        'echo "name=ghcr.io/${OWNER,,}/${NAME}"',
        'echo "digest=${digest}"',
        'echo "sources-digest=${sources_digest}"',
    ):
        assert line in pushing, line
    # Read from the archives first; compared once both are pushed; handed on only then.
    assert pushing.index("check_release.py digest") < pushing.index("skopeo copy")
    assert pushing.rindex("skopeo copy") < pushing.index('!= "$tested"') < pushing.index("exit 1")
    assert pushing.index("exit 1") < pushing.index('>> "$GITHUB_OUTPUT"')

    signing = steps[sign]
    assert signing["env"] == {
        "NAME": "${{ steps.push.outputs.name }}",
        "DIGEST": "${{ steps.push.outputs.digest }}",
        "SOURCES_DIGEST": "${{ steps.push.outputs.sources-digest }}",
    }
    signed = [line.strip() for line in signing["run"].splitlines() if "cosign" in line.split()[:1]]
    assert signed == [
        'cosign sign --yes "${NAME}@${SOURCES_DIGEST}"',
        'cosign sign --yes "${NAME}@${DIGEST}"',
    ]
    for digest, step in zip(("digest", "sources-digest"), (steps[i] for i in attest), strict=True):
        assert step["with"] == {
            "subject-name": "${{ steps.push.outputs.name }}",
            "subject-digest": f"${{{{ steps.push.outputs.{digest} }}}}",
            "push-to-registry": True,
            "create-storage-record": False,
        }
    # Nothing after the push names a tag.
    after = json.dumps(steps[push + 1 :])
    assert "TAG" not in after and "ref_name" not in after and "github.ref" not in after
    # And the workflow says, where it attests, what the provenance does and does not attest.
    text = RELEASE.read_text()
    said = text.index("# What the provenance attests, and what it does not.")
    assert text.index("cosign sign --yes") < said < text.index("uses: actions/attest@")
    assert "SLSA build level 2, not 3" in text[said : text.index("uses: actions/attest@")]


def test_the_release_ends_by_checking_what_it_published_with_no_credential() -> None:
    """The last job does what anyone can do, so it names nothing: no secret, no token, no
    environment, no write permission, no registry login (it holds only the workflow's read-only
    token, which the checkout is given by default), and its check runs with no credential. It
    runs the script a person runs (scripts/verify_release.py), on the build's own files,
    requiring the signatures, and asks again within one bound for what is not served yet."""
    jobs = _workflow(RELEASE)["jobs"]
    assert list(jobs)[-1] == "verify-release"
    job = jobs["verify-release"]
    assert job["needs"] == ["publish-pypi", "publish-images"]
    assert not {"permissions", "environment", "if", "continue-on-error", "env"} & set(job)
    assert not any({"if", "continue-on-error"} & set(step) for step in job["steps"])
    written = yaml.safe_dump(job, width=10_000)
    for credential in (
        "secrets.", "github.token", "GITHUB_TOKEN", "GH_TOKEN", "password", "login", "id-token",
    ):  # fmt: skip
        assert credential not in written, credential
    used = [step["uses"].split("@")[0] for step in job["steps"] if "uses" in step]
    assert used == ["actions/checkout", "sigstore/cosign-installer", "actions/download-artifact"]
    download = job["steps"][2]["with"]
    assert download == {"name": "dist", "path": "dist/"}  # what the build job handed on
    (check,) = [step for step in job["steps"] if "run" in step]
    assert check is job["steps"][-1] and check["env"] == {"TAG": "${{ github.ref_name }}"}
    assert check["run"] == (
        'python3 scripts/verify_release.py --version "${TAG#v}" --repository "$GITHUB_REPOSITORY" '
        '--dist dist --require-signatures --expected-commit "$GITHUB_SHA" --attempts 11 --wait 30'
    )
    assert job["timeout-minutes"] == 30  # the waits are five minutes at most; the rest is work
    # No other job waits for it, and a rehearsal on TestPyPI keeps its own check.
    assert not [name for name, other in jobs.items() if "verify-release" in str(other.get("needs"))]
    assert jobs["verify-testpypi"]["needs"] == "publish-testpypi"


def test_a_publish_run_again_skips_what_it_uploaded_and_the_release_checks_the_bytes() -> None:
    """A publishing job that failed part-way (the wheel up, the sdist not) is run again: its
    upload skips a file the index already has rather than failing on it, so the release can be
    finished, and a job that needs it compares every file the index serves with the build."""
    jobs = _workflow(RELEASE)["jobs"]
    for publish, checks in (
        ("publish-pypi", "verify-release"),
        ("publish-testpypi", "verify-testpypi"),
    ):
        [upload] = [
            step
            for step in jobs[publish]["steps"]
            if "gh-action-pypi-publish" in step.get("uses", "")
        ]
        assert upload.get("with", {}).get("skip-existing") is True, publish
        needs = jobs[checks]["needs"]
        assert publish in ([needs] if isinstance(needs, str) else needs), checks


def test_ci_checks_the_images_licences() -> None:
    jobs = _workflow(ROOT / ".github" / "workflows" / "ci.yml")["jobs"]
    runs = "\n".join(step.get("run", "") for step in jobs["docker"]["steps"])
    assert "python3 scripts/check_image_licences.py --image mendari-engine:ci" in runs
    # And the SBOM scan, as a release runs it: a base image bump that changes a licence fails in
    # its own pull request (the generator and builder are release.yml's: test_supply_chain).
    sbom = jobs["image-sbom"]
    assert not sbom.get("if") and not _writes(sbom.get("permissions"))
    # Only the Docker Hub sign-in may be skipped (a fork's pull request pulls anonymously).
    checked = [s for s in sbom["steps"] if not s.get("uses", "").startswith("docker/login-action@")]
    assert len(checked) == len(sbom["steps"]) - 1
    assert not any("continue-on-error" in step or "if" in step for step in checked)
    scanned = "\n".join(step.get("run", "") for step in sbom["steps"])
    for command in (
        '--attest "type=sbom,generator=',
        "check_image_licences.py --extract-sbom /tmp/mendari-engine.tar --arch amd64",
        "check_image_licences.py --image mendari-engine:sbom",
        "--sbom /tmp/sbom/mendari-engine-amd64.attestation.json",
        "--sbom-out /tmp/sbom/mendari-engine-amd64.spdx.json",
    ):
        assert command in scanned, command


def test_the_docs_deploy_by_hand_from_a_strict_checked_build() -> None:
    docs = _workflow(ROOT / ".github" / "workflows" / "docs.yml")
    assert set(_triggers(docs)) == {"workflow_dispatch"}
    jobs = docs["jobs"]
    built = "\n".join(step.get("run", "") for step in jobs["build"]["steps"])
    for command in ("mkdocs build --strict", "check_excluded.py site", "check_site_notice.py site"):
        assert command in built, command
    (upload,) = [
        step
        for step in jobs["build"]["steps"]
        if step.get("uses", "").split("@")[0] == "actions/upload-pages-artifact"
    ]
    assert upload["with"] == {"path": "site"}  # the checked build, nothing else
    assert docs["concurrency"] == {"group": "pages", "cancel-in-progress": False}
    deploy = jobs["deploy"]
    assert deploy["needs"] == "build"
    assert deploy["if"] == "!github.event.repository.private"
    assert [step["uses"].split("@")[0] for step in deploy["steps"]] == ["actions/deploy-pages"]


def test_ci_checks_what_would_be_published_for_excluded_paths() -> None:
    ci = _workflow(ROOT / ".github" / "workflows" / "ci.yml")["jobs"]

    def runs(job: str) -> str:
        return "\n".join(step.get("run", "") for step in ci[job]["steps"])

    assert "check_excluded.py /tmp/dist/mendari-*.tar.gz /tmp/dist/*.whl" in runs("hub-e2e")
    assert "check_excluded.py site" in runs("docs")
    assert "check_excluded.py --image mendari-engine:ci" in runs("docker")


def test_every_commit_of_a_pull_request_is_signed_off() -> None:
    dco = _workflow(ROOT / ".github" / "workflows" / "ci.yml")["jobs"]["dco"]
    assert dco["if"] == "github.event_name == 'pull_request'"
    assert dco["steps"][0]["with"]["fetch-depth"] == 0  # the pull request's whole range
    (check,) = [step for step in dco["steps"] if "run" in step]
    assert check["env"] == {
        "BASE": "${{ github.event.pull_request.base.sha }}",
        "HEAD": "${{ github.event.pull_request.head.sha }}",
    }
    assert check["run"] == 'python3 scripts/check_dco.py --base "$BASE" --head "$HEAD"'


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda p: p.name)
def test_no_expression_is_pasted_into_a_shell_script(path: Path) -> None:
    # `${{ … }}` is substituted before the shell parses the script, so a branch name or a title
    # would run as code. Values reach scripts through `env:` instead.
    for job in _workflow(path)["jobs"].values():
        for step in job.get("steps", []):
            assert "${{" not in step.get("run", ""), f"{path.name}: {step.get('name', step)}"


def _unguarded_secrets(job: dict[str, Any]) -> set[str]:
    # A job may use a secret if the job runs only for this repository's own pull requests, or if
    # each use is guarded where it is made: by its step's `if`, or inside the expression itself
    # (a service's credentials, which have no `if`). The rest of the job still runs for a fork.
    if SAME_REPOSITORY in str(job.get("if", "")):
        return set()
    steps = [s for s in job.get("steps", []) if SAME_REPOSITORY not in str(s.get("if", ""))]
    used: set[str] = set()
    for expression in EXPRESSION.findall(yaml.safe_dump(dict(job, steps=steps), width=10_000)):
        if SAME_REPOSITORY not in expression:
            used |= set(SECRET.findall(expression)) - {"GITHUB_TOKEN"}
    return used


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda p: p.name)
def test_secrets_never_reach_a_fork_pull_request(path: Path) -> None:
    workflow = _workflow(path)
    if "pull_request" not in _triggers(workflow):
        return
    for name, job in workflow["jobs"].items():
        assert not _unguarded_secrets(job), f"{path.name}:{name}"


def test_the_secret_guard_catches_an_unguarded_use() -> None:
    secret = "${{ secrets.DOCKERHUB_TOKEN }}"
    guarded = f"${{{{ {SAME_REPOSITORY} && secrets.DOCKERHUB_TOKEN || '' }}}}"
    assert _unguarded_secrets({"steps": [{"with": {"password": secret}}]})
    assert _unguarded_secrets({"services": {"db": {"credentials": {"password": secret}}}})
    assert not _unguarded_secrets(
        {"steps": [{"if": SAME_REPOSITORY, "with": {"password": secret}}]}
    )
    assert not _unguarded_secrets({"services": {"db": {"credentials": {"password": guarded}}}})
    assert not _unguarded_secrets(
        {"if": SAME_REPOSITORY, "steps": [{"with": {"password": secret}}]}
    )


def test_every_file_has_a_code_owner() -> None:
    # One person on the `*` rule: the agent check takes that person for the repository's owner.
    lines = (ROOT / ".github" / "CODEOWNERS").read_text().splitlines()
    rules = [line.split() for line in lines if line.strip() and not line.startswith("#")]
    assert rules[0] == ["*", "@Junebugg1214"]


SCAN = {"name": "gitleaks over the full history", "run": "sh scripts/secret_scan.sh"}
CONTROL = {
    "name": "The positive control finds the planted keys",
    "run": "sh scripts/secret_scan_control.sh",
}


def _no_way_around(job: dict[str, Any]) -> None:
    assert not {"if", "continue-on-error"} & set(job)
    for step in job["steps"]:
        assert not {"if", "continue-on-error"} & set(step), step


def test_the_history_is_scanned_for_secrets() -> None:
    secrets = _workflow(ROOT / ".github" / "workflows" / "ci.yml")["jobs"]["secrets"]
    _no_way_around(secrets)
    checkout, scan, control = secrets["steps"]
    assert checkout["with"]["fetch-depth"] == 0  # every commit, not only the last
    assert (scan, control) == (SCAN, CONTROL)
    script = (ROOT / "scripts" / "secret_scan.sh").read_text()
    # Every ref, merge resolutions included; this repository's rules; a finding is exit 3; a git
    # error, which gitleaks logs and then calls clean, fails; and no ignore file.
    assert "--diff-filter=tuxdb --diff-merges=remerge'" in script  # gitleaks' defaults, and merges
    assert '"$config:/gitleaks.toml:ro"' in script and "--config /gitleaks.toml" in script
    assert "--exit-code 3" in script and "--no-color" in script
    assert "if grep -q ' ERR ' \"$log\"; then" in script and ".gitleaksignore" in script
    config = tomllib.loads((ROOT / ".gitleaks.toml").read_text())
    assert config["extend"] == {"useDefault": True}
    # Each allowance is narrow: one file, one rule, the match itself.
    for allowance in config["allowlists"]:
        assert allowance["condition"] == "AND" and allowance["description"]
        assert allowance["paths"] and allowance["regexes"] and allowance["targetRules"]
    # These aggregate digests are from the seed-41 controls and the v0.5.0 and v0.5.1
    # HTTP contracts in the history being scanned. Pin them even on branches
    # without the reports. The catalog and signer entries describe formats.
    population = "30e9b898809561567adfa6db1919af63aaf06d56856d21b102da559f55a39527"
    contract = "7f1d6d9458889650cb74d7b28bc9d095f8f89d43a43933af4790f72235da7e42"
    later = "86b3c47a584dd28df20de648d8b74e1f0769288fe0158d804c2e7a2863f25f1e"
    annotated_type = r"^key: Ed25519PrivateKey\s*$"
    expected = [
        f'^idempotency_keys":"{population}"$',
        r'^[a-z0-9_.]+": "[0-9a-f]{64}"$',
        f'^auth_rules": "{contract}"$',
        f'^auth_rules": "{later}"$',
        annotated_type,
        annotated_type,
    ]
    for entry, pattern in zip(config["allowlists"][8:], expected, strict=True):
        assert entry["targetRules"] == ["generic-api-key"]
        assert entry["regexTarget"] == "match"
        assert entry["regexes"] == [pattern]
    assert [a["paths"] for a in config["allowlists"]] == [
        [r"^deploy/onprem/\.env\.example$"],
        [r"^src/mendari/server/connection_routes\.py$"],
        [r"^tests/support/evaluation_pages\.py$"],
        [r"^tests/test_workflow_run_routes\.py$"],
        [r"^tests/vectors/log/keys\.json$"],
        [r"^tests/test_log_format\.py$"],
        [r"^tests/test_deploy\.py$"],
        [r"^tests/test_answer_words\.py$"],
        [
            r"^notes/plans/e7-trials/engine-100k-41-postgres\.json$",
            r"^notes/plans/e7-trials/engine-100k-41-sqlite\.json$",
            r"^notes/plans/e7-trials/engine-100k-41-sqlite-queue\.json$",
        ],
        [r"^src/mendari/core/layouts\.json$"],
        [r"^tests/contracts/releases/0\.5\.0/http\.json$"],
        [r"^tests/contracts/releases/0\.5\.1/http\.json$"],
        [r"^tests/support/bench_data_registry\.py$"],
        [r"^src/mendari/hub/registry\.py$"],
    ]
    # The invented string tests/test_answer_words.py looks for in every answer, and no other.
    invented = config["allowlists"][7]
    assert invented["targetRules"] == ["generic-api-key"] and invented["regexTarget"] == "match"
    assert invented["regexes"] == [r'^SECRET = "synthetic-secret-4f1d\s*$']
    # This allowance is only the _require_signer parameter's Python type.
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    for signer_type in config["allowlists"][-2:]:
        assert signer_type["targetRules"] == ["generic-api-key"]
        assert signer_type["regexTarget"] == "match"
        assert signer_type["regexes"] == [rf"^key: {Ed25519PrivateKey.__name__}\s*$"]
    definitions, *rules = config["allowlists"][-5:-2]
    survivors = config["allowlists"][-6]
    assert survivors["targetRules"] == ["generic-api-key"]
    assert survivors["regexTarget"] == "match"
    for suffix in ("postgres", "sqlite", "sqlite-queue"):
        file = ROOT / f"notes/plans/e7-trials/engine-100k-41-{suffix}.json"
        digest = json.loads(file.read_bytes())["fixture"]["controls"]["idempotency_keys"]
        assert re.fullmatch(r"[a-f0-9]{64}", digest)
        assert survivors["regexes"] == [f'^idempotency_keys":"{digest}"$']
    for digest in (definitions, *rules):
        assert digest["targetRules"] == ["generic-api-key"] and digest["regexTarget"] == "match"
    assert definitions["regexes"] == [r'^[a-z0-9_.]+": "[0-9a-f]{64}"$']
    # Only the independently checked catalog's definition digests may
    # appear on a matching line. No arbitrary configuration slots.
    catalog = ROOT / "src/mendari/core/layouts.json"
    for line in catalog.read_text().splitlines():
        if re.search(r'[a-z0-9_.]+": "[0-9a-f]{64}"', line):
            assert re.fullmatch(
                r'\s*"(?:sha256|(?:constraint|function|index|sequence|table|trigger) '
                r'[a-z0-9_.]+)": "[0-9a-f]{64}",?',
                line,
            )
    # One rule for each contract the history holds; the release tested against is the last, and
    # its file is still here to compare. The one before it is in the history alone.
    _, latest = rules
    release = ROOT / f"tests/contracts/releases/{LATEST.version}/http.json"
    public = json.loads(release.read_bytes())["auth_rules"]
    assert latest["regexes"] == [f'^auth_rules": "{public}"$']
    # No other allowance: no ignore file, no inline marker.
    assert not (ROOT / ".gitleaksignore").exists()
    marker = "gitleaks" + ":allow"
    found = subprocess.run(["git", "grep", "-l", marker], cwd=ROOT, capture_output=True, text=True)
    assert found.stdout == ""


def test_every_ref_is_scanned_weekly_with_a_positive_control() -> None:
    """LP-02: each branch and tag, and each pull request's head, which the pull request's own
    scan never reaches; and the release scans the history it is built from."""
    secrets = _workflow(ROOT / ".github" / "workflows" / "secrets.yml")
    assert set(_triggers(secrets)) == {"schedule", "workflow_dispatch"}
    assert secrets["permissions"] == {"contents": "read"}
    (job,) = secrets["jobs"].values()
    _no_way_around(job)
    checkout, fetch, scan, control = job["steps"]
    assert checkout["with"] == {"persist-credentials": False, "fetch-depth": 0}
    assert fetch["env"] == {"TOKEN": "${{ github.token }}"}  # read-only, given to one command
    assert "'+refs/pull/*/head:refs/pull/*/head'" in fetch["run"]
    assert 'test "$heads" -gt 0 ||' in fetch["run"]  # a fetch that brought none fails
    assert (scan["run"], control["run"]) == (SCAN["run"], CONTROL["run"])
    build = _workflow(RELEASE)["jobs"]["build"]
    assert build["steps"][0]["with"]["fetch-depth"] == 0
    runs = [step.get("run", "") for step in build["steps"]]
    assert runs.index(SCAN["run"]) < runs.index(BUILD)


# Each conformance job, the compose file it runs, and the command that runs its suite: the
# scripted suites' driver (scripts/inferno_session.py).
SCRIPTED_COMPOSE = "sandbox/inferno/scripted/docker-compose.yml"
CONFORMANCE_JOBS = {
    "smart-client": (SCRIPTED_COMPOSE, "inferno_session.py", "smart_client_stu2_2"),
    "bulk-client": (SCRIPTED_COMPOSE, "inferno_session.py", "bulk_data_v200_client"),
}


def test_conformance_runs_weekly_or_by_hand_with_no_secret_and_commits_nothing() -> None:
    """conformance.yml (sandbox/inferno/README.md): Inferno against the engines on synthetic
    data, never on a pull request, with a read-only token and no secret. Each suite is a job of
    its own, so each has its own verdict, the checker's, and the driver's status counts too
    (nothing is set aside); the raw output, which can quote payloads, is an artifact for 7
    days, never committed; each job ends by removing its containers and volumes."""
    path = ROOT / ".github" / "workflows" / "conformance.yml"
    workflow = _workflow(path)
    assert set(_triggers(workflow)) == {"schedule", "workflow_dispatch"}
    assert workflow["permissions"] == {"contents": "read"}
    text = path.read_text()
    for unwanted in (r"secrets\.", r"git (push|commit)", r"\bgh\s", "continue-on-error"):
        assert not re.search(unwanted, text), unwanted
    assert set(workflow["jobs"]) == set(CONFORMANCE_JOBS)
    assert "/var/" in (ROOT / ".gitignore").read_text().splitlines()  # never committed
    for name, (compose, runner, suite) in CONFORMANCE_JOBS.items():
        job = workflow["jobs"][name]
        assert "permissions" not in job and "if" not in job, name
        assert job["timeout-minutes"] >= 60, name
        steps = job["steps"]
        (execute,) = [s for s in steps if runner in s.get("run", "")]
        assert suite in execute["run"] and "if" not in execute, name
        (verdict,) = [s for s in steps if "inferno_check.py" in s.get("run", "")]
        assert "if" not in verdict and "||" not in verdict["run"], name
        assert f"--expected sandbox/inferno/{suite}_expected.json" in verdict["run"], name
        assert steps.index(execute) < steps.index(verdict)
        (upload,) = [s for s in steps if s.get("uses", "").startswith("actions/upload-artifact@")]
        assert upload["with"]["path"] == "var/inferno/" and upload["with"]["retention-days"] <= 7
        assert upload["if"] == "always()" and upload["with"]["name"] == f"inferno-{name}-raw"
        last = steps[-1]
        assert last["if"] == "always()", name
        assert last["run"].startswith(f"docker compose -f {compose}"), name
        assert last["run"].endswith("down --volumes"), name
        for step in steps:  # every compose call is this job's own project
            command = step.get("run", "")
            if "docker compose" in command:
                assert f"docker compose -f {compose}" in command, (name, command)
    for name in CONFORMANCE_JOBS:  # the driver's status counts
        (execute,) = [
            s for s in workflow["jobs"][name]["steps"] if "inferno_session.py" in s.get("run", "")
        ]
        assert "||" not in execute["run"], name


# -- the released suite on the proposed layout ----------------------------------------------------


def _named(job: dict[str, Any], words: str) -> dict[str, Any]:
    (step,) = [s for s in job["steps"] if words in s.get("run", "") + s.get("uses", "")]
    return step


def _containers(script: str) -> list[str]:
    """Each `docker run` without its network's name and `--rm`, which takes the log with it."""
    joined = " ".join(script.replace("\\\n", " ").split(" "))
    runs = [line for line in joined.splitlines() if "docker run" in line]
    assert len(runs) == 2
    return [" ".join(re.sub(r"--rm|--network \S+", "", run).split()) for run in runs]


def test_the_released_suite_runs_by_hand_one_session_a_job_with_a_read_only_token() -> None:
    """previous-suite.yml (notes/plans/e6-previous-suite.md, "The proof on GitHub"): four pairs,
    each half in its own job well inside GitHub's six hours, on this repository's Postgres."""
    workflow = _workflow(PREVIOUS_SUITE)
    assert _triggers(workflow) == {"workflow_dispatch": None}
    assert workflow["permissions"] == {"contents": "read"}
    assert workflow["defaults"] == {"run": {"shell": "bash"}}  # pipefail
    jobs = workflow["jobs"]
    assert set(jobs) == {"prepare", "ordinary", "expanded", "verify"}
    text = PREVIOUS_SUITE.read_text()
    for unwanted in (r"\bgh\s", r"git push", "schedule:", "GITHUB_TOKEN", "github.token"):
        assert not re.search(unwanted, text), unwanted
    for name, job in jobs.items():
        assert "permissions" not in job and "services" not in job, name
        assert job["timeout-minutes"] <= 180, name
    ci = _workflow(ROOT / ".github/workflows/ci.yml")["jobs"]["test-run"]["steps"]
    (server,) = [s["run"] for s in ci if "--name mendari-pg " in s.get("run", "")]
    settings = re.findall(r"-c (\w+=\w+)", server)
    assert "max_connections=400" in settings
    (pooled,) = [
        s["run"]
        for s in _workflow(ROOT / ".github/workflows/ci.yml")["jobs"]["round-trips"]["steps"]
        if "--name mendari-pgbouncer " in s.get("run", "")
    ]
    for name in ("prepare", "ordinary", "expanded"):
        start = _named(jobs[name], "docker run")["run"]
        assert re.findall(r"-c (\w+=\w+)", start) == settings
        assert "127.0.0.1:5432:5432" in start
        # The server and the pooler of the job that made the recorded inventory.
        assert _containers(start) == _containers(pooled)
    for name in ("ordinary", "expanded"):
        job = jobs[name]
        assert job["strategy"] == {
            "fail-fast": False,
            "matrix": {"backend": ["sqlite", "paired"], "repetition": ["1", "2"]},
        }
        run = _named(job, "scripts/previous_suite.py ")
        script = run["run"]
        assert "if" not in run and "||" not in script
        assert '--repetition "$REPETITION"' in script and "--inventory" in script
        (minutes,) = re.findall(r"timeout --signal=ABRT --kill-after=1m (\d+)m ", script)
        assert int(minutes) + 25 <= job["timeout-minutes"]  # time to seal and upload
        assert ("--layout" in script) == (name == "expanded")
        assert "set -- --postgres --pooler;" in script
        assert "127.0.0.1:6432/mendari_test" in run["env"]["MENDARI_TEST_POOLER_URL"]
    assert jobs["expanded"]["needs"] == ["prepare", "ordinary"]


def test_the_released_suite_s_evidence_is_kept_sealed_and_never_mixed_between_attempts() -> None:
    jobs = _workflow(PREVIOUS_SUITE)["jobs"]
    attempt = "previous-suite-${{ github.run_id }}-${{ github.run_attempt }}-"
    handed: set[str] = set()
    for name, job in jobs.items():
        for step in job["steps"]:
            # Only the registry login may fail: the pull is then anonymous.
            assert bool(step.get("continue-on-error")) == ("login-action" in step.get("uses", ""))
        upload = _named(job, "actions/upload-artifact@")
        assert upload["with"]["name"].startswith(attempt), name
        assert upload["with"]["if-no-files-found"] == "error", name
        if name == "verify":
            assert "if" not in upload
            continue
        seal = _named(job, "previous_suite_evidence.py seal")
        assert seal["if"] == upload["if"] == "always()", name
        assert job["steps"].index(seal) == job["steps"].index(upload) - 1 == len(job["steps"]) - 2
        cells = {k: v for k, v in job["outputs"].items() if k in CELLS}
        assert cells == {cell: f"${{{{ steps.seal.outputs.{cell} }}}}" for cell in cells}, name
        handed |= set(cells)
    assert handed == set(CELLS)
    for name in ("ordinary", "expanded"):
        first = jobs[name]["steps"][0]
        assert first["env"] == {"PREPARED_ATTEMPT": "${{ needs.prepare.outputs.attempt }}"}
        assert '"$PREPARED_ATTEMPT" != "$GITHUB_RUN_ATTEMPT"' in first["run"]
    assert jobs["prepare"]["outputs"]["attempt"] == "${{ github.run_attempt }}"
    verify = jobs["verify"]
    assert verify["if"] == "always()" and verify["needs"] == ["prepare", "ordinary", "expanded"]
    first = verify["steps"][0]
    assert first["run"].count("= success") == 3 and "||" not in first["run"]
    assert set(first["env"].values()) == {f"${{{{ needs.{n}.result }}}}" for n in verify["needs"]}
    assert _named(verify, "download-artifact")["with"]["pattern"] == attempt + "*"
    gather = _named(verify, "previous_suite_evidence.py gather")
    assert all(f"toJSON(needs.{n}.outputs)" in gather["env"]["SEALS"] for n in verify["needs"])
    check = _named(verify, "check_previous_layout.py")
    steps = verify["steps"]
    assert steps.index(gather) < steps.index(check) < len(steps) - 1
    assert all("if" not in step for step in steps)


def test_the_released_suite_uses_the_recorded_interpreter_and_the_release_s_own_lock() -> None:
    workflow = _workflow(PREVIOUS_SUITE)
    recorded = json.loads(
        (
            ROOT / f"notes/plans/e6-trials/candidate-{LATEST.version}/sqlite-ordinary.json"
        ).read_text()
    )
    evidence = ROOT / f"notes/plans/e6-trials/released-{LATEST.version}/environment.json"
    source = json.loads(evidence.read_text())
    assert (
        previous_suite.digest({**source, "postgres_configured": False}) == recorded["source_sha256"]
    )
    assert workflow["env"]["RELEASED_PYTHON"] == source["python"]
    for name, job in workflow["jobs"].items():
        script = _named(job, "git init")["run"]
        assert 'uv sync --locked --python "$RELEASED_PYTHON"' in script, name
        assert "refs/tags/$tag" in script and "mendari-previous" in script, name
        (setup,) = [s for s in job["steps"] if "setup-uv@" in s.get("uses", "")]
        assert setup["with"]["python-version"] == "${{ env.RELEASED_PYTHON }}", name


def test_each_machine_the_released_suite_compares_takes_its_programs_from_pinned_versions() -> None:
    """Run 50126359530: GitHub rolled the runner image mid-run, and Node v24.22.3 became v24.24.0
    in two cells. Every job that seals a machine record (prepare and the cells) has each compared
    program from an exact pin, not from the image: the system by its runner label, Python and its
    SQLite from uv's own build, uv and Node by version, pg_dump by its package's build. git alone
    is the image's, and a refusal names the images (scripts/previous_suite_evidence.py)."""
    assert set(COMPARED) == {
        "python", "build", "sqlite", "architecture", "system", "pg_dump", "git", "uv", "node"
    }  # fmt: skip
    workflow = _workflow(PREVIOUS_SUITE)
    env = workflow["env"]
    exact = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")
    assert exact.fullmatch(env["RELEASED_PYTHON"]) and exact.fullmatch(env["NODE_VERSION"])
    assert env["UV_PYTHON_PREFERENCE"] == "only-managed"
    assert re.fullmatch(r"16\.[0-9]+-[0-9]+\.pgdg26\.04\+[0-9]+", env["PG_CLIENT_16"])
    ci = (ROOT / ".github/workflows/ci.yml").read_text()
    (node_action,) = set(re.findall(r"uses: (actions/setup-node@[0-9a-f]{40})\b", ci))
    jobs = workflow["jobs"]
    for name, job in jobs.items():
        assert job["runs-on"] == "ubuntu-26.04", name
        (uv,) = [s for s in job["steps"] if s.get("uses", "").startswith("astral-sh/setup-uv@")]
        assert exact.fullmatch(uv["with"]["version"]), name
    for name in ("prepare", "ordinary", "expanded"):
        steps = jobs[name]["steps"]
        seal = steps.index(_named(jobs[name], "previous_suite_evidence.py seal"))
        (node,) = [s for s in steps if s.get("uses", "").startswith("actions/setup-node@")]
        assert node["uses"] == node_action, name
        assert node["with"] == {
            "node-version": "${{ env.NODE_VERSION }}",
            "package-manager-cache": False,
        }, name
        assert "if" not in node and steps.index(node) < seal, name
        (tools,) = [s for s in steps if "postgresql-client-16" in s.get("run", "")]
        script = tools["run"]
        assert "if" not in tools and steps.index(tools) < seal, name
        install = 'apt-get install -y --allow-downgrades "postgresql-client-16=$PG_CLIENT_16"'
        assert install in script, name
        archive_source = 'https://apt-archive.postgresql.org/pub/repos/apt "$codename-pgdg-archive"'
        assert archive_source in script, name
        nested = _shell_depths(script)
        # The image's client is taken only at the pinned build.
        assert nested.get('if [ "$installed" != "$PG_CLIENT_16" ]; then') == 0, name
        assert nested["sudo " + install] == 1, name
        # The archive is a second host to depend on: added only when the pool lacks the build.
        archive = [line for line in nested if line.startswith(archive_source)]
        assert archive and all(nested[line] == 2 for line in archive), name
        madison = (
            "if ! apt-cache madison postgresql-client-16"
            ' | grep -F "| $PG_CLIENT_16 |" >/dev/null; then'
        )
        assert nested.get(madison) == 1, name
        # The step fails unless the client is the pinned build, whichever way it came: the check
        # stands outside every `if`, after the install.
        final = 'test "$(dpkg-query -W -f=\'${Version}\' postgresql-client-16)" = "$PG_CLIENT_16"'
        assert nested.get(final) == 0, name
        lines = list(nested)
        assert lines.index(final) > lines.index("sudo " + install), name


def test_each_expanded_session_is_observed_by_the_pinned_bpftrace_checked_by_its_digest() -> None:
    """The exec record by which a launch with no report is accepted (`no-python`,
    scripts/previous_suite_execs.py) comes from bpftrace's own build, by version and digest,
    checked every run before it runs as root, and only the expanded sessions take it."""
    workflow = _workflow(PREVIOUS_SUITE)
    env = workflow["env"]
    assert env["BPFTRACE_VERSION"] == BPFTRACE
    assert re.fullmatch(r"[0-9a-f]{64}", env["BPFTRACE_SHA256"])
    jobs = workflow["jobs"]
    steps = jobs["expanded"]["steps"]
    fetch = _named(jobs["expanded"], "bpftrace/releases/download/")
    script = fetch["run"]
    assert "if" not in fetch and "||" not in script
    lines = [line.strip() for line in script.splitlines()]
    order = [
        'test "$(uname -m)" = x86_64',
        'echo "${BPFTRACE_SHA256}  $file" | sha256sum -c -',
        'sudo -n install -o root -g root -m 0755 "$file" /usr/local/sbin/mendari-bpftrace',
        'echo "${BPFTRACE_SHA256}  /usr/local/sbin/mendari-bpftrace" | sha256sum -c -',
        "sudo -n mkdir -m 0755 /usr/local/lib/mendari-bpftrace",
        "sudo -n sh -c 'umask 022 && cd /usr/local/lib/mendari-bpftrace && "
        "/usr/local/sbin/mendari-bpftrace --appimage-extract' > /dev/null",
        'test -z "$(sudo -n find /usr/local/lib/mendari-bpftrace ! -type l '
        "'(' ! -user root -o -perm /022 ')' -print -quit)\"",
        "unpacked=/usr/local/lib/mendari-bpftrace/squashfs-root/AppRun",
        'test "$(sudo -n "$unpacked" --version)" = "bpftrace $BPFTRACE_VERSION"',
        'echo "BPFTRACE=$unpacked" >> "$GITHUB_ENV"',
    ]
    assert [lines.index(line) for line in order] == sorted(lines.index(line) for line in order)
    assert '"https://github.com/bpftrace/bpftrace/releases/download/$BPFTRACE_VERSION/' in script
    run = _named(jobs["expanded"], "scripts/previous_suite.py ")
    assert steps.index(fetch) < steps.index(run)
    assert '--execs "$BPFTRACE"' in run["run"]
    for name in ("prepare", "ordinary", "verify"):
        assert "bpftrace" not in json.dumps(jobs[name]).lower(), name


def _shell_depths(script: str) -> dict[str, int]:
    """Each line of a shell script (stripped) with the number of `if` blocks around it."""
    depths: dict[str, int] = {}
    depth = 0
    for line in (raw.strip() for raw in script.splitlines()):
        if not line or line.startswith("#"):
            continue
        if line == "fi":
            depth -= 1
        depths[line] = depth
        if line.startswith("if ") and line.endswith("then"):
            depth += 1
    assert depth == 0, script
    return depths


# -- the FHIR packages the HL7 validator loads (DV-b) ---------------------------------------------

PACKAGE_LOCK = ROOT / "scripts" / "fhir_packages.lock"
# The one workflow whose validator runs have a terminology server (`--tx`), and that server.
TERMINOLOGY = ROOT / ".github" / "workflows" / "terminology.yml"
TX = "https://tx.fhir.org/r4"
# `--ig VALUE` to scripts/fhir_validate.py, or `-ig VALUE` (`-defn`) to the validator itself,
# the flag quoted or not, the value after `=` or a space, quoted or not.
IG_ARGUMENT = re.compile(r"(?<!\S)[\"']?(?:--ig|-ig|-defn)[\"']?(?:=|\s+)[\"']?([^\s\"']+)")
# The shell joins a line that ends in a backslash with the next one.
CONTINUED = re.compile(r"\\\r?\n")


def _tx_values(words: list[str]) -> list[str]:
    """The terminology servers a fhir_validate.py command line names (`--tx URL`, `--tx=URL`)."""
    spaced = [words[i + 1] for i, word in enumerate(words[:-1]) if word == "--tx"]
    return spaced + [word.removeprefix("--tx=") for word in words if word.startswith("--tx=")]


def _locked_tarballs() -> set[str]:
    rows = [line.split() for line in PACKAGE_LOCK.read_text().splitlines()]
    return {f"var/fhir-packages/{r[0]}-{r[1]}.tgz" for r in rows if r and not r[0].startswith("#")}


def _unpinned_igs(script: str, locked: set[str]) -> list[str]:
    """What a script asks the validator to load that the lock does not pin: a package by name
    (`name#version`, which the validator would fetch by version alone), a value only the shell
    knows, or a tarball the lock does not name. A folder of resources is the repository's own."""
    return [
        value
        for value in IG_ARGUMENT.findall(CONTINUED.sub(" ", script))
        if "#" in value or "$" in value or (value.endswith(".tgz") and value not in locked)
    ]


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda p: p.name)
def test_no_workflow_loads_a_fhir_package_the_lock_does_not_pin(path: Path) -> None:
    locked = _locked_tarballs()
    for job in _workflow(path)["jobs"].values():
        for step in job.get("steps", []):
            script = step.get("run", "")
            assert not _unpinned_igs(script, locked), f"{path.name}: {step.get('name', script)}"
            # And the validator runs offline, so a dependency comes from the checked cache too;
            # in terminology.yml alone with a terminology server, the same cache checked after.
            if "scripts/fhir_validate.py" in script:
                words = script.split()
                where = f"{path.name}: {step.get('name', script)}"
                if path == TERMINOLOGY:
                    assert "--offline" not in words and _tx_values(words) == [TX], where
                else:
                    assert "--offline" in words and _tx_values(words) == [], where
            if "validator_cli.jar" in script and "java " in script:
                assert "-no-http-access" in script.split(), f"{path.name}: {script}"


def test_the_package_check_catches_a_package_by_name() -> None:
    locked = {"var/fhir-packages/example.fhir.guide-1.0.0.tgz"}
    assert _unpinned_igs("x --ig example.fhir.guide#1.0.0 --ig var/a", locked) == [
        "example.fhir.guide#1.0.0"
    ]
    assert _unpinned_igs("java -jar v.jar -ig hl7.fhir.us.core#6.1.0", locked)
    assert _unpinned_igs("x --ig=hl7.fhir.us.core#6.1.0", locked)
    assert _unpinned_igs('x --ig "$PACKAGE"', locked)
    assert _unpinned_igs("x --ig var/fhir-packages/hl7.fhir.us.core-6.1.0.tgz", locked)
    assert not _unpinned_igs(
        "x --ig var/fhir-terminology --ig var/fhir-packages/example.fhir.guide-1.0.0.tgz",
        locked,
    )
    # The value on the next line, after a backslash, and a quoted flag.
    continued = "uv run python scripts/fhir_validate.py --offline \\\n  --ig \\\n  {}\n"
    assert _unpinned_igs(continued.format("example.fhir.guide#1.0.0"), locked) == [
        "example.fhir.guide#1.0.0"
    ]
    assert _unpinned_igs("x --ig \\\r\n hl7.fhir.us.core#6.1.0", locked)
    assert not _unpinned_igs(continued.format(next(iter(locked))), locked)
    assert _unpinned_igs('java -jar v.jar "-ig" "hl7.fhir.us.core#6.1.0"', locked) == [
        "hl7.fhir.us.core#6.1.0"
    ]
    assert _unpinned_igs("x '--ig' hl7.fhir.us.core#6.1.0", locked)
    assert _unpinned_igs("x '--ig=hl7.fhir.us.core#6.1.0'", locked)
    assert not _unpinned_igs("x --ignore a#1 --igloo b#2", locked)  # not the flag


def test_the_validator_loads_only_the_locked_packages_each_checked() -> None:
    """The fhir-conformance job downloads each package the lock pins and checks it with
    `sha256sum -c`, every run (a cached tarball too), before the validator runs; the validator
    run then builds a package cache of its own from them (`--offline`), so no step fills a
    shared cache. Its cache key follows the lock, and no validator's package cache is ever
    restored."""
    job = _workflow(ROOT / ".github" / "workflows" / "ci.yml")["jobs"]["fhir-conformance"]
    steps = job["steps"]
    (cache,) = [s for s in steps if s.get("uses", "").startswith("actions/cache@")]
    assert "hashFiles('scripts/fhir_packages.lock')" in cache["with"]["key"]
    assert "${{ env.VALIDATOR_VERSION }}" in cache["with"]["key"]
    assert cache["with"]["path"].split() == ["var/validator/validator_cli.jar", "var/fhir-packages"]
    runs = [step.get("run", "") for step in steps]
    (download,) = [i for i, run in enumerate(runs) if "scripts/fhir_packages.lock" in run]
    script = runs[download]
    assert "done < <(grep -Ev '^(#|$)' scripts/fhir_packages.lock)" in script
    assert "while read -r name version sha256 url; do" in script
    assert 'curl -sSfL --retry 3 -o "$file" "$url"' in script
    assert 'echo "${sha256}  $file" | sha256sum -c -' in script
    assert script.index("fi\n") < script.index("sha256sum -c")  # checked, downloaded or cached
    assert not [run for run in runs if "scripts/fhir_packages.py" in run]
    validations = [i for i, run in enumerate(runs) if "scripts/fhir_validate.py" in run]
    assert len(validations) == 1 and download < min(validations)  # US Core, with Mendari's terms
    assert all("--offline" in runs[i].split() for i in validations)
    # The validator these packages were read from is the one the job downloads.
    lock_script = (ROOT / "scripts" / "fhir_packages.py").read_text()
    assert f'VALIDATOR = "{job["env"]["VALIDATOR_VERSION"]}"' in lock_script


def test_terminology_validation_runs_on_a_schedule_and_never_on_a_pull_request() -> None:
    """terminology.yml (LP-23l) calls a live public service, tx.fhir.org, so it runs weekly and
    by hand only, with a read-only token, no secret and no step allowed to fail quietly. Its job
    is fhir-conformance's, step for step: the same validator by sha256, Java, locked packages
    and generated inputs, so it checks what the required offline job checks; only each
    validator run's `--offline` becomes `--tx https://tx.fhir.org/r4`."""
    workflow = _workflow(TERMINOLOGY)
    assert set(_triggers(workflow)) == {"schedule", "workflow_dispatch"}
    assert workflow["permissions"] == {"contents": "read"}
    text = TERMINOLOGY.read_text()
    for unwanted in (r"secrets\.", r"git (push|commit)", r"\bgh\s", "continue-on-error"):
        assert not re.search(unwanted, text), unwanted
    (job,) = workflow["jobs"].values()
    assert "permissions" not in job and "if" not in job
    assert not [step for step in job["steps"] if "if" in step]
    offline = _workflow(ROOT / ".github" / "workflows" / "ci.yml")["jobs"]["fhir-conformance"]
    assert job["env"] == offline["env"]
    runs = [step.get("run", "") for step in job["steps"]]
    validations = [run for run in runs if "scripts/fhir_validate.py" in run]
    assert len(validations) == 1
    assert all(_tx_values(run.split()) == [TX] for run in validations)
    as_offline = [
        {**step, "run": step["run"].replace(f"--tx {TX}", "--offline")}
        if "scripts/fhir_validate.py" in step.get("run", "")
        else step
        for step in job["steps"]
    ]
    assert as_offline == offline["steps"]


# -- the agents workflow --------------------------------------------------------------------------


def _changed_agents() -> ModuleType:
    path = ROOT / "scripts" / "changed_agents.py"
    spec = importlib.util.spec_from_file_location("changed_agents", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_an_agent_directory_is_data_never_code() -> None:
    agents = (ROOT / ".github" / "workflows" / "agents.yml").read_text()
    assert "scripts/changed_agents.py" in agents
    assert "read -r -d ''" in agents  # NUL-separated names, read whole
    for unsafe in ("resolve_agent('$", '"$dir")', "cut -d/", "$(git diff", "for name in $("):
        assert unsafe not in agents, unsafe


def test_agent_check_runs_on_every_pull_request() -> None:
    # A required check must report on every pull request: a path filter would leave it pending.
    workflow = _workflow(ROOT / ".github" / "workflows" / "agents.yml")
    assert workflow["name"] == "agents"  # a check is shown as `agents / agent-check`
    assert _triggers(workflow) == {"pull_request": None}
    assert list(workflow["jobs"]) == ["agent-check"]
    steps = workflow["jobs"]["agent-check"]["steps"]
    assert steps[0]["with"]["fetch-depth"] == 0  # the base commit, for the diff and benchmarks
    find = next(step for step in steps if step.get("name") == "Find the changed agents")
    assert "no agent changes" in find["run"]
    maintained = next(step for step in steps if "agent_gate.py" in step.get("run", ""))
    assert 'case "$dir" in agents/*)' in maintained["run"]  # only the bundled agents' folders
    # No step reads who made the change or owns the repository: nothing is decided by person.
    for unwanted in ("github.actor", "repository_owner", "user.login"):
        assert unwanted not in json.dumps(steps), unwanted


def test_the_agent_workflow_finds_a_manifest_by_its_name() -> None:
    """A folder with no manifest is "removed", and nothing of it is checked: so the workflow
    looks for the manifest by its name, `agent.yaml`. Looking for another name, it took the
    bundled agent for a removed one and skipped its validation, tests and evaluation gate."""
    workflow = _workflow(ROOT / ".github" / "workflows" / "agents.yml")
    steps = workflow["jobs"]["agent-check"]["steps"]
    maintained = next(step for step in steps if "agent_gate.py" in step.get("run", ""))
    removed = 'if [ ! -f "$dir/agent.yaml" ]; then'
    assert removed in maintained["run"] and "was removed" in maintained["run"]
    # Its dataset checks run after that, on a folder that has the manifest.
    assert maintained["run"].index(removed) < maintained["run"].index("mendari data check")
    for step in steps:  # no step asks for a manifest by another name
        for name in re.findall(r'-f "\$dir/([^"]+)"', step.get("run", "")):
            assert name == "agent.yaml", name


def test_changed_files_map_to_their_agent(tmp_path: Path) -> None:
    for folder in (
        "agents/inbox",
        "agents/my agent; $(touch x)",
        "agents/group/nested",
        "agents/a/b/c",
    ):
        (tmp_path / folder).mkdir(parents=True)
        (tmp_path / folder / "agent.yaml").write_text("id: x/y\n")
    for agent in ("agents/renamed", "agents/group/renamed/deeper"):
        (tmp_path / agent).mkdir(parents=True)
        (tmp_path / agent / "agent.yaml").write_text("id: x/y\n")
    changed = [
        "agents/renamed/logic/rules.yaml",
        "agents/group/renamed/deeper/data/test.jsonl",
        "agents/inbox/rules/red_flags.yaml",
        "agents/inbox/agent.yaml",
        "agents/my agent; $(touch x)/tests/cases.yaml",
        "agents/group/nested/data/test.jsonl",
        "agents/a/b/c/d/e/deep.yaml",  # deeper than a manifest can be: belongs to agents/a/b/c
        "agents/removed/agent.yaml",  # gone from the tree: reported as its top folder
        "agents/README.md",  # directly in agents/: no agent
        "src/mendari/cli.py",
    ]
    assert _changed_agents().agent_dirs(changed, tmp_path) == [
        "agents/a/b/c",
        "agents/group/nested",
        "agents/group/renamed/deeper",
        "agents/inbox",
        "agents/my agent; $(touch x)",
        "agents/removed",
        "agents/renamed",
    ]


def test_ci_pulls_docker_hub_s_images_from_a_public_cache_first() -> None:
    """One change's CI pulls more often than one Docker Hub account may: a job that needs an
    image asks the cache first. The image's digest decides what Docker accepts, from either."""
    mirror = "bash scripts/ci_docker_mirror.sh"
    pulls = re.compile(r"docker build |docker compose .*(?:build|up)|\b(?:postgres:\d|edoburu/)")
    covered = set()
    for path in WORKFLOWS:
        if path.name == "release.yml":
            continue  # a release's few pulls, on the settings its evidence was made with
        for name, job in _workflow(path)["jobs"].items():
            steps = job.get("steps", [])
            first = [
                at
                for at, step in enumerate(steps)
                if pulls.search(step.get("run", ""))
                or step.get("uses", "").startswith(("docker/login-action@", "docker/setup-buildx"))
            ]
            if not first:
                continue
            (at,) = [i for i, step in enumerate(steps) if step.get("run") == mirror]
            assert at < first[0], (path.name, name)
            assert not {"if", "continue-on-error"} & set(steps[at]), (path.name, name)
            covered.add(f"{path.name} {name}")
    assert {"ci.yml test-run", "ci.yml log-verifiers", "ci.yml image-sbom"} <= covered
    assert {"load.yml load", "previous-suite.yml expanded", "conformance.yml smart-client"} <= (
        covered
    )
    # BuildKit's own builder pulls by itself, without the daemon's settings.
    sbom = _workflow(ROOT / ".github" / "workflows" / "ci.yml")["jobs"]["image-sbom"]
    builder = _named(sbom, "docker/setup-buildx-action@")["with"]["buildkitd-config-inline"]
    assert builder == '[registry."docker.io"]\n  mirrors = ["mirror.gcr.io"]\n'
    script = (ROOT / "scripts" / "ci_docker_mirror.sh").read_text()
    assert re.findall(r'"registry-mirrors" = (\[.*?\])', script) == ['["https://mirror.gcr.io"]']
