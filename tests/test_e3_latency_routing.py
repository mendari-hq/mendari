# SPDX-License-Identifier: Apache-2.0
"""Two synthetic worker labels, one test process. No sockets, services, signals or real time."""

from __future__ import annotations

import json
from dataclasses import replace
from typing import Any

import pytest

from tests.support import load_diagnostics as diag
from tests.support import load_job as job

A, B, X = job.ORG_A, job.ORG_B, job.STRANGERS


@pytest.mark.parametrize(
    ("arm", "busy", "sparse"),
    [
        ("balanced", "00110011", "00110011"),
        ("skewed", "00000011", "11111100"),
        ("same-skew", "00000011", "00000011"),
        ("segregated", "00000000", "11111111"),
    ],
)
def test_placement_follows_each_clients_due_pairs(arm: str, busy: str, sparse: str) -> None:
    for org, expected in ((A, busy), (X, busy), (B, sparse)):
        for mirror in (False, True):
            actual = [diag.worker_for(arm, org, i, mirror) for i in range(16)]
            assert actual == [int(w) ^ mirror for w in expected * 2]
    with pytest.raises(ValueError):
        diag.worker_for("unknown", A, 0)


def stream(
    org: str, start: float, end: float, rate: float, clients: int, arm: str, mirror: bool = False
) -> list[job.Answer]:
    """The regular driver's real interleaving. Include offers outside measured intervals."""
    rows = []
    for client in range(clients):
        share = job.interleaved([(start, rate / clients)], client, clients)
        for n, due in enumerate(job.due_times(share, end)):
            worker = diag.worker_for(arm, org, n, mirror)
            rows.append(
                job.Answer(
                    org,
                    due,
                    due,
                    0.012,
                    401 if org == X else 200,
                    decision=None if org == X else f"private-{org}-{client}-{n}",
                    keyed=n % 2 == 0,
                    worker=worker,
                    client=client,
                    ordinal=n,
                    confirmed_worker=worker,
                    confirmed_keyed=n % 2 == 0,
                    mixed=True,
                )
            )
    return sorted(rows, key=lambda a: a.sent)


def audit(rows: list[job.Answer], *, mirror: bool = True) -> tuple[dict[str, Any], list[str]]:
    from tests.support.e3_latency_routing import Plan, Trial, audit_stream

    failures: list[str] = []
    plan = Plan(2.0, 5.2, 200.0, 2)
    result, _ = audit_stream(
        A,
        plan,
        rows,
        {"beside": (2.0, 3.0), "stopped": (4.0, 5.0)},
        Trial("skewed", mirror=mirror),
        failures,
    )
    assert "private-" not in json.dumps(result, allow_nan=False)
    return result, failures


def test_full_plan_is_independent_of_timely_fraction_and_completion_order() -> None:
    rows = stream(A, 2, 5.2, 200, 2, "skewed", True)
    report, failures = audit(rows[::-1])
    assert not failures
    assert report["planned"] == report["confirmed"] == len(rows)
    assert report["outside"]["gap"]["due"] == 200
    assert report["outside"]["drain"]["due"] == 40
    assert report["clients"]["1"]["beside"]["timely"] == 100
    # 199/200 is timely, but a scheduled answer is missing from client 1.
    report, failures = audit(rows[:1] + rows[2:])
    assert report["missing"] == 1 and failures
    assert report["clients"]["1"]["beside"]["timely"] == 99
    # A response sent in the gap/drain counts for completeness too.
    for index in (250, -1):
        report, failures = audit([a for i, a in enumerate(rows) if i != index % len(rows)])
        assert report["missing"] == 1 and failures


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("client", 1),
        ("client", 9),
        ("ordinal", 1),
        ("ordinal", -1),
        ("intended", 2.001),
        ("keyed", False),
        ("worker", 0),
        ("confirmed_worker", 0),
        ("confirmed_worker", None),
        ("confirmed_keyed", False),
        ("confirmed_keyed", None),
        ("mixed", False),
        ("org", B),
    ],
)
def test_even_one_substitution_invalidates_the_plan(field: str, value: Any) -> None:
    rows = stream(A, 2, 5.2, 200, 2, "skewed", True)
    setattr(rows[0], field, value)
    report, failures = audit(rows)
    assert failures and all("harness" in f for f in failures)
    assert report["confirmed"] < report["planned"]


