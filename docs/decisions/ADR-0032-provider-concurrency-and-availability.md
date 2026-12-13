# ADR-0032: Provider concurrency and availability

## Status

Proposed, 2026-12-12. This is the provider work reserved by
[ADR-0031](ADR-0031-instruments-clock-simulation-and-telemetry.md). Independent review
approved characterization first, then a repeat-only trial after the accounting and
consensus checks. The local candidate implements the repeat experiment under
`MENDARI_PROVIDER_DRAW_WIDTH`. Width one remains the default. Speculative
checks and breaker activation remain deferred. The measurements
in `notes/plans/provider-concurrency-and-availability.md` use synthetic inputs and in-process
fakes. A trial with a live upstream still needs the owner's approval.

## Context

One decision has one deadline. A linked FHIR read may have spent some of it before the
providers start. At width one `providers/repeat.py` asks an agent or LLM two to five times in turn.
`providers/check.py` waits for the first member to answer before asking the second. Either
member may repeat, so one slot can make ten calls, each with its own possible HTTP retry.
The existing evaluation workers overlap **cases**. They do nothing for a caller waiting for
one decision.

In a local trial with two agent members each asked three times, the median decision took
1.47 ms with immediate replies and 134.61 ms with a requested 20 ms wait per reply.
Overlapping pairs of the same individual calls outside the decision reduced their median
elapsed time from 133.95 to 71.69 ms. That experiment isolates waiting. It leaves the cost
of admission, the audit write, load on a real service and the effect on automation open.

The subsequent exercise used the real request guard, counter transactions,
recording and committed retries with an in-process synthetic service. For
two three-run members at 20 ms per call the median fell from 160.4 ms to
109.9 ms. The 95th percentile rose from 216.9 ms to 288.3 ms on that shared
host. With immediate replies the paired median saving was negative for
every shape. The evidence supports keeping the experiment opt-in.

