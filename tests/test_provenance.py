# SPDX-License-Identifier: Apache-2.0
"""The predecessor's signed provenance (`scripts/check_provenance.py`), over the committed
evidence: the real attestation PyPI serves for the released wheel, and Sigstore's real root.
Nothing here opens a connection. The image's signature is `cosign`'s to check, in CI's
`older-releases` job; the full check is run here over `tests/test_verify_release.py`'s `World`,
which stands in for PyPI, the registry and `cosign`."""

from __future__ import annotations

import base64
import importlib.resources
import json
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Any

import pytest
import yaml
from scripts import check_contracts, verify_release
from scripts import check_provenance as check

from tests import test_verify_release
from tests.support.older import LATEST

WHEEL = (check.PROVENANCE / "wheel.json").read_bytes()
TRUSTED = (check.PROVENANCE / "trusted_root.json").read_bytes()
RELEASE = check.released()
SIGNER = "the wheel's provenance is not signed by the release's workflow"
UPLOAD = "the provenance holds no single attestation of an upload"
Change = Callable[[dict[str, Any]], None]


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_: object, **__: object) -> None:
        raise AssertionError("a connection was opened")

    monkeypatch.setattr("socket.socket.connect", refuse)
    monkeypatch.setattr("socket.getaddrinfo", refuse)


def refused(message: str, document: bytes = WHEEL, root: bytes = TRUSTED, **release: str) -> None:
    """Refused in these words alone, with nothing chained that would print what was read."""
    with pytest.raises(verify_release.Wrong) as error:
        check.verify_wheel(document, root, {**RELEASE, **release})
    assert str(error.value) == message
    assert error.value.__cause__ is None
    assert error.value.__suppress_context__ or error.value.__context__ is None


def changed(change: Change) -> bytes:
    document = json.loads(WHEEL)
    (attestation,) = document["attestation_bundles"][0]["attestations"]
    change(attestation)
    return json.dumps(document).encode()


def rooted(change: Change) -> bytes:
    document = json.loads(TRUSTED)
    change(document)
    return json.dumps(document).encode()


def staging() -> dict[str, Any]:
    """The root of Sigstore's staging instance: well formed, and no release is signed there."""
    store = importlib.resources.files("sigstore") / "_store"
    found: dict[str, Any] = json.loads(
        (store / "https%3A%2F%2Ftuf-repo-cdn.sigstage.dev" / "trusted_root.json").read_bytes()
    )
    return found


def test_the_committed_provenance_proves_who_published_the_pinned_wheel(
    capsys: pytest.CaptureFixture[str],
) -> None:
    check.verify_wheel(WHEEL, TRUSTED, RELEASE)
    assert check.main(["--offline"]) == 0
    assert "published by release.yml at its tag" in capsys.readouterr().out
    # The same wheel the `older` tests install, and the policy as it is written out.
    assert (LATEST.version, LATEST.wheel, LATEST.sha256) == (
        RELEASE["version"],
        RELEASE["wheel"],
        RELEASE["sha256"],
    )
    assert check.IDENTITY.format(version=LATEST.version) == (
        f"https://github.com/mendari-hq/mendari/.github/workflows/release.yml@refs/tags/v{LATEST.version}"
    )
    assert check.ISSUER == "https://token.actions.githubusercontent.com"


def test_another_signer_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    identity = check.IDENTITY
    for other in (
        identity.replace("release.yml", "ci.yml"),
        identity.replace("refs/tags/v{version}", "refs/heads/main"),
        identity.replace("refs/tags/v{version}", "refs/tags/v0.5.9"),
        identity.replace("mendari-hq/mendari", "mendari-hq/mendari-fork"),
        identity.format(version=LATEST.version) + "\n",
    ):
        monkeypatch.setattr(check, "IDENTITY", other)
        refused(SIGNER)
    monkeypatch.setattr(check, "IDENTITY", identity)
    monkeypatch.setattr(check, "ISSUER", "https://accounts.google.com")
    refused(SIGNER)


def test_another_release_is_refused() -> None:
    refused(SIGNER, version="0.5.9")
    refused(SIGNER, commit="0" * 40)
    refused("the wheel's provenance is of another file", sha256="0" * 64)
    refused("the wheel's provenance is of another file", wheel=f"mendari-{LATEST.version}.tar.gz")


