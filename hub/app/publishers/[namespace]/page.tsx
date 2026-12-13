// SPDX-License-Identifier: Apache-2.0
import "@/app/publisher.css";
import type { Metadata } from "next";
import Link from "next/link";
import { notFound } from "next/navigation";
import { namespace as getNamespace, type Namespace, RegistryUnavailable } from "@/lib/registry";

import { CopyButton } from "@/app/agents/[namespace]/[name]/copy-command";
import { Icon } from "@/app/icons";
import { RegistryUnavailablePage } from "@/app/registry-unavailable";

export const dynamic = "force-dynamic";

type Params = { namespace: string };

export async function generateMetadata({ params }: { params: Promise<Params> }): Promise<Metadata> {
  return { title: (await params).namespace };
}

const TYPE_WORDS: Record<string, string> = {
  community: "Community publisher. The registry has not verified this publisher’s identity.",
  verified: "Verified publisher. The registry has checked who publishes here.",
  institutional: "Institutional publisher. The registry has verified this health organization.",
};

const PUBLISHER_BADGE = new Set(["verified", "institutional", "community"]);

export default async function PublisherPage({ params }: { params: Promise<Params> }) {
  const name = (await params).namespace;
  let found: Namespace | null;
  try {
    found = await getNamespace(name);
  } catch (error) {
    if (error instanceof RegistryUnavailable) return <RegistryUnavailablePage retry={`/publishers/${encodeURIComponent(name)}`} />;
    throw error;
  }
  if (!found) notFound();
  const badgeClass = PUBLISHER_BADGE.has(found.publisher_type) ? found.publisher_type : null;
  const revoked = found.keys.filter((key) => key.revoked_at).length;
  const live = found.keys.length - revoked;
  return (
    <div className="wrap page-body publisher-page">
      <nav className="breadcrumb muted" aria-label="Breadcrumb">
        <Link href="/">Agent Hub</Link>
      </nav>

      <header className="publisher-heading">
        <div className="publisher-emblem"><Icon name="starter" size={38} /></div>
        <div className="publisher-intro">
          <div className="agent-hero-meta row">
            <span className="mono agent-id-pill">@{found.name}</span>
            <span className={badgeClass ? `badge ${badgeClass}` : "badge"}>{found.publisher_type}</span>
          </div>
          <h1>{found.display_name}</h1>
          <p className="lead">{TYPE_WORDS[found.publisher_type] ?? found.publisher_type}</p>
          <div className="publisher-meta">
            <a href="#publisher-agents-heading">{found.agents.length} published {found.agents.length === 1 ? "agent" : "agents"}</a>
            <a href="#signing-keys-heading">{live} active signing{" "}
            {live === 1 ? "key" : "keys"}
            {revoked ? <> ({revoked} revoked)</> : null}</a>
          </div>
        </div>
      </header>

      <section className="panel" aria-labelledby="publisher-agents-heading">
        <h2 id="publisher-agents-heading">Published agents</h2>
        {found.agents.length ? (
          <ul className="publisher-agents">
            {found.agents.map((id) => {
              const [ns = found.name, ...rest] = id.split("/");
              const agentName = rest.join("/");
              const href = `/agents/${encodeURIComponent(ns)}/${encodeURIComponent(agentName)}`;
              return (
                <li key={id}>
                  <Link href={href} className="publisher-agent-link">
                    <span className="mono">{id}</span>
                    <span className="card-cta" aria-hidden="true">Inspect <Icon name="arrow" /></span>
                  </Link>
                </li>
              );
            })}
          </ul>
        ) : (
          <p className="muted" role="status">Nothing published yet. <Link href="/">Browse the catalog</Link></p>
        )}
      </section>

      <section className="panel" aria-labelledby="signing-keys-heading">
        <h2 id="signing-keys-heading">Signing keys</h2>
        <p className="muted group-sub">
          Match the public key ID with the signature on the evaluation or archive. The <code>mendari pull</code> command
          checks the signature. For revoked keys, only records received before revocation can still verify.
        </p>
        {found.keys.length ? (
          <ul className="key-list">
            {found.keys.map((key) => (
              <li key={key.key_id} className={key.revoked_at ? "revoked" : undefined}>
                <div>
                  <span className="mono">{key.key_id}</span>
                  <span className="muted small-meta">Registered <time dateTime={key.created_at}>{key.created_at.slice(0, 10)}</time></span>
                </div>
                {key.revoked_at ? <span className="badge severity-high">Revoked {key.revoked_at.slice(0, 10)}</span> : <span className="badge verified">Active</span>}
                <CopyButton label="Copy key ID" command={key.key_id} />
              </li>
            ))}
          </ul>
        ) : <p role="status">No signing keys are listed for this publisher.</p>}
      </section>
    </div>
  );
}
