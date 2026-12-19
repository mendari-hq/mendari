# SPDX-License-Identifier: Apache-2.0
"""Observe two offline runs of the previous tag's default suite, on the stores it makes itself
or, with `--layout`, on a template of the next release's catalog.

The tag must ship its own tests/support/layout_hook.py to use a template.
Version 0.5.2 is the first release with that hook. Without a template the
summary makes no layout claim."""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))

from scripts import check_contracts, contract_snapshot, previous_suite_execs  # noqa: E402
from scripts.check_coverage import git_environment  # noqa: E402
from scripts.check_release import version_problems  # noqa: E402
from tests.support import layout_hook, older, previous_suite, previous_suite_child  # noqa: E402

Document = dict[str, Any]
SHA256 = re.compile(r"[a-f0-9]{64}")
LOCAL_DATABASE = re.compile(
    r"postgresql://(?:[^/?#@\s]+@)?(?:127\.0\.0\.1|\[::1\]):[0-9]{1,5}/mendari_test"
)
PASSED = [["setup", "passed"], ["call", "passed"], ["teardown", "passed"]]
FAILED = [["setup", "passed"], ["call", "failed"], ["teardown", "passed"]]


@dataclass(frozen=True)
class Rerun:
    """A reviewed rule: one test of one release that is run again alone, serially, when it is the
    run's only failure and failed at its call in the one way a known race in the test makes it
    fail. A pass within `attempts` counts as the test's pass, and the summary says so. Any other
    failure, or this test failing any other way, fails the run as before. The rule lapses with its
    release: with another release pinned (tests/support/older.py), the proof refuses to run until
    the rule is removed.

    Rules do not add up. Each allows its test to be the run's only failure, so a run in which two
    tests the rules name both fail is refused, like any run with two failures: the cell is run
    again whole. Each rule was reviewed for its race alone, and a run's attempts, their files
    (run-N.rerun-K.json) and the summary's record are those of one test."""

    release: str
    node: str
    reason: str
    signature: str  # the end of pytest's text of the failed call (tests/support/previous_suite.py)
    attempts: int = 3
    error: str = "AssertionError"  # the type the failed call raised, in full


RERUNS = (
    Rerun(
        release="0.5.2",
        node="tests/test_load_stalls.py::"
        "test_each_processs_stalls_reach_the_driver_and_each_answer_says_when_it_was_seen",
        reason=(
            "A race in the test: 0.5.2's stall watch (tests/support/load_stalls.py) sets the next "
            "tick's deadline after taking its samples, so a stop in that gap goes unseen and the "
            "late list stays empty. Fixed on main by #509 (3619ad69)."
        ),
        signature=(
            r"\nE +AssertionError: \('(?:server|client)', \[\], [0-9]+\)\n(?:E .*\n)*"
            r"\ntests/test_load_stalls\.py:344: AssertionError\Z"
        ),
    ),
    Rerun(
        release="0.5.2",
        node="tests/test_read_back_after_the_drain.py::"
        "test_reads_back_past_the_drain_answer_as_while_serving[postgres]",
        reason=(
            "A read back past the drain is given two seconds for its first try (ADR-0029), and "
            "0.5.2's test asks all 160 to answer: a Postgres that stalls longer refuses some, "
            "rightly, as StoreBusy (CI run 50068400391 refused 9 of 160; pausing a server 2.6 s "
            "does the same). Fixed on main by d21e9ce5, which fails a refusal only before those "
            "two seconds."
        ),
        # The Counter holds `answered` and one or both StoreBusy refusals, in any order (by
        # count), and nothing else: not `none`, nor another error.
        signature=(
            r"\nE +AssertionError: Counter\(\{"
            r"(?=[^}]*'answered': )(?=[^}]*'StoreBusy\()"
            r"'(?:answered|StoreBusy\((?:connection|statement)\))': [0-9]+"
            r"(?:, '(?:answered|StoreBusy\((?:connection|statement)\))': [0-9]+){1,2}\}\)\n"
            r"(?:E .*\n)*"
            r"\ntests/test_read_back_after_the_drain\.py:89: AssertionError\Z"
        ),
    ),
    # The busy store is the test's own, in Python, so the race is the same on either database.
    *(
        Rerun(
            release="0.5.2",
            node="tests/test_job_steps.py::"
            f"test_callers_at_once_and_a_busy_store_still_leave_one_report_a_job[{backend}]",
            reason=(
                "A race in the test: its busy store refuses every sixth session, and when it "
                "refuses a slice's read and then the release of that slice's claim, the job "
                "rightly waits for a person to confirm (JobPaused) once the claim runs out. "
                "0.5.2's test expects it to end unaided (CI run 50438698989, "
                "paired-ordinary-2). Fixed on main by 839477cc, which confirms."
            ),
            error="mendari.errors.JobPaused",
            signature=(
                r"\n> +raise paused\n"
                r"E +mendari\.errors\.JobPaused: The previous step ended without confirmation\. "
                r"Advancing may repeat paid calls\. "
                r"Check the job and confirm before trying again\.\n"
                r"\nsrc/mendari/evals/store_jobs\.py:830: JobPaused\Z"
            ),
        )
        for backend in ("sqlite", "postgres")
    ),
)


def release() -> Document:
    """The newest reviewed release. Its suite is the one that has to pass on the next layout."""
    index = check_contracts.index(contract_snapshot.stable(check_contracts.BASELINES))
    # The wheel and image are not inputs to these source runs.
    return {
        key: index["release"][key]
        for key in (
            "tag",
            "tag_object",
            "commit",
            "tree",
            "lock_sha256",
            "version",
            "writers",
            "layout_hook",
        )
    }


def _git(root: Path, *args: str, given: bytes | None = None) -> bytes:
    result = subprocess.run(
        ["git", "--no-replace-objects", *args],
        cwd=root,
        env={
            **git_environment(),
            "GIT_ALLOW_PROTOCOL": "file",
            "GIT_NO_LAZY_FETCH": "1",
            "GIT_OPTIONAL_LOCKS": "0",
        },
        capture_output=True,
        input=given,
        timeout=60,
    )
    if result.returncode:
        raise ValueError("missing predecessor checkout, tag or history")
    return result.stdout


def checkout(root: Path) -> list[str]:
    """Check the full Git source, including files git status can silently ignore."""
    if root == ROOT or not (root / ".git").exists():
        raise ValueError("supply a separate full Git checkout")
    pinned = release()
    ref = f"refs/tags/{pinned['tag']}"
    head = _git(
        root, "rev-parse", "--show-toplevel", "--is-shallow-repository", "HEAD", "HEAD^{tree}", ref
    )
    if head.decode().splitlines() != [
        str(root),
        "false",
        pinned["commit"],
        pinned["tree"],
        pinned["tag_object"],
    ]:
        raise ValueError("not a full checkout at the pinned release")
    identity = contract_snapshot.identity(root)
    if any(
        identity[key] != pinned[key] for key in ("tag", "tag_object", "commit", "tree", "version")
    ):
        raise ValueError("predecessor disagrees with the release index")
    _git(root, "rev-list", "--count", "HEAD")
    # The tag's own floor tests would silently skip if neither merge base existed.
    refs = _git(
        root, "for-each-ref", "--format=%(refname)", "refs/remotes/origin/main", "refs/heads/main"
    )
    base = "origin/main" if b"refs/remotes/origin/main" in refs.splitlines() else "main"
    _git(root, "merge-base", "HEAD", base)
    if _git(root, "status", "--porcelain", "--untracked-files=all"):
        raise ValueError("predecessor checkout is dirty")
    # As in check_coverage.as_committed, compare actual bytes, even with assume-unchanged.
    paths, blobs = [], []
    for row in _git(root, "ls-tree", "-rz", "HEAD").rstrip(b"\0").split(b"\0"):
        meta, path = row.split(b"\t", 1)
        if (root / os.fsdecode(path)).is_symlink() or b"\n" in path:
            raise ValueError("unexpected predecessor file")
        paths.append(path)
        blobs.append(meta.split()[2])
    hashed = _git(
        root, "hash-object", "--no-filters", "--stdin-paths", given=b"\n".join(paths) + b"\n"
    )
    if hashed.splitlines() != blobs:
        raise ValueError("predecessor bytes differ from the tagged tree")
    if (
        version_problems(pinned["tag"], root=root)
        or hashlib.sha256((root / "uv.lock").read_bytes()).hexdigest() != pinned["lock_sha256"]
        or (root / contract_snapshot.LAYOUT_HOOK).exists() != pinned["layout_hook"]
        or not (root / ".venv/bin/python").is_file()
        or (root / ".venv").is_symlink()
    ):
        raise ValueError("wrong release, lock, layout hook or missing local interpreter")
    return sorted(
        os.fsdecode(path)
        for path in paths
        if path.startswith(b"tests/")
        and re.fullmatch(rb"test_.*\.py|.*_test\.py", os.path.basename(path))
    )


