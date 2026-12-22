// SPDX-License-Identifier: Apache-2.0
// Figures: how the console draws counts of cases. The outcome dial (one spoke a decision, beside a
// key with each outcome's k of n), critical cases (one square a case, a missed one hollow), and a
// comparison of configurations (each share with its interval on one scale). Every number shown is a
// figure the server worked out (mendari.figures/1) and is in the text beside the drawing, so a
// drawing is for the eye only, or a chart (charts.js) whose marks say the same.

import { chartHtml } from "./charts.js";
import { esc, evidenceMark, figureHtml, OUTCOMES, outcomeText, share, shown } from "./ui.js";

const drawn = (figure) => Boolean(figure && figure.n);

// `outcomes`: { AUTO: figure, … }, disjoint shares of the same cases. One that is missing, or that
// is not of the same cases, is never drawn as a zero: the figures are listed without the dial.
export function outcomeDial(id, outcomes, { unit = "decisions" } = {}) {
  const parts = OUTCOMES.map((o) => ({ key: o, figure: outcomes?.[o] }));
  const total = parts[0].figure?.n;
  const whole = parts.every((p) => drawn(p.figure) && p.figure.n === total)
    && parts.reduce((sum, p) => sum + p.figure.k, 0) === total;
  const key = `<ul class="outcome-key">${parts.map(({ key: o, figure }) => `<li data-outcome="${o}">
      <i class="swatch bg-${o}" aria-hidden="true"></i><span>${esc(outcomeText(o))}</span><span class="outcome-figure">${figureHtml(figure)}</span></li>`).join("")}</ul>`;
  if (!whole) return key;
  return `<div class="outcome-figure-row">${chartHtml({
    id,
    type: "dial",
    ariaLabel: `Outcomes of ${total} ${unit}: ${parts.map((p) => `${outcomeText(p.key)} ${p.figure.k}`).join(", ")}.`,
    total, unit,
    parts: parts.map((p) => ({ label: outcomeText(p.key), swatch: p.key, count: p.figure.k, text: shown(p.figure) })),
    data: {
      rows: parts,
      columns: [
        { key: "outcome", label: "Outcome", cell: (p) => esc(outcomeText(p.key)) },
        { key: "count", label: "Count", numeric: true, sort: (p) => p.figure.k, cell: (p) => figureHtml(p.figure) },
      ],
    },
  })}${key}</div>`;
}

const TILES = 240; // one square a case up to here; more cases are drawn as one proportional strip

function caseTiles({ k, n }) {
  if (n > TILES) {
    return `<svg class="cases" viewBox="0 0 400 16" preserveAspectRatio="none" aria-hidden="true">
      <rect class="case-missed" x="0.5" y="0.5" width="399" height="15"/><rect class="case-caught" width="${(400 * k) / n}" height="16"/></svg>`;
  }
  const columns = Math.min(n, Math.max(10, Math.ceil(Math.sqrt(n * 4))));
  const [w, h] = [columns * 12, Math.ceil(n / columns) * 12];
  return `<svg class="cases" viewBox="0 0 ${w} ${h}" width="${w * 1.6}" aria-hidden="true">${Array.from({ length: n }, (_, i) =>
    `<rect class="${i < k ? "case-caught" : "case-missed"}" x="${(i % columns) * 12 + 1.5}" y="${Math.floor(i / columns) * 12 + 1.5}" width="9" height="9" rx="2"/>`).join("")}</svg>`;
}

// Critical cases automated, caught or not. One not known is never said to be none.
function automatedWords(count) {
  if (!Number.isInteger(count)) return "";
  return count ? `<b class="miss">${count} decided with no person.</b>` : "None was decided without a person.";
}

