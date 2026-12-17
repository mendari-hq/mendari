#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Judge a recovery drill's report (ADR-0040; the draft `mendari.recovery-report/1` and its private
witness, `notes/plans/e6-recovery-report.md`). Standard library only, and nothing of Mendari's: the
judge shares no code with what it judges.

    python scripts/check_recovery_report.py report.json --witness witness.json --profile site \\
        --deployment 5f2c... --release 0.6.0 --package sha256:... --image sha256:... \\
        [--witness-sha256 ...] [--require-live]

The witness file is written outside the failed system: each acknowledged decision with its times and
digest, the heartbeats, and what the restored database held. Every figure is computed from it, and a
report that says another is refused, as is a cut it declares older than what was restored.
`--deployment`, `--release`, `--package` and `--image` are what the caller knows was drilled, never
what the report says. `--require-live` refuses a local or simulated drill, and needs
`--witness-sha256`: the hash its custodian kept, since a report and a witness edited together agree
with each other.

Each trial is printed with its figures, then the worst of them; none is averaged. Exit 0: every
trial is valid and within its limits. Exit 1: refused, each reason a line with its code. Nothing
printed holds an id or a digest of a decision.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

REPORT: Final = "mendari.recovery-report/1"
WITNESS: Final = "mendari.recovery-witness/1"
REPORT_BYTES: Final = 1 << 20
WITNESS_BYTES: Final = 64 << 20
MAX_TRIALS: Final = 32
MAX_ROWS: Final = 500_000
MAX_NUMBER: Final = 1 << 53

# The profile's fixed shape, the same for each (the e6 plan, phase 7).
EVENTS: Final = 100_000
ORGANIZATIONS: Final = 2
RATE_PER_S: Final = 10
LEAD_MS: Final = 300_000  # the offered rate, held this long before the fault
MINUTE_MS: Final = 60_000


@dataclass(frozen=True)
class Limits:
    database: str
    window_ms: int  # the larger of the loss window and the verified cut's age
    lost: int
    ready_ms: int


PROFILES: Final = {
    "site": Limits("postgres", 120_000, 1_200, 900_000),
    "hosted": Limits("postgres", 300_000, 3_000, 1_800_000),
    "sqlite": Limits("sqlite", 180_000, 1_800, 600_000),
}
MODES: Final = ("local", "simulated", "live")
# The trials a report holds, one of each at least: three under the load, an idle segment, and a
# deliberately stale cut, which tests the restrictions alone (no limit of time or loss).
LOADED: Final = ("busy", "before_acknowledgement", "during_upload")
KINDS: Final = (*LOADED, "idle", "stale_cut")
FAULTS: Final = ("host_lost", "database_lost", "branch_lost", "file_lost")
STAGES: Final = (
    "detect",
    "fence",
    "stage",
    "hold",
    "reconcile",
    "reopen",
    "verify",
    "cut_over",
    "probe",
)
PROBES: Final = (
    "reader_served",
    "decision_held",
    "release_refused",
    "start_replay_refused",
    "revoked_access_refused",
)
REGISTRY_PROBES: Final = ("permitted_pull_verified", "withdrawn_pull_refused")
PROTECTIONS: Final = ("credentials", "erasures", "holds", "effects")
EVIDENCE: Final = ("witness", "backup", "journal", "export")
OUTCOMES: Final = ("passed", "failed", "skipped")


class Refused(Exception):
    """The file is not one this judge reads: nothing else is said of it."""


# -- a closed, bounded reading ---------------------------------------------------------------------

Check = Callable[[Any, str], None]


def _text(pattern: str) -> Check:
    compiled = re.compile(pattern)

    def check(value: Any, at: str) -> None:
        if not isinstance(value, str) or compiled.fullmatch(value) is None:
            raise Refused(f"{at}: not in its form")

    return check


def _one_of(*words: str) -> Check:
    def check(value: Any, at: str) -> None:
        if not isinstance(value, str) or value not in words:
            raise Refused(f"{at}: not one of {', '.join(words)}")

    return check


def _count(value: Any, at: str) -> None:
    if type(value) is not int or not 0 <= value <= MAX_NUMBER:
        raise Refused(f"{at}: not a whole number, zero or more")


def _flag(value: Any, at: str) -> None:
    if type(value) is not bool:
        raise Refused(f"{at}: not true or false")


