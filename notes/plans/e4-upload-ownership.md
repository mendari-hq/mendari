# Multipart completion under engine /5

Implementation of the [upload section](e4-replay-completion.md)
of ADR-0037. The two consumers are signed archive admission and dataset
creation. Either can be retried with a caller key. Both must serialize use
of the same upload, including when a caller omits the key.

## Storage and lifetime

Keep the existing schema. The scoped caller key reserves a typed work id
and a digest of the upload id, declared size and SHA-256. For an inline
dataset the request body already fixes the bytes. When a result commits,
the key names the verified creation event and its original answer.

Use one additional internal row in `idempotency_keys` per upload being
joined. The principal has a reserved, typed prefix and the generated
upload UUID. The row has a fixed domain-separated key hash, independent
of the deployment's rotating input key. No authenticated principal can
select this namespace. Only the owner, generation, server-clock expiry,
state and digests are required. Never put a case, file, report, path or
actor-supplied text in the row. The row lasts through expiry of the
underlying upload. Refuse uploads past their one-day lifetime at use,
even if housekeeping has yet to reach them.

Every binary that can stage or consume an upload must use this protocol.
Drain earlier writers first. An older binary can still ignore the internal
row. A released writer could also consume an upload and leave its bytes
behind after failed cleanup. Earlier releases issued version 4 UUIDs.
The new writer uses a version 5 UUID under a fresh random namespace for
each upload. The id remains opaque to clients. A pre-cutover upload is
ineligible for parts or consumption. Let those bytes expire and start
the upload again. The database clock supplies the creation time and
one-day cutoff, including for the sweep. A spent marker remains until
at least that cutoff. No guarantee here survives an independent rollback
of the database.

## Order and evidence

1. Recheck the current person and permissions. Resolve any earlier committed
   answer before rejoining bytes or testing the current quota. Check the
   day's quota before joining a new request. A retry of an admitted version
   returns the original draft metadata, even after a later promotion.
2. Acquire the upload under its existing unchained parent lock, then read
   the internal row and database time. A live owner causes a retryable
   refusal. A spent upload is unavailable. Reserve or take over an expired
   attempt with a fresh owner and a bounded lease. A missing commit reply
   requires confirmation of that exact owner before assembly. A blocked
   caller holds no chain lock. A part write uses the same parent-first
   order and rejects a live or consumed upload. An earlier keyed part
   receipt may still replay. Stale cleanup must skip active uploads.
3. Join after that short transaction. Require contiguous ordinals, exact
   length and digest. Check the sealed dataset against the write budget,
   including the full metadata, guarded writes and creation event, before
   sending it. Keep provider, detector, signature and archive work
   and file storage outside the chain. Denied work cannot publish. A busy
   refusal leaves the parts available and may release only its own lease.
4. At the final locked opening take the exact upload and its owner without
   waiting. Verify the pinned digest, generation, expiry and usable state.
   The single conditional write guards both ownerships at commit. The
   caller guard may read the internal row it conditions, as ADR-0038 allows.
   Writes to these two rows are disjoint. Without a caller key the internal
   update itself is the guard. A losing update must publish no business row,
   usage, event or input. Keep the existing one statement with COMMIT.
5. That transaction marks the upload consumed. In a later unchained
   transaction delete its parts and parent by key. A lost deletion reply
   cannot permit a new use. The ordinary expiration sweep can finish this
   cleanup after an interruption. Replaying a caller key requires no file.
6. For an ordinary terminal content rejection after joining, record a fixed
   refusal code, status and proof together with consumption before cleanup.
   The first authorized answer may show the normal detector report. A retry
   may repeat only the recorded refusal, never reconstruct the report.
   Missing uploads, absent evidence, transient errors and expired ownership
   cannot prove successful consumption.
7. On a lost unkeyed reply, require the committed guard count or a matching
   terminal row for this exact upload, generation, claimant, fingerprint
   and status. An unavailable confirmation returns `PartlyDone` without
   retry advice. A failed refusal before commit releases only its own lease.
   Organization storage limits can change. A shortage returns 413 with
   the parts still staged. A per-object write limit consumes the upload.
   Ineligible earlier uploads retain normal expiry and occupy no pending slot.

## Acceptance

Test both consumers, the unkeyed path, same and different caller keys,
two consumers racing a part replacement, expired owner takeover, wrong
organization, wrong declared hash or size, detector or signer refusal,
quota and capacity failures, first and last parts, and stale cleanup.
Interrupt before and after each durable transition, including a committed
guard with no returned counts and a committed rejection followed by lost
cleanup. Verify scoped counts, complete audit history and zero repeated
publication. Measure the additional unchained trips and the exact write
shape, rows and parameter bytes of a full upload on SQLite, PostgreSQL
and transaction-mode PgBouncer. Keep the unchanged statement limit.

## Local results

The SQLite, direct Postgres and transaction-pooled selection passed
128 checks. Lost commit counts were exercised at acquisition, publication
with and without a caller key, and terminal rejection. The tested draft
write reached 50 parameters and the dataset write 51. Each remained one
statement under the chain lock. The independent stored hash and actual
size were checked again before publication. The byte-limit test measured
the complete write and then refused it with a limit one byte lower. The
browser selection included a three-MiB part followed by a short final
part and a dropped response after every successful stage.

On the integrated store, 42 additional SQLite and Postgres cases covered
the final daily quota place, temporary byte shortages, older uploads,
lost replies and failed confirmation reads. With the quota row present,
the opening and final count returned up to 22 rows for a draft and nine
for a dataset, one above the previous observations for each site. The
same one-statement bound and previous parameter and byte limits held.
The row inventory records these two measured increases.
