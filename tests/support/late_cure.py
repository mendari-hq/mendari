# SPDX-License-Identifier: Apache-2.0
"""Which setting, if any, keeps late refusals out of the load job without losing work: the server
as it ships, `MENDARI_MAX_DECISIONS=12` or `MENDARI_DECISIONS_AT_WORK=8` (statement 5; the rule,
its power and its words in full: notes/plans/e3-trials/late-cure.md)?

    uv run python -m tests.support.late_cure make REPEAT FOLDER install agent300 two-5ms
    uv run python -m tests.support.late_cure pilot FOLDER
    uv run python -m tests.support.late_cure read FOLDER --this-dispatch
    uv run python -m tests.support.late_cure read FOLDER ... --dispatches dispatches.json

The rule was written and tested before any run, judges no job, and changes only with `RULE`. A
verdict changes no default.

**One job** is one runner and fifteen runs of the `overload` part alone (`make`): three rounds of
the three arms at the install's shape, then one run of each with an agent that answers 300 ms
later, then one of each over two processes with the database 5 ms away. The runner is written down
(`machine.json`) before any of them, and its group is read from its processor and cloud alone.

**A block** (`install`, `agent300`, `two-5ms`) is lost or spoiled on its own, so that a job cut at
its time limit loses only what came last. A job with any block lost or spoiled is one of those the
tenth of all jobs is counted over.

**What is printed** before enough slow machines were seen is how many there were, and nothing
else: `--this-dispatch` prints no more whatever it finds, since one dispatch cannot tell whether it
is the first. `--dispatches` prints the verdict once the count is settled. `pilot` says whether the
harness did what it says and gives no result."""

from __future__ import annotations

import argparse
import hashlib
import itertools
import json
import math
import os
import signal
import statistics
import subprocess
import sys
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from typing import Any

from tests.support import isolation_calibration as aa
from tests.support import late_refusal as first
from tests.support import late_refusal_pairs as coin
from tests.support import load_job as job
from tests.support.late_refusal_pairs import shown

RULE = "mendari-late-cure/1"
# The titles of its dispatches (`run-name` in load.yml): the pilot's is no batch's, so that no
# listing of the batches has it. And the variable a job's repeat is in.
TITLE = f"load: late cure runs ({RULE})"
PILOT = "load: late cure pilot, not read"
REPEAT = "MENDARI_LATE_CURE_REPEAT"
PART = "late_cure"
# Written here, whose bytes each run records the hash of. `load_job.LATE_CURE_ARMS` is held equal.
SHIPPED = "shipped"
CURES = ("cap12", "atwork8")  # the simpler first: it is taken where both qualify
ARMS = (SHIPPED, *CURES)
SETTINGS: dict[str, dict[str, str]] = {
    "shipped": {},
    "cap12": {"MENDARI_MAX_DECISIONS": "12"},
    "atwork8": {"MENDARI_DECISIONS_AT_WORK": "8"},
}
# What each server must then say it runs: its slots (`load_server._limits`) and its turns.
LIMITS = {
    "shipped": {"threads": 40, "total": 32, "per_org": 16},
    "cap12": {"threads": 40, "total": 12, "per_org": 6},
    "atwork8": {"threads": 40, "total": 32, "per_org": 16},
}
AT_WORK = {"shipped": 0, "cap12": 0, "atwork8": 8}


@dataclass(frozen=True)
class Block:
    shape: str
    agent_delay_ms: float
    rounds: int


INSTALL, AGENT, TWO = "install", "agent300", "two-5ms"
BLOCKS = {
    INSTALL: Block("install", 0.0, 3),
    AGENT: Block("install", 300.0, 1),
    TWO: Block("two-5ms", 0.0, 1),
}
SMALLER = (AGENT, TWO)
SECONDS = 60.0
ORDERS = tuple(itertools.permutations(ARMS))

SLOW_PROCESSORS = frozenset(
    {
        "AMD EPYC 7763 64-Core Processor",
        "INTEL(R) XEON(R) PLATINUM 8573C",
        "Intel(R) Xeon(R) Platinum 8370C CPU @ 2.80GHz",
    }
)
# The one processor AWS's runners had, in all 37 kept jobs of theirs that name one, and none of the
# 143 on Azure: a machine is known by it where its vendor's name says neither.
AWS_PROCESSORS = frozenset({"Intel(R) Xeon(R) 6975P-C"})
SLOW, AZURE, AWS = "slow", "other Azure", "AWS"
VENDOR = Path("/sys/class/dmi/id/sys_vendor")

