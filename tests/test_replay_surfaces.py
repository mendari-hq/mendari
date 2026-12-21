# SPDX-License-Identifier: Apache-2.0
"""Every reader takes a `/2` record (ADR-0040): the two store-only keys, `policy_replay` and
`record_format`, change no answer, and none shows them.

One store is asked through every route that reads a decision, the keys are then put into its
records past the store (`tests/support/replay_store.py`: no release writes them yet), and it is
asked again. What differs may only be a hash or a digest of the record. The chain's check still
reads every byte that was kept. Every place in `src` that reads `decisions.record` is listed here
with what it does with the keys."""

from __future__ import annotations

import ast
import hashlib
import json
import re
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from mendari import Agent, AuditStore
from mendari.core import nesting, replay_wire
from mendari.core.audit import _base, _verify
from mendari.core.canonical import canonical
from mendari.core.nesting import MAX_DEPTH
from mendari.evals.corrections import corrections_dataset
from mendari.evals.feedback import feedback_dataset, reviewed_dataset
from mendari.server.app import create_app
from tests.conftest import CHART_DIR, DEMO_AGENT_DIR, ROOT, TRIAGE_DIR, encrypted_store
from tests.support.cds_messages import HOOK, message_hook
from tests.support.released import execute
from tests.support.replay_store import keep, query, record_text, tagged, text
from tests.test_decide_op import TRIAGE, load, parameters
from tests.test_improvement_sources import reviewed

CANARY = "synthetic-canary-41d0"
# Not a member the reader takes: whatever shows any of it, shows it.
MEMBER = {"format": replay_wire.FORMAT, "facts": {CANARY: [CANARY]}, "observed": CANARY}
KEYS = ("policy_replay", "record_format", CANARY, replay_wire.RECORD, replay_wire.FORMAT)
DEMO = "mendari/portal-message-agent"
MESSAGE = {"message": {"body": "Could you please refill my inhaler?"}}


# What an answer says of the request itself, never of a decision.
PASSING = re.compile(r'"(request_id|timestamp|generated_at)":\s*"[^"]*"')


def _unchanged_by(answer: str, moved: dict[str, str]) -> str:
    """An answer with each hash of a record or of an event after it as it is now."""
    return re.sub(r"[0-9a-f]{64}", lambda found: moved.get(found[0], found[0]), answer)


def _retries(client: TestClient) -> dict[str, Callable[[], Any]]:
    """Each way to ask for a decision, as one request that can be sent again with its key."""

    def ask(path: str, body: Any, key: str) -> Callable[[], Any]:
        headers = {"Idempotency-Key": f"synthetic-{key}"}
        return lambda: client.post(path, json=body, headers=headers)

    data = load("triage.json")
    operation = parameters(TRIAGE, data, version="1.0.0", focus="Communication/tr-c1")
    return {
        "json": ask(f"/api/agents/{DEMO}/decide", MESSAGE, "json"),
        "json, reviewed": ask(f"/api/agents/{DEMO}/decide", MESSAGE, "reviewed"),
        "json, erased": ask(f"/api/agents/{DEMO}/decide", MESSAGE, "erased"),
        "fhir": ask(f"/api/agents/{TRIAGE}/fhir/decide", data, "fhir"),
        "operation": ask("/fhir/$decide", operation, "operation"),
        "cds": ask(HOOK, message_hook(), "cds"),
    }


@pytest.fixture
def served(db_target: str) -> Iterator[tuple[TestClient, str]]:
    app = create_app(db_path=db_target, agents_paths=[TRIAGE_DIR, CHART_DIR, DEMO_AGENT_DIR])
    with TestClient(app) as client:
        yield client, db_target


# Read from the process and its clock, and so compared with nothing: still searched for the keys.
MOVING = {
    *("/api/system/slo", "/api/health", "/api/health/ready", "/api/system/checks"),
    *(f"/api/agents/{agent}/committee-packet" for agent in (DEMO, TRIAGE)),  # says the minute
}


