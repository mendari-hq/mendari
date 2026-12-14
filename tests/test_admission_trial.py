# SPDX-License-Identifier: Apache-2.0
"""Counterexamples from the independent E3 review. No server or database."""

from __future__ import annotations

from collections import Counter
from dataclasses import replace

import pytest

from tests.support.admission_trial import MS, Limits, Offer, Outcome, Policy, replay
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


def test_spare_alone_counts_equal_pending_reservations_and_only_shared_slots() -> None:
    # A known credential can reserve before sign-in, with or without an idempotency key.
    warm = Offer(0, "A", 1, credential="key-a")
    pending = replace(warm, at=1, lookup=100, duration=10)
    offers = (
        (warm,)
        + (pending,) * 27
        + (
            pending,
            replace(pending, keyed=True),
            Offer(1, "B", 100),
            Offer(1, "C", 100),
        )
        + (Offer(1, "D", 100, kind="cds"),) * 5
    )
    trial = replay(offers, Policy(spare=True))
    assert trial.costs[0].provisional_peak == 27
    assert trial.costs[0].history_peak == 0
    assert [(r.stage, r.reason) for r in trial.results[28:32]] == [
        ("reserve", "org_spare"),
        ("reserve", "org_spare"),
        ("take", "served"),
        ("take", "slots"),
    ]
    assert [r.reason for r in trial.results[-5:]] == ["served"] * 4 + ["slots"]
    # Once B is authenticated, A's hard share applies even to earlier reservations.
    assert Counter(r.reason for r in trial.results[1:28]) == {"served": 16, "org_share": 11}
    known = replay(offers, Policy(spare=True), Limits(several=True))
    assert known.results[17].reason == "org_share"
    assert replay(offers, Policy(burst=1)).results[30].reason == "slots"


@pytest.mark.parametrize("index", [0, 2])
@pytest.mark.parametrize("outcome", ["cancel", "auth", "replay", "limit"])
def test_cancelling_one_of_three_identical_grants_leaves_room_for_one(
    index: int, outcome: Outcome
) -> None:
    warm = Offer(0, "A", 1, credential="a")
    held = replace(warm, at=110 * MS, lookup=10 * MS, duration=100 * MS, keyed=True)
    three = [held] * 3
    three[index] = replace(held, outcome=outcome, lookup=MS)
    again = replace(held, at=112 * MS, lookup=0)
    trial = replay((warm, Offer(1, "B", 1), *three, again, again), Policy(burst=1))
    assert trial.results[2 + index].reason == outcome
    assert [r.reason for r in trial.results[-2:]] == ["served", "org_burst"]
    assert sum(r.reason == "served" for r in trial.results) == 5


def test_matching_hint_keeps_grant_and_changed_hint_rechecks_the_actual_org() -> None:
    a = Offer(0, "A", 100 * MS, credential="a")
    wrong = Offer(2, "A", 100 * MS, credential="b")
    trial = replay(
        (a, a, a, replace(a, lookup=10), Offer(1, "B", 1, credential="b"), wrong), Policy(burst=1)
    )
    assert [(r.stage, r.reason) for r in trial.results[3:]] == [
        ("claim", "served"),
        ("take", "served"),
        ("claim", "org_burst"),
    ]


def test_take_can_fill_a_share_while_a_reservation_waits_then_claim_rechecks_it() -> None:
    warm = Offer(0, "A", 1, credential="a")
    offers = (warm, replace(warm, at=1, lookup=1), Offer(1, "A", 10))
    for policy in (Policy(), Policy(spare=True, burst=1)):
        trial = replay(offers, policy, Limits(several=True, per_org=1))
        assert [(r.stage, r.reason) for r in trial.results[1:]] == [
            ("claim", "org_share"),
            ("take", "served"),
        ]