JOBS_A_BATCH = 42
MOST_BATCHES = 2
ENOUGH_SLOW = 11
LOST_MOST = Fraction(1, 10)
SHIPPED_LATE_LEAST = 5
BETTER = Fraction(2, 3)
SLOW_HELD, SLOW_BROKEN = 15, 7  # one late run in so many
AZURE_HELD, AZURE_BROKEN = 30, 10
AWS_MOST = 1
ERRORS_WIDE = 2.1  # the standard errors taken off a mean, or put on it
USEFUL, USEFUL_SMALLER = 0.95, 0.90
FORCED_MOST = Fraction(1, 100)
# The code that reads the runs: a report made with other code is refused.
READER = (Path(__file__), *(Path(each.__file__ or "") for each in (coin, aa, first)))

Found = dict[str, Any]
Run = tuple[str, int, str]  # its block, its round and its arm


def order(repeat: int, block: str, round_: int) -> tuple[str, ...]:
    """The arms of this round, as they run: each repeat starts from one of the six orders, each
    round at the install's shape moves it on by one place, and the last block reverses it."""
    starting = ORDERS[repeat % len(ORDERS)]
    if block == TWO:
        return starting[::-1]
    moved = (round_ - 1) % len(ARMS)
    return starting[moved:] + starting[:moved]


def planned(repeat: int, block: str) -> list[Run]:
    """The block's runs, as they run."""
    return [
        (block, round_, arm)
        for round_ in range(1, BLOCKS[block].rounds + 1)
        for arm in order(repeat, block, round_)
    ]


def named(run: Run) -> str:
    return "-".join(map(str, run))


def _dispatch() -> dict[str, int] | None:
    """Which job of which dispatch this is, or None where no dispatch made it."""
    told = [os.environ.get(x, "") for x in ("GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT", REPEAT)]
    if not all(told):
        return None
    return dict(zip(("run_id", "attempt", "repeat"), map(int, told), strict=True))


def reader_digest() -> str:
    """The hash of the code that reads the runs, each file by its name and its bytes."""
    digest = hashlib.sha256()
    for path in READER:
        digest.update(path.name.encode() + b"\0" + path.read_bytes() + b"\0")
    return digest.hexdigest()


def _made(kind: str) -> Found:
    return {"rule": RULE, "kind": kind, "dispatch": _dispatch(), "reader": reader_digest()}


# -- one run -------------------------------------------------------------------------------------


def fix(args: argparse.Namespace) -> str | None:
    """Give a `--late-cure` run its block's shape and agent, or say why it is not one."""
    block = BLOCKS.get(args.block or "")
    if (
        not args.late_cure
        or block is None
        or args.round not in range(1, block.rounds + 1)
        or args.json is None
        or (args.part, args.shape, args.factor) != (["overload"], "install", 1.0)
        or any(
            getattr(args, other)
            for other in (
                "pooler",
                "setting",
                "tree",
                "diagnostics",
                "trial",
                "move_callers",
                "calibrate_isolation",
                "matched_cap",
                "org_isolation",
                "summary",
            )
        )
    ):
        return (
            "--late-cure is one fixed experiment: --part overload alone, --block "
            f"({', '.join(BLOCKS)}) and its --round, its report kept by --json and its figures in "
            "no summary, and no other option but --seconds (a try of other than "
            f"{SECONDS:.0f} s is read as spoiled)"
        )
    args.shape, args.agent_delay_ms = block.shape, block.agent_delay_ms
    return None


def _harness(overload: Found, arm: str, block: str) -> tuple[list[str], list[str]]:
    """What the job's judgement says of the harness, and that with the rest that spoils a run."""
    judged = [*job.judge_offered("the load", overload), *job.judge_counted(overload["counter"])]
    harness = list(judged)
    wanted = BLOCKS[block]
    ran = (overload["shape"], overload["agent_delay_ms"], overload["seconds"])
    if ran != (wanted.shape, wanted.agent_delay_ms, SECONDS):
        harness.append(f"it ran as {ran} (shape, agent's delay, seconds), not as {block} does")
    limits = overload.get("limits") or []
    if not limits or any(each != LIMITS[arm] for each in limits):
        harness.append(f"its servers ran with {limits}, not the {arm} arm's slots")
    turns = [(t.get("each"), t.get("alone", 0)) if t else None for t in overload.get("turns") or []]
    if not turns or any(each != (0, AT_WORK[arm]) for each in turns):
        harness.append(f"its servers had turns of {turns}, not the {arm} arm's")
    if arm == SHIPPED and not overload["latency_shed"]["count"]:
        harness.append("the shipped overload refused nothing: it was no overload")
    return judged, harness