def _answers(client: TestClient, ids: list[str]) -> dict[str, str]:
    """Every read the engine serves, for each decision where it takes one."""
    found = {}
    for path, methods in sorted(client.app.openapi()["paths"].items()):  # type: ignore[attr-defined]
        search = path.endswith("/_search")
        if "get" not in methods and not search:
            continue
        if path.startswith(("/api/smart", "/api/auth")):
            continue  # a launch's or a caller's own, and of no decision
        for agent in (DEMO, TRIAGE):
            namespace, name = agent.split("/")
            for one in ids:
                filled = path.format(
                    namespace=namespace,
                    name=name,
                    decision_id=one,
                    resource_id=one,
                    version_id="1",
                    key_id="1",
                    path="0/000",
                )
                asked = f"{filled}?agent_id={agent}" if "agent_id" in str(methods) else filled
                if asked not in found:
                    answer = client.post(filled) if search else client.get(asked)
                    found[asked] = f"{answer.status_code} {PASSING.sub('', answer.text)}"
    return found


def test_no_answer_differs_or_shows_the_store_only_keys(served: tuple[TestClient, str]) -> None:
    client, target = served
    retries = _retries(client)
    first = {name: ask() for name, ask in retries.items()}
    for name, sent in first.items():
        assert sent.status_code == 200, (name, sent.text)
    ids = [str(one) for (one,) in query(target, "SELECT id FROM decisions ORDER BY created_at, id")]
    assert len(ids) == len(first)
    linked = client.post(
        f"/api/agents/{DEMO}/decide", json=MESSAGE, params={"after": first["json"].json()["id"]}
    )
    assert linked.status_code == 200, linked.text
    ids.append(linked.json()["id"])
    rated, erased = first["json, reviewed"].json()["id"], first["json, erased"].json()["id"]
    question = first["json, reviewed"].json()["primary"]
    answer = first["json, reviewed"].json()["answers"][question]
    other = next(label for label in answer["probabilities"] if label != answer["label"])
    down = {"rating": "down", "expected": {"question": question, "label": other}}
    assert client.post(f"/api/audit/{rated}/feedback", json=down).status_code == 200

    def erase() -> Any:
        key = {"Idempotency-Key": "synthetic-erasure"}
        return client.post(f"/api/audit/{erased}/erase", json={"reason": "request"}, headers=key)

    first["erasure"], retries["erasure"] = erase(), erase
    assert first["erasure"].status_code == 200, first["erasure"].text

    def asked() -> dict[str, str]:
        again = {name: ask() for name, ask in retries.items()}
        for name, answer in again.items():
            replayed = answer.headers.get("Idempotent-Replayed") == "true"
            assert replayed and answer.status_code in (200, 410), (name, answer.text)
        return {name: PASSING.sub("", answer.text) for name, answer in again.items()}

    asked()  # a replay settles what it can; from here each is the same
    retried, before = asked(), _answers(client, ids)
    steady = _answers(client, ids)
    moving = {path.partition("?")[0] for path in before if before[path] != steady[path]}
    assert moving <= MOVING
    assert sum(answer.startswith("200") for answer in before.values()) > 60

    moved = tagged(target, ids, MEMBER)
    for (held,) in query(target, "SELECT ids FROM idempotency_keys"):
        now = _unchanged_by(held, moved)
        execute(target, f"UPDATE idempotency_keys SET ids = {text(now)} WHERE ids = {text(held)}")
    assert all(CANARY in record_text(target, one) for one in ids)
    with AuditStore(target) as store:
        assert store.verify()["ok"]

    again, after = asked(), _answers(client, ids)
    for name, answer in {**again, **after}.items():
        assert not any(key in answer for key in KEYS), name
    for name in retried:
        assert again[name] == _unchanged_by(retried[name], moved), name
    for path, answer in before.items():
        if path.partition("?")[0] not in MOVING:
            assert after[path] == _unchanged_by(answer, moved), path


