# SPDX-License-Identifier: Apache-2.0
"""Does writing the security log once for each turn of the server's loop make late refusals
fewer, with no fewer decisions accepted (notes/plans/e3-trials/load-diagnostics.md, "The
paired trial")?

    uv run python -m tests.support.load_job --part overload --move-callers --log-writes turn ...
    uv run python -m tests.support.late_refusal_pairs DIRECTORY --dispatches dispatches.json

Two runs of `--move-callers` make a pair, one after the other on one runner: `turn`, the server as
it ships, and `line`, the same server with each line of its log written at once, as before.
Odd repeats run `line` first and even ones `turn`, so each dispatch has five pairs of each order.
The rule was written before any run, judges no job, and changes only with `RULE`. It reads no
run of the first trial (`late_refusal.py`), whose verdict is final, nor does that one read these.

**A pair is spoiled** if it did not do what it says: the harness fell behind or its callers had
connected before, a server wrote its log as the other arm does, the pair ran in the other order
or on two processors, or a run failed anything the ordinary job holds besides how soon its
refusals came (a decision lost, the chain, a probe, the connections).

**A pair is telling** if the ordinary job would have failed either run for its late refusals. Then,
by the share of each run's refusals that were later than 100 ms, whatever connection they were on:

- `fewer`: `turn`'s share is at most half of `line`'s.
- `more`: `line`'s is at most half of `turn`'s.
- `alike`: neither.

**Accepted decisions** are compared in every pair, telling or not: `turn`'s over `line`'s.

**All pairs**, in dispatches of `PAIRS_A_DISPATCH` at one commit, in the order they were made,
until `ENOUGH_TELLING` were telling or `MOST_PAIRS` were made. When to stop rests on how many
pairs had a late run, never on which run it was. A dispatch made after that is not read. A count of
pairs **shows** something when a fair coin would give as many or more at most `CHANCE` of the time.
A pair lost (either report missing, or its repeat run again) and one spoiled count in every total
and for nothing. Then the verdict is:

- `helps`: the telling pairs show `fewer`, *and* all pairs show `turn` accepting over `HELD` of what
  `line` did, *and* so do over half of the telling ones, *and* nothing below is shown.
- `hurts`: the telling pairs show `more`, or all pairs show `turn` accepting less than `line`.
- `undecided`: anything else.

`helps` says late refusals were at least halved in most telling pairs. It does not say that a
refusal now always comes within 100 ms: how many runs of each arm the job would have failed is
said."""

from __future__ import annotations

import statistics
from collections import Counter
from collections.abc import Sequence
from math import comb
from typing import Any

from tests.support import late_refusal as first
from tests.support import load_job as job

RULE = "mendari-late-refusal-pairs/1"
# The title of a dispatch of the trial (`run-name` in load.yml).
TITLE = "load: late refusal pairs"
PART = "late_refusal_pair"
ARMS = ("line", "turn")
PAIRS_A_DISPATCH = first.RUNS_A_DISPATCH
MOST_PAIRS = 60
ENOUGH_TELLING = 15
CHANCE = 0.025
HELD = 0.98

Found = dict[str, Any]
Pair = dict[str, Found]  # a repeat's reports by arm, either of which may be missing


def order(repeat: int) -> tuple[str, ...]:
    """The arms of this repeat's pair, in the order they run."""
    return ARMS if repeat % 2 else ARMS[::-1]


def run_found(
    windows: Found,
    overload: Found,
    answers: Sequence[job.Answer],
    arm: str,
    started: float,
    logs: Sequence[Found],
) -> Found:
    """What one arm's run records: the first trial's windows, shown and never read here, and what
    the rule above reads. `started`: when its load began, on the clock every process of a machine
    reads alike. `logs`: how each server wrote its log, counted inside it."""
    wrong = job.misanswered(answers)
    too_late = [each for each in wrong if each.status == 503 and each.retry_after]
    others = {**overload["misanswered"], "count": len(wrong) - len(too_late), "examples": []}
    harness = list(windows["harness"])
    if not logs or any(each["by_turns"] is not (arm == "turn") for each in logs):
        harness.append(f"a server did not write its log by the {arm}")
    return {
        **windows,
        "rule": RULE,
        "arm": arm,
        "started": started,
        "harness": harness,
        "log": list(logs),
        "accepted": overload["successes"],
        "accepted_per_s": overload["served_per_s"],
        "refused": overload["latency_shed"]["count"],
        "late": overload["misanswered"]["late"],
        "latest_ms": overload["misanswered"]["latest_ms"],
        "too_late_for_the_job": bool(too_late),
        "other_failures": job.judge_overload({**overload, "misanswered": others}),
    }


