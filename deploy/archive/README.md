# Hosted log archive on S3

These are review templates for [the hosted log](../../docs/spec/log.md#82-the-export).
Nothing here provisions infrastructure or changes a running deployment. Neon remains the
application database. The archive is for synthetic log data only. No live bucket, policy
enforcement, public endpoint or retention result has been verified.

**A successful write can commit storage costs for six years or more.** Get separate approval
for the accounts, cost, retention period and a disposable rehearsal before any live operation.
Keep the writer disabled while configuring and reviewing the archive.

## Accounts and roles

Use an empty, dedicated general purpose bucket in a separate archive account. Use a fresh
prefix for one log origin. No other workload belongs in this bucket. Substitute the angle-bracket
placeholders in private copies of the JSON. Use exact values without IAM wildcards, policy
variables or trailing slashes. Reject any unresolved placeholder. Keep rendered policies,
role ARNs, bundle IDs and credentials out of this repository.

| Value | Source |
| --- | --- |
| `<ARCHIVE_ACCOUNT>`, `<WRITER_ACCOUNT>` | Distinct 12-digit AWS account IDs. The archive account owns the bucket. |
| `<BUCKET>`, `<REGION>` | DNS-compatible bucket name without dots and its commercial AWS region. Use regional S3 and STS endpoints. |
| `<PREFIX>` | Nonempty deployment path of at most 256 ASCII characters. Use letters, digits, hyphens and underscores, with slashes between segments. Never include a tenant identifier. |
| `<WRITER_ROLE_ARN>` | Full IAM ARN of the dedicated role in the writer account. |
| `<TEAM_SLUG>`, `<PROJECT_NAME>` | The exact Vercel team slug and production project's name in its OIDC subject. |
| `<DISTRIBUTION_ID>` | One approved public CloudFront distribution in the archive account. Leave both public grants out until it exists. |
| `<BUNDLE_ID>` | Exactly 32 lowercase hex digits from the verified private mapping for one organization. |
| `<TENANT_PRINCIPAL_ARN>`, `<EXTERNAL_ID>` | One verified tenant IAM role ARN and a unique opaque external ID assigned for that relationship. |

1. The archive custodian keeps all four S3 Block Public Access settings on, requires
   [Bucket owner enforced](https://docs.aws.amazon.com/AmazonS3/latest/userguide/object-ownership-new-bucket.html)
   ownership with ACLs disabled, and enables versioning and Object Lock. Review
   [object-lock.json](object-lock.json) for the fixed COMPLIANCE default. Use SSE-S3. Keep
   lifecycle, replication, access points and alternate writers off. Confirm there are no
   preexisting versions or delete markers. Separate custody of the bucket and its policy from
   the production project and its administrators. Open the account on the AWS Paid plan: the
   [Free plan](https://docs.aws.amazon.com/awsaccountbilling/latest/aboutv2/free-tier-plans.html)
   ends by closing the account, which deletes locked versions too. Keep database backups in
   another bucket, with [a lifecycle rule of their own](../../docs/operations/log-export.md#the-account-and-a-bucket-for-backups).
2. In **each** account, register the [Vercel team issuer](https://vercel.com/docs/oidc/aws)
   `https://oidc.vercel.com/<TEAM_SLUG>` with audience `https://vercel.com/<TEAM_SLUG>`.
   The trust policies require the exact production subject. The team, project and environment
   must match. Review the trust again on a rename or transfer. No global issuer, preview
   project, development environment, static AWS keys or trust in the application's ordinary
   role. Trust is project-wide. IAM cannot establish that a particular HTTP request passed
   cron authentication. Isolate the job in a separate project if other production code must
   be unable to obtain the same identity.
3. Give the dedicated non-owner writer [writer-trust.json](writer-trust.json) and
   [writer-policy.json](writer-policy.json). In the archive account, give the read-only
   `mendari-archive-inspector` role [inspector-trust.json](inspector-trust.json) and
   [inspector-policy.json](inspector-policy.json). This second role handles the
   [owner's versioning check](https://docs.aws.amazon.com/AmazonS3/latest/API/API_GetBucketVersioning.html)
   and the default lock configuration only. Each role is obtained directly by OIDC. Neither
   role assumes the other. Keep their explicit denials and attach no other policies.
4. Review [bucket-policy.json](bucket-policy.json) in the archive account. The writer is the
   sole uploader. The two `DenyWriterOtherActions` statements deny every action outside the
   short allowlist, including deletes, governance bypass, retention and legal-hold changes,
   lifecycle, bucket policy, versioning and Object Lock configuration changes. The account
   custodian remains trusted. The policy cannot stop that custodian changing the policy or
   adding lifecycle rules.

The writer needs bucket-level `s3:ListBucket` for
[HeadBucket](https://docs.aws.amazon.com/AmazonS3/latest/API/API_HeadBucket.html) and for a
[missing GET to return 404](https://docs.aws.amazon.com/AmazonS3/latest/API/API_GetObject.html).
That role can therefore enumerate the dedicated bucket. The transport only lists the exact
`heads/` prefix. No anonymous or tenant listing grant is needed. A 403 always stops the run.
Only a 404 with `NoSuchKey` and no version or delete-marker header counts as absent.

## Readers

Keep the bucket private. The two optional public grants target one
[CloudFront origin access control](https://docs.aws.amazon.com/AmazonCloudFront/latest/DeveloperGuide/private-content-restricting-access-to-s3.html)
with the distribution ARN pinned. Use an always-signed regional S3 REST origin, HTTPS and only
GET and HEAD. Forward the complete object path, including the deployment prefix. Use a separate
behavior for the bucket root with no default root object. Forward only the listing parameters
`list-type`, `prefix`, `max-keys`, `start-after` and `continuation-token` there. Disable caching
of listings, errors, the checkpoint and the key document. Never forward viewer credentials or
arbitrary S3 query parameters. No distribution is created by these templates.

Only hash tiles, immutable head notes, `root.json`, `checkpoint` and `log-keys.json` are
publicly readable. Only the exact `<PREFIX>/heads/` and `<PREFIX>/tile/` listings are public.
The bucket denies global entry bundles. Do not add public bucket grants to work around an
origin error. [RestrictPublicBuckets](https://docs.aws.amazon.com/AmazonS3/latest/userguide/access-control-block-public-access.html)
can also block the cross-account writer when a bucket policy is public.

For each authorized organization, use a separate role in the archive account under the
reserved IAM path `/mendari-archive-readers/` with
[organization-reader-trust.json](organization-reader-trust.json) and
[organization-reader.json](organization-reader.json). Its tenant principal needs permission
to call STS AssumeRole on that role with its
[external ID](https://docs.aws.amazon.com/IAM/latest/UserGuide/id_roles_common-scenarios_third-party.html).
Only the archive custodian may manage roles in that path. The bucket policy exempts them
from the organization read denial. The attached role policy restricts each to one verified
binding. Issue short sessions. The reader can retrieve current objects and retention metadata under
exactly one `org/<BUNDLE_ID>/` prefix. It cannot list, write, read other organizations, fetch
historical versions or read `private/`. Constrain the principal to authorized administrators
and revoke access on membership changes. Never derive the binding or choose the scope from a
browser parameter. The operator's data, mappings, reservations, preparations and progress
records belong under `private/`. Restrict access to any AWS records containing object paths.

## Transport contract

Call [from_vercel](../../src/mendari/core/log/s3.py) **after authenticating the cron**. Pass
the fresh [runtime token](https://vercel.com/docs/oidc/reference) from the trusted production
request context. Fail closed if unavailable. Never load a development token from disk or an
ambient AWS profile. The caller supplies the absolute `core.clock.monotonic()` deadline already
reserved for this work.

```python
from mendari.core.log.s3 import from_vercel

with from_vercel(
    bucket=bucket,
    region=region,
    account=archive_account,
    prefix=prefix,
    role_arn=writer_role_arn,
    inspector_role_arn=inspector_role_arn,
    oidc_token=runtime_token,
    until=deadline,
) as archive:
    archive.check()
    checkpoint = archive.get("checkpoint", limit=16 * 1024)
```

Omit `inspector_role_arn` to bind the exact default
`arn:aws:iam::<ARCHIVE_ACCOUNT>:role/mendari-archive-inspector`. Botocore supplies the
[STS operation](https://docs.aws.amazon.com/STS/latest/APIReference/API_AssumeRoleWithWebIdentity.html),
temporary credentials and S3 SigV4 signer. There is one 900-second session per role, no refresh,
no automatic retries, no endpoint overrides and no redirects. Each exchange uses at most ten
seconds of the remaining budget through the response headers and body. The platform's resolver
and scheduling are outside the HTTP socket timeout. Reserve a margin for them and for alerting.
Each object is bounded by 16 MiB and each GET also by its caller's limit. XML is bounded by
64 KiB, or 1 MiB for a listing.

- `get`, `create` and `replace` return immutable `Object(data, etag, version)` values.
  Preserve the quotes in `etag`. Only `get` may return `None`.
- `create(path, data)` always uses `If-None-Match: *`. Only `checkpoint` and `log-keys.json`
  can advance by `replace(path, data, etag=previous.etag)`. The
  [conditional write policy](https://docs.aws.amazon.com/AmazonS3/latest/userguide/conditional-writes-enforce.html)
  deliberately grants no multipart or copy exception. Conditions enforce a current ETag or
  absence. S3 treats a current delete marker as absence for a conditional create, which is
  why the starting inventory and delete denials matter. The caller must verify the log's
  signatures, contents and monotonic progression.
- Each PUT carries a signed payload and SHA-256 checksum. The transport checks the returned
  version and checksum, then checks [retention metadata](https://docs.aws.amazon.com/AmazonS3/latest/userguide/object-lock-managing.html)
  and checksums for that version and the latest. A lock must still be in force and cover at
  least six calendar years from Last-Modified. For February 29 the conservative boundary is
  March 1 at the same UTC time. A shorter result fails closed even if the default says six
  years. An independent custodian must track and extend needed versions before expiry.
- `list_heads(after=last, limit=n)` returns one ordered page of at most 1,000 relative
  `heads/…` names. Start with `None`, then use the last returned name until an empty page.
- On `Conflict`, read and verify the winner before resuming. On any other `ArchiveError`,
  stop and reconcile from verified storage on the next run. A lost response can follow a
  durable write. Never retry unconditionally. Report only fixed codes and counts.

## Separate acceptance gate

Before enabling the writer, validate the rendered policies and review effective grants in both
accounts, including organization policies. With separate authorization, use a fresh disposable
test target and synthetic records. Prove production identity binding, wrong-account and
wrong-region refusal, an actual missing key, a known retained version and the latest version,
stale conditional writes, reader isolation and the exact public read and list surface. Check
that deletes, overrides, bypass, blind writes and configuration changes are denied without
mutating the real archive or creating a delete marker. Validate the published data against
independent client-held trust and both verifiers. No policy template or local mock establishes
live retention, independence, freshness or recovery.
