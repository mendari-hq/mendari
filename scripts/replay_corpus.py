# SPDX-License-Identifier: Apache-2.0
"""The replay corpus (`tests/vectors/replay/`, ADR-0040 "A corpus with every release").

    uv run python scripts/replay_corpus.py --check                   # verify and replay it
    uv run python scripts/replay_corpus.py --write [--python PY ...] # write it again

Two sets. `0.5.1/` holds the released 0.5.1 records exactly as stored, taken from the committed
observation (`tests/contracts/releases/0.5.1/decisions.json`), each bound to the digest its
creation event chained, and one refusal: a legacy record carrying a replay member it may not
have. `candidate/` holds the unreleased, unfrozen projected members of the demo's 600 cases, the
phase-1 trial's edge cases and three synthetic fixtures, for each arithmetic profile. The trial's
order-sensitive cases are kept under the hash seeds 0 and 2, whose traversals differ.

What each case must give is written here from the specification (`docs/spec/replay.md` and
ADR-0040), never by calling `mendari.core.replay`: the historical result of every member is its
recorded observation (`same`, or `no_policy` before policy), and a candidate on another profile
differs only by what the two reducers, written out below from the ADR, give. The check runs the
installed `mendari audit replay` and compares it with that.

`--check` verifies the index against `INDEX_SHA256`, every file against the index, the folder's
inventory, that no file holds input text, a note, a salt or a token, and re-derives every set
this interpreter can (both profiles of the demo and fixtures, the 0.5.1 records, and the trial's
set for this interpreter's profile and `PYTHONHASHSEED`) byte for byte. `--write --python PY`
runs the trial in other interpreters (each with the locked dependencies) for their profiles.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "src"), str(ROOT)]  # tests.support: the demo projection and trial

FOLDER = ROOT / "tests" / "vectors" / "replay"
RELEASED = "0.5.1"
OBSERVATION = ROOT / "tests" / "contracts" / "releases" / RELEASED / "decisions.json"
# The index's own digest. Writing the corpus again prints the new one to set here.
INDEX_SHA256 = "4185e605cfac8fae164b204402279b3b41fef3a63cb73eb22058825b6f5ea916"
FORMAT = "mendari.replay-corpus/1"
LEFT, COMPENSATED = "left64/1", "compensated64/1"
PROFILES = (LEFT, COMPENSATED)
SEEDS = (0, 2)
# What every candidate member shares: the corpus is of one release.
ONE_OF = ("format", "policy", "spec", "engine")
LEGACY_CASES = ("auto", "refused", "review", "shadow")
REFUSAL = "legacy-with-member"
TRIAL = ("filled", "below", "stacked", "shadow")
FIXTURES = ("ordinal-zero", "pre-policy-refused", "pre-policy-unreadable")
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
# secrets and the engine's credentials (`ohk_` keys, `mat_` tokens, a bearer). A record's
# `input` must be null and its evidence empty.
FORBIDDEN_KEYS = frozenset(
    {"body", "message", "note", "note_ref", "salt", "secret", "text", "token", "subject"}
)
FORBIDDEN_WORDS = ("salt", "secret", "password", "note_ref", "ohk_", "mat_", "bearer")
# The files of the folder that are documentation, not cases.
README = "README.md"
INDEX = "index.json"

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


def target_profile() -> str:
    """The profile this interpreter's built-in sum is, as the ADR measured it."""
    if sys.implementation.name == "cpython" and sys.version_info[:2] == (3, 11):
        return LEFT
    if sys.implementation.name == "cpython" and sys.version_info[:2] in ((3, 12), (3, 13)):
        return COMPENSATED
    raise CorpusError("the corpus is checked on CPython 3.11, 3.12 or 3.13")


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


def expected_member(case: str, member: Mapping[str, Any]) -> dict[str, Any]:
    """What a member must give, from the specification: its recorded observation historically,
    and for each target profile the runtime differences its masses give."""
    status = "same" if member["branch"] == "policy" else "no_policy"
    source = member["arithmetic"]
    for _, recorded, again in _masses(member, source):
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
    return {"status": status, "branch": member["branch"], "runtime": runtime}


