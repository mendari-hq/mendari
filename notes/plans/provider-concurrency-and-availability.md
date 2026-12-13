# Provider concurrency and availability

Build plan for [proposed ADR-0032](../../docs/decisions/ADR-0032-provider-concurrency-and-availability.md),
2026-12-12. The baseline is `49da95b1`. Section 1 records the offline measurements.
The [repeat-only REST trial](#repeat-only-rest-trial) and
[serving circuit integration](#serving-circuit-integration) use synthetic
transports. Width one and a disabled circuit remain the defaults. No live
trial, checker speculation or activation is authorized. This leaves
Mendari in research preview. See [the program](../engineering.md), [the remaining work](engineering-completion.md)
and [the engineering standard](../../docs/engineering-standard.md).

## 1. What was measured

### Repeat-only REST trial

At `25723f26` the [paired driver](../../tests/support/provider_repeat_trial.py)
sent original and replayed decisions through two fresh SQLite applications
using a synthetic HTTP transport. The [aggregate observations](provider-trials/repeat-rest.json)
retain the paired samples and host load. Both widths got two warm-ups and
31 recorded pairs at each delay. The first width alternated each round.
The request timed here includes admission, the model work and the record.
Replays were timed separately. There was one caller, no external model,
no real spend and no service deployment.

| Draws | Serial median / p95, ms | Width two median / p95, ms | Median paired saving, ms | Saving at zero delay, ms |
|---|---:|---:|---:|---:|
| 1 | 31.42 / 41.96 | 30.59 / 37.15 | 0.27 | −0.58 |
| 3 | 78.06 / 84.89 | 55.75 / 63.66 | 21.17 | −0.21 |
| 5 | 129.34 / 160.03 | 82.86 / 94.23 | 46.38 | −0.74 |
| 1 + 1 | 56.99 / 67.51 | 56.72 / 67.18 | 0.19 | −0.76 |
| 2 + 3 | 126.55 / 134.50 | 82.73 / 94.09 | 43.50 | −0.52 |
| 3 + 3 | 160.45 / 216.91 | 109.88 / 288.33 | 44.43 | −0.88 |
| 5 + 5 | 244.59 / 260.80 | 156.91 / 184.57 | 88.03 | −1.38 |

The first three timing columns use a requested 20 ms delay per simulated
call. Savings are the median of the 31 serial-minus-paired differences.
Nearest-rank p95 is the 30th ordered value. The control shapes 1 and
1 + 1 had no overlapping sends at either width. Each eligible delayed
shape reached two simultaneous sends at width two. The provider returned
the same answer every time. The 924 original decisions, warm-ups included,
all selected AUTO. Every pair matched in policy fields, answers, usage and
cost. All 924 committed retries recovered the original decision without
another send. The two trials together counted 4,224 sends and 4,224
charges, 42,240 input tokens and 21,120 output tokens. Every recorded
history verified. The first preliminary run mixed request logs with the
reports and was discarded. The CLI now isolates its aggregate output.

The shared host was also running tests. The 3 + 3 tail was worse with
pairs. With immediate replies, all seven median paired differences were
negative, including the serial controls. Keep the serial default. These
measurements support a waiting-time benefit for repeats. They cannot
establish a live service benefit, a change in accuracy or the effect of
quota contention. Repeat on a quiet host before choosing a live trial.

```sh
uv run --offline --frozen python -m tests.support.provider_repeat_trial --rounds 31 --delay-ms 0
uv run --offline --frozen python -m tests.support.provider_repeat_trial --rounds 31 --delay-ms 20
```

### Preliminary serial characterization

**Waiting dominates the synthetic case.** These are milliseconds, median / nearest-rank
p95, on one shared machine. The first two columns time the unchanged `Decision.decide`.
The last two time a separate experiment on the same leaves, with no reducer or policy.

| Slot | Decision, immediate | Decision, delayed | Individual calls, width 1 | Individual calls, width 2 |
|---|---:|---:|---:|---:|
| One agent | 0.46 / 0.54 | 30.41 / 30.56 | 30.39 / 30.56 | 30.43 / 30.56 |
| Repeat 3 | 0.83 / 1.03 | 88.84 / 91.34 | 89.26 / 91.59 | 60.80 / 61.13 |
| Repeat 5 | 1.14 / 1.37 | 128.85 / 151.51 | 133.38 / 144.94 | 82.42 / 91.47 |
| Check 1 + 1 | 0.70 / 0.85 | 43.80 / 52.02 | 45.71 / 51.34 | 23.76 / 27.69 |
| Check 3 + 3 | 1.47 / 1.83 | 134.61 / 150.02 | 133.95 / 142.23 | 71.69 / 78.26 |
| Check 5 + 5 | 2.14 / 2.89 | 224.78 / 240.30 | 226.99 / 252.66 | 119.87 / 135.92 |

To reproduce the experiment in the first test change, use Python 3.12.12 and httpx 0.28.1.
Build the demo agent's two-question reader in memory with live-only `agent` variants,
distinct service ids, no written outputs, a 10 s deadline and no store or budget. Give
each leaf the same `httpx.MockTransport`. Block DNS and socket connects. Return fixed
valid distributions via confidence 0.97 and 0.99, 10 input and 5 output tokens, USD 0.001
per reply. Request 20 ms of sleep per delayed reply. Real sleep overshot that delay and
load varied, so compare widths within a row. Rotate the four modes for 33 rounds per row,
discard two warmups and time with a monotonic counter. For the last two columns, preflight
each member and submit its `answer_once` calls in ordered groups of one or two to a reused
two-thread executor. Give each task a fresh context, the same synthetic scope name and
its own purpose and run. Join each group. Assert distinct expected keys, peak concurrency,
calls, priced calls, cost and tokens each round. This measures the opportunity to overlap
I/O. It supplies no production throughput, yield, billing or reliability estimate.

**The distinction between a signal and a call matters.** Separately, the serial
decision, `CallBudget`, in-memory SQLite and a fake clock gave the following results for
three identical runs. Advance the clock 20 ms per response, with the transport returning
even a late response so the body deadline check runs. These deadlines are test inputs
to `Decision`, below the server setting's minimum of 10 seconds.

| Deadline and deployment call limit | Calls / priced | Decision cost | Outcome | Question errors | `Checked.extra_calls` |
|---|---:|---:|---|---:|---:|
| 1 s, 10 | 3 / 3 | $0.003 | AUTO | 0 | 2 |
| 45 ms, 10 | 3 / 2 | unknown | HUMAN_REVIEW | 0 | 2 |
| 1 s, 1 | 1 / 1 | $0.001 | HUMAN_REVIEW | 0 | 2 |

The last two cases carry repeat caps. At a limit of one, a plain check instead recorded
`two:budget_exhausted` on both questions for its checker named `two`. A primary
`ReadTimeout` alone yielded one call, no checker, ABSTAIN and unknown cost. Ten successful
calls of $0.001 in a 5 + 5 check produced 0.01 on the decision and 0.010000000000000002
on the meter. Preserve each path's addition order. Comparing floats across paths needs
a tolerance, while a given path under reordered completions must remain byte-stable.

**A cost discrepancy already exists.** A three-run fake LLM returned well-formed completion
envelopes with the usage above, but the probabilities for one question summed to 0.3.
`LlmProvider.answer_batch` calls `metered` before assigning a per-question failure.
With one bad draw, the usage ledger kept $0.003 and 30/15 tokens, the decision $0.002
and 20/10. With all three bad it kept the same usage, the decision $0 and 0/0.
`Decision.decide` sums returned outputs and sets the cost to unknown for unpriced sends.
Here all sends were priced. A one-case evaluation reproduced both discrepancies in
the ledger's `u` and the saved report's total. Its `eval_llm` quota and deployment
budget each counted three and the usage ledger kept $0.003. Resolve this before
enabling overlap. A checker that answered while the primary failed presents the same
accounting problem.

**Serial controls to keep.** These ran without network access.

- For each primary run count 1–5 and checker count 0–5 (zero means no checker), vary
  the remaining count from zero through the sum, once as the deployment limit and
  once as the organization quota. On fresh in-memory SQLite stores the 390 decisions
  gave 60 ABSTAIN, 270 HUMAN_REVIEW and 60 AUTO. All 1,220 admitted calls matched
  their ordered agent keys and both counts. Every decision verified, with one slot
  span and one slot count. Daily availability tracked question errors, including the
  distinction above. This is a serial reference for admission under contention.
- For repeat 3 and checks 1 + 1, 3 + 3 and 5 + 5, evaluate 12 synthetic cases with
  one and eight case workers. The two runs of each shape gave byte-identical ledgers,
  equal result hashes, usage, calibration, second-signal and operating-point blocks.
- For a three-run agent, vary agreement, PHI mode and input retention (12 decisions).
  Give runs 0, 1 and 2 distinct models, rationales and drafts, with confidence 0.99,
  0.96 and 0.93. In the disputed arm let run 0 give the other label and propose different
  arguments. Run 2 supplied the winning model and evidence. Only run 0 supplied the
  draft. In that arm the held text preceded two disputed actions. AUTO exposed no
  draft. The reader recovered the held draft only with full retention under off or
  encrypt. All 12 chains passed `verify(notes=True)`.

**Offline control.** Running `evaluation(Decision(demo), declared_dataset(demo, "test"))`
with no provider settings gave 326 AUTO and 274 HUMAN_REVIEW, 600 cases, no remote usage.
For this checkout the ledger id and `result_sha256` were respectively
`sha256:214e904a59fb5eea62df336ffe5e0ee1a0f93f47b6076ea9460871a2020761af` and
`sha256:a6c51a9b5455b39ffe60bb15a727e97d9e8368d96c1a5243b69fd1a0560db3c4`.
This exercises neither live latency nor a breaker.

## 2. Decisions for the owner

Resolve the first three before implementation review and the last two before any external
trial. The values below are proposals.

| Choice | Recommendation and cost |
|---|---|
| Scope beyond the original `providers/` outline | Put the algorithm there. Allow explicit wiring in `settings.py`, `server/`, `core/decision.py` and `core/telemetry.py`. Keeping all changes inside providers would leave the live boundary and CDS pool size implicit. |
| Early disclosure and spend | Require separate permission for checker overlap, initially off. With it, at most one extra checker draw per failed primary can be sent, possibly with one retry. Keep slots with rules, canned examples or shared batches serial initially, even with a live connection to a variant with canned examples. |
| Accounting for unusable priced replies | Count validated usage once even when no question survives. Review the live correction separately for both widths. Keep evaluations byte-compatible for this change. A correction to future evaluation costs needs a separate compatibility decision, fixtures and release notes since the ledger and result hashes can change. Never rewrite earlier reports. |
| Operational limits | Trial width two, three timed-out decisions in 60 s, cooldown 10 s, one ordinary probe call, a process-local table of 1,024 keys. Decide whether the burst, the extra threads, the time a recovered service may be skipped and independent probes on each replica are acceptable. |
| Evidence and release | Name the approved synthetic test service and model, maximum requests, tokens and spend, tolerated changes in p95, errors, automation and wrong automation, and rollback owner. Approve a live trial and activation separately. No credentials or traffic are needed for steps 3–6. |

Obtain an independent design review before code. Follow `GOVERNANCE.md` if the decision
changes a trust boundary, manifest spec or risk policy. The plan assumes no new dependency,
table, event kind, payload key, error code, writer mark or signed format.

## 3. Freeze the behaviour and separate accounting

**Independent review, 2026-12-12.** Characterize serial runs first. The
original serial path could release a read or draft proposed on only one
checker draw. Fourteen of twenty initial cases failed on either the
disposition or its explanation. After requiring both members' agreement,
the twenty cases and the direct refused-proposal test passed. Repeated
authorization stays held and a review override denies the proposal.
The broader action, quota and policy selection passed 587 tests. See
`tests/test_caps_together.py`.

Keep repeat-only dispatch conditional on one accounting owner per actual
send. Independently test a priced call whose only valid batch member is
never consumed, a live answer followed by a canned fallback, and failures
after one or more calls before or during recording. Preserve usage under
each provider's original grouping and mark any unpriced total unknown.
On exceptional exits distinguish confirmed rollback, confirmed commit
and an unknown outcome. Do not blindly add usage after a recording error.
Prove every helper has settled before the route's slot can be returned.

Checker speculation requires separate approval and a benefit beyond
repeat-only overlap. Observe timeout classifications before enabling a
breaker. Use a dedicated eligible multi-draw workload, with individual
logical call, HTTP attempt, token and cost ceilings. The ordinary demo
load test uses a single ineligible call.

Start each step with its failing test. Preserve the old path as the comparison at width
one. Keep existing serial assertions, including the one-call failed-primary test in
`tests/test_second_signal.py`. Add enabled cases beside them. Test helpers live under
`tests/support/`. Product paths below are relative to `src/mendari/`.

1. **Make a deterministic fake.** Extend `tests/support/confidence_agents.py` with
   responses indexed by case, slot, purpose, run, draw and HTTP attempt. Key an agent
   fake by the exact header derived with `providers/upstream.py`. Use a test-local
   dispatch hook for the LLM, which sends no such header. Release workers in either
   order with bounded events. Include equal confidence, tied labels, distinct evidence,
   prices sensitive to float addition order, version changes, failed calls, conflicting
   arguments and different written texts. Never choose the answer by thread arrival.
2. **Extract pure reductions.** In `providers/repeat.py` and `providers/check.py`,
   separate asking from combining indexed `ProviderOutput | ProviderError` values.
   `CompositeProvider.ask` preflights each member once before its runs. Preserve that
   boundary, including the primary failing before a checker preflight. Keep the no-repeat
   and canned paths. Carry each member's provider info through `combined`. Compare
   output, `Signals`, `PolicyInputs.apply`, proposals and reasons to the old path for
   permutations of 2–5 runs and checks containing repeats on either or both sides.
3. **Give usage an independent path.** A draw result owns its index, output or error,
   private `Meter` and transport observation. Fold the meters into the decision's
   `METER` once, in dispatch order, even when the slot raises. In `core/decision.py`,
   take tokens and known costs for a scheduled slot from those ordered draw results.
   Bypass the usual output totals for this slot to avoid double counting. Sum by run
   then member in the same grouping as the reducers. Preserve the decision-wide
   `calls > priced` check. Never infer a fee from a recommendation or from
   `Checked.extra_calls`. Keep the existing accounting path for local and canned
   outputs, which can have values without a send.
4. **Prove the correction from section 1 separately.** For a shared LLM batch,
   `answer_batch` assigns usage to its first successful member. If no result
   consumes that share, account once at the sender using validated usage.
   Exercise invalid JSON (unpriced),
   valid usage plus bad probabilities (priced), mixed member validity and cached shares.
   Compare decision, `result.usage` and `usage_ledger`, including the case where a
   speculative checker succeeds and its primary times out. Expect the primary's error,
   the checker's tokens, two calls, one priced and a null total. No usable signal from B.
   Establish the owner-approved live baseline before comparing widths. Preserve existing
   measured runs and historical reports.

## 4. Add one live execution scope and a bounded dispatcher

**Wire the boundary before changing timing.** Read deployment settings once in
`settings.py` and `server/app.py`. The local candidate supports
`MENDARI_PROVIDER_DRAW_WIDTH` (1 or 2, default 1) and
`MENDARI_PROVIDER_BREAKER` (on or off, default off). Reject malformed values at
startup. The proposed `MENDARI_PROVIDER_OVERLAP_CHECK` has no implementation.
The checker still waits for the primary at either width. Pass a provider-owned
controller to `server/serving.py`'s `build` and `store_decision` only. In `Decision.decide`
bind a fresh scope with the actual decision id around the slot loop, after validation,
inside `deadline_until`, `batching` and `upstream.scoped(..., inner=True)`. Reset it on
every exit. Make an inactive nested scope mask an active outer one. Do not put request
state on shared provider objects. Providers import no server modules.

| Caller | Expected path with both features enabled |
|---|---|
| Installed and promoted REST, FHIR, `$decide`, SMART and CDS decisions | Live only, each CDS order keeps its own id and deadline. Preserve prior linked-read time. |
| Shadow, status organization, CLI, MCP, direct provider or library, judge and probe helper | Existing execution. No circuit lookup, update or probe. |
| `run_eval` in `server/agent_routes.py`, `job_decision` in `server/app.py`, drafts, proposed tests, calibration, probes, behaviour and written runs | Existing case workers and serial calls per case. No helper or circuit access, even if the same upstream is open. |
| `server/connection_routes.py`'s `_checked` | Existing leaf call inside `measuring()` and `check:<id>`. A check of a connection is distinct from a `check` composite. |

Require the positive serving scope, `RUN.get() is None` and no evaluation budget.
Checking `waiting_run()` alone misses the last row.
Test the set of active handlers against `server/shared.py`'s `DECIDES` and explicitly
exclude `NOT_CALLERS`. A model-work slot alone covers both sets. Clear the new settings
in `tests/conftest.py` alongside the other provider settings.
Assert both directions with a spy that fails on *any* forbidden access. Run each
excluded path while a live probe is held and send its own failures before a successful
live call. Neither side may change the other's circuit state. Deployment budgets remain
shared, so give both paths enough budget for this isolation test.

**Implement the dispatcher in `providers/`.** Use this order for each slot.

1. Obtain the active batch membership from `providers/batch.py`. If any leaf belongs to a real
   group, is local or has canned examples, keep the slot serial. A batch-capable
   ungrouped leaf is eligible. A repeated LLM already has `batch_key() is None`.
   Keep circuit admission at actual remote senders including serial and batch senders.
   Never count a cache hit, local answer or fixture as an upstream observation.
2. Make an immutable descriptor for each intentional draw in member and run order.
   Split `AgentProvider.answer_once` and `LlmProvider.answer_batch` into shared preparation,
   transport and parsing functions. Keep the existing public entry points. On the
   coordinator resolve each draw's `live()` or `configured_model()` and origin, apply
   `_secure`, allow-list, public-only client and minimum-field rules, check
   `OVER_QUOTA` and remaining time, and validate the request. Never pair a token with
   another endpoint. Keep OIDC resolution in the request context. No input, credential,
   header or URL in a descriptor's representation.
3. At the start of a pair acquire one idle helper without waiting. No helper means
   execute serially from this boundary. Admit A before B, run 0 before 1, on the
   coordinator. Refuse an expired or open call before `charge()`. Use the existing
   `CallBudget.acquire` and `AuditStore.consume_call` once for each sendable draw, in that
   order, with the original tenant, local day and provider type. Never charge `check`
   as a third type. Recheck the clock after a credential, count or quota alert. A busy
   counter fails the draw as `unavailable`. A refusal at one limit rolls back the other.
   Never hold a transaction, worker-pool lock or circuit lock while awaiting I/O.
4. On the coordinator allocate an agent's header once at handoff under `running(i)`
   and, for B, `checking()`. Use the existing `upstream_key(slot)`. Copying context
   alone aliases the mutable `_Scope.draws` dictionary. Only the coordinator advances it.
   Give the helper a fresh `copy_context()` carrying tenancy, trace parent, fail points,
   clock and absolute deadline. Install each draw's private meter on its execution
   thread and reset it in `finally`. Match the same meter when parsing on the caller.
   Never re-enter one copy concurrently. Keep the schema, local rules and pattern
   checks on the caller. A thread's CPU deadline in `core/patterns.py` cannot be used on
   another thread. Mask it for transport-only work without granting a new CPU budget.
5. Run the first transport on the helper and the second on the caller. Wrap each in
   `sending()` once and retain `post_json`'s one 429/529 retry, header reuse, backoff,
   deadline clamp and `upstream.provider.before/after` points. Recheck time in the
   worker before entering `sending`. Keep a committed count if the clock has just
   expired, with no metered call. Parse, validate, meter the response and calibrate
   per draw before reducing. A cross-member pair admits B0 only if A has a usable
   result from earlier pairs or its last draw was admitted. Do not poll A's future
   to make that choice. Join before B1. On A's total failure discard B0's content.
6. Settle started calls in `finally`, including client disconnect, drain and unexpected
   exceptions. Cancel only work still waiting. Never retry a possibly submitted job inline.
   Use timed waits against the shared remaining time and drain, with the transport's
   own bounded completion as the backstop. A future timeout cannot kill a thread.
   No started call may outlive its slot or update usage after recording. Release the
   context, inputs and credentials before reusing a worker. Propagate programming errors
   after cleanup. Keep `parallel_map` for case-level work. Its pool per invocation and
   cancellation on the first exception are unsuitable for nested draws.

Set the helper and outbound limits from the ADR in `server/capacity.py` and
`server/app.py`. Verify `providers/http.py`'s `size_pools` covers shared, proxy and
`providers/reach.py` public connections, including the DNS name limit and the
existing `LOOKUP_THREADS` multiple for resolver threads.
Bound submissions before starting a helper, return permits on every exit, stop taking
work at shutdown and drain before closing clients. Cover lazy startup where there is no
ASGI lifespan. Preserve `ModelWork` admission, organization shares, reserved CDS slots,
pre-rate-limit 503s and `longest_call`. Width one creates no helper. A check of the
formula matched today's `most_calls` at width one on 493,520 legal thread/slot pairs.
Enumerating 398,830 load mixes (slots 1–64 and slots off with 40 threads, both widths)
attained the expected bounds. A load test is still required.

## 5. Add a breaker independently of width

### Offline state machine

The first experiment in [availability.py](../../src/mendari/providers/availability.py)
had no serving constructor or enablement setting. An explicit test caller
constructs the table, obtains a permit before a simulated charge, enters
`Permit.transport` at the logical send and calls `accept` only on a validated
response. Unsent quota refusals never enter the transport. A metered call
can encounter a pool refusal before its attempt clock starts. It still
counts as a send and makes a mixed result inconclusive. The fixture retains
no endpoint, provider body, user input or exception in the table.

[Transport tests](../../tests/test_provider_availability.py) use both HTTPX
mock responses and HTTP Core's real HTTP/1.1 implementation over in-memory
streams. An early failure followed by a slow close remains early. The
observer timestamps the underlying operation and requires the same failure
at the transport boundary. A different error during cleanup invalidates that
timeout. A shortened decision deadline or drain, including equality, is
neutral. The observer retains only final-attempt timeout evidence and the
attempt count. An evaluation masks it.

[Circuit tests](../../tests/test_provider_circuits.py) use synthetic time,
including noninteger expiry boundaries. They exercise repeated decision
identities, sibling outcomes, late completions, pre-send cancellation,
inconclusive probes, the 1,024-entry limit and a 32-caller race. Only one
caller acquired the probe. Refusal prevented the other 31 simulated sends.
The key input is an already resolved origin and a configured identity. A
real adapter must supply these after connection resolution. It must also
settle every helper and account for shared-batch results before closing a
decision window.

### Adapter trial on synthetic HTTP

The first [adapter tests](../../tests/test_provider_adapter_trial.py) connected
the experiment to the actual service and LLM providers by replacing their
preparation methods in the test. There was no operational switch. The first eight SQLite
cases failed without those bindings at `a8f567a9`. At `874b3cfd`, the
adapter, transport and circuit selection passed 136 checks, including
18 adapter cases on each of SQLite and direct Postgres.

- Three two-draw timeouts on distinct decisions produced six metered
  calls. The next request on the same origin consumed no quota. Changing
  origin allowed both draws. A single successful probe recovered the first
  service, and its refused sibling kept that decision from automating.
- The checker remained idle when the primary was refused. A refused
  checker kept the primary answer and prevented automation. Serial and
  paired draws produced the same counts and final ledger totals.
- A probe stopped by the organization quota left the next probe available.
  Retrying a 429 or 529 used one draw key and one charge. A metered pool
  failure or malformed answer restarted cooldown. A second organization
  and both measured-run modes left the first organization's probe intact.
- One valid answer in a shared LLM batch closed the circuit. An entirely
  invalid batch reopened it. Both probes recorded one priced call.

Review found that a close timeout could replace an unrelated read error.
Selecting one of several connection failures could also assign it the time
of a later attempt. At `0acbf8d8` an instrumented transport requires the
original timed operation and the matching terminal exception. HTTP Core
closes a failed TLS handshake before translating its error. The observer
treats that ambiguous interval as neutral. An unsent probe is available
again immediately, with the idle eviction interval starting at the later
of cooldown expiry and last activity. Seventeen cases failed before these
corrections. All 117 timing and circuit checks passed afterward.

These trials chose an eligible decision and used a fixed LLM endpoint.
They did not exercise server admission or telemetry.

### Serving circuit integration

The candidate at `7cb6a372` builds on `7de5180d`. The
[operations guide](../../docs/deploying-with-phi.md) describes the independent
switches and rollback. The server creates one bounded table per application
only with `MENDARI_PROVIDER_BREAKER=on`. It checks the matched method and
route template against `DECIDES` for installed and promoted agents. No
request header, manifest or provider response selects a circuit policy.
Each eligible decision binds its own window under the original deadline
and upstream scope. A reused provider holds no request or circuit state.

The adapters now admit the resolved destination before charging. They
keep the endpoint, credential and timeout together through dispatch. The
LLM key uses the alias in the prepared request and the agent key uses
the configured service id or the slot and variant under the agent id.
The coordinator settles each key once after the last helper joins and
the replies are validated, before a record can be retried. A timed-out
operation whose failure was replaced on the way out is inconclusive,
even if the replacement also says `timeout`.

The [control tests](../../tests/test_provider_controls.py) and adapter
tests exercise the production bindings with HTTPX mocks and synthetic
time. Removing the test bindings first left 18 SQLite adapter cases failing.
The final four-file selection below passed 171 tests locally on Python
3.12.12 with HTTPX 0.28.1, one pytest worker and socket connections blocked.

- At each width, three two-draw failures used six calls. Three committed
  replays and a blocked decision added zero calls. A shadow decision,
  direct use of the borrowed engine and a second application stayed
  independent. The first eligible request after 10 seconds made one call.
- An actual connection check and a one-case evaluation each sent two
  draws during cooldown. The deployment budget counted all ten calls.
  The next caller was still refused. Three CDS orders had three distinct
  windows, and replay entered none. FHIR, `$decide` and SMART used the
  recorded decision id.
- Two slots naming one service shared one streak. A probe remained
  exclusive while validation waited. Expiry during admission cost no
  count. Expiry after the count kept it without metering a send. One
  valid LLM batch share closed a probe with one charge, even when the
  first share was invalid.
- In each PHI mode the same five decisions had five slot counts, ten
  draws and eight HTTP attempts, including one retry. The seven distinct
  service keys and the test marker were absent from telemetry. A full
  table still counted one HTTP attempt and one cached share for a batch,
  with one `untracked` event.

```sh
env -i HOME="$HOME" PATH="$PATH" UV_PYTHON_DOWNLOADS=never \
  uv run --offline --frozen pytest -n0 -p no:cacheprovider -k 'not postgres' \
  tests/test_provider_availability.py tests/test_provider_circuits.py \
  tests/test_provider_adapter_trial.py tests/test_provider_controls.py
```

The extended offline selection passed 471 tests, including the four
files above, provider accounting, draw and settlement cases, mock Agent
and LLM calls, deadlines, signal combination, selected telemetry canaries
and service-level checks. The repository's changed-line calculation
against `7de5180d` found 195 of 195 statements and 54 of 54 branches
covered. The complete suite and its package coverage floors, PostgreSQL,
PgBouncer, real sockets, the large quota matrix, process loss, multi-replica
load and live service behavior remain outside this result. No live trial,
deployment or release ran.

### Integrated provider checks

In the follow-up at `10d24667`, a credential that could not be encoded
locally still kept the previous serial usage accounting but did not start
a transport attempt. The next eligible request could probe immediately
after the credential was corrected. Tests at widths one and two first
reproduced the unwanted cooldown, then passed with the correction. The
focused run passed 259 tests. These used synthetic providers. Keep
`MENDARI_PROVIDER_DRAW_WIDTH=1` and `MENDARI_PROVIDER_BREAKER=off`
until the live comparison meets the acceptance conditions below.

### Integration requirements

1. **Classify time at its source.** Add an optional internal observer to
   `providers/http.py` for the live provider send only. In `_post_once`, retain the
   attempted timeout, the decision's absolute bound and `_Attempt.began` (pool acquired,
   or the existing test-client fallback). A full timeout requires a started attempt,
   a timeout outcome, elapsed time at least the configured timeout and its own end
   strictly before the decision and drain ends. Recheck the drain at exit. An early
   exception, ambiguous cause or tie is neutral. Never parse error text. Settle only the
   final attempt of `_posted`. The observer never changes the error returned by `_failed`.
   Pool or lookup exhaustion, a failed local proxy, an unreadable credential, budget
   waits, 429/529, 4xx/5xx, malformed answers and a deadline spent on linked reads cannot
   trip the breaker. A 429 followed by a valid answer is one success.
2. **Partition and bound the table.** In a new `providers/availability.py`, key an
   app-owned table by a process-keyed digest of length-framed fields. Use the verified
   organization (`DEFAULT_ORG` only in open mode when unset), provider type,
   `origin_of` of the resolved endpoint, effective configured attempt timeout
   and the ADR's configured identity. Denied or
   malformed endpoints keep their own errors. Never retain raw URLs, paths, tokens,
   payloads, exceptions or response ids. Same-origin routes with the same service
   identity and timeout share health. A two-second synthetic response must
   remain available to a 30-second configuration when the one-second
   configuration has timed out. Test distinct aliases, services, organizations, ports and a
   changed connection. Bound the table to 1,024 entries. Reclaim idle closed entries
   after 60 s and inactive expired open entries after a further 60 s. Never evict
   an in-flight entry or a live probe. At capacity, let an untracked key use normal
   service with all other limits intact and emit one `untracked` event per decision/key.
3. **Admit and finalize on the coordinator.** With a short lock, return an entry
   identity, generation and grant on the first eligible draw per decision/key. Cache
   grants and denials only in this decision. A closed grant covers its draws. A probe
   grant permits exactly one real call, even for a repeated member. Skip the others
   through the ordinary error reducer without a count or a replacement answer. Use
   `provider_unavailable`, never a fabricated timeout or a deployment cut. Process
   final observations once at the end of the provider loop, before any record retry.
   Any valid reply wins, including an answered share of a batch. Otherwise all sent
   calls must have timed out in full to count once. Ignore skipped draws.
4. **Test the state machine.** Use `core.clock.monotonic`. Under the same lock,
   discard samples at age 60 s or older. Keep up to three distinct decision digests
   and their first qualifying completion times. Duplicate failures never extend the
   window. Success clears the streak. Open at three. At exactly 10 s the first caller
   claims the probe. Finalize concurrent decisions in lock order and ignore stale
   grants after transition or replacement. Release references and settle probes even
   on deadline, cancellation, rejected charge and exception. A pre-send refusal
   restores eligibility for the next decision, a failed send restarts cooldown, a
   success clears it. A process restart clears all state. Do no I/O under the lock.

Use a fake clock and barriers in new `tests/test_provider_availability.py`. Make a
stream take the full timeout after its attempt clock starts. Compare an early
`ReadTimeout` and the same stream under a shorter decision deadline. Only the first
qualifies. One decision with ten full timeouts on one key contributes one failure.
Two more distinct failures open it. Race 32 callers directly at the breaker at
cooldown with the probe held open. Require one probe, 31 refusals, no budgets
consumed by refusals and no valid answer copied to siblings. Finish an old
successful call after opening, and an old timeout after recovery. Neither may change
the new state. Exercise the boundary on each side of both timers, expiry under churn,
a cancelled probe, restart, a quota-exhausted probe and a successful recovery. An open
primary leaves the primary question unanswered. An open checker prevents AUTO and
disputes proposals where it could have proposed. Local safety rules still run.

## 6. Acceptance before a live trial

Extend the tests below and add focused cases in `tests/test_provider_draws.py`.
Exercise defaults, repeat overlap only, checker overlap enabled, breaker only, and
both features together. Every check must pass.

### Draw order and identity

For live, unbatched draws with equal-duration successful calls, expect the following
round counts. One round is one draw or a joined pair. Only when checker overlap is
enabled can the first checker draw join the last unpaired primary draw.

| Draws | Width one | Width two, separate members | Width two, overlap allowed |
|---|---:|---:|---:|
| Repeat 3 | 3 | 2 | 2 |
| Check 1 + 1 | 2 | 2 | 1 |
| Check 2 + 3 | 5 | 3 | 3 |
| Check 3 + 3 | 6 | 4 | 3 |
| Check 5 + 5 | 10 | 6 | 5 |

Reverse completion and permute scripted faults for agent/agent, agent/LLM, LLM/agent
and LLM/LLM. With room for every draw at width two and overlap enabled, a 5 + 5
check must make ten logical draws in five pairs, with a peak of two. For two agents,
compare ten distinct keys to `derive(scope, slot, purpose, run, draw)`.
Also make two asks in the same scope to
exercise a nonzero draw number. Retry a 429 or 529 with the identical agent key and
one charge. Retake an expired claim with identical keys, replay a committed decision
with zero sends, and keep distinct keys across CDS parts. Include
`test_agent_provider.py`, `test_idempotency_routes.py` and `test_retry_contract.py`.

### Evidence and notes

Reproduce section 1's draft and action cases. Pin the first error on all-failed runs,
the earliest tied label, the least confident agreeing run after calibration and its
effective model, evidence and reported distribution. Test agreement and disagreement
on deciding and incidental questions, a different service version in a losing draw,
an absent first text, and a checker that fails with and without proposal capability.
Compare ordered proposals, deduplication, disputes, `Checked`, caps and operating-point
replay. Force a hold during I/O and rebuild without a new send. Check returned and
recorded outcomes, release states, sorted `output.held` before `action.proposed`, note
contents and hashes, answer commitment and `audit verify --notes` under off, hash and
encrypt. AUTO and BLOCK expose no drafts. Include `test_caps_together.py`,
`test_agent_outputs.py`, `test_held_texts.py`, `test_notes.py` and `test_stops_moved.py`.

### Spend and quotas

Repeat section 1's limit matrix at width two. On both databases race two organizations
for the last deployment count and multiple decisions for one quota. Within a decision
the earliest eligible draw wins. Across decisions the atomic transaction decides.
Check decision/principal counts once, provider budget and organization quota together,
reached alert once per crossing, day rollover, busy store, expiry after charge, absent
prices, batch ownership, unrecorded usage and lost COMMIT replies. Include
`test_limits.py`, `test_usage_ledger.py`, `test_usage_counted_once.py`, `test_store_busy.py`
and `test_property_accounting.py`.

### Time and admission

For three independent 20 ms replies and 45 ms left, reproduce section 1's serial review.
At width two, advance the test clock once for the first pair, then once for the last
draw. Require three agreements at 40 ms. With less than one reply left, grant no extra
time. Verify drains, linked reads, slow chunks, retry delay, no oversubmission, no leaked
permits, helper reuse across tenants and no active draw after request teardown. Include
`test_decision_deadline.py`, `test_bounded_budget.py`, `test_capacity.py`,
`test_outbound_connections.py`, `test_bounded_waits.py` and `test_stop.py`.

### Evaluation isolation and cut runs

Diff the same fixture with flags off and on, including a circuit already open. Scripted
replies must give identical ledger bytes, model indexes, case order, outcomes, cost,
errors and `result_sha256`. Compare `run.calibration`, `run.second_signal` and
`run.operating_point` separately where the harness emits them. Allow volatile run ids,
times and measured latency. A stored job builds its own run block from joined slices.
Preserve its shape and case scope `eval:<job>:<index>` across resumption. Reproduce
the offline control and the direct evaluation with one and eight workers.

Retain the eight-worker ceiling for remote HTTP evaluations, `eval_<type>` quotas and
shared deployment budgets, `agents_side_only`, account pacing, patience, `fits`,
`paid_before` and cut counts. A cut evaluation saves no report. A slice keeps completed
cases only, accounts for calls in a dropped case and gives back only the eligible
account refusal on the day it was counted, even after midnight. Include
`test_figures_are_runs.py`, `test_agents_side.py`, `test_account_pace.py`,
`test_rate_limit_cost.py`, `test_cut_evaluations.py`, `test_store_jobs.py` and
`test_job_steps.py`.

### Metrics and integration

**Observe without changing existing counts.** In `core/telemetry.py` keep one provider
span and `mendari.provider.calls` count per asked slot, including an evaluation's. Keep
the live decision count limited to recorded work. Preserve `provider_errors = len(errors)`
and the existing availability denominator. Propose three live counters under
`mendari.provider`. Count `draws` once per logical remote draw with a bounded result
(including refusal or batch hit), `attempts` once per HTTP attempt at the transport,
and `breaker` once per event (open, refused, probe, reopen, close, untracked). Use
allow-listed enum labels only. Keep slot and variant bucketing with the existing agent
cap. Never emit keys, service URLs, models, arguments, notes, remote bodies, organization
labels or exception messages on metrics. Keep trace injection on each send. Extend
`test_telemetry_canary.py`'s instrument inventory, run it in all PHI modes with sibling
and reused workers, and run `test_telemetry_contract.py`, `test_slo.py` and
`test_monitoring.py`. Check the disabled path with no listener.

**Run the repository gates.** Add modules to `tests/support/fuzz_inventory.py`. Check clocks,
bounded waits, fail points, import contracts, DCO, vocabulary, the public tree, docs
navigation and strict build. Keep the existing writer pins, schema marks, coverage,
mutation, chain-lock and round-trip budgets. Run the full SQLite and isolated Postgres
suites, the browser suite, simulator, direct and PgBouncer round trips, and the
0/1/5 ms chain benchmarks per `CLAUDE.md`. Report throughput, p50, time under lock,
CI minutes and flakes. Require two independent implementation reviews before merging.

## 7. Trial, decision and rollback

1. Run the implemented path against the same fakes, with real admission and recording.
   Repeat with skewed delays, stalled counters and one slow organization. Hold a
   helper and its sibling at barriers to prove concurrency without a wall-time assertion
   in CI. Run the standard's 60 s load test at twice measured capacity. Keep its
   rejection, liveness, review and hold bounds. Report the second organization's p99
   alone and under load, helper high-water mark, CPU, memory, outbound connections and
   pool refusals. The existing tenant-latency gap remains an independent gate.
2. Only after approval, compare on a live test upstream with synthetic labelled inputs.
   Interleave serial, width two, breaker only and both, using the same agent digest,
   configuration, dataset, deadlines and request mix. Use distinct decision scopes
   between arms to avoid hitting a response cache. Record the model versions actually
   returned. Measure recovery against controlled faults only where the service owner
   permits them. Keep this outside `mendari eval` and all published results.
3. Bound the experiment before sending. For example, 20 cases per arm across repeat 3,
   check 1 + 1 and check 3 + 3 mean at most `20 × 4 × (3 + 2 + 6) = 880` logical calls
   and 1,760 HTTP attempts with one retry each. Include warmup and recovery requests in
   the owner's total or cut the sample. Use conservative token and price bounds for
   every attempt. Stop if spend cannot be bounded, any limit is met, health degrades or
   an invariant fails. This example grants no authority to spend.
4. Report paired outcome changes and their causes, including newly automated cases
   reviewed against labels, wrong automated / labelled and wrong automated / automated
   with distinct denominators, critical cases automated, review and abstain counts,
   provider errors, unclipped and clipped timeouts, refusals and time to recovery.
   Give p50/p95/p99 with sample sizes, calls, retries, tokens, priced and unknown costs
   and cost per additional correct automation where defined. Show uncertainty and
   inconclusive cells. A small trial establishes feasibility only.
5. Proceed only within the owner's predeclared tolerances and with zero invariant
   failures. Document the settings, measured tradeoffs, compatibility and limitations
   before activation. Roll back by disabling checker overlap, returning width to one
   and disabling the breaker independently or together. Drain old workers and restart
   to clear process state. Recheck serial calls, budgets, audit and the offline control.
   Never replay paid traffic to roll back. No migration or change of release status
   follows from this plan.
