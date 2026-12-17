# SPDX-License-Identifier: Apache-2.0
"""The judge of a recovery drill (`scripts/check_recovery_report.py`, ADR-0040; the draft format is
`notes/plans/e6-recovery-report.md`). A drill made here passes for each profile; each change that
makes it no evidence, or puts one figure one unit past its limit, is refused for that reason, and a
figure at its limit passes. Every id, time and digest is made up."""

from __future__ import annotations

import ast
import copy
import hashlib
import json
import os
import sys
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from scripts import check_recovery_report as judge
from scripts.check_recovery_report import (
    KINDS,
    PROBES,
    PROFILES,
    PROTECTIONS,
    REGISTRY_PROBES,
    STAGES,
    Expected,
)

FAULT = 400_000  # on the witness's clock: the load ran from 0
LAST_BEAT = FAULT - 20_000
TOOK = 40  # from a decision sent to its acknowledgement
STALE = 50_000  # the stale cut: 350 s before the fault, past the limit of every profile
LOST = 50  # decisions acknowledged after the last heartbeat restored, five seconds' worth
READY = 240_000
DEPLOYMENT = "0" * 31 + "1"
PACKAGE, IMAGE = "sha256:" + "a" * 64, "sha256:" + "b" * 64
Document = dict[str, Any]


def digest(ident: str) -> str:
    return hashlib.sha256(ident.encode()).hexdigest()