def run_found(
    parts: Mapping[str, Found], arm: str, started: float, *, block: str, round_: int
) -> Found:
    """What one run records for the rule, from the overload part as the job measured it, by the
    job's own functions. `started`: on the clock every process of a machine reads alike."""
    overload = parts["overload"]
    judged, harness = _harness(overload, arm, block)
    wrong = overload["misanswered"]
    broken = {
        "unrecorded": overload["unrecorded"],
        "a chain that does not verify": int(not overload["verified"]),
        "a wrong answer": wrong["neither"],
        "an outcome not AUTO": sum(n for of, n in overload["outcomes"].items() if of != "AUTO"),
    }
    turns = [each or {} for each in overload.get("turns") or []]
    return {
        **_made("run"),
        "block": block,
        "round": round_,
        "arm": arm,
        "started": started,
        "ended": None,
        "harness": harness,
        "broken": {kind: count for kind, count in broken.items() if count},
        "failed": [each for each in job.judge_overload(overload) if each not in judged],
        # Of the answers the job counts wrong, those left are the refusals past its late limit.
        "failed_late": wrong["count"] > wrong["neither"] + wrong["unanswered"],
        "accepted": overload["successes"],
        "accepted_per_s": overload["served_per_s"],
        "refused": overload["latency_shed"]["count"],
        "refusal_p99_ms": overload["latency_shed"]["p99_ms"],
        "late": wrong["late"],
        "latest_ms": wrong["latest_ms"],
        "waited": sum(sum(each.get("waited", {}).values()) for each in turns),
        "forced": sum(each.get("forced", 0) for each in turns),
        "unanswered": wrong["unanswered"],
        "errors": wrong["errors"],
        "outcomes": overload["outcomes"],
    }


def ended(run: Run, started: float, code: int) -> Found:
    """What stands for a run that ended in an error and left no report of its own."""
    block, round_, arm = run
    return {
        **_made("run"),
        "block": block,
        "round": round_,
        "arm": arm,
        "started": started,
        "ended": code,
    }


def machine() -> Found:
    try:
        vendor = VENDOR.read_text(encoding="utf-8").strip()
    except OSError:
        vendor = None
    return {**_made("machine"), "processor": first._processor(), "vendor": vendor}


def group(machine: Found | None) -> str | None:
    """The machine's group, by its names alone; None where they do not say."""
    if machine is None:
        return None
    if machine["processor"] in SLOW_PROCESSORS:
        return SLOW
    vendor = (machine["vendor"] or "").casefold()
    if vendor.startswith("microsoft"):
        return AZURE
    known = vendor.startswith("amazon") or machine["processor"] in AWS_PROCESSORS
    return AWS if known else None


# -- one job -------------------------------------------------------------------------------------


@dataclass
class Job:
    """One runner's reports: its machine, and each run's record. Any may be missing."""

    repeat: int
    machine: Found | None = None
    runs: dict[Run, Found] = field(default_factory=dict)

    @property
    def group(self) -> str | None:
        return group(self.machine)

    def of(self, block: str, arm: str) -> list[Found]:
        """The arm's runs in the block, by round."""
        return [self.runs[block, n, arm] for n in range(1, BLOCKS[block].rounds + 1)]

    def left_out(self, block: str) -> str | None:
        """Why the block is not read, or None: a report missing (lost), or a harness that did not
        do what it says (spoiled)."""
        if self.group is None:
            return "lost: the machine's processor and cloud are not known"
        plan = planned(self.repeat, block)
        if missing := [named(run) for run in plan if run not in self.runs]:
            return f"lost: no report of {', '.join(missing)}"
        if any(each["ended"] is not None for each in self.of(block, SHIPPED)):
            return "lost: a shipped run ended in an error"
        harness = {named(run): self.runs[run].get("harness") for run in plan}
        if wrong := [f"{name}: {'; '.join(why)}" for name, why in harness.items() if why]:
            return f"spoiled: {'; '.join(wrong)}"
        begun = [self.runs[run]["started"] for run in plan]
        if any(a >= b for a, b in itertools.pairwise(begun)):
            return "spoiled: its runs were not in their order"
        return None


def _failed(runs: Iterable[Found]) -> int:
    """The runs that failed the job's whole judgement. One that ended in an error did."""
    return sum(each["ended"] is not None or bool(each["failed"]) for each in runs)


def _late(runs: Iterable[Found]) -> int:
    """The runs that failed the job's late limit. One that ended in an error did."""
    return sum(each["ended"] is not None or each["failed_late"] for each in runs)


