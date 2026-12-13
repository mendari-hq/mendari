# E4 transport evidence

At `f1189fb0`, 22 methods propagated a midstream read error and
returned a successful status with `body=None` on a clean, truncated JSON reply.
The same caller could recover by resending a previously saved key. The
expanded matrix at `65c236ad` produced 131 failures before the correction.
All 748 cases passed after the client change in `2db00310`.
The [matrix](../../tests/test_retry_transport_matrix.py) calls the real Python SDK with
[synthetic cases](../../tests/support/retry_transport_matrix.py) and an in-process
`httpx.MockTransport`. With test dependencies installed and the test database and pooler
URLs unset, run from the checkout root with one process.

```sh
PYTHONPATH=src python -m pytest -n 0 -p no:cacheprovider tests/test_retry_transport_matrix.py
```

## What the SDK did

The 68 public methods match [OPERATIONS](../../src/mendari/client/_client.py) and
[ROUTES](../../src/mendari/server/idempotency.py) by method and template, including
16 reserved, 51 in-write and one derived operation. The SDK supplies a key even for
`cds_invoke`. Headerless derivation needs a server test. The 15 natural and 22 excluded
policies complete the 105 declared rows. Actual mounted routes and unlisted writes
need a separate [inventory](../../tests/test_idempotency_routes.py).

| Interruption | Observed response |
| --- | --- |
| Connect error before dispatch | 68/68 automatically retried with the same generated UUID and received the scripted first answer. |
| Complete response read and discarded by the mock, then a timeout | 68/68 automatically retried with the caller's key and surfaced the scripted replay. |
| Successful stream raised `ReadError` halfway through | All 59 retried with the original key. |
| Half the JSON followed by EOF with no declared length | All 59 recovered a complete replay. |
| Interrupted first response, followed by a truncated replay | All 59 recovered on the third send with one generated UUID. |
| Insufficient time for another try | All 59 raised a transport error on each kind of cut. For each one, an explicit retry with the saved key recovered the replay. |
| An explicitly empty or whitespace-only key | All 68 refused before the first send. |

The nine 204 responses had no bytes to interrupt. They returned `body=None`, empty
`content` and the right replay flag. The other statuses were 33 × 200, 25 × 201 and
one 202. Each attempt is captured before the SDK can mutate the request. Comparisons
cover the concrete URL including ordered workflow links, method, key, raw body, media
types, session and organization or launch pins, salt, wait and job pause. Only a CDS
assertion changes on every transport attempt. A new action judgment after a withheld
release and a deliberate next job step each get a new key.

Every method also waited as directed on 409, 429 and 503, stopped on a plain-text 400
and stopped on a 403. A settled job refusal preserves its wait or paid pause for a
later decision. Replays can omit one-time values, session selection, connection paths,
a changed token endpoint and test case arrays. The SDK reads FHIR omissions from
OperationOutcome issues and leaves CDS cards and feedback in their protocol shapes.
The tests validate 40 pairs of reply examples against available models or schema
builders. The remaining examples are representative fields. IDs, public key material,
proofs, archive bytes and caller credentials are fixtures. No signature or permission
was established.

## Application evidence

The table maps each method to the SDK tests that call the application.
The cuts column distinguishes connection loss before dispatch, a lost
complete answer and an interrupted body on either the first answer or
a replay. The SDK can recover one-time values only as an omission.
The mock matrix above cannot establish any server effect.

