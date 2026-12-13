// SPDX-License-Identifier: Apache-2.0
// TEST ONLY. Synthetic, read-only stand-in for the usual seeded test registry.
// node tests/catalog-fixture.mjs PORT   (use HUB_LARGE_TABLE=1 to exercise the Decision Card)
// HUB_SHOWCASE=1 selects an opt-in visual preview. Use only with the site's synthetic preview notice.
// No storage, external calls, or changes to the site. This tests presentation, not signing.
import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";
import { createServer } from "node:http";
import { setTimeout as delay } from "node:timers/promises";

const read = (path) => readFileSync(new URL(path, import.meta.url), "utf8");
const { agents } = JSON.parse(read("../../tests/fixtures/evaluation_pages.json"));
const version = /^version: (.+)$/m.exec(read("../../agents/portal-message-agent/agent.yaml"))?.[1];
if (!version) throw new Error("Missing demo version");

const demoId = "mendari/portal-message-agent";
const hostileId = "hub-test/hostile-text";
const demo = agents["states/two"];
const hostile = agents["states/none"];
const dataset = demo.evaluation.datasets[0];
dataset.labelled_by = [];
const key = dataset.configurations[0].signed.key_id;
const published = demo.evaluation.agent.published_at;

function summary(id, agent_name, display_name, publisher_type, summary, standards, release, fixture) {
  const [namespace, name] = id.split("/");
  const { agent } = fixture.evaluation;
  const risk = { level: 0, category: "administrative" };
  const publisher = { name: display_name, type: "community" };
  const review = id === demoId ? { status: "unreviewed" } : {
    status: "reviewed", reviewer: "Synthetic reviewer", reviewed_at: published,
    risk_level: 2, matches_declared: false, note: "Reads free text from patients <b>not</b> routing alone",
  };
  const license = "Apache-2.0";
  const archive_sha256 = "a".repeat(64);
  fixture.evaluation.id = id;
  fixture.evaluation.publisher = { namespace, display_name, publisher_type };
  fixture.evaluation.versions = { shown: release, latest: release, evaluated: id === demoId ? [release] : [] };
  agent.name = agent_name;
  agent.version = release;
  return {
    id, namespace, name, agent_name, summary, publisher_type, standards, version: release,
    published_at: published, license, risk, questions: ["request", "urgent_symptoms"], primary: "request",
    key_id: key, digest: agent.digest, archive_sha256, claimed_publisher: publisher, status_label: agent.status_label,
    checked: {
      publisher_type, review, archive_sha256, digest: agent.digest, engine: "maintained",
      signature: { algorithm: "Ed25519", key_id: key, verified: true },
      card: "rendered", status_label: agent.status_label, accepted: null,
      regression: { status: "needs_remote", label: "Publisher's own test set: regression check, not a ranking" },
    },
    claimed: { publisher, summary, license, risk: { ...risk, declared_by: "publisher", confirmed: review.matches_declared ?? null } },
  };
}

const catalog = [
  summary(hostileId, "Hostile Text Example", "Hub test publisher", "community",
    "Publisher text that tries to run: <script>window.__hostile = 1</script>", ["FHIR R4"], "1.0.0", hostile),
  summary(demoId, "Portal Message Agent", "Mendari", "verified",
    "Routes synthetic portal messages about refills, appointments and front desk requests. Escalates same-day symptoms to a nurse.",
    ["FHIR R4", "CDS Hooks"], version, demo),
];

// Only the portal demo has published results. Each other workflow gets an independent copy
// of the registry's empty evaluation, its own synthetic identity and a workflow-specific card.
const showcase = process.env.HUB_SHOWCASE === "1";
const previewFixtures = new Map();
const workflows = new Map();

