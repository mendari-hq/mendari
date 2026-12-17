# SPDX-License-Identifier: Apache-2.0
"""Why some refusals come late in an overload's first 0.7 s: opening their connection, or the
start of the overload (notes/plans/e3-trials/load-diagnostics.md, "The trial")?

    uv run python -m tests.support.load_job --part overload --move-callers --json 1.json
    uv run python -m tests.support.late_refusal DIRECTORY --dispatches dispatches.json

`--move-callers` is the ordinary overload run with one difference: at 30 s the same schedule, at
the same rate, passes to a second set of callers, none of which has connected. By then the slots
are full and the pools are grown, so only the connections are new. `windows_found` records both
windows; `reading` says what one run shows and `verdict` what all of them do. The rule was written
before any run, reports and judges nothing, and changes only with `RULE`.

**The trial is over and its verdict, undecided, is final** (the note's "What the forty runs
said"). The command still reads its forty reports, and no dispatch makes more. The workflow's
`late_refusal` input runs the same experiment on `main`'s server for the record, under another
title, and its reports keep their windows under another key (`late_refusal_runs`, its rule None):
this command refuses them, as `late_refusal_pairs.py` does.

**A run** is read only if it is slow: its median second has `SLOW_MS` or more of event loop
lateness, the level of the three failed CI runs the note reads. A slow run votes:

- `connections`: refusals on new connections are late at 30 s too, at half the start's share or
  more, or only there. Opening a connection in a full, steady server is enough.
- `both`: late at 30 s, at under half the start's share. Connections are enough to be late, and
  the start makes it worse.
- `start`: late at the start and none at 30 s, with a loop as late there as a slow run's. New
  connections alone are not enough. It does not say that an open connection would be late at the
  start: almost no refusal there is sent on one.

A window is late when the late refusals on its new connections outnumber what the ordinary job
lets a whole run have (`LATE_SHARE`). Only one that the server's loop held up for half of its time
counts, and not if its client was stalled for half of it too. One a client or a collection held up
is neither explanation, and never makes its window look less late: it keeps it from being one with
none, and a vote that would change if it had counted is not given.

**The loop's lateness** in the two windows can explain the difference by itself, so a vote is
withheld when it could: `both` and `start` when the loop was less late at 30 s than `COMPARABLE`
of the start's, `connections` when it was less late at the start than that of 30 s's. If the
start is what makes the loop later, that hides it: the trial then says nothing, never the
opposite, for a vote withheld still counts against the explanations it would have opposed.

A slow run also votes for nothing if its harness did not do what it says, if its steady seconds
are late as well, if neither window is late, or if 30 s has only a few late ones.

**All runs**, in dispatches of `RUNS_A_DISPATCH` at one commit, in the order they were made, until
`ENOUGH_SLOW` were slow or `MOST_RUNS` were made: when to stop rests on how slow the runners
were, never on a vote. A dispatch made after that is not read. Then an explanation holds with
`VOTES` votes or more and `AGREE` of them all. A lost run, and a slow one whose harness did not do
what it says, count in that total and for nothing. A repeat run again does not replace its first.

GitHub's listing of the dispatches says how many there were (the note has the command), so one
whose reports are not given is ten lost runs, and not left out unseen."""

from __future__ import annotations

import argparse
import json
import os
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from tests.support import load_job as job
from tests.support.load_stalls import Span, Watched, attribute, overlap

RULE = "mendari-late-refusal/2"
# The title its dispatches had (`run-name` in load.yml, until it was over), and the variable the
# job names its repeat in.
TITLE = "load: late refusal trial"
REPEAT = "MENDARI_LATE_REFUSAL_REPEAT"
SECONDS = 60.0
MOVE_S = job.MOVE_S
WINDOW_S = 0.7
WINDOWS: dict[str, Span] = {
    "start": (0.0, WINDOW_S),
    "steady": (WINDOW_S, MOVE_S),
    "moved": (MOVE_S, MOVE_S + WINDOW_S),
    "after": (MOVE_S + WINDOW_S, SECONDS),  # said, never read
}
# The two compared: every request there should open its connection.
COMPARED = ("start", "moved")
NEW_SHARE = 0.95
SLOW_MS = 480.0
COMPARABLE = 0.8
RUNS_A_DISPATCH = 10
MOST_RUNS = 40
ENOUGH_SLOW = 5
VOTES = 3
AGREE = 0.8