# What each set is made of.


def legacy_files() -> Files:
    """The released records as stored (their canonical bytes), each checked against the digest
    its creation event chained, the refusal and what each must give."""
    from tests.test_policy_replay import member

    observed = json.loads(OBSERVATION.read_bytes())["cases"]
    files: Files = {}
    expected: dict[str, Any] = {}
    for case in LEGACY_CASES:
        record = observed[case]["record"]
        data = _canonical(record).encode()
        created = next(e for e in observed[case]["events"] if e["kind"] == "decision.created")
        digest = created["payload"]["record_sha256"]
        if sha256(data) != digest:
            raise CorpusError(f"{RELEASED}/{case}: not the record its event chained")
        files[f"{RELEASED}/{case}.json"] = data + b"\n"
        expected[case] = {"status": "legacy", "exit": 2, "record_sha256": digest}
    # A legacy record may never carry a member: refused, never read as replayable.
    # The synthetic refusal belongs to the frozen set even when the candidate version moves.
    refusal = {**observed["auto"]["record"], "policy_replay": {**member(), "engine": RELEASED}}
    files[f"{RELEASED}/{REFUSAL}.json"] = _canonical(refusal).encode() + b"\n"
    expected[REFUSAL] = {"status": "invalid", "exit": 2}
    files[f"{RELEASED}/expected.json"] = _pretty({"cases": expected})
    return files


def demo_members() -> dict[str, list[tuple[str, bytes]]]:
    """The demo's 600 test cases decided live, projected for each profile (one-term masses
    only: both reducers give the live bits)."""
    from tests.support.replay_demo import projection

    from mendari import Decision, load_agent
    from mendari.core import clock, ids
    from mendari.evals.harness import load_dataset

    agent = load_agent(ROOT / "agents" / "portal-message-agent")
    dataset = load_dataset(agent.path("data/test.jsonl"), name="test")
    made: dict[str, list[tuple[str, bytes]]] = {profile: [] for profile in PROFILES}
    with (
        clock.override(
            utc=lambda: datetime(2026, 12, 12, 8, 1, 2, tzinfo=UTC), monotonic=lambda: 0.0
        ),
        ids.seeded(600),
    ):
        engine = Decision(agent, origin_cap=False)
        for row in dataset.records:
            decision = engine.decide(row["input"])
            for profile in PROFILES:
                made[profile].append((str(row["id"]), projection(agent, decision, profile)))
    return made


def fixture_members(profile: str) -> list[tuple[str, bytes]]:
    """Synthetic members whose every first ordinal is zero, and the two pre-policy branches."""
    from tests.test_policy_replay import member

    zero = member()
    zero["arithmetic"] = profile
    made = [("ordinal-zero", zero)]
    for case, rejected, unreadable, outcome in (
        ("pre-policy-refused", 1, 1, "BLOCK"),
        ("pre-policy-unreadable", 0, 1, "ABSTAIN"),
    ):
        value = member()
        value["arithmetic"] = profile
        value["branch"] = "refused" if rejected else "unreadable"
        value["facts"].update(
            evaluation=None, shadow=True, rejections=rejected, unreadable=unreadable, outputs=[]
        )
        value["observed"].update(
            outcome=outcome,
            review="not_required" if rejected else "pending",
            fallback=True,
            held_from=outcome,
            outputs=[],
            actions=[],
            recommendation=None,
            rule=None,
            reasons=[
                {"code": name, "at": None}
                for name, n in (("refused", rejected), ("unreadable", unreadable))
                if n
            ],
        )
        made.append((case, value))
    return [(case, _canonical(value).encode()) for case, value in made]


def trial_members() -> list[tuple[str, bytes]]:
    """The phase-1 trial's four live cases, on this interpreter and hash seed."""
    from tests.support import e6_replay_trial as trial

    return [(case, found.member) for case, found in trial.capture().items()]


def _jsonl(members: list[tuple[str, bytes]]) -> bytes:
    return b"".join(member + b"\n" for _, member in members)