def template(named: str) -> Document:
    """The template `--layout` names, where the predecessor has the hook that reads one."""
    if not release()["layout_hook"]:
        raise ValueError("this predecessor ships no layout hook, so it can be given no template")
    return layout_hook.Template.read(named).summary()


def _catalogs(catalogs: Document, wanted: Document, counts: Counter[str]) -> None:
    """Match each observed template or peer to the supplied object and trigger digests."""
    if not counts or catalogs.keys() != counts.keys():
        raise ValueError("missing or unexpected predecessor catalog")
    for key, record in catalogs.items():
        if type(record["reads"]) is not int or record["reads"] != counts[key]:
            raise ValueError("catalog read counts differ")
        backend, present, state, *_ = key.split()
        if state not in ("template", "peer"):
            continue
        names = present.split("+")
        by_table = {
            layout_hook.HELD[name].partition(" ")[2]: wanted["stores"][f"{name}-{backend}"]
            for name in names
        }
        expected = next(iter(by_table.values())) if len(names) == 1 else wanted["combined"][backend]
        marks = record["marks"]
        if (
            record["catalog_sha256"] != expected["catalog_sha256"]
            or record["objects"] != expected["objects"]
            or record["triggers"] != sorted(expected["triggers"].values())
            or not marks
        ):
            raise ValueError("the observed catalog or its writer fences differ from the template")
        for table, values in marks.items():
            store = by_table[table]
            if values != [v for v in (store["layout"], store["mark"]) if v is not None]:
                raise ValueError("the observed layout or writer mark differs from the template")


def _check_readings(record: Document) -> None:
    """Global totals can agree even if a worker assigned the evidence to the wrong test."""
    observed = record.get("observed_children", 0)
    if type(observed) is not int or not 0 <= observed <= record["children"]:
        raise ValueError("invalid observed child count")
    readings = [(key.split()[:3], count) for key, count in record["catalogs"].items()]
    states = {state for (_, _, state), _ in readings}
    if not set(record["reads"]) <= states:
        raise ValueError("a reading has no catalog evidence")
    for key, count in record["opens"].items():
        backend, store, state = key.split()
        if state in ("unreached", "unreadable"):
            continue  # the constructor refused the target, or SQLite did, before a catalog read
        # A writable open on a peer alone is counted as absent by the observer.
        matching = sum(
            n
            for (kind, present, found), n in readings
            if kind == backend
            and (found == state or (state == "absent" and found == "peer"))
            and (state != "template" or store in present.split("+"))
        )
        if matching < count:
            raise ValueError("a predecessor open has no matching catalog evidence")


def _reconcile_layout(run: Document, found: Document, selected: list[str]) -> None:
    """Recount the raw observations, using only declarations emitted by the tagged hook."""
    nodes, fixtures, names = found["nodes"], found["fixtures"], found["declared"]
    if nodes.keys() & fixtures.keys() or any(
        name not in layout_hook.NAMED or not reason.strip() for name, reason in names.values()
    ):
        raise ValueError("invalid fixture or exception in layout report")
    for cases in run["reports"].values():
        for node, phases in cases.items():
            # As the hook records it. _results lets only a rerun test's failure through.
            failed = any(p[1] == "failed" for p in phases)
            skipped = any(p[1] == "skipped" for p in phases)
            outcome = "failed" if failed else "skipped" if skipped else "passed"
            if nodes[node]["outcome"] != outcome:
                raise ValueError("layout results differ from the predecessor's pytest results")
    records = nodes | fixtures
    opens: Counter[str] = Counter()
    catalogs: Counter[str] = Counter()
    prepared = 0
    for record in records.values():
        if (
            not set(record["fixtures"]) <= fixtures.keys()
            or any(type(n) is not int or n < 0 for n in (record["children"], record["prepared"]))
            or any(
                type(n) is not int or n < 1
                for k in ("opens", "catalogs")
                for n in record[k].values()
            )
        ):
            raise ValueError("incomplete fixture or invalid layout counters")
        _check_readings(record)
        prepared += record["prepared"]
        opens.update(record["opens"])
        catalogs.update(record["catalogs"])
    if (
        prepared != found["prepared"]
        or not opens
        or dict(opens) != found["opens"]
        or any(type(n) is not int for n in found["opens"].values())
    ):
        raise ValueError("layout opens or prepared stores differ from the observations")
    _catalogs(found["catalogs"], found["template"], catalogs)
    verdict = layout_hook.conclude(records, selected, names, whole=True)
    if any(found[key] != value for key, value in verdict.items()):
        raise ValueError("layout cohorts differ from the observations")


def check_layout(run: Document, wanted: Document, selected: list[str]) -> Document:
    """The predecessor's own account of what its stores opened. Every node is in it, in a cohort
    the predecessor declares or observed, and nothing is left over."""
    found = run.get("layout")
    if not isinstance(found, dict) or found.get("format") != "mendari.layout-run/1":
        raise ValueError("missing predecessor layout report")
    cohorts = found["cohorts"]
    if found["template"] != wanted:
        raise ValueError("the predecessor ran on another template")
    if found["whole"] is not True or found["problems"] != [] or "unclassified" in cohorts:
        raise ValueError("the predecessor's layout run is partial or left an open unclassified")
    if (
        sorted(found["nodes"]) != sorted(selected)
        or any(record is None for record in found["nodes"].values())
        or any(type(n) is not int or n < 1 for n in cohorts.values())
        or sum(cohorts.values()) != len(selected)
        or not cohorts.get("ordinary-store")
        or type(found["prepared"]) is not int
        or found["prepared"] < 1
    ):
        raise ValueError("the predecessor's layout report omits a node or prepared no store")
    try:
        _reconcile_layout(run, found, selected)
    except (AttributeError, KeyError, TypeError, IndexError) as error:
        raise ValueError("incomplete predecessor layout evidence") from error
    return {
        "template_sha256": wanted["sha256"],
        "stores": wanted["stores"],
        "cohorts": cohorts,
        "assignments_sha256": previous_suite.digest(found["assignments"]),
        "declarations_sha256": previous_suite.digest(found["declared"]),
        "prepared": found["prepared"],
        "opens": found["opens"],
    }


# -- what each child process read, from inside the child (statement 8) ---------------------------

CHILDREN = "mendari.previous-suite-children/1"
CHILD_LIMIT = 64 << 20
# What a child's catalog read may be: the template (the parent's prepared store, or a peer on
# it), nothing yet (a store the child then makes), the release's own layout at the template's
# marks (a store a child of the same test made), or another catalog.
TEMPLATE, ABSENT, RELEASE, OTHER = "template", "absent", "release", "other"
# A launch that read the release's own layout in a store a parent of the reading process made for
# it (`_parents`), and where an in-memory database is.
PARENT, MEMORY = "parent", ":memory:"
BACKENDS = ("sqlite", "postgres")
_TABLES = {table.partition(" ")[2]: store for store, table in layout_hook.HELD.items()}


def site_packages(root: Path) -> Path:
    """The one site-packages folder of the tag's own environment."""
    found = [path for path in (root / ".venv/lib").glob("python*/site-packages") if path.is_dir()]
    if len(found) != 1 or found[0].is_symlink():
        raise ValueError("the predecessor's environment has no single site-packages folder")
    return found[0]


def install_child_hook(root: Path, folder: Path) -> Path:
    """For one session: every Python of the tag's environment, whatever its environment
    variables, loads previous_suite_child.py and reports to `folder/children`. Returns the
    `.pth` file, which the caller removes. Refuses a second hook in the same environment."""
    hook = site_packages(root) / f"{previous_suite.CHILD}.pth"
    if hook.exists() or hook.is_symlink():
        raise FileExistsError("a child hook is already in the predecessor's environment")
    module = folder / f"{previous_suite.CHILD}.py"
    reports = folder / "children"
    if any("\n" in str(path) for path in (module, reports)):
        raise ValueError("a scratch path that a .pth line cannot hold")
    shutil.copyfile(previous_suite_child.__file__, module)
    reports.mkdir()
    with hook.open("x", encoding="utf-8") as stream:
        stream.write(previous_suite_child.line(str(module), str(reports)))
    return hook