def test_the_librarys_reads_and_exports_are_the_same(
    db_target: str, tmp_path: Path, triage_agent: Agent
) -> None:
    with encrypted_store(db_target) as store:
        cases = reviewed(store, tmp_path, triage_agent)
        made = cases.add()
        ids = [record["id"] for record in cases.records]

        def read() -> list[Any]:
            from mendari.core import tenancy

            with tenancy.acting_for(cases.org):
                return [
                    corrections_dataset(
                        store, org=cases.org, agent_ids=[triage_agent.id], reader="author"
                    ),
                    reviewed_dataset(store, agent_id=triage_agent.id, reader="author"),
                    feedback_dataset(store, agent_id=triage_agent.id, reader="author"),
                    store.validation_summary(triage_agent.id),
                    [store.item(one)["record"] for one in ids],  # type: ignore[index]
                    store.workflow_run(ids[0]),
                    store.labelled(agent_id=triage_agent.id),
                    cases.agents.dataset_records(cases.org, made["id"]),
                    store._hash_epochs(100),
                ]

        before = read()
        moved = tagged(db_target, ids, MEMBER)
        after = read()
        shown = canonical(after)
        assert shown == _unchanged_by(canonical(before), moved)
        assert not any(key in shown for key in KEYS)
        # The dataset's own check hashes the text that was kept, keys included.
        assert cases.add()["sha256"] == made["sha256"]
        assert store.verify(notes=True)["ok"]


@pytest.mark.parametrize("change", ["member", "member removed", "format", "format removed"])
def test_a_changed_or_removed_key_breaks_the_chain(db_target: str, change: str) -> None:
    with TestClient(create_app(db_path=db_target, agents_paths=[DEMO_AGENT_DIR])) as client:
        made = client.post(f"/api/agents/{DEMO}/decide", json=MESSAGE).json()["id"]
    tagged(db_target, [made], MEMBER)
    with AuditStore(db_target) as store:
        assert store.verify()["ok"]
        record = json.loads(record_text(db_target, made))
        key = "policy_replay" if change.startswith("member") else "record_format"
        if change.endswith("removed"):
            del record[key]
        elif key == "policy_replay":
            record[key]["observed"] = "another"
        else:
            record[key] = "mendari.decision-record/3"
        kept = text(canonical(record))
        execute(db_target, f"UPDATE decisions SET record = {kept} WHERE id = '{made}'")
        found = store.verify()
        assert not found["ok"] and found["reason"] == "decision"


def test_only_the_roots_keys_are_dropped_and_the_chains_check_hashes_them_with_the_text() -> None:
    """The chain's check reads the row without the keys, as every reader does, and accounts for
    them by the hash of the text kept, whole (`_record_sha`)."""
    inner = {"policy_replay": 1, "record_format": 2}
    record = {"id": "x", "input": inner, "policy_replay": MEMBER, "record_format": "y"}
    kept = canonical(record)
    assert _base._record(kept) == {"id": "x", "input": inner}
    assert _verify._kept(kept) == {"id": "x", "input": inner}
    assert _verify._record_sha(kept) == hashlib.sha256(kept.encode()).hexdigest()
    assert _base._record("[1]") == [1] and _base._record("null") is None


def _holds_a_store_only_key(value: Any) -> bool:
    return isinstance(value, dict) and any(key in value for key in _base.STORE_ONLY)


# A member of many brackets: a record that holds it has more than the bound's opening brackets.
WIDE = {"format": replay_wire.FORMAT, "facts": [[index] for index in range(200)]}
DEEP = "[" * 70 + "]" * 70  # an input kept before the bound: shown cut


@pytest.mark.parametrize("given", ["wide member", "deep input", "both", "deep member"])
def test_what_is_shown_of_a_record_is_judged_without_the_store_only_keys(
    monkeypatch: pytest.MonkeyPatch, given: str
) -> None:
    """The bound's walk (`nesting.shown`, `too_deep`) never meets the member: it is dropped
    first, and the rest is what it was (the record read as before, the keys then dropped)."""
    member = json.loads(DEEP) if given == "deep member" else WIDE
    record = {
        "id": "x",
        "input": json.loads(DEEP) if given in ("deep input", "both") else {"a": [1]},
        "policy_replay": member,
        "record_format": "y",
    }
    kept = canonical(record)
    assert kept.count("[") + kept.count("{") > MAX_DEPTH + 1
    before = nesting.shown(json.loads(kept), MAX_DEPTH + 1)
    for key in _base.STORE_ONLY:
        before.pop(key)
    seen: list[bool] = []  # whether each value held a key when it was given
    for name in ("shown", "too_deep"):
        real = getattr(nesting, name)

        def spy(value: Any, *args: Any, real: Callable[..., Any] = real) -> Any:
            seen.append(_holds_a_store_only_key(value))
            return real(value, *args)

        monkeypatch.setattr(nesting, name, spy)
        monkeypatch.setattr(_base, name, spy, raising=False)
    assert _base._record(kept) == before
    assert not any(seen)