def trial(kind: str) -> tuple[Document, Document]:
    """A trial's public half and its witness: ten decisions a second acknowledged from the load's
    start to the fault, the last `LOST` not restored, or all after `STALE` in the stale cut."""
    rows = [
        [f"decision-{n:05}", n * 100 - TOOK, n * 100, digest(str(n))]
        for n in range(1, FAULT // 100 + 1)
    ]
    last_beat = STALE if kind == "stale_cut" else LAST_BEAT
    count = STALE // 100 if kind == "stale_cut" else len(rows) - LOST
    kept = [[ident, said] for ident, _, _, said in rows[:count]]
    if kind == "idle":
        rows, kept = [], []
    beats = list(range(10_000, FAULT, 10_000))
    cut = last_beat if kind in ("idle", "stale_cut") else (FAULT // 100 - LOST) * 100
    witness = {
        "kind": kind,
        "load_started_ms": 0,
        "fault_ms": FAULT,
        "acknowledged": rows,
        "restored": kept,
        "heartbeats": beats,
        "heartbeats_restored": list(range(beats.index(last_beat) + 1)),
        "probes_ms": [[code, FAULT + READY - n] for n, code in enumerate(PROBES)],
    }
    report = {
        "kind": kind,
        "fault": {"code": "host_lost", "injected": True},
        "cut": {"requested_ms": cut, "actual_ms": cut},
        "requests": {},
        "latency_ms": {"p50": 40, "p99": 180},
        "peak_queue": 3,
        "measured": {},
        "stages_ms": {**dict.fromkeys(STAGES, 0), "detect": 5_000, "stage": READY - 5_000},
        "probes": [[code, "passed"] for code in PROBES],
        "protections": {name: {"checked": 5, "missed": 0} for name in PROTECTIONS},
        "manual_steps": 0,
        "peak_storage_bytes": 1 << 31,
    }
    return report, witness


class Drill:
    """A report and its witness, changed by a test and then made to agree again (`settled`), so
    that what is refused is the change and not a figure left behind."""

    def __init__(self, profile: str = "site") -> None:
        made = [trial(kind) for kind in KINDS]
        self.report: Document = {
            "format": judge.REPORT,
            "deployment": DEPLOYMENT,
            "profile": profile,
            "mode": "live",
            "release": "0.6.0",
            "package": PACKAGE,
            "image": IMAGE,
            "database": {"kind": PROFILES[profile].database, "before": "16.4", "after": "16.4"},
            "registry": False,
            "fixture": {"events": 100_000, "organizations": 2, "seed": 7},
            "load": {"offered_per_s": 10},
            "time_source": "witness_monotonic",
            "evidence": dict.fromkeys(judge.EVIDENCE, "c" * 64),
            "trials": [report for report, _ in made],
        }
        self.witness: Document = {
            "format": judge.WITNESS,
            "deployment": DEPLOYMENT,
            "trials": [witness for _, witness in made],
        }
        self.expected = Expected(profile, DEPLOYMENT, "0.6.0", PACKAGE, IMAGE)

    def settled(self) -> Drill:
        """The figures worked out here apart from the judge, for a valid trial."""
        for said, seen in zip(self.report["trials"], self.witness["trials"], strict=True):
            fault = seen["fault_ms"]
            kept = {ident for ident, _ in seen["restored"]}
            before = [(i, at) for i, _, at, _ in seen["acknowledged"] if at <= fault]
            after = [i for i, _, at, _ in seen["acknowledged"] if at > fault]
            gone = [at for i, at in before if i not in kept]
            ready = max([5_000, *(at - fault for _, at in seen["probes_ms"])])
            restored = seen["heartbeats_restored"]
            beats = seen["heartbeats"]
            last = beats[restored[-1]] if restored and restored[-1] < len(beats) else fault
            said["measured"] = {
                "acknowledged": len(before),
                "late": len(after),
                "restored": len(kept),
                "unacknowledged": len(kept - {i for i, *_ in seen["acknowledged"]}),
                "lost": len(gone) + len([i for i in after if i not in kept]),
                "loss_ms": fault - min(gone) if gone else 0,
                "cut_age_ms": max(fault - last, 0),
                "ready_ms": ready,
            }
            said["stages_ms"]["stage"] = ready - 5_000
            answered = len(seen["acknowledged"])
            said["requests"] = {
                "offered": answered,
                "admitted": answered,
                "failed": 0,
                "completed": answered,
            }
        self.report["evidence"]["witness"] = hashlib.sha256(self.files()[1]).hexdigest()
        return self

    def files(self) -> tuple[bytes, bytes]:
        return json.dumps(self.report).encode(), json.dumps(self.witness).encode()

    def reasons(self) -> list[str]:
        """Each reason's code, whole or of a trial."""
        wrong, trials = judge.judge(*self.files(), self.expected)
        found = [*wrong, *(line for one in trials for line in (*one.invalid, *one.failed))]
        return sorted({line.split(":", 1)[0] for line in found})


@pytest.mark.parametrize("profile", PROFILES)
def test_a_drill_within_its_limits_is_accepted(profile: str) -> None:
    drill = Drill(profile).settled()
    assert drill.reasons() == []
    _, trials = judge.judge(*drill.files(), drill.expected)
    assert trials[0].figures == {
        "acknowledged": 4_000,
        "late": 0,
        "restored": 3_950,
        "unacknowledged": 0,
        "lost": 50,
        "loss_ms": 4_900,
        "cut_age_ms": 20_000,
        "ready_ms": READY,
    }


# -- what is no evidence ---------------------------------------------------------------------------


def edit(path: str, value: Any) -> Callable[[Drill], None]:
    """Set one field, `report.` or `witness.` and then its path, after everything was settled."""

    def change(drill: Drill) -> None:
        first, *steps, last = path.split(".")
        at = getattr(drill, first)
        for step in steps:
            at = at[int(step) if step.isdigit() else step]
        at[int(last) if last.isdigit() else last] = value

    return change


@pytest.mark.parametrize(
    ("change", "code"),
    [
        pytest.param(edit("report.image", "sha256:" + "d" * 64), "image", id="image digest"),
        pytest.param(edit("report.package", "sha256:" + "d" * 64), "package", id="package digest"),
        pytest.param(edit("report.evidence.witness", "d" * 64), "evidence", id="witness digest"),
        pytest.param(edit("report.deployment", "f" * 32), "deployment", id="wrong deployment"),
        pytest.param(edit("report.release", "0.5.1"), "release", id="old release"),
        pytest.param(edit("report.profile", "hosted"), "profile", id="wrong profile"),
        pytest.param(edit("report.database.kind", "sqlite"), "profile", id="wrong database"),
        pytest.param(edit("report.fixture.events", 99_999), "fixture", id="a smaller fixture"),
        pytest.param(edit("report.trials.0.fault.injected", False), "no_fault", id="no fault"),
        pytest.param(edit("report.trials.0.manual_steps", 1), "manual", id="a manual step"),
        pytest.param(
            edit("report.trials.0.probes.2", ["release_refused", "skipped"]),
            "no_probe",
            id="a skipped probe",
        ),
        pytest.param(
            edit("report.trials.0.probes.2", ["release_refused", "failed"]),
            "probe",
            id="a failed probe",
        ),
        pytest.param(
            edit("report.trials.0.probes.2", ["reader_served", "passed"]),
            "duplicate_id",
            id="a probe twice",
        ),
        pytest.param(edit("report.trials.0.requests.offered", 4_001), "rate", id="over its rate"),
        pytest.param(edit("report.trials.0.requests.failed", 1), "rate", id="more than admitted"),
        pytest.param(edit("report.trials.0.requests.admitted", 3_999), "rate", id="unadmitted"),
        pytest.param(edit("report.trials.0.measured.lost", 49), "figure", id="another figure"),
        pytest.param(edit("report.trials.0.stages_ms.fence", 1), "stages", id="a stage's time"),
        pytest.param(edit("report.trials.0.cut.actual_ms", FAULT), "hole", id="a later cut"),
        pytest.param(
            edit("report.trials.0.cut.actual_ms", FAULT + 1), "negative_interval", id="cut after"
        ),
        pytest.param(edit("report.trials.0.cut.actual_ms", 0), "cut", id="an early cut"),
        pytest.param(edit("report.trials.0.requests.completed", 3_999), "rate", id="one unsaid"),
        pytest.param(edit("report.trials.0.kind", "idle"), "another_trial", id="another trial"),
        pytest.param(edit("report.load.offered_per_s", 9), "underloaded", id="a lower rate"),
    ],
)
def test_an_edited_report_is_refused(change: Callable[[Drill], None], code: str) -> None:
    drill = Drill().settled()
    change(drill)
    assert code in drill.reasons()


BUILT = "0.6.0+g53635273a1b2"  # a drill of a tree between releases names the commit it ran


@pytest.mark.parametrize(
    ("said", "expected", "code"),
    [
        (BUILT, BUILT, None),
        ("0.6.0", BUILT, "release"),  # never the release it was built on
        (BUILT, "0.6.0", "release"),
        ("0.6.0+local", "0.6.0+local", "format"),  # a commit, or nothing
    ],
)
def test_a_drill_between_releases_names_its_commit(
    said: str, expected: str, code: str | None
) -> None:
    drill = Drill().settled()
    drill.report["release"] = said
    drill.expected = replace(drill.expected, release=expected)
    if code == "format":
        with pytest.raises(judge.Refused):
            drill.reasons()
    elif code is None:
        assert "release" not in drill.reasons()
    else:
        assert code in drill.reasons()


@pytest.mark.parametrize(
    ("tags", "named"),
    [((), "0.6.0+g53635273a1b2"), (("v0.5.9",), "0.6.0+g53635273a1b2"), (("v0.6.0",), "0.6.0")],
)
def test_a_drill_names_a_release_only_at_its_tag(tags: tuple[str, ...], named: str) -> None:
    from tests.support.recovery_world import drilled_release

    assert drilled_release("0.6.0", tags, "53635273a1b2c3d4" * 2 + "0" * 8) == named


@pytest.mark.parametrize("protection", PROTECTIONS)
def test_one_missed_protection_is_refused_in_any_trial(protection: str) -> None:
    for n in range(len(KINDS)):
        drill = Drill().settled()
        drill.report["trials"][n]["protections"][protection]["missed"] = 1
        assert drill.reasons() == ["protection"]
        drill.report["trials"][n]["protections"][protection] = {"checked": 0, "missed": 0}
        assert drill.reasons() == ["unchecked"]
        drill.report["trials"][n]["protections"][protection] = {"checked": 1, "missed": 2}
        assert drill.reasons() == ["miscounted", "protection"]


def first(**changes: Any) -> Callable[[Drill], None]:
    return lambda drill: drill.witness["trials"][0].update(changes)


def late(drill: Drill, *, restored: bool) -> None:
    seen = drill.witness["trials"][0]
    sent = FAULT - LOST * 100  # with the last restored, so before any loss was acknowledged
    seen["acknowledged"].append(["decision-late", sent, FAULT + 1, digest("late")])
    if restored:
        seen["restored"].append(["decision-late", digest("late")])


def repeated(drill: Drill) -> None:
    rows = drill.witness["trials"][0]["acknowledged"]
    rows[1] = [rows[0][0], *rows[1][1:3], rows[0][3]]


def restored_twice(drill: Drill) -> None:
    rows = drill.witness["trials"][0]["restored"]
    rows.append(list(rows[0]))


def diverged(drill: Drill) -> None:
    drill.witness["trials"][0]["restored"][0][1] = digest("another")


def quiet_minute(drill: Drill) -> None:
    """One decision fewer in a minute, and one more in the next: the total is the same."""
    rows = drill.witness["trials"][0]["acknowledged"]
    moved = next(row for row in rows if row[2] == FAULT - 120_000)
    moved[2] += 1


def swapped_beats(drill: Drill) -> None:
    beats = drill.witness["trials"][0]["heartbeats"]
    beats[0], beats[1] = beats[1], beats[0]


def probe_seen_twice(drill: Drill) -> None:
    probes = drill.witness["trials"][0]["probes_ms"]
    probes.append(list(probes[0]))


def last_row(sent: int, at: int) -> Callable[[Drill], None]:
    """The last decision acknowledged, lost, with other times."""

    def change(drill: Drill) -> None:
        drill.witness["trials"][0]["acknowledged"][-1][1:3] = [sent, at]

    return change


def idle(**changes: Any) -> Callable[[Drill], None]:
    return lambda drill: drill.witness["trials"][KINDS.index("idle")].update(changes)


@pytest.mark.parametrize(
    ("change", "codes"),
    [
        pytest.param(repeated, {"duplicate_id"}, id="a decision twice"),
        pytest.param(restored_twice, {"duplicate_id"}, id="a decision restored twice"),
        pytest.param(diverged, {"digest"}, id="another decision restored"),
        pytest.param(quiet_minute, {"underloaded"}, id="a quiet minute"),
        pytest.param(lambda d: late(d, restored=False), {"late"}, id="a late one lost"),
        pytest.param(first(heartbeats=[]), {"no_heartbeat"}, id="none written"),
        pytest.param(first(heartbeats_restored=[]), {"no_heartbeat"}, id="none restored"),
        pytest.param(first(heartbeats_restored=[0, 2]), {"hole"}, id="a heartbeat missing"),
        pytest.param(swapped_beats, {"hole"}, id="heartbeats out of order"),
        pytest.param(
            first(heartbeats=[LAST_BEAT], heartbeats_restored=[0, 1]),
            {"hole"},
            id="more heartbeats restored than written",
        ),
        # Each interval alone: no other rule sees it.
        pytest.param(idle(load_started_ms=FAULT + 1), {"negative_interval"}, id="load after"),
        pytest.param(
            first(load_started_ms=101 - TOOK), {"negative_interval"}, id="sent before the load"
        ),
        pytest.param(
            last_row(FAULT + 1, FAULT + 2),
            {"negative_interval", "late", "underloaded"},
            id="sent after the fault",
        ),
        pytest.param(last_row(FAULT, FAULT - 1), {"negative_interval"}, id="answered unsent"),
        pytest.param(probe_seen_twice, {"duplicate_id"}, id="a probe seen twice"),
        pytest.param(
            first(probes_ms=[[code, FAULT - 1] for code in PROBES]),
            {"negative_interval"},
            id="probes before the fault",
        ),
        pytest.param(
            first(probes_ms=[[code, FAULT + READY] for code in PROBES[1:]]),
            {"no_probe"},
            id="a probe the witness did not see",
        ),
        pytest.param(
            first(heartbeats=[FAULT + 1], heartbeats_restored=[0]),
            {"negative_interval", "cut", "hole"},
            id="a heartbeat after the fault",
        ),
    ],
)
def test_a_witness_that_proves_nothing_is_refused(
    change: Callable[[Drill], None], codes: set[str]
) -> None:
    drill = Drill()
    change(drill)
    found = set(drill.settled().reasons())
    assert codes <= found
    assert found - codes <= {"figure", "rate", "stages"}


def holed(drill: Drill, *, beat: int, kept_after: bool) -> None:
    """600 decisions gone from the middle of the first trial, with the newest heartbeat restored
    and whether any decision after them was."""
    seen = drill.witness["trials"][0]
    missing = {f"decision-{n:05}" for n in range(2_000, 2_600)}
    seen["restored"] = [
        row
        for row in seen["restored"]
        if row[0] not in missing and (kept_after or row[0] < "decision-02000")
    ]
    seen["heartbeats_restored"] = list(range(beat // 10_000))


@pytest.mark.parametrize(
    ("beat", "kept_after"),
    [(LAST_BEAT, True), (LAST_BEAT, False), (190_000, True)],
    ids=["both after it", "a heartbeat after it", "a decision after it"],
)
def test_a_hole_is_one_whatever_cut_is_declared(beat: int, kept_after: bool) -> None:
    """A report cannot pass one by declaring a cut before it: what was restored says where the
    cut is. The drill with the honest cut is refused too."""
    drill = Drill()
    holed(drill, beat=beat, kept_after=kept_after)
    for cut in (0, 199_999):
        drill.report["trials"][0]["cut"]["actual_ms"] = cut
        assert {"hole", "cut"} <= set(drill.settled().reasons())
    drill.report["trials"][0]["cut"]["actual_ms"] = LAST_BEAT + 15_000 - TOOK
    assert "hole" in drill.settled().reasons()
    assert "cut" not in drill.reasons()


def test_the_declared_cut_is_no_older_than_what_was_restored() -> None:
    drill = Drill().settled()
    cut = drill.report["trials"][0]["cut"]
    cut["actual_ms"] = FAULT - LOST * 100 - TOOK  # when the newest decision restored was sent
    assert drill.reasons() == []
    cut["actual_ms"] -= 1
    assert drill.reasons() == ["cut"]
    cut = drill.report["trials"][KINDS.index("idle")]["cut"]  # no decision: the heartbeat's
    drill.report["trials"][0]["cut"]["actual_ms"] += 1
    cut["actual_ms"] = LAST_BEAT - 1
    assert drill.reasons() == ["cut"]


def test_two_decisions_in_flight_may_commit_in_either_order() -> None:
    """The last restored was acknowledged after one that was lost, and sent before: no hole. Sent
    once the lost one was acknowledged, it is."""
    for sent, refused in ((FAULT - 4_901, []), (FAULT - 4_900, ["cut", "hole"])):
        drill = Drill()
        seen = drill.witness["trials"][0]
        row = seen["acknowledged"][-LOST + 1]
        assert seen["acknowledged"][-LOST][2] == FAULT - 4_900
        row[1] = sent
        seen["restored"].append([row[0], row[3]])
        drill.report["trials"][0]["cut"]["actual_ms"] = FAULT - 4_901
        assert drill.settled().reasons() == refused


def test_a_late_acknowledgement_that_was_restored_is_no_loss() -> None:
    drill = Drill()
    late(drill, restored=True)
    drill.settled()
    # It was asked before the fault, so one fewer can have been answered by then.
    drill.report["load"]["offered_per_s"] = 11
    assert drill.reasons() == []


def test_a_simulated_drill_is_no_live_evidence() -> None:
    drill = Drill().settled()
    kept = hashlib.sha256(drill.files()[1]).hexdigest()
    live = replace(drill.expected, live=True, witness_sha256=kept)
    drill.expected = live
    assert drill.reasons() == []
    for mode in ("simulated", "local"):
        drill.report["mode"] = mode
        assert drill.reasons() == ["mode"]
        drill.expected = replace(live, live=False)
        assert drill.reasons() == []  # what it is, said and not passed off
        drill.expected = live
    drill.report["mode"] = "live"
    drill.expected = replace(live, witness_sha256=None)
    assert drill.reasons() == ["evidence"]
    drill.expected = replace(live, witness_sha256="e" * 64)
    assert drill.reasons() == ["evidence"]


@pytest.mark.parametrize("kind", KINDS)
def test_each_kind_of_trial_is_needed(kind: str) -> None:
    drill = Drill().settled()
    n = KINDS.index(kind)
    del drill.report["trials"][n], drill.witness["trials"][n]
    assert drill.settled().reasons() == ["trials"]
    drill.witness["trials"].pop()
    drill.report["evidence"]["witness"] = hashlib.sha256(drill.files()[1]).hexdigest()
    assert drill.reasons() == ["trials"]


def test_a_registrys_probes_are_needed_where_there_is_one() -> None:
    drill = Drill().settled()
    drill.report["registry"] = True
    assert drill.reasons() == ["no_probe"]


@pytest.mark.parametrize("code", REGISTRY_PROBES)
def test_a_failed_probe_is_never_passed_over(code: str) -> None:
    """A registry's probe where the report says there is no registry: what it found is kept."""
    drill = Drill().settled()
    drill.report["trials"][0]["probes"].append([code, "failed"])
    assert drill.reasons() == ["no_registry", "probe"]
    drill.report["trials"][0]["probes"][-1][1] = "passed"
    assert drill.reasons() == ["no_registry"]
    drill = Drill()
    drill.witness["trials"][0]["probes_ms"].append([code, FAULT + READY])
    assert drill.settled().reasons() == ["no_registry"]


# -- the limits ------------------------------------------------------------------------------------


def slow(drill: Drill, over: int) -> None:
    ready = PROFILES[drill.expected.profile].ready_ms + over
    drill.witness["trials"][0]["probes_ms"] = [[code, FAULT + ready] for code in PROBES]


def old(drill: Drill, over: int) -> None:
    age = PROFILES[drill.expected.profile].window_ms + over
    drill.witness["trials"][0].update(heartbeats=[FAULT - age], heartbeats_restored=[0])


def window(drill: Drill, over: int) -> None:
    """All since the cut is lost, and the cut is as old as the limit. The loss is always the
    younger of the two: what was acknowledged by a restored heartbeat was restored."""
    limit = PROFILES[drill.expected.profile].window_ms
    old(drill, over)
    seen = drill.witness["trials"][0]
    seen["restored"] = [
        [ident, said] for ident, _, at, said in seen["acknowledged"] if at <= FAULT - limit
    ]
    drill.report["trials"][0]["cut"]["actual_ms"] = FAULT - limit


def many(drill: Drill, over: int) -> None:
    """As many lost as the limit, all in the last moments before the fault."""
    count = PROFILES[drill.expected.profile].lost + over
    seen = drill.witness["trials"][0]
    extra = [
        [f"extra-{n:06}", FAULT - TOOK, FAULT - 1, digest(f"extra {n}")]
        for n in range(count - LOST)
    ]
    seen["acknowledged"] += extra
    drill.report["load"]["offered_per_s"] = 100


@pytest.mark.parametrize("profile", PROFILES)
@pytest.mark.parametrize(
    ("change", "code"), [(slow, "ready"), (old, "window"), (window, "window"), (many, "lost")]
)
def test_a_figure_at_its_limit_passes_and_one_unit_over_is_refused(
    profile: str, change: Callable[[Drill, int], None], code: str
) -> None:
    for over, refused in ((0, []), (1, [code])):
        drill = Drill(profile)
        change(drill, over)
        assert drill.settled().reasons() == refused, over


def test_the_limits_are_the_plans() -> None:
    plan = Path(__file__).resolve().parents[1] / "notes/plans/e6-replay-upgrades-recovery.md"
    rows = {
        cells[1]: [int("".join(filter(str.isdigit, cell))) for cell in cells[2:5]]
        for line in plan.read_text(encoding="utf-8").splitlines()
        if len(cells := [cell.strip() for cell in line.split("|")]) == 6 and cells[2][:1].isdigit()
    }
    order = [PROFILES[name] for name in ("site", "hosted", "sqlite")]
    assert rows["Maximum of loss window and verified cut age"] == [
        x.window_ms // 1000 for x in order
    ]
    assert rows["Lost acknowledged decisions at that load, maximum"] == [x.lost for x in order]
    assert rows["Time through verified readiness under hold, maximum"] == [
        x.ready_ms // 1000 for x in order
    ]
    assert rows["Seeded events"] == [judge.EVENTS] * 3
    assert rows["Organizations"] == [judge.ORGANIZATIONS] * 3
    assert rows["Successful logical decisions per second before fault"] == [judge.RATE_PER_S] * 3


def test_a_stale_cut_is_held_to_its_protections_and_to_no_limit() -> None:
    drill = Drill()
    seen, said = drill.witness["trials"][-1], drill.report["trials"][-1]
    seen["restored"], seen["heartbeats_restored"] = [], [0]
    seen["acknowledged"] = [row for row in seen["acknowledged"] if row[2] > 10_000]
    said["cut"]["actual_ms"] = 10_000
    assert drill.settled().reasons() == []
    said["protections"]["erasures"]["missed"] = 1
    assert drill.reasons() == ["protection"]


@pytest.mark.parametrize("profile", PROFILES)
def test_a_stale_cut_within_the_limit_of_loss_tested_nothing_beyond_it(profile: str) -> None:
    for over, refused in ((0, ["not_stale"]), (1, [])):
        drill = Drill(profile)
        cut = FAULT - PROFILES[profile].window_ms - over
        seen = drill.witness["trials"][-1]
        seen.update(heartbeats=[cut], heartbeats_restored=[0])
        seen["restored"] = [[i, said] for i, _, at, said in seen["acknowledged"] if at <= cut]
        drill.report["trials"][-1]["cut"]["actual_ms"] = cut
        assert drill.settled().reasons() == refused


# -- what it prints, and what it reads -------------------------------------------------------------


def run(drill: Drill, folder: Path, *more: str) -> int:
    report, witness = folder / "report.json", folder / "witness.json"
    report.write_bytes(drill.files()[0])
    witness.write_bytes(drill.files()[1])
    expected = drill.expected
    return judge.main(
        [
            str(report),
            f"--witness={witness}",
            f"--profile={expected.profile}",
            f"--deployment={expected.deployment}",
            f"--release={expected.release}",
            f"--package={expected.package}",
            f"--image={expected.image}",
            *more,
        ]
    )


def test_every_trial_is_printed_and_the_worst_is_never_an_average(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    drill = Drill()
    slow(drill, 1)
    assert run(drill.settled(), tmp_path) == 1
    out = capsys.readouterr().out
    for n, kind in enumerate(KINDS, 1):
        assert f"trial {n} ({kind}): {'failed' if n == 1 else 'passed'}; acknowledged" in out
    assert "failed: ready: 900,001 ms, at most 900,000" in out
    assert "worst: lost 50, loss_ms 4,900, cut_age_ms 20,000, ready_ms 900,001\n" in out
    assert out.endswith("\nrefused\n")
    assert "decision-" not in out and digest("1") not in out

    good = Drill().settled()
    kept = hashlib.sha256(good.files()[1]).hexdigest()
    assert run(good, tmp_path, "--require-live", f"--witness-sha256={kept}") == 0
    assert capsys.readouterr().out.endswith("\naccepted\n")
    good.report["mode"] = "simulated"
    assert run(good, tmp_path, "--require-live", f"--witness-sha256={kept}") == 1


def test_a_public_report_holds_no_id_of_a_decision() -> None:
    report, _ = Drill().settled().files()
    assert b"decision-" not in report
    private = copy.deepcopy(Drill().settled())
    private.report["trials"][0]["lost_ids"] = ["decision-00001"]
    with pytest.raises(judge.Refused, match="its fields are not"):
        private.reasons()


@pytest.mark.parametrize(
    "content",
    [
        b"",
        b"\xff",
        b"[" * 100_000,
        b'{"format": NaN}',
        b'{"format": 1, "format": 1}',
        b"[]",
        b'{"format": "mendari.recovery-report/2"}',
        b"9" * 5_000,
    ],
)
def test_what_is_not_a_report_is_refused(content: bytes) -> None:
    drill = Drill().settled()
    with pytest.raises(judge.Refused):
        judge.judge(content, drill.files()[1], drill.expected)


@pytest.mark.parametrize("value", [-1, True, 1.5, "1", None, 1 << 54])
def test_a_figure_is_a_whole_number(value: Any) -> None:
    drill = Drill().settled()
    drill.report["trials"][0]["manual_steps"] = value
    with pytest.raises(judge.Refused, match="whole number"):
        drill.reasons()


def test_a_file_is_read_to_its_bound_and_only_if_it_is_one(tmp_path: Path) -> None:
    file = tmp_path / "file"
    file.write_bytes(b"x" * 11)
    assert judge.read(file, 11) == b"x" * 11
    with pytest.raises(judge.Refused, match="more than 10 bytes"):
        judge.read(file, 10)
    with pytest.raises(judge.Refused):
        judge.read(tmp_path, 10)
    with pytest.raises(judge.Refused, match="FileNotFoundError"):
        judge.read(tmp_path / "none", 10)
    if hasattr(os, "mkfifo"):
        os.mkfifo(tmp_path / "pipe")
        with pytest.raises(judge.Refused, match="not a regular file"):
            judge.read(tmp_path / "pipe", 10)


def test_the_judge_stands_alone() -> None:
    tree = ast.parse(Path(judge.__file__).read_text(encoding="utf-8"))
    names = {
        (node.module or "") if isinstance(node, ast.ImportFrom) else alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.Import | ast.ImportFrom)
        for alias in node.names
    }
    assert {name.split(".")[0] for name in names} <= sys.stdlib_module_names