def test_peer_age_is_since_confirmation_and_recent_age_is_since_grant() -> None:
    a = Offer(0, "A", 1000 * MS, credential="a")
    b = Offer(0, "B", 1, credential="b")
    # The slowest confirmation finishes last. It must not bump a newer grant.
    early = replace(a, at=1, lookup=110 * MS)
    three = tuple(replace(a, at=t * MS) for t in (20, 30, 40))
    for when, expected in [(120 * MS - 1, "org_burst"), (120 * MS, "served")]:
        trial = replay(
            (a, early, *three, replace(b, at=50 * MS), replace(a, at=when)), Policy(burst=1)
        )
        assert trial.results[-1].reason == expected
    for when, expected in [(510 * MS - 1, "org_burst"), (510 * MS, "served")]:
        group = (replace(a, at=450 * MS),) * 3
        trial = replay((replace(b, lookup=10 * MS), *group, replace(a, at=when)), Policy(burst=1))
        assert trial.results[-1].reason == expected


def test_kept_hooks_never_set_peer_history_but_overflow_is_shared() -> None:
    hook = Offer(0, "B", 100 * MS, kind="cds")
    calls = (Offer(1, "A", 1),) * 4
    assert replay((hook,) * 4 + calls, Policy(burst=1)).results[-1].reason == "served"
    assert replay((hook,) * 5 + calls, Policy(burst=1)).results[-1].reason == "org_burst"


@pytest.mark.parametrize(
    "limits",
    [Limits(1, 1), Limits(0, None), Limits(0, 2), Limits(32, None), Limits(multi_tenant=False)],
)
def test_ineligible_modes_preserve_every_outcome(limits: Limits) -> None:
    offers = mixed().offers
    control = replay(offers, Policy(), limits)
    assert replay(offers, Policy(spare=True, burst=1), limits) == control
    assert replay(offers, Policy(spare=True, burst=2, pressure="denials"), limits) == control


@pytest.mark.parametrize("threshold", [1, 2])
def test_pressure_check_removes_false_positives_but_does_not_rescue_c(threshold: int) -> None:
    for spare in (False, True):
        policy = Policy(spare=spare, burst=threshold, pressure="occupancy")
        assert all(r.reason == "served" for r in replay(alternating().offers, policy).results)
        slow = replay(third().offers, policy)
        assert [r.reason for r in slow.results if r.offer.org == "C"] == ["slots"] * 10
        sustained = replay(mixed().offers, policy)
        assert (
            177 < sum(r.reason == "served" and r.offer.org == "A" for r in sustained.results) < 640
        )
        assert all(r.reason == "served" for r in sustained.results if r.offer.org == "B")
        assert sustained.costs[0].pressure_episodes > 1
        shortest = sustained.costs[0].shortest_pressure_us
        assert shortest is not None and shortest >= 100 * MS


def test_pressure_must_be_continuous_confirmed_shared_work_on_this_worker() -> None:
    policy = Policy(burst=1, pressure="occupancy")
    b = Offer(0, "B", 300 * MS, credential="b")
    a = Offer(50 * MS, "A", 100 * MS)
    group = (a,) * 3
    offers: tuple[Offer, ...]
    for when, expected in [(100 * MS - 1, "served"), (100 * MS, "org_burst")]:
        offers = (b,) * 8 + group + (replace(a, at=when),)
        assert replay(offers, policy).results[-1].reason == expected
    for background in (
        (b,) * 7 + (replace(b, duration=40 * MS),),  # the eighth ends, the clock resets
        (b,) * 7 + (replace(b, kind="cds"),),  # kept slot
        (b,) * 7 + (replace(b, worker=1),),
        (replace(b, duration=1),) + (replace(b, at=1, lookup=200 * MS),) * 8,
    ):
        offers = background + group + (replace(a, at=101 * MS),)
        assert replay(offers, policy).results[-1].reason == "served"


