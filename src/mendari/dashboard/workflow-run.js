// SPDX-License-Identifier: Apache-2.0
// Workflow run: a run's decisions in order, ids and states only (ADR-0030). Reached from any
// decision's review card or audit drawer (`#workflow-run/<decision id>`).

import { route, views } from "./router.js";
import { api, emptyState, esc, icon, outcomeBadge, state, time } from "./ui.js";

function stepState(step) {
  if (step.outcome === "AUTO") return "Automated";
  if (step.outcome === "BLOCK") return "Blocked";
  if (step.review_status === "resolved") {
    const who = step.reviewer ? ` by ${step.reviewer}` : "";
    if (step.outcome === "ABSTAIN" || step.human_override === null || step.human_override === undefined) {
      return `Resolved${who}`;
    }
    return step.human_override ? `Overridden${who}` : `Confirmed${who}`;
  }
  return "Waits for a person";
}

function shadowNote(step) {
  if (step.held_from === "AUTO") return "Would have run automatically";
  if (step.held_from === "HUMAN_REVIEW" || step.held_from === "ABSTAIN") return "Would have waited for a person";
  if (step.held_from === "BLOCK") return "Would have been blocked";
  return "";
}

function stepLabel(step) {
  if (step.review_status === "resolved" && step.final_label) {
    if (step.human_override && step.recommendation) {
      return `→ <b>${esc(step.final_label)}</b> <span class="muted">(was ${esc(step.recommendation)})</span>`;
    }
    return `→ <b>${esc(step.final_label)}</b>`;
  }
  if (step.recommendation) return `→ <b>${esc(step.recommendation)}</b>`;
  return "";
}

function stepItem(step, index, { shadow, currentId, multi }) {
  const afterLinks = (step.after ?? [])
    .map((id) => `<a class="action-link mono" href="#audit/${encodeURIComponent(id)}" title="Inspect decision ${esc(id)}">${esc(id.slice(0, 8))}</a>`)
    .join(", ");
  const held = shadow ? shadowNote(step) : "";
  const label = stepLabel(step);
  const current = multi && step.id === currentId;
  const metaParts = [
    `<b>${esc(stepState(step))}</b>`,
    held ? esc(held) : "",
    afterLinks ? `after ${afterLinks}` : "",
    step.agent_version ? `<span class="mono">v${esc(step.agent_version)}</span>` : "",
  ].filter(Boolean);
  return `<li class="${current ? "is-current" : ""}" data-id="${esc(step.id)}">
    <div class="row">
      <span class="muted">Step ${index + 1}</span>
      ${outcomeBadge(step.outcome)}
      ${label ? `<span>${label}</span>` : ""}
      <span class="grow"></span>
      <span class="muted"><time datetime="${esc(step.created_at)}">${esc(time(step.created_at))}</time></span>
      <a class="action-link mono" href="#audit/${encodeURIComponent(step.id)}" title="Inspect decision ${esc(step.id)}">${esc(step.id.slice(0, 8))}</a>
    </div>
    <p class="workflow-run-step-meta">${metaParts.join(" · ")}</p>
  </li>`;
}

views["workflow-run"] = async (main, params) => {
  const id = params[0];
  if (!id) {
    main.innerHTML = `<h1>Workflow run</h1>${emptyState({
      icon: "clock",
      title: "No workflow run chosen",
      text: "Open a decision in the review queue or audit trail to follow its workflow run.",
      action: { href: "#audit", label: "Open the audit trail" },
    })}`;
    return;
  }
  const run = await api(`/api/workflow-runs/${encodeURIComponent(id)}`);
  if (route().view !== "workflow-run" || route().params[0] !== id) return;
  const agentName = state.agents.find((agent) => agent.id === run.agent_id)?.name ?? run.agent_id;
  const count = run.decisions.length;
  const heading = run.shadow ? "Shadow workflow run" : "Workflow run";
  const countText = count === 1 ? "1 decision" : `${count} decisions`;
  const autoCount = run.shadow ? run.decisions.filter((step) => step.held_from === "AUTO").length : 0;
  const shadowSummary = run.shadow
    ? ` · ${autoCount} of ${count} would have run automatically`
    : "";
  main.innerHTML = `
    <h1>${esc(heading)}</h1>
    <p class="muted">${esc(agentName)} · <span class="mono" title="${esc(run.id)}">${esc(run.id.slice(0, 8))}</span> · ${esc(countText)}${esc(shadowSummary)}</p>
    ${run.truncated ? `<div class="callout warning" role="status">${icon("alert")} Showing the earliest ${esc(count)} decisions of this workflow run; later decisions are truncated.</div>` : ""}
    <ol class="workflow-run-steps">
      ${run.decisions.map((step, index) => stepItem(step, index, { shadow: run.shadow, currentId: id, multi: count > 1 })).join("")}
    </ol>`;
};
views["workflow-run"].agentless = true;
