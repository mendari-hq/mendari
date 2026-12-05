# ADR-0030: A workflow run links decisions

## Status
Accepted at the merge

Decided on 2026-12-03, for wave W1 of workflows (`notes/workflows.md`), and refined across five
independent design reviews before code (`notes/plans/w1-workflow-runs.md`). It ships as 0.3.0.
The manifest specification stays at `spec_version: "0.4"`: wave W1 adds no manifest key, and
every existing one-decision agent loads, decides and calls its service as before.

## Context

Spec §1 defines an agent as governing one healthcare decision: one set of questions, providers,
policy, actions and written outputs. Until now nothing linked one decision to another: every
decide route took only the agent's input, `decisions` had no link columns, and a served FHIR
`Task` carried neither `groupIdentifier` nor `partOf` (ADR-0003: Mendari is not a workflow
server).

A developer whose product makes several decisions for one pass of clinical work had two poor
shapes:

1. **The whole graph behind one decision.** Only the final answer is governed, evaluated and
   reviewable. Earlier steps appear only as `tool_calls` evidence: they have no policy, no review
   and no audit record of their own.
2. **One agent per step.** That splits one product into N agents, N versions and N Hub pages.
   Nothing links one pass's decisions, a reviewer at step 3 sees nothing of steps 1 and 2, and
   nothing prevents step 3 from running automatically while step 1 still waits for a person.

Wave W1 introduces **workflow runs** within one agent so callers can link related decisions into
a single auditable run, carry caution forward across steps, inspect runs via the API, FHIR and
the console, and trial whole multi-step flows in shadow mode — while keeping Mendari out of
running workflows (ADR-0003 stands: the caller runs the workflow and calls Mendari at each step).

## Decision

1. **The link, the workflow run and its order.**
   - A decide call links to earlier decisions by passing `?after=<decision_id>` (repeatable) or
     the header `X-Mendari-After: <id>, ...` (comma-separated). Links travel outside the JSON or
     FHIR request body so an agent's input schema does not change. Duplicate ids are collapsed in
     caller order.
   - A decision without `after` starts a workflow run named by its own decision id
     (`workflow_run_id` stays `NULL` on its row). A decision with `after` joins the workflow run
     of the decisions it names. A workflow run is always named by Mendari's own decision ids,
     never a caller-supplied identifier.
   - **Order (`core/workflow_runs.py`, `ordered`).** A workflow run's steps are never ordered by
     `created_at` alone, which comes from each serving instance's own wall clock. Steps are
     returned in topological order over their `after` links — no decision appears before one it
     follows — with ready steps ordered by `(created_at, id)`. Chain verification (`verify`)
     checks links against chain sequence order (`seq`), agent id, organization and workflow run id
     so a linked decision cannot cite a later event or cross a boundary.

2. **Refusals, every route that decides, and how shadow mode is read.**
   - Every refusal happens before any provider runs or any organization quota is charged:
     - `422` (`WorkflowRunRefused`): an empty or malformed `after` id (must be a lowercase UUID
       v4), more than `MAX_AFTER` ids, joining a workflow run already at `MAX_RUN` decisions, an
       empty or unrecognised shadow value, or sending `after` or shadow mode to a deciding route
       that does not take them.
     - `404` (`AgentNotFoundError`): an `after` id that is unknown, belongs to another
       organization, or belongs to another agent (the same refusal so nothing leaks across
       organizations or agents).
     - `409` (`WorkflowRunConflict`): `after` names decisions from two different workflow runs
       (workflow runs do not merge), or mixes a live decision with a shadow decision.
   - **Every route that decides a caller's input** (`server/shared.py`, `DECIDES`) is accounted
     for so nothing is dropped silently:
     - Takes `after` and shadow mode: `POST /api/agents/{namespace}/{name}/decide`,
       `POST /api/agents/{namespace}/{name}/fhir/decide`, and `POST /fhir/$decide`.
     - Takes `after` only (no shadow mode): `mendari mcp`'s `decide` tool.
     - Refuses `after` and shadow mode with `422`: `POST /cds-services/{service_id}` and
       `POST /api/smart/decide`.
   - **Shadow mode (`server/shared.py`, `shadow_mode`).** Read from every `shadow` query value
     and every `X-Mendari-Shadow` header value (header lines split on commas per RFC 9110 §5.3),
     stripped and lowercased: `1`, `true`, `yes`, `on`, `t`, `y` mean shadow; `0`, `false`, `no`,
     `off`, `f`, `n` mean live. Any other or empty value is refused with `422` (never echoed).
     When several values are sent, any yes wins over a no.

