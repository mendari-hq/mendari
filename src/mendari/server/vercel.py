# SPDX-License-Identifier: Apache-2.0
"""Vercel entrypoint, imported by the root `app.py` shim that Vercel auto-detects.

Configuration comes from the environment:
- `DATABASE_URL`: pooled Postgres URL (injected by the Neon integration). Required on Vercel:
  functions have no persistent disk, and an audit trail that silently disappears is worse
  than none. `DATABASE_URL_UNPOOLED` (direct) is used for schema setup when present.
- `MENDARI_PROVIDERS`: provider variants, e.g. `reader=rules`, or scoped to one agent,
  e.g. `mendari/portal-message-agent:reader=rules`. A setting that names a slot or
  variant an agent does not have is skipped and reported in `/api/health`.
- `MENDARI_LLM_DAILY_LIMIT`: the daily call budget (`none`: no limit).
  `MENDARI_ORG_DAILY_LIMITS`: per-organization daily quotas (`decisions=5000,llm=200`; unset:
  none). `MENDARI_PRINCIPAL_DAILY_LIMIT`: a daily cap on the decisions each principal asks for
  (unset: none).
- `MENDARI_DECISION_DEADLINE_S`: how long one decision's remote calls may take together
  (whole seconds, 10 to 270; default 120), within `maxDuration` (300 s, `vercel.json`).
- `MENDARI_RATE_LIMITS`: `on` (the default with sign-in), `log` or `off`, then overrides
  (`server/limits.py`). The client address is Vercel's `X-Forwarded-For`.
- `MENDARI_NOTICE_ACKNOWLEDGEMENT`: `required` (the default) or `off`: whether a signed-in
  person acknowledges the notice (`mendari.notices`) before taking data in.
- `MENDARI_TIMEZONE`: time zone for calendar days and displayed times (default
  `America/New_York`); stored timestamps stay UTC.
- `MENDARI_FHIR_VALIDATION`: US Core checks on FHIR inputs, `warn` (default: issues are
  returned and audited, decisions unchanged), `enforce` (a non-conforming input is blocked) or
  `off`.
- `MENDARI_FHIR_ALLOWED_SERVERS`: FHIR servers (origins, comma-separated) that CDS Hooks may
  fetch missing prefetch data from. Empty (default): nothing is fetched.
- `MENDARI_SMART_CLIENT_ID` (enables the SMART EHR launch), `MENDARI_SMART_CLIENT_SECRET`
  (confidential clients), `MENDARI_SMART_SCOPES`, `MENDARI_PUBLIC_URL` (this deployment's
  public origin, for the redirect URI).
- `MENDARI_OIDC_ISSUER`, `MENDARI_OIDC_CLIENT_ID` (switch on sign-in; unset: open, behind
  Vercel Authentication), `MENDARI_OIDC_CLIENT_SECRET`, `MENDARI_OIDC_ROLE_CLAIM`,
  `MENDARI_OIDC_ROLE_MAP`, `MENDARI_OIDC_ORG_CLAIM`, `MENDARI_OIDC_ENDPOINT_ORIGINS` (the
  provider's endpoints on other hosts, e.g. Google's). `MENDARI_ACCOUNTS`: `claims` (default)
  or `memberships` (organizations and roles from records, ADR-0008; the owner switches it,
  after `mendari access check` and the bootstrap: docs/operations/accounts.md).
- `MENDARI_PHI_KEY` and `MENDARI_INPUT_HASH_KEY`, for Production and Preview: the PHI mode
  here is `encrypt` unless `MENDARI_PHI_MODE=hash` (which needs only the hash key); `off` is
  refused.
- `MENDARI_MIGRATE`: `on` for Production and Preview, each of which has a database of its own;
  never for Development (`vercel dev` with the project's settings pulled would migrate the
  database it names): whether a new release brings its database's stores up to its schema when
  it starts (ADR-0028; docs/operations/upgrades.md). Unset or `off`, it migrates nothing: on an
  older database it reads, writes nothing and says `not_migrated` on readiness.
- `CRON_SECRET` (16 characters or more): turns on the jobs in `vercel.json` (`schedules`):
  the retention purge at 08:00 UTC (`/api/internal/retention`), the monitor at 09:00, 09:10
  and 09:20, each run going on where the last stopped (`/api/internal/monitor`), and the
  checkpoint at 10:00 (`/api/internal/checkpoint`), and log integration every half hour
  (`/api/internal/log`, ADR-0039: no thread outlives a request here, so its heads are signed
  then, with `MENDARI_LOG_KEY`, which needs `MENDARI_LOG_ORIGIN`, the log's name, beside it:
  set both before the deployment whose migration opens the log, which names the log from it;
  a key without the name stops the function at start);
  `MENDARI_RETENTION_DAYS` (default 30); `MENDARI_STATUS_ORG` is the organization the monitor
  leaves out (the status checks').
- `MENDARI_REGISTRY`: `on` serves the agent registry under this app, on its database, at
  `/registry/v1/...`, with an administrator's claims and publisher tokens at
  `/api/registry/...` (LP-19d; docs/operations/registry.md). Unset (the default): nothing is
  mounted. A request body there is `MENDARI_MAX_BODY_BYTES` at most, under Vercel's 4.5 MB.
  `MENDARI_REGISTRY_REVIEW_ORG` names the one organization whose `registry_reviewer` members
  review it at `/api/registry/review/...` (LP-19e; unset: nobody does through the web).
  `MENDARI_REGISTRY_LOG_KEY` and `MENDARI_REGISTRY_LOG_ORIGIN` enable its separate signed
  log and half-hourly heartbeats, with the acceptance key introducing its first log key.
  `MENDARI_REGISTRY_SIGNING_KEY` (32 bytes in base64) signs the registry's recalls and
  counter-signs what it lists (unset: neither); `MENDARI_REGISTRY_RATE_LIMITS` (`on` unless
  set, `log` or `off`, then overrides); `MENDARI_REGISTRY_REGRESSION` (`on` unless set, or
  `off`): a publish's regression check runs within this function's `maxDuration`
  (`vercel.json`, 300 s; the check stops at 180). The order to turn these on, and the Hub's
  own project, are in deploy/vercel/README.md ("Registry and Hub").
- `MENDARI_AGENT_STORE`: `on` serves organizations' agent stores at `/api/store/...` (LP-20f;
  memberships mode only, docs/operations/agent-store.md). Unset (the default): nothing is
  mounted. `MENDARI_STORE_ORG_BYTES` (256 MiB unset) bounds what one organization keeps;
  `MENDARI_STORE_MAX_ARCHIVE_BYTES` (32 MiB unset) an archive, sent in parts each under
  `MENDARI_MAX_BODY_BYTES`.
- `MENDARI_CHECKPOINT_KEY` (32 bytes in base64): signs the daily checkpoint, published at
  `/api/audit/checkpoint` (LP-21k).
- `MENDARI_ALERT_WEBHOOK` (where quota alerts go), `MENDARI_ALERT_FORMAT` (`mendari` or
  `slack`) and `MENDARI_ALERT_SECRET` (32 characters or more: signs every alert).
- `LLM_MODEL`: the model for `llm` variants that pin none (an AI Gateway id,
  `<vendor>/<model>`). There is no built-in default: without it they are `not_configured`, and
  their decisions go to a person.
"""

from __future__ import annotations

import os

from mendari.sandbox import example_datasets_dir
from mendari.server.app import create_app
from mendari.settings import daily_limits, database_target, migrate_on_start, parse_providers

# Built at import, as Vercel needs: anything that imports this module opens `database_target()`.
# It migrates that database at start only where `MENDARI_MIGRATE=on` is set (ADR-0028), as every
# other start: the operator sets it for Production and Preview, which each have a database of
# their own (the Neon integration's branch for each), so a new release migrates its own
# environment's only; an instance of the release before that is still warm then answers a write
# with an error until the platform retires it. Given a database alone (`vercel dev` with pulled
# settings, a preview that shares production's by a misconfiguration), it migrates nothing.
app = create_app(
    db_path=database_target(),
    migrate_url=os.environ.get("DATABASE_URL_UNPOOLED", "").strip() or None,
    providers=parse_providers(None),
    datasets_dir=example_datasets_dir(),
    budget_limits=daily_limits(),
    migrate=migrate_on_start(),
)
