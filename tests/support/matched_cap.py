# SPDX-License-Identifier: Apache-2.0
"""Does `MENDARI_MAX_DECISIONS=12` hold the load job's checks at least as well as the shipped 32,
under matched load, with useful throughput (statement 5, "A cap of 12 passed all four comparisons.
Repeat under matched load"; notes/plans/e3-trials/load-diagnostics.md, "The matched cap trial")?

    uv run python -m tests.support.load_job --part overload --part orgs --matched-cap default \\
        --json default.json
    uv run python -m tests.support.load_job --part overload --part orgs --matched-cap cap12 \\
        --json cap12.json
    uv run python -m tests.support.matched_cap DIRECTORY --dispatches dispatches.json

**A pair** is two runs of the ordinary job's two parts (`overload`, then `orgs`), one after the
other on one runner: `default`, the server with the slots it ships with (32, an organization's
share 16), and `cap12`, the same server with `MENDARI_MAX_DECISIONS=12` and nothing else (its
share follows the setting's own default, 6). The offers are the job's in both: twice the bench's
capacity in `overload`, and in `orgs` B at a tenth of it and A and the strangers at twice the
shipped share (16 of 28), frozen whatever the arm (`load_job.orgs`). Odd repeats run `default`
first and even ones `cap12`, so each dispatch has five pairs of each order. What the two runs of a
pair share (the runner, its processor, its moment) cancels in the pair. The rule was written and
tested before any run, judges no job, and changes only with `RULE`. A verdict changes no default:
the owner decides `MENDARI_MAX_DECISIONS`, and this feeds that decision.

**Four comparisons**, each read in each arm exactly as the job reads it, with the job's own
functions and margins (this module has none of its own):

- `overload`: everything `load_job.judge_overload` holds (each answer a success or a refusal with
  `Retry-After` within 100 ms, at most one refusal in 1,000 up to 250 ms; liveness, the review
  queue and a hold each under 500 ms at p99; nothing answered and not recorded; the chain; the
  connections), but for what is the harness's.
- `orgs`: everything `load_job.judge_orgs` holds (B never refused, the stopped writer's allowance
  and hold, the strangers' answers, the connections), but for the harness's and isolation.
- `isolation`: `load_job.isolation`, B's p99 beside A within 20% of its p99 alone, the job's margin.
  The A/A calibration (`mendari-isolation-aa/1`, quiet: the check fired beside nobody in 1 of 20
  runs) is what lets one arm's reading be taken as it is. Its worst run, 1.96 times, is context in
  the note, never a wider margin.
- `answered`: no request in either part went without an answer (status 0, `unanswered`: a reset,
  the client's 60 s timeout). Such a request also fails `overload` or `orgs` (the job counts it
  wrong), so this one says it apart: a 12 that left requests unanswered beside a 32 that left none
  failed a comparison 32 held, whatever else 32 failed.

**Useful throughput**, fixed before any run, as a share of what the `default` arm of the same pair
accepted (the runner's capacity measured in that pair, under the same load; the bench's capacity
only sets the offers):

- `USEFUL_OVERLOAD`: decisions accepted in `overload` by `cap12`, at least 95% of `default`'s. One
  organization alone at twice the capacity: the owner's draft floor for a lone organization
  (notes/plans/e3-admission-fairness.md). Earlier pairs at 12 differed by -1.7% to +27%.
- `USEFUL_BESIDE`: A's decisions accepted beside B, at least 80% of `default`'s. Stricter than that
  draft's 50%: at a share of 2, 4 or 8 of 28, A kept 90% or more of the shipped share's rate in
  the runs made beside a control at about the same load (84% in one on a busier machine), so a
  loss of half would not be the cost of a smaller share.

**A pair** reads as one of:

- `worse`: `cap12` missed a floor, or it failed a comparison `default` held, whatever it gained (a
  default may not trade one held check for another).
- `better`: `cap12` met both floors, held every comparison `default` held, and one more.
- `alike`: both floors met, the same comparisons held.
- `behind`, `ahead` and `both` (beside the outcome, read only by the test of `not shown`): an arm
  is behind the other where it accepted under a floor of the other's or failed a comparison the
  other held. `behind`: 12 alone was (a `worse` pair, or a run of `cap12` that ended in an error);
  `ahead`: 32 alone was (a `better` pair, an `alike` one where 32 accepted under a floor of 12's,
  or a run of `default` that ended in an error); `both`: each was behind the other (a `worse`
  pair, which reads the same with its arms swapped, so it weighs neither way).
- `spoiled`: the harness did not do what it says in either arm (it fell behind or lagged, timed no
  session, a server ran with other slots than its arm's, or the overload refused nothing), or the
  pair ran in the other order (or at one instant) or on two processors. It counts against `shown`
  and for nothing else.
- `lost`: a report missing, or its repeat run again (not read). It counts against `shown`. A run of
  `cap12` that left no report where `default` left one ended in an error: that counts as `worse`
  too. One of `default`'s weighs for 12 in the test of `not shown` (its mirror), never in `shown`.

What a server **broke** (a decision answered and not recorded, a chain that does not verify, an
answer neither a success nor a refusal with `Retry-After`) is counted in every pair with a report
of `cap12`, a spoiled one too: where `default` left none, 12's break counts as it is. A request no
answer came to (a transport error, which the runner may have made) is no answer: it fails the
comparison, read in both arms, and breaks nothing.

**All pairs**: `PAIRS`, three dispatches of `PAIRS_A_DISPATCH` at the commit the trial was first
dispatched at, in the order made; a dispatch after them is not read, and none at another commit
ever is; and each is read only by the code it was made with (`READER`, whose hash each run
records), so the rule cannot change after the pairs are seen. No other stopping: nothing seen in
the pairs ends it sooner or later. A count shows
something when a fair coin would give as many or more at most 2.5% of the time
(`late_refusal_pairs.shown`: 6 of 6, 9 of 10, 12 of 15, 21 of 30). Then:

- `not shown`: `cap12` broke something in a pair where `default` did not, or `behind` is shown
  among the pairs that go one way alone (`behind` and `ahead`). The pairs go against 12. Were the
  arms alike, each such pair would go either way with even chance, so this coin is a fair one's,
  whatever the noise in the checks and the floors, but for breaks: those decide with no coin.
- `shown`: not that, and `better` is shown among every pair that is not `alike` (spoiled and lost
  ones counted as not better). A pair under a floor is `worse`, so this needs useful throughput in
  most of the pairs that differ, and every `alike` pair had it.
- `undecided`: anything else.

`shown` says 12 held the job's checks better than 32 in most pairs that differ, with useful
throughput. It does not say isolation holds: how many pairs each arm held it in is said, and the
A/A rate (about 1 in 20 beside nobody) is what to read it against."""