3. **The record, the four columns and the partial index.**
   - **Decision record and answer (`to_record` / `to_dict`):**
     - A linked decision records `workflow_run: {id, after, upstream}`, where `upstream` lists
       every transitive upstream decision in `ordered` order with `{id, state, version}` exactly
       as the workflow run cap read it when this decision was made (so replay depends on the
       record alone).
     - Every shadow decision records `shadow: {held_from}` (the outcome shadow mode held it from).
     - A live decision without `after` records neither key, so its record and chained hash remain
       unchanged from 0.2.x.
   - **Database (`mendari-engine/3`):** `decisions` gains four nullable columns (`workflow_run_id`,
     `after_ids`, `agent_digest`, `held_from`) with no existing rows rewritten, and a partial
     index `decisions_workflow_run` on `(workflow_run_id) WHERE workflow_run_id IS NOT NULL`
     (SQLite and Postgres). Linking into a workflow run and reading a workflow run read
     those columns alone — never parsing `record` JSON, except for pre-0.3.0 rows whose
     `agent_digest` is `NULL`.
   - **Audit and review items** gain `workflow_run_id`, `after_ids`, `agent_digest` and
     `held_from`, plus `followed_by` (the count of decisions that joined the workflow run this
     decision started) on `GET /api/audit/{id}` and `GET /api/review` when at least one decision
     follows it.
   - No new audit event kind is added: `decision.created` already commits to the full record.

4. **Shadow runs and `held_from`.**
   - Every shadow decision stores its pre-shadow outcome (`AUTO`, `HUMAN_REVIEW`, `ABSTAIN` or
     `BLOCK`) in `decisions.held_from` and `record["shadow"]["held_from"]`, whether or not shadow
     mode changed its outcome.
   - Live decisions (`held_from IS NULL`) and shadow decisions (`held_from IS NOT NULL`) cannot
     share a workflow run (`409`).
   - Inside a shadow workflow run, an earlier decision with `outcome == HUMAN_REVIEW`,
     `review_status == "pending"` and `held_from == AUTO` reads as `settled` to the workflow run
     cap, because shadow mode alone held it. Earlier steps that would have waited for a person
     (`held_from` in `HUMAN_REVIEW`/`ABSTAIN`) or been blocked (`held_from == BLOCK`) still cap
     downstream steps. A shadow workflow run therefore shows how far a multi-step flow would have
     automated without a person.

