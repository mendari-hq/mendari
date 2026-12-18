# SPDX-License-Identifier: Apache-2.0
"""How often does the organization isolation check fire when nothing disturbs B (statement 5,
the critique's item 8; notes/plans/e3-trials/load-diagnostics.md, "The isolation check's noise
floor")?

    uv run python -m tests.support.load_job --part orgs --calibrate-isolation --json 1.json
    uv run python -m tests.support.isolation_calibration DIRECTORY --dispatches dispatches.json

The orgs part compares B's p99 beside A at twice its share with B's p99 alone, and calls it over
when beside is more than `ORG_MARGIN` (20%) above alone (`load_job.isolation`, still under
`NOT_YET_HELD`). That reading assumes two phases of B by itself would come out within 20% of each
other. This is the A/A run that tests it: `--calibrate-isolation` is the orgs part as the job
runs it, B's schedule unchanged, with A and the strangers offering nothing at all, so both phases
the check compares are B beside nobody. One difference from the job: the ordinary job runs orgs
after overload in one process, on a runner the overload has warmed; a calibration run is orgs
alone on a fresh runner. Each part starts its own world and servers, so it is likely small, but it
is not nothing. A run judges nothing (`unjudged`). The rule was written
and tested before any run, judges no job, and changes only with `RULE`.

**The margin is the job's own** (`load_job._over_limit`, `ORG_MARGIN`): this module has none,
and no result of it widens the job's. A `noisy` verdict asks for more of B's answers in each
phase, never a wider margin.

**A run** counts as one of:

- `over`: the check fires, beside nobody: B's p99 in the phase "beside" is over its p99 alone by
  more than the margin, exactly as `isolation` reads it.
- `under`: it does not.
- `spoiled`: the harness did not do what it says (A or the strangers sent anything, B's stream
  fell behind or lagged in either phase, either p99 is not a finite figure), or the server failed
  B (B refused in either phase, an answer that was neither, a decision answered and not recorded,
  a chain that does not verify). Such a run says nothing of noise.

**All runs**, in dispatches of `RUNS_A_DISPATCH` at one commit, in the order they were made,
until `RUNS` were made; a dispatch after that is not read. **The calibration is the commit it was
first dispatched at**, under its title: dispatches at any other commit are never read, so a verdict
(`undecided` too) is not tried again at a new commit. It stands unless `RULE` is raised with a
written reason, which changes the title and starts the runs afresh. A lost run (no report, or its
repeat run again) and a spoiled one count against `quiet` and for nothing else. Then:

- `noisy`: the check fired on at least `NOISY_LEAST` runs. Beside nobody it fires often enough
  that one run beside A failing it is not, by itself, evidence of A: the check needs more of B's
  answers in each phase before its result is read.
- `quiet`: it fired on at most `QUIET_MOST`, with the lost and spoiled runs counted as if they had
  fired. With one of twenty, its false alarm rate on these runners is under about 22% at 95%
  confidence (one-sided, Clopper and Pearson; under 14% with none). That the check rarely fires
  beside nobody is not alone what makes B's p99 beside A several times B's alone (`NOT_YET_HELD`)
  A's doing: the ratios beside nobody (`ratios`, their `most` above all) say how far from 1 the
  runner alone moves it.
- `undecided`: anything else.

The verdict also gives each run's ratio, beside over alone: reported, never read by the rule.

GitHub's listing of the dispatches says how many there were (the note has the command), so one
whose reports are not given is ten lost runs, and not left out unseen."""

from __future__ import annotations

import json
import math
import os
import statistics
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from tests.support import late_refusal as first
from tests.support import load_job as job

RULE = "mendari-isolation-aa/1"
# The title of its dispatches (`run-name` in load.yml), which names the rule: a rule raised is
# dispatched under a title of its own, and starts afresh. And the variable the job names its
# repeat in.
TITLE = f"load: isolation calibration ({RULE})"
REPEAT = "MENDARI_ISOLATION_AA_REPEAT"
PART = "isolation_calibration"
# The two phases the check compares.
COMPARED = ("alone", "beside")
RUNS_A_DISPATCH = 10
RUNS = 20
QUIET_MOST = 1
NOISY_LEAST = 2

Found = dict[str, Any]


def _dispatch() -> dict[str, int] | None:
    """Which run of which dispatch this is, or None where no dispatch made it."""
    told = [os.environ.get(x, "") for x in ("GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT", REPEAT)]
    if not all(told):
        return None
    return dict(zip(("run_id", "attempt", "repeat"), map(int, told), strict=True))


