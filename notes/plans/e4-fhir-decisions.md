# E4 implementation notes for the two FHIR decisions

The API guide describes [caller recovery](../../docs/guides/api.md#retrying-a-fhir-decision).
This work covers only `POST /api/agents/{namespace}/{name}/fhir/decide` and
`POST /fhir/$decide`. All observations below used local synthetic inputs.

## What a key means

Both operations use the original `decision` claim and the existing stop checks, rebuild,
usage and guard in `_Decisions.record`. The route selects the HTTP representation.
The lease covers one decision and starts before mapping. A storeless case takes no
decision ID from its enclosing request.

The existing engine key row has two forms during a request.

1. A reservation starts with one decision UUID in `ids` and kind `decision`.
2. Before the provider loop, one conditional update on the counters pool retains the
   UUID and appends two 64-character digests. The first binds the mapped input, agent,
   version, digest, promotion, validation mode, site map, providers and connection
   revision. The second binds the references and kind to this request and caller.
   `fhir/1/<standard count>/<schema count>` identifies two consecutive ranges at the start
   of the recorded refusal reasons. Each count is 0 through 10. This preserves schema
   diagnostics without parsing policy wording. The row remains reserved until the guarded
   record commits. A later owner must match the existing binding before calling a provider.

The key contains no submitted resource IDs, case text, endpoint, credentials, receipt
salt, response body or copies of the findings. Its expiry stays fixed. No new table,
column, chained event, payload field, writer mark or pin is needed. Older servers on this
mark refuse a key on these routes. Never downgrade a request to an unkeyed retry.

## Recovery and verification

The public projection reads the record, creation event, review state and permitted notes
in one snapshot. Task references come only from the matching request under the recorded
agent digest. The JSON response omits an unsafe Task. The operation returns a terminal
`409` OperationOutcome naming the decision. Missing or corrupt history and erased or
purged input return `410`. A replay never authorizes a second EHR write.

The focused suites are `tests/test_fhir_decision_replay.py`,
`tests/test_fhir_reservations.py` and `tests/test_fhir_retry_client.py`. Set both isolated
test database URLs to include direct Postgres and transaction-pooled recovery. The
dashboard retry test is in `tests/browser/test_try_modes.py`. The provider and EHR tests
use local transports. The sandbox preserves its Communication claim after an uncertain
Task write and sends the decision identifier as a separate conditional create.

A local probe of the triage fixture with the rate limiter off used one statement under
the chain lock for a keyed record and took no chain lock on replay, both directly and
through PgBouncer. Both refusal counts were zero. The original UUID plus the two
digests took 166 characters in `ids`. Postgres reported a row size of 472 bytes for the
JSON route and 440 for the operation using `pg_column_size` on the key row, excluding
indexes. The existing performance ceilings are unchanged.

## Integrating the common E4 guards

The prepared base predates the general ownership checks at `048db2ff`. Omit the
base-only guard commit `8d09329f` when applying this series there. Keep the parent's
`Claim.owner`, `owns()`, `identity()`, cleanup and observed-row takeover. Retain the
FHIR binding callback, deadline and request-local connection lookup, and dispatch
the two representations by their registered route before the generic result-kind
lookup. The parent's common OpenAPI headers and the FHIR media declarations can
coexist. The pending-route example uses evaluations while that route remains pending.