def candidate_files(
    demo: Mapping[str, list[tuple[str, bytes]]],
    trials: Mapping[tuple[str, int], list[tuple[str, bytes]]],
) -> Files:
    """The candidate set's files: the demo and fixtures for each profile, and the trial's for
    each (profile, seed) given."""
    files: Files = {}
    for profile in PROFILES:
        files[f"candidate/{slug(profile)}/demo.jsonl"] = _jsonl(demo[profile])
        files[f"candidate/{slug(profile)}/fixtures.jsonl"] = _jsonl(fixture_members(profile))
    for (profile, seed), members in trials.items():
        files[f"candidate/{slug(profile)}/seed-{seed}.jsonl"] = _jsonl(members)
    return files


def _cases(name: str) -> tuple[str, ...]:
    if name.endswith("/fixtures.jsonl"):
        return FIXTURES
    if "/seed-" in name:
        return TRIAL
    return ()


def _members(data: bytes) -> list[bytes]:
    if not data.endswith(b"\n"):
        raise CorpusError("a members file ends with one LF")
    return data[:-1].split(b"\n")


def revisions_of(files: Mapping[str, bytes]) -> dict[str, list[str]]:
    """The revisions the members of `files` declare. All are one release's: a corpus of two
    engines, policies, specifications or formats is refused."""
    found: dict[str, set[str]] = {key: set() for key in (*ONE_OF, "arithmetic")}
    for name, data in files.items():
        if name.endswith(".jsonl"):
            for line in _members(data):
                member = json.loads(line)
                for key, seen in found.items():
                    seen.add(member[key])
    for key in ONE_OF:
        if len(found[key]) > 1:
            raise CorpusError(f"the members are of more than one {key}")
    return {key: sorted(seen) for key, seen in found.items()}


def index_of(files: Mapping[str, bytes], ids: Mapping[str, list[str]]) -> bytes:
    """The index: each set's files and digests, each file's case ids, the revisions declared
    and which branches and reasons the members cover."""
    from mendari.core.canonical import canonical

    branches: Counter[str] = Counter()
    reasons: Counter[str] = Counter()
    caps: Counter[str] = Counter()
    for name, data in files.items():
        if not name.endswith(".jsonl"):
            continue
        for line in _members(data):
            member = json.loads(line)
            branches[member["branch"]] += 1
            reasons.update(step["code"] for step in member["observed"]["reasons"])
            evaluation = member["facts"]["evaluation"]
            caps.update(cap["kind"] for cap in (evaluation or {}).get("caps", []))
    sets: dict[str, Any] = {}
    for name in sorted(files):
        set_name = name.split("/")[0]
        entry = sets.setdefault(set_name, {"files": {}})
        entry["files"][name] = {"sha256": sha256(files[name]), "cases": ids.get(name, [])}
    sets[RELEASED]["frozen"] = True
    sets["candidate"]["frozen"] = False
    doc = {
        "format": FORMAT,
        "readme_sha256": sha256((FOLDER / README).read_bytes()),
        "sets": sets,
        "revisions": revisions_of(files),
        "record": "mendari.decision-record/2",
        "coverage": {
            "branches": dict(sorted(branches.items())),
            "reasons": dict(sorted(reasons.items())),
            "caps": dict(sorted(caps.items())),
        },
    }
    canonical(doc)  # closed, finite and sorted as every other document
    return _pretty(doc)


def expected_candidate(files: Mapping[str, bytes], ids: Mapping[str, list[str]]) -> bytes:
    expected: dict[str, Any] = {}
    for name in sorted(files):
        if not name.startswith("candidate/") or not name.endswith(".jsonl"):
            continue
        expected[name] = {
            case: expected_member(case, json.loads(line))
            for case, line in zip(ids[name], _members(files[name]), strict=True)
        }
    return _pretty({"cases": expected})


def case_ids(files: Mapping[str, bytes], demo_ids: Sequence[str]) -> dict[str, list[str]]:
    ids: dict[str, list[str]] = {}
    for name in files:
        if name.endswith("/demo.jsonl"):
            ids[name] = list(demo_ids)
        elif name.endswith(".jsonl"):
            ids[name] = list(_cases(name))
        elif name.startswith(f"{RELEASED}/") and name != f"{RELEASED}/expected.json":
            ids[name] = [name.removeprefix(f"{RELEASED}/").removesuffix(".json")]
    return ids