def run_found(orgs: Found, offered: Mapping[str, Found], others_sent: int) -> Found:
    """What one run of the orgs part with nobody beside B records for the rule: `offered`, what
    B's stream sent in each compared phase against what it offers (`load_job.offered_found`);
    `others_sent`, how many requests A and the strangers sent in all."""
    harness = [
        each for phase in COMPARED for each in job.judge_offered(f"B {phase}", offered[phase])
    ]
    if others_sent:
        harness.append(f"A or the strangers sent {others_sent} request(s): B was not beside nobody")
    failed = []
    for phase in COMPARED:
        refused = sum(n for code, n in orgs["b_statuses"].get(phase, {}).items() if code != "200")
        if refused:
            failed.append(f"B was refused {refused} time(s) in the phase {phase}")
    if orgs["misanswered"]["count"]:
        failed.append(f"{orgs['misanswered']['count']} answer(s) neither a success nor a refusal")
    failed += job.judge_kept(orgs)
    alone, beside = (orgs["b_p99_s"][phase] for phase in COMPARED)
    return {
        "rule": RULE,
        "dispatch": _dispatch(),
        "processor": first._processor(),
        "alone_p99_s": alone,
        "beside_p99_s": beside,
        "over": job._over_limit(beside, alone),
        "harness": harness,
        "failed": failed,
    }


def reading(found: Found) -> Found:
    """What one run counts as, and why."""
    if found.get("rule") != RULE:
        raise SystemExit(f"a run of the rule {found.get('rule')}, not {RULE}")
    alone, beside = found["alone_p99_s"], found["beside_p99_s"]
    if found["harness"] or found["failed"]:
        return {"counted": "spoiled", "why": "; ".join([*found["harness"], *found["failed"]])}
    if not (math.isfinite(alone) and math.isfinite(beside)):
        return {"counted": "spoiled", "why": "B's p99 is not a finite figure in both phases"}
    counted = "over" if job._over_limit(beside, alone) else "under"
    return {
        "counted": counted,
        "why": f"beside {beside * 1000:.1f} ms, alone {alone * 1000:.1f} ms",
    }


def _ratio(found: Found) -> float | None:
    alone, beside = found["alone_p99_s"], found["beside_p99_s"]
    if not (math.isfinite(alone) and math.isfinite(beside)) or alone <= 0:
        return None
    return round(beside / alone, 3)


def verdict(dispatches: Sequence[Mapping[int, Found]]) -> Found:
    """What the runs show: each dispatch's runs by repeat, in the order they were made. Those
    after the dispatch where the rule stops are not read."""
    read: list[Found] = []
    used = 0
    for runs in dispatches:
        if used * RUNS_A_DISPATCH >= RUNS:
            break
        read += [runs[repeat] for repeat in sorted(runs)]
        used += 1
    expected = used * RUNS_A_DISPATCH
    counted = [reading(each)["counted"] for each in read]
    over, spoiled = counted.count("over"), counted.count("spoiled")
    lost = expected - len(read)
    more = expected < RUNS
    said = "undecided"
    if more:
        why = f"{expected} of the {RUNS} runs made: dispatch again"
    else:
        if over >= NOISY_LEAST:
            said = "noisy"
        elif over + spoiled + lost <= QUIET_MOST:
            said = "quiet"
        why = (
            f"the check fired beside nobody in {over} of {expected} runs, with {spoiled} spoiled "
            f"and {lost} lost; noisy at {NOISY_LEAST} or more, quiet at {QUIET_MOST} or fewer "
            "with the spoiled and lost counted as fired"
        )
    ratios = [r for r in map(_ratio, read) if r is not None]
    return {
        "rule": RULE,
        "verdict": said,
        "why": why,
        "more_runs_wanted": more,
        "dispatches_read": used,
        "expected": expected,
        "over": over,
        "spoiled": spoiled,
        "lost": lost,
        "ratios": {
            "each": ratios,
            "median": statistics.median(ratios) if ratios else None,
            "most": max(ratios, default=None),
        },
    }


