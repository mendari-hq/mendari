# SPDX-License-Identifier: Apache-2.0
"""Collect this bridge's default fixture inventory or compare its five fixed SQLite tests."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
import tempfile
import uuid
from collections import Counter
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.path[:0] = [str(ROOT / "src"), str(ROOT)]

from scripts import check_contracts  # noqa: E402
from scripts import previous_suite as previous  # noqa: E402
from tests.support import e6_fixture_inventory as inventory  # noqa: E402
from tests.support import e6_fixture_observer as proof  # noqa: E402
from tests.support import previous_suite as suite  # noqa: E402
from tests.support.e6_fixture_inventory import (  # noqa: E402
    AUDIT,
    EMPTY,
    FILES,
    MEMORY,
    PURE,
    REGISTRY,
    SAMPLE,
    Document,
)
from tests.support.e6_fixture_observer import Child, Open  # noqa: E402
from tests.support.previous_suite import digest  # noqa: E402


def _unique(pairs: list[tuple[str, Any]]) -> Document:
    found = dict(pairs)
    if len(pairs) != len(found):
        raise ValueError("duplicate field in bridge evidence")
    return found


def _read(path: Path) -> Document:
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 64 << 20:
        raise ValueError("missing or invalid bridge evidence file")
    report = json.loads(path.read_bytes(), object_pairs_hook=_unique)
    if not isinstance(report, dict):
        raise ValueError("expected a bridge evidence object")
    return report


def _write(path: Path, report: Document) -> None:
    with path.open("x") as output:
        json.dump(report, output, sort_keys=True, allow_nan=False)
        output.write("\n")


def _run(mode: str, *, sample: bool, revision: int) -> Document:
    with tempfile.TemporaryDirectory() as scratch:
        folder = Path(scratch).resolve()
        ticket = "worker-" + uuid.uuid4().hex
        request = {
            "mode": mode,
            "sample": sample,
            "run_id": uuid.uuid4().hex,
            "ticket": ticket,
            "revision": revision,
        }
        _write(folder / "request.json", request)
        shutil.copyfile(suite.__file__, folder / "_status.py")
        code = f"import sys; sys.path[:0] = {[str(ROOT / 'src'), str(ROOT)]!r}\n"
        code += "from pathlib import Path\nfrom tests.support.e6_fixture_runner import main\n"
        code += "main(Path(sys.argv[1]))"
        result = subprocess.run(
            [sys.executable, "-I", "-B", "-c", code, str(folder)],
            cwd=ROOT,
            env=previous.environment(ROOT, folder),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=300,
        )
        if result.returncode:
            failure = folder / "declaration.json"
            if failure.exists():
                raise ValueError(_read(failure)["error"])
            raise ValueError(f"{mode} pytest process failed (exit {result.returncode})")
        data = _read(folder / "report.json")
        session = data["session"]
        session["controller_returncode"] = result.returncode
        session["final_sessions"] = previous._codes(folder, "session")
        returns = previous._codes(folder, "return")
        session["controller_command"] = returns.pop("controller", None)
        session["worker_returncodes"] = returns
        previous._check_session(session)
        if mode == "collect":
            return data
        report = _read(folder / (ticket + ".json"))
        worker = {
            "ticket": ticket,
            "pid": data["pids"]["gw0"],
            "returncode": session["worker_process_returncodes"]["gw0"],
            "returned": session["worker_returncodes"]["gw0"] == 0,
            "report": report,
        }
        template = None
        if mode == "prepared":
            path = folder / "template.db"
            template = {
                **report["template"],
                "after": hashlib.sha256(path.read_bytes()).hexdigest(),
            }
        return {**request, "session": session, "worker": worker, "template": template}


def _reference(reference: Document, *, sample: bool) -> Document:
    session = reference["session"]
    previous._check_session(session)
    source, collection = session["source"], session["collection"]
    selected, excluded = collection["selected"], collection["deselected"]
    index = reference["inventory"]
    nodes = index["nodes"]
    if (
        session["workers"]
        or session["reports"]
        or reference["pids"]
        or session["fixture_witnesses"] != {}
        or source["writers"] != proof.WRITERS
        or not previous.SHA256.fullmatch(source["environment_sha256"])
        or not selected
        or len(selected) != len(set(selected))
        or set(selected) != nodes.keys()
        or nodes.keys() & excluded.keys()
        or any(not marks or set(marks) - suite.EXCLUDED for marks in excluded.values())
        or inventory.inventory(nodes, index["profiles"], sample=sample) != index
    ):
        raise ValueError("inconsistent bridge collection, fixture profiles or declaration")
    if sample:
        if selected != list(SAMPLE) or excluded or reference["collection_operations"]:
            raise ValueError("unexpected focused collection")
    else:
        modules = sorted(
            p.relative_to(ROOT).as_posix()
            for p in (ROOT / "tests").rglob("*.py")
            if p.name.startswith("test_") or p.name.endswith("_test.py")
        )
        files = {node.partition("::")[0] for node in [*selected, *excluded]}
        if collection["modules"] != modules or sorted(files) != modules:
            raise ValueError("a bridge test module was omitted, empty or added")
    return {
        "scope": "sample" if sample else "default-collection",
        "release_evidence": False,
        "selected": len(selected),
        "deselected": len(excluded),
        "fixture_profiles": len(index["profiles"]),
        "collection_warnings": len(session["warnings"]),
        "unclassified_with_references": dict(
            Counter(
                name
                for row in nodes.values()
                if row["kind"] == "unclassified"
                for name in {n for hints in row["references"].values() for n in hints}
            )
        ),
        "kinds": dict(Counter(row["kind"] for row in nodes.values())),
        "db_target": dict(Counter(row["backend"] or "other" for row in nodes.values())),
        "collection_operations": dict(
            Counter(r["event"] for r in reference["collection_operations"])
        ),
        "inventory_sha256": digest([source, collection, index]),
        "reference_sha256": digest(reference),
    }


def _plan(targets: Document, prepared: bool, revision: int) -> dict[str, tuple[Open | Child, ...]]:
    if (
        set(targets) != {*FILES, EMPTY}
        or len(set(targets.values())) != len(targets)
        or any(
            not re.fullmatch(r"pytest/popen-gw0/test_[a-z_0-9]+/audit\.db", v)
            for v in targets.values()
        )
    ):
        raise ValueError("missing, reused or unexpected private target")
    both = ("engine", "registry")
    before = both if prepared else ()
    plan: dict[str, tuple[Open | Child, ...]] = {
        EMPTY: (Open("engine", targets[EMPTY]),),
        PURE: (),
        MEMORY: (Open("engine", ":memory:1", before, memory=True, engine_layout=revision),),
    }
    for node, kind in FILES.items():
        target = targets[node]
        mounted = both if prepared else (kind,)
        first = Open(kind, target, before, phase="setup", engine_layout=revision)
        again = Open(kind, target, mounted, phase="setup", engine_layout=revision)
        verify = Open(kind, target, mounted, "teardown", read_only=True, engine_layout=revision)
        plan[node] = (first, *((again,) if node == REGISTRY else ()), Child((verify,), "teardown"))
    return {node: plan[node] for node in SAMPLE}


def _fixture_setup(index: Document, nodes: Document) -> None:
    # This fixed, single-worker sample has only session- and function-scoped fixtures.
    # Every declared function fixture must actually run, each session fixture once.
    seen = set()
    for node in SAMPLE:
        profile = index["profiles"][index["nodes"][node]["profile"]]
        expected = []
        for name, (module, function, scope) in profile.items():
            if scope not in ("function", "session"):
                raise ValueError("unexpected shared fixture scope")
            if scope == "session":
                identity = (name, module, function)
                if identity in seen:
                    continue
                seen.add(identity)
            expected.append(name)
        if sorted(nodes[node]["fixtures"]) != sorted(expected):
            raise ValueError(f"unexpected fixture setup for {node}")


def _join(
    run: Document,
    mode: str,
    revision: int,
    identity: str,
    results: Document,
    tickets: set[str],
    index: Document,
) -> Document:
    from tests.support.e6_prepared import reader

    prepared = mode == "prepared"
    worker, template = run["worker"], run["template"]
    observed = worker["report"]
    context = {
        "worker": "gw0",
        "role": "worker",
        "run_id": run["run_id"],
        "ticket": run["ticket"],
        "mode": mode,
        "revision": revision,
        "inventory_sha256": identity,
    }
    expected_raw = [
        {"node": EMPTY, "phase": "call", "event": "sqlite3.connect", "purpose": "mark_of"}
    ]
    if (
        run["mode"] != mode
        or run["sample"] is not True
        or type(run["revision"]) is not int
        or run["revision"] != revision
        or not re.fullmatch("[a-f0-9]{32}", run["run_id"])
        or not re.fullmatch("worker-[a-f0-9]{32}", run["ticket"])
        or run["ticket"] in tickets
        or worker["ticket"] != run["ticket"]
        or type(worker["pid"]) is not int
        or worker["pid"] <= 0
        or digest(observed["context"]) != digest(context)
        or observed["gaps"] != []
        or observed["raw"] != expected_raw
        or any(results[node] != observed["nodes"][node]["phases"] for node in SAMPLE)
    ):
        raise ValueError("unaccounted operation or inconsistent worker identity and phases")
    _fixture_setup(index, observed["nodes"])
    tickets.add(run["ticket"])
    if prepared:
        if (
            not previous.SHA256.fullmatch(template["before"])
            or template != {**observed["template"], "after": template["before"]}
            or set(template["initial"]) != set(proof.WRITERS)
            or any(type(n) is not int or n < 0 for n in template["initial"].values())
        ):
            raise ValueError("different or incomplete private template")
    elif template is not None or "template" in observed:
        raise ValueError("unexpected template on the ordinary run")
    plan = _plan(observed["targets"], prepared, revision)
    # The original proof calls any missing store 'absent', including ordinary fresh opens.
    # Only EMPTY is a creation exception here. All other first reads must change when prepared.
    fresh = (EMPTY,) if prepared else (AUDIT, EMPTY, REGISTRY, MEMORY)
    with reader(revision):
        counts = proof.reconcile(
            worker, plan, no_db=(PURE,), exceptions=tuple((node, "absent") for node in fresh)
        )
    launches = []
    changes = {}
    for ordinal, (node, kind) in enumerate(FILES.items(), 1):
        step = observed["nodes"][node]["steps"][-1]
        child = step["child"]
        ticket = child["ticket"]
        expected = {
            **context,
            "role": "verifier",
            "ordinal": ordinal,
            "node": node,
            "phase": "teardown",
            "parent_ticket": run["ticket"],
            "parent_pid": worker["pid"],
            "ticket": ticket,
        }
        chain = child["report"]["chain"]
        if (
            ticket in tickets
            or not re.fullmatch("child-[a-f0-9]{32}", ticket)
            or step["ticket"] != ticket
            or type(child["pid"]) is not int
            or child["pid"] <= 0
            or child["pid"] == worker["pid"]
            or digest(step["launch"]) != digest(expected)
            or digest(child["report"]["context"]) != digest(expected)
            or child["report"]["gaps"] != []
            or chain["ok"] is not True
            or type(chain["events"]) is not int
            or not previous.SHA256.fullmatch(chain["head"])
        ):
            raise ValueError(f"invalid verifier identity or chain: {node}")
        tickets.add(ticket)
        launches.append(
            {"node": node, "phase": "teardown", "event": "subprocess.Popen", "ticket": ticket}
        )
        changes[kind] = chain["events"] - (template["initial"][kind] if prepared else 0)
    if launches != observed["launches"] or min(changes.values()) <= 0:
        raise ValueError("missing verifier launch or no actual chain growth")
    # The controller received this digest through xdist independently of the scratch file.
    # A second green session has the same outcome digest but a different fixture witness.
    if run["session"]["fixture_witnesses"] != {"gw0": digest(observed)}:
        raise ValueError("missing or mismatched worker fixture witness")
    return {
        "test_opens": counts["opens"] - counts["child_reports"],
        "verifier_opens": counts["child_reports"],
        "chain_events_added": changes,
    }


def compare(
    reference: Document, ordinary: Document, prepared: Document, *, revision: int = 0
) -> Document:
    if type(revision) is not int or revision not in (0, 1) or "inventory" not in reference:
        raise ValueError("invalid bridge reference or trial revision")
    summary = _reference(reference, sample=True)
    tickets: set[str] = set()
    sessions = [run["session"] for run in (ordinary, prepared)]
    results = [previous._results(reference["session"], session, workers=1) for session in sessions]
    if (
        ordinary["run_id"] == prepared["run_id"]
        or results[0] != results[1]
        or sessions[0]["warnings"] != sessions[1]["warnings"]
    ):
        raise ValueError("changed pytest outcomes, warnings or reused run")
    identity = summary["inventory_sha256"]
    first = _join(ordinary, "ordinary", 0, identity, results[0], tickets, reference["inventory"])
    second = _join(
        prepared, "prepared", revision, identity, results[1], tickets, reference["inventory"]
    )
    if first != second:
        raise ValueError("store opens or chain growth differ")
    return {
        **summary,
        "revision": revision,
        "per_run": first,
        "results_sha256": digest(results[0]),
        "warnings": len(sessions[0]["warnings"]),
        "ordinary_sha256": digest(ordinary),
        "prepared_sha256": digest(prepared),
    }


def capture(out: Path, *, sample: bool, revision: int = 0) -> Document:
    if type(revision) is not int or revision not in (0, 1) or (not sample and revision):
        raise ValueError("unsupported bridge trial revision")
    if out.resolve().is_relative_to(ROOT):
        raise ValueError("use a fresh output directory outside the checkout")
    out.mkdir(mode=0o700, parents=True, exist_ok=False)
    before = inventory.inputs(ROOT)
    reference = _run("collect", sample=sample, revision=0)
    _write(out / "collection.json", reference)
    summary = _reference(reference, sample=sample)
    if sample:
        ordinary = _run("ordinary", sample=True, revision=0)
        _write(out / "ordinary.json", ordinary)
        prepared = _run("prepared", sample=True, revision=revision)
        _write(out / "prepared.json", prepared)
        summary = compare(reference, ordinary, prepared, revision=revision)
    if (
        before != inventory.inputs(ROOT)
        or before != reference["session"]["source"]["inputs_sha256"]
    ):
        raise ValueError("bridge sources changed during the run")
    summary["source_sha256"] = before
    _write(out / "summary.json", summary)
    return summary


def check(out: Path, *, against: Path | None = None) -> Document:
    original = _read(out / "summary.json")
    names = {"collection", "summary"}
    if original["scope"] == "sample":
        names.update(("ordinary", "prepared"))
    check_contracts._inventory(out, names)
    reference = _read(out / "collection.json")
    if original["scope"] == "sample":
        summary = compare(
            reference,
            _read(out / "ordinary.json"),
            _read(out / "prepared.json"),
            revision=original["revision"],
        )
    else:
        summary = _reference(reference, sample=False)
    summary["source_sha256"] = inventory.inputs(ROOT)
    if summary["source_sha256"] != reference["session"]["source"]["inputs_sha256"] or digest(
        summary
    ) != digest(original):
        raise ValueError("changed bridge sources or evidence")
    if against is not None:
        full = check(against)
        baseline = _read(against / "collection.json")
        if (
            full["scope"] != "default-collection"
            or reference["session"]["source"] != baseline["session"]["source"]
            or any(
                baseline["inventory"]["nodes"].get(node) != row
                for node, row in reference["inventory"]["nodes"].items()
            )
            or (summary["scope"] != "sample" and full != summary)
        ):
            raise ValueError("disagrees with default bridge collection")
        summary["default_inventory_sha256"] = full["inventory_sha256"]
        observed = summary["selected"] if summary["scope"] == "sample" else 0
        summary["unobserved_default_nodes"] = full["selected"] - observed
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("collect", help="default collection only").add_argument(
        "--out", required=True, type=Path
    )
    sample = commands.add_parser("sample", help="two one-worker runs of five fixed tests")
    sample.add_argument("--out", required=True, type=Path)
    sample.add_argument("--revision", choices=(0, 1), type=int, default=0)
    verify = commands.add_parser("check", help="reconcile saved evidence offline")
    verify.add_argument("out", type=Path)
    verify.add_argument("--against", type=Path, help="also require the same default collection")
    args = parser.parse_args()
    try:
        if args.command == "check":
            summary = check(args.out, against=args.against)
        else:
            summary = capture(
                args.out, sample=args.command == "sample", revision=getattr(args, "revision", 0)
            )
    except ValueError as error:
        parser.error(str(error))
    except (
        KeyError,
        IndexError,
        TypeError,
        AttributeError,
        OSError,
        RecursionError,
        subprocess.SubprocessError,
    ):
        parser.error("incomplete bridge evidence or unavailable output directory")
    print(json.dumps(summary, sort_keys=True))


if __name__ == "__main__":
    main()
