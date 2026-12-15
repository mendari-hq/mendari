# SPDX-License-Identifier: Apache-2.0
"""`mendari audit replay --db`: a read-only, organization-scoped scan of a store's decisions
(ADR-0040, section 1), on SQLite and Postgres. Today's `/5` records are all `legacy`: the scan
gives the exact denominator and exits 2. Every row's bytes are tied to `record_sha256` and a
verified chain prefix before the reader sees them; nothing is written, and nothing of a record's
content reaches the output."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from mendari import Decision, load_agent
from mendari.cli import main
from mendari.core import tenancy
from mendari.core.audit import AuditStore
from mendari.core.audit import _replay_scan as scanner
from mendari.evals.harness import load_dataset
from tests.conftest import DEMO_AGENT_DIR, ROOT
from tests.support.released import catalog, downgrade, execute, postgres

MARKER = "Synthetic-marker-7f3a9c"


@pytest.fixture(scope="module")
def cases() -> list[dict[str, Any]]:
    agent = load_agent(DEMO_AGENT_DIR)
    records = load_dataset(agent.path("data/test.jsonl"), name="test").records[:6]
    return [record["input"] for record in records]


def _decide(target: str, inputs: list[dict[str, Any]], org: str | None = None) -> list[str]:
    """Record a demo decision for each input in `org` (None: the default organization), and
    return their ids in order."""
    agent = load_agent(DEMO_AGENT_DIR)
    made = []
    with AuditStore(target) as store, tenancy.acting_for(org):
        for one in inputs:
            result = Decision(agent)(one)
            store.record(result, one)
            made.append(result.id)
    return made


def _scan(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, list[dict[str, Any]]]:
    code = main(["audit", "replay", *args])
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    return code, lines


def _query(target: str, sql: str) -> list[tuple[Any, ...]]:
    if postgres(target):
        import psycopg

        with psycopg.connect(target) as connection:
            return [tuple(row) for row in connection.execute(sql).fetchall()]
    with closing(sqlite3.connect(target)) as connection:
        return [tuple(row) for row in connection.execute(sql).fetchall()]


def _tables(target: str) -> dict[str, int]:
    """Each table's row count: the events, settings, ledger and key rows among them."""
    return {
        name: int(_query(target, f'SELECT COUNT(*) FROM "{name}"')[0][0])
        for name in sorted(catalog(target)["columns"])
    }


def test_demo_decisions_scan_as_legacy_with_the_exact_denominator(
    db_target: str, cases: list[dict[str, Any]], capsys: pytest.CaptureFixture[str]
) -> None:
    made = _decide(db_target, cases)
    code, lines = _scan(capsys, "--db", db_target, "--org", "default")
    *rows, summary = lines
    assert code == 2
    assert [row["decision"] for row in rows] == made
    assert all(row["status"] == "legacy" and row["authenticated"] for row in rows)
    assert all(row["evidence"] is None for row in rows)
    assert summary["rows"] == len(made) and summary["counts"] == {"legacy": len(made)}
    assert summary["authenticated"] == len(made) and summary["end"]
    assert "incomplete" not in summary
    code, lines = _scan(capsys, "--db", db_target, "--all-orgs", "--candidate")
    assert code == 2 and lines[-1]["candidates"] == {"not_run": len(made)}


def test_one_changed_byte_makes_only_that_row_invalid(
    db_target: str, cases: list[dict[str, Any]], capsys: pytest.CaptureFixture[str]
) -> None:
    made = _decide(db_target, cases[:4])
    execute(
        db_target,
        'UPDATE decisions SET record = replace(record, \'"outcome":"\', \'"outcome":" \') '
        f"WHERE id = '{made[2]}'",
    )
    _, lines = _scan(capsys, "--db", db_target, "--org", "default")
    *rows, summary = lines
    by_id = {row["decision"]: row for row in rows}
    assert by_id[made[2]]["status"] == "invalid" and by_id[made[2]]["evidence"] == "digest"
    assert not by_id[made[2]]["authenticated"]
    assert all(by_id[i]["status"] == "legacy" for i in made if i != made[2])
    assert summary["counts"] == {"legacy": 3, "invalid": 1} and summary["authenticated"] == 3


def test_a_broken_chain_invalidates_the_rows_from_the_break(
    db_target: str, cases: list[dict[str, Any]], capsys: pytest.CaptureFixture[str]
) -> None:
    made = _decide(db_target, cases[:4])
    execute(
        db_target,
        "UPDATE audit_events SET created_at = created_at || ' ' WHERE seq = ("
        f"SELECT seq FROM audit_events WHERE decision_id = '{made[2]}' "
        "AND event = 'decision.created')",
    )
    _, lines = _scan(capsys, "--db", db_target, "--org", "default")
    rows = {row["decision"]: row for row in lines[:-1]}
    assert [rows[i]["evidence"] for i in made] == [None, None, "chain", "chain"]


