// SPDX-License-Identifier: Apache-2.0
import Link from "next/link";
import { Suspense } from "react";
import { agentEvaluation, RegistryUnavailable, RISK_WORDS, search, type AgentSummary } from "@/lib/registry";

import { EvaluationCharts } from "./evaluation-charts";
import { Icon } from "./icons";
import "./catalog.css";
import { CatalogResults } from "./catalog-results";
import { SearchBar } from "./search-bar";

export const dynamic = "force-dynamic";

type Params = { q?: string; risk?: string; standard?: string; publisher_type?: string };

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
  let denied = false;
  try {
    agents = await search(filters);
  } catch (error) {
    if (!(error instanceof RegistryUnavailable)) throw error;
    unavailable = true;
    denied = /HTTP (401|403)\./.test(error.message);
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
        <h1>Healthcare AI Agents</h1>
        <p>Browse signed agents and review the evidence behind each release.</p>
      </header>
      <SearchBar filterKey={filterKey} q={filters.q} risk={filters.risk} standard={filters.standard}
        publisherType={filters.publisher_type} filtered={filtered} />

      {unavailable ? (
        <div className="empty-state" role="alert">
          <strong>{denied ? "Access denied by the registry" : "Registry temporarily unreachable"}</strong>
          <p>The catalog could not load. <a href={`/?${query}`}>Try again</a> or <Link href="/">clear the search</Link>.</p>
        </div>
      ) : agents.length ? (
        <CatalogResults key={filterKey} filtered={filtered} publishers={verifiedPublishers} standards={standardsCount}
          agents={agents.map(({ id, agent_name, name, namespace, summary, version, primary, standards, checked, claimed }) => ({
            id, title: agent_name, name, namespace, summary, version, primary, standards,
            publisher: checked.publisher_type, signature: checked.signature.verified,
            status: checked.status_label, risk: claimed.risk.level, category: RISK_WORDS[claimed.risk.level],
            review: checked.review.status === "reviewed" ? checked.review.risk_level : null,
          }))} />
      ) : (
        <div className="empty-state" role="status">
          <Icon name="search" size={28} />
          {filtered ? <><strong>No agent matches these filters.</strong><Link href="/">Clear filters</Link></>
            : <strong>No agents are published yet.</strong>}
        </div>
      )}
      {agents.length === 1 && agents[0] && (
        <Suspense fallback={<p className="reading" role="status">Checking the published evaluation…</p>}>
          <ReleaseResults entry={agents[0]} />
        </Suspense>
      )}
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

// With a single result, use its exact version. Never attach another release's evidence.
async function ReleaseResults({ entry }: { entry: AgentSummary }) {
  const href = `/agents/${encodeURIComponent(entry.namespace)}/${encodeURIComponent(entry.name)}/evaluation?version=${encodeURIComponent(entry.version)}`;
  let result;
  try {
    result = await agentEvaluation(entry.namespace, entry.name, entry.version);
  } catch (error) {
    if (!(error instanceof RegistryUnavailable)) throw error;
    return <p role="alert" className="notice">Evaluation unavailable. <a href={href}>Try the evaluation page</a>.</p>;
  }
  if (!result || result.state === "none") return <p className="reading">No published results for this release.</p>;
  if (result.state !== "evaluated" || !result.agent || result.id !== entry.id || !entry.checked.signature.verified ||
      result.agent.version !== entry.version || !result.agent.digest || result.agent.digest !== entry.checked.digest) {
    return <p role="alert" className="notice">Results unavailable for this release. <a href={href}>Check evaluation status</a>.</p>;
  }
  return (
    <div className="single-evaluation">
      <div className="notice release-warning">
        <span>{result.agent.status_label || "Check the evaluation limits before relying on these results."}</span>
        <a href="#results">View charts <Icon name="down" size={14} /></a>
      </div>
      {result.not_shown.length > 0 && <p className="notice notice-danger">Some records are excluded. <a href={href + "#signature-heading"}>Check signatures</a>.</p>}
      <EvaluationCharts evaluation={result} href={href} />
    </div>
  );
}
