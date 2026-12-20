# SPDX-License-Identifier: Apache-2.0
"""Carry the released suite's evidence between CI jobs, and compare it as one capture would.

.github/workflows/previous-suite.yml runs each session in a job of its own. Every job seals
its files: their digests, the machine, and the run and attempt that made them. The last job
accepts only the cells of its own attempt, each by the digest its job handed over, rebuilds
the pairs with previous_suite.compare and leaves them for check_previous_layout.py. Digests
show that nothing changed between the jobs. They do not authenticate who ran them.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))

from scripts import check_contracts  # noqa: E402
from scripts import check_previous_layout as qualification  # noqa: E402
from scripts import previous_suite as collector  # noqa: E402
from scripts import previous_suite_execs as execs  # noqa: E402
from scripts.check_coverage import git_environment  # noqa: E402
from tests.support import layout_hook  # noqa: E402
from tests.support.e6_fixture_inventory import AUDIT, REGISTRY  # noqa: E402
from tests.support.previous_suite import digest  # noqa: E402

from mendari.core.audit._schema import ENGINE_SCHEMA  # noqa: E402

Document = dict[str, Any]
BACKENDS = ("sqlite", "paired")
FIXTURES = ("ordinary", "expanded")
CELLS = ("prepare", *(f"{b}-{f}-{n}" for f in FIXTURES for b in BACKENDS for n in (1, 2)))
# The templates: the layout this tree's engine makes itself, at its own mark; the one the released
# suite runs on, at the release's mark; and that one with a column nobody knows. The marks are
# equal and `/6` has one layout (revision 0), so the first two hold the same catalog now. Where
# this tree's mark is later, the proposed layout is the release's newest, and `layout_hook.build`
# has to make it.
MODES = {
    "normal": (0, ""),
    "proposed": (0, ""),
    "nullable": (0, "nullable"),
    "required": (0, "required"),
}
SEAL = "sealed.json"
SEALED = "mendari.previous-suite-evidence/1"
CONTROLS = "mendari.previous-suite-controls/2"
SKIPS = "mendari.previous-suite-skips/1"
REFUSED = "mendari-engine/6 layout mismatch: changed table decisions (1)."
# This tree's engine mark, and what a released engine at an older one says of a store at it.
MARK = f"{ENGINE_SCHEMA.name}/{ENGINE_SCHEMA.version}"
NEWER = "This database was made by a newer Mendari (schema {mark}; this release reads {reads})"
# What a test can observe of the machine. One capture has one machine, so two jobs must agree.
COMPARED = ("python", "build", "sqlite", "architecture", "system", "pg_dump", "git", "uv", "node")
LIMIT = 128 << 20


def recorded(backend: str) -> Path:
    """The reviewed CI report of the tagged tree, made on the runners this proof uses."""
    version = collector.release()["version"]
    kind = "postgres" if backend == "paired" else backend
    return ROOT / f"notes/plans/e6-trials/candidate-{version}/{kind}-ordinary.json"


def head() -> str:
    found = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=ROOT,
        env=git_environment(),
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    return found.stdout.strip()


def identity() -> Document:
    """This run and attempt, and how many came before. GitHub counts both from one."""
    numbers = {}
    for key, name in (
        ("run_id", "GITHUB_RUN_ID"),
        ("attempt", "GITHUB_RUN_ATTEMPT"),
        ("dispatch", "GITHUB_RUN_NUMBER"),
    ):
        value = os.environ.get(name, "")
        if not re.fullmatch(r"[1-9][0-9]{0,17}", value):
            raise ValueError(f"{name} does not name a run")
        numbers[key] = int(value)
    commit = os.environ.get("GITHUB_SHA", "")
    if not re.fullmatch(r"[0-9a-f]{40}", commit) or commit != head():
        raise ValueError("the checkout is not the commit this run was started on")
    return {
        **numbers,
        "commit": commit,
        "earlier_attempts": list(range(1, numbers["attempt"])),
        "earlier_dispatches": numbers["dispatch"] - 1,
    }


def announcement(run: Document) -> str:
    """For the run's page, before anything else runs."""
    lines = [
        f"Released suite on the proposed layout. Run {run['run_id']}, attempt {run['attempt']}, "
        f"commit {run['commit']}."
    ]
    if run["earlier_attempts"]:
        before = ", ".join(map(str, run["earlier_attempts"]))
        lines.append(
            f"This run has earlier attempts ({before}). Their results and evidence remain part of "
            "the record, and nothing of theirs is used here."
        )
    if run["earlier_dispatches"]:
        lines.append(
            f"{run['earlier_dispatches']} earlier runs of this workflow were started. Their "
            "results remain part of the record."
        )
    return "\n\n".join(lines) + "\n"