def _object(fields: Mapping[str, Check]) -> Check:
    def check(value: Any, at: str) -> None:
        if not isinstance(value, dict) or value.keys() != fields.keys():
            raise Refused(f"{at}: its fields are not {', '.join(fields)}")
        for name, inner in fields.items():
            inner(value[name], f"{at}.{name}")

    return check


def _rows(inner: Check, *, most: int) -> Check:
    def check(value: Any, at: str) -> None:
        if not isinstance(value, list) or len(value) > most:
            raise Refused(f"{at}: not a list of at most {most:,}")
        for n, one in enumerate(value):
            inner(one, f"{at}[{n}]")

    return check


def _row(*columns: Check) -> Check:
    def check(value: Any, at: str) -> None:
        if not isinstance(value, list) or len(value) != len(columns):
            raise Refused(f"{at}: not a row of {len(columns)}")
        for n, column in enumerate(columns):
            column(value[n], f"{at}[{n}]")

    return check


_HASH = _text(r"[0-9a-f]{64}")
_DIGEST = _text(r"sha256:[0-9a-f]{64}")
_NAME = _text(r"[0-9a-f]{32}")  # the random id a deployment was enrolled under
_ID = _text(r"[A-Za-z0-9_-]{8,64}")
_VERSION = _text(r"[0-9]+(\.[0-9]+){1,2}((a|b|rc)[0-9]+)?")
# What was drilled: a release, or a tree between releases by the commit it was built from
# (`0.5.2+g53635273a1b2`), never the release that tree was built on.
_RELEASE = _text(r"[0-9]+(\.[0-9]+){1,2}((a|b|rc)[0-9]+)?(\+g[0-9a-f]{12})?")
_TRIAL_REPORT = _object(
    {
        "kind": _one_of(*KINDS),
        "fault": _object({"code": _one_of(*FAULTS), "injected": _flag}),
        "cut": _object({"requested_ms": _count, "actual_ms": _count}),
        "requests": _object(dict.fromkeys(("offered", "admitted", "failed", "completed"), _count)),
        "latency_ms": _object({"p50": _count, "p99": _count}),
        "peak_queue": _count,
        "measured": _object(
            dict.fromkeys(
                (
                    "acknowledged",
                    "late",
                    "restored",
                    "unacknowledged",
                    "lost",
                    "loss_ms",
                    "cut_age_ms",
                    "ready_ms",
                ),
                _count,
            )
        ),
        "stages_ms": _object(dict.fromkeys(STAGES, _count)),
        "protections": _object(
            dict.fromkeys(PROTECTIONS, _object({"checked": _count, "missed": _count}))
        ),
        "manual_steps": _count,
        "peak_storage_bytes": _count,
        "probes": _rows(_row(_one_of(*PROBES, *REGISTRY_PROBES), _one_of(*OUTCOMES)), most=16),
    }
)
_REPORT = _object(
    {
        "format": _one_of(REPORT),
        "deployment": _NAME,
        "profile": _one_of(*PROFILES),
        "mode": _one_of(*MODES),
        "release": _RELEASE,
        "package": _DIGEST,
        "image": _DIGEST,
        "database": _object(
            {"kind": _one_of("postgres", "sqlite"), "before": _VERSION, "after": _VERSION}
        ),
        "registry": _flag,
        "fixture": _object({"events": _count, "organizations": _count, "seed": _count}),
        "load": _object({"offered_per_s": _count}),
        "time_source": _one_of("witness_monotonic"),
        "evidence": _object(dict.fromkeys(EVIDENCE, _HASH)),
        "trials": _rows(_TRIAL_REPORT, most=MAX_TRIALS),
    }
)
_TRIAL_WITNESS = _object(
    {
        "kind": _one_of(*KINDS),
        "load_started_ms": _count,
        "fault_ms": _count,
        "acknowledged": _rows(_row(_ID, _count, _count, _HASH), most=MAX_ROWS),
        "restored": _rows(_row(_ID, _HASH), most=MAX_ROWS),
        "heartbeats": _rows(_count, most=MAX_ROWS),
        "heartbeats_restored": _rows(_count, most=MAX_ROWS),
        "probes_ms": _rows(_row(_one_of(*PROBES, *REGISTRY_PROBES), _count), most=16),
    }
)
_WITNESS = _object(
    {
        "format": _one_of(WITNESS),
        "deployment": _NAME,
        "trials": _rows(_TRIAL_WITNESS, most=MAX_TRIALS),
    }
)