**Both changes can alter outcomes.** With 45 ms left and three 20 ms replies, serial calls
can lose the third answer. Two at a time could get three agreements and permit automation.
They could also reach a rate limit or uncover a disagreement. An open circuit can refuse
a call that would have succeeded. Starting a checker early can disclose the selected fields
to a second service and incur a charge even when the first fails. The deployment
controls timing. The rules for combining answers remain those in
[manifest section 14](../spec/agent-manifest.md#14-a-calibrated-confidence-and-a-second-signal).

## Proposed decision

### 1. Activate only around a served decision

Default to width one with the breaker disabled. Give the deployment independent
controls for the width of a decision (one or two initially), permission to overlap the two
members of a check, and the breaker. An agent, a request and a model response cannot turn
them on. Width one retains the primary-first check. Enabling repeats alone still waits for
the primary member's result before starting the checker.

The server supplies the execution policy to its installed and promoted decisions. Activate
it for one non-shadow caller decision in `server/shared.py`'s `DECIDES`, including each
decision of a CDS request, inside the existing deadline, batching and upstream scope.
Exclude the configured status organization. Use a fresh context for each decision, even
when the server reuses a `Decision` or provider. Absent this explicit policy, use the
existing path. This leaves the CLI, MCP, direct library use and standalone HTTP calls alone.

**Any `providers.base.RUN` disables both features**, including reading, learning from or
probing a circuit. This includes `measuring(waits=False)` for a connection check, which
can borrow the very leaves that serve live decisions. Also exclude evaluation budgets.
Keep the existing evaluation, job, probe, calibration, written grading and behaviour-test
paths. A short outage during a run must never turn the remaining dataset into instant
failures. A run's scores describe that run's serial draws. Measure the live scheduling
effect separately.

### 2. Admit in order and overlap only remote calls

Keep the outer slot loop in manifest order. Within one slot, number the primary's runs
from zero, then the checker's from zero. A single call has run zero. Flatten these into
one ordered list of at most ten draws. Reuse the same repetition and check reducers for
every width. A check never starts another pool. There is no majority shortcut, replacement
draw, model fallback or additional retry.

At width two, process adjacent pairs, joining each pair before the next. A pair may cross
the member boundary only with permission to overlap a check. If all primary draws
failed at admission or in earlier pairs, skip the checker. At most its first draw can
be speculative. Never consult completion order to decide which calls to start.
For example, two members of three runs each can use `(A0,A1) (A2,B0) (B1,B2)`. If all of
A fails, settle B0 if started and never start B1 or B2. An expected error is the indexed
result of its draw. A fast failure must not cancel a sibling needed by the reducer.

The deciding thread does preflight, resolves the actual connection and its own credential,
enforces the existing destination, field and size rules, checks time and admits each call
in logical order. It can hand the first send to one helper while it prepares and sends
the second. No worker may compete for the last quota unit, open a counter transaction,
run local rules, apply policy or append an event. Recheck the original absolute deadline
and the process drain before charging and sending. Each HTTP attempt, retry delay and
read keeps [ADR-0029](ADR-0029-every-wait-is-bounded.md)'s bounds. Keep local rules on
the deciding thread even after the deadline. The audit write retains its separate bounds.

Keep the whole slot serial if any member is local, can fall back to canned answers,
or participates in a shared batch. Canned answers are read once and claim no
agreement. Repeated LLMs never batch. An ordinary shared batch keeps its lazy first
sender, one charge and one usage owner, and independent errors per member. A cached
result is never another call or circuit observation.

Each admitted decision can use at most one helper. With `S` work slots, `C` reserved for
CDS, width `W` and `E = EVAL_WORKERS`, size each outbound pool for
`(S - C) × max(E, W) + C × W` calls. With the slot bound off, use
`threads × max(E, W)`. At the defaults, width two raises 228 to 232. The helper limit is
`S`, or the thread count when the bound is off, and zero at width one. No helper takes
a route thread or a second work slot. Keep the slot and its organization share until all
started work has ended. If no helper is ready, run that pair serially before either draw
starts. Never enqueue a backlog or abandon a billable call at a future's timeout.

The first experiment keeps the primary and checker in separate phases.
Even with speculative dispatch disabled, an existing batched request can
already include a later member's selected fields. Document that distinction
and require separate approval for any new disclosure to a checker.

### 3. Preserve identity, accounting and the evidence for the decision

Use [ADR-0037](ADR-0037-the-retry-contract.md)'s existing key bytes. Allocate each
agent-service key on the deciding thread in the existing scope, with the original slot,
`answer` or `check`, run index and next draw number. Pass the key with the send. An HTTP
retry reuses it. Record retries and a rebuild after a hold make no calls. A takeover
reuses the decision id and the same keys for corresponding draws. Upstream deduplication
still belongs to the service. LLM calls gain no new header or exactly-once promise.

Charge each admitted call once through `Provider.charge` and the existing atomic budget
and organization quota. A circuit or budget refusal never enters `sending`. That meter
counts a logical call, even if the transport then cannot connect. A retry inside
`post_json` is part of that one call. Preserve an already committed count followed by
expiry, separately from sends. Never refund a possibly sent call. Preserve the evaluation
job's own give-back rules.

Track each draw's metered usage independently of whether its answer can be used. Combine
it exactly once in logical order, retaining the existing summation order for each public
field. A sent call without a price makes the decision's total unknown. A fully priced
checker whose primary failed still contributed its tokens and price to usage. The slot
fails with the primary's code and contributes no answer, action, text or signal. The plan
identifies an existing difference for priced but invalid LLM answers that must be resolved
explicitly before rollout. A change to evaluation accounting would need its own review.

Account for the send even if a later batch member owns its only valid answer
and that member's primary fails preflight. An early canned return also keeps
the cost of any earlier live draw. Test both with a local contribution present.
When an unexpected exception escapes before recording, settle the known
unrecorded usage once. After recording has begun, use committed evidence or
a conclusive rollback. An uncertain commit must never be charged a second time
on the assumption that it failed. Keep a bounded record of any unresolved
settlement and preserve the existing claim and recovery rules.

For fixed inputs, admission decisions and indexed replies, completion order changes none
of the following.

- **Repeat.** The most frequent label wins, with ties going to the earliest successful run
  in logical order. Use the least confident agreeing run after calibration, earliest on a
  tie, including its distribution, provider identity, evidence and original reported
  distribution. Every failed run counts against agreement. If all fail, raise the first
  run's error. Preserve all caps, the first successful run's text and metadata, and
  distinct proposals in first-seen order. A proposal needs all runs to avoid dispute.
- **Check.** Only the primary supplies answers, reported distributions and proposals.
  Keep composite provenance, the checker's caps and nested checks, and the existing
  distinction between a checker that can propose and one that cannot. A failed checker
  records `<member>:<code>` per question. A checker able to propose that failed leaves
  every primary proposal disputed. When both can propose, agreement requires
  the same proposal on every applicable draw, with no refusal or dispute by
  either member. The union carried for a reviewer is insufficient proof.
  The rule applies to reads and drafts too. No composite member supplies written output.
- **Decision.** Preserve evidence and reason order, `Checked` counts and canned flags.
  Calibration, repeat and check caps precede the action and workflow caps. Holds and
  approvals are still checked at record time. Only the final result determines drafts,
  held text and action notes, the answer commitment and the record. Keep the existing
  sealing, hashing and erasure rules of [ADR-0027](ADR-0027-no-free-text-is-released-unread.md).

### 4. Open a circuit on repeated full timeouts

Keep a bounded table in the serving process. Partition by verified organization,
provider type, resolved origin, effective configured attempt timeout and
configured model or service identity. Resolve an
organization's connection before choosing a key. Use the requested LLM model, or the
agent id and service id (slot and variant if unnamed). Keep only opaque keys. A change
of response model, reported version or token leaves the circuit unchanged. Failures
cannot open a circuit for a different organization, model, timeout or origin. Deployment
budgets remain shared.

Consult the circuit before the daily count. Pin the admission for that upstream for the
decision, so a sibling's timing cannot trip it underneath another run. Finish one
observation per upstream after all slots have settled. For review, try these values.

| State | Admission and transition |
|---|---|
| Closed | Allow calls. Three distinct timed-out decisions within 60 seconds since the last success open the circuit for 10 seconds. |
| Open | Refuse without a charge or send, using the existing `ProviderError("provider_unavailable")`. The first eligible draw after cooldown acquires the sole probe under a short lock. |
| Half-open | Admit just that one ordinary call with its existing retry policy. Refuse other draws, including siblings. A valid answer closes the circuit. A failed or inconclusive send reopens it for the cooldown. A probe refused before sending releases its claim for the next decision. |

Count a timeout only when the final HTTP attempt actually ran through its own full time,
with neither the decision deadline nor a drain shortening it. A generic `timeout` code
does not prove this. A valid answer resets the failure streak. Otherwise require at
least one sent call and every sent call to have ended in a qualifying timeout. Other
observations are neutral in the closed state, including local resource and credential
failures, quota refusals, malformed replies, rate limits, overload statuses and shortened
attempts. Rejections never extend the cooldown. Use the engine's monotonic clock, a
generation on each transition to ignore stale completions and a bounded expiry policy.
Process restarts forget history. Replicas can each send a probe.

### 5. Measure each quantity in its own unit

Keep `mendari.provider.calls` and its span per slot. A returned partial check or repeat
can be `ok` on that span. Daily availability counts recorded decisions with no question
errors. A repeat can lose a draw, add a cap and still have no such errors. Keep both
definitions. Count draws, HTTP attempts and circuit events separately with fixed
low-cardinality values under [ADR-0031](ADR-0031-instruments-clock-simulation-and-telemetry.md).
Never label them with an origin, key, credential, user content or remote error detail.

## Consequences and alternatives

This proposal keeps scheduling and circuit state in `providers/`. The original
providers-only outline also needs narrow integration for explicit live scope, pool sizing,
accounting and telemetry. Inferring live traffic from a URL or a missing evaluation
budget would include calls made for other purposes. A pool per member would multiply
threads and let completion order allocate scarce calls. A breaker on every HTTP error
would mistake local load and short deadlines for a slow service.

There is no proposed change to the manifest, policy thresholds, chain format, writer
marks or signed reports. The trade is extra simultaneous work and potentially more
spend for shorter waits. Serial fallback, a one-call recovery probe and traffic on
other instances limit the benefit. The owner decides whether that trade is worthwhile,
whether the second service may receive an early request, and which measured limits
justify activation. Either feature can be disabled independently for new decisions.
