# SPDX-License-Identifier: Apache-2.0
"""The admission experiment must fail visibly even when aggregate counts look good."""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import replace

import pytest

from tests.support import load_job
from tests.support.admission_trial import MS, SECOND, Offer, Policy, replay
from tests.support.admission_trial_cases import (
    BUSY,
    CAPACITY,
    SPARSE,
    Case,
    Phase,
    cases,
    mixed,
    third,
)
from tests.support.admission_trial_report import compare, main, score


def test_the_reference_offer_is_independent_of_caps_and_keyed_per_client() -> None:
    cases_by_name = cases()
    assert CAPACITY == 195.57
    assert BUSY == 2 * CAPACITY * 16 / 28 and SPARSE == CAPACITY / 10
    orgs = cases_by_name["orgs"]
    assert [p.name for p in orgs.phases] == list(load_job.PHASES)
    for case in (orgs, cases_by_name["overload"]):
        assert case.offers[0].at == -3 * SECOND
        for phase in case.phases:
            assert phase.end - phase.start == (15 if case == orgs else 60) * SECOND
            attempts = [o for o in case.offers if phase.start <= o.at < phase.end]
            expected = {"B": SPARSE}
            if phase.name == "strangers":
                expected["strangers"] = BUSY
            elif phase.name in ("beside", "stopped"):
                expected["A"] = BUSY
            elif phase.name == "overload":
                expected = {"A": 2 * CAPACITY}
            assert {o.org for o in attempts} == expected.keys()
            for org, rate in expected.items():
                keyed = Counter(o.keyed for o in attempts if o.org == org)
                # The driver shifts each client's nonzero segment independently.
                # At overload one last warm-up call lands 6.596 ms inside the window.
                discrepancy = abs(sum(keyed.values()) - rate * (phase.end - phase.start) / SECOND)
                assert discrepancy < load_job.client_processes(rate)
                assert abs(keyed[True] - keyed[False]) <= load_job.client_processes(rate)
    assert cases_by_name["orgs-12"].offers == orgs.offers
    assert cases_by_name["overload-12"].offers == cases_by_name["overload"].offers
    assert cases_by_name["overload-2"].offers == cases_by_name["overload"].offers


def test_a_replay_cannot_drop_duplicate_reorder_or_rekey_an_offer() -> None:
    case = mixed()
    control = replay(case.offers)
    rows = control.results
    changed = replace(rows[0], offer=replace(rows[0].offer, keyed=not rows[0].offer.keyed))
    for wrong in (rows[1:], (rows[0], *rows), (rows[1], rows[0], *rows[2:]), (changed, *rows[1:])):
        with pytest.raises(ValueError, match="offer"):
            score(case, replace(control, results=wrong), control)


def test_progress_first_arrival_refusal_streak_and_no_hidden_retries() -> None:
    case = third()
    control = replay(case.offers)
    report = score(case, replay(case.offers, Policy(burst=1, pressure="occupancy")), control)
    mixed_phase = report["phases"]["mixed"]
    assert mixed_phase["progress"] == 2 and mixed_phase["useful"] == 400
    c = mixed_phase["tenants"]["C"]
    assert c["useful"] == 0 and c["longest_refusal_run"] == 10
    assert c["first_reason"] == "slots" and c["first_useful_us"] is None
    assert c["p99_us"] == "infinite" and c["offered"] == 10
    assert c["attempts_per_useful"] is None and c["retryable"] == 10
    assert c["by_key"]["keyed"]["reasons"] == {"slots": 5}
    assert c["by_key"]["unkeyed"]["reasons"] == {"slots": 5}
    assert "mixed C made no progress" in report["failures"]
    assert "mixed C first refused" in report["failures"]


def test_replay_and_denied_lookups_never_count_as_useful_work() -> None:
    a = Offer(0, "A", MS, keyed=True, credential="a")
    offers = (
        a,
        replace(a, outcome="replay"),
        replace(a, outcome="auth"),
        replace(a, outcome="limit"),
        replace(a, outcome="cancel"),
    )
    trial = replay(offers)
    report = score(Case("outcomes", offers, (Phase("mixed", 0, SECOND),)), trial, trial)
    assert report["phases"]["mixed"]["useful"] == 1
    assert report["phases"]["mixed"]["tenants"]["A"]["reasons"] == {
        "served": 1,
        "replay": 1,
        "auth": 1,
        "limit": 1,
        "cancel": 1,
    }


