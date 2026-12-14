# SPDX-License-Identifier: Apache-2.0
"""The synchronous evaluation button holds one request across a lost success."""

from __future__ import annotations

from pathlib import Path
from uuid import UUID

import pytest
from playwright.sync_api import Browser, Route, expect

from mendari.core.audit import AuditStore
from mendari.server.app import create_app
from tests.browser.conftest import serving
from tests.conftest import TRIAGE_DIR
from tests.test_busy_evaluations import EVALS

pytestmark = pytest.mark.browser


def test_recover_one_run_then_show_a_paid_refusal_without_retry(
    tmp_path: Path, browser: Browser
) -> None:
    target = tmp_path / "evaluation.db"
    app = create_app(db_path=target, agents_paths=[TRIAGE_DIR])
    sent: list[str] = []
    notice = "A new attempt may be paid for again."

    def intercept(route: Route) -> None:
        sent.append(route.request.headers.get("idempotency-key", ""))
        if len(sent) == 1:
            first = route.fetch()
            assert first.status == 200
            first.dispose()
            route.fulfill(status=200, content_type="application/json", body='{"run":')
        elif 2 <= len(sent) <= 4:
            route.fulfill(status=409, headers={"Retry-After": "1"}, json={"detail": "in progress"})
        elif len(sent) == 5:
            replay = route.fetch()
            assert replay.headers["idempotent-replayed"] == "true"
            route.fulfill(response=replay)
            replay.dispose()
        else:
            route.fulfill(
                status=503,
                json={"error": "EvaluationUnrecorded", "paid_again": True, "detail": notice},
            )

    with serving(app) as port, browser.new_context(base_url=f"http://127.0.0.1:{port}") as context:
        page = context.new_page()
        page.route(f"**{EVALS}", intercept)
        page.goto("/#evals/run")
        button = page.get_by_role("button", name="Run evaluation")
        button.click()
        expect(page.locator("#run-report .stats-primary")).to_be_visible(timeout=15000)
        assert len(sent) == 5 and len(set(sent)) == 1 and UUID(sent[0]).version == 4
        button.click()
        expect(page.locator("#run-report")).to_contain_text(notice)
        expect(button).to_be_enabled()
        assert len(sent) == 6 and sent[5] != sent[0] and UUID(sent[5]).version == 4
        with AuditStore(target) as store:
            assert len(store.reports()) == 1


def test_the_evaluation_deadline_aborts_an_unanswered_fetch(
    tmp_path: Path, browser: Browser
) -> None:
    app = create_app(db_path=tmp_path / "slow.db", agents_paths=[TRIAGE_DIR])
    with serving(app) as port, browser.new_context(base_url=f"http://127.0.0.1:{port}") as context:
        page = context.new_page()
        page.clock.install()
        page.goto("/#evals/run")
        button = page.get_by_role("button", name="Run evaluation")
        expect(button).to_be_enabled()
        page.evaluate(
            """path => {
                const actual = window.fetch;
                window.attempts = 0;
                window.fetch = (url, options) => {
                    if (url !== path) return actual(url, options);
                    window.attempts++;
                    return new Promise((resolve, reject) => {
                        options.signal?.addEventListener("abort", () => {
                            window.aborted = true;
                            reject(new DOMException("aborted", "AbortError"));
                        });
                    });
                };
            }""",
            EVALS,
        )
        button.click()
        page.wait_for_function("window.attempts === 1")
        page.clock.fast_forward(300_001)
        expect(page.locator("#run-report")).to_contain_text("Check History")
        expect(button).to_be_enabled()
        assert page.evaluate("[window.attempts, window.aborted]") == [1, True]