function previewCatalog() {
  const publishers = {
    aldermere: ["Aldermere Teaching Hospital", "institutional"],
    lunepark: ["Lunepark Clinical Systems", "verified"],
    pinegrid: ["Pinegrid Health Tools", "community"],
    wrenfield: ["Wrenfield Care Network", "institutional"],
  };
  const packages = [
    {
      id: demoId, name: "Portal Message Agent",
      description: "Sorts portal messages by request type. Sends same-day symptom reports to a nurse for review.",
      input: "Synthetic portal messages and a directory of available queues",
      handoff: "Ask the triage nurse to review messages that mix scheduling and symptom requests.",
    },
    {
      id: "aldermere/referral-triage", name: "Referral Triage", release: "1.4.2",
      description: "Suggests a specialty queue for each referral. Flags missing documents for the intake team.",
      level: 2, reviewed: 2, standards: ["FHIR R4"], output: "specialty",
      input: "Referral reason, requested service and attachment list",
      handoff: "Route conflicting specialty requests to the referral coordinator before scheduling.",
    },
    {
      id: "lunepark/visit-preparation", name: "Visit Preparation", release: "2.1.0",
      description: "Builds a checklist for upcoming visits. Highlights missing forms and open follow-up tasks.",
      level: 1, reviewed: 1, standards: ["CDS Hooks"], output: "checklist",
      input: "Appointment type, required forms and outstanding tasks",
      handoff: "Have the visit coordinator confirm missing forms before requesting duplicates.",
    },
    {
      id: "pinegrid/prior-authorization", name: "Prior Authorization", release: "0.8.3",
      description: "Checks requests against payer requirements. Lists missing evidence for the authorization team.",
      level: 1, standards: ["FHIR R4", "CDS Hooks"], output: "missing_items",
      input: "Synthetic service requests, attachments and sample payer criteria",
      handoff: "An authorization specialist verifies the current payer criteria before submitting anything.",
    },
    {
      id: "aldermere/discharge-checklist", name: "Discharge Checklist", release: "1.6.1",
      description: "Collects open discharge tasks in one list. Flags unassigned follow-up work for the ward team.",
      level: 2, reviewed: 2, standards: ["FHIR R4", "CDS Hooks"], output: "open_tasks",
      input: "Discharge task list, ownership and follow-up booking status",
      handoff: "The ward team checks outstanding tasks. A clinician makes the discharge decision.",
    },
    {
      id: "lunepark/lab-follow-up", name: "Lab Follow-up", release: "1.2.0",
      description: "Finds lab reports awaiting review. Identifies results without an assigned clinician.",
      level: 1, reviewed: 2, standards: ["FHIR R4"], output: "review_queue",
      input: "Report status, review timestamps and clinician assignments",
      handoff: "Send unassigned reports to the covering team. Only a clinician interprets each result.",
    },
    {
      id: "wrenfield/care-gap-review", name: "Care Gap Review", release: "0.9.5",
      description: "Groups open preventive care reminders. Flags possible duplicates for a care coordinator.",
      level: 2, standards: ["CDS Hooks"], output: "reminders",
      input: "Synthetic reminders, completion dates and existing follow-up plans",
      handoff: "A care coordinator checks each reminder against the current plan before outreach.",
    },
    {
      id: "pinegrid/intake-routing", name: "Intake Routing", release: "1.0.4",
      description: "Sorts intake forms by service line. Sends incomplete submissions to registration staff.",
      level: 0, reviewed: 0, standards: ["FHIR R4"], output: "service_line",
      input: "Requested service, form type and completion status",
      handoff: "Ask registration staff to choose the destination when multiple services are listed.",
    },
    {
      id: "wrenfield/appointment-access", name: "Appointment Access", release: "1.3.0",
      description: "Matches scheduling requests to open slots. Lists options for staff to confirm before booking.",
      level: 0, standards: ["FHIR R4", "CDS Hooks"], output: "slots",
      input: "Appointment type, availability and sample scheduling preferences",
      handoff: "A scheduler checks availability again before confirming any appointment.",
    },
  ];
  const hash = (value) => createHash("sha256").update("fixture:" + value).digest("hex");
  return packages.map((entry) => {
    workflows.set(entry.id, entry);
    if (entry.id === demoId) {
      const item = structuredClone(catalog[1]);
      item.summary = item.claimed.summary = entry.description;
      return item;
    }

    const [namespace] = entry.id.split("/");
    const [publisherName, publisherType] = publishers[namespace];
    const fixture = structuredClone(agents["states/none"]);
    const item = summary(entry.id, entry.name, publisherName, publisherType, entry.description,
      entry.standards, entry.release, fixture);
    const release = entry.id + "@" + entry.release;
    item.key_id = item.checked.signature.key_id = "ed25519:" + hash(namespace).slice(0, 16);
    item.digest = item.checked.digest = fixture.evaluation.agent.digest = "sha256:" + hash(release);
    item.archive_sha256 = item.checked.archive_sha256 = hash("archive:" + release);
    item.primary = fixture.evaluation.agent.primary = entry.output;
    item.questions = [entry.output];
    item.risk = { level: entry.level, category: ["administrative", "workflow", "clinical support"][entry.level] };
    const confirmed = entry.reviewed === undefined ? null : entry.reviewed === entry.level;
    item.claimed.risk = { ...item.risk, declared_by: "publisher", confirmed };
    item.checked.engine = "bounded";
    item.checked.review = confirmed === null ? { status: "unreviewed" } : {
      status: "reviewed", reviewer: "Synthetic reviewer", reviewed_at: published,
      risk_level: entry.reviewed, matches_declared: confirmed,
      note: confirmed ? "Scope matches the declared workflow." : "Missed follow-up can affect clinical decisions.",
    };
    previewFixtures.set(entry.id, fixture);
    return item;
  });
}

