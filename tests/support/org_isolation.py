# SPDX-License-Identifier: Apache-2.0
"""Does `MENDARI_TURNS=1` hold one organization's latency beside a busy one, with the job's other
checks and useful throughput (statement 5, "Share the work between organizations so that isolation
holds with useful throughput"; notes/plans/e3-trials/org-isolation.md)?

    uv run python -m tests.support.load_job --part overload --part orgs --org-isolation default \\
        --json default.json
    uv run python -m tests.support.load_job --part overload --part orgs --org-isolation turns1 \\
        --json turns1.json
    uv run python -m tests.support.org_isolation DIRECTORY --dispatches dispatches.json

**A pair** is two runs of the ordinary job's two parts (`overload`, then `orgs`), one after the
other on one runner: `default`, the server as it ships, and `turns1`, the candidate, the same
server with `MENDARI_TURNS=1` (`core/turns.py`) and nothing else: the same 40 threads, 32 slots
and share of 16. The offers are the job's in both. Odd repeats run `default` first and even ones
`turns1`. The rule was written and tested before any run, judges no job, and changes only with
`RULE`. A verdict changes no default: the owner decides.

**What is read of each run**, with the job's own functions and margins (none is this module's):

- `isolation`: `load_job.isolation`, B's p99 beside A within 20% of its p99 alone. Of `turns1`
  it is read twice: against B alone in the same run, and against B alone on `default` in the same
  pair (`slower`), by the same function and margin. A ratio inside one run passes as well where B
  alone was slow, so it shows isolation only with the second.
- `refused`: B's requests answered with anything but a success, in any phase.
- `overload`, `orgs` and `answered`: every other comparison of the job, as the matched cap trial
  reads them (`matched_cap.py`), B's refusals in `orgs` too.
- what the server **broke** (`matched_cap._broken`): a decision answered and not recorded, a chain
  that does not verify, an answer neither a success nor a refusal with `Retry-After`. Each kind
  is counted in each part, so that one odd answer of `default`'s excuses nothing of `turns1`'s.

**Useful throughput**, as shares of what `default` accepted in the same pairs, read over the sums
of all the pairs that are neither spoiled nor lost (one run's count moves by more than the floor's
5% between two runs alike): `USEFUL_OVERLOAD`, 95% of the decisions accepted in `overload`, where
one organization is alone and turns must cost nothing; `USEFUL_BESIDE`, 50% of A's accepted beside
B. Both are the owner's draft floors (notes/plans/e3-admission-fairness.md).

**A pair** is one of:

- `held`: `turns1` held isolation both ways, B was not refused and `turns1` broke nothing, whatever
  `default` broke. `missed`: not so.
- `spoiled`: the harness did not do what it says in either run (the matched cap trial's reasons),
  a server ran with other slots or turns than its arm's, or the trial tested nothing: no decision
  of `turns1`'s waited for a turn in `orgs`, or B beside A was within the margin on `default` too,
  which no run of the matched cap trial's was (a machine where B alone is slow passes every rule).
- `lost`: a report missing, or its repeat run again (not read).

Beside that, an arm is **behind** the other where it failed `overload`, `orgs` or `answered`,
which the other held, or accepted under a floor of the other's in that pair: `behind` is `turns1`
alone, `ahead` is `default` alone, and a pair where each is weighs neither way. A run that left no
report where the other did ended in an error: it is behind.

**All pairs**: `PAIRS`, three dispatches of `PAIRS_A_DISPATCH` at the commit the trial was first
dispatched at, in the order made, each read only by the code it was made with (`READER`). Nothing
seen in the pairs ends it sooner or later. Then:

- `not shown`, where any of these is so:
  - `turns1` refused B in any phase of any run, a spoiled one's too, or broke something more times
    than `default` did in the same part of the same pair;
  - it missed isolation in `MISSED` pairs (5) or more, by either reading. Beside nobody the check
    fires in about 1 run of 20 (`mendari-isolation-aa/1`), and a server as quiet as that misses
    five of thirty 1.6% of the time. B alone was over the margin of B alone in the pair's other run
    2 times in 60 (the matched cap trial's thirty pairs, each way): 0.3%;
  - either floor is missed over all the pairs;
  - `behind` is shown among the pairs where one arm alone is (at most 2.5% for a fair coin:
    `late_refusal_pairs.shown`).
- `shown`: none of those, and
  - the pairs that missed isolation by either reading, were spoiled or were lost are `SPARE` (2) at
    most: a server that misses in 23% of its pairs or more passes this 2.5% of the time at most, and
    one as quiet as beside nobody 81% of the time by the first reading, and 54% or more by both;
  - `turns1` broke nothing at all;
  - `behind` is at most `SPARE` more than `ahead`. The job's other checks fail by themselves now
    and then on these runners (the shipped server's `overload` in 3 of 30 runs of the matched cap
    trial), so neither arm is asked for none.
- `undecided`: anything else.

`shown` says that in one process beside its database, on these runners, B's p99 beside A stayed
within the job's margin nearly every time, which the shipped server never did. It says nothing of
two processes, a database milliseconds away, or a slow agent's service."""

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
from tests.support import matched_cap as cap
from tests.support.late_refusal_pairs import shown

