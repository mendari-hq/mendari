# SPDX-License-Identifier: Apache-2.0
"""ADR-0029, point 3, held by a machine: a `503` with a `Retry-After` kept nothing of the request.

The repository's own callers send again a request answered `503` with a `Retry-After`
(`mendari/retrying.py`, the console), and the API guide tells every integrator to: such an answer
promises that nothing of the request was kept. The re-check found routes that broke it, each a
request whose work committed and then met a busy store: a CDS order hook recorded an order and
was sent again (three decisions for two orders), an upload and a registry publish were kept and
then told `409`. So:

- **The backend records what each request's route commits** (`core/db.py` `keeping`, `kept`):
  a transaction that wrote and committed (SQLite: rows it changed; Postgres: its statements'
  command tags, read from the server's answers, no round trip), on whatever thread the route's
  work runs. What only counts what a request spends (a rate's bucket, a budget, a quota, the
  usage ledger, a token's day of use: `repeatable`) is no part of it: asking again spends again
  and keeps nothing twice.
- **Every answer to a busy store consults it** (`server/errors.py` `answered`): one met after
  the route kept part of its work is `PartlyDone`, with no `Retry-After` and words that say part
  of it was done, in the route's own shape, on every route of the engine and of the registry.
- **Nothing else gives a `503` its `Retry-After`**: the header is set in the few places that
  make every busy answer, and nowhere else (a 429's is a rate limit's).

The routes that can say exactly what was done say it in their own shape, tested where they are
(`tests/test_retry_after_kept_nothing.py`)."""

from __future__ import annotations

import ast
import json
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from mendari.core import clock
from mendari.core.audit import AuditStore, Counted
from mendari.core.db import keeping, kept, repeatable
from mendari.errors import (
    EvaluationCut,
    Exhausted,
    PartlyDone,
    Stopping,
    StoreBusy,
    Unavailable,
)
from mendari.hub import registry as registry_module
from mendari.hub.registry import create_registry_app
from mendari.providers.base import Metered
from mendari.server.app import create_app
from mendari.server.errors import unavailable_response
from tests.conftest import ROOT, TRIAGE_DIR, security_lines
from tests.test_store_uploads import _env as store_env

PACKAGE = ROOT / "src" / "mendari"


@pytest.fixture
def store(db_target: str) -> Iterator[AuditStore]:
    with AuditStore(db_target) as opened:
        yield opened


def inserted(store: AuditStore, *, exclusive: bool, then: BaseException | None = None) -> None:
    """One row written in a session of its own (a table outside the chain), then `then` raised
    inside that session, if given."""
    with store._db.session(exclusive=exclusive) as db:
        db.all(
            "INSERT INTO rate_limits (bucket, tat, expires_at) VALUES (?, 1, 1)",
            (f"kept-{threading.get_ident()}-{id(db)}",),
        )
        if then is not None:
            raise then


# -- the record ------------------------------------------------------------------------------


def test_reads_keep_nothing_and_outside_a_request_nothing_is_recorded(store: AuditStore) -> None:
    with keeping():
        assert store.holds("default") == []
        with store._db.snapshot() as db:
            db.all("SELECT 1 AS one")
        assert not kept()
    inserted(store, exclusive=False)
    assert not kept()  # no request: no record


@pytest.mark.parametrize("exclusive", [False, True])
def test_a_write_committed_is_kept(store: AuditStore, exclusive: bool) -> None:
    with keeping() as record:
        inserted(store, exclusive=exclusive)
        assert kept() and record.wrote


def test_a_write_rolled_back_is_not_kept(store: AuditStore) -> None:
    """A transaction that wrote and then raised keeps nothing (the chain's sessions, the plain
    ones on Postgres): a busy store met there leaves the request as it found it."""
    with keeping():
        with pytest.raises(StoreBusy):
            inserted(store, exclusive=True, then=StoreBusy("lock"))
        assert not kept()


def test_a_plain_session_s_write_is_kept_as_its_database_keeps_it(
    store: AuditStore, db_target: str
) -> None:
    """A plain session that wrote and then raised: on SQLite each of its writes committed as it
    ran, so it is kept; on Postgres the session is one transaction, rolled back."""
    with keeping():
        with pytest.raises(StoreBusy):
            inserted(store, exclusive=False, then=StoreBusy("statement"))
        assert kept() is (not db_target.startswith("postgres"))


def test_a_statement_that_changes_no_row_keeps_nothing(store: AuditStore) -> None:
    with keeping():
        with store._db.session(exclusive=False) as db:
            db.all("UPDATE rate_limits SET tat = 2 WHERE 1 = 0")
            db.all("DELETE FROM rate_limits WHERE 1 = 0")
        assert not kept()


