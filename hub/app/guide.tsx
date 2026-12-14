// SPDX-License-Identifier: Apache-2.0
"use client";

import { useState, type RefObject } from "react";
import { Icon } from "./icons";

const workflows = [
  {
    audience: "Clinical staff",
    title: "Review an agent",
    steps: [
      "Search by task using public terms. Never enter patient information.",
      "Read the Decision Card for the intended use, limits and failure modes. Check for recalls and differences between declared and reviewed risk.",
      "Open the evaluation and check the dataset, critical misses and site evidence with your local team.",
    ],
    label: "Browse agents", href: "/",
  },
  {
    audience: "Hospital IT",
    title: "Verify a release",
    steps: [
      "Check the publisher identity, key ID, archive digest and recall history on the agent page.",
      "Separate the registry checks from publisher claims. Review remote provider use, consent and limitations with your organization.",
      "Compare the signed configurations on the same dataset. Check the site reports before planning local testing.",
    ],
    label: "Inspect the demo publisher", href: "/publishers/mendari",
  },
  {
    audience: "Developers",
    title: "Prepare a local test",
    steps: [
      "Select a version and inspect its Decision Card and evaluation.",
      "Use Local testing on the agent page to copy the pull command and verify the downloaded digest.",
      "Test on synthetic cases. Review providers before running the CLI. Publishing is a separate decision.",
    ],
    label: "View CLI examples", href: "/#quick-start",
  },
];

export function Guide({ dialog }: { dialog: RefObject<HTMLDialogElement | null> }) {
  const [workflow, choose] = useState(workflows[0]!);
  return (
    <dialog ref={dialog} aria-labelledby="guide-title">
      <div className="dialog-head">
        <h2 id="guide-title">Getting started</h2>
        <button className="icon-button" aria-label="Close" onClick={() => dialog.current?.close()}><Icon name="close" /></button>
      </div>
      <fieldset className="options">
        <legend>Choose a guide</legend>
        {workflows.map(item => (
          <label key={item.audience}>
            <input type="radio" name="workflow" checked={workflow === item} onChange={() => choose(item)} />
            {item.audience}
          </label>
        ))}
      </fieldset>
      <section className="guide-steps" aria-live="polite" aria-atomic="true">
        <h3>{workflow.title}</h3>
        <ol>{workflow.steps.map(step => <li key={step}>{step}</li>)}</ol>
        <a href={workflow.href} onClick={() => dialog.current?.close()}>{workflow.label} <Icon name="arrow" /></a>
      </section>
      <p className="dialog-hint">Public registry · Research preview. Agents run outside the Hub.</p>
    </dialog>
  );
}
