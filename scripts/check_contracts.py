# SPDX-License-Identifier: Apache-2.0
"""Check E6 observations independently of their producer, and the HTTP API's compatibility.

Every allowed difference has a precise location, both values (or explicit absence)
and a reason. Equality here is equality of JSON representations, including types,
array order, null versus absent, and false versus zero. No payload is printed.

After that, a separate gate decides conservatively, for each HTTP operation of the release,
that its requests are still accepted and that its clients can read the new responses
(`tests/support/http_inclusion.py`). What it cannot show is listed place by place, with a
reason, in the file the baseline names (`tests/contracts/http-compatibility-0.5.2.json`).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import stat
import subprocess
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))

from tests.support import http_inclusion  # noqa: E402  (standard library only)

BASE = ROOT / "tests" / "contracts"


@dataclass(frozen=True)
class Baseline:
    """One reviewed release's saved evidence, and the reviewed differences of this tree from it.
    The indexes postdate their tags, so each is bound here, apart from the producer."""

    index_sha256: str
    # Each file of exact differences with its digest. None: this tree observes the same.
    transitions: tuple[tuple[str, str], ...]
    # What the HTTP gate cannot show, reviewed place by place, and its digest.
    compatibility: tuple[str, str]


# The latest published release alone: the next one, once reviewed, replaces it here.
BASELINES = {
    "0.5.2": Baseline(
        index_sha256="014b14b17ddaf2aa1e1168ad2c282eda13628c6b108b7070de62fabcc87ea207",
        transitions=(
            (
                "version-findings-pin.json",
                "795702908cf97030cd8ea91666fdadb3f429cfe191ef0754619235937904e136",
            ),
            (
                "engine-6-record.json",
                "07d865767b276fea21c439079aa65ff2ffb62c5224ebc399403d9e27ae917e75",
            ),
            (
                "publication-0.6.0.json",
                "ce149601a48ee45a1b482d0d02cd40c34ee74415d715a5374187782c8e926628",
            ),
        ),
        compatibility=(
            "http-compatibility-0.5.2.json",
            "5dc685b95920d3058f34e3162b5a1b6aceee7c0bf8f35e40dd262381e8767a5e",
        ),
    ),
}
SURFACES = {"agent", "decisions", "events", "http"}
# The release's signed provenance, beside its observations: scripts/check_provenance.py's.
PROVENANCE = "provenance"
LIMIT = 1 << 20
OPENAPI_LIMIT = 4 * LIMIT
Document = dict[str, Any]


def _unique(pairs: list[tuple[str, Any]]) -> Document:
    data: Document = {}
    for key, item in pairs:
        if key in data:
            raise ValueError("duplicate member")
        data[key] = item
    return data


def read(path: Path, expected: str | None = None, limit: int = LIMIT) -> Any:
    """A bounded, regular JSON file. Reject duplicate names, nonfinite numbers and deep trees."""
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                raise ValueError
            raw = handle.read(limit + 1)
        if len(raw) > limit or (expected and hashlib.sha256(raw).hexdigest() != expected):
            raise ValueError
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
        pending = [(data, 0)]
        most = 50_000 * (limit // LIMIT)
        for _ in range(most):
            if not pending:
                return data
            obj, depth = pending.pop()
            if depth > 64 or (isinstance(obj, float) and not math.isfinite(obj)):
                raise ValueError
            if isinstance(obj, list | dict):
                if len(obj) + len(pending) > most:
                    raise ValueError
                children = obj.values() if isinstance(obj, dict) else obj
                pending.extend((child, depth + 1) for child in children)
    except (OSError, ValueError, RecursionError):
        pass
    raise ValueError("missing, changed or invalid contract evidence")


def _inventory(folder: Path, names: set[str], beside: str | None = None) -> None:
    """The folder holds these files and no other, but for one folder (`beside`), where named."""
    expected = {f"{name}.json" for name in names}
    if folder.is_symlink() or not folder.is_dir():
        raise ValueError("missing evidence directory")
    with os.scandir(folder) as files:
        for entry in files:
            if entry.name == beside and entry.is_dir(follow_symlinks=False):
                continue
            if entry.name not in expected or not entry.is_file(follow_symlinks=False):
                raise ValueError("unexpected contract file")
            expected.remove(entry.name)
    if expected:
        raise ValueError("incomplete contract evidence")


def index(version: str, folder: Path | None = None) -> Document:
    """The release's identity and trials, as reviewed."""
    folder = folder or BASE / "releases" / version
    found: Document = read(folder / "index.json", BASELINES[version].index_sha256)
    return found