def test_what_counts_a_request_s_spending_is_no_part_of_what_it_kept(store: AuditStore) -> None:
    """A rate's bucket, a budget and an organization's quota, a principal's daily cap, the usage
    ledger: asked again, the request spends again, and keeps nothing twice. Nor is a count
    given back anything kept (a job's slice gives back the count of the call its account
    turned away, and a busy store met after that is still one to send the request again to)."""
    with keeping():
        assert store.rate_take("kept-bucket", 1000, 10_000, now=1) is None
        day = clock.today().isoformat()
        store.consume_call("llm", budget=True, daily_limit=None, quota=("default", "llm", 5))
        store.consume_call("llm", budget=True, daily_limit=None, quota=("default", "llm", 5))
        store.give_back_call(Counted(day, "llm", ("default", "llm")))
        assert store.usage("llm") == 1 and store.org_usage("default") == {"llm": 1}
        assert store.consume_org("default", "decisions", daily_limit=5) == 1
        assert store.consume_principal("someone", daily_limit=5) == 1
        store.add_usage("decision", {"llm": Metered(calls=1, priced=1)})
        assert not kept()
        with repeatable():
            inserted(store, exclusive=False)
        assert not kept()


def test_one_request_s_record_is_its_own_and_its_threads_share_it(store: AuditStore) -> None:
    """The record is the request's: another request's writes are not in it, and the work its
    route hands to threads of its own (an evaluation's) is (a context is copied into each)."""
    import contextvars

    with keeping():
        with keeping():
            inserted(store, exclusive=False)
        assert not kept()
        context = contextvars.copy_context()
        thread = threading.Thread(
            target=context.run, args=(inserted, store), kwargs={"exclusive": False}
        )
        thread.start()
        thread.join(10)
        assert kept()


# -- every answer to a busy store consults it ------------------------------------------------


def busy_answer(path: str, *, wrote: bool, error: Unavailable | None = None) -> Any:
    """What a route at `path` answers a busy store with (or `error`: work the deployment cut
    short), its work having kept something (`wrote`) or not."""
    with keeping() as record:
        record.wrote = wrote
        return unavailable_response(path, StoreBusy("lock") if error is None else error)


# Work the deployment cut short, answered with a `Retry-After` too (ADR-0029, point 4): a stop,
# a daily count that ran out, and an evaluation either cut.
CUT: list[Unavailable] = [
    Stopping(),
    Exhausted("quota_exhausted", "eval_llm"),
    EvaluationCut(Stopping()),
    EvaluationCut(Exhausted("budget_exhausted", "llm")),
]


def registry_busy_answer(*, wrote: bool) -> Any:
    with keeping() as record:
        record.wrote = wrote
        return registry_module._busy(StoreBusy("lock"))


def routes(app: Any) -> list[str]:
    return sorted({route.path for route in app.routes if isinstance(route, APIRoute)})


