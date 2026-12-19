# SPDX-License-Identifier: Apache-2.0
"""Recheck the four released-suite captures against the tag and the reviewed catalogs.

Use the same isolated host as previous_suite.py. No database is opened here. The tagged
interpreter reports its own exception list. A child launch alone cannot prove a child read: each
launch is accepted by the report its own processes wrote of what they opened
(`previous_suite.check_children`), and the declared reasons stay beside it as a cross-check.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))

from scripts import check_contracts, check_layout_suite  # noqa: E402
from scripts import previous_suite as collector  # noqa: E402
from tests.support import layout_hook  # noqa: E402
from tests.support.e6_fixture_inventory import AUDIT, MEMORY, REGISTRY  # noqa: E402
from tests.support.previous_suite import digest  # noqa: E402

from mendari.core.layout import manifests  # noqa: E402

Document = dict[str, Any]


def newest(mark: str) -> int:
    """The last layout revision this tree knows at that mark: the layout its suite is run on.
    0.6.0's marks have one layout each, so it is the one the release makes itself."""
    return max(revision for _, known, revision in manifests() if known == mark)


def expected(postgres: bool) -> Document:
    """Rebuild the expected objects independently of the template that drove the tests."""
    stores = {}
    for store, mark in collector.release()["writers"].items():
        revision = newest(mark)
        spec: Document = {"mark": mark, "layout": str(revision) if revision else None}
        for backend in ("sqlite", "postgres") if postgres else ("sqlite",):
            spec[backend] = {"objects": dict(manifests()[backend, mark, revision].objects)}
        stores[store] = spec
    return stores


def catalogs(stores: Document, postgres: bool) -> None:
    if stores != expected(postgres):
        raise ValueError("the prepared catalog differs from the reviewed expansion")


def template(path: Path, postgres: bool) -> Document:
    doc = check_contracts.read(path, limit=layout_hook.LIMIT)
    named = f"{path}#{hashlib.sha256(path.read_bytes()).hexdigest()}"
    observed = layout_hook.Template.read(named)
    if observed.document != doc:
        raise ValueError("the layout file changed")
    for store in doc["stores"].values():
        for backend in ("sqlite", "postgres"):
            if backend in store:
                del store[backend]["statements"]
    catalogs(doc["stores"], postgres)
    return observed.summary()


def _unreported(report: Document, records: Document, users: dict[str, set[str]]) -> list[Document]:
    """Group by the published explanations: the launches the tag's hook has no report of. No
    explanation is proof of a child's reads; `children` beside it is what the children read.

    Charge a single launch to its owner. A shared setup can serve two tests with
    different declarations, or be reached by two paths from the same test.
    """
    groups: dict[tuple[str, ...], Document] = {}
    for owner, nodes in users.items():
        if not nodes:
            raise ValueError("orphan child launch")
        reasons = tuple(sorted({report["declared"][node][1] for node in nodes}))
        group = groups.setdefault(
            reasons, {"launches": 0, "shared": 0, "owners": 0, "users": set()}
        )
        case = records[owner]
        count = case["children"] - case.get("observed_children", 0)
        group["launches"] += count
        if owner in report["fixtures"]:
            group["shared"] += count
        group["owners"] += 1
        group["users"].update(nodes)
    return [
        {
            "reasons": list(reasons),
            "launches": group["launches"],
            "shared": group["shared"],
            "owners": group["owners"],
            "nodes": len(group["users"]),
        }
        for reasons, group in sorted(groups.items())
    ]


def observations(report: Document) -> Document:
    # Count each shared fixture once. Attribute its missing child evidence to every
    # dependent node separately so it can be investigated by name.
    records = report["nodes"] | report["fixtures"]
    launches = sum(row["children"] for row in records.values())
    observed = sum(row.get("observed_children", 0) for row in records.values())
    users: dict[str, set[str]] = {
        owner: set()
        for owner, row in records.items()
        if row["children"] != row.get("observed_children", 0)
    }
    missing = []
    for node, case in report["nodes"].items():
        full = layout_hook.with_fixtures(case, records)
        if full["children"] != full["observed_children"]:
            if node not in report["declared"]:
                raise ValueError("undeclared test with unreported child")
            for owner in {node, *full["fixtures"]}:
                if owner in users:
                    users[owner].add(node)
            missing.append(node)
    return {
        "template_opens": {
            key.removesuffix(" template"): count
            for key, count in report["opens"].items()
            if key.endswith(" template")
        },
        "prepared": report["prepared"],
        "opens": sum(report["opens"].values()),
        "catalog_reads": sum(item["reads"] for item in report["catalogs"].values()),
        "launches": launches,
        "child_reports": observed,
        "children_without_reports": launches - observed,
        "nodes_without_child_reports": sorted(missing),
        "unreported_launches": _unreported(report, records, users),
    }


def witnesses(report: Document, postgres: bool) -> dict[str, int]:
    """A passing file and memory case, and both PostgreSQL stores on a paired run."""
    required = {MEMORY: "sqlite engine template"}
    for backend in ("sqlite", "postgres") if postgres else ("sqlite",):
        for node, store in ((AUDIT, "engine"), (REGISTRY, "registry")):
            required[node.replace("[sqlite]", f"[{backend}]")] = f"{backend} {store} template"
    records = report["nodes"] | report["fixtures"]
    observed = {}
    for node, key in required.items():
        if report["assignments"].get(node) != "ordinary-store":
            raise ValueError(f"missing ordinary witness: {node}")
        row = layout_hook.with_fixtures(report["nodes"][node], records)
        count = row["opens"].get(key, 0)
        if not count or not row["prepared"] or row["outcome"] != "passed":
            raise ValueError(f"missing prepared write witness: {node}")
        observed[node] = count
    return observed


