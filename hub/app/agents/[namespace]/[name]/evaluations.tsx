// SPDX-License-Identifier: Apache-2.0
// Published evaluations (ADR-0020): the publisher's signed evaluations of the version shown, one
// row per configuration, apart from what the registry checked and from site evidence. Every
// share is k of n with its exact interval, as the registry worked it out from the counts; no row
// is ranked or marked best. Latency, cost and models are the publisher's own word, labelled so.
import Link from "next/link";
import { Icon } from "@/app/icons";

import { type Figure, shown } from "@/lib/figures";
import type { PublisherEvaluation, PublisherEvaluations } from "@/lib/registry";

function configurationWords(configuration: Record<string, string>): string {
  return Object.entries(configuration)
    .map(([slot, variant]) => `${slot}=${variant}`)
    .join(", ");
}

const STATUS: Record<string, string> = {
  matched: "Re-run by the registry: matched",
  calls_a_model: "Signed by the publisher; not re-run: calls a model",
};

// The publisher's own figures, never a count: "p50 0.05 ms, p95 0.06 ms; USD 0.0000 per decision".
function claimedWords(claimed: PublisherEvaluation["claimed"]): string {
  const ms = (value: number | null | undefined) => (value == null ? null : `${value} ms`);
  const latency = [
    ms(claimed.latency_ms_p50) ? `p50 ${ms(claimed.latency_ms_p50)}` : null,
    ms(claimed.latency_ms_p95) ? `p95 ${ms(claimed.latency_ms_p95)}` : null,
  ].filter(Boolean);
  const cost =
    claimed.cost_usd_per_decision == null
      ? "cost not reported"
      : `USD ${claimed.cost_usd_per_decision.toFixed(4)} per decision`;
  return `${latency.length ? latency.join(", ") : "latency not reported"}; ${cost}`;
}

// "549 of 600 [89.0-93.6%]", the interval kept on one line when the cell wraps.
function Shown({ figure }: { figure: Figure | null | undefined }) {
  const text = shown(figure);
  const at = text.indexOf(" [");
  if (at < 0) return <>{text}</>;
  return (
    <>
      {text.slice(0, at)} <span className="eval-interval">{text.slice(at + 1)}</span>
    </>
  );
}

function criticalLabel(item: { question: string; label: string }): string {
  return `${item.question}=${item.label}`;
}

// With one critical label (the usual case) its name is in the column's header, not in each cell.
function Row({ evaluation, named, labels }: { evaluation: PublisherEvaluation; named: boolean; labels: string[] }) {
  const figures = evaluation.figures;
  return (
    <tr role="row">
      <th scope="row" role="rowheader">
        <span className="mono">{configurationWords(evaluation.configuration)}</span>
        <span className="eval-sub muted">
          {evaluation.models.length ? `Models: ${evaluation.models.join(", ")}` : "No model reported"}
        </span>
        <span className="eval-sub muted">As reported by the publisher: {claimedWords(evaluation.claimed)}</span>
      </th>
      <td className="eval-status" role="cell" data-label="Status">{STATUS[evaluation.rerun] ?? evaluation.rerun_words}</td>
      <td role="cell" className="num" data-label={labels[0]}>
        {figures?.critical.length
          ? figures.critical.map((item) => (
              <span className="eval-line" key={criticalLabel(item)}>
                {named ? `${criticalLabel(item)}: ` : ""}
                <Shown figure={item.detected} />
                {item.insufficient_evidence ? " (insufficient evidence)" : ""}
              </span>
            ))
          : "No critical label"}
      </td>
      <td role="cell" className="num" data-label={labels[1]}>
        {figures?.critical.length
          ? figures.critical.map((item) => (
              <span className="eval-line" key={criticalLabel(item)}>
                {named ? `${criticalLabel(item)}: ` : ""}
                <Shown figure={item.automated} />
              </span>
            ))
          : "n/a"}
      </td>
      <td role="cell" className="num" data-label={labels[2]}>
        <Shown figure={figures?.accuracy} />
      </td>
      <td role="cell" className="num" data-label={labels[3]}>
        <Shown figure={figures?.false_automation} />
      </td>
    </tr>
  );
}

// Only share column headings when the signed dataset and the measures agree.
function groupByMeasures(rows: PublisherEvaluation[]) {
  const groups = new Map<string, PublisherEvaluation[]>();
  for (const row of rows) {
    const { dataset, figures } = row;
    const key = JSON.stringify([
      dataset.name, dataset.sha256, dataset.n, figures?.primary,
      figures?.critical.map(({ question, label }) => [question, label]),
    ]);
    const group = groups.get(key);
    if (group) group.push(row);
    else groups.set(key, [row]);
  }
  return Array.from(groups.values());
}