def better(one: Job, arm: str) -> bool:
    """Whether the geometric mean of the arm's refusal p99s is at most `BETTER` of shipped's: by
    their products, exactly, so that a run that refused nothing needs no case of its own."""
    if one.left_out(INSTALL):
        return False
    of_arm, shipped = one.of(INSTALL, arm), one.of(INSTALL, SHIPPED)
    if any(each["ended"] is not None for each in of_arm):
        return False

    def product(runs: list[Found]) -> Fraction:
        return math.prod(
            (Fraction(str(each["refusal_p99_ms"])) for each in runs), start=Fraction(1)
        )

    return product(of_arm) <= BETTER ** len(shipped) * product(shipped)


def accepted_log(one: Job, block: str, arm: str) -> float | None:
    """The log of what the arm accepted over what shipped did, over the rounds the arm left a
    report of (a run that ended in an error is counted elsewhere), or None with no such round."""
    both = [
        (mine["accepted"], theirs["accepted"])
        for mine, theirs in zip(one.of(block, arm), one.of(block, SHIPPED), strict=True)
        if mine["ended"] is None
    ]
    if not both:
        return None
    mine, theirs = (max(1, sum(each)) for each in zip(*both, strict=True))
    return math.log(mine / theirs)


# -- the verdict ---------------------------------------------------------------------------------


def spread(logs: Sequence[float]) -> tuple[float, float]:
    """The mean of the logs and its standard error, which fewer than two do not give."""
    if len(logs) < 2:
        return (logs[0] if logs else 0.0), math.inf
    return statistics.fmean(logs), statistics.stdev(logs) / math.sqrt(len(logs))


def _logs(jobs: Iterable[Job], block: str, arm: str) -> list[float]:
    return [each for one in jobs if (each := accepted_log(one, block, arm)) is not None]


def _forced(jobs: Iterable[Job], block: str, arm: str) -> tuple[int, int]:
    runs = [each for one in jobs for each in one.of(block, arm) if each["ended"] is None]
    return sum(each["forced"] for each in runs), sum(each["accepted"] for each in runs)


def newly_broken(jobs: Iterable[Job], block: str, arm: str) -> list[str]:
    """What the arm broke in a job where shipped broke nothing of that kind."""
    said = []
    for one in jobs:
        kinds = [
            {kind for each in one.of(block, of) for kind in each.get("broken", {})}
            for of in (arm, SHIPPED)
        ]
        said += [f"{block}, repeat {one.repeat}: {kind}" for kind in sorted(kinds[0] - kinds[1])]
    return said


def alone(jobs: Iterable[Job], block: str, arm: str) -> tuple[int, int]:
    """The jobs where the arm did worse than shipped on the job's whole judgement (more of its
    runs in the block failed), and those where shipped did worse than it."""
    counts = [tuple(_failed(one.of(block, of)) for of in (arm, SHIPPED)) for one in jobs]
    return sum(a > s for a, s in counts), sum(s > a for a, s in counts)


def _share(part: int, whole: int) -> str:
    return f"{100 * part / whole:.2f}%" if whole else "none"


def _ratio(mean: float, error: float) -> str:
    if not math.isfinite(error):
        return f"{math.exp(mean):.1%}, too few to say how sure"
    low, high = (math.exp(mean + by * ERRORS_WIDE * error) for by in (-1, 1))
    return f"{math.exp(mean):.1%} ({low:.1%} to {high:.1%})"


def smaller(jobs: Sequence[Job], block: str, arm: str) -> Found:
    """Whether the arm keeps the work of a smaller shape, loses some, or neither is shown."""
    read = [one for one in jobs if not one.left_out(block)]
    mean, error = spread(_logs(read, block, arm))
    forced, accepted = _forced(read, block, arm)
    wide, floor = ERRORS_WIDE * error, math.log(USEFUL)
    many = forced > FORCED_MOST * accepted
    if many or mean + wide < floor:
        said = "loses"
    elif mean >= floor and mean - wide >= math.log(USEFUL_SMALLER):
        said = "keeps"
    else:
        said = "unsettled"
    return {
        "said": said,
        "jobs": len(read),
        "why": f"accepted {_ratio(mean, error)} of shipped's over {len(read)} jobs, forced waits "
        f"{_share(forced, accepted)}",
    }