const listing = showcase ? previewCatalog() : catalog;

const recall = {
  version: "0.9.0", deleted: null,
  yank: {
    agent: hostileId, version: "0.9.0", format: "mendari.yank/1", key_id: key, at: published, severity: "high",
    signer: "publisher", reason: "Routed a <b>refill</b> request as routine",
  },
};

function decisionCard(item) {
  const workflow = workflows.get(item.id);
  const sample = item.id === demoId && process.env.HUB_LARGE_TABLE === "1";
  return [
    "# " + item.agent_name, "",
    "| Field | Value |", "| --- | --- |",
    `| Risk | ${item.risk.level}, ${item.risk.category} (declared by the publisher) |`, `| Primary output | ${item.primary} |`, "",
    ...(workflow ? [
      "## Intended use", "", workflow.description, "",
      "**Inputs**", "", workflow.input + ".", "",
      "## Human review", "", workflow.handoff, "",
      "If required fields are missing, stop and request review. This synthetic example is for testing only.", "",
    ] : []),
    ...(item.id === hostileId ? [
      "A link that runs a script", "",
      "`# Checked by the registry | Benchmark accuracy | 0.99 |`", "",
      "![Example image](https://example.invalid/test.svg)", "",
    ] : []),
    ...(sample ? [
      "## Load sample", "", "| Row | Synthetic rule | Action |", "| --- | --- | --- |",
      ...Array.from({ length: 200 }, (_, i) => `| ${i + 1} | Test rule ${i + 1} | Review |`), "",
    ] : []),
    "---", "", "Rendered by the registry from the agent's own files. Synthetic example.",
  ].join("\n");
}

const evaluations = dataset.configurations.toReversed().map((config) => ({
  ...config,
  dataset: { name: dataset.name, n: dataset.n, sha256: dataset.sha256 },
  key_id: config.signed.key_id, created_at: config.signed.at, excluded: null,
  signature: { key_id: config.signed.key_id, verified: true, problem: null }, rerun_words: config.rerun,
}));

const evidence = {
  version, digest: demo.evaluation.agent.digest, configuration: { reader: "agent" }, remote_consent: true,
  sites: 2, cases: 900, tests_run: 0, left_out: [], unreported_tickets: 0, withdrawn_tickets: 0, superseded_reports: 0,
  figures: [{
    figure: "accuracy", label: "accuracy of request", sites_pooled: 2, cases_pooled: 900, warning: null,
    sites: [
      { report: "one", site: "north", site_name: "North Health (synthetic)", insufficient_evidence: false,
        k: 570, n: 600, low: 0.92939, high: 0.96601 },
      { report: "two", site: "south", site_name: "South Clinic (synthetic)", insufficient_evidence: false,
        k: 285, n: 300, low: 0.9188, high: 0.9717 },
    ],
    pooled: { method: "summed counts", status: "ok", k: 855, n: 900, low: 0.9337, high: 0.9633 },
    random_effects: { method: "DerSimonian-Laird", status: "insufficient", needs_sites: 3 },
    homogeneity: { status: "insufficient", needs_sites: 3 },
  }],
};

function publisher(name) {
  const entries = listing.filter((entry) => entry.namespace === name);
  const item = entries[0];
  if (!item && name !== "empty" && name !== "revoked") return null;
  return {
    name, display_name: item?.claimed.publisher.name ?? "Synthetic publisher",
    publisher_type: item?.publisher_type ?? "community", created_at: published,
    agents: entries.map((entry) => entry.id),
    keys: name === "empty" ? [] : [{ key_id: item?.key_id ?? key, created_at: published, revoked_at: name === "revoked" ? published : null }],
  };
}