def _once(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    found = dict(pairs)
    if len(found) != len(pairs):
        raise Refused("a field is given twice")
    return found


def _no_constant(name: str) -> Any:
    raise Refused(f"{name} is not a number")


def read(path: Path, most: int) -> bytes:
    """The file's bytes: a regular file, never more than `most` of them read."""
    try:
        # O_NONBLOCK: opening a pipe with no writer answers instead of waiting.
        handle = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
        with os.fdopen(handle, "rb") as file:
            if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
                raise Refused("not a regular file")
            found = file.read(most + 1)
    except OSError as error:
        raise Refused(f"not read ({type(error).__name__})") from None
    if len(found) > most:
        raise Refused(f"more than {most:,} bytes")
    return found


def parsed(content: bytes, check: Check, name: str) -> dict[str, Any]:
    try:
        value = json.loads(
            content.decode("utf-8"), object_pairs_hook=_once, parse_constant=_no_constant
        )
    except (ValueError, RecursionError):
        raise Refused(f"{name}: not JSON in UTF-8") from None
    check(value, name)
    found: dict[str, Any] = value
    return found


# -- what a trial measured -------------------------------------------------------------------------


@dataclass
class Trial:
    """One trial: what the witness gives, why it is no evidence (`invalid`), and what it missed
    (`failed`). Either refuses the report."""

    name: str
    kind: str
    figures: dict[str, int] = field(default_factory=dict)
    invalid: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)


def _in_load(acknowledged: Sequence[int], fault: int) -> str | None:
    """Whether the rate was held for the five minutes before the fault, in each of them: a burst
    never makes up for a quiet minute."""
    needed = RATE_PER_S * MINUTE_MS // 1000
    for end in range(fault - LEAD_MS + MINUTE_MS, fault + 1, MINUTE_MS):
        if sum(end - MINUTE_MS < at <= end for at in acknowledged) < needed:
            return f"underloaded: fewer than {needed} acknowledged in a minute before the fault"
    return None