from __future__ import annotations

import hashlib
import json
import math
import os
from collections import Counter
from collections.abc import Mapping, Sequence
from fractions import Fraction
from pathlib import Path
from typing import Any

from tests.support import isolation_calibration as aa
from tests.support import late_refusal as first
from tests.support import late_refusal_pairs as coin
from tests.support import load_job as job
from tests.support.late_refusal_pairs import shown

RULE = "mendari-matched-cap/1"
# The title of its dispatches (`run-name` in load.yml), which names the rule: a rule raised is
# dispatched under a title of its own, and starts afresh. And the variable a pair's repeat is in.
TITLE = f"load: matched cap pairs ({RULE})"
REPEAT = "MENDARI_MATCHED_CAP_REPEAT"
PART = "matched_cap"
PARTS = ("overload", "orgs")
# Written here, not taken from `load_job` (whose bytes no run hashes): which arm is 12 decides
# every reading. `test_matched_cap` holds it equal to `load_job.MATCHED_CAP_ARMS`.
ARMS = ("default", "cap12")
# What each arm gives its servers beside the bench's settings, and what each server must then say
# it runs at once (`load_server._limits`): the shipped 40 threads, the slots, one share.
SETTINGS: dict[str, dict[str, str]] = {"default": {}, "cap12": {"MENDARI_MAX_DECISIONS": "12"}}
LIMITS: dict[str, dict[str, int]] = {
    "default": {"threads": 40, "total": 32, "per_org": 16},
    "cap12": {"threads": 40, "total": 12, "per_org": 6},
}
COMPARISONS = ("overload", "orgs", "isolation", "answered")
MISANSWERED = ("misanswered", "strangers_misanswered")
USEFUL_OVERLOAD = Fraction("0.95")
USEFUL_BESIDE = Fraction("0.80")
PAIRS_A_DISPATCH = 10
PAIRS = 30
# The code that reads the pairs: this module and those its verdict and reader call. Each run
# records their hash, and the reader refuses a report made with other code (`reports`): the rule
# is held in the reader as in the runs, and a reader changed after the runs were seen reads none.
READER = (Path(__file__), *(Path(each.__file__ or "") for each in (coin, aa, first)))

