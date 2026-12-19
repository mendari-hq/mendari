# SPDX-License-Identifier: Apache-2.0
"""The replay corpus (`tests/vectors/replay/`, ADR-0040 "A corpus with every release").

    uv run python scripts/replay_corpus.py --check
    uv run python scripts/replay_corpus.py --make candidate --wheel W --python 3.11 --python 3.12
    uv run python scripts/replay_corpus.py --make 0.6.0 --wheel W --sha256 D --python 3.11 ...
    uv run python scripts/replay_corpus.py --compare 0.6.0 --wheel W --sha256 D --python 3.11 ...

A set is the records one Mendari wrote. `0.5.2/` is the legacy set: that release's records as it
stored them, taken from its committed observation (`tests/contracts/decisions-0.5.2.json`), each
bound to the digest its creation event chained, and one refusal, a legacy record with a replay
member it may not have. Every other set is made by a built wheel, installed alone with the locked
dependencies, whose own engine decides each case into a real store in PHI mode `hash`
(`scripts/replay_corpus_writer.py`): the demo's 600 cases, the phase-1 trial's order-sensitive
cases under the hash seeds 0 and 2, and fixtures that between them hold every reason code, cause,
cap and omission code a member may, for each arithmetic profile. That is at least one record for
each, not one for each combination, so a check that passes says no more than that these records
decide as they did. `candidate/` is this tree's, unreleased and unfrozen. A set named by a version
is that release's, and is frozen: it may be made again only until that release is tagged.

`--check` holds the index to `INDEX_SHA256`, the files to the index and the folder to both;
refuses input text, a note, a salt or a token; holds every frozen set to the previous release
tag; makes the legacy set again from its observation; and replays every case through the
installed `mendari audit replay`. What each must give is written here from the specification
(`docs/spec/replay.md` and ADR-0040), never by calling `mendari.core.replay`: the historical
result of a member is its recorded observation, and a candidate on another profile differs only
by what the two reducers, written out below from the ADR, give. Any policy change is refused.

`--make SET` makes a set from a wheel and writes it, and `--compare SET` makes it and requires the
committed bytes. Each `--python` (this one if none is given) is an interpreter, as `uv venv`
takes it, and makes its own profile's files. A whole set needs both profiles; `--partial`
compares the files one interpreter makes. A released set takes the wheel's `--sha256` too, which
is checked before anything is installed. `--make VERSION` writes that release's frozen set in
place of `candidate/`. `--compare current` is the candidate where there is one, and the wheel's
own version's set otherwise.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "src"), str(ROOT)]  # tests: the legacy set's refused member

FOLDER = ROOT / "tests" / "vectors" / "replay"
LEGACY = "0.5.2"
CANDIDATE = "candidate"
# What 0.5.2 was observed to store, kept when the release tested against became a later one
# (`tests/contracts/README.md`), by the digest its reviewed index held.
OBSERVATION = ROOT / "tests" / "contracts" / f"decisions-{LEGACY}.json"
OBSERVATION_SHA256 = "7088be062c0620e653c58624bb7abd64b7c8a4dc065c511fefd9940a2dedbc0f"
WRITER = Path(__file__).with_name("replay_corpus_writer.py")
# The index's own digest. Making a set prints the new one to set here.
INDEX_SHA256 = "d61a66a6530e420ccce5b7dbb3fb9ef018f618f5fcec46cc8f4aa2051dae3e9a"
FORMAT = "mendari.replay-corpus/2"
RECORD = "mendari.decision-record/2"
LEFT, COMPENSATED = "left64/1", "compensated64/1"
PROFILES = (LEFT, COMPENSATED)
SEEDS = (0, 2)
# What every member of one set shares: a set is of one release.
ONE_OF = ("format", "policy", "spec", "engine")
LEGACY_CASES = ("auto", "refused", "review", "shadow")
REFUSAL = "legacy-with-member"
TRIAL = ("filled", "below", "stacked", "shadow")
# The fixtures, and what each must be decided as, written from the policy's specification
# (`docs/spec/agent-manifest.md`, the ADRs `core/policy.py` names) and not read from a run: its
# outcome, then the code of each reason in order. So a case whose stop never applied is refused
# when the set is made. Every code a member may hold is here (`test_replay_corpus.py`), and each
# cap is somewhere the only thing that stops automation. A case's name keeps its meaning: a
# released set is held to this table too, for each case it has in common with it.
FIXTURES: Mapping[str, str | None] = {
    "ordinal-zero": "HUMAN_REVIEW rule label",
    "pre-policy-refused": "BLOCK refused",
    "pre-policy-unreadable": "ABSTAIN unreadable",
    "provider-failed": "ABSTAIN absent",
    "provider-capped": "HUMAN_REVIEW rule calibration_cap repeat_cap check_cap",
    "on-hold": "HUMAN_REVIEW rule hold",
    "after-held": "HUMAN_REVIEW rule label workflow_waits",
    "omitted-bounds": None,
    "omitted-no-basis": None,
    "auto-at-threshold": "AUTO auto",
    "auto-under-threshold": "HUMAN_REVIEW review",
    "review-at-threshold": "HUMAN_REVIEW review",
    "review-under-threshold": "ABSTAIN below_review action_effect",
    "label-threshold": "HUMAN_REVIEW review",
    "label-at-threshold": "AUTO auto",
    "label-never": "HUMAN_REVIEW auto label",
    "rule-bounds": "HUMAN_REVIEW rule",
    "rule-under-confidence": "AUTO auto",
    "rule-over-score": "AUTO auto",
    "rule-noted": "HUMAN_REVIEW rule translated limit canned",
    "rule-abstains": "ABSTAIN rule",
    "no-recommendation": "ABSTAIN rule recommendation",
    "absent": "ABSTAIN absent",
    "failure-elsewhere": "HUMAN_REVIEW auto provider",
    "failure-partial": "HUMAN_REVIEW auto provider",
    "cap-calibration": "HUMAN_REVIEW auto calibration_cap",
    "cap-repeat": "HUMAN_REVIEW auto repeat_cap",
    "cap-check": "HUMAN_REVIEW auto check_cap",
    "variant-other": "HUMAN_REVIEW auto variant",
    "variant-required": "AUTO auto",
    "risk-1": "AUTO auto",
    "risk-2": "HUMAN_REVIEW auto risk",
    "risk-2-approved": "AUTO auto governance",
    "risk-2-refused": "HUMAN_REVIEW auto risk",
    "risk-3": "HUMAN_REVIEW auto risk",
    "risk-3-approved": "AUTO auto governance",
    "risk-4-approved": "HUMAN_REVIEW auto risk",
    "site-code": "HUMAN_REVIEW auto translated",
    "not-offered": "HUMAN_REVIEW auto limit",
    "canned": "HUMAN_REVIEW auto canned",
    "canned-uncapped": "AUTO auto",
    "hold-operator": "HUMAN_REVIEW auto hold",
    "hold-unavailable": "HUMAN_REVIEW auto hold",
    "over-quota": "HUMAN_REVIEW auto hold",
    "origin-unapproved": "HUMAN_REVIEW auto hold",
    "origin-unapproved-words": "HUMAN_REVIEW auto hold action_free_text",
    "origin-unavailable": "HUMAN_REVIEW auto hold",
    "origin-withdrawn": "HUMAN_REVIEW auto hold",
    "origin-untrusted": "HUMAN_REVIEW auto hold",
    "origin-unknown": "HUMAN_REVIEW auto hold",
    "block-stands": "BLOCK rule calibration_cap",
    "block-site-code": "HUMAN_REVIEW rule translated_block translated",
    "block-not-offered": "HUMAN_REVIEW rule limited_block limit",
    "block-canned": "HUMAN_REVIEW rule canned_block canned",
    "block-unapproved": "HUMAN_REVIEW rule unapproved_block",
    "action-undeclared": "HUMAN_REVIEW auto action_undeclared",
    "action-invalid": "HUMAN_REVIEW auto action_invalid",
    "action-composite": "HUMAN_REVIEW auto action_composite",
    "action-disabled": "HUMAN_REVIEW auto action_disabled",
    "action-disabled-draft": "HUMAN_REVIEW auto action_disabled",
    "action-order": "HUMAN_REVIEW auto action_effect",
    "action-free-text": "HUMAN_REVIEW auto action_free_text",
    "action-disputed": "AUTO auto",
    "actions-released": "AUTO auto",
    "actions-held": "HUMAN_REVIEW review action_effect",
    "other-version": "AUTO auto",
    "after-settled": "AUTO auto",
    "after-blocked": "HUMAN_REVIEW auto workflow_blocked",
    "after-other": "HUMAN_REVIEW auto workflow_other",
    "block-after-blocked": "BLOCK rule workflow_blocked",
    "other-waits-1": "HUMAN_REVIEW review",
    "other-waits-2": "HUMAN_REVIEW review workflow_waits",
    "other-waits-3": "HUMAN_REVIEW review" + " workflow_waits" * 2,
    "other-waits-4": "HUMAN_REVIEW review" + " workflow_waits" * 3,
    "after-many-waiting": "HUMAN_REVIEW auto"
    + " workflow_waits" * 3
    + " workflow_waits_more"
    + " workflow_other" * 3
    + " workflow_other_more",
    "many-blocked-2": "BLOCK rule workflow_blocked",
    "many-blocked-3": "BLOCK rule" + " workflow_blocked" * 2,
    "many-blocked-4": "BLOCK rule" + " workflow_blocked" * 3,
    "after-many-blocked": "HUMAN_REVIEW auto" + " workflow_blocked" * 3 + " workflow_blocked_more",
    "shadow-automates": "HUMAN_REVIEW auto hold",
    "shadow-after-automates": "HUMAN_REVIEW auto hold",
    "shadow-on-hold": "HUMAN_REVIEW auto hold",
    "pre-policy-noted": "BLOCK refused unreadable limit workflow_blocked",
    "pre-policy-unread-noted": "ABSTAIN unreadable limit workflow_blocked",
    "every-stop": "HUMAN_REVIEW auto translated limit canned hold calibration_cap repeat_cap "
    "check_cap action_effect action_free_text",
}
# The branch a fixture is stored with, where it is not `policy`, and the two omission codes.
BRANCHES = {
    "pre-policy-refused": "refused",
    "pre-policy-unreadable": "unreadable",
    "pre-policy-noted": "refused",
    "pre-policy-unread-noted": "unreadable",
}
OMITTED = {"omitted-bounds": "bounds", "omitted-no-basis": "no_basis"}
DEMO_CASES = 600
# A frozen set of a release tag that this tree does not hold, by that tag, with the reason. Nothing
# else of a tag's frozen sets may be changed or missing.
RETIRED = {
    "v0.5.2": {
        "0.5.1": "the legacy set of the release before, replaced by 0.5.2's when the predecessor "
        "pin moved (ADR-0028: only the latest release is tested against)"
    }
}
# The trial case whose deciding rule compares a probability mass with its inclusive minimum
# (rule 1 at 0.6000000000000001), and the ordered fields a decision that moves between AUTO and
# ABSTAIN differs in (`notes/plans/e6-replay-trial.md`): every observed field the two outcomes
# give differently, in the observation's field order.
DECIDED_BY_MASS = {"below": 1}
MOVED = [
    "outcome",
    "recommendation",
    "priority",
    "rule",
    "fallback",
    "review",
    "reasons",
    "outputs",
    "actions",
]
# Keys no case may hold, and words none of its text may (case ignored): input text, notes, salts,
# secrets, the engine's credentials (`ohk_` keys, `mat_` tokens, a bearer), and the mark every
# private text of the writer's own cases holds. A record's `input` must be null and its evidence
# empty.
FORBIDDEN_KEYS = frozenset(
    {"body", "message", "note", "note_ref", "salt", "secret", "text", "token", "subject"}
)
FORBIDDEN_WORDS = (
    "salt",
    "secret",
    "password",
    "note_ref",
    "ohk_",
    "mat_",
    "bearer",
    "corpus-private",
)
# The files of the folder that are documentation, not cases.
README = "README.md"
INDEX = "index.json"
EXPECTED = "expected.json"
VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")
INSTALL_SECONDS = 900

Files = dict[str, bytes]
Runner = Callable[[Sequence[str]], tuple[int, str]]


class CorpusError(Exception):
    """The corpus does not hold: a closed description, never a case's content."""


