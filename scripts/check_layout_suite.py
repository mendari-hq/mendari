# SPDX-License-Identifier: Apache-2.0
"""Exercise a candidate's default suite before releasing the layout hook.

Each runner observes its own complete collection and session. Only counts and
digests leave the runner. A tagged predecessor still needs previous_suite.py.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from functools import partial
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))

from scripts import check_contracts  # noqa: E402
from scripts import previous_suite as collector  # noqa: E402
from tests.support import layout_hook, writer_pin  # noqa: E402
from tests.support.previous_suite import digest  # noqa: E402

BACKENDS = ("sqlite", "postgres")
MODES = ("ordinary", "0", "1")
POOLER_CASE = (
    "tests/test_migration_preflight.py::"
    "test_a_pooler_and_direct_connection_can_prove_the_same_live_target[pooler]"
)
Document = dict[str, Any]
MOUNTED_COMMANDS = {
    # Seed and rebuild in each opening order, then verify two independent copies.
    "tests/test_bench_mounted.py::"
    "test_only_disposable_copies_escape_and_a_failed_consumer_is_cleaned": 6,
    # A change in registry input must be detected at the first rebuild.
    "tests/test_bench_mounted.py::test_changing_just_the_registry_stream_stops_before_handoff": 2,
}
SHARED_COMMANDS = (
    "tests/test_mcp.py::test_mendari_mcp_answers_every_message_whatever_one_holds",
    "tests/test_bounded_re2.py::test_a_deployment_without_bounded_agents_never_imports_re2",
    "tests/test_load_stalls.py::"
    "test_each_processs_stalls_reach_the_driver_and_each_answer_says_when_it_was_seen",
    "tests/test_telemetry_canary.py::"
    "test_a_deployments_own_providers_are_given_mendaris_signals_and_no_others",
)


def environment(home: Path, *, postgres: bool) -> dict[str, str]:
    """Candidate CI adds the pooler and the lock check only on disposable Postgres."""
    env = collector.environment(ROOT, home, postgres=postgres)
    if postgres:
        direct = urlsplit(env["MENDARI_TEST_DATABASE_URL"])
        pool = os.environ.get("MENDARI_TEST_POOLER_URL", "")
        if not collector.LOCAL_DATABASE.fullmatch(pool) or urlsplit(pool).port == direct.port:
            raise ValueError("use a distinct loopback pooler for mendari_test")
        env.update(MENDARI_TEST_POOLER_URL=pool, MENDARI_LOCK_RATCHET="check")
    return env


def summarize(
    reference: Document, run: Document, workers: int, template: Document | None
) -> Document:
    """Compare outcomes by test id, including phases and hashed skip reasons."""
    results = collector._results(reference, run, workers)
    if reference["warnings"] or run["warnings"]:
        raise ValueError("unexpected warnings during collection or execution")
    if reference["source"]["postgres_configured"]:
        preflight = results.get(POOLER_CASE)
        if not preflight or preflight[1] != ["call", "passed"]:
            raise ValueError("the pooled migration preflight did not pass")
    passed = sum(phases[0][1] == phases[1][1] == "passed" for phases in results.values())
    if not passed:
        raise ValueError("the candidate suite had no passes")
    observed = None
    if template is not None:
        checked = collector.check_layout(run, template, reference["collection"]["selected"])
        observed = {
            "template_sha256": checked["template_sha256"],
            "assignments_sha256": checked["assignments_sha256"],
            "declarations_sha256": checked["declarations_sha256"],
            "prepared": checked["prepared"],
            "opens": sum(checked["opens"].values()),
            "cohorts": checked["cohorts"],
        }
    elif "layout" in run:
        raise ValueError("unexpected layout in ordinary run")
    return {
        "source_sha256": digest(reference["source"]),
        "collection_sha256": digest(reference["collection"]),
        "results_sha256": digest(results),
        "selected": len(results),
        "passed": passed,
        "skipped": len(results) - passed,
        "layout": observed,
    }


def _git(*args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=ROOT, text=True).strip()


def check_coverage(
    evidence: Document,
    template: Document,
    mode: str,
    *,
    postgres: bool,
    declarations_sha256: str | None = None,
) -> None:
    """Check both stores on every requested backend after reconciling the raw observations.

    An unreached connection did not read a catalog. The SQLite suite deliberately tries
    an unreachable Postgres registry in test_outstanding. Keep that failed attempt in
    the totals, but never let it prove a backend ran or hide an unexpected catalog read.
    """
    expected = {"sqlite", "postgres"} if postgres else {"sqlite"}
    reached = {key.split()[0] for key in evidence["opens"] if not key.endswith(" unreached")}
    catalogs = {key.split()[0] for key in evidence["catalogs"]}
    if (reached | catalogs) - expected:
        raise ValueError("unexpected backend in layout observations")
    if declarations_sha256 is None:
        declarations_sha256 = digest(layout_hook.declared())
    if digest(evidence["declared"]) != declarations_sha256:
        raise ValueError("incomplete layout exception inventory")
    for kind in sorted(expected):
        for store in layout_hook.HELD:
            if not evidence["opens"].get(f"{kind} {store} template"):
                raise ValueError(f"missing template open for {kind} {store}")
            wanted = "1" if mode == "1" and store == "engine" else None
            if template["stores"][f"{store}-{kind}"]["layout"] != wanted:
                raise ValueError(f"wrong layout for {kind} {store}")


def check_mounted_workers(evidence: Document) -> None:
    """The hook accepts a worker's ticket only with both stores on the same template."""
    for node, count in MOUNTED_COMMANDS.items():
        row = evidence["nodes"].get(node, {})
        if (
            row.get("outcome") != "passed"
            or row.get("children") != count
            or row.get("observed_children") != count
            or not row.get("prepared")
            or any(
                row["opens"].get(f"sqlite {store} template", 0) < count
                for store in layout_hook.HELD
            )
        ):
            raise ValueError(f"missing mounted worker evidence: {node}")