def test_an_organization_never_sees_another_organizations_decisions(
    db_target: str, cases: list[dict[str, Any]], capsys: pytest.CaptureFixture[str]
) -> None:
    # Ids whose text holds another's ("a" in "a-b"), the same inputs in each organization, and
    # the default organization beside them.
    first = _decide(db_target, cases[:3], "a")
    second = _decide(db_target, cases[:2], "a-b")
    default = _decide(db_target, cases[:1])
    for org, own in (("a", first), ("a-b", second), ("default", default), ("b", [])):
        code, lines = _scan(capsys, "--db", db_target, "--org", org)
        *rows, summary = lines
        assert [row["decision"] for row in rows] == own, org
        assert summary["rows"] == len(own) and code == 2
    _, lines = _scan(capsys, "--db", db_target, "--all-orgs")
    assert [row["decision"] for row in lines[:-1]] == first + second + default


def test_a_row_moved_to_another_organization_is_out_of_both_scopes(
    db_target: str, cases: list[dict[str, Any]], capsys: pytest.CaptureFixture[str]
) -> None:
    moved, kept = _decide(db_target, cases[:2], "a")
    execute(db_target, f"UPDATE decisions SET org = 'b' WHERE id = '{moved}'")
    _, lines = _scan(capsys, "--db", db_target, "--org", "a")
    assert [row["decision"] for row in lines[:-1]] == [kept]
    _, lines = _scan(capsys, "--db", db_target, "--org", "b")
    assert lines == [
        {"rows": 0, "counts": {}, "authenticated": 0, "end": lines[0]["end"], "position": None}
    ]
    _, lines = _scan(capsys, "--db", db_target, "--all-orgs")
    rows = {row["decision"]: row for row in lines[:-1]}
    assert rows[moved]["evidence"] == "organization" and rows[kept]["status"] == "legacy"


def test_a_scan_resumes_after_an_interruption_and_refuses_a_moved_end(
    db_target: str, cases: list[dict[str, Any]], capsys: pytest.CaptureFixture[str]
) -> None:
    made = _decide(db_target, cases)
    code, lines = _scan(capsys, "--db", db_target, "--org", "default", "--budget", "2")
    first = lines[-1]
    assert code == 2 and first["incomplete"] and first["rows"] == 2
    seen = [row["decision"] for row in lines[:-1]]
    # Decisions recorded after the pinned end are never part of the resumed scan.
    later = _decide(db_target, cases[:2])
    end = first["end"]
    while True:
        code, lines = _scan(
            capsys, "--db", db_target, "--org", "default", "--end", end,
            "--resume", str(lines[-1]["position"]), "--budget", "3",
        )  # fmt: skip
        seen += [row["decision"] for row in lines[:-1]]
        assert lines[-1]["end"] == end
        if not lines[-1].get("incomplete"):
            break
    assert seen == made and not set(later) & set(seen)
    code, lines = _scan(capsys, "--db", db_target, "--org", "default")
    assert [row["decision"] for row in lines[:-1]] == made + later
    for moved in ("0" * 64, end[::-1]):
        code, lines = _scan(
            capsys, "--db", db_target, "--org", "default", "--end", moved, "--resume", "1"
        )
        assert (code, lines) == (2, [{"rows": 0, "counts": {}, "refused": "end"}])
    code, lines = _scan(capsys, "--db", db_target, "--org", "default", "--end", end,
                        "--resume", "999999")  # fmt: skip
    assert (code, lines) == (2, [{"rows": 0, "counts": {}, "refused": "position"}])


