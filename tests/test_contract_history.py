# SPDX-License-Identifier: Apache-2.0
"""E6 phase 0. The predecessor cannot be replaced by the tree comparing itself."""

from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from scripts import check_contracts as check
from scripts import contract_snapshot as snapshot

from mendari import __version__
from mendari.core import clock, ids
from mendari.core.audit import ENGINE_SCHEMA
from mendari.hub import registry
from mendari.hub.registry import REGISTRY_SCHEMA
from tests.support import contract_probe
from tests.support.http_inclusion import fold
from tests.support.older import RELEASES

HERE = Path(__file__).parent / "contracts"
(VERSION,) = check.BASELINES
RELEASE = HERE / "releases" / VERSION
IDENTITY = {
    "0.6.0": (
        "05a796d26751cf99997bf296b8240bc7e5f67bcc",
        "cb704e4e4395ab51c1ed9d5250a1cec3bc61dc7d",
    ),
}


def test_stable_is_chosen_in_version_order_even_on_an_unbumped_development_tree() -> None:
    assert snapshot.stable(["0.5.0", "0.11.0rc1", "0.10.0", "0.9.1"]) == "0.10.0"
    assert snapshot.stable(RELEASES) == VERSION
    with pytest.raises(ValueError):
        snapshot.stable(["1.0.0a1"])