RULE = "mendari-org-isolation/1"
# The title of its dispatches (`run-name` in load.yml), and the variable a pair's repeat is in.
TITLE = f"load: organization isolation pairs ({RULE})"
REPEAT = "MENDARI_ORG_ISOLATION_REPEAT"
PART = "org_isolation"
PARTS = cap.PARTS
# Written here, whose bytes each run hashes, and held equal to `load_job.ORG_ISOLATION_ARMS`.
ARMS = ("default", "turns1")
CANDIDATE = "turns1"
# What each arm gives its servers beside the bench's settings, the turns each must then say it
# has, and the slots both must (`load_server._limits`): the shipped ones.
SETTINGS: dict[str, dict[str, str]] = {"default": {}, "turns1": {"MENDARI_TURNS": "1"}}
TURNS = {"default": 0, "turns1": 1}
LIMITS = {"threads": 40, "total": 32, "per_org": 16}
COMPARISONS = ("overload", "orgs", "answered")  # isolation is read apart
USEFUL_OVERLOAD = Fraction("0.95")
USEFUL_BESIDE = Fraction("0.50")
PAIRS_A_DISPATCH = 10
PAIRS = 30
MISSED = 5
SPARE = 2
# The code that reads the pairs. Each run records its hash, and the reader refuses a report made
# with other code: the rule cannot change after the pairs are seen.
READER = (Path(__file__), *(Path(each.__file__ or "") for each in (cap, coin, aa, first)))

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


def _refused(orgs: Found) -> dict[str, int]:
    """B's requests answered with anything but a success, by phase (a request no answer came to
    is `answered`'s)."""
    by_phase = {
        phase: sum(n for code, n in orgs["b_statuses"][phase].items() if code not in ("200", "0"))
        for phase in job.PHASES
    }
    return {phase: count for phase, count in by_phase.items() if count}


def _broke(parts: Mapping[str, Found]) -> dict[str, int]:
    """How often each part did each thing no load excuses (`matched_cap._broken` says them)."""
    counts: dict[str, int] = {}
    for name in PARTS:
        found = parts[name]
        counts[f"{name}: unrecorded"] = found["unrecorded"]
        counts[f"{name}: a chain that does not verify"] = int(not found["verified"])
        for key in cap.MISANSWERED:
            counts[f"{name}: {key}, neither"] = found.get(key, {}).get("neither", 0)
    return {kind: count for kind, count in counts.items() if count}