def _spoiled(repeat: int, pair: Pair) -> str | None:
    """Why the pair did not do what it says, or None."""
    for arm in ARMS:
        if wrong := [*pair[arm]["harness"], *pair[arm]["other_failures"]]:
            return f"{arm}: {'; '.join(wrong)}"
    if sorted(ARMS, key=lambda arm: pair[arm]["started"]) != list(order(repeat)):
        return "its runs were not in their order"
    if pair["line"]["processor"] != pair["turn"]["processor"]:
        return "its runs were on two processors"
    if not all(pair[arm]["accepted"] and pair[arm]["refused"] for arm in ARMS):
        return "a run accepted or refused nothing"
    return None


def reading(repeat: int, pair: Pair) -> Found:
    """What one pair shows, by the rule above: its vote if it is telling, and what `turn` accepted
    over what `line` did."""
    read: Found = {"spoiled": False, "telling": False, "vote": None, "ratio": None, "lost": False}
    if missing := [arm for arm in ARMS if arm not in pair]:
        return {**read, "lost": True, "why": f"lost: no report of {' or '.join(missing)}"}
    if why := _spoiled(repeat, pair):
        return {**read, "spoiled": True, "why": f"spoiled: {why}"}
    line, turn = (pair[arm] for arm in ARMS)
    read["ratio"] = turn["accepted"] / line["accepted"]
    if not (line["too_late_for_the_job"] or turn["too_late_for_the_job"]):
        return {**read, "why": "not telling: the job would have passed both"}
    by_line, by_turn = (each["late"] / each["refused"] for each in (line, turn))
    vote = "fewer" if 2 * by_turn <= by_line else "more" if 2 * by_line <= by_turn else "alike"
    return {**read, "telling": True, "vote": vote, "why": "telling"}


def shown(count: int, of: int) -> bool:
    """Whether a fair coin gives `count` or more of `of` at most `CHANCE` of the time."""
    return sum(comb(of, each) for each in range(count, of + 1)) <= CHANCE * 2**of


def verdict(dispatches: Sequence[dict[int, Pair]]) -> Found:
    """What the trial shows: each dispatch's pairs by their repeat, in the order the dispatches
    were made. Those after the one where the rule stops are not read."""
    read: list[Found] = []
    used, more = 0, True
    for pairs in dispatches:
        repeats = range(1, PAIRS_A_DISPATCH + 1)
        read += [reading(repeat, pairs.get(repeat, {})) for repeat in repeats]
        used += 1
        more = sum(each["telling"] for each in read) < ENOUGH_TELLING and len(read) < MOST_PAIRS
        if not more:
            break
    telling = [each for each in read if each["telling"]]
    lost, spoiled = (sum(each[why] for each in read) for why in ("lost", "spoiled"))
    votes = Counter(each["vote"] for each in telling)
    ratios = [each["ratio"] for each in read if each["ratio"] is not None]
    asked = len(telling) + lost + spoiled
    held, fell = sum(each > HELD for each in ratios), sum(each < 1 for each in ratios)
    held_telling = sum(each["ratio"] > HELD for each in telling)
    said = "undecided"
    if not more:
        if shown(votes["more"], asked) or shown(fell, len(read)):
            said = "hurts"
        elif (
            shown(votes["fewer"], asked)
            and shown(held, len(read))
            and 2 * held_telling > len(telling)
        ):
            said = "helps"
    why = (
        f"late refusals in {len(telling)} telling pair(s): {votes['fewer']} fewer, "
        f"{votes['more']} more, {votes['alike']} alike; accepted decisions in {len(read)} "
        f"pair(s): {held} over {HELD:.0%} of what they were ({held_telling} of the telling), "
        f"{fell} under all of it; {spoiled} spoiled and {lost} lost"
    )
    if more:
        why = f"{ENOUGH_TELLING} telling pairs are to be read: dispatch again. {why}"
    return {
        "rule": RULE,
        "verdict": said,
        "why": why,
        "more_pairs_wanted": more,
        "dispatches_read": used,
        "telling": len(telling),
        "votes": dict(votes),
        "lost": lost,
        "spoiled": spoiled,
        "median_ratio": round(statistics.median(ratios), 4) if ratios else None,
        "pairs": read,
    }


