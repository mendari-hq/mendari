# Using the API

Mendari's REST and FHIR API by example: a quickstart in three calls, FHIR in and out, CDS
Hooks, and authentication. A running server shows the same examples on its own landing page,
`/docs`, with its address filled in and a table of what every call needs; its full reference,
with "Try it out", is `/docs/reference`.

Every example below is one of the scripts in `src/mendari/dashboard/snippets/`, included here as
it is. CI runs them against a local server, once in open mode and once with a `service` key
(`scripts/check_doc_snippets.py`), so they work as written. They need `curl` and `jq`, and
every body is synthetic.

## Before you start

In a clone, `uv sync` installs Mendari, and the server with it (without uv: `pip install .`; no
extra is needed). The server serves the bundled demo agent (`mendari/portal-message-agent`); to
serve your own too, set `MENDARI_AGENTS_PATH` to their folders (`:`-separated, searched
first). `MENDARI_AGENTS` (comma-separated ids) then narrows what is served to those agents, which
must be on the path.

Start a server, and in another terminal name it and, with sign-in on, your API key:

<!-- check: skip long-running: starts a server; check_doc_snippets.py starts the same app in CI -->
```bash
uv run mendari serve                      # http://localhost:8000
```

<!-- check: skip settings: sets the two variables check_doc_snippets.py sets for each pass -->
```bash
export MENDARI=http://localhost:8000      # the server
export MENDARI_KEY=                       # with sign-in on: an API key (ohk_…); open mode ignores it
```

Each script runs as a whole (`bash quickstart.sh`), or step by step: copy the lines under each
`# step:` comment.

## Quickstart in three calls

List the agents, ask the demo agent for a decision on a synthetic patient message (one of its
behaviour tests), and read the decision's audit record:

<!-- check: include quickstart.sh -->
```bash
--8<-- "quickstart.sh"
```

Every decision ends as `AUTO` (safe to act on), `HUMAN_REVIEW` (a person decides, with the agent's
recommendation), `ABSTAIN` (not confident enough to say) or `BLOCK` (the input or a safety rule
stops it). Check `outcome`, not only the status code: an input that fails the agent's schema is a
recorded decision with `outcome: BLOCK`.

## Workflow runs

Link related decisions of the same agent into one **workflow run**
([ADR-0030](../decisions/ADR-0030-a-workflow-run-links-decisions.md)) by passing
`?after=<decision_id>` (repeatable) or header `X-Mendari-After: <id>, ...` (at most 16 ids) on
`POST /api/agents/{namespace}/{name}/decide`, `POST /api/agents/{namespace}/{name}/fhir/decide` or
`POST /fhir/$decide`. The first decision starts the workflow run under its own decision id, and
each later decision joins that run:

<!-- check: include workflow-runs.sh -->
```bash
--8<-- "workflow-runs.sh"
```

Whenever a decision the new one follows through `after` (the transitive closure: those it names,
those they name, and so on) waits for a person, was blocked, or was made by another version of the
agent, the workflow run cap lowers `AUTO` to `HUMAN_REVIEW` (nothing lifts it). A decision of the
same workflow run that it does not follow caps nothing. A decision joining an unknown,
other-organization or other-agent id is `404`; mixing two workflow runs or mixing live and shadow
decisions is `409`; an empty, malformed or over-limit `after`, a workflow run already at 200
decisions, an invalid shadow value, or sending `after` or shadow mode to `/cds-services/{id}` or
`/api/smart/decide` is `422` — all before any provider runs.

- **How a caller waits.** Read the earlier decision (`GET /api/audit/{id}`) or its FHIR `Task`
  (`GET /fhir/Task/{id}`) until it settles (`outcome: "AUTO"`, or `review_status: "resolved"`; on
  a FHIR `Task`, `status: "completed"` with `businessStatus` not `BLOCK` — a policy `BLOCK` also
  carries `status: "completed"` and never settles), then decide the next step with `after`.
- **Deciding too early, and trying again.** If you decide a later step while an earlier step still
  waits for a person, that later decision is lowered to `HUMAN_REVIEW` and waits for its own
  review: resolving the earlier step does not retroactively change a decision already recorded.
  Once the earlier step settles, decide the later step again with the same `after` id — the new
  decision is judged on its own merits, and the workflow run records both.
- **Which credential reads what.** `GET /api/workflow-runs/{decision_id}` accepts the id of any
  decision in the run, returns ids and states only (never inputs or written text), and needs the
  `read` permission: a signed-in person, or an unscoped `viewer` or `service` API key (such as the
  `rest` preset). Scoped API keys and SMART Backend Services tokens (such as the `fhir` or
  `fhir-reader` presets) receive `403` on `/api/workflow-runs/{decision_id}` (ADR-0004) and read
  workflow runs through FHIR instead.
- **FHIR search takes the workflow run's id.** Every served FHIR `Task` carries `groupIdentifier`
  (`https://mendari.co/fhir/NamingSystem/workflow-run-id`) set to the workflow run's id (the
  decision's own id when it started the run). Search the whole run with
  `GET /fhir/Task?group-identifier=<workflow_run_id>` (or `<system>|<workflow_run_id>`), passing
  the workflow run's id rather than a later step's id.
- **Shadow mode vs. a shadow pilot's hold.** A shadow pilot's automation hold records every step as
  a live `HUMAN_REVIEW`, so each later linked step waits behind the step before it. To trial a
  whole multi-step workflow without a person, pass `?shadow=true` (or `X-Mendari-Shadow: 1`) on
  every step: each shadow decision records `shadow.held_from`, live and shadow decisions never mix
  (`409`), and an earlier step held from `AUTO` by shadow mode alone counts as settled inside that
  shadow workflow run.

## FHIR in, FHIR out

The FHIR base is `/fhir`, and `GET /fhir/metadata` is its CapabilityStatement. `POST
/fhir/$decide` takes `Parameters` (`agent`, and `data` as a Bundle) and returns the decision as a
FHIR Bundle, a `GuidanceResponse` first: act on its `outcome`, not its `status`. Decisions are read
and searched as `Task`, and their audit trail as `AuditEvent` and `Provenance`, your
organization's only. Mendari is a decision engine, not a FHIR data server: it stores and serves no
clinical resources.

<!-- check: include fhir.sh -->
```bash
--8<-- "fhir.sh"
```

**CDS Hooks.** `GET /cds-services` lists the services, one per agent that declares a hook, and
`POST /cds-services/{id}` decides on a hook's context and prefetch, answering with cards. An
EHR calls them with a Mendari key (the `cds-hooks` preset), or, once registered, with its own
signed token: [Connecting an EHR](connecting-an-ehr.md).