def _waits(parts: Mapping[str, Found], name: str) -> dict[str, int]:
    """The waits for a turn a part's servers counted, and those that ran out."""
    said = [each or {} for each in parts[name].get("turns") or []]
    return {
        "waited": sum(sum(each.get("waited", {}).values()) for each in said),
        "forced": sum(each.get("forced", 0) for each in said),
    }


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
    for name in PARTS:
        slots = parts[name].get("limits") or []
        if not slots or any(each != LIMITS for each in slots):
            harness.append(f"the {name} part's servers ran with {slots}, not the shipped slots")
        turns = [(each or {}).get("each") for each in parts[name].get("turns") or []]
        if not turns or any(each != TURNS[arm] for each in turns):
            harness.append(f"the {name} part's servers had turns of {turns}, not the {arm} arm's")
    if not overload["latency_shed"]["count"]:
        harness.append("the overload refused nothing: it was no overload")
    waits = {name: _waits(parts, name) for name in PARTS}
    if arm == CANDIDATE and not waits["orgs"]["waited"]:
        harness.append("no decision waited for a turn beside another organization")
    isolation = job.isolation(orgs)
    p99 = orgs["b_p99_s"]
    return {
        "rule": RULE,
        "arm": arm,
        "dispatch": _dispatch(),
        "reader": reader_digest(),
        "processor": first._processor(),
        "started": started,
        "harness": harness,
        "broken": [f"{name}: {each}" for name in PARTS for each in cap._broken(parts[name])],
        "broke": _broke(parts),
        "refused": _refused(orgs),
        "isolation": isolation,
        "failed": {
            "overload": [x for x in job.judge_overload(overload) if x not in of_overload],
            "orgs": [x for x in job.judge_orgs(orgs) if x not in (*of_orgs, *isolation)],
            "answered": cap._unanswered(parts),
        },
        "capacity": overload["capacity"],
        "accepted": overload["successes"],
        "accepted_per_s": overload["served_per_s"],
        "a_beside": orgs["a_statuses"]["beside"].get("200", 0),
        "phase_s": orgs["phase_s"],
        "waits": waits,
        "b_p99_s": {phase: p99[phase] for phase in job.PHASES},
    }


def _short(of: Found, against: Found) -> bool:
    """Whether the run `of` accepted under a floor of what `against` did, in either part."""
    return of["accepted"] < USEFUL_OVERLOAD * against["accepted"] or (
        of["a_beside"] < USEFUL_BESIDE * against["a_beside"]
    )


def _held(found: Found) -> set[str]:
    return {name for name in COMPARISONS if not found["failed"][name]}


def _spoiled(repeat: int, pair: Pair) -> str | None:
    """Why the harness did not do what it says, or None."""
    if wrong := [
        f"{arm}: {'; '.join(pair[arm]['harness'])}" for arm in ARMS if pair[arm]["harness"]
    ]:
        return "; ".join(wrong)
    one, two = (pair[arm] for arm in order(repeat))
    if not one["started"] < two["started"]:
        return "its runs were not in their order"
    if one["processor"] != two["processor"]:
        return "its runs were on two processors"
    if one["phase_s"] != two["phase_s"]:
        return "its phases were not of one length"
    if not pair["default"]["isolation"]:
        return "the shipped server held isolation: there was nothing to show"
    return None


def _more_broken(candidate: Found | None, default: Found | None) -> list[str]:
    """What the candidate broke more times than the shipped server did, by part and kind."""
    ours, theirs = (each["broke"] if each else {} for each in (candidate, default))
    return [
        f"{kind} {count} time(s), the shipped server {theirs.get(kind, 0)}"
        for kind, count in ours.items()
        if count > theirs.get(kind, 0)
    ]


def _slower(candidate: Found, default: Found) -> list[str]:
    """The job's isolation check, of B beside A with turns against B alone as shipped."""
    phases = {"alone": default["b_p99_s"]["alone"], "beside": candidate["b_p99_s"]["beside"]}
    return [f"as shipped: {each}" for each in job.isolation({"b_p99_s": phases})]


def reading(repeat: int, pair: Pair) -> Found:
    """What one pair shows, by the rule above."""
    candidate, default = pair.get(CANDIDATE), pair.get("default")
    read: Found = {
        "refused": bool(candidate and candidate["refused"]),
        "broke": bool(more := _more_broken(candidate, default)),
        "broken": bool(candidate and candidate["broke"]),
        "behind": False,
        "ahead": False,
    }
    if candidate is None or default is None:
        read.update(
            behind=candidate is None and default is not None,
            ahead=default is None and candidate is not None,
        )
        missing = " and ".join(arm for arm in ARMS if arm not in pair)
        return {**read, "outcome": "lost", "why": f"no report of {missing}"}
    if spoiled := _spoiled(repeat, pair):
        return {**read, "outcome": "spoiled", "why": spoiled}
    lost, won = _held(default) - _held(candidate), _held(candidate) - _held(default)
    behind = _short(candidate, default) or bool(lost)
    ahead = _short(default, candidate) or bool(won)
    read.update(behind=behind and not ahead, ahead=ahead and not behind)
    slower = _slower(candidate, default)
    why = [
        *candidate["isolation"],
        *slower,
        *(
            f"B refused {n} time(s) {job.PHASES[phase]}"
            for phase, n in candidate["refused"].items()
        ),
        *(more or [f"it broke as the shipped server did: {each}" for each in candidate["broken"]]),
    ]
    beside = [
        *(f"failed {name}, which the shipped server held" for name in sorted(lost)),
        *(f"held {name}, which the shipped server failed" for name in sorted(won)),
        *(["under a floor of the shipped server's"] if _short(candidate, default) else []),
        *(["the shipped server under a floor of its"] if _short(default, candidate) else []),
    ]
    said = "; ".join([*(why or ["isolation held"]), *beside])
    outcome = "missed" if why else "held"
    isolated, beside_shipped = not candidate["isolation"], not slower
    return {
        **read,
        "outcome": outcome,
        "why": said,
        "isolated": isolated,
        "as_quick_as_shipped": beside_shipped,
    }