def slug(profile: str) -> str:
    return profile.replace("/", "-")


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _canonical(value: Any) -> str:
    from mendari.core.canonical import canonical

    return canonical(value)


def _pretty(value: Any) -> bytes:
    return (json.dumps(value, indent=2, sort_keys=True, ensure_ascii=True) + "\n").encode()


# The two reducers, from ADR-0040 ("Exact arithmetic and one policy"), apart from the engine's.


def left64(terms: Sequence[float]) -> float:
    total = 0.0
    for term in terms:
        total += term
    return total


def compensated64(terms: Sequence[float]) -> float:
    hi = lo = 0.0
    for x in terms:
        t = hi + x
        lo += (hi - t) + x if abs(hi) >= abs(x) else (x - t) + hi
        hi = t
    return hi + lo if lo != 0.0 else hi


REDUCERS = {LEFT: left64, COMPENSATED: compensated64}


def _real(bits: str) -> float:
    import struct

    value: float = struct.unpack(">d", bytes.fromhex(bits))[0]
    return value


def _bits(value: float) -> str:
    import struct

    return struct.pack(">d", value).hex()


def profile_of(implementation: str, major: int, minor: int) -> str:
    """The profile an interpreter's built-in sum is, as the ADR measured it."""
    if (implementation, major) == ("cpython", 3) and minor in (11, 12, 13):
        return LEFT if minor == 11 else COMPENSATED
    raise CorpusError("the corpus is made and checked on CPython 3.11, 3.12 or 3.13")


