# Workflows: an agent with several decisions, and the runs that link them

Status: approved by the owner on 2026-12-03 ("approve"). W1's plan is
`notes/plans/w1-workflow-runs.md`; each later wave gets its own plan when its turn comes. Each
wave then gets its own design review before any code, its own decision record and its own pull
request, as the engineering program's waves do (`notes/engineering.md`, "How each wave is
built"). A builder check (a reader who wrote none
of it, asked what they would have to guess) read the first draft; its questions are settled
below and marked as the lead's calls.

## What was asked

On 2026-12-03 the owner said Mendari should be "a platform for developers to build agents,
showcase their agents and it can build and managed very complicated agents with multiple
workflows". They set the order: "finish jobs that were left to finish first and then we tackle
making mendari aware of complicated agents with multiple workflows to have ways to deal with
that". Asked what one such agent does for one patient, the owner handed the choice back: pick
the shape and write the design for approval. From the three approaches laid out, the owner
picked A.

This serves the north star (`tasks/todo.md`): developers build agents, govern and evaluate them,
and publish what works; hospitals adopt agents already vetted, in shadow mode first. Today that
loop holds for an agent that makes one decision. This design carries it to an agent that makes
several.

## Where it stands (read from the code at `4c3138a5`, main, 2026-12-03)

- **An agent is one decision.** Spec §1 says "An agent packages one healthcare decision". The
  manifest (`AgentManifest`, `core/spec.py:1034`) has one each of `questions`, `providers`,
  `policy`, `actions`, `outputs`, `rubrics` and `inputs`. The engine's `Decision` is bound to
  one `Agent` and decides from its one manifest (`core/decision.py:684`).
- **Nothing links one decision to another.** The decide route's body is the agent's input and
  nothing else. Shadow mode comes by query or header (`server/decide_routes.py:70`). The
  `decisions` table and the decision record have no field that names another decision
  (`core/audit/_schema.py:260`).
- **The agent's service is told nothing about a workflow.** Mendari POSTs `agent_id`, `slot`,
  `service_id`, `questions` and `input`. It adds the variant's `system_prompt` and
  `instructions` when the variant sets them, and the actions and outputs the agent may propose
  (`providers/agent.py:533`).
- **A FHIR Task served by Mendari is one decision** (ADR-0003). It has no `groupIdentifier` and
  no `partOf`. ADR-0003 says "Mendari is not a workflow server."
- **Evidence is kept per agent.**
  - An evaluation report names the agent's version and digest, each slot's variant and model,
    and the dataset (spec §8).
  - The Hub keeps one live evaluation per agent version, configuration and dataset
    (`hub/evaluations.py:50`).
  - A governance approval names an agent and its digest (`core/audit/_schema.py:331`).
- **Shadow mode leaves a mark only where it changed an outcome.** A shadow decision says so in
  its record only when shadow mode stopped it from running automatically
  (`core/decision.py:852`).
- **How a multi-step agent works today.** The LangGraph starter (`examples/langgraph-agent`)
  runs a whole graph inside one decision. The nodes that ran come back as `tool_calls`, as
  evidence for the one answer. The only other way is one agent per step.
- **Parts that help.**
  - Asking again (spec §13.8) already authorizes an action on a decision already made.
  - An organization's connection to an agent's service already holds its address and token,
    with the address checks (`agent_connections`, ADR-0021).
  - The operator's alert webhook (`alerts.py`) already signs, retries and records what it sends.
- **"Case" is taken.** Mendari says "case" for one input to decide: the agent kit's `Case` is
  "one decision's request" (`agent_kit.py:136`), and the word also covers a dataset's cases, the
  ledger's cases and "case text".
- **The Hub lists one agent**: the demo, `mendari/portal-message-agent` 0.3.0.

So a developer whose product makes several decisions has two ways to ship it today, and both
are poor:

