// SPDX-License-Identifier: Apache-2.0
"use client";

import Link from "next/link";
import { useEffect, useRef, useState } from "react";
import { Bookmark } from "./bookmarks";
import { formName } from "./form-name";
import { Icon } from "./icons";
import { LayoutSwitch } from "./search-bar";

type Listing = {
  id: string;
  title: string;
  namespace: string;
  name: string;
  version: string;
  summary: string;
  primary: string;
  standards: string[];
  status: string | null;
  publisher: string | null;
  signature: boolean;
  risk: number;
  category?: string;
  review: number | null;
};

function agentPath(agent: Listing) {
  return "/agents/" + encodeURIComponent(agent.namespace) + "/" + encodeURIComponent(agent.name);
}

function Publisher({ agent }: { agent: Listing }) {
  const type = agent.publisher;
  return (
    <div className="byline">
      <a href={"/publishers/" + encodeURIComponent(agent.namespace)}>@{agent.namespace}</a>
      {type && (
        <span className={type === "verified" ? "badge verified" : "badge"}>
          {["verified", "institutional"].includes(type) && <Icon name="badge" size={15} />}
          {type}
        </span>
      )}
    </div>
  );
}

function Card({ agent, preview }: { agent: Listing; preview: () => void }) {
  const href = agentPath(agent);
  const mismatch = agent.review !== null && agent.review !== agent.risk;
  return (
    <li className={"card " + formName(agent.name)}>
      <div className="art" aria-hidden="true" />
      <span className="release mono">v{agent.version}</span>
      <Bookmark entry={{ id: agent.id, title: agent.title }} />
      <div className="card-heading">
        <h3><Link href={href} prefetch={false}>{agent.title}</Link></h3>
        <Publisher agent={agent} />
        <span className="package-id mono">{agent.id}</span>
      </div>
      <p className="card-summary">{agent.summary}</p>
      <div className="review-line">
        <span className="declared" title={agent.category}>
          <Icon name="shield" size={16} />Risk {agent.risk} (declared)
        </span>
        {mismatch ? <strong>Registry review · Risk {agent.review}</strong> :
          <span>{agent.review === null ? "Unreviewed" : "Risk confirmed"}</span>}
      </div>
      {!agent.signature && <strong className="warning-text">Signature not verified</strong>}
      <div className="card-foot">
        <span className="standards">{agent.standards.join(" · ") || "No standard listed"}</span>
        <a className="eval-link" href={href + "/evaluation"} title="View evaluation" aria-label={`Evaluation for ${agent.id}`}>
          <span className="label">Evaluation</span><Icon name="external" size={15} />
          <span className="chart-icon"><Icon name="chart" size={18} /></span>
        </a>
        <button type="button" className="preview" aria-label={"Preview " + agent.title} onClick={preview}>
          Preview <Icon name="arrow" size={16} />
        </button>
      </div>
    </li>
  );
}

function Preview({ agent }: { agent: Listing }) {
  const href = agentPath(agent);
  return (
    <>
      <div className={"art " + formName(agent.name)} aria-hidden="true" />
      <div className="preview-body">
        <div className="preview-name">
          <h2 id="preview-title" aria-live="polite">{agent.title}</h2>
          <Bookmark entry={{ id: agent.id, title: agent.title }} />
        </div>
        <Publisher agent={agent} />
        <p>{agent.summary}</p>
        <p className="notice">{agent.status || "Not clinically reviewed."}</p>
        <dl>
          <div><dt>Version</dt><dd className="mono">{agent.version}</dd></div>
          {agent.namespace === "mendari" && <div><dt>Package</dt><dd>{agent.name === "portal-message-agent" ? "Demo agent" : "Starter template"}</dd></div>}
          <div><dt>Publisher risk</dt><dd>Risk {agent.risk} · {agent.category}</dd></div>
          <div><dt>Registry review</dt><dd>{agent.review === null ? "Unreviewed" :
            agent.review === agent.risk ? "Risk level confirmed" :
            <strong className="warning-text">Risk {agent.review} found · differs from declaration</strong>}</dd></div>
          <div><dt>Signature</dt><dd>{agent.signature ? "Verified at publication" : "Not verified"}</dd></div>
          <div><dt>Standards</dt><dd>{agent.standards.join(", ") || "None listed"}</dd></div>
          <div><dt>Output</dt><dd className="mono">{agent.primary || "Not specified"}</dd></div>
        </dl>
        <div className="preview-actions">
          <a href={href}>Open agent <Icon name="arrow" size={16} /></a>
          <a href={href + "/evaluation"}>View evaluation</a>
        </div>
      </div>
    </>
  );
}

export function CatalogResults({ agents, filtered, publishers, standards }: {
  agents: Listing[]; filtered: boolean; publishers: number; standards: number;
}) {
  const modal = useRef<HTMLDialogElement>(null);
  const [index, setIndex] = useState<number | null>(null);
  const [sort, setSort] = useState("registry");
  const ordered = sort === "registry" ? agents : [...agents].sort((a, b) =>
    sort === "name" ? a.title.localeCompare(b.title, "en") : a.risk - b.risk);
  const selected = index === null ? null : ordered[index];

  useEffect(() => {
    if (index === null) return;
    if (!modal.current?.open) modal.current?.showModal();
    modal.current?.scrollTo(0, 0);
  }, [index]);

  function step(by: number) {
    setIndex(previous => ((previous ?? 0) + by + ordered.length) % ordered.length);
  }

  return (
    <section aria-labelledby="agents-title">
      <div className="catalog-bar">
        <h2 id="agents-title"><span role="status">
          {agents.length} {filtered ? "matching " : ""}{agents.length === 1 ? "agent" : "agents"}
        </span></h2>
        <span className="catalog-metrics">{publishers} verified {publishers === 1 ? "publisher" : "publishers"} · {standards} {standards === 1 ? "standard" : "standards"}</span>
        <label className="sort">
          <Icon name="sliders" size={16} />
          <select aria-label="Sort agents" value={sort} onChange={event => setSort(event.target.value)}>
            <option value="registry">Registry order</option>
            <option value="name">Name A–Z</option>
            <option value="risk">Risk low–high</option>
          </select>
          <Icon name="down" size={14} />
        </label>
        <LayoutSwitch />
      </div>
      <ul className="results" aria-label="Agents">
        {ordered.map((agent, position) => (
          <Card agent={agent} key={agent.id} preview={() => setIndex(position)} />
        ))}
      </ul>
      <dialog className="preview-panel" ref={modal} aria-labelledby="preview-title" onClose={() => setIndex(null)}
        onClick={event => {
          if (event.target === event.currentTarget && event.clientX < event.currentTarget.getBoundingClientRect().left) {
            event.currentTarget.close();
          }
        }}
        onKeyDown={event => {
          if (event.key === "ArrowLeft") step(-1);
          if (event.key === "ArrowRight") step(1);
        }}>
        <div className="preview-tools">
          <button className="icon-button" onClick={() => modal.current?.close()} aria-label="Close preview"><Icon name="close" /></button>
          <span>Agent preview</span>
          {ordered.length > 1 && <>
            <span className="position">{(index ?? 0) + 1} of {ordered.length}</span>
            <button className="icon-button previous" aria-label="Previous agent" onClick={() => step(-1)}><Icon name="next" /></button>
            <button className="icon-button" aria-label="Next agent" onClick={() => step(1)}><Icon name="next" /></button>
          </>}
        </div>
        {selected && <Preview key={selected.id} agent={selected} />}
      </dialog>
    </section>
  );
}