def judge_trial(
    name: str,
    report: Mapping[str, Any],
    witness: Mapping[str, Any],
    limits: Limits,
    probes: Sequence[str],
    rate: int,
) -> Trial:
    trial = Trial(name, str(report["kind"]))
    invalid, failed = trial.invalid, trial.failed
    if witness["kind"] != report["kind"]:
        invalid.append("another_trial: the witness is of another kind of trial")
        return trial
    fault, started = witness["fault_ms"], witness["load_started_ms"]
    if not report["fault"]["injected"]:
        invalid.append("no_fault: no fault was injected")
    if started > fault:
        invalid.append("negative_interval: the load starts after the fault")

    # A, the late acknowledgements, and R.
    rows, kept = witness["acknowledged"], witness["restored"]
    said = {ident: digest for ident, _, _, digest in rows}
    restored = dict(kept)
    if len(said) != len(rows) or len(restored) != len(kept):
        invalid.append("duplicate_id: a decision is listed twice")
    if any(restored.get(ident, digest) != digest for ident, digest in said.items()):
        invalid.append("digest: a restored decision is not the one acknowledged")
    if any(sent < started for _, sent, _, _ in rows):
        invalid.append("negative_interval: a decision was sent before the load started")
    if any(sent > fault for _, sent, _, _ in rows):
        invalid.append("negative_interval: a decision was sent after the fault")
    if any(sent > at for _, sent, at, _ in rows):
        invalid.append("negative_interval: an acknowledgement before its decision was sent")
    acknowledged = {ident: at for ident, _, at, _ in rows if at <= fault}
    late = {ident for ident, _, at, _ in rows if at > fault}
    lost = {ident: at for ident, at in acknowledged.items() if ident not in restored}
    late_lost = late - restored.keys()

    # The newest heartbeat restored with every one before it.
    beats, held = witness["heartbeats"], witness["heartbeats_restored"]
    cut_age = reached = 0
    if not beats or not held:
        invalid.append("no_heartbeat: no heartbeat was written, or none was restored")
    elif sorted(beats) != beats or held != list(range(len(held))) or len(held) > len(beats):
        invalid.append("hole: the heartbeats restored are not the first ones written, in order")
    else:
        reached = beats[len(held) - 1]
        cut_age = fault - reached
        if cut_age < 0:
            invalid.append("negative_interval: a heartbeat restored is after the fault")

    # The cut. What was restored was committed after it was sent, so the database was restored to
    # no earlier than the newest of those times, whatever the report declares; and what was
    # acknowledged by then was committed before it, so none of it may be missing.
    reached = max([reached, *(sent for ident, sent, _, _ in rows if ident in restored)])
    cut = report["cut"]["actual_ms"]
    if cut > fault:
        invalid.append("negative_interval: the restored cut is after the fault")
    if cut < reached:
        invalid.append("cut: the cut declared is older than what was restored")
    if any(at <= max(cut, reached) for at in lost.values()):
        invalid.append("hole: the cut restored omits a decision acknowledged before it")

    # The probes: each required one passed, at a time the witness saw.
    outcomes, seen = dict(report["probes"]), dict(witness["probes_ms"])
    if len(outcomes) != len(report["probes"]) or len(seen) != len(witness["probes_ms"]):
        invalid.append("duplicate_id: a probe is listed twice")
    for code in probes:
        outcome = outcomes.get(code, "skipped")
        if outcome == "skipped" or code not in seen:
            invalid.append(f"no_probe: {code} was not run")
    failed += [f"probe: {code} failed" for code, out in outcomes.items() if out == "failed"]
    if not outcomes.keys() | seen.keys() <= set(probes):
        invalid.append("no_registry: a registry was probed, and the report says there is none")
    if any(at < fault for at in seen.values()):
        invalid.append("negative_interval: a probe is before the fault")
    ready = max((at - fault for at in seen.values()), default=0)
    if sum(report["stages_ms"].values()) != ready:
        invalid.append("stages: their times do not add up to the time to readiness")

    trial.figures = {
        "acknowledged": len(acknowledged),
        "late": len(late),
        "restored": len(restored),
        "unacknowledged": len(restored.keys() - said.keys()),
        "lost": len(lost) + len(late_lost),
        "loss_ms": fault - min(lost.values()) if lost else 0,
        "cut_age_ms": cut_age,
        "ready_ms": ready,
    }
    for figure, value in trial.figures.items():
        if report["measured"][figure] != value:
            invalid.append(f"figure: the report's {figure} is not what the witness gives")

    # The load: what was asked can hold what was answered, and the rate was held.
    asked = report["requests"]
    if (
        asked["completed"] != len(rows)
        or asked["completed"] + asked["failed"] > asked["admitted"]
        or asked["admitted"] > asked["offered"]
        or asked["offered"] * 1000 > rate * max(fault - started, 0)
    ):
        invalid.append("rate: more was answered than was asked, or asked than was offered")
    if report["kind"] in LOADED:
        underloaded = _in_load(list(acknowledged.values()), fault)
        if underloaded is not None:
            invalid.append(underloaded)

    # What no trial may miss.
    for protection, counted in report["protections"].items():
        if counted["checked"] == 0:
            invalid.append(f"unchecked: no {protection} were checked")
        if counted["missed"] > counted["checked"]:
            invalid.append(f"miscounted: more {protection} missed than checked")
        if counted["missed"]:
            failed.append(f"protection: {counted['missed']:,} {protection} missed")
    if report["manual_steps"]:
        failed.append(f"manual: {report['manual_steps']:,} manual steps")
    window = max(trial.figures["loss_ms"], trial.figures["cut_age_ms"])
    if report["kind"] == "stale_cut":  # deliberately past the limit of loss, so held to none
        if window <= limits.window_ms:
            invalid.append(f"not_stale: {window:,} ms, within the {limits.window_ms:,} of a trial")
        return trial
    if late_lost:
        failed.append(f"late: {len(late_lost):,} acknowledged after the fault were not restored")
    if window > limits.window_ms:
        failed.append(f"window: {window:,} ms, at most {limits.window_ms:,}")
    if trial.figures["lost"] > limits.lost:
        failed.append(f"lost: {trial.figures['lost']:,} decisions, at most {limits.lost:,}")
    if ready > limits.ready_ms:
        failed.append(f"ready: {ready:,} ms, at most {limits.ready_ms:,}")
    return trial


@dataclass(frozen=True)
class Expected:
    """What the caller knows was drilled, and what the report must therefore say."""

    profile: str
    deployment: str
    release: str
    package: str
    image: str
    live: bool = False
    witness_sha256: str | None = None


