# SPDX-License-Identifier: Apache-2.0
"""Virtual time and small synthetic populations. These checks measure no service."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import replace
from fractions import Fraction
from typing import Any

import pytest

from tests.support.e7_soak import Minute, Observation, Offer, Plan, Sample, Scorer

MS = 1_000_000
MIB = 1 << 20
SMALL = Fraction(5, 9)  # 20 requests per ordinary virtual minute
THOUSAND = Fraction(50, 9)  # 1,000 in five minutes
REPORT = dict[str, Any]


def observed(o: Offer, latency: int = 10 * MS) -> Observation:
    return Observation(
        o.minute, o.slot, o.due_ns, o.operation, o.owner, o.due_ns, o.due_ns + latency, 200, True
    )


def sampled(m: Minute, rss: tuple[int, ...] = (100 * MIB,)) -> Sample:
    return Sample(
        minute=m.index,
        at_ns=m.end_ns,
        engine_events=10_000 + 1000 * m.index,
        registry_events=10_000 + 100 * m.index,
        jobs=m.jobs,
        fault=m.fault,
        rss_bytes=rss,
        peak_bytes=rss,
        backlog=2,
        leaked_connections=0,
        abandoned_leases=0,
        fault_pending=0 if m.mode == "recovery" else None,
    )


def control(
    plan: Plan,
    change: Callable[[Observation], Observation] = lambda o: o,
    health: Callable[[Sample], Sample] = lambda s: s,
    **options: Any,
) -> REPORT:
    score = Scorer(plan, **options)
    for i in range(plan.total_minutes):
        for offer in plan.offers(i):
            score.observe(change(observed(offer)))
        score.close_minute(health(sampled(plan.minute(i))))
    return score.finish()


def refused(o: Observation, ns: int = 100 * MS) -> Observation:
    return replace(o, status=503, useful=False, retry_after=True, end_ns=o.due_ns + ns)


def test_minute_and_window_ledgers_accept_out_of_order_completions() -> None:
    plan = Plan(SMALL, start_ns=2**56 + 77, control_minutes=10)
    score = Scorer(plan)
    for i in range(0, 10, 2):
        for j in (i + 1, i):
            for o in reversed(list(plan.offers(j))):
                score.observe(observed(o))
        for j in (i, i + 1):
            score.close_minute(sampled(plan.minute(j)))
    report = score.finish()
    assert report["checks_ok"] and not report["failures"]
    assert report["evidence"] == "synthetic-control"
    assert report["qualified"] is report["observed_soak"] is False
    assert report["totals"]["work"]["scheduled"] == report["totals"]["work"]["useful"] == 200
    assert [m["cells"]["work"]["useful"] for m in report["minutes"]] == [20] * 10
    assert [w["first"] for w in report["windows"]] == [0, 5]
    for w in report["windows"]:
        cells = w["modes"]["steady"]
        assert cells["work"]["scheduled"] == cells["work"]["observed"] == 100
        assert cells["hot"]["scheduled"] == 80
        assert cells["sparse"]["scheduled"] == 5
        assert cells["decision"]["scheduled"] == 60
        assert cells["queue"]["scheduled"] == 15
        assert not w["failures"]
    assert report["rss"][0]["trend"] == "insufficient"
    assert json.loads(json.dumps(report, allow_nan=False)) == report
    with pytest.raises(ValueError):
        score.observe(observed(next(plan.offers(0))))
    with pytest.raises(ValueError):
        score.close_minute(None)


def test_schedule_omissions_duplicates_misroutes_and_invalid_clocks_never_cancel() -> None:
    plan = Plan(SMALL, control_minutes=5)
    score = Scorer(plan)
    a, b, c, d, e, f, g, h, k, *_ = map(observed, plan.offers(0))
    for row in (
        a,
        replace(a, end_ns=a.end_ns + 1),  # a twice, b absent
        replace(c, owner=63),
        replace(d, operation="private-string"),
        replace(e, due_ns=e.due_ns + 1),
        replace(f, sent_ns=f.due_ns - 1),
        replace(g, end_ns=g.due_ns - 1),
        replace(h, slot=100),
        replace(k, sent_ns=k.due_ns + 51 * MS, end_ns=k.due_ns + 52 * MS),
    ):
        score.observe(row)
    score.close_minute(sampled(plan.minute(0)))
    score.observe(b)  # a sealed minute cannot be rewritten
    score.observe(observed(next(plan.offers(4))))  # outside the bounded reorder interval
    report = score.finish()
    assert not report["checks_ok"]
    assert set(report["failures"]) >= {
        "missing",
        "duplicate",
        "misrouted",
        "schedule",
        "early",
        "clock",
        "unexpected",
        "lag",
        "sealed",
        "ahead",
        "missing_sample",
    }
    cell = report["minutes"][0]["cells"]["work"]
    assert (cell["observed"], cell["missing"], cell["duplicate"], cell["late"]) == (7, 13, 1, 1)
    assert cell["misrouted"] == 2 and cell["useful"] == 2
    assert report["totals"]["work"]["missing"] == 93
    raw = json.dumps(report, allow_nan=False)
    assert "private-string" not in raw and "sent_ns" not in raw and "due_ns" not in raw


@pytest.mark.parametrize(
    ("field", "value", "failure"),
    [
        ("slot", True, "unexpected"),
        ("minute", 0.0, "unexpected"),
        ("sent_ns", True, "clock"),
        ("end_ns", float("nan"), "clock"),
        ("useful", 1, "outcome"),
        ("status", 200.0, "outcome"),
        ("retry_after", "untrusted", "outcome"),
        ("owner", False, "misrouted"),
        ("useful", False, "unverified"),
        ("status", 500, "outcome"),
    ],
)
def test_untrusted_observations_fail_closed(field: str, value: Any, failure: str) -> None:
    result = control(
        Plan(SMALL, control_minutes=5),
        lambda o: replace(o, **{field: value}) if (o.minute, o.slot) == (0, 0) else o,
    )
    assert failure in result["failures"]
    assert result["totals"]["work"]["useful"] == 99
    assert "untrusted" not in json.dumps(result, allow_nan=False)


def test_reference_is_independent_of_the_emitter(monkeypatch: pytest.MonkeyPatch) -> None:
    plan = Plan(SMALL, control_minutes=5)
    offers = Plan.offers
    monkeypatch.setattr(Plan, "offers", lambda self, i: iter(()))
    score = Scorer(plan)
    for i in range(5):
        for o in offers(plan, i):
            if o.slot != 0:
                score.observe(observed(o))
        score.close_minute(sampled(plan.minute(i)))
    report = score.finish()
    assert "missing" in report["failures"]
    assert report["totals"]["work"]["missing"] == 5


def test_complete_early_prefix_cannot_pass_for_a_full_run_or_change_the_denominator() -> None:
    plan = Plan(10_000, hours=24)
    report = Scorer(plan).finish()  # arithmetic only, no offers generated or observed
    due = 10_000 * (15 * 36 + 24 * (59 * 36 + 120))
    assert report["totals"]["work"]["missing"] == due
    assert report["modes"]["warmup"]["work"]["scheduled"] == 15 * 36 * 10_000
    assert report["modes"]["burst"]["live"]["missing"] == 24 * 300
    assert len(report["minutes"]) == 1455 and len(report["windows"]) == 291
    assert not report["checks_ok"] and report["evidence"] == "schedule-check"
    assert not report["observed_soak"] and not report["qualified"]


def test_one_five_minute_dip_cannot_hide_in_a_longer_average() -> None:
    plan = Plan(THOUSAND, control_minutes=10)
    targets = [o.slot for o in plan.offers(0) if o.owner == 0 and o.operation == "decision"]
    for n in (1, 2):

        def change(o: Observation, n: int = n) -> Observation:
            return refused(o) if o.minute == 0 and o.slot in targets[:n] else o

        result = control(plan, change)
        assert result["totals"]["work"]["useful"] == 2000 - n
        assert result["checks_ok"] == (n == 1)
        assert ("steady_success" in result["windows"][0]["failures"]) == (n == 2)
        assert not result["windows"][1]["failures"]


@pytest.mark.parametrize(("op", "bound", "count"), [("decision", 750, 6), ("queue", 500, 1)])
def test_nearest_rank_from_scheduled_arrival_includes_client_delay(
    op: str, bound: int, count: int
) -> None:
    plan = Plan(THOUSAND, control_minutes=5)
    for over in (count, count + 1):
        affected = 0

        def change(o: Observation, over: int = over) -> Observation:
            nonlocal affected
            if o.operation != op:
                return o
            affected += 1
            return replace(
                o, sent_ns=o.due_ns + 50 * MS, end_ns=o.due_ns + bound * MS + int(affected <= over)
            )

        result = control(plan, change)
        assert (f"{op}_p99" in result["failures"]) == (over > count)
        assert result["checks_ok"] == (over == count)


def test_sparse_refusals_deadlines_and_spills_are_separate() -> None:
    plan = Plan(THOUSAND, control_minutes=5)
    sparse = next(o for o in plan.offers(0) if o.owner == 2)

    def change(o: Observation) -> Observation:
        if (o.minute, o.slot) == (0, sparse.slot):
            return refused(o)
        if o.minute == 1 and o.slot == 199:
            return replace(o, sent_ns=plan.minute(1).end_ns, end_ns=plan.minute(1).end_ns + 1)
        if o.minute == 2 and o.slot == 0:
            return replace(o, end_ns=o.due_ns + 1000 * MS + 1)
        return o

    report = control(plan, change, deadline_ns=1000 * MS)
    assert {"sparse_refusal", "spill", "deadline"} <= set(report["failures"])
    assert report["totals"]["sparse"]["refused"] == 1


def test_burst_refusal_contract_per_burst_including_exact_per_thousand_edge() -> None:
    plan = Plan(10, control_minutes=35)
    for n, late_ns, expected in [
        (1000, 250 * MS, None),
        (999, 100 * MS + 1, "slow_refusal"),
        (1000, 250 * MS + 1, "refusal_limit"),
    ]:
        score = Scorer(plan)
        for _ in range(30):
            score.close_minute(None)
        left = n
        for offer in plan.offers(30):
            row = observed(offer)
            if left and offer.slot < 1200 and offer.owner != 2:
                row = refused(row, late_ns if left == n else 100 * MS)
                left -= 1
            score.observe(row)
        assert not left
        score.close_minute(sampled(plan.minute(30)))
        minute = score.finish()["minutes"][30]
        assert minute["cells"]["work"]["refused"] == n
        assert minute["cells"]["work"]["slow_refused"] == 1
        assert minute["cells"]["work"]["useful"] == 1200 - n
        assert minute["failures"] == ([] if expected is None else [expected])


def test_no_useful_hot_work_no_advice_and_probe_edges_fail_separately() -> None:
    plan = Plan(SMALL, control_minutes=35)

    def change(o: Observation) -> Observation:
        if o.minute != 30:
            return o
        if o.operation in ("live", "queue_probe", "hold", "lift"):
            return replace(o, end_ns=o.due_ns + 500 * MS)
        if o.owner == 0:
            return replace(refused(o), retry_after=o.operation == "decision")
        return o

    report = control(plan, change)
    assert {
        "no_hot_decision",
        "retry_advice",
        "live_p99",
        "queue_probe_p99",
        "hold_p99",
        "lift_p99",
    } <= set(report["failures"])
    assert report["modes"]["burst"]["work"]["useful"] > 0
    assert not report["minutes"][31]["failures"]


def test_maintenance_fault_and_recovery_have_their_own_witnesses() -> None:
    plan = Plan(SMALL, control_minutes=25)

    def change(s: Sample) -> Sample:
        if s.minute == 5:
            return replace(s, jobs=())
        if s.minute == 15:
            return replace(s, fault=None, backlog=31)
        if 16 <= s.minute <= 20:
            return replace(s, backlog=3)
        if s.minute == 21:
            return replace(s, leaked_connections=1, abandoned_leases=1)
        return s

    report = control(plan, health=change)
    assert {"jobs", "fault", "recovery", "connections", "leases"} <= set(report["failures"])
    assert report["modes"]["fault"]["work"]["scheduled"] == 20
    assert report["modes"]["recovery"]["work"]["scheduled"] == 100
    assert not report["recovery"][0]["drained"]
    good = control(plan, health=lambda s: replace(s, backlog=9) if 15 <= s.minute < 20 else s)
    assert good["checks_ok"] and good["recovery"][0]["drained"]


@pytest.mark.parametrize(
    ("field", "value", "failure"),
    [
        ("rss_bytes", (), "sample"),
        ("peak_bytes", (0,), "sample"),
        ("peak_bytes", (512 * MIB + 1,), "rss_cap"),
        ("rss_bytes", (100 * MIB + 1,), "sample"),
        ("at_ns", 1, "sample_clock"),
        ("engine_events", False, "sample"),
        ("registry_events", 1, "growth"),
        ("minute", 0, "sample_clock"),
        ("abandoned_leases", -1, "sample"),
        ("jobs", ("untrusted",), "jobs"),
        ("fault", "untrusted", "fault"),
        ("violations", ("lost",), "lost"),
    ],
)
def test_missing_or_inconsistent_sampling(field: str, value: Any, failure: str) -> None:
    result = control(
        Plan(SMALL, control_minutes=5),
        health=lambda s: replace(s, **{field: value}) if s.minute == 1 else s,
    )
    assert failure in result["failures"]
    assert "untrusted" not in json.dumps(result, allow_nan=False)


def test_rss_uses_per_process_steady_medians_not_peak_or_aggregate() -> None:
    plan = Plan(SMALL, control_minutes=70)
    for excess in (0, 1):

        def health(s: Sample, excess: int = excess) -> Sample:
            first = 100 * MIB if s.minute < 35 else 126 * MIB + excess
            if s.minute in (15, 30):
                first = 450 * MIB
            return replace(s, rss_bytes=(first, 400 * MIB), peak_bytes=(500 * MIB, 512 * MIB))

        report = control(plan, health=health, processes=2)
        assert report["rss"][0]["steady_samples"] == 63
        assert report["rss"][0]["trend"] == ("excess" if excess else "within")
        assert report["rss"][1]["trend"] == "within"
        assert report["checks_ok"] == (not excess)
        assert ("rss_growth" in report["failures"]) == bool(excess)


def test_restart_breaks_continuity_and_is_reported_separately() -> None:
    result = control(
        Plan(SMALL, control_minutes=70),
        health=lambda s: (
            replace(s, restarted=(0,), peak_bytes=(300 * MIB,)) if s.minute == 35 else s
        ),
    )
    assert "rss_continuity" in result["failures"]
    assert result["rss"][0]["restart_peak_bytes"] == 300 * MIB
    assert result["rss"][0]["trend"] == "insufficient"


def test_sparse_comparison_distinguishes_stall_and_preserves_open_e3_gap() -> None:
    plan = Plan(SMALL, control_minutes=85)

    def change(o: Observation) -> Observation:
        if o.owner == 2:
            return replace(o, end_ns=o.due_ns + (271 if o.minute == 75 else 20) * MS)
        return o

    result = control(plan, change, alone_p99_ns=10 * MS)
    assert result["isolation"]["beside_over_20_percent"]
    assert result["isolation"]["stalled_over_bound"]
    assert result["isolation"]["qualified"] is False
    assert "stalled" in result["failures"]


def test_independent_denominator_catches_an_issuer_that_understates_the_minute(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    minute = Plan.minute

    def understated(plan: Plan, i: int) -> Minute:
        m = minute(plan, i)
        return replace(m, workload=m.workload - 1) if i == 1 else m

    monkeypatch.setattr(Plan, "minute", understated)
    result = control(Plan(SMALL, control_minutes=5))
    assert {"schedule", "missing"} <= set(result["failures"])
    assert result["totals"]["work"]["scheduled"] == 100
    assert result["totals"]["work"]["missing"] == 1


def test_surplus_slots_are_counted_even_with_every_planned_offer_present() -> None:
    plan = Plan(SMALL, control_minutes=5)
    score = Scorer(plan)
    for i in range(5):
        for o in plan.offers(i):
            score.observe(observed(o))
        if i == 2:
            for slot in (20, 21, -1, True):
                score.observe(replace(observed(next(plan.offers(i))), slot=slot))
        score.close_minute(sampled(plan.minute(i)))
    report = score.finish()
    assert report["failures"] == ["unexpected"]
    assert report["invalid"]["unexpected"] == 4
    assert report["minutes"][2]["unexpected"] == 4
    assert report["totals"]["work"]["useful"] == 100


@pytest.mark.parametrize("pending", [1, None])
def test_same_queue_size_does_not_prove_the_new_backlog_drained(pending: int | None) -> None:
    result = control(
        Plan(SMALL, control_minutes=25),
        health=lambda s: replace(s, fault_pending=pending) if 16 <= s.minute <= 20 else s,
    )
    assert "recovery" in result["failures"]
    assert not result["recovery"][0]["drained"]


def test_recovery_must_be_witnessed_by_the_five_minute_deadline() -> None:
    plan = Plan(SMALL, control_minutes=25)
    for late in (0, 1):

        def health(s: Sample, late: int = late) -> Sample:
            if 16 <= s.minute < 20:
                return replace(s, fault_pending=1)
            if s.minute == 20:
                return replace(s, at_ns=s.at_ns + late)
            return s

        result = control(plan, health=health)
        assert result["checks_ok"] == (not late)
        if not late:
            assert result["recovery"][0]["drain_ns"] == 300 * 10**9


def test_only_the_designated_dropped_reply_can_be_an_expected_transport_loss() -> None:
    plan = Plan(SMALL, control_minutes=140)
    score = Scorer(plan)
    for _ in range(134):
        score.close_minute(None)
    for i in (134, 135, 136):
        seen = 0
        for offer in plan.offers(i):
            row = observed(offer)
            if offer.operation == "decision" and offer.owner == 0:
                seen += 1
                if seen == 1:
                    row = replace(row, status=0, useful=False)
            score.observe(row)
        score.close_minute(sampled(plan.minute(i)))
    minutes = score.finish()["minutes"]
    assert "outcome" in minutes[134]["failures"] and "outcome" in minutes[136]["failures"]
    assert minutes[135]["failures"] == [] and minutes[135]["cells"]["work"]["dropped"] == 1

    def wrong_slot(o: Observation) -> Observation:
        if o.minute == 135 and o.owner == 0 and o.operation == "decision" and o.slot >= 10:
            return replace(o, status=0, useful=False) if o.slot == target else o
        return o

    target = next(
        o.slot
        for o in plan.offers(135)
        if o.owner == 0 and o.operation == "decision" and o.slot >= 10
    )
    assert "outcome" in control(plan, wrong_slot)["minutes"][135]["failures"]


def test_warmup_is_separate_even_when_a_reply_crosses_the_cut() -> None:
    plan = Plan(SMALL, start_ns=2**57 + 41)
    score = Scorer(plan)
    for i in range(16):
        for offer in plan.offers(i):
            latency = 4 * 10**9 if i == 14 and offer.slot == 19 else 10 * MS
            score.observe(observed(offer, latency))
        score.close_minute(sampled(plan.minute(i)))
    result = score.finish()
    assert result["modes"]["warmup"]["work"]["useful"] == 300
    assert result["measured"]["work"]["useful"] == 20
    assert result["minutes"][15]["p99_ns"]["decision"] == 10 * MS
    assert not result["windows"][2]["failures"]


@pytest.mark.parametrize(
    "options",
    [
        {"processes": 0},
        {"processes": True},
        {"processes": 65},
        {"deadline_ns": -1},
        {"deadline_ns": 60 * 10**9 + 1},
        {"alone_p99_ns": 0},
        {"alone_p99_ns": 1.0},
    ],
)
def test_reject_unsupported_observation_bounds(options: REPORT) -> None:
    with pytest.raises(ValueError):
        Scorer(Plan(SMALL), **options)


def test_issuer_cannot_relabel_a_steady_minute_to_skip_the_service_floor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    minute = Plan.minute

    def relabel(plan: Plan, i: int) -> Minute:
        m = minute(plan, i)
        return replace(m, mode="fault", fault="cache_expiry", jobs=()) if i == 2 else m

    monkeypatch.setattr(Plan, "minute", relabel)
    result = control(
        Plan(SMALL, control_minutes=5), lambda o: refused(o) if o.minute == 2 and o.slot == 0 else o
    )
    assert {"schedule", "steady_success", "fault", "jobs"} <= set(result["failures"])
    assert result["minutes"][2]["mode"] == "steady"


def test_one_probe_refusal_fails_even_when_p99_is_fast_and_the_rate_is_met() -> None:
    plan = Plan(SMALL, control_minutes=35)
    score = Scorer(plan)
    for _ in range(30):
        score.close_minute(None)
    m = plan.minute(30)
    for offer in plan.offers(30):
        row = observed(offer)
        score.observe(refused(row) if row.slot == m.workload else row)
    score.observe(replace(observed(next(plan.offers(30))), slot=m.count))
    score.close_minute(sampled(m))
    minute = score.finish()["minutes"][30]
    assert minute["p99_ns"]["live"] == 10 * MS
    assert minute["cells"]["live"]["refused"] == 1
    assert minute["failures"] == ["probe_refusal", "unexpected"]
    with pytest.raises(ValueError, match="finished"):
        score.finish()


def test_no_observations_or_tail_samples_survive_a_minute_seal() -> None:
    import weakref

    class Ephemeral(Observation):
        pass

    plan = Plan(THOUSAND, control_minutes=5)
    score = Scorer(plan)
    for i in range(5):
        for o in plan.offers(i):
            item = Ephemeral(
                o.minute,
                o.slot,
                o.due_ns,
                o.operation,
                o.owner,
                o.due_ns,
                o.due_ns + o.slot,
                200,
                True,
            )
            ref = weakref.ref(item)
            score.observe(item)
            del item
            assert ref() is None
        interval = score._open[i]
        assert len(interval.seen) == 25  # one bit per slot, no status or timing rows
        for key, tail in interval.tails.items():
            assert len(tail) <= interval.cells[key]["scheduled"] // 100 + 1
        score.close_minute(sampled(plan.minute(i)))
        assert not score._open
    assert score.finish()["checks_ok"]
