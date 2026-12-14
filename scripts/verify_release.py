# SPDX-License-Identifier: Apache-2.0
"""What a release published, checked as anyone can check it: with no sign-in anywhere. Standard
library only; it runs `cosign`, `docker` and, in a new virtual environment, `pip`.

    python3 scripts/verify_release.py --version 0.2.1

The release workflow ends with this (release.yml, job `verify-release`), and a person runs the
same for any release (docs/operations/verifying-a-release.md). It checks:

The package, on PyPI
- PyPI lists the wheel and the sdist and no other file, neither yanked, and serves each with the
  sha256 it lists. With `--dist DIR` (the files the release built: `gh run download <run> -n
  dist`), they are the build's, byte for byte.
- PyPI serves provenance for each file: published by this repository's `release.yml` from the
  environment `pypi`, naming the file by its sha256, and signed for that workflow at the
  release's tag (`cosign verify-blob-attestation`).
- A clean install from PyPI installs that wheel, reports the version and passes `mendari test`
  on the bundled agent.

Each image, on GitHub Container Registry (`IMAGES`), and the image of its corresponding source
- Its index is read with no sign-in and holds both architectures.
- The image carries an SBOM for each architecture (BuildKit's, inside the index).
- The index is signed, and carries signed build provenance: each for this repository's
  `release.yml` at the release's tag, the certificate issued for a GitHub Actions token
  (`cosign verify`, `cosign verify-attestation`). A release up to `UNSIGNED_UNTIL` was published
  before images were signed: it is reported `unsigned` and passes, unless `--require-signatures`.
- `docker pull` with no sign-in works, and the image reports the version.

A new release takes a moment to show everywhere: with `--attempts N --wait S` a check asks again,
after S seconds, for what is not served yet or was not reached (a service, or cosign stopped
short of a verdict), and for nothing else (a wrong digest, or cosign's verdict, fails at once).
The whole run waits at most N - 1 times, whatever is missing. Exit 0 when every check passes, 1
when one fails, 2 for arguments it cannot use.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import http.client
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

REPOSITORY = "mendari-hq/mendari"
PACKAGE = "mendari"
# The images a release pushes: release.yml's publish-images matrix (tests/test_verify_release.py
# keeps the two the same). Each has its corresponding source beside it, as `<tag>-sources`.
IMAGES = ("mendari-engine",)
SOURCES = "-sources"
WORKFLOW = ".github/workflows/release.yml"
ENVIRONMENT = "pypi"  # the environment PyPI's trusted publisher names
ISSUER = "https://token.actions.githubusercontent.com"
PLATFORMS = ("linux/amd64", "linux/arm64")
AGENT = "mendari/portal-message-agent"  # the agent every release bundles
# The last release published before images were signed and given provenance.
UNSIGNED_UNTIL = "0.2.1"

VERSION = re.compile(r"(\d+)\.(\d+)\.(\d+)(?:(?:a|b|rc)\d+)?")
# owner/name, as GitHub writes it; never `.` or `..`, which would leave the path.
REPOSITORY_NAME = re.compile(r"[A-Za-z0-9-]+/(?!\.\.?$)[\w.-]+")

PYPI = "https://pypi.org"
PYPI_FILES = "https://files.pythonhosted.org/"
REGISTRY = "ghcr.io"
INDEX_TYPES = (
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
)
MANIFEST_TYPES = (
    *INDEX_TYPES,
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
)
# What is attached to an image: a Sigstore bundle, named by the kind of statement it signs.
BUNDLE = "application/vnd.dev.sigstore.bundle.v0.3+json"
STATEMENT_KIND = "dev.sigstore.bundle.predicateType"
SIGNATURE = "https://sigstore.dev/cosign/sign/v1"
PROVENANCE = "https://slsa.dev/provenance/v1"
PUBLISHED = "https://docs.pypi.org/attestations/publish/v1"  # PyPI's attestation of an upload
SBOM = "https://spdx.dev/Document"
# BuildKit's attestations of an image, beside it in its index.
ATTESTS = "vnd.docker.reference.digest"
ATTESTATION = ("vnd.docker.reference.type", "attestation-manifest")
STATEMENT_LAYER = "in-toto.io/predicate-type"

# What cosign says once it has read what it checks, and that does not verify: its verdict, in the
# words cosign 3.1.6 writes (tests/fixtures/release/cosign.json). Whatever else it fails with (a
# registry, or Sigstore's TUF repository, not reached) is no verdict, and is asked for again.
VERDICTS = ("no signatures found", "no matching", "failed to verify", "none of the attestations")

TOOLS = {
    "cosign": "https://docs.sigstore.dev/cosign/system_config/installation/",
    "docker": "https://docs.docker.com/engine/install/",
}
SKIPPABLE = {
    "install": "the clean install from PyPI (it downloads Mendari's dependencies)",
    "pull": "the image pull (it needs Docker)",
}
TIMEOUT = 900  # seconds, for one command (an image pull, an install)


class NotYet(Exception):
    """Not served yet, or not reached: worth asking again."""


class Wrong(Exception):
    """Served, and not what the release must be."""


class Unsigned(Exception):
    """Nothing is attached where a signature or signed provenance would be."""


class Unchecked(Exception):
    """Not checked, since a check it rests on did not pass."""


@dataclass(frozen=True)
class Answer:
    status: int
    headers: Mapping[str, str]  # names in lower case
    body: bytes

    def json(self) -> Any:
        try:
            return json.loads(self.body)
        except ValueError as error:
            raise Wrong("an answer that is not JSON") from error


@dataclass(frozen=True)
class Ran:
    code: int
    out: str
    err: str

    @property
    def said(self) -> str:
        """The last line a failed command wrote: its own account of why."""
        lines = [line.strip() for line in (self.err or self.out).splitlines() if line.strip()]
        return lines[-1][:300] if lines else f"exit {self.code}"

    def refused(self, wrong: str, about: str) -> Wrong | NotYet:
        """A cosign run that failed: its verdict (`wrong`), or, when it stopped short of one,
        something to ask for again (`about` what)."""
        if any(verdict in f"{self.err}\n{self.out}" for verdict in VERDICTS):
            return Wrong(f"{wrong}: {self.said}")
        return NotYet(f"{about}: cosign did not finish: {self.said}")


Fetch = Callable[[str, Mapping[str, str]], Answer]
Run = Callable[..., Ran]


def fetch(url: str, headers: Mapping[str, str]) -> Answer:
    """One GET. An HTTP status is an answer; a host that is not reached, or whose answer is cut
    short, is asked again."""
    request = urllib.request.Request(
        url, headers={"User-Agent": "mendari-verify-release", **headers}
    )
    try:
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                names = {name.lower(): value for name, value in response.headers.items()}
                return Answer(response.status, names, response.read())
        except urllib.error.HTTPError as error:  # a status: the answer, its body read here too
            names = {name.lower(): value for name, value in error.headers.items()}
            return Answer(error.code, names, error.read())
    except (OSError, http.client.HTTPException) as error:
        host = urlsplit(url).hostname
        what = "was not reached" if isinstance(error, OSError) else "did not answer in full"
        raise NotYet(f"{host} {what} ({type(error).__name__})") from error


def run(argv: Sequence[str], env: Mapping[str, str] | None = None, cwd: Path | None = None) -> Ran:
    """One command, its output kept. A tool that is not installed fails the check that needs it."""
    try:
        done = subprocess.run(
            list(argv),
            env=None if env is None else dict(env),
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=TIMEOUT,
        )
    except FileNotFoundError as error:
        where = TOOLS.get(argv[0])
        raise Wrong(f"{argv[0]} is not installed" + (f" ({where})" if where else "")) from error
    except subprocess.TimeoutExpired as error:
        raise NotYet(f"{argv[0]} did not finish within {TIMEOUT} s") from error
    return Ran(done.returncode, done.stdout, done.stderr)


def sha256(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def release_number(version: str) -> tuple[int, int, int]:
    match = VERSION.fullmatch(version)
    if match is None:
        raise ValueError(f"{version!r} is not a version (as 0.2.0, without the v)")
    major, minor, patch = (int(part) for part in match.groups())
    return major, minor, patch


def sigstore_bundle(attestation: Mapping[str, Any]) -> dict[str, Any]:
    """A PyPI attestation (PEP 740) as the Sigstore bundle it was made from: the same
    certificate, log entry, statement and signature, under the names cosign reads."""
    material = attestation["verification_material"]
    return {
        "mediaType": BUNDLE,
        "verificationMaterial": {
            "certificate": {"rawBytes": material["certificate"]},
            "tlogEntries": material["transparency_entries"],
        },
        "dsseEnvelope": {
            "payload": attestation["envelope"]["statement"],
            "payloadType": "application/vnd.in-toto+json",
            "signatures": [{"sig": attestation["envelope"]["signature"]}],
        },
    }


def statement(encoded: str) -> dict[str, Any]:
    """The in-toto statement a signed envelope carries."""
    try:
        loaded = json.loads(base64.b64decode(encoded))
    except ValueError as error:
        raise Wrong("a signed statement that is not JSON") from error
    if not isinstance(loaded, dict):
        raise Wrong("a signed statement that is not an object")
    return loaded


@dataclass
class Verifier:
    version: str
    work: Path
    repository: str = REPOSITORY
    dist: Path | None = None
    require_signatures: bool = False
    expected_commit: str | None = None
    skip: frozenset[str] = frozenset()
    attempts: int = 1
    wait: float = 30.0
    fetch: Fetch = fetch
    run: Run = run
    sleep: Callable[[float], None] = time.sleep
    say: Callable[[str], None] = print
    passed: int = 0
    skipped: int = 0
    waited: int = 0  # in all: a run waits at most `attempts - 1` times, whatever is missing
    unsigned: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    _listed: dict[str, Any] | None = None
    _served: dict[str, tuple[Path, str]] = field(default_factory=dict)
    _tokens: dict[str, str] = field(default_factory=dict)
    _indexes: dict[str, tuple[str, dict[str, Any]]] = field(default_factory=dict)

    # -- what the release is -------------------------------------------------------------------

    @property
    def tag(self) -> str:
        return f"v{self.version}"

    @property
    def ref(self) -> str:
        """Where a release is run from: its tag."""
        return f"refs/tags/{self.tag}"

    @property
    def identity(self) -> str:
        """Who signs a release: this repository's release workflow, run from the release's tag
        (the name Sigstore's certificate carries for a GitHub Actions job)."""
        return f"https://github.com/{self.repository}/{WORKFLOW}@{self.ref}"

    @property
    def signer(self) -> str:
        return f"{Path(WORKFLOW).name} at {self.ref}"

    @property
    def must_be_signed(self) -> bool:
        after = release_number(self.version) > release_number(UNSIGNED_UNTIL)
        return self.require_signatures or self.expected_commit is not None or after

    def image(self, name: str) -> str:
        return f"{REGISTRY}/{self.repository.split('/')[0].lower()}/{name}"

    @property
    def files(self) -> tuple[str, str]:
        return (f"{PACKAGE}-{self.version}-py3-none-any.whl", f"{PACKAGE}-{self.version}.tar.gz")

    @property
    def no_sign_in(self) -> dict[str, str]:
        """The environment of a command that must reach a registry as anyone would: with a
        Docker configuration that holds no credentials."""
        empty = self.work / "no-sign-in"
        empty.mkdir(exist_ok=True)
        return {**os.environ, "DOCKER_CONFIG": str(empty)}

    # -- running the checks --------------------------------------------------------------------

    def check(self, what: Callable[[], str]) -> bool:
        """One check: say what it found, asking again while what it reads is not served yet."""
        problem = ""
        while True:
            try:
                self.say(f"  ok        {what()}")
                self.passed += 1
                return True
            except Unchecked as error:
                self.say(f"  -         {error}")
                return False
            except Unsigned as error:
                if not self.must_be_signed:
                    self.unsigned.append(str(error))
                    self.say(f"  unsigned  {error}")
                    return False
                problem = str(error)  # a release that must be signed: it may not show yet
            except NotYet as error:
                problem = str(error)
            except Wrong as error:
                problem = str(error)
                break
            except (LookupError, TypeError, AttributeError, ValueError, OSError) as error:
                # What a service or a tool gave is not what it gives: the check fails, not the run.
                problem = f"an answer that is not shaped as expected ({type(error).__name__})"
                break
            if self.waited >= self.attempts - 1:
                break
            self.waited += 1
            self.say(f"  waiting   {problem}; asking again in {self.wait:g} s")
            self.sleep(self.wait)
        self.failed.append(problem)
        self.say(f"  FAILED    {problem}")
        return False

    def verify(self) -> int:
        self.say(f"{PACKAGE} {self.version}, checked with no sign-in")
        self.say(f"PyPI: {PYPI}/project/{PACKAGE}/{self.version}/")
        for name in self.files:
            self.check(partial(self.file, name))
        for name in self.files:
            self.check(partial(self.provenance, name))
        if "install" in self.skip:
            self.skipped += 1
            self.say(f"  skipped   {SKIPPABLE['install']}")
        else:
            self.check(self.install)
        for name in IMAGES:
            for suffix in ("", SOURCES):
                image, reference = self.image(name), f"{self.tag}{suffix}"
                self.say(f"{image}:{reference}")
                self.check(partial(self.index, image, reference))
                if not suffix:
                    self.check(partial(self.sbom, image, reference))
                self.check(partial(self.signature, image, reference))
                self.check(partial(self.attested, image, reference))
                if suffix:
                    continue  # the source image holds files, and runs nothing
                if "pull" in self.skip:
                    self.skipped += 1
                    self.say(f"  skipped   {SKIPPABLE['pull']}")
                else:
                    self.check(partial(self.pull, image, reference))
        return self.summary()

    def summary(self) -> int:
        counted = f"{self.passed} checks passed"
        if self.skipped:
            counted += f", {self.skipped} skipped"
        if self.failed:
            self.say(f"{self.version} FAILED {len(self.failed)} checks; {counted}")
            return 1
        if self.unsigned:
            counted += (
                f"; {len(self.unsigned)} unsigned, as every release up to {UNSIGNED_UNTIL} "
                "(--require-signatures fails on them)"
            )
        self.say(f"{self.version} is what was released: {counted}")
        return 0

    # -- the package, on PyPI ------------------------------------------------------------------

    def listed(self) -> dict[str, Any]:
        """PyPI's entry for each of the release's files: the wheel and the sdist, and no other."""
        if self._listed is None:
            answer = self.fetch(f"{PYPI}/pypi/{PACKAGE}/{self.version}/json", {})
            if answer.status == 404:
                raise NotYet(f"PyPI lists no {PACKAGE} {self.version}")
            if answer.status != 200:
                raise NotYet(f"PyPI answered {answer.status}")
            listed = {entry["filename"]: entry for entry in answer.json().get("urls", [])}
            if set(listed) < set(self.files):
                raise NotYet(f"PyPI lists {', '.join(sorted(listed)) or 'no file'} so far")
            if set(listed) != set(self.files):
                raise Wrong(
                    f"PyPI lists {', '.join(sorted(listed))}: not the wheel and the sdist alone"
                )
            self._listed = listed
        return self._listed

    def built(self, name: str) -> str | None:
        """The sha256 of the build's own file (`--dist`), when given."""
        if self.dist is None:
            return None
        held = sorted(p.name for p in self.dist.iterdir() if p.name.endswith((".whl", ".tar.gz")))
        if held != sorted(self.files):
            raise Wrong(f"{self.dist} holds {', '.join(held) or 'no file'}: not this release's")
        return sha256((self.dist / name).read_bytes())

    def file(self, name: str) -> str:
        entry = self.listed()[name]
        if entry.get("yanked"):
            raise Wrong(f"{name} is yanked")
        url, said = str(entry["url"]), str(entry["digests"]["sha256"])
        if not url.startswith(PYPI_FILES):
            raise Wrong(f"{name} is served from elsewhere than {PYPI_FILES}")
        answer = self.fetch(url, {})
        if answer.status != 200:
            raise NotYet(f"{name}: {urlsplit(url).hostname} answered {answer.status}")
        digest = sha256(answer.body)
        if digest != said:
            raise Wrong(f"{name}: PyPI lists sha256 {said} and serves {digest}")
        built = self.built(name)
        if built is not None and built != digest:
            raise Wrong(f"{name}: the build's sha256 is {built}, PyPI serves {digest}")
        path = self.work / "served" / name
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(answer.body)
        self._served[name] = (path, digest)
        same = ", the build's bytes" if built is not None else ""
        return f"{name}  sha256:{digest}  as PyPI lists it{same}"

    def provenance(self, name: str) -> str:
        if name not in self._served:
            raise Unchecked(f"{name}: provenance not checked, since the file did not pass")
        path, digest = self._served[name]
        answer = self.fetch(
            f"{PYPI}/integrity/{PACKAGE}/{self.version}/{name}/provenance",
            {"Accept": "application/vnd.pypi.integrity.v1+json"},
        )
        if answer.status == 404:
            raise NotYet(f"PyPI serves no provenance for {name}")
        if answer.status != 200:
            raise NotYet(f"PyPI answered {answer.status} for the provenance of {name}")
        publisher = {
            "kind": "GitHub",
            "repository": self.repository,
            "workflow": Path(WORKFLOW).name,
            "environment": ENVIRONMENT,
        }
        ours = [
            bundle
            for bundle in answer.json().get("attestation_bundles", [])
            if publisher.items() <= (bundle.get("publisher") or {}).items()
        ]
        if not ours:
            raise Wrong(
                f"{name}: PyPI's provenance names no publisher {publisher['repository']}, "
                f"{publisher['workflow']}, environment {ENVIRONMENT}"
            )
        upload = None  # the attestation that this very file was uploaded
        for attestation in (a for bundle in ours for a in bundle.get("attestations", [])):
            said = statement(attestation["envelope"]["statement"])
            subject = [{"name": name, "digest": {"sha256": digest}}]
            if said.get("predicateType") == PUBLISHED and said.get("subject") == subject:
                upload = attestation
        if upload is None:
            raise Wrong(f"{name}: no attestation of the upload names it with sha256 {digest}")
        signed = self.work / f"{name}.sigstore.json"
        signed.write_text(json.dumps(sigstore_bundle(upload)))
        ran = self.run(
            [
                "cosign",
                "verify-blob-attestation",
                *("--bundle", str(signed)),
                *("--certificate-identity", self.identity),
                *("--certificate-oidc-issuer", ISSUER),
                *("--type", PUBLISHED),
                str(path),
            ]
        )
        if ran.code != 0:
            raise ran.refused(
                f"{name}: its provenance is not signed for {self.signer}",
                about=f"the provenance of {name}",
            )
        return (
            f"{name}  provenance: published by {self.repository}, {publisher['workflow']}, "
            f"environment {ENVIRONMENT}; signed for {self.signer}"
        )

    def install(self) -> str:
        wheel = self.files[0]
        if wheel not in self._served:
            raise Unchecked("the clean install was not checked, since the wheel did not pass")
        clean = self.work / "clean"
        shutil.rmtree(clean, ignore_errors=True)
        made = self.run([sys.executable, "-m", "venv", str(clean)])
        if made.code != 0:
            raise Wrong(f"no new virtual environment: {made.said}")
        scripts = clean / ("Scripts" if os.name == "nt" else "bin")
        report = self.work / "installed.json"
        installed = self.run(
            [
                str(scripts / "python"),
                *("-m", "pip", "install", "--isolated", "--quiet", "--no-cache-dir"),
                "--disable-pip-version-check",
                *("--index-url", f"{PYPI}/simple/"),
                *("--report", str(report)),
                f"{PACKAGE}=={self.version}",
            ]
        )
        if installed.code != 0:
            raise NotYet(
                f"pip did not install {PACKAGE}=={self.version} from PyPI: {installed.said}"
            )
        ours = [
            item
            for item in json.loads(report.read_text()).get("install", [])
            if item.get("metadata", {}).get("name") == PACKAGE
        ]
        hashes = [item["download_info"]["archive_info"]["hashes"]["sha256"] for item in ours]
        if hashes != [self._served[wheel][1]]:
            raise Wrong(f"pip installed sha256 {', '.join(hashes) or 'nothing'}, not {wheel}")
        # A new, empty folder and none of this machine's Mendari settings: only what was installed.
        empty = self.work / "empty"
        empty.mkdir(exist_ok=True)
        plain = {
            name: value for name, value in os.environ.items() if not name.startswith("MENDARI_")
        }
        says = self.run([str(scripts / PACKAGE), "--version"], env=plain, cwd=empty)
        if says.code != 0 or says.out.strip() != f"{PACKAGE} {self.version}":
            raise Wrong(f"the installed {PACKAGE} reports {says.out.strip() or says.said!r}")
        tested = self.run([str(scripts / PACKAGE), "test", AGENT], env=plain, cwd=empty)
        if tested.code != 0:
            raise Wrong(f"`{PACKAGE} test {AGENT}` fails on the installed release: {tested.said}")
        return (
            f"a clean install from PyPI is that wheel; it reports {self.version} and passes "
            f"`{PACKAGE} test {AGENT}`"
        )

    # -- the images, on the registry -----------------------------------------------------------

    def registry(self, image: str, path: str, accept: Sequence[str]) -> Answer:
        """One read of the registry, with the token it gives anyone who asks."""
        repository = image.split("/", 1)[1]
        if repository not in self._tokens:
            answer = self.fetch(f"https://{REGISTRY}/token?scope=repository:{repository}:pull", {})
            if answer.status in (401, 403):
                raise Wrong(f"{image} is not read with no sign-in: is the image public?")
            if answer.status != 200:
                raise NotYet(f"{REGISTRY} answered {answer.status} for a token")
            token = answer.json().get("token")
            if not isinstance(token, str) or not token:
                raise Wrong(f"{REGISTRY} gave no token")
            self._tokens[repository] = token
        headers = {
            "Authorization": f"Bearer {self._tokens[repository]}",
            "Accept": ", ".join(accept),
        }
        return self.fetch(f"https://{REGISTRY}/v2/{repository}/{path}", headers)

    def manifest(self, image: str, reference: str) -> tuple[str, dict[str, Any]]:
        """A manifest and its digest, which is the sha256 of the bytes served."""
        answer = self.registry(image, f"manifests/{reference}", MANIFEST_TYPES)
        if answer.status == 404:
            raise NotYet(f"{image} has no {reference}")
        if answer.status in (401, 403):
            raise Wrong(f"{image} is not read with no sign-in: is the image public?")
        if answer.status != 200:
            raise NotYet(f"{REGISTRY} answered {answer.status} for {reference}")
        digest = f"sha256:{sha256(answer.body)}"
        asked = reference if reference.startswith("sha256:") else digest
        if digest != asked or digest != answer.headers.get("docker-content-digest", digest):
            raise Wrong(f"{REGISTRY} served {digest} for {reference}")
        loaded = answer.json()
        if not isinstance(loaded, dict):
            raise Wrong(f"{reference} is not a manifest")
        return digest, loaded

    def indexed(self, image: str, reference: str, what: str) -> tuple[str, dict[str, Any]]:
        if f"{image}:{reference}" not in self._indexes:
            raise Unchecked(f"{what} not checked, since the index did not pass")
        return self._indexes[f"{image}:{reference}"]

    @staticmethod
    def platforms(index: Mapping[str, Any]) -> dict[str, str]:
        """Each platform's image in an index, by its digest; an attestation beside one is not
        an image."""
        return {
            f"{entry['platform']['os']}/{entry['platform']['architecture']}": entry["digest"]
            for entry in index.get("manifests", [])
            if (entry.get("annotations") or {}).get(ATTESTATION[0]) != ATTESTATION[1]
            and "platform" in entry
        }

    def index(self, image: str, reference: str) -> str:
        digest, index = self.manifest(image, reference)
        if index.get("mediaType") not in INDEX_TYPES:
            raise Wrong(f"{reference} is one image, not an index of both architectures")
        held = self.platforms(index)
        if not set(PLATFORMS) <= set(held):
            raise Wrong(
                f"{reference} holds {', '.join(sorted(held)) or 'no image'}: not both architectures"
            )
        self._indexes[f"{image}:{reference}"] = (digest, index)
        return f"index {digest}, read with no sign-in: {' and '.join(PLATFORMS)}"

    def sbom(self, image: str, reference: str) -> str:
        _, index = self.indexed(image, reference, "the SBOM was")
        held = self.platforms(index)
        for platform in PLATFORMS:
            beside = [
                entry["digest"]
                for entry in index["manifests"]
                if (entry.get("annotations") or {}).get(ATTESTATION[0]) == ATTESTATION[1]
                and entry["annotations"].get(ATTESTS) == held[platform]
            ]
            kinds = {
                (layer.get("annotations") or {}).get(STATEMENT_LAYER, "")
                for digest in beside
                for layer in self.manifest(image, digest)[1].get("layers", [])
            }
            if not any(kind.startswith(SBOM) for kind in kinds):
                raise Wrong(f"no SBOM beside the {platform} image")
        return f"an SBOM (SPDX) beside each image, inside the index: {' and '.join(PLATFORMS)}"

    def attached(self, image: str, digest: str) -> set[str]:
        """The kind of each signed statement attached to `digest`. A registry lists them
        through its referrers API or, where it has none (GitHub's has none), under the tag the
        OCI specification names for them, `sha256-<digest>`."""
        answer = self.registry(image, f"referrers/{digest}", INDEX_TYPES)
        if answer.status != 200:
            answer = self.registry(image, f"manifests/{digest.replace(':', '-')}", INDEX_TYPES)
        if answer.status == 404:
            return set()
        if answer.status != 200:
            raise NotYet(f"{REGISTRY} answered {answer.status} for what is attached to {digest}")
        kinds = set()
        for entry in answer.json().get("manifests", []):
            # Whoever attached it wrote this list too, and may have left the kind out of it.
            if STATEMENT_KIND not in (entry.get("annotations") or {}):
                entry = self.manifest(image, entry["digest"])[1]
            if entry.get("artifactType") == BUNDLE:
                kinds.add((entry.get("annotations") or {}).get(STATEMENT_KIND, ""))
        return kinds

    def cosign(self, command: str, image: str, digest: str, *options: str) -> Ran:
        return self.run(
            [
                "cosign",
                command,
                *("--certificate-identity", self.identity),
                *("--certificate-oidc-issuer", ISSUER),
                *options,
                f"{image}@{digest}",
            ],
            env=self.no_sign_in,
        )

    def signature(self, image: str, reference: str) -> str:
        digest, _ = self.indexed(image, reference, "the signature was")
        if SIGNATURE not in self.attached(image, digest):
            raise Unsigned(f"no signature on {digest}")
        ran = self.cosign("verify", image, digest, "--output", "json")
        if ran.code != 0:
            raise ran.refused(
                f"the signature on {digest} is not {self.signer}'s",
                about=f"the signature on {digest}",
            )
        try:
            claims = [entry["critical"] for entry in json.loads(ran.out)]
        except (ValueError, KeyError, TypeError) as error:
            raise Wrong("cosign verified, and its answer is not read") from error
        # An older cosign takes any signed statement about the digest for a signature.
        signed = [
            claim
            for claim in claims
            if claim.get("type") == SIGNATURE
            and claim.get("image", {}).get("docker-manifest-digest") == digest
        ]
        if not signed:
            raise Wrong(f"what cosign verified is not a signature of {digest}")
        return (
            f"signed for {self.signer} (Sigstore, a certificate issued for a GitHub Actions token)"
        )

    def attested(self, image: str, reference: str) -> str:
        digest, _ = self.indexed(image, reference, "the provenance was")
        if PROVENANCE not in self.attached(image, digest):
            raise Unsigned(f"no signed provenance on {digest}")
        ran = self.cosign("verify-attestation", image, digest, "--type", "slsaprovenance1")
        if ran.code != 0:
            raise ran.refused(
                f"the provenance on {digest} is not {self.signer}'s",
                about=f"the provenance on {digest}",
            )
        workflow = {
            "ref": self.ref,
            "repository": f"https://github.com/{self.repository}",
            "path": WORKFLOW,
        }
        other_commit = False
        for line in ran.out.splitlines():
            if not line.strip():
                continue
            try:
                said = statement(json.loads(line)["payload"])
                definition = said["predicate"]["buildDefinition"]
                subjects = {subject["digest"].get("sha256") for subject in said["subject"]}
                (source,) = definition["resolvedDependencies"]
                commit = source["digest"]["gitCommit"]
                where = said["predicate"]["runDetails"]["metadata"]["invocationId"]
            except (ValueError, KeyError, TypeError):
                continue
            if (
                said.get("predicateType") == PROVENANCE
                and digest.removeprefix("sha256:") in subjects
                and definition["externalParameters"].get("workflow") == workflow
            ):
                if not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}", commit):
                    continue
                if self.expected_commit is not None and commit != self.expected_commit:
                    other_commit = True
                    continue
                return f"signed provenance: {self.signer}, commit {commit}, run {where}"
        if other_commit:
            raise Wrong(f"the provenance on {digest} does not name commit {self.expected_commit}")
        raise Wrong(f"the provenance on {digest} does not name {self.signer} and this image")

    def pull(self, image: str, reference: str) -> str:
        digest, _ = self.indexed(image, reference, "the pull was")
        pinned = f"{image}@{digest}"
        # Docker is reached as this machine reaches it, with a configuration that holds nothing.
        environment = self.no_sign_in
        if "DOCKER_HOST" not in environment:
            host = self.run(
                ["docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"]
            )
            if host.code == 0 and host.out.strip():
                environment["DOCKER_HOST"] = host.out.strip()
        here_already = self.run(["docker", "image", "inspect", pinned], env=environment).code == 0
        pulled = self.run(["docker", "pull", "--quiet", pinned], env=environment)
        if pulled.code != 0:
            raise NotYet(f"docker pull, with no sign-in, did not get {pinned}: {pulled.said}")
        platform = self.run(
            ["docker", "image", "inspect", "--format", "{{.Os}}/{{.Architecture}}", pinned],
            env=environment,
        ).out.strip()
        says = self.run(["docker", "run", "--rm", pinned, PACKAGE, "--version"], env=environment)
        if not here_already:
            self.run(["docker", "image", "rm", pinned], env=environment)
        if says.code != 0 or says.out.strip() != f"{PACKAGE} {self.version}":
            raise Wrong(f"the image reports {says.out.strip() or says.said!r}")
        return f"pulled with no sign-in ({platform}); the image reports {self.version}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Check what a release published, as anyone can: with no sign-in."
    )
    parser.add_argument("--version", required=True, help="the release, as 0.2.0")
    parser.add_argument(
        "--repository", default=REPOSITORY, help=f"where it was released from ({REPOSITORY})"
    )
    parser.add_argument(
        "--dist",
        type=Path,
        metavar="DIR",
        help="the files the release built: what PyPI serves must be them, byte for byte",
    )
    parser.add_argument(
        "--require-signatures",
        action="store_true",
        help=f"fail on an unsigned image, also for a release up to {UNSIGNED_UNTIL}",
    )
    parser.add_argument(
        "--expected-commit",
        help="require signed provenance for this full Git commit on both image indexes",
    )
    parser.add_argument(
        "--skip",
        action="append",
        choices=sorted(SKIPPABLE),
        default=[],
        help="leave one out, and say so: " + "; ".join(f"{k}: {v}" for k, v in SKIPPABLE.items()),
    )
    parser.add_argument(
        "--attempts",
        type=int,
        default=1,
        help="ask again for what is not served yet: the run waits at most this many times, less "
        "one, in all (1: never)",
    )
    parser.add_argument("--wait", type=float, default=30.0, help="seconds, each time it waits")
    args = parser.parse_args(argv)
    if args.expected_commit is not None and not re.fullmatch(r"[0-9a-f]{40}", args.expected_commit):
        parser.error("give a full, lowercase, 40-character Git commit hash")
    try:
        release_number(args.version)
    except ValueError as error:
        parser.error(str(error))
    if not REPOSITORY_NAME.fullmatch(args.repository):
        parser.error(f"{args.repository!r} is not a repository (owner/name)")
    if args.dist is not None and not args.dist.is_dir():
        parser.error(f"{args.dist} is not a folder")
    if args.attempts < 1 or args.wait < 0:
        parser.error("--attempts is at least 1, and --wait is not negative")
    with tempfile.TemporaryDirectory(prefix="mendari-verify-") as work:
        return Verifier(
            version=args.version,
            work=Path(work),
            repository=args.repository,
            dist=args.dist,
            require_signatures=args.require_signatures,
            expected_commit=args.expected_commit,
            skip=frozenset(args.skip),
            attempts=args.attempts,
            wait=args.wait,
        ).verify()


if __name__ == "__main__":
    sys.exit(main())
