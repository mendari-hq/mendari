# SPDX-License-Identifier: Apache-2.0
"""A regression test for each fixed bug in the dashboard's scripts that had none (survey §3.2,
wave W12); the others are in `tests/test_bug_history.py`. Each names the commit that fixed it.

A module is imported as the page imports it (`/static/<module>.js`), on the live dashboard of
`tests/browser/conftest.py`. Everything is synthetic.
"""

from __future__ import annotations

import json
import re

import httpx
import pytest
from playwright.sync_api import Page, Route, expect

from tests.browser.conftest import TRIAGE
from tests.browser.test_dashboard import open_agent

pytestmark = pytest.mark.browser

# Turns a loop that never ends into an error the test reads: every `push` past a million throws.
RUNAWAY_GUARD = """
  const push = Array.prototype.push;
  let pushed = 0;
  Array.prototype.push = function (...items) {
    if (++pushed > 1_000_000) throw new Error("a loop that never ends");
    return push.apply(this, items);
  };
  const unguard = () => { Array.prototype.push = push; };
"""


def test_a_log_axis_over_no_positive_value_is_one_decade(page: Page) -> None:
    """5c71601d: a log axis over values none of which is positive (every configuration free)
    had no decade to stand on; it is one decade, 1 to 10, and the chart draws."""
    open_agent(page, TRIAGE)
    drawn = page.evaluate(
        """async () => {"""
        + RUNAWAY_GUARD
        + """
          try {
            const charts = await import(new URL("/static/charts.js", location).href);
            const box = document.createElement("div");
            box.style.width = "600px";
            document.body.append(box);
            const point = (x, i) => ({ x, y: 0.5, title: `p${i}`, rows: [] });
            box.innerHTML = charts.chartHtml({
              id: "free-only", type: "scatter",
              x: { kind: "log", title: "Cost" }, y: { kind: "rate", title: "Accuracy" },
              points: [0, 0, null].map(point),
            });
            charts.wireCharts(box);
            await new Promise((resolve) => requestAnimationFrame(() => setTimeout(resolve, 50)));
            const svg = box.querySelector(".chart-plot svg");
            const text = svg ? svg.outerHTML : "";
            const labels = svg ? [...svg.querySelectorAll("text")].map((t) => t.textContent) : [];
            box.remove();
            const decade = ["1", "10"].every((t) => labels.includes(t));
            return { bad: /NaN|Infinity/.test(text), decade };
          } catch (error) {
            return { error: String(error) };
          } finally {
            unguard();
          }
        }"""
    )
    assert drawn == {"bad": False, "decade": True}


def test_a_numeric_enum_is_read_back_as_a_number(page: Page) -> None:
    """5c71601d: a select of an integer or number enum sent its choice back as a string, which
    the input's schema then refused."""
    open_agent(page, TRIAGE)
    model = page.evaluate(
        """async () => {
          const form = await import(new URL("/static/form.js", location).href);
          const schema = {
            type: "object",
            properties: {
              count: { type: "integer", enum: [1, 2, 3] },
              share: { type: ["number", "null"], enum: [0.5, 1.5] },
              word: { type: "string", enum: ["1", "2"] },
            },
          };
          const built = form.schemaForm(schema, {}, "bug");
          const box = document.createElement("div");
          box.innerHTML = built.html;
          document.body.append(box);
          form.wireSchemaForm(box, () => built);
          for (const [path, value] of [["count", "2"], ["share", "1.5"], ["word", "2"]]) {
            const select = box.querySelector(`select[data-path='${JSON.stringify([path])}']`);
            select.value = value;
            select.dispatchEvent(new Event("input", { bubbles: true }));
          }
          box.remove();
          return built.model;
        }"""
    )
    assert model == {"count": 2, "share": 1.5, "word": "2"}
    assert isinstance(model["count"], int) and isinstance(model["word"], str)


def test_a_view_named_like_an_inherited_property_loads_the_default_shape(page: Page) -> None:
    """abd56175: the loading shape was looked up by any name, so `constructor` (or `toString`)
    found Object's own function and drew its source as the placeholder."""
    open_agent(page, TRIAGE)
    shapes = page.evaluate(
        """async () => {
          const { skeleton } = await import(new URL("/static/skeleton.js", location).href);
          const names = ["constructor", "toString", "__proto__", "hasOwnProperty", "valueOf"];
          return { fallback: skeleton("no-such-view"), named: names.map((name) => skeleton(name)) };
        }"""
    )
    assert all(shape == shapes["fallback"] for shape in shapes["named"])
    assert "function" not in json.dumps(shapes["named"])


OPEN = "id => { location.hash = `#audit/${id}`; }"


def test_a_slow_record_never_replaces_the_one_opened_after_it(page: Page, live_server: str) -> None:
    """5c71601d: the drawer of a record whose answer came late replaced the newer drawer opened
    meanwhile (and read an input nobody opened)."""
    first, second = httpx.get(
        f"{live_server}/api/audit", params={"agent_id": TRIAGE, "limit": 2}
    ).json()
    open_agent(page, TRIAGE, "audit")
    held: list[Route] = []
    late = re.compile(rf".*/api/audit/{re.escape(first['id'])}$")
    page.route(late, lambda route: held.append(route))
    # Opened as a click on a link opens it (the page's own hash), so the first stays in flight.
    with page.expect_request(late):
        page.evaluate(OPEN, first["id"])
    page.evaluate(OPEN, second["id"])
    dialog = page.get_by_role("dialog")
    expect(dialog).to_contain_text(second["id"])
    record = httpx.get(f"{live_server}/api/audit/{first['id']}").json()
    with page.expect_response(late):
        for route in held:  # the first record's answer, after the second is shown
            route.fulfill(json=record)
    page.unroute(late)
    page.wait_for_timeout(300)  # time for any render the late answer could start
    expect(dialog).to_contain_text(second["id"])
    expect(dialog).not_to_contain_text(first["id"])
    expect(page).to_have_url(re.compile(f"#audit/{second['id']}$"))


def test_an_evaluation_finishing_after_its_tab_was_left_throws_nothing(page: Page) -> None:
    """5c71601d: a run that finished after the person had left the tab wrote its report into
    elements no longer on the page, and threw."""
    errors: list[str] = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    open_agent(page, TRIAGE, "evals")
    page.goto("/#evals/run")
    held: list[Route] = []
    page.route(
        "**/evals",
        lambda route: held.append(route) if route.request.method == "POST" else route.continue_(),
    )
    page.get_by_role("button", name="Run evaluation").click()
    expect(page.locator(".run-progress")).to_be_visible()
    page.locator('.nav a[data-view="audit"]').click()
    expect(page.locator("main h1")).to_have_text("Audit trail")
    with page.expect_response("**/evals") as finished:
        for route in held:  # the run ends now, on another view
            route.continue_()
    assert finished.value.status == 200
    page.unroute("**/evals")
    page.wait_for_timeout(300)
    expect(page.locator("main h1")).to_have_text("Audit trail")
    assert errors == []
