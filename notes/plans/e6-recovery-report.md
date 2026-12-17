# E6 recovery drill report, a draft

**Statement 9 remains open.** No keeper or journal exists. The one-machine install's drill
(`tests/test_recovery_drill.py`) writes this report and is judged by it, on a development
machine; what it shows and what it fails are in
[phase 5 of the E6 plan](e6-replay-upgrades-recovery.md#what-one-machine-has-now-2026-12-16). This drafts `mendari.recovery-report/1` and the judge that reads it,
`scripts/check_recovery_report.py`, from
[phase 7 of the E6 plan](e6-replay-upgrades-recovery.md). It stays here, outside
`docs/spec`, while [ADR-0040](../../docs/decisions/ADR-0040-replay-upgrades-and-recovery.md)
is Proposed. Until it is accepted any field may change with no new format number.

A drill leaves two JSON files. The **report** is public: counts, fixed codes, timings and
hashes. The **witness** is private: it lists decisions. Every object is closed (a missing or
an unknown field is refused), every number is a whole number of zero or more, and every time
is in milliseconds. The judge reads at most 1 MiB of a report and 64 MiB of a witness.

## The report

| Field | What it says |
|---|---|
| `format` | `mendari.recovery-report/1` |
| `deployment` | The random id the deployment was enrolled under, 32 hexadecimal characters |
| `profile` | `site`, `hosted` or `sqlite` |
| `mode` | `local` (stores on one machine), `simulated` (a stand-in for a provider) or `live` |
| `release`, `package`, `image` | The version drilled (a tree between releases adds the commit it was built from: `0.5.2+g53635273a1b2`), and the digests of its wheel and of the image drilled |
| `database` | `kind` (`postgres` or `sqlite`), and its version `before` and `after` |
| `registry` | Whether the deployment has a registry, whose two probes are then needed |
| `fixture` | `events`, `organizations` and the `seed` they were made from |
| `load` | `offered_per_s` |
| `time_source` | `witness_monotonic`: one monotonic clock, outside the failed system |
| `evidence` | The SHA-256 of the `witness` file, the `backup` manifest, the `journal` snapshot with its suffix, and the log's `export` |
| `trials` | Each trial, in the witness's order |

A trial holds:

| Field | What it says |
|---|---|
| `kind` | `busy`, `before_acknowledgement` (lost right before a remote acknowledgement), `during_upload`, `idle` or `stale_cut` |
| `fault` | Its `code` (`host_lost`, `database_lost`, `branch_lost`, `file_lost`), and whether it was `injected` |
| `cut` | `requested_ms` and `actual_ms`, on the witness's clock |
| `requests` | `offered`, `admitted`, `failed` and `completed`, for the requests sent by the fault |
| `latency_ms`, `peak_queue` | `p50` and `p99`, and the deepest queue. Reported, with no limit yet |
| `measured` | The eight figures below |
| `stages_ms` | `detect`, `fence`, `stage`, `hold`, `reconcile`, `reopen`, `verify`, `cut_over`, `probe`. They add up to `ready_ms`, so no time is left out |
| `probes` | Each probe's code with `passed`, `failed` or `skipped` |
| `protections` | For `credentials`, `erasures`, `holds` and `effects`, how many were `checked` and how many `missed` |
| `manual_steps` | Every human intervention from the fault to readiness |
| `peak_storage_bytes` | The most storage the recovery used |

The probes are `reader_served`, `decision_held`, `release_refused`, `start_replay_refused` and
`revoked_access_refused`, with `permitted_pull_verified` and `withdrawn_pull_refused` where
there is a registry.

## The witness

`mendari.recovery-witness/1`, the same `deployment`, and for each trial:

| Field | Written by | What it holds |
|---|---|---|
| `kind`, `load_started_ms`, `fault_ms` | The controller | The trial, the start of its load and its fault |
| `acknowledged` | The load's driver | `[id, sent, acknowledged, digest]` for each successful decision, the late ones included. A request answered again on a retry is listed once: when it was first sent, and its first success |
| `restored` | The verifier | `[id, digest]` for each decision the restored, verified database holds, without the probes' and the controller's own, nor those there before the load |
| `heartbeats` | The controller | The time each was sent to the database, oldest first |
| `heartbeats_restored` | The verifier | The positions in `heartbeats` the restored database holds |
| `probes_ms` | The controller | `[code, time]` for each probe |

The restored application writes neither file.

## What the judge computes

`A` is the decisions acknowledged by the fault, `R` the restored ones.

```text
acknowledged   = size(A)
late           = acknowledged after the fault
restored       = size(R)
unacknowledged = in R, never acknowledged
lost           = size(A minus R), plus the late ones not in R
loss_ms        = 0 if A minus R is empty, else fault - its earliest acknowledgement
cut_age_ms     = fault - the last heartbeat restored with every earlier one
ready_ms       = the last probe - fault
reached        = the newest of: that heartbeat, and when each decision in R was sent
```

`reached` bounds the restored cut from below, whatever the report declares: what was restored was
committed after it was sent. What was acknowledged by then was committed before it, so a decision
acknowledged at or before `reached` that is not in R is a hole. Two decisions in flight together may
commit in either order, so one restored decision says nothing of another acknowledged after it was
sent.

A report that gives another value for any of the first eight is refused.

**A trial is invalid**, so no evidence at all, where:

- no fault was injected, or the witness is of another kind of trial;
- an id, or a probe, is listed twice;
- a restored decision's digest is not the one acknowledged;
- an interval is negative: a load, a decision sent, a cut or a restored heartbeat after the
  fault, a probe before it, a decision sent before the load or after its acknowledgement;
- the declared cut is older than `reached`;
- a decision acknowledged at or before the declared cut or `reached` was not restored, or a
  heartbeat restored has an earlier one missing;
- no heartbeat was written or restored, or a required probe was skipped or never seen;
- a registry's probe is listed, and the report says there is no registry;
- a protection was checked on nothing, or missed more often than checked;
- a `stale_cut` trial is not stale: the larger of its `loss_ms` and `cut_age_ms` is within the
  profile's limit;
- more was answered than was admitted, admitted than offered, or offered than the rate allows;
- a trial under load had fewer than 600 decisions acknowledged in any of the five minutes
  before the fault. A burst does not make up for a quiet minute.

**A valid trial fails** on any probe listed as failed, a missed protection, a manual step, a late
acknowledgement that was not restored, or a figure over its limit. A figure equal to its
limit passes.

| Limit | Site | Hosted | Protected SQLite |
|---|---:|---:|---:|
| The larger of `loss_ms` and `cut_age_ms` | 120,000 | 300,000 | 180,000 |
| `lost` | 1,200 | 3,000 | 1,800 |
| `ready_ms` | 900,000 | 1,800,000 | 600,000 |
| Protections missed, and manual steps | 0 | 0 | 0 |

**A report is refused** where any trial is invalid or fails, where it lacks one of the five
kinds of trial, where its fixture is not 100,000 events of two organizations, or where its
profile, deployment, release, package or image is not what the caller says was drilled. Every
trial is printed with its figures, then the worst of each. Nothing is averaged.

The `stale_cut` trial tests the restrictions beyond the loss limits, so the limits of loss and
time, and the rule for late acknowledgements, do not apply to it. Its protections,
probes and manual steps do. It must be past the profile's limit of loss: within it, it has tested
nothing beyond.

## What it does not prove

- **Who wrote the files.** The judge checks hashes, not signatures: the standard library has
  none to check. `--require-live` therefore asks for the witness's hash from its custodian
  (`--witness-sha256`), and the drill's signed evidence is still to be designed.
- **That the other evidence exists.** The hashes of the backup, the journal and the export are
  recorded for a reader to compare. The judge opens none of them.
- **That `mode` is true.** It refuses a drill that says it was simulated, and cannot tell one
  that lies.
- **Hardware, bandwidth and cost.** The plan asks for them beside each result. They have no
  field yet.