// `items`: [{ name, detected (a figure), automated (a count), insufficient }], a critical label each.
export function criticalCases(items, min) {
  const known = items.filter((item) => drawn(item.detected));
  if (!known.length) return `<p class="muted">No case of this set has a critical label.</p>`;
  return known.map(({ name, detected, automated, insufficient }) => {
    const missed = detected.n - detected.k;
    return `<div class="critical-cases">
      <div class="critical-name">${esc(name)}</div>
      <div class="big-figure">${figureHtml(detected)}</div>
      ${caseTiles(detected)}
      <p class="case-note">${detected.n <= TILES ? "One square a case. " : ""}${missed
        ? `<b class="miss">${missed} missed</b>, drawn hollow.` : "Every one was caught."}
        ${automatedWords(automated)}${evidenceMark(insufficient, min)}</p>
    </div>`;
  }).join("");
}

// Configurations on one scale from none to all: the dot is the share, the whisker its interval.
// `measures`: [{ key, label, better: "higher" | "lower", figure(row) }]; `rows`: [{ name, deployed, row }].
const COMPARISONS = new Map(); // id -> { measures, rows }

export function comparisonPlot(id, measures, rows) {
  const usable = measures.filter((m) => rows.some((r) => drawn(m.figure(r.row))));
  if (rows.length < 2 || !usable.length) return "";
  COMPARISONS.set(id, { measures: usable, rows });
  return `<section class="comparison" data-comparison="${esc(id)}" aria-labelledby="${esc(id)}-title">
    <div class="row"><h3 id="${esc(id)}-title">Configurations compared</h3><span class="grow"></span>
      <label class="comparison-measure"><span class="sr-only">Measure</span><select>${usable.map((m) =>
        `<option value="${esc(m.key)}">${esc(m.label)}</option>`).join("")}</select></label></div>
    <div class="plot">${plotRows(usable[0], rows)}</div></section>`;
}

function plotRows(measure, rows) {
  const at = (value) => `${(100 * value).toFixed(2)}%`;
  return `${rows.map(({ name, deployed, row }) => {
    const figure = measure.figure(row);
    const mark = drawn(figure) ? `<svg width="100%" height="32" aria-hidden="true">
        ${[0, 25, 50, 75, 100].map((x) => `<line class="plot-grid" x1="${x}%" x2="${x}%" y1="0" y2="32"/>`).join("")}
        <line class="plot-base" x1="0" x2="100%" y1="16" y2="16"/>
        <line class="plot-interval" x1="${at(figure.low)}" x2="${at(figure.high)}" y1="16" y2="16"/>
        ${[figure.low, figure.high].map((x) => `<line class="plot-cap" x1="${at(x)}" x2="${at(x)}" y1="10" y2="22"/>`).join("")}
        <circle class="plot-dot" cx="${at(share(figure))}" cy="16" r="5.5"/></svg>` : "";
    return `<div class="plot-row${deployed ? " deployed" : ""}"><span class="plot-name">${esc(name)}${deployed ? ` <span class="badge deployed">Deployed</span>` : ""}</span>
      <span class="plot-mark">${mark}</span><span class="plot-count">${figureHtml(figure)}</span></div>`;
  }).join("")}
    <div class="plot-axis" aria-hidden="true"><span></span><span class="plot-ends"><span>None</span><span>Half</span><span>All</span></span><span></span></div>
    <p class="chart-note">The dot is the share, the line its interval (95% confidence). ${measure.better === "lower" ? "Lower" : "Higher"} is better.</p>`;
}

export function wireFigures(root) {
  for (const id of COMPARISONS.keys()) {
    if (!document.querySelector(`[data-comparison="${CSS.escape(id)}"]`)) COMPARISONS.delete(id);
  }
  root.querySelectorAll("[data-comparison]").forEach((section) => {
    if (section.dataset.wired) return;
    section.dataset.wired = "1";
    section.querySelector("select").addEventListener("change", (event) => {
      const { measures, rows } = COMPARISONS.get(section.dataset.comparison);
      section.querySelector(".plot").innerHTML = plotRows(measures.find((m) => m.key === event.target.value), rows);
    });
  });
}

// A share in a table's cell: the figure, and a bar under it for the eye.
export function figureCell(figure) {
  const part = share(figure);
  return `${figureHtml(figure)}${part === null ? "" : `<span class="meter plain" aria-hidden="true"><span style="width:${100 * part}%"></span></span>`}`;
}