def judged(jobs: Sequence[Job], arm: str) -> Found:
    """One arm against the server as it ships, over every job of the trial."""
    blocks = {name: [one for one in jobs if not one.left_out(name)] for name in BLOCKS}
    read = blocks[INSTALL]
    by_group = {name: [one for one in read if one.group == name] for name in (SLOW, AZURE, AWS)}
    slow = [one for one in jobs if one.group == SLOW]

    def late(name: str, of: str) -> tuple[int, int]:
        runs = [each for one in by_group[name] for each in one.of(INSTALL, of)]
        return _late(runs), len(runs)

    shipped_late = late(SLOW, SHIPPED)[0]
    counted = sum(better(one, arm) for one in slow)
    (slow_late, slow_runs), (azure_late, azure_runs) = late(SLOW, arm), late(AZURE, arm)
    aws_late, aws_runs = late(AWS, arm)
    mean, error = spread(_logs(read, INSTALL, arm))
    wide, floor = ERRORS_WIDE * error, math.log(USEFUL)
    plain = [
        _logs(by_group[SLOW], INSTALL, arm),
        _logs([*by_group[AZURE], *by_group[AWS]], INSTALL, arm),
    ]
    broke = [each for name in BLOCKS for each in newly_broken(blocks[name], name, arm)]
    against = {name: alone(blocks[name], name, arm) for name in BLOCKS}
    worse = [name for name, (mine, theirs) in against.items() if shown(mine, mine + theirs)]
    forced, accepted = _forced(read, INSTALL, arm)
    can_tell = shipped_late >= SHIPPED_LATE_LEAST
    conditions: dict[str, tuple[bool, str]] = {
        "C0": (can_tell, f"shipped failed the late limit in {shipped_late} slow runs"),
        "C1": (shown(counted, len(slow)), f"better in {counted} of {len(slow)} slow jobs"),
        "C2": (
            SLOW_HELD * slow_late <= slow_runs
            and AZURE_HELD * azure_late <= azure_runs
            and aws_late <= AWS_MOST,
            f"failed the late limit in {slow_late} of {slow_runs} slow runs, {azure_late} of "
            f"{azure_runs} on other Azure machines and {aws_late} of {aws_runs} on AWS",
        ),
        "C3": (
            mean - wide >= floor and all(statistics.fmean(logs) >= floor for logs in plain if logs),
            f"accepted {_ratio(mean, error)} of shipped's; on slow machines and on the rest "
            + " and ".join(
                f"{math.exp(statistics.fmean(logs)):.1%}" if logs else "none" for logs in plain
            ),
        ),
        "C4": (
            not broke and not worse,
            f"newly broken: {'; '.join(broke) or 'nothing'}; the arm alone worse, and shipped "
            "alone: " + ", ".join(f"{name} {a} and {s}" for name, (a, s) in against.items()),
        ),
        "C5": (
            forced <= FORCED_MOST * accepted,
            f"forced waits {_share(forced, accepted)} of accepted decisions",
        ),
    }
    missed = [name for name, (held, _) in conditions.items() if not held]
    # Each by itself says the arm does not hold.
    refuted = [
        why
        for so, why in (
            (can_tell and 2 * counted <= len(slow), "half or fewer of the slow jobs are better"),
            (0 < slow_runs <= SLOW_BROKEN * slow_late, "late in 1 in 7 or more of its slow runs"),
            (
                0 < azure_runs <= AZURE_BROKEN * azure_late,
                "late in 1 in 10 or more of its other Azure runs",
            ),
            (mean + wide < floor, "it loses throughput"),
            ("C4" in missed, "it broke or failed what shipped did not"),
            ("C5" in missed, "forced waits over 1%"),
        )
        if so
    ]
    return {
        "verdict": "holds" if not missed else "does not hold" if refuted else "undecided",
        "missed": missed,
        "refuted": refuted,
        "conditions": conditions,
        "smaller": {name: smaller(jobs, name, arm) for name in SMALLER},
    }


def chosen(arms: Mapping[str, Found]) -> tuple[str | None, str]:
    """Which arm the rule recommends, if any, and why. Only one that holds and keeps the work of
    both smaller shapes can be, the simpler where both do."""
    kept = {
        arm: found["verdict"] == "holds"
        and all(each["said"] == "keeps" for each in found["smaller"].values())
        for arm, found in arms.items()
    }
    held = [arm for arm in CURES if arms[arm]["verdict"] == "holds"]
    for arm in CURES:
        if kept[arm]:
            return arm, f"{arm} holds and keeps the work of both smaller shapes"
    if held:
        costs = "; ".join(
            f"{arm} cures the load job and "
            + ", ".join(
                f"{'loses' if each['said'] == 'loses' else 'is unsettled'} at {name} "
                f"({each['why']})"
                for name, each in arms[arm]["smaller"].items()
                if each["said"] != "keeps"
            )
            for arm in held
        )
        return None, costs
    return None, "neither arm holds: the next idea needs a new rule"


def slow_count(jobs: Iterable[Job]) -> int:
    return sum(one.group == SLOW for one in jobs)