| Public SDK methods | Body | App cuts found | Existing tests under `tests/` |
| --- | --- | --- | --- |
| `decide`, `ask_action`, `start`, `receipt`, `hold` | Automatic | Before, lost, body | [Client](../../tests/test_client_contract.py), [action judgments and receipts](../../tests/test_effect_receipts.py), [busy holds](../../tests/test_idempotency.py) |
| `lift` | 204 | Before, lost | [Client](../../tests/test_client_contract.py) |
| `outcome`, `review`, `feedback`, `erase` | Automatic | Before, lost, body | [Client](../../tests/test_client_contract.py), [privacy and later corrections](../../tests/test_replay_matrix.py) |
| `grade`, `acknowledge_notice` | Automatic | Before, lost, body | [Grading](../../tests/test_written_routes.py), [notice](../../tests/test_notice.py) |
| `approve_automation` | Automatic | Before, lost, body | [Approvals](../../tests/test_approval_replay.py) |
| `approve_registry_agent` | Automatic | Before, lost, body | [Registry grant](../../tests/test_approval_replay.py) |
| `revoke_approval`, `revoke_registry_approval` | 204 | Before, lost | [Revocation and replacement](../../tests/test_approval_replay.py) |
| `decide_fhir`, `fhir_decide`, `smart_decide` | Automatic | Before, lost, body | [FHIR](../../tests/test_fhir_retry_client.py), [SMART](../../tests/test_smart_retry_client.py) |
| `cds_invoke`, `evaluate` | Automatic | Before, lost, body | [CDS](../../tests/test_cds_decision_replay.py), [evaluation](../../tests/test_evaluation_replay.py) |
| `card_feedback`, `set_connection` | Automatic | Before, lost, body | [Card batches](../../tests/test_cds_feedback_replay.py), [connection revisions](../../tests/test_connection_replay.py) |
| `clear_connection`, `revoke_api_key`, `revoke_invitation`, `remove_membership`, `revoke_client` | 204 | Before, lost | [Administrative removals](../../tests/test_admin_retry.py) |
| `create_api_key`, `rotate_api_key`, `create_invitation`, `register_client`, `replace_client_keys` | Automatic | Before, lost, body | [Issuance and replacement](../../tests/test_admin_retry.py) |
| `request_access`, `accept_invitation`, `handle_access_request`, `set_membership_roles` | Automatic | Before, lost, body | [Joins](../../tests/test_join_retry.py), [membership](../../tests/test_membership_retry.py) |
| `begin_upload`, `upload_part`, `complete_upload`, `add_dataset` | Automatic | Before, lost, body | [Parts](../../tests/test_store_part_replay.py), [completion](../../tests/test_upload_completion.py) |
| `build_improvement`, `create_job`, `decide_proposed_test` | Automatic | Before, lost, body | [Selection](../../tests/test_dataset_replay.py), [queue](../../tests/test_queued_job_replay.py), [choice](../../tests/test_proposal_replay.py) |
| `upload_archive`, `copy_agent`, `edit_version`, `pull_agent` | Automatic | Before, lost, body | [Admission](../../tests/test_store_admission_client.py), [pull](../../tests/test_store_pull_client.py) |
| `add_store_key`, `revoke_store_key`, `promote_version`, `retire_promotion`, `withdraw_version` | Automatic | Before, lost, body | [Store administration](../../tests/test_store_admin_client.py) |
| `test_version`, `advance_job` | Automatic | Before, lost, body | [Tests](../../tests/test_version_test_replay.py), [steps](../../tests/test_job_advance_client.py) |
| `claim_namespace`, `add_publisher_key`, `mint_publisher_token`, `register_site`, `add_site_key`, `revoke_site_key`, `decide_site`, `decide_namespace`, `set_publisher_type`, `review_version`, `recall_version`, `delete_version` | Automatic | Before, lost, body | [Registry client](../../tests/test_registry_retry_client.py), [registry commits](../../tests/test_registry_retries.py) |
| `revoke_publisher_token` | 204 | Before, lost | [Registry client](../../tests/test_registry_retry_client.py) |

The first map at `f1189fb0` identified 58 before-dispatch, 65 lost-answer
and 28 body-cut cases by method. At `6f46ad2b` the additional
[application tests](../../tests/test_client_contract.py) extend the first
two to 68 and the last to all 59 methods with a JSON answer. The first
focused run passed 96 SQLite cases. The independent 204 checks have no
JSON prefix to cut. The original reservation and any subsequent ownership
transfer remain database concerns.

[Client._send](../../src/mendari/client/_client.py) sets `READ_KEYED_BYTES`
for every keyed operation. [Retrying._keyed](../../src/mendari/retrying.py)
reads a bounded JSON object or an empty 204 before handing the result back
to the caller. The 16 MiB cap and total deadline still apply. A retry after
an interrupted answer must preserve the request bytes and operation key.
A complete reply retains its original JSON bytes for receipt checks.

At `10d24667` the SDK uses the operation contract to select the response
kind. An unexpected 204 for a JSON method, a nonempty 204 or a JSON response
to a method requiring 204 triggers bounded recovery with the same key.
The deadline covers buffered refusals, empty streams and the time to EOF.
The combined SDK, matrix and route selection passed 1,385 tests. This
measures response handling. See [application effects](e4-effect-matrix.md)
for durable outcomes and observed callbacks.

### Recovering an answer and running an effect

At `6f46ad2b` a 25-file run passed 1,811 SDK, application and database
checks. Independent review identified a gap outside the scripted response
matrix. With signing off, an old release could be returned after a hold
took effect. An effect could also run when a new client had exhausted all
its attempts to recover a fresh release. No prior token was needed to
reproduce either finding.