def _by_connection(
    answers: Sequence[job.Answer],
    servers: Sequence[Watched],
    clients: Sequence[Watched],
    driver: Watched,
    began: float,
) -> dict[str, Any]:
    late = job.late_refusals(answers)
    timed = job.latency(answers, 503)
    return {
        "refused": len(answers),
        "late": len(late),
        "late_keyed": sum(each.keyed for each in late),
        "p50_ms": timed["p50_ms"],
        "p99_ms": timed["p99_ms"],
        **attribute(late, servers, clients, driver, began),
    }


def _stalled_ms(watched: Sequence[Watched], window: Span, kind: str) -> float:
    """How much of `window` the late ticks or the pauses of any of `watched` covered."""
    spans = [
        (each["due"], each["woke"]) if kind == "late" else (each[0], each[1])
        for one in watched
        for each in one[kind]
    ]
    return round(overlap(window, spans) * 1000, 1)


def windows_found(
    answers: Sequence[job.Answer],
    servers: Sequence[Watched],
    clients: Sequence[Watched],
    driver: Watched,
    began: float,
    offered: float,
    loop_median_ms: float,
) -> dict[str, Any]:
    """Each window of one run: its refusals on new and on open connections, whose time the late
    ones' was, and how long the server's loop, its collector and the clients were stalled in it."""
    windows, harness = {}, []
    refused = [each for each in answers if each.status == 503 and each.retry_after]
    for name, (first, last) in WINDOWS.items():
        window = (began + first, began + last)
        sent = [each for each in answers if window[0] <= each.sent < window[1]]
        shed = [each for each in refused if window[0] <= each.sent < window[1]]
        new = sum(each.opened for each in sent)
        told = job.offered_found(sent, offered, last - first)
        windows[name] = {
            "sent": len(sent),
            "sent_on_new": new,
            **told,
            "statuses": job.statuses(sent),
            **{
                which: _by_connection(
                    [each for each in shed if each.opened is opened],
                    servers,
                    clients,
                    driver,
                    began,
                )
                for which, opened in (("new", True), ("open", False))
            },
            "loop_late_ms": _stalled_ms(servers, window, "late"),
            "server_gc_ms": _stalled_ms(servers, window, "pauses"),
            "client_late_ms": _stalled_ms(clients, window, "late"),
            "client_gc_ms": _stalled_ms(clients, window, "pauses"),
            "runner_late_ms": _stalled_ms([driver], window, "late"),
        }
        if name in COMPARED:
            harness += job.judge_offered(f"the window {name}", told)
            if new < NEW_SHARE * len(sent) or not sent:
                harness.append(
                    f"the window {name}: {new} of {len(sent)} opened a connection, under "
                    f"{NEW_SHARE:.0%}: its callers were not new"
                )
    return {
        "rule": RULE,
        "dispatch": _dispatch(),
        "processor": _processor(),
        "loop_median_ms": round(loop_median_ms, 1),
        "allowed_late": round(job.LATE_SHARE * len(refused), 3),
        "harness": harness,
        "windows": windows,
    }


def _dispatch() -> dict[str, int] | None:
    """Which run of which dispatch this is, or None where no dispatch made it."""
    told = [os.environ.get(x, "") for x in ("GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT", REPEAT)]
    if not all(told):
        return None
    return dict(zip(("run_id", "attempt", "repeat"), map(int, told), strict=True))