def test_a_changed_attestation_is_refused() -> None:
    def another_digest(attestation: dict[str, Any]) -> None:
        said = base64.b64decode(attestation["envelope"]["statement"])
        assert RELEASE["sha256"].encode() in said
        said = said.replace(RELEASE["sha256"].encode(), b"0" * 64)
        attestation["envelope"]["statement"] = base64.b64encode(said).decode()

    def another_signature(attestation: dict[str, Any]) -> None:
        signature = bytearray(base64.b64decode(attestation["envelope"]["signature"]))
        signature[-1] ^= 1
        attestation["envelope"]["signature"] = base64.b64encode(signature).decode()

    def another_time(attestation: dict[str, Any]) -> None:
        (entry,) = attestation["verification_material"]["transparency_entries"]
        entry["integratedTime"] = str(int(entry["integratedTime"]) + 1)

    def no_log_entry(attestation: dict[str, Any]) -> None:
        attestation["verification_material"]["transparency_entries"] = []

    def no_certificate(attestation: dict[str, Any]) -> None:
        del attestation["verification_material"]["certificate"]

    for change in (another_digest, another_signature, another_time, no_log_entry, no_certificate):
        refused(SIGNER, document=changed(change))


def test_an_unknown_or_retired_root_is_refused() -> None:
    other = staging()
    refused(SIGNER, root=json.dumps(other).encode())
    for part in ("certificateAuthorities", "tlogs", "ctlogs"):
        refused(SIGNER, root=rooted(lambda root, part=part: root.update({part: other[part]})))  # type: ignore[misc]

    # The authority Sigstore retired in 2022, alone: nothing it signed is as late as this release.
    def retired(root: dict[str, Any]) -> None:
        ended = [
            authority
            for authority in root["certificateAuthorities"]
            if authority["validFor"].get("end", "9999") < RELEASE["uploaded"]
        ]
        assert ended and ended != root["certificateAuthorities"]
        root["certificateAuthorities"] = ended

    refused(SIGNER, root=rooted(retired))
    refused(SIGNER, root=b"{}")
    refused(SIGNER, root=TRUSTED[:-40])


