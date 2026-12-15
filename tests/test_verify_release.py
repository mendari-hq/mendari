# SPDX-License-Identifier: Apache-2.0
"""What a release published, checked with no sign-in (scripts/verify_release.py; the release
workflow's last job, and what a person runs for any release).

No test here reaches the network. PyPI and the registry answer as they really did for 0.2.0
(`tests/fixtures/release`, recorded on 2026-11-28), and `cosign`, `docker` and `pip` are stood in
for by `World`, which answers as they do: what `cosign` prints for a signed image and for signed
provenance is written after its real output (cosign 3.1.6, on public images that carry them), and
what it prints when it fails is its own words (`cosign.json`, recorded on 2026-11-29). 0.2.0
itself was published before images were signed, so the signed release these tests check is made
from the same answers, under another version."""

from __future__ import annotations

import base64
import hashlib
import http.server
import importlib.util
import json
import sys
import threading
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures" / "release"
RECORDED = "0.2.0"
# The digests the registry served for v0.2.0 and v0.2.0-sources: each file's own sha256.
INDEX = "sha256:8e6168d9d982fc367f549dbf549fabd50a5356eb1a214ce1f0b84aca00fb403d"
SOURCES_INDEX = "sha256:259af7978fb8de18b5bddc1ef784538493356238bee0393f9ef578502a9717a8"
IMAGE = "ghcr.io/mendari-hq/mendari-engine"
ISSUER = "https://token.actions.githubusercontent.com"
# What cosign 3.1.6 wrote when it failed: its verdicts, and what stopped it short of one.
COSIGN = json.loads((FIXTURES / "cosign.json").read_text())