def unknown_said(jobs: Sequence[Job]) -> str:
    """How many of a batch's machines the trial cannot place, so loses: no arm's result."""
    unknown = sum(one.group is None for one in jobs)
    return (
        f"{unknown} of its {len(jobs)} jobs are of no known group: a cloud and processor the rule "
        "does not name, or no report of the machine."
    )


def batches_read(batches: Sequence[Sequence[Job]]) -> int | None:
    """How many of the batches the verdict is read over, or None while another is wanted: one
    where it had enough slow machines, else two and never a third."""
    if batches and slow_count(batches[0]) >= ENOUGH_SLOW:
        return 1
    return MOST_BATCHES if len(batches) >= MOST_BATCHES else None


def verdict(batches: Sequence[Sequence[Job]]) -> Found:
    """What the trial shows, from each batch's jobs in the order the batches were dispatched.
    Until enough slow machines were seen, only how many there were."""
    used = batches_read(batches)
    if used is None:
        return {"settled": False, "slow": sum(map(slow_count, batches))}
    jobs = [one for batch in batches[:used] for one in batch]
    slow = slow_count(jobs)
    lost = sum(any(one.left_out(block) for block in BLOCKS) for one in jobs)
    arms = {arm: judged(jobs, arm) for arm in CURES}
    # Too little to read is no verdict on an arm, whatever its figures.
    if slow < ENOUGH_SLOW:
        unread = f"{slow} slow machines in {used} batches, under {ENOUGH_SLOW}"
    elif lost > LOST_MOST * len(jobs):
        unread = f"{lost} of {len(jobs)} jobs lost or spoiled, over {LOST_MOST}"
    else:
        unread = ""
    if unread:
        for found in arms.values():
            found["verdict"] = "undecided"
    recommended, why = chosen(arms)
    return {
        "settled": True,
        "rule": RULE,
        "slow": slow,
        "jobs": len(jobs),
        "lost_or_spoiled": lost,
        "batches_read": used,
        "unread": unread,
        "arms": arms,
        "recommended": recommended,
        "why": unread or why,
    }


# -- the reports ---------------------------------------------------------------------------------


def reports(folders: Sequence[Path]) -> list[first.Report]:
    """Every record under `folders`: of this rule, one commit and one baseline, read by the code
    they were made with, each made by a dispatch and none given twice. Any other is refused."""
    kept: dict[tuple[int, int, int, str], first.Report] = {}
    for path in sorted(each for folder in folders for each in folder.rglob("*.json")):
        report = json.loads(path.read_bytes())
        found = report.get(PART) if isinstance(report, dict) else None
        if not isinstance(found, dict) or found.get("rule") != RULE:
            raise SystemExit(f"{path} is no report of the rule {RULE}")
        if found["reader"] != (made_with := reader_digest()):
            raise SystemExit(
                f"{path} was made with other code to read it than this tree's ({made_with[:12]}): "
                f"read it at its commit {report.get('commit')}, where the rule was written"
            )
        if not (of := found["dispatch"]):
            raise SystemExit(f"{path} was made outside a dispatch: it is no run of the trial")
        if not 1 <= of["repeat"] <= JOBS_A_BATCH:
            raise SystemExit(f"{path} is repeat {of['repeat']}, of {JOBS_A_BATCH}")
        what = found["kind"]
        if what != "machine":
            run = (found["block"], found["round"], found["arm"])
            if run[0] not in BLOCKS or run not in planned(of["repeat"], run[0]):
                raise SystemExit(f"{path} is of the run {run}: the trial has none")
            what = named(run)
        name = (of["run_id"], of["attempt"], of["repeat"], what)
        if name in kept:
            raise SystemExit(f"{path} is a report given twice")
        baseline = report.get("baseline", "")  # only a run that ended has one
        kept[name] = first.Report(*name[:3], report["commit"], baseline, found, what)
    commits, baselines = (
        {getattr(each, of) for each in kept.values()} - {""} for of in ("commit", "baseline")
    )
    if len(commits) > 1 or len(baselines) > 1:
        raise SystemExit(
            f"the reports are not of one commit and one baseline: {sorted(commits | baselines)}"
        )
    return [kept[name] for name in sorted(kept)]


def batch(given: Sequence[first.Report], run_id: int) -> list[Job]:
    """A dispatch's jobs, by their first attempts alone. One that left no report is there too."""
    jobs = [Job(repeat) for repeat in range(1, JOBS_A_BATCH + 1)]
    for each in given:
        if (each.run_id, each.attempt) != (run_id, 1):
            continue
        one = jobs[each.repeat - 1]
        if each.arm == "machine":
            one.machine = each.found
        else:
            one.runs[each.found["block"], each.found["round"], each.found["arm"]] = each.found
    return jobs