def target_profile() -> str:
    return profile_of(sys.implementation.name, *sys.version_info[:2])


def _masses(member: Mapping[str, Any], profile: str) -> list[tuple[int, str, str]]:
    """Each rule's (position, recorded mass, mass under `profile`) where a mass is recorded."""
    evaluation = member["facts"]["evaluation"]
    if evaluation is None:
        return []
    vectors = {
        answer["question"]: {item["label"]: _real(item["p"]) for item in answer["probabilities"]}
        for answer in evaluation["answers"]
    }
    found = []
    for i, rule in enumerate(evaluation["rules"]):
        if rule["mass"] is None:
            continue
        terms = [vectors[rule["question"]].get(label, 0.0) for label in rule["order"]]
        found.append((i, rule["mass"], _bits(REDUCERS[profile](terms))))
    return found


def expected_record(case: str, record: Mapping[str, Any], digest: str) -> dict[str, Any]:
    """What a stored record must give, from the specification: its recorded observation
    historically, and for each target profile the runtime differences its masses give. A record
    with no member says by its code why, and is never read as replayed."""
    member = record["policy_replay"]
    branch = member["branch"]
    if case in OMITTED:
        if member != {
            "format": member["format"],
            "branch": "unavailable",
            "code": OMITTED[case],
        }:
            raise CorpusError(f"{case}: not stored as {OMITTED[case]}")
        return {"status": "unavailable", "code": OMITTED[case], "record_sha256": digest}
    if branch != BRANCHES.get(case, "policy"):
        raise CorpusError(f"{case}: stored under another branch than its own")
    observed = member["observed"]
    decided = " ".join([observed["outcome"], *(step["code"] for step in observed["reasons"])])
    if decided != (FIXTURES.get(case) or decided):
        raise CorpusError(f"{case}: not decided as the specification says")
    for _, recorded, again in _masses(member, member["arithmetic"]):
        if recorded != again:
            raise CorpusError(f"{case}: a saved mass is not its profile's reduction")
    runtime = {}
    for target in PROFILES:
        masses = _masses(member, target)
        changed = [f"rules[{i}].mass" for i, recorded, again in masses if recorded != again]
        moved: list[str] = []
        if case in DECIDED_BY_MASS:
            rule = DECIDED_BY_MASS[case]
            minimum = _real(member["facts"]["evaluation"]["rules"][rule]["min_probability"])
            recorded, again = next((r, a) for i, r, a in masses if i == rule)
            if (_real(recorded) >= minimum) != (_real(again) >= minimum):
                moved = MOVED
        runtime[target] = moved + changed
    status = "same" if branch == "policy" else "no_policy"
    return {"status": status, "branch": branch, "runtime": runtime, "record_sha256": digest}


# What each set is made of.


def legacy_files() -> Files:
    """The released records as stored (their canonical bytes), each checked against the digest
    its creation event chained, the refusal and what each must give."""
    from tests.test_policy_replay import member

    raw = OBSERVATION.read_bytes()
    if sha256(raw) != OBSERVATION_SHA256:
        raise CorpusError(f"{LEGACY}: the observation it is made from has changed")
    observed = json.loads(raw)["cases"]
    files: Files = {}
    expected: dict[str, Any] = {}
    for case in LEGACY_CASES:
        record = observed[case]["record"]
        data = _canonical(record).encode()
        created = next(e for e in observed[case]["events"] if e["kind"] == "decision.created")
        digest = created["payload"]["record_sha256"]
        if sha256(data) != digest:
            raise CorpusError(f"{LEGACY}/{case}: not the record its event chained")
        files[f"{LEGACY}/{case}.json"] = data + b"\n"
        expected[case] = {"status": "legacy", "exit": 2, "record_sha256": digest}
    # A legacy record may never carry a member: refused, never read as replayable.
    # The synthetic refusal belongs to the frozen set even when the candidate version moves.
    refusal = {**observed["auto"]["record"], "policy_replay": {**member(), "engine": LEGACY}}
    files[f"{LEGACY}/{REFUSAL}.json"] = _canonical(refusal).encode() + b"\n"
    expected[REFUSAL] = {"status": "invalid", "exit": 2}
    files[f"{LEGACY}/{EXPECTED}"] = _pretty({"cases": expected})
    return files