def test_a_lost_snapshot_reports_where_to_resume(
    db_target: str,
    cases: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    made = _decide(db_target, cases[:4])
    real = scanner._checked
    calls = []

    def flaky(*args: Any) -> Any:
        calls.append(1)
        if len(calls) == 3:
            raise sqlite3.OperationalError("synthetic: the snapshot is gone")
        return real(*args)

    monkeypatch.setattr(scanner, "_checked", flaky)
    seen: list[str] = []
    with AuditStore(db_target, read_only=True) as store:
        summary = store.replay_scan(org="default", emit=lambda row: seen.append(row.decision))
    assert summary["incomplete"] and summary["exit"] == 2 and seen == made[:2]
    monkeypatch.setattr(scanner, "_checked", real)
    with AuditStore(db_target, read_only=True) as store:
        rest = store.replay_scan(
            org="default",
            resume=summary["position"],
            end=summary["end"],
            emit=lambda row: seen.append(row.decision),
        )
    assert seen == made and rest["rows"] == 2 and "incomplete" not in rest


def test_pages_are_bounded_by_rows_and_bytes_with_gaps(
    db_target: str, cases: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    made = _decide(db_target, cases)  # other events lie between the creations: gaps
    with AuditStore(db_target, read_only=True) as store:
        for count, size in ((2, scanner.PAGE_BYTES), (scanner.PAGE_ROWS, 1)):
            monkeypatch.setattr(scanner, "PAGE_ROWS", count)
            monkeypatch.setattr(scanner, "PAGE_BYTES", size)
            rows: list[Any] = []
            store.replay_scan(org="default", emit=rows.append)
            assert [row.decision for row in rows] == made


def test_records_are_read_in_ranges_and_bounded(
    db_target: str, cases: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    made = _decide(db_target, cases[:2])
    monkeypatch.setattr(scanner, "CHUNK_BYTES", 7)
    with AuditStore(db_target, read_only=True) as store:
        rows: list[Any] = []
        store.replay_scan(org="default", emit=rows.append)
        assert [row.report.status for row in rows] == ["legacy", "legacy"]
        monkeypatch.setattr(scanner, "MAX_RECORD", 100)
        rows = []
        store.replay_scan(org="default", emit=rows.append)
    assert [(row.decision, row.evidence) for row in rows] == [(i, "size") for i in made]


def test_the_scan_writes_nothing(
    db_target: str, cases: list[dict[str, Any]], capsys: pytest.CaptureFixture[str]
) -> None:
    _decide(db_target, cases[:3])
    before = (catalog(db_target), _tables(db_target))
    for scope in (("--org", "default"), ("--all-orgs", "--candidate")):
        code, _ = _scan(capsys, "--db", db_target, *scope)
        assert code == 2
    assert (catalog(db_target), _tables(db_target)) == before


def test_an_older_store_is_refused_without_a_change(
    db_target: str, cases: list[dict[str, Any]], capsys: pytest.CaptureFixture[str]
) -> None:
    _decide(db_target, cases[:2])
    downgrade(db_target, "engine", to=4)
    before = (catalog(db_target), _tables(db_target))
    code = main(["audit", "replay", "--db", db_target, "--org", "default"])
    captured = capsys.readouterr()
    assert code == 2
    assert json.loads(captured.out) == {"rows": 0, "counts": {}, "refused": "not_migrated"}
    assert "mendari migrate" in captured.err
    assert (catalog(db_target), _tables(db_target)) == before


def test_no_content_reaches_the_output(db_target: str, capsys: pytest.CaptureFixture[str]) -> None:
    _decide(db_target, [{"message": {"body": f"{MARKER}: please refill my inhaler."}}])
    assert MARKER in _query(db_target, "SELECT record FROM decisions")[0][0]  # it is planted
    for scope in (("--org", "default"), ("--all-orgs", "--candidate")):
        main(["audit", "replay", "--db", db_target, *scope])
        captured = capsys.readouterr()
        assert MARKER not in captured.out + captured.err
    execute(db_target, "UPDATE decisions SET record = record || ' '")  # every row: invalid
    for scope in (("--org", "default"), ("--all-orgs", "--candidate")):
        main(["audit", "replay", "--db", db_target, *scope])
        captured = capsys.readouterr()
        assert MARKER not in captured.out + captured.err
        assert "Error" not in captured.out + captured.err


def test_the_options_go_together(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    target = str(tmp_path / "audit.db")
    AuditStore(target).close()
    assert main(["audit", "replay", "--db", target]) == 1
    assert main(["audit", "replay", "--db", target, "--org", "a", "--resume", "1"]) == 1
    assert main(["audit", "replay", "--db", target, "--org", "a", "--budget", "0"]) == 1
    member = tmp_path / "member.json"
    member.write_text("{}")
    assert main(["audit", "replay", "--record", str(member), "--org", "a"]) == 1
    assert main(["audit", "replay", "--db", target, "--org", "a", "--all-orgs"]) == 1
    capsys.readouterr()
    with AuditStore(target, read_only=True) as store, pytest.raises(ValueError):
        store.replay_scan(org=None)


def test_no_socket_is_opened(tmp_path: Path, cases: list[dict[str, Any]]) -> None:
    target = str(tmp_path / "audit.db")
    made = _decide(target, cases[:2])
    program = f"""
import sys
from mendari.cli import main

def audit(event, args):
    if event.startswith('socket.'):
        raise RuntimeError('socket')
sys.addaudithook(audit)
code = main(['audit', 'replay', '--db', {target!r}, '--all-orgs', '--candidate'])
import socket
try:
    socket.socket()
except RuntimeError:
    sys.exit(code)  # the hook was in force throughout
sys.exit(9)
"""
    completed = subprocess.run(
        [sys.executable, "-c", program], cwd=ROOT, capture_output=True, text=True, check=False
    )
    lines = [json.loads(line) for line in completed.stdout.splitlines()]
    assert completed.returncode == 2, completed.stderr
    assert [row["decision"] for row in lines[:-1]] == made