1. **The whole graph behind one decision.** Only the last answer is governed, evaluated and
   reviewable. The decisions before it are evidence, not decisions: they get no policy, no
   review and no record of their own.
2. **One agent per step.** That means N agents, N versions and N Hub pages. Nothing links one
   patient's decisions. A reviewer at step 3 sees nothing of steps 1 and 2. And nothing stops
   step 3 from running automatically while step 1 waits for a person.

## Words

- **Decision point**: a decision an agent declares by name (`decisions.<name>` in its
  manifest), with its own questions, providers, policy, actions and written outputs. A
  one-decision agent has one decision point, unnamed.
- **Workflow**: an order of decision points the agent declares by name (`workflows.<name>`). It
  is a description: Mendari checks calls against it and shows it, and never runs it.
- **Workflow run** (a **run**): the decisions made in one pass through a workflow, linked by the
  caller. Mendari records a run, caps the decisions in it and shows it. The caller runs it.
- **Step**: a decision point's place in a workflow.
- **Case** keeps its meaning: one input to decide.

## Goals

1. **One agent, several jobs.** One agent declares several decision points and the workflows
   that order them. It has one id, one version, one digest and one Hub page.
2. **Every step governed.** Each decision point has its own questions, policy, risk level,
   actions and written outputs. Each of its decisions is recorded, capped and reviewable, as
   any decision is today.
3. **One record of a run.** The decisions of one run are linked in the audit chain. The run can
   be read through the API, FHIR and the console, and a reviewer sees what came before.
4. **Caution carries forward.** A step never runs automatically while a step before it in its
   run is unsettled, was made by another version of the agent, or the step itself breaks the
   declared order. Policy only lowers automation, as it always has.
5. **Evidence per step.** Each decision point is evaluated, calibrated and published on its
   own. A workflow dataset measures how often whole runs go through without a person.
6. **Shadow first, for workflows too.** A whole workflow can run in shadow mode, and its runs
   show how far it would have gone without a person.
7. **Nothing breaks.** An agent on spec 0.4 loads, decides, records, renders and calls its
   service as it does today.

## Non-goals

- **Running workflows.** No scheduler, queue, timer, retry, state machine, or call to the next
  step. The developer's code (LangGraph, Temporal, plain Python) runs the workflow and calls
  Mendari at each decision point. ADR-0003 stands.
- **Following a patient across days or visits.** A run is one pass through one workflow.
- **Agents that call other agents.** Here a run belongs to one agent. The data model leaves room
  for a run that spans agents later.
- **A visual agent builder,** and hosting developers' code.
- **Developers signing themselves up on the hosted Hub.** That is a separate track, needed
  before going public.

## Anti-goals: what would make this a failure even if it worked

- **A run that makes any decision more automated** than it would be on its own.
- **A one-decision agent that changes** how it behaves, records, renders or calls its service,
  in any way beyond what its release notes say.
- **A caller's identifier used as a run id.** A caller's own id could be a medical record
  number. A run is named by Mendari's own decision ids. Run views and reports carry ids and
  states, never the text of a case.
- **Mendari holding workflow state that can go stale.** This is the trap ADR-0003 names.
- **Doubled review work.** A confident step that follows a settled step must be able to run
  automatically. The cap must bite only on a caller that runs ahead.

## Approaches

| | A. One agent, several decision points (chosen) | B. A workflow made of agents | C. Links only |
|---|---|---|---|
| What it is | Spec 0.5 lets an agent declare decision points and workflows; calls link into runs | Each step is a 0.4 agent; a new workflow file names them by id and digest | Any decision may name earlier ones, of any agent; the manifest does not change |
| For the developer | One agent, one version, one Hub page | N agents plus a workflow file, each published and versioned | N agents as today, now linked |
| Order checked, workflow shown on the Hub | Yes | Yes | No: nothing declares a workflow |
| Cost | Most: spec 0.5, database migrations, and every reader of a manifest learns decision points | Less change to the engine; a new kind of file, which the Hub must learn | Least: a migration and the cap |