@pytest.mark.parametrize(("beside_us", "fails"), [(48_000, False), (48_100, True)])
def test_isolation_is_required_in_the_experiment_even_when_only_reported_in_load_job(
    beside_us: int, fails: bool
) -> None:
    offers = (Offer(0, "B", 40 * MS), Offer(SECOND, "B", beside_us))
    phases = (Phase("alone", 0, SECOND, ("B",)), Phase("beside", SECOND, 2 * SECOND, ("B",)))
    trial = replay(offers)
    report = score(Case("ratio", offers, phases), trial, trial)
    assert ("beside B over 120% of alone p99" in report["failures"]) is fails


def test_one_refusal_out_of_293_and_a_slow_first_arrival_cannot_hide_in_p99() -> None:
    calls = tuple(Offer(i * SECOND, "B", 40 * MS) for i in range(294))
    phases = (Phase("alone", 0, SECOND, ("B",)), Phase("beside", SECOND, 294 * SECOND, ("B",)))
    for first, why in [
        (replace(calls[1], duration=200 * MS), "beside B first over 120% of alone p99"),
        (replace(calls[1], outcome="limit"), "beside B refused"),
    ]:
        offers = (calls[0], first, *calls[2:])
        trial = replay(offers)
        found = score(Case("one", offers, phases), trial, trial)
        assert found["phases"]["beside"]["tenants"]["B"]["p99_us"] == 40 * MS
        assert why in found["failures"]


def test_compare_against_smaller_shares_and_the_nearest_useful_throughput() -> None:
    result = compare(mixed())
    assert result["runs"]["cap-4"]["phases"]["mixed"]["useful"] == 160 + 118
    both = result["runs"]["both-1"]
    assert "mixed A below 50% of control" in both["failures"]
    assert both["nearest_cap"]["share"] == 4 and both["nearest_cap"]["delta"] == 17
    pressure = result["runs"]["pressure-1"]
    assert pressure["nearest_cap"]["share"] == 13 and pressure["nearest_cap"]["delta"] == -2
    assert pressure["phases"]["mixed"]["tenants"]["B"]["gained"] == 0
    assert pressure["costs"][0]["rollbacks"] == 413
    assert pressure["costs"][0]["shortest_pressure_us"] >= 100 * MS
    blocked = result["runs"]["blocked-1"]
    assert blocked["nearest_cap"] == {"share": 14, "useful": {"A": 560, "B": 118}, "delta": 4}
    assert blocked["phases"]["mixed"]["tenants"]["A"]["longest_refusal_run"] == 20


def test_reversal_routing_and_recovery_are_measured_per_worker() -> None:
    matrix = cases()
    for name in ("balanced", "balanced-slow", "slow", "many", "simultaneous", "shifted"):
        assert matrix[name].offers
    policy = Policy(burst=1, pressure="occupancy")
    assert [r.reason for r in replay(matrix["reversed"].offers, policy).results] == [
        r.reason for r in replay(mixed().offers, policy).results
    ]
    separate = matrix["segregated"]
    assert replay(separate.offers, policy).results == replay(separate.offers).results
    recovery = matrix["recovery"]
    trial = replay(recovery.offers, policy)
    found = score(recovery, trial, replay(recovery.offers))
    expiry = found["recovery"][0]
    assert expiry["expires_us"] == expiry["last_peer_us"] + 500 * MS
    assert 40 * SECOND < expiry["expires_us"] < 41 * SECOND
    assert expiry["burst_after_expiry"] == 0
    assert found["phases"]["after"]["tenants"]["A"]["useful"] > 0


@pytest.mark.parametrize("total", [2, 12])
def test_slot_bound_solo_loss_is_scored_before_a_peer_is_known(total: int) -> None:
    case = cases()[f"overload-{total}"]
    control = replay(case.offers, limits=case.limits)
    spare = replay(case.offers, Policy(spare=True), case.limits)
    assert "overload A below 95% of control" in score(case, spare, control)["failures"]


def test_one_slot_does_not_protect_a_second_arrival_or_a_second_worker() -> None:
    matrix = cases()
    arrival = compare(matrix["arrival"], ("spare",))
    current = arrival["runs"]["control"]["phases"]["mixed"]["tenants"]["B"]
    spare = arrival["runs"]["spare"]["phases"]["mixed"]["tenants"]["B"]
    assert current["first_reason"] == "slots" and current["longest_refusal_run"] == 2
    assert spare["first_reason"] == "served" and spare["longest_refusal_run"] == 1
    assert spare["gained"] == 1 and spare["retryable"] == 1
    expiry = compare(matrix["recovery-split"], ("pressure-1",))["runs"]["pressure-1"]["recovery"]
    assert expiry[0]["last_peer_us"] != expiry[1]["last_peer_us"]
    assert all(
        e["burst_after_expiry"] == 0 and e["next_start_us"] >= e["expires_us"]
        for e in expiry.values()
    )


