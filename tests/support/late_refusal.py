# SPDX-License-Identifier: Apache-2.0
"""Why some refusals come late in an overload's first 0.7 s: opening their connection, or the
start of the overload (notes/plans/e3-trials/load-diagnostics.md, "The trial")?

    uv run python -m tests.support.load_job --part overload --move-callers --json 1.json
    uv run python -m tests.support.late_refusal DIRECTORY --expected 10

`--move-callers` is the ordinary overload run with one difference: at 30 s the same schedule, at
the same rate, passes to a second set of callers, none of which has connected. By then the slots
are full and the pools are grown, so only the connections are new. `windows_found` records both
windows; `reading` says what one run shows and `verdict` what all of them do. The rule was written
before any run, reports and judges nothing, and changes only with `RULE`.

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
is neither explanation; it still keeps its window from being one with none. A slow run votes for
nothing if its harness fell behind, if its steady seconds are late as well, if neither window is
late, or if 30 s has only a few late ones.

**All runs**, in dispatches of `RUNS_A_DISPATCH` at one commit, until `ENOUGH_SLOW` were slow or
`MOST_RUNS` were made: when to stop rests on how slow the runners were, never on a vote. Then an
explanation holds with `VOTES` votes or more and `AGREE` of them all. A lost run, and a slow one
whose harness fell behind, count in that total and for nothing."""

from __future__ import annotations

import argparse
import hashlib
import json
from collections import Counter
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from tests.support import load_job as job
from tests.support.load_stalls import Span, Watched, attribute, overlap

RULE = "mendari-late-refusal/1"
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
                harness.append(f"the window {name}: {new} of {len(sent)} opened a connection")
    return {
        "rule": RULE,
        "processor": _processor(),
        "loop_median_ms": round(loop_median_ms, 1),
        "allowed_late": round(job.LATE_SHARE * len(refused), 3),
        "harness": harness,
        "windows": windows,
    }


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


def reading(found: dict[str, Any]) -> dict[str, Any]:
    """What one run shows, by the rule above: its vote, or None, and why."""
    windows, allowed = found["windows"], found["allowed_late"]
    start, moved = (windows[name]["new"] for name in COMPARED)
    steady = [windows["steady"][which] for which in ("new", "open")]
    steady_late, steady_refused = (sum(each[of] for each in steady) for of in ("late", "refused"))
    counted = [_servers_own(each["causes"]) for each in (start, moved)]
    share = [
        count / each["refused"] if each["refused"] else 0.0
        for count, each in zip(counted, (start, moved), strict=True)
    ]
    late_start, late_moved = (count > allowed for count in counted)
    slow = found["loop_median_ms"] >= SLOW_MS
    vote = None
    if found["harness"]:
        why = f"the harness fell behind: {'; '.join(found['harness'])}"
    elif not slow:
        why = "not slow"
    elif steady_late > job.LATE_SHARE * steady_refused:
        why = f"the steady seconds were late too ({steady_late} of {steady_refused})"
    elif late_moved and share[1] >= share[0] / 2:
        vote = "connections"
        why = "late in both windows" if late_start else "late at 30 s and not at the start"
    elif late_moved:
        vote, why = "both", "late at 30 s, at under half the start's share"
    elif not late_start:
        why = "late in neither window"
    elif moved["late"]:
        why = f"late at the start, and a few at 30 s ({moved['late']})"
    elif windows["moved"]["loop_late_ms"] < SLOW_MS * WINDOW_S:
        why = "late at the start and not at 30 s, where the loop was less late than a slow run's"
    else:
        vote, why = "start", "late at the start, none at 30 s"
    return {
        "slow": slow,
        "vote": vote,
        "why": why,
        "counted": dict(zip(COMPARED, counted, strict=True)),
        "share": dict(zip(COMPARED, (round(each, 3) for each in share), strict=True)),
    }