The owner picked A on 2026-12-03. It is the "one agent, several jobs" the owner described.

B was rejected:
- A developer ships five things to ship one product.
- The parts' versions drift apart.
- The Hub shows the product in pieces.
- "Agent" would name both the product and its parts.

What B does well is govern each step on its own, and A keeps that: each decision point has its
own policy, risk level, evaluation and calibration.

A's first wave is C within one agent. Links across agents, like B's composition of separate
agents, belong to the later "agents that call agents".

## The design

### 1. A workflow run: linking decisions (wave W1)

**The link.** A decide call may name the decisions it follows with `after=<decision id>`. The
parameter is repeated for a step that joins branches. The header `X-Mendari-After` (ids
separated by commas) does the same. It travels as shadow mode does, outside the body, which
stays the agent's input. The JSON and FHIR decide routes and `mendari mcp`'s decide tool take
it. A CDS Hooks call does not: an EHR's hook starts nothing.

**The run.** A decision without `after` starts a run, named by its own id. A decision with
`after` joins the run of the decisions it names. A run is always named by Mendari's own ids,
never the caller's.

**Shadow runs.** Every shadow decision is marked as one in its record (`shadow: true`), not only
those that shadow mode stopped from running automatically. A live decision and a shadow
decision never share a run.

**Refused before any provider runs**, so the call spends nothing:
- An `after` id that is unknown, or belongs to another organization or another agent: `404`,
  as asking again answers (§13.8).
- `after` ids in two different runs: `409`. Runs do not merge.
- A live decision after a shadow one, or the reverse: `409`.
- More ids than a stated limit, or a run already at a stated number of decisions: `422`. The
  builder sets both limits and states them where a reader looks.

**Recorded with the decision.** A decision with `after` records `run`, `after` and what the run
cap read (§2). A shadow decision records `shadow`. A live decision without `after` records none
of these, so its record, and its hash, stay what they are today. The chain commits to the links:
a run cannot be rewritten without breaking the chain. The decision's answer (`to_dict`) reports
`run` and `after` the same way.

### 2. The run cap: caution carries forward

This is a new last step of `apply_policy` (step 9, after the actions cap): **a decision is never
more automated than the run before it.** Its upstream is every decision it follows, directly or
through others (the `after` links, walked within the run). AUTO becomes HUMAN_REVIEW, with the
reason, when any upstream decision:

- **waits for a person**: a HUMAN_REVIEW or ABSTAIN whose review is not resolved;
- **was blocked**: the run should have stopped there;
- **was made by another version of the agent** (another digest): the workflow may have changed
  between them.

The same happens when the decision itself is **out of the declared order** (§3), for an agent
that declares workflows.

An upstream decision is **settled** when it was AUTO, or when it went to a person and the review
is resolved, with the label confirmed or overridden. **In a shadow run**, an upstream decision is
also settled when shadow mode alone held it, meaning it would have run automatically. So a
shadow run shows how far the workflow would have gone without a person.

The cap's own behaviour, the same as step 7's caps (the other caps each differ somewhat):
- A decision already going to a person keeps its outcome and gets the reason.
- A BLOCK stands, with the cap as a note.
- Nothing lifts the cap, governance approvals included, and no manifest switches it off.

The reasons read as the others do:

    confidence 0.96 >= auto threshold 0.90
    step coverage (decision 3f2c...) waits for a person; a person decides