def test_burst_history_is_bounded_and_never_evicts_an_active_grant() -> None:
    a = Offer(0, "A", 200 * MS)
    churn = tuple(Offer(i, str(i), 1) for i in range(1, 70))
    trial = replay((a, a, a, *churn, replace(a, at=70)), Policy(burst=1), Limits(per_org=3))
    assert trial.costs[0].history_peak == 56
    assert trial.costs[0].evictions == 14
    assert trial.results[-1].reason == "org_share"


def test_peer_expiry_does_not_relax_the_sticky_hard_share() -> None:
    offers = (Offer(0, "B", 1),) + (Offer(500 * MS, "A", 1),) * 17
    trial = replay(offers, Policy(spare=True, burst=1))
    assert [r.reason for r in trial.results] == ["served"] * 17 + ["org_share"]


def test_keying_neither_seeds_a_hint_nor_changes_an_admission_decision() -> None:
    incoming = mixed().offers
    for policy in (Policy(), Policy(spare=True, burst=1), Policy(burst=2, pressure="occupancy")):
        control = replay(incoming, policy)
        for keyed in (True, False):
            fixed = tuple(replace(o, keyed=keyed) for o in incoming)
            changed = replay(fixed, policy)
            assert [(r.stage, r.reason) for r in changed.results] == [
                (r.stage, r.reason) for r in control.results
            ]
            assert changed.costs == control.costs


def test_an_unconfirmed_peer_cannot_suppress_work_and_a_replay_can_meet_early_shedding() -> None:
    b = Offer(0, "B", 1, credential="b")
    a = Offer(120 * MS, "A", 200 * MS, credential="a")
    for outcome in ("auth", "limit", "cancel", "replay"):
        # The original B grant is outside the peer window. Its replacement never starts.
        late = replace(a, at=600 * MS)
        peer = replace(b, at=590 * MS, keyed=True, outcome=outcome)
        trial = replay((b, peer, late, late, late, late), Policy(burst=1))
        assert all(r.reason == "served" for r in trial.results[2:])
    blocked = replace(a, keyed=True, lookup=300 * MS, outcome="replay")
    replayed = replay((b, a, a, a, blocked), Policy(burst=1)).results[-1]
    assert (replayed.reason, replayed.stage, replayed.ended) == ("org_burst", "reserve", a.at)


def test_repeated_hard_refusals_must_span_the_window_for_the_same_caller() -> None:
    # B keeps this worker busy. Only A meets the hard share, then its work ends.
    # A new group must fit unless A really met the limit for an entire window.
    policy = Policy(burst=1, pressure="denials")
    a = Offer(0, "A", 150 * MS, credential="a")
    occupied = (Offer(0, "B", 500 * MS),) * 8 + (a,) * 8
    for times, when, org, expected in [
        ((1, 50, 101), 160, "A", "org_burst"),
        ((1, 50, 101), 160, "C", "served"),
        ((1, 50, 100), 160, "A", "served"),  # only 99 ms of refusals
        ((1, 101), 160, "A", "served"),  # the first refusal expired
        ((1, 50, 101), 201, "A", "served"),  # no refusal in the last 100 ms
    ]:
        denied = tuple(replace(a, at=t * MS) for t in times)
        trial = replay(
            occupied + denied + (Offer(when * MS, org, 100 * MS),) * 4,
            policy,
            Limits(per_org=8, several=True),
        )
        assert all(r.reason == "org_share" for r in trial.results[16:-4])
        assert trial.results[-1].reason == expected


def test_a_burst_refusal_cannot_extend_its_own_pressure_evidence() -> None:
    b = Offer(0, "B", 500 * MS)
    a = Offer(0, "A", 150 * MS)
    denied = tuple(replace(a, at=t * MS) for t in (1, 50, 101))
    group = (replace(a, at=160 * MS),) * 4 + (replace(a, at=201 * MS),)
    trial = replay(
        (b,) * 8 + (a,) * 8 + denied + group,
        Policy(burst=1, pressure="denials"),
        Limits(per_org=8, several=True),
    )
    assert [r.reason for r in trial.results[-2:]] == ["org_burst", "served"]