def _pairs(given: Sequence[first.Report], run_id: int, attempt: int) -> dict[int, Pair]:
    pairs: dict[int, Pair] = {}
    for each in given:
        if (each.run_id, each.attempt) == (run_id, attempt):
            pairs.setdefault(each.repeat, {})[each.arm] = each.found
    return pairs


def lines(
    given: Sequence[first.Report], made: Sequence[int], others: Sequence[int], alone: bool
) -> list[str]:
    """The verdict as Markdown: every report given is in it, whatever it showed."""
    said = verdict([_pairs(given, run_id, 1) for run_id in made])
    read_ids = made[: said["dispatches_read"]]
    failed = Counter(
        each.arm
        for each in given
        if each.run_id in read_ids and each.attempt == 1 and each.found["too_late_for_the_job"]
    )
    out = [
        f"### Late refusal pairs{', this dispatch alone' if alone else ''}: {said['verdict']}",
        "",
        f"{said['why']}. Accepted, median pair: {said['median_ratio']}. The job would have failed "
        f"{failed['line']} run(s) by the line and {failed['turn']} by the turn for late refusals. "
        "Reported, not judged.",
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
        "| Dispatch, repeat | Processor | Late by the line | Late by the turn "
        "| Accepted a second, line / turn | Lines a write, line / turn | Vote | Why |",
        "|---|---|---:|---:|---|---|---|---|",
    ]
    for run_id, attempt in sorted(
        {(each.run_id, each.attempt) for each in given}, key=lambda of: (made.index(of[0]), of[1])
    ):
        for repeat, pair in sorted(_pairs(given, run_id, attempt).items()):
            read = reading(repeat, pair)
            if attempt != 1:
                read = {"vote": None, "why": f"not read: attempt {attempt}, a repeat run again"}
            elif run_id not in read_ids:
                read = {"vote": None, "why": "not read: dispatched after the trial stopped"}
            late = [
                f"{pair[arm]['late']} of {pair[arm]['refused']}" if arm in pair else "none"
                for arm in ARMS
            ]
            both = [pair.get(arm) for arm in ARMS]
            rate = " / ".join(str(each["accepted_per_s"]) if each else "none" for each in both)
            wrote = " / ".join(_lines_a_write(each["log"]) if each else "none" for each in both)
            processor = next(iter(pair.values())).get("processor") or "unknown"
            out.append(
                f"| {run_id}, {repeat} | {processor} | {late[0]} | {late[1]} | {rate} | {wrote} "
                f"| {read['vote'] or 'none'} | {read['why']} |"
            )
    return out


def _lines_a_write(logs: Sequence[Found]) -> str:
    written = sum(each["lines"] for each in logs), sum(each["writes"] for each in logs)
    return str(round(written[0] / written[1], 2)) if written[1] else "none"


def main(argv: list[str] | None = None) -> int:
    args = first.parsed(__doc__ or "", argv)
    given = first.reports(args.folders, PART, RULE)
    if unknown := sorted({each.arm for each in given} - set(ARMS)):
        raise SystemExit(f"the trial has no arm {unknown}")
    made, others = first.asked(args, given, TITLE)
    first.say(lines(given, made, others, args.this_dispatch), args.summary)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
