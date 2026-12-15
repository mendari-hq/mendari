# SPDX-License-Identifier: Apache-2.0
"""Whether group commit's trigger has fired, read from a deployment's access lines. Offline.

ADR-0033, section 5, condition 2: the audit chain's lock, summed over each second across every
instance that writes to one database and with c added for each commit, exceeds half of the second;
or the wait for it exceeds the hold at the median. Give the security log's JSON lines of **every**
such instance (files, or stdin), over the deployment's peak, and c, what a `COMMIT` costs on its
database in milliseconds, which only a measurement there gives (condition 4): it has no default.

    python3 scripts/lock_trigger.py --commit-ms 1.8 instance-a.jsonl instance-b.jsonl
    log-drain | python3 scripts/lock_trigger.py --commit-ms 1.8 --json

What is read: `event`, `ts`, `lock_wait_ms`, `lock_held_ms` and, with `--spread`, `latency_ms`.
No other field is, so no actor, organization, address or request id can reach the output.

What to know of the figures:

- A line's `ts` is its request's **end**. The whole hold counts in that second, so one that began
  in an earlier second is counted late and a second's share may pass 1. `--spread` instead spreads
  a line's hold and its c evenly back over its `latency_ms` (a line with none stays as it is):
  nearer the truth for long requests, and an estimate still, as no line says when it held.
- **The lock's time is a lower bound.** c is added once for each line that held the lock, where
  ADR-0033 adds it for each commit: a line sums its request's sessions and does not say how many
  there were. And a hold nobody could measure (its write's answer was cut) is logged as 0. A
  `not_fired` near the bound therefore settles nothing.
- A line that waited and held nothing (`lock_held_ms` 0: the lock refused it) adds no hold and no
  c, and stands outside the two medians, which are of the lines' own figures, without c.
- A second is observed when a line falls in it (or, spread, reaches it). The 99th percentile is of
  those seconds alone: quiet ones never dilute it.

Missing evidence is never `not_fired`. The lines must be as Mendari writes them, one JSON object
each, with no wrapper (Docker's json-file) or prefix (syslog) around them. Where a named file has
no line with the lock's times, or a line that may be the log's cannot be read, the answer is
`undetermined`, unless some second is already over the bound, which nothing lost could undo. Text
of another kind (a server's start) is counted and takes nothing away. On stdin one instance that
says nothing cannot be told from the others: name a file each where you can.

Exit status: 0 for `fired` or `not_fired`, and 2 for no answer (`undetermined`, no line at all with
the lock's times, or a file that cannot be read).
"""

from __future__ import annotations

import argparse
import io
import json
import math
import sys
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from pathlib import Path
from statistics import median
from typing import Any

LOWER_BOUND = (
    "The lock's time is a lower bound: c is added once a line, though a request may commit more "
    "than once, and a hold whose write's answer was cut counts 0."
)
HALF = Fraction(1, 2)
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
WAIT, HELD = "lock_wait_ms", "lock_held_ms"
MOST_MS = 86_400_000  # a day: no request's figure, and what bounds the work of spreading one
NOT_EVALUATED = (
    "Conditions 3 (batches would form) and 4 (c measured where commits are paid, and the choice "
    "it makes) are not evaluated here."
)


@dataclass
class Read:
    """What the lines say, in exact milliseconds."""

    held: defaultdict[int, Fraction] = field(default_factory=lambda: defaultdict(Fraction))
    waits: list[Fraction] = field(default_factory=list)  # of the lines that held, in step
    holds: list[Fraction] = field(default_factory=list)
    lines: Counter[str] = field(default_factory=Counter)
    silent: int = 0  # named files without one line that has the lock's times


def _milliseconds(value: Any) -> Fraction | None:
    """A figure as the log writes one, exactly; None for anything else."""
    if isinstance(value, bool) or not isinstance(value, (int, Decimal)):
        return None
    exact = Decimal(value)
    if not exact.is_finite() or not 0 <= exact <= MOST_MS:
        return None
    if exact and exact.adjusted() < -9:
        return None  # nothing writes one, and its exact fraction could fill the memory
    return Fraction(exact)