def test_a_document_that_is_cut_or_holds_no_one_upload_is_refused() -> None:
    document = json.loads(WHEEL)
    (bundle,) = document["attestation_bundles"]
    twice = {"attestation_bundles": [bundle, bundle]}
    for data in (
        WHEEL[:-100],
        WHEEL[: len(WHEEL) // 2],
        b"",
        b"[]",
        b"[" * 100_000,
        b'{"attestation_bundles": []}',
        b'{"attestation_bundles": [null]}',
        b'{"attestation_bundles": [{"attestations": ["private-sentinel"]}]}',
        json.dumps(twice).encode(),
        WHEEL + b" " * check.LIMIT,
        changed(lambda attestation: attestation["envelope"].update(statement="e30=")),
        changed(lambda attestation: attestation["envelope"].update(statement="%")),
    ):
        refused(UPLOAD, document=data)


def test_what_was_signed_must_be_the_statement_of_an_upload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The kind and the predicate are read again from what the library says was signed, whatever
    the document said of itself."""
    (attestation,) = json.loads(WHEEL)["attestation_bundles"][0]["attestations"]
    statement = verify_release.statement(attestation["envelope"]["statement"])

    def signed(kind: str = check.STATEMENT, **changes: str) -> None:
        payload = json.dumps({**statement, **changes}).encode()
        monkeypatch.setattr(check.Verifier, "verify_dsse", lambda *_: (kind, payload))

    signed()
    check.verify_wheel(WHEEL, TRUSTED, RELEASE)
    signed(kind="text/plain")
    refused("the wheel's provenance is of another file")
    signed(predicateType="https://slsa.dev/provenance/v1")
    refused("the wheel's provenance is of another file")


def test_the_committed_files_are_held_to_their_pins(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert sorted(path.name for path in check.PROVENANCE.iterdir()) == [
        "trusted_root.json",
        "wheel.json",
    ]
    for changed_file in ("wheel.json", "trusted_root.json"):
        (tmp_path / "wheel.json").write_bytes(WHEEL)
        (tmp_path / "trusted_root.json").write_bytes(TRUSTED)
        with (tmp_path / changed_file).open("ab") as file:
            file.write(b"\n")
        monkeypatch.setattr(check, "PROVENANCE", tmp_path)
        assert check.main(["--offline"]) == 1
        assert "the committed provenance is not what is pinned" in capsys.readouterr().out
    (tmp_path / "wheel.json").unlink()
    assert check.main(["--offline"]) == 1


def test_the_contract_evidence_admits_that_folder_and_no_other(tmp_path: Path) -> None:
    release = tmp_path / "release"
    release.mkdir()
    for path in check.PROVENANCE.parent.glob("*.json"):
        (release / path.name).write_bytes(path.read_bytes())
    check_contracts.release(RELEASE["version"], release)
    (release / "provenance").mkdir()
    check_contracts.release(RELEASE["version"], release)
    (release / "other").mkdir()
    with pytest.raises(ValueError, match="unexpected contract file"):
        check_contracts.release(RELEASE["version"], release)
    (release / "other").rmdir()
    (release / "provenance").rmdir()
    (release / "provenance").write_bytes(b"{}")
    with pytest.raises(ValueError, match="unexpected contract file"):
        check_contracts.release(RELEASE["version"], release)


def verifier(
    tmp_path: Path, answer: verify_release.Answer, digest: str = check.IMAGE_DIGEST
) -> verify_release.Verifier:
    asked: list[str] = []

    def fetch(url: str, headers: object) -> verify_release.Answer:
        asked.append(url)
        assert (
            url == f"https://pypi.org/integrity/mendari/{LATEST.version}/{LATEST.wheel}/provenance"
        )
        return answer

    made = verify_release.Verifier(version=LATEST.version, work=tmp_path, fetch=fetch)
    made.manifest = lambda image, reference: (digest, {})  # type: ignore[method-assign]
    made.index = lambda image, reference: "index"  # type: ignore[method-assign]
    return made


def test_what_pypi_serves_is_verified_and_is_what_is_committed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def serve(body: bytes, status: int = 200) -> str:
        answer = verify_release.Answer(status, {}, body)
        return check.served(verifier(tmp_path, answer), RELEASE)

    assert serve(WHEEL) == "PyPI serves that provenance"
    assert serve(json.dumps(json.loads(WHEEL), indent=1).encode()) == "PyPI serves that provenance"
    with pytest.raises(verify_release.NotYet):
        serve(b"", 503)
    with pytest.raises(verify_release.Wrong, match="not signed"):
        serve(changed(lambda attestation: attestation["envelope"].update(signature="AA==")))
    # One that verifies and is not the one committed (the verification is passed over here).
    monkeypatch.setattr(check, "verify_wheel", lambda *_: None)
    with pytest.raises(verify_release.Wrong, match="another attestation"):
        serve(changed(lambda attestation: attestation["envelope"].update(signature="AA==")))


def test_the_tag_must_still_name_the_pinned_image(tmp_path: Path) -> None:
    answer = verify_release.Answer(200, {}, b"")
    assert check.tagged(verifier(tmp_path, answer), "image") == "index"
    with pytest.raises(verify_release.Wrong, match="another image"):
        check.tagged(verifier(tmp_path, answer, "sha256:" + "0" * 64), "image")


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> test_verify_release.World:
    """The release as PyPI, the registry and `cosign` answer for it, for `main` to ask. The
    index is the recorded one, so it is its digest that is pinned here."""
    monkeypatch.setattr(test_verify_release, "verify", verify_release)  # its classes, not a copy
    made = test_verify_release.World(RELEASE["version"], signed=True)
    made.provenance[RELEASE["wheel"]] = json.loads(WHEEL)
    made.commit = RELEASE["commit"]
    monkeypatch.setattr(check, "IMAGE_DIGEST", test_verify_release.INDEX)
    monkeypatch.setattr(
        verify_release,
        "Verifier",
        partial(verify_release.Verifier, fetch=made.fetch, run=made.run, sleep=made.slept.append),
    )
    return made


def test_the_full_check_asks_for_everything(
    world: test_verify_release.World, capsys: pytest.CaptureFixture[str]
) -> None:
    assert check.main([]) == 0
    said = capsys.readouterr().out.splitlines()
    assert len(said) == 5 and all(line.startswith("  ok ") for line in said)
    assert said[1].endswith("PyPI serves that provenance")
    assert f"commit {RELEASE['commit']}" in said[4]
    pinned = f"{test_verify_release.IMAGE}@{check.IMAGE_DIGEST}"
    assert [(argv[0], argv[1], argv[-1]) for argv, _ in world.commands] == [
        ("cosign", "verify", pinned),
        ("cosign", "verify-attestation", pinned),
    ]
    for argv, _ in world.commands:
        assert argv[argv.index("--certificate-identity") + 1] == check.IDENTITY.format(
            version=RELEASE["version"]
        )
        assert argv[argv.index("--certificate-oidc-issuer") + 1] == check.ISSUER


def test_the_full_check_fails_where_any_part_does(
    world: test_verify_release.World,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def failed() -> str:
        assert check.main([]) == 1
        (line,) = [line for line in capsys.readouterr().out.splitlines() if "FAILED" in line]
        return line

    world.commit = "0" * 40
    assert f"does not name commit {RELEASE['commit']}" in failed()
    world.commit = RELEASE["commit"]
    for command, what in (("verify", "the signature on"), ("verify-attestation", "the provenance")):
        world.refused = {command}
        assert what in failed()
    world.refused = set()
    world.provenance[RELEASE["wheel"]] = {"attestation_bundles": []}
    assert UPLOAD in failed()
    world.provenance[RELEASE["wheel"]] = json.loads(WHEEL)
    # Another image under the tag, as well signed: nothing is asked of cosign about it.
    monkeypatch.setattr(check, "IMAGE_DIGEST", "sha256:" + "0" * 64)
    world.commands.clear()
    assert "another image" in failed()
    assert not world.commands


def test_ci_runs_the_full_check_with_the_cosign_a_release_is_signed_with() -> None:
    folder = check.ROOT / ".github" / "workflows"
    jobs = yaml.safe_load((folder / "ci.yml").read_text())["jobs"]
    steps = jobs["older-releases"]["steps"]
    (run,) = [step["run"] for step in steps if "check_provenance.py" in step.get("run", "")]
    assert "--offline" not in run
    used = [step for step in steps if "cosign-installer" in step.get("uses", "")]
    release = yaml.safe_load((folder / "release.yml").read_text())["jobs"]
    signing = [
        step
        for job in release.values()
        for step in job["steps"]
        if "cosign-installer" in step.get("uses", "")
    ]
    assert len(used) == 1 and all(
        (step["uses"], step["with"]) == (used[0]["uses"], used[0]["with"]) for step in signing
    )


def test_the_upgrade_drill_binds_the_image_to_the_release_commit_and_digest(
    world: test_verify_release.World,
    tmp_path: Path,
) -> None:
    from tests import test_upgrade_rehearsal as drill

    reader = drill.verifier(tmp_path)
    digest = test_verify_release.INDEX
    assert reader.expected_commit == RELEASE["commit"]
    assert drill.verified_image(reader, digest) == f"{drill.ENGINE}:v{LATEST.version}@{digest}"
    assert [argv[1] for argv, _ in world.commands] == ["verify", "verify-attestation"]
    world.commands.clear()
    for wrong in ("", "latest", "sha256:" + "0" * 64):
        with pytest.raises(verify_release.Wrong, match="digest"):
            drill.verified_image(reader, wrong)
    assert not world.commands
    world.commit = "0" * 40
    with pytest.raises(verify_release.Wrong, match="does not name commit"):
        drill.verified_image(reader, digest)


def test_the_published_drill_rejects_a_local_build_or_the_same_version(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from tests import test_upgrade_rehearsal as drill

    monkeypatch.setattr(drill, "__version__", LATEST.version)
    with pytest.raises(verify_release.Wrong, match="newer"):
        drill.published_candidate(tmp_path, test_verify_release.INDEX)
    monkeypatch.setattr(drill, "__version__", "8.9.1")
    with pytest.raises(verify_release.Wrong, match="checked-out tag"):
        drill.published_candidate(tmp_path, test_verify_release.INDEX)