# Writing.


def _emit_trial() -> None:
    """In a child interpreter: this one's profile, seed and trial members, as JSON lines."""
    print(json.dumps({"profile": target_profile(), "seed": os.environ.get("PYTHONHASHSEED")}))
    for case, member in trial_members():
        print(json.dumps({"case": case, "member": member.decode()}))


def _trials_from(pythons: Sequence[str]) -> dict[tuple[str, int], list[tuple[str, bytes]]]:
    trials: dict[tuple[str, int], list[tuple[str, bytes]]] = {}
    for python in pythons:
        for seed in SEEDS:
            done = subprocess.run(
                [python, str(Path(__file__).resolve()), "--emit-trial"],
                env={**os.environ, "PYTHONHASHSEED": str(seed)},
                capture_output=True,
                check=True,
                timeout=300,
            )
            head, *rows = (json.loads(line) for line in done.stdout.splitlines())
            key = (head["profile"], int(head["seed"]))
            made = [(row["case"], row["member"].encode()) for row in rows]
            if trials.setdefault(key, made) != made:
                raise CorpusError(f"two interpreters of {key[0]} disagree at seed {key[1]}")
    return trials


def write(pythons: Sequence[str]) -> str:
    """Write the corpus, the trial's sets from this interpreter and `pythons`, keeping any
    trial set none of them makes, where it is of the revisions being written. Returns the
    index's digest, to set in `INDEX_SHA256`."""
    trials = _trials_from(pythons)
    demo = demo_members()
    seed = os.environ.get("PYTHONHASHSEED", "")
    if seed.isdecimal() and int(seed) in SEEDS:
        made = trial_members()
        if trials.setdefault((target_profile(), int(seed)), made) != made:
            raise CorpusError("this interpreter and another of its profile disagree")
    for profile in PROFILES:
        written = revisions_of({"demo.jsonl": _jsonl(demo[profile])})
        for n in SEEDS:
            kept = FOLDER / "candidate" / slug(profile) / f"seed-{n}.jsonl"
            if (profile, n) not in trials:
                if not kept.is_file():
                    raise CorpusError(f"no interpreter made the trial for {profile}, seed {n}")
                data = kept.read_bytes()
                if revisions_of({kept.name: data}) != written:
                    raise CorpusError(
                        f"the trial kept for {profile}, seed {n} is another release's: make it "
                        "again with --python, an interpreter of that profile"
                    )
                trials[(profile, n)] = list(zip(TRIAL, _members(data), strict=True))
    files = {**legacy_files(), **candidate_files(demo, trials)}
    ids = case_ids(files, [case for case, _ in demo[LEFT]])
    files["candidate/expected.json"] = expected_candidate(files, ids)
    index = index_of(files, ids)
    for old in FOLDER.rglob("*"):
        if old.is_file() and old.name != README:
            old.unlink()
    for name, data in {**files, INDEX: index}.items():
        path = FOLDER / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return sha256(index)


# Checking.


def _inventory(folder: Path) -> set[str]:
    return {
        path.relative_to(folder).as_posix()
        for path in folder.rglob("*")
        if path.is_file() and path.name != ".DS_Store"
    }


def _private(name: str, data: bytes) -> None:
    """No input text, note, salt or token: by key and by word, in every case and expectation."""
    lowered = data.lower()
    for word in FORBIDDEN_WORDS:
        if word.encode() in lowered:
            raise CorpusError(f"{name}: holds a word the corpus never holds")

    def walk(value: Any) -> None:
        if isinstance(value, dict):
            for key, inner in value.items():
                if key in FORBIDDEN_KEYS:
                    raise CorpusError(f"{name}: holds a key the corpus never holds")
                if key == "input" and inner is not None:
                    raise CorpusError(f"{name}: holds an input")
                if key == "evidence" and inner:
                    raise CorpusError(f"{name}: holds evidence")
                walk(inner)
        elif isinstance(value, list):
            for inner in value:
                walk(inner)

    lines = _members(data) if name.endswith(".jsonl") else [data]
    for line in lines:
        walk(json.loads(line))