def _key(process: Any) -> tuple[int, int | None]:
    if (
        not isinstance(process, list)
        or len(process) != 2
        or type(process[0]) is not int
        or not (process[1] is None or type(process[1]) is int)
    ):
        raise ValueError("a child report names no process")
    return process[0], process[1]


def _process(path: Path) -> Document:
    """One process's lines, gathered: its opens with what each read and whether it wrote."""
    if path.is_symlink() or not path.is_file() or path.stat().st_size > CHILD_LIMIT:
        raise ValueError("a missing, linked or oversized child report")
    raw = path.read_bytes()
    if not raw.endswith(b"\n"):
        raise ValueError("a child report ends part way through a line")
    lines = [json.loads(line) for line in raw.splitlines()]
    first = lines[0]
    if not isinstance(first, dict) or set(first) != {"start", "ancestry", "at", "how"}:
        raise ValueError("a child report does not begin with its start")
    record: Document = {
        "process": list(_key(first["start"])),
        "ancestry": [list(_key(entry)) for entry in first["ancestry"]],
        "at": first["at"],
        "how": [first["how"]],
        "session": False,
        "lost": 0,
        "opens": [],
        "outside": [],
        "wrote_outside": 0,
        "connects": [],
        "created": [],
        "file_reads": [],
    }
    opens: dict[int, Document] = {}
    connects: set[tuple[str, str, bool]] = set()
    reads, wrote = [], []
    for line in lines[1:]:
        if not isinstance(line, dict):
            raise ValueError("an unreadable line in a child report")
        if "session" in line:
            record["session"] = True
        elif "lost" in line:
            record["lost"] += 1
        elif "open" in line:
            if type(line.get("at")) is not int:
                raise ValueError("a child report's open has no instant")
            opens[line["open"]] = {
                **{k: line[k] for k in ("backend", "store", "location", "read_only")},
                "reads": [],
                "raised": None,
                "migrated": None,
                "wrote": False,
                "at": line["at"],
                "ended": None,
            }
        elif "read" in line:
            reads.append(line)
        elif "opened" in line:
            if type(line.get("at")) is not int:
                raise ValueError("a child report's open ended at no instant")
            if line["opened"] in opens:
                opens[line["opened"]].update(
                    raised=line["raised"], migrated=line["migrated"], ended=line["at"]
                )
        elif "wrote" in line:
            wrote.append(line["wrote"])
        elif "connect" in line:
            if not isinstance(line["location"], str) or line["backend"] not in BACKENDS:
                raise ValueError("a child report's connection names no database")
            connects.add((line["backend"], line["location"], line["connect"] is not None))
        elif "created" in line:
            if not isinstance(line["created"], str) or type(line["at"]) is not int:
                raise ValueError("a child report's created file names no path or instant")
            record["created"].append({"location": line["created"], "at": line["at"]})
        elif "file_read" in line:
            if not isinstance(line["file_read"], str) or type(line["at"]) is not int:
                raise ValueError("a child report's read file names no path or instant")
            record["file_reads"].append({"location": line["file_read"], "at": line["at"]})
        else:
            raise ValueError("an unknown line in a child report")
    if type(record["at"]) is not int or record["how"] not in (["exec"], ["fork"]):
        raise ValueError("a child report's start is incomplete")
    # An open's reads beside it; a read outside an open (a preflight) stays the process's.
    for read in reads:
        number = read.pop("read")
        (opens[number]["reads"] if number in opens else record["outside"]).append(read)
    for number in wrote:
        if number in opens:
            opens[number]["wrote"] = True
        else:
            record["wrote_outside"] += 1
    # The same open made again (a benchmark's thousand) is kept once, with how many times, and
    # the earliest instant each began and ended.
    alike: dict[str, Document] = {}
    for number in sorted(opens):
        found = opens[number]
        key = json.dumps(
            {k: v for k, v in found.items() if k not in ("at", "ended")}, sort_keys=True
        )
        kept = alike.setdefault(key, {**found, "count": 0})
        kept["count"] += 1
        kept["at"] = min(kept["at"], found["at"])
        ended = [e for e in (kept["ended"], found["ended"]) if e is not None]
        kept["ended"] = min(ended) if ended else None
    record["opens"] = list(alike.values())
    # A connection is kept once by where it went, and whether a backend's open made it.
    record["connects"] = [
        {"backend": backend, "location": where, "in_open": inside}
        for backend, where, inside in sorted(connects)
    ]
    return record


def gather_children(folder: Path) -> Document:
    """Every report and ledger of a session, as the run's report keeps them."""
    processes: dict[tuple[int, int | None], Document] = {}
    ledgers = []
    for path in sorted(folder.iterdir()):
        if path.name.startswith("ledger-") and path.suffix == ".json":
            if path.is_symlink() or path.stat().st_size > CHILD_LIMIT:
                raise ValueError("a linked or oversized ledger")
            ledgers.append(json.loads(path.read_bytes()))
        elif path.suffix == ".jsonl":
            found = _process(path)
            key = _key(found["process"])
            if key in processes:  # a fork that then ran Python again: one process
                kept = processes[key]
                for name in ("opens", "outside", "how", "created", "file_reads"):
                    kept[name] += found[name]
                kept["connects"] = [
                    dict(c)
                    for c in sorted(
                        {tuple(sorted(c.items())) for c in kept["connects"] + found["connects"]}
                    )
                ]
                for name in ("lost", "wrote_outside"):
                    kept[name] += found[name]
                kept["session"] |= found["session"]
                kept["at"] = min(kept["at"], found["at"])
            else:
                processes[key] = found
        else:
            raise ValueError(f"an unexpected file among the child reports: {path.name}")
    return {
        "format": CHILDREN,
        "processes": sorted(processes.values(), key=lambda p: (p["at"], p["process"][0])),
        "ledgers": sorted(ledgers, key=lambda ledger: ledger["process"][0]),
    }


def release_catalogs(wanted: Document) -> Document:
    """What the release makes itself at the template's writer marks: its own layout, revision
    0, in the template summary's form (`layout_hook.Template.summary`)."""
    from mendari.core.layout import manifests

    known = manifests()
    stores: Document = {}
    combined: dict[str, dict[str, str]] = {}
    for name, spec in wanted["stores"].items():
        backend = name.split("-")[1]
        objects = dict(known[backend, spec["mark"], 0].objects)
        stores[name] = {
            "mark": spec["mark"],
            "layout": None,
            **layout_hook._catalog_summary(objects),
        }
        combined.setdefault(backend, {}).update(objects)
    return {
        "stores": stores,
        "combined": {
            backend: layout_hook._catalog_summary(objects)
            for backend, objects in combined.items()
            if backend in wanted.get("combined", {})
        },
    }


def child_state(read: Document, wanted: Document, release: Document) -> str:
    """A child's catalog read, held to the template first, then to the release's own layout."""
    present = read["present"]
    if read["objects"] == 0 and not present:
        return ABSENT
    if not present or any(store not in layout_hook.HELD for store in present):
        return OTHER
    backend = read["backend"]
    for state, summary in ((TEMPLATE, wanted), (RELEASE, release)):
        if len(present) == 1:
            expected = summary["stores"].get(f"{present[0]}-{backend}")
        else:
            expected = summary["combined"].get(backend)
        if (
            expected is None
            or read["catalog_sha256"] != expected["catalog_sha256"]
            or read["objects"] != expected["objects"]
            or read["triggers"] != sorted(expected["triggers"].values())
            or not read["marks"]
        ):
            continue
        marks = read["marks"]
        if all(
            table in _TABLES
            and _TABLES[table] in present
            and values
            == [
                v
                for v in (
                    summary["stores"][f"{_TABLES[table]}-{backend}"]["layout"],
                    summary["stores"][f"{_TABLES[table]}-{backend}"]["mark"],
                )
                if v is not None
            ]
            for table, values in marks.items()
        ):
            return state
    return OTHER


def _made(opened: Document, wanted: Document, release: Document) -> bool:
    """A writable open that found nothing there and did not raise: it made its store."""
    return (
        not opened["read_only"]
        and opened["raised"] is False
        and any(child_state(read, wanted, release) == ABSENT for read in opened["reads"])
    )