def _name(set_name: str, profile: str, file: str) -> str:
    return f"{set_name}/{slug(profile)}/{file}.jsonl"


def names_of(set_name: str, profiles: Sequence[str] = PROFILES) -> list[str]:
    """Every file of records a set made by a wheel holds."""
    files = ("demo", "fixtures", *(f"seed-{seed}" for seed in SEEDS))
    return [_name(set_name, profile, file) for profile in profiles for file in files]


def _profile(name: str) -> str:
    return name.split("/")[1].replace("-", "/", 1)


def _lines(data: bytes) -> list[bytes]:
    if not data.endswith(b"\n"):
        raise CorpusError("a file of records ends with one LF")
    return data[:-1].split(b"\n")


def demo_ids() -> list[str]:
    data = (ROOT / "agents/portal-message-agent/data/test.jsonl").read_bytes()
    return [str(json.loads(line)["id"]) for line in data.splitlines()]


def _cases(name: str, demo: Sequence[str]) -> list[str]:
    file = name.rpartition("/")[2]
    if file == "demo.jsonl":
        return list(demo)
    return list(FIXTURES if file == "fixtures.jsonl" else TRIAL)


def described(files: Mapping[str, bytes]) -> dict[str, Any]:
    """What a set's records declare and cover. One set is one release's: records of two
    engines, policies, specifications or formats are refused."""
    found: dict[str, set[str]] = {key: set() for key in (*ONE_OF, "arithmetic")}
    branches: Counter[str] = Counter()
    reasons: Counter[str] = Counter()
    caps: Counter[str] = Counter()
    codes: Counter[str] = Counter()
    causes: Counter[str] = Counter()
    for name, data in files.items():
        if not name.endswith(".jsonl"):
            continue
        for line in _lines(data):
            member = json.loads(line)["policy_replay"]
            branches[member["branch"]] += 1
            if "code" in member:
                codes[member["code"]] += 1
                continue
            for key, seen in found.items():
                seen.add(member[key])
            for step in member["observed"]["reasons"]:
                reasons[step["code"]] += 1
                causes.update(step.get("causes", ()))
            evaluation = member["facts"]["evaluation"]
            caps.update(cap["kind"] for cap in (evaluation or {}).get("caps", []))
    for key in ONE_OF:
        if len(found[key]) > 1:
            raise CorpusError(f"the records are of more than one {key}")
    return {
        "record": RECORD,
        "revisions": {key: sorted(seen) for key, seen in found.items()},
        "coverage": {
            "branches": dict(sorted(branches.items())),
            "omissions": dict(sorted(codes.items())),
            "reasons": dict(sorted(reasons.items())),
            "causes": dict(sorted(causes.items())),
            "caps": dict(sorted(caps.items())),
        },
    }


def expected_of(files: Mapping[str, bytes], ids: Mapping[str, Sequence[str]]) -> bytes:
    """What every record of a set must give, from the records and the specification."""
    expected: dict[str, Any] = {}
    for name in sorted(files):
        if name.endswith(".jsonl"):
            expected[name] = {
                case: expected_record(case, json.loads(line), sha256(line))
                for case, line in zip(ids[name], _lines(files[name]), strict=True)
            }
    return _pretty({"cases": expected})


def entry_of(files: Mapping[str, bytes], *, frozen: bool) -> dict[str, Any]:
    """A set's entry of the index."""
    demo = demo_ids()
    listed = {}
    for name in sorted(files):
        if name.endswith(f"/{EXPECTED}"):
            cases = []
        elif name.startswith(f"{LEGACY}/"):
            cases = [name.removeprefix(f"{LEGACY}/").removesuffix(".json")]
        else:
            cases = _cases(name, demo)
        listed[name] = {"sha256": sha256(files[name]), "cases": cases}
    entry: dict[str, Any] = {"files": listed, "frozen": frozen}
    if not any(name.startswith(f"{LEGACY}/") for name in files):
        entry.update(described(files))
    return entry


# Making a set, with a wheel.


@dataclass(frozen=True)
class Wheel:
    """A built wheel: its file's name, its version, its bytes and their digest."""

    name: str
    version: str
    data: bytes
    sha256: str


def wheel_of(path: Path, digest: str | None) -> Wheel:
    """The wheel at `path`, read once: what is checked is what is installed."""
    found = re.fullmatch(rf"mendari-({VERSION.pattern})-py3-none-any\.whl", path.name)
    if found is None:
        raise CorpusError("not a wheel of Mendari, by its file's name")
    try:
        data = path.read_bytes()
    except OSError:
        raise CorpusError("the wheel cannot be read") from None
    if digest is not None and sha256(data) != digest.removeprefix("sha256:"):
        raise CorpusError("the wheel is not the one whose sha256 was given: nothing was installed")
    return Wheel(path.name, found[1], data, sha256(data))


def _ran(command: Sequence[str], what: str, **options: Any) -> bytes:
    done = subprocess.run(command, capture_output=True, check=False, **options)
    if done.returncode:
        said = done.stderr.decode(errors="replace")[-2000:]
        raise CorpusError(f"{what} failed ({done.returncode}): {said}")
    return bytes(done.stdout)


def _outside() -> dict[str, str]:
    """This process's environment without its Python's: uv's, to make another's."""
    dropped = ("VIRTUAL_ENV", "PYTHONPATH", "PYTHONHOME", "PYTHONHASHSEED")
    return {name: value for name, value in os.environ.items() if name not in dropped}


