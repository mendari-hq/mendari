// SPDX-License-Identifier: Apache-2.0
"use client";

import { useState } from "react";
import { Icon } from "@/app/icons";
import { shown, type Figure } from "@/lib/figures";
import type { EvaluatedConfiguration, EvaluationCritical, Measure } from "@/lib/registry";
import "./results-explorer.css";

type Series = Pick<EvaluatedConfiguration, "id" | "label" | "figures" | "rerun"> & { failed?: number };
type Label = { question: string; label: string };
type Dataset = { name: string; source: string; size: number; series: Series[]; critical: Label[] };
const outcomes = [
  ["AUTO", "Automatic decisions"],
  ["HUMAN_REVIEW", "Sent to a person"],
  ["ABSTAIN", "No suggestion"],
  ["BLOCK", "Blocked"],
] as const;

function valid(f: Figure | null | undefined): f is Figure & { low: number; high: number } {
  return !!f && Number.isSafeInteger(f.n) && f.n > 0 && Number.isSafeInteger(f.k) && f.k >= 0 && f.k <= f.n
    && f.low !== null && f.high !== null && f.low >= 0 && f.low <= f.high && f.high <= 1;
}

function interval(figure: Figure) {
  const label = shown(figure);
  return label.slice(label.indexOf("["));
}

function criticalFor(config: Series, label: Label | undefined) {
  return config.figures.critical.find(item => item.question === label?.question && item.label === label.label);
}

// Only draw disjoint shares of the same total. Missing outcomes must never become zeros.
function OutcomeRing({ config, total }: { config: Series; total: number }) {
  const [selected, select] = useState<number | null>(null);
  const slices = outcomes.map(([key, label]) => {
    const value = config.figures.outcomes[key];
    const f = value?.share;
    return valid(f) && f.n === total && f.k === value?.count ? { key, label, figure: f } : null;
  });
  if (!slices.every(slice => slice !== null) || slices.reduce((sum, slice) => sum + slice.figure.k, 0) !== total) {
    return <p className="muted">An outcome breakdown is unavailable. Check the reported counts in the table.</p>;
  }
  const focus = selected === null ? null : slices[selected];
  return (
    <div className="outcome-chart">
      <div className="outcome-ring" aria-hidden="true">
        <svg viewBox="0 0 160 160" fill="none">
          <circle cx="80" cy="80" r="76" stroke="var(--color-border-strong)" strokeWidth="3" pathLength="120" strokeDasharray=".15 1.85" />
          {slices.map(({ key, figure }, i) => {
            if (!figure.k) return null;
            const start = slices.slice(0, i).reduce((sum, item) => sum + item.figure.k, 0);
            return (
              <circle key={key} cx="80" cy="80" r="60" pathLength={total} fill="none"
                transform="rotate(-90 80 80)" className={"outcome-" + key}
                stroke="currentColor" strokeWidth={i === selected ? 25 : 21}
                opacity={focus && i !== selected ? 0.25 : 1}
                strokeDasharray={`${figure.k} ${total - figure.k}`} strokeDashoffset={-start}
                onClick={() => select(selected === i ? null : i)} />
            );
          })}
        </svg>
        <div className="ring-value">
          <strong>{focus ? focus.figure.k : total}</strong>
          <span>{focus ? "of " + total : "total cases"}</span>
        </div>
      </div>
      <div className="outcome-key" role="group" aria-label="Highlight an outcome">
        {slices.map(({ key, label, figure }, i) => (
          <button type="button" key={key} aria-pressed={selected === i} onClick={() => select(selected === i ? null : i)}>
            <span className={"swatch outcome-" + key} aria-hidden="true" />
            <span>{label}</span><strong>{figure.k}</strong>
          </button>
        ))}
      </div>
      <p className="chart-caption" role="status">
        {focus ? <>{focus.label} · {shown(focus.figure)}</> : "Select an outcome to inspect its count and interval."}
      </p>
    </div>
  );
}