def _wrote(opened: Document, wanted: Document, release: Document) -> bool:
    return bool(opened["wrote"] or opened["migrated"] or _made(opened, wanted, release))


def _owners(report: Document) -> dict[str, set[str]]:
    """Each owner of launches and the tests it ran for: a test itself, or each that used a
    fixture wider than a test."""
    records = report["nodes"] | report["fixtures"]
    users: dict[str, set[str]] = {owner: set() for owner in records}
    for node, case in report["nodes"].items():
        for owner in {node, *layout_hook.with_fixtures(case, records)["fixtures"]}:
            users[owner].add(node)
    return users


def _same(seen: tuple[int, int | None], started: Any) -> bool:
    """Whether a process seen in a report is the one a ledger says a launch started: the same
    pid, and the same start time where both know it (Linux)."""
    if not isinstance(started, list):
        return False
    pid, at = _key(started)
    return seen[0] == pid and (at is None or seen[1] is None or seen[1] == at)


def site_less(launch: Document) -> bool:
    """A Python started isolated (`-I`: no environment variables, no user or current folder on
    its path) and without `site` (`-S`): it reads no site-packages, so it loads neither the
    recorder nor any package of the release's environment, mendari among them, unless its own
    code adds them to its path. Accepted by its command line, the one launch that is."""
    options = launch.get("options")
    return isinstance(options, str) and {"I", "S"} <= set(options)


def _attribute(evidence: Document, problems: list[str]) -> tuple[list[Document], int]:
    """Each launch a ledger holds, with the processes that were it, by the process the ledger
    says it started: that process, or each nearest observed process below it (behind a shell or
    `uv run`, which report nothing), and everything observed below those. A process in two
    launches' reach goes to the later launch. Also how many observed processes are no launch's
    (a pytest process's own helpers: multiprocessing's resource tracker, a forkserver)."""
    processes = {_key(p["process"]): p for p in evidence["processes"]}
    sessions = {key for key, p in processes.items() if p["session"]}
    ledgers = {_key(ledger["process"]): ledger for ledger in evidence["ledgers"]}
    if not ledgers or ledgers.keys() != sessions:
        problems.append("a pytest process of the run kept no ledger, or a ledger no report")
    parent: dict[tuple[int, int | None], tuple[int, int | None] | None] = {}
    between: dict[tuple[int, int | None], list[tuple[int, int | None]]] = {}
    for key, found in processes.items():
        if key in sessions:
            continue
        chain = [_key(a) for a in found["ancestry"]]
        observed = next((n for n, up in enumerate(chain) if up in processes), len(chain))
        parent[key] = chain[observed] if observed < len(chain) else None
        between[key] = chain[:observed]  # unobserved: a shell, `uv`, a site-less Python
    launches: list[Document] = []
    below: dict[tuple[int, int | None], Document] = {}
    for worker, ledger in ledgers.items():
        if ledger["unledgered"]:
            problems.append(
                f"{sum(ledger['unledgered'].values())} launches counted but not seen as they "
                f"happened, for {sorted(ledger['unledgered'])[:3]}"
            )
        ordered = sorted(ledger["launches"], key=lambda entry: entry["at"])
        entries = [{**entry, "processes": [], "worker": worker} for entry in ordered]
        launches += entries
        by_pid: dict[int, list[Document]] = {}
        for entry in entries:
            if entry["process"] is not None:
                by_pid.setdefault(_key(entry["process"])[0], []).append(entry)
        for key in sorted(parent, key=lambda k: processes[k]["at"]):
            if key in below:
                continue
            began = processes[key]["at"]
            ups = between[key] if parent[key] in (worker, None) else []
            reach = sorted(
                (
                    entry
                    for seen in (key, *ups)
                    for entry in by_pid.get(seen[0], [])
                    if entry["at"] <= began and _same(seen, entry["process"])
                ),
                key=lambda entry: entry["at"],
            )
            if reach:
                reach[-1]["processes"].append(key)
                below[key] = reach[-1]
    # Everything below a launch's process is that launch's: a grandchild, a forked worker.
    spare = 0
    for key in parent:
        if key in below:
            continue
        chain, up = [key], parent[key]
        while up is not None and up not in below and up not in sessions and len(chain) <= 64:
            chain.append(up)
            up = parent.get(up)
        launch = below.get(up) if up is not None else None
        if launch is None:
            spare += 1
            if processes[key]["opens"] or processes[key]["outside"] or processes[key]["connects"]:
                problems.append("a process that opened a store or a database belongs to no launch")
            continue
        launch["processes"].append(key)
        below[key] = launch
    for launch in launches:
        launch["processes"] = [processes[key] for key in launch["processes"]]
    return launches, spare


def _place(location: str) -> tuple[str, ...]:
    """What a location names, to match it with what a parent made: a file by its real path; a
    Postgres database by its host and name, whatever port reached it (the server, its pooler, a
    proxy a child started in front of it)."""
    if location.startswith("postgresql:"):
        parts = urlsplit(location)
        return ("postgres", parts.hostname or "", unquote(parts.path.lstrip("/")))
    return ("file", location)


def _ready(
    created: list[Document], reads: list[Document], made: dict[tuple[str, ...], int], before: float
) -> dict[tuple[str, ...], int]:
    """What one maker made for a child before `before`, each place with the instant from which
    it holds a store a child of the owner made (`made`, each with the instant its open ended): a
    database copied from a template a child had made by then (with no TEMPLATE, Postgres copies
    `template1`, which no child makes), or a file, once the maker had also read a store a child
    had made by then. A file's bytes are not followed from the one to the other."""
    taken = [
        read["at"]
        for read in reads
        if read["at"] < before and made.get(_place(read["location"]), read["at"]) < read["at"]
    ]
    places: dict[tuple[str, ...], int] = {}
    for found in created:
        place = _place(found["location"])
        if found["at"] >= before:
            continue
        if found.get("how") == "database":
            template = (*place[:2], found.get("source") or "template1")
            if made.get(template, found["at"]) >= found["at"]:
                continue
            ready = found["at"]
        elif not taken:
            continue
        else:
            ready = max(found["at"], min(taken))
        places[place] = min(places.get(place, ready), ready)
    return places


def _parents(
    launch: Document, ledger: Document, made: dict[tuple[str, ...], int]
) -> dict[tuple[int, int | None], dict[tuple[str, ...], int]]:
    """For each process of a launch, the stores a parent of it made for it to read, each with
    the instant from which it was ready (`_ready`): what the launch's pytest process made during
    the same owner before the launch (its ledger), what a process of the launch above the reader
    made before the reader began, and what the reader made itself, which counts only for an open
    that began after it (`check_children`)."""
    owner = launch["owner"]
    session = _ready(
        [c for c in ledger.get("created", []) if c["owner"] == owner],
        [r for r in ledger.get("file_reads", []) if r["owner"] == owner],
        made,
        launch["at"],
    )
    processes = {_key(p["process"]): p for p in launch["processes"]}
    places = {}
    for key, found in processes.items():
        ready = dict(session)
        above = [processes[_key(a)] for a in found["ancestry"] if _key(a) in processes]
        for maker, before in [*((p, found["at"]) for p in above), (found, math.inf)]:
            for place, at in _ready(
                maker.get("created", []), maker.get("file_reads", []), made, before
            ).items():
                ready[place] = min(ready.get(place, at), at)
        places[key] = ready
    return places