def judge(
    report_bytes: bytes, witness_bytes: bytes, expected: Expected
) -> tuple[list[str], list[Trial]]:
    """Why the report is refused as a whole (empty: it is not), and each trial's judgment.
    `Refused` where either file cannot be read as its format."""
    report = parsed(report_bytes, _REPORT, "report")
    witness = parsed(witness_bytes, _WITNESS, "witness")
    limits = PROFILES[expected.profile]
    digest = hashlib.sha256(witness_bytes).hexdigest()
    wrong = []
    if report["profile"] != expected.profile or report["database"]["kind"] != limits.database:
        wrong.append("profile: the report is of another profile")
    if {report["deployment"], witness["deployment"]} != {expected.deployment}:
        wrong.append("deployment: the report or its witness is another deployment's")
    if report["release"] != expected.release:
        wrong.append("release: the drill ran another release")
    if report["package"] != expected.package:
        wrong.append("package: the drill ran another build of the release")
    if report["image"] != expected.image:
        wrong.append("image: the drill ran another image")
    if report["evidence"]["witness"] != digest:
        wrong.append("evidence: the witness is not the one the report names")
    if expected.witness_sha256 not in (None, digest):
        wrong.append("evidence: the witness is not the one its custodian kept")
    if expected.live and report["mode"] != "live":
        wrong.append(f"mode: a {report['mode']} drill is not evidence of a live one")
    if expected.live and expected.witness_sha256 is None:
        wrong.append("evidence: a live drill needs the witness's hash from its custodian")
    fixture = report["fixture"]
    if (fixture["events"], fixture["organizations"]) != (EVENTS, ORGANIZATIONS):
        wrong.append(f"fixture: not {EVENTS:,} events of {ORGANIZATIONS} organizations")
    if report["load"]["offered_per_s"] < RATE_PER_S:
        wrong.append(f"underloaded: fewer than {RATE_PER_S} decisions a second were offered")
    missing = [kind for kind in KINDS if kind not in {one["kind"] for one in report["trials"]}]
    if missing:
        wrong.append(f"trials: none of {', '.join(missing)}")
    if len(report["trials"]) != len(witness["trials"]):
        wrong.append("trials: the witness holds another number of them")
        return wrong, []
    probes = (*PROBES, *(REGISTRY_PROBES if report["registry"] else ()))
    trials = [
        judge_trial(f"trial {n}", said, seen, limits, probes, report["load"]["offered_per_s"])
        for n, (said, seen) in enumerate(zip(report["trials"], witness["trials"], strict=True), 1)
    ]
    return wrong, trials


def worst(trials: Sequence[Trial]) -> dict[str, int]:
    """The largest of each limited figure over the trials the limits hold for."""
    held = [trial.figures for trial in trials if trial.kind != "stale_cut" and trial.figures]
    return {
        figure: max((figures[figure] for figures in held), default=0)
        for figure in ("lost", "loss_ms", "cut_age_ms", "ready_ms")
    }


def _figures(found: Mapping[str, int]) -> str:
    return ", ".join(f"{name} {value:,}" for name, value in found.items())


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Judge a recovery drill's report.")
    parser.add_argument("report", type=Path)
    parser.add_argument("--witness", type=Path, required=True)
    parser.add_argument("--witness-sha256", help="the hash the witness's custodian kept")
    parser.add_argument("--profile", choices=tuple(PROFILES), required=True)
    parser.add_argument("--deployment", required=True, help="the id it was enrolled under")
    parser.add_argument("--release", required=True, help="the version drilled, e.g. 0.6.0")
    parser.add_argument("--package", required=True, help="the release's wheel, sha256:...")
    parser.add_argument("--image", required=True, help="the image drilled, sha256:...")
    parser.add_argument("--require-live", action="store_true")
    args = parser.parse_args(argv)
    expected = Expected(
        profile=args.profile,
        deployment=args.deployment,
        release=args.release,
        package=args.package,
        image=args.image,
        live=args.require_live,
        witness_sha256=args.witness_sha256,
    )
    try:
        wrong, trials = judge(
            read(args.report, REPORT_BYTES), read(args.witness, WITNESS_BYTES), expected
        )
    except Refused as refused:
        print(f"refused: {refused}")
        return 1
    for line in wrong:
        print(f"refused: {line}")
    for trial in trials:
        verdict = "invalid" if trial.invalid else "failed" if trial.failed else "passed"
        print(f"{trial.name} ({trial.kind}): {verdict}; {_figures(trial.figures)}")
        for reason in trial.invalid:
            print(f"  invalid: {reason}")
        for reason in trial.failed:
            print(f"  failed: {reason}")
    print(f"worst: {_figures(worst(trials))}")
    refused_at_all = bool(wrong) or any(trial.invalid or trial.failed for trial in trials)
    print("refused" if refused_at_all else "accepted")
    return int(refused_at_all)


if __name__ == "__main__":
    sys.exit(main())
