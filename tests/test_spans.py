# SPDX-License-Identifier: Apache-2.0
"""Every time Mendari names to a person is never less than it is (re-check 7, n2).

A person reads a wait to make before asking again ("Advance it again in 2 min"), or a bound
("its claim ends in 2 min at the latest", "a slice waits no more than 2 min in all"), and acts
on it: one that is said shorter than it is has them ask too soon, and be turned away again, or
reads a bound that is false. `errors.span` rounded minutes to the nearest: a claim of 149 s or
150 s "ended in 2 min at the latest", one of 250 s in "4 min", and the 130 s a slice waits part-way
through a case read "no more than 2 min in all". One rule now holds the family: a span is never
less than its seconds, and never a whole unit of its finest part more (seconds under two hours,
minutes from there). The words a job and a run say are read back here, each at 119, 121, 149,
150 and 250 s, where the old rule rounded down.

The package's other numbers of time named to a person were read: the rate limits' `Retry-After`
and their words, and the seconds until midnight, are rounded up already (`server/limits.py`,
`core/clock.py`), and so are the advance route's `retry_after`, `held_s` and `short_s`; the
rest are exact settings and constants, or measured times said as such, which no one waits on."""

from __future__ import annotations

import re

import pytest

from mendari.errors import (
    JobCaseUnfinished,
    TurnedAway,
    job_held,
    job_short,
    job_waits,
    span,
)

SECONDS = [119, 121, 149, 150, 250]
UNITS = {"s": 1, "min": 60, "h": 3600}
TIME = r"(\d+ (?:h|min|s)(?: \d+ (?:min|s))?)"


def read_back(said: str) -> int:
    """The seconds a span names, read back: "2 min 30 s" is 150."""
    found = re.fullmatch(r"(\d+) (h|min|s)(?: (\d+) (min|s))?", said)
    assert found is not None, said
    seconds = int(found[1]) * UNITS[found[2]]
    if found[3] is not None:
        seconds += int(found[3]) * UNITS[found[4]]
    return seconds


def times(words: str, before: str) -> list[int]:
    """Each time the words name right after `before`, read back."""
    return [read_back(found) for found in re.findall(re.escape(before) + TIME, words)]


@pytest.mark.parametrize(
    "seconds", [*SECONDS, 0.2, 1, 59.5, 119.2, 120, 149.4, 3599, 3600, 3601, 7199, 7200, 7201]
)
def test_a_span_is_never_less_than_its_seconds_nor_a_whole_unit_more(seconds: float) -> None:
    said = read_back(span(seconds))
    finest = 1 if seconds < 7200 else 60
    assert seconds <= said < max(seconds, 1) + finest, (seconds, span(seconds))


def test_the_old_rule_named_these_less_than_they_are() -> None:
    """What re-check 7 found, each said as it is now."""
    assert [span(s) for s in SECONDS] == [
        "119 s",
        "2 min 1 s",
        "2 min 29 s",
        "2 min 30 s",
        "4 min 10 s",
    ]
    assert span(130) == "2 min 10 s"  # a slice's waits part-way through a case, in all


@pytest.mark.parametrize("seconds", SECONDS)
def test_each_time_a_job_names_to_a_person_is_never_sooner_than_it_is(seconds: int) -> None:
    """The words of a job left to another call (its claim's end at the latest, when to advance
    again), whichever call says them; of a job waiting at its model account's rate limit (the
    provider's time, when to advance again); of a slice that started no case (what a case may
    take, when to advance again); of a case a slice dropped (the provider's time, what a slice
    waits at the most, a slice's own time)."""
    said: list[tuple[str, str]] = []
    for lost in (None, 0, 3):
        words = job_held(done=0, total=12, claim_s=seconds, again_s=seconds, lost=lost)
        said += [(words, "ends in "), (words, "Advance it again in ")]
    turned = TurnedAway(past="run", bound_s=0.0, named_s=seconds, answered=0, in_s=0)
    words = job_waits(turned, done=0, total=12)
    said += [(words, "ask again in "), (words, "Advance it again in ")]
    words = job_short(done=0, total=12, case_s=seconds, again_s=seconds)
    said += [(words, "a case may take "), (words, "Advance it again in ")]
    for why in ("patience", "time"):
        words = str(
            JobCaseUnfinished(
                turned,
                done=0,
                total=12,
                kept=1,
                why=why,
                patience_s=seconds,
                slice_s=seconds,
            )
        )
        said += [(words, "ask again in "), (words, "no more than " if why == "patience" else "of ")]
    for words, before in said:
        named = times(words, before)
        assert named, (before, words)
        assert all(seconds <= each < seconds + 1 for each in named), (seconds, before, words)


@pytest.mark.parametrize("seconds", SECONDS)
def test_each_bound_a_run_names_is_never_less_than_it_is(seconds: int) -> None:
    """The bounds a run cut at its account's limit names: one wait's, a call's waits in all, a
    request's waiting in all, and the provider's time."""
    for past, before in (("wait", "ask again in "), ("call", "for "), ("run", "as long as ")):
        turned = TurnedAway(past=past, bound_s=seconds, named_s=seconds, answered=1, in_s=seconds)  # type: ignore[arg-type]
        words = turned.said()
        named = times(words, before) or times(words, "(")
        assert named and all(seconds <= each < seconds + 1 for each in named), (past, words)


def test_the_words_of_one_case_lost_and_of_a_wait_the_slice_s_time_could_not_hold() -> None:
    """Two sentences no other test reads whole: a call that lost one case says it of one case
    (re-check 7, n1), and a case dropped because the slice's own time could not hold its wait,
    after the slice kept cases, says what to do in that case's words, a shorter deadline among
    them, never that one case does not fit the account (R7-1)."""
    assert job_held(done=3, total=12, claim_s=100, again_s=15, lost=1) == (
        "This call decided 1 case of the job and could not keep it: its slice ran past its "
        "claim, and another call took the slice meanwhile, and that call's claim ends in 100 s "
        "at the latest. What their calls used is counted, and those cases are decided again, "
        "their calls paid for again, as the job goes on. The job keeps the 3 of 12 cases it "
        "has decided. Advance it again in 15 s: it goes on once the slice is free."
    )
    turned = TurnedAway(past="run", bound_s=0.0, named_s=60, answered=4, in_s=30, mid_case=True)
    dropped = JobCaseUnfinished(
        turned, done=4, total=12, kept=4, why="time", patience_s=130, slice_s=290
    )
    assert str(dropped) == (
        "This job could not finish a case at this deployment's model account's rate limit: the "
        "provider turned a call away part-way through it and said to ask again in 60 s, and a "
        "slice is one request, of 4 min 50 s, and the case, this wait made, would have run past "
        "it with its agent's deadline still to come. The case is not kept. What its model calls "
        "used is counted. Advanced again, the job decides that case again from its first call "
        "and pays for those calls again, so nothing advances it by itself. The job keeps the 4 "
        "of 12 cases it has decided. Advance it again once the account's limit allows, or "
        "raise the limit: a shorter decision deadline (`MENDARI_DECISION_DEADLINE_S`) leaves a "
        "slice more of its time to wait in."
    )