def release(version: str, folder: Path | None = None) -> Document:
    """The release's four surfaces. `folder`: evidence elsewhere that claims to be them."""
    folder = folder or BASE / "releases" / version
    _inventory(folder, SURFACES | {"index"}, beside=PROVENANCE)
    contracts = index(version, folder)["contracts"]
    return {
        name: read(folder / f"{name}.json", contracts[name]["sha256"]) for name in sorted(SURFACES)
    }


def documents(version: str) -> Document:
    """The release's OpenAPI operations. Each is bound by its digest in the pinned `http.json`."""
    return http_inclusion.unfold(read(BASE / f"openapi-{version}.json", limit=OPENAPI_LIMIT))


def compatible(
    version: str,
    before: Document,
    after: Document,
    new: Document,
    *,
    reviewed: list[Document] | None = None,
) -> None:
    """The release's clients against the candidate's HTTP API. `new`: the candidate's documents."""
    if reviewed is None:
        name, sha = BASELINES[version].compatibility
        reviewed = read(BASE / name, sha)
    try:
        known = {**documents(version), **new}
        http_inclusion.check(before["http"], after["http"], known, reviewed)
    except (KeyError, TypeError, AttributeError) as exc:
        raise ValueError("malformed HTTP contract") from exc


def _canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _delta(old: Any, new: Any, path: tuple[str, ...] = ()) -> Iterator[Document]:
    """Missing sides have no member. An explicit null is a value. Compare arrays in order."""
    if isinstance(old, dict) and isinstance(new, dict):
        for key in sorted(old.keys() | new.keys()):
            here = [*path, key]
            if key not in old:
                yield {"path": here, "after": new[key]}
            elif key not in new:
                yield {"path": here, "before": old[key]}
            else:
                yield from _delta(old[key], new[key], (*path, key))
    elif _canonical(old) != _canonical(new):
        yield {"path": list(path), "before": old, "after": new}


def _rules(changes: list[Document]) -> dict[tuple[str, ...], bytes]:
    rules = {}
    for group in changes:
        if set(group) != {"reason", "fields"} or not group["reason"].strip() or not group["fields"]:
            raise ValueError("empty or unclassified transition")
        for field in group["fields"]:
            path = tuple(field["path"])
            if (
                len(path) < 2
                or path[0] not in SURFACES
                or path in rules
                or any(not part or "*" in part for part in path)
                or set(field) - {"path", "before", "after"}
            ):
                raise ValueError("invalid or duplicate transition")
            rules[path] = _canonical(field)
    return rules


def _location(old: Document, path: tuple[str, ...]) -> str:
    """A pointer into trusted history only. Never display new, caller-controlled keys."""
    keys = []
    for key in path:
        if not isinstance(old, dict) or key not in old:
            keys.append("<new>")
            break
        keys.append(key.replace("~", "~0").replace("/", "~1"))
        old = old[key]
    return ("/" + "/".join(keys))[:200]


def _bindings(data: Document) -> None:
    """Cross-check the observed joins without calling any of the producer's validators."""
    for case in data["decisions"]["cases"].values():
        record = case["record"]
        rows = case["events"]
        if (
            not rows
            or rows[0]["kind"] != "decision.created"
            or any(row["subject"] != record["id"] for row in rows)
            or rows[0]["payload"]["record_sha256"] != hashlib.sha256(_canonical(record)).hexdigest()
            or record["input"] is not None
            or _member_unpaired(record)
        ):
            raise ValueError("invalid decisions record binding")
    events = data["events"]
    rows = events["publication"]
    if events["registry"]["mark"] != "mendari-registry/4":
        raise ValueError("unclassified registry mark")
    kinds = ["agent.submitted", "agent.published", "agent.recalled", "agent.yanked"]
    if [row["kind"] for row in rows] != kinds:
        raise ValueError("unexpected registry event history")
    for i, kind in enumerate(("versions", "yanks")):
        source, statement = rows[i * 2], rows[i * 2 + 1]
        payload = source["payload"]
        subject = f"{payload['agent']}@{payload['version']}"
        if (
            source["subject"] != subject
            or payload["row"]["kind"] != kind
            or payload["row"]["key"] != subject
        ):
            raise ValueError("incorrect private registry event")
        public = {k: payload[k] for k in ("agent", "version")}
        public["source_sha256"] = payload["row"]["sha256"]
        if i == 0:
            public.update(digest=payload["digest"], archive_sha256=payload["archive_sha256"])
        else:
            public["cause"] = "yank"
        if statement["subject"] != subject or statement["payload"] != public:
            raise ValueError("incorrect public registry statement")