def test_a_duplicate_offer_with_a_different_record_is_still_one_logical_offer() -> None:
    from tests.support.e3_latency_routing import Plan, Trial, audit_stream

    rows = stream(A, 2, 5.2, 200, 2, "skewed", True)
    extra = replace(rows[0], sent=2.001, decision="private-new")
    failures: list[str] = []
    report, unique = audit_stream(
        A,
        Plan(2, 5.2, 200, 2),
        [extra, *rows],
        {"beside": (2, 3)},
        Trial("skewed", mirror=True),
        failures,
    )
    assert failures and report["duplicates"] == 1
    assert id(rows[0]) in unique and id(extra) not in unique


def test_timeliness_and_lag_are_checked_per_client_even_with_perfect_plan() -> None:
    rows = stream(A, 2, 5.2, 200, 2, "skewed", True)
    rows[0].sent += 0.050
    assert not audit(rows)[1]
    rows[0].sent += 0.000001  # 1/100 fails p99 for client 0 but 1/200 passes overall
    report, failures = audit(rows)
    assert report["confirmed"] == report["planned"]
    assert report["clients"]["0"]["beside"]["due_lag_p99_ms"] == pytest.approx(50.001)
    assert any("client 0" in f for f in failures)


def test_confirm_worker_and_key_from_closed_response_codes() -> None:
    from tests.support.e3_latency_routing import confirm

    answer = job.Answer(A, 0, 0, 0.03, 200)
    confirm(answer, "1K1")
    assert (answer.confirmed_worker, answer.confirmed_keyed, answer.mixed) == (1, True, True)
    for invalid in (None, "", "0K2", "2K1", "private", "0K1, 1K1", "1U1 "):
        a = replace(answer)
        confirm(a, invalid)
        assert (a.confirmed_worker, a.confirmed_keyed, a.mixed) == (None, None, None)
    confirm(answer, "0U0")
    assert (answer.confirmed_worker, answer.confirmed_keyed, answer.mixed) == (0, False, False)


PHASES = {"alone": (3.0, 4.0), X: (4.0, 5.0), "beside": (5.0, 6.0), "stopped": (7.0, 8.0)}
PLANS = {A: (5.0, 8.5, 40.0, 2), B: (0.0, 8.5, 20.0, 1), X: (4.0, 5.0, 40.0, 2)}


def experiment(arm: str = "same-skew") -> dict[str, list[job.Answer]]:
    return {org: stream(org, *plan, arm) for org, plan in PLANS.items()}


def report_for(rows: dict[str, list[job.Answer]], observe: bool = False) -> dict[str, Any]:
    from tests.support.e3_latency_routing import Plan, Trial

    recorded = {a.decision for group in rows.values() for a in group if a.decision}
    result = diag.assess(
        PHASES,
        {org: (PLANS[org][2], group) for org, group in rows.items()},
        recorded,
        2,
        "same-skew",
        trial=Trial("same-skew", observe=observe, score=True),
        plans={org: Plan(*plan) for org, plan in PLANS.items()},
    )
    assert "private-" not in json.dumps(result, allow_nan=False)
    return result


def test_install_requires_only_its_one_actual_worker_even_outside_the_phases() -> None:
    from tests.support.e3_latency_routing import Plan, Trial

    rows = experiment()
    for group in rows.values():
        for a in group:
            a.worker = a.confirmed_worker = 0
            a.mixed = False

    def natural() -> dict[str, Any]:
        return diag.assess(
            PHASES,
            {org: (PLANS[org][2], group) for org, group in rows.items()},
            {a.decision for group in rows.values() for a in group if a.decision},
            1,
            "natural",
            trial=Trial("natural", score=True),
            plans={org: Plan(*plan) for org, plan in PLANS.items()},
        )

    assert not natural()["failures"]
    first = rows[B][0]  # warm-up, before "alone"
    first.worker = first.confirmed_worker = 1
    invalid = natural()
    assert invalid["failures"]
    assert invalid["schedule"][B]["confirmed"] == len(rows[B]) - 1