def _useful(pairs: Sequence[Pair]) -> dict[str, Any]:
    """Each part's sum over the pairs, the candidate's share of the shipped server's and whether
    that is its floor or more: exact."""
    found: dict[str, Any] = {}
    for name, floor in (("accepted", USEFUL_OVERLOAD), ("a_beside", USEFUL_BESIDE)):
        ours, theirs = (sum(pair[arm][name] for pair in pairs) for arm in (CANDIDATE, "default"))
        found[name] = {
            "share": round(ours / theirs, 3) if theirs else None,
            "met": bool(theirs) and ours >= floor * theirs,
        }
    return found


def verdict(dispatches: Sequence[Mapping[int, Pair]]) -> Found:
    """What the pairs show: each dispatch's pairs by repeat, in the order the dispatches were made.
    Those after `PAIRS` were made are not read."""
    read: list[Found] = []
    compared: list[Pair] = []
    used = 0
    for pairs in dispatches:
        if len(read) >= PAIRS:
            break
        for repeat in range(1, PAIRS_A_DISPATCH + 1):
            pair = pairs.get(repeat, {})
            read.append(reading(repeat, pair))
            if read[-1]["outcome"] in ("held", "missed"):
                compared.append(pair)
        used += 1
    counted = Counter(each["outcome"] for each in read)
    behind, ahead, refused, broke, broken = (
        sum(each[key] for each in read) for key in ("behind", "ahead", "refused", "broke", "broken")
    )
    missed = sum(each.get("isolated") is False for each in read)
    slower = sum(each.get("as_quick_as_shipped") is False for each in read)
    either = sum(
        not (each["isolated"] and each["as_quick_as_shipped"])
        for each in read
        if "isolated" in each
    )
    unread = counted["spoiled"] + counted["lost"]
    useful = _useful(compared)
    floors = all(each["met"] for each in useful.values())
    more = len(read) < PAIRS
    said = "undecided"
    if more:
        why = f"{len(read)} of the {PAIRS} pairs made: dispatch again"
    else:
        against = {
            f"B was refused in {refused} run(s)": bool(refused),
            f"it broke more than the shipped server in {broke}": bool(broke),
            f"isolation missed in {missed} pairs, {MISSED} or more": missed >= MISSED,
            f"B beside A slower than B alone as shipped in {slower}": slower >= MISSED,
            "under a floor over all the pairs": bool(compared) and not floors,
            f"behind the shipped server in {behind} pairs and ahead in {ahead}": shown(
                behind, behind + ahead
            ),
        }
        reasons = [each for each, so in against.items() if so]
        if reasons:
            said = "not shown"
        elif not broken and either + unread <= SPARE and behind - ahead <= SPARE:
            said = "shown"
        shares = ", ".join(str(each["share"]) for each in useful.values())
        why = (
            (f"{'; '.join(reasons)}. " if reasons else "")
            + f"Of {len(read)} pairs, isolation was missed in {missed}, and in {slower} against B "
            f"alone as shipped ({either} by either); {counted['spoiled']} were spoiled and "
            f"{counted['lost']} lost; B refused in {refused}; something broken in {broken}; "
            f"behind in {behind} and ahead in {ahead}; useful throughput {shares} of the shipped "
            "server's (the overload, A beside B)"
        )
    return {
        "rule": RULE,
        "verdict": said,
        "why": why,
        "more_pairs_wanted": more,
        "dispatches_read": used,
        "counted": dict(counted),
        "missed": missed,
        "slower": slower,
        "refused": refused,
        "broke": broke,
        "broken": broken,
        "behind": behind,
        "ahead": ahead,
        "useful": useful,
        "pairs": read,
    }


