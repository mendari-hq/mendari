# The late cure trial (`mendari-late-cure/1`)

Written on 2026-12-20, before any run. The code that reads the runs is
`tests/support/late_cure.py`; its hash is in every report, and a report made with other code is
refused. It ran on 2026-12-21: [the verdict](#the-verdict-atwork8-recommended-2026-12-21).

**The question.** Which setting, if any, keeps late refusals (a `503` after 100 ms) out of the CI
job `load` without losing work: the server as it ships, `MENDARI_MAX_DECISIONS=12`, or
`MENDARI_DECISIONS_AT_WORK=8`? The owner has decided that the default of `MENDARI_MAX_DECISIONS`
stays 32: 12 is here as the simpler rival, and to learn. No verdict changes a default or a limit,
and none says anything of isolation between organizations.

**Not known before it.** No CI run of 8 at work, of an agent that answers 300 ms late, or of
`two-5ms` under these arms has been kept. What is said below of their power rests on modelled arms.

## What the kept reports say

**The ordinary job, its last 200 reports**

| | Azure | AWS | Cloud unknown |
|---|---|---|---|
| Failed the late limit | 29 of 152 | 0 of 32 | 6 of 16 |

**The shipped arm by processor, 150 runs of four earlier trials.** 90 of them used
`--move-callers`, which makes more late refusals.

| Processor | Failed the late limit |
|---|---|
| EPYC 7763 | 16 of 21 |
| Xeon 8573C | 10 of 16 |
| Xeon 8370C | 1 of 2 |
| EPYC 9V74 | 5 of 45 |
| EPYC 9V45 | 1 of 35 |
| Xeon 6973P-C | 0 of 6 |
| Xeon 6975P-C (AWS) | 0 of 25 |

- **Ordinary load only:** shipped failed 8 of 16 runs on the first three processors and 1 of 44 on
  the rest.
- **Slow machines** are therefore those three, by name: 39 of the 150 runs (26%).
- **Why the matched cap trial could not tell:** 12 slots cut the refusals' p99 to 0.26 to 0.43 of
  shipped's in all 7 slow pairs, but its rule counted only pass or fail.
- **What nothing looks like:** `MENDARI_TURNS=1`, close to no change in this part, gave 0.81 to 1.14
  on slow machines. The log written once a turn, a real but weak change, gave 0.64 to 0.92.

## The rule

### Arms, jobs and order

One commit, and settings that exist: `shipped` (32 slots), `cap12` (`MENDARI_MAX_DECISIONS=12`)
and `atwork8` (32 slots and `MENDARI_DECISIONS_AT_WORK=8`).

**One job** is one runner and fifteen runs of the `overload` part alone, 60 s each, at the job's own
offer. `load_job`'s own functions judge each run.

| Block | Runs | Order |
|---|---|---|
| `install`, two pinned CPUs | 3 rounds of 3 arms | Each round moves the order on by one place, so each arm runs once in each place |
| `agent300`: `install`, the agent answers 300 ms later | 1 for each arm | The job's starting order |
| `two-5ms`, unpinned | 1 for each arm | The starting order reversed; last, so that a timeout costs only this |

The starting order is one of the six possible, by the repeat's number modulo 6.

**The machine** is written to `machine.json` before any arm runs: the processor's name, and the
cloud from `/sys/class/dmi/id/sys_vendor`. How slowly a run went never decides its group:

- **Slow:** the exact names `AMD EPYC 7763 64-Core Processor`, `INTEL(R) XEON(R) PLATINUM 8573C`
  and `Intel(R) Xeon(R) Platinum 8370C CPU @ 2.80GHz`.
- **Other Azure:** any other Azure machine, a processor not seen before included.
- **AWS:** the cloud's name says so, or says neither and the processor is exactly
  `Intel(R) Xeon(R) 6975P-C`. Nobody has seen what an AWS runner writes in `sys_vendor`. In the 180
  kept trial jobs, by each job log's own `Cloud:` line, all 37 on AWS had that processor and none of
  the 143 on Azure did.

### How many jobs

- Batch 1 is 42 jobs. If at least 11 are on slow machines, the trial ends there.
- If fewer are, batch 2 (42 jobs, same commit) runs and all 84 are read together. There is no third.
- Until that count is settled, the reader prints only the count of slow machines and how many
  machines have no known group. Runs write to files, not to the public log or summary.
- The verdict is refused while a batch it needs has no report among the folders given: a batch
  not downloaded is not a lost one. One that left no report at all makes the trial `undecided`, since
  it is over 10% of the jobs.
- Only first attempts are read, and only by the code they were made with.
- Under 11 slow jobs after batch 2: `undecided`.

### Lost and spoiled jobs

- **Spoiled:** the harness fell behind, a server ran with other limits than its arm's, the shipped
  overload refused nothing, or the order was wrong.
- **Lost:** a report is missing.
- A slow job lost or spoiled counts as "not better" in C1 and is left out elsewhere.
- Over 10% of all jobs lost or spoiled: `undecided`.
- An arm's run that ends in an error where shipped's did not counts as a failed run of that arm. It
  does not make the job lost.

### An arm HOLDS when all of these are true

"The late limit" is the job's own: at most 1 refusal in 1,000 over 100 ms, and none over 250 ms.

- **C0, the trial can tell.** Shipped fails the late limit in at least 5 of its slow `install` runs.
- **C1, primary.** For each slow job, the geometric mean of the arm's three refusal p99s over
  shipped's. The job is *better* if that is 2/3 or less. Better jobs must be as many as a fair coin
  gives at most 2.5% of the time (`late_refusal_pairs.shown`): 10 of 11, 12 of 15, 15 of 20.
- **C2, an absolute bar on the late limit,** `install` runs. The arm fails it in at most 1 in 15 of
  its slow runs (2 of 33, 4 of 60), 1 in 30 of its other Azure runs, and 1 AWS run in all.
- **C3, throughput,** `install`, every job on every cloud. For each job, the log of the arm's
  accepted decisions over shipped's, each summed over the three rounds. The mean less 2.1 standard
  errors must be at least 95%, and the plain mean at least 95% both on slow machines and on the rest.
- **C4, nothing newly broken,** all three shapes. No unrecorded decision, unverified chain, wrong
  answer or outcome not `AUTO` in a job and shape where shipped had none: one is enough to fail. And
  in each shape, the jobs where the arm alone did worse on the job's whole judgement must not be
  `shown` against those where shipped alone did. That covers probes, connections, unanswered
  requests and late refusals.
- **C5, forced waits,** `install`: at most 1% of the arm's accepted decisions, over all jobs.

### An arm DOES NOT HOLD when any one of these is true

- C0 is met and half or fewer of the slow jobs are better.
- It fails the late limit in 1 in 7 or more of its slow runs, or 1 in 10 or more of its other Azure
  runs.
- Its throughput's mean plus 2.1 standard errors is under 95%.
- C4 fails.
- Forced waits are over 1%.

**Anything else is UNDECIDED.**

### The two smaller shapes: KEEPS, LOSES or UNSETTLED

Each is read over all jobs:

- **Keeps:** mean throughput at least 95% of shipped's, the mean less 2.1 standard errors at least
  90%, and forced waits at most 1%.
- **Loses:** the mean plus 2.1 standard errors under 95%, or forced waits over 1%.
- **Unsettled:** otherwise.

### Which arm

1. Only an arm that holds and keeps both smaller shapes can be recommended.
2. If both arms qualify, `cap12`: it is simpler and needs no new code.
3. If `cap12` holds but loses with the 300 ms agent, and `atwork8` holds and keeps both, `atwork8`.
4. If an arm holds but loses a smaller shape: it cures `load`, and what it costs is said. Nothing is
   recommended.
5. If neither holds, that is said. The next idea needs a new rule.

**Prediction, written now:** `cap12` will lose with the 300 ms agent. One process then has 9 shared
slots (12 less the 3 kept for CDS Hooks), so at most 9 / 0.3 = 30 decisions a second, against
28 / 0.3 = 93 with 32 slots.

### What the verdicts mean

- **`undecided`:** not shown either way. No default changes, `atwork8` stays off, and the reader names
  each condition missed. It is not tried again under this rule: a new trial needs `/2`, with its
  reason written first.
- **`holds`:** not "never late". At the bar, the 95% upper limit on the arm's failure rate on slow
  machines is 18% (2 of 33) or 15% (4 of 60).
- **In every case** `MENDARI_MAX_DECISIONS` stays 32, no limit moves, and nothing is claimed about
  isolation between organizations.

## Where the rule left the reading open

Settled while the reader was written, before any run, each the stricter reading or the one the
rule's own reasons ask for:

- **Lost and spoiled go by block.** The rule puts `two-5ms` last "so that a timeout costs only
  this", so a job without its `two-5ms` reports is still read in `install`. The tenth of all jobs
  counts every job with *any* block lost or spoiled. "Not better" in C1 is for the `install` block.
- **A shipped run that ended in an error** loses its block, for both arms: nothing is left to compare.
- **An arm's run that ended in an error** is a failed run in C2 and C4 and makes its job not better in
  C1. Throughput is compared over the rounds the arm did leave a report of. Where it left none, the
  job is out of that mean.
- **A run a signal cut** (the step's own limit) is lost, not an error of its arm.
- **A machine whose names say no group** (no `machine.json`, or a cloud that is neither) is lost. It
  is not counted as slow.
- **"Where shipped had none" is read by kind:** a wrong answer of shipped's does not excuse an arm's
  unrecorded decision.
- **"Did worse on the whole judgement"** in `install` is more of the job's three runs failed. Lines
  that are the harness's are no arm's.
- **If `cap12` holds and is only unsettled in a smaller shape,** point 1 bars it, so `atwork8` is
  recommended if it holds and keeps both.
- **The job's own reader prints the count of slow machines and never a verdict,** even with 11 or more:
  one dispatch cannot tell whether it is the first. The verdict is read by hand from every dispatch.

## Changed before any run

`atwork8` first took its turn before sign-in where the key was known, so a replay or a refusal at
sign-in waited up to 1 s behind the decisions at work (1,009 and 1,005 ms, measured, against 5 and 4).
The load sends neither, so this trial could not have shown it. The turn is now taken once the request
is admitted. The local figures below for `atwork8` are from before that change.

Eleven pairs of 20 s compared the two forms on this Mac, whose load was 20 to 50, so they show little.
In the seven where the harness kept up in both, the refusals' p99 with the new form was 0.92 of the
old's (geometric mean, 0.59 to 1.29), and forced waits were fewer in all seven. In the ten that ran,
the refusals' median was longer in eight, by 1.5 times. That they cure alike is not shown.

**What this trial still cannot see:** how long a replay or a refusal at sign-in takes under any arm.
`tests/test_turns.py` holds that neither waits for a turn.

## Power

Each line is 4,000 simulated trials. Each redraws the machines from the 150 kept runs, takes paired
results from the same group of machine, loses 3% of jobs, and applies the batch rule and C0 to C3.

| The arm in truth | Holds | Undecided | Does not hold |
|---|---|---|---|
| `cap12`, its own kept pairs | **98.7%** | 1.3% | 0% |
| Cures: fails 1% of slow runs, p99 at 0.35 | **95.6%** | 4.3% | 0.1% |
| Cures: fails 2% | **90.8%** | 8.9% | 0.3% |
| Nearly cures: fails 5% | 66% | 30% | 4% |
| Fails 10% | 28% | 50% | 22% |
| Fails 20% | 2.0% | 21% | 77% |
| **Does nothing** (`MENDARI_TURNS=1` pairs, arms swapped at random) | **0 of 4,000** | 0.6% | 99.4% |
| Does nothing (log-writing pairs, swapped) | 0 of 4,000 | 0.5% | 99.5% |
| Helps a little (the log once a turn, as measured) | 0 of 4,000 | 0.7% | 99.3% |

**Throughput**, for an arm that otherwise cures (the 1% line):

| True throughput | 98% | 97% | 96% | 95% | 93% |
|---|---|---|---|---|---|
| Holds | 95% | 92% | 52% | 1.3% | 0% |

**Share of slow machines** (`cap12` pairs, 2,000 trials each; an arm that does nothing was never
accepted at any share):

| Slow share | 35% | 26% (as kept) | 20% | 15% | 12% |
|---|---|---|---|---|---|
| Holds | 99% | 99% | 96% | 74% | 44% |

Below 20% the loss goes to `undecided`, not to a wrong answer. Batch 1 has a median of 11 slow jobs
(5th to 95th percentile 6 to 16), so batch 2 is needed about 45% of the time.

**Smaller shapes**, assuming twice the noise of the kept `install` pairs that differ in nearly
nothing, 42 jobs:

| True throughput | 100% | 98% | 90% | 80% |
|---|---|---|---|---|
| Keeps | 99% | 93% | 0.4% | 0% |

**What changed to reach this.** The refusals' p99 replaced pass or fail as the primary measure.
Rounds went from 2 to 3: at a 5% true failure rate that raised acceptance from 73% to 85%, under
the first, looser bar. That bar allowed about 7 failures in 60 slow runs, and was tightened to 1 in
15.

**Limits of these figures**

- `atwork8` is modelled at a p99 ratio of 0.35. A local trial's medians gave 0.36 and 0.29.
- C4 and C5 are not simulated. The coin in C4 adds at most 2.5% false alarm for each shape.
- Forced waits were 3.7% and 3.9% in the local trial's two smaller shapes, on a busy Mac. If CI is
  similar, `atwork8` cures `load` and cannot be recommended. That is its likeliest way to fail.

## How it is run

1. **One job on this machine,** to see that the code works. The reader refuses it. It needs
   Mendari's own Postgres (`docker ps` first), and `--seconds` shortens it (read as spoiled):

   ```sh
   MENDARI_TEST_DATABASE_URL=postgresql://postgres:mendari-test@127.0.0.1:56432/mendari_test \
     uv run python -m tests.support.late_cure make 1 var/late-cure install agent300 two-5ms \
     --seconds 3
   uv run python -m tests.support.late_cure pilot var/late-cure
   ```

2. **One pilot job on GitHub,** under its own title and never read for a result:

   ```sh
   gh workflow run load.yml --ref BRANCH -f late_cure=pilot
   ```

   Its `Machine:` line should name a vendor and a group. A pilot sees one machine, Azure about 5 times
   in 6. If it was on AWS, run it again until one is on Azure: that vendor's name is needed to place
   the Azure machines that are not slow.

   Its last job says the machine, how many of the 15 reports were kept, each run's harness (each
   server's limits included) and the minutes. If the job takes over 26 minutes, or its runs are cut
   at 26, the `install` rounds become 2 (`BLOCKS`, and this page) and the simulation is run
   again before any batch.

3. **Batch 1, at a frozen commit.** No commit may change after it: the first dispatch under the
   title makes its commit the trial's.

   ```sh
   gh workflow run load.yml --ref BRANCH -f late_cure=batch
   ```

   About 20 to 24 minutes a job (1.2 to 1.3 minutes a kept `overload` run), some 17 runner-hours on
   standard runners, which cost nothing here. The ordinary `load` job runs beside it, so 43 jobs.

4. **Read the slow count alone,** from that run's last job. Under 11: the same command once more, on
   the same commit. The job also says how many machines have no known group. Each is a lost job, so
   more than 4 in a batch read alone, or 8 in the first of two, make the trial `undecided`: do not
   run a second then, and write `/2`.
5. **Read the verdict once,** and record it in [load-diagnostics.md](load-diagnostics.md) with every
   job's row, whatever it says. A dispatch run again, or a job, is not read.

   ```sh
   gh run list --workflow load.yml --event workflow_dispatch --limit 1000 \
     --json databaseId,displayTitle,event,headSha,number,status > dispatches.json
   gh run download RUN_ID --pattern 'late-cure-*' --dir reports/RUN_ID   # for each batch
   uv run python -m tests.support.late_cure read reports --dispatches dispatches.json
   ```

## The verdict: `atwork8` recommended (2026-12-21)

Read once, with `--dispatches`, from batch 1 alone: run 50730233081, 42 jobs at `c8f35a1c`, 12 of
them on slow machines (11 were enough), none lost and none spoiled. The trial is over: its rule
reads no further dispatch.

**What was decided on it.** `MENDARI_DECISIONS_AT_WORK` is 8 unless set, and 0 turns it off. The
owner decided that, not the verdict. `MENDARI_MAX_DECISIONS` stays 32 and `MENDARI_TURNS` stays off.

**What it does not say**

- Not "never late". The late limit failed in none of its 126 `install` runs. The 95% upper limit on
  its failure rate on slow machines is 8% (0 of 36), were the three runs of a job independent, which
  they are not. Its `install` runs still had 15 refusals over 100 ms in all, `cap12`'s 14 and
  shipped's 1,328.
- Nothing of isolation between organizations: every run was the `overload` part alone.
- With two processes and the database 5 ms away, 8 cost 4.6% of the work (4.0% to 5.3%), against
  1.9% (1.1% to 2.7%) in the install's shape.

**The `orgs` part, which the trial never ran,** was run on this Mac before the default moved, since a
stopped writer might have held all 8 places: 30 s a run, two at 8 and two at 0, on a busy machine.
No wait ran out in either run at 8, and the other organization's p99 with the writer stopped was no
worse than beside the busy one (513 ms against refusals, and 203 ms against 310 ms). One run of each
failed on the machine's noise. The ordinary job with nothing set then passed both parts (30 s, 8 at
work, no late refusal, no wait that ran out). CI's own `load` job is the first real reading of `orgs`
at 8.

**Reading the reports again** takes the code of `c8f35a1c`, or any later code whose `READER` files
are the same: their hash is in every report. The trial's `shipped` arm is the server as it shipped
then, with no limit at work. The driver gives every arm of a trial that 0 unless the arm says
otherwise (`load_job.TRIAL_SETTINGS`), so that the arms mean what they meant.

### What the reader printed: `atwork8` recommended

atwork8 holds and keeps the work of both smaller shapes. 12 of 42 jobs on slow machines, 0 lost or spoiled in some block. No default changes by it.

**cap12: holds.** Missed: none. Against it: nothing.

- C0 held: shipped failed the late limit in 23 slow runs
- C1 held: better in 12 of 12 slow jobs
- C2 held: failed the late limit in 0 of 36 slow runs, 0 of 63 on other Azure machines and 0 of 27 on AWS
- C3 held: accepted 102.1% (101.1% to 103.1%) of shipped's; on slow machines and on the rest 99.6% and 103.1%
- C4 held: newly broken: nothing; the arm alone worse, and shipped alone: install 0 and 12, agent300 0 and 0, two-5ms 0 and 29
- C5 held: forced waits 0.00% of accepted decisions
- agent300: loses: accepted 38.1% (36.7% to 39.5%) of shipped's over 42 jobs, forced waits 0.00%
- two-5ms: keeps: accepted 99.3% (98.7% to 100.0%) of shipped's over 42 jobs, forced waits 0.00%

**atwork8: holds.** Missed: none. Against it: nothing.

- C0 held: shipped failed the late limit in 23 slow runs
- C1 held: better in 12 of 12 slow jobs
- C2 held: failed the late limit in 0 of 36 slow runs, 0 of 63 on other Azure machines and 0 of 27 on AWS
- C3 held: accepted 98.1% (97.3% to 98.9%) of shipped's; on slow machines and on the rest 97.2% and 98.4%
- C4 held: newly broken: nothing; the arm alone worse, and shipped alone: install 0 and 12, agent300 0 and 0, two-5ms 0 and 29
- C5 held: forced waits 0.00% of accepted decisions
- agent300: keeps: accepted 99.3% (98.4% to 100.2%) of shipped's over 42 jobs, forced waits 0.00%
- two-5ms: keeps: accepted 95.4% (94.7% to 96.0%) of shipped's over 42 jobs, forced waits 0.00%

Each figure is shipped / cap12 / atwork8, the rounds of install one after another.

| Dispatch, repeat | Processor | Group | Refusal p99 (ms) | Late refusals | Accepted a second | Forced waits | agent300: accepted a second | agent300: forced waits | two-5ms: accepted a second | two-5ms: forced waits | Better | Runs that failed the job | No answer | Not read |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| 50730233081, 1 | INTEL(R) XEON(R) PLATINUM 8573C | slow | 74.09 72.26 66.7 / 22.45 22.98 21.81 / 32.95 33.17 33.93 | 40 18 29 / 0 0 0 / 0 0 0 | 63.7 64.7 65.5 / 64.9 64.1 63.5 / 62.8 63.3 63.7 | 0 0 0 / 0 0 0 / 0 0 0 | 63.0 / 26.6 / 60.6 | 0 / 0 / 0 | 90.5 / 89.2 / 85.8 | 0 / 0 / 0 | cap12, atwork8 | install-1-shipped: 40 answer(s) neither a success nor a 503 with Retry-After within 100 ms: ['503 in 110 ms (Retry-After 2)', '503 in 104 ms (Retry-After 1)', '503 in 106 ms (Retry-After 2)', '503 in 103 ms (Retry-After 3)', '503 in 118 ms (Retry-After 1)']; the late refusals by what stalled for half of their time or more: {'server_loop': 40}, the latest: {'at_s': 0.53, 'took_ms': 118.8, 'before_ms': 112.3, 'inside_ms': 3.5, 'after_ms': 3.0, 'runner_ms': 0.0, 'server_gc_ms': 0.0, 'server_loop_ms': 108.8, 'client_ms': 0.0, 'cause': 'server_loop'}; install-2-shipped: 18 answer(s) neither a success nor a 503 with Retry-After within 100 ms: ['503 in 100 ms (Retry-After 1)', '503 in 106 ms (Retry-After 3)', '503 in 100 ms (Retry-After 1)', '503 in 108 ms (Retry-After 2)', '503 in 101 ms (Retry-After 1)']; the late refusals by what stalled for half of their time or more: {'server_loop': 18}, the latest: {'at_s': 0.7, 'took_ms': 131.9, 'before_ms': 127.6, 'inside_ms': 3.9, 'after_ms': 0.3, 'runner_ms': 0.0, 'server_gc_ms': 0.0, 'server_loop_ms': 112.8, 'client_ms': 0.0, 'cause': 'server_loop'}; install-3-shipped: 29 answer(s) neither a success nor a 503 with Retry-After within 100 ms: ['503 in 101 ms (Retry-After 3)', '503 in 117 ms (Retry-After 1)', '503 in 110 ms (Retry-After 3)', '503 in 105 ms (Retry-After 3)', '503 in 112 ms (Retry-After 2)']; the late refusals by what stalled for half of their time or more: {'server_loop': 29}, the latest: {'at_s': 0.67, 'took_ms': 147.5, 'before_ms': 146.8, 'inside_ms': 0.3, 'after_ms': 0.3, 'runner_ms': 0.0, 'server_gc_ms': 0.0, 'server_loop_ms': 129.3, 'client_ms': 0.0, 'cause': 'server_loop'}; two-5ms-1-shipped: the probe hold: p99 575 ms, over 500 ms, the probe lift: p99 577 ms, over 500 ms | none | read |
| 50730233081, 2 | AMD EPYC 7763 64-Core Processor | slow | 110.45 97.48 75.05 / 34.31 26.19 24.36 / 51.27 38.93 36.56 | 222 94 65 / 0 0 0 / 2 0 0 | 50.2 52.1 54.0 / 49.7 55.9 56.1 / 48.2 54.8 55.4 | 0 0 0 / 0 0 0 / 0 0 0 | 56.9 / 26.4 / 58.3 | 0 / 0 / 0 | 85.3 / 85.2 / 82.3 | 0 / 0 / 0 | cap12, atwork8 | install-1-shipped: 222 answer(s) neither a success nor a 503 with Retry-After within 100 ms: ['503 in 112 ms (Retry-After 1)', '503 in 118 ms (Retry-After 2)', '503 in 141 ms (Retry-After 3)', '503 in 135 ms (Retry-After 2)', '503 in 136 ms (Retry-After 3)']; the late refusals by what stalled for half of their time or more: {'server_loop': 222}, the latest: {'at_s': 0.54, 'took_ms': 189.6, 'before_ms': 186.1, 'inside_ms': 3.1, 'after_ms': 0.4, 'runner_ms': 0.0, 'server_gc_ms': 0.0, 'server_loop_ms': 179.6, 'client_ms': 0.0, 'cause': 'server_loop'}, the probe queue: p99 600 ms, over 500 ms, the probe hold: p99 588 ms, over 500 ms; install-2-shipped: 94 answer(s) neither a success nor a 503 with Retry-After within 100 ms: ['503 in 100 ms (Retry-After 3)', '503 in 130 ms (Retry-After 1)', '503 in 143 ms (Retry-After 3)', '503 in 139 ms (Retry-After 3)', '503 in 134 ms (Retry-After 1)']; the late refusals by what stalled for half of their time or more: {'server_loop': 94}, the latest: {'at_s': 1.17, 'took_ms': 165.0, 'before_ms': 156.6, 'inside_ms': 5.4, 'after_ms': 3.1, 'runner_ms': 0.0, 'server_gc_ms': 0.0, 'server_loop_ms': 145.0, 'client_ms': 0.0, 'cause': 'server_loop'}, the probe queue: p99 574 ms, over 500 ms, the probe hold: p99 563 ms, over 500 ms; install-3-shipped: 65 answer(s) neither a success nor a 503 with Retry-After within 100 ms: ['503 in 108 ms (Retry-After 1)', '503 in 103 ms (Retry-After 1)', '503 in 124 ms (Retry-After 1)', '503 in 116 ms (Retry-After 1)', '503 in 109 ms (Retry-After 1)']; the late refusals by what stalled for half of their time or more: {'server_loop': 65}, the latest: {'at_s': 0.5, 'took_ms': 155.5, 'before_ms': 154.8, 'inside_ms': 0.3, 'after_ms': 0.4, 'runner_ms': 0.0, 'server_gc_ms': 0.0, 'server_loop_ms': 135.5, 'client_ms': 0.0, 'cause': 'server_loop'}; two-5ms-1-shipped: the probe hold: p99 639 ms, over 500 ms, the probe lift: p99 632 ms, over 500 ms | none | read |
| 50730233081, 3 | Intel(R) Xeon(R) 6975P-C | AWS | 16.32 17.7 13.79 / 9.69 9.29 9.69 / 12.77 14.43 12.68 | 0 0 0 / 0 0 0 / 0 0 0 | 95.2 93.5 98.8 / 99.4 100.3 100.2 / 94.0 87.8 95.6 | 0 0 0 / 0 0 0 / 0 0 0 | 80.0 / 28.2 / 81.2 | 0 / 0 / 0 | 117.4 / 115.0 / 112.5 | 0 / 0 / 0 | cap12 | none | none | read |
| 50730233081, 4 | AMD EPYC 9V45 96-Core Processor | other Azure | 24.07 17.78 17.05 / 10.88 10.16 9.07 / 18.01 12.08 19.47 | 0 0 0 / 0 0 0 / 0 0 0 | 105.2 106.8 109.5 / 109.0 110.8 116.4 / 98.8 110.0 109.0 | 0 0 0 / 0 0 0 / 0 0 0 | 83.2 / 28.7 / 83.8 | 0 / 0 / 0 | 109.2 / 111.8 / 103.1 | 0 / 0 / 0 | cap12 | none | none | read |
| 50730233081, 5 | AMD EPYC 9V74 80-Core Processor | other Azure | 31.35 27.01 35.87 / 13.73 13.55 13.1 / 19.69 18.14 17.18 | 0 0 0 / 0 0 0 / 0 0 0 | 81.1 81.4 81.2 / 82.3 82.5 84.8 / 76.3 81.0 80.7 | 0 0 0 / 0 0 0 / 0 0 0 | 75.9 / 27.4 / 75.0 | 0 / 0 / 0 | 100.7 / 99.9 / 95.6 | 0 / 0 / 0 | cap12, atwork8 | two-5ms-1-shipped: the probe hold: p99 537 ms, over 500 ms, the probe lift: p99 529 ms, over 500 ms | none | read |
| 50730233081, 6 | AMD EPYC 9V45 96-Core Processor | other Azure | 53.8 60.45 69.03 / 17.11 21.58 19.54 / 25.74 26.87 31.48 | 0 25 21 / 0 0 0 / 0 0 0 | 79.1 76.3 70.4 / 85.5 73.1 80.3 / 82.3 79.2 73.9 | 0 0 0 / 0 0 0 / 0 0 0 | 74.5 / 27.3 / 80.8 | 0 / 0 / 0 | 103.1 / 105.0 / 101.2 | 0 / 0 / 0 | cap12, atwork8 | install-2-shipped: 25 answer(s) neither a success nor a 503 with Retry-After within 100 ms: ['503 in 101 ms (Retry-After 3)', '503 in 117 ms (Retry-After 2)', '503 in 115 ms (Retry-After 1)', '503 in 107 ms (Retry-After 1)', '503 in 151 ms (Retry-After 2)']; the late refusals by what stalled for half of their time or more: {'server_loop': 25}, the latest: {'at_s': 0.64, 'took_ms': 157.9, 'before_ms': 154.9, 'inside_ms': 1.5, 'after_ms': 1.5, 'runner_ms': 0.0, 'server_gc_ms': 0.0, 'server_loop_ms': 141.2, 'client_ms': 0.0, 'cause': 'server_loop'}; install-3-shipped: 21 answer(s) neither a success nor a 503 with Retry-After within 100 ms: ['503 in 109 ms (Retry-After 3)', '503 in 110 ms (Retry-After 2)', '503 in 109 ms (Retry-After 1)', '503 in 103 ms (Retry-After 1)', '503 in 119 ms (Retry-After 2)']; the late refusals by what stalled for half of their time or more: {'server_loop': 21}, the latest: {'at_s': 0.58, 'took_ms': 119.5, 'before_ms': 118.1, 'inside_ms': 0.6, 'after_ms': 0.8, 'runner_ms': 0.0, 'server_gc_ms': 0.0, 'server_loop_ms': 99.5, 'client_ms': 0.0, 'cause': 'server_loop'}; two-5ms-1-shipped: the probe hold: p99 547 ms, over 500 ms, the probe lift: p99 548 ms, over 500 ms | none | read |
| 50730233081, 7 | AMD EPYC 9V74 80-Core Processor | other Azure | 46.24 40.77 32.67 / 15.2 14.76 12.68 / 19.9 23.92 21.46 | 1 6 0 / 0 0 2 / 0 0 3 | 76.3 78.1 80.9 / 79.6 80.3 85.3 / 77.1 73.4 77.0 | 0 0 0 / 0 0 0 / 0 0 0 | 72.8 / 27.1 / 73.0 | 0 / 0 / 0 | 97.7 / 96.9 / 90.8 | 0 / 0 / 0 | cap12, atwork8 | two-5ms-1-shipped: 14 answer(s) neither a success nor a 503 with Retry-After within 100 ms: ['503 in 195 ms (Retry-After 1)', '503 in 183 ms (Retry-After 1)', '503 in 169 ms (Retry-After 3)', '503 in 163 ms (Retry-After 2)', '503 in 177 ms (Retry-After 1)']; the late refusals by what stalled for half of their time or more: {'server_loop': 14}, the latest: {'at_s': 43.94, 'took_ms': 195.0, 'before_ms': 0.4, 'inside_ms': 194.3, 'after_ms': 0.3, 'runner_ms': 0.0, 'server_gc_ms': 0.0, 'server_loop_ms': 194.9, 'client_ms': 0.0, 'cause': 'server_loop'}, the probe hold: p99 554 ms, over 500 ms, the probe lift: p99 552 ms, over 500 ms | none | read |
| 50730233081, 8 | AMD EPYC 9V74 80-Core Processor | other Azure | 53.44 29.51 30.07 / 11.88 13.93 13.15 / 17.09 18.34 18.1 | 0 0 0 / 0 0 0 / 0 0 0 | 83.7 80.7 80.8 / 87.1 83.5 82.8 / 82.8 79.8 80.3 | 0 0 0 / 0 0 0 / 0 0 0 | 75.8 / 27.4 / 76.1 | 0 / 0 / 0 | 98.8 / 103.6 / 95.2 | 0 / 0 / 0 | cap12, atwork8 | two-5ms-1-shipped: the probe hold: p99 525 ms, over 500 ms, the probe lift: p99 526 ms, over 500 ms | none | read |
| 50730233081, 9 | AMD EPYC 9V74 80-Core Processor | other Azure | 28.6 27.49 31.84 / 19.7 12.43 12.86 / 17.59 16.77 19.91 | 0 0 0 / 0 0 0 / 0 0 0 | 83.1 82.5 81.5 / 81.8 86.4 84.1 / 81.4 81.1 77.6 | 0 0 0 / 0 0 0 / 0 0 0 | 79.4 / 27.6 / 76.2 | 0 / 0 / 0 | 101.9 / 104.3 / 98.7 | 0 / 0 / 0 | cap12, atwork8 | two-5ms-1-shipped: the probe hold: p99 535 ms, over 500 ms, the probe lift: p99 532 ms, over 500 ms | none | read |
| 50730233081, 10 | AMD EPYC 9V74 80-Core Processor | other Azure | 28.28 31.47 32.12 / 12.87 11.96 13.67 / 15.47 17.91 19.3 | 0 0 0 / 0 0 2 / 0 0 0 | 82.7 82.2 80.3 / 85.4 86.8 83.9 / 83.3 81.4 80.5 | 0 0 0 / 0 0 0 / 0 0 0 | 75.5 / 27.1 / 75.8 | 0 / 0 / 0 | 104.0 / 100.5 / 96.0 | 0 / 0 / 0 | cap12, atwork8 | two-5ms-1-shipped: the probe hold: p99 508 ms, over 500 ms | none | read |
| 50730233081, 11 | AMD EPYC 9V45 96-Core Processor | other Azure | 13.79 14.13 12.8 / 8.72 8.96 8.6 / 11.49 11.58 10.43 | 0 0 0 / 0 0 0 / 0 0 0 | 120.6 115.8 120.0 / 117.3 119.9 118.3 / 110.4 112.2 115.3 | 0 0 0 / 0 0 0 / 0 0 0 | 83.3 / 28.8 / 84.8 | 0 / 0 / 0 | 116.5 / 111.9 / 102.3 | 0 / 0 / 0 | cap12 | none | none | read |
| 50730233081, 12 | Intel(R) Xeon(R) 6975P-C | AWS | 13.96 17.44 17.06 / 10.14 10.95 10.61 / 13.05 13.37 14.12 | 0 0 0 / 0 0 0 / 0 0 0 | 96.5 91.2 93.0 / 98.5 95.5 96.2 / 93.5 93.3 90.9 | 0 0 0 / 0 0 0 / 0 0 0 | 81.7 / 27.7 / 80.3 | 0 / 0 / 0 | 115.2 / 113.2 / 109.6 | 0 / 0 / 0 | cap12 | none | none | read |
| 50730233081, 13 | AMD EPYC 9V45 96-Core Processor | other Azure | 13.24 14.96 13.74 / 9.35 8.77 8.49 / 11.26 11.43 11.11 | 0 0 0 / 0 0 0 / 0 0 0 | 117.0 115.3 116.7 / 115.6 114.8 118.9 / 111.8 109.8 113.5 | 0 0 0 / 0 0 0 / 0 0 0 | 84.3 / 28.8 / 84.1 | 0 / 0 / 0 | 116.0 / 115.6 / 108.8 | 0 / 0 / 0 | cap12 | none | none | read |
| 50730233081, 14 | AMD EPYC 7763 64-Core Processor | slow | 53.44 55.11 49.87 / 19.15 18.35 19.83 / 26.24 24.89 27.62 | 7 18 22 / 0 0 0 / 0 0 0 | 60.5 61.1 61.5 / 61.5 61.2 61.2 / 59.9 59.5 60.0 | 0 0 0 / 0 0 0 / 0 0 0 | 59.8 / 27.1 / 58.9 | 0 / 0 / 0 | 85.9 / 86.5 / 83.4 | 0 / 0 / 0 | cap12, atwork8 | install-2-shipped: 18 answer(s) neither a success nor a 503 with Retry-After within 100 ms: ['503 in 104 ms (Retry-After 2)', '503 in 101 ms (Retry-After 2)', '503 in 108 ms (Retry-After 2)', '503 in 102 ms (Retry-After 2)', '503 in 106 ms (Retry-After 3)']; the late refusals by what stalled for half of their time or more: {'server_loop': 18}, the latest: {'at_s': 0.7, 'took_ms': 114.3, 'before_ms': 113.6, 'inside_ms': 0.4, 'after_ms': 0.4, 'runner_ms': 0.0, 'server_gc_ms': 0.0, 'server_loop_ms': 102.7, 'client_ms': 0.0, 'cause': 'server_loop'}; install-3-shipped: 22 answer(s) neither a success nor a 503 with Retry-After within 100 ms: ['503 in 119 ms (Retry-After 1)', '503 in 111 ms (Retry-After 2)', '503 in 124 ms (Retry-After 1)', '503 in 118 ms (Retry-After 1)', '503 in 109 ms (Retry-After 3)']; the late refusals by what stalled for half of their time or more: {'server_loop': 22}, the latest: {'at_s': 0.49, 'took_ms': 124.0, 'before_ms': 123.2, 'inside_ms': 0.4, 'after_ms': 0.4, 'runner_ms': 0.0, 'server_gc_ms': 0.0, 'server_loop_ms': 104.0, 'client_ms': 0.0, 'cause': 'server_loop'}; two-5ms-1-shipped: the probe hold: p99 684 ms, over 500 ms, the probe lift: p99 626 ms, over 500 ms | none | read |
| 50730233081, 15 | Intel(R) Xeon(R) 6973P-C | other Azure | 30.31 32.05 28.75 / 12.29 12.82 12.0 / 17.01 20.7 19.28 | 0 0 0 / 0 0 0 / 0 0 0 | 93.5 90.8 91.8 / 93.5 91.9 94.2 / 90.3 87.3 86.9 | 0 0 0 / 0 0 0 / 0 0 0 | 77.1 / 27.2 / 75.5 | 0 / 0 / 0 | 107.9 / 106.8 / 102.4 | 0 / 0 / 0 | cap12, atwork8 | none | none | read |
| 50730233081, 16 | INTEL(R) XEON(R) PLATINUM 8573C | slow | 61.47 63.26 64.4 / 20.28 20.57 19.82 / 29.36 30.75 35.56 | 0 9 10 / 0 0 0 / 0 0 0 | 69.0 68.4 69.0 / 68.3 68.4 68.4 / 66.0 67.7 67.0 | 0 0 0 / 0 0 0 / 0 0 0 | 64.2 / 26.6 / 63.4 | 0 / 0 / 0 | 94.7 / 94.6 / 90.7 | 0 / 0 / 0 | cap12, atwork8 | two-5ms-1-shipped: the probe hold: p99 563 ms, over 500 ms, the probe lift: p99 547 ms, over 500 ms | none | read |
| 50730233081, 17 | AMD EPYC 7763 64-Core Processor | slow | 51.96 58.29 79.41 / 19.16 21.66 19.99 / 29.6 40.58 31.55 | 0 18 108 / 0 0 0 / 0 0 0 | 60.2 58.8 55.4 / 60.7 59.4 59.7 / 57.8 52.8 58.3 | 0 0 0 / 0 0 0 / 0 0 0 | 57.2 / 26.9 / 56.1 | 0 / 0 / 0 | 88.2 / 88.8 / 84.4 | 0 / 0 / 0 | cap12, atwork8 | install-2-shipped: 18 answer(s) neither a success nor a 503 with Retry-After within 100 ms: ['503 in 108 ms (Retry-After 2)', '503 in 103 ms (Retry-After 2)', '503 in 101 ms (Retry-After 1)', '503 in 110 ms (Retry-After 3)', '503 in 106 ms (Retry-After 1)']; the late refusals by what stalled for half of their time or more: {'server_loop': 18}, the latest: {'at_s': 0.67, 'took_ms': 114.2, 'before_ms': 112.3, 'inside_ms': 0.3, 'after_ms': 1.6, 'runner_ms': 0.0, 'server_gc_ms': 0.0, 'server_loop_ms': 94.5, 'client_ms': 0.0, 'cause': 'server_loop'}; install-3-shipped: 108 answer(s) neither a success nor a 503 with Retry-After within 100 ms: ['503 in 114 ms (Retry-After 1)', '503 in 117 ms (Retry-After 2)', '503 in 113 ms (Retry-After 3)', '503 in 138 ms (Retry-After 3)', '503 in 134 ms (Retry-After 2)']; the late refusals by what stalled for half of their time or more: {'server_loop': 108}, the latest: {'at_s': 0.27, 'took_ms': 149.4, 'before_ms': 148.5, 'inside_ms': 0.4, 'after_ms': 0.5, 'runner_ms': 0.0, 'server_gc_ms': 0.0, 'server_loop_ms': 136.9, 'client_ms': 0.0, 'cause': 'server_loop'}; two-5ms-1-shipped: the probe hold: p99 616 ms, over 500 ms, the probe lift: p99 608 ms, over 500 ms | none | read |
| 50730233081, 18 | AMD EPYC 9V74 80-Core Processor | other Azure | 29.22 24.05 24.0 / 11.58 12.27 12.16 / 16.88 16.65 17.24 | 0 0 0 / 0 0 0 / 0 0 0 | 83.5 83.0 83.2 / 86.2 86.2 85.7 / 82.8 82.6 81.9 | 0 0 0 / 0 0 0 / 0 0 0 | 77.8 / 27.5 / 76.2 | 0 / 0 / 0 | 104.0 / 102.0 / 97.6 | 0 / 0 / 0 | cap12, atwork8 | two-5ms-1-shipped: the probe hold: p99 502 ms, over 500 ms, the probe lift: p99 506 ms, over 500 ms | none | read |
| 50730233081, 19 | AMD EPYC 9V74 80-Core Processor | other Azure | 23.63 21.63 30.43 / 12.52 12.01 12.07 / 15.98 16.52 16.66 | 0 0 0 / 0 0 0 / 0 0 0 | 83.6 84.1 82.3 / 84.9 87.5 85.7 / 83.8 83.0 81.2 | 0 0 0 / 0 0 0 / 0 0 0 | 77.2 / 27.4 / 76.7 | 0 / 0 / 0 | 104.0 / 102.1 / 98.3 | 0 / 0 / 0 | cap12, atwork8 | two-5ms-1-shipped: the probe lift: p99 504 ms, over 500 ms | none | read |
| 50730233081, 20 | AMD EPYC 7763 64-Core Processor | slow | 45.86 47.53 48.01 / 17.38 17.71 17.96 / 29.78 24.05 25.98 | 0 0 4 / 0 0 0 / 0 0 0 | 62.0 61.6 61.4 / 62.8 62.8 62.6 / 60.5 60.5 60.4 | 0 0 0 / 0 0 0 / 0 0 0 | 61.6 / 27.1 / 60.6 | 0 / 0 / 0 | 89.8 / 90.0 / 90.2 | 0 / 0 / 0 | cap12, atwork8 | two-5ms-1-shipped: the probe hold: p99 644 ms, over 500 ms, the probe lift: p99 603 ms, over 500 ms | none | read |
| 50730233081, 21 | Intel(R) Xeon(R) 6975P-C | AWS | 13.13 14.29 13.72 / 9.81 9.91 10.07 / 12.66 12.02 12.23 | 0 0 0 / 0 0 0 / 0 0 0 | 97.3 98.2 99.1 / 98.5 99.6 99.3 / 94.8 94.3 95.3 | 0 0 0 / 0 0 0 / 0 0 0 | 80.8 / 27.7 / 80.5 | 0 / 0 / 0 | 113.7 / 113.9 / 107.9 | 0 / 0 / 0 | none | none | none | read |
| 50730233081, 22 | AMD EPYC 9V45 96-Core Processor | other Azure | 31.96 23.99 33.96 / 13.15 12.92 13.65 / 17.78 20.62 21.0 | 0 0 0 / 0 0 0 / 0 0 0 | 85.0 87.0 81.9 / 89.4 87.6 87.5 / 83.4 84.4 78.6 | 0 0 0 / 0 0 0 / 0 0 0 | 75.2 / 27.1 / 74.6 | 0 / 0 / 0 | 90.9 / 89.2 / 84.9 | 0 / 0 / 0 | cap12, atwork8 | two-5ms-1-shipped: the probe hold: p99 592 ms, over 500 ms, the probe lift: p99 576 ms, over 500 ms | none | read |
| 50730233081, 23 | INTEL(R) XEON(R) PLATINUM 8573C | slow | 74.83 75.73 82.6 / 24.23 27.77 32.46 / 44.38 38.65 44.94 | 12 41 71 / 0 0 0 / 0 0 0 | 62.0 62.1 60.6 / 61.6 57.3 52.5 / 56.3 58.2 55.0 | 0 0 0 / 0 0 0 / 0 0 0 | 52.6 / 26.1 / 51.6 | 0 / 0 / 0 | 86.8 / 82.3 / 83.3 | 0 / 0 / 0 | cap12, atwork8 | install-2-shipped: 41 answer(s) neither a success nor a 503 with Retry-After within 100 ms: ['503 in 106 ms (Retry-After 3)', '503 in 103 ms (Retry-After 1)', '503 in 114 ms (Retry-After 3)', '503 in 108 ms (Retry-After 2)', '503 in 106 ms (Retry-After 2)']; the late refusals by what stalled for half of their time or more: {'server_loop': 41}, the latest: {'at_s': 1.41, 'took_ms': 133.5, 'before_ms': 132.9, 'inside_ms': 0.4, 'after_ms': 0.3, 'runner_ms': 0.0, 'server_gc_ms': 0.0, 'server_loop_ms': 113.5, 'client_ms': 0.0, 'cause': 'server_loop'}; install-3-shipped: 71 answer(s) neither a success nor a 503 with Retry-After within 100 ms: ['503 in 106 ms (Retry-After 2)', '503 in 106 ms (Retry-After 1)', '503 in 108 ms (Retry-After 3)', '503 in 117 ms (Retry-After 2)', '503 in 112 ms (Retry-After 2)']; the late refusals by what stalled for half of their time or more: {'server_loop': 71}, the latest: {'at_s': 0.7, 'took_ms': 145.6, 'before_ms': 143.9, 'inside_ms': 0.7, 'after_ms': 1.0, 'runner_ms': 0.0, 'server_gc_ms': 0.0, 'server_loop_ms': 125.6, 'client_ms': 0.0, 'cause': 'server_loop'}, the probe hold: p99 524 ms, over 500 ms; two-5ms-1-shipped: the probe hold: p99 663 ms, over 500 ms, the probe lift: p99 608 ms, over 500 ms | none | read |
| 50730233081, 24 | AMD EPYC 9V74 80-Core Processor | other Azure | 49.56 45.08 59.11 / 19.13 17.28 17.54 / 27.13 22.93 25.75 | 0 4 19 / 0 0 0 / 0 0 0 | 76.5 74.9 73.2 / 72.5 78.2 74.0 / 70.7 76.9 72.1 | 0 0 0 / 0 0 0 / 0 0 0 | 71.4 / 27.0 / 71.9 | 0 / 0 / 0 | 100.5 / 99.4 / 96.0 | 0 / 0 / 0 | cap12, atwork8 | install-3-shipped: 19 answer(s) neither a success nor a 503 with Retry-After within 100 ms: ['503 in 110 ms (Retry-After 3)', '503 in 107 ms (Retry-After 1)', '503 in 127 ms (Retry-After 2)', '503 in 118 ms (Retry-After 1)', '503 in 109 ms (Retry-After 1)']; the late refusals by what stalled for half of their time or more: {'server_loop': 19}, the latest: {'at_s': 0.69, 'took_ms': 131.0, 'before_ms': 130.5, 'inside_ms': 0.2, 'after_ms': 0.3, 'runner_ms': 0.0, 'server_gc_ms': 0.0, 'server_loop_ms': 119.7, 'client_ms': 0.0, 'cause': 'server_loop'}; two-5ms-1-shipped: the probe hold: p99 525 ms, over 500 ms, the probe lift: p99 526 ms, over 500 ms | none | read |
| 50730233081, 25 | AMD EPYC 7763 64-Core Processor | slow | 60.0 63.4 60.76 / 20.46 21.81 20.53 / 26.74 29.27 30.89 | 16 11 30 / 0 0 0 / 0 0 0 | 59.6 59.0 59.1 / 59.7 59.0 59.7 / 58.3 57.9 57.9 | 0 0 0 / 0 0 0 / 0 0 0 | 58.1 / 26.8 / 56.4 | 0 / 0 / 0 | 87.0 / 85.5 / 83.7 | 0 / 0 / 0 | cap12, atwork8 | install-1-shipped: 16 answer(s) neither a success nor a 503 with Retry-After within 100 ms: ['503 in 114 ms (Retry-After 2)', '503 in 105 ms (Retry-After 1)', '503 in 103 ms (Retry-After 2)', '503 in 105 ms (Retry-After 2)', '503 in 102 ms (Retry-After 2)']; the late refusals by what stalled for half of their time or more: {'server_loop': 16}, the latest: {'at_s': 0.5, 'took_ms': 118.7, 'before_ms': 115.6, 'inside_ms': 0.4, 'after_ms': 2.8, 'runner_ms': 0.0, 'server_gc_ms': 0.0, 'server_loop_ms': 101.0, 'client_ms': 0.0, 'cause': 'server_loop'}; install-3-shipped: 30 answer(s) neither a success nor a 503 with Retry-After within 100 ms: ['503 in 105 ms (Retry-After 3)', '503 in 120 ms (Retry-After 2)', '503 in 115 ms (Retry-After 2)', '503 in 106 ms (Retry-After 3)', '503 in 102 ms (Retry-After 3)']; the late refusals by what stalled for half of their time or more: {'server_loop': 30}, the latest: {'at_s': 0.3, 'took_ms': 119.9, 'before_ms': 119.4, 'inside_ms': 0.2, 'after_ms': 0.3, 'runner_ms': 0.0, 'server_gc_ms': 0.0, 'server_loop_ms': 90.9, 'client_ms': 0.0, 'cause': 'server_loop'}; two-5ms-1-shipped: the probe hold: p99 619 ms, over 500 ms, the probe lift: p99 626 ms, over 500 ms | none | read |
| 50730233081, 26 | INTEL(R) XEON(R) PLATINUM 8573C | slow | 80.89 84.16 81.28 / 26.72 25.18 24.79 / 39.82 41.25 37.06 | 51 64 79 / 0 0 0 / 0 0 0 | 61.6 60.2 61.5 / 59.3 58.6 59.6 / 57.5 57.6 58.5 | 0 0 0 / 0 0 0 / 0 0 0 | 56.5 / 26.3 / 56.5 | 0 / 0 / 0 | 86.1 / 85.2 / 81.4 | 0 / 0 / 0 | cap12, atwork8 | install-1-shipped: 51 answer(s) neither a success nor a 503 with Retry-After within 100 ms: ['503 in 105 ms (Retry-After 2)', '503 in 103 ms (Retry-After 2)', '503 in 116 ms (Retry-After 1)', '503 in 115 ms (Retry-After 3)', '503 in 111 ms (Retry-After 2)']; the late refusals by what stalled for half of their time or more: {'server_loop': 51}, the latest: {'at_s': 0.68, 'took_ms': 131.4, 'before_ms': 130.4, 'inside_ms': 0.7, 'after_ms': 0.4, 'runner_ms': 0.0, 'server_gc_ms': 0.0, 'server_loop_ms': 111.4, 'client_ms': 0.0, 'cause': 'server_loop'}; install-2-shipped: 64 answer(s) neither a success nor a 503 with Retry-After within 100 ms: ['503 in 105 ms (Retry-After 1)', '503 in 102 ms (Retry-After 3)', '503 in 105 ms (Retry-After 3)', '503 in 106 ms (Retry-After 1)', '503 in 102 ms (Retry-After 3)']; the late refusals by what stalled for half of their time or more: {'server_loop': 64}, the latest: {'at_s': 0.69, 'took_ms': 137.3, 'before_ms': 136.4, 'inside_ms': 0.4, 'after_ms': 0.5, 'runner_ms': 0.0, 'server_gc_ms': 0.0, 'server_loop_ms': 117.3, 'client_ms': 0.0, 'cause': 'server_loop'}; install-3-shipped: 79 answer(s) neither a success nor a 503 with Retry-After within 100 ms: ['503 in 122 ms (Retry-After 1)', '503 in 123 ms (Retry-After 3)', '503 in 121 ms (Retry-After 3)', '503 in 115 ms (Retry-After 2)', '503 in 121 ms (Retry-After 2)']; the late refusals by what stalled for half of their time or more: {'server_loop': 79}, the latest: {'at_s': 0.57, 'took_ms': 127.6, 'before_ms': 126.8, 'inside_ms': 0.4, 'after_ms': 0.4, 'runner_ms': 0.0, 'server_gc_ms': 0.0, 'server_loop_ms': 117.6, 'client_ms': 0.0, 'cause': 'server_loop'}; two-5ms-1-shipped: the probe hold: p99 676 ms, over 500 ms, the probe lift: p99 627 ms, over 500 ms | none | read |
| 50730233081, 27 | AMD EPYC 9V45 96-Core Processor | other Azure | 29.42 52.3 64.33 / 19.35 15.18 20.19 / 30.97 23.44 28.32 | 0 0 1 / 0 0 0 / 0 0 0 | 98.0 81.3 72.9 / 84.5 95.2 78.6 / 88.0 86.7 77.8 | 0 0 0 / 0 0 0 / 0 0 0 | 72.0 / 27.1 / 68.9 | 0 / 0 / 0 | 96.1 / 100.4 / 96.3 | 0 / 0 / 0 | cap12, atwork8 | two-5ms-1-shipped: the probe hold: p99 560 ms, over 500 ms, the probe lift: p99 579 ms, over 500 ms | none | read |
| 50730233081, 28 | Intel(R) Xeon(R) 6975P-C | AWS | 13.2 13.45 12.47 / 9.48 10.37 9.61 / 12.41 13.21 11.3 | 0 0 0 / 0 0 0 / 0 0 0 | 97.3 98.0 99.5 / 99.1 98.8 99.8 / 93.9 94.5 97.4 | 0 0 0 / 0 0 0 / 0 0 0 | 82.0 / 28.8 / 81.8 | 0 / 0 / 0 | 117.8 / 114.9 / 112.5 | 0 / 0 / 0 | none | none | none | read |
| 50730233081, 29 | AMD EPYC 9V74 80-Core Processor | other Azure | 23.34 23.11 22.31 / 11.49 10.67 11.27 / 14.57 14.9 15.27 | 0 0 0 / 0 0 0 / 0 0 0 | 85.7 85.3 86.0 / 88.4 88.6 88.1 / 84.9 84.7 83.6 | 0 0 0 / 0 0 0 / 0 0 0 | 78.2 / 27.6 / 78.2 | 0 / 0 / 0 | 105.0 / 103.9 / 99.3 | 0 / 0 / 0 | cap12, atwork8 | two-5ms-1-shipped: the probe lift: p99 501 ms, over 500 ms | none | read |
| 50730233081, 30 | AMD EPYC 9V74 80-Core Processor | other Azure | 42.89 36.83 41.43 / 15.92 14.88 14.01 / 20.57 18.95 20.64 | 0 0 0 / 10 0 0 / 6 0 0 | 74.8 78.8 79.7 / 79.0 80.3 81.9 / 78.8 81.1 79.1 | 0 0 0 / 0 0 0 / 0 0 0 | 75.5 / 27.1 / 72.2 | 0 / 0 / 0 | 94.2 / 94.2 / 91.9 | 0 / 0 / 0 | cap12, atwork8 | two-5ms-1-shipped: the probe hold: p99 559 ms, over 500 ms, the probe lift: p99 556 ms, over 500 ms | none | read |
| 50730233081, 31 | AMD EPYC 7763 64-Core Processor | slow | 47.66 52.59 53.49 / 17.88 18.13 18.1 / 25.89 25.08 26.11 | 18 0 10 / 0 0 0 / 0 0 0 | 62.2 61.4 60.1 / 62.4 61.4 60.0 / 59.7 60.3 60.9 | 0 0 0 / 0 0 0 / 0 0 0 | 59.5 / 26.8 / 60.2 | 0 / 0 / 0 | 87.8 / 89.5 / 84.4 | 0 / 0 / 0 | cap12, atwork8 | install-1-shipped: 18 answer(s) neither a success nor a 503 with Retry-After within 100 ms: ['503 in 116 ms (Retry-After 1)', '503 in 108 ms (Retry-After 2)', '503 in 103 ms (Retry-After 3)', '503 in 102 ms (Retry-After 1)', '503 in 103 ms (Retry-After 1)']; the late refusals by what stalled for half of their time or more: {'server_loop': 18}, the latest: {'at_s': 0.41, 'took_ms': 115.9, 'before_ms': 115.2, 'inside_ms': 0.3, 'after_ms': 0.4, 'runner_ms': 0.0, 'server_gc_ms': 0.0, 'server_loop_ms': 105.9, 'client_ms': 0.0, 'cause': 'server_loop'}; two-5ms-1-shipped: the probe hold: p99 620 ms, over 500 ms, the probe lift: p99 596 ms, over 500 ms | none | read |
| 50730233081, 32 | AMD EPYC 9V74 80-Core Processor | other Azure | 40.2 34.02 38.29 / 13.45 13.37 12.84 / 23.5 18.11 17.0 | 0 0 0 / 0 0 0 / 0 0 0 | 76.1 77.4 76.1 / 83.8 85.6 85.7 / 76.1 82.2 82.7 | 0 0 0 / 0 0 0 / 0 0 0 | 73.5 / 27.5 / 77.7 | 0 / 0 / 0 | 103.8 / 101.4 / 97.4 | 0 / 0 / 0 | cap12, atwork8 | two-5ms-1-shipped: the probe hold: p99 512 ms, over 500 ms, the probe lift: p99 512 ms, over 500 ms | none | read |
| 50730233081, 33 | Intel(R) Xeon(R) 6975P-C | AWS | 14.55 13.87 13.77 / 10.47 9.77 9.72 / 12.28 11.75 11.74 | 0 0 0 / 0 0 0 / 0 0 0 | 97.6 97.8 99.2 / 97.7 99.7 99.5 / 94.0 95.8 97.0 | 0 0 0 / 0 0 0 / 0 0 0 | 81.5 / 28.4 / 80.7 | 0 / 0 / 0 | 114.5 / 111.8 / 108.2 | 0 / 0 / 0 | none | none | none | read |
| 50730233081, 34 | Intel(R) Xeon(R) 6975P-C | AWS | 13.95 14.0 13.77 / 9.98 9.81 9.96 / 12.09 11.85 12.15 | 0 0 0 / 0 0 0 / 0 0 0 | 97.6 98.0 98.0 / 100.4 99.9 101.0 / 96.1 96.3 96.6 | 0 0 0 / 0 0 0 / 0 0 0 | 81.2 / 28.2 / 81.1 | 0 / 0 / 0 | 117.8 / 114.5 / 112.8 | 0 / 0 / 0 | none | none | none | read |
| 50730233081, 35 | Intel(R) Xeon(R) 6975P-C | AWS | 14.24 14.36 13.45 / 10.12 9.58 9.97 / 12.82 11.94 12.53 | 0 0 0 / 0 0 0 / 0 0 0 | 98.4 99.2 98.1 / 100.0 101.1 98.4 / 96.6 96.3 94.9 | 0 0 0 / 0 0 0 / 0 0 0 | 81.8 / 27.8 / 79.8 | 0 / 0 / 0 | 117.1 / 114.0 / 111.9 | 0 / 0 / 0 | none | none | none | read |
| 50730233081, 36 | INTEL(R) XEON(R) PLATINUM 8573C | slow | 79.37 69.33 71.72 / 24.63 23.36 22.5 / 33.87 36.31 34.68 | 38 29 53 / 0 0 0 / 0 0 0 | 64.0 64.6 64.8 / 63.2 63.6 64.0 / 62.3 61.9 62.6 | 0 0 0 / 0 0 0 / 0 0 0 | 61.2 / 26.3 / 59.3 | 0 / 0 / 0 | 89.1 / 89.8 / 84.7 | 0 / 0 / 0 | cap12, atwork8 | install-1-shipped: 38 answer(s) neither a success nor a 503 with Retry-After within 100 ms: ['503 in 106 ms (Retry-After 2)', '503 in 104 ms (Retry-After 1)', '503 in 105 ms (Retry-After 2)', '503 in 105 ms (Retry-After 2)', '503 in 100 ms (Retry-After 2)']; the late refusals by what stalled for half of their time or more: {'server_loop': 38}, the latest: {'at_s': 0.64, 'took_ms': 113.1, 'before_ms': 111.0, 'inside_ms': 1.0, 'after_ms': 1.1, 'runner_ms': 0.0, 'server_gc_ms': 0.0, 'server_loop_ms': 88.2, 'client_ms': 0.0, 'cause': 'server_loop'}; install-2-shipped: 29 answer(s) neither a success nor a 503 with Retry-After within 100 ms: ['503 in 110 ms (Retry-After 1)', '503 in 109 ms (Retry-After 1)', '503 in 103 ms (Retry-After 3)', '503 in 122 ms (Retry-After 1)', '503 in 121 ms (Retry-After 1)']; the late refusals by what stalled for half of their time or more: {'server_loop': 29}, the latest: {'at_s': 0.7, 'took_ms': 133.9, 'before_ms': 132.2, 'inside_ms': 0.3, 'after_ms': 1.4, 'runner_ms': 0.0, 'server_gc_ms': 0.0, 'server_loop_ms': 113.9, 'client_ms': 0.0, 'cause': 'server_loop'}; install-3-shipped: 53 answer(s) neither a success nor a 503 with Retry-After within 100 ms: ['503 in 118 ms (Retry-After 3)', '503 in 112 ms (Retry-After 1)', '503 in 104 ms (Retry-After 2)', '503 in 124 ms (Retry-After 2)', '503 in 115 ms (Retry-After 3)']; the late refusals by what stalled for half of their time or more: {'server_loop': 53}, the latest: {'at_s': 0.51, 'took_ms': 138.1, 'before_ms': 134.7, 'inside_ms': 0.5, 'after_ms': 2.8, 'runner_ms': 0.0, 'server_gc_ms': 0.0, 'server_loop_ms': 128.1, 'client_ms': 0.0, 'cause': 'server_loop'}; two-5ms-1-shipped: the probe hold: p99 606 ms, over 500 ms, the probe lift: p99 591 ms, over 500 ms | none | read |
| 50730233081, 37 | Intel(R) Xeon(R) 6975P-C | AWS | 17.8 13.31 14.26 / 10.14 10.06 10.64 / 12.0 13.78 12.81 | 0 0 0 / 0 0 0 / 0 0 0 | 97.0 96.0 95.4 / 96.8 98.5 95.2 / 94.5 91.7 94.5 | 0 0 0 / 0 0 0 / 0 0 0 | 81.0 / 28.0 / 80.8 | 0 / 0 / 0 | 111.4 / 113.8 / 107.4 | 0 / 0 / 0 | none | none | none | read |
| 50730233081, 38 | Intel(R) Xeon(R) 6975P-C | AWS | 11.63 11.83 13.41 / 8.93 9.12 9.27 / 11.26 11.7 11.65 | 0 0 0 / 0 0 0 / 0 0 0 | 100.0 101.0 100.1 / 101.1 101.9 101.8 / 96.6 96.4 96.7 | 0 0 0 / 0 0 0 / 0 0 0 | 82.2 / 28.8 / 81.7 | 0 / 0 / 0 | 118.1 / 115.7 / 113.6 | 0 / 0 / 0 | none | none | none | read |
| 50730233081, 39 | Intel(R) Xeon(R) Platinum 8370C CPU @ 2.80GHz | slow | 65.78 60.56 63.87 / 18.39 19.17 19.82 / 29.39 30.58 30.2 | 20 8 34 / 0 0 0 / 0 0 0 | 66.5 66.2 66.3 / 66.1 65.7 67.2 / 65.5 64.5 65.1 | 0 0 0 / 0 0 0 / 0 0 0 | 63.2 / 26.8 / 62.3 | 0 / 0 / 0 | 92.0 / 90.8 / 88.0 | 0 / 0 / 0 | cap12, atwork8 | install-1-shipped: 20 answer(s) neither a success nor a 503 with Retry-After within 100 ms: ['503 in 101 ms (Retry-After 3)', '503 in 105 ms (Retry-After 2)', '503 in 101 ms (Retry-After 1)', '503 in 111 ms (Retry-After 2)', '503 in 108 ms (Retry-After 3)']; the late refusals by what stalled for half of their time or more: {'server_loop': 20}, the latest: {'at_s': 0.51, 'took_ms': 113.8, 'before_ms': 113.1, 'inside_ms': 0.4, 'after_ms': 0.3, 'runner_ms': 0.0, 'server_gc_ms': 0.0, 'server_loop_ms': 93.8, 'client_ms': 0.0, 'cause': 'server_loop'}; install-3-shipped: 34 answer(s) neither a success nor a 503 with Retry-After within 100 ms: ['503 in 104 ms (Retry-After 2)', '503 in 102 ms (Retry-After 3)', '503 in 102 ms (Retry-After 3)', '503 in 104 ms (Retry-After 3)', '503 in 100 ms (Retry-After 1)']; the late refusals by what stalled for half of their time or more: {'server_loop': 34}, the latest: {'at_s': 0.65, 'took_ms': 121.1, 'before_ms': 117.9, 'inside_ms': 2.9, 'after_ms': 0.3, 'runner_ms': 0.0, 'server_gc_ms': 0.0, 'server_loop_ms': 111.1, 'client_ms': 0.0, 'cause': 'server_loop'}; two-5ms-1-shipped: the probe hold: p99 588 ms, over 500 ms, the probe lift: p99 565 ms, over 500 ms | none | read |
| 50730233081, 40 | Intel(R) Xeon(R) 6973P-C | other Azure | 48.79 51.45 51.31 / 16.39 15.44 16.53 / 25.3 25.4 23.4 | 2 0 0 / 0 0 0 / 0 0 0 | 77.8 76.4 77.8 / 77.2 79.2 78.4 / 75.7 74.8 76.2 | 0 0 0 / 0 0 0 / 0 0 0 | 71.9 / 27.1 / 70.4 | 0 / 0 / 0 | 100.2 / 101.1 / 94.6 | 0 / 0 / 0 | cap12, atwork8 | two-5ms-1-shipped: the probe hold: p99 526 ms, over 500 ms, the probe lift: p99 524 ms, over 500 ms | none | read |
| 50730233081, 41 | AMD EPYC 9V45 96-Core Processor | other Azure | 40.74 42.64 39.61 / 12.66 13.37 12.74 / 19.15 21.75 21.49 | 0 0 0 / 0 0 0 / 0 0 0 | 92.4 87.4 88.5 / 98.7 96.5 98.6 / 93.4 87.0 93.4 | 0 0 0 / 0 0 0 / 0 0 0 | 75.1 / 27.9 / 78.2 | 0 / 0 / 0 | 101.0 / 101.5 / 96.6 | 0 / 0 / 0 | cap12, atwork8 | two-5ms-1-shipped: the probe hold: p99 542 ms, over 500 ms, the probe lift: p99 522 ms, over 500 ms | none | read |
| 50730233081, 42 | AMD EPYC 9V74 80-Core Processor | other Azure | 41.24 47.45 53.54 / 15.03 14.66 16.12 / 22.2 24.11 28.7 | 0 0 0 / 0 0 0 / 0 0 4 | 76.8 74.3 73.2 / 78.4 81.2 79.9 / 77.2 73.0 72.2 | 0 0 0 / 0 0 0 / 0 0 0 | 73.2 / 27.3 / 66.7 | 0 / 0 / 0 | 96.1 / 93.2 / 92.8 | 0 / 0 / 0 | cap12, atwork8 | two-5ms-1-shipped: the probe hold: p99 573 ms, over 500 ms, the probe lift: p99 548 ms, over 500 ms | none | read |
