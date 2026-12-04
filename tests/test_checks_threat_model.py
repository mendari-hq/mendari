# SPDX-License-Identifier: Apache-2.0
"""The threat model of the checks that measure the tests (wave E0: `scripts/check_coverage.py`,
`scripts/check_mutants.py`, the Postgres the suite runs on), stated in the same words wherever
they are described. A check that reads every way a file could be written to get around it never
converges: each such reading invites the next. So each check holds its property where it
matters, for honest changes, and a change written on purpose to get around one is for its
reviewer (the twelfth fix round)."""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
THREAT_MODEL = (
    "**The checks' threat model.** The checks are for honest contributors, who make mistakes, and "
    "CI's clean checkout of a change is the authority: what a check finds there is its verdict. "
    "An honest change that gets a wrong verdict is a defect of the check, and is fixed. A change "
    "written on purpose to get around a check is a matter for code review, not for the check."
)
STATED_IN = (
    "scripts/check_coverage.py",
    "scripts/check_mutants.py",
    "tests/test_supply_chain.py",
    "tests/baselines/README.md",
    "CONTRIBUTING.md",
)


def test_the_checks_threat_model_is_stated_in_the_same_words_where_they_are_described() -> None:
    """Each record that describes the checks states the threat model in these words, however its
    lines are wrapped."""
    for name in STATED_IN:
        words = " ".join((ROOT / name).read_text(encoding="utf-8").split())
        assert THREAT_MODEL in words, name