function CaseGrid({ figure }: { figure: Figure }) {
  const { k, n } = figure;
  // One square per case when readable. Larger cohorts use a proportional strip.
  if (n > 240) return (
    <svg viewBox="0 0 400 16" className="case-strip" aria-hidden="true">
      <rect width={400} height={16} rx="3" className="unfilled" />
      <rect width={400 * k / n} height={16} rx="3" fill="currentColor" />
    </svg>
  );
  const columns = Math.min(n, Math.ceil(Math.sqrt(n * 3.1)));
  const rows = Math.ceil(n / columns);
  return (
    <svg viewBox={`0 0 ${columns * 12} ${rows * 12}`} className="case-tiles" aria-hidden="true">
      {Array.from({ length: n }, (_, i) => (
        <rect key={i} x={i % columns * 12 + 1} y={Math.floor(i / columns) * 12 + 1}
          width={9.4} height={9.4} rx={2} fill="currentColor" className={i < k ? "filled" : "unfilled"} />
      ))}
    </svg>
  );
}

function CriticalCases({ item }: { item?: EvaluationCritical }) {
  const [measure, choose] = useState<"detected" | "automated">("detected");
  const figure = item?.[measure];
  return (
    <section className="chart-box critical-chart" data-measure={measure}>
      <div className="chart-top">
        <h3>Critical cases</h3>
        {item && <div className="metric-switch" role="group" aria-label="Critical measure">
          <button aria-pressed={measure === "detected"} onClick={() => choose("detected")}>Detected</button>
          <button aria-pressed={measure === "automated"} onClick={() => choose("automated")}>Automated</button>
        </div>}
      </div>
      {!item || !valid(figure) ? (
        <p className="muted">No counts with an interval for this critical measure.</p>
      ) : (
        <div aria-live="polite" aria-atomic="true">
          <div className="critical-number">
            <strong>{figure.k}</strong> of {figure.n} {measure} <span>{interval(figure)}</span>
          </div>
          <CaseGrid figure={figure} />
          <p className="chart-caption">
            {figure.n <= 240 ? "Each square represents one critical case. " : ""}
            {measure === "automated" ? "Filled cases had no human review." : "Filled cases were detected."}
          </p>
          {item.insufficient_evidence && <p className="chart-alert">Too few cases to draw a reliable conclusion.</p>}
        </div>
      )}
    </section>
  );
}

const metrics = {
  accuracy: "Correct answers",
  false_automation: "Wrong answers automated",
  critical_detection: "Critical cases detected",
  critical_automated: "Critical cases automated",
} satisfies Record<Measure, string>;

function MetricPlot({ data, label, table }: { data: Dataset; label?: Label; table: string }) {
  const [measure, choose] = useState<Measure>(label ? "critical_detection" : "accuracy");
  const higher = measure === "accuracy" || measure === "critical_detection";
  return (
    <section className="chart-box comparison-plot">
      <div className="chart-top">
        <h3>Configuration comparison</h3>
        <select aria-label="Comparison measure" value={measure} onChange={e => choose(e.target.value as Measure)}>
          {Object.entries(metrics).map(([key, title]) =>
            <option key={key} value={key} disabled={!label && key.startsWith("critical_")}>{title}</option>
          )}
        </select>
      </div>
      <div className="plot" aria-live="polite" aria-atomic="true">
        {data.series.map(config => {
          const critical = criticalFor(config, label);
          const fig = measure === "critical_detection" ? critical?.detected :
            measure === "critical_automated" ? critical?.automated : config.figures[measure];
          return (
            <div className="plot-row" key={config.id}>
              <span className="mono">{config.label}</span>
              {valid(fig) ? (
                <>
                  <div className="plot-mark" aria-hidden="true">
                    <svg width="100%" height="32">
                      {[0, 25, 50, 75, 100].map(tick => (
                        <line key={tick} x1={tick + "%"} x2={tick + "%"} y1={0} y2={32} className="plot-grid" />
                      ))}
                      <line x1={0} x2="100%" y1="16" y2="16" className="plot-base" />
                      <line x1={0} x2={fig.k / fig.n * 100 + "%"} y1="16" y2="16" className="plot-fill" />
                      <line x1={fig.low * 100 + "%"} x2={fig.high * 100 + "%"} y1="16" y2="16" className="interval-line" />
                      {[fig.low, fig.high].map((bound, i) =>
                        <line key={i} x1={bound * 100 + "%"} x2={bound * 100 + "%"} y1="9" y2="23" className="interval-cap" />
                      )}
                      <circle cx={fig.k / fig.n * 100 + "%"} cy="16" r={5} className="plot-point" />
                    </svg>
                  </div>
                  <span className="plot-count">{shown(fig)}{measure.startsWith("critical_") && critical?.insufficient_evidence && " · Insufficient evidence"}</span>
                </>
              ) : <span className="muted">No estimate available</span>}
            </div>
          );
        })}
        <div className="plot-axis" aria-hidden="true"><span>None</span><span>Half</span><span>All</span></div>
      </div>
      <div className="plot-foot">
        <span>Dots show observed shares. Whiskers show the reported intervals. {higher ? "Higher" : "Lower"} is better for this measure.</span>
        <a href={table}>Exact counts <Icon name="down" size={15} /></a>
      </div>
    </section>
  );
}

