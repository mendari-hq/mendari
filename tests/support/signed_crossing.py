# SPDX-License-Identifier: Apache-2.0
"""The signed return's proof, for a tree whose writer marks are past the release's: that the
published, signed release was fenced and refused by this tree's migration, and served again by a
restore (`tests/support/released_layout.py`, `cross`), saved beside the release's other evidence.

    MENDARI_SITE_E2E=1 MENDARI_SIGNED_CROSSING=write uv run pytest -n0 -p no:cacheprovider \\
      tests/test_upgrade_rehearsal.py -k signed_release_across_the_mark

writes it, from a clean checkout, with Docker and cosign. Nothing else does, and nobody edits it.
The candidate is this tree's local build, which is signed by nobody: the proof says so, names its
commit, and is bound to what migrates and fences a store (`SOURCES`), not to the whole tree, so
that the release commit, which changes the version, does not undo it. Both images signed are
rehearsed after publication (MENDARI_REHEARSAL_DIGEST)."""

from __future__ import annotations

import hashlib
import json
import os
import platform
import subprocess
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import mendari
from tests.support import writer_pin

ROOT = Path(__file__).resolve().parents[2]
FORMAT = "mendari.signed-crossing-rehearsal/1"
WRITE = "MENDARI_SIGNED_CROSSING"
# What decides how a store is migrated, recognised, fenced and refused.
SOURCES = (
    "src/mendari/core/audit/_schema.py",
    "src/mendari/core/db.py",
    "src/mendari/core/layout.py",
    "src/mendari/core/layouts.json",
    "src/mendari/core/migration.py",
    "src/mendari/hub/registry.py",
)


def path(release: str) -> Path:
    return ROOT / "notes/plans/e6-trials" / f"released-{release}" / "signed-crossing.json"


def sources() -> dict[str, str]:
    return {name: hashlib.sha256((ROOT / name).read_bytes()).hexdigest() for name in SOURCES}


def problem(
    evidence: Mapping[str, Any] | None,
    release: Mapping[str, Any],
    marks: Mapping[str, str],
    version: str,
    now: Mapping[str, str],
) -> str:
    """Why a tree writing `marks` at `version` lacks the proof its release needs, or nothing. At
    the release's own marks there is nothing to prove. Past them the proof names these marks at
    every commit, and at the commit that makes them a release, whose version is no longer the
    release's, it was made with the very files that migrate a store (`now`)."""
    if marks == release["writers"]:
        return ""
    if evidence is None:
        if version == release["version"]:
            return ""
        return "New writer marks require the signed migration, refusal and restore rehearsal."
    if evidence["writers"] != {"from": release["writers"], "to": marks}:
        return "The signed crossing was rehearsed for other writer marks: run it again."
    if version != release["version"] and evidence["candidate"]["sources_sha256"] != now:
        return "What migrates a store changed since the signed crossing: run it again."
    return ""


def _git(*arguments: str) -> str:
    return subprocess.check_output(["git", *arguments], cwd=ROOT, text=True).strip()


def write(
    release: Mapping[str, Any], *, image: str, candidate: str, postgres: str, runs: list[Any]
) -> Path:
    """Saved only from a clean checkout, whose commit the candidate image was built from."""
    to = path(release["version"])
    changed = [
        line
        for line in _git("status", "--porcelain").splitlines()
        if not line.endswith(str(to.relative_to(ROOT)))
    ]
    assert not changed, f"the proof names a commit, and the checkout differs from it: {changed}"
    cosign = json.loads(subprocess.check_output(["cosign", "version", "--json"], text=True))
    said = {
        "format": FORMAT,
        "date_utc": time.strftime("%Y-%m-%d", time.gmtime()),
        "platform": f"linux/{'arm64' if platform.machine() == 'arm64' else 'amd64'}",
        "cosign": cosign["gitVersion"].removeprefix("v"),
        "tag": release["tag"],
        "commit": release["commit"],
        "image": image,
        "postgres": postgres,
        "writers": {"from": release["writers"], "to": writer_pin.marks()},
        "candidate": {
            "signed": False,
            "version": mendari.__version__,
            "commit": _git("rev-parse", "HEAD"),
            "source_tree": _git("rev-parse", "HEAD:src/mendari"),
            "image_digest": candidate.rpartition("@")[2],
            "sources_sha256": sources(),
        },
        "runs": runs,
    }
    to.write_text(json.dumps(said, indent=2, sort_keys=True) + "\n")
    return to


def writing() -> bool:
    given = os.environ.get(WRITE, "")
    assert given in ("", "write"), f"{WRITE} is unset or write"
    return given == "write"
