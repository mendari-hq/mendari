# SPDX-License-Identifier: Apache-2.0
"""Who published the predecessor the contracts are compared with (ADR-0040, section 2).

    uv run python scripts/check_provenance.py --offline   # the committed evidence alone
    uv run python scripts/check_provenance.py             # and what PyPI and the registry serve

`scripts/check_contracts.py` pins the released wheel's sha256. A pin says which bytes, not who
made them. This binds both the wheel and the engine image to one signer: this repository's
`release.yml`, run at the release's tag and commit.

- **The wheel.** PyPI's provenance (PEP 740) is committed beside the contract evidence
  (`tests/contracts/releases/<version>/provenance/`) with the Sigstore trusted root it is checked
  against, each by a digest pinned here. `sigstore` verifies the certificate's chain, the log
  entry and the signature with no network. The signed statement must name this wheel by the
  sha256 the contract index pins. The full check holds what PyPI serves today to the same.
- **The image.** `cosign` verifies the signature and the build provenance of the digest pinned
  here, which the release's tag must still name. The checks are `scripts/verify_release.py`'s.

What was wrong is said in fixed words: no refusal repeats anything from the evidence.

The next predecessor: save `/integrity/mendari/<version>/<wheel>/provenance` from PyPI as
`wheel.json`, pin its digest and the image's, and run the full check.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import tempfile
from collections.abc import Mapping
from functools import partial
from pathlib import Path
from typing import Any

from sigstore.models import Bundle, TrustedRoot
from sigstore.verify import Verifier, policy
from sigstore_models.trustroot import v1 as trustroot

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))

from scripts import check_contracts, verify_release  # noqa: E402
from scripts.verify_release import Wrong  # noqa: E402

(VERSION,) = check_contracts.BASELINES  # the latest published release, alone
PROVENANCE = check_contracts.BASE / "releases" / VERSION / check_contracts.PROVENANCE
# Pinned apart from the files, as the contract index's digest is.
WHEEL_SHA256 = "05cfcaf5cb4c795bb6e87107bb740a257a864a7f563cf44a4d442a84a6ec156c"
# Sigstore's public-good root, as its TUF repository publishes it (sigstore/root-signing,
# targets/trusted_root.json).
TRUSTED_ROOT_SHA256 = "6494e21ea73fa7ee769f85f57d5a3e6a08725eae1e38c755fc3517c9e6bc0b66"
IMAGE_DIGEST = "sha256:34f48093e8ab4f79f00cfdfbe5c22a41aa303c0bb2559a7622de6776c8dd8b2d"
IDENTITY = (
    "https://github.com/mendari-hq/mendari/.github/workflows/release.yml@refs/tags/v{version}"
)
ISSUER = "https://token.actions.githubusercontent.com"
STATEMENT = "application/vnd.in-toto+json"
LIMIT = 1 << 20  # bytes of one provenance document


def released() -> dict[str, Any]:
    """The predecessor as the pinned contract index names it."""
    found: dict[str, Any] = check_contracts.index(VERSION)["release"]
    return found


def committed(name: str, expected: str) -> bytes:
    data = (PROVENANCE / name).read_bytes()
    if hashlib.sha256(data).hexdigest() != expected:
        raise Wrong("the committed provenance is not what is pinned")
    return data


def upload(document: bytes) -> dict[str, Any]:
    """The one attestation of an upload in PyPI's provenance document, not verified yet."""
    try:
        if len(document) > LIMIT:
            raise ValueError
        bundles = json.loads(document)["attestation_bundles"]
        found = [
            attestation
            for bundle in bundles
            for attestation in bundle["attestations"]
            if verify_release.statement(attestation["envelope"]["statement"]).get("predicateType")
            == verify_release.PUBLISHED
        ]
        (one,) = found
    except (Wrong, ValueError, LookupError, TypeError, AttributeError, RecursionError):
        pass
    else:
        if isinstance(one, dict):
            return one
    raise Wrong("the provenance holds no single attestation of an upload")