RECORD_2 = "mendari.decision-record/2"


def _member_unpaired(record: Document) -> bool:
    """A record holds a replay member exactly as `mendari.decision-record/2` keeps one (from
    mendari-engine/6): an object under `policy_replay`, with that format named. One of the two
    without the other, or another format, is no record either release writes."""
    if "policy_replay" not in record and "record_format" not in record:
        return False
    return record.get("record_format") != RECORD_2 or not isinstance(
        record.get("policy_replay"), dict
    )


def transitions(version: str) -> list[Document]:
    """Every reviewed difference of this tree from the release."""
    return [
        group for name, sha in BASELINES[version].transitions for group in read(BASE / name, sha)
    ]


def compare(before: Document, after: Document, *, changes: list[Document]) -> None:
    if set(before) != SURFACES or set(after) != SURFACES:
        raise ValueError("missing or unknown contract surface")
    rules = _rules(changes)
    for change in _delta(before, after):
        path = tuple(change["path"])
        if rules.pop(path, None) != _canonical(change):
            raise ValueError("unclassified change at " + _location(before, path))
    if rules:
        raise ValueError("stale transition at " + _location(before, next(iter(rules))))
    try:
        for data in (before, after):
            if not all(isinstance(group, dict) and group for group in data.values()):
                raise ValueError("missing or empty observation")
            _bindings(data)
    except (KeyError, TypeError, AttributeError, IndexError) as exc:
        raise ValueError("malformed contract observation") from exc


def _collected(version: str, before: Document) -> None:
    """The saved evidence is what the tag and the published wheel give again, now."""
    from scripts import contract_snapshot

    old: Document = {}
    collected = contract_snapshot.predecessor(version, old)
    if _canonical(collected) != _canonical({"index": index(version), **before}) or _canonical(
        old
    ) != _canonical(documents(version)):
        raise ValueError(
            f"the saved observations of {version} differ from fresh tag and wheel evidence"
        )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--candidate-only",
        action="store_true",
        help="offline comparison only, without re-collecting predecessor evidence",
    )
    mode.add_argument(
        "--compare",
        type=Path,
        metavar="DIR",
        help="compare an existing candidate directory with no imports from the application",
    )
    args = parser.parse_args()
    try:
        saved = {version: release(version) for version in BASELINES}
        if args.compare is not None:
            source = "file comparison only"
            _inventory(args.compare, SURFACES | {"openapi"})
            new = http_inclusion.unfold(read(args.compare / "openapi.json", limit=OPENAPI_LIMIT))
            after = {name: read(args.compare / f"{name}.json") for name in sorted(SURFACES)}
        else:
            from scripts import contract_snapshot

            contract_snapshot.reviewed(BASELINES)
            source = "candidate against saved evidence only"
            if not args.candidate_only:
                source = "each tag, its wheel twice, two SQLite tests and control"
                for version in BASELINES:
                    _collected(version, saved[version])
            new = {}
            after = contract_snapshot.candidate(new)
        for version, before in saved.items():
            try:
                compare(before, after, changes=transitions(version))
                compatible(version, before, after, new)
            except ValueError as exc:
                raise ValueError(f"against {version}: {exc}") from exc
    except (ValueError, OSError, subprocess.SubprocessError, AssertionError) as exc:
        parser.error(str(exc) if type(exc) is ValueError else "contract check failed")
    print(f"E6 observations matched {' and '.join(BASELINES)} ({source}).")
    print("Documented HTTP requests and responses are compatible, or reviewed place by place.")
    print("No full predecessor layout suite, agent, event or record schema, image or replay claim.")


if __name__ == "__main__":
    main()