def check_children(run: Document, wanted: Document) -> Document:
    """Every launch the tag's hook counted is accepted by what its processes reported reading,
    never by a reason given for it. A launch with no report fails, unless the ledger shows it
    started a Python that reads no site-packages (`site_less`), or the run's record of every
    program executed shows that nothing under it ran a Python (`previous_suite_execs.account`:
    `no-python`), and names the program it ran and why; so does one that read a catalog that
    is neither the template nor, at the release's own layout, a store a child of the same test
    made or one a parent of the reader was seen to make for it (`_parents`: `parent`), except
    in a cohort the tag names for making its own catalogs. An in-memory database is the reading
    process's own. A launch that read no catalog but connected to a database outside a store's
    backend is `connected`, never `nothing`. The declared reasons stay beside what was observed,
    as a cross-check."""
    evidence, report = run.get("children"), run["layout"]
    if not isinstance(evidence, dict) or evidence.get("format") != CHILDREN:
        raise ValueError("missing child process reports")
    problems: list[str] = []
    lost = sum(p["lost"] for p in evidence["processes"])
    if lost:
        problems.append(f"{lost} records a child could not make")
    records = report["nodes"] | report["fixtures"]
    launches, spare = _attribute(evidence, problems)
    counted = Counter(launch["owner"] for launch in launches)
    if any(counted[owner] != record["children"] for owner, record in records.items()) or (
        counted.keys() - records.keys()
    ):
        problems.append("the ledgers and the tag's hook count different launches")
    users = _owners(report)
    ledgers = {_key(ledger["process"]): ledger for ledger in evidence["ledgers"]}
    release = release_catalogs(wanted)
    classes: Counter[str] = Counter()
    wrote: Counter[str] = Counter()
    by_reason: dict[tuple[str, ...], Counter[str]] = {}
    made: dict[str, set[str | None]] = {}
    # By owner, where each store a child made is, and the instant its open ended.
    made_at: dict[str, dict[tuple[str, ...], int]] = {}
    connected = 0
    for launch in launches:  # first, every store a child of each owner made itself
        for found in launch["processes"]:
            for opened in found["opens"]:
                if _made(opened, wanted, release):
                    made.setdefault(launch["owner"], {None}).add(opened["location"])
                    if opened["location"] != MEMORY and type(opened.get("ended")) is int:
                        places = made_at.setdefault(launch["owner"], {})
                        place = _place(opened["location"])
                        places[place] = min(places.get(place, opened["ended"]), opened["ended"])
    for launch in launches:
        owner = launch["owner"]
        nodes = users.get(owner) or set()
        own_catalog = bool(nodes) and all(
            report["assignments"].get(node) in layout_hook.OWN_CATALOG for node in nodes
        )
        parents = _parents(launch, ledgers.get(launch["worker"], {}), made_at.get(owner, {}))
        # Each read with where it was and whether a parent of the reader made that store, ready
        # before the open began.
        reads = [
            (
                opened["location"],
                child_state(read, wanted, release),
                parents.get(_key(found["process"]), {}).get(_place(opened["location"]), math.inf)
                < opened["at"],
            )
            for found in launch["processes"]
            for opened in found["opens"]
            for read in opened["reads"]
        ] + [
            (None, child_state(read, wanted, release), False)
            for found in launch["processes"]
            for read in found["outside"]
        ]
        # An in-memory database is only ever the process's own that reads it.
        unmade = [
            (where, parent)
            for where, state, parent in reads
            if state == RELEASE and where not in made.get(owner, set()) and where != MEMORY
        ]
        states = {state for _, state, _ in reads}
        # A connection no backend's open made, to a database none of the launch's opens named:
        # what it read no `read` shows.
        opened_at = {o["location"] for found in launch["processes"] for o in found["opens"]}
        raw = any(
            not c["in_open"] and c["location"] not in opened_at
            for found in launch["processes"]
            for c in found["connects"]
        )
        connected += raw
        quiet = "connected" if raw else "nothing"
        if not launch["processes"] and site_less(launch):
            kind = "site-less"
        elif not launch["processes"]:
            # Accepted only by the record of every program executed under it.
            why = previous_suite_execs.account(run.get("execs"), launch)
            kind = previous_suite_execs.NO_PYTHON if why is None else "missing"
            ran = (
                os.path.basename(launch.get("program") or "") or "a program the ledger did not name"
            )
            if why is not None:
                problems.append(
                    f"no report from a launch of {owner} ({ran} ran, and nothing of it reported: "
                    f"{why})"
                )
        elif own_catalog:
            kind = "own-catalog" if reads else quiet
        elif OTHER in states:
            kind = "other"
            problems.append(f"a launch of {owner} read another layout than the template's")
        elif not all(parent for _, parent in unmade):
            kind = "other"
            problems.append(
                f"a launch of {owner} read the release's own layout in a store no child of the "
                "test made, nor a parent of the reader for it"
            )
        else:
            kind = (
                TEMPLATE if TEMPLATE in states else PARENT if unmade else "own" if reads else quiet
            )
        classes[kind] += 1
        if any(
            found["wrote_outside"]
            or any(_wrote(opened, wanted, release) for opened in found["opens"])
            for found in launch["processes"]
        ):
            wrote[kind] += 1
        reasons = tuple(
            sorted({report["declared"][n][1] for n in nodes if n in report["declared"]})
        )
        by_reason.setdefault(reasons, Counter())[kind] += 1
    if problems:
        shown = Counter(problems)
        raise ValueError(
            "child processes not accounted for by what they read: "
            + "; ".join(f"{text} ({n})" if n > 1 else text for text, n in list(shown.items())[:20])
        )
    return {
        "launches": len(launches),
        "processes": len(evidence["processes"]),
        "below": sum(max(len(launch["processes"]) - 1, 0) for launch in launches),
        "spare": spare,
        # Launches that connected to a database outside a store's backend, whatever their class.
        "connected": connected,
        "classes": dict(sorted(classes.items())),
        "wrote": dict(sorted(wrote.items())),
        "by_reason": [
            {"reasons": list(reasons), "classes": dict(sorted(found.items()))}
            for reasons, found in sorted(by_reason.items())
        ],
    }


def check_ordinary(summary: Document, ordinary: Document) -> None:
    """Node by node, the same results as on the stores it makes itself: no test newly skipped."""
    for key in (
        "format",
        "release",
        "postgres_configured",
        "collection_sha256",
        "results_sha256",
        "warnings_sha256",
        "repetitions",
        "passed",
        "skipped",
        "deselected",
    ):
        if ordinary.get(key) != summary[key]:
            raise ValueError(f"the ordinary run differs from the one on the template: {key}")
    if ordinary.get("fixtures") != "ordinary":
        raise ValueError("--ordinary needs a summary of a run without a template")


def environment(
    root: Path, home: Path, *, postgres: bool = False, pooler: bool = False
) -> dict[str, str]:
    """No ambient Python, pytest, database, pin-writing or deployment settings. With `pooler`,
    PgBouncer in front of the same server and the lock check, as candidate CI runs a suite."""
    bins = [
        path
        for path in os.get_exec_path()
        if Path(path).is_absolute() and not (Path(path).parent / "pyvenv.cfg").exists()
    ]
    env = older.child_environment(
        home,
        PATH=os.pathsep.join([str(root / ".venv/bin"), *bins]),
        TMPDIR=str(home),
        HYPOTHESIS_STORAGE_DIRECTORY=str(home / "hypothesis"),
        UV_OFFLINE="1",
        UV_PYTHON_DOWNLOADS="never",
        PIP_NO_INDEX="1",
        # _run passes -I and -B to the interpreter. Exporting their
        # equivalents changes the tag's clean-shell quickstart test.
        GIT_NO_LAZY_FETCH="1",
        GIT_ALLOW_PROTOCOL="file",
    )
    if postgres:
        # Never opt in via inheritance alone. No host overrides or connection options.
        url = os.environ.get("MENDARI_TEST_DATABASE_URL", "")
        if not LOCAL_DATABASE.fullmatch(url):
            raise ValueError("supply the dedicated loopback mendari_test URL for --postgres")
        env["MENDARI_TEST_DATABASE_URL"] = url
        if pooler:
            pool = os.environ.get("MENDARI_TEST_POOLER_URL", "")
            if not LOCAL_DATABASE.fullmatch(pool) or urlsplit(pool).port == urlsplit(url).port:
                raise ValueError("use a distinct loopback pooler for mendari_test")
            env.update(MENDARI_TEST_POOLER_URL=pool, MENDARI_LOCK_RATCHET="check")
    return env


def worker_status(session: Document, workers: int) -> str:
    """Expose only expected worker labels and numeric statuses in ephemeral CI logs."""

    def status(section: str, name: str) -> str:
        records = session.get(section)
        if not isinstance(records, dict) or name not in records:
            return "missing"
        code = records[name]
        if section == "workers":
            code = code.get("exitstatus") if isinstance(code, dict) else None
        return str(code) if type(code) is int else "invalid"

    errors = session.get("worker_channel_errors", [])
    lines = []
    for index in range(workers):
        name = f"gw{index}"
        channel_error = str(name in errors) if isinstance(errors, list) else "invalid"
        lines.append(
            f"{name} session={status('final_sessions', name)} "
            f"command={status('worker_returncodes', name)} "
            f"process={status('worker_process_returncodes', name)} "
            f"witness={status('workers', name)} "
            f"channel_error={channel_error}"
        )
    return "\n".join(lines)