def environment(wheel: Wheel, python: str, folder: Path) -> Path:
    """An environment of `python` that holds the wheel and the locked dependencies, each by the
    lock's hash, and nothing of this repository. Returns its interpreter."""
    uv = shutil.which("uv")
    if uv is None:
        raise CorpusError("uv is not on PATH: the wheel is installed with it")
    folder.mkdir(parents=True)
    options: dict[str, Any] = {"env": _outside(), "timeout": INSTALL_SECONDS}
    locked = folder / "requirements.txt"
    export = ["export", "--quiet", "--frozen", "--no-dev", "--no-emit-project"]
    locked.write_bytes(_ran([uv, *export], "reading the lock", cwd=ROOT, **options))
    path = folder / wheel.name
    path.write_bytes(wheel.data)
    venv = folder / "venv"
    made = ["venv", "--quiet", "--no-config", "--no-project", "--python", python, str(venv)]
    _ran([uv, *made], f"an environment of {python}", cwd=folder, **options)
    interpreter = venv / "bin" / "python"
    pip = [uv, "pip", "install", "--quiet", "--no-config", "--python", str(interpreter)]
    needs = ["--require-hashes", "--no-build", "-r", str(locked)]
    _ran([*pip, *needs], "installing the locked dependencies", cwd=folder, **options)
    _ran([*pip, "--no-deps", str(path)], "installing the wheel", cwd=folder, **options)
    return interpreter


Emitted = tuple[dict[str, Any], list[dict[str, Any]]]


def emitted(interpreter: Path, seed: int, home: Path) -> Emitted:
    """What the wheel in `interpreter`'s environment writes under one hash seed. The process has
    none of this one's settings and a home of its own; `-P -s` keep this repository and the
    user's packages out of what it imports (`-I` would drop the hash seed too)."""
    home.mkdir(parents=True, exist_ok=True)
    child = {
        "PATH": os.environ.get("PATH", os.defpath),
        "HOME": str(home),
        "TMPDIR": str(home),
        "MENDARI_CONFIG_DIR": str(home / "config"),
        "MENDARI_CACHE_DIR": str(home / "cache"),
        "PYTHONHASHSEED": str(seed),
    }
    command = [str(interpreter), "-B", "-P", "-s", str(WRITER)]
    out = _ran(command, "writing the records", env=child, cwd=home, timeout=600)
    head, *rows = (json.loads(line) for line in out.splitlines())
    return head, rows


def _of_one(head: Mapping[str, Any], rows: Sequence[Mapping[str, Any]], seed: int) -> Files:
    """One run's files, by name within its profile, once what ran is what was asked for, its
    store verifies and its own scan replays every record but the two it may not."""
    if head["profile"] != profile_of(*head["python"]) or head["seed"] != str(seed):
        raise CorpusError("the records were written on another arithmetic or hash seed")
    demo = demo_ids()
    wanted = {"demo": demo, "seed": list(TRIAL), "fixtures": list(FIXTURES)}
    files: dict[str, list[bytes]] = {file: [] for file in wanted}
    cases: dict[str, list[str]] = {file: [] for file in wanted}
    for row in rows:
        line = row["record"].encode()
        if sha256(line) != row["record_sha256"]:
            raise CorpusError(f"{row['case']}: not the record its event chained")
        files[row["file"]].append(line + b"\n")
        cases[row["file"]].append(row["case"])
    if cases != wanted:
        raise CorpusError("the wheel's cases are not the corpus's")
    total = len(rows)
    counts = {
        "same": total - len(BRANCHES) - len(OMITTED),
        "no_policy": len(BRANCHES),
        "unavailable": len(OMITTED),
    }
    if head["store"] != {"verified": True, "decisions": total, "scan": counts}:
        raise CorpusError("the wheel's own store does not verify, or does not replay its records")
    joined = {file: b"".join(lines) for file, lines in files.items()}
    joined[f"seed-{seed}"] = joined.pop("seed")
    return joined


def made(wheel: Wheel, pythons: Sequence[str], set_name: str) -> Files:
    """The set's files of records that `wheel` writes on each of `pythons`, under each hash seed.
    Two runs that make one file must make the same bytes."""
    files: Files = {}
    with tempfile.TemporaryDirectory(prefix="mendari-corpus-") as scratch:
        for n, python in enumerate(pythons):
            folder = Path(scratch).resolve() / str(n)
            interpreter = environment(wheel, python, folder)
            for seed in SEEDS:
                head, rows = emitted(interpreter, seed, folder / f"home-{seed}")
                if head["engine"] != wheel.version:
                    raise CorpusError("the wheel installed is not the version its name says")
                for file, data in _of_one(head, rows, seed).items():
                    name = _name(set_name, head["profile"], file)
                    if files.setdefault(name, data) != data:
                        raise CorpusError(f"{name}: two runs of the wheel wrote other bytes")
    return files


def _ids(files: Mapping[str, bytes]) -> dict[str, list[str]]:
    demo = demo_ids()
    return {name: _cases(name, demo) for name in files if name.endswith(".jsonl")}


def _released(set_name: str, wheel: Wheel, digest: str | None) -> None:
    """A release's set is made by that release's wheel, named by its digest."""
    if not VERSION.fullmatch(set_name):
        raise CorpusError(f"a set is named {CANDIDATE} or by a release's version")
    if set_name != wheel.version:
        raise CorpusError(f"the wheel is {wheel.version}'s, not {set_name}'s")
    if digest is None:
        raise CorpusError("a release's set takes the wheel's --sha256")


def _unreleased(set_name: str, root: Path) -> None:
    """A release's set may be made, and made again while its release commit still changes, until
    that release's tag: from then on it is only compared. A clone without the release tags cannot
    tell, and makes none."""
    previous_tag(root)
    if set_name == LEGACY or _git(root, "tag", "--list", f"v{set_name}").strip():
        raise CorpusError(f"{set_name} is released and frozen: compare the wheel with it instead")