Found = dict[str, Any]
Pair = dict[str, Found]  # a repeat's records by arm, either of which may be missing


def order(repeat: int) -> tuple[str, ...]:
    """The arms of this repeat's pair, in the order they run."""
    return ARMS if repeat % 2 else ARMS[::-1]


def _dispatch() -> dict[str, int] | None:
    """Which pair of which dispatch this is, or None where no dispatch made it."""
    told = [os.environ.get(x, "") for x in ("GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT", REPEAT)]
    if not all(told):
        return None
    return dict(zip(("run_id", "attempt", "repeat"), map(int, told), strict=True))


def reader_digest() -> str:
    """The hash of the code that reads the pairs, each file by its name and its bytes."""
    digest = hashlib.sha256()
    for path in READER:
        digest.update(path.name.encode() + b"\0" + path.read_bytes() + b"\0")
    return digest.hexdigest()


def _broken(found: Found) -> list[str]:
    """What a part did that no load excuses: a decision lost, a chain broken, a wrong answer. A
    request no answer came to is none: it may be the runner's, and it fails the comparison."""
    said = job.judge_kept(found)
    for key in MISANSWERED:
        if neither := found.get(key, {}).get("neither"):
            said.append(f"{neither} answer(s) neither expected nor a refusal with Retry-After")
    return said


def _unanswered(parts: Mapping[str, Found]) -> list[str]:
    """The requests no answer came to, by part: none is a wrong answer, and a run with any failed
    the comparison `answered`, read in both arms alike."""
    return [
        f"{name}: {count} request(s) no answer came to ({key})"
        for name in PARTS
        for key in MISANSWERED
        if key in parts[name] and (count := parts[name][key]["unanswered"])
    ]


def run_found(parts: Mapping[str, Found], arm: str, started: float) -> Found:
    """What one arm's run records for the rule, from its two parts as the job measured them.
    `started`: when it began, on the clock every process of a machine reads alike."""
    overload, orgs = (parts[name] for name in PARTS)
    of_overload = [
        *job.judge_offered("the load", overload),
        *job.judge_counted(overload["counter"]),
    ]
    of_orgs = [
        *job.judge_offered("A", orgs["a_offered"]),
        *(
            each
            for phase in job.PHASES
            for each in job.judge_offered(f"B {phase}", orgs["b_offered"][phase])
        ),
    ]
    harness = [*of_overload, *of_orgs]
    wanted = LIMITS[arm]
    for name in PARTS:
        said = parts[name].get("limits") or []
        if not said or any(each != wanted for each in said):
            harness.append(f"the {name} part's servers ran with {said}, not the {arm} arm's")
    if not overload["latency_shed"]["count"]:
        harness.append("the overload refused nothing: it was no overload")
    isolation = job.isolation(orgs)
    failed = {
        "overload": [each for each in job.judge_overload(overload) if each not in of_overload],
        "orgs": [each for each in job.judge_orgs(orgs) if each not in (*of_orgs, *isolation)],
        "isolation": isolation,
        "answered": _unanswered(parts),
    }
    alone, beside = (orgs["b_p99_s"][phase] for phase in ("alone", "beside"))
    return {
        "rule": RULE,
        "arm": arm,
        "dispatch": _dispatch(),
        "reader": reader_digest(),
        "processor": first._processor(),
        "started": started,
        "harness": harness,
        "broken": [f"{name}: {each}" for name in PARTS for each in _broken(parts[name])],
        "failed": failed,
        "capacity": overload["capacity"],
        "accepted": overload["successes"],
        "accepted_per_s": overload["served_per_s"],
        "a_beside": orgs["a_statuses"]["beside"].get("200", 0),
        "phase_s": orgs["phase_s"],
        "late": overload["misanswered"]["late"],
        "unanswered": sum(
            parts[name][key]["unanswered"]
            for name in PARTS
            for key in MISANSWERED
            if key in parts[name]
        ),
        "refused": overload["latency_shed"]["count"],
        "queue_p99_s": overload["probes"]["queue"]["p99_s"],
        "b_alone_p99_s": alone,
        "b_beside_p99_s": beside,
    }