def _check_session(session: Document, failed: str | None = None) -> None:
    """Every status zero. With `failed`, the worker (or `local`) whose test a rerun rule names:
    that worker and the controller say pytest's "tests failed", 1, and nothing else."""

    def wanted(name: str) -> int:
        return int(failed is not None and name in ("controller", failed))

    if session.get("worker_channel_errors", []) != []:
        raise ValueError("predecessor worker channel did not finish cleanly")
    if any(
        type(session.get(key)) is not int or session[key] != wanted("controller")
        for key in ("exitstatus", "controller_returncode", "controller_command")
    ):
        raise ValueError("failed or unfinished predecessor session")
    returns = session.get("worker_returncodes")
    processes = session.get("worker_process_returncodes")
    workers = session.get("workers")
    final = session.get("final_sessions")
    if (
        not isinstance(returns, dict)
        or not isinstance(processes, dict)
        or not isinstance(workers, dict)
        or not isinstance(final, dict)
        or set(final) != {"controller", *workers}
        or any(type(value) is not int or value != wanted(name) for name, value in final.items())
        or returns.keys() != workers.keys()
        or processes.keys() != workers.keys()
        or any(
            type(code) is not int
            or code != wanted(name)
            or type(processes[name]) is not int
            or processes[name] != 0
            or not isinstance(workers[name], dict)
            or type(workers[name].get("exitstatus")) is not int
            or workers[name]["exitstatus"] != code
            for name, code in returns.items()
        )
    ):
        raise ValueError("missing, inconsistent or failed predecessor worker return")
    warnings = session.get("warnings")
    if not isinstance(warnings, list) or any(
        not isinstance(item, list)
        or len(item) != 6
        or not all(isinstance(field, str) for field in item)
        or not SHA256.fullmatch(item[-1])
        for item in warnings
    ):
        raise ValueError("incomplete predecessor warning observation")


def check_inventory(reference: Document, modules: list[str]) -> None:
    check_collection(reference, modules, release())


def check_collection(reference: Document, modules: list[str], pinned: Document) -> None:
    """Check a default collection against the expected source and tracked modules."""
    _check_session(reference)
    source, collection = reference["source"], reference["collection"]
    if (
        reference["reports"]
        or reference["workers"]
        or source["version"] != pinned["version"]
        or source["writers"] != pinned["writers"]
        or source["module"] != "src/mendari/__init__.py"
        or source.get("interpreter") != ".venv/bin/python"
        or not SHA256.fullmatch(source.get("environment_sha256", ""))
        or not all(source.get(name) for name in ("python", "pytest", "xdist"))
        or type(source.get("postgres_configured")) is not bool
    ):
        raise ValueError("wrong release, writer marks or incomplete reference collection")
    selected, excluded = collection["selected"], collection["deselected"]
    files = {node.partition("::")[0] for node in [*selected, *excluded]}
    if not modules or collection["modules"] != modules or sorted(files) != modules:
        raise ValueError("a tagged test module was omitted, empty or added")
    if (
        not selected
        or len(selected) != len(set(selected))
        or set(selected).intersection(excluded)
        or any(not marks or set(marks) - previous_suite.EXCLUDED for marks in excluded.values())
    ):
        raise ValueError("invalid predecessor node inventory")


def check_recorded(reference: Document, inventory: Path) -> None:
    """The interpreter, installed dependencies and tests of a reviewed report, by its digests.
    A machine that differs would compare with itself and still not be what was reviewed."""
    recorded = check_contracts.read(inventory)
    for key, name in (("source_sha256", "source"), ("collection_sha256", "collection")):
        if previous_suite.digest(reference[name]) != recorded[key]:
            raise ValueError(f"the {name} differs from the recorded inventory ({inventory.name})")


def reviewed_skips() -> Path:
    """Every test the recorded reports skip, by its reason."""
    return ROOT / f"notes/plans/e6-trials/released-{release()['version']}/skips.json"


def check_reruns() -> None:
    """A rerun rule is reviewed for its release alone."""
    for rule in RERUNS:
        if rule.release != older.LATEST.version:
            raise ValueError(
                f"the rerun rule for {rule.release} has lapsed: the pinned release is "
                f"{older.LATEST.version}. Remove it from scripts/previous_suite.py"
            )


def _holder(run: Document, node: str) -> str | None:
    """The worker, or `local`, whose results hold the node."""
    reports = run.get("reports")
    held = [
        name
        for name, cases in (reports.items() if isinstance(reports, dict) else [])
        if isinstance(cases, dict) and node in cases
    ]
    return held[0] if len(held) == 1 else None


def rerun_rule(run: Document) -> Rerun | None:
    """The rule that lets this run's failure be run again: one test alone failed, at its call, in
    the way the rule names, and no failure is missing from the report. Two failures, even of two
    tests that rules name, are no rule's (Rerun)."""
    reports = run.get("reports")
    failures = run.get("failures")
    if not isinstance(reports, dict) or not isinstance(failures, list) or len(failures) != 1:
        return None
    failed = [
        node
        for cases in reports.values()
        if isinstance(cases, dict)
        for node, phases in cases.items()
        if not isinstance(phases, list)
        or any(not isinstance(phase, list) or phase[1:2] == ["failed"] for phase in phases)
    ]
    (failure,) = failures
    for rule in RERUNS:
        worker = _holder(run, rule.node)
        if (
            failed == [rule.node]
            and worker is not None
            and reports[worker][rule.node] == FAILED
            and run.get("failures_omitted") == 0
            and isinstance(failure, dict)
            and failure.get("worker", "local") == worker
            and (failure.get("node"), failure.get("phase"), failure.get("type"))
            == (rule.node, "call", rule.error)
            and isinstance(failure.get("text"), str)
            and re.search(rule.signature, failure["text"])
        ):
            return rule
    return None


def _rerun(reference: Document, run: Document) -> Rerun | None:
    """The rule a run's attempts were made under, once one full pass of the test ends them."""
    attempts = run.get("reruns")
    if attempts is None:
        return None
    check_reruns()
    rule = rerun_rule(run)
    if rule is None or not isinstance(attempts, list) or not 1 <= len(attempts) <= rule.attempts:
        raise ValueError("a rerun no reviewed rule allows, or more attempts than it allows")
    # Selecting a test by its id, pytest may report its module's collection or not.
    alone = [
        {"modules": modules, "selected": [rule.node], "deselected": {}}
        for modules in ([], [rule.node.partition("::")[0]])
    ]
    for number, attempt in enumerate(attempts, 1):
        if (
            not isinstance(attempt, dict)
            or attempt.get("source") != reference["source"]
            or attempt.get("collection") not in alone
            or attempt.get("workers") != {}
            or attempt.get("warnings") != []
            or not isinstance(attempt.get("reports"), dict)
            or attempt["reports"].keys() != {"local"}
            or attempt["reports"]["local"].keys() != {rule.node}
        ):
            raise ValueError("a rerun attempt ran another test, source, worker set or warning")
        if attempt["reports"]["local"][rule.node] == PASSED and number == len(attempts):
            _check_session(attempt)
            return rule
        if rerun_rule(attempt) is not rule:
            raise ValueError("a rerun attempt passed before the last or failed another way")
        _check_session(attempt, "local")
    raise ValueError(f"{rule.node} failed each of its {len(attempts)} attempts")


def rerun_record(run: Document) -> Document | None:
    """What the summary says of a run's attempts: the test, why, and how each ended."""
    attempts = run.get("reruns")
    if attempts is None:
        return None
    rule = rerun_rule(run)
    if rule is None:
        raise ValueError("a rerun no reviewed rule allows")
    return {
        "node": rule.node,
        "release": rule.release,
        "reason": rule.reason,
        "attempts": [
            "passed" if found["reports"]["local"][rule.node] == PASSED else "failed"
            for found in attempts
        ],
    }