def _instant(value: Any) -> Fraction | None:
    """Milliseconds since 1970 of a line's `ts`, which always says its offset."""
    if not isinstance(value, str):
        return None
    try:
        at = datetime.fromisoformat(value)
        if at.tzinfo is None:
            return None
        return Fraction((at - EPOCH) // timedelta(microseconds=1), 1000)
    except (ValueError, OverflowError):
        return None


def _constant(name: str) -> None:
    raise ValueError(f"{name} is no JSON number")


def _unread(text: str) -> str:
    """What a line that is not the log's counts as: lost, if it could be one of its lines."""
    return "malformed" if any(mark in text for mark in ("{", "}", HELD)) else "other_text"


def read(
    lines: Iterable[str], commit_ms: Fraction, *, spread: bool = False, into: Read | None = None
) -> Read:
    """Every line of every instance, in any order, added to what was read before."""
    found = Read() if into is None else into
    for text in lines:
        if not text.strip():
            continue
        found.lines["read"] += 1
        try:
            line = json.loads(text, parse_float=Decimal, parse_constant=_constant)
        except (ValueError, RecursionError, InvalidOperation):
            line = None
        if not isinstance(line, dict) or not isinstance(line.get("event"), str):
            found.lines[_unread(text)] += 1
            continue
        timed = line["event"] == "request" and (WAIT in line or HELD in line)
        if not timed and HELD in text:
            found.lines["malformed"] += 1  # the log's line, inside another's
            continue
        if line["event"] != "request":
            found.lines["other_events"] += 1
            continue
        if not timed:
            found.lines["requests_without_the_lock"] += 1
            continue
        end = _instant(line.get("ts"))
        wait, hold = (
            _milliseconds(line.get(WAIT)),
            _milliseconds(line.get(HELD)),
        )
        if end is None or wait is None or hold is None:
            found.lines["malformed"] += 1
            continue
        found.lines["with_lock_times"] += 1
        if not hold:
            found.lines["refused_or_unknown_hold"] += 1
            found.held[int(end // 1000)] += 0  # the second was observed
            continue
        found.waits.append(wait)
        found.holds.append(hold)
        latency = _milliseconds(line.get("latency_ms")) if spread else None
        for second, part in _parts(end, latency):
            found.held[second] += (hold + commit_ms) * part
    return found


def _parts(end: Fraction, latency: Fraction | None) -> Iterator[tuple[int, Fraction]]:
    """Which seconds a hold counts in, and how much of it in each."""
    if not latency:
        yield int(end // 1000), Fraction(1)
        return
    start = end - latency
    for second in range(int(start // 1000), int(end // 1000) + 1):
        overlap = min(end, Fraction(1000 * (second + 1))) - max(start, Fraction(1000 * second))
        if overlap > 0:
            yield second, overlap / latency


def report(found: Read, commit_ms: Fraction, *, spread: bool = False) -> dict[str, Any]:
    """Condition 2 as ADR-0033 words it: `exceeds`, so half of a second exactly is not it."""
    if not found.held:
        raise ValueError("no access line with the lock's times: nothing to judge")
    shares = {second: total / 1000 for second, total in found.held.items()}
    ranked = sorted(shares.values())
    over = sum(share > HALF for share in ranked)
    peak = min(shares, key=lambda second: (-shares[second], second))
    waited = median(found.waits) if found.waits else None
    held = median(found.holds) if found.holds else None
    queues = waited is not None and held is not None and waited > held
    lost = []
    if found.silent:
        lost.append(f"{found.silent} named file(s) without one line that has the lock's times")
    if bad := found.lines["malformed"]:
        lost.append(f"{bad} malformed line{'s' * (bad > 1)}")
    undetermined = bool(lost) and not over
    reasons = []
    if over:
        reasons.append(f"the lock's share exceeds 0.5 in {over} of {len(ranked)} seconds observed")
    if queues:
        reasons.append("the wait exceeds the hold at the median")
    if undetermined:
        reasons = [f"evidence is missing: {', '.join(lost)}"]
    if not reasons:
        reasons.append("no second's share exceeds 0.5, and the median wait is within the hold's")
    return {
        "format": "mendari.lock-trigger/1",
        "commit_ms": float(commit_ms),
        "attribution": "spread over each request's latency" if spread else "each request's end",
        "lines": {
            name: found.lines[name]
            for name in (
                "read",
                "with_lock_times",
                "refused_or_unknown_hold",
                "requests_without_the_lock",
                "other_events",
                "other_text",
                "malformed",
            )
        },
        "files_without_lock_times": found.silent,
        "seconds_observed": len(ranked),
        "seconds_over_half": over,
        "peak_share": _shown(ranked[-1]),
        "peak_second": (EPOCH + timedelta(seconds=peak)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "p99_share": _shown(ranked[math.ceil(len(ranked) * 99 / 100) - 1]),
        "median_wait_ms": _shown(waited),
        "median_hold_ms": _shown(held),
        "condition_2": "undetermined"
        if undetermined
        else "fired"
        if over or queues
        else "not_fired",
        "reason": "; ".join(reasons),
        "lower_bound": LOWER_BOUND,
        "not_evaluated": NOT_EVALUATED,
    }


def _shown(value: Fraction | None) -> float | None:
    return None if value is None else round(float(value), 6)


def text(made: dict[str, Any]) -> str:
    lines = made["lines"]
    return "\n".join(
        (
            f"condition_2: {made['condition_2']} ({made['reason']})",
            f"lock's share of a second, c = {made['commit_ms']:g} ms a commit, counted at "
            f"{made['attribution']}:",
            f"  seconds observed {made['seconds_observed']}, over 0.5 {made['seconds_over_half']}",
            f"  peak {made['peak_share']:g} at {made['peak_second']}, p99 {made['p99_share']:g}",
            f"median wait {_ms(made['median_wait_ms'])}, median hold {_ms(made['median_hold_ms'])} "
            "(lines that held, without c)",
            "lines: " + ", ".join(f"{name} {count}" for name, count in lines.items()),
            made["lower_bound"],
            made["not_evaluated"],
        )
    )


def _ms(value: float | None) -> str:
    return "none" if value is None else f"{value:g} ms"


def _commit_ms(value: str) -> Fraction:
    try:
        given = _milliseconds(Decimal(value))
    except InvalidOperation:
        given = None
    if given is None:
        raise argparse.ArgumentTypeError("a number of milliseconds, 0 or more")
    return given


def _read_all(files: Sequence[Path], commit_ms: Fraction, *, spread: bool) -> Read:
    found = Read()
    if not files:
        if isinstance(sys.stdin, io.TextIOWrapper):
            sys.stdin.reconfigure(encoding="utf-8", errors="replace")
        read(sys.stdin, commit_ms, spread=spread, into=found)
    for path in files:
        before = found.lines["with_lock_times"]
        with path.open(encoding="utf-8", errors="replace") as source:
            read(source, commit_ms, spread=spread, into=found)
        if found.lines["with_lock_times"] == before:
            found.silent += 1
            print(f"lock_trigger: no line with the lock's times in {path}", file=sys.stderr)
    return found


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Whether condition 2 of group commit's trigger (ADR-0033, section 5) has "
        "fired, from the access lines of every instance that writes to one database."
    )
    parser.add_argument("files", nargs="*", type=Path, help="JSON lines (default: stdin)")
    parser.add_argument(
        "--commit-ms",
        type=_commit_ms,
        required=True,
        help="c: a COMMIT's cost on this database, measured there, added for each line that held",
    )
    parser.add_argument(
        "--spread",
        action="store_true",
        help="spread each hold back over its request's latency, not all in its last second",
    )
    parser.add_argument("--json", action="store_true", help="one JSON object")
    args = parser.parse_args(argv)
    if len({path.resolve() for path in args.files}) != len(args.files):
        parser.error("a file is named twice: its holds would count twice")
    try:
        found = _read_all(args.files, args.commit_ms, spread=args.spread)
        made = report(found, args.commit_ms, spread=args.spread)
    except (OSError, ValueError) as error:
        print(f"lock_trigger: {error}", file=sys.stderr)
        return 2
    print(json.dumps(made) if args.json else text(made))
    return 2 if made["condition_2"] == "undetermined" else 0


if __name__ == "__main__":
    raise SystemExit(main())
