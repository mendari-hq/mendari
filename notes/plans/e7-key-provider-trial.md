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
| Cached entries, for one process: one for each reader, use and wrapped key | 256 | the E7 plan, which says versions |
| Cached bytes | 4 MiB | the E7 plan |
| Manager requests at once | 8 | the E7 plan |
| Requests waiting for a slot, and revocations in a queue of their own | 32 each | this trial |
| Wait for a key, a version or a signature, queue included | 250 ms each | ADR-0041, which says 250 ms in all |
| One manager call | 1 s | this trial |
| Lease, the revocation window | 30 s | this trial: **the operator's to choose** |
| Age at which a lease is confirmed again | 5 s | this trial |

The 250 ms holds for each answer, not for a request that needs several: one that loads a key and
then signs may wait twice that, so a real port must carry one deadline through both. `wrap`,
`rewrap` and `revoke` are an operator's work, not a request's. Each call is given up at 1 s, and
its wait for a slot is bounded only by the queue's length. A signature given up at 250 ms may still
have been made.

## What it showed

- **Separation.** Owners A and B hold the same row id, purpose and column. Each of the 11 fields
  of A's envelope, replaced by a genuine one from elsewhere (`format`, which has one value so far,
  by an unknown one), is refused, with the cache cold or warm, at A's place and at the place the
  altered envelope names. The reader was authorized for every scope, so the refusal is the
  envelope's. Where two scopes are made to share one data key, the value's tag alone still refuses
  a move between owners, purposes or versions. A hold taken to seal opens nothing, and one taken
  to open seals nothing.
- **Faults.** Unavailable, unauthorized, unknown version, invalid tag, destroyed and hung each
  have a class of their own on each of the seven calls. The refusal's words are fixed. The
  manager's response is absent from the message, the traceback and the exception chain. A hung
  `authorize`, `unwrap`, `version` or `sign` reaches a lone request as `ColdMissRefused` at 250
  ms, because the request stops waiting before the call is given up at 1 s. A client cannot tell a
  slow manager from a hung one sooner.
- **Locks.** No manager call starts under the fake database's lock, and joining a load already
  under way there is refused too. A lease taken before the lock serves under it.
- **Coalescing.** Twenty identical requests make one `authorize` and one `unwrap`. Another reader
  of the same version makes its own two, and a reader who is refused gets nothing from either.
  **This departs from ADR-0041's proposed bound** of one fetch per cold scope, purpose and
  version: N readers of one cold version make 2N calls and fill N of the 256 entries, so 256
  readers of one version fill the cache. The manager authorizes each reader for itself that way.
  Sizing must count readers, not versions.
- **Fencing.** An operation whose lease ended is refused even when its reader has a new lease. An
  operation longer than the window renews as it goes or is refused before it starts.
- **Revocation.** The manager gives the same end when a revocation is made again, until that end
  has passed. The process that asks denies the reader while it waits, and for good if it hears no
  answer (or its caller leaves), until a later revocation is confirmed. If the manager refuses the
  revocation, the reader has its lease back. Revocations wait ahead of all other calls, so a crowd
  does not keep one from the manager. More than 32 waiting are refused, and the reader stays
  denied in that process only.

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
| 10 ms | 4.754 s | 29.754 s | not tried |
| 100 ms | 4.799 s | 29.849 s | not tried |

**Reachable is not enough: the manager must also be heard in time.** A renewal is given up at 250
ms, the queue included, and one given up leaves the lease as it was. With the lease had at 0 ms
just before, the reader revoked, the delay then raised and no fault set:

| Round trip | Last value read |
| ---: | ---: |
| 100 ms | 4.750 s |
| 240 ms | 4.750 s |
| 300 ms | 29.750 s |
| 500 ms | 29.750 s |

The same holds where the manager answers renewals at once but hung calls keep this process's slots
and queue full:
the reader read on to the last half second of its window.

The bounds are what to plan with: the renewal age plus a round trip and the time between two reads
when renewals finish within 250 ms, and the whole window whenever they do not, whether from a
partition, a slow manager or a crowd. No read came after the instant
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
- A revocation whose answer is not heard is remembered until one is confirmed, with no limit on
  how many. While the manager is out, any caller who reaches `revoke` can so deny a reader in that
  process, authorized or not. A port must check the caller's right before it asks.
- An entry is dropped at the next request once its lease ends. An idle process keeps the key's
  bytes in memory until then, though it cannot use them.
- The deployment and the store are not yet part of a scope, as ADR-0041 asks of the real format.