def read_run(folder: Path, number: int, limit: int) -> Document:
    """A run's report, with the reports of the attempts its rerun made, in their order."""
    run: Document = check_contracts.read(folder / f"run-{number}.json", limit=limit)
    if not isinstance(run, dict) or "reruns" in run:
        raise ValueError("a run's report holds what only its attempt files can")
    names = {path.name for path in folder.glob(f"run-{number}.rerun-*.json")}
    expected = [f"run-{number}.rerun-{n}.json" for n in range(1, len(names) + 1)]
    if names != set(expected):
        raise ValueError("a rerun attempt is missing or misnamed")
    if names:
        run["reruns"] = [check_contracts.read(folder / name, limit=limit) for name in expected]
    # A record of what was executed is the one the observer's output kept beside it gives.
    for name, found in zip(
        [f"run-{number}.json", *expected], [run, *run.get("reruns", [])], strict=True
    ):
        if "execs" in found:
            previous_suite_execs.kept(folder / name.removesuffix(".json"), found["execs"])
    return run


def rerun_files(folder: Path, number: int) -> list[Path]:
    return sorted(folder.glob(f"run-{number}.rerun-*.json"))


def check_outcomes(results: Document, backend: str, inventory: Path) -> None:
    """Hold one run's outcomes to the reviewed skips, then to the reviewed report's digest.

    Runs that agree with each other can all skip the same test for want of a program or a
    server. The list names what may be skipped, and the digest is every test's every phase."""
    found: dict[str, list[str]] = {}
    for node, phases in results.items():
        for phase in phases:
            if phase[1] == "skipped":
                found.setdefault(phase[2], []).append(node)
    reviewed = {
        previous_suite.digest(f"Skipped: {reason}"): (reason, row)
        for reason, row in check_contracts.read(reviewed_skips())[backend].items()
    }
    problems = []
    for reason in sorted(found.keys() | reviewed.keys()):
        nodes = sorted(found.get(reason, []))
        said, row = reviewed.get(reason, (f"reason {reason}", {"tests": 0, "sha256": ""}))
        if nodes and previous_suite.digest(nodes) == row["sha256"]:
            continue
        unknown = [node for node in nodes if node not in row.get("nodes", [])]
        problems.append(
            f"{len(nodes)} tests skipped and {row['tests']} reviewed for {said!r}"
            + "".join(f", {node}" for node in unknown[:3])
        )
    if problems:
        raise ValueError("skips differ from the reviewed list: " + "; ".join(problems[:20]))
    if previous_suite.digest(results) != check_contracts.read(inventory)["results_sha256"]:
        raise ValueError(f"the outcomes differ from the recorded inventory ({inventory.name})")


def _results(reference: Document, run: Document, workers: int) -> Document:
    """Every test's phases. A test a rerun rule ran again is the pass of its last attempt."""
    rule = _rerun(reference, run)
    failed = _holder(run, rule.node) if rule else None
    _check_session(run, failed)
    inventory = reference["collection"]
    if run["source"] != reference["source"]:
        raise ValueError("changed predecessor source")
    groups = run["reports"]
    names = {f"gw{i}" for i in range(workers)} if workers else {"local"}
    if set(groups) != names or run["collection"] != (None if workers else inventory):
        raise ValueError("wrong worker set or changed collection")
    expected = {
        name: previous_suite.witness(
            name, reference["source"], inventory, cases, int(name == failed)
        )
        for name, cases in groups.items()
        if workers
    }
    if run["workers"] != expected:
        raise ValueError("missing worker or changed worker source, collection or results")
    results: Document = {}
    for cases in groups.values():
        if not cases or results.keys() & cases.keys():
            raise ValueError("empty or overlapping worker results")
        results.update(cases)
    if set(results) != set(inventory["selected"]):
        raise ValueError("missing or unexpected predecessor results")
    if rule is not None:
        results[rule.node] = copy.deepcopy(PASSED)
    for phases in results.values():
        match phases:
            case [["setup", "passed"], ["call", "passed"], ["teardown", "passed"]]:
                continue
            case [["setup", "skipped", reason], ["teardown", "passed"]] | [
                ["setup", "passed"],
                ["call", "skipped", reason],
                ["teardown", "passed"],
            ] if isinstance(reason, str) and SHA256.fullmatch(reason):
                continue
        raise ValueError("failed, repeated or incomplete predecessor test phases")
    return results


def _check_rerun_layouts(run: Document, wanted: Document) -> None:
    """Each attempt ran on the same template, and its test in the cohort of the whole run."""
    for found in run.get("reruns", []):
        (node,) = found["collection"]["selected"]
        report = found.get("layout")
        if (
            not isinstance(report, dict)
            or report.get("format") != "mendari.layout-run/1"
            or report.get("template") != wanted
            or report.get("whole") is not False
            or report.get("problems") != []
            or report.get("assignments") != {node: run["layout"]["assignments"][node]}
        ):
            raise ValueError("a rerun attempt ran on another template or in another cohort")


def compare(
    reference: Document, runs: list[Document], *, workers: int, layout: Document | None = None
) -> Document:
    """Compare node by node, ignoring only which worker took which work."""
    if len(runs) < 2:
        raise ValueError("need repeated default runs")
    check_reruns()
    inventory = reference["collection"]
    check_inventory(reference, inventory["modules"])
    first = _results(reference, runs[0], workers)
    warnings = runs[0]["warnings"]
    for run in runs[1:]:
        if _results(reference, run, workers) != first or run["warnings"] != warnings:
            raise ValueError("predecessor outcomes, skips or warnings changed")
    layouts = []
    children = []
    for run in runs:
        if layout is not None:
            layouts.append(check_layout(run, layout, inventory["selected"]))
            _check_rerun_layouts(run, layout)
            children.append(check_children(run, layout))
            for found in run.get("reruns", []):
                check_children(found, layout)
        elif any(
            "layout" in found or "children" in found for found in [run, *run.get("reruns", [])]
        ):
            raise ValueError("a layout report from a run that was given no template")
    if any(
        found[key] != layouts[0][key]
        for found in layouts
        for key in ("assignments_sha256", "declarations_sha256")
    ):
        raise ValueError("predecessor layout cohorts changed")
    passed = sum(phases[0][1] == phases[1][1] == "passed" for phases in first.values())
    if not passed:
        raise ValueError("no predecessor node passed")
    pinned = release()
    reruns = [rerun_record(run) for run in runs]
    return {
        "format": "mendari.previous-suite/1",
        "release": pinned,
        "fixtures": "template" if layout is not None else "ordinary",
        **({"layout": layouts[0]} if layouts else {}),
        # What each repetition's child processes read, by what they reported (check_children).
        **({"children": children} if children else {}),
        "layout_hook": pinned["layout_hook"],
        "postgres_configured": reference["source"]["postgres_configured"],
        "workers": workers,
        "repetitions": len(runs),
        "controller_returncodes": [run["controller_returncode"] for run in runs],
        "controller_commands": [run["controller_command"] for run in runs],
        "final_sessions": [run["final_sessions"] for run in runs],
        "worker_returncodes": [run["worker_returncodes"] for run in runs],
        "worker_process_returncodes": [run["worker_process_returncodes"] for run in runs],
        "selected": len(first),
        "deselected": len(inventory["deselected"]),
        "passed": passed,
        "skipped": len(first) - passed,
        "warnings": len(warnings),
        "collection_sha256": previous_suite.digest(inventory),
        "results_sha256": previous_suite.digest(first),
        "warnings_sha256": previous_suite.digest(warnings),
        **({"reruns": reruns} if any(reruns) else {}),
    }


def _write(path: Path, data: Document) -> None:
    with path.open("xb") as handle:
        handle.write(contract_snapshot.encode(data))


def _codes(folder: Path, phase: str) -> Document:
    codes = {}
    for result in folder.glob(f"{phase}-*.json"):
        if result.is_symlink() or not result.is_file() or result.stat().st_size > 32:
            raise ValueError("invalid pytest status record")
        codes[result.stem.removeprefix(f"{phase}-")] = json.loads(result.read_bytes())
    return codes


def _run(
    root: Path,
    out: Path,
    workers: int,
    *,
    postgres: bool,
    pooler: bool = False,
    collect: bool = False,
    layout: str = "",
    rerun: bool = False,
    alone: str = "",
    execs: str = "",
) -> Document:
    return observe_session(
        root,
        out,
        workers,
        lambda folder: environment(root, folder, postgres=postgres, pooler=pooler),
        collect=collect,
        layout=layout,
        rerun=rerun,
        alone=alone,
        children=bool(layout),
        execs=execs,
    )