def reports(folders: Sequence[Path]) -> list[first.Report]:
    """Every report under `folders`, in order: of this rule, one commit and one baseline, each made
    by a dispatch and none given twice. Any other report, a judged run's or another experiment's,
    is refused."""
    kept: dict[tuple[int, int, int], first.Report] = {}
    for path in sorted(each for folder in folders for each in folder.rglob("*.json")):
        report = json.loads(path.read_bytes())
        parts = report.get("parts", {}) if isinstance(report, dict) else {}
        found = parts.get("orgs", {}).get(PART, {})
        if found.get("rule") != RULE or set(parts) != {"orgs"}:
            raise SystemExit(f"{path} is no report of the rule {RULE}")
        if not (of := found["dispatch"]):
            raise SystemExit(f"{path} was made outside a dispatch: it is no run of the calibration")
        if not 1 <= of["repeat"] <= RUNS_A_DISPATCH:
            raise SystemExit(f"{path} is repeat {of['repeat']}, of {RUNS_A_DISPATCH}")
        name = (of["run_id"], of["attempt"], of["repeat"])
        if name in kept:
            raise SystemExit(f"{path} is a report given twice")
        kept[name] = first.Report(*name, report["commit"], report["baseline"], found)
    of_one = {(each.commit, each.baseline) for each in kept.values()}
    if len(of_one) > 1:
        raise SystemExit(f"the reports are not of one commit and one baseline: {sorted(of_one)}")
    return [kept[name] for name in sorted(kept)]


def dispatches(
    listing: Path, given: Sequence[first.Report], title: str = TITLE, rule: str = RULE
) -> tuple[list[int], list[int]]:
    """From GitHub's listing, the calibration's dispatches at the first commit it was dispatched
    at, in the order made, and the numbers of those at other commits. Reports of another commit
    are refused: a dispatch at a later commit is no new calibration. Another trial tied to its
    first commit (`matched_cap.py`) reads its own by its `title` and `rule`."""
    listed = [
        each
        for each in json.loads(listing.read_bytes())
        if each["displayTitle"] == title and each["event"] == "workflow_dispatch"
    ]
    if not listed:
        raise SystemExit(f"{listing} lists no dispatch titled {title!r}")
    if not given:
        raise SystemExit("no report given names the commit whose dispatches are to be read")
    calibrated = min(listed, key=lambda each: each["number"])["headSha"]
    if not calibrated.startswith(given[0].commit):
        raise SystemExit(
            f"the trial was first dispatched at {calibrated[:12]}, and these reports are of "
            f"{given[0].commit}: its verdict stands unless {rule} is raised with a written reason"
        )
    return first.dispatches(listing, given, title)


def by_dispatch(given: Sequence[first.Report], made: Sequence[int]) -> list[dict[int, Found]]:
    """Each dispatch's first attempt's runs by repeat: a repeat run again is not read."""
    return [
        {each.repeat: each.found for each in given if each.run_id == run_id and each.attempt == 1}
        for run_id in made
    ]


def lines(
    given: Sequence[first.Report], made: Sequence[int], others: Sequence[int], alone: bool
) -> list[str]:
    """The verdict as Markdown: every report given is in it, whatever it showed."""
    said = verdict(by_dispatch(given, made))
    out = [
        f"### Isolation check beside nobody{', this dispatch alone' if alone else ''}: "
        f"{said['verdict']}",
        "",
        f"{said['why']}. Ratios beside over alone: median {said['ratios']['median']}, most "
        f"{said['ratios']['most']}. Reported, not judged.",
        "",
    ]
    if alone:
        out += [
            "If the calibration was dispatched before at this commit, this is no verdict: read "
            "every dispatch together, with `--dispatches`.",
            "",
        ]
    if others:
        out += [f"Not read, dispatches of it at other commits: {', '.join(map(str, others))}.", ""]
    out += [
        "| Dispatch, repeat | Processor | B alone p99 (ms) | B beside nobody p99 (ms) | Counted |",
        "|---|---|---:|---:|---|",
    ]
    read_ids = made[: said["dispatches_read"]]
    for each in sorted(given, key=lambda each: (made.index(each.run_id), each.repeat)):
        run = each.found
        counted = reading(run)["counted"]
        if each.attempt != 1:
            counted = f"not read: attempt {each.attempt}, a repeat run again"
        elif each.run_id not in read_ids:
            counted = "not read: dispatched after the calibration stopped"
        out.append(
            f"| {each.run_id}, {each.repeat} | {run.get('processor') or 'unknown'} "
            f"| {run['alone_p99_s'] * 1000:.1f} | {run['beside_p99_s'] * 1000:.1f} | {counted} |"
        )
    return out


def main(argv: list[str] | None = None) -> int:
    args = first.parsed(__doc__ or "", argv)
    given = reports(args.folders)
    if args.dispatches:
        made, others = dispatches(args.dispatches, given)
    else:
        made, others = first.asked(args, given, TITLE)
    first.say(lines(given, made, others, args.this_dispatch), args.summary)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