function ConfigurationTable({ rows, version, index }: { rows: PublisherEvaluation[]; version: string; index?: number }) {
  const first = rows[0];
  if (!first) return null;
  const { dataset, figures } = first;
  const primary = figures?.primary;
  const critical = figures?.critical ?? [];
  const only = critical.length === 1 ? critical[0] : undefined;
  const criticalHead = only ? ` (${criticalLabel(only)})` : "";
  const labels = [
    `Critical detection${criticalHead}`,
    `Automated misses${criticalHead}`,
    primary ? `Accuracy (${primary})` : "Accuracy",
    "False automation",
  ];
  const digest = dataset.sha256 ? ` · sha256 ${dataset.sha256.slice(0, 16)}…` : "";
  const label = index === undefined ? "Published configurations" : `${index + 1}. ${dataset.name} (${dataset.n} cases)${digest}`;
  return (
    <>
      {index !== undefined ? <h3 className="eval-h3">{label}</h3> : null}
      <div className="table-wrap" tabIndex={0} role="group" aria-label={label}>
        <table role="table">
          <caption className="sr-only">{label} for version {version}, one row per configuration</caption>
          <thead role="rowgroup">
            <tr role="row">
              <th scope="col" role="columnheader">Configuration (latency and cost as reported by the publisher)</th>
              <th scope="col" role="columnheader">Status</th>
              {labels.map(text => <th key={text} scope="col" role="columnheader" className="num">{text}</th>)}
            </tr>
          </thead>
          <tbody role="rowgroup">
            {rows.map((evaluation) => (
              <Row key={evaluation.id} evaluation={evaluation} named={critical.length !== 1} labels={labels} />
            ))}
          </tbody>
        </table>
      </div>
    </>
  );
}

export function PublishedEvaluationsSection({
  evaluations,
  unavailable,
  version,
  agentId,
}: {
  evaluations: PublisherEvaluations | null;
  unavailable: boolean;
  version: string;
  agentId: string;
}) {
  const listed = evaluations?.evaluations ?? [];
  const compared = listed.filter((evaluation) => !evaluation.excluded);
  const excluded = listed.filter((evaluation) => evaluation.excluded);
  const groups = groupByMeasures(compared);
  const datasets = [...new Set(compared.map((e) => `${e.dataset.name} (${e.dataset.n} cases)`))];
  const status = unavailable ? "Unavailable"
    : evaluations === null ? "Not listed"
    : compared.length ? "Publisher signed"
    : excluded.length ? "All excluded"
    : "None published";
  const [namespace = "", ...rest] = agentId.split("/");
  const evaluationHref = `/agents/${encodeURIComponent(namespace)}/${encodeURIComponent(rest.join("/"))}/evaluation`;
  return (
    <section className="group published-evals" aria-labelledby="published-evaluations-heading">
      <div className="group-head">
        <h2 id="published-evaluations-heading">Published evaluations</h2>
        <span className={unavailable || excluded.length ? "group-tag group-tag-warn" : "group-tag"}>{status}</span>
      </div>
      {unavailable ? (
        <p className="notice" role="alert">Published evaluations are temporarily unavailable. Reload in a moment to check again.</p>
      ) : evaluations === null ? (
        <p className="evidence-empty">This registry does not list publisher evaluations.</p>
      ) : compared.length ? (
        <>
          <p className="muted group-sub">
            The publisher evaluated version {version} on its own public {datasets.length === 1 ? "dataset" : "datasets"}:{" "}
            {datasets.join(", ")}. A configuration can be tuned to a set its publisher chose, so site evidence is stronger evidence.
            The rows are not ranked. {groups.length > 1 ? "Compare configurations only within the same table." : ""}
          </p>
          {groups.map((rows, index) => (
            <ConfigurationTable key={rows[0]?.id} rows={rows} version={version} index={groups.length > 1 ? index : undefined} />
          ))}
        </>
      ) : excluded.length ? (
        <p className="evidence-empty">The registry excluded every published evaluation of version {version}. No figures are shown.</p>
      ) : (
        <p className="evidence-empty">
          The publisher has published no evaluation of version {version}. A publisher signs one per configuration
          with <code>mendari push {agentId} --key publisher.key --evaluate DATASET</code>.
        </p>
      )}
      {!unavailable && excluded.length ? (
        <ul className="muted evidence-left-out">
          {excluded.map((evaluation) => (
            <li key={evaluation.id}>
              Left out of the comparison: <span className="mono">{configurationWords(evaluation.configuration)}</span>,
              signed with <span className="mono">{evaluation.key_id}</span>
              {evaluation.excluded === "key revoked"
                ? ", a key revoked since"
                : evaluation.excluded === "not verified"
                  ? ": the stored record no longer verifies, so none of its numbers are shown"
                  : `, ${evaluation.excluded}`}
              .
            </li>
          ))}
        </ul>
      ) : null}
      {unavailable || evaluations === null ? null : (
        <p className="eval-more">
          <Link className="detail-link" href={evaluationHref}>Read the evaluation page <Icon name="arrow" size={16} /></Link>
          <span className="muted">Check the data, configuration comparisons, signing keys and limits of the results.</span>
        </p>
      )}
    </section>
  );
}