def test_the_release_tested_against_is_the_one_reviewed_and_no_other_is_kept(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A newer pin needs a review before anything compares, and evidence of its own."""
    assert set(check.BASELINES) == set(snapshot.PREDECESSORS) == set(IDENTITY)
    assert {p.name for p in (HERE / "releases").iterdir()} == set(IDENTITY)
    assert set(IDENTITY) == set(RELEASES)
    snapshot.reviewed(check.BASELINES)
    prefix, _, patch = VERSION.rpartition(".")
    later = replace(RELEASES[VERSION], version=f"{prefix}.{int(patch) + 1}")
    for other in (set(), {later.version}, {VERSION, later.version}):
        with pytest.raises(ValueError, match="review the predecessor"):
            snapshot.reviewed(other)
    monkeypatch.setitem(RELEASES, later.version, later)
    for refused in (lambda: snapshot.reviewed(check.BASELINES), snapshot.identity):
        with pytest.raises(ValueError, match="review the predecessor"):
            refused()
    with pytest.raises(ValueError, match="review the predecessor"):
        snapshot.check_pin(later)


def test_the_tag_and_the_wheel_are_both_bound_before_running_a_driver(tmp_path: Path) -> None:
    release = RELEASES[VERSION]
    with pytest.raises(ValueError, match="tag"):
        snapshot.identity(tmp_path, VERSION)
    for changed in (
        replace(release, sha256="0" * 64),
        replace(release, uploaded="2026-12-12T05:00:00Z"),
        replace(release, mark="mendari-engine/5"),
        replace(release, url="https://example.invalid/other.whl"),
    ):
        with pytest.raises(ValueError, match="release"):
            snapshot.check_pin(changed)
    wheel = tmp_path / release.wheel
    wheel.write_bytes(b"imports as the right version")
    with pytest.raises(ValueError, match="wheel"):
        snapshot.verify_wheel(wheel, release)


def test_the_release_contains_observations_with_an_immutable_identity() -> None:
    saved = check.release(VERSION)
    index = json.loads((RELEASE / "index.json").read_bytes())
    meta = index["release"]
    assert meta["version"] == VERSION
    assert (meta["commit"], meta["tree"]) == IDENTITY[VERSION]
    assert meta["sha256"] == RELEASES[VERSION].sha256
    assert meta["uploaded"] == RELEASES[VERSION].uploaded
    assert meta["layout_hook"] is True
    assert meta["image_verification"] == "not checked"
    assert set(saved) == {"agent", "decisions", "events", "http"}
    for surface in saved:
        entry = index["contracts"][surface]
        assert entry["evidence"] == "observations"
        assert all(entry[field] for field in ("producer", "consumer", "direction"))
        assert (
            entry["sha256"]
            == hashlib.sha256((RELEASE / f"{surface}.json").read_bytes()).hexdigest()
        )


@pytest.mark.parametrize("change", ["byte", "digest", "substitute", "extra", "missing", "symlink"])
def test_a_rewritten_or_incomplete_release_is_not_a_baseline(tmp_path: Path, change: str) -> None:
    folder = tmp_path / "release"
    shutil.copytree(RELEASE, folder)
    path = folder / "agent.json"
    if change == "byte":
        path.write_bytes(path.read_bytes() + b" ")
    elif change == "digest":
        path.write_bytes(b"{}\n")
        index = json.loads((folder / "index.json").read_bytes())
        index["contracts"]["agent"]["sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
        (folder / "index.json").write_bytes(snapshot.encode(index))
    elif change == "substitute":
        shutil.copyfile(RELEASE / "agent.json", folder / "events.json")
    elif change == "extra":
        (folder / "surprise.json").write_bytes(b"{}")
    else:
        path.unlink()
        if change == "symlink":
            path.symlink_to(RELEASE / path.name)
    with pytest.raises(ValueError):
        check.release(VERSION, folder)


@pytest.mark.parametrize(
    "body",
    [
        b'{"x":1,"x":2}',
        b'{"x":NaN}',
        b'{"x":1e999}',
        b"[" * 2000 + b"]" * 2000,
        b'{"invented":"private-sentinel"}' + b" " * (2 << 20),
    ],
)
def test_bad_evidence_is_bounded_and_never_printed(tmp_path: Path, body: bytes) -> None:
    path = tmp_path / "input"
    path.write_bytes(body)
    with pytest.raises(ValueError) as exc:
        check.read(path)
    assert "private-sentinel" not in str(exc.value)


def test_capture_never_overwrites_an_existing_release(tmp_path: Path) -> None:
    protected = tmp_path / "index.json"
    protected.write_bytes(b"keep")
    with pytest.raises(FileExistsError):
        snapshot.write(tmp_path, {"index": {"old": False}})
    assert protected.read_bytes() == b"keep"


def moved(saved: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """A later tree that answers another status, has a route more and one fewer, and the list
    that reviews exactly that."""
    later = deepcopy(saved)
    retry = later["http"]["retry"]
    before = retry["GET /fhir/metadata"]["status"]
    retry["GET /fhir/metadata"]["status"] = 299
    retry["GET /new"] = {"policy": "natural"}
    gone = retry.pop("GET /api/audit/{decision_id}")
    at = ["http", "retry"]
    fields = [
        {"path": [*at, "GET /fhir/metadata", "status"], "before": before, "after": 299},
        {"path": [*at, "GET /new"], "after": {"policy": "natural"}},
        {"path": [*at, "GET /api/audit/{decision_id}"], "before": gone},
    ]
    return later, [{"reason": "Synthetic.", "fields": fields}]


def test_an_unreviewed_delta_or_a_stale_exception_never_passes() -> None:
    saved = check.release(VERSION)
    later, changes = moved(saved)
    check.compare(saved, later, changes=changes)
    with pytest.raises(ValueError, match=r"stale|transition"):
        check.compare(saved, saved, changes=changes)
    with pytest.raises(ValueError, match="unclassified change"):
        check.compare(saved, later, changes=[])
    for field in changes[0]["fields"]:
        kept = [f for f in changes[0]["fields"] if f is not field]
        with pytest.raises(ValueError, match="unclassified change"):
            check.compare(saved, later, changes=[{**changes[0], "fields": kept}])


def test_a_file_of_reviewed_differences_is_bound_by_its_digest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reviewed difference is read from a pinned file."""
    _, changes = moved(check.release(VERSION))
    path = tmp_path / "changes.json"
    path.write_bytes(snapshot.encode(changes))
    sha = hashlib.sha256(path.read_bytes()).hexdigest()
    monkeypatch.setattr(check, "BASE", tmp_path)
    pinned = replace(check.BASELINES[VERSION], transitions=(("changes.json", sha),))
    monkeypatch.setitem(check.BASELINES, VERSION, pinned)
    assert check.transitions(VERSION) == changes
    path.write_bytes(path.read_bytes() + b" ")
    with pytest.raises(ValueError):
        check.transitions(VERSION)


def test_the_publication_transition_is_only_the_registry_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Recreate both row digests by changing only the version in the registry metadata."""
    observed = []
    metadata = []
    # Immediately after publication the two versions coincide. Give each
    # observation a fresh store even then, so neither can reuse the other's rows.
    for label, version in (("released", VERSION), ("candidate", __version__)):
        target = tmp_path / f"{label}.db"
        with (
            monkeypatch.context() as patch,
            ids.seeded(700),
            clock.override(
                utc=lambda: datetime(2026, 12, 12, tzinfo=UTC),
                monotonic=lambda: 0.0,
                chain_uses_clock=True,
                process_wide=True,
            ),
        ):
            patch.setattr(registry, "__version__", version)
            # The isolated contract probe runs the registry's default regression check.
            patch.delenv("MENDARI_REGISTRY_REGRESSION", raising=False)
            observed.append(contract_probe._publication(target))
        with closing(sqlite3.connect(target)) as db:
            (row,) = db.execute("SELECT metadata FROM hub_versions").fetchall()
            metadata.append(json.loads(row[0]))
    before, after = observed
    assert before == check.release(VERSION)["events"]["publication"]
    assert metadata[0]["engine_release"] == VERSION
    assert metadata[1] == {**metadata[0], "engine_release": __version__}
    reviews = [
        review
        for review in check.transitions(VERSION)
        if any(field["path"] == ["events", "publication"] for field in review["fields"])
    ]
    if __version__ == VERSION:
        assert after == before and reviews == []
        return
    expected = deepcopy(before)
    digest = after[0]["payload"]["row"]["sha256"]
    assert digest != before[0]["payload"]["row"]["sha256"]
    expected[0]["payload"]["row"]["sha256"] = expected[1]["payload"]["source_sha256"] = digest
    assert after == expected
    (review,) = reviews
    assert review["fields"] == [
        {"path": ["events", "publication"], "before": before, "after": after}
    ]


def test_the_template_trial_ran_on_the_release_with_its_own_refusal() -> None:
    (control,) = check.index(VERSION)["layout"]["control"].values()
    assert (control["result"], control["events_after"]) == ("layout refused", 0)


def test_the_local_candidate_is_a_separate_producer(tmp_path: Path) -> None:
    documents: dict[str, Any] = {}
    candidate: dict[str, Any] = snapshot.candidate(documents)
    saved = check.release(VERSION)
    changes = check.transitions(VERSION)
    for store, released, mark, kinds in (
        ("engine", "mendari-engine/6", ENGINE_SCHEMA.mark, 65),
        ("registry", REGISTRY_SCHEMA.mark, REGISTRY_SCHEMA.mark, 29),
    ):
        assert saved["events"][store]["mark"] == released
        assert candidate["events"][store]["mark"] == mark
        assert len(saved["events"][store]["kinds"]) == kinds
    report, findings, *reasons = candidate["events"]["engine"]["compatible"]
    assert report["document"] == "written_rounds.report" and len(report["keys"]) == 5
    assert findings["document"] == "store_versions.validation" and len(findings["keys"]) == 4
    assert [(entry["kind"], entry["values"]) for entry in reasons] == [
        (kind, {"reason": ["text_erased"]}) for kind in ("action.resolved", "action.proposed")
    ]
    check.compare(saved, candidate, changes=changes)

    # A difference is refused even in an inactive dispatch flag or compatibility metadata.
    changed = deepcopy(candidate)
    changed["events"]["engine"]["compatible"][0]["keys"].append("other")
    with pytest.raises(ValueError, match="unclassified change"):
        check.compare(saved, changed, changes=changes)
    changed = deepcopy(candidate)
    flags = changed["http"]["retry"]["POST /api/store/uploads"]
    flags["registry"] = not flags["registry"]
    with pytest.raises(ValueError, match="unclassified change"):
        check.compare(saved, changed, changes=changes)
    changed = deepcopy(candidate)
    changed["http"]["permissions"]["GET /api/log/archive"]["viewer"] = ["memberships"]
    with pytest.raises(ValueError, match="unclassified change"):
        check.compare(saved, changed, changes=changes)

    # A second, standard-library-only process compares files. No candidate
    # interpreter, test imports or release installation are needed in this mode.
    folder = tmp_path / "candidate"
    snapshot.write(folder, {**candidate, "openapi": fold(documents)})
    command = [sys.executable, "-I", "-S", check.__file__, "--compare", str(folder)]
    clean = subprocess.run(command, cwd=tmp_path, capture_output=True, timeout=15)
    assert clean.returncode == 0
    path = folder / "http.json"
    changed = json.loads(path.read_bytes())
    changed["probes"]["smart"]["challenge"] = "private-sentinel"
    path.write_bytes(snapshot.encode(changed))
    refused = subprocess.run(command, cwd=tmp_path, capture_output=True, timeout=15)
    assert refused.returncode != 0 and b"/http/probes/smart/challenge" in refused.stderr
    assert b"private-sentinel" not in refused.stderr + refused.stdout
