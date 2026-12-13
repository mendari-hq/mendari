# Four-arm offline serving rehearsal

On 2026-12-13 the synthetic run on base `4555347f40ec726c6c34b7c7bc2e9125c9b16f3a`
made 132 distinct REST decisions in temporary SQLite databases. No sockets opened
and no money was spent. This is a test of the measurement path. The fixed script
cannot estimate upstream reliability, latency or safety.

## Paired outcomes

Each shape had the same **10 labelled cases per arm**, including two critical cases.
One extra warmup per arm counted toward resource use. The paired outcomes were
identical across repeat 3, check 1+1 and check 3+3. A correct automation requires
both labels to match, including the urgent flag.

| Arm | Automated | Wrong / labelled | Wrong / automated | Critical automated | Review | Abstain |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Serial | 6 | 2/10 | 2/6 | 1/2 | 1 | 3 |
| Width 2 | 6 | 2/10 | 2/6 | 1/2 | 1 | 3 |
| Circuit only | 4 | 1/10 | 1/4 | 0/2 | 2 | 4 |
| Both | 4 | 1/10 | 1/4 | 0/2 | 2 | 4 |

Width alone changed no outcome. Three consecutive timed-out decisions opened
each enabled circuit. Its refusal on `ex-06` lost one correct automation to
abstention. Ten simulated seconds after opening, the single successful probe
on `ex-11` closed the circuit. The missing confirmations sent that case to review,
avoiding a wrong automation on a critical case. Normal draws resumed on `ex-12`.
The misroute on `ex-04` remained automated in every arm. Nothing became newly
automated, so cost per additional correct automation is undefined.

## Endpoint and accounting evidence

The timer spans the in-process POST to `/api/agents/clinic/repeat-trial/decide`,
including admission, policy, recording and the response. Provider timeouts and
cooldown use a separate simulated clock. Times below are wall milliseconds,
with nearest ranks over **n = 10 per row**. Both tail ranks select the maximum.
The final column is the median of matched differences from serial. A single
scripted pass leaves any latency comparison inconclusive.

| Shape | Arm | Charges | Attempts | Priced | Unknown | Question errors | Refused draws | p50 | p95 | p99 | Paired Δ p50 |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 3 | serial | 33 | 36 | 24 | 9 | 6 | 0 | 7.097 | 17.767 | 17.767 | — |
| 3 | width2 | 33 | 36 | 24 | 9 | 6 | 0 | 7.223 | 10.776 | 10.776 | -2.081 |
| 3 | circuit | 28 | 31 | 19 | 9 | 8 | 5 | 7.752 | 18.66 | 18.66 | -1.292 |
| 3 | both | 28 | 31 | 19 | 9 | 8 | 5 | 7.643 | 22.273 | 22.273 | -0.814 |
| 1+1 | serial | 19 | 21 | 16 | 3 | 6 | 0 | 4.554 | 12.454 | 12.454 | — |
| 1+1 | width2 | 19 | 21 | 16 | 3 | 6 | 0 | 5.243 | 10.999 | 10.999 | -0.186 |
| 1+1 | circuit | 16 | 18 | 13 | 3 | 10 | 2 | 4.738 | 9.097 | 9.097 | -0.404 |
| 1+1 | both | 16 | 18 | 13 | 3 | 10 | 2 | 5.346 | 10.663 | 10.663 | -0.712 |
| 3+3 | serial | 57 | 63 | 48 | 9 | 6 | 0 | 8.345 | 44.666 | 44.666 | — |
| 3+3 | width2 | 57 | 63 | 48 | 9 | 6 | 0 | 11.718 | 18.425 | 18.425 | 1.163 |
| 3+3 | circuit | 46 | 52 | 37 | 9 | 10 | 8 | 4.955 | 17.895 | 17.895 | -2.469 |
| 3+3 | both | 46 | 52 | 37 | 9 | 10 | 8 | 13.724 | 16.837 | 16.837 | -0.688 |

All 314 priced mock calls returned service version `2.1.0`, model
`synthetic-reader-1`, 10 input tokens, 5 output tokens and 1,000 microdollars
each. That totals 3,140 input tokens, 1,570 output tokens and 314,000 priced
microdollars. The 84 full timeouts had unknown usage, leaving every arm's total
cost unknown. No timeout was clipped. The 44 HTTP 429 retries reused the original
draw keys, giving 442 attempts for 398 logical charges. The circuit sees one
service identity across the primary and checker. A failed primary skips its
checker, while a probe permits one draw across both members.

The shared worst case was `4 × 11 × (3 + 2 + 6) = 484` charges, 968 attempts
with one retry each, 9,680 input tokens, 4,840 output tokens and 968,000
microdollars. The 442 attempts reserved 4,420 input tokens, 2,210 output tokens
and 442,000 microdollars, including full reservations for retries and timeouts.
All figures include warmups except paired outcomes and endpoint latency.

## Reproduction

In a clean, single-worker Python test process with this checkout's `src` first,
use the following synthetic limits. The harness accepts no target or live mode.

```python
from tests.support.provider_trial import Attempt, Limits, run

report = run(
    Limits(charges=484, attempts=968, input_tokens=9_680, output_tokens=4_840, microusd=968_000),
    attempt=Attempt(input_tokens=10, output_tokens=5, microusd=1_000),
    shapes=("3", "1+1", "3+3"),
)
```

The harness reuses the repeat REST trial's scaffold and its labelled examples,
rotates arm order for each case and checks the same digest and input hash within
each matched set. Every app uses a 30-second decision deadline and one-second
attempt timeout. The width-two warmup pairs meet at a barrier where repeats apply.
The controls in `tests/test_provider_trial.py` include a missing budget, one-unit
shortfalls, unpriced and over-limit responses, version drift and reused identities.

Any upstream trial still needs owner-provided targets, explicit spending and
token limits, acceptance tolerances and separate approval for controlled faults.
The load, isolation and real-upstream gates in the plan remain open.