The upstream states are read when the decision is made. A review that lands a moment later does
not change a decision already recorded, so the cap only ever errs toward a person. The record
keeps what the cap read (each upstream decision's state, as read), so a decision can still be
replayed from its record alone (wave E6).

**What the cap lets through.** A caller that waits for the step before it to settle, as a
workflow should, gets each step judged on its own merits, and a confident step runs
automatically. The cap bites only on a caller that runs ahead of a person, out of order, or
across a deploy.

### 3. Decision points and workflows in the manifest (spec 0.5, wave W2)

Spec 0.5 adds two top-level sections, and the engine reads both 0.4 and 0.5. In 0.5 the
one-decision form stays as it is, with `questions`, `providers`, `policy` and the rest at the
top level. The new form puts them under `decisions`. A manifest uses one form, never both.

```yaml
spec_version: "0.5"
id: acme/prior-authorization
version: 1.0.0
name: Prior authorization
summary: From a clinician's request to a submitted authorization.
publisher: {name: Acme Health AI}
license: Apache-2.0
risk: {level: 3, category: administrative-clinical, rationale: ...}  # the highest of its points
card: {...}                                                           # the agent's, as today
audit: {store_input: hash}

decisions:
  coverage:
    summary: Does the plan cover this service?
    risk: {level: 1, category: administrative, rationale: ...}        # optional; at most the agent's
    inputs: {schema: schemas/coverage.schema.json}
    questions: {...}
    providers: {...}
    policy: {...}
    evaluation: {datasets: {test: data/coverage.jsonl}}
    tests: tests/coverage.yaml
  criteria:
    summary: Does the record meet the payer's criteria?
    inputs: {schema: schemas/criteria.schema.json, fhir: fhir/criteria.yaml}
    questions: {...}
    providers: {...}
    policy: {...}
  letter:
    summary: Draft the letter of medical necessity, and submit it.
    inputs: {schema: schemas/letter.schema.json}
    questions: {...}
    providers: {...}
    policy: {...}
    outputs: {letter: {description: ..., slot: writer}}
    rubrics: {...}
    actions: {submit_request: {description: ..., effect: write, allow_auto: false, schema: ...}}

workflows:
  prior-authorization:
    summary: Check coverage, then the criteria, then write the letter.
    steps: [coverage, criteria, letter]         # each after the one before it
  appeal:
    summary: After a denial, check the criteria again and write the appeal.
    steps:
      - criteria
      - {decision: letter, after: [criteria]}
```

**What belongs to whom:**
- **The agent:** `spec_version`, `id`, `version`, `name`, `summary`, `publisher`, `license`,
  `code_systems`, `risk` (at least the highest of its decision points'), `card`, `audit` and
  `workflows`.
- **Each decision point:** `summary`, `risk` (optional, at most the agent's, and the agent's
  when absent), `inputs`, `questions`, `providers`, `policy`, `evaluation`, `tests`,
  `actions`, `outputs`, `rubrics` and `cds_hooks`.
- **A workflow:** a `summary` and its `steps`. A step is either a decision point's name, meaning
  it comes after the step before it, or `{decision, after: [...]}`. Every decision point a step
  follows comes earlier in the list. A decision point may appear in several workflows, but at
  most once in each.

**The order check**, for an agent that declares workflows:
- A decision at a point that is in no workflow is in order only without `after`, as a run of
  one.
- Any other decision is in order when one of the agent's workflows fits its whole run so far,
  this decision included. Every decision in the run must be at a step of that workflow, and must
  follow exactly the decision points its step lists (none, for a first step).
- Anything else is out of order, and gets the run cap (§2).

So a run must follow one declared workflow from its first step. A step decided without links, at
a point its workflows always put after another, is out of order, so leaving out the links does
not get around the cap. A retry, meaning a second decision at the same point after the same
steps, still fits.

### 4. Deciding at a decision point (wave W2)

**Routes.**
- `POST /api/agents/{ns}/{name}/decide/{point}` and `…/fhir/decide/{point}`.
- `/decide` without a point serves a one-decision agent, as today. On an agent with decision
  points it is a `404` that names them.
- `$decide` takes the point as a parameter.
- A CDS Hooks service is one decision point, declared in that point's `cds_hooks` section.

**The engine.** Each decision point is decided as a one-decision agent is decided today. The
engine is handed the point's view: the agent's own fields together with the point's. Policy,
caps, actions, outputs and the provider loop then run unchanged. The builder may find a cleaner
shape. The constraint is that a one-decision agent takes exactly today's path.

**The agent's service** is told where it is. For an agent with decision points, every request
gains `point` (the decision point's name) and `run` (Mendari's id, nothing else).
- The decision's id is made before the service is called, so the first step's request carries
  its run id too (its own id).
- One service can then serve every point and keep its own state per run.
- A one-decision agent's request is unchanged, even when its decisions are linked. A service
  built for 0.4 gets nothing new.
- The agent kit (`mendari.agent_kit`), the starters and `mendari new` learn decision points.

**The record** names the point (`point`), and so does the decision's answer.
- Risk caps use the point's level.
- A governance approval, which lifts the risk cap at levels 2 and 3, names the decision point it
  covers.
- An automation hold, a recall or a promotion applies to the whole agent, as today.
- The console's decision lists filter by point.

### 5. Records, the database and FHIR

**Each wave raises the engine's mark for what it stores** (ADR-0028). Each raise comes with its
migration, its pin and the older-releases test:
- **W1, `mendari-engine/3`.** `decisions.run_id`: the run's id, NULL for a decision that started
  its own run, so no existing row is rewritten. `decisions.after`: the ids, as JSON. An index on
  `run_id`. In the record: `run`, `after`, what the run cap read, and `shadow`.
- **W2, `mendari-engine/4`.** `decisions.point`; the point in a governance approval, both its
  row and the `governance.approved` event's payload; a deployment's providers per point; and
  what the order check keeps for a replay. W2's design review settles these shapes.
- **W3.** The registry's mark (`mendari-registry/3`), and the engine's again if the agent store
  keeps evidence per point.

Each raise is a fenced upgrade that rolls back only by restoring the database. Production holds
synthetic data only, so a raise costs time, not records.

**Events.** There is no new event kind: the links are in the decision record that
`decision.created` chains.

**FHIR.**
- Every served Task carries `groupIdentifier`, naming its run (its own id when it started one).
  This changes every Task's rendering, so it goes in the changelog (ADR-0003, Consequences).
- From W2, a Task for a decision at a decision point says which point.
- The work item that `$decide` returns is untouched. ADR-0003's alternative for it stays a
  separate matter.

**What a run costs the database.** A decision with `after` reads its run's decisions once,
through the new index. A decision without `after` reads nothing new. The round-trip baselines
(`tests/baselines/`, CI's round-trips job) are updated with their own `update`, for the linked
path only.

### 6. Reading a run: the API and the console

**The API.** `GET /api/runs/{run_id}` returns the run's decisions in the order they were made,
each with its id, point, outcome, review state, `after`, time and agent version. It also lists
the workflows whose order the run fits. It carries ids and states only, and it is scoped to the
organization, as every read is.

**The console.**
- A run page: a timeline of the run's steps, each with its outcome and its reviewer. Each
  decision in the run links to it.
- The review queue shows a decision's run, for example "step 2 of prior-authorization, after
  coverage: confirmed by …", so a reviewer sees what came before.
- A Runs view lists open runs: the agent, the workflow, when it started, its steps, and which
  wait for a person.

**Resuming after a review.** A caller learns that a person reviewed a step by reading the
decision (`GET /api/audit/{id}`, or the FHIR Task's status). W4 adds a callback: when a decision
in a run is reviewed, Mendari tells the agent's own service.
- It goes over the connection the organization already set for that agent (its address, token
  and address checks, ADR-0021). No new address is named anywhere.
- It is signed and retried as `alerts.py`'s posts are.
- A caller that is not the agent's service reads the decision instead.
- W4 adds a table for the callbacks' deliveries if `alert_deliveries` cannot hold them.

### 7. Evidence: evaluation per decision point, and the Hub (wave W3)

**Per decision point**, everything an evaluation does today: each point's datasets, report,
calibration, leaderboard, behaviour tests and grading of written output. `mendari eval`
evaluates one point or all of them. The console's agent store (its datasets and evaluation
jobs) does the same.

**Workflow datasets.** A JSONL file in which each line is one workflow run: its steps, each with
a point, an input, labels and the steps it follows. An evaluation runs each line's steps in
order and reports two things:
- the share of runs whose every step would run automatically;
- for the others, the step where a person is first needed.

Every proportion carries its interval, as evaluation results do today. Reports carry ids, never
the text of a case.

**The registry and the Hub.**
- A published 0.5 agent's page shows its workflows as steps, with each decision point's risk
  level and evaluation.
- The registry stores evaluations per point, which needs its own migration
  (`mendari-registry/3`).
- A site's shared report names the point.

### 8. The fixture agent, the showcase and the starter

**A fixture agent, from W2.** W1's tests link decisions of the fixture agents that exist today.
W2 adds a multi-workflow fixture agent in `tests/fixtures/agents/`, as `mendari-test/...`. Its
manifest and files are written by hand, and `tests/support/fixture_agents.py` writes its
datasets and its card, as for the other fixture agents. Everything in it is synthetic. It has:
- at least two workflows;
- a decision point the two workflows share;
- a point that writes text, and a point that proposes an action;
- points at two risk levels.

Every wave's tests decide with it from W2 on.

**The showcase agent, built beside W2 and W3, and published with W3.** It is the prior
authorization of §3's example:
- coverage, decided by rules;
- the criteria, decided by a model reading the record;
- the letter, a written output graded by a rubric, with an action that needs a person at first.

It is built as an outside developer would build it: in its own public repository, behind the
public contract, with synthetic data and signed evaluations. It is W2's and W3's first real user,
and publishing it with W3's release checks both waves in production on a real agent with
decision points. Its proposed home is `mendari/prior-authorization` on the Hub, from a new
repository, `mendari-hq/prior-authorization-agent`. Creating the repository and publishing the
agent each wait for the owner's go.

**W4: the starter and the callback.** A starter in `examples/` whose orchestrator calls
`decide/{point}` with `after` and waits on reviews, and the review callback (§6).

## What it lets an agent do alone, and what it costs

| | Today | With this design |
|---|---|---|
| A four-step agent whose every step is confident and in order | Runs automatically as one opaque decision, with every step before the last ungoverned; or as four unlinked agents | Each step runs automatically under its own rules and risk level, and the whole run is one record |
| A step whose earlier step waits for a person | Runs automatically (four agents), or is not a decision at all | Goes to a person, naming the step it waits on |
| A workflow tried in shadow mode | Only as one decision, or as unlinked steps | Each run shows how far the workflow would have gone without a person |
| The cost | | Spec 0.5; two engine migrations (a third if the agent store needs one) and a registry migration; one indexed read per linked decision; every reader of a manifest learns decision points |

## Stated limits

- **Mendari cannot see what the caller carried from one step to the next**, such as whether it
  used a reviewer's corrected label. The run page shows an override beside the steps after it.
- **Mendari cannot tell that a run is about one patient.** Its store may keep a decision's input
  whole, where the agent and the PHI mode allow, but nothing tells it which field is the patient.
  So a caller could link two patients' steps. This is the same trust Mendari places in today's
  callers, who choose the input they send. A later option: a field the manifest declares as the
  subject, whose keyed hash must match across a run's steps.
- **An agent that declares no workflow gets no order check.** Its linked decisions still get the
  run cap.
- **A retried call makes a second decision at the same point**, and the run shows both. Wave
  E4's idempotency keys will make a retry return the first.
- **A service can be told a run id that is never recorded**, if the call fails after the service
  answered. Whatever the service kept for that run is then orphaned.

## Risks

- **W2 touches every reader of a manifest.** A one-decision agent must not notice. Every
  existing test passes unchanged, and the pinned records and FHIR renderings of one-decision
  agents stay byte for byte, except the `groupIdentifier` the changelog names.
- **The cap could pile up reviews** if callers run ahead. The reasons name the step being waited
  on, the run page shows it, and the starter shows the waiting pattern.
- **Nobody can publish a 0.5 agent** until the hosted registry runs an engine that reads 0.5.
  Publishing the showcase with W3's release is the first check of that path.

## Constraints

- **Spec:** 0.4 keeps loading, deciding and rendering as it does today. 0.5 adds the two
  sections. An older engine refuses a 0.5 manifest by its version, as it should.
- **Policy only lowers automation and the action gate only tightens.** Nothing lifts the run
  cap.
- **ADR-0028:** a table change raises the mark, with a migration, the pin and the older-releases
  test. The registry's mark works the same way.
- **No PHI, ever.** Reports, run views and the agent's request carry ids only.
- **The engineering standard:**
  - each wave has a design review before any code, and its own ADR and pull request;
  - every finding is fixed and re-checked until clean;
  - two independent reviews;
  - CI green on every check;
  - the owner approves each release.
- **Bounded:** every new input has a stated limit (the ids in `after`, the decisions in a run).

## Waves, and their order

These start after 0.2.2 (#395) and the test measures (#397), as the owner ordered.

| Wave | What | Spec | Database |
|---|---|---|---|
| W1 | Workflow runs: `after`, the run cap, shadow runs, the run in the record and answer, the FHIR Task's `groupIdentifier`, `GET /api/runs/{id}`, the console's run page and review context | 0.4, unchanged | engine mark 3 |
| W2 | Decision points and workflows: spec 0.5, `decide/{point}`, the order check, `point` and `run` in the agent's request and the kit, per-point risk and approvals, CDS Hooks per point, `mendari new`, the spec section and a guide, the multi-workflow fixture agent; the showcase agent begins | 0.5 | engine mark 4 |
| W3 | Evidence: evaluation per point, workflow datasets and the end-to-end measure, the agent store, the registry and the Hub's pages; the showcase agent published | 0.5 | registry mark 3, and the engine's again if the agent store needs it |
| W4 | The starter, and the review callback | 0.5 | a deliveries table, if `alert_deliveries` cannot hold them |

Each wave is a release the owner approves. The engineering program's waves E2 to E7 follow W4
(the lead's call; the owner may want them interleaved).

## Decision records

- W1's ADR records the workflow run and the run cap. It states the cap's behaviour on its own
  terms (§2), since the existing caps each behave somewhat differently.
- W2's ADR records decision points and workflows. It amends spec §1 ("one healthcare decision"
  becomes "one or more") and says where ADR-0001's questions sit: inside a decision point.
- ADR-0003 stands: Mendari is still not a workflow server.

## Left to the builder

- Names inside the code, the module layout, and how the engine takes a decision point's view.
- The numbers for the bounds (ids in `after`, decisions in a run), each stated where a reader
  looks.
- The console's layout, on the design tokens (`notes/ui-ux-review.md`).
- How a FHIR Task names its decision point.
- How `mendari eval` and `mendari new` name decision points on the command line.
- The workflow dataset's exact format, within §7.
- The callback's path on the agent's service, and its body: ids and states only.

## The calls the lead made, for the owner to check

1. Approach A (the owner's pick), built in four waves, links first.
2. **"Workflow run", not "case".** Mendari already says "case" for one input to decide, and the
   builder check showed the clash.
3. A run is named by Mendari's own decision ids, never the caller's.
4. The run cap: a step goes to a person while anything before it in its run waits for a person,
   was blocked, or came from another version, or while the step breaks the declared order.
   Nothing lifts it.
5. A run must follow one declared workflow from its first step. A step decided without links,
   at a point its workflows always put after another, is out of order, so leaving out the links
   does not get around the cap.
6. A run belongs to one agent, for now.
7. Shadow runs: every shadow decision is marked, and a shadow run shows how far the workflow
   would have gone without a person.
8. One-decision agents do not change, spec 0.4 keeps working, and their services' requests stay
   the same even when their decisions are linked.
9. Each wave raises the database's mark for what it stores. W1 and W2 each have a migration.
10. The agent's service is told the run's id from the first step.
11. The review callback goes to the agent's own service, over the connection it already has.
    Other callers read the decision.
12. The showcase is a prior-authorization agent in its own public repository, built beside W2
    and W3 and published with W3. Creating the repository and publishing it wait for the
    owner's go.
13. Waves E2 to E7 wait until W4 is done.
14. The demo agent stays a one-decision agent.

## Refined in W1's plan (2026-12-03, after five design reviews)

Five independent design reviews of W1's plan refined this design:
- the first found 2 High, 10 Medium, 11 Low and 6 Nit;
- the second found 3 Medium, 11 Low and 5 Nit;
- the third found 1 Medium, 4 Low and 8 Nit;
- the fourth found 4 Low and 3 Nit;
- the fifth found 1 Low and 4 Nit.

Their reports are kept in the lead's working notes, outside the repository:
`handoff/w1-plan-review/`, `handoff/w1-plan-recheck/`, `handoff/w1-plan-recheck2/`,
`handoff/w1-plan-recheck3/` and `handoff/w1-plan-recheck4/`. Where the following differ from the sections above, they hold for W1.

- **Words.** It is a "workflow run" everywhere: in reasons, names, keys, routes and the console.
  "Run" alone already means ADR-0024's repeated runs and the scheduled jobs' runs. So the record
  says `workflow_run`, the read is `GET /api/workflow-runs/{id}`, and the console's page is
  `#workflow-run/<id>`.
- **Nothing is dropped silently.** Every route that decides either takes `after` and shadow mode
  or refuses them with a `422`.
  - The decide routes, `/fhir/decide` and `$decide` take them. Until now `$decide` ignored the
    shadow header.
  - CDS Hooks calls and the SMART launch refuse them.
  - An empty or malformed `after` is refused, never read as no link.
  - Shadow mode is read from every value sent, by query and header, and any yes wins.
  - The header takes the query's words, in any case. So `t` and `y`, read as live until now,
    mean shadow, and a header that is neither a yes nor a no, read as live until now, is
    refused. The query's own words are unchanged, and a query value with spaces around its
    word, refused until now, is read.
- **Links stay inside an organization.** A link is held to the organization its decision will be
  recorded for. This matters where no organization is set (open mode, `mendari mcp`), and not only
  where one is.
- **The columns** are `workflow_run_id`, `after_ids` (`AFTER` is an SQL keyword), `agent_digest`
  and `held_from`, with a partial index on `workflow_run_id`. A run is read from them, not from
  records. A shadow decision's record says `shadow: {held_from}`, the outcome shadow mode held it
  from.
- **A workflow run's order** is never `created_at` alone, which is each instance's own clock. No
  decision comes before one it follows; the rest are ordered by `(created_at, id)`. `verify`
  orders by the chain.
- **Reasons** name at most three earlier decisions of each kind, then say how many more.
- **`GET /api/workflow-runs/{id}`** takes the id of any decision in the run. It says `truncated`
  past 400 rows. A run's first decision links to the run too (`followed_by`).
- **FHIR searches a workflow run** with `Task?group-identifier=<its id>`: the run's id, which every
  Task of the run carries. A scoped credential reads runs there, since ADR-0004 closes the audit
  to it.
- **A shadow pilot's hold is not shadow mode.** Under a pilot every step is held, so each later step
  waits behind the one before. A whole workflow is tried with shadow mode (`?shadow=true`). A pilot
  that reads workflow runs belongs to W3.
- **W1's database change** is mark 3 with those four columns. W2's columns come with W2's own mark,
  as "Each wave raises the engine's mark for what it stores" says.
