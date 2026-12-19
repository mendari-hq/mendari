# One organization beside a busy one: the diagnosis, turns, and their trial

2026-12-19. [Engineering standard, row 5](../../../docs/engineering-standard.md) **stays open**.
This note says why a busy organization (A) slows a lightly loaded one (B), what was built for it,
what was rejected, and the rule of the trial that decides. What was built is **off** unless
`MENDARI_TURNS` is set, and no default changes. The trial has not run on GitHub's runners. Every
figure below is from one Mac and is an indication only.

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
Slots, shares and refusals are untouched: nothing is refused for a turn, and no outcome, cap,
record or event changes but the times in them.

- **Light or busy** is measured by max-min over each organization's recent demand. A new
  organization is busy until seen to be light.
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
trial of larger values. After a second organization is seen, the limit stays for up to 60 s.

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
(it did [on the Mac itself](#local-runs-of-what-was-built)). They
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
| Isolation with turns: the job's own check, 20% | Missed, spoiled or lost in 2 pairs of 30 at most | Missed in 5 or more |
| B refused with turns, in any phase | Never | Once |
| Something broken that the shipped server did not break | Never | Once |
| The job's other checks (overload, orgs, requests unanswered), and each pair's floors | Behind the shipped server in at most 2 more pairs than ahead | Behind more often than a fair coin gives 2.5% of the time |
| Decisions accepted in the overload, all pairs | 95% of the shipped server's | Under it |
| A's decisions accepted beside B, all pairs | 50% of the shipped server's | Under it |

Anything else is `undecided`. The job's other checks are read against the shipped server's, since
that fails `overload` by itself now and then (3 of 30 runs in the matched cap trial). Isolation is
not: beside nobody the check fires in about 1 run of 20, and a server that quiet passes 81% of the
time, while one that misses in 23% of its runs or more passes 2.5% of the time at most. The two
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

## Local runs of what was built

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