@pytest.mark.parametrize("ordinal", [1, 119, 125, -1])
def test_sparse_refusal_is_held_across_warmup_late_send_gap_and_drain(ordinal: int) -> None:
    rows = experiment()
    answer = rows[B][ordinal]
    if ordinal == 119:
        answer.sent = PHASES["beside"][1]  # due at 5.95, sent at 6
    answer.status, answer.decision, answer.retry_after = 503, None, "1"
    result = report_for(rows)
    assert result["schedule"][B]["planned"] == result["schedule"][B]["confirmed"]
    assert not result["isolation"]["zero_refusals"]
    assert result["schedule"][B]["outside_statuses"]["503"] == 1
    assert any("refused" in reason for reason in result["failures"])


def test_exact_isolation_is_inclusive_at_nanosecond_precision() -> None:
    rows = experiment()
    first = rows[B][100]
    assert first.sent == PHASES["beside"][0]
    first.took = 0.0144
    exact = report_for(rows)
    assert exact["isolation"]["first_held"] and exact["isolation"]["p99_held"]
    assert exact["phases"]["beside"][B]["scored_p99_ns"] == 14_400_000
    first.took = 0.014400001
    above = report_for(rows)
    assert not above["isolation"]["first_held"] and not above["isolation"]["p99_held"]


def test_equal_per_response_waits_are_identical_across_component_splits() -> None:
    from tests.support import load_observer as spy

    for readers in (0, 500_000, 1_010_050):
        rows = experiment()
        parts = {"readers": readers, "guard_thread": 1_010_050 - readers}
        for org, group in rows.items():
            for answer in group:
                answer.timing = json.dumps(
                    [
                        "auth" if org == X else "admitted",
                        "other",
                        0,
                        0,
                        *(parts.get(k, 0) for k in spy.PARTS),
                    ]
                )
        report = report_for(rows, observe=True)
        assert not report["failures"]
        timing = report["phases"]["beside"][B]["timing"]
        assert timing["combined_wait_p99_ns"] == 1_010_050


def test_unmetered_cross_cells_preserve_first_carry_progress_and_runs() -> None:
    rows = experiment()
    for i in (0, 1, 4):  # two consecutive busy K refusals on worker 0, U succeeds between
        a = rows[A][i]
        a.status, a.decision, a.retry_after = 503, None, "1"
    rows[A][39].took = 0.1  # finishes in the gap
    rows[A].reverse()
    result = report_for(rows)
    assert not result["failures"]
    assert result["schedule"][A]["clients"]["0"]["beside"]["due"] == 20
    group = result["phases"]["beside"][A]
    assert group["longest_refusal_run"] == 2
    assert group["completed_in_phase"] == group["successes"] - 1 == 36
    assert group["admitted"] is None and group["timing"] == {"count": 0}
    assert group["invalid_samples"] == 0
    cell = group["by_worker"]["0"]["by_key"]["keyed"]
    assert cell["first"]["status"] == 503 and cell["first"]["after_ms"] == 0
    assert cell["first"]["worker"] == 0 and cell["first"]["keyed"]
    assert cell["longest_refusal_run"] == 3
    assert cell["sent"] == cell["due"] == cell["timely"] == 16
    assert cell["statuses"] == {"200": 13, "503": 3}
    assert cell["refusals"]["unobserved"]["latency"]["count"] == 3
    assert cell["scored_p99_ms"] is None and cell["ok_p99_ms"] == 12
    assert cell["successes_per_s"] == 13 and cell["attempts_per_success"] == 1.231
    assert cell["completed_in_phase"] == 13
    assert group["by_key"]["keyed"]["longest_refusal_run"] == 3
    assert group["by_worker"]["1"]["by_key"]["keyed"]["first"]["after_ms"] == 300
    b = result["phases"]["beside"][B]
    assert b["first"]["keyed"] and b["first"]["took_ms"] == 12
    assert result["isolation"]["factor"] == 1.2