def make(
    set_name: str,
    path: Path,
    digest: str | None,
    pythons: Sequence[str],
    folder: Path = FOLDER,
    root: Path = ROOT,
) -> str:
    """Write the set that the wheel at `path` makes, every other set left as it is but the
    candidate, which a release's set replaces. Returns the index's digest, to set in
    `INDEX_SHA256`."""
    wheel = wheel_of(path, digest)
    if set_name != CANDIDATE:
        _released(set_name, wheel, digest)
        _unreleased(set_name, root)
    index = json.loads((folder / INDEX).read_bytes())
    kept = {name: e for name, e in index["sets"].items() if name not in (set_name, CANDIDATE)}
    files: Files = {}
    for entry in kept.values():
        for name, item in entry["files"].items():
            files[name] = (folder / name).read_bytes()
            if sha256(files[name]) != item["sha256"]:
                raise CorpusError(f"{name}: not the file the index lists")
    new = made(wheel, pythons, set_name)
    if set(new) != set(names_of(set_name)):
        raise CorpusError("a set is of both profiles: give an interpreter of each with --python")
    new[f"{set_name}/{EXPECTED}"] = expected_of(new, _ids(new))
    for name, data in new.items():
        _private(name, data)
    kept[set_name] = entry_of(new, frozen=set_name != CANDIDATE)
    doc = {
        "format": FORMAT,
        "readme_sha256": sha256((folder / README).read_bytes()),
        "sets": kept,
    }
    _canonical(doc)  # closed, finite and sorted as every other document
    written = _pretty(doc)
    for old in folder.rglob("*"):
        if old.is_file() and old.name != README:
            old.unlink()
    for name, data in {**files, **new, INDEX: written}.items():
        target = folder / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    for old in sorted(folder.iterdir()):
        if old.is_dir() and old.name not in kept:
            shutil.rmtree(old)
    return sha256(written)


def current(index: Mapping[str, Any], version: str) -> str:
    """The set this tree's wheel writes: the candidate, or after a release, until the next change
    to what a record holds, the release's own."""
    return CANDIDATE if CANDIDATE in index["sets"] else version


def compare(
    set_name: str,
    path: Path,
    digest: str | None,
    pythons: Sequence[str],
    *,
    partial: bool = False,
    folder: Path = FOLDER,
    index_sha256: str | None = None,
) -> dict[str, Any]:
    """Make a committed set again with the wheel at `path` and require the same bytes."""
    index, files = verified(folder, index_sha256 or INDEX_SHA256)
    wheel = wheel_of(path, digest)
    if set_name == "current":
        set_name = current(index, wheel.version)
    elif set_name != CANDIDATE:
        _released(set_name, wheel, digest)
    if set_name not in index["sets"] or set_name == LEGACY:
        raise CorpusError(f"the corpus holds no set that a wheel of {wheel.version} made")
    again = made(wheel, pythons, set_name)
    for name, data in sorted(again.items()):
        if files.get(name) != data:
            raise CorpusError(f"{name}: not what the wheel writes")
    if not partial and set(again) != set(names_of(set_name)):
        raise CorpusError("the whole set needs both profiles: an interpreter of each, by --python")
    return {"set": set_name, "wheel": wheel.name, "sha256": wheel.sha256, "same": sorted(again)}


# Checking.


def _inventory(folder: Path) -> set[str]:
    return {
        path.relative_to(folder).as_posix()
        for path in folder.rglob("*")
        if path.is_file() and path.name != ".DS_Store"
    }


def _private(name: str, data: bytes) -> None:
    """No input text, note, salt or token: by key, by word and by the demo's own messages, in
    every case and expectation, as written and as decoded."""
    strings: set[str] = set()

    def walk(value: Any) -> None:
        if isinstance(value, str):
            strings.add(value)
        elif isinstance(value, dict):
            for key, inner in value.items():
                if key in FORBIDDEN_KEYS:
                    raise CorpusError(f"{name}: holds a key the corpus never holds")
                if key == "input" and inner is not None:
                    raise CorpusError(f"{name}: holds an input")
                if key == "evidence" and inner:
                    raise CorpusError(f"{name}: holds evidence")
                strings.add(key)
                walk(inner)
        elif isinstance(value, list):
            for inner in value:
                walk(inner)

    if name.endswith(README):
        strings.add(data.decode())
    else:
        lowered = data.decode().lower()
        if any(word in lowered for word in FORBIDDEN_WORDS):
            raise CorpusError(f"{name}: holds a word the corpus never holds")
        for line in _lines(data) if name.endswith(".jsonl") else [data]:
            walk(json.loads(line))
        # A `\u` escape would hide a word from the bytes alone.
        if any(word in text.lower() for text in strings for word in FORBIDDEN_WORDS):
            raise CorpusError(f"{name}: holds a word the corpus never holds")
    held = "\n".join(sorted(strings))
    if any(text in held for text in _demo_texts()):
        raise CorpusError(f"{name}: holds a demo message's text")


_TEXTS: list[str] = []


def _demo_texts() -> list[str]:
    """What the demo's messages say."""

    def texts(value: Any) -> Iterator[str]:
        if isinstance(value, str) and len(value) >= 12:
            yield value
        elif isinstance(value, dict):
            for inner in value.values():
                yield from texts(inner)

    if not _TEXTS:
        data = (ROOT / "agents/portal-message-agent/data/test.jsonl").read_bytes()
        for line in data.splitlines():
            _TEXTS.extend(texts(json.loads(line)["input"]))
    return _TEXTS


