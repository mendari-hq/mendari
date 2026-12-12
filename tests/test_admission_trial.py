# SPDX-License-Identifier: Apache-2.0
"""Counterexamples from the independent E3 review. No server or database."""

from __future__ import annotations

from collections import Counter

import pytest

from tests.support.admission_trial import MS, Limits, Policy, replay
from tests.support.admission_trial_cases import alternating, mixed, third


@pytest.mark.parametrize("threshold", [1, 2])
def test_recent_peer_is_not_pressure(threshold: int) -> None:
    offers = alternating().offers
    assert [(o.org, o.at // MS) for o in offers[:8]] == [
        ("A", 0),
        ("A", 5),
        ("A", 10),
        ("A", 15),
        ("B", 102),
        ("B", 107),
        ("B", 112),
        ("B", 117),
    ]
    assert all(o.duration == 40 * MS for o in offers)
    for policy in (Policy(), Policy(spare=True)):
        assert {r.reason for r in replay(offers, policy).results} == {"served"}

    # The proposal rejects the fourth arrival of every group after the first.
    # No cross-organization overlap, and 25 of 28 shared slots lie idle each time.
    for spare in (False, True):
        proposed = replay(offers, Policy(spare=spare, burst=threshold))
        shed = [r for r in proposed.results if r.reason != "served"]
        assert [r.offer for r in shed] == list(offers[7::4])
        assert {(r.reason, r.occupied) for r in shed} == {("org_burst", 3)}


@pytest.mark.parametrize(
    "policy", [Policy(), Policy(spare=True, burst=1), Policy(spare=True, burst=2)]
)
def test_two_slow_organizations_can_exclude_a_third_forever_in_this_trace(policy: Policy) -> None:
    offers = third().offers
    assert [o.at for o in offers if o.org == "A"] == list(range(0, 10_200 * MS, 51 * MS))
    assert [o.at for o in offers if o.org == "B"] == list(range(MS, 10_200 * MS, 51 * MS))
    assert [o.at for o in offers if o.org == "C"] == list(range(665 * MS, 10_200 * MS, 1020 * MS))
    trial = replay(offers, policy)
    assert Counter((r.offer.org, r.reason) for r in trial.results) == {
        ("A", "served"): 200,
        ("B", "served"): 200,
        ("C", "slots"): 10,
    }
    assert all(r.occupied == 28 for r in trial.results if r.offer.org == "C")
    # Changing C's arrival phase, at the same offer rate, exposes the alignment.
    assert any(
        r.offer.org == "C" and r.reason == "served"
        for r in replay(third(shift_ms=36).offers, policy).results
    )


def test_tighter_burst_thresholds_can_buy_nothing_but_more_refusals() -> None:
    offers = mixed().offers
    assert Counter(o.org for o in offers) == {"A": 1342, "B": 118}
    for policy, limits, expected in (
        (Policy(), Limits(), 640),
        (Policy(spare=True, burst=1), Limits(), 177),
        (Policy(spare=True, burst=2), Limits(), 177),
        (Policy(), Limits(per_org=4), 160),
        (Policy(), Limits(per_org=8), 320),
    ):
        trial = replay(offers, policy, limits)
        assert tuple(r.offer for r in trial.results) == offers
        assert Counter(r.offer.org for r in trial.results if r.reason == "served") == {
            "A": expected,
            "B": 118,
        }
