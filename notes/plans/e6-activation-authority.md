# E6 activation authority rehearsal

Offline slice of ADR-0040 and the E6 plan at `3fd582ff`, applied to `0a93aa3c`.
Production activation remains disabled. There is no installed transition, command,
startup hook, writer change or deployment adapter.

## Interface

`mendari.core.activation.PairedPreflight` takes independently configured deployment
and database IDs, the exact expected store tuple, predecessor and candidate image
digests (`sha256:…`) and a `StorePlan` for each store in engine, registry order.
Include an unchanged peer. Each `Catalog` holds the full mark, layout and bare
SHA-256 digest. Resolve any dry-run blockers before constructing this typed input.

`Transition.from_preflight(report, transition_id=…, evidence=…, restore_database_id=…,
repair_image=…)` binds every field to a digest alongside the immutable ID.
The authority must already trust that exact intent. Evidence references identify
the predecessor suite, exclusion and drain, quiescent backup, parity and the
restore and repair probes. A digest alone establishes none of those facts.

Acquire the exclusive run through `Authority.acquire(plan, run_id, owner)`.
`mendari.core.activation_controller.Controller(authority, receivers).advance(plan,
lease, goal)` performs or reconciles one step. Use the returned lease. The
authority records intent before dispatch. Each receiver checks ownership, expiry,
the exact outstanding step and nonce, and actual state while atomically consuming
the permit and recording its result. Resume by reading the committed receipts and
both catalogs. Only proven absence permits dispatch. An unknown outcome stays closed.

- **Activate.** Freeze, drain, verify the copy, visit all configured stores, verify
  the pair and record admission before routing. A fresh serving grant follows
  route confirmation. Expiry or takeover closes access.
- **Return.** Validate the predecessor on the same copy only within its writer
  generation. An unchanged registry still needs independent exclusion.
- **Restore.** After crossing a mark, verify and route only the bound quiescent
  copy on a distinct target. Preserve the original. Any admission attempt or
  intervening work precludes this exit.
- **Repair.** After admission, re-isolate and verify the pinned compatible repair
  on the current database. Preserve subsequent work. No automatic rollback.

## Evidence and limits

Run `uv run --offline --frozen pytest tests/test_activation.py` with no database
URL. The first collection failed on the absent module. Later tests reproduced
a repeated unchanged-registry step after receipt loss, a vanished backup before
the first store, a changed restore destination after probing and conflicting
historical owners. All four now refuse.

On 2026-12-12, 231 tests passed on each of Python 3.11.14, 3.12.12 and 3.13.8.
The matrix covers seven interruption points at each of 17 steps, takeover on
both sides of commit, and 34 abrupt process exits without Python cleanup.
The 3.12 run covered all 228 statements and 40 branches in the two new modules.

The fixture uses fictional engine marks 40 and 41 and an unchanged registry 4.
One disposable SQLite file holds a logical clock, one approved run, synthetic
descriptors, receipts and a consumption index. It exercises control flow only.
It provides no independent fencing, authenticated evidence, application database
restore, live access control or release approval.

Before any real activation, require the published bridge and predecessor-suite
proof, verified artifacts and backup, a separately operated authority, enforced
exclusion of old roles, workers, signers and direct and pooled sessions, paired
runtime admission, and actual image rollback and repair drills. The integration
owner also needs to register both modules in the reviewed parser inventory.