def artifact(cell: str) -> str:
    """Named by run and attempt: an artifact of another attempt has another name."""
    name = "-".join(os.environ.get(key, "") for key in ("GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT"))
    return f"previous-suite-{name}-{cell}"


def _said(command: list[str]) -> str:
    try:
        done = subprocess.run(command, capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return "missing"
    return done.stdout.strip()[:200] if done.returncode == 0 else "missing"


def machine(root: Path) -> Document:
    """The tag's own interpreter and the programs its tests start."""
    code = (
        "import json, platform, sqlite3, sys; print(json.dumps({"
        "'python': sys.version.split()[0], 'build': sys.version, "
        "'sqlite': sqlite3.sqlite_version, 'architecture': platform.machine()}))"
    )
    told = _said([str(root / ".venv/bin/python"), "-I", "-B", "-c", code])
    if told == "missing":
        found = dict.fromkeys(("python", "build", "sqlite", "architecture"), "missing")
    else:
        found = json.loads(told)
    try:
        release = platform.freedesktop_os_release()
        system = f"{release.get('NAME', '')} {release.get('VERSION_ID', '')}".strip()
    except OSError:
        system = platform.platform()
    return {
        **found,
        "system": system,
        "kernel": platform.release(),
        "cpus": os.cpu_count(),
        # The runner image, which provides git and the system: what a refusal names as the cause.
        "image_os": os.environ.get("ImageOS", "missing"),  # noqa: SIM112
        "image_version": os.environ.get("ImageVersion", "missing"),  # noqa: SIM112
        **{name: _said([name, "--version"]) for name in ("pg_dump", "git", "uv", "node")},
    }


def _sha256(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def _files(folder: Path) -> dict[str, str]:
    """Every file but the seal. No folder, link or device has a place in the evidence."""
    found = {}
    for path in sorted(folder.iterdir()):
        if path.is_symlink() or not path.is_file():
            raise ValueError("unexpected kind of file in the evidence")
        if path.name != SEAL:
            found[path.name] = _sha256(path)
    return found


def seal(folder: Path, cell: str, checkout: Path) -> str:
    """Seal what there is, a failed run's too. The digest goes to the last job outside the
    artifact, as the job's output."""
    if cell not in CELLS:
        raise ValueError("unknown cell")
    folder.mkdir(parents=True, exist_ok=True)
    record = {
        "format": SEALED,
        "cell": cell,
        "run": identity(),
        "machine": machine(checkout),
        "files": _files(folder),
    }
    with (folder / SEAL).open("x", encoding="utf-8") as handle:
        json.dump(record, handle, indent=2, sort_keys=True)
    return _sha256(folder / SEAL)


def opened(folder: Path, cell: str, digest: str, run: Document) -> Document:
    if not collector.SHA256.fullmatch(digest):
        raise ValueError(f"no digest was handed over for {cell}")
    if not folder.is_dir() or folder.is_symlink():
        raise ValueError(f"missing evidence of this attempt for {cell}")
    record: Document = check_contracts.read(folder / SEAL, digest)
    if record["format"] != SEALED or record["cell"] != cell:
        raise ValueError(f"the evidence for {cell} names another cell")
    if record["run"] != run:
        raise ValueError(f"the evidence for {cell} is from another run, attempt or commit")
    if _files(folder) != record["files"]:
        raise ValueError(f"the evidence for {cell} changed after it was sealed")
    return record


# -- the list of skips a new release needs -------------------------------------------------------


def skips(folders: dict[str, Path], reasons: list[str], workers: int) -> Document:
    """The list `previous_suite.reviewed_skips` names, from one run of each backend, for a person
    to review. A run counts only if every test's every phase is what CI recorded for the tagged
    tree. Its report holds the digest of a reason, so each reason is found by its digest among
    the last list's, the texts in the tagged tests and `reasons`, and one not found is told."""
    tests = subprocess.run(
        ["git", "grep", "-h", "-I", "", collector.release()["tag"], "--", "tests/*.py"],
        cwd=ROOT,
        env=git_environment(),
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    ).stdout
    texts = {*reasons, *(found[1] for found in re.finditer(r'"([^"\\\n]+)"', tests))}
    for path in ROOT.glob("notes/plans/e6-trials/released-*/skips.json"):
        texts |= {text for backend in BACKENDS for text in check_contracts.read(path)[backend]}
    said = {digest(f"Skipped: {text}"): text for text in texts}
    made: Document = {"format": SKIPS}
    for backend, folder in folders.items():
        reference = check_contracts.read(folder / "collection.json", limit=LIMIT)
        collector.check_recorded(reference, recorded(backend))
        (number,) = [n for n in (1, 2) if (folder / f"run-{n}.json").is_file()]
        run = collector.read_run(folder, number, LIMIT)
        results = collector._results(reference, run, workers)
        outcomes = digest(collector.as_recorded(results))
        if outcomes != check_contracts.read(recorded(backend))["results_sha256"]:
            raise ValueError(f"the outcomes differ from the recorded inventory ({backend})")
        found: dict[str, list[str]] = {}
        for node, phases in results.items():
            for phase in phases:
                if phase[1] == "skipped":
                    found.setdefault(phase[2], []).append(node)
        unnamed = [f"{why} ({sorted(nodes)[0]})" for why, nodes in found.items() if why not in said]
        if unnamed:
            raise ValueError("give the text of each reason with --reason: " + ", ".join(unnamed))
        made[backend] = {
            said[why]: {
                "tests": len(nodes),
                "sha256": digest(sorted(nodes)),
                # The server's and the pooler's own tests are thousands in the run without them.
                **({"nodes": sorted(nodes)} if backend == "paired" else {}),
            }
            for why, nodes in found.items()
        }
    return made


# -- the templates and their controls -------------------------------------------------------------


def templates(out: Path) -> dict[str, str]:
    """Four templates for SQLite alone and four with Postgres, from the server the tests use."""
    out.mkdir(parents=True, exist_ok=False)
    url = os.environ.get("MENDARI_TEST_DATABASE_URL", "")
    if not collector.LOCAL_DATABASE.fullmatch(url):
        raise ValueError("supply the dedicated loopback mendari_test URL")
    made = {}
    for backend in BACKENDS:
        for mode, (revision, column) in MODES.items():
            with tempfile.TemporaryDirectory() as scratch:
                document = layout_hook.build(
                    Path(scratch),
                    revision=revision,
                    column=column,
                    postgres=url if backend == "paired" else "",
                )
            path = out / f"{backend}-{mode}.json"
            made[f"{backend}-{mode}"] = layout_hook.write(path, document).partition("#")[2]
        # The exact objects of the layout this release installs, before an hour of tests.
        qualification.template(out / f"{backend}-proposed.json", backend == "paired")
    return made


def template_digests(folder: Path) -> dict[str, str]:
    return {f"{b}-{m}": _sha256(folder / f"{b}-{m}.json") for b in BACKENDS for m in MODES}


def control_nodes(backend: str) -> list[str]:
    """A decision in the engine and a publication in the registry, in the tag's own tests."""
    return [node.replace("[sqlite]", f"[{backend}]") for node in (AUDIT, REGISTRY)]


def expected_control(mode: str) -> Document:
    """What the released reader must do, and the one reason it may give where it must refuse: a
    catalog it does not know (`mismatch`), or a store at a later mark than its own (`newer`)."""
    mismatch = mode in ("nullable", "required")
    newer = mode == "normal" and collector.release()["writers"]["engine"] != MARK
    refused = mismatch or newer
    return {
        "engine": "failed" if refused else "passed",
        "registry": "passed",
        "mismatch": mismatch,
        "newer": newer,
        "returncode": int(refused),
    }


def check_controls(record: Document, folder: Path) -> None:
    """The tag passes on the layout its suite runs on, refuses that layout with one column more,
    and refuses this tree's own by its mark where that is later than the tag's."""
    wanted = {f"{b}-{m}": expected_control(m) for b in ("sqlite", "postgres") for m in MODES}
    if (
        record.get("format") != CONTROLS
        or record.get("release") != collector.release()
        or record.get("templates") != template_digests(folder)
        or record.get("cases") != wanted
    ):
        raise ValueError("a control did not do what a working proof needs")


def controls(root: Path, folder: Path) -> Document:
    cases = {}
    newer = NEWER.format(mark=MARK, reads=collector.release()["writers"]["engine"])
    for backend in ("sqlite", "postgres"):
        for mode in MODES:
            path = folder / f"paired-{mode}.json"
            nodes = control_nodes(backend)
            with tempfile.TemporaryDirectory() as scratch:
                home = Path(scratch).resolve()
                report = home / "layout.json"
                done = subprocess.run(
                    [
                        str(root / ".venv/bin/python"),
                        *("-B", "-m", "pytest", "-n0", "-p", "no:cacheprovider", "--tb=short"),
                        *nodes,
                    ],
                    cwd=root,
                    env={
                        **collector.environment(root, home, postgres=True),
                        layout_hook.ENV: f"{path}#{_sha256(path)}",
                        layout_hook.REPORT: str(report),
                    },
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    timeout=600,
                )
                seen = check_contracts.read(report, limit=LIMIT)["nodes"] if report.exists() else {}
            engine, registry = ((seen.get(n) or {}).get("outcome", "missing") for n in nodes)
            cases[f"{backend}-{mode}"] = {
                "engine": engine,
                "registry": registry,
                "mismatch": REFUSED in done.stdout,
                "newer": newer in done.stdout,
                "returncode": done.returncode,
            }
    record = {
        "format": CONTROLS,
        "release": collector.release(),
        "templates": template_digests(folder),
        "cases": cases,
    }
    with (folder / "controls.json").open("x", encoding="utf-8") as handle:
        json.dump(record, handle, indent=2, sort_keys=True)
    check_controls(record, folder)
    return record


# -- the comparison -------------------------------------------------------------------------------


def _pair(
    halves: tuple[Path, Path],
    out: Path,
    *,
    modules: list[str],
    workers: int,
    backend: str,
    wanted: Document | None,
    ordinary: Document | None,
) -> Document:
    """previous_suite.capture's own checks, over two folders."""
    inventories = [check_contracts.read(half / "collection.json", limit=LIMIT) for half in halves]
    reference = inventories[0]
    if inventories[1] != reference:
        raise ValueError("the two runs of a pair have different inventories")
    collector.check_inventory(reference, modules)
    if reference["source"]["postgres_configured"] is not (backend == "paired"):
        raise ValueError("unexpected predecessor database configuration")
    collector.check_recorded(reference, recorded(backend))
    # A run's report and the attempts of the test a reviewed rule ran again (RERUNS).
    paths = [half / f"run-{number}.json" for number, half in enumerate(halves, 1)]
    runs = [collector.read_run(half, number, LIMIT) for number, half in enumerate(halves, 1)]
    paths += [path for n, half in enumerate(halves, 1) for path in collector.rerun_files(half, n)]
    summary = collector.compare(reference, runs, workers=workers, layout=wanted)
    # Eight sessions that all skip one test more agree with each other, so compare() passes them.
    for run in runs:
        collector.check_outcomes(
            collector._results(reference, run, workers), backend, recorded(backend)
        )
    if ordinary is not None:
        collector.check_ordinary(summary, ordinary)
    out.mkdir()
    # With what the exec observer printed beside each: whoever reads a run derives its record again.
    paths += [raw for path in paths for raw in execs.raw(path.with_suffix("")) if raw.exists()]
    for path in (halves[0] / "collection.json", *paths):
        shutil.copyfile(path, out / path.name)
    with (out / "summary.json").open("x", encoding="utf-8") as handle:
        json.dump(summary, handle, indent=2, sort_keys=True)
    return summary


def _images(runs: list[Document]) -> list[str]:
    """Each runner image the runs were made on, as GitHub names it (ImageOS ImageVersion)."""
    return sorted({f"{found.get('image_os')} {found.get('image_version')}" for found in runs})


def _cause(images: list[str]) -> str:
    """What a refusal tells: a program the image provides changes only with the image."""
    if len(images) == 1:
        return f"Every run was on the runner image {images[0]}."
    return (
        "The runs landed on more than one runner image (GitHub rolls a new one out over days): "
        f"{', '.join(images)}."
    )


def gather(
    downloads: Path, seals: dict[str, str], out: Path, *, modules: list[str], workers: int
) -> Document:
    """Every cell of this attempt and no other, then four compared pairs in a new folder."""
    run = identity()
    folders = {cell: downloads / artifact(cell) for cell in CELLS}
    if set(seals) != set(CELLS) or {p.name for p in downloads.iterdir()} != {
        folder.name for folder in folders.values()
    }:
        raise ValueError(
            "the evidence is not one whole attempt. Earlier evidence is never reused: "
            "start every job again, and keep what failed"
        )
    records = {cell: opened(folders[cell], cell, seals[cell], run) for cell in CELLS}
    runs = [records[cell]["machine"] for cell in CELLS if cell != "prepare"]
    images = _images(runs)
    for key in COMPARED:
        if len({json.dumps(found.get(key)) for found in runs}) != 1:
            raise ValueError(f"the runs were made on different machines: {key}. {_cause(images)}")
        if runs[0].get(key) in (None, "", "missing"):
            raise ValueError(f"missing on the machine of every run: {key}")
    prepared = folders["prepare"]
    check_controls(check_contracts.read(prepared / "controls.json"), prepared)
    with tempfile.TemporaryDirectory(dir=out.parent) as scratch:
        made = Path(scratch) / "reports"
        made.mkdir()
        for backend in BACKENDS:
            name = f"{backend}-proposed.json"
            shutil.copyfile(prepared / name, made / name)
            postgres = backend == "paired"
            ordinary = None
            for fixtures in FIXTURES:
                first, second = (folders[f"{backend}-{fixtures}-{n}"] for n in (1, 2))
                ordinary = _pair(
                    (first, second),
                    made / f"{backend}-{fixtures}",
                    modules=modules,
                    workers=workers,
                    backend=backend,
                    wanted=qualification.template(made / name, postgres)
                    if fixtures == "expanded"
                    else None,
                    ordinary=ordinary,
                )
        # A refused comparison leaves no folder that could pass for a compared one.
        made.rename(out)
    summaries = {
        pair.name: check_contracts.read(pair / "summary.json", limit=LIMIT)
        for pair in sorted(out.iterdir())
        if pair.is_dir()
    }
    return {
        "format": "mendari.previous-suite-proof/1",
        "release": collector.release(),
        "run": run,
        "seals": seals,
        # Which test a reviewed rule ran again, in which pair, why, and how each attempt ended.
        "reruns": {name: found["reruns"] for name, found in summaries.items() if "reruns" in found},
        "cells": {cell: record["files"] for cell, record in records.items()},
        "machine": {key: runs[0].get(key) for key in COMPARED},
        "runner_images": sorted({str(found.get("image_version")) for found in runs}),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("announce", help="this run, its attempt and what came before")
    commands.add_parser("tag", help="the release the proof runs")
    commands.add_parser("recorded", help="the reviewed inventory").add_argument(
        "backend", choices=BACKENDS
    )
    listing = commands.add_parser("skips", help="a new release's list of skips, to review")
    for backend in BACKENDS:
        listing.add_argument(f"--{backend}", type=Path, required=True, help="a cell's evidence")
    listing.add_argument("--reason", action="append", default=[])
    listing.add_argument("--workers", type=int, required=True)
    listing.add_argument("--out", type=Path, required=True)
    prepare = commands.add_parser("prepare", help="the templates and their controls")
    prepare.add_argument("--checkout", type=Path, required=True)
    prepare.add_argument("--out", type=Path, required=True)
    sealing = commands.add_parser("seal", help="print CELL=SHA256, a job's output")
    sealing.add_argument("--checkout", type=Path, required=True)
    sealing.add_argument("--cell", choices=CELLS, required=True)
    sealing.add_argument("folder", type=Path)
    last = commands.add_parser("gather", help="compare every cell, sealed digests in SEALS")
    last.add_argument("--checkout", type=Path, required=True)
    last.add_argument("--downloads", type=Path, required=True)
    last.add_argument("--workers", type=int, required=True)
    last.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    try:
        if args.action == "announce":
            print(announcement(identity()))
        elif args.action == "tag":
            print(collector.release()["tag"])
        elif args.action == "recorded":
            print(recorded(args.backend))
        elif args.action == "skips":
            folders = {"sqlite": args.sqlite.resolve(), "paired": args.paired.resolve()}
            listed = skips(folders, args.reason, args.workers)
            with args.out.open("x", encoding="utf-8") as handle:
                handle.write(json.dumps(listed, indent=1, sort_keys=True) + "\n")
        elif args.action == "prepare":
            templates(args.out.resolve())
            record = controls(args.checkout.resolve(), args.out.resolve())
            for name, made in sorted(record["templates"].items()):
                print(f"{name}={made}")
        elif args.action == "seal":
            print(f"{args.cell}={seal(args.folder.resolve(), args.cell, args.checkout.resolve())}")
        else:
            root = args.checkout.resolve()
            seals: dict[str, str] = {}
            for handed in json.loads(os.environ["SEALS"]):
                seals.update({k: v for k, v in handed.items() if k in CELLS})
            proof = gather(
                args.downloads.resolve(),
                seals,
                args.out.resolve(),
                modules=collector.checkout(root),
                workers=args.workers,
            )
            with (args.out / "proof.json").open("x", encoding="utf-8") as handle:
                json.dump(proof, handle, indent=2, sort_keys=True)
    except (KeyError, ValueError, TypeError, OSError, subprocess.SubprocessError) as error:
        # These messages name cells and settings. A subprocess error could quote its command.
        told = str(error) if isinstance(error, ValueError) else type(error).__name__
        parser.error(f"no complete evidence: {told}")


if __name__ == "__main__":
    main()