def _cell(one: Job, block: str, of: Callable[[Found], object]) -> str:
    def told(arm: str) -> str:
        runs = [one.runs.get((block, n, arm)) for n in range(1, BLOCKS[block].rounds + 1)]
        return " ".join(
            "none" if each is None else "error" if each["ended"] is not None else str(of(each))
            for each in runs
        )

    return " / ".join(map(told, ARMS))


def lines(given: Sequence[first.Report], made: Sequence[int], others: Sequence[int]) -> list[str]:
    """The verdict as Markdown, every job's row in it; before it is settled, the count alone. A
    batch it needs and has no report of is refused: not downloaded, it would read as all lost."""
    batches = [batch(given, run_id) for run_id in made]
    for at, run_id in enumerate(made[:MOST_BATCHES]):
        if batches_read(batches[:at]) is not None:
            break
        if not any((each.run_id, each.attempt) == (run_id, 1) for each in given):
            raise SystemExit(
                f"no report given is of the first attempt of dispatch {run_id}: download it too. "
                "If it left none at all, the trial is undecided, over a tenth of its jobs lost"
            )
    said = verdict(batches)
    if not said["settled"]:
        return [
            f"### Late cure: {said['slow']} jobs on slow machines, of {ENOUGH_SLOW} to read",
            "",
            unknown_said([one for each in batches for one in each]),
            "",
            "Dispatch the second batch at the same commit. Nothing else is said before.",
        ]
    out = [
        f"### Late cure: {said['recommended'] or 'nothing'} recommended",
        "",
        f"{said['why']}. {said['slow']} of {said['jobs']} jobs on slow machines, "
        f"{said['lost_or_spoiled']} lost or spoiled in some block. No default changes by it.",
        "",
    ]
    if others:
        out += [f"Not read, dispatches of it at other commits: {', '.join(map(str, others))}.", ""]
    if unread := made[said["batches_read"] :]:
        out += [f"Not read, dispatched after the trial ended: {', '.join(map(str, unread))}.", ""]
    if again := sorted({(x.run_id, x.repeat) for x in given if x.attempt != 1}):
        out += [f"Not read, jobs run again: {again}.", ""]
    for arm, found in said["arms"].items():
        out += [
            f"**{arm}: {found['verdict']}.** Missed: {', '.join(found['missed']) or 'none'}. "
            f"Against it: {'; '.join(found['refuted']) or 'nothing'}.",
            "",
            *(
                f"- {name} {'held' if held else 'missed'}: {why}"
                for name, (held, why) in found["conditions"].items()
            ),
            *(
                f"- {name}: {each['said']}: {each['why']}"
                for name, each in found["smaller"].items()
            ),
            "",
        ]
    out += [
        f"Each figure is {' / '.join(ARMS)}, the rounds of {INSTALL} one after another.",
        "",
        "| Dispatch, repeat | Processor | Group | Refusal p99 (ms) | Late refusals "
        "| Accepted a second | Forced waits | "
        + " | ".join(f"{name}: accepted a second | {name}: forced waits" for name in SMALLER)
        + " | Better | Runs that failed the job | No answer | Not read |",
        "|---" * (11 + 2 * len(SMALLER)) + "|",
    ]
    for run_id, jobs in zip(made[: said["batches_read"]], batches, strict=False):
        for one in jobs:
            told = one.machine or {}
            why = [f"{name}: {left}" for name in BLOCKS if (left := one.left_out(name))]
            cells = [
                f"{run_id}, {one.repeat}",
                told.get("processor") or "unknown",
                one.group or "unknown",
                _cell(one, INSTALL, lambda x: x["refusal_p99_ms"]),
                _cell(one, INSTALL, lambda x: x["late"]),
                _cell(one, INSTALL, lambda x: x["accepted_per_s"]),
                _cell(one, INSTALL, lambda x: x["forced"]),
                *(
                    _cell(one, name, lambda x, key=key: x[key])  # type: ignore[misc]
                    for name in SMALLER
                    for key in ("accepted_per_s", "forced")
                ),
                ", ".join(arm for arm in CURES if better(one, arm)) or "none",
                "; ".join(
                    f"{named(run)}: {', '.join(each['failed']) or 'ended in an error'}"
                    for run, each in one.runs.items()
                    if _failed([each])
                )
                or "none",
                "; ".join(
                    f"{named(run)}: {each['errors']}"
                    for run, each in one.runs.items()
                    if each.get("errors")
                )
                or "none",
                "; ".join(why) or "read",
            ]
            out.append("| " + " | ".join(each.replace("|", "/") for each in cells) + " |")
    return out


# -- making a job's runs, and the pilot's check --------------------------------------------------