def check_command_stores(evidence: Document) -> None:
    """The candidate prepares the file, starts the real command and reopens the same store.
    A recorded launch alone says nothing about the database the child used.
    """
    for node in SHARED_COMMANDS:
        record = evidence["nodes"].get(node, {})
        if (
            record.get("outcome") != "passed"
            or not record["children"]
            or not record["prepared"]
            or record["opens"].get("sqlite engine template", 0) < 2
        ):
            raise ValueError(f"missing command setup or verification: {node}")


def capture(backend: str, mode: str, workers: int) -> Document:
    """Only the current checkout and the two predefined, inert catalog revisions."""
    from mendari import __version__

    if workers < 1 or _git("status", "--porcelain"):
        raise ValueError("use a clean candidate checkout and at least one worker")
    commit = _git("rev-parse", "HEAD")
    modules = sorted(
        path
        for path in _git("ls-tree", "-r", "--name-only", "HEAD", "--", "tests").splitlines()
        if re.fullmatch(r"test_.*\.py|.*_test\.py", Path(path).name)
    )
    postgres = backend == "postgres"
    settings = partial(environment, postgres=postgres)
    with tempfile.TemporaryDirectory(prefix="mendari-layout-") as temp:
        folder = Path(temp)
        reference = collector.observe_session(
            ROOT, folder / "collection.json", 0, settings, collect=True
        )
        collector.check_collection(
            reference, modules, {"version": __version__, "writers": writer_pin.marks()}
        )
        if reference["source"]["postgres_configured"] is not postgres:
            raise ValueError("the requested database configuration was not observed")
        spec, template = "", None
        if mode != "ordinary":
            url = settings(folder).get("MENDARI_TEST_DATABASE_URL", "")
            built = layout_hook.build(folder, revision=int(mode), postgres=url)
            spec = layout_hook.write(folder / "template.json", built)
            template = layout_hook.Template.read(spec).summary()
        run = collector.observe_session(
            ROOT, folder / "run.json", workers, settings, layout=spec, show_output=True
        )
        summary = summarize(reference, run, workers, template)
        if template is not None:
            check_coverage(run["layout"], template, mode, postgres=postgres)
            check_command_stores(run["layout"])
            check_mounted_workers(run["layout"])
    if _git("rev-parse", "HEAD") != commit or _git("status", "--porcelain"):
        raise ValueError("candidate checkout changed during verification")
    return {"commit": commit, "backend": backend, "mode": mode, **summary}