def _short(of: Found, against: Found) -> bool:
    """Whether the run `of` accepted under a floor of what `against` did, in either part: exact,
    no division."""
    return of["accepted"] < USEFUL_OVERLOAD * against["accepted"] or (
        of["a_beside"] < USEFUL_BESIDE * against["a_beside"]
    )


def _useful(pair: Pair) -> bool:
    """Whether `cap12` accepted enough of what `default` did, in both parts."""
    return not _short(pair["cap12"], pair["default"])


def _held(found: Found) -> set[str]:
    return {name for name in COMPARISONS if not found["failed"][name]}


def _spoiled(repeat: int, pair: Pair) -> str | None:
    """Why the harness did not do what it says, or None."""
    if wrong := [
        f"{arm}: {'; '.join(pair[arm]['harness'])}" for arm in ARMS if pair[arm]["harness"]
    ]:
        return "; ".join(wrong)
    # Strictly: two runs that started at one instant ran in no order, and a tie read as the
    # order of `ARMS` would spoil a pair at one parity and not its arms swapped at the other.
    first_arm, second = order(repeat)
    if not pair[first_arm]["started"] < pair[second]["started"]:
        return "its runs were not in their order"
    if pair["default"]["processor"] != pair["cap12"]["processor"]:
        return "its runs were on two processors"
    if pair["default"]["phase_s"] != pair["cap12"]["phase_s"]:
        return "its phases were not of one length"
    return None


def reading(repeat: int, pair: Pair) -> Found:
    """What one pair shows, by the rule above."""
    read: Found = {
        "outcome": None,
        "ended": False,
        "behind": False,
        "ahead": False,
        "both": False,
        "broke": False,
        "useful": None,
    }
    if "cap12" in pair:
        # Where 32 left no report, what it would have shown is unknown: 12's break counts.
        read["broke"] = bool(pair["cap12"]["broken"]) and not pair.get("default", {}).get("broken")
    if missing := [arm for arm in ARMS if arm not in pair]:
        ended, ahead = missing == ["cap12"], missing == ["default"]
        lost = f"lost: no report of {' or '.join(missing)}"
        if ended:
            lost += ", whose run ended in an error: counted as worse"
        if ahead:
            lost += ", whose run ended in an error: weighs for 12 against `not shown`"
        return {
            **read,
            "outcome": "lost",
            "ended": ended,
            "behind": ended,
            "ahead": ahead,
            "why": lost,
        }
    if spoiled := _spoiled(repeat, pair):
        return {**read, "outcome": "spoiled", "why": f"spoiled: {spoiled}"}
    default, cap = (_held(pair[arm]) for arm in ARMS)
    read["useful"] = _useful(pair)
    # For the test of `not shown` alone, each way alike: an arm is behind the other where it
    # accepted under a floor of the other's or failed a comparison the other held. A pair where
    # each is behind the other reads the same with its arms swapped, so it weighs neither way.
    behind = not read["useful"] or bool(default - cap)
    ahead = _short(pair["default"], pair["cap12"]) or bool(cap - default)
    read.update(behind=behind and not ahead, ahead=ahead and not behind, both=behind and ahead)
    if not read["useful"]:
        outcome, why = "worse", "12 accepted under a floor"
    elif default - cap:
        outcome, why = "worse", f"12 failed {', '.join(sorted(default - cap))}, which 32 held"
    elif cap - default:
        outcome, why = "better", f"12 held {', '.join(sorted(cap - default))} too"
    else:
        outcome, why = "alike", f"both held {', '.join(sorted(cap)) or 'none'}"
        if read["ahead"]:
            why += "; 32 accepted under a floor of 12's"
    if read["both"]:
        why += "; 32 behind 12 too: weighs neither way against `not shown`"
    if read["broke"]:
        why += "; 12 broke what 32 did not"
    return {**read, "outcome": outcome, "why": why}