def test_a_record_too_deep_to_parse_whole_is_read_without_its_keys_and_hashed_whole(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    kept = canonical({"id": "x", "policy_replay": MEMBER, "record_format": "y"})
    assert _verify._record_sha(kept) == hashlib.sha256(kept.encode()).hexdigest()
    real = json.loads

    def shallow(given: Any, **kwargs: Any) -> Any:
        monkeypatch.setattr(json, "loads", real)
        raise RecursionError

    monkeypatch.setattr(json, "loads", shallow)
    assert _verify._kept(kept) == {"id": "x"}


def test_a_record_deeper_than_the_parser_reads_is_parsed_whole_once() -> None:
    """A record kept before the bound, deeper than the parser reads: one whole parse fails, and
    the text is then cut (`nesting.shallow_text`), not parsed whole a second time."""
    depth = 100_000
    kept = '{"input":' + "[" * depth + '"x"' + "]" * depth + ',"policy_replay":1,"outcome":"B"}'
    real = json.loads
    failed: list[int] = []  # the length of each text whose parse gave up

    def counted(given: Any, *args: Any, **kwargs: Any) -> Any:
        try:
            return real(given, *args, **kwargs)
        except RecursionError:
            failed.append(len(given))
            raise

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(json, "loads", counted)
        record = _base._record(kept)
    assert record["outcome"] == "B" and "policy_replay" not in record
    assert record == _base._record(
        kept.replace("[" * depth, "[" * 70).replace("]" * depth, "]" * 70)
    )
    assert failed == [len(kept)]


# -- the lasting list of readers -------------------------------------------------------------------

# Every place in `src` that names the stored record or reads the `decisions` table, and what it
# does with the keys:
# `shown`      reads it through `_base._record`, or drops them itself, and so never holds them;
# `integrity`  hashes or compares the text as it was kept, whole;
# `scan`       the offline replay's own reader;
# `columns`    selects other columns, or the row and never opens the record in it;
# `writes`     lays the record out, and reads none.
READERS = {
    "core/_improvement.py::<module>": "integrity",  # the columns `reviewed` authenticates
    "core/_improvement.py::_events": "integrity",
    "core/_improvement.py::reviewed": "integrity",
    "core/_improvement.py::selection": "columns",
    "core/audit/_decisions.py::<module>": "shown",  # `_WITH_RATINGS`, `_JOINED`
    "core/audit/_decisions.py::_Decisions._recorded_already": "integrity",
    "core/audit/_decisions.py::_Decisions._recorded_already.read": "integrity",
    "core/audit/_decisions.py::_Decisions.chain_input_reads": "columns",
    "core/audit/_decisions.py::_Decisions.reveal_inputs": "shown",
    "core/audit/_decisions.py::_Decisions.search_decisions": "shown",
    "core/audit/_decisions.py::_Decisions.search_events": "columns",
    "core/audit/_decisions.py::_Decisions.withhold_inputs": "shown",
    "core/audit/_decisions.py::_decision_read": "shown",
    "core/audit/_decisions.py::_events_read": "columns",
    "core/audit/_decisions.py::_followed_by": "columns",
    "core/audit/_decisions.py::_held_input": "shown",
    "core/audit/_decisions.py::_joined": "shown",
    "core/audit/_decisions.py::_pending_page": "shown",  # through `_WITH_RATINGS`
    "core/audit/_decisions.py::_row": "shown",
    "core/audit/_feedback.py::_Feedback.feedback": "shown",
    "core/audit/_feedback.py::_Feedback.record_feedback": "shown",
    "core/audit/_feedback.py::_card_read": "columns",
    "core/audit/_feedback.py::_feedback_item": "shown",
    "core/audit/_fhir_replay.py::original": "integrity",
    "core/audit/_operations.py::_Operations.any_decision": "columns",
    "core/audit/_order.py::check_stop_order": "integrity",  # the rule and the override alone
    "core/audit/_replay.py::_Replays.replay_action": "columns",
    "core/audit/_replay.py::_Replays.replay_decision": "shown",
    "core/audit/_replay.py::_Replays.replay_effect": "columns",
    "core/audit/_replay.py::_Replays.replay_erasure": "shown",
    "core/audit/_replay.py::_Replays.replay_event": "columns",
    "core/audit/_replay.py::_Replays.replay_feedback": "columns",
    "core/audit/_replay.py::_Replays.replay_hook": "shown",
    "core/audit/_replay.py::_Replays.replay_review": "columns",
    "core/audit/_replay_scan.py::<module>": "scan",
    "core/audit/_replay_scan.py::_original": "scan",
    "core/audit/_replay_scan.py::_rows": "scan",
    "core/audit/_retention.py::<module>": "columns",  # the review status alone
    "core/audit/_retention.py::_Retention.erase_again": "columns",
    "core/audit/_retention.py::_Retention.erase_later_notes": "columns",
    "core/audit/_retention.py::_Retention.erase_note": "columns",
    "core/audit/_retention.py::_Retention.purge_inputs": "columns",
    "core/audit/_retention.py::_Retention.purge_notes": "columns",
    "core/audit/_review.py::_Review._notes_opened": "columns",  # the notes, by the decision's id
    "core/audit/_review.py::_Review.decision_agent": "columns",
    "core/audit/_review.py::_Review.labelled": "shown",
    "core/audit/_review.py::_Review.record_outcome": "shown",
    "core/audit/_review.py::_Review.record_receipt": "columns",
    "core/audit/_review.py::_Review.resolve_review": "shown",
    "core/audit/_review.py::_unresolved": "columns",
    "core/audit/_rotation.py::_Rotation._hash_epochs": "shown",
    "core/audit/_rotation.py::_Rotation._survey": "shown",
    "core/audit/_rotation.py::_Rotation._survey.check_input": "shown",
    "core/audit/_statistics.py::_Statistics.daily_service_levels": "columns",
    "core/audit/_statistics.py::_Statistics.decision_rows": "columns",
    "core/audit/_statistics.py::_Statistics.decision_versions": "columns",
    "core/audit/_statistics.py::_Statistics.organizations_since": "columns",
    "core/audit/_statistics.py::_Statistics.pending_by_agent": "columns",
    "core/audit/_statistics.py::_Statistics.stats": "columns",
    "core/audit/_statistics.py::_Statistics.validation_summary": "shown",
    "core/audit/_verify.py::_load_decisions": "integrity",
    "core/audit/_verify.py::_parents": "columns",
    "core/audit/_verify.py::_unsettled": "columns",
    "core/audit/_workflow_runs.py::_WorkflowRuns.workflow_run": "columns",
    "core/audit/_workflow_runs.py::_WorkflowRuns.workflow_run_rows": "shown",
    "core/audit/_write.py::<module>": "writes",
    "core/log/receipts.py::<module>": "columns",
    "core/outstanding.py::_action_events": "columns",
    "core/recovery/erasures.py::_told_gone": "columns",
    "core/recovery/erasures.py::compare": "columns",
}
# In the store's own modules, the column's name alone. Anywhere, SQL that names the column as a
# decision's, or the `decisions` table as what it reads, whatever it calls it and whatever it takes.
STORE = ("core/audit/", "core/_improvement.py")
SQL = re.compile(
    r"\bd\.record\b|\bd\.\*|\bconvert_to\(record\b|\bCAST\(record\b"
    r"|\b(?:FROM|JOIN)\s+(?:[^\s;(),]+(?:\s+\w+)?\s*,\s*)*\"?decisions\b"
)


def _texts(node: ast.AST, scope: tuple[str, ...]) -> Iterator[tuple[str, str]]:
    """Each string of a module with the function it is in, an f-string as one, its fields out."""
    for child in ast.iter_child_nodes(node):
        inside = scope
        if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            inside = (*scope, child.name)
        if isinstance(child, ast.JoinedStr):
            parts = (p.value if isinstance(p, ast.Constant) else "?" for p in child.values)
            yield ".".join(scope) or "<module>", "".join(map(str, parts))
        elif isinstance(child, ast.Constant) and isinstance(child.value, str):
            yield ".".join(scope) or "<module>", child.value
        yield from _texts(child, inside)


def _readers(source: str, file: str) -> set[str]:
    found = set()
    for scope, said in _texts(ast.parse(source), ()):
        store_only = file.startswith(STORE) and said == "record"
        # `d` is also an automation hold's row (`replay_hold`).
        if store_only or (SQL.search(said) and "FROM automation_holds d" not in said):
            found.add(f"{file}::{scope}")
    return found


def test_every_reader_of_a_stored_record_is_listed() -> None:
    root = ROOT / "src" / "mendari"
    found: set[str] = set()
    for path in root.rglob("*.py"):
        found |= _readers(path.read_text(encoding="utf-8"), path.relative_to(root).as_posix())
    found.discard("core/audit/_replay.py::_Replays.key_lookup")  # joins a read listed here
    assert found == set(READERS), (
        "a place that reads `decisions.record` is new, moved or gone: say in READERS whether it "
        "is shown (through `_base._record`), hashed whole, or the scan's"
    )


def test_a_new_reader_is_seen() -> None:
    for read in (
        "db.all('SELECT d.* FROM decisions d')",
        "db.all(f'SELECT {x}, record FROM decisions WHERE id = ?')",
        "db.all('SELECT * FROM decisions')",
        "db.all('SELECT e.seq, d.record FROM audit_events e JOIN decisions d')",
        "db.all('SELECT x.* FROM audit_events e JOIN decisions x ON x.id = e.decision_id')",
        "db.all('SELECT e.seq, x.record FROM audit_events e JOIN decisions x')",
        "db.all(f'SELECT {x} FROM decisions WHERE id = ?')",
        "db.all('SELECT d.org, record AS r FROM audit_events e LEFT JOIN decisions d')",
        "db.all('SELECT ' + x + ' FROM decisions WHERE id = ?')",
        "db.all('SELECT ' + x + ' FROM\\n  decisions')",
        "db.all('SELECT record FROM audit_events e, decisions x')",
        "db.all('SELECT record FROM (SELECT * FROM \"decisions\") x')",
    ):
        source = f"def new(db, x):\n    return {read}\n"
        for file in ("server/app.py", "core/audit/_x.py"):
            assert _readers(source, file) == {f"{file}::new"}, read
    assert _readers("def f(row):\n    return row['record']\n", "core/audit/_x.py")
    for other in ("SELECT id FROM decision_inputs", "UPDATE decisions SET org = ?", "decisions"):
        assert not _readers(f"def f(db):\n    db.all({other!r})\n", "core/audit/_x.py"), other


def test_no_module_of_the_store_parses_a_row_s_record_by_hand() -> None:
    """Parsed as it stands, a record holds the keys: `_record` drops them, and a check that needs
    them hashes the text (`_record_sha`, `_sha_of_canonical`)."""
    by_hand = re.compile(r"\b(_parsed|loads)\(\s*\w+\[\"record\"\]")
    for path in sorted((ROOT / "src/mendari/core/audit").glob("*.py")):
        assert not by_hand.search(path.read_text(encoding="utf-8")), path.name


def test_a_kept_record_is_replaced_whole_by_the_support(db_target: str) -> None:
    """The support's own control: a record put back as it was gives the first hashes back."""
    with TestClient(create_app(db_path=db_target, agents_paths=[DEMO_AGENT_DIR])) as client:
        made = client.post(f"/api/agents/{DEMO}/decide", json=MESSAGE).json()["id"]
    first = record_text(db_target, made)
    moved = tagged(db_target, [made], MEMBER)
    back = keep(db_target, {made: first})
    assert all(back[now] == old for old, now in moved.items())