def test_empty_cells_are_explicit_and_late_offers_stay_in_both_audits() -> None:
    rows = experiment()
    # Last B warm-up send crosses into solo, last solo send crosses into strangers.
    rows[B][59].sent = 3.001
    rows[B][60].sent = 3.002  # first due in solo is sent second
    rows[B][79].sent = 4.002
    rows[B][99].took = 0.080  # in flight when A joins
    result = report_for(rows)
    assert any("harness" in f for f in result["failures"])
    b = result["phases"]["alone"][B]
    assert b["carry_in"] == b["sent_after"] == 1
    assert b["by_key"]["unkeyed"]["carry_in"] == 1
    assert b["first"]["carry_in"] and b["first"]["status"] == 200
    assert result["phases"]["beside"][B]["in_flight_at_start"] == 1
    # Even if every remaining send was timely, entirely missing B is a failed stream.
    rows.pop(B)
    result = report_for(rows)
    assert result["schedule"][B]["missing"] == 170
    empty = result["phases"]["beside"][B]["by_worker"]["0"]["by_key"]["keyed"]
    assert empty["sent"] == 0 and empty["first"] is None
    assert empty["ok_p99_ms"] is empty["scored_p99_ms"] is None
    assert not result["isolation"]["first_held"]


def test_a_new_decision_on_a_duplicate_ordinal_does_not_buy_progress() -> None:
    rows = experiment()
    rows[A].append(replace(rows[A][0], sent=5.01, decision="private-extra"))
    result = report_for(rows)
    assert result["schedule"][A]["duplicates"] == 1
    group = result["phases"]["beside"][A]
    assert group["successes"] == 40 and group["sent"] == 41
    assert any("harness" in f for f in result["failures"])


def test_meter_off_does_not_relax_isolation_or_require_missing_samples() -> None:
    rows = experiment()
    rows[B][100].took = 0.014401
    result = report_for(rows)
    assert len(result["failures"]) == 2 and all("1.20" in f for f in result["failures"])
    assert result["isolation"]["limit_ms"] == pytest.approx(14.4)
    result = report_for(rows, observe=True)
    assert any("invalid diagnostic" in f for f in result["failures"])


def test_combined_wait_percentiles_sum_checkout_and_dispatch_per_response() -> None:
    from tests.support import load_observer as spy

    rows = experiment()
    for org, group in rows.items():
        for a in group:
            ms = {}
            if a is rows[B][100]:
                ms = {"readers": 7, "guard_thread": 2, "chain_wait": 3}
            elif a is rows[B][101]:
                ms = {"counters": 2, "later_thread": 8}
            a.timing = json.dumps(
                [
                    "auth" if org == X else "admitted",
                    "other",
                    0,
                    0,
                    *(ms.get(k, 0) * 1_000_000 for k in spy.PARTS),
                ]
            )
    rows[B][100].took = 0.014
    result = report_for(rows, observe=True)
    assert not result["failures"]
    b = result["phases"]["beside"][B]
    timing = b["timing"]
    assert timing["combined_wait_ms"] == {"p50": 0, "p95": 10, "p99": 10}
    assert timing["tail_count"] == 1
    assert timing["tail_mean_ms"]["readers"] == 7
    assert timing["tail_mean_ms"]["later_thread"] == 0
    first = b["first"]
    assert first["combined_wait_ms"] == 9 and first["ms"]["chain_wait"] == 3
    w = str(rows[B][100].worker)
    assert b["by_worker"][w]["by_key"]["keyed"]["timing"]["combined_wait_ms"]["p99"] == 9
    assert b["by_key"]["unkeyed"]["timing"]["combined_wait_ms"]["p99"] == 10