def verify_wheel(document: bytes, trusted_root: bytes, release: Mapping[str, Any]) -> None:
    """Refuse a provenance document unless it proves the release's workflow, at the release's tag
    and commit, published this very wheel. Nothing here reaches the network or reads a clock: the
    certificate is checked as of the time the log signed."""
    attestation = upload(document)
    signer = policy.AllOf(
        [
            policy.Identity(
                identity=IDENTITY.format(version=release["version"]),
                issuer=ISSUER,
            ),
            policy.OIDCSourceRepositoryDigest(release["commit"]),
        ]
    )
    # Whatever the library fails with, the document is refused.
    try:
        root = TrustedRoot(trustroot.TrustedRoot.from_json(trusted_root))
        bundle = Bundle.from_json(json.dumps(verify_release.sigstore_bundle(attestation)))
        kind, payload = Verifier(trusted_root=root).verify_dsse(bundle, signer)
    except Exception:
        raise Wrong("the wheel's provenance is not signed by the release's workflow") from None
    said = json.loads(payload)
    subject = [{"name": release["wheel"], "digest": {"sha256": release["sha256"]}}]
    if (
        kind != STATEMENT
        or said.get("predicateType") != verify_release.PUBLISHED
        or said.get("subject") != subject
    ):
        raise Wrong("the wheel's provenance is of another file")


def offline(release: Mapping[str, Any]) -> str:
    verify_wheel(
        committed("wheel.json", WHEEL_SHA256),
        committed("trusted_root.json", TRUSTED_ROOT_SHA256),
        release,
    )
    return "the committed provenance: the pinned wheel, published by release.yml at its tag"


def served(verifier: verify_release.Verifier, release: Mapping[str, Any]) -> str:
    """What PyPI serves now verifies, and is the attestation committed here."""
    answer = verifier.fetch(
        f"{verify_release.PYPI}/integrity/{verify_release.PACKAGE}/{release['version']}"
        f"/{release['wheel']}/provenance",
        {"Accept": "application/vnd.pypi.integrity.v1+json"},
    )
    if answer.status != 200:
        raise verify_release.NotYet(f"PyPI answered {answer.status} for the wheel's provenance")
    verify_wheel(answer.body, committed("trusted_root.json", TRUSTED_ROOT_SHA256), release)
    if upload(answer.body) != upload(committed("wheel.json", WHEEL_SHA256)):
        raise Wrong("PyPI serves another attestation than the one committed")
    return "PyPI serves that provenance"


def tagged(verifier: verify_release.Verifier, image: str) -> str:
    """The release's tag still names the image pinned here."""
    digest, _ = verifier.manifest(image, verifier.tag)
    if digest != IMAGE_DIGEST:
        raise Wrong("the release's tag names another image than the one pinned")
    return verifier.index(image, verifier.tag)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Check who published the predecessor's wheel and image."
    )
    parser.add_argument("--offline", action="store_true", help="the committed evidence alone")
    parser.add_argument("--attempts", type=int, default=1, help="ask again for what is not reached")
    parser.add_argument("--wait", type=float, default=10.0, help="seconds, each time it waits")
    args = parser.parse_args(argv)
    if args.attempts < 1 or args.wait < 0:
        parser.error("--attempts is at least 1, and --wait is not negative")
    release = released()
    with tempfile.TemporaryDirectory(prefix="mendari-provenance-") as work:
        verifier = verify_release.Verifier(
            version=release["version"],
            work=Path(work),
            require_signatures=True,
            expected_commit=release["commit"],
            attempts=args.attempts,
            wait=args.wait,
        )
        verifier.check(partial(offline, release))
        if not args.offline:
            verifier.check(partial(served, verifier, release))
            (name,) = verify_release.IMAGES
            image = verifier.image(name)
            verifier.check(partial(tagged, verifier, image))
            verifier.check(partial(verifier.signature, image, verifier.tag))
            verifier.check(partial(verifier.attested, image, verifier.tag))
        # A check that rests on one that failed is not in `failed`; that one is.
        return 1 if verifier.failed else 0


if __name__ == "__main__":
    sys.exit(main())