function Dashboard({ data, index, href }: { data: Dataset; index: number; href: string }) {
  const [selected, choose] = useState(0);
  const [critical, selectLabel] = useState(0);
  const config = data.series[selected];
  if (!config) return <p>No verified configurations to plot.</p>;
  const label = data.critical[critical];
  const item = criticalFor(config, label);
  return (
    <>
      <div className="chart-controls">
        <div>
          <span className="chart-meta">{data.source} · Dataset <code>{data.name}</code></span>
          <h2 id="results-title">Results explorer</h2>
        </div>
        {data.series.length === 1 ? <span className="mono">{config.label}</span> : data.series.length <= 3 ? (
          <div className="config-switch" role="group" aria-label="Selected configuration">
            {data.series.map((entry, i) =>
              <button key={entry.id} aria-pressed={selected === i} onClick={() => choose(i)}>
                {entry.label}
              </button>
            )}
          </div>
        ) : (
          <select aria-label="Selected configuration" value={selected} onChange={event => choose(Number(event.target.value))}>
            {data.series.map((entry, i) => <option key={entry.id} value={i}>{entry.label}</option>)}
          </select>
        )}
      </div>
      <div className="provenance-row">
        <span role="status">{config.label} · {config.rerun === "matched" ? "Registry re-run matched" : "Publisher signed · Not re-run by the registry"}</span>
        {data.critical.length > 1 ? (
          <select aria-label="Critical label" value={critical} onChange={event => selectLabel(Number(event.target.value))}>
            {data.critical.map((value, i) => <option key={i} value={i}>{value.question}={value.label}</option>)}
          </select>
        ) : label ? <span>Critical label · <code>{label.question}={label.label}</code></span> : null}
      </div>
      {!!config.failed && <p className="chart-alert">The publisher reports provider failure on {config.failed} of {data.size} cases.</p>}
      <div className="chart-grid">
        <section className="chart-box">
          <h3>Case outcomes</h3>
          <OutcomeRing config={config} total={data.size} key={config.id} />
        </section>
        <CriticalCases item={item} />
      </div>
      {valid(item?.automated) && (
        <p className={item.automated.k > 0 ? "chart-alert" : "chart-footnote"} role="status">
          <Icon name="info" />
          <span><strong>{shown(item.automated)}</strong> critical cases were decided automatically, without human review.</span>
        </p>
      )}
      <MetricPlot data={data} label={label} table={`${href}#counts-${index}`} />
    </>
  );
}

export function ResultsExplorer({ datasets, href = "" }: { datasets: Dataset[]; href?: string }) {
  const [selected, choose] = useState(0);
  const data = datasets[selected];
  if (!data) return null;
  return (
    <section id="results" className="results-explorer" aria-label="Evaluation charts">
      {datasets.length > 1 && (
        <label className="dataset-select">Dataset
          <select value={selected} onChange={event => choose(Number(event.target.value))}>
            {datasets.map((dataset, i) => <option key={i} value={i}>{i + 1} · {dataset.name}</option>)}
          </select>
        </label>
      )}
      <Dashboard key={selected} data={data} index={selected} href={href} />
    </section>
  );
}