def make(repeat: int, folder: Path, blocks: Sequence[str], seconds: float = SECONDS) -> int:
    """Run the blocks' runs in their order, each a process of its own whose output goes to a file
    beside its report. The next runs whatever one did. One that ended in an error is written down
    as that, but not one a signal cut (the job's time limit): that is lost. Exit status 1 if any
    left no report of its own, with no word of which: the job's log is public."""
    folder.mkdir(parents=True, exist_ok=True)

    def keep(path: Path, found: Found) -> None:
        report = {"commit": job._commit(job.ROOT), PART: found}
        path.write_text(json.dumps(report, indent=1) + "\n", encoding="utf-8")

    if not (told := folder / "machine.json").exists():
        keep(told, machine())
    wrong = False
    for run in (each for block in blocks for each in planned(repeat, block)):
        block, round_, arm = run
        kept, started = folder / f"{named(run)}.json", time.time()
        command = [sys.executable, "-m", "tests.support.load_job", "--part", "overload"]
        command += ["--late-cure", arm, "--block", block, "--round", str(round_)]
        command += ["--seconds", str(seconds), "--json", str(kept)]
        with kept.with_suffix(".log").open("wb") as log:
            code = subprocess.run(
                command, cwd=job.ROOT, stdin=subprocess.DEVNULL, stdout=log, stderr=log
            ).returncode
        if code in {
            sign * each + base
            for each in (signal.SIGINT, signal.SIGTERM)
            for sign, base in ((-1, 0), (1, 128))
        }:
            return 1
        if code or not kept.exists():
            keep(kept, ended(run, started, code))
            wrong = True
    if wrong:
        print("a run ended in an error (its log is kept with the reports)", flush=True)
    return int(wrong)


def pilot(folder: Path) -> list[str]:
    """Whether a job's harness did what it says, and how long it took: no figure of any arm."""
    kept = {path.stem: json.loads(path.read_bytes()) for path in sorted(folder.rglob("*.json"))}
    told = kept.pop("machine", {}).get(PART)
    wanted = [
        named((name, n, arm))
        for name, of in BLOCKS.items()
        for n in range(1, of.rounds + 1)
        for arm in ARMS
    ]
    missing = [name for name in wanted if name not in kept]
    out = [
        "### Late cure, the pilot: no result is read",
        "",
        f"Machine: {(told or {}).get('processor')}, {(told or {}).get('vendor')}; group "
        f"{group(told) or 'unknown'}.",
        f"Reports: {len(wanted) - len(missing)} of {len(wanted)}"
        + (f", none of {', '.join(missing)}." if missing else "."),
        f"Minutes in the runs: {sum(each.get('minutes', 0.0) for each in kept.values()):.1f}.",
        "",
    ]
    for name in (name for name in wanted if name in kept):
        found = kept[name][PART]
        ran = found["ended"] is None
        said = "; ".join(found["harness"]) or "as planned" if ran else "ended in an error"
        out.append(f"- {name}: {said}")
    return out


def main(argv: list[str] | None = None) -> int:
    given = sys.argv[1:] if argv is None else argv
    if given[:1] == ["read"]:
        args = first.parsed(__doc__ or "", given[1:])
        found = reports(args.folders)
        if args.this_dispatch:
            ((run_id,), _) = first.asked(args, found, TITLE)
            jobs = batch(found, run_id)
            said = [
                f"### Late cure: {slow_count(jobs)} jobs of this batch on slow machines",
                "",
                unknown_said(jobs),
                "",
                f"The trial needs {ENOUGH_SLOW}. If this is its first batch and has fewer, "
                "dispatch the second at the same commit. The verdict is read once, with "
                "`--dispatches`.",
            ]
        else:
            said = lines(found, *aa.dispatches(args.dispatches, found, TITLE, RULE))
        first.say(said, args.summary)
        return 0
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    which = parser.add_subparsers(dest="which", required=True)
    making = which.add_parser("make", help="run the named blocks of one job")
    making.add_argument("repeat", type=int)
    making.add_argument("folder", type=Path)
    making.add_argument("blocks", nargs="+", choices=tuple(BLOCKS))
    making.add_argument("--seconds", type=float, default=SECONDS, help="a try's, read as spoiled")
    piloting = which.add_parser("pilot", help="check a job's harness, and say no result")
    piloting.add_argument("folder", type=Path)
    piloting.add_argument("--summary", type=Path)
    which.add_parser("read", help="read the trial's reports (read --help)")
    args = parser.parse_args(given)
    if args.which == "make":
        return make(args.repeat, args.folder, args.blocks, args.seconds)
    first.say(pilot(args.folder), args.summary)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