def _processor() -> str | None:
    """The processor's name, or None where the system does not say (off Linux)."""
    try:
        lines = Path("/proc/cpuinfo").read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    return next((x.split(":", 1)[1].strip() for x in lines if x.startswith("model name")), None)


def _servers_own(causes: dict[str, int]) -> int:
    """The late refusals the server's loop held up, and their client did not."""
    held = {cause: set(cause.split("+")) for cause in causes}
    return sum(
        count
        for cause, count in causes.items()
        if "server_loop" in held[cause] and "client" not in held[cause]
    )


def _leaning(start: dict[str, Any], moved: dict[str, Any], allowed: float) -> tuple[Any, str]:
    """What the two windows' refusals on new connections alone would say, or None, and why."""
    counted = [_servers_own(each["causes"]) for each in (start, moved)]
    late_start, late_moved = (count > allowed for count in counted)
    (share_start, share_moved), (most_start, most_moved) = (
        [
            count / each["refused"] if each["refused"] else 0.0
            for count, each in zip(counts, (start, moved), strict=True)
        ]
        for counts in (counted, (start["late"], moved["late"]))
    )
    # Each share is compared with the most the other window's could be, whatever its late ones
    # were put down to.
    if late_moved and share_moved >= most_start / 2:
        if late_start:
            return "connections", "late in both windows"
        return "connections", f"late at 30 s, and {start['late'] or 'none'} at the start"
    if late_moved and late_start and most_moved < share_start / 2:
        return "both", "late at 30 s, at under half the start's share"
    if late_moved:
        return None, "late at 30 s, and something else than the server's loop could be the rest"
    if not late_start:
        return None, "late in neither window"
    if moved["late"]:
        return None, f"late at the start, and a few at 30 s ({moved['late']})"
    return "start", "late at the start, none at 30 s"


def _loops_differ(vote: str, start_ms: float, moved_ms: float) -> str | None:
    """Why the loop's lateness in the two windows could explain `vote` by itself, or None."""
    if vote == "connections":
        if start_ms < COMPARABLE * moved_ms:
            return "the loop was less late at the start"
    elif moved_ms < COMPARABLE * start_ms:
        return "the loop was less late at 30 s"
    elif vote == "start" and moved_ms < SLOW_MS * WINDOW_S:
        return "the loop was less late at 30 s than a slow run's"
    return None


def reading(found: dict[str, Any]) -> dict[str, Any]:
    """What one run shows, by the rule above: its vote, or None, and why. `withheld` is the vote
    it would have had, were the loop as late in both windows."""
    windows = found["windows"]
    start, moved = (windows[name]["new"] for name in COMPARED)
    steady = [windows["steady"][which] for which in ("new", "open")]
    steady_late, steady_refused = (sum(each[of] for each in steady) for of in ("late", "refused"))
    slow = found["loop_median_ms"] >= SLOW_MS
    vote = withheld = None
    if found["harness"]:
        why = f"the harness did not do what it says: {'; '.join(found['harness'])}"
    elif not slow:
        why = "not slow"
    elif steady_late > job.LATE_SHARE * steady_refused:
        why = f"the steady seconds were late too ({steady_late} of {steady_refused})"
    else:
        vote, why = _leaning(start, moved, found["allowed_late"])
        loops = [windows[name]["loop_late_ms"] for name in COMPARED]
        if vote and (differ := _loops_differ(vote, *loops)):
            vote, withheld, why = None, vote, f"{why}, but {differ}"
    return {
        "slow": slow,
        "spoiled": slow and bool(found["harness"]),
        "vote": vote,
        "withheld": withheld,
        "why": why,
        "counted": {
            name: _servers_own(each["causes"])
            for name, each in zip(COMPARED, (start, moved), strict=True)
        },
    }