def _demo_texts() -> list[bytes]:
    from mendari.evals.harness import load_dataset

    dataset = load_dataset(ROOT / "agents/portal-message-agent/data/test.jsonl", name="test")
    found = []
    for row in dataset.records:
        for value in row["input"].get("message", {}).values():
            if isinstance(value, str) and len(value) >= 12:
                found.append(value.encode())
    return found


def verified(folder: Path, index_sha256: str) -> tuple[dict[str, Any], Files]:
    """The index and every file, each against its digest, and the folder's inventory."""
    index_bytes = (folder / INDEX).read_bytes()
    if sha256(index_bytes) != index_sha256:
        raise CorpusError("the index is not the one pinned")
    index = json.loads(index_bytes)
    if index.get("format") != FORMAT or set(index["sets"]) != {RELEASED, "candidate"}:
        raise CorpusError("the index is not a replay corpus index")
    if index["sets"][RELEASED]["frozen"] is not True or index["sets"]["candidate"]["frozen"]:
        raise CorpusError("only the released set is frozen")
    listed = {name for entry in index["sets"].values() for name in entry["files"]}
    found = _inventory(folder)
    if found != listed | {INDEX, README}:
        raise CorpusError("the folder holds files the index does not list, or lacks some")
    if sha256((folder / README).read_bytes()) != index["readme_sha256"]:
        raise CorpusError("README.md is not the one indexed")
    files: Files = {}
    for entry in index["sets"].values():
        for name, item in entry["files"].items():
            data = (folder / name).read_bytes()
            if sha256(data) != item["sha256"]:
                raise CorpusError(f"{name}: not the file the index lists")
            files[name] = data
    texts = _demo_texts()
    for name, data in files.items():
        _private(name, data)
    for name, data in {**files, README: (folder / README).read_bytes()}.items():
        if any(text in data for text in texts):
            raise CorpusError(f"{name}: holds a demo message's text")
    for name, data in files.items():
        cases = index["sets"][name.split("/")[0]]["files"][name]["cases"]
        if len(set(cases)) != len(cases):
            raise CorpusError(f"{name}: a case id is listed twice")
        if name.endswith(".jsonl"):
            members = _members(data)
            # Two demo cases can project the same bytes (no id is in a member): their ids, not
            # their bytes, are unique, and the projection says which is which.
            if len(members) != len(cases):
                raise CorpusError(f"{name}: its members are not its listed cases")
            profile = name.split("/")[1].replace("-", "/", 1)
            for line in members:
                member = json.loads(line)
                if _canonical(member).encode() != line or member["arithmetic"] != profile:
                    raise CorpusError(f"{name}: a member is not canonical, or not its profile's")
    if revisions_of(files) != index["revisions"]:
        raise CorpusError("the members' revisions are not the ones the index declares")
    return index, files


def derived(files: Files, *, sets: Sequence[str] = (RELEASED, "candidate")) -> list[str]:
    """Make again what this interpreter can and compare it byte for byte. Returns what was."""
    made: list[str] = []
    if RELEASED in sets:
        for name, data in legacy_files().items():
            if files.get(name) != data:
                raise CorpusError(f"{name}: not what the observation gives")
            made.append(name)
    if "candidate" in sets:
        trials: dict[tuple[str, int], list[tuple[str, bytes]]] = {}
        seed = os.environ.get("PYTHONHASHSEED", "")
        if seed.isdecimal() and int(seed) in SEEDS:
            trials[(target_profile(), int(seed))] = trial_members()
        demo = demo_members()
        again = candidate_files(demo, trials)
        ids = case_ids(files, [case for case, _ in demo[LEFT]])
        again["candidate/expected.json"] = expected_candidate(files, ids)
        for name, data in again.items():
            if files.get(name) != data:
                raise CorpusError(f"{name}: not what the projection gives")
            made.append(name)
    return made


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