def observe_session(
    root: Path,
    out: Path,
    workers: int,
    settings: Callable[[Path], dict[str, str]],
    *,
    collect: bool = False,
    layout: str = "",
    show_output: bool = False,
    rerun: bool = False,
    alone: str = "",
    children: bool = False,
    execs: str = "",
) -> Document:
    """Run the same observer for a tagged suite and for candidate CI, with separate settings.
    With `rerun`, a failure a rerun rule names is left for capture to run again; with `alone`,
    only that test runs, serially. With `children` (a tagged suite on a template), every Python
    the tag's environment starts in the session reports what it opened (`install_child_hook`),
    and the run's report keeps those reports beside the pytest processes' ledgers. With `execs`
    too (a bpftrace, run with `sudo -n`), the report keeps what every process this one made
    during the session executed (`previous_suite_execs`)."""
    print(f"Observing {out.name}", flush=True)
    with tempfile.TemporaryDirectory() as scratch:
        folder = Path(scratch).resolve()
        observer = folder / "_previous_suite_observer.py"
        shutil.copyfile(previous_suite.__file__, observer)
        args = ["--collect-only", "-n0"] if collect else [f"-n{workers}"]
        if alone:
            args = ["-n0", f"--previous-suite-rerun={alone}", alone]
        env = settings(folder)
        if layout:
            env[layout_hook.ENV] = layout
            env[layout_hook.REPORT] = str(folder / "layout.json")
        hook = install_child_hook(root, folder) if children else None
        watcher = None
        try:
            if hook is not None and execs:
                watcher = previous_suite_execs.start(execs, folder)
            done = subprocess.run(
                [str(root / ".venv/bin/python"), "-I", "-B", str(observer), *args],
                cwd=root,
                env=env,
                stdout=None if show_output else subprocess.DEVNULL,
                stderr=None if show_output else subprocess.DEVNULL,
                timeout=4 * 60 * 60,
            )
        finally:
            if watcher is not None:
                recorded = previous_suite_execs.stop(
                    watcher, previous_suite_execs.own_process(), out.with_suffix("")
                )
            if hook is not None:
                hook.unlink()
        path = folder / "report.json"
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 64 << 20:
            raise ValueError("missing or oversized pytest observation")
        data: Document = json.loads(path.read_bytes())
        data["controller_returncode"] = done.returncode
        if layout:
            opened = folder / "layout.json"
            if opened.is_symlink() or not opened.is_file() or opened.stat().st_size > 64 << 20:
                raise ValueError("missing or oversized predecessor layout report")
            data["layout"] = json.loads(opened.read_bytes())
        if hook is not None:
            data["children"] = gather_children(folder / "children")
        if watcher is not None:
            data["execs"] = recorded
        data["final_sessions"] = _codes(folder, "session")
        returns = _codes(folder, "return")
        data["controller_command"] = returns.pop("controller", None)
        data["worker_returncodes"] = returns
        _write(out, data)
        if show_output and workers:
            print(worker_status(data, workers), flush=True)
        rule = rerun_rule(data) if rerun else None
        _check_session(data, _holder(data, rule.node) if rule else None)
        if set(returns) != {f"gw{i}" for i in range(workers)}:
            raise ValueError("unexpected final predecessor worker set")
        return data


def _attempts(
    root: Path, out: Path, number: int, rule: Rerun, settings: Document
) -> list[Document]:
    """The rule's test alone, serially, in the same checkout and settings, until it passes or
    fails another way, at most `rule.attempts` times. Every attempt's report is kept."""
    attempts = []
    for attempt in range(1, rule.attempts + 1):
        checkout(root)
        path = out / f"run-{number}.rerun-{attempt}.json"
        found = _run(root, path, 0, rerun=True, alone=rule.node, **settings)
        attempts.append(found)
        if rerun_rule(found) is not rule:
            break
    return attempts


def capture(
    root: Path,
    out: Path,
    workers: int,
    *,
    postgres: bool = False,
    pooler: bool = False,
    layout: str = "",
    ordinary: Path | None = None,
    repetition: int | None = None,
    inventory: Path | None = None,
    execs: str = "",
) -> Document:
    """A compared pair, or with `repetition` the evidence of one half of a pair. Half a pair
    has no summary: previous_suite_evidence.py compares it with the other half. With `execs`
    (a bpftrace) a session on a template keeps what every process it made executed."""
    if out.is_relative_to(root) or workers < 0:
        raise ValueError("use a new output directory outside the checkout and nonnegative workers")
    if repetition is not None:
        if repetition not in (1, 2) or ordinary is not None:
            raise ValueError("one repetition is the first or the second, compared with its pair")
    elif bool(layout) != (ordinary is not None):
        raise ValueError("a template and the summary of the ordinary runs go together")
    if pooler and not postgres:
        raise ValueError("a pooler goes with the server behind it")
    if inventory is not None and pooler is not postgres:
        raise ValueError("the recorded Postgres inventory was made through a pooler")
    check_reruns()
    wanted = template(layout) if layout else None
    modules = checkout(root)
    out.mkdir(mode=0o700, parents=True, exist_ok=False)
    reference = _run(
        root, out / "collection.json", 0, postgres=postgres, pooler=pooler, collect=True
    )
    check_inventory(reference, modules)
    if reference["source"]["postgres_configured"] is not postgres:
        raise ValueError("unexpected predecessor database configuration")
    if inventory is not None:
        check_recorded(reference, inventory)
    runs = []
    for number in (1, 2) if repetition is None else (repetition,):
        checkout(root)
        path = out / f"run-{number}.json"
        settings: Document = {
            "postgres": postgres,
            "pooler": pooler,
            "layout": layout,
            "execs": execs,
        }
        run = _run(root, path, workers, rerun=True, **settings)
        rule = rerun_rule(run)
        if rule is not None:
            run["reruns"] = _attempts(root, out, number, rule, settings)
        results = _results(reference, run, workers)
        if inventory is not None:
            check_outcomes(results, "paired" if postgres else "sqlite", inventory)
        runs.append(run)
    checkout(root)
    if repetition is not None:
        if wanted is not None:
            check_layout(run, wanted, reference["collection"]["selected"])
            for found in [run, *run.get("reruns", [])]:
                check_children(found, wanted)
        record = rerun_record(run)
        return {
            "format": "mendari.previous-suite-repetition/1",
            "repetition": repetition,
            "results_sha256": previous_suite.digest(results),
            **({"rerun": record} if record else {}),
        }
    summary = compare(reference, runs, workers=workers, layout=wanted)
    if ordinary is not None:
        check_ordinary(summary, check_contracts.read(ordinary))
    _write(out / "summary.json", summary)
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--checkout", required=True, type=Path, help="clean tag with its own .venv")
    parser.add_argument("--out", required=True, type=Path, help="new evidence directory")
    parser.add_argument("--workers", type=int, default=0, help="local xdist workers (0 for serial)")
    parser.add_argument(
        "--postgres", action="store_true", help="also use a dedicated local test database"
    )
    parser.add_argument(
        "--pooler",
        action="store_true",
        help="with --postgres: also its PgBouncer, and the lock check, as candidate CI does",
    )
    parser.add_argument(
        "--layout",
        default="",
        metavar="FILE#SHA256",
        help="a template of the next layout, for a predecessor that ships the hook",
    )
    parser.add_argument(
        "--ordinary",
        type=Path,
        metavar="SUMMARY",
        help="with --layout: the summary of the same suite's runs without one",
    )
    parser.add_argument(
        "--repetition",
        type=int,
        choices=(1, 2),
        help="only this run of the pair, for previous_suite_evidence.py to compare",
    )
    parser.add_argument(
        "--inventory",
        type=Path,
        metavar="REPORT",
        help="refuse another interpreter, dependency, test, skip or outcome than this report's",
    )
    parser.add_argument(
        "--execs",
        default="",
        metavar="BPFTRACE",
        help=(
            "with --layout: a bpftrace, run with `sudo -n`, that records every program each "
            "session executes, by which a launch with no report is accepted (no-python)"
        ),
    )
    args = parser.parse_args()
    try:
        summary = capture(
            args.checkout.resolve(),
            args.out.resolve(),
            args.workers,
            postgres=args.postgres,
            pooler=args.pooler,
            layout=args.layout,
            ordinary=args.ordinary,
            repetition=args.repetition,
            inventory=args.inventory,
            execs=args.execs,
        )
    except ValueError as error:
        parser.error(str(error))
    except (KeyError, OSError, TypeError, subprocess.SubprocessError):
        parser.error("could not collect complete predecessor evidence")
    print(json.dumps(summary, sort_keys=True))


if __name__ == "__main__":
    main()
