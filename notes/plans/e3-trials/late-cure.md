# The late cure trial (`mendari-late-cure/1`)

Written on 2026-12-20, before any run. The code that reads the runs is
`tests/support/late_cure.py`; its hash is in every report, and a report made with other code is
refused.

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