A prefetch key you leave out, or send empty (`{}`, `[]`, `""`), is read from your `fhirServer`,
if the deployment allows it; with no `fhirServer` the request is a `412`. A null value means you
have no data, and it is not read. Every value you send goes through the structural R4 check: a
structure error is a `400`. A hook always answers: when a key cannot be read (a failed read, an
OperationOutcome, a value that is not a resource, a search you send with a `next` link, a
resource or search page that is not R4 JSON), or a note is only a link or does not decode, the decision is `ABSTAIN` with reasons such
as `could not read labs: timeout`, it is recorded, and its card is an `info` card that says so.
Reasons never repeat a URL, a query or what a server answered. A request fault (the wrong hook, a
malformed field, a required resource you sent something else for) is still a `4xx`. An agent
may also read what a link in the record points to (a note's Binary, a Coverage's payer, a
MedicationRequest's drug) from your `fhirServer`, at most 50 notes and 50 followed references a
decision and 100 reads a request; a link it does not read is a reason too, and `fhir/decide` and
`$decide` never read one, nor a search's next page: sent a search Bundle with a `next` link, they
answer `ABSTAIN` with `could not read record: not_fetched` (or the agent's prefetch key), so send
every entry ([linked data](connecting-an-ehr.md#linked-data)). An agent reads a note as text only when it
is text/plain or text/html: an RTF, PDF or CDA note abstains with `could not read <field>:
unsupported_type`.
A decision that read a value through the deployment's site code map is never automated: its
reasons say `site code translated (<code set>): a person decides`
([site codes](connecting-an-ehr.md#site-codes)).

**Cards and feedback.** A card's `uuid` is its decision's id. Its one suggestion has a `uuid` of
its own, and the card says `selectionBehavior: at-most-one` and offers three `overrideReasons`
(`https://mendari.co/fhir/CodeSystem/card-override-reasons`: not relevant, already addressed,
clinical judgement, each with its display). The summary uses the agent's display names, and the
detail says the agent's status, the notice and one plain sentence for the outcome. When the
deployment sets `MENDARI_PUBLIC_URL`, the reasons are behind the card's link to the decision in
the audit trail (which needs a Mendari sign-in), `source.url` is the agent's card, and, when SMART
is on and your `fhirServer` is registered for launches in your organization, a `smart` link
opens the agent. Without it, the reasons are in the detail, but for the confidence thresholds',
whose figures carry no interval.

`POST /cds-services/{id}/feedback` takes CDS Hooks 2.0 feedback, 1 to 50 cards: each `accepted`
with the suggestion taken (`acceptedSuggestions`), or `overridden` with one of the card's
reasons or none, and its `outcomeTimestamp`. Each is chained on the decision as `card.feedback`,
with codes and ids only: `userComment` is never kept. It is all or nothing. A suggestion or a
reason the card did not offer is a `422`, and so is a field CDS Hooks 2.0 does not define or an
`outcomeTimestamp` with no time in UTC. `extension`, which CDS Hooks 2.0 reserves for
implementations, is accepted on any object and never kept. A card that is not a decision of that
service in your organization, or, with sign-in on, not one your own credential asked for, is one
`404` for all of them. It needs the decide scope and counts against the decide rate limit, not
the daily cap.

Retry a delivery with the same card, outcome, instant and codes to recover the
accepted count without recording that observation twice. Conflicting codes
for one observation refuse the whole batch with `409`. For an exact request
retry, pass `Idempotency-Key` or call `client.card_feedback(service_id, items, key=key)`.
Keep the entire body unchanged and supply a fresh CDS token on each delivery.
See [card feedback](connecting-an-ehr.md#card-feedback) for the retry rules.

<!-- check: skip placeholder: the card's uuid is one a hook gave your EHR -->
```bash
curl -s -X POST "$MENDARI/cds-services/mendari.portal-message-agent/feedback" \
  -H "authorization: Bearer $MENDARI_KEY" -H 'content-type: application/json' \
  -d '{"feedback": [{"card": "<card uuid>", "outcome": "overridden",
       "overrideReason": {"reason": {"system": "https://mendari.co/fhir/CodeSystem/card-override-reasons",
                                     "code": "already-addressed"}},
       "outcomeTimestamp": "2026-10-18T12:00:00-04:00"}]}'
# {"recorded": 1}
```

List the services and call the demo agent's hook, with a synthetic patient and message as prefetch.
With sign-in off, the CDS services answer on this machine only (`127.0.0.1`, `localhost`): from
anywhere else they are a `403`, whatever the request carries.

<!-- check: include cds.sh -->
```bash
--8<-- "cds.sh"
```

**What a decision read.** Every decision made from FHIR (CDS Hooks, `fhir/decide`, `$decide`, the
SMART launch) carries `data_coverage` in its record, which `GET /api/audit/{id}` returns: for
each mapped field and list, the paths it looked for, the code systems the agent declares, the
agent's own codes, and what it found, as counts, with what could not be read counted by reason.
It holds no value, id or text. The answers of `fhir/decide` and the SMART launch's decide hold it
too. A CDS Hooks card and `$decide`'s GuidanceResponse do not: they give the decision id (the
card's `uuid` and `extension.mendari.decision_id`, the GuidanceResponse `identifier`). In the
dashboard, a FHIR decision's record shows it as "What it read": counts by field and by reason.
A decision on JSON input carries `null`. Beside it, `site_codes` is the `version` and `sha256` of
the site code map the decision read its record with (`MENDARI_SITE_CODES`, its organization's),
or `null` without one ([Connecting an EHR](connecting-an-ehr.md#site-codes)).

**SMART on FHIR.** When a deployment sets `MENDARI_SMART_CLIENT_ID`, an EHR launches Mendari at
`/smart/launch`, and the dashboard opens on that patient's work. A lost response can be
[recovered during that launch](#retrying-a-smart-decision).

### Retrying a CDS hook

Send one random UUID in `Idempotency-Key` for a logical call to
`POST /cds-services/{id}`. Retry with the same service, query and whole JSON body,
including prefetch and any FHIR access token. A different request under that key
returns `422`. A registered CDS client signs **each attempt** with a fresh JWT
and single-use `jti` for the same audience. These assertions travel in the
Authorization header. The original key and body stay the same.

Without a header, a valid `hookInstance` UUID identifies a call by the same caller
to the same service. A retry can refresh `prefetch` and `fhirAuthorization`.
The hook, instance, context and draft orders in order must match. Reusing an
instance for a different context runs a new unkeyed call and leaves the first
reservation intact. Missing or invalid instances give no retry protection.
A different FHIR base cannot inherit an earlier answer.

- A completed retry returns `200`, `Idempotent-Replayed: true` and the original
  ordered `cards` list. The list can be empty. A decision can be recorded even
  when the agent suppresses its card. Without the original renderer or a
  verifiable target, the card warns and offers no Task. Check each card before
  acting. Deduplicate Task creation in the EHR by decision identifier.
- An interrupted order hook can return `200` with a warning naming the remaining
  orders. Resend the same call to complete them. Only outstanding decisions are
  charged on resume. Completed retries make no EHR reads or new decisions.
  A retry based on the instance alone still needs an admission slot and request
  rate unit. A crash can repeat an upstream attempt under the same upstream key.
- Wait for `Retry-After` on an in-progress `409`. Without it, reconcile the
  original decisions before starting another call. The selected service,
  configuration or previously attempted input may have changed. A `410` means
  the original result is erased or unverifiable. Never drop the key to bypass
  a refusal, including a `400` from a server without hook retry support.

Both keys last up to 24 hours from reservation within one organization and
principal. Expiry, changing identity or rotating the input hash key can start
fresh work. Open mode shares one identity, so keep both identifiers private.
Use `client.cds_invoke(service_id, request, key=key)` with a service credential.
For a registered CDS client, use a client without another credential and supply
`assertion=sign_hook`, a callable that signs a fresh JWT for each attempt.

### Retrying a FHIR decision

Use one random UUID in `Idempotency-Key` per decision. On a lost answer, send the same key,
organization, principal, route, input, workflow links and shadow setting. Keep the same
`version` and `focus` when using Parameters. An unkeyed send can create a second decision.
A key expires one day after reservation. Changing the caller or organization or rotating
the input hash key can start new work. In open mode all callers share one identity, so keep
the key private.

| Python call | HTTP request | What a committed retry returns |
| --- | --- | --- |
| `client.decide_fhir(agent_id, data, key=key)` | `POST /api/agents/{namespace}/{name}/fhir/decide` | JSON with the original `decision`, proposed `task`, notice and pending or full receipt. Check `replay.unavailable` for omitted fields. |
| `client.fhir_decide(agent_id, bundle, version=version, focus=focus, key=key)` | `POST /fhir/$decide` | A FHIR R4 collection Bundle with the original proposal and creation Provenance. Informational `OperationOutcome` issues identify unavailable fields. The Bundle has no body receipt. |

Both calls accept `after=[...]` and `shadow=True`. The JSON call accepts `wait=1` through
`wait=5` and `salt=` with 32 random bytes encoded as unpadded base64url. Keep that salt
unchanged on retries. A replay returns no salt, drafts or release tokens. Its receipt
commits to the nested decision. If the first answer was lost and `replay.complete` is true,
use `client.check_answer(answer, receipt=full, salt=original_bytes)` with the full receipt
and the original 32 bytes you encoded. Both calls set `Answer.replayed` from
`Idempotent-Replayed: true`.

A live reservation returns `409` with `Retry-After`. The same key with a different request
returns `422`. A `410` means the original content was erased or its reference cannot be
verified. A `409` without a retry time requires reconciliation. This includes changed
configuration during recovery. If the original Task cannot be reconstructed safely,
the JSON response omits it and the operation returns a terminal `409` OperationOutcome
naming the committed decision. Older servers can refuse these keys with `400`. Never
fall back to resending the write without its key.

The proposed Task differs from the current review state at `GET /fhir/Task/{id}`. When
sending a Task to another FHIR server, use conditional create by its decision identifier
or reconcile an uncertain write there. The engine key covers only the decision.

### Retrying a SMART decision

Send `POST /api/smart/decide` with a JSON object such as
`{"agent_id":"mendari/portal-message-agent","focus":"Communication/synthetic-1"}`.
Use the engine's SMART session cookie and send `X-Mendari-Launch` with the `launch_id`
from `GET /api/smart/session`. The dashboard pins each window to its launch and makes a
new key for each press of **Decide**. It reuses that key if the reply is lost.

A trusted process that already owns a launch can use the Python client. Keep the cookie
in that process. The browser's cookie is HttpOnly. Never send an EHR access token here.

<!-- check: skip placeholder: cookie and launch_id come from an active SMART launch in your EHR -->
```python
from mendari.client import Client, new_key

key = new_key()  # keep for this one decision
with Client(engine_url) as client:
    answer = client.smart_decide(
        agent_id, focus, launch_cookie=cookie, launch_id=launch_id, key=key,
    )
decision_id = answer.body["decision"]["id"]
task = answer.body.get("task")
```

Pass the one launch cookie as `name=value`. Use HTTPS except on loopback, with no
bearer token or Mendari sign-in cookie. Only the decision request carries the launch
credential. For the optional `salt` and `wait` arguments, use the same rules as for
[JSON FHIR decisions](#retrying-a-fhir-decision). SMART accepts no workflow links
or shadow mode.

- Resend the same key, body and pin only while the original launch can still decide.
  The key lasts up to one day from reservation. Expiry, a change of organization or
  principal, or rotation of the input hash key can start new work. Older servers may
  refuse the key with `400`. Never resend without it.
- A committed retry returns `200` and `Idempotent-Replayed: true` with the original
  nested `decision`, notice, and pending or full receipt without a salt. It makes no
  EHR or provider call. Check `replay.unavailable` (Python's `answer.unavailable`).
  If the original mapping or target cannot be proven, the response omits `task`.
  A proposal gives no new permission to act.
- Retry a `409`, `429` or `503` only with `Retry-After`. A takeover of unfinished work
  may read the EHR again. Changed mapped input or configuration requires reconciliation
  (`409` without a retry time). A stale window pin also gives a terminal `409`. Even
  without a pin, a different launch or focus under the same caller's key gives `422`.
- Stop on `401` (launch ended), `403` (permission or patient check failed), or `410`
  (content gone or unverifiable). A decision may already have committed. Ask an
  authorized reader to [check the trail](../operations/incident-runbook.md#a-fhir-decision-or-task-lost-its-response)
  before making a new decision. A new launch cannot recover the prior launch's answer.

## Authentication

**Open mode** (the default, without `MENDARI_OIDC_ISSUER` and `MENDARI_OIDC_CLIENT_ID`): anyone
who can reach the server can call every operation, and the `Authorization` header is ignored,
but for a JWT on `/cds-services`: that is a CDS client's token, verified as with sign-in on, and
refused unless an EHR is registered for it.

**With sign-in on:**

- People sign in at `/auth/login` with their organization's identity provider; the dashboard and
  the API reference use that session. A script that reads with a person's session cookie sends
  `X-Mendari-Request: 1` too, as Mendari's own pages do: a read with the cookie and neither
  `Sec-Fetch-Site` nor `Origin` is otherwise refused, as another site's link in an older
  browser would be.
- Machines send `Authorization: Bearer ohk_…`, an API key a signed-in administrator creates with
  `POST /api/auth/keys` and rotates with `POST /api/auth/keys/{id}/rotate` (the old key works
  for an overlap, 24 hours unless asked). A key has one role, `viewer` or `service`, expires (90
  days unless asked, 365 at most), and may carry scopes that narrow it: SMART v2 reads such as `system/Task.rs`, and
  `https://mendari.co/fhir/scope/decide` or `https://mendari.co/fhir/scope/outcome`. The decide
  scope also lists the agents it may decide with (`GET /api/agents`, `GET /cds-services`); no
  scope reaches Mendari's other reads under `/api`. For each documented integration path there
  is a preset (`"preset": "fhir"`, `"cds-hooks"`, …) with the role and scope it needs:
  [the list](../deploying-with-phi.md#2-sign-in-and-roles). The dashboard's Access view (API
  keys) makes keys from these presets, shows each once, and rotates and revokes them.
- An EHR registered in `MENDARI_CDS_CLIENTS` calls the CDS Hooks services with its own signed
  token (RS384 or ES384, `aud` the URL it calls, a `jti` used once), as the principal
  `cds:<id>`, which reaches nothing else: [Connecting an EHR](connecting-an-ehr.md).
- With SMART Backend Services on, a registered client exchanges a signed assertion (RS384 or
  ES384, never a client secret) for a five-minute access token, `Bearer mat_…`. A client keeps
  its id when its public keys change (`POST /api/auth/clients/{id}/keys`, or the Access view's
  Clients tab): its tokens stop at once.
- Where the agent registry is served under the engine (`MENDARI_REGISTRY=on`, off by default),
  an administrator claims a namespace and mints publisher tokens with
  `POST /api/registry/namespaces` and `POST /api/registry/tokens` (people only, like API keys).
  A publisher token (`Bearer ohr_…`) publishes to its own namespace at `/registry/v1/...` and
  is a credential nowhere else; an API key or a session cookie is never one there:
  [Running a registry](../operations/registry.md#under-the-engine). The registry's
  reviewers (members of its one review organization who hold `registry_reviewer`; people
  only) read the queue of pending claims and decide them, and review, recall and delete
  versions, under `/api/registry/review`:
  [Registry reviewers](../operations/registry.md#registry-reviewers).
- A credential never goes in a URL or a form. Refusals are a `401` or `403` with
  `WWW-Authenticate`, except a signed-in person's who has not yet acknowledged the notice
  (`GET /api/notice`): a `403` with `Mendari-Notice-Required` on routes that take data in.

<!-- check: include auth.sh -->
```bash
--8<-- "auth.sh"
```

An organization's administrators read the chained events of what it owns (its keys, clients,
people, automation approvals and holds, evaluation reports) at `GET /api/audit/administrative`,
oldest first, or newest first with `order=desc`, and paged (`next` is the following page's
`after`, in the same order; `kind`, `subject` such as `key:<id>`, and `since` / `until` as
instants with their offset narrow it), and export them as
FHIR AuditEvents of ids and codes at `GET /api/audit/administrative/export/fhir`. A decision's
own trail is `GET /api/audit/{id}`. A record shown or exported can leave out what only the store
reads (the facts of an [offline replay](../spec/replay.md#member-format)), and then does not hash
to the `record_sha256` of its `decision.created` event: `mendari audit verify` checks the stored
bytes.

What each call needs (public, `read`, `decide`, an administrator, …) comes from the server's route
rules; a running server's `/docs` lists every call with it. Setting up sign-in, roles and keys is
in [Deploying with real patient data](../deploying-with-phi.md).

## When to try again

A `503` with a `Retry-After` (seconds, between 1 and 3) is a deployment that could not take your
request now: its database was too busy, it runs as much work that calls a model as it may at
once, it made a decision it could not record, it could not look up the name of an address you
set, or, while it evaluated an agent or checked a connection, it was told to stop, its
connections to the services it calls, or its lookups of their names, were all in use, or its
host refused what a connection needs ([Every wait is
bounded](../decisions/ADR-0029-every-wait-is-bounded.md)). It kept nothing of the request that
sending it again would do twice (below), a decision's included (one it made and could not record
has no effect: act on none of it), so **send it again after those seconds**, a few times.
Mendari's own callers do: the console, the Hub's pages, the command line's commands against a
registry or an engine, the sandbox's worker and scripts, and the one-machine install's daily
jobs, three tries in all (the jobs, five). A request they send with an `Idempotency-Key` (below)
they send again until its deadline instead.

Do not send again:

- **a `503` without a `Retry-After`**: it is not about load (a provider this deployment has not
  set up, an instance whose database it may not write to, an evaluation cut short by this
  deployment's own egress proxy, keys or model provider's credit, or by a connection's token its
  keys cannot open: `EvaluationCut`, whose `detail` says who sets what), or the request changed
  something before the database became busy (`PartlyDone`), and sent again it could do twice
  what it did, or an evaluation job's slice ended early having paid for calls it could not keep
  (below), and advanced again the job pays for them again: look at what it was to change first.
  Its `detail` says which. A `503` with a `Retry-After` is never one of these: the server
  records what each request commits, and answers so only a request that kept nothing but what
  sending it again repeats harmlessly, and that spent nothing sending it again would spend
  twice. That is what it spends (a rate limit's bucket, a daily budget or quota, the usage
  ledger, a token's day of use), what it records once (this server's record of an agent it
  serves, a key's pin, the database's protection marks), a read of an input, recorded as the
  read it is, an evaluation job's step (sent again, the job takes up its next one, and pays for
  no call it paid for before), a scheduled job's progress and an alert's delivery;
- **another refusal**: a `429` says when its limit has room again (`Retry-After`, up to the
  day's end for a daily cap, a quota or a budget: an evaluation one of those cut short is a
  `429` too, `EvaluationCut`, whose `detail` says what to raise), and a `4xx` will be refused
  the same way. An evaluation waits this deployment's model provider's rate limit out by
  itself. Where it could not (about two minutes of waiting in all on the evaluation route, or a
  limit counted by the hour or the day), the `429` normally carries the provider's own time.
  A [keyed evaluation](#retrying-an-evaluation) can instead warn of repeat charges.
  Sending it again restarts the evaluation and can repeat charges. Its `detail` says how
  many calls the account answered. Ask for fewer cases (`limit`) or run it as a job. An
  evaluation job's `advance` says when to advance it again where the provider turned away a
  case's first call: nothing was paid for that case, the job keeps what it decided, and
  `retry_after` in the body is the seconds to wait (`detail` says it in words). Where the slice
  kept cases that is a `200` with the job's progress; where it kept none, `429` `JobWaiting`,
  with a `Retry-After` too. Advance it sooner and the job's next call is turned away again,
  unbilled. `429` `JobCaseUnfinished` has no `Retry-After` and sets `"paid_again": true`: the
  job dropped a case it had paid calls for, and advancing it pays for them again, so do it only
  when you mean to. Once any slice drops a case with paid calls (or a save cannot complete after
  paid calls), the job remembers that refusal and refuses every later `advance` without
  `{"pay_again": true}` — including a held caller's own follow-up, a second window, a reload, or
  a resend — with the exact same status, error code, `detail`, `"paid_again": true`, and no
  `Retry-After`, deciding nothing until an advance explicitly sends `{"pay_again": true}` (empty
  body or `{}` means `pay_again: false`; unknown fields or non-boolean values are refused `422`).
  Where
  another call holds the job's slice (the same job advanced from two places, or an advance
  whose answer never came while its slice still runs), `advance` does nothing and says so
  beside the job's progress, a `200` with `held: true`, `held_s`, `retry_after` and `detail`.
  `held_s` is how long that call's claim still runs, in whole seconds rounded up: a slice is
  one request, and its claim covers the slice's whole time and is never renewed, so the slice
  is free by then at the latest (290 s (`SLICE_REQUEST_S`) at the most). The wait is 15 s: the
  time the agent store's rate limit takes to give one write back at its default (240 an hour,
  60 at once), so a caller that waits what it is told has one write of its allowance in use at
  any moment, the advance it just sent, however long the slice is held. A deployment that
  admits fewer writes an hour answers its own interval, and none answers less than 15 s.
  Advanced again at once, the answer is the same, and sixty such advances spend the whole
  allowance. Two answers more leave the job as it was and say so beside its progress: a call
  whose own slice lost the job to another call (it ran past its claim, on a machine too loaded
  to run it) answers `lost`, the cases it decided and could not keep, whose calls are counted
  and paid for again as the job goes on, with `held` as above while that call holds it; and a
  call whose slice had not the time for one case (what it read first took the time a case may
  need, or its time ran out while its next case waited for the database, before any call of
  that case was made) starts none, gives the slice back, and answers `short_s` (what a case may
  take), `retry_after` and `detail`. A slice ended early keeps every case it decided whole and
  drops only the one it was deciding, whatever ended it: this deployment's model account's rate
  limit (above), its own time, its database busy past its own bound, a stop, connections all in
  use, its host short of resources, a daily count, its egress, its own account. Where that case
  had calls paid for, or the slice's save could not keep the cases it paid for, the refusal
  (`EvaluationCut`, `EvaluationUnrecorded`, or `JobCaseUnfinished`: a `503` where the slice's
  own time ran out part-way through a case) carries no `Retry-After` and sets
  `"paid_again": true`, and advancing again requires `{"pay_again": true}` and pays for those
  calls again: its `detail` says so. One that paid for nothing it cannot keep keeps
  its `Retry-After` where its cause has one, and sent again pays for nothing twice;
- **A lost response can leave completed work.** For a keyed operation,
  send the same request again with the original `Idempotency-Key` header (1 to 255
  printable ASCII characters, kept for a day). A completed keyed request returns
  its original result with `Idempotent-Replayed: true`. JSON uses a `replay` object
  for omissions. [CDS Hooks](#retrying-a-cds-hook) keeps its cards envelope.
  The [FHIR operation](#retrying-a-fhir-decision) uses an
  OperationOutcome. A request still under way returns `409` with
  `Retry-After`; the same key with another request is a `422`. Without a key, a decision sent
  again can be a second decision. For [operations without keyed replay](#operations-without-keyed-replay),
  check the result before trying again.

The answer is in the route's own shape: Mendari's JSON (`{"error": "StoreBusy", ...}`) on
`/api` and CDS Hooks, an OperationOutcome on FHIR routes (`transient`; `no-store` from an
instance that may not write its database, a `503` with no `Retry-After`; `processing` for a
request that changed something before it stopped, `PartlyDone`), OAuth's
`temporarily_unavailable` at the token endpoint. A CDS client's page on its registered origin
may read `Retry-After` and `Idempotent-Replayed`.

### Operations without keyed replay

The 68 keyed operations use the request key to recover a result. The
following operations have different rules. Supplying `Idempotency-Key`
does not give them the same guarantee. A **natural** operation uses its
own identifier, schedule or progress. An **excluded** operation runs
according to its own read, probe or session rules. On a standalone registry,
drop the `/registry` prefix from the paths below.

| Policy | Operation | What to do after a lost response |
|---|---|---|
| Natural | `PUT /registry/v1/agents/{namespace}/{name}/{version}` | Check the published version and archive digest. An existing version can give a conflict even for the same archive. |
| Natural | `POST /registry/v1/namespaces/{namespace}/keys` | Check the registered key ID for that namespace. |
| Natural | `POST /registry/v1/agents/{namespace}/{name}/{version}/evaluations`, `POST /registry/v1/agents/{namespace}/{name}/{version}/reports`, `POST /registry/v1/agents/{namespace}/{name}/{version}/yank` | Inspect the signed record or current version state. A consumed nonce can cause a conflict. |
| Natural | `POST /registry/v1/tickets`, `POST /registry/v1/tickets/{ticket_id}/withdraw` | Check the site's tickets before acting again. The submission value is shown only once. |
| Natural | `GET /api/agents/{namespace}/{name}`, `GET /fhir/metadata` | Read again for current information. First sight records the deployment digest or capability version. |
| Natural | `POST /api/internal/backup`, `GET /api/internal/checkpoint` | Check the reported backup status or that day's checkpoint. |
| Natural | `GET /api/internal/retention`, `GET /api/internal/monitor`, `GET /api/internal/log` | Check job progress. A later turn can process more work or retry a delivery. |
| Natural | `POST /api/internal/log/export` | Resume from the last verified head. The next export can extend further. |
| Excluded | `POST /fhir/AuditEvent/_search`, `POST /fhir/CodeSystem/_search`, `POST /fhir/Provenance/_search`, `POST /fhir/Task/_search` | Run a new search for current results. |
| Excluded | `GET /api/audit/{decision_id}`, `GET /api/review`, `GET /api/feedback`, `GET /api/agents/{namespace}/{name}/feedback/export`, `GET /api/store/comparisons`, `GET /api/store/versions/{digest}/proposed-tests` | Each read can produce another input access record. Request current data only when needed. |
| Excluded | `POST /api/connections/{namespace}/{name}/check`, `POST /api/system/audit/verify`, `POST /api/system/ehr-check` | Check the last available result first. Sending again performs a new check. |
| Excluded | `POST /api/system/alerts/test` | Confirm delivery with the recipient. Repeating the test can send a second alert. |
| Excluded | `POST /api/auth/organization`, `POST /auth/logout`, `POST /api/smart/logout` | Check which session and organization are active before changing them again. |
| Excluded | `POST /auth/token`, `GET /auth/login`, `GET /auth/callback`, `GET /smart/launch`, `GET /smart/callback` | Follow the sign-in or launch protocol. Restart a failed exchange that used single-use state. |

## Retrying an evaluation

For `POST /api/agents/{namespace}/{name}/evals`, use one random UUID in
`Idempotency-Key` per measurement. In Python, use
`client.evaluate(agent_id, "test", limit=20, key=run_key)`. The client generates
a UUID if you omit `key`. Keep your own UUID if you need to retry across processes.
Without the HTTP header each submission starts a new evaluation.

After a lost answer, send the same request and key as the same caller in the same
organization. With sign-in enabled, use the administrator's existing session
cookie and active organization. The caller still needs `evaluate` permission. A committed run
returns `200`, `Idempotent-Replayed: true`, the original report and comparison,
its figures and `"replay": {"complete": true, "unavailable": {}}`. It uses no
model calls, even after a new deployment. A different request under that key
gets `422`. An unverifiable saved report gets `410`. Keys expire after one day.
Changing the deployment's input hash key also forgets them.

A keyed run has four minutes for lookup, request body, cases and waits. Its reservation
lasts up to 287 seconds including saving and recovery. A live reservation
returns `409` with `Retry-After`. The Python client's default retry deadline
for this operation is ten minutes. A `409` without `Retry-After` means the
original work could not be resumed. Check History and reconcile the earlier
calls before starting another measurement.

**An interrupted run restarts from the first case.** The server saves no partial
report. It reuses the upstream keys for the same cases and draws. Only a service
that deduplicates them can avoid repeated execution. Direct model calls can be
billed again. A `409`, `429` or `503` with `"paid_again": true` has no `Retry-After`.
The client raises `CallFailed` and the console shows the warning. Review the cost
before explicitly starting over. A crash or a lost refusal can prevent that
warning from reaching you.

## Running actions from Python: `mendari.client`

The code that runs an agent's actions can use `mendari.client`, which ships with Mendari and
holds the retry contract for you ([ADR-0037](../decisions/ADR-0037-the-retry-contract.md),
section 7). `Client(url, token=api_key)` provides `decide`, [`decide_fhir` and
`fhir_decide`](#retrying-a-fhir-decision), [`cds_invoke`](#retrying-a-cds-hook), `ask_action`, `start`, `receipt`, `outcome`, `hold`,
`lift` and `run_action`.

- A person already signed in can pass a single `session_cookie` and the current
  `organization` to `Client` instead of a machine token. Keep that cookie in the
  protected process that owns the session. Use HTTPS except on loopback. The
  organization is pinned across each attempt, and authorization still runs
  before the key is checked.
- `approve_automation` and `approve_registry_agent` return the original grant on
  a retry, even after revocation. Replaying `revoke_approval` or
  `revoke_registry_approval` returns the original 204. Neither operation can
  reinstate or revoke a later grant. Use a fresh key for a new grant.
- Use `review` for one verdict and `feedback` for one rating. A retry replays
  the original verdict, including text and action dispositions, or the original
  rating even if another has superseded it. A note under encryption or erased
  since the first answer stays unavailable. A replay never opens a sealed note
  or issues an action token. Read `replay.unavailable` before using the answer.
- Retry `client.erase(decision_id, reason="request", key=request_id)` with the
  same key to recover the original erasure time and note ids. Notes added later
  remain intact. Erasing those notes requires a new key. Check `still_in_chain`
  for plaintext kept in the immutable decision record. A key cannot remove it.
- A signed-in labeller can retry `client.grade(assignment_id, labels, key=request_id)`
  to recover the original number of items remaining. The response contains
  no grades or text. A person who leaves and rejoins the organization cannot
  replay a submission made under the old membership.
- The administrative calls `clear_connection`, `remove_membership`,
  `revoke_invitation`, `revoke_api_key` and `revoke_client` replay the original
  empty 204 response. A retry never clears a new connection or revokes
  a later membership, invitation or credential. It needs the original
  caller's current permission in the same organization.
- Use `client.set_connection(agent_id, endpoint, key=request_id)` to save a
  service address. Omitting `token` keeps the existing credential only on an
  unchanged address. Passing `token=None` removes it. Use a new key when the
  address, credential or origin permission changes. A retry needs the same
  authority as the original request. It returns the original change time and
  token status. If the revision has since changed, the response omits the old
  address and lists `connection.endpoint` in `replay.unavailable`. The
  caller can read the current settings separately. Replaying a save cannot
  transfer a token or renew a previous origin permission.
- `handle_access_request` replays a refusal or the membership originally
  granted, even after a role change or removal. `set_membership_roles` returns
  the roles assigned by that request. If a pending member has since signed in,
  the retry omits the personal fields and marks them unavailable. Read the
  current membership before relying on any present-day permission.
- To join before choosing an organization, use
  `Client(url, session_cookie=cookie, joining_only=True)`. This mode permits only
  `request_access(org, key=...)` and `accept_invitation(token, key=...)`. Each key
  belongs to the signed-in person across organization changes. Asking returns
  the same acknowledgement for every valid organization id. A retry after
  refusal or a closed request cannot create a new request. Use a new key for a
  new attempt. An invitation retry requires the same verified address and
  membership and never switches the current session. Read `/api/auth/me` to
  see the selected organization. Send a single `Idempotency-Key` header.
- Call `acknowledge_notice` only after the person reviews the current notice.
  Reuse the key when retrying that acknowledgement. A replay of an earlier
  version never acknowledges a newer notice.
- `create_api_key`, `rotate_api_key` and `create_invitation` return the secret
  or invitation link once. A retry can recover the original metadata after a
  lost reply. Check `answer.unavailable` for `key` or `link` marked
  `shown_once`. Revoke an unused credential or invitation whose original
  answer was lost before deliberately creating a replacement.
- `register_client` and `replace_client_keys` take public JWK Sets. A retry
  returns the original key summaries. It cannot invalidate tokens issued
  after that replacement. A new deployment URL is never substituted for
  the original registration's token endpoint.
- Send `client.outcome(decision_id, label, source="ehr", key=request_id)` once per
  observation. Keep the key across retries. If another observation later corrects
  the label, the first key returns the original label and recorder and leaves
  the correction in force. A correction needs a new key.

- **Keep one key per operation.** The SDK generates an `Idempotency-Key` if you omit
  `key=`. A supplied blank key raises `ValueError` before sending. To recover across
  processes, save a random UUID before calling and pass it as `key=` on every attempt.
- **Interrupted replies.** A connection cut, timeout or incomplete successful JSON
  reply triggers a retry with the same key and body, with jittered backoff.
  A valid `204` needs no body. An answer larger than 16 MiB raises `AnswerTooLarge`.
  If the retry budget runs out, the SDK can raise a transport error even after
  the server committed. Use the saved key and original request to check the result
  while the key is still valid.
- **Busy replies.** An unsettled `503`, `429` or `409` with a numeric `Retry-After`
  allows another attempt within the deadline. The default is 300 seconds,
  or 600 seconds for synchronous evaluations, version tests and job advances.
  Set `deadline_s=0` for one attempt bounded by the ordinary request timeout.
  A settled job refusal gives the wait for the next step. Only confirm another
  payment against the specific pause you reviewed.
- **Replays.** `Answer.replayed` tells you that the server returned the earlier
  result. `Answer.unavailable` lists any omitted fields and why they were withheld.
- **Release tokens.** Where the deployment signs them (`MENDARI_RELEASE_KEY`), a released
  action's answer carries `release`, a `mendari.release/1` token. The client checks it against
  the deployment's keys (`GET /.well-known/mendari-release-keys`), pinned the first time it
  reads them; a key it does not know is trusted only through an introduction signed by one it
  pins, and the set is read again for it at most once a minute. A token's age is judged on your
  process's own monotonic clock as well as on its wall clock. Once it has seen a token, a
  released answer without one is refused (`ReleaseDowngraded`). A replay never carries a token
  (`replay.unavailable` says `not_replayed`): the client then asks for the action again under a
  new key, which judges the stops as they stand and gives a fresh token. A first answer whose
  tokens could not be signed (the database busy once the decision was recorded) is not held
  back: each released action's `release` is `null`, and asking for the action again gives one.
- **Historical judgments.** On a deployment without signing, an explicit
  `ask_action(..., key=...)` may return the original release for inspection.
  A hold can have taken effect since then. Use `run_action` to act. It requires
  a fresh judgment even when signing is off. If it receives only historical
  releases, it makes up to five new asks within the original deadline, then
  refuses to call the effect. Each ask checks the holds in force at that time.
- **`run_action(decision, name, effect)`** asks for the action (the stops judged now), checks
  its token, takes an online action's start (`POST /api/actions/{id}/start`; a `contact` or an
  `order`, whose answer says `check: online`), calls your `effect(effect_key=<the action's id>)`,
  and sends the receipt (`done`, `failed`, or `unknown` when `effect` raised). It never runs an
  online action without its start, and runs nothing when the start is refused: started already,
  or a hold now in force. An offline action takes neither start nor receipt, and runs within its
  token's lifetime: deduplicate it in your own system by `effect_key`. The client calls only
  your `effect`, in your process; Mendari's server runs no action.

### Checking the engine's log

Given the log's trust entry, from your configuration and never from the engine, the client
checks what the engine signed ([ADR-0039](../decisions/ADR-0039-the-log.md), point 6;
`docs/spec/log.md`, section 10.3):

<!-- check: skip placeholder: the log's name, its key and the export's address are your deployment's -->
```python
from mendari import log_format
from mendari.client import Client, LogTrust, SplitView

entry = log_format.trust_entry(origin, log_format.ENGINE_LOG, 1, [key_text])  # your settings
mendari = Client(url, token=api_key, log=LogTrust(entry, export="https://backups.example.org/log/"))
head = mendari.log_head()            # the newest head, checked against the one kept
mendari.check_export()               # at least once an hour: the published export
answer = mendari.decide("acme/triage", case)
mendari.log_receipt(answer.body["id"])   # None while pending; then checked, and dropped
```

| Setting | What it is |
|---|---|
| `log=LogTrust(entry, export=...)` | The log's root trust entry (`mendari log head --entry` prints it at the site; take it from whoever runs the deployment, never from its API), and where its export is published: a folder, or an `https://` address (no other scheme) whose `checkpoint` and `log-keys.json` it reads, in that order, each no further than its cap (`too_large`). |
| `log_state=` | The file the client keeps per log: the last head it accepted, the keys' introductions, the heads no export has covered yet, a fork's evidence, and each answer's pending receipt with its commitment (never the answer). Default `~/.config/mendari/log-heads.json`, its owner's alone, shared by every client of the user: a log is kept under one trust entry, and a client configured with another for it is refused (`another_entry`) and changes nothing; give it a file of its own. |
| `log_clock=` | The client's clock in milliseconds (default: the system's). |

`SplitView` is two histories of one log, its `evidence` both notes (or both lists of keys):
keep it, it shows the signer signed both, and every check of that log refuses until a person
removes the log's state from the file. `LogCheckFailed` carries the specification's code:
`stale_export` names a head the engine served that no export covered for an hour.
`check_answer(answer, receipt=...)` checks an answer's bytes (`Answer.content`) against its
receipt's commitment. `log_receipt(id)` refuses a receipt whose leaf is not that decision's
(`event_hash`), whether or not this client kept its pending one.

`decide` and `decide_fhir` keep a pending receipt after the engine records the decision, so nothing
about the state file holds the answer back: where the receipt could not be kept, the answer is
returned all the same, with `Answer.log_failure` saying why. Act on every one:

- **The engine's doing** (`origin`: a receipt of another log; `event_hash`: of another decision;
  `malformed`: none, or not a receipt; or what a full receipt's check says): unless a pending
  receipt of the decision is kept (its later checks use it), the refusal is kept for the
  decision, and `log_receipt` and `check_answer` for it refuse with the same code from then on,
  never pass without the pending receipt the engine should have given.
- **The client's** (`state`: the file unreadable, read-only or held by another process for ten
  seconds; `no_head`: no head of the log is kept under the entry yet, and the engine serves none;
  `another_entry`; a head the first `decide` checks that fails): nothing was kept, and the
  decision's receipt is checked later without its pending one.
- **A `SplitView`**: the log's state holds the evidence of a fork, found by another check or
  another process on the file; nothing more is kept for that log.

The first `decide` for a log the file keeps nothing of checks the log's head first
(`log_head`): nothing is kept under a trust entry before a head verifies by it, so a tool
configured with a wrong entry claims nothing in a shared file. A replay that carries the full
receipt (the decision was covered meanwhile) is checked at once against the pending receipt kept.
A replayed answer's pending receipt (no salt) never replaces the commitment the first one kept.
The file keeps the 1,000 newest pending receipts of a log: keeping one past that drops the
oldest, names it on the answer (`Answer.log_dropped`) and counts it (`LogHeads.dropped(entry)`),
and that decision's later checks refuse (`dropped`): nothing is left to check its receipt
against. Each `decide` rewrites the file whole: about 7 ms for a file of 0.5 MB with 1,000 kept.
Fetch receipts as you go (`log_receipt`), and a client that decides at volume keeps few.
Every read of the log, the engine's routes and the export, stops at its cap (`too_large`) and at
the client's `timeout_s` in all (`too_slow`). Clients that share the file never check a head
against a proof fetched for another: a step whose kept head moved meanwhile is asked again.
With no export configured, the heads that wait for one are cut to the first and the newest.

## An organization's agent store

Where the operator turns it on (`MENDARI_AGENT_STORE=on`, memberships mode), a person who holds
`agent_author` in an organization keeps that organization's own versions of agents under
`/api/store` ([the agent store](../operations/agent-store.md)). Every route acts for the
organization the person acts for. Use a signed-in session. A machine credential cannot
administer the store.

| Route | What it does |
|---|---|
| `GET /api/store/agents`, `GET /api/store/agents/{namespace}/{name}` | The organization's agents and their versions: state, validation, dataset checks |
| `GET /api/store/versions/{digest}` | One version, with its Decision Card rendered from its files |
| `GET /api/store/versions/{digest}/file?path=…` | One text file of a version (UTF-8, at most 1 MiB), for its editor |
| `POST /api/store/versions` | A signed archive (`mendari archive build`) under the body limit |
| `POST /api/store/uploads`, `PUT …/parts/{n}`, `POST …/complete` | A larger archive in parts |
| `POST /api/store/copies` | `agent` (the id of an agent served here) and `name`: a draft copy of that agent, renamed `<organization>/<name>` |
| `POST /api/store/pulls` | Add a verified registry version as a draft. Send `{"ref":"namespace/name@version"}` or omit `@version` for the newest available version. Requires a configured registry. |
| `POST /api/store/versions/{digest}/edits` | `{files: [{path, content}]}`: a new draft with those text files replaced |
| `POST /api/store/versions/{digest}/tests` | Run the version's behaviour tests. [Recover the counts](#retrying-a-versions-tests) by key. |
| `DELETE /api/store/versions/{digest}` | Withdraw a draft |
| `GET`, `POST /api/store/keys`, `DELETE /api/store/keys/{key_id}` | Authors' keys (administrators) |
| `GET`, `POST /api/store/datasets`, `GET …/{dataset_id}` | Your labelled datasets, checked as a version is |
| `POST /api/store/jobs`, `GET /api/store/jobs`, `GET …/{job_id}` | Evaluation jobs: a version (or the agent it was copied from) on a dataset |
| [`POST /api/store/jobs/{job_id}/advance`](#retrying-one-job-step) | Run one slice or finish the report. Reuse its key to recover the same step. |
| `GET /api/store/comparisons?draft=…&current=…` | Two finished jobs, paired on the same cases |
| `POST /api/store/agents/{namespace}/{name}/improvement` | The improvement dataset from reviewers' corrections (needs reading inputs too) |
| `GET /api/store/versions/{digest}/proposed-tests?dataset=…`, `POST …/proposed-tests/{dataset}/{case}` | The corrections as proposed tests; accept or dismiss one |
| `GET`, `POST /api/store/promotions`, `POST …/{promotion_id}/retire` | Promote a version to be served to your organization (`governance`, `admin`; never its author), or stop serving it |

An upload whose files read as a person's details is refused (`422`) with the detector's report:
kinds, files and lines, never the text.

An improvement dataset depends on every reviewed source in its version. If an input is
erased, purged or can no longer be verified, the entire version becomes unavailable.
Building from stale cases, deciding a proposed test and rerunning or comparing the
affected cases return `409`. A queued evaluation can end in `failed` without a report.
Previously committed reports keep their original figures. Build a new version for the
remaining eligible cases. The application blocks reuse, while previously encrypted
copies still need separate cleanup.

To evaluate reviewer corrections, set `dataset` to `{"id": "<dataset-id>"}` using the
improvement dataset's id.
The store refuses recognizable corrections and feedback exports in ordinary uploads,
agent files and named datasets, including edits and versions already stored. It takes a
dataset `mendari bulk dataset` built, which is a site's own to evaluate on in its own store; an
agent that holds one is still refused by `mendari archive build`, `mendari push` and a registry.
Each attempted case on reviewed inputs is attributed to the person running the job.
If an improvement step expires without confirmation, advancing it may repeat paid
calls. Send `{"pay_again": true}` only when you accept that cost.

The dashboard's Agent store view (LP-20j) does all of this for a person who signs in: copy,
upload, edit, test, run jobs, compare, and, for `governance` and `admin`, promote.

### Retrying a version's tests

Sign in as an author. Send one `Idempotency-Key` for each measurement to
`POST /api/store/versions/{digest}/tests`. No body is required. In Python,
call `client.test_version(digest, key=run_key)` with the person's existing
session cookie and organization. The client generates a UUID when you omit
`key`. The dashboard uses a new key each time you click **Run the tests**.
Without the HTTP header, every submission runs the tests again.

If the first response is lost, resend the same path, body and key as the same
person in the same organization. A completed retry returns `200` and
`Idempotent-Replayed: true` with the original counts. For example, an author
who could read reviewed inputs then and still can might receive

```json
{
  "digest": "sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
  "passed": 8,
  "failed": 1,
  "proposed": {"passed": 2, "failed": 0},
  "replay": {
    "complete": false,
    "unavailable": {"cases": "not_kept", "proposed.cases": "not_kept"}
  }
}
```

Otherwise `proposed` is null and only `cases` appears in `replay.unavailable`.
The first answer includes case details. A replay never reads inputs, calls a
provider or reruns a case, even if the source has since been erased or the
accepted proposals have changed. Choose a fresh key to measure again.

The four-minute work budget covers the version's own tests, probe cases,
accepted corrections and waits together. The lease allows up to 287 seconds
including publication and recovery. The Python client retries for up to ten
minutes by default. A live reservation returns `409` with `Retry-After`.
An interrupted attempt can restart from the first case only with the same
build, provider configuration, input permission and selection. It reuses the
service keys for each case and draw. Charges can recur if a provider runs
those calls again. Review usage before retrying a `paid_again` refusal or
a conflict without `Retry-After`. A changed request gets `422`, and an
unverifiable receipt gets `410`. After 24 hours or a change of input hash
key a retry can start new work. Drain older servers before relying on recovery.

### Recovering a lost draft reply

Sign in as an author and send one `Idempotency-Key` per new draft. The dashboard
does this for each submission. With `Client(url, session_cookie=cookie, organization=org)`,
pass `key=` to reuse a UUID across calls. The client keeps the same key through
automatic retries, including a connection loss while reading the response.

| Python call | What to resend |
|---|---|
| `upload_archive(archive)` | The exact signed archive bytes in one request (`application/octet-stream`). Building another archive can change the bytes. |
| `copy_agent(agent, name)` | The same served agent id and destination name. The first reservation also fixes the source version and digest. |
| `pull_agent(ref, accept_new_key=False)` | The same reference and signing-key choice. If you omitted the version, omit it again. The first selection fixes the version even if a newer one appears. |
| `edit_version(digest, files)` | The same parent digest and ordered list of `{path, content}` replacements, including repeated paths. |

A committed retry returns `201`, `Idempotent-Replayed: true` and the original
draft with `replay.complete` set to `true`. The file list contains paths, sizes
and hashes. The creation time, checks, `copied_from` and `parent_digest` remain
as first recorded, even after promotion, withdrawal or file cleanup. Read
`GET /api/store/agents` for current state. An author must still have access
under the same identity and organization.

Retry a `409`, `429` or `503` only with `Retry-After`. A changed request under
the same key returns `422`. A fresh request that passes the other checks still
gets `409` for an existing digest. If the source changed before a copy finished
(`409` without a wait) or the server cannot verify the result (`410`), check
the store before starting a new operation. Keys last 24 hours. Rotating the input
hash key ends recovery. If an older server refuses the key (`400`), check the store
before acting again. Never resend without the key to bypass that refusal.

**Registry pulls.** The server reserves the configured registry before fetching.
It binds the first selection to its exact version, archive hash, build digest and
publisher key before changing any pins for that version. An interrupted pull
can fetch that version again and must pass current verification and store checks.
A changed registry or build returns `409` without `Retry-After`. Check your
organization's store and the registry listing before starting a new pull.

A `409` with `key_changed` lists the publisher's new key and the keys your
organization has pinned. Confirm the new key independently with the publisher.
Accepting it is a new operation. Use a fresh request key and send
`accept_new_key=true` for the exact version. A recalled version returns `409`,
a missing or deleted one `404`, and failed verification `422`. If the registry
cannot be reached (`502`), check connectivity before retrying with the original
request key. Verified pins may already have advanced even if no draft was added.

After a successful pull, a replay includes the original `pulled` record.
It makes no registry call or pin change. This is historical evidence. Check
current status and recalls separately before using the agent.

### Retrying an upload in parts

Start a large archive with `client.begin_upload(size, sha256, key=start_key)`.
Save the returned `upload` id. For each zero-based part number, choose a
separate key and call `client.upload_part(upload_id, n, data, key=part_key)`.
Use the same bytes when retrying. An intentional replacement needs a new key.
The HTTP routes accept the same `Idempotency-Key` header on
`POST /api/store/uploads` and `PUT /api/store/uploads/{upload_id}/parts/{n}`.
Send each part as `application/octet-stream`.

The start receipt gives the original id, size, SHA-256 and creation time.
The part receipt gives the total bytes received at that write. Replaying an
earlier part leaves later replacements alone. A receipt can outlive the
temporary upload. Replaying it never recreates an upload or restores bytes.
Check the original completion result before starting a new upload.

Use a fresh key for the final step. For a signed archive, call
`client.complete_upload(upload_id, key=finish_key)`, or send
`POST /api/store/uploads/{upload_id}/complete`. For a dataset, call
`client.add_dataset(name, version, upload=upload_id, key=finish_key)`.
For a small dataset you can use `content=json_lines` instead. Both
forms use `POST /api/store/datasets`.

Only one request can consume an upload. While another request is joining
it, wait for `Retry-After` and resend the original request. A lost success
can be recovered with the original key after the bytes have been removed.
A permanent rejection uses up the upload too. A retry gives the recorded
refusal status without repeating the detector report. A daily quota,
temporary organization storage shortage or confirmed database rollback
leaves the parts available until expiry. A single object over the write
limit is a terminal refusal. For an unkeyed completion, a `503 PartlyDone`
without `Retry-After` means the server could not confirm whether the bytes
were consumed. Check the stored versions or datasets before trying again.
The dataset must fit the configured write limit after sealing, including
the receipt and metadata. The total upload limit can be larger.

Temporary upload parts expire after 24 hours. Scheduled retention or
`mendari phi purge` can reclaim expired or consumed parts even when the
site receives no further uploads. A live completion lease delays cleanup.
The original request key can still recover a committed answer within
its own lifetime.

### Retrying an improvement dataset

Use `client.build_improvement(agent_id, version, limit=1000, key=build_key)`
or supply `Idempotency-Key` on
`POST /api/store/agents/{namespace}/{name}/improvement`. The request pins
the selected version, its source agents and the ordered candidates. A change
in those candidates during recovery gives `409`. Review the current selection
and use a fresh key for an intentional new build.

A completed retry returns the original dataset id, check summary and
skipped count. It cannot supply case contents or make an erased source
available for evaluation again. A new read before an interrupted build
finishes is audited again. Looking up a committed receipt reads no cases.
Both creation and replay require a signed-in author with input access.

### Retrying a job or proposed test decision

Give each new job its own key. For example,
`client.create_job({"name": "test"}, version=digest, key=job_key)` runs a
dataset declared by a stored version. Use `{"id": dataset_id}` for an
uploaded dataset, or `agent=agent_id` in place of `version=` to select an
installed agent. The HTTP route is `POST /api/store/jobs`. A committed
retry returns the original queued state, with zero completed cases and
the original total. Use `GET /api/store/jobs/{job_id}` for current progress.
If the selected build or dataset changed during an interrupted request,
check the job list before deciding whether to start another one.

Use `client.decide_proposed_test(digest, dataset_id, case_id, accept=True, key=choice_key)`
to accept a case. To dismiss it later, pass `accept=False` with a fresh key.
Retrying the earlier key returns the original answer and leaves the later
choice in effect. The signed-in author still needs permission to read inputs
for both proposed tests and improvement jobs. A committed replay reads the
saved metadata without rerunning any case.

### Retrying one job step

A signed-in author can call `POST /api/store/jobs/{job_id}/advance` with
`Idempotency-Key` and `{}`. The Python client sends a fresh UUID by default.
Keep the key before sending if you need to recover after restarting the client.

<!-- check: skip placeholder: client uses the signed-in author's session and job_id comes from job creation -->
```python
from uuid import uuid4

step_key = str(uuid4())
step = client.advance_job(job_id, key=step_key)
```

If the reply is lost, repeat that call with the same key, job, organization,
person and body. A completed retry returns `Idempotent-Replayed: true` and
the original counts, wait or refusal, even after someone else has finished
the job. A `409` with `Retry-After` means that key is still in use. A
different request under the key gets `422`. If the evidence no longer
verifies, the server returns `410`. Check `GET /api/store/jobs/{job_id}`
before deciding what to do next. Reviewed jobs require current
`read_input` permission and eligible sources. A replay runs no cases.

Use a **new key** for each next slice or poll. A held slice, a short slice,
a lost claim and progress with a provider wait are all completed observations.
Honor `retry_after`. On a `429` or `503` with `Mendari-Job-Step: settled`,
the original step has ended. The Python client raises `CallFailed` with
the original result in `answer`. Read `answer.job_step_settled` and
`answer.retry_after_s`. The latter preserves the requested delay in
seconds, or `None` when absent. A settled step's delay applies to the
next step. A busy report save with a wait and no settlement marker can
be retried with the original key. After the last cases are saved, recovery can only write
the report or verify the one another author wrote.

When `paid_again` is true, stop and show the refusal. No automatic advance
is safe. If the person agrees to pay again, use a fresh key and
`client.advance_job(job_id, pay_again=True, pause=refusal["pause"], key=confirmation_key)`.
Over HTTP send `{"pay_again": true}` with the pause identifier in
`X-Mendari-Job-Pause`. This pin prevents an old confirmation from accepting
a later pause, even at the same case. The Python client and both dashboard
controls require it. If the refusal lacks a pause identifier, ask for
progress without payment consent first. Keep both the pin and the body
unchanged on a resend. For compatibility an unpinned HTTP confirmation
binds at reservation. Never retry such a confirmation automatically.
Every new job claim, including one requested without a key, covers possible
paid work before the first case runs. If the worker disappears and the claim
expires, the next poll asks for confirmation even if the worker never reported
a charge. A worker that confirms a local interruption with no sends can
release its claim for a normal retry. Any earlier unpaid progress stays saved.

The job claim still lasts at most 290 seconds. The key lease includes
additional time to save, recover a commit and receive the answer. The
client's default retry budget for one step is 600 seconds. Without a key,
a resend can advance a later slice. Drain older job writers and reconcile
unanswered advances before relying on this behavior across versions.
An older writer may have saved only the words of a paid pause. If another
step clears that marker, an old observation of it can return `410`. New
steps keep typed refusal facts so their original answers remain available
after the pause ends.

### Retrying a store administration request

Use `Client(url, session_cookie=cookie, organization=org)` with the person's existing
session. For each operation below, the client sends one UUID, or the `key=` you supply.
Reuse it with the same request if the response is lost, including during the body read.
The server checks the person's current permission in that organization on each attempt.

| Python call | Successful status | What a replay recovers |
|---|---|---|
| `add_store_key(public_pem)` | 201 | The public key id, who added it and when, with `revoked_at` still null |
| `revoke_store_key(key_id)` | 200 | That key's original revocation time |
| `promote_version(version, reports, reference, note=…, automate=…)` | 201 | The original sign-off for that digest, before any retirement |
| `retire_promotion(promotion_id)` | 200 | The original promotion with its retirement time and actor |
| `withdraw_version(digest)` | 200 | The organization, digest and original change to `withdrawn` |

A replay carries `Idempotent-Replayed: true` and `"replay": {"complete": true, "unavailable": {}}`.
For example, retrying a retirement after someone promotes that digest again leaves the
new promotion in force. Read `GET /api/store/promotions` to find what is served now.

For a direct HTTP call, send one `Idempotency-Key`. The dashboard also pins
`X-Mendari-Org` and `X-Mendari-Principal` to `org` and `id` from `/api/auth/me`.
A changed request under that key returns `422`. For `409`, `429` or `503`, retry only
with `Retry-After`. If an older server refuses a key (`400`) or the result cannot be
verified (`410`), check the store before acting again. Never drop the key to bypass a
refusal. Keys expire after 24 hours. Expiry, rotation of the input hash key, or a
different person or organization can make the next request a new operation.