@pytest.mark.parametrize(("org", "n"), [(B, 0), (A, 45), (A, -1)])
def test_missing_samples_in_warmup_gap_and_drain_are_visible(org: str, n: int) -> None:
    from tests.support import load_observer as spy

    rows = experiment()
    for name, group in rows.items():
        header = json.dumps(
            ["auth" if name == X else "admitted", "other", 0, 0, *(0 for _ in spy.PARTS)]
        )
        for a in group:
            a.timing = header
    rows[org][n].timing = "invalid"
    result = report_for(rows, observe=True)
    assert result["schedule"][org]["outside_invalid_samples"] == 1
    assert any(f"{org} harness" in f for f in result["failures"])


def test_observed_composition_cannot_be_copied_from_requested_placement() -> None:
    rows = experiment()
    a = rows[A][0]
    a.confirmed_worker, a.confirmed_keyed = 1, False
    result = report_for(rows)
    schedule = result["schedule"][A]
    assert schedule["wrong_worker"] == schedule["wrong_key"] == 1
    assert schedule["observed_by_worker"]["1"]["unkeyed"] == 17
    assert schedule["expected_by_worker"]["1"]["unkeyed"] == 16
    assert schedule["observed_by_worker"]["0"]["keyed"] == 53
    assert schedule["expected_by_worker"]["0"]["keyed"] == 54


def test_lost_responses_are_failed_offers_without_inventing_placement_or_exposing_errors() -> None:
    rows = experiment()
    for n, error, band in ((0, "private-error", "private-age"), (100, "timeout", "ge_5s")):
        lost = rows[B][n]
        lost.status, lost.decision = 0, None
        lost.confirmed_worker = lost.confirmed_keyed = lost.mixed = None
        lost.error, lost.idle_band = error, band
    result = report_for(rows)
    assert result["failures"] and not result["isolation"]["zero_refusals"]
    schedule = result["schedule"][B]
    assert schedule["planned"] - schedule["confirmed"] == 2 and not schedule["missing"]
    assert not any(schedule.get(k) for k in ("wrong_worker", "wrong_key", "unprimed"))
    assert schedule["transport"]["errors"] == {"other": 1, "timeout": 1}
    assert schedule["outside_transport"]["errors_by_idle"] == {"unknown": {"other": 1}}
    group = result["phases"]["beside"][B]
    assert group["statuses"]["error"] == 1 and group["scored_p99_ns"] is None
    assert group["transport"]["errors_by_idle"] == {"ge_5s": {"timeout": 1}}
    assert group["first"]["worker"] is group["first"]["keyed"] is None
    rows[B][101].confirmed_worker = 1
    rows[B][101].confirmed_keyed = True
    rows[B].append(rows[B][100])  # a duplicate cannot erase a genuine mismatch
    mismatch = report_for(rows)["schedule"][B]
    assert mismatch["duplicates"] == 1
    assert mismatch["wrong_worker"] == mismatch["wrong_key"] == 1


def test_dropped_offer_is_visible_in_its_exact_planned_cell() -> None:
    rows = experiment()
    del rows[A][0]
    result = report_for(rows)
    cell = result["phases"]["beside"][A]["by_worker"]["0"]["by_key"]["keyed"]
    assert cell["planned_due"] == 16 and cell["sent"] == 15
    assert result["phases"]["beside"][A]["planned_due"] == 40


def test_invalid_run_still_attributes_outcomes_to_the_answering_worker() -> None:
    rows = experiment()
    first = rows[A][0]
    first.confirmed_worker = 1
    first.confirmed_keyed = False
    first.status, first.retry_after, first.decision = 503, "1", None
    result = report_for(rows)
    busy = result["phases"]["beside"][A]
    assert result["failures"]
    assert busy["first"]["requested_worker"] == 0 and busy["first"]["worker"] == 1
    assert busy["first"]["requested_keyed"] and not busy["first"]["keyed"]
    assert busy["by_worker"]["1"]["by_key"]["unkeyed"]["statuses"]["503"] == 1
    assert "503" not in busy["by_worker"]["0"]["by_key"]["keyed"]["statuses"]