def verified(folder: Path, index_sha256: str) -> tuple[dict[str, Any], Files]:
    """The index and every file, each against its digest, and the folder's inventory."""
    index_bytes = (folder / INDEX).read_bytes()
    if sha256(index_bytes) != index_sha256:
        raise CorpusError("the index is not the one pinned")
    index = json.loads(index_bytes)
    if index.get("format") != FORMAT or LEGACY not in index["sets"]:
        raise CorpusError("the index is not a replay corpus index")
    for set_name, entry in index["sets"].items():
        if entry["frozen"] is not (set_name != CANDIDATE):
            raise CorpusError("every set but the candidate is frozen, and the candidate is not")
        if any(name.split("/")[0] != set_name for name in entry["files"]):
            raise CorpusError(f"{set_name}: lists a file of another set")
        if set_name != LEGACY and set(entry["files"]) != {
            *names_of(set_name),
            f"{set_name}/{EXPECTED}",
        }:
            raise CorpusError(f"{set_name}: not a whole set")
    listed = {name for entry in index["sets"].values() for name in entry["files"]}
    if _inventory(folder) != listed | {INDEX, README}:
        raise CorpusError("the folder holds files the index does not list, or lacks some")
    readme = (folder / README).read_bytes()
    if sha256(readme) != index["readme_sha256"]:
        raise CorpusError("README.md is not the one indexed")
    files: Files = {}
    for entry in index["sets"].values():
        for name, item in entry["files"].items():
            data = (folder / name).read_bytes()
            if sha256(data) != item["sha256"]:
                raise CorpusError(f"{name}: not the file the index lists")
            files[name] = data
    for name, data in {**files, README: readme}.items():
        _private(name, data)
    for set_name, entry in index["sets"].items():
        if set_name != LEGACY:
            _whole(set_name, entry, {name: files[name] for name in entry["files"]})
    return index, files


def _whole(set_name: str, entry: Mapping[str, Any], files: Files) -> None:
    """A set made by a wheel: each listed case is there once, as a canonical record of this
    format and of its folder's profile, and the index and `expected.json` say what they are."""
    ids = {name: item["cases"] for name, item in entry["files"].items()}
    for name, cases in ids.items():
        if not name.endswith(".jsonl"):
            continue
        if len(set(cases)) != len(cases):
            raise CorpusError(f"{name}: a case id is listed twice")
        if set_name == CANDIDATE:  # a released set keeps the cases it was made with
            fixed = _cases(name, ())
            if (cases != fixed) if fixed else (len(cases) != DEMO_CASES):
                raise CorpusError(f"{name}: its cases are not the corpus's")
        lines = _lines(files[name])
        if len(lines) != len(cases):
            raise CorpusError(f"{name}: its records are not its listed cases")
        seen = set()
        for line in lines:
            record = json.loads(line)
            if _canonical(record).encode() != line or record.get("record_format") != RECORD:
                raise CorpusError(f"{name}: a record is not canonical, or of another format")
            if record["policy_replay"].get("arithmetic", _profile(name)) != _profile(name):
                raise CorpusError(f"{name}: a record is not of its folder's profile")
            seen.add(record["id"])
        if len(seen) != len(lines):
            raise CorpusError(f"{name}: one decision is there twice")
    if any(entry[key] != value for key, value in described(files).items()):
        raise CorpusError(f"{set_name}: not what the index says its records declare")
    if set_name != CANDIDATE and entry["revisions"]["engine"] != [set_name]:
        raise CorpusError(f"{set_name}: its records are another release's")
    if files[f"{set_name}/{EXPECTED}"] != expected_of(files, ids):
        raise CorpusError(f"{set_name}: {EXPECTED} is not what the specification gives")


def _git(root: Path, *args: str) -> bytes:
    return _ran(["git", "--no-replace-objects", *args], f"git {args[0]}", cwd=root, timeout=60)


def previous_tag(root: Path = ROOT) -> str:
    """The last release tag behind this commit: one that names the commit is this release's."""
    describe = ("describe", "--tags", "--abbrev=0", "--match", "v*")
    own = _git(root, "tag", "--points-at", "HEAD", "--list", "v*").split()
    return _git(root, *describe, "HEAD^" if own else "HEAD").decode().strip()


def unchanged(index: Mapping[str, Any], files: Files, root: Path = ROOT) -> dict[str, Any]:
    """Every set the previous release tag held frozen is here, frozen, with the same files and
    bytes. The tag's files are read from git, so an index and pin made again hide nothing."""
    tag = previous_tag(root)
    where = FOLDER.relative_to(ROOT).as_posix()
    held = _git(root, "ls-tree", "-r", "--name-only", "--full-tree", tag, f"{where}/").decode()
    if f"{where}/{INDEX}" not in held.splitlines():
        return {"tag": tag, "sets": []}
    sets = json.loads(_git(root, "cat-file", "blob", f"{tag}:{where}/{INDEX}"))["sets"]
    retired = RETIRED.get(tag, {})
    same = []
    for set_name in sorted(name for name, entry in sets.items() if entry["frozen"]):
        if set_name in retired:
            continue
        prefix = f"{where}/{set_name}/"
        was = {n.removeprefix(f"{where}/") for n in held.splitlines() if n.startswith(prefix)}
        entry = index["sets"].get(set_name)
        if entry is None or not entry["frozen"] or set(entry["files"]) != was:
            raise CorpusError(f"{set_name}: {tag} froze it, and its files are not all here")
        for name in sorted(was):
            if _git(root, "cat-file", "blob", f"{tag}:{where}/{name}") != files[name]:
                raise CorpusError(f"{name}: changed since {tag} froze it")
        same.append(set_name)
    return {"tag": tag, "sets": same}


def _installed(args: Sequence[str]) -> tuple[int, str]:
    """The installed command line, as an operator runs it."""
    command = shutil.which("mendari", path=str(Path(sys.executable).parent)) or shutil.which(
        "mendari"
    )
    if command is None:
        raise CorpusError("no installed mendari command")
    done = subprocess.run(
        [command, *args], capture_output=True, text=True, check=False, timeout=600
    )
    return done.returncode, done.stdout


def in_process(args: Sequence[str]) -> tuple[int, str]:
    """The same command run in this process (for a monkeypatched candidate)."""
    from mendari.cli import main

    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = main(list(args))
    return code, out.getvalue()