def replayed(folder: Path, index: Mapping[str, Any], runner: Runner) -> dict[str, Any]:
    """Every case through `mendari audit replay`, historical and candidate, against what the
    specification says it must give. Raises on any mismatch; returns the counts."""
    target = target_profile()
    legacy = json.loads((folder / RELEASED / "expected.json").read_bytes())["cases"]
    for case, want in legacy.items():
        code, out = runner(["audit", "replay", "--record", str(folder / RELEASED / f"{case}.json")])
        report = json.loads(out)
        if (report["status"], code) != (want["status"], want["exit"]) or report["candidate"]:
            raise CorpusError(f"{RELEASED}/{case}: not {want['status']}")
    expected = json.loads((folder / "candidate" / "expected.json").read_bytes())["cases"]
    counts: Counter[str] = Counter()
    runtime_cases: list[str] = []
    for name, cases in sorted(expected.items()):
        code, out = runner(["audit", "replay", "--records", str(folder / name), "--candidate"])
        *rows, summary = (json.loads(line) for line in out.splitlines())
        if summary["rows"] != len(cases) or len(rows) != len(cases):
            raise CorpusError(f"{name}: not every case was replayed")
        profile = name.split("/")[1].replace("-", "/", 1)
        order = index["sets"]["candidate"]["files"][name]["cases"]
        if sorted(order) != sorted(cases):
            raise CorpusError(f"{name}: the expected cases are not the listed ones")
        for row, case in zip(rows, order, strict=True):
            want = cases[case]
            runtime = want["runtime"][target]
            historical = {
                "status": row["status"],
                "branch": row["branch"],
                "differences": row["differences"],
                "source_profile": row["source_profile"],
                "authenticated": row["authenticated"],
            }
            if historical != {
                "status": want["status"],
                "branch": want["branch"],
                "differences": [],
                "source_profile": profile,
                "authenticated": False,
            }:
                counts["historical_mismatches"] += 1
                raise CorpusError(f"{name} {case}: a historical result differs")
            if row["candidate_differences"]:
                counts["policy_changes"] += 1
                raise CorpusError(f"{name} {case}: the candidate changes a policy result")
            if row["target_profile"] != target or row["runtime_differences"] != runtime:
                raise CorpusError(f"{name} {case}: not the runtime difference the spec gives")
            if row["candidate"] != ("changed" if runtime else want["status"]):
                raise CorpusError(f"{name} {case}: not the candidate result the spec gives")
            counts["rows"] += 1
            counts[want["status"]] += 1
            if runtime:
                counts["runtime_differences"] += 1
                runtime_cases.append(f"{name}:{case}")
        if code != (1 if any(c["runtime"][target] for c in cases.values()) else 0):
            raise CorpusError(f"{name}: not the exit code the spec gives")
    return {
        "target": target,
        "legacy": len(legacy),
        "historical_mismatches": counts["historical_mismatches"],
        "policy_changes": counts["policy_changes"],
        **{key: counts[key] for key in ("rows", "same", "no_policy", "runtime_differences")},
        "runtime_cases": runtime_cases,
    }


def check(
    folder: Path = FOLDER,
    index_sha256: str = INDEX_SHA256,
    *,
    derive: Sequence[str] = (RELEASED, "candidate"),
    runner: Runner | None = _installed,
) -> dict[str, Any]:
    index, files = verified(folder, index_sha256)
    made = derived(files, sets=derive) if derive else []
    report = {"files": len(files), "derived": len(made)}
    if runner is not None:
        report.update(replayed(folder, index, runner))
    return report


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="verify, re-derive and replay")
    mode.add_argument("--write", action="store_true", help="write the corpus again")
    mode.add_argument("--emit-trial", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument(
        "--python", action="append", default=[], help="with --write: another interpreter"
    )
    args = parser.parse_args(argv)
    try:
        if args.emit_trial:
            _emit_trial()
            return 0
        if args.write:
            print(f"index sha256 {write(args.python)}: set INDEX_SHA256 to it")
            return 0
        report = check()
    except CorpusError as error:
        print(f"replay corpus: {error}", file=sys.stderr)
        return 1
    print(json.dumps(report, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