def _script() -> Any:
    path = ROOT / "scripts" / "verify_release.py"
    spec = importlib.util.spec_from_file_location("verify_release", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


verify = _script()


def _sha256(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _digest(content: bytes) -> str:
    return f"sha256:{_sha256(content)}"


def _encoded(document: Any) -> str:
    return base64.b64encode(json.dumps(document).encode()).decode()


def _options(argv: Sequence[str]) -> tuple[dict[str, str], list[str]]:
    """A command line's `--name value` pairs, and what is left."""
    named, rest, words = {}, [], iter(argv)
    for word in words:
        if word.startswith("--"):
            named[word] = next(words)
        else:
            rest.append(word)
    return named, rest


class World:
    """PyPI, the registry and this machine's tools, for one release. They answer as recorded
    for 0.2.0; for another version the same answers carry that version's names. A test changes
    one thing and sees which check fails."""

    def __init__(self, version: str = RECORDED, *, signed: bool = False) -> None:
        self.version = version
        self.wheel = f"mendari-{version}-py3-none-any.whl"
        self.sdist = f"mendari-{version}.tar.gz"
        # The files PyPI serves: stand-ins, since the recorded ones are 2 MB each. Every digest
        # in the recorded answers is replaced by the stand-in's, and nothing else is.
        self.files = {self.wheel: f"the wheel of {version}".encode(), self.sdist: b"the sdist"}
        recorded = json.loads((FIXTURES / "pypi.json").read_text())
        real = {entry["packagetype"]: entry["digests"]["sha256"] for entry in recorded["urls"]}
        self._real = {self.wheel: real["bdist_wheel"], self.sdist: real["sdist"]}
        self.listing = json.loads(self._as_this_release((FIXTURES / "pypi.json").read_text()))
        self.provenance: dict[str, Any] = {}
        for name, kind in ((self.wheel, "wheel"), (self.sdist, "sdist")):
            document = json.loads((FIXTURES / f"provenance-{kind}.json").read_text())
            for bundle in document["attestation_bundles"]:
                for attestation in bundle["attestations"]:
                    said = base64.b64decode(attestation["envelope"]["statement"]).decode()
                    attestation["envelope"]["statement"] = base64.b64encode(
                        self._as_this_release(said).encode()
                    ).decode()
            self.provenance[name] = document
        # The registry: each tag and digest with the bytes it serves.
        self.manifests = {
            f"v{version}": (FIXTURES / "index.json").read_bytes(),
            f"v{version}-sources": (FIXTURES / "index-sources.json").read_bytes(),
        }
        for architecture in ("amd64", "arm64"):
            served = (FIXTURES / f"attestation-{architecture}.json").read_bytes()
            self.manifests[_digest(served)] = served
        self.token_status = 200
        if signed:
            for digest in (INDEX, SOURCES_INDEX):
                self.attach(digest, verify.SIGNATURE, listed_with_its_kind=False)
                self.attach(digest, verify.PROVENANCE, listed_with_its_kind=True)
        # The tools. What cosign accepts: this repository's release workflow at this tag.
        self.identity = f"https://github.com/mendari-hq/mendari/.github/workflows/release.yml@refs/tags/v{version}"
        self.workflow = {
            "ref": f"refs/tags/v{version}",
            "repository": "https://github.com/mendari-hq/mendari",
            "path": ".github/workflows/release.yml",
        }
        self.commit = "3a0dee0b37da5045cfdd44f893112ee006742978"
        self.signature_kind = verify.SIGNATURE
        self.attests_to: str | None = None  # the digest the provenance names; its own, unless set
        self.refused: set[str] = set()  # cosign commands that find nothing valid
        # For a cosign command: the failures it answers with first, one each time it is run.
        self.failing: dict[str, list[Any]] = {}
        self.installed: str | None = None  # the sha256 pip reports having installed
        self.pip_fails = False
        self.reports = f"mendari {version}"
        self.agent_test_fails = False
        self.image_reports = f"mendari {version}"
        self.pull_fails = False
        self.not_served = 0  # how many more times PyPI answers that it has no such release
        self.in_docker: set[str] = set()
        self.requests: list[tuple[str, dict[str, str]]] = []
        self.commands: list[tuple[list[str], dict[str, str] | None]] = []
        self.slept: list[float] = []
        self.said: list[str] = []

    def _as_this_release(self, text: str) -> str:
        for name, real in self._real.items():
            text = text.replace(real, _sha256(self.files[name]))
        return text.replace(RECORDED, self.version)

    def attach(self, digest: str, kind: str, *, listed_with_its_kind: bool) -> None:
        """A signed statement of `kind` beside `digest`, as the registry holds one: a manifest
        that names what it is about, listed under the tag `sha256-<digest>`. cosign lists its
        signature without saying its kind there; GitHub's action lists the provenance with it."""
        annotations = {
            "dev.sigstore.bundle.content": "dsse-envelope",
            "dev.sigstore.bundle.predicateType": kind,
        }
        attached = json.dumps(
            {
                "schemaVersion": 2,
                "mediaType": "application/vnd.oci.image.manifest.v1+json",
                "artifactType": verify.BUNDLE,
                "config": {"mediaType": "application/vnd.oci.empty.v1+json", "size": 2},
                "layers": [{"mediaType": verify.BUNDLE, "size": 10778}],
                "annotations": annotations,
                "subject": {"mediaType": verify.INDEX_TYPES[0], "digest": digest},
            }
        ).encode()
        self.manifests[_digest(attached)] = attached
        tag = digest.replace(":", "-")
        listed = json.loads(self.manifests.get(tag, b'{"schemaVersion": 2, "manifests": []}'))
        listed["mediaType"] = verify.INDEX_TYPES[0]
        entry = {
            "mediaType": "application/vnd.oci.image.manifest.v1+json",
            "digest": _digest(attached),
            "size": len(attached),
            "artifactType": verify.BUNDLE,
        }
        listed["manifests"].append(
            {**entry, "annotations": annotations} if listed_with_its_kind else entry
        )
        self.manifests[tag] = json.dumps(listed).encode()

    # -- the network ---------------------------------------------------------------------------

    def fetch(self, url: str, headers: Mapping[str, str]) -> Any:
        self.requests.append((url, dict(headers)))
        if url == f"https://pypi.org/pypi/mendari/{self.version}/json":
            if self.not_served:
                self.not_served -= 1
                return self._answer(404, b'{"message": "Not Found"}')
            return self._answer(200, json.dumps(self.listing).encode())
        if url.startswith("https://files.pythonhosted.org/"):
            return self._answer(200, self.files[url.rsplit("/", 1)[1]])
        if url.startswith(f"https://pypi.org/integrity/mendari/{self.version}/"):
            name = url.split("/")[-2]
            assert headers["Accept"] == "application/vnd.pypi.integrity.v1+json"
            return self._answer(200, json.dumps(self.provenance[name]).encode())
        if url == "https://ghcr.io/token?scope=repository:mendari-hq/mendari-engine:pull":
            assert "Authorization" not in headers  # asked for as anyone asks
            return self._answer(self.token_status, b'{"token": "given-to-anyone"}')
        registry = "https://ghcr.io/v2/mendari-hq/mendari-engine/"
        assert url.startswith(registry), url
        assert headers["Authorization"] == "Bearer given-to-anyone"
        kind, _, reference = url.removeprefix(registry).partition("/")
        if kind == "manifests" and reference in self.manifests:
            served = self.manifests[reference]
            return self._answer(200, served, {"docker-content-digest": _digest(served)})
        # GitHub's registry has no referrers API: it answers this for it, and for what it lacks.
        return self._answer(404, b'{"errors":[{"code":"MANIFEST_UNKNOWN"}]}')

    @staticmethod
    def _answer(status: int, body: bytes, headers: Mapping[str, str] | None = None) -> Any:
        return verify.Answer(status, dict(headers or {}), body)

    # -- the tools -----------------------------------------------------------------------------

    def run(
        self, argv: Sequence[str], env: Mapping[str, str] | None = None, cwd: Path | None = None
    ) -> Any:
        self.commands.append((list(argv), None if env is None else dict(env)))
        tool = Path(argv[0]).name
        if list(argv[1:3]) == ["-m", "venv"]:
            (Path(argv[3]) / "bin").mkdir(parents=True)
            return verify.Ran(0, "", "")
        if tool == "python":
            return self._pip(argv)
        if tool == "mendari":
            assert cwd is not None and not list(cwd.iterdir())  # an empty folder
            assert env is not None and not [name for name in env if name.startswith("MENDARI_")]
            if list(argv[1:]) == ["--version"]:
                return verify.Ran(0, self.reports + "\n", "")
            assert list(argv[1:]) == ["test", "mendari/portal-message-agent"]
            return verify.Ran(1 if self.agent_test_fails else 0, "", "2 of 9 behaviour tests fail")
        if tool == "cosign":
            return self._cosign(argv, env)
        assert tool == "docker", argv
        return self._docker(argv, env)

    def _pip(self, argv: Sequence[str]) -> Any:
        words = list(argv)
        assert words[-1] == f"mendari=={self.version}" and "--isolated" in words
        assert words[words.index("--index-url") + 1] == "https://pypi.org/simple/"
        if self.pip_fails:
            said = f"ERROR: No matching distribution found for mendari=={self.version}"
            return verify.Ran(1, "", said)
        installed = self.installed or _sha256(self.files[self.wheel])
        report = {
            "install": [
                {"metadata": {"name": "pydantic"}, "download_info": {"url": "https://x/p.whl"}},
                {
                    "metadata": {"name": "mendari", "version": self.version},
                    "download_info": {"archive_info": {"hashes": {"sha256": installed}}},
                },
            ]
        }
        Path(words[words.index("--report") + 1]).write_text(json.dumps(report))
        return verify.Ran(0, "", "")

    def _cosign(self, argv: Sequence[str], env: Mapping[str, str] | None) -> Any:
        command = argv[1]
        named, rest = _options(argv[2:])
        (target,) = rest
        if self.failing.get(command):
            return self.failing[command].pop(0)
        if command in self.refused:
            return verify.Ran(1, "", "Error: no matching signatures exist\n")
        if named["--certificate-identity"] != self.identity:
            said = (
                "Error: no matching attestations: failed to verify certificate identity: no "
                f'matching CertificateIdentity found, last error: expected SAN value "'
                f'{named["--certificate-identity"]}", got "{self.identity}"\n'
            )
            return verify.Ran(1, "", said)
        assert named["--certificate-oidc-issuer"] == ISSUER
        if command == "verify-blob-attestation":
            assert named["--type"] == "https://docs.pypi.org/attestations/publish/v1"
            bundle = json.loads(Path(named["--bundle"]).read_text())
            assert bundle["mediaType"] == verify.BUNDLE and Path(target).is_file()
            return verify.Ran(0, "", "Verified OK\n")
        # An image: named by its digest, and reached with a Docker configuration that holds
        # nothing.
        name, _, digest = target.partition("@")
        assert name == IMAGE and digest.startswith("sha256:") and ":v" not in target
        assert env is not None and not list(Path(env["DOCKER_CONFIG"]).iterdir())
        if command == "verify":
            claim = {
                "critical": {
                    "identity": {"docker-reference": target},
                    "image": {"docker-manifest-digest": digest},
                    "type": self.signature_kind,
                },
                "optional": {},
            }
            return verify.Ran(0, json.dumps([claim]) + "\n", "Verification for " + target)
        assert command == "verify-attestation" and named["--type"] == "slsaprovenance1"
        named_digest = (self.attests_to or digest).removeprefix("sha256:")
        attested = {
            "_type": "https://in-toto.io/Statement/v1",
            "subject": [{"name": IMAGE, "digest": {"sha256": named_digest}}],
            "predicateType": "https://slsa.dev/provenance/v1",
            "predicate": {
                "buildDefinition": {
                    "buildType": "https://actions.github.io/buildtypes/workflow/v1",
                    "externalParameters": {"workflow": self.workflow},
                    "internalParameters": {
                        "github": {
                            "event_name": "workflow_dispatch",
                            "runner_environment": "github-hosted",
                        }
                    },
                    "resolvedDependencies": [
                        {
                            "uri": "git+https://github.com/mendari-hq/mendari@"
                            + self.workflow["ref"],
                            "digest": {"gitCommit": self.commit},
                        }
                    ],
                },
                "runDetails": {
                    "builder": {"id": self.identity},
                    "metadata": {
                        "invocationId": "https://github.com/mendari-hq/mendari/actions/runs/1/attempts/1"
                    },
                },
            },
        }
        envelope = {
            "payload": _encoded(attested),
            "payloadType": "application/vnd.in-toto+json",
            "signatures": [{"keyid": "", "sig": "MEUCIQ"}],
        }
        return verify.Ran(0, json.dumps(envelope) + "\n", "Verification for " + target)

    def _docker(self, argv: Sequence[str], env: Mapping[str, str] | None) -> Any:
        words = list(argv[1:])
        if words[:2] == ["context", "inspect"]:
            assert env is None  # asked as this machine's own Docker is set up
            return verify.Ran(0, "unix:///var/run/its-own.sock\n", "")
        assert env is not None and not list(Path(env["DOCKER_CONFIG"]).iterdir())
        assert env["DOCKER_HOST"] == "unix:///var/run/its-own.sock"
        pinned = next(word for word in words if word.startswith(f"{IMAGE}@sha256:"))
        if words == ["image", "inspect", pinned]:
            return verify.Ran(0 if pinned in self.in_docker else 1, "", "No such image")
        if words == ["pull", "--quiet", pinned]:
            if self.pull_fails:
                return verify.Ran(1, "", "Error response from daemon: unauthorized")
            self.in_docker.add(pinned)
            return verify.Ran(0, pinned + "\n", "")
        if words == ["image", "inspect", "--format", "{{.Os}}/{{.Architecture}}", pinned]:
            return verify.Ran(0, "linux/amd64\n", "")
        if words == ["run", "--rm", pinned, "mendari", "--version"]:
            return verify.Ran(0, self.image_reports + "\n", "")
        assert words == ["image", "rm", pinned], words
        self.in_docker.discard(pinned)
        return verify.Ran(0, "", "")

    # -- the check -----------------------------------------------------------------------------

    def verifier(self, tmp_path: Path, **given: Any) -> Any:
        work = tmp_path / "work"
        work.mkdir(exist_ok=True)
        tools = {"fetch": self.fetch, "run": self.run, "sleep": self.slept.append}
        return verify.Verifier(
            version=self.version, work=work, say=self.said.append, **{**tools, **given}
        )

    def checked(self, tmp_path: Path, **given: Any) -> int:
        code: int = self.verifier(tmp_path, **given).verify()
        return code

    def lines(self, state: str) -> list[str]:
        return [line.split(None, 1)[1] for line in self.said if line.startswith(f"  {state}")]


# -- the recorded release --------------------------------------------------------------------------


def test_the_recordings_are_what_the_registry_served() -> None:
    """A manifest's digest is the sha256 of its bytes, so a recording that was edited, or saved
    with a newline, would stand for another image."""
    assert _digest((FIXTURES / "index.json").read_bytes()) == INDEX
    assert _digest((FIXTURES / "index-sources.json").read_bytes()) == SOURCES_INDEX
    index = json.loads((FIXTURES / "index.json").read_text())
    beside = {m["digest"] for m in index["manifests"] if m["platform"]["os"] == "unknown"}
    assert beside == {
        _digest((FIXTURES / f"attestation-{architecture}.json").read_bytes())
        for architecture in ("amd64", "arm64")
    }


def test_the_recorded_release_passes_and_its_images_are_reported_unsigned(tmp_path: Path) -> None:
    world = World()
    assert world.checked(tmp_path) == 0
    wheel, sdist = _sha256(world.files[world.wheel]), _sha256(world.files[world.sdist])
    signer = "release.yml at refs/tags/v0.2.0"
    assert world.said == [
        "mendari 0.2.0, checked with no sign-in",
        "PyPI: https://pypi.org/project/mendari/0.2.0/",
        f"  ok        mendari-0.2.0-py3-none-any.whl  sha256:{wheel}  as PyPI lists it",
        f"  ok        mendari-0.2.0.tar.gz  sha256:{sdist}  as PyPI lists it",
        "  ok        mendari-0.2.0-py3-none-any.whl  provenance: published by mendari-hq/mendari, "
        f"release.yml, environment pypi; signed for {signer}",
        "  ok        mendari-0.2.0.tar.gz  provenance: published by mendari-hq/mendari, "
        f"release.yml, environment pypi; signed for {signer}",
        "  ok        a clean install from PyPI is that wheel; it reports 0.2.0 and passes "
        "`mendari test mendari/portal-message-agent`",
        f"{IMAGE}:v0.2.0",
        f"  ok        index {INDEX}, read with no sign-in: linux/amd64 and linux/arm64",
        "  ok        an SBOM (SPDX) beside each image, inside the index: linux/amd64 and "
        "linux/arm64",
        f"  unsigned  no signature on {INDEX}",
        f"  unsigned  no signed provenance on {INDEX}",
        "  ok        pulled with no sign-in (linux/amd64); the image reports 0.2.0",
        f"{IMAGE}:v0.2.0-sources",
        f"  ok        index {SOURCES_INDEX}, read with no sign-in: linux/amd64 and linux/arm64",
        f"  unsigned  no signature on {SOURCES_INDEX}",
        f"  unsigned  no signed provenance on {SOURCES_INDEX}",
        "0.2.0 is what was released: 9 checks passed; 4 unsigned, as every release up to 0.2.1 "
        "(--require-signatures fails on them)",
    ]
    assert world.slept == []  # nothing was missing, so nothing was asked for twice


def test_nothing_is_reached_with_a_credential(tmp_path: Path) -> None:
    """PyPI is asked with no token, the registry with the one it gives anyone, and every
    command that reaches a registry gets a Docker configuration that holds nothing, whatever
    this machine is signed in to."""
    world = World("0.3.0", signed=True)
    assert world.checked(tmp_path) == 0
    hosts = {url.split("/")[2] for url, _ in world.requests}
    assert hosts == {"pypi.org", "files.pythonhosted.org", "ghcr.io"}
    for url, headers in world.requests:
        if url.startswith("https://ghcr.io/v2/"):
            assert headers["Authorization"] == "Bearer given-to-anyone"
        else:
            assert "Authorization" not in headers, url
    reaching = [
        (argv, env)
        for argv, env in world.commands
        if argv[0] == "docker"
        or argv[:2] in (["cosign", "verify"], ["cosign", "verify-attestation"])
    ]
    assert len(reaching) >= 9
    for argv, env in reaching:
        if argv[:3] == ["docker", "context", "inspect"]:
            continue  # asks this machine where its Docker is, and reaches nothing
        assert env is not None and list(Path(env["DOCKER_CONFIG"]).iterdir()) == [], argv


def test_requiring_signatures_fails_a_release_from_before_images_were_signed(
    tmp_path: Path,
) -> None:
    world = World()
    assert world.checked(tmp_path, require_signatures=True) == 1
    assert world.lines("FAILED") == [
        f"no signature on {INDEX}",
        f"no signed provenance on {INDEX}",
        f"no signature on {SOURCES_INDEX}",
        f"no signed provenance on {SOURCES_INDEX}",
    ]
    assert world.lines("unsigned") == []
    assert world.said[-1] == "0.2.0 FAILED 4 checks; 9 checks passed"


@pytest.mark.parametrize("version", ["0.2.2", "0.3.0", "1.0.0"])
def test_a_release_after_0_2_1_must_be_signed_without_being_asked(
    tmp_path: Path, version: str
) -> None:
    """Only the releases made before signing are let through unsigned. A later one whose
    signature is gone, or was never made, fails by itself."""
    assert verify.UNSIGNED_UNTIL == "0.2.1"
    world = World(version)
    assert world.checked(tmp_path) == 1
    assert len(world.lines("FAILED")) == 4 and not world.lines("unsigned")


@pytest.mark.parametrize("version", ["0.1.0", "0.1.2", "0.2.0", "0.2.1"])
def test_the_releases_up_to_0_2_1_are_the_unsigned_ones(tmp_path: Path, version: str) -> None:
    world = World(version)
    assert world.checked(tmp_path) == 0 and len(world.lines("unsigned")) == 4


# -- a signed release ------------------------------------------------------------------------------


def test_a_signed_release_passes_by_the_workflow_the_tag_and_the_digest(tmp_path: Path) -> None:
    world = World("0.3.0", signed=True)
    assert world.checked(tmp_path) == 0
    signer = "release.yml at refs/tags/v0.3.0"
    run = "https://github.com/mendari-hq/mendari/actions/runs/1/attempts/1"
    assert world.lines("ok")[7:9] == [
        f"signed for {signer} (Sigstore, a certificate issued for a GitHub Actions token)",
        f"signed provenance: {signer}, commit 3a0dee0b37da5045cfdd44f893112ee006742978, run {run}",
    ]
    assert world.said[-1] == "0.3.0 is what was released: 13 checks passed"
    assert not world.lines("unsigned") and not world.lines("FAILED")
    # cosign was asked about each image by its digest, for this workflow at this tag alone.
    asked = [
        argv for argv, _ in world.commands if argv[0] == "cosign" and "verify-blob" not in argv[1]
    ]
    assert [(argv[1], argv[-1]) for argv in asked] == [
        ("verify", f"{IMAGE}@{INDEX}"),
        ("verify-attestation", f"{IMAGE}@{INDEX}"),
        ("verify", f"{IMAGE}@{SOURCES_INDEX}"),
        ("verify-attestation", f"{IMAGE}@{SOURCES_INDEX}"),
    ]
    for argv in asked:
        named, _ = _options(argv[2:])
        assert named["--certificate-identity"] == (
            "https://github.com/mendari-hq/mendari/.github/workflows/release.yml@refs/tags/v0.3.0"
        )
        assert named["--certificate-oidc-issuer"] == ISSUER


@pytest.mark.parametrize(
    "signer",
    [
        "https://github.com/mendari-hq/mendari/.github/workflows/release.yml@refs/tags/v0.2.0",
        "https://github.com/mendari-hq/mendari/.github/workflows/release.yml@refs/heads/main",
        "https://github.com/mendari-hq/mendari/.github/workflows/ci.yml@refs/tags/v0.3.0",
        "https://github.com/someone-else/mendari/.github/workflows/release.yml@refs/tags/v0.3.0",
    ],
)
def test_a_signature_by_another_workflow_tag_or_repository_fails(
    tmp_path: Path, signer: str
) -> None:
    world = World("0.3.0", signed=True)
    world.identity = signer  # who really signed: cosign is asked for the release's own identity
    assert world.checked(tmp_path) == 1
    failed = world.lines("FAILED")
    assert len(failed) == 6  # both files' provenance, and each image's signature and provenance
    assert failed[2].startswith(
        f"the signature on {INDEX} is not release.yml at refs/tags/v0.3.0's: "
    )
    assert "no matching CertificateIdentity found" in failed[2]
    assert world.slept == []  # a wrong signer is not something to wait for


def test_what_an_older_cosign_takes_for_a_signature_is_refused(tmp_path: Path) -> None:
    """cosign 3.1.5 verifies any signed statement about a digest as its signature (a provenance
    attestation, by the same signer); 3.1.6 does not. Either way the claim must be a signature,
    of this digest."""
    world = World("0.3.0", signed=True)
    world.signature_kind = "https://slsa.dev/provenance/v1"
    assert world.checked(tmp_path) == 1
    assert world.lines("FAILED") == [
        f"what cosign verified is not a signature of {INDEX}",
        f"what cosign verified is not a signature of {SOURCES_INDEX}",
    ]


def test_a_signature_alone_is_not_provenance_nor_provenance_a_signature(tmp_path: Path) -> None:
    world = World("0.3.0")
    world.attach(INDEX, verify.SIGNATURE, listed_with_its_kind=False)
    world.attach(SOURCES_INDEX, verify.PROVENANCE, listed_with_its_kind=True)
    assert world.checked(tmp_path) == 1
    assert world.lines("FAILED") == [
        f"no signed provenance on {INDEX}",
        f"no signature on {SOURCES_INDEX}",
    ]


@pytest.mark.parametrize(
    "change",
    [
        {"ref": "refs/heads/main"},
        {"path": ".github/workflows/ci.yml"},
        {"repository": "https://github.com/someone-else/mendari"},
    ],
)
def test_provenance_must_name_the_release_workflow_at_the_tag(
    tmp_path: Path, change: dict[str, str]
) -> None:
    world = World("0.3.0", signed=True)
    world.workflow = {**world.workflow, **change}
    assert world.checked(tmp_path) == 1
    assert world.lines("FAILED") == [
        f"the provenance on {digest} does not name release.yml at refs/tags/v0.3.0 and this image"
        for digest in (INDEX, SOURCES_INDEX)
    ]


def test_provenance_must_name_the_image_it_is_attached_to(tmp_path: Path) -> None:
    world = World("0.3.0", signed=True)
    world.attests_to = "sha256:" + "0" * 64
    assert world.checked(tmp_path) == 1
    assert len(world.lines("FAILED")) == 2


def test_the_release_commit_is_required_for_both_image_manifests_when_given(tmp_path: Path) -> None:
    expected = "3a0dee0b37da5045cfdd44f893112ee006742978"
    assert World("0.3.0", signed=True).checked(tmp_path, expected_commit=expected) == 0
    different = World("0.3.0", signed=True)
    assert different.checked(tmp_path, expected_commit="0" * 40) == 1
    refused = different.lines("FAILED")
    assert len(refused) == 2 and all("commit" in message for message in refused)
    assert World("0.2.0").checked(tmp_path, expected_commit=expected) == 1


@pytest.mark.parametrize("commit", ["", "v0.5.1", "abcdef1", "0" * 39, "g" * 40])
def test_invalid_expected_commit_fails_before_fetching(commit: str) -> None:
    with pytest.raises(SystemExit) as stopped:
        verify.main(["--version", "0.5.1", "--expected-commit", commit])
    assert stopped.value.code == 2


def test_a_signature_cosign_does_not_verify_fails(tmp_path: Path) -> None:
    world = World("0.3.0", signed=True)
    world.refused = {"verify", "verify-attestation"}
    assert world.checked(tmp_path) == 1
    assert world.lines("FAILED")[0] == (
        f"the signature on {INDEX} is not release.yml at refs/tags/v0.3.0's: "
        "Error: no matching signatures exist"
    )


# -- what cosign said ------------------------------------------------------------------------------


def _recorded(verdict: bool) -> list[Any]:
    return [
        pytest.param(recorded, id=f"{recorded['command']}, {recorded['case']}")
        for recorded in COSIGN
        if recorded["verdict"] is verdict
    ]


def _fails_with(world: World, recorded: Mapping[str, Any], times: int) -> Any:
    """cosign, for the recorded command, failing as it did, the next `times` times it runs."""
    ran = verify.Ran(recorded["exit"], "", recorded["stderr"])
    world.failing[recorded["command"]] = [ran] * times
    return ran


def test_each_verdict_cosign_wrote_is_read_as_one_and_nothing_else_is() -> None:
    """The words the script takes for cosign's verdict are words cosign 3.1.6 wrote when what it
    read did not verify, and none of them is in what it wrote when it did not get that far."""
    for recorded in COSIGN:
        found = [words for words in verify.VERDICTS if words in recorded["stderr"]]
        assert bool(found) is recorded["verdict"], recorded["case"]
    for words in verify.VERDICTS:
        assert any(words in r["stderr"] for r in COSIGN if r["verdict"]), words
    assert {r["command"] for r in COSIGN if not r["verdict"]} == {
        "verify",
        "verify-attestation",
        "verify-blob-attestation",
    }


@pytest.mark.parametrize("recorded", _recorded(verdict=True))
def test_cosign_s_verdict_fails_the_check_at_once(
    tmp_path: Path, recorded: Mapping[str, Any]
) -> None:
    world = World("0.3.0", signed=True)
    ran = _fails_with(world, recorded, times=10)
    assert world.checked(tmp_path, attempts=5) == 1
    assert world.slept == [] and not world.lines("waiting")  # a verdict is not waited for
    signer = "release.yml at refs/tags/v0.3.0"
    wrong = {
        "verify-blob-attestation": [
            f"{name}: its provenance is not signed for {signer}"
            for name in (world.wheel, world.sdist)
        ],
        "verify": [f"the signature on {d} is not {signer}'s" for d in (INDEX, SOURCES_INDEX)],
        "verify-attestation": [
            f"the provenance on {d} is not {signer}'s" for d in (INDEX, SOURCES_INDEX)
        ],
    }[recorded["command"]]
    assert world.lines("FAILED") == [f"{line}: {ran.said}" for line in wrong]


@pytest.mark.parametrize("recorded", _recorded(verdict=False))
def test_cosign_stopped_short_of_a_verdict_is_asked_again_within_the_bound(
    tmp_path: Path, recorded: Mapping[str, Any]
) -> None:
    """A registry or Sigstore's TUF repository that cosign did not reach says nothing about the
    release: the check asks again, and passes once cosign gets through. If it never does, the
    run fails within its one bound, saying cosign did not finish, not that the release is wrong."""
    once = World("0.3.0", signed=True)
    ran = _fails_with(once, recorded, times=1)
    assert once.checked(tmp_path, attempts=3, wait=30) == 0
    about = {
        "verify-blob-attestation": f"the provenance of {once.wheel}",
        "verify": f"the signature on {INDEX}",
        "verify-attestation": f"the provenance on {INDEX}",
    }[recorded["command"]]
    assert once.lines("waiting") == [
        f"{about}: cosign did not finish: {ran.said}; asking again in 30 s"
    ]
    assert once.slept == [30] and not once.lines("FAILED")

    never = World("0.3.0", signed=True)
    _fails_with(never, recorded, times=10)
    assert never.checked(tmp_path, attempts=3, wait=30) == 1
    assert never.slept == [30, 30]
    failed = never.lines("FAILED")
    assert failed[0] == f"{about}: cosign did not finish: {ran.said}"
    assert len(failed) == 2 and f": cosign did not finish: {ran.said}" in failed[1]


# -- the package -----------------------------------------------------------------------------------


def test_the_builds_files_must_be_what_pypi_serves(tmp_path: Path) -> None:
    world = World()
    dist = tmp_path / "dist"
    dist.mkdir()
    for name, content in world.files.items():
        (dist / name).write_bytes(content)
    (dist / ".gitignore").write_text("*")  # uv leaves one beside what it builds
    assert world.checked(tmp_path, dist=dist) == 0
    assert all(
        line.endswith("as PyPI lists it, the build's bytes") for line in world.lines("ok")[:2]
    )

    (dist / world.sdist).write_bytes(b"another sdist")
    again = World()
    assert again.checked(tmp_path, dist=dist) == 1
    built, served = _sha256(b"another sdist"), _sha256(again.files[again.sdist])
    assert again.lines("FAILED") == [
        f"{again.sdist}: the build's sha256 is {built}, PyPI serves {served}"
    ]
    # What rests on the file is not counted a second time, and the wheel still passes.
    assert again.lines("-") == [
        f"{again.sdist}: provenance not checked, since the file did not pass"
    ]


def test_a_folder_that_is_not_this_releases_build_fails(tmp_path: Path) -> None:
    world = World()
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "mendari-0.1.2-py3-none-any.whl").write_bytes(b"an older wheel")
    assert world.checked(tmp_path, dist=dist) == 1
    assert world.lines("FAILED")[0] == (
        f"{dist} holds mendari-0.1.2-py3-none-any.whl: not this release's"
    )


def test_a_file_pypi_does_not_serve_as_listed_fails(tmp_path: Path) -> None:
    world = World()
    world.files[world.wheel] = b"not the wheel PyPI lists"
    listed = world.listing["urls"][0]["digests"]["sha256"]
    assert world.checked(tmp_path) == 1
    assert world.lines("FAILED") == [
        f"{world.wheel}: PyPI lists sha256 {listed} and serves "
        f"{_sha256(b'not the wheel PyPI lists')}"
    ]
    # Nothing was installed: the wheel it would have to be did not pass.
    assert "the clean install was not checked, since the wheel did not pass" in world.lines("-")
    assert not [argv for argv, _ in world.commands if "pip" in argv]


def test_a_yanked_an_extra_or_a_foreign_file_fails(tmp_path: Path) -> None:
    yanked = World()
    yanked.listing["urls"][1]["yanked"] = True
    assert yanked.checked(tmp_path) == 1
    assert yanked.lines("FAILED") == [f"{yanked.sdist} is yanked"]

    extra = World()
    extra.listing["urls"].append({**extra.listing["urls"][0], "filename": "mendari-0.2.0-x.whl"})
    assert extra.checked(tmp_path) == 1
    assert extra.lines("FAILED")[0] == (
        "PyPI lists mendari-0.2.0-py3-none-any.whl, mendari-0.2.0-x.whl, mendari-0.2.0.tar.gz: "
        "not the wheel and the sdist alone"
    )

    elsewhere = World()
    elsewhere.listing["urls"][0]["url"] = "https://files.example.org/mendari-0.2.0-py3-none-any.whl"
    assert elsewhere.checked(tmp_path) == 1
    assert elsewhere.lines("FAILED")[0] == (
        f"{elsewhere.wheel} is served from elsewhere than https://files.pythonhosted.org/"
    )
    assert not [url for url, _ in elsewhere.requests if "example.org" in url]  # and never fetched


@pytest.mark.parametrize(
    "publisher",
    [
        {"repository": "someone-else/mendari"},
        {"workflow": "ci.yml"},
        {"environment": "testpypi"},
        {"environment": None},
        {"kind": "GitLab"},
    ],
)
def test_provenance_from_another_publisher_fails(tmp_path: Path, publisher: dict[str, Any]) -> None:
    world = World()
    for document in world.provenance.values():
        document["attestation_bundles"][0]["publisher"].update(publisher)
    assert world.checked(tmp_path) == 1
    assert world.lines("FAILED") == [
        f"{name}: PyPI's provenance names no publisher mendari-hq/mendari, release.yml, "
        "environment pypi"
        for name in (world.wheel, world.sdist)
    ]


def test_provenance_about_another_file_fails(tmp_path: Path) -> None:
    world = World()
    world.provenance[world.wheel] = world.provenance[world.sdist]  # the sdist's, for the wheel
    assert world.checked(tmp_path) == 1
    assert world.lines("FAILED") == [
        f"{world.wheel}: no attestation of the upload names it with sha256 "
        f"{_sha256(world.files[world.wheel])}"
    ]


def test_provenance_cosign_does_not_verify_fails(tmp_path: Path) -> None:
    world = World()
    world.refused = {"verify-blob-attestation"}
    assert world.checked(tmp_path) == 1
    assert world.lines("FAILED") == [
        f"{name}: its provenance is not signed for release.yml at refs/tags/v0.2.0: "
        "Error: no matching signatures exist"
        for name in (world.wheel, world.sdist)
    ]


def test_the_recorded_attestation_becomes_the_bundle_cosign_reads() -> None:
    """PyPI serves each attestation in its own shape (PEP 740). cosign reads a Sigstore bundle:
    the same certificate, log entry, statement and signature, under other names. With the real
    file, cosign 3.1.6 verifies the bundle this makes from the recording."""
    document = json.loads((FIXTURES / "provenance-wheel.json").read_text())
    (recorded,) = document["attestation_bundles"]
    assert recorded["publisher"] == {
        "environment": "pypi",
        "kind": "GitHub",
        "repository": "mendari-hq/mendari",
        "workflow": "release.yml",
    }
    (attestation,) = recorded["attestations"]
    bundle = verify.sigstore_bundle(attestation)
    assert bundle["mediaType"] == "application/vnd.dev.sigstore.bundle.v0.3+json"
    material = bundle["verificationMaterial"]
    assert material["certificate"] == {
        "rawBytes": attestation["verification_material"]["certificate"]
    }
    (entry,) = material["tlogEntries"]
    assert entry["kindVersion"] == {"kind": "dsse", "version": "0.0.1"}
    envelope = bundle["dsseEnvelope"]
    assert envelope["payloadType"] == "application/vnd.in-toto+json"
    assert envelope["signatures"] == [{"sig": attestation["envelope"]["signature"]}]
    assert verify.statement(envelope["payload"]) == {
        "_type": "https://in-toto.io/Statement/v1",
        "subject": [
            {
                "name": "mendari-0.2.0-py3-none-any.whl",
                "digest": {
                    "sha256": "94fd097f251716df5f3369ef821e0e3d6835500735ef660afb76ae996d6ebd72"
                },
            }
        ],
        "predicateType": "https://docs.pypi.org/attestations/publish/v1",
        "predicate": None,
    }


def test_the_install_must_be_the_wheel_report_the_version_and_pass_the_agents_tests(
    tmp_path: Path,
) -> None:
    other = World()
    other.installed = "0" * 64
    assert other.checked(tmp_path) == 1
    assert other.lines("FAILED") == [f"pip installed sha256 {'0' * 64}, not {other.wheel}"]

    older = World()
    older.reports = "mendari 0.1.2"
    assert older.checked(tmp_path) == 1
    assert older.lines("FAILED") == ["the installed mendari reports 'mendari 0.1.2'"]

    failing = World()
    failing.agent_test_fails = True
    assert failing.checked(tmp_path) == 1
    assert failing.lines("FAILED") == [
        "`mendari test mendari/portal-message-agent` fails on the installed release: "
        "2 of 9 behaviour tests fail"
    ]


def test_the_install_takes_nothing_from_this_machine(tmp_path: Path) -> None:
    """pip is given PyPI's own index and told to ignore this machine's settings, in an
    environment made for the check; the installed command runs in an empty folder with none of
    this machine's Mendari settings (World refuses otherwise)."""
    world = World()
    assert world.checked(tmp_path) == 0
    (made,) = [argv for argv, _ in world.commands if argv[1:3] == ["-m", "venv"]]
    assert made[0] == sys.executable and Path(made[3]).parent == tmp_path / "work"
    (pip,) = [argv for argv, _ in world.commands if "pip" in argv]
    assert Path(pip[0]).parent == Path(made[3]) / "bin"
    assert pip[1:] == [
        *("-m", "pip", "install", "--isolated", "--quiet", "--no-cache-dir"),
        "--disable-pip-version-check",
        *("--index-url", "https://pypi.org/simple/"),
        *("--report", str(tmp_path / "work" / "installed.json")),
        "mendari==0.2.0",
    ]


# -- the images ------------------------------------------------------------------------------------


def test_an_image_for_one_architecture_fails(tmp_path: Path) -> None:
    world = World()
    index = json.loads(world.manifests["v0.2.0"])
    index["manifests"] = [m for m in index["manifests"] if m["platform"]["architecture"] != "arm64"]
    world.manifests["v0.2.0"] = json.dumps(index).encode()
    assert world.checked(tmp_path) == 1
    assert world.lines("FAILED") == ["v0.2.0 holds linux/amd64: not both architectures"]
    assert world.lines("-") == [
        "the SBOM was not checked, since the index did not pass",
        "the signature was not checked, since the index did not pass",
        "the provenance was not checked, since the index did not pass",
        "the pull was not checked, since the index did not pass",
    ]
    assert not [argv for argv, _ in world.commands if argv[0] == "docker"]


def test_a_tag_that_names_one_image_and_no_index_fails(tmp_path: Path) -> None:
    world = World()
    world.manifests["v0.2.0"] = (FIXTURES / "attestation-amd64.json").read_bytes()
    assert world.checked(tmp_path) == 1
    assert world.lines("FAILED") == ["v0.2.0 is one image, not an index of both architectures"]


def test_an_image_without_its_sbom_fails(tmp_path: Path) -> None:
    world = World()
    arm64 = _digest((FIXTURES / "attestation-arm64.json").read_bytes())
    attestation = json.loads(world.manifests[arm64])
    attestation["layers"] = [
        layer
        for layer in attestation["layers"]
        if layer["annotations"]["in-toto.io/predicate-type"] != "https://spdx.dev/Document"
    ]
    assert len(attestation["layers"]) == 1  # BuildKit's own provenance is still there
    without = json.dumps(attestation).encode()
    index = world.manifests["v0.2.0"].replace(arm64.encode(), _digest(without).encode())
    world.manifests = {**world.manifests, "v0.2.0": index, _digest(without): without}
    assert world.checked(tmp_path) == 1
    assert world.lines("FAILED") == ["no SBOM beside the linux/arm64 image"]


def test_an_image_that_is_not_public_fails_and_is_not_waited_for(tmp_path: Path) -> None:
    """A new image starts private on GitHub: the registry then refuses anyone a token."""
    world = World()
    world.token_status = 403
    assert world.checked(tmp_path, attempts=5) == 1
    assert (
        world.lines("FAILED") == [f"{IMAGE} is not read with no sign-in: is the image public?"] * 2
    )
    assert world.slept == []


def test_the_registry_must_serve_the_digest_it_names(tmp_path: Path) -> None:
    world = World()
    amd64 = _digest((FIXTURES / "attestation-amd64.json").read_bytes())
    world.manifests[amd64] = b'{"schemaVersion": 2, "layers": []}'  # other bytes under that name
    assert world.checked(tmp_path) == 1
    assert world.lines("FAILED") == [
        f"ghcr.io served {_digest(world.manifests[amd64])} for {amd64}"
    ]


def test_the_image_must_be_pulled_with_no_sign_in_and_report_the_version(tmp_path: Path) -> None:
    refused = World()
    refused.pull_fails = True
    assert refused.checked(tmp_path) == 1
    assert refused.lines("FAILED") == [
        f"docker pull, with no sign-in, did not get {IMAGE}@{INDEX}: "
        "Error response from daemon: unauthorized"
    ]

    older = World()
    older.image_reports = "mendari 0.1.2"
    assert older.checked(tmp_path) == 1
    assert older.lines("FAILED") == ["the image reports 'mendari 0.1.2'"]


def test_an_image_the_check_pulled_is_removed_and_one_already_there_is_kept(
    tmp_path: Path,
) -> None:
    world = World()
    assert world.checked(tmp_path) == 0
    assert world.in_docker == set()
    kept = World()
    kept.in_docker.add(f"{IMAGE}@{INDEX}")
    assert kept.checked(tmp_path) == 0
    assert kept.in_docker == {f"{IMAGE}@{INDEX}"}
    assert not [argv for argv, _ in kept.commands if argv[:3] == ["docker", "image", "rm"]]


# -- waiting, skipping, and what it cannot use -----------------------------------------------------


def test_what_is_not_served_yet_is_asked_for_again(tmp_path: Path) -> None:
    world = World()
    world.not_served = 2
    assert world.checked(tmp_path, attempts=4, wait=30) == 0
    assert world.slept == [30, 30]
    assert world.lines("waiting") == ["PyPI lists no mendari 0.2.0; asking again in 30 s"] * 2
    assert world.said[-1].startswith("0.2.0 is what was released: 9 checks passed")


def test_the_whole_run_waits_within_one_bound_whatever_is_missing(tmp_path: Path) -> None:
    """A release that never shows is not waited for once per check: `attempts` bounds the waits
    of the whole run."""
    world = World("0.3.0")  # nothing of it is signed, and PyPI never lists it
    world.not_served = 10**6
    assert world.checked(tmp_path, attempts=4, wait=30) == 1
    assert world.slept == [30, 30, 30]
    assert len(world.lines("FAILED")) == 6

    once = World()
    once.not_served = 1
    assert once.checked(tmp_path) == 1  # by default nothing is asked for twice
    assert once.slept == []


def test_a_wrong_answer_is_not_waited_for(tmp_path: Path) -> None:
    world = World()
    world.files[world.wheel] = b"not the wheel PyPI lists"
    world.image_reports = "mendari 0.1.2"
    assert world.checked(tmp_path, attempts=10) == 1
    assert world.slept == [] and len(world.lines("FAILED")) == 2


def test_a_check_left_out_is_said_and_counted(tmp_path: Path) -> None:
    world = World()
    assert world.checked(tmp_path, skip=frozenset({"install", "pull"})) == 0
    assert world.lines("skipped") == [
        "the clean install from PyPI (it downloads Mendari's dependencies)",
        "the image pull (it needs Docker)",
    ]
    assert world.said[-1].startswith("0.2.0 is what was released: 7 checks passed, 2 skipped; ")
    assert not [argv for argv, _ in world.commands if argv[0] == "docker" or "pip" in argv]


def test_an_answer_of_another_shape_fails_the_check_and_not_the_run(tmp_path: Path) -> None:
    world = World()
    del world.listing["urls"][0]["digests"]
    assert world.checked(tmp_path) == 1
    assert world.lines("FAILED") == ["an answer that is not shaped as expected (KeyError)"]
    assert len(world.lines("ok")) == 6  # the sdist and the images were still checked


@pytest.mark.parametrize(
    ("written", "kind"), [(None, "FileNotFoundError"), ("not JSON", "JSONDecodeError")]
)
def test_a_tool_that_answers_in_another_shape_fails_the_check_and_not_the_run(
    tmp_path: Path, written: str | None, kind: str
) -> None:
    """pip that says it installed, and left no report or one that is not JSON."""
    world = World()

    def pip(argv: Sequence[str], env: Any = None, cwd: Any = None) -> Any:
        ran = world.run(argv, env, cwd)
        if "pip" in argv:
            report = Path(argv[argv.index("--report") + 1])
            report.unlink()
            if written is not None:
                report.write_text(written)
        return ran

    assert world.verifier(tmp_path, run=pip).verify() == 1
    assert world.lines("FAILED") == [f"an answer that is not shaped as expected ({kind})"]
    assert len(world.lines("ok")) == 8  # everything else was still checked


def test_something_attached_that_does_not_say_its_kind_is_no_signature(tmp_path: Path) -> None:
    """A Sigstore bundle beside the image with no kind named, in the list or on itself, is
    neither a signature nor provenance: the image is unsigned, and the check does not stop."""
    world = World("0.3.0", signed=True)
    for digest in (INDEX, SOURCES_INDEX):
        tag = digest.replace(":", "-")
        listed = json.loads(world.manifests[tag])
        for entry in listed["manifests"]:
            entry.pop("annotations", None)
            unnamed = json.loads(world.manifests[entry["digest"]])
            del unnamed["annotations"]
            served = json.dumps(unnamed).encode()
            world.manifests[_digest(served)] = served
            entry["digest"] = _digest(served)
        world.manifests[tag] = json.dumps(listed).encode()
    assert world.checked(tmp_path) == 1
    assert world.lines("FAILED") == [
        f"no signature on {INDEX}",
        f"no signed provenance on {INDEX}",
        f"no signature on {SOURCES_INDEX}",
        f"no signed provenance on {SOURCES_INDEX}",
    ]
    assert not [argv for argv, _ in world.commands if argv[:2] == ["cosign", "verify"]]


@pytest.mark.parametrize(
    "arguments",
    [
        ["--version", "v0.2.0"],
        ["--version", "0.2"],
        ["--version", "0.2.0; rm -rf /"],
        ["--version", "0.2.0", "--repository", "mendari"],
        ["--version", "0.2.0", "--repository", "a/b/../c"],
        ["--version", "0.2.0", "--dist", "no-such-folder"],
        ["--version", "0.2.0", "--attempts", "0"],
        ["--version", "0.2.0", "--skip", "provenance"],
        [],
    ],
)
def test_arguments_it_cannot_use_are_refused_before_anything_is_asked(
    arguments: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def never(*args: Any, **given: Any) -> None:
        raise AssertionError("nothing is fetched or run")

    monkeypatch.setattr(verify.Verifier, "verify", never)
    with pytest.raises(SystemExit) as refused:
        verify.main(arguments)
    assert refused.value.code == 2


def test_the_command_line_is_what_the_verifier_is_given(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[Any] = []

    def given_to(verifier: Any) -> int:
        seen.append(verifier)
        return 0

    monkeypatch.setattr(verify.Verifier, "verify", given_to)
    assert verify.main(["--version", "0.3.0"]) == 0
    assert (seen[0].version, seen[0].repository, seen[0].dist) == (
        "0.3.0",
        "mendari-hq/mendari",
        None,
    )
    assert (seen[0].require_signatures, seen[0].skip, seen[0].attempts) == (False, frozenset(), 1)
    # As the release workflow calls it.
    asked = (
        f"--version 0.3.0 --repository Mendari-HQ/mendari --dist {tmp_path} --require-signatures"
    )
    expected = "1" * 40
    assert (
        verify.main(
            [
                *asked.split(),
                "--attempts",
                "11",
                "--wait",
                "30",
                "--skip",
                "pull",
                "--expected-commit",
                expected,
            ]
        )
        == 0
    )
    given = seen[1]
    assert given.expected_commit == expected
    assert (given.dist, given.require_signatures, given.attempts, given.wait) == (
        tmp_path,
        True,
        11,
        30,
    )
    assert given.skip == frozenset({"pull"})
    assert given.image("mendari-engine") == IMAGE  # a registry's names are lower case
    assert given.identity == (
        "https://github.com/Mendari-HQ/mendari/.github/workflows/release.yml@refs/tags/v0.3.0"
    )
    assert not given.work.exists()  # what it downloaded and installed is gone with the run


# -- the real fetch and run ------------------------------------------------------------------------


@pytest.fixture
def served() -> Iterator[str]:
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path.startswith("/cut"):
                # An answer that stops short of the length it announced: the connection dropped.
                self.send_response(200 if self.path == "/cut" else 404)
                self.send_header("Content-Length", "100")
                self.end_headers()
                self.wfile.write(b'{"cut": ')
                return
            found = self.path == "/there"
            self.send_response(200 if found else 404)
            self.send_header("Docker-Content-Digest", "sha256:abc")
            self.end_headers()
            self.wfile.write(json.dumps({"agent": self.headers["User-Agent"]}).encode())

        def log_message(self, format: str, *args: Any) -> None:
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()
    server.server_close()


def test_a_status_is_an_answer_and_a_host_not_reached_is_asked_again(served: str) -> None:
    there = verify.fetch(f"{served}/there", {"Accept": "application/json"})
    assert (there.status, there.headers["docker-content-digest"]) == (200, "sha256:abc")
    assert there.json() == {"agent": "mendari-verify-release"}
    missing = verify.fetch(f"{served}/missing", {})
    assert missing.status == 404 and missing.json() == {"agent": "mendari-verify-release"}
    with pytest.raises(verify.Wrong, match="not JSON"):
        verify.Answer(200, {}, b"<html>").json()
    closed = served.rsplit(":", 1)[0] + ":1"
    with pytest.raises(verify.NotYet, match=r"127\.0\.0\.1 was not reached \(URLError\)"):
        verify.fetch(f"{closed}/there", {})


@pytest.mark.parametrize("path", ["/cut", "/cut-missing"])  # a 200, and a 404, each cut short
def test_an_answer_cut_short_is_asked_for_again(served: str, path: str) -> None:
    """A connection that drops mid-answer raises `http.client.IncompleteRead`, which is no
    OSError: it is asked for again, as a host not reached is, and does not end the run."""
    with pytest.raises(
        verify.NotYet, match=r"127\.0\.0\.1 did not answer in full \(IncompleteRead\)"
    ):
        verify.fetch(f"{served}{path}", {})


def test_a_tool_that_is_not_installed_fails_the_check_that_needs_it(tmp_path: Path) -> None:
    said = verify.run([sys.executable, "-c", "import sys; print('out'); sys.exit(3)"])
    assert (said.code, said.out, said.said) == (3, "out\n", "out")
    with pytest.raises(verify.Wrong) as missing:
        verify.run(["cosign-that-is-not-installed", "version"])
    assert str(missing.value) == "cosign-that-is-not-installed is not installed"
    world = World()

    def no_cosign(argv: Sequence[str], env: Any = None, cwd: Any = None) -> Any:
        if argv[0] == "cosign":
            raise verify.Wrong(f"cosign is not installed ({verify.TOOLS['cosign']})")
        return world.run(argv, env, cwd)

    assert world.verifier(tmp_path, run=no_cosign).verify() == 1
    assert (
        world.lines("FAILED")
        == [
            "cosign is not installed (https://docs.sigstore.dev/cosign/system_config/installation/)"
        ]
        * 2
    )


# -- the release workflow --------------------------------------------------------------------------


def test_every_image_the_release_pushes_is_checked() -> None:
    """A second image in the release's matrix is verified only once it is named here too."""
    release = yaml.safe_load((ROOT / ".github" / "workflows" / "release.yml").read_text())
    pushed = release["jobs"]["publish-images"]["strategy"]["matrix"]["name"]
    assert tuple(pushed) == verify.IMAGES
    built = [entry["name"] for entry in release["jobs"]["images"]["strategy"]["matrix"]["include"]]
    assert tuple(built) == verify.IMAGES
    # What the script takes for granted is what the project is.
    assert verify.REPOSITORY == "mendari-hq/mendari" and verify.PACKAGE == "mendari"
    assert verify.WORKFLOW == ".github/workflows/release.yml"
    assert release["jobs"]["publish-pypi"]["environment"] == verify.ENVIRONMENT