def verdict(dispatches: Sequence[Mapping[int, Pair]]) -> Found:
    """What the pairs show: each dispatch's pairs by repeat, in the order the dispatches were made.
    Those after `PAIRS` were made are not read."""
    read: list[Found] = []
    used = 0
    for pairs in dispatches:
        if len(read) >= PAIRS:
            break
        read += [
            reading(repeat, pairs.get(repeat, {})) for repeat in range(1, PAIRS_A_DISPATCH + 1)
        ]
        used += 1
    counted = Counter(each["outcome"] for each in read)
    better, worse, alike = (counted[name] for name in ("better", "worse", "alike"))
    ended = sum(each["ended"] for each in read)
    behind, ahead, both = (sum(each[key] for each in read) for key in ("behind", "ahead", "both"))
    broke = sum(each["broke"] for each in read)
    useful = sum(each["useful"] is True for each in read)
    more = len(read) < PAIRS
    said = "undecided"
    if more:
        why = f"{len(read)} of the {PAIRS} pairs made: dispatch again"
    else:
        if broke or shown(behind, behind + ahead):
            said = "not shown"
        elif shown(better, len(read) - alike):
            said = "shown"
        why = (
            f"of {len(read)} pairs, 12 did better in {better}, worse in {worse} (and {ended} of "
            f"its runs ended in an error), alike in {alike}; 12 alone behind in {behind}, 32 "
            f"alone behind in {ahead}, each behind the other in {both}; "
            f"{counted['spoiled']} spoiled and "
            f"{counted['lost']} lost; both floors met in {useful}; 12 broke what 32 did not in "
            f"{broke}"
        )
    return {
        "rule": RULE,
        "verdict": said,
        "why": why,
        "more_pairs_wanted": more,
        "dispatches_read": used,
        "counted": dict(counted),
        "ended": ended,
        "behind": behind,
        "ahead": ahead,
        "both": both,
        "broke": broke,
        "useful": useful,
        "pairs": read,
    }


def reports(folders: Sequence[Path]) -> list[first.Report]:
    """Every report under `folders`, in order: of this rule, one commit and one baseline, each made
    by a dispatch and none given twice. Any other report, a judged run's or another trial's, is
    refused."""
    kept: dict[tuple[int, int, int, str], first.Report] = {}
    for path in sorted(each for folder in folders for each in folder.rglob("*.json")):
        report = json.loads(path.read_bytes())
        found = report.get(PART) if isinstance(report, dict) else None
        parts = report.get("parts", {}) if isinstance(report, dict) else {}
        if not isinstance(found, dict) or found.get("rule") != RULE or set(parts) != set(PARTS):
            raise SystemExit(f"{path} is no report of the rule {RULE}")
        if found.get("reader") != (made_with := reader_digest()):
            raise SystemExit(
                f"{path} was made with other code to read it than this tree's ({made_with[:12]}): "
                f"read it at its commit {report.get('commit')}, where the rule was written"
            )
        if not (of := found["dispatch"]):
            raise SystemExit(f"{path} was made outside a dispatch: it is no pair of the trial")
        if not 1 <= of["repeat"] <= PAIRS_A_DISPATCH:
            raise SystemExit(f"{path} is repeat {of['repeat']}, of {PAIRS_A_DISPATCH}")
        if (arm := found["arm"]) not in ARMS:
            raise SystemExit(f"{path} is of the arm {arm!r}: the trial has {ARMS}")
        name = (of["run_id"], of["attempt"], of["repeat"], arm)
        if name in kept:
            raise SystemExit(f"{path} is a report given twice")
        kept[name] = first.Report(*name[:3], report["commit"], report["baseline"], found, arm)
    of_one = {(each.commit, each.baseline) for each in kept.values()}
    if len(of_one) > 1:
        raise SystemExit(f"the reports are not of one commit and one baseline: {sorted(of_one)}")
    return [kept[name] for name in sorted(kept)]


