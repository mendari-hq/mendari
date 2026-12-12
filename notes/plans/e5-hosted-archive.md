# E5 phase 6. Hosted audit archive on AWS S3

The owner selected S3 Object Lock for the archive on 2026-12-12. The application
database stays on Neon. This is a design for review. Provisioning a bucket,
changing a production role, or locking objects for six years is a distinct
operational step. No live bucket or retention result is claimed here.

## Trust and storage

The archive is a general-purpose S3 bucket in a separate AWS account. The
account's administrator sets versioning and default retention of at least six
years in COMPLIANCE mode before the writer can run. The writer checks the
expected account, region, versioning, mode and duration. A stored configuration
alone cannot prove enforcement. A live acceptance run checks version IDs and
retention on individual objects and attempts forbidden operations under a
disposable prefix. This run requires an account and approval for the cost and
irreversible period. It must not shorten retention, add a delete marker, or
operate on existing log objects.

Object Lock protects a **version**. It permits newer versions and delete markers.
The bucket policy denies delete, retention changes, lifecycle changes, policy
changes and versioning changes to the writer. It requires create-only conditional
writes for immutable objects. Only `checkpoint` and `log-keys.json` may advance,
using the matching ETag of the previous version or a create-only first write.
Keep each version. On a conflict re-read and verify the winner, then restart
from it. Never turn a conflict into an unconditional write.

The writer uses temporary role credentials. The production Vercel identity
trusts only this project's production subject, audience and issuer. Preview,
development and forks cannot assume the role. Never place a long-lived AWS key
in the project. Restrict the target to the configured bucket, account, region
and prefix. Never follow an arbitrary redirect with credentials.

## Published objects

Use the layout in [the log specification](../../docs/spec/log.md) §8.2. Only
hash tiles, immutable head notes, the trust entry, the key document and the
checkpoint are public. Only the public tile and head prefixes are listable.
No event payload, case, nonce outside its entry, credential, or organization
identifier appears in a public object or path. Do not export whole-tree entry
bundles to public storage. Private bundles hold the entries the organization
can prove against the public tiles. The deployment's own stream, bridge and
key leaves require an operator-only bundle for full verification.

Assign a random 128-bit bundle ID once per origin and organization. The authority
is the independent store. A database writer could otherwise remove or roll back
an authenticated local binding. Keep a private, create-only mapping indexed by
a domain-separated keyed digest of the origin and organization. Reserve its
reverse mapping first, also create-only. A writer that loses a race takes the
winner after verifying both directions. A collision gets another random ID.
Use a durable key independent of the rotating signing key, and refuse a missing
or mismatched mapping after the first export of the stream. Reads use a role
scoped to that exact prefix. An authenticated administrator can read only the
binding and signed-size bundle count of their current organization. Register
this check before the general log reader permission. Refuse open mode and
unbound requests, accept no organization or prefix from the browser, and
return no-store responses. An auditor collecting every bundle verifies the result with the
independent verifiers. A tenant holding just its own stream cannot attest the
other streams or a deployment-wide history.

## Commit protocol

1. Load the configured origin and trusted public root from outside the database.
   Bootstrap only from a local signing key bound to that origin or a separately
   configured root. A row cannot introduce its own trust anchor. The first
   public root is immutable. Refuse the wrong origin, root or truncated history.
2. Read the latest locked checkpoint, its keys and the unique preparation that
   follows it, if one exists. A crash between the first key introduction and
   the first checkpoint must not lose that introduction. Validate signatures,
   monotonic time and size, consistency and introduction history against the
   external root. Refuse an inaccessible store once it is configured. The
   signer checks the externally accepted prefix of keys and the prepared or
   committed head before signing, including a cold start, rotation from the
   command line and a job following a restore. Follow every prepared successor
   from a stale checkpoint, cross-check later public heads and fail closed on
   missing or unreachable objects. A reopened origin needs a fresh prefix.
3. Read committed heads and the corresponding tiles and stream entries from
   one database snapshot. Recompute leaf hashes and check inclusion, stream
   membership, origin and consistency before publishing. Compare every changed
   tile level against the computed tree. A paired change of entry and leaf hash
   can otherwise escape a root check that reads a stored parent. Check `org_n`
   against the stream walk, since that index is unsigned. Stage bounded pieces,
   release the database snapshot, and only then perform network writes. Never
   wait for a network operation under the chain lock.
4. Before publishing any part of the snapshot, create a private, immutable
   preparation at a key determined solely by the predecessor checkpoint's
   digest (a distinguished start for the first). It binds exactly the next
   signed head in size and time order, its key history, and its predecessor.
   Bind progress pages to this target, the object hashes and the version IDs.
   Only the first conditional
   create can win. On collision, verify and finish that exact preparation before
   attempting the next. Do not move past a prepared head the database no longer
   contains. This makes a crash or concurrent stale worker recoverable before
   a public tile or introduction can claim a name.
5. Write changed tiles and private bundles first, cut to the signed size. A
   repeated immutable name must hold identical bytes and retain its protection.
   Write the verified key document before the first head that needs it. Append
   the committed head notes in order, then advance the checkpoint last. A stale
   worker cannot move either mutable object backwards. Require SHA-256 on PUT.
   Verify the version, checksum, COMPLIANCE mode and retention from each version's
   metadata, including a retry. Check for six calendar years from creation and
   an unexpired deadline. Before year six, renew retention on objects needed to
   verify later heads. A crash at every boundary
   must leave the last complete checkpoint usable and a retry able to finish.
6. The scheduled integration and export share a time budget. Limit every read
   and write in size and elapsed time, including credentials and retries. A
   partial run reports its position and resumes. Expose counts and fixed error
   codes only. A storage fault must not change a decision. A configured archive
   the signer cannot check stops signing and raises an alert. Reserve budget
   for export and alerting before integration. Report signed and archived lag
   separately. Never begin another operation after its deadline.

## Acceptance

- Run both verifiers on a reconstructed export after ordinary writes, key
  rotation, same-size heartbeats, partial tiles and an interrupted export.
- Replay a lost write response and race two exporters. Prove an immutable name
  cannot change and neither the key set nor the checkpoint can roll back.
- Refuse a substituted root, missing object, wrong account or region, null
  version ID, short retention, governance mode, or an absent or bad checksum.
- Reject a different tenant's bundle and anonymous private reads and listing.
  Prove a path discloses no organization ID. Include bundle ID integrity and
  collision cases, a deleted mapping and a changed log origin.
- Check a deployment's first signed head from the external store and independently
  compare it with a client-held head. Measure the longest gap to external coverage.
  Until the live checks run, state the deployment limit explicitly.

References include [S3 Object Lock](https://docs.aws.amazon.com/AmazonS3/latest/userguide/object-lock.html),
[conditional write policies](https://docs.aws.amazon.com/AmazonS3/latest/userguide/conditional-writes-enforce.html),
[retention metadata](https://docs.aws.amazon.com/AmazonS3/latest/userguide/object-lock-managing.html)
and [Vercel federation with AWS](https://vercel.com/docs/oidc/aws).