def _replayed_set(
    folder: Path, set_name: str, entry: Mapping[str, Any], runner: Runner, counts: Counter[str]
) -> list[str]:
    """Every record of one set a wheel made, two ways that must agree: each whole record as
    `--record` reads it (the record and its member say one thing), and the members alone, as one
    file, through the command. Returns the cases whose runtime result differs."""
    from mendari.core import replay

    target = target_profile()
    runtime_cases: list[str] = []
    expected = json.loads((folder / set_name / EXPECTED).read_bytes())["cases"]
    for name, cases in sorted(expected.items()):
        records = _lines((folder / name).read_bytes())
        with tempfile.TemporaryDirectory(prefix="mendari-corpus-") as scratch:
            members = Path(scratch) / "members.jsonl"
            members.write_text(
                "".join(_canonical(json.loads(line)["policy_replay"]) + "\n" for line in records)
            )
            code, out = runner(["audit", "replay", "--records", str(members), "--candidate"])
        *rows, summary = [json.loads(line) for line in out.splitlines()] or [{}]
        if not summary.get("rows") == len(rows) == len(records) == len(cases):
            raise CorpusError(f"{name}: not every case was replayed")
        for row, case, line in zip(rows, entry["files"][name]["cases"], records, strict=True):
            want = cases[case]
            whole = json.loads(json.dumps(replay.document(line, candidate=True).public()))
            if {"row": row["row"], **whole} != row:
                raise CorpusError(f"{name} {case}: the record does not replay as its member does")
            omitted = want["status"] == "unavailable"
            runtime = [] if omitted else want["runtime"][target]
            historical = {
                "status": row["status"],
                "branch": row["branch"],
                "differences": row["differences"],
                "source_profile": row["source_profile"],
                "authenticated": row["authenticated"],
            }
            if historical != {
                "status": want["status"],
                "branch": want.get("branch"),
                "differences": [],
                "source_profile": None if omitted else _profile(name),
                "authenticated": False,
            }:
                raise CorpusError(f"{name} {case}: a historical result differs")
            if row["candidate_differences"]:
                raise CorpusError(f"{name} {case}: the candidate changes a policy result")
            if row["runtime_differences"] != runtime:
                raise CorpusError(f"{name} {case}: not the runtime difference the spec gives")
            judged = None if omitted else "changed" if runtime else want["status"]
            if (row["candidate"], row["target_profile"]) != (judged, None if omitted else target):
                raise CorpusError(f"{name} {case}: not the candidate result the spec gives")
            counts["rows"] += 1
            counts[want["status"]] += 1
            if runtime:
                counts["runtime_differences"] += 1
                runtime_cases.append(f"{name}:{case}")
        missing = any(want["status"] == "unavailable" for want in cases.values())
        changed = any(want.get("runtime", {}).get(target) for want in cases.values())
        if code != (2 if missing else int(changed)):
            raise CorpusError(f"{name}: not the exit code the spec gives")
    return runtime_cases


def replayed(folder: Path, index: Mapping[str, Any], runner: Runner) -> dict[str, Any]:
    """Every case through `mendari audit replay`, historical and candidate, against what the
    specification says it must give. Raises on any mismatch, so on every policy change these
    records meet; returns the counts."""
    legacy = json.loads((folder / LEGACY / EXPECTED).read_bytes())["cases"]
    for case, want in legacy.items():
        code, out = runner(["audit", "replay", "--record", str(folder / LEGACY / f"{case}.json")])
        report = json.loads(out)
        if (report["status"], code) != (want["status"], want["exit"]) or report["candidate"]:
            raise CorpusError(f"{LEGACY}/{case}: not {want['status']}")
    counts: Counter[str] = Counter()
    runtime_cases: list[str] = []
    for set_name, entry in sorted(index["sets"].items()):
        if set_name != LEGACY:
            runtime_cases += _replayed_set(folder, set_name, entry, runner, counts)
    said = ("rows", "same", "no_policy", "unavailable", "runtime_differences")
    return {
        "target": target_profile(),
        "legacy": len(legacy),
        "historical_mismatches": 0,
        "policy_changes": 0,
        **{key: counts[key] for key in said},
        "runtime_cases": runtime_cases,
    }


def check(
    folder: Path = FOLDER,
    index_sha256: str = INDEX_SHA256,
    *,
    runner: Runner | None = _installed,
    root: Path = ROOT,
) -> dict[str, Any]:
    index, files = verified(folder, index_sha256)
    for name, data in legacy_files().items():
        if files.get(name) != data:
            raise CorpusError(f"{name}: not what the observation gives")
    report = {"files": len(files), "previous": unchanged(index, files, root)}
    if runner is not None:
        report.update(replayed(folder, index, runner))
    return report


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="verify and replay every set")
    mode.add_argument("--make", metavar="SET", help="write a set from a wheel")
    mode.add_argument("--compare", metavar="SET", help="make a set again and require its bytes")
    parser.add_argument("--wheel", type=Path, help="the built or published wheel")
    parser.add_argument("--sha256", help="the wheel's digest, required for a release's set")
    parser.add_argument(
        "--python", action="append", default=[], help="an interpreter to write with; repeat it"
    )
    parser.add_argument("--partial", action="store_true", help="compare one profile's files")
    args = parser.parse_args(argv)
    set_name = args.make or args.compare
    if bool(set_name) != bool(args.wheel):
        parser.error("--make and --compare take a --wheel, and --check takes none")
    if args.partial and not args.compare:
        parser.error("--partial goes with --compare")
    pythons = args.python or [sys.executable]
    try:
        if args.make:
            digest = make(set_name, args.wheel, args.sha256, pythons)
            print(f"index sha256 {digest}: set INDEX_SHA256 to it")
            return 0
        if args.compare:
            report = compare(set_name, args.wheel, args.sha256, pythons, partial=args.partial)
        else:
            report = check()
    except CorpusError as error:
        print(f"replay corpus: {error}", file=sys.stderr)
        return 1
    print(json.dumps(report, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