def verdict(dispatches: Sequence[Sequence[dict[str, Any]]]) -> dict[str, Any]:
    """What the trial shows: the reports of each dispatch, in the order they were made. Those
    after the one where the rule stops are not read."""
    read: list[dict[str, Any]] = []
    used, more = 0, True
    for found in dispatches:
        read += map(reading, found)
        used += 1
        more = sum(each["slow"] for each in read) < ENOUGH_SLOW
        more = more and used * RUNS_A_DISPATCH < MOST_RUNS
        if not more:
            break
    slow = sum(each["slow"] for each in read)
    votes = Counter(each["vote"] for each in read if each["vote"])
    withheld = Counter(each["withheld"] for each in read if each["withheld"])
    lost = used * RUNS_A_DISPATCH - len(read)
    spoiled = sum(each["spoiled"] for each in read)
    said = "undecided"
    if more:
        why = f"{slow} slow run(s) of the {ENOUGH_SLOW} to read: dispatch again"
    else:
        if votes.total() >= VOTES:
            for explanation, for_it in (
                ("connections", ("connections",)),
                ("start", ("start",)),
                ("both", ("connections", "both")),
            ):
                opposed = sum(count for vote, count in withheld.items() if vote not in for_it)
                asked = votes.total() + lost + spoiled + opposed
                if sum(votes[vote] for vote in for_it) >= AGREE * asked:
                    said = explanation
                    break
        why = (
            f"votes {dict(votes)}, withheld {dict(withheld)}, {spoiled} spoiled and {lost} lost; "
            f"it takes {VOTES} votes and {AGREE:.0%} of them all"
        )
    return {
        "rule": RULE,
        "verdict": said,
        "why": why,
        "more_runs_wanted": more,
        "dispatches_read": used,
        "expected": used * RUNS_A_DISPATCH,
        "lost": lost,
        "slow": slow,
        "slow_and_spoiled": spoiled,
        "votes": dict(votes),
        "withheld": dict(withheld),
        "runs": read,
    }


@dataclass(frozen=True)
class Report:
    run_id: int
    attempt: int
    repeat: int
    commit: str
    baseline: str
    found: dict[str, Any]
    arm: str = ""  # which of a pair's (`late_refusal_pairs.py`)


def reports(
    folders: Sequence[Path], part: str = "late_refusal_trial", rule: str = RULE
) -> list[Report]:
    """Every report under `folders`, in order: of `rule`, one commit and one baseline, each
    made by a dispatch and none given twice."""
    kept: dict[tuple[int, int, int, str], Report] = {}
    for path in sorted(each for folder in folders for each in folder.rglob("*.json")):
        report = json.loads(path.read_bytes())
        parts = report.get("parts", {}) if isinstance(report, dict) else {}
        found = parts.get("overload", {}).get(part, {})
        if found.get("rule") != rule:
            raise SystemExit(f"{path} is no report of the rule {rule}")
        if not (of := found["dispatch"]):
            raise SystemExit(f"{path} was made outside a dispatch: it is no run of the trial")
        if not 1 <= of["repeat"] <= RUNS_A_DISPATCH:
            raise SystemExit(f"{path} is repeat {of['repeat']}, of {RUNS_A_DISPATCH}")
        name, arm = (of["run_id"], of["attempt"], of["repeat"]), found.get("arm", "")
        if (*name, arm) in kept:
            raise SystemExit(f"{path} is a report given twice")
        kept[*name, arm] = Report(*name, report["commit"], report["baseline"], found, arm)
    of_one = {(each.commit, each.baseline) for each in kept.values()}
    if len(of_one) > 1:
        raise SystemExit(f"the reports are not of one commit and one baseline: {sorted(of_one)}")
    return [kept[name] for name in sorted(kept)]