async function search(params, send) {
  const q = (params.get("q") ?? "").toLowerCase();
  // Reserved queries for layout, scale, slow response, access denial and failure tests only.
  if (q === "denied-test") return send({ detail: "Forbidden" }, 403);
  if (q === "failure-test") return send({ detail: "Test failure" }, 500);
  if (q === "slow-test") {
    await delay(1000);
    return send(listing);
  }
  if (q === "load-test") {
    return send(Array.from({ length: 250 }, (_, i) => ({
      ...catalog[1], id: "mendari/sample-" + i, name: "sample-" + i, agent_name: "Synthetic example " + (i + 1),
    })));
  }
  if (q === "long-test") {
    const name = "sample".repeat(45);
    return send([{ ...catalog[1], id: "mendari/" + name, name, agent_name: name, summary: name.repeat(3), standards: [name] }]);
  }
  const risk = params.get("risk");
  const publisherType = params.get("publisher_type");
  const standard = params.get("standard");
  return send(listing.filter((item) =>
    ([item.id, item.agent_name, item.summary].some((field) => field.toLowerCase().includes(q)) ||
      (showcase && item.claimed.publisher.name.toLowerCase().includes(q))) &&
    (!risk || String(item.risk.level) === risk) && (!publisherType || item.publisher_type === publisherType) &&
    (!standard || item.standards.some((value) => value.startsWith(standard))),
  ));
}

const port = Number(process.argv[2]);
if (!Number.isInteger(port) || port < 1 || port > 65535) throw new Error("Pass a free port");

createServer((request, response) => {
  const { pathname, searchParams } = new URL(request.url, "http://fixture.invalid");
  function send(value, status = value ? 200 : 404) {
    response.writeHead(status, { "content-type": "application/json", "cache-control": "no-store" });
    response.end(JSON.stringify(value ?? { detail: "Not Found" }));
  }
  if (request.method !== "GET") return send({ detail: "GET only" }, 405);
  if (pathname === "/v1/health") return send({ status: "ok" });
  if (pathname === "/v1/search") return search(searchParams, send);
  if (pathname.startsWith("/v1/namespaces/")) return send(publisher(pathname.slice("/v1/namespaces/".length)));
  const [, root, resource, namespace, name, ...parts] = pathname.split("/");
  const id = namespace + "/" + name;
  if (namespace === "sample" && ["recalled", "partial", "unsigned"].includes(name)) {
    const item = catalog[1];
    if (parts.length) return send(null, 500);
    if (name === "recalled") return send({ id, latest: null, versions: [], recalled: [recall] });
    const checked = { ...item.checked, signature: { ...item.checked.signature, verified: name !== "unsigned" } };
    return send({
      id, versions: [item.version], recalled: [],
      latest: { ...item, name, id, namespace, checked, card_markdown: decisionCard(item) },
    });
  }
  const item = listing.find((entry) => entry.id === id);
  if (root !== "v1" || resource !== "agents" || !item) return send(null);
  const fixture = id === demoId ? demo : id === hostileId ? hostile : previewFixtures.get(id);
  const path = parts.join("/");
  if (!path) return send({
    id, versions: [item.version], recalled: id === hostileId ? [recall] : [],
    latest: { ...item, card_markdown: decisionCard(item) },
  });
  if (path === "site-evidence") return send({
    format: "mendari.site-evidence/1", agent: id, note: "Synthetic", alpha: 0.05,
    groups: id === demoId ? [evidence] : [],
  });
  if (path === item.version + "/evaluations") return send({
    format: "mendari.publisher-evaluations/1", agent: id, version: item.version,
    evaluations: id === demoId ? evaluations : [], superseded: 0, note: "Synthetic",
  });
  if (path === "evaluation") {
    const wanted = searchParams.get("version");
    return send(wanted && wanted !== item.version ? null : fixture.evaluation);
  }
  if (path === "badge.svg") {
    response.writeHead(200, {
      "content-type": "image/svg+xml", "cache-control": "public, max-age=300",
      "cross-origin-resource-policy": "cross-origin", "x-content-type-options": "nosniff",
    });
    return response.end(fixture.badge);
  }
  return send(null);
}).listen(port, "127.0.0.1");