def _cell(
    folder: Path,
    modules: list[str],
    workers: int,
    postgres: bool,
    wanted: Document | None,
    declarations: str,
    same_source: Document | None = None,
) -> tuple[Document, Document, list[Document]]:
    def raw(name: str) -> Document:
        result: Document = check_contracts.read(folder / f"{name}.json", limit=128 << 20)
        return result

    reference = raw("collection")
    collector.check_inventory(reference, modules)
    if reference["source"]["postgres_configured"] is not postgres:
        raise ValueError("unexpected predecessor database selection")
    if same_source is not None and reference["source"] != same_source:
        raise ValueError("ordinary and expanded runs used different interpreters or dependencies")
    runs = [collector.read_run(folder, number, 128 << 20) for number in (1, 2)]
    rebuilt = collector.compare(reference, runs, workers=workers, layout=wanted)
    if reference["warnings"] or rebuilt["warnings"]:
        raise ValueError("unexpected predecessor warnings")
    if digest(rebuilt) != digest(check_contracts.read(folder / "summary.json")):
        raise ValueError("the saved summary disagrees with the raw observations")
    readings = []
    if wanted is not None:
        mode = str(newest(collector.release()["writers"]["engine"]))
        for run in runs:
            check_layout_suite.check_coverage(
                run["layout"], wanted, mode, postgres=postgres, declarations_sha256=declarations
            )
            report = run["layout"]
            readings.append(
                {
                    **observations(report),
                    "witnesses": witnesses(report, postgres),
                    # What each launch's processes reported reading, from inside them.
                    "children": collector.check_children(run, wanted),
                }
            )
    return reference["source"], rebuilt, readings


def pair(
    ordinary: Path,
    expanded: Path,
    *,
    modules: list[str],
    workers: int,
    postgres: bool,
    wanted: Document,
    declarations: str,
) -> Document:
    source, base, _ = _cell(ordinary, modules, workers, postgres, None, declarations)
    _, trial, readings = _cell(expanded, modules, workers, postgres, wanted, declarations, source)
    collector.check_ordinary(trial, base)
    return {
        "source": source,
        "ordinary_sha256": digest(base),
        "expanded_sha256": digest(trial),
        "template_sha256": wanted["sha256"],
        "stores": wanted["stores"],
        "observations": readings,
        "cohorts": trial["layout"]["cohorts"],
        # The test a reviewed rule ran again in a run, why, and how each attempt ended.
        "reruns": {
            name: found["reruns"]
            for name, found in (("ordinary", base), ("expanded", trial))
            if "reruns" in found
        },
        "assignments_sha256": trial["layout"]["assignments_sha256"],
        **{
            k: trial[k]
            for k in (
                "collection_sha256",
                "results_sha256",
                "passed",
                "skipped",
                "selected",
                "deselected",
                "repetitions",
                "warnings",
                "workers",
            )
        },
    }


def tagged_exceptions(root: Path) -> str:
    """Use the tag's JSON and Python declarations, including its own cohort vocabulary."""
    with tempfile.TemporaryDirectory() as home:
        result = subprocess.run(
            [
                str(root / ".venv/bin/python"),
                "-I",
                "-B",
                "-c",
                "import sys,json; sys.path.insert(0,'.'); "
                "from tests.support.layout_hook import declared; "
                "print(json.dumps(declared(),sort_keys=True))",
            ],
            cwd=root,
            env=collector.environment(root, Path(home)),
            capture_output=True,
            check=True,
            timeout=60,
        )
    declared = json.loads(result.stdout)
    if not isinstance(declared, dict) or not declared:
        raise ValueError("missing tagged exception inventory")
    return digest(declared)


def check(root: Path, folder: Path, workers: int) -> Document:
    modules = collector.checkout(root)
    declarations = tagged_exceptions(root)
    cases = {}
    for name, postgres in (("sqlite", False), ("paired", True)):
        cases[name] = pair(
            folder / f"{name}-ordinary",
            folder / f"{name}-expanded",
            modules=modules,
            workers=workers,
            postgres=postgres,
            wanted=template(folder / f"{name}-proposed.json", postgres),
            declarations=declarations,
        )
    if cases["sqlite"]["collection_sha256"] != cases["paired"]["collection_sha256"]:
        raise ValueError("database runs collected different tests")
    if {**cases["sqlite"]["source"], "postgres_configured": True} != cases["paired"]["source"]:
        raise ValueError("database runs used different interpreters or dependencies")
    if collector.checkout(root) != modules:
        raise ValueError("changed predecessor checkout")
    return {
        "format": "mendari.released-layout/1",
        "release": collector.release(),
        "modules": len(modules),
        "declarations_sha256": declarations,
        "cases": cases,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--checkout", type=Path, required=True)
    parser.add_argument("--reports", type=Path, required=True)
    parser.add_argument("--workers", type=int, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    try:
        results = check(args.checkout.resolve(), args.reports.resolve(), args.workers)
        with args.out.open("x") as out:
            print(json.dumps(results, indent=2, sort_keys=True), file=out)
    except (KeyError, ValueError, TypeError, OSError, subprocess.SubprocessError) as error:
        parser.error(f"could not verify released layout evidence: {error}")


if __name__ == "__main__":
    main()