def _hashes(data: Document, *names: str) -> None:
    if any(
        not isinstance(data.get(k), str) or not collector.SHA256.fullmatch(data[k]) for k in names
    ):
        raise ValueError("missing or invalid evidence digest")


def _validate(row: Document, commit: str, backend: str, mode: str) -> None:
    if (row.get("commit"), row.get("backend"), row.get("mode")) != (commit, backend, mode):
        raise ValueError("wrong commit, database or layout in report")
    _hashes(row, "source_sha256", "collection_sha256", "results_sha256")
    if (
        any(type(row.get(k)) is not int or row[k] < 0 for k in ("selected", "passed", "skipped"))
        or not row["passed"]
        or row["passed"] + row["skipped"] != row["selected"]
    ):
        raise ValueError("inconsistent candidate test counts")
    layout = row["layout"]
    if mode == "ordinary":
        if layout is not None:
            raise ValueError("ordinary report cannot claim a layout")
        return
    if not isinstance(layout, dict) or any(
        type(layout.get(k)) is not int or layout[k] < 1 for k in ("opens", "prepared")
    ):
        raise ValueError("missing or empty layout evidence")
    _hashes(layout, "template_sha256", "assignments_sha256", "declarations_sha256")
    cohorts = layout["cohorts"]
    if (
        not isinstance(cohorts, dict)
        or not cohorts.get("ordinary-store")
        or set(cohorts) - layout_hook.NAMED - {"ordinary-store", "not-run"}
        or any(type(n) is not int or n <= 0 for n in cohorts.values())
        or sum(cohorts.values()) != row["selected"]
    ):
        raise ValueError("incomplete or unclassified layout coverage")


def compare(folder: Path, commit: str) -> list[Document]:
    expected = {f"{backend}-{mode}.json" for backend in BACKENDS for mode in MODES}
    if {path.name for path in folder.iterdir()} != expected:
        raise ValueError("expected one report per backend and layout")
    verified = []
    for backend in BACKENDS:
        rows = []
        for mode in MODES:
            row = check_contracts.read(folder / f"{backend}-{mode}.json", limit=1 << 20)
            _validate(row, commit, backend, mode)
            rows.append(row)
        for key in ("source_sha256", "results_sha256", "passed", "skipped"):
            if len({r[key] for r in rows}) != 1:
                raise ValueError(f"{backend} runs disagree on {key}")
        base, queue = (row["layout"] for row in rows[1:])
        if base["template_sha256"] == queue["template_sha256"]:
            raise ValueError("the same template was used for both layouts")
        for key in ("assignments_sha256", "declarations_sha256", "cohorts"):
            if base[key] != queue[key]:
                raise ValueError(f"{backend} layouts disagree on {key}")
        verified.extend(rows)
    for key in ("collection_sha256", "selected"):
        if len({r[key] for r in verified}) != 1:
            raise ValueError(f"the six runs disagree on {key}")
    return verified


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    run = commands.add_parser("run")
    run.add_argument("--backend", choices=BACKENDS, required=True)
    run.add_argument("--mode", choices=MODES, required=True)
    run.add_argument("--workers", type=int, default=4)
    run.add_argument("--out", type=Path, required=True)
    commands.add_parser("compare").add_argument("folder", type=Path)
    args = parser.parse_args()
    if args.action == "run":
        record = capture(args.backend, args.mode, args.workers)
        with args.out.open("x", encoding="utf-8") as handle:
            json.dump(record, handle, sort_keys=True)
        print(json.dumps(record, sort_keys=True))
    else:
        for row in compare(args.folder, _git("rev-parse", "HEAD")):
            print(row["backend"], row["mode"], row["passed"], "passed,", row["skipped"], "skipped")
        print("Same complete inventory and identical per-test outcomes on each database.")


if __name__ == "__main__":
    main()