def test_every_route_answers_a_busy_store_after_kept_work_with_no_retry_after(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each route of the engine (open mode, every optional part on) and of the registry: a busy
    store met before anything was kept is a `503` with a `Retry-After`, to send again; met after
    its work kept something, a `503` that says part of it was done, with none, in the route's
    own shape (OAuth's at the token endpoint, a page for a browser, an OperationOutcome on FHIR
    routes, JSON elsewhere). So is work the deployment cut short (`CUT`: its `429` for a daily
    count, before anything was kept)."""
    store_env(monkeypatch)  # memberships mode, with the agent store
    monkeypatch.setenv("MENDARI_REGISTRY", "on")
    engine = create_app(db_path=tmp_path / "engine.db", agents_paths=[TRIAGE_DIR])
    hub = create_registry_app(tmp_path / "registry.db")
    try:
        paths = routes(engine)
        assert len(paths) > 100, len(paths)
        for path in paths:
            refused = busy_answer(path, wrote=False)
            assert refused.status_code == 503 and "retry-after" in refused.headers, path
            partly = busy_answer(path, wrote=True)
            assert partly.status_code == 503 and "retry-after" not in partly.headers, path
            said = partly.body.decode()
            assert "Nothing was changed" not in said and "try again in a moment" not in said
            assert "changed something before the database" in said or "cannot take" in said, (
                path,
                said,
            )
            for error in CUT:
                refused = busy_answer(path, wrote=False, error=error)
                assert refused.status_code in (503, 429), (path, error)
                assert "retry-after" in refused.headers, (path, error)
                partly = busy_answer(path, wrote=True, error=error)
                assert partly.status_code == 503 and "retry-after" not in partly.headers, path
                said = partly.body.decode()
                assert "before it was cut short" in said or "cannot take" in said, (path, said)
        for _ in routes(hub):
            assert "retry-after" in registry_busy_answer(wrote=False).headers
            partly = registry_busy_answer(wrote=True)
            assert partly.status_code == 503 and "retry-after" not in partly.headers
            assert '"error":"PartlyDone"' in partly.body.decode()
    finally:
        engine.state.registry_store.close()


def test_a_request_s_answer_after_kept_work_is_said_in_the_security_log(
    capsys: pytest.CaptureFixture[str],
) -> None:
    partly = busy_answer("/api/review/x", wrote=True)
    assert json.loads(partly.body)["error"] == PartlyDone.__name__
    said = [line for line in security_lines(capsys.readouterr().out) if line["event"] != "request"]
    assert [(line["event"], line["reason"]) for line in said] == [("store.partial", "lock")]


# Where a `Retry-After` is set on an answer, by file under src/mendari and function: each is
# where every busy store's answer is made, or a rate limit's (a 429).
RETRY_AFTER_SET = {
    ("server/errors.py", "retry_headers"): "every busy store's and every rate limit's answer",
    ("server/errors.py", "unavailable_response"): "the token endpoint's, from `retry_headers`",
    ("server/backend_services.py", "oauth_error"): "the token endpoint's, from those above",
    ("hub/registry.py", "_rate_limited"): "a registry's rate limit: a 429",
    ("hub/registry.py", "site_record_body"): "a site key's rate limit: a 429",
    ("server/idempotency.py", "settle"): (
        "a key another request holds: a 409 whose wait is its lease's, which keeps nothing "
        "(ADR-0037, section 2, point 5)"
    ),
    ("server/idempotency.py", "prior_hold"): "a 409 for the remaining lease of an active hold",
    ("server/cds_replay.py", "_settled"): "a pending hook, resumed under its original key",
    ("server/store_routes.py", "advance_job"): "a settled slice names the wait before a new step",
    ("server/idempotency.py", "_reply"): "repeats that exact settled job-step wait",
    ("client/_client.py", "_send"): "reads the server's delay for the SDK caller",
    ("server/fhir_contract.py", "describe"): "describes the FHIR response in OpenAPI",
    ("server/fhir_contract.py", "describe_smart"): "describes the SMART response in OpenAPI",
    ("server/registry_contract.py", "describe"): "describes registry responses in OpenAPI",
    ("server/store_contract.py", "describe"): "describes store responses in OpenAPI",
}


def test_nothing_else_gives_an_answer_its_retry_after() -> None:
    """A `503` with a `Retry-After` is made where every busy answer is made, which consults what
    the request kept (`answered`): a route that set its own could promise what it did not
    keep."""
    found = set()
    for path in sorted(PACKAGE.rglob("*.py")):
        tree = ast.parse(path.read_text(), filename=str(path))
        owner: dict[int, str] = {}
        for function in ast.walk(tree):
            if isinstance(function, ast.FunctionDef | ast.AsyncFunctionDef):
                for node in ast.walk(function):
                    owner[id(node)] = function.name
        for node in ast.walk(tree):
            is_key = isinstance(node, ast.Constant) and str(node.value).lower() == "retry-after"
            if not is_key:
                continue
            file = path.relative_to(PACKAGE).as_posix()
            if file in ("retrying.py", "providers/http.py", "standards/bulk.py", "server/cors.py"):
                continue  # read from another server's answer, or named to a browser
            if file == "server/api_docs.py":
                continue  # the API's description of a 429
            found.add((file, owner.get(id(node), "")))
    assert found <= set(RETRY_AFTER_SET), found - set(RETRY_AFTER_SET)


def test_a_route_that_kept_part_of_its_work_says_so_and_is_not_sent_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A real route, end to end: the token endpoint claims the assertion's `jti` (once, for
    good), then issues the token, and the store is busy from the claim on. Its answer is OAuth's
    `temporarily_unavailable` with no `Retry-After`: sent again, the same assertion would be
    refused (its `jti` is spent), so nothing tells its caller to send it again; the security log
    says `store.partial`. It said `Retry-After` and "try again"."""
    from tests.test_retry_after_kept_nothing import busy_once_kept
    from tests.test_store_busy import (
        PUBLIC_URL,
        RSA_KEY,
        BackendServer,
        ask,
        assertion,
        backend_on,
    )

    backend_on(monkeypatch)
    monkeypatch.setenv("MENDARI_RATE_LIMITS", "off")
    db = str(tmp_path / "token.db")
    with TestClient(create_app(db_path=db), base_url=PUBLIC_URL) as http:
        client_id = BackendServer(http, db).register()
        capsys.readouterr()
        with monkeypatch.context() as busy:
            refused = busy_once_kept(busy)
            answer = ask(http, assertion(RSA_KEY, client_id), "system/*.rs")
    assert refused, "the store was busy after the claim"
    assert answer.status_code == 503 and "retry-after" not in answer.headers, answer.headers
    assert answer.json()["error"] == "temporarily_unavailable"
    events = [line["event"] for line in security_lines(capsys.readouterr().out)]
    assert "store.partial" in events, events
