// SPDX-License-Identifier: Apache-2.0
import Link from "next/link";
import { RegistryUnavailable, RISK_WORDS, search, type AgentSummary } from "@/lib/registry";

import { Icon } from "./icons";
import "./catalog.css";
import { SearchBar } from "./search-bar";

export const dynamic = "force-dynamic";

type Params = { q?: string; risk?: string; standard?: string; publisher_type?: string };

const PUBLISHER_BADGE = new Set(["verified", "institutional", "community"]);

// A risk level is a whole number. Anything else in the address (a hand-edited or stale link, or
// the parameter given twice) is left out of the search: the registry refuses it, and its refusal
// would be said as an outage.
const RISK_LEVEL = /^\d$/;

export default async function Home({ searchParams }: { searchParams: Promise<Params> }) {
  const given = await searchParams;
  const filters: Params = {
    q: typeof given.q === "string" ? given.q : undefined,
    standard: typeof given.standard === "string" ? given.standard : undefined,
    publisher_type: typeof given.publisher_type === "string" ? given.publisher_type : undefined,
    risk: typeof given.risk === "string" && RISK_LEVEL.test(given.risk) ? given.risk : undefined,
  };
  let agents: AgentSummary[] = [];
  let unavailable = false;
  try {
    agents = await search(filters);
  } catch (error) {
    if (error instanceof RegistryUnavailable) unavailable = true;
    else throw error;
  }
  const filtered = Boolean(filters.q || filters.risk || filters.standard || filters.publisher_type);
  const filterKey = `${filters.q ?? ""}|${filters.risk ?? ""}|${filters.standard ?? ""}|${filters.publisher_type ?? ""}`;
  const verifiedPublishers = new Set(
    agents
      .filter((item) => item.checked.publisher_type === "verified" || item.checked.publisher_type === "institutional")
      .map((item) => item.namespace),
  ).size;
  const standardsCount = new Set(agents.flatMap((item) => item.standards)).size;

  const query = new URLSearchParams();
  for (const [key, value] of Object.entries(filters)) if (value) query.set(key, value);
  return (
    <div className="wrap catalog">
      <header className="catalog-intro">
        <p className="kicker"><Icon name="shield" /> Signed registry</p>
        <h1>Healthcare AI Agents</h1>
        <p className="lead">Find an agent, check its evidence and plan a local evaluation.</p>
        {!unavailable && (
          <p className="catalog-metrics">
            <span><b>{agents.length}</b> {filtered ? "matching" : "published"} {agents.length === 1 ? "agent" : "agents"}</span>
            <span><b>{verifiedPublishers}</b> verified {verifiedPublishers === 1 ? "publisher" : "publishers"}</span>
            <span><b>{standardsCount}</b> {standardsCount === 1 ? "standard" : "standards"}</span>
          </p>
        )}
      </header>
      <SearchBar filterKey={filterKey} q={filters.q} risk={filters.risk} standard={filters.standard}
        publisherType={filters.publisher_type} filtered={filtered} />

      <section aria-labelledby="agents-title">
        <div className="catalog-bar">
          <h2 id="agents-title">{filtered ? "Search results" : "All agents"} {!unavailable && (
            <span className="result-count" role="status">{agents.length}<span className="sr-only"> agents found</span></span>
          )}</h2>
          {!!agents.length && (
            <div className="view-switch" role="group" aria-label="Catalog layout">
              <label title="Grid view"><input type="radio" aria-label="Grid view" name="layout" defaultChecked /><Icon name="grid" /></label>
              <label title="List view"><input type="radio" aria-label="List view" name="layout" /><Icon name="list" /></label>
            </div>
          )}
        </div>
        {unavailable ? (
          <div className="empty-state" role="alert">
            <strong>Registry temporarily unreachable</strong>
            <p>The catalog could not load. <a href={`/?${query}`}>Try again</a> or <Link href="/">clear the search</Link>.</p>
          </div>
        ) : agents.length ? (
          <ul className="results" aria-label="Agents">
            {agents.map(item => <AgentCard key={item.id} item={item} />)}
          </ul>
        ) : (
          <div className="empty-state" role="status">
            <Icon name="search" size={28} />
            {filtered ? <><strong>No agent matches these filters.</strong><Link href="/">Clear filters</Link></>
              : <strong>No agents are published yet.</strong>}
          </div>
        )}
      </section>
      <section className="quick-start" aria-labelledby="quick-start">
        <h2 id="quick-start">Work with the registry</h2>
        <div>
          <h3>Evaluate locally</h3>
          <p>Use synthetic cases to shadow-test the demo before considering a local workflow.</p>
          <pre><code>mendari pull mendari/portal-message-agent{"\n"}mendari eval mendari/portal-message-agent --dataset your-cases.jsonl</code></pre>
        </div>
        <div>
          <h3>Publish an agent</h3>
          <p>Package a new agent and sign your release with the publisher key.</p>
          <pre><code>mendari new my-agent --id my-org/my-agent{"\n"}mendari push my-agent --key keys/publisher.key</code></pre>
        </div>
        <div>
          <h3>Share site evidence</h3>
          <p>Verified sites can publish signed counts. Check what you are sharing before adding <code>--share</code>.</p>
          <pre><code>mendari eval &lt;agent-id&gt; --dataset your-cases.jsonl --share</code></pre>
        </div>
      </section>
    </div>
  );
}

function AgentCard({ item }: { item: AgentSummary }) {
  const href = `/agents/${encodeURIComponent(item.namespace)}/${encodeURIComponent(item.name)}`;
  const { review, publisher_type: publisher } = item.checked;
  const level = item.claimed.risk.level;
  const demo = item.namespace === "mendari" && item.name === "portal-message-agent";
  return (
    <li className="card">
      <div className="card-top">
        <span className="tile"><Icon name={demo ? "message" : "starter"} size={23} /></span>
        <div>
          <h3><Link prefetch={false} href={href}>{item.agent_name}</Link></h3>
          <div className="byline">
            <Link prefetch={false} href={`/publishers/${encodeURIComponent(item.namespace)}`}>{item.namespace}</Link>
            <span className="package-id mono">{item.id}</span>
            {publisher && <span className={PUBLISHER_BADGE.has(publisher) ? "badge " + publisher : "badge"}>
              {publisher === "verified" && <Icon name="check" size={14} />}{publisher}
            </span>}
          </div>
        </div>
        <span className="mono release">v{item.version}</span>
      </div>
      <p className="card-summary">{item.summary}</p>
      <div className="card-labels">
        <span className={`badge risk-${level}`} title={RISK_WORDS[level]}>Risk {level} (declared)</span>
        {review.status === "reviewed" ? (
          <span className={review.matches_declared === false ? "badge severity-medium" : "badge"}>
            Registry review · Risk {review.risk_level}
          </span>
        ) : <span className="badge">Unreviewed</span>}
        {item.namespace === "mendari" && <span className="badge demo-tag">{demo ? "Demo agent" : "Starter template"}</span>}
      </div>
      <div className="card-bottom">
        <span>{item.standards.join(" · ")}{item.primary && <> {item.standards.length ? "· " : ""}Output <code>{item.primary}</code></>}</span>
        <Link prefetch={false} href={href + "/evaluation"} aria-label={`Evaluation for ${item.id}`}>Evaluation <Icon name="arrow" size={16} /></Link>
      </div>
    </li>
  );
}
