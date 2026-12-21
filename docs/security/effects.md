# What reaches outside, and what records it

_ADR-0037, section 5 (2026-12-08). Every call Mendari's own code makes to another system, and
what keeps a trace of it. A test (`tests/test_effect_receipts.py`) walks the package's syntax
trees for every construction of an httpx client or request (`Client`, `AsyncClient`, `request`,
`get`, `post`, `stream`) and every `urlopen`, and fails on a module that is in neither table
below, or one listed here that no longer makes such a call._

Mendari authorizes an action and records it; it runs none. What a runner does with a released
action is the runner's effect, and Mendari records what it is told of it:

- **An online action** (a `contact` or an `order`: an effect that cannot be undone, `check:
  online`) is started here right before it runs (`POST /api/actions/{action_id}/start`,
  chained as `action.started`, once for each action, its holds and approvals read under the
  chain's lock), and its runner reports what it did (`POST /api/actions/{action_id}/receipt`,
  `action.effected`: `done`, `failed` or `unknown`). A start with no outcome after an hour, and
  an online action released an hour ago and never started, are listed in the System view (`Online
  actions`), never invented.
- **An offline action** (`read`, `draft`, `write`: `check: offline`) has no start and no
  receipt by design: it runs within its release token's lifetime, and the runner's own system
  deduplicates it by the action's id.

## Mendari's own calls

| Module | What it calls | What records it |
|---|---|---|
| `providers/http.py` | An agent's service, a model gateway or a judge model, one attempt of a decision's call (`providers/agent.py`, `llm.py` and `judge.py` go through it) | The usage ledger, and the decision's record |
| `providers/reach.py` | The same calls, where an address must be public (the client that connects only to public addresses) | As `providers/http.py` |
| `core/log/s3.py` | The hosted archive exchanges a runtime identity with AWS STS, checks bucket protections and reads or conditionally writes versioned S3 objects | The scheduled archive job records progress or failure. Object versions, the prepared target, verified page receipts and signed heads let a later run check and resume the export. The checkpoint moves last. Credentials are never part of the receipts. |
| `core/recovery/custodian.py` | The recovery journal's custodian on another machine, where one is configured: an erasure's intent before its transaction, its end after it, and reads of the journal (ADR-0042) | The journal itself: each entry is signed, chained to the one before and named by its operation, so one sent again is kept once. An intent with no end is finished or aborted later. The erasure is the audit chain's. |
| `alerts.py` | A post to the alert webhook | `alert_deliveries`, which a receiver deduplicates by its `Mendari-Delivery` id (HMAC-signed) |
| `standards/fhir_client.py` | A FHIR server's read, or an identity provider's token | None: a read |
| `hub/client.py` | A registry: a pull, a search, a push or a key's registration (`mendari pull`, the console's Agents view) | The agent store's version, for a pull; the registry's own records, for what is pushed |
| `server/recalls.py` | A registry's recalls (`GET /v1/yanks`) and whether it signs (`GET /v1/registry-key`), RecallWatch's reads | None: a read; what it learnt is the served agents' state |

For `POST /api/store/pulls`, an interrupted attempt can repeat registry reads
for the same selected build. An organization's verified pins can advance before
admission, including when a signed withdrawal stops the pull. The store commits
the draft, quota usage, creation event and request key together. A completed
retry reads that evidence locally without contacting the registry or changing pins.

A [keyed version test](../guides/api.md#retrying-a-versions-tests) uses the
provider clients above. Each attempt meters its sends as evaluation usage,
including interrupted cases. The agent's service receives a stable key for each
case position, slot and draw. A service that ignores that key or a direct model
call can charge again on restart. Each attempted correction chains an input read.
The key row holds the aggregate receipt. A completed retry makes no provider call.

## Excluded, and why

| Module | Why it is not one of Mendari's effects |
|---|---|
| `retrying.py` | `get_within` and `post_within`, which make the call of the module that calls them (each in its own row): the client they build is that call's |
| `install.py` | The one-machine installer's check that the address it was given answers, once, on the operator's machine, before anything is deployed |
| `client/_client.py` | The runner's client (`mendari.client`, ADR-0037, section 7): it calls this engine on a runner's behalf, in the runner's process, and runs no effect of its own; the effect is the runner's callable, which the action's start and receipt record |
| `sandbox/cds_client.py` | A synthetic CDS client calls the engine with one key per hook and a fresh assertion per attempt. It reports incomplete cards and never creates a Task. An EHR acting on a suggestion must deduplicate Task creation by decision identifier. |
| `sandbox/fhir_workflow.py` | The sandbox worker claims each synthetic Communication with `If-Match`. It sends one key to the engine and uses a separate conditional create by decision identifier for the Task in HAPI FHIR. An uncertain Task write leaves the Communication claimed for reconciliation. |
| `sandbox/pilot_check.py` | A pilot's checks against a deployment, run by an operator from the command line |
| `sandbox/smart_launch.py` | A simulated launch against the sandbox's servers. Each decision uses one launch pin and one key across retries. The key goes only to the engine. A committed replay reads no EHR data and makes no provider call. |

The fail points around each listed call (`upstream.provider.*`, `upstream.fhir.*`,
`upstream.alert.*`, `upstream.registry.*`, `core/failpoints.py`) let a test cut it where the
network would.