def verdict(runs: Sequence[dict[str, Any]], expected: int) -> dict[str, Any]:
    """What `runs` show together, of the `expected` ones dispatched."""
    read = [reading(found) for found in runs]
    slow = [each for each in read if each["slow"]]
    votes = Counter(each["vote"] for each in slow if each["vote"])
    lost = expected - len(runs)
    spoiled = sum(
        each["slow"] and bool(found["harness"]) for each, found in zip(read, runs, strict=True)
    )
    asked = votes.total() + lost + spoiled
    more = len(slow) < ENOUGH_SLOW and expected < MOST_RUNS
    said = "undecided"
    if more:
        why = f"{len(slow)} slow run(s) of the {ENOUGH_SLOW} to read: dispatch again"
    elif votes.total() < VOTES:
        why = f"{votes.total()} vote(s), under {VOTES}"
    else:
        for explanation, count in (
            ("connections", votes["connections"]),
            ("start", votes["start"]),
            ("both", votes["connections"] + votes["both"]),
        ):
            if count >= AGREE * asked:
                said = explanation
                break
        why = f"votes {dict(votes)} of {asked}"
    return {
        "rule": RULE,
        "verdict": said,
        "why": why,
        "more_runs_wanted": more,
        "expected": expected,
        "lost": lost,
        "slow": len(slow),
        "slow_and_spoiled": spoiled,
        "votes": dict(votes),
        "runs": read,
    }


def reports(folders: Sequence[Path]) -> dict[str, dict[str, Any]]:
    """Every report under `folders`, by its path: of this rule, one commit and one baseline, and
    none twice."""
    found, seen, of = {}, set(), set()
    for path in sorted(each for folder in folders for each in folder.rglob("*.json")):
        raw = path.read_bytes()
        report = json.loads(raw)
        trial = report.get("parts", {}).get("overload", {}).get("late_refusal_trial", {})
        if trial.get("rule") != RULE:
            raise SystemExit(f"{path} is no report of the rule {RULE}")
        digest = hashlib.sha256(raw).hexdigest()
        if digest in seen:
            raise SystemExit(f"{path} is a report given twice")
        seen.add(digest)
        of.add((report["commit"], report["baseline"]))
        found[str(path)] = trial
    if len(of) > 1:
        raise SystemExit(f"the reports are not of one commit and one baseline: {sorted(of)}")
    return found


def lines(paths: Sequence[str], found: Sequence[dict[str, Any]], said: dict[str, Any]) -> list[str]:
    """The verdict as Markdown: every run in it, whatever it showed."""
    counts = f"{len(found)} of {said['expected']} reports, {said['slow']} slow"
    out = [
        f"### Late refusals: {said['verdict']}",
        "",
        f"{said['why']} ({counts}). Reported, not judged.",
        "",
        "| Report | Processor | Loop late, median second (ms) | Late at start | Late at 30 s "
        "| Loop late in each (ms) | Vote | Why |",
        "|---|---|---:|---:|---:|---|---|---|",
    ]
    for path, run, read in zip(paths, found, said["runs"], strict=True):
        windows = [run["windows"][name] for name in COMPARED]
        late = [f"{each['new']['late']} of {each['new']['refused']}" for each in windows]
        loop = " / ".join(str(each["loop_late_ms"]) for each in windows)
        out.append(
            f"| {path} | {run.get('processor') or 'unknown'} | {run['loop_median_ms']} | {late[0]} "
            f"| {late[1]} | {loop} | {read['vote'] or 'none'} | {read['why']} |"
        )
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("folders", nargs="+", type=Path, help="where the reports were put")
    parser.add_argument("--expected", type=int, required=True, help="runs dispatched, in all")
    parser.add_argument("--summary", type=Path)
    args = parser.parse_args(argv)
    found = reports(args.folders)
    if len(found) > args.expected:
        raise SystemExit(f"more reports ({len(found)}) than runs dispatched ({args.expected})")
    runs = list(found.values())
    said = "\n".join(lines(list(found), runs, verdict(runs, args.expected))) + "\n"
    print(said, flush=True)
    if args.summary:
        with args.summary.open("a", encoding="utf-8") as out:
            out.write(said)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
