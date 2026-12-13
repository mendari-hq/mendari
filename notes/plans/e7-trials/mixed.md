# E7 mixed ASGI control

On 2026-12-13 the [mounted SQLite fixture](mounted.md) with seeds 41 and
4101 completed one 100-offer cycle plus four probes. This checks request
correctness for [section 6](../e7-organization-data-and-scale.md#soak-and-interruption).
Capacity, request latency, isolation under pressure, soak and ADR-0041 row
14 remain open.

## Run offline

Use the locked environment at the repository root and one pytest worker.
On CPython 3.12.12, revision `b73f4ad9fa309bc2e7e2c993b0c391b9a832c9bd`
passed 28 mixed controls, 20 existing queue controls and ten selected
vocabulary and licence checks. Ruff and mypy passed on the three files.

```sh
uv sync --frozen --offline --no-python-downloads
env -i PATH="$PATH" .venv/bin/python -m pytest -n0 tests/test_e7_mixed.py tests/test_queue_read_evidence.py --tb=short
env -i PATH="$PATH" .venv/bin/python -m pytest -n0 tests/test_vocabulary.py tests/test_spdx.py -k 'vocabulary or e7_mixed' --tb=short
.venv/bin/ruff check tests/support/e7_mixed*.py tests/test_e7_mixed*.py
.venv/bin/ruff format --check tests/support/e7_mixed*.py tests/test_e7_mixed*.py
.venv/bin/mypy tests/support/e7_mixed*.py tests/test_e7_mixed*.py
```

## Worker contract

The parent owns isolation, local-only egress enforcement, resource limits
and timing policy. Give one disposable worker an untouched `Copy` inside
`trial.copy()` from `prepare(Recipe(200), "sqlite", limits=limits)`. Keep
its original private folder, target, queue, guard root, scenarios,
fingerprints and checks together. Never put them on a command line or
in an observation. No extra database, migration or service is needed.

```python
from time import monotonic_ns

from tests.support.e7_mixed import control_offers, mixed

offers = control_offers()
with mixed(clone, offers, clock_ns=monotonic_ns) as run:
    for offer in offers:
        observation = run.dispatch(offer)
    counts = run.finish()
```

On entry, `mixed` validates the finite offers, then runs the mounted
clean-environment check **before opening the copy or installing settings**.
Leave all `bench_data.SETTINGS` prefixes unset, including `MENDARI_*`.
The adapter checks private SQLite paths, repeats the full mounted image,
queue and signed-chain verification, then scopes `clone.settings()` and
the synthetic serving settings to the context. It checks readiness for
both stores and the agent, creates claims sessions with the existing
`_person` helper and checks their identities via `/api/auth/me`. Rate
limits are on. Principal and organization daily decision limits are 500.
The notice acknowledgement is off for the synthetic sessions.

Serving UTC is the later of the two fixture cuts, 2026-02-09 12:02:42 UTC.
The engine clock and SQLite reservation clock use that instant. The worker
recounts expired inputs, notes, written items, reservations and open tickets
before staging. All three starting reservations have expired by this cut.
The monotonic clock remains independent.

`dispatch` samples the caller's clock immediately before the ASGI send and
after the complete response read. It returns an [Observation](soak.md)
only after checking the response and effects. Setup and witness reads
are outside those timestamps. The adapter refuses duplicate, substituted
or missing slots. A failed request invalidates the trial. Call `finish()`
once inside the context to drain the logs, close the app and stores,
reopen read-only and verify the two chains, notes, signed heads, quotas
and committed rows. Only fixed integer counters leave this step.

## Observed counts

`control_offers()` selects minute 0 of the seed-41 plan with the exact
ratio 25/9 to obtain 100 slots. It appends the first live, queue, hold
and lift probes from minute 30. The ratio selects the population only.
The control runs serially without pacing, simulated elapsed time or
a scorer verdict. The scheduled owner split was 80 hot, 10 second,
5 small and 5 rotating. Owner 63 stayed empty.

| Operation | Offers | Evidence |
|---|---:|---|
| Decision | 60 | One canned fixture call each. Each committed a pending decision with the expected owner, actor, agent, encrypted input and answer commitment. |
| Queue | 15 | First 50 in priority, time and ID order. Checked the stored decision, inputs, feedback, followers, action arguments, drafts and 593 request-specific `input.read` events. |
| Review | 10 | One positive feedback write per distinct prepared decision, checked against its event and stored row. |
| Retry | 5 | Same key, fingerprint, principal, original ID and signed receipt. No new provider call, quota charge or decision. The encrypted replay explicitly marks unavailable evidence. |
| Proof | 5 | Full signed receipts checked against the original answer and pending receipt, owner, event and trusted log keys. |
| Registry | 5 | Site registrations checked against their owner, administrator, row hashes and `site.registered` events. |

The four additional probes accounted for one liveness response, 50 more
audited queue reads and two hold events for owner 64. The lift targeted
a distinct prepared hold so its success was independent of the hold probe.

| Cut | Engine events | Registry events |
|---|---:|---:|
| Mounted copy | 200 | 200 |
| Ready for dispatch | 230 | 200 |
| Reopened and verified | 945 | 205 |

Setup added six organizations, one deployment, one hold and 22 decisions.
The decisions supplied ten feedback targets, five committed keys, five
proof targets and two otherwise empty queues. The final engine increase
of 715 after setup comprises 60 decisions, ten ratings, 643 disclosures
and two hold changes. Signed heads covered 947 and 207 leaves.

Negative controls included a valid commit for another owner, a changed
queue recommendation with correct audits, a misattributed read, an
unavailable proof, a valid receipt for a different decision, a rewritten
key, an extra decision, lost feedback and damage to either chain.
These checks assume a single caller and exclusive access to a small
disposable copy. Concurrent writers, live jobs, faults under load,
external exports, PostgreSQL and network transport remain untested.

## Guarded command

The [one-command control](../../../scripts/bench_mixed.py) builds both
orderings twice, obtains an independently verified private copy, then
dispatches the 104 operations in a separate process. It refuses inherited
deployment settings, arbitrary database targets and unapproved sizes.
A clean checkout is required. Run the following from its root.

```sh
env -i PATH="$PATH" .venv/bin/python scripts/bench_mixed.py \
  --rss-mib 1024 --scratch-mib 2048 --reserve-mib 24576 --worker-seconds 300
```

The [recorded run](mixed-control-200.json) at `91524a75` reproduced
the counts above. The [independent comparison](../../../tests/support/mixed_control.py)
checks the declared offer list, every operation, owner, observation and
full-read completion, and a closed inventory of integer counters. The
parent also checks the source fingerprints and resource limits. All 21
outer controls passed. The interval captures this worker only. Its serial
elapsed values reflect no offered rate or clocked soak. Both qualification
flags remain false.