5. **The workflow run cap (`apply_policy` step 9, stated on its own terms).**
   - Runs last in `apply_policy`, after step 7 (calibration version and second-signal caps,
     ADR-0024) and step 8 (the actions' cap, ADR-0023 / ADR-0027). Its pure rules live in
     `core/workflow_runs.py` and are measured by mutation testing beside `core/policy.py` and
     `core/spec.py`.
   - Walks the transitive upstream closure of `after` within the workflow run. For each upstream
     decision, `state_of` reads:
     - `settled`: `AUTO` with `review_status == "not_required"`; `HUMAN_REVIEW` or `ABSTAIN` with
       `review_status == "resolved"`; or, in a shadow run, `HUMAN_REVIEW` with
       `review_status == "pending"` and `held_from == AUTO`.
     - `blocked`: `BLOCK`.
     - `waits`: everything else (any other pending `HUMAN_REVIEW` or `ABSTAIN`, and any unexpected
       `(outcome, review_status)` pair).
     Its version is `same` when its `agent_digest` matches the deciding agent's digest, else
     `other`.
   - When any upstream decision is `waits`, `blocked` or `other`:
     - `AUTO` becomes `HUMAN_REVIEW`, keeping recommendation, priority and matched rule; each cap
       reason is appended ending `; a person decides`.
     - `HUMAN_REVIEW` and `ABSTAIN` keep their outcome, recommendation, priority and rule, and
       gain the same reasons ending `; a person decides`.
     - `BLOCK` stays `BLOCK` and gains the cap reasons as notes without `; a person decides` (a
       block is final and no person decides).
   - Nothing lifts the workflow run cap — not a governance approval, risk level or manifest key.
   - Reasons are emitted in fixed order — `waits`, then `blocked`, then `other` — naming at most
     `MAX_SAID` earlier decisions of each kind by their 8-character id prefix, followed by
     `and 1 more earlier decision in its workflow run ...` or
     `and N more earlier decisions in its workflow run ...`.
   - A confident step following only `settled` upstream decisions of the `same` digest runs on its
     own merits, so callers that wait for earlier steps incur no doubled review work.

6. **`GET /api/workflow-runs/{decision_id}`, FHIR `groupIdentifier` and search, and the console.**
   - **`GET /api/workflow-runs/{decision_id}`** (tag `Decisions`, permission `read`, scoped to
     the caller's organization): takes the id of any decision in the workflow run and returns
     `{id, agent_id, shadow, truncated, decisions}` in `ordered` order, with ids and states only
     (never inputs, evidence or written text), or `404 {"detail": "unknown decision <id>"}`.
     Scoped credentials receive the guard's `403` (ADR-0004).
   - **FHIR `Task` (`standards/task_fhir.py`):** every served `Task` carries `groupIdentifier`
     with `system: "https://mendari.co/fhir/NamingSystem/workflow-run-id"` (published as a
     `NamingSystem` at `/fhir/NamingSystem/workflow-run-id`) and `value` set to the workflow run's
     id (the decision's own id when it started one). The work item returned directly by `$decide`
     and `/fhir/decide` is untouched (ADR-0003).
   - **FHIR search:** `GET /fhir/Task?group-identifier=<workflow_run_id>` (or `<system>|<id>`)
     queries `workflow_run_id = ? OR (workflow_run_id IS NULL AND id = ?)` (never `COALESCE`, so
     Postgres uses `decisions_workflow_run` and the primary key), falling back to `id = ?` on
     pre-mark-3 read-only stores. Scoped credentials (`system/Task.s` / `system/Task.rs`) read
     workflow runs through this search.
   - **Console:** `#workflow-run/<id>` (`dashboard/workflow-run.js`, agentless) renders a
     workflow run (or shadow workflow run) in step order with states, shadow notes, short-id links
     to `#audit/<id>` and a truncation warning when `truncated` is true. Review cards and the
     audit drawer display workflow-run context (`workflowRunContext`) and link to the workflow run
     from both linked decisions and a run's first decision (`followed_by`).

7. **Limits (`core/workflow_runs.py`).**
   - `MAX_AFTER = 16`: maximum decision ids named in `after` on a single call (`422` above).
   - `MAX_RUN = 200`: maximum decisions in a workflow run when checking a new link (`422` at or
     above).
   - `MAX_SAID = 3`: maximum earlier decisions named per kind in cap reasons before summarizing
     the count.
   - `MAX_READ = 400`: maximum decisions returned by `GET /api/workflow-runs/{decision_id}`;
     additional rows set `truncated: true`.

## What it costs

- **Unlinked decisions:** no extra session, no extra round trip and no extra statement under the
  chain's lock. All 13 existing scenarios in `tests/baselines/round_trips.json` are unchanged.
- **Linked decisions:** one additional snapshot read session (+5 round trips: pool check,
  `BEGIN`, two indexed column queries, `COMMIT`), zero additional exclusive sessions and zero
  additional statements under the chain's lock when the outcome is unchanged (held by
  `tests/test_round_trips.py`). When the workflow run cap lowers `AUTO` to `HUMAN_REVIEW`,
  holding outputs and actions adds the usual review-queue writes.

## Consequences

- **Mark 3 (`mendari-engine/3`) and fenced upgrades (ADR-0028).** Migrating adds the four
  nullable columns and partial index and advances the write fence trigger. Older releases (0.1.2,
  0.2.0, 0.2.1 and 0.2.2) are refused at open and fenced if running. Going back from 0.3.0
  requires restoring a pre-upgrade backup.
- **`MAX_RUN` concurrency and `truncated` reads.** `MAX_RUN` (200) is checked in the snapshot
  read before the chain's exclusive lock so the lock is never held across provider calls. Up to N
  concurrent calls joining a run at 199 decisions can therefore record `199 + N` decisions in that
  run; `GET /api/workflow-runs/{decision_id}` bounds its read at `MAX_READ` (400) and reports
  `truncated: true` if more exist.
- **Pre-0.3.0 shadow decisions read as live.** Shadow decisions recorded before 0.3.0 have
  `held_from IS NULL` and cannot be distinguished from live decisions when shadow mode did not
  change their outcome, so they read as live under mark 3.
- **A shadow pilot's automation hold is not shadow mode.** Under a pilot hold, every decision is
  recorded as a live `HUMAN_REVIEW` (`held_from IS NULL`), so each later linked step waits behind
  the step before it. Trialling a multi-step workflow end to end requires shadow mode
  (`?shadow=true` / `X-Mendari-Shadow: 1`); pilots that understand workflow runs belong to wave
  W3.
- **Scoped credentials read workflow runs through FHIR.** Because ADR-0004 keeps `/api/` reads
  closed to scoped API keys and SMART Backend Services tokens, those credentials use
  `GET /fhir/Task?group-identifier=<workflow_run_id>` rather than
  `GET /api/workflow-runs/{decision_id}`.
- **Organization scoping even without sign-in.** When no organization is set on the caller (open
  mode, `mendari mcp`), linking still scopes `after` lookups to the organization the decision will
  be recorded for (`tenancy.current() or tenancy.DEFAULT_ORG`), so decisions recorded in another
  organization can never be linked or probed.

## Alternatives considered

- **Approach B (a workflow file composing separate 0.4 agents) and Approach C (unconstrained links
  across any agent with no manifest workflows).** Approach B forces shipping N separate agents
  plus a workflow file whose versions drift apart and fragments one product across the Hub;
  Approach C provides no way to declare or check step order. Wave W1 implements links within one
  agent as the first slice of Approach A (decision points and declared workflows follow in wave
  W2), leaving cross-agent links for later.
- **A caller-supplied id as the workflow run's id.** Rejected because callers commonly pass a
  medical record number, encounter number or other patient identifier, which would write PHI into
  keys, URLs and audit trails. Mendari names every workflow run with its own first decision's UUID.
- **Calling it a "case".** Rejected because Mendari already uses "case" throughout the codebase,
  datasets, evaluation ledgers, agent kit and documentation to mean one input to decide. Using
  "workflow run" everywhere (and never unqualified "run", which collides with ADR-0024's repeated
  runs and scheduled job runs) keeps the vocabulary unambiguous.
- **Ordering a workflow run by `created_at` alone.** Rejected because `created_at` reflects each
  serving instance's wall clock, which can skew across instances or tie within the same instant.
  Topological order over `after` links with `(created_at, id)` tie-breaking ensures a step never
  precedes one it follows.
