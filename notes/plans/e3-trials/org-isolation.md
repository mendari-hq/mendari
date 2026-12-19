# One organization beside a busy one: the diagnosis, turns, and their trial

2026-12-19. [Engineering standard, row 5](../../../docs/engineering-standard.md) **stays open**.
This note says why a busy organization (A) slows a lightly loaded one (B), what was built for it,
what was rejected, and the rule of the trial that decides. What was built is **off** unless
`MENDARI_TURNS` is set, and no default changes: [its trial](#the-trials-verdict-not-shown) on
GitHub's runners ended `not shown`. Every other figure below is from one Mac and is an indication
only.

## Why B is slow

Up to 16 of A's decisions run at once in a process that can run about one at a time. The
connection pools are where that queue shows, not its cause. Means over B's three slowest
successes, in ms (`load_job.py --diagnostics`, engine and Postgres on the same two processors):

| Stage | B alone | B beside A |
|---|---|---|
| The event loop's queue, sending the response | 0.6 | 6.4 |
| A server thread | 0.2 | 7.5 |
| Readers, writers and counters pools | 0 | 17.6, 2.3 and 78.8 |
| The pool's connection check | 0.9 | 15.6 |
| Transactions | 3.5 | 44.8 |
| The chain's lock, waited for and held | 0.4 and 2.1 | 2.2 and 8.1 |
| Other work in the process | 5.7 | 12.6 |
| **Total** | **13.6** | **196.0** |

- About half is a queue for a pool. With pools of its own B was no faster: the wait moved into the
  transactions and the work around them.
- About 73 ms is the same round trips and Python taking many times longer, because each must get
  the interpreter's lock and a processor back from among A's threads.
- B waited for no slot, so no rule about slots reaches the cause.
- Once A is held back, B's slowest requests still lose 1 to 3 ms to A's requests arriving. On
  CI's runners B's p99 beside the strangers, whose requests never reach a decision, is a median
  1.23 times its p99 alone, and over 1.2 in 39 of 60 reports. **So 1.2 may be out of reach of
  any rule in a process that still receives A's traffic.**

## Turns

While two organizations are at work in a process, the busy ones work on at most `MENDARI_TURNS`
decisions at once between them, and start none while a lightly loaded one's runs. The rest wait
their turn. `src/mendari/core/turns.py` says the rule in full, and `tests/test_turns.py` holds it.
Slots, shares and their rules are untouched: nothing is refused for want of a turn, and no outcome,
cap, record or event changes but the times in them. The slots can fill sooner, though
([below](#a-starved-machine-turns-refuse-b)).

- **At work** is a decision running or waiting, or one in the last 2 s. One organization alone is
  never limited.
- **Light or busy** is measured by max-min over each organization's recent demand. A new
  organization is busy until seen to be light. A light one's decision starts at once only while
  it has fewer than `MENDARI_TURNS` running and none waiting: the rest of a burst waits as a busy
  one's does.
- **Who is next**: a new organization, then one whose demand is light, then the one that had its
  turn longest ago.
- **A turn is given up** for a remote call, for a caller slow to send its body, and, by a busy
  decision, before it opens a database session while a light one runs. It is never waited for with
  a connection, a row or the chain's lock held.
- **Every wait ends**: 1 s each, sooner where the work's own time ends. The decision then goes on
  without its turn (`mendari.turns.forced`).

**What was added to the chosen design while building it**, each with its test:

1. One decision's waits come to 5 s at most. Without it a decision of many database sessions could
   wait 1 s at each.
2. A wait moves the deadline the decision's calls share by as long as it took. Otherwise a wait
   could make a call run out of time, and so change an outcome from automated to review. Two limits
   remain: a wait inside a pair of calls made together (`MENDARI_PROVIDER_DRAW_WIDTH=2`) moves only
   that call's own time, and a linked FHIR read given its instant beforehand is not moved. There a
   later call may be cut sooner, by the wait at most, and the decision then falls to review, never
   to automation.
3. The wait for the request's body holds no turn after 10 ms.
4. Reads from a FHIR server count as remote calls, as a model's do.
5. A stop only raises a flag, since a signal may interrupt the thread that holds the lock. Whoever
   waits is let go as the next decision's work ends.
6. The 10 ms timer and the return from a call take one lock, and each time away has its number, so
   a late timer never takes the turn of a decision already back.

**What it does not do.** Each process knows its own traffic alone, so organizations served by two
processes still meet at the database. Evaluations, job slices, a draft's tests and connection
checks take no turn. On SQLite no decision steps aside at a session. With the database 1 to 5 ms
away, 1 leaves the processor idle during round trips and A slower: do not set it there before a
trial of larger values.

**What a busy organization can tell, and lose.** The limit stays for 2 s after another
organization's last decision. So an organization can tell from its own speed that another sent this
process a decision in the last 2 s: not which, how many or what. Slots tell it only that a second
was ever seen. Any rule that holds one organization back for another tells it something of the kind,
and 2 s keeps it as short as the demand's own average. One decision every 2 s keeps the limit on.
One a minute costs a busy organization 2 s in 60. A light organization that asks less often than
every 2 s finds the busy one's decisions already running: its own starts at once, and they step
aside at their next session. How much slower that makes it is **not measured**.

## What the review changed

2026-12-19, before any dispatch, so the trial's rule keeps its name:

1. **A burst after a pause ran freely.** Demand is an average over 2 s, so after 7 to 60 s of quiet
   an organization's 16 decisions at once were all light, and a new organization waited behind all
   of them. Now only the first is light, the rest take turns, and a new organization is next.
2. **The limit stayed for 60 s** after one request of another's, so one decision a minute held a
   busy organization back for good. Now 2 s. Demand is still remembered for 60 s.
3. **The trial could say `shown` falsely**, three ways. A break by the shipped server excused any
   by turns: now each kind is counted, and turns may break nothing. B slow alone with turns made
   the ratio pass: now B beside A is read against B alone as shipped too. A pair where A did not
   slow B as shipped counted as held: now it is spoiled.

**The diagnosis's figures**, from a prototype, with an idle-priority spinner on the two processors
(below), 60 s a run:

| Rule | B's p99, alone to beside A (ms) | Times | A a second beside B |
|---|---|---|---|
| As shipped | 18.2 to 191.9, 9.3 to 172.8, 11.1 to 180.6 | 10.5, 18.5, 16.3 | 132 to 138 |
| A capped at 1 | 11.1 to 16.7, 11.0 to 18.0 | 1.50, 1.64 | 102 to 104 |
| [The admission note's](../e3-admission-fairness.md) rule, H = 1 | 8.8 to 18.8, 8.5 to 17.9 | 2.13, 2.12 | 102 to 103 |
| Cap 1, and A refused while B runs | 10.3 to 14.1 | 1.36 | 97 |
| Turns, no step aside at sessions | 8.5 to 14.6, 9.8 to 13.2 | 1.71, 1.35 | 144 to 148 |
| **Turns** | 9.3 to 13.8, 10.4 to 11.8, 9.7 to 11.6, 9.0 to 12.8 | **1.49, 1.14, 1.20, 1.42** | 144 to 148 |
| Turns, with `--diagnostics` | 9.8 to 12.7, 9.1 to 12.5 | 1.29, 1.38 | 147 to 148 |

So turns took B from 10 to 18 times its p99 alone to between 1.1 and 1.5, and A lost nothing there
(it did [on the Mac itself](#local-runs-of-what-was-built-before-the-review)). They
met 1.2 in two of six runs. **They are not expected to hold 1.2 in every run.** With an agent's
service 300 ms away B's p99 was 353 ms with turns, 496 as shipped and 332 alone.

**A trap.** On a quiet Mac B alone is slower than beside A (an idle processor is slow to wake), so
every rule seems to pass. Ratios taken without a spinner were thrown away.

## Rejected

| Rule | Why |
|---|---|
| The admission note's spare slot and burst limit | 2.1 times, and A down to about 102 a second. It decides only when work starts, so one of A's decisions is nearly always running |
| A smaller share (1, 2 or 4) | 1 gives 1.5 to 1.6 times, 2 and 4 are worse. It would refuse B's own overlapping calls, and starve slow models |
| Cap 1, and A refused while B runs | 1.36 times, and A loses about 30% |
| Pools or threads of B's own | The wait moves to the processor and the interpreter's lock. Pools would also break the connection budget |
| The chain's lock in fair order | At most 2 of 196 ms to gain, in the store's most sensitive code |
| Cheaper refusals alone | What slows B is A's admitted work. The natural next step if the trial misses narrowly |
| A shorter interpreter switch interval | No gain |
| `MENDARI_TURNS=2` | 1.7 to 2.2 times on two processors |
| No step aside at sessions | 1.35 and 1.71 times |
| Giving the turn up at once for every call | 1.24 to 1.40 at the median against 1.06: A starts during B's short call |
| A new organization taken as light | 2.25 to 3.30 times: A's first burst ran freely |
| A process for each organization | Not measured. The only one that also removes the cost of arrivals, and it needs routing, memory and connections. The fallback |

Not measured at all: PgBouncer, two processes, 1 or 5 ms to the database, CDS Hooks, evaluations
beside decisions, and any of it on a GitHub runner.

## The trial (`mendari-org-isolation/1`)

`tests/support/org_isolation.py` holds the rule, written and tested (`tests/test_org_isolation.py`)
before any run. It is made as the [matched cap trial](load-diagnostics.md) is: a pair is the
ordinary job's two parts run twice on one runner, as shipped and with `MENDARI_TURNS=1`, in an
order the repeat sets. Ten pairs make a dispatch and three dispatches at one commit make the trial.

| Read | Needs, for `shown` | Alone makes it `not shown` |
|---|---|---|
| Isolation with turns: the job's own check, 20%, against B alone in the same run | With the line below: missed, spoiled or lost in 2 pairs of 30 at most | Missed in 5 or more |
| The same check, against B alone as shipped in the same pair | As above | Missed in 5 or more |
| B refused with turns, in any phase | Never | Once |
| Something broken with turns (a decision lost, a chain that does not verify, a wrong answer) | Never, whatever the shipped server broke | Once more often than the shipped server did, by kind and part |
| The job's other checks (overload, orgs, requests unanswered), and each pair's floors | Behind the shipped server in at most 2 more pairs than ahead | Behind more often than a fair coin gives 2.5% of the time |
| Decisions accepted in the overload, all pairs | 95% of the shipped server's | Under it |
| A's decisions accepted beside B, all pairs | 50% of the shipped server's | Under it |

Anything else is `undecided`. The job's other checks are read against the shipped server's, since
that fails `overload` by itself now and then (3 of 30 runs in the matched cap trial). Isolation is
not: beside nobody the check fires in about 1 run of 20, and a server that quiet passes 81% of the
time, while one that misses in 23% of its runs or more passes 2.5% of the time at most. The second
check makes that 54% or more: in the matched cap trial's 30 pairs, B alone was over the margin of B
alone in the pair's other run 2 times in 60. A pair where the shipped server isolated B too is
spoiled: it did so in none of those 60 runs, and where it does (the trap above) every rule passes.
The table gives B's p99 alone and beside A in ms, beside their ratio. The two
floors are the draft ones of the admission note, which the owner has not approved. Every pair's
p99 ratio beside the strangers is in the table too: it is the cost of arrivals alone.

**By the figures above, `not shown` is the likelier verdict**: at 1.1 to 1.4 times, more than four
pairs of thirty would miss 1.2. It would then say how far turns got, and whether the strangers'
ratio already takes the margin. The margin is not to be widened for it.

```sh
gh workflow run load.yml --ref BRANCH -f org_isolation=true      # three times, at one commit
gh run list --workflow load.yml --event workflow_dispatch --limit 1000 \
  --json databaseId,displayTitle,event,headSha,number,status > dispatches.json
gh run download RUN_ID --pattern 'org-isolation-*' --dir reports/RUN_ID   # for each of them
uv run python -m tests.support.org_isolation reports --dispatches dispatches.json
```

Do not run a lost repeat again (the rule counts it as lost), and change none of the files the
reader hashes between the dispatches. `shown` would not close row 5. It would hold for one process
beside its database with the setting on, and the owner decides the default.

## Local runs of what was built, before the review

2026-12-19, on a 10-core Mac with one idle-priority spinner, Postgres in Docker's virtual machine,
other work on the host (load 3 to 7). They prove that the harness works, and nothing else.

**One pair** (`--org-isolation default`, then `turns1`, the local baseline's offers, 2.6 minutes
each), nothing spoiled in either run and B refused in none:

| | As shipped | `MENDARI_TURNS=1` |
|---|---|---|
| B's p99 alone, beside strangers, beside A, writer stopped (ms) | 22.0, 20.0, 217.6, 227.2 | 21.1, 20.7, 17.1, 175.6 |
| Decisions accepted in the overload | 6,705 | 6,703 |
| A's accepted beside B | 1,586 | 1,232 (78%) |
| Waits for a turn in `orgs` (ran out) | 0 | 5,110 (0) |
| The job's other checks | held | `orgs` failed: 32 refusals of A's in over 100 ms, the slowest 236 |

The reader refuses both reports, since no dispatch made them. With turns one hold of the chain's
lock lasted 258 ms with the writer stopped, about as long as the late refusals and B's p99 there:
it looks like one stall, as another job began on the host. None of the three runs below has one.

**Five more runs of `orgs` alone**, at CI's baseline's offers (turns, shipped, shipped, turns,
turns), and two of the diagnosis's prototype, to compare it with what was built:

| Run | B's p99 alone (ms) | Beside A (ms) | Writer stopped (ms) | A's accepted beside B |
|---|---|---|---|---|
| Shipped | 61.6, 43.0 | 195.9, 203.3 | 204.7, 194.0 | 1,766, 1,755 |
| `MENDARI_TURNS=1` | 33.3, 73.5, 43.1 | 19.8, 16.7, 17.9 | 17.9, 16.3, 16.9 | 1,305, 1,331, 1,309 |
| The prototype | 44.9, 45.8 | 19.3, 18.6 | 17.6, 19.8 | 1,297, 1,322 |

- **B's ratios here are false passes** (0.4 to 0.8 times): alone it met the trap above, spinner or
  not. Only the absolute figures beside A say something, 17 to 20 ms against 196 to 218.
- What was built does what the prototype did.
- **A accepted 74 to 78% of what it does as shipped**, where the diagnosis, with Postgres on the
  engine's own two processors, saw no loss. Round trips into the virtual machine leave the
  processor idle, and one decision at a time cannot fill it. That is the cost the limits above
  expect of a database further away. It is over the 50% floor, and the owner should know of it.

## After the review

The same day and Mac, the `orgs` part alone at the local baseline's offers (B 19.5 a second), one
spinner, the arms in alternation. "Before" is the build the review read (`d482e9c8`).

**A quiet host** (load 4 to 7 as each began). B was refused in no run:

| Run | B's p99 alone (ms) | Beside A (ms) | Writer stopped (ms) | A's accepted beside B |
|---|---|---|---|---|
| Shipped | 36.4, 21.3 | 228.2, 264.5 | 267.5, 253.3 | 1,547, 1,406 |
| `MENDARI_TURNS=1`, before | 22.7, 22.6 | 23.0, 24.6 | 17.3, 22.7 | 1,114, 1,185 |
| `MENDARI_TURNS=1`, now | 21.6, 21.5 | 19.2, 20.3 | 20.5, 23.1 | 1,142, 1,134 |

So the review's changes cost B nothing here, and A still accepts about three quarters.

### A starved machine: turns refuse B

With thirty more busy processes on the ten cores (load about 45 while they ran):

| Run | B's p99 beside A (ms) | B refused, of 293 | A's accepted beside B |
|---|---|---|---|
| Shipped | 710, 620 | 0, 0 | 606, 683 |
| `MENDARI_TURNS=1`, before | none: over 1 in 100 refused | 102, 65 | 184, 214 |
| `MENDARI_TURNS=1`, now | none: over 1 in 100 refused | 71, 68 | 222, 218 |

The whole trial job met the same by accident, as other work came to load the host (36 to 45): with
turns B was refused 149 and 210 times beside A. The shipped runs before and after them, on a host
less loaded, refused it never.

**Why.** One decision at a time then does about half the work in all that sixteen do, since each
spends most of its time waiting for a processor or for Postgres. B's own decisions take more than
half of that, so B is no longer light. It alternates with A, its decisions queue, and its slots run
out. A database some milliseconds away should do the same, for the same reason (not measured).
**Turns help only where one decision at a time nearly fills the process's capacity.** The trial's
rule already ends at `not shown` with one refusal of B, so it can tell if a GitHub runner is such a
machine. Nothing here makes the number of turns follow the machine. That would be the next design
step, before any default.

## The trial's verdict: `not shown`

2026-12-19, three dispatches at commit `52239044` (runs
[50479044450](https://github.com/mendari-hq/mendari/actions/runs/50479044450),
[50479051635](https://github.com/mendari-hq/mendari/actions/runs/50479051635) and
[50479059315](https://github.com/mendari-hq/mendari/actions/runs/50479059315)), 30 pairs, none
spoiled, none lost, read by the rule as it was written. **Turns stay off by default.**

| What was read | Result |
|---|---|
| Isolation with turns, against B alone in the same run | Missed in 22 of 30 (5 make it `not shown`) |
| Against B alone as shipped | Missed in 24 of 30 |
| B refused; something broken | 0; 0 |
| The job's other checks | Behind the shipped server in 7 pairs, ahead in 2 |
| Accepted in the overload | 96.7% of the shipped server's (95% needed) |
| A accepted beside B | 85.5% of the shipped server's (50% needed) |

Medians over the 30 pairs, with the least and the most:

| | As shipped | `MENDARI_TURNS=1` |
|---|---|---|
| B's p99 alone (ms) | 19.2 (11.5 to 25.8) | 19.2 (11.6 to 25.1) |
| B's p99 beside A (ms) | 312.9 (188.4 to 511.3) | 24.1 (15.1 to 31.2) |
| Beside A, over alone | 17.8 (11.2 to 21.6) | 1.28 (0.87 to 1.67) |
| Beside strangers, over alone | 1.26 (0.90 to 1.81) | 1.25 (0.86 to 1.74) |

**What is left is the cost of arrivals** (a reading made after the runs, which changes no verdict).
Beside strangers, who are refused before any decision, B already passes 1.2 in 21 of the 30 runs
with turns. B beside A is 1.00 times B beside strangers at the median (0.83 to 1.29). So a rule
about whose decision starts next has little left to give, and the 20% margin is not met on these
machines until an arrival that will be refused costs less processor time, or each organization has
a process of its own. Cheaper arrivals come first: they help the server as it ships too.
