# E7. Scoped key provider trial

Row 10 of the [standard](../../docs/engineering-standard.md), from
[ADR-0041](../../docs/decisions/ADR-0041-organization-data-and-scale.md), section 2, and the
[E7 plan](e7-organization-data-and-scale.md), section 3. Test support only. Nothing in the
product imports it, and no reader, writer, setting, schema or pin changed. Row 10 stays open.

**A mocked adapter proves the client protocol only.** The manager here is an object in the test's
process, with its keys in memory. These results say that a client built this way fails closed and
stays within its bounds against a manager that behaves as the interface says. They say nothing of
custody, of a real service's delays, limits or price, or of whether a real service enforces a
revocation. Hosted and disconnected sites each need their own authorized, disposable installation.

## What was built

- [`tests/support/e7_key_provider.py`](../../tests/support/e7_key_provider.py)
  - `ScopedKeys`, the interface: `authorize`, `unwrap`, `wrap`, `rewrap`, `version`, `revoke` and
    `sign`, each naming an owner, a purpose and a version (`version` looks the last one up).
  - `KeyClient`: leases, the bounded cache, the slots and their queue, and the refusals.
  - `SyntheticManager`: AES-256-GCM and Ed25519 keys of its own for each scope, with a fault or a
    delay set for each kind of call.
  - `simulate`: an event loop whose time jumps to the next timer. No test waits for real, and a
    state where nothing can run again is an error (`Deadlock`).
- [`tests/test_e7_key_provider.py`](../../tests/test_e7_key_provider.py). The figures below are
  its constants. They are simulated time, and exact.

## The parameters

| Parameter | Value | From |
| --- | ---: | --- |
| Cached versions, for one process | 256 | the E7 plan |
| Cached bytes | 4 MiB | the E7 plan |
| Manager requests at once | 8 | the E7 plan |
| Requests waiting for a slot | 32 | this trial |
| Wait added to one request, queue included | 250 ms | ADR-0041 |
| One manager call | 1 s | this trial |
| Lease, the revocation window | 30 s | this trial: **the operator's to choose** |
| Age at which a lease is confirmed again | 5 s | this trial |

## What it showed

- **Separation.** Owners A and B hold the same row id, purpose and column. Each of the 11 fields
  of A's envelope, replaced by a genuine one from elsewhere, is refused, with the cache cold or
  warm, at A's place and at the place the altered envelope names. The reader was authorized for
  every scope, so the refusal is the envelope's.
- **Faults.** Unavailable, unauthorized, unknown version, invalid tag, destroyed and hung each
  have a class of their own on each of the seven calls. The refusal's words are fixed. The
  manager's response is absent from the message, the traceback and the exception chain. A hung
  `authorize` or `unwrap` reaches a lone request as `ColdMissRefused` at 250 ms, because the
  request stops waiting before the call is given up at 1 s. A client cannot tell a slow manager
  from a hung one sooner.
- **Locks.** No manager call starts under the fake database's lock, and joining a load already
  under way there is refused too. A lease taken before the lock serves under it.
- **Coalescing.** Twenty identical requests make one `authorize` and one `unwrap`. Another reader
  of the same version makes its own two, and a reader who is refused gets nothing from either.
- **Fencing.** An operation whose lease ended is refused even when its reader has a new lease. An
  operation longer than the window renews as it goes or is refused before it starts.

### Cold misses

A cold miss is two calls in a row, `authorize` then `unwrap`.

| Round trip | One cold miss | 40 owners at once: served | Refused | Last settled |
| ---: | --- | ---: | ---: | ---: |
| 0 ms | served, 0 ms | 40 | 0 | 0 ms |
| 10 ms | served, 20 ms | 40 | 0 | 100 ms |
| 100 ms | served, 200 ms | 8 | 32 | 250 ms |
| 500 ms | refused at 250 ms | 0 | 40 | 250 ms |

With 100 owners at once at 10 ms, 40 are served and 60 are refused at once, the queue being full.
A warm hit makes no call.

**Above 125 ms a round trip, no cold miss can fit in 250 ms**, and trying again does not
help, because a load nobody waits for is cancelled. At 100 ms, eight slots serve eight new owners
in each 250 ms. A manager that far away needs both answers in one call, keys loaded before the
requests that need them, or another bound.

### How long a revoked reader reads on

One read every 250 ms in a process that is not told of the revocation. The revocation is tried 1
ms after the manager's answer to a renewal and at each 250 ms of the cycle after it. The figure is
the last value read, in the worst case tried.

| Round trip | Manager reachable | Partition, calls fail | Partition, calls hang |
| ---: | ---: | ---: | ---: |
| 0 ms | 4.749 s | 29.749 s | 29.749 s |
| 10 ms | 4.754 s | 29.879 s | not tried |
| 100 ms | 4.799 s | 29.749 s | not tried |

The bounds are what to plan with: the renewal age plus a round trip and the time between two reads
when the manager is reachable, and the whole window when it is not. No read came after the instant
`revoke` returns as `ends_at`, before which nobody may say the reader has lost access. A
revocation made through the same process stops its reader at once, confirmed or not.

### Calls by kind

Three owners in one process for a minute, each written once and read once a second, with a
signature every ten seconds: 183 requests for a key.

| Kind | Calls |
| --- | ---: |
| `wrap` | 3 |
| `authorize` | 39 |
| `unwrap` | 6 |
| `sign` | 6 |

The authorizations dominate: 720 an hour for each reader, scope and use that stays busy in each
process, whatever its traffic. `unwrap` is paid once for each of them, and again after an eviction
or a lease that ended. No durable preparation exists here to count, and no price: both need a
manager.

## What the operator must still decide

1. The manager for hosted deployments and for a site without a cloud, and who holds custody,
   recovery and its quorum, and in which jurisdiction.
2. The revocation window. It is also how long a manager may be out before work stops, so a short
   one costs availability and a long one costs the time a revoked reader keeps.
3. The renewal age, against the price and the request limit of the manager chosen.
4. Whether 250 ms holds for that manager's measured delay, or what changes if it does not.
5. The longest operation to cover with one lease, and which ones must renew.
6. What serves while the manager is out. The trial refuses everything without a lease. The
   authority to stop an agent must not depend on it.
7. Who may revoke, rotate and destroy, and what evidence of destruction is enough.
8. The allowance for clocks. A lease is counted on the client's monotonic clock from before it
   asked. Two clocks that run at different rates, or a machine suspended, need a margin.

## What this leaves out

- **The product's own shape.** The audit store runs in threads. This client runs on an event
  loop, which is what makes the trial exact. The port, with real locks and threads, needs these
  same tests.
- The check of the active version at the committing write, which only a database can make, and the
  limit on values sealed under one key.
- The record of revocations and destroyed versions kept outside restorable data, restores, two
  processes writing across a change of version, and lost responses around a durable step.
- An entry is dropped at the next request once its lease ends. An idle process keeps the key's
  bytes in memory until then, though it cannot use them.
- The deployment and the store are not yet part of a scope, as ADR-0041 asks of the real format.
