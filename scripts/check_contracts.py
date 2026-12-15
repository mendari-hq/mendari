# SPDX-License-Identifier: Apache-2.0
"""Check E6 observations independently of their producer, and the HTTP API's compatibility.

Every allowed difference has a precise location, both values (or explicit absence)
and a reason. Equality here is equality of JSON representations, including types,
array order, null versus absent, and false versus zero. No payload is printed.

After that, a separate gate decides conservatively, for each HTTP operation of the release,
that its requests are still accepted and that its clients can read the new responses
(`tests/support/http_inclusion.py`). What it cannot show is listed place by place, with a
reason, in `tests/contracts/http-compatibility.json`.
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
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))

from tests.support import http_inclusion  # noqa: E402  (standard library only)

BASE = ROOT / "tests" / "contracts"
RELEASE = BASE / "releases" / "0.5.0"
# This first index postdates the tag. Bind it separately from the producer.
INDEX_SHA256 = "2c472e65c8acb61b3acdd069cf978ba0f70c6b10518828e96869bbf5f17a34c4"
TRANSITION_SHA256 = "d6ecb99d4e70563135d45a884120e62659dfad108a00be1dc259e5385356bd6f"
READINESS_SHA256 = "a546fafe491ec122fcf663d6598d1892d437966c230aeea563c6c67ed7688c1a"
WRITES_SHA256 = "efeb12b9200dc864fc87407541aa8fabce70bf6148229c4e5ae3f24bb2a3e3cb"
COMPATIBILITY_SHA256 = "3552925f54261bcfd8ecbf64382458ae98847189851c17edbfa98aa0a85ee2ff"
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


def release(folder: Path = RELEASE) -> Document:
    _inventory(folder, SURFACES | {"index"}, beside=PROVENANCE)
    index = read(folder / "index.json", INDEX_SHA256)
    return {
        name: read(folder / f"{name}.json", index["contracts"][name]["sha256"])
        for name in sorted(SURFACES)
    }


def documents() -> Document:
    """The release's OpenAPI operations. Each is bound by its digest in the pinned `http.json`."""
    return http_inclusion.unfold(read(BASE / "openapi-0.5.0.json", limit=OPENAPI_LIMIT))


def compatible(
    before: Document, after: Document, new: Document, *, reviewed: list[Document] | None = None
) -> None:
    """The release's clients against the candidate's HTTP API. `new`: the candidate's documents."""
    if reviewed is None:
        reviewed = read(BASE / "http-compatibility.json", COMPATIBILITY_SHA256)
    try:
        known = {**documents(), **new}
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
            or "policy_replay" in record
        ):
            raise ValueError("invalid decisions record binding")
    events = data["events"]
    rows = events["publication"]
    if events["registry"]["mark"] not in ("mendari-registry/3", "mendari-registry/4"):
        raise ValueError("unclassified registry mark")
    current = events["registry"]["mark"] == "mendari-registry/4"
    private = (
        ["agent.submitted", "agent.recalled"] if current else ["agent.published", "agent.yanked"]
    )
    kinds = [private[0], "agent.published", private[1], "agent.yanked"] if current else private
    if [row["kind"] for row in rows] != kinds:
        raise ValueError("unexpected registry event history")
    for i, kind in enumerate(("versions", "yanks")):
        source = rows[i * 2 if current else i]
        payload = source["payload"]
        subject = f"{payload['agent']}@{payload['version']}"
        if (
            source["subject"] != subject
            or payload["row"]["kind"] != kind
            or payload["row"]["key"] != subject
        ):
            raise ValueError("incorrect private registry event")
        if current:
            statement = rows[i * 2 + 1]
            public = {k: payload[k] for k in ("agent", "version")}
            public["source_sha256"] = payload["row"]["sha256"]
            if i == 0:
                public.update(digest=payload["digest"], archive_sha256=payload["archive_sha256"])
            else:
                public["cause"] = "yank"
            if statement["subject"] != subject or statement["payload"] != public:
                raise ValueError("incorrect public registry statement")


def compare(before: Document, after: Document, *, changes: list[Document] | None = None) -> None:
    if set(before) != SURFACES or set(after) != SURFACES:
        raise ValueError("missing or unknown contract surface")
    if changes is None:
        changes = [
            *read(BASE / "registry-4.json", TRANSITION_SHA256),
            *read(BASE / "paired-readiness.json", READINESS_SHA256),
            *read(BASE / "guarded-writes.json", WRITES_SHA256),
        ]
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
        before = release()
        if args.compare is not None:
            source = "file comparison only"
            _inventory(args.compare, SURFACES | {"openapi"})
            new = http_inclusion.unfold(read(args.compare / "openapi.json", limit=OPENAPI_LIMIT))
            after = {name: read(args.compare / f"{name}.json") for name in sorted(SURFACES)}
        else:
            from scripts import contract_snapshot

            source = "candidate against saved evidence only"
            if not args.candidate_only:
                source = "tag, wheel twice, two SQLite tests and control"
                old: Document = {}
                collected = contract_snapshot.predecessor(old)
                index = read(RELEASE / "index.json", INDEX_SHA256)
                if _canonical(collected) != _canonical({"index": index, **before}) or _canonical(
                    old
                ) != _canonical(documents()):
                    raise ValueError(
                        "released observations differ from fresh tag and wheel evidence"
                    )
            new = {}
            after = contract_snapshot.candidate(new)
        compare(before, after)
        compatible(before, after, new)
    except (ValueError, OSError, subprocess.SubprocessError, AssertionError) as exc:
        parser.error(str(exc) if type(exc) is ValueError else "contract check failed")
    print(f"E6 observations matched ({source}). Engine /5, registry /3 to /4.")
    print("Documented HTTP requests and responses are compatible, or reviewed place by place.")
    print("No full predecessor layout suite, agent, event or record schema, image or replay claim.")


if __name__ == "__main__":
    main()