def _pairs(given: Sequence[first.Report], run_id: int, attempt: int) -> dict[int, Pair]:
    pairs: dict[int, Pair] = {}
    for each in given:
        if (each.run_id, each.attempt) == (run_id, attempt):
            pairs.setdefault(each.repeat, {})[each.arm] = each.found
    return pairs


def by_dispatch(given: Sequence[first.Report], made: Sequence[int]) -> list[dict[int, Pair]]:
    """Each dispatch's first attempt's pairs by repeat: a repeat run again is not read."""
    return [_pairs(given, run_id, 1) for run_id in made]


def _ratio(found: Found) -> str:
    """B's p99 beside A over its p99 alone, shown and never read: the margin is the job's."""
    alone, beside = found["b_alone_p99_s"], found["b_beside_p99_s"]
    if not (math.isfinite(alone) and math.isfinite(beside)) or alone <= 0:
        return "none"
    return f"{beside / alone:.2f}"


# What the table shows of each arm's run, by column.
SHOWN = {
    "accepted": lambda found: str(found["accepted_per_s"]),
    "beside": lambda found: str(found["a_beside"]),
    "late": lambda found: f"{found['late']} of {found['refused']}",
    "unanswered": lambda found: str(found["unanswered"]),
    "ratio": _ratio,
    "held": lambda found: ", ".join(sorted(_held(found))) or "none",
}


def _both(pair: Pair, column: str) -> str:
    return " / ".join(SHOWN[column](pair[arm]) if arm in pair else "none" for arm in ARMS)


def lines(
    given: Sequence[first.Report], made: Sequence[int], others: Sequence[int], alone: bool
) -> list[str]:
    """The verdict as Markdown: every report given is in it, whatever it showed."""
    said = verdict(by_dispatch(given, made))
    read_ids = made[: said["dispatches_read"]]
    held = Counter(
        arm
        for pairs in by_dispatch(given, read_ids)
        for pair in pairs.values()
        for arm, found in pair.items()
        if not found["failed"]["isolation"]
    )
    out = [
        f"### Matched cap pairs{', this dispatch alone' if alone else ''}: {said['verdict']}",
        "",
        f"{said['why']}. Isolation held by 32 in {held['default']} run(s) and by 12 in "
        f"{held['cap12']} (beside nobody the check fired in 1 of 20, {aa.RULE}). Reported, not "
        "judged; no default changes by it.",
        "",
    ]
    if alone:
        out += [
            "If the trial was dispatched before at this commit, this is no verdict: read every "
            "dispatch together, with `--dispatches`.",
            "",
        ]
    if others:
        out += [f"Not read, dispatches of it at other commits: {', '.join(map(str, others))}.", ""]
    out += [
        "| Dispatch, repeat | Processor | Accepted a second, 32 / 12 | A accepted beside B, "
        "32 / 12 | Late refusals, 32 / 12 | Unanswered, 32 / 12 | B beside over alone, 32 / 12 "
        "| Held, 32 / 12 | Outcome | Why |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for run_id, attempt in sorted(
        {(each.run_id, each.attempt) for each in given}, key=lambda of: (made.index(of[0]), of[1])
    ):
        for repeat, pair in sorted(_pairs(given, run_id, attempt).items()):
            read = reading(repeat, pair)
            if attempt != 1:
                read = {"outcome": None, "why": f"not read: attempt {attempt}, a repeat run again"}
            elif run_id not in read_ids:
                read = {"outcome": None, "why": "not read: dispatched after the trial stopped"}
            processor = next(iter(pair.values())).get("processor") or "unknown"
            shown_here = " | ".join(_both(pair, column) for column in SHOWN)
            out.append(
                f"| {run_id}, {repeat} | {processor} | {shown_here} "
                f"| {read['outcome'] or 'none'} | {read['why']} |"
            )
    return out


def main(argv: list[str] | None = None) -> int:
    args = first.parsed(__doc__ or "", argv)
    given = reports(args.folders)
    if args.dispatches:
        made, others = aa.dispatches(args.dispatches, given, TITLE, RULE)
    else:
        made, others = first.asked(args, given, TITLE)
    first.say(lines(given, made, others, args.this_dispatch), args.summary)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