At `292b71ba` the runner requires a current judgment. An unsigned caller
can still request history with its original key. A fresh ask shares the
first ask's deadline. Zero retry time permits a single bounded attempt.
The response reader accounts for the time between the last byte and EOF,
including an empty response. A separate selection passed 1,135 checks
with four skips using the two database backends and the pooler fixture.
It covered the lost-response and hold ordering, repeated historical
replies on first use, elapsed bounds, and the original transport matrix.
These runs overlap. The transport cases do not establish atomicity of
an external effect. The runner still needs its own deduplication by
`effect_key`.

The action checks in [the SDK contract](../../tests/test_client_contract.py)
insert a hold after the server releases the action and before the client
recovers its reply. The effect count must stay at zero. The [deadline tests](../../tests/test_keyed_json_replies.py)
use one controlled clock for the client and transport. Reproduce the
selection with the project's isolated direct and pooled test fixtures.

```sh
uv run --offline --frozen pytest -n0 tests/test_client_contract.py \
  tests/test_keyed_json_replies.py tests/test_retry_transport_matrix.py \
  tests/test_retry_contract.py tests/test_client_bounds.py
```

### Additional operation evidence

For every method, independently verify current authorization, conflicting inputs,
concurrent owners, a later state change, cuts on either side of the business commit
and durable rows, audit events, usage and upstream calls. Exercise joining without
an organization, live SMART scope, fresh signed assertions, role loss, labeller and
reader rights, operator approval for origin grants and separation of author and
reviewer. Confirm no secret reissue, no second session selection and no payment
consent transfer. The [E4 plan](e4-replay-completion.md#gates-for-each-operation)
covers direct and pooled databases, retention, restarts, mixed writers and receipts.
The mock cannot establish any committed effect, deduplication, or server replay.

## Exceptions outside the 68 methods

The [API guide](../../docs/guides/api.md#operations-without-keyed-replay)
lists each method and path with its retry policy and caller guidance.
The matrix checks the list against all 15 natural and 22 excluded routes.
The middleware passes these requests through without key-based replay.
The [effect matrix](e4-effect-matrix.md) separately observes the 68 keyed
operations on SQLite and both Postgres paths.

* **Seven natural registry writes.** At both URL layouts the [registry client](../../src/mendari/hub/client.py)
  sent one stable key for publication, publisher key addition, evaluation, report,
  yank and withdrawal. A simulated 409 following a lost answer produced the
  reconciliation warning. Ticket issuance did not retry losses because the submission
  value is shown once. All seven propagated mid-body read errors. Only ticket issuance
  and publisher key addition used public methods. The other five exercised the
  client's HTTP transport with synthetic payloads. Verify both mounts, authority,
  signatures, nonce consumption, digest equality, conflicts and supersession in
  [registry](../../tests/test_registry.py), [mount](../../tests/test_registry_mount.py),
  [yank](../../tests/test_registry_yank.py), [evaluations](../../tests/test_publisher_evaluations.py),
  [tickets](../../tests/test_site_tickets.py) and [reports](../../tests/test_site_reports.py).
* **Eight other natural routes.** Verify first-sight deployment and capability records,
  cron authentication, backup status, checkpoint date, retention progress, monitor
  deliveries, log turns and tar export against [governance](../../tests/test_governance.py),
  [capabilities](../../tests/test_capability_since.py), [system](../../tests/test_system_routes.py),
  [retention](../../tests/test_hosted_data.py), [monitor](../../tests/test_monitor_cron.py),
  [scheduled log](../../tests/test_log_scheduled.py) and [export](../../tests/test_log_export.py).
* **Twenty-two excluded routes.** Exercise four FHIR searches and six audited reads
  with actual reader access, the four deliberate probes with delivery bookkeeping,
  three session changes and five OAuth or browser flows with one-use state. Reuse
  [FHIR](../../tests/test_fhir_routes.py), [GET inventory](../../tests/test_idempotency_routes.py),
  [feedback](../../tests/test_feedback.py), [connections](../../tests/test_agent_connections.py),
  [system](../../tests/test_system_routes.py), [sign-in](../../tests/test_auth.py),
  [Backend Services](../../tests/test_backend_services.py) and [SMART](../../tests/test_smart_launch.py).

For the last 30 routes the matrix checks exact policies, engine permission categories
and unkeyed transport behavior on lost answers, plus intact and cut tar and NDJSON
streams. These are controls for a caller without a key. The shared transport does not
consult the server policy table. An explicit 503 with a valid short Retry-After can
still trigger an unkeyed retry. Browser, cron and signed protocol execution remain
separate evidence.
