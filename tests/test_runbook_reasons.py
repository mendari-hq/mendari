# SPDX-License-Identifier: Apache-2.0
"""The incident runbook's entries for evaluations the deployment did not keep
(`docs/operations/incident-runbook.md`, "Overloaded"): each says what is true of its own event,
and `eval.unrecorded` names every reason the security log gives it.

Re-check 5, n3: the entry `eval.waiting` was put before the last three sentences of
`eval.unrecorded`, which then read as its own. `unreadable` is no reason of `eval.waiting`, and
"Nothing of it was saved either way" is false of a job that waits: it keeps what it decided."""

from __future__ import annotations

import re
from typing import get_args

from mendari.errors import CutReason, StoreWait
from tests.conftest import ROOT

RUNBOOK = ROOT / "docs" / "operations" / "incident-runbook.md"


def entry(event: str) -> str:
    """The runbook's entry for a security log event: from its bullet to the next one."""
    text = RUNBOOK.read_text(encoding="utf-8")
    found = re.search(rf"^- `{re.escape(event)}`.*?(?=^- `|^#|\Z)", text, re.S | re.M)
    assert found is not None, f"the runbook has no entry for {event}"
    return found.group(0)


def said(event: str) -> str:
    """The entry's words, whatever line each falls on."""
    return " ".join(entry(event).split())


def test_the_entry_for_an_evaluation_not_kept_names_every_reason_the_log_gives_it() -> None:
    """`eval.unrecorded`'s `reason` is the store's wait that ran out (`StoreWait`) or what cut
    the run (`CutReason`): an operator who reads one in the log finds it in this entry."""
    unrecorded = said("eval.unrecorded")
    reasons = [*get_args(StoreWait), *get_args(CutReason)]
    assert [reason for reason in reasons if f"`{reason}`" not in unrecorded] == []
    assert "its model calls are in the usage ledger" in unrecorded


def test_the_entry_for_a_job_that_waits_holds_only_what_is_true_of_it() -> None:
    waiting = said("eval.waiting")
    others = [reason for reason in get_args(CutReason) if reason != "rate_limited"]
    assert [reason for reason in others if f"`{reason}`" in waiting] == []
    assert "Nothing of" not in waiting and "it keeps what it decided" in waiting
    assert "`JobWaiting`" in waiting and "beside the job's progress" in waiting


def test_no_line_of_the_two_entries_is_left_unwrapped() -> None:
    for event in ("eval.unrecorded", "eval.waiting"):
        assert max(len(line) for line in entry(event).splitlines()) <= 100, event