def test_identical_total_can_hide_many_starved_tenants() -> None:
    matrix = cases()
    for case, progress, streak in (("simultaneous", 28, 8), ("many", 64, 4)):
        report = compare(matrix[case], ("pressure-1",))["runs"]["pressure-1"]
        phase = report["phases"]["mixed"]
        assert phase["useful"] == 224 and phase["progress"] == progress
        assert max(t["longest_refusal_run"] for t in phase["tenants"].values()) == streak
        assert len(report["failures"]) == 64 - progress


def test_simpler_caps_trade_off_the_third_caller_against_a_slow_peer() -> None:
    matrix = cases()
    slow = compare(matrix["slow"], ("pressure-1", "blocked-1"))
    pressure = slow["runs"]["pressure-1"]
    assert pressure["phases"]["mixed"]["tenants"]["B"]["gained"] == 16
    assert pressure["phases"]["mixed"]["tenants"]["A"]["useful"] == 187
    assert "mixed A below 50% of control" in pressure["failures"]
    assert slow["most_useful_passing_cap"] == 14
    assert slow["cap_totals"][14] == {"A": 560, "B": 118}
    assert slow["cap_totals"][13]["B"] == 110
    blocked = slow["runs"]["blocked-1"]
    assert blocked["phases"]["mixed"]["tenants"]["B"]["retryable"] == 15
    assert blocked["phases"]["mixed"]["tenants"]["A"]["useful"] == 550
    assert "mixed B refused" in blocked["failures"]
    third_caller = compare(matrix["third"], ("pressure-1",))
    assert third_caller["most_useful_passing_cap"] == 13
    assert third_caller["cap_totals"][13] == {"A": 186, "B": 186, "C": 10}
    assert third_caller["cap_totals"][14]["C"] == 0


def test_sustained_occupancy_alone_can_still_shed_balanced_offers() -> None:
    found = compare(cases()["balanced"], ("pressure-1",))
    pressure = found["runs"]["pressure-1"]
    assert found["runs"]["control"]["phases"]["mixed"]["useful"] == 2684
    assert pressure["phases"]["mixed"]["useful"] == 2254
    assert pressure["new_failures"] == ["mixed A refused", "mixed B refused"]
    assert pressure["phases"]["mixed"]["useful_delta"] == -430


def test_require_actual_ordinary_refusals_to_protect_balanced_work() -> None:
    matrix = cases()
    for name in ("alternating", "balanced"):
        case = matrix[name]
        for h in (1, 2):
            trial = replay(case.offers, Policy(burst=h, pressure="denials"))
            assert all(r.reason == "served" for r in trial.results)
    found = compare(mixed(), ("blocked-1",))["runs"]["blocked-1"]
    assert found["costs"][0]["rollbacks"] > 0
    assert found["costs"][0]["shortest_denials_us"] >= 100 * MS


@pytest.mark.parametrize(("delay", "fails"), [(290_000, False), (290_001, True)])
def test_stopped_traffic_keeps_the_additive_floor_and_requires_progress_in_the_interval(
    delay: int, fails: bool
) -> None:
    phases = tuple(
        Phase(p, i * SECOND, (i + 1) * SECOND, ("B",))
        for i, p in enumerate(("alone", "beside", "stopped"))
    )
    offers = (
        Offer(0, "B", 40 * MS),
        Offer(SECOND, "B", 40 * MS),
        Offer(2 * SECOND, "B", delay),
        Offer(2 * SECOND, "A", SECOND),
    )
    run = replay(offers)
    report = score(Case("stopped", offers, phases), run, run)
    assert ("stopped B above the stopped allowance" in report["failures"]) is fails
    assert "stopped A no completion during interval" in report["failures"]


@pytest.mark.parametrize("org", ["A", "B"])
def test_empty_expected_stream_is_a_harness_error(org: str) -> None:
    case = mixed()
    empty = replace(case, offers=tuple(o for o in case.offers if o.org != org))
    with pytest.raises(ValueError, match="empty expected"):
        compare(empty)


def test_reports_are_replayable_and_a_subset_cannot_omit_the_control(
    capsys: pytest.CaptureFixture[str],
) -> None:
    args = ["--case", "alternating", "--policy", "both-1", "--json"]
    main(args)
    first = capsys.readouterr().out
    main(args)
    assert first == capsys.readouterr().out
    found = json.loads(first)
    assert found["synthetic"] and set(found["runs"]) == {"control", "both-1"}
    assert found["runs"]["both-1"]["failures"]
    assert "cpu_ns_per_offer" not in found