def reports(folders: Sequence[Path]) -> list[first.Report]:
    """Every report under `folders`, in order: of this rule, one commit and one baseline, each made
    by a dispatch and none given twice. Any other report, a judged run's, another trial's or one
    made by hand, is refused."""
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


def by_dispatch(given: Sequence[first.Report], made: Sequence[int]) -> list[dict[int, Pair]]:
    """Each dispatch's first attempt's pairs by repeat: a repeat run again is not read."""
    return [cap._pairs(given, run_id, 1) for run_id in made]


def _ratio(found: Found, phase: str) -> str:
    """B's p99 in `phase` over its p99 alone: shown, and never read (the margin is the job's)."""
    alone, then = found["b_p99_s"]["alone"], found["b_p99_s"][phase]
    if not (math.isfinite(alone) and math.isfinite(then)) or alone <= 0:
        return "none"
    return f"{then / alone:.2f}"


def _ms(found: Found, phase: str) -> str:
    return f"{found['b_p99_s'][phase] * 1000:.1f}"


# What the table shows of each arm's run, by column: B's p99 itself, alone and beside A (a ratio
# says nothing where B alone was slow), then beside A over alone, the same beside
# the strangers (who take no turn: their cost is in B's beside A too), what was accepted, the waits
# for a turn in `orgs` and those that ran out, and the other comparisons held.
SHOWN = {
    "B alone (ms)": lambda found: _ms(found, "alone"),
    "B beside A (ms)": lambda found: _ms(found, "beside"),
    "B beside A over alone": lambda found: _ratio(found, "beside"),
    "B beside strangers over alone": lambda found: _ratio(found, job.STRANGERS),
    "Accepted a second": lambda found: str(found["accepted_per_s"]),
    "A accepted beside B": lambda found: str(found["a_beside"]),
    "Turns waited for (ran out)": lambda found: "{waited} ({forced})".format(
        **found["waits"]["orgs"]
    ),
    "Held": lambda found: ", ".join(sorted(_held(found))) or "none",
}


def lines(
    given: Sequence[first.Report], made: Sequence[int], others: Sequence[int], alone: bool
) -> list[str]:
    """The verdict as Markdown: every report given is in it, whatever it showed."""
    said = verdict(by_dispatch(given, made))
    read_ids = made[: said["dispatches_read"]]
    held = Counter(
        each.arm
        for each in given
        if each.run_id in read_ids and each.attempt == 1 and not each.found["isolation"]
    )
    out = [
        f"### Organization isolation pairs{', this dispatch alone' if alone else ''}: "
        f"{said['verdict']}",
        "",
        f"{said['why']}. Isolation held by the shipped server in {held['default']} run(s) and with "
        f"turns in {held[CANDIDATE]} (beside nobody the check fired in 1 of 20, {aa.RULE}). "
        "Reported, not judged; no default changes by it. Each cell is shipped / turns.",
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
    heads = ["Dispatch, repeat", "Processor", *SHOWN, "Outcome", "Why"]
    out += [f"| {' | '.join(heads)} |", f"|{'---|' * len(heads)}"]
    for run_id, attempt in sorted(
        {(each.run_id, each.attempt) for each in given}, key=lambda of: (made.index(of[0]), of[1])
    ):
        for repeat, pair in sorted(cap._pairs(given, run_id, attempt).items()):
            read = reading(repeat, pair)
            if attempt != 1:
                read = {"outcome": "none", "why": f"not read: attempt {attempt}, run again"}
            elif run_id not in read_ids:
                read = {"outcome": "none", "why": "not read: dispatched after the trial stopped"}
            cells = [
                f"{run_id}, {repeat}",
                next(iter(pair.values())).get("processor") or "unknown",
                *(
                    " / ".join(show(pair[arm]) if arm in pair else "none" for arm in ARMS)
                    for show in SHOWN.values()
                ),
                read["outcome"],
                read["why"],
            ]
            out.append(f"| {' | '.join(cells)} |")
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
