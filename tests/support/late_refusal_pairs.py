# SPDX-License-Identifier: Apache-2.0
"""Does writing the security log once for each turn of the server's loop make late refusals
fewer, with no fewer decisions accepted (notes/plans/e3-trials/load-diagnostics.md, "The
paired trial")?

**The trial is over and its verdict, undecided, is final.** Its sixty pairs were run from the
branch `eng/late-refusal-trial`, whose server wrote its log once a turn. That change is not on
`main`, so neither arm can be made here: the driver has no `--log-writes` and the server no
`serve-log-` command. This module stays for the record, to read the reports kept, and reads no
other: a report of `main`'s `--move-callers` has no `late_refusal_pair`.

    (from eng/late-refusal-trial) load_job --part overload --move-callers --log-writes turn ...
    uv run python -m tests.support.late_refusal_pairs DIRECTORY --dispatches dispatches.json

Two runs of `--move-callers` make a pair, one after the other on one runner: `turn`, the server as
it ships, and `line`, the same server with each line of its log written at once, as before.
Odd repeats run `line` first and even ones `turn`, so each dispatch has five pairs of each order.
The rule was written before any run, judges no job, and changes only with `RULE`. It reads no
run of the first trial (`late_refusal.py`), whose verdict is final, nor does that one read these.

**A pair is spoiled** if the harness did not do what it says: it fell behind, did not count, or
its callers had connected before; a server wrote its log as the other arm does; the pair ran in the
other order or on two processors; or a run refused nothing.

**What a server failed is an outcome of its arm, and spoils nothing.** It is counted in every pair
read, a spoiled one too, and is either of:

- broken (2): a decision answered and not recorded, a chain that does not verify, or an answer
  that is neither a success nor a refusal with `Retry-After`.
- failed (1): anything else the ordinary job holds besides how soon its refusals came (a probe,
  the connections, no decision accepted), or no report where the other arm left one: its run ended
  in an error.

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
A pair lost (either report missing, or its repeat run again) and one spoiled count in the totals of
late refusals and of accepted decisions, and for nothing there. `turn` did **worse** in a pair
where what it failed is the higher of the two above, and that is shown among the pairs where the
two differ. Then the verdict is:

- `helps`: the telling pairs show `fewer`, *and* all pairs show `turn` accepting over `HELD` of what
  `line` did, *and* so do over half of the telling ones, *and* `turn` broke nothing in any pair and
  failed in no more pairs than `line`, *and* nothing below is shown.
- `hurts`: the telling pairs show `more`, or all pairs show `turn` accepting less than `line`, or
  `turn` is shown to have done worse. With no difference at all, chance gives each at most `CHANCE`
  of the time.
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

# /1 was never run on CI. It spoiled a pair for what a server failed, and so hid it.
RULE = "mendari-late-refusal-pairs/2"
# The title of a dispatch of the trial (`run-name` in load.yml).
TITLE = "load: late refusal pairs"
PART = "late_refusal_pair"
ARMS = ("line", "turn")
PAIRS_A_DISPATCH = first.RUNS_A_DISPATCH
MOST_PAIRS = 60
ENOUGH_TELLING = 15
CHANCE = 0.025
HELD = 0.98
FAILED, BROKEN = 1, 2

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
    neither = [each for each in wrong if not (each.status == 503 and each.retry_after)]
    unmeasured = [*job.judge_offered("the load", overload), *job.judge_counted(overload["counter"])]
    harness = [*windows["harness"], *unmeasured]
    broken = job.judge_kept(overload)
    judged = job.judge_overload({**overload, "misanswered": {"count": 0}})
    failures = [each for each in judged if each not in (*unmeasured, *broken)]
    if neither:
        how = dict(Counter(str(each.status or each.error) for each in neither))
        broken.append(
            f"{len(neither)} answer(s) neither a success nor a refusal with Retry-After: {how}"
        )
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
        "broken": broken,
        "failures": failures,
    }


def _spoiled(repeat: int, pair: Pair) -> str | None:
    """Why the harness did not do what it says, or None."""
    if wrong := [
        f"{arm}: {'; '.join(pair[arm]['harness'])}" for arm in ARMS if pair[arm]["harness"]
    ]:
        return "; ".join(wrong)
    if sorted(ARMS, key=lambda arm: pair[arm]["started"]) != list(order(repeat)):
        return "its runs were not in their order"
    if pair["line"]["processor"] != pair["turn"]["processor"]:
        return "its runs were on two processors"
    if not all(pair[arm]["refused"] for arm in ARMS):
        return "a run refused nothing"
    return None


def _failed(arm: str, pair: Pair) -> int:
    """How badly this arm's server failed what the job holds besides late refusals: 0, `FAILED`
    or `BROKEN`. With no report of either arm, nothing says whose run it was."""
    if arm not in pair:
        return FAILED if pair else 0
    return BROKEN if pair[arm]["broken"] else FAILED if pair[arm]["failures"] else 0


def reading(repeat: int, pair: Pair) -> Found:
    """What one pair shows, by the rule above: its vote if it is telling, what `turn` accepted over
    what `line` did, and what each server failed."""
    read: Found = {"spoiled": False, "telling": False, "vote": None, "ratio": None, "lost": False}
    read["failed"] = {arm: _failed(arm, pair) for arm in ARMS}
    also = "".join(
        f"; {arm} failed: {'; '.join([*pair[arm]['broken'], *pair[arm]['failures']])}"
        for arm in ARMS
        if arm in pair and read["failed"][arm]
    )
    if missing := [arm for arm in ARMS if arm not in pair]:
        return {**read, "lost": True, "why": f"lost: no report of {' or '.join(missing)}{also}"}
    if why := _spoiled(repeat, pair):
        return {**read, "spoiled": True, "why": f"spoiled: {why}{also}"}
    line, turn = (pair[arm] for arm in ARMS)
    if line["accepted"]:
        read["ratio"] = turn["accepted"] / line["accepted"]
    if not (line["too_late_for_the_job"] or turn["too_late_for_the_job"]):
        return {**read, "why": f"not telling: neither was too late for the job{also}"}
    by_line, by_turn = (each["late"] / each["refused"] for each in (line, turn))
    vote = "fewer" if 2 * by_turn <= by_line else "more" if 2 * by_line <= by_turn else "alike"
    return {**read, "telling": True, "vote": vote, "why": f"telling{also}"}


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
    held_telling = sum((each["ratio"] or 0) > HELD for each in telling)
    failed, broken = (
        {arm: sum(each["failed"][arm] >= least for each in read) for arm in ARMS}
        for least in (FAILED, BROKEN)
    )
    worse, better = (
        sum(each["failed"][arm] > each["failed"][other] for each in read)
        for arm, other in (("turn", "line"), ("line", "turn"))
    )
    said = "undecided"
    if not more:
        if shown(votes["more"], asked) or shown(fell, len(read)) or shown(worse, worse + better):
            said = "hurts"
        elif (
            not broken["turn"]
            and failed["turn"] <= failed["line"]
            and shown(votes["fewer"], asked)
            and shown(held, len(read))
            and 2 * held_telling > len(telling)
        ):
            said = "helps"
    why = (
        f"late refusals in {len(telling)} telling pair(s): {votes['fewer']} fewer, "
        f"{votes['more']} more, {votes['alike']} alike; accepted decisions in {len(read)} "
        f"pair(s): {held} over {HELD:.0%} of what they were ({held_telling} of the telling), "
        f"{fell} under all of it; what else the job holds failed by the line in {failed['line']} "
        f"({broken['line']} of them a lost decision, a wrong answer or a broken chain) and by the "
        f"turn in {failed['turn']} ({broken['turn']} of them), the turn worse in {worse} and "
        f"better in {better}; {spoiled} spoiled and {lost} lost"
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
        "failed": failed,
        "broken": broken,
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