def dispatches(
    listing: Path, given: Sequence[Report], title: str = TITLE
) -> tuple[list[int], list[int]]:
    """From GitHub's listing, the trial's dispatches at the reports' commit, in the order they
    were made, and the numbers of those at other commits."""
    if not given or not given[0].commit:
        raise SystemExit("no report given names the commit whose dispatches are to be read")
    listed = [
        each
        for each in json.loads(listing.read_bytes())
        if each["displayTitle"] == title and each["event"] == "workflow_dispatch"
    ]
    here, others = [], []
    for each in sorted(listed, key=lambda each: each["number"]):
        if not each["headSha"].startswith(given[0].commit):
            others.append(each["number"])
            continue
        if each["status"] != "completed":
            raise SystemExit(f"the dispatch {each['databaseId']} has not finished")
        here.append(each["databaseId"])
    if unknown := sorted({each.run_id for each in given} - set(here)):
        raise SystemExit(f"the dispatches {unknown} of the reports are not in {listing}")
    return here, others


def lines(
    given: Sequence[Report], made: Sequence[int], others: Sequence[int], alone: bool
) -> list[str]:
    """The verdict as Markdown: every report given is in it, whatever it showed."""
    first = [[x for x in given if x.run_id == run_id and x.attempt == 1] for run_id in made]
    said = verdict([[each.found for each in of] for of in first])
    count = sum(map(len, first[: said["dispatches_read"]]))
    counts = f"{count} of {said['expected']} reports, {said['slow']} slow"
    out = [
        f"### Late refusals{', this dispatch alone' if alone else ''}: {said['verdict']}",
        "",
        f"{said['why']} ({counts}). Reported, not judged.",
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
        "| Dispatch, repeat | Processor | Loop late, median second (ms) | Late at start "
        "| Late at 30 s | Loop late in each (ms) | Vote | Why |",
        "|---|---|---:|---:|---:|---|---|---|",
    ]
    read_ids = made[: said["dispatches_read"]]
    for each in sorted(given, key=lambda each: made.index(each.run_id)):
        run, read = each.found, reading(each.found)
        if each.attempt != 1:
            read = {"vote": None, "why": f"not read: attempt {each.attempt}, a repeat run again"}
        elif each.run_id not in read_ids:
            read = {"vote": None, "why": "not read: dispatched after the trial stopped"}
        windows = [run["windows"][name] for name in COMPARED]
        late = [f"{each['new']['late']} of {each['new']['refused']}" for each in windows]
        loop = " / ".join(str(each["loop_late_ms"]) for each in windows)
        out.append(
            f"| {each.run_id}, {each.repeat} | {run.get('processor') or 'unknown'} "
            f"| {run['loop_median_ms']} | {late[0]} | {late[1]} | {loop} "
            f"| {read['vote'] or 'none'} | {read['why']} |"
        )
    return out


def parsed(description: str, argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=description.split("\n\n")[0])
    parser.add_argument("folders", nargs="+", type=Path, help="where the reports were put")
    which = parser.add_mutually_exclusive_group(required=True)
    which.add_argument(
        "--dispatches", type=Path, help="GitHub's listing of every dispatch (the note says how)"
    )
    which.add_argument(
        "--this-dispatch", action="store_true", help="one dispatch by itself, as its own job does"
    )
    parser.add_argument("--summary", type=Path)
    return parser.parse_args(argv)


def asked(
    args: argparse.Namespace, given: Sequence[Report], title: str
) -> tuple[list[int], list[int]]:
    """The dispatches to read, in order, and the numbers of those at other commits."""
    if args.dispatches:
        return dispatches(args.dispatches, given, title)
    # With no report at all the dispatch is still one, of ten lost runs.
    made = sorted({each.run_id for each in given}) or [0]
    if len(made) > 1:
        raise SystemExit(f"the reports are not one dispatch's: {made}")
    return made, []


def say(markdown: Sequence[str], summary: Path | None) -> None:
    said = "\n".join(markdown) + "\n"
    print(said, flush=True)
    if summary:
        with summary.open("a", encoding="utf-8") as out:
            out.write(said)


def main(argv: list[str] | None = None) -> int:
    args = parsed(__doc__ or "", argv)
    given = reports(args.folders)
    made, others = asked(args, given, TITLE)
    say(lines(given, made, others, args.this_dispatch), args.summary)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
