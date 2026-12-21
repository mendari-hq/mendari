# Deploying Mendari with real patient data

Mendari ships with synthetic data only. Before a pilot uses real protected health
information (PHI), set it up as below. This guide covers what Mendari itself does. Your
organization's own obligations (a BAA with your hosting provider, a risk assessment, your
privacy officer's review) come first.

## 1. Run it where your PHI is allowed to be

Run Mendari inside your organization's network or an approved cloud account:
- the engine's container image, or a per-agent image that serves only one agent
  (`docker build --build-arg AGENT=mendari/portal-message-agent .`, which sets
  `MENDARI_AGENTS`);
- Postgres (not SQLite) for the audit store.

[`deploy/`](https://github.com/mendari-hq/mendari/tree/main/deploy) has two templates: docker compose for one server (set `MENDARI_IMAGE`
in its `.env`, pinned by digest), and Kubernetes. Both include the daily retention, checkpoint and monitoring jobs.

The public sandbox and the project's own Vercel deployment are **synthetic only**.

**Health checks and request size.** Two public routes, for two questions:

- *Is the process alive?* With sign-in on, `/api/health` answers without a credential with
  `status`, `version` and `sign_in` only, and does no database work, so it stays `ok` through a
  database outage. Use it for liveness (the Docker `HEALTHCHECK`, Kubernetes'
  `livenessProbe`): restarting a server never fixes its database. The settings (PHI mode,
  agents, providers, the FHIR servers Mendari calls, today's remote calls) are shown to someone
  signed in, or a key, that may read; in memberships mode today's calls are the operator's
  (`mendari usage`). In open mode (no sign-in) every caller gets the settings, which read the
  database, so there `/api/health` answers `500` while the database is down.
- *Can it serve decisions now?* `GET` or `HEAD /api/health/ready` reads Mendari's tables and
  their schema's mark once and reports the agents as start-up found them: `200` with `status`
  `ready`, or `degraded` while an agent did not load or build (signed-in `/api/health` lists it
  under `invalid`); `503` `unready` when the database does not answer within about 3.5 seconds,
  when this instance writes nothing to it (an older schema nobody migrated, or a newer release
  that migrated it under this instance: [Upgrades and going back](operations/upgrades.md)), or
  when no agent is served. It names fixed codes only (under `checks`, `database`: `ok`,
  `unreachable`, `not_migrated` or `fenced`; and `agents`: `ok`, `degraded` or `none`), never an
  error's text. Use it
  for readiness (Kubernetes' `readinessProbe`, a load balancer's target health) and for status
  pages and uptime checks.
  Each instance reads the database at most once every 5 seconds whoever asks and keeps the
  answer, a failure too. A read the database never answers (a network black hole, its
  connection left open) holds one thread until the client gives it up (its time and a margin
  of 5 s), and none starts again until it returns; a caller
  that comes while a check runs gets the last answer at once. So it keeps answering through an
  outage, and a flood of it never takes the threads liveness needs. There is no per-address
  limit, which would fail a probe that shares its address with other callers (a kubelet behind
  SNAT, a load balancer's health checker): floods are your proxy's or firewall's, as for
  `/api/health`. A check that calls it more often than your database's idle suspend (Neon's
  default is 5 minutes) keeps the database awake. On Vercel, an instance that starts while the
  database is down fails before any route runs (the app opens its database at import), so a
  status page sees an error there, not a `503`. `/status` shows readiness to people, and
  [status checks](operations/status-checks.md) lists what an external status page should check
  (readiness, sign-in, a decision, the registry, the Hub) and how to give its decide check a key
  of its own.

A request body is 4 MiB at most: raise `MENDARI_MAX_BODY_BYTES` (in
bytes, 64 KiB or more) if your FHIR Bundles are larger, and give your proxy the same limit
(nginx's `client_max_body_size`, say). A larger body gets a `413`. A JSON body nested more than
64 deep, objects and lists inside each other, gets a `422` on every route; no setting changes
that, and no record of a patient comes near it (HL7's own R4 examples nest 22 deep at most). A
body arrives within the decision deadline (`MENDARI_DECISION_DEADLINE_S`, 120 s by default), or
the body limit at 256 KiB/s where that is longer, or gets a `408`: a client that sends a byte at a
time, or stops, holds no slot for work that calls a model past it.

**Behind a proxy.** Serve Mendari over https only: its cookies are Secure, and any host but
`localhost` gets HSTS. The engine needs the client's address, not your proxy's (sign-in and the
token endpoint are limited per address, and the security log records it). `mendari serve`
takes `X-Forwarded-For` (`--proxy-headers`, on by default) only from the proxies in
`--forwarded-allow-ips` (or `FORWARDED_ALLOW_IPS`; default `127.0.0.1`): the address the
engine sees the proxy connect from, which is not always the one the proxy connects to. In the
compose template, a proxy on the host connects to `127.0.0.1:8000` but reaches the engine from
the compose network's gateway: the template fixes that network (`172.30.0.0/24`) and trusts its
gateway, `172.30.0.1` (change both if the subnet is taken on your host). In Kubernetes, set the
ConfigMap's value to your ingress controller's pod network. Signed in, `/api/health` shows
where the address is read (`rate_limits.client_ip_source`), the address seen on that very
request (`rate_limits.client_ip`) and whether `X-Forwarded-For` gave it
(`rate_limits.x_forwarded_for_used`): from a browser outside, it must be that browser's own
address. If it is the proxy's (a `172.x` or `10.x` address, say), everyone shares one sign-in
limit and the log cannot tell people apart. Limit per address at the proxy too, on `/auth/` and
`/smart/` only (a hospital sends everyone's traffic from one address):
[`deploy/onprem/nginx-limits.conf`](https://github.com/mendari-hq/mendari/blob/main/deploy/onprem/nginx-limits.conf)
is an example, at 120 a minute per address. If your people and EHRs all leave through one
address (NAT, a Citrix farm), size both for your busiest minute of sign-ins and EHR launches:
the proxy's rate and burst, and Mendari's own limit (§4). A proxy must not replace Mendari's
`Content-Security-Policy` header.

## 2. Sign-in and roles

Set your identity provider, so nobody reaches the dashboard or the API without an account:

```bash
MENDARI_OIDC_ISSUER=https://login.example.org/realms/clinic
MENDARI_OIDC_CLIENT_ID=mendari
MENDARI_OIDC_CLIENT_SECRET=...      # for a confidential client; from your secret manager
MENDARI_OIDC_ROLE_MAP="clinicians=reviewer,informatics=admin,ai-committee=governance"
MENDARI_OIDC_ORG_CLAIM=org          # only if one deployment serves several organizations
MENDARI_PUBLIC_URL=https://mendari.example.org
```

The role claim (`MENDARI_OIDC_ROLE_CLAIM`, default `roles`) must hold a text or a list. A claim of
any other shape, such as an object whose names are the roles, gives no role: have the provider send
a list.

**With an identity provider that has no roles, such as Google**, map people one by one from
their email. Mendari gives a role to an email only when the provider says it is verified
(`email_verified`), and Google's token and key endpoints are on other hosts than its issuer, so
they are listed:

```bash
MENDARI_OIDC_ISSUER=https://accounts.google.com
MENDARI_OIDC_CLIENT_ID=1234567890-abc.apps.googleusercontent.com
MENDARI_OIDC_CLIENT_SECRET=...      # from your secret manager
MENDARI_OIDC_ENDPOINT_ORIGINS=https://oauth2.googleapis.com,https://www.googleapis.com
MENDARI_OIDC_ROLE_CLAIM=email
MENDARI_OIDC_ROLE_MAP="owner@example.org=admin,nurse@example.org=reviewer"
MENDARI_PUBLIC_URL=https://mendari.example.org
```

In Google Cloud Console, create an OAuth client of type *Web application* with the redirect URI
`https://mendari.example.org/auth/callback`. While its consent screen is in *Testing*, only the
test users listed there can sign in at all, which is a second gate.

**Organizations as records instead of claims.** `MENDARI_ACCOUNTS=memberships` (the default
is `claims`, everything above) gives each person the organization and roles of their
membership, managed with `mendari access` and by each organization's administrators; the role
and organization claims are then ignored, and someone with no membership acts for no
organization. Switch only after `mendari access check` passes and the owner is bootstrapped:
[the runbook](operations/accounts.md).

**Sessions.** A person's session ends after 30 minutes without a request and 8 hours after
signing in, whichever comes first, and when the browser closes (the cookie has no expiry of its
own; the server decides). Set your own policy within bounds; a value outside them stops the
server at startup:

```bash
MENDARI_SESSION_IDLE_MINUTES=30     # 5 to 120
MENDARI_SESSION_MAX_HOURS=8         # 1 to 12
```

Signed in, `/api/health` shows them (`sessions`). An EHR launch's session follows the same
rules and also ends when the EHR's token does, or as soon as the EHR answers `401` to it. More
about sessions:

- **Roles apply at once.** Each request works out the person's roles again from the claims kept
  at sign-in and the role settings as they are then, so taking a group out of
  `MENDARI_OIDC_ROLE_MAP` (and redeploying) ends that access on the next request, not when the
  session ends. A person left with no role gets a `401` and must sign in again. Changing
  `MENDARI_OIDC_ROLE_CLAIM` does the same to everyone whose role came from the old claim.
- **Cookies** are `__Host-mendari_session` (and `__Host-mendari_smart` for an EHR launch):
  HttpOnly, Secure, SameSite=Lax, for this exact host only, so another subdomain of your domain
  cannot set or replace them. On `localhost`, `127.0.0.1` and dotless hosts (a compose service)
  they keep their plain names, `mendari_session` and `mendari_smart`; on any other host the
  plain names are never read. Serve Mendari over https:
  browsers refuse Secure cookies on plain http anywhere but localhost.
- **A sign-in works only in the browser that started it.** `/auth/login` (and `/smart/launch`)
  set a ten-minute cookie (`__Host-mendari_signin`, `__Host-mendari_launch`) that the callback
  must bring back, so a callback link sent to someone else signs nobody in. A second sign-in
  started in another tab replaces the first, which then asks to sign in again. A script that
  signs in over plain http carries the cookies by hand, as `mendari sandbox pilot-check` does.
  That cookie belongs to one host, and the callback comes back to `MENDARI_PUBLIC_URL`, so a
  sign-in or launch started on any other name for the same deployment (a `*.vercel.app` alias,
  an internal name, an address) is first sent to `MENDARI_PUBLIC_URL` and starts there. It
  is sent once (the query then carries `moved=1`), so a proxy that rewrites `Host` cannot make
  it loop.
- **An EHR launch's rows are sealed, with no key to manage.** The launch's session row (the
  EHR's access token, the patient, the encounter) and its pending row (the PKCE verifier) are
  encrypted with AES-256-GCM under a key derived from the browser's own cookie, which the
  database never holds: a database reader, a backup or the database's history opens nothing.
  There is no setting and nothing to provision, rotate or back up, in every PHI mode. A row
  that does not open (changed, or written before this release) ends the launch: the clinician
  opens Mendari again from the EHR. No refresh token is kept, and `offline_access` in
  `MENDARI_SMART_SCOPES` refuses every launch (the server still starts). People's sign-in rows
  hold no token and are not sealed.
- **The dashboard says so when a session ends** ("Your session ended. Sign in again.") and
  brings the person back to the same view after signing in; what they were typing stays on the
  page.

**Who the audit chain names.** Reviews, ratings, approvals, outcomes, input reads and key and
client changes are chained under the signed-in person's **verified email** (the provider says
`email_verified: true`), else their identity provider's subject qualified by its issuer
(`https://login.example.org/realms/clinic|8f2c…`), never their display name. Keys are named
`key <id>` and Backend Services clients `client <id>`. Chained events are never rewritten, so
an email in the chain stays there; ask your identity provider to send verified emails (most
do with the `email` scope, which Mendari asks for) if you want readable names. In open mode
(no sign-in, synthetic data only) the client gives the reviewer, reporter and approver, and each
must be an identifier: no spaces, at most 100 characters.

Integrations (the EHR, CDS Hooks, a message worker) use API keys with the `service` role (or
`viewer`, to read only; review and approval are a person's, so no key has those roles). Admins
create them in `POST /api/auth/keys` while signed in (no key, an admin key included, may manage
keys); a key is shown once and can be revoked at any time. Send it as
`Authorization: Bearer ohk_…` only: Mendari refuses a credential in a URL or a form, where it
would end up in logs.

Give each key the least it needs:

- **Scopes** narrow a key's role to the routes they name, and a scoped key reaches nothing
  else. FHIR reads use SMART v2 scopes for what is served (`system/Task.rs`,
  `system/AuditEvent.rs`, `system/Provenance.rs`, `system/CodeSystem.rs`,
  `system/NamingSystem.r`, or `system/*.rs`); deciding, at every entry point (`$decide`, CDS
  Hooks and the REST routes), needs `https://mendari.co/fhir/scope/decide`, and
  recording an outcome `https://mendari.co/fhir/scope/outcome`. An EHR that only calls CDS
  Hooks services needs `{"role": "service", "preset": "cds-hooks"}` (below).
  Deciding implies finding what to decide with: a decide-scoped key also reads the two lists of
  the agents it may decide with, `GET /api/agents` and the CDS Hooks discovery list
  (`GET /cds-services`), and nothing else under `/api` (ADR-0004 as amended). For any other
  read, sign in, or use an unscoped key.
- **Expiry**: `days`, 90 unless asked, 365 at most. Rotate a key before it expires
  (`POST /api/auth/keys/{id}/rotate`, section 3): `GET /api/auth/keys` shows when each does.
- **Presets**: one per documented integration path, so a key gets what its path needs and no
  more. Send `preset` with the preset's `role`, and no `scope`: the key gets the preset's scope
  and, unless you send `days`, its expiry. `GET /api/auth/keys/presets` lists them with every
  route a key made from each reaches on your deployment (several reach the same routes: every
  decision entry point needs the one decide scope, so the name says what the key is for, not a
  boundary; `rest` is the whole `service` role, as no scope reaches Mendari's own audit reads).
  The preset is a label on the key: what the key may do is its role and scope as created, so a
  later release that changes a preset never changes a key you hold.

<!-- presets:start (generated from src/mendari/server/presets.py; a test keeps it equal) -->
| Preset | For | Role | Scope | Calls |
|---|---|---|---|---|
| `rest` | REST API | `service` | none: the role's own | `GET /api/agents`<br>`POST /api/agents/{namespace}/{name}/decide`<br>`GET /api/audit/{decision_id}` |
| `fhir` | FHIR in, FHIR out | `service` | `https://mendari.co/fhir/scope/decide system/AuditEvent.rs system/Provenance.rs system/Task.rs` | `POST /fhir/$decide`<br>`GET /fhir/Task`<br>`GET /fhir/Task/{resource_id}`<br>`GET /fhir/Task/{resource_id}/_history/{version_id}`<br>`GET /fhir/AuditEvent`<br>`GET /fhir/Provenance` |
| `cds-hooks` | CDS Hooks | `service` | `https://mendari.co/fhir/scope/decide` | `GET /cds-services`<br>`POST /cds-services/{service_id}`<br>`POST /cds-services/{service_id}/feedback` |
| `outcomes` | Outcomes | `service` | `https://mendari.co/fhir/scope/outcome` | `POST /api/audit/{decision_id}/outcome` |
| `fhir-reader` | FHIR reader | `viewer` | `system/AuditEvent.rs system/Provenance.rs system/Task.rs` | `GET /fhir/Task`<br>`GET /fhir/Task/{resource_id}`<br>`GET /fhir/AuditEvent`<br>`GET /fhir/Provenance` |
<!-- presets:end -->

```bash
curl -sS -X POST "$MENDARI/api/auth/keys" -H "Cookie: <your session>" \
  -H 'content-type: application/json' \
  -d '{"name": "EHR CDS Hooks", "role": "service", "preset": "cds-hooks"}'
```

Creating, rotating and revoking a key are recorded in the audit chain (who, when, the role,
scope and expiry; never the key).

**An EHR's own CDS Hooks token (optional, off by default).** Instead of a `cds-hooks` key, an
EHR can call the CDS Hooks services with the short-lived JWT it signs itself (CDS Hooks 2.0).
Register it in `MENDARI_CDS_CLIENTS`, a JSON list read at startup, with `MENDARI_PUBLIC_URL`
set (a token's `aud` is that URL plus the path called):

```bash
MENDARI_PUBLIC_URL=https://mendari.example.org
MENDARI_FHIR_ALLOWED_SERVERS=https://ehr.example.org
MENDARI_CDS_CLIENTS='[{"id": "ehr", "title": "Our EHR", "iss": "https://ehr.example.org/fhir/r4",
  "org": "default", "fhir_servers": ["https://ehr.example.org/fhir/r4"],
  "jwks_uri": "https://ehr.example.org/.well-known/jwks.json"}]'
```

- **What a verified token may do:** list and call the CDS services, as the principal
  `cds:<id>` of the organization you register, and nothing else. On any other route it is not a
  credential. The `fhirServer` it sends must be one of its `fhir_servers`, or the call is a
  `403` before anything is fetched. It is rate limited and capped daily like a key.
- **Its keys** are given by value (`jwks`, public RS384 or ES384 keys) or fetched from one
  `jwks_uri` whose origin is on `MENDARI_FHIR_ALLOWED_SERVERS`, kept an hour and fetched again
  at most once a minute for a key it does not know. Each instance keeps its own, so the EHR sees
  up to one such request a minute from each. A token's `jku` must be that URL exactly.
- **Every token that does not verify** (another key or algorithm, the wrong `iss` or `aud`, too
  old, too long-lived, used before) is the one `401`, and the security log says why
  (`cds_<reason>`). Unset, no JWT is accepted anywhere, in open mode too.
- **From a browser:** a client whose pages call from the browser lists their origins in
  `origins`. On `/cds-services` and its children only, a page there gets CORS (its preflight
  answered, its answers readable, never with credentials), and its client's token is refused
  from a page on any other origin but this site's own (the request's host, `MENDARI_PUBLIC_URL`,
  `MENDARI_TRUSTED_ORIGINS`). Nothing else is open to other origins.
- **With sign-in off** the CDS services answer this machine only (a loopback address, a local
  `Host`, no forwarding header), registered or not, and a call from anywhere else is a `403`
  (`open_mode_remote`), a valid token's too. `MENDARI_CDS_SANDBOX=1` lifts that for a synthetic
  sandbox reached over a network (the compose sandbox's open engine); the server refuses to
  start with it on Vercel or with sign-in on. An EHR on a network calls a server with sign-in on,
  and so does anything behind a proxy: a proxy on this machine that adds no forwarding header
  (nginx's default among them) makes every call it forwards look local.
- **Card feedback** (`POST /cds-services/{id}/feedback`) takes the same kind of token, for cards
  that client asked for only, and chains what the clinician did as `card.feedback`, codes and
  ids only: the clinician's comment is never kept.
- **Retiring a key, or a client.** A key the EHR takes out of its JWK Set still verifies for up
  to an hour on each instance that kept it, and a key given by value until you redeploy. A key
  the EHR rotates in may be refused (`cds_key`) for up to a minute on an instance that fetched
  the keys in the last minute. To stop a client at once, take it out of `MENDARI_CDS_CLIENTS`
  and redeploy. Whoever controls the `jwks_uri`'s host can publish a key there that Mendari will
  trust: register keys by value instead for an EHR whose tokens carry no `jku`.
- **The EHR keeps each card's decision id** (a card's `uuid` is its decision's id) beside the
  patient it sent. Treat an export or archive of the audit chain as identifiable beside the
  EHR's records, under your agreements with the EHR
  ([threat model](security/threat-model.md#residual-risks-and-assumptions)).
- Each field, the token's rules and the log's reasons are in
  [Connecting an EHR](guides/connecting-an-ehr.md).

**A site's own codes (optional, off by default).** An agent may read a field through a set of
its own codes; `MENDARI_SITE_CODES` says how your EHR's codes translate into them, one
map per organization, read and checked at startup. Each FHIR decision records its
organization's map by version and SHA-256, and a decision that read a value through a
translation never automates: it goes to a person, and so does an agent rule's BLOCK on it, until
your site validates the map on its own chart-reviewed data. The bundled demo agent declares no
code set: set it for an agent of your own that declares one
([Connecting an EHR](guides/connecting-an-ehr.md#site-codes)).

**What your EHR does not offer (optional, off by default).** An agent may read one list from
several resource types, and an EHR may not offer one of them at all (Epic has no R4
MedicationStatement API). Unset, every source is read, and one the EHR refuses makes the decision
abstain. `MENDARI_EHR_DECLARATIONS` says, per FHIR base and organization, which types your EHR
does not offer, who attested it and where that is recorded; it is read and checked at startup
against the allow-list, the EHR and CDS client registrations and the agents found. A decision
that left a declared source out records the declaration by version and SHA-256, marks the
source not offered, and never automates. Declaring a type is a clinical claim: that the list's
other sources hold everything the agent should see. Check what
[Connecting an EHR](guides/connecting-an-ehr.md#what-your-ehr-does-not-offer) lists before you
set it.

**EHR launches (SMART on FHIR, optional, off by default).** With sign-in on, a clinician the
EHR launches Mendari for is named by the EHR's own sign-in, in the organization you register
for that EHR's FHIR base, and may view the patient, or view and decide, as you register it:

```bash
MENDARI_SMART_CLIENT_ID=<the client id the EHR gave Mendari>
MENDARI_FHIR_ALLOWED_SERVERS=https://ehr.example.org
MENDARI_SMART_EHRS=https://ehr.example.org/fhir/r4=default:decide   # <FHIR base>=<org>:<view|decide>
```

- **Register the organization your people's sign-in gives them**: the launch's decisions,
  HUMAN_REVIEW ones included, are that organization's, and only its reviewers read them. With
  `MENDARI_OIDC_ORG_CLAIM` unset (one organization), everyone who signs in is in `default`, so
  register `default`, as above; with it set, register the claim's value for the organization
  the EHR serves. In memberships mode, register an organization with a record: a launch of one
  without is refused. An organization nobody signs in to fails closed: the decisions are recorded,
  but no reviewer ever sees them. With sign-in on, `mendari smart check` fails such a
  registration (in memberships mode it warns instead, since a launch needs the organization's
  record, which it does not read, and fails only an id no record can have).
- **Register the base exactly as the EHR sends it** in the launch's `iss` (scheme and host in
  any case, a trailing slash ignored, the path as it is), then check it with the deployment's
  settings: `mendari smart check https://ehr.example.org/fhir/r4` prints the registration key,
  whether its origin is allowed and how it is registered (with sign-in on, `fail` when it is
  registered to an organization other than `default` and `MENDARI_OIDC_ORG_CLAIM` is unset;
  `warn` in open mode; in memberships mode `warn`, and `fail` for an id no record can have),
  the SMART client
  and scopes, the EHR's discovery, whether the EHR publishes the scopes a launch asks for, and
  its PKCE S256 and keys, each `ok`, `warn`, `unknown` or `fail` (exit 1 on any `fail`, and
  only then). It reads only the EHR's public configuration and keys. Two tenants on one EHR
  host are two bases, so two organizations; one base serving several organizations is not
  supported. Register only an EHR whose sign-in you trust: its id_token is what names the
  clinician.
- **The scopes check** (SMART on) compares each scope in `MENDARI_SMART_SCOPES` (or the
  default) with the EHR's `scopes_supported`, in SMART v1 or v2 form: `patient/*.*`,
  `patient/*.read`, or `patient/*.r` and `patient/*.s` published apart, covers `patient/*.rs`, a
  type wildcard covers each type, and `patient/`, `user/` and `system/` cover only their own. A scope the EHR does not publish is `fail`, the
  scope named. SMART App Launch 2.2.0 says that list need not be exhaustive, so an EHR may grant
  a scope it does not list: ask the EHR before changing your scopes. An EHR that publishes no
  list (or not a list of strings, or an empty one) gives `unknown`: nothing is assumed, it is
  never `ok`, and it does not change the exit code; ask the EHR which scopes it grants.
- **What is refused, at the launch, never at startup:** a base not registered (before anything
  is sent to it), scopes without `openid fhirUser` in `MENDARI_SMART_SCOPES` (the default has
  both), an id_token without a subject, and a user who is not a Practitioner or
  PractitionerRole (a patient portal's). The security log says which (`smart.launch.refused`,
  reason `unregistered`, `configuration`, `id_token` or `user_type`). Only a malformed
  `MENDARI_SMART_EHRS`, or a base whose origin is not on `MENDARI_FHIR_ALLOWED_SERVERS`, stops
  the server. A launch made while sign-in was off (none of these checks ran) ends when sign-in
  is turned on: the clinician launches again.
- **A launch reaches only its own routes** (the patient, the items to decide about, and
  deciding when registered to), never the review queue, the audit trail or agents, and its
  decisions are the registered organization's, limited per launched clinician. Your reviewers
  read them in the audit trail as usual. The dashboard shows the clinician the patient view
  alone, with each decision in place and its id to quote.
- **Launch in a new window or the EHR's embedded window**, not an iframe (an iframe launch fails
  with `browser`). One browser holds one launch at a time: a later launch ends the earlier
  one, a window whose launch a later one replaced says so and shows no patient (the server
  refuses its reads with `409`), and a launch that ended (its token, idle, or the EHR's `401`)
  says to open Mendari again from the EHR.
- **The registration is read at startup**, and every request checks the launch against it:
  take an EHR out of `MENDARI_SMART_EHRS` (or register it to `view`) and restart or redeploy,
  and its live launches lose that access from then on. Signing out of Mendari ends the
  browser's launch too.
- Signed in, `/api/health` lists your organization's registrations (`smart_ehrs`): an empty
  list there means the EHR is registered to another organization than yours.

**SMART Backend Services (optional, off by default).** For an EHR or an integration engine that
expects SMART Backend Services instead of an API key, turn on Mendari's own token endpoint. It needs sign-in (above) and the public URL, or the server refuses to start:

```bash
MENDARI_BACKEND_SERVICES=on
MENDARI_PUBLIC_URL=https://mendari.example.org   # assertions are addressed to its /auth/token
```

Then an admin, signed in, registers each client with its **public** JWK Set (the client keeps
its private key; Mendari fetches no key from a URL), a machine's role and the scopes it may be
granted (the same scopes as keys; left out, everything the role can use):

```bash
curl -X POST https://mendari.example.org/api/auth/clients \
  -H 'cookie: __Host-mendari_session=…' -H 'content-type: application/json' \
  -d '{"name": "ehr-hooks", "role": "service",
       "scope": "https://mendari.co/fhir/scope/decide system/Task.rs",
       "jwks": {"keys": [{"kty": "RSA", "kid": "ehr-2026", "n": "…", "e": "AQAB"}]}}'
```

The answer gives the `client_id` and the `token_endpoint`. Keys are RSA of 2048 bits or more
(RS384) or EC P-384 (ES384), each with its own `kid`; a JWK Set holding a private or symmetric
key is refused (treat that key as exposed). The client finds the token endpoint at
`/fhir/.well-known/smart-configuration`, signs an assertion (`iss` and `sub` its `client_id`,
`aud` exactly `https://mendari.example.org/auth/token`, `exp` at most five minutes ahead, a new
`jti` each time), and posts `grant_type=client_credentials` with it and a `scope`. It gets a
five-minute token (`Authorization: Bearer mat_…`) for what it asked within what it was
registered for, in the organization of the admin who registered it. There is no refresh token,
no authorization endpoint (no user or patient launch) and no `patient/` or `user/` scope.

- `GET /api/auth/clients` lists clients with their keys' ids and thumbprints and when their
  keys were last replaced; `DELETE /api/auth/clients/{client_id}` revokes one, and its tokens
  stop working on the next request. Registering, replacing keys and revoking are recorded in the
  audit chain (keys by id, type and thumbprint, never their material).
- `POST /api/auth/clients/{client_id}/keys` with `{"jwks": {"keys": [...]}}` replaces a client's
  public keys whole, checked as at registration: same client id, role and scopes. The tokens it
  holds stop at once, and a token issued against the old keys while the replacement ran is
  refused too. There is no overlap: to switch without a gap, replace with the old and new keys,
  move the client to the new one, then replace with the new one alone. A revoked client is a
  `409`; another organization's, a `404`. Its daily cap and rate limits carry across. A
  revocation or a replacement that meets one of the client's tokens another request is writing
  at that moment (its token being issued) is refused at once, `503` with a `Retry-After`
  (`store.busy`, `row`), and nothing changed: send it again.
- `GET /api/auth/clients/{client_id}/history` (and `GET /api/auth/keys/{key_id}/history` for an
  API key) reads its audit chain: registered, each replacement, revoked, with who did each.
- The dashboard's Access view does all of this for an administrator who signed in (the
  **Clients** tab, beside **API keys**), in claims mode too; it turns a pasted PEM public key
  into a JWK and refuses the private keys it recognises (a PEM `PRIVATE KEY` block, a JWK with
  private members, a private key's DER) before anything is sent.
- To change a client's scopes, register a new client and revoke the old one.
- The token endpoint takes 60 requests a minute per client address. After 10 failed
  assertions in 10 minutes from one address for one client, that pair gets a `429` until the
  oldest failure has aged out; another client, or the same client from another address, is not
  affected (never by the client alone: anyone who knows a client's id could lock it out).
- A deployment's tokens and one-time `jti` claims live in its database. Don't share a database
  (and a public URL) between preview and production.

**Requests from other sites.** A browser request another site starts reaches only public
routes and pages, and only to read: a link to the dashboard works, while a link to an API
route, or a form on another site that posts here, gets a `403` ("cross-site request refused"),
whether or not the browser sends the session cookie with it (it does not, for another site's
form: the cookie is SameSite=Lax), so another site cannot sign anyone out.
This site is the address the request was sent to, the origin of `MENDARI_PUBLIC_URL`, and any
alias you list. If people reach Mendari through a name that a proxy rewrites before it gets
here (so the request arrives for another host), list that name, or the dashboard's own buttons
get that `403`:

```bash
MENDARI_TRUSTED_ORIGINS=https://mendari.example.org,https://decisions.example.org   # origins only
```

A value that is not exactly an origin stops the server at startup. A browser without Fetch
Metadata (Safari before 16.4) sends neither `Origin` nor `Sec-Fetch-Site` when it follows a link,
so a read with the session cookie and neither header reaches an API route only with
`X-Mendari-Request`, which the dashboard and Mendari's other pages send on every request. A
script with a session cookie (curl, the pilot check) sends it on its reads, too
(`-H 'X-Mendari-Request: 1'`); its POSTs, PUTs and DELETEs need nothing more. A refusal is
logged as `auth.origin.refused` (§7), with a reason code and the request id
(`no_fetch_metadata` for a read without the header).

Sessions and pending sign-ins are server-side rows keyed by their kind and value. A release
that changes how they are keyed ends every session: people sign in again, and an EHR launches
the app again. On a host that uses `__Host-` names, the plain `mendari_session` and
`mendari_smart` are never read, and a pending sign-in without the browser cookie's digest is
refused. An EHR launch's rows are sealed under the browser's own cookie (ADR-0006): a row that
does not open ends its launch, and the clinician launches once more from the EHR.

## 3. PHI mode

```bash
MENDARI_PHI_MODE=encrypt
MENDARI_PHI_KEY=$(python -c "import os,base64;print(base64.b64encode(os.urandom(32)).decode())")
MENDARI_INPUT_HASH_KEY=$(python -c "import os,base64;print(base64.b64encode(os.urandom(32)).decode())")
MENDARI_RETENTION_DAYS=90
```

| Mode | What is kept of each input |
|---|---|
| `off` | As the agent says (`audit.store_input`). For synthetic data only. |
| `hash` | Nothing but a keyed hash of it (HMAC-SHA256). Reviewers see the decision and its reasons, not the message or record. |
| `encrypt` | The input, encrypted (AES-256-GCM, bound to its decision), apart from the audit chain. |

**A protected database stays protected.** Once a server or command opens a database under
`hash` or `encrypt`, the database is marked so (`settings`, `phi_protected`). From then on a
server under `off` refuses to start on it, and a command under `off` (`mendari decide --db`, a
note) refuses to keep input text in it: run it with the deployment's mode and keys.

**Sign-in means `hash` or `encrypt`.** With sign-in on (`MENDARI_OIDC_ISSUER` and
`MENDARI_OIDC_CLIENT_ID`), the engine refuses to start under `off`, whether written out or left
unset, on SQLite and Postgres alike: people bring other people's cases, and an input kept in
plaintext can never be erased without retiring the database (below). `off` is for a local sandbox
without sign-in. A signed-in sandbox on synthetic data runs `encrypt` with two keys generated for
it (the compose sandbox's `signin` profile reads them from your shell or `.env`; the comments
of `docker-compose.yml` give the command that makes each).

**Choosing is required for the EHR launch.** With the EHR launch on and sign-in off
(`MENDARI_SMART_CLIENT_ID`: a launch fetches the patient's record), the engine refuses to start
until `MENDARI_PHI_MODE` is set: `encrypt` or `hash` for anything real, `off` written out only for
a local sandbox on synthetic data (the engine logs a warning; this case is not refused yet). On
Vercel (Production and Preview alike; Vercel's entrypoint,
the root `app.py`, says so even when the project hides Vercel's system variables) it refuses
`off` itself: its mode is `encrypt` unless set to `hash`, so set the keys for both environments
before deploying (an unset key stops it, naming both).

What the decision record (whose digest is chained for good) keeps of an input, in `hash` and
`encrypt`:
- **no evidence values.** An answer's evidence can quote the input (`4548-4 8.1 % on
  2026-08-01`). Under `hash`, and for an agent whose `audit.store_input` is `hash`, the record's
  evidence is empty; under `encrypt` it is sealed with the input (bound to its decision), comes
  back with it to those who may read inputs, and is deleted with it by retention. The caller's
  own answer (`/decide`) still carries it;
- **no resource ids.** An input issue (a US Core finding) names its resource by type and
  position, `Patient (entry 2)`, in the record and in the reasons that refuse an input; the
  OperationOutcome returned to the caller keeps the id, to find the resource;
- **a keyed input hash.** `hmac-sha256:<key id>:<64 hex>`, an HMAC-SHA256 under
  `MENDARI_INPUT_HASH_KEY`. A plain SHA-256 of a short or structured input (an age, a sex and an
  order code) is found by guessing in seconds, and anyone who may read a decision sees its hash;
  without the key, guesses match nothing by the hash. A decision's scores are another matter:
  somebody who can run the same agent can compare a guessed input's scores with the kept ones,
  which neither the key nor erasure prevents (see
  [what a replay member reveals](spec/replay.md#what-a-member-reveals)). The engine refuses to start in `hash` or `encrypt`
  without this key, and so does `mendari decide --db`, which records a decision under the PHI
  mode set where it runs (set the deployment's). In `off` mode without it, the hash stays the
  plain `sha256:` of earlier releases, as on records already chained.

Under `encrypt`:
- only signed-in **reviewers** and **admins** get an input back: in a decision's record, the
  review queue and the feedback list. Every input shown is written to the hash chain
  (`input.read`, with who). What an agent wrote for a decision that waits for review, and the
  arguments of the actions it proposed, are shown with the input, to the same people (see
  **What an agent wrote, and what it asked to do**, below);
- viewers, services and governance see that an input exists, not what it says;
- the audit trail's list never carries inputs;
- a decision recorded under `off`, before the switch, kept its input (and its evidence) inside
  its chained record. Under `hash` and `encrypt` these are shown as a sealed input is: to
  reviewers and admins only, each read chained. Nothing can delete them without breaking the
  chain, so retention and erasure leave them. Choose one: keep that database, read-gated as
  described, or retire it: note the chain's head hash (`mendari audit verify`), keep an ids-only
  FHIR export if you want the history (`/api/audit/export/fhir`), and start a new, empty database
  under `encrypt`;
- **without sign-in, inputs stay sealed for everyone**, since there is no one to log a read
  against. Encrypt mode needs step 2. Until then a review can still release a draft or an action
  that Mendari shows to nobody: whoever can reach the server can send one, so do not review there.

**Retention.** Schedule `mendari phi purge --db "$DATABASE_URL"` (daily, for example). It
deletes kept inputs and erases notes older than `MENDARI_RETENTION_DAYS` (30 unless set;
1 to 36500), the texts held for review and the actions' arguments among them (both are
notes), in batches of 500, and records each deletion in the chain, then a summary
(`retention.purged`: how many, after how many days, and whether the schedule or the command ran
it). Decisions, reviews and the chain itself stay, and `mendari audit verify` still passes.
`--days 0 --yes` deletes and erases everything kept; no setting can ask for that, so a typo in a
scheduled job never does.

Both the command and the schedule also remove expired sign-in and launch
state, one-time claim digests and OAuth access token rows. They use each
row's own expiry in seconds, including equality as the cleanup starts.
Changing the input retention period leaves those expiries alone. Cleanup
runs in batches of 100 outside the audit lock, including on an idle site.
It starts once `retention.purged` is in the chain, whose counts exclude these
temporary rows. A row another transaction holds, such as one a sign-in is
removing, is passed over and left to a later run. An interrupted cleanup can
be retried. This does not remove copies in backups or on a client.

**What follows its source, and ended invitations.** After the purge by age, each run also
erases three things that have no age of their own:

- **later notes**: each note still kept about a decision whose input was erased or purged,
  however young (a review, a rating, a held text or an action's arguments), each with its
  `note.erased`. An action's arguments stay while its decision awaits a review, so that whoever
  releases the action can read what it does, and go at the first run after the review, or at
  their own age. An action whose arguments went before its review can no longer be released
  (`text_erased`), nor can a held text that went: review within the retention period;
- **improvement datasets**: each sealed copy that holds an input erased since, whole. Its row
  stays, marked `erased`, and nothing can use it, as nothing could since the erasure;
- **invitation addresses**: the address of an invitation that ended more than 30 days ago, by
  its acceptance, its revocation or its expiry. Its row stays, with the address empty.

Until that run, such a copy or note is still in the database. The second and third chain no
event, and none of the three is counted in `retention.purged`. The server must hold the key a
dataset was sealed under: one that cannot be read is kept, and the run says that cleanup
failed until it is settled. Under PHI mode `off` the record itself holds the input, so no input
is ever erased and no note follows one: notes go by age alone. Datasets an author uploaded are
left to whoever uploaded them: nothing erases their content.

**The record is kept, and nothing deletes it.** The audit history (decisions, the chain and what
it names) and signed reports are to be kept at least six years. Mendari has no automatic deletion
of them, after six years or any other time, so how long they last is your database's and your
backups' retention. The period is the project's working rule, not legal advice: **have a
healthcare lawyer confirm it for your organization and your state before any real patient data.**
The people, organizations, promotions, alerts and uploaded datasets' names the database holds
are kept too.

**The write-ahead log, on SQLite.** A SQLite store appends every change to its `-wal` file, so
the frame that brought a text in outlives the text's erasure until the log is folded into the
file and truncated. Every erasure (`mendari phi erase`, `mendari notes erase`,
`POST /api/audit/{decision_id}/erase`, a grading round's close) then tries a truncating
checkpoint at once, without waiting for anyone: a reader in the middle of a read, or another
writer, keeps it from completing (as does an error, which is logged by its type), and the
erasure answers as it always does. Each attempt is counted (`mendari.store.wal_truncations`,
`truncated` or `incomplete`; the commands also say it). `mendari phi purge`, and the scheduled
purge where a SQLite server is asked for it, wait for the readers (up to
`MENDARI_DB_LOCK_WAIT_S`) and say when the log still could not be truncated (the command exits
1, the route answers `wal: incomplete` and records the run as partial). While it waits, the
checkpoint holds SQLite's write lock: every other write to the store waits too, and one whose
own wait (the same bound) runs out is refused as busy (`503`). Run the purge when the store is
quiet. Nothing schedules a purge on SQLite (the scheduled routes run on Vercel and the
one-machine install, both Postgres), so a SQLite server tries again itself: every minute, while
an attempt is held incomplete, it makes the same truncating checkpoint, as the erasure did,
without waiting for anyone, until one completes (counted with the attempt `retry`; the other
attempts are `erasure` and `purge`). With the reader gone, the erased text's frames last until
the first of those attempts that finds no other reader or writer in its way (each one gives up
at once when it meets one, the server's own sessions included), not a fixed time. A server that
starts while another process keeps a log beside the file holds it too, so a restart does not
forget what an erasure left. An erasure on the command line is not the server's to retry: the
command says when its attempt was incomplete, and then the frames last until the next `mendari
phi purge` or the store's last close (which folds the log in and deletes it). Postgres keeps and
recycles its own write-ahead log as the installation sets it: the engine truncates nothing
there.

A SQLite file written before writers required `secure_delete` (or by another tool) can still
hold erased text in its free pages, which no later write overwrites. Compact it once:
`mendari phi purge --db var/mendari.db --compact` rebuilds the file (`VACUUM`, which needs room
for a second copy of it and waits for the write lock) and truncates the log after it. Postgres
frees its own pages; the flag is refused there.

**Checkpoints.** Schedule `mendari audit checkpoint --db "$DATABASE_URL"` daily too, after the
purge (the `deploy/` templates do). It verifies the chain from its last checkpoint (the whole of
it, the first time) and, when it holds, records the head as the next checkpoint, one row outside
the chain; it migrates the database as every command that writes does. `mendari audit verify
--since-checkpoint` then reads only the events after the last one, and a full `mendari audit
verify`, which reads everything, also checks that every checkpoint still names its event. A
checkpoint is in the same database as the chain, so keep a copy of the head somewhere else too,
and run a full verification now and then.

**The signed checkpoint.** Set `MENDARI_CHECKPOINT_KEY` (32 random bytes in base64,
`openssl rand -base64 32`; an Ed25519 key's seed) and each day's first checkpoint is also signed:
a statement `{format, date, head, key_id, signature}` that the chain's head was that hash on that
local day, with no position and no count. The server publishes the newest at
`GET /api/audit/checkpoint`, public, with the key's public half; publish the public key somewhere
of your own too, and keep the statements (anyone can). Later, `mendari audit verify --against
<statement.json> --public-key <key>` checks the signature, then the whole chain, and fails
(`reason: statement`) if the chain no longer holds that head: rewritten from before it, or cut
short of it, whatever the database itself says (`--against` reads the route's answer as it is
saved, or the statement alone). On a server the scheduled route `GET /api/internal/checkpoint`
(with `CRON_SECRET`) records and signs, as the command does. A chain that does not verify
records and signs nothing and goes to `MENDARI_ALERT_WEBHOOK` (`audit.broken`); so does a day's
stored statement that is not this key's for that day (someone with the database put it there),
which is never published. On Vercel `vercel.json` calls that route daily at 10:00 UTC, two
hours after the purge; elsewhere schedule it, or `mendari audit checkpoint` with the key. Keep the key as a secret: whoever holds it can sign a statement for any head. To
rotate it, set the new one and run the checkpoint: it signs the day's statement anew, and only
statements the current key signed are published, so keep the old public key published too, for
the statements it signed.

**Release tokens.** Set `MENDARI_RELEASE_KEY` (32 random bytes in base64, `openssl rand -base64
32`, another Ed25519 seed, not the checkpoint's) and an answer that releases an action the agent
declares carries a signed token (`release`, `mendari.release/1`), addressed to the caller who
asked, naming the action, a hash of its arguments and the place on the audit chain that released
it, and good for `MENDARI_RELEASE_TTL_S` seconds (60 at most) with 5 s of skew. A runner checks
it before acting, against the keys published at `GET /.well-known/mendari-release-keys`, and
asks again for a fresh one: a replay never carries one. An action that cannot be undone (a
`contact` or an `order`: `check: online`) is also started with
`POST /api/actions/{action_id}/start` right before it runs, which reads the holds and approvals
under the chain's lock and is taken once, and its outcome is reported with
`POST /api/actions/{action_id}/receipt`; the System view lists starts with no outcome after an
hour and online actions released more than an hour ago and never started
([what reaches outside](security/effects.md)).
Unset, no token is made and the System view says so; online actions are still started here.
A malformed key, next key or previous keys stop the server, and so does an introduction made
for another issuer than this deployment's (`MENDARI_PUBLIC_URL`), which no runner would follow.
To rotate it, run `mendari release-key rotate` with the current key set, and with
`MENDARI_PUBLIC_URL` set as the server has it: it prints the issuer it signed for, the new
key, the introduction to set as `MENDARI_RELEASE_NEXT_KEY` on every instance first, and after
ten minutes the new `MENDARI_RELEASE_KEY` with the list for `MENDARI_RELEASE_PREVIOUS_KEYS` (the
old key stays published 30 days, and checks tokens no longer). Keep the key, and that output,
as a secret.

On Vercel the schedule is in `vercel.json` (`crons`, each daily in an hour of its own: the purge
at 08:00 UTC, 4 am Eastern in summer and 3 am in winter, the monitor at 09:00, 09:10 and 09:20,
each run going on where the last stopped, and the checkpoint at 10:00). Set `CRON_SECRET` (at least 16 random characters) for Production: Vercel Cron sends it
as a bearer token to each route, and `/api/internal/retention` purges as the command does; each
answers `401` to anything else. Without `CRON_SECRET` (or with one too short, or with spaces
around it, which the server ignores with a warning rather than refusing to start) the routes do
not exist and nothing is purged, checked or signed; `/api/health`
shows `retention_days`, `retention_scheduled` and `last_purge` (the last summary, with when) to
those who may read.

The retention command and the scheduled route also clear temporary multipart
uploads after consumption or expiry, including when no one starts another upload.
Their 24-hour lifetime uses the database clock and is independent of `--days`.
A live lease or row lock can defer cleanup to a later sweep. Each batch removes
the parent and its parts together and leaves the retry receipts alone.
The same sweep empties the partial results that an earlier release left on a failed
evaluation job. A sweep of its own fails, at the next retention run, an evaluation job
still running 30 days after it was made, as any failed job is, and empties its partial
results: the age counts from when it was made, not from its last step, so advance or finish
a long evaluation within that time. Until a retention run reaches it, such a job can still be
advanced, so schedule retention (the site's daily jobs and Vercel Cron do) or run
`mendari phi purge` where nothing schedules it.
The scheduled response includes `later_notes`, `erased_datasets` and `invitation_addresses`
when that run erased any, with how many, `store_uploads` when a batch removed uploads,
`idle_jobs` when evaluation jobs were failed, and `expired_access` when expired sign-in or
token rows went, each `"failed"` when its cleanup failed. A failure of one leaves the others to
run and is recorded as
`partial`, as is a run its host ended during the cleanups. The already committed
input and note purge stands. Check the next scheduled run or rerun the command
with the same retention period.

**Erasing one decision's input.** On request, or for a case recorded by mistake:

```bash
mendari phi erase --db "$DATABASE_URL" --decision <id> --reason request --by dpo@example.org
```

or, as an admin, `POST /api/audit/{id}/erase` with `{"reason": "request"}` (or `"error"`). It
deletes the decision's sealed input and evidence and erases its notes (a reviewer's, the
texts it holds for review, its actions' arguments), and chains, with the
reason and who, `input.erased` when it held a sealed input and one `note.erased` per note. The
record and the chain stay, and `mendari audit verify --notes` still passes. An action that still
waited for its review can then no longer be released (`text_erased`), nor can a text the decision
held: it is withheld. What the chain itself holds (see
above) stays: the answer's `still_in_chain` says so, and a decision that keeps nothing else is
refused (`422`).

**The keys.**
- Keep `MENDARI_PHI_KEY` and `MENDARI_INPUT_HASH_KEY` in your secret manager, never in the
  repository or an image. They are two different keys (the engine refuses one used as both): the
  input hash key is needed in `hash` mode, which has no PHI key, and rotating the PHI key leaves
  hashes alone.
- Losing the PHI key makes stored inputs, evidence and notes unreadable. The decisions and the
  chain are unaffected. A decision that waits for its review stays in the queue, marked
  `unreadable`, and releases nothing it kept: put the key back, in `MENDARI_PHI_READ_KEYS` if need
  be, or have the reviewer deny the actions and withhold the texts. Feedback lists and dataset
  exports that hold such an input fail, naming the key, until it is back.
- To change either key, see **Rotating the keys** below.
- The input hash key's id (16 hex digits of an HMAC under it, which reveal nothing about it) is
  in every keyed hash and in `/api/health` (`input_hash`).

**Rotating the keys.** Each changes without losing data or breaking the chain.

*The PHI key* (`mendari phi rotate`). Every kept input, its evidence and every note is re-sealed
under the new key in batches, each recorded in the chain (`phi.rotated`: key ids and counts,
never a key); decisions and the chain itself are never touched. In this order:

1. Make the new key (`python -c "import os,base64;print(base64.b64encode(os.urandom(32)).decode())"`)
   and keep it in your secret manager beside the old one.
2. **Reader first.** Set `MENDARI_PHI_READ_KEYS=<new key>` for Production and Preview (and every
   deployment that shares the database) and redeploy. Every instance can now open what the new
   key will seal; nothing seals with it yet. From here on, new values name their key
   (`v2:<key id>:…`): never roll back below this release.
3. **Swap.** Set `MENDARI_PHI_KEY=<new key>` and `MENDARI_PHI_READ_KEYS=<old key>`, and redeploy.
   `/api/health` (signed in) shows the new key's id as `phi_keys.current`. Delete or protect the
   deployments built before the swap (on Vercel, never Instant Rollback to one): once the
   rotation begins they refuse to seal with the old key, so their decisions fail rather than
   leave values behind. Never roll back across a release that migrated the database either
   ([Upgrades and going back](operations/upgrades.md)): a deployment of the release before
   cannot open it. Going back across a migration is a restore of the database (Neon's history:
   a branch made from a point in time before it) and a deployment of the older release on it.
4. **Re-seal.** From a machine that reaches the database, outside the daily purge (08:00 UTC),
   with a `0600` file holding `MENDARI_PHI_MODE=encrypt`, `MENDARI_PHI_KEY`,
   `MENDARI_PHI_READ_KEYS` and `MENDARI_INPUT_HASH_KEY` as deployed:

   ```bash
   mendari phi rotate --db "$DATABASE_URL" --to <phi_keys.current>
   ```

   An interrupted run is run again the same way: what is done stays done. A run that meets a
   value another transaction is changing at that moment (a note being edited, an input being
   erased) stops at once with `store.busy` (`row`) rather than wait for it under the chain's lock,
   and nothing retries it for you: the parts written before it stay written, so run it again the
   same way. A value no key opens
   is left as it is and listed (exit 1): add the key it names to `MENDARI_PHI_READ_KEYS`, or
   erase it (`mendari phi erase`), and run again.
5. **Check.** `mendari phi rotate --db "$DATABASE_URL" --check` opens every value with the new
   key alone, recomputes each input hash made under the current hash key and checks each note
   against its commitment. `"ready": true` (exit 0) means nothing needs the old key. A key in
   `read_not_retired` had no value to move, so it was not retired: make sure no deployment still
   seals with it (step 3) before you drop it. Then `mendari audit verify --notes`.
6. **Drop the old key.** Remove `MENDARI_PHI_READ_KEYS`, redeploy, delete the file from step 4,
   and run the check again a day later. Keep the old key in the secret manager until every
   backup and the database's point-in-time history from before step 4 have expired: they still
   hold values sealed under it.

With Neon preview branches, each branch is a copy: run steps 4 and 5 on any branch a deployment
still uses, or recreate the branches afterwards.

*The input hash key.* Set the new `MENDARI_INPUT_HASH_KEY` and redeploy. The first record
hashed under it starts a new epoch, chained (`input_hash.epoch`, with the key id before it).
Hashes are never re-keyed: a keyed hash cannot be recomputed without its input, and the chain
holds each record's digest. Records keep the key id they were hashed under; hashes from two
epochs never match, and nothing in Mendari compares them. `mendari phi rotate --check` lists the
epochs (key id, first and last decision, how many). The old key may be destroyed once nothing
needs to recompute an old hash (nothing in Mendari does). If a key leaks, whoever also holds the
database can attack the hashes made under it: switch at once, and treat those hashes as no
better than plain SHA-256. Idempotency keys are stored under a key derived from it, and no
previous one is kept, so a rotation forgets them: a request resent across it, or to an instance
that still holds the other key during a rolling deploy, is a new request. Rotate with every
instance at once, when keyed traffic is quiet ([the incident runbook](operations/incident-runbook.md#rotating-a-key)).

*API keys.* `POST /api/auth/keys/{id}/rotate` (a signed-in admin) makes a new key with the same
name, role and scope, shown once, and lets the old one work for `overlap_hours` (24 unless asked,
168 at most, never past its own expiry); then the old key is refused, as an expired key is.
Move the machine to the new key within the overlap: the security log's `auth.key.replaced_used`
(once per instance) shows a client still on the old one. A leaked key: rotate it with
`{"overlap_hours": 0}`, or revoke it (`DELETE /api/auth/keys/{id}`). The chain has both
(`key.created` with `replaces`, `key.rotated`). If the answer carrying the new key is lost,
revoke the replacement (`GET /api/auth/keys` lists it as the old key's `replaced_by`) and rotate
the old key again. The dashboard's Access view (API keys tab) rotates, revokes and shows a key's
history too.

*Backend Services clients.* A client keeps its id and replaces its keys
(`POST /api/auth/clients/{client_id}/keys`, or **Replace keys…** in the Access view's Clients
tab). There is no overlap, so switch in two replacements: first the old and the new public keys
(both sign), then move the client to its new private key, then the new public key alone (the old
one is refused from then). Each replacement drops the client's tokens, so the client asks for a
new one; the chain has each step (`client.keys_replaced`, with the keys before and after by
thumbprint and how many tokens were dropped). A leaked private key: replace with the new key
alone at once, or revoke the client.

**Notes.** A reviewer's or a rater's note is free text. Notes are kept in a `notes` table, never
in the audit chain:
- the chain keeps `note: null` and a `note_ref`: the note's id and a salted SHA-256 commitment.
  The salt is only in the note's row, so the commitment says nothing about the text;
- under `encrypt` a note is sealed with the same key as inputs (AES-256-GCM, bound to the note
  and its decision). Like inputs, it opens only for **reviewers** and **admins**, and each read
  is chained (`input.read` names the notes read);
- under `hash`, a review or rating with a note is refused (`422`): `hash` keeps no free text.
  The dashboard offers no note field there;
- under `off`, notes are kept in the clear for whoever may read the decision;
- notes written into the chain by earlier releases stay there (the chain is never rewritten),
  but are shown only to those who may read inputs.

`mendari phi purge` also erases notes older than `MENDARI_RETENTION_DAYS`. To erase one note now:

```bash
mendari notes erase --db "$DATABASE_URL" --id <note_ref.id> --reason request --by dpo@example.org
```

Erasing keeps the note's row (id, decision, when) and drops its text and salt. It chains
`note.erased`, with the reason and who. The chain still verifies, and
`mendari audit verify --notes` (with `MENDARI_PHI_KEY` set) checks every kept note against its
commitment. **Erasure is not instant everywhere:** database backups, your database's
point-in-time history (Neon keeps deleted rows for its history window) and exports made earlier
still hold the note until they expire or you delete them. The one-machine install's
[continuous archive](guides/install-at-your-site.md#a-continuous-archive), where it is on,
holds what was erased for a time not bounded by how long the archive is kept: a base backup
taken after the erasure copies the database's pages, which hold the erased bytes until the
database writes over them. Its last upgrade's own backup is not deleted for its age: it holds
what was erased since until another upgrade backs up with writers stopped, or until you delete
it. **A restore brings back what was erased after the backup**. While the database it replaced is
kept, or with a [recovery journal](guides/install-at-your-site.md#a-recovery-journal-on-another-machine),
`mendari recovery erasures` erases it again from there
([what a restore brings back](operations/upgrades.md#what-a-restore-brings-back)).

**What no erasure removes from a record.** Since 0.6.0 a decision's record holds the facts its
policy read (`policy_replay`): scores, ordinals, codes and digests, and no input text. They are
in the audit trail, so erasing the input leaves them. See
[what a member reveals](spec/replay.md#what-a-member-reveals).

**What an agent wrote, and what it asked to do.** Two more things are the agent's own text,
can hold patient data, and are kept as notes: in the `notes` table, with only a salted
commitment in the chain.

- **A held text.** What an agent wrote (a draft reply, a note for the chart) is handed only to
  a person ([ADR-0027](decisions/ADR-0027-no-free-text-is-released-unread.md)). When a
  decision waits for review, each text is kept for its reviewer as the note of an
  `output.held` event, which names the output and never holds the text. The text of a decision
  that was automated or blocked is kept nowhere.
- **An action's arguments**, for each action the agent proposed or a caller asked about
  (`action.proposed`).

Unlike a reviewer's note, both follow the decision's input:

| | A held text, an action's arguments |
|---|---|
| `encrypt` | Sealed under `MENDARI_PHI_KEY`, bound to the note and its decision. Opened only for reviewers and admins, in the review queue and the decision's record, and each read is chained (`input.read` names the notes read) |
| `hash`, or an agent whose `audit.store_input` is `hash` | Not kept at all. Nothing is refused: the event says the output's name, or the arguments' hash, and no more. A reviewer still gives each held text a verdict, on a draft Mendari does not show |
| `off` | Kept in the clear, apart from the chain, for whoever may read the decision |

Retention erases them with the other notes, and erasing a decision's input erases them with
it, each with its `note.erased`. A key rotation re-seals them, and
`mendari audit verify --notes` checks each against its commitment. A held text stays kept
after its review, released or withheld, until retention or erasure removes it. What becomes of
a text is in the chain for good, without the text: `output.held`, then the reviewer's verdict,
`output.resolved` (`released` or `withheld`, and who).

## 4. Limits and quotas

**Rate limits.** With sign-in on, Mendari limits what costs something, counted in the database
so every replica shares the count. Reads are not limited, but for a labeller's. Over a limit the
answer is a `429` with `Retry-After` (seconds), before any body is read, model called or record
written: JSON on `/api`, an OperationOutcome (`throttled`) on FHIR routes, OAuth's
`temporarily_unavailable` at the token endpoint.

| What | Counted per | Default |
|---|---|---|
| Signing in (`/auth/login`, the SMART launch) | client address | 300 a minute, 120 at once |
| The token endpoint, before its body is read | client address | 60 a minute |
| Failed assertions at the token endpoint | client address and client | 10 in 10 minutes |
| Decisions, at every entry point (REST, FHIR `$decide`, CDS Hooks, SMART); each draft order a CDS Hooks order hook decides is one | API key, client or person | 600 a minute, 100 at once |
| Evaluations | caller | 6 an hour |
| Exports (the audit FHIR export, the feedback export) | caller | 10 an hour |
| A labeller's calls grading written output (`/api/written/labelling`, memberships mode under PHI mode `encrypt`; each text shown is chained) | person | 60 a minute, 30 at once |
| An agent author's writes to the agent store (`/api/store`, with `MENDARI_AGENT_STORE=on`: an upload's parts, copies, edits, tests, jobs' slices) | person | 240 an hour, 60 at once |

`MENDARI_RATE_LIMITS` is `on` (the default with sign-in), `log` (count and log what would be
refused, refuse nothing) or `off` (the default in open mode), optionally followed by overrides:
`MENDARI_RATE_LIMITS=on,decide=1200/min:200,evaluate=20/h` (`count/[n]unit[:burst]`, unit `s`,
`min` or `h`). A bad value stops the server at startup. Past its burst a bucket admits one
request every `period / count`, rounded up to a whole millisecond, so choose a count that
divides the period in milliseconds: `700/s` refills every 2 ms and admits 500 a second, and no
rate admits more than 1,000 a second (`/api/health` still shows the rate as set). Signed in, `/api/health` shows the mode,
every limit, `client_ip_source` and the address it saw for you. The client address must be
right (§1, *Behind a proxy*).

**A job advanced from two places.** A slice of an evaluation job is one call's. A second call
for the same job meanwhile (a colleague's console, or an advance whose answer was lost) does
nothing and is told to ask again in 15 s: the time the agent store's limit takes to give one
write back at its default, so the console's waiting spends none of a person's 60 writes at
once, for as long as one call can hold a slice, 290 s (`SLICE_REQUEST_S`) at the most, and
beyond: the answer says when the other call's claim ends (`held_s`), and the console waits that
long, while the person is on the job's view or has its Evaluate dialog open. Set `store` lower and
that wait becomes your limit's own interval (`store=60/h`: a minute); set it higher and it
stays 15 s. Under 52 an hour the wait is longer than the console makes (70 s), and it shows
the job's words for the person to advance again.

**Sign-in behind one address.** Sign-in and the SMART launch are counted per client address,
because nobody has signed in yet. A hospital usually sends everyone from one egress address,
so 300 a minute with bursts of 120 is shared by every clinician signing in and every EHR launch
there. Size it from your busiest minute (a shift change, a clinic opening), with room to spare,
and raise your proxy's per-address limit to match: for example
`MENDARI_RATE_LIMITS=on,signin=1200/min:400`. Never set it below the proxy's or the firewall's
own per-address limit. Over the limit people see "Too many sign-ins from your network" and can
retry after the seconds shown; anyone else behind that address can use it up too, so keep it
generous rather than tight.

**CDS Hooks order hooks.** An `order-select` or `order-sign` request decides each draft order
the agent is about, each one a decision against the decide limit, all counted before the first is
made. One request decides at most 50 (or the decide burst, if you set it lower); more is a
`400`, and the EHR sends them in several requests.

**Daily quotas per organization.** `MENDARI_ORG_DAILY_LIMITS=decisions=5000,llm=200` caps what
each organization uses a day: decisions, and the remote model calls they make. Unset, there is
none, and each one left out has no limit. An organization's evaluations (run on the server)
count against their own quota, `eval_llm` (`...,eval_llm=20`), never the decisions' ones. They
still spend the deployment's daily budget (`MENDARI_LLM_DAILY_LIMIT`), which live decisions
share: once it runs out, every organization's live decisions go to people (`budget_exhausted`)
until midnight. So set the evaluation quota well below it (the server warns at startup when it
is not), and the quotas of all organizations together below it too. An evaluation that reaches
its quota, or the daily budget, part-way is not kept: the calls it had left are not made, and its
report would count them as answers that failed, which reads safer than the agent is. The answer
is a `429` until midnight (`EvaluationCut`) that names the quota or the budget to raise. To size
an evaluation quota, count the calls: each call an evaluation makes counts once, however often
your model account turned it away before it answered, and that holds for a job too, whose
slices may each meet the account's rate limit (the count of a call a slice gave up there is
given back, and the job counts it when it makes it). A run that is refused at its account's
limit (the evaluation route past its 130 s of waiting, a limit counted by the hour) has
counted, beside the calls it made, the call each of its workers gave up: eight at the most on
the evaluation route, one for a command run with one worker. Over a quota a decision is still
made and recorded, but no provider runs and it goes to the review queue (`ABSTAIN` or
`HUMAN_REVIEW`, with `quota_exhausted` in its errors), as over a daily budget: a quota never
makes anything more automatic. When the call that reaches an organization's quota is counted,
Mendari logs it and posts one alert to `MENDARI_ALERT_WEBHOOK` (the organization, the quota and
its limit; no case data): once a day, and once more each time a job at its model account's rate
limit gave that very call up and reached the quota again when it made it. Quotas start over at
local midnight (`MENDARI_TIMEZONE`).

**A daily cap per principal.** `MENDARI_PRINCIPAL_DAILY_LIMIT=1000` caps the decisions each
principal asks for a day: a person, an API key, a Backend Services client, an EHR launch. Each
request that decides counts one, and a CDS Hooks order hook one per draft order, whatever the
answer; acknowledging the notice does not count, and neither does a request the rate limits
refuse. Unlike a quota, it refuses: past it the request is
answered `429` with `Retry-After` (until local midnight) before any work, so one leaked key, or
one runaway integration, cannot spend its organization's day. Like a rate limit, the refusal
covers every message, an emergency included: an integration must send what Mendari refuses to a
person, as it must for any error. Unset, there is none; it needs sign-in (open mode has no
principals). `/api/health` shows a principal that may read its own cap and what it used today,
and each instance logs the first refusal of the day per principal (`quota.reached`, reason
`principal_decisions`).

**What was used: the usage ledger.** Each decision's remote model calls (an LLM, an agent) are counted
in the database in the decision's own transaction, by local day, organization, provider type and
purpose: `decision`, or `evaluation` for an evaluation run on the server (or `mendari eval
--db`), counted for the organization that ran it. Each row holds the calls sent, how many of
them answered with a price, the tokens the answered ones reported, and the cost of the priced
ones. A cost is shown only when every call was priced (an LLM's when its gateway reports one,
believed up to $1,000 a call); otherwise it is unknown, never a partial sum and never zero. A call that a
budget, a quota, the deadline or the request's size stops is never sent, so it is not counted; a
call sent that then failed, or whose answer was refused, is counted, without a price and without
tokens. The ledger holds no case data. Providers never write to the database. An
organization's administrators see theirs in the dashboard's Access view (**Usage**) and at
`GET /api/usage?days=30` (1 to 366 local days, with totals by provider and purpose); the operator
sees every organization's with `mendari usage --db "$DATABASE_URL" --days 30` (`--org` for one).

**A deadline per decision.** A decision's remote calls (an LLM, an agent's service) share one
wall-clock deadline, `MENDARI_DECISION_DEADLINE_S` (whole seconds, 10 to 270; 120 unless set):
a call that would start after it is not made (no key fetched, no budget used), and one under
way, its retry included, waits only for what remains. Either is recorded as `timeout`, so the
decision goes to a person; the local providers still answer, so a keyword safety screen still
flags a possible emergency. Keep it below your platform's limit on a request, with room for the
audit write: on Vercel, `maxDuration` is 300 s (`vercel.json`). An evaluation job's slice is one
request too, of 290 s (`SLICE_REQUEST_S`: that limit less 10 s), which its claim on the job covers;
it starts a case only where the deadline, 2.5 s for the case's own first waits on the database
and 8.5 s for its save still fit, and waits for your model account part-way through a case only
where that wait fits too. With the deadline at its default a slice starts cases for 20 s and may
wait 130 s part-way through one; at 270 s it starts cases for its first 9 s and cannot wait
part-way through one. Where a case begins at a long deadline, or once any case has waited for
your model account part-way through, its later waits on the database have what is left of the
slice, down to 2.5 s (`WAIT_ROOM_S`) — at any deadline from about 129 s for a lock wait (5 s),
and even at the default 120 s (about 12 s left at least) for a connection or statement wait
(30 s) — so set a long deadline only where your agent needs it. A request that makes several
decisions (a CDS Hooks order hook's draft orders) gives each its own deadline. On a CDS hook or a
SMART launch, an agent's linked reads from the EHR (a note's Binary, a followed reference) use
the same deadline first, and the remote calls get what they leave: set it with both in mind.
A [keyed SMART decision](guides/api.md#retrying-a-smart-decision) starts that deadline
at reservation, before the focus and prefetch reads. A committed retry makes no remote calls.

**Every wait is bounded**
([ADR-0029](decisions/ADR-0029-every-wait-is-bounded.md)). Nothing waits on the database, or on a
slow model, without a limit. Past one, the answer is a `503` with a `Retry-After` drawn between
1 and 3 s, in the route's own shape (an OperationOutcome on FHIR routes, `transient`; OAuth's
`temporarily_unavailable` at the token endpoint; a page where a person signs in or is launched
from an EHR; a CDS client's page on its registered origin can read the `Retry-After`), and
nothing was done: try again. A store this instance may not write is not a wait: it is a `503`
with no `Retry-After` (`no-store` on FHIR routes), which asked again soon changes nothing, so
run the migration, or the release that wrote the database ([Upgrading](operations/upgrades.md)).
Mendari's own callers try again, after the `Retry-After`, three tries in
all: the console, the Hub's pages, the command line against a registry, the sandbox's worker
and scripts, and the one-machine install's daily jobs (five, 3 s apart: busybox's `wget` shows no header of a
refusal). An integration of yours should too ([Using the API](guides/api.md#when-to-try-again)
says when not to).
The security log says which: `store.busy` (with the wait that ran out: `lock`, `statement`,
`idle`, `connection` or `row`, a row another transaction held, refused at once), `decide.shed`
(no room for work that calls a model: `slots`, or `org_share`) or `decide.unrecorded` (below).

| Setting | Default | Off | What it bounds |
|---|---|---|---|
| `MENDARI_DB_LOCK_WAIT_S` | 5 s | 0 | A wait for a lock another transaction holds: the audit chain's lock, a counter's row (a daily budget, a rate limit), a table a migration changes; on SQLite, its busy timeout |
| `MENDARI_DB_STATEMENT_S` | 30 s | 0 | One statement. A verification and an export read for 10 minutes at most |
| `MENDARI_DB_IDLE_S` | 15 s | 0 | A transaction idle between two statements. Past it the database ends the session and frees what it held: an instance frozen with the chain's lock holds it this long at most |
| `MENDARI_DB_POOL` | 4 | | The connections a process keeps for reads, for each store |
| `MENDARI_DB_WRITERS` | 2 | | The connections a process keeps for writes to the audit chain, for each store, so a writer waiting for the chain's lock never holds one a read needs |
| `MENDARI_DB_COUNTERS` | 2 | | The connections a process keeps for counters (a daily budget, a quota, a rate limit), for each store, so a counter waiting for a row another transaction holds never holds one a read or the chain needs ([ADR-0036](decisions/ADR-0036-unchained-writes-do-not-borrow-readers.md)) |
| `MENDARI_DB_UNCHAINED` | 2 | | The connections a process keeps, for each store, for writes that chain nothing and must commit together (an upload's parts, a job's slice and its usage), opened only while in use, so none of them holds a connection a read, a counter or the chain needs ([ADR-0038](decisions/ADR-0038-one-statement-under-the-chains-lock.md)) |
| `MENDARI_DB_CONNECT_WAIT_S` | 30 s | 0 | A wait for one of those connections; a counter's waits the lock's bound at most, as long as it would wait for its row |
| `MENDARI_THREADS` | 40 | | The server's thread pool, which runs every route and the checks before it |
| `MENDARI_PROVIDER_DRAW_WIDTH` | 1 | | Maximum simultaneous calls within an eligible repeat on a served decision. Use 1 for serial calls. The experimental setting 2 allows one pair at a time. |
| `MENDARI_MAX_DECISIONS` | 32, never more than the threads less 8 | 0 | The work that calls a model in a process at once: a decision at every entry point, an evaluation and a job's slice, a draft's tests, a connection's check. Four of them are kept for CDS Hooks. One more is refused at once, before it is counted against its rate limit or its daily cap: sent with an API key this process has seen sign in (keyed or not), before the key is looked up, and so is one more of an organization that holds its share, as its key names it; with any other credential, after sign-in, and a credential that signs in as nobody holds no slot while it is looked up |
| `MENDARI_MAX_DECISIONS_PER_ORG` | half of them; none where the work at once is off, unless set | 0 | Where more than one organization asks for work, the most one holds at once. Never more than the work at once (or, with that off, than it may be): such a share could never be reached, and stops the server at startup |
| `MENDARI_TURNS` | 0 | 0 | **A trial, off by default.** Where more than one organization asks a process for decisions, how many of the busy ones' it works on at once. It starts none while a lightly loaded one's runs, and the rest wait their turn (so does a lightly loaded one's burst past that many), 1 s at a time and 5 s a decision at most, then go on without it. No decision is refused for want of a turn, but the slots can fill sooner ([below](#4-limits-and-quotas)), and it never automates a decision. Never more than `MENDARI_DECISIONS_AT_WORK`, or where that is 0 than the work at once |
| `MENDARI_DECISIONS_AT_WORK` | 8, never more than the work at once; none where that is off, unless set | 0 | How many of the decisions a process has admitted it works on at once, whoever asked, so that refusing one more does not wait behind 32. The rest keep their slots and wait, 1 s at a time and 5 s a decision at most, then go on past the limit. One waiting for its agent is not counted ([what else is not](#4-limits-and-quotas)). No decision is refused for want of a turn, but the slots can fill sooner, and it never automates a decision. It costs 2 to 5% of what a process can do at full load |
| `MENDARI_DRAIN_S` | 30 s | 0 | A stop: from the signal the server takes no new connection, and each decision in flight ends by then, recorded. At least the longest call an agent served here may make (held to the decision's deadline) and the longest wait on the database: `mendari serve` refuses a shorter one you set, and says when the default is shorter. Give the container this plus ten seconds |

Each is set in the environment of every instance. Off is no bound of Mendari's: the database's
own settings then hold, or the old wait without end. A value that is not a number of seconds
(0 to 3600, a decimal is allowed), or a size out of its range, stops the server at startup.

How to choose them:

- **The lock's wait** (`MENDARI_DB_LOCK_WAIT_S`). A decision holds the chain's lock for a few
  milliseconds (about 2 with the database on the same machine, about 8 with it 5 ms away: one
  round trip and the write,
  [ADR-0033](decisions/ADR-0033-fewer-round-trips-under-the-chains-lock.md)), so 5 s is a queue
  of hundreds of decisions. `store.busy` with `lock` in normal running says the database is far,
  or slow: measure before you raise it, and keep it below the idle bound.
- **A statement and idle time** (`MENDARI_DB_STATEMENT_S`, `MENDARI_DB_IDLE_S`). No statement of a
  decision takes more than milliseconds, and no transaction waits between two of its statements,
  so the bounds only ever end a holder that has stopped (a frozen instance, a connection half
  open). Keep the idle bound well above the lock's.
- **The pools.** Each store a process opens keeps up to `MENDARI_DB_POOL` plus
  `MENDARI_DB_WRITERS` plus `MENDARI_DB_COUNTERS` plus `MENDARI_DB_UNCHAINED` connections:
  4+2+2+2 = 10, and 20 where the registry is served by the same engine (the unchained pool's
  are opened only while in use). A store's open adds one connection of its own while it opens,
  one store at a time, and the look-up of a commit whose answer was cut reads on a reader: so
  a process opens at most 11 connections, or 21 with the registry. Times the instances, that is
  what the database (or its pooler) must accept. The one-machine install (`deploy/site`) runs one
  engine, its backup one `pg_dump` or `psql` at a time, and one operator command at a time in
  a one-off engine container beside the engine (`mendari-site verify`, an upgrade's or a
  rollback's checks before the writers stop, a hold or a lift), which opens a store of its own,
  held to a process's 11 (a read-only check uses its open's and a reader or two): **23 at
  most**, against the bundled Postgres's `max_connections` of 100. The hosted service (Vercel
  and Neon) opens **21 for each instance** (the engine's store and the registry's): **20
  through Neon's pooled endpoint** (`DATABASE_URL`; PgBouncer, which takes up to 10,000
  clients), whose pool to the database is bounded by the compute's `max_connections` (read it
  with `SHOW max_connections`), and **1 on the direct endpoint** (`DATABASE_URL_UNPOOLED`)
  while a store opens, so the instances opening at once, each with 1, stay under that figure
  too; with no pooled endpoint, the instances times 21 must. The load job measures it
  (`tests/support/load_job.py`: in each process, and through PgBouncer its `SHOW CLIENTS` and
  `SHOW POOLS`) and fails a run that opens more. A counter stalled on a held row (an instance frozen mid-write) holds a counter's
  connection for the lock's bound at most, never a reader's or a writer's: reads, readiness, signing in, a
  token and holds answer meanwhile (sign-in's and a token's rate limits are counted on a
  reader's connection), and another counter (a decision's budget or rate limit, say) waits the
  lock's bound for a connection, then is `store.busy` with `connection` as it would be with
  `lock`. Two writers were
  measured to cost nothing against one; one costs a quarter of the rate of writes. A wait for a
  connection (`MENDARI_DB_CONNECT_WAIT_S`) is a queue, not a stall: 32 decisions reaching their
  record together in each of three processes, the database 5 ms away, were all recorded, the
  slowest in 7.2 s, with two writers and 30 s; with one writer and 5 s, 23 of the 96 were refused
  with no writer stalled. Keep it well above what your busiest burst queues, and below a
  decision's deadline.
- **Turns between organizations (a trial).** Slots say how many decisions are in hand, not whose
  runs next: a process serves its capacity with about one at a time, so an organization with
  sixteen in hand still makes another's wait among them. `MENDARI_TURNS` set to 1 is meant to
  bound that for one process beside its database. In its trial (30 pairs on CI's machines) the
  busy organization slowed the other's slowest decisions by a median of 1.28 times with it and
  17.8 times without, which misses the trial's 20% margin: it stays off by default, and setting
  it is your choice for such a process. What it does not do: it is each
  process's own, so organizations served by two processes still meet at the database;
  evaluations, jobs, a draft's tests and connection checks take no turn; and a database 1 to
  5 ms away, or a machine short of processor time, leaves 1 too few to do the work the process
  could. The slots then fill and refuse, a lightly loaded organization's decisions too, where
  without turns they were slow and served. Do not set it there. A busy organization's throughput
  falls while another is at work, and for 2 s after, so another that sends one decision every 2 s
  keeps it down all the time. One organization alone meets `MENDARI_DECISIONS_AT_WORK` only. From
  its own speed a busy organization can tell that another sent this process a
  decision in the last 2 s, though never which one or what it sent. A lightly loaded
  organization that asks less often than that finds a busy one's decisions already running: its
  own starts at once, and they give way as each next opens the database. A wait moves the time a
  decision's calls share. One does not: beside a call made at draw width 2
  (`MENDARI_PROVIDER_DRAW_WIDTH`, 1 by default). A later call may then be cut sooner, and the
  decision goes to review; there is as much less time to record it on a busy store. The next point says which waits the recorded latency holds.
- **Decisions at work at once.** The slots admit 32 decisions, whose work runs in threads that
  share one interpreter with the part of the server that refuses the next. With all 32 at work,
  that part waits behind them. `MENDARI_DECISIONS_AT_WORK` lets 8 run at once and has the rest wait
  in their slots, so a refusal comes soon and an agent slow to answer still has the 32.

  *What it gives.* Offered twice the rate our benchmark measures, on CI's machines (42 jobs),
  refusals came too late (more than 1 in 1,000 over 100 ms, or one over 250 ms) in 26 runs of 126
  without it and in none with it. That load was 2.2 to 5.3 times what these servers accepted
  without the limit (3.3 in the middle run), and 23 of the 26 late runs were on slow machines.

  *What it costs.* Only at full load, some of the decisions a second: 2% on one process beside its
  database, 5% on two processes with the database 5 ms away. With less to do than that, few
  decisions should wait.

  *How to choose it.* Leave it at 8, one for each connection a process keeps for reads, chained
  writes and counters. Raise it, up to the work at once, where the database is far away and
  `mendari.turns.wait_ms` shows long waits while the processor is idle. If `mendari.turns.forced`
  counts more than a few, decisions are waiting out their second: raise it, or add a process. Where
  the work at once is 8 or less, nothing waits. **To turn it off,** set it to 0 and restart: every
  admitted decision then runs at once, as before. Where `MENDARI_MAX_DECISIONS` is 0 there is no
  limit here unless you set one, and you should not: no thread is kept free then, so decisions
  coming back from their agents can hold every thread as they wait, while those let start wait for
  a thread. In a local test 120 decisions sent at once took about three times as long.

  It is a limit on starts, not a strict bound. A replay of a keyed request, or a refusal at
  sign-in, by a rate limit or by the daily cap, does not wait behind it. **Not counted towards
  it:** sign-in and those checks; a decision
  while its agent or its caller's body is awaited; and work that is no request for a decision
  (evaluations, a job's slices, a draft's tests, connection checks). **Never waiting, but counted
  while they run:** a decision in a slot CDS Hooks keep, and one whose wait ran out. Each takes a
  place from the others, so with four hooks running, 4 of the 8 are left. All the organizations a
  process serves share the 8. **The longest it can add** to one decision is 5 s in all: each wait
  ends after 1 s, there can be one as the decision starts and one each time it comes back from its
  agent (or an EHR's linked record), and past 5 s it waits no more. The time its remote calls share
  moves by it, but for the one wait named above. A wait as it comes back from its agent is in the
  decision's recorded latency. One before the decision's own clock starts (as the request starts,
  with its body, or in reading an EHR's records) is in the request's latency and in
  `mendari.turns.wait_ms` only: watch those to see all the limit adds. With `MENDARI_TURNS` set
  too, that limit is the one in force while two organizations are at work, and must not be the
  larger: above 8 it stops the server at startup until this one is raised, or 0. And a request
  whose API key the process has seen then waits its turn before sign-in, 1 s at most, a replay and
  a refusal included. Each process has its own.
- **The work at once.** Each decision holds a thread for as long as its model takes. With 40
  threads and 32 decisions waiting on a slow model, 8 still serve the review queue, holds and
  readiness. Raise `MENDARI_THREADS` and `MENDARI_MAX_DECISIONS` together. Where more than one
  organization uses an instance, `MENDARI_MAX_DECISIONS_PER_ORG` (half the work at once) keeps
  one whose own service hangs from holding every slot for a deadline's length: lower it where
  many organizations each send a little, and set it 0 only where one organization may take every
  slot. The connections to the services Mendari calls follow these: each pool holds one for
  every call the work at once may make. The default is 228 connections per pool
  (28 shared slots times eight evaluation workers, plus four reserved hook slots).
  At width two allow 232 per pool, including two calls per reserved hook slot.
  With slot limits disabled and 40 threads the bound is 320 at either width.
  A call's own timeout begins once it has its
  connection. Count them among the process's open files (`ulimit -n`): a host that refuses one
  fails the call as this deployment's own, never the agent's. A name's lookup is held to its
  call's time, and one this server's resolver does not answer in time is the name's: a resolver
  outage shows as `timeout` on every agent at once, where one agent's service would show alone.
- **Repeated calls.** Keep `MENDARI_PROVIDER_DRAW_WIDTH` at `1` for ordinary service.
  In an isolated trial, setting it to `2` allows pairs within an eligible
  repeated agent service or LLM. At most one helper runs per decision,
  up to 32 per process at the defaults. A busy helper pool leaves the pair
  serial. The checker waits for the primary member. Local, canned-capable and
  shared-batch slots remain serial, as do evaluations, shadow decisions,
  connection checks and the configured status organization. The existing
  deadline, per-call charges and quotas still apply. Timing can affect which
  answers arrive before a deadline, including whether a decision automates.
  Check downstream capacity, costs and outcomes before widening. To return
  to serial operation, set the width to `1` and restart the workers.
  [ADR-0032](decisions/ADR-0032-provider-concurrency-and-availability.md)
  describes the experiment and its limits.
- **The drain** (`MENDARI_DRAIN_S`). At least the longest call an agent served here may make
  (an agent's service 15 s, an LLM 30 s unless a manifest says more; with the agent store on,
  30 s, what an agent an organization adds may take; each at most the decision's deadline,
  `MENDARI_DECISION_DEADLINE_S`, which cuts every call), and the longest wait on the database a
  decision may have under way (on Postgres a free connection's, `MENDARI_DB_CONNECT_WAIT_S`, or
  a statement's, `MENDARI_DB_STATEMENT_S`, 30 s each; a lock's, 5 s, on SQLite): what is under
  way when the stop comes keeps the time it began with, and neither a wait for a pooled
  connection nor SQLite's wait for its lock can be ended from outside it. Everything that begins
  after the stop ends with the drain: a remote call, a retry, every wait on the database, a
  decision's record and the read that answers it (2 s at least for each's first try, in the
  six seconds the server waits past the drain), a hold's tries. `mendari serve` refuses a
  drain you set shorter than the call or the wait, naming it, and says so of the default (30 s,
  unset) with what to set, and starts. A bound that is off (0) is not counted: its wait is the
  database's own, which may have none, so no drain covers it, and `mendari serve` names each such
  bound when it starts and says so (it starts all the same: off is how a bound that proves wrong
  is taken off). A verification or an export under way keeps its longer bound (10 minutes),
  and is cut at a stop that comes during it. A database that stops answering altogether has a
  statement under way ended 5 s past its bound (below), which a stop may cut.
  From the signal the server takes no new connection, its readiness's included, so take an
  instance out of its load balancer before you stop it: Kubernetes does so as it stops a pod, and
  the example's `preStop` wait (5 s) lets that reach every node first. Give the container the
  wait, the drain and ten seconds more. What is still running six seconds after the drain is
  cut: its caller gets no answer of Mendari's, and the security log says how many requests were
  cut (`stop.cut`), which is to be 0.

**On the client too.** A database that stops answering with its connection open (a host frozen
or paused, a pooler stuck) sends none of the errors its bounds would. So every connection
Mendari makes is opened with `connect_timeout` from `MENDARI_DB_CONNECT_WAIT_S` and with TCP
keepalives (30 s idle, then every 10 s, given up after 3) and a user timeout of 30 s (Linux),
which find a database host that is gone in about a minute; and each statement, `BEGIN` and
`COMMIT` is ended on the client 5 s past its bound, and the pool's check of a connection when
the wait for one ends (half a second at least, so that a connection that answers is never cut
for a try begun close to its time), its connection closed under it: refused as busy
(`store.busy`, `statement`, or `connection` for the check), or, for a `COMMIT`, an error whose
outcome is unknown. A decision's record on Postgres is two round trips, each ended on the
client 5 s past all the server may take for it
([ADR-0033](decisions/ADR-0033-fewer-round-trips-under-the-chains-lock.md)): the one that
begins it, takes the chain's lock and reads, past the lock's wait and a statement's (40 s with
the defaults); the one that writes it and commits, past two statements' (65 s). That write cut
before its answer is looked up on another connection, by its transaction (10 s at most; a
backend still running it is ended first, and waited for 2 s): committed, the decision is
answered as recorded; aborted, nothing of it was kept, and it is tried again as on a busy
database (below); not to be told, the error whose outcome is unknown, as a cut `COMMIT`'s. A
statement's bound off is off on the client too. These follow the
settings above and add none: a database URL that sets its own
(`?keepalives_idle=60&connect_timeout=10`, or `PGCONNECT_TIMEOUT`) keeps them.

A cold start can involve several waits. With the defaults, the direct Postgres
opening pipeline allows 60 seconds for the schema lock, 30 seconds for the
catalog reads and a five-second client margin. That is up to 95 seconds for
that exchange alone. A separate serving URL adds a connection and a bounded
read-only catalog check before the direct connection for each store. Connection
setup, other startup checks and the second store have their own waits.
A migration or creation uses the long statement allowance of ten minutes
for schema changes. Set the platform's startup budget for the whole sequence
and run planned migrations separately. Mendari's server runs on
Linux: its image, the one-machine install, the Kubernetes example and Vercel do, and CI tests
nothing else. Windows is no server platform of Mendari's: there the client cannot shut a
connection's socket (psycopg's is a Windows handle), so a database that stops answering is
waited for as long as the driver waits.

**Provider timeouts.** Leave `MENDARI_PROVIDER_BREAKER` unset or `off` for
ordinary service. For an approved synthetic trial, set it to `on` and
restart the workers. It works at width `1` or `2`. An unrecognized value
stops startup. The switch applies only to live caller decisions on
installed or promoted agents, including each order in a CDS hook. Shadow
decisions, the status organization, evaluations, jobs, connection checks,
tests, probes, CLI, MCP and direct library calls do not consult or update it.

Three distinct decisions within 60 seconds open a circuit for 10 seconds
when every send to that upstream ended in a full final-attempt timeout.
A valid reply clears the streak. Short deadlines, a drain that cuts a call
short, rate limits and malformed answers cannot build a streak. While open,
the call fails with `provider_unavailable` before any provider budget or
quota charge. The decision itself still counts. A refused repeat or checker
can prevent automation, and a recovered service can be skipped during cooldown.

The next eligible request after cooldown supplies one ordinary call with
its usual retry policy. No background check runs. A valid answer closes the
circuit, including a valid share of a batch. A failed or inconclusive send
restarts cooldown. A refusal before sending leaves the next request eligible.
The checker still waits for the primary.

Each worker keeps up to 1,024 entries per application, separated by
organization, provider type, resolved origin, attempt timeout and configured
model or service identity. At capacity, new upstreams keep ordinary service
and limits until an idle entry expires. Workers can recover independently.
To disable, set `MENDARI_PROVIDER_BREAKER=off`, drain the old workers and
restart. This clears history and leaves the draw width unchanged.

**A decision that was paid for is not thrown away.** A decision's record that meets a busy
database is tried again, after a wait drawn at random, for as long as its own deadline allows. If
it still cannot be recorded, the answer is a `503` that says so (`DecisionUnrecorded`: nothing of
it is kept and it has no effect, so act on none of it), what its model calls used is written to
the usage ledger anyway, and the security log says `decide.unrecorded` with the decision's id.
Their number is to be 0: one says the database cannot keep up with the load. A remote call whose
daily budget cannot be counted is not made, and spends none of its organization's quota: the
decision goes to a person, recorded, and so does one whose hold, or whose registry approval,
the database is too busy to read once its models have answered. A hold (`POST /api/holds`, and
`mendari automation hold`) is tried again for a minute: stopping automation is the one write
that is never shed.

**An evaluation the deployment cut short is never kept**: it would count a call not made as an
answer that failed, and so read safer than the agent is. What cuts it is a failure Mendari knows
for certain arose on its own side: a call whose budget could not be counted (a busy store), a
stop (from the signal an evaluation makes no new call, and one under way then is not kept), a
daily count that ran out part-way (above), its connections to the services it calls all in use,
its host short of what a connection needs at every address of the service (open files, memory),
its own egress proxy out of reach or outbound settings that make no call, and its own account at
an `llm` variant's model provider refusing its key, its credit or its rate, or a key or a
connection's sealed token it cannot send. The evaluation route saves nothing. A store job's
slice keeps the cases it decided whole before the one it was deciding, drops that one and gives
its claim back, so the next call takes it at once and pays at most for that case again, and only
when someone confirms it: where that case had calls paid for (or a save could not keep paid
cases), the answer carries no `Retry-After` and `"paid_again": true`, and the job records a
pause marker so every unconfirmed advance (including a held caller's follow-up) is refused with
the same words until an advance sends `{"pay_again": true}`. A busy store's answer is a `503` (`EvaluationUnrecorded`): run it
again once the database answers; a stop's, a full pool's and a host's are a `503`
(`EvaluationCut`): run it again, and another instance, or this one once it has room, takes it.
Your egress proxy, a key, the credit and a token that cannot be opened are a `503` with no
`Retry-After`: they fail the same until you set them right (a token, its organization's
administrator sets again). A slice's own time running out is not a busy database: where the
case it was deciding waited for the database longer than the slice had left, the slice keeps
its cases and says so (a wait to advance again, or `JobCaseUnfinished`, `time`, where that case
had paid calls).

**At your model account's rate limit an evaluation waits, and takes the account's pace.** The
provider's `429` on your account says nothing of the agent, and says when to ask again: an
evaluation waits that time (65 s at most for one wait, so a limit counted by the minute is
waited for and one counted by the hour or the day is not) and asks again, one call at a time
from the first refusal. `mendari eval` waits as long as it takes: its calls over the calls your
account answers a minute, in minutes, and it prints nothing until its report, as on any run. The
evaluation route waits about two minutes in all, then answers `429` with the provider's time and
says how many calls the account answered: ask for fewer cases, or run it as a job in the agent
store, which keeps the cases it decides and goes on at the account's pace (the console waits
the time the job says, beside its progress or as `JobWaiting`; a caller of your own that
advances it sooner has that call turned away, unbilled). A job stops, with a refusal you must
act on (`JobCaseUnfinished`), where it dropped a case it had paid calls for: most often because
one case makes more calls than your account answers in the 130 s a slice may wait part-way
through it (raise the limit), or less where a long decision deadline leaves a slice no room to
wait (below), or because the limit is one counted by the hour or the day (advance the job again
once it allows).
While an evaluation waits it uses your account's whole pace, so **live decisions on the same
key are turned away and go to a person for as long as it runs**. If that matters, give
evaluations a key of their own (`mendari eval` reads the same settings: another account behind
`AI_GATEWAY_API_KEY` or `LLM_API_KEY`), run them when live traffic is low, or raise the limit.
The same holds for `mendari test`, `probe`, `calibrate` and `written`, and for a draft's tests in
the agent store: each waits your account out, and each is refused, with what stopped it, where
this deployment and not the agent stopped one of its calls. What the agent's service does is the
agent's, and kept as it is: every answer it gives, whatever its status and whoever holds its
token, and a connection that fails, or runs past its own timeout or the decision's deadline,
would do so for a live decision too. An evaluation that was paid for is kept as a decision's
record is: its report, or a slice's cases, tried again until the decision deadline, else what
its calls used is in the usage ledger, the answer is a `503` (`EvaluationUnrecorded`; with no
`Retry-After` for a slice whose cases' calls were paid for, which advancing again pays for
again), and the security log says `eval.unrecorded`, with the reason.

**Liveness** is `GET /api/health/live`: answered with no thread, no credential and no database,
so neither slow models nor a database outage make a liveness probe restart a server that is
alive. Readiness stays `/api/health/ready` ([Status checks](operations/status-checks.md)).

**At the edge.** A per-address limit in front of Mendari takes floods before they reach it, on
`/auth/` and `/smart/` only: your proxy (§1), or on Vercel one firewall rule, 120 requests a
minute per address
([`deploy/vercel/`](https://github.com/mendari-hq/mendari/tree/main/deploy/vercel), with its
runbook). Start such a rule in log mode, read what it would have refused for 7 days, then
enforce it. Never limit `/api` or `/fhir` per address.

## 5. What leaves your network

By default, nothing. Each of these is off until you configure it:

| What | Setting | Leaves with it |
|---|---|---|
| Remote models (LLMs through Vercel AI Gateway) | `MENDARI_PROVIDERS` | The agent's declared `state_fields` only (an agent you own that declares none sends the whole input; an agent from a registry or a store must declare them) |
| Reading your FHIR server (CDS Hooks fetch, SMART, Bulk) | `MENDARI_FHIR_ALLOWED_SERVERS` | Nothing leaves; Mendari reads from servers you list |
| Alerts | `MENDARI_ALERT_WEBHOOK` | Agent ids and alert messages; an organization's id when it reaches a daily quota (no case data) |
| Trace context (W3C `traceparent`) | A tracing SDK you set, or a caller that sends the header (§7, *Traces and metrics*) | A trace's two ids and its flags, on each call made for that request to an agent's service, a model provider, your FHIR server, your EHR's and identity provider's token and key endpoints, and the alert webhook; nothing of the request |
| Shared evaluation reports | `mendari eval --share` (manual) | Whole counts only (`mendari.site-report/1`, checked by the registry): no cases, ids, dataset name, approver, subgroups or rates; cells of 1 to 9 suppressed with their complements, critical counts exact, nothing under 100 cases; `--share-out FILE` writes it to read first |

To hold remote models to the places your agreements cover, set
`MENDARI_PROVIDER_ALLOWED_ORIGINS` to the origins they may be called at, comma-separated as for
`MENDARI_FHIR_ALLOWED_SERVERS` (for example `https://models.internal.example.org` for a model
server on your network; add `https://ai-gateway.vercel.sh` for the AI Gateway). An LLM or agent
request to any other origin is then refused before it is sent (`invalid_endpoint`: the question
fails and the decision goes to a person), and an `LLM_BASE_URL` or `MENDARI_AGENT_URL` off the
list stops the server at start-up. Unset, there is no such list. Signed in, `/api/health` shows it
(`provider_allowed_origins`).

**An agent's own connection** is the one call the list can be widened for without editing it.
An organization's administrators set, per agent, the service that answers for it
(`MENDARI_AGENT_CONNECTIONS`, on unless `off`;
[ADR-0021](decisions/ADR-0021-an-agents-connection-set-in-the-console.md)). Without a list such
a connection leads to the public internet only: the server looks the name up, refuses unless
every address is public, and connects to the address it checked. With a list, the connection's
origin is on it, or an administrator of the organization that operates the deployment
(`MENDARI_OPERATOR_ORG`) allows that origin for that agent when setting the connection. An
origin allowed this way is held to the public internet as well, is kept with who allowed it
and when, and is chained (`agent_connection.origin_allowed`). Nothing set in the console
reaches this machine or your own network: only an origin on the list does. To hold every
agent to the deployment's own endpoint, set `MENDARI_AGENT_CONNECTIONS=off`.

For PHI, prefer local providers (rules), or a local model server (an OpenAI-compatible
`base_url` on your network). Use a remote model only under an agreement that covers PHI. To
keep a slot on site, set it in `MENDARI_PROVIDERS` (for example `reader=rules`).

An agent whose policy's `automation_requires` names the variants a slot must run (a model beside
the keyword rules, say) automates nothing while that slot runs another: every case goes to a
person, and each decision's reasons say what is missing.
Signed in, `/api/health` shows which variant each slot runs (`providers`) and the slots that run
no model at all (`without_model`); that a model actually answers shows in `llm.calls_today` (in
memberships mode, `mendari usage`) and in the decisions' errors.

## 6. Monitoring and governance

- **Monitoring:** the Monitoring view shows the served version's accuracy, drift and
  overrides, week by week. It compares them with the benchmark only when that measured this
  build of the agent with the providers and models this deployment runs, under the same
  governance (an approval in force or not), over the decisions made since that configuration
  started, and stratum by stratum (reviewed decisions, automated ones); otherwise it says why
  (`benchmark.reason` in `/api/monitoring`: `from_registry`, `no_benchmark`, `another_build`,
  `other_providers`, `providers_unknown` or `other_policy`), and only the checks that need no
  benchmark run: automated decisions rated wrong, overrides that doubled against the week
  before, and operational health. A deployment that runs other providers than the benchmark
  did (an LLM where it measured `rules`, say), or automates a risk level 2 or 3 agent under an
  approval the benchmark was measured without, gets only those: the benchmark says nothing about
  how that configuration should do. An agent pulled from a registry gets only those too, whatever
  benchmark it carries (`from_registry`): that is its publisher's upload, never a reference
  ([ADR-0012](decisions/ADR-0012-a-registry-that-shows-only-what-it-checked.md)). Operational health, from what each decision stored, alerts
  week over week (50 decisions or more this week):

  | Alert | Fires when |
  |---|---|
  | `provider_errors` | 5% or more of decisions had a provider error recorded (the bottom of its 95% interval), and that share doubled against the week before; on that level alone when the week before had fewer than 50 counted (just after upgrading, or a new configuration) |
  | `abstention` | with 50 or more the week before too: the abstention share doubled and rose 5 points or more (the bottom of its interval) |
  | `latency` | with 50 or more the week before too: 5% or more of decisions (the bottom of the interval) took twice the week before's p95, and 2 s or more |

  A provider error never makes a decision more automatic (policy only lowers automation): it
  goes to a person, or a rule blocks it. These alerts say the service got worse, not less safe.
  A provider error is recorded when a provider failed, or a composite's member did (the
  survivor may still have answered). Decisions recorded before this count existed are left out
  of the provider error share. Schedule it to be told when an agent degrades:
  - on a server, `GET /api/internal/monitor` with `Authorization: Bearer $CRON_SECRET` (as the
    scheduled purge) monitors each organization with decisions in the last 30 days on its own,
    leaves out the status checks' organization (`MENDARI_STATUS_ORG`), and posts one alert per
    organization to `MENDARI_ALERT_WEBHOOK`, recorded; it first sends again the alerts still
    pending, for 60 seconds at most (those left stay due). The server keeps the day: it lists
    the day's organizations, claims each before a run starts it (two runs at once never take
    the same one, and a claim a run that crashed left is taken again once it is five minutes
    old), and marks it done. A Vercel function stops at 300 seconds, so a run starts no
    organization after 180, which leaves the last one time for its posts, and the rest are the
    next run's: a run that left some is recorded `partial`, with how many, `ok` once the day is
    done, and a further run on a finished day monitors nothing and alerts nothing. The first run
    of a day sends one alert naming the organizations the day before ended with unchecked, and
    the System view's daily jobs check turns to attention for that day. Each day starts at
    another organization. Its answer holds counts only: `left` (the day's organizations not
    checked yet) and `monitored` among them. On Vercel `vercel.json` runs it at 09:00, 09:10 and
    09:20 UTC; the one-machine install calls it until none is left: six calls that start
    organizations at most, and while another run holds the rest, a call a minute, five minutes
    in all at most;
  - or `mendari monitor --db "$DATABASE_URL" --each-org` (the templates in `deploy/` run it
    daily), which reads which providers ran from the deployment records the server keeps and
    records nothing (it opens the database read-only), so it never sends a pending alert
    again. It exits 0 when every alert it found was posted, 1 on an error (one organization's
    failure is its own line, and the others still run) or on alerts with no webhook to post
    them, and 3 when one could not be posted. The Kubernetes job fails on 1 or 3 and is never
    re-run (a re-run would post every organization's alert again).
- **Daily service levels:** `GET /api/system/slo` (the `operate` permission; `?days=` 1 to 90,
  7 by default) and `mendari system slo --db "$DATABASE_URL" [--days 7] [--org <id>]` say how
  each local day of `MENDARI_TIMEZONE` went, today the last: the decisions recorded; how many had
  no provider error recorded (`available`) and their share (`availability`); the 50th, 95th and
  99th percentiles of a decision's latency in milliseconds, each by the nearest rank (a latency
  that was observed); how many ended in each outcome; and how many organizations the scheduled
  monitor listed and monitored that day (null for a day more than 7 days back, which the monitor
  no longer keeps). Beside them, as they stand when asked: the decisions that await a person
  (`review`: how many, when the oldest was made, how many minutes it has waited) and the audit
  chain's continuity (`audit`: its last event's `seq` and time, the last `audit.verify` and
  `checkpoint` runs and how they ended, the last checkpoint's time). Signed in, the decisions,
  the backlog and the monitoring are the caller's organization's (`scope`: `organization`), and
  the chain's last event, a count of every organization's, is left out; the command line and
  open mode give the deployment's (`scope`: `deployment`), or one organization's with `--org`.
  The deployment's leave out the status checks' organization (`MENDARI_STATUS_ORG`), whose
  synthetic decisions wait in review for ever, and name it under `excluded` (empty otherwise);
  `--org` with its id gives its own. It holds counts, times and fixed codes only, never an
  input, a note, a decision's id or a hash (the one id, under `excluded`, is the one you set),
  and it reads in one read-only transaction and writes nothing.
- **Governance:** agents at risk level 2 or 3 automate only after someone with the `governance`
  role approves that exact version on its Decision Card (a reference such as committee minutes,
  and an expiry). Level 4 never automates.
- **Alerts** (`MENDARI_ALERT_WEBHOOK`): the monitor's alerts and the quota alert are posted
  there as JSON (`MENDARI_ALERT_FORMAT=mendari`, the default: `source`, `delivery`, `event`,
  `organization`, `alerts`) or as a Slack message (`slack`: `{"text": ...}`). Each carries ids,
  counts and Mendari's own messages, never case text. Set `MENDARI_ALERT_SECRET` (32 random
  characters or more, `openssl rand -hex 32`) and every post is signed:
  `Mendari-Signature: t=<unix seconds>,v1=<HMAC-SHA256>`, with `Mendari-Delivery` (the alert's
  id) and `Mendari-Event`. Without a secret the server warns at startup. A post that gets no
  answer, `408`, `429` or a `5xx` is tried again (any other answer is final): `mendari monitor`
  tries up to three times and exits `3` when its alerts could not be posted (`1` when it found
  alerts and posted them; with `--each-org`, `0`); the quota alert is tried once on the
  decision's path. The server
  records each alert it sends (`alert_deliveries`: its body, status, tries, last HTTP status and
  an error code; never the URL or the secret), so one that may yet go through (no answer, `408`,
  `429`, `5xx`) stays `pending` for another try, five in all (any other answer is `failed` at
  once). Each run of `GET /api/internal/monitor` first sends the due ones again;
  `mendari monitor` records nothing and sends none again, so a deployment that wants pending
  alerts tried again schedules the route, with `CRON_SECRET`.
  After setting the webhook, check it with `mendari alerts test`, on your own machine with the
  deployment's `MENDARI_ALERT_WEBHOOK`, `MENDARI_ALERT_SECRET` and `MENDARI_ALERT_FORMAT` in its
  environment. It posts one test alert there through the same delivery, in that format and
  signed as every alert is: `event` `alerts.test`, with no alerts in it (a receiver treats it as
  nothing to do). It is tried once and recorded nowhere. It prints whether it was delivered and
  the webhook's answer, never the URL or the secret, and exits 1 when it was not delivered. It
  refuses without a webhook, and in CI (`CI` or `GITHUB_ACTIONS` set), so no job posts to a
  real webhook.
  A receiver checks the signature over the raw body:

  <!-- receiver: the recipe tests/test_alerts.py runs -->
  ```python
  import hashlib
  import hmac
  import time


  def is_mendari(secret: str, header: str, body: bytes, now: float | None = None) -> bool:
      """True when `header` (Mendari-Signature) signs `body` with `secret`, within 5 minutes."""
      fields = dict(part.split("=", 1) for part in header.split(","))
      sent = int(fields["t"])
      if abs((now or time.time()) - sent) > 300:
          return False  # an old post, replayed
      expected = hmac.new(secret.encode(), f"{sent}.".encode() + body, hashlib.sha256)
      return hmac.compare_digest(expected.hexdigest(), fields["v1"])
  ```

## 7. Logs

Mendari writes a security log to **stdout**, one JSON object per line, for incident response.
Send the container's stdout to your log system (Docker's logging driver, your Kubernetes log
collector, journald) and keep it as your policy says; Mendari keeps no log table of its own.

- **One access line per request** to `/api`, `/fhir`, `/cds-services`, `/auth` and `/smart`
  (`"event":"request"`), refused ones included, not `/api/health`, `/api/health/ready` (probes)
  or static files: `ts`, `request_id`, the `method` (`_OTHER` for one no server knows: a client
  may send any word as a method), the `route`'s template (`/api/audit/{decision_id}`, never the
  path or its query), the `status` and its `outcome`, the caller as `actor` (`user:<hash>`,
  `key:<id>`, `client:<id>`, `open` or `anonymous`), its organization (`org`) and address
  (`ip`), and the latency (`latency_ms`). A request that asked for the audit chain's lock says
  what it waited for it and held it, in milliseconds summed over its sessions (`lock_wait_ms`,
  `lock_held_ms`, [ADR-0033](decisions/ADR-0033-fewer-round-trips-under-the-chains-lock.md)): a
  session the lock refused counts its wait and no hold, one whose write's answer was cut its
  wait alone, and the agent registry's own lock none. On SQLite the registry writes to the
  engine's file and takes the same database-wide write lock (`BEGIN IMMEDIATE`), so there the
  figures are the audit store's share of that lock: the registry's holds count nowhere, and
  under a burst of publishes or claims the wait can look large beside the hold. A log drain
  sums them into the lock's share of each second across every instance.
  `scripts/lock_trigger.py`, in Mendari's source, reads whether the lock binds at your peak, the
  second condition of group commit's trigger (ADR-0033, section 5), from these lines alone. Give
  it the peak's JSON lines of every instance that writes to the database, a file each, and what a
  `COMMIT` costs there in milliseconds, which you measure (it has no default). The lines must be
  as Mendari writes them: take off any wrapper or prefix first (Docker's json-file driver keeps
  each line inside `log`, syslog puts its header before it; `docker logs` prints them bare):

  ```bash
  python3 scripts/lock_trigger.py --commit-ms 1.8 instance-a.jsonl instance-b.jsonl
  ```

  It prints `condition_2: fired` where the holds, with a `COMMIT` added for each request that
  held the lock, exceed half of some second, or where the wait exceeds the hold at the median;
  else `not_fired`. It gives no answer (exit 2) where no line has the lock's times, and
  `undetermined` (exit 2) where one of the files has none, or where a line cannot be read, unless
  some second is over the bound whatever was lost. The lock's time is a lower bound: the
  `COMMIT` is added once a request, though ADR-0033 counts each commit and a request may make
  several, and a hold whose write's answer was cut is logged as 0. So `not_fired` near the bound
  settles nothing. A line's `ts` is
  its request's end, so a hold counts in that second; `--spread` spreads it back over
  `latency_ms`. `--json` prints one object. It opens no connection, reads no clock and prints no
  actor, organization or address. Conditions 3 and 4 are not evaluated.
- **Security events**, each with a fixed `reason` code: `auth.signin.ok|refused`,
  `auth.logout`, `auth.credential.refused`, `auth.permission.refused`, `auth.origin.refused`
  (a request another site started, §2), in memberships mode `auth.organization.selected` (a
  person choosing one of their organizations), `auth.access.requested` (asking to join one,
  refused as `unknown_organization`, `member` or `open_requests`), `auth.invitation.accepted`
  (accepting an invitation, refused as `unverified`, `invalid`, `other_address` or `member`,
  with no organization) and `admin.invitation.created|revoked`,
  `admin.membership.roles_changed|removed` and `admin.access.granted|refused` (an
  organization's administrators managing its people), `smart.launch.ok|refused` (an EHR
  launch that started a session, or did not: `state_unknown`, `browser`, `token`, `id_token`,
  `issuer`, `agent`, `ehr_error` and the like), `auth.token.issued|refused`, `ratelimit.hit` (once per bucket until it has room
  again), `quota.reached`, `admin.key.created|revoked`, `admin.client.registered|revoked`,
  `governance.approved|revoked`, `admin.key.rotated`, `auth.key.replaced_used` (a rotated key
  still in use during its overlap, once per instance), `eval.run`, `export.audit|feedback`,
  `input.erased`,
  `retention.purged|refused` (the scheduled purge, with the count deleted), `phi.inputs.read` (under
  `hash` or `encrypt`: the decisions whose input or notes a reader was shown, and how many, as
  the chain's `input.read` has them) and `error.unhandled` (the exception's type and stack
  frames).
- **Adopting, connecting and operating**, from the console's Agents and System views:
  `store.pull.added|refused` (a version added to an organization's agent store from the
  deployment's registry, with its digest; or refused as `not_listed`, `key_changed`,
  `verification`, `unreachable`, `registry_answer`, `phi` or `checks`, with no id and never
  the registry's words); `admin.connection.set|cleared|checked|refused|origin_allowed` (an
  agent's connection: the agent's id and who acted, never its address or its token; a refusal
  is `checks`, `origin_not_listed`, or `not_operator` for someone who asked to allow an
  address and may not; `origin_allowed` is an operator allowing, for one agent, an address the
  provider allow-list does not name); `auth.first_admin.granted` (the first-administrator
  setting made its administrator, once, with the membership's id) and `auth.first_admin.ignored`
  (its address signed in to a database that no longer takes it); `system.audit.verified`,
  `system.alert.tested` and `system.ehr.checked` (an operator's actions in the System view,
  each with who acted and whether it passed), `system.run.unrecorded` (a scheduled job's
  run could not be recorded: the error's type) and `alert.unsent` (an alert of the log's that
  could not be sent or recorded: the error's type).
- **Never in a line:** a credential, a token, an assertion, a query value, a request body, a
  header, a name or an email, case text, or an exception's message (fields come from an
  allow-list). Under PHI mode `hash` or `encrypt`, an unhandled exception reaches the server
  as one that names only its type, so its own traceback print carries no message either.
- **Request ids.** Every response carries `X-Request-Id`, and JSON errors on `/api` repeat it
  as `request_id` (a sign-in error page shows it as a reference). Mendari takes your proxy's or
  client's `X-Request-Id` when it is 8 to 128 of `A-Za-z0-9._:-`, else makes a uuid4; on
  Vercel it is Vercel's own id. Ask users to quote it.
- **Client addresses** are only right behind a trusted proxy (`--forwarded-allow-ips`, §1).
- **Other libraries' lines.** Mendari holds httpx and psycopg's pool at WARNING, since they log
  each request's URL (a FHIR read names a Patient id) or a connection at INFO, and a host that
  gives the root logger INFO and a handler (Vercel's runtime does) would print them. Treat
  `MENDARI_ALERT_WEBHOOK` as a secret, like a credential: most webhook URLs carry their token
  in the path, and anyone who has it can post to your channel.
- **`mendari serve`** turns off uvicorn's access log, which prints query strings (a sign-in
  callback's code, a search's values). If your proxy logs requests, check what it keeps of
  query strings: credentials are refused in URLs, and FHIR searches can send their criteria in
  a POST form (`/fhir/{type}/_search`).
- **What must last** is in the audit chain as well: every input or note read, and key, client
  and governance changes. The log is for finding what happened around them. The chain's
  events for what the console's Agents view does are `store_version.created` (a version added
  from the registry, with the registry, the namespace, the signing key and the archive's
  SHA-256), `store_version.promoted|retired`, `registry_agent.approved`, and for an agent's
  connection `agent_connection.set` (the agent, the address's origin, whether it carries a
  token, who), `agent_connection.cleared` and `agent_connection.origin_allowed` (an operator
  allowed that origin for that agent: the agent, the origin, who). Never a token, nor an
  address's path. A first administrator made by the setting is chained as every membership is
  (`organization.created`, `user.recorded`, `membership.created`), each as made by
  `first-administrator setting`, never by a person.
- **The project's own Vercel deployment** (synthetic data only) keeps stdout as runtime logs:
  an hour on Hobby, a day on Pro, 30 days with Observability Plus. A log drain (Pro) keeps
  them longer; add one when the first outside developer gets a key.

### Traces and metrics

Mendari emits OpenTelemetry traces and metrics, to nobody unless you listen: it ships the
OpenTelemetry API alone, with no SDK, no exporter and no background thread. To receive them,
add your OpenTelemetry SDK and exporter to the image and set its tracer and meter providers as
the process's before the server starts, as your SDK's documentation says
([ADR-0031](decisions/ADR-0031-instruments-clock-simulation-and-telemetry.md), section 6).

- **Spans:** one for each request but the health probes (named by its method and the route's
  template), one for each decision the audit trail records (`mendari.decision`), one for each
  slot a decision asks (`mendari.provider`), and one for each exclusive session on the
  database, which holds the audit chain's lock (`mendari.db.session`).
- **Metrics:** `mendari.http.requests` and `mendari.http.duration_ms`; `mendari.decisions` (by
  agent, outcome, priority, shadow, workflow-linked) and `mendari.decision.duration_ms`, which
  count the decisions the trail holds and never an evaluation's cases, and as `error` each
  that raised instead: a failure of the engine's or its refusal of what it was asked, which a
  span's `mendari.error.type` and the request's status tell apart;
  `mendari.provider.calls` (one per slot asked, by agent, slot, variant and
  `ok` or the failure's code, evaluations included). The optional circuit also
  counts `mendari.provider.draws` at admission or a batch cache hit (`ok`,
  `timeout`, `inconclusive`, `unsent`, `refused`, `cached`) and
  `mendari.provider.attempts` for HTTP attempts including retries, both by
  agent, slot and variant. `mendari.provider.breaker` counts events only
  (`open`, `refused`, `probe`, `reopen`, `close`, `untracked`). Several
  refused draws on one upstream can share a single refusal event.
  `mendari.db.sessions` and `mendari.store.busy` (the waits on the database that ran out, by
  the wait); `mendari.db.lock_held_ms` (how long each exclusive session of the audit store held
  the audit chain's lock, by the database's kind: the server's own times where a decision's
  record gives them, and nothing for a session the lock refused or whose write's answer was
  cut, [ADR-0033](decisions/ADR-0033-fewer-round-trips-under-the-chains-lock.md));
  `mendari.decide.shed` (work that calls a model refused for want of a slot);
  `mendari.turns.waited`, `mendari.turns.forced` and `mendari.turns.wait_ms` (a decision's waits
  for its turn, those that ran out, and how long each took, by where it waited and never whose;
  none where `MENDARI_DECISIONS_AT_WORK` and `MENDARI_TURNS` are both 0);
  `mendari.decision.rebuilt` (a decision rebuilt because a hold, its registry approval or its
  risk approval changed while it was made, by the database's kind,
  [ADR-0037](decisions/ADR-0037-the-retry-contract.md)); `mendari.lock.bytes_over` (a
  list of writes sent under the audit chain's lock past its bound in bytes, by the database's
  kind: an invariant broken, which the engine's log names by its site and should never count);
  and `mendari.store.wal_truncations` (each attempt to truncate a SQLite store's write-ahead
  log, `truncated` or `incomplete`, by what made it: an `erasure`, a `purge`, or the server's
  `retry` of one an erasure left incomplete).
  Each access line
  of the security log also says what its request waited for that lock and held it
  (`lock_wait_ms`, `lock_held_ms`), which needs no SDK.
- **What they carry** is two allow-lists of attribute names, and values from Mendari's own
  vocabulary or from what you set up: a method, a route's template, a status, an outcome, a
  priority, a slot, a variant, a failure's code, the database's kind, an agent's id and version,
  and on spans only an organization's id. **Never** a path, a query, a header, a body, a name,
  a note, case text, or an exception's message: an exception that leaves a span leaves its
  type's name, in every PHI mode. A metric names the first 64 agents it hears of by id and any
  after as `other`, so the series you keep stay bounded.
- **A caller's trace** (W3C Trace Context). A request's `traceparent` is followed: with an SDK
  its span is that trace's child, and each call Mendari makes for the request (an agent's
  service, a model provider, your FHIR server, your EHR's and identity provider's token and key
  endpoints, the alert webhook) carries the span it was made in. Without an SDK the caller's
  header is passed on to those calls, and without the header nothing is added. A caller's `tracestate` is never read or passed on: it is free text of the
  caller's choosing. The ids in a `traceparent` are the caller's, kept as ids are.
- **FastAPI's own telemetry is off** in Mendari: its spans would carry each request's raw path
  and query string, and its log records an unhandled exception with its message. Leave it off,
  and do not add OpenTelemetry's contrib instrumentation for ASGI, FastAPI, httpx or your
  database driver around Mendari unless you have checked what each records: those packages
  are yours to answer for, and record URLs and statements by default.
- **A provider set after the server has begun to work** is heard within 16 observations, not
  at the next one; set before the first request, from the first.

## 8. Settings at a glance

The security settings, with their defaults. A value outside its bounds stops the server at
startup, so a typo never runs with a weaker setting.

| Setting | Default | What it does | § |
|---|---|---|---|
| `MENDARI_OIDC_ISSUER`, `MENDARI_OIDC_CLIENT_ID` | unset: open mode | Sign-in; every route then needs a role | 2 |
| `MENDARI_ACCOUNTS` | `claims` | `memberships`: organizations and roles from records, not claims (needs sign-in; [runbook](operations/accounts.md)) | 2 |
| `MENDARI_OPERATOR_ORG` | unset: in memberships mode nobody operates the deployment through the web; in claims mode every administrator does | The organization whose administrators, signed in as people, hold `operate`: the console's System view and its checks, the operator's actions (`/api/system/...`: verify the whole audit chain, send a test alert, check an EHR's connection), the whole chain's verification and the deployment records, and allowing one agent's service at a public address the provider allow-list does not name (this last needs the organization named: unset, nobody may allow one, in claims mode too). Never an API key or a client. An id no organization could have stops the server ([ADR-0022](decisions/ADR-0022-the-first-administrator-and-the-operator-organization.md)) | 2 |
| `MENDARI_BOOTSTRAP_ADMIN` | unset: nobody is made an administrator by a setting | Memberships mode, a fresh install: the sign-in e-mail address of its first administrator. The first person who signs in with it, verified by the identity provider, becomes an administrator of the operator organization (`default` where none is named). Once: the database is marked in the same step, and the setting gives nothing again, nor where that organization already has an administrator who signed in. Not an e-mail address: the server does not start | 2 |
| `MENDARI_BOOTSTRAP_ORG_NAME` | unset: named after the public address's host | What the first administrator's organization is called when the setting makes its record (1 to 200 characters) | 2 |
| `MENDARI_AGENTS_PATH` | none | Folders of your own agents (`:`-separated), searched first; when one id is found in several places the newest version is served; a relative folder is read from the working directory, and one that does not exist is skipped | 1 |
| `MENDARI_AGENTS` | every agent found | Only these agent ids are served (comma-separated; each must be found on the path): one agent per image | 1 |
| `MENDARI_PUBLIC_URL` | unset | The address people use; required for Backend Services and for CDS clients | 2 |
| `MENDARI_SESSION_IDLE_MINUTES` | 30 (5 to 120) | A session ends after this long without a request | 2 |
| `MENDARI_SESSION_MAX_HOURS` | 8 (1 to 12) | ...and this long after signing in | 2 |
| `MENDARI_TRUSTED_ORIGINS` | none | Other origins people use (a name a proxy rewrites), comma-separated | 2 |
| `MENDARI_SMART_CLIENT_ID` | unset: no EHR launch | The SMART app's client id at the EHR; turns the launch on | 2 |
| `MENDARI_SMART_EHRS` | none: with sign-in on, every launch refused | The EHRs that may launch: `<FHIR base>=<org>:view` or `:decide`, comma-separated; `<org>` is one your people sign in to (`default` without `MENDARI_OIDC_ORG_CLAIM`); read at startup | 2 |
| `MENDARI_CDS_CLIENTS` | unset: no JWT accepted anywhere | The EHRs that call CDS Hooks with their own signed tokens: a JSON list of clients, each its `id`, `title`, `iss`, `org` (`default` with sign-in off), `fhir_servers` (on the FHIR allow-list), and its keys by value (`jwks`) or one `jwks_uri` on the FHIR allow-list; optionally `sub`, `tenant`, `iss_is_fhir_server` and `origins` (the browser origins its pages call from: CORS on `/cds-services` only, never with credentials). Needs `MENDARI_PUBLIC_URL`; read at startup, and anything wrong stops the server ([Connecting an EHR](guides/connecting-an-ehr.md)) | 2 |
| `MENDARI_CDS_SANDBOX` | unset: with sign-in off, CDS Hooks answer this machine only | `1`: with sign-in off, the CDS services answer from any host, for a synthetic sandbox reached over a network (the compose sandbox's open engine; a warning at startup). Any other value but `0`, and `1` on Vercel or with sign-in on, stops the server | 2 |
| `MENDARI_SITE_CODES` | unset: no code is translated | A site's own codes, translated into the codes an agent's code sets declare, per organization: inline JSON or the path of a JSON file, `{"<org>": {"version": ..., "sets": {"<code set>": [{"system", "code", "as"}]}}}` (`default` alone with sign-in off). Read at startup and checked against the agents found: a translation must land on a code its set declares, and anything wrong stops the server. Each FHIR decision the server makes records its organization's map by version and SHA-256 (the command line, `mendari decide --fhir` and `mendari bulk dataset`, reads no map), and a decision made through a translation never automates, nor does an agent rule's BLOCK on it stand without a person ([Connecting an EHR](guides/connecting-an-ehr.md#site-codes)) | 2 |
| `MENDARI_EHR_DECLARATIONS` | unset: every source is read, and a refused one abstains | What each registered EHR does not offer, per FHIR base: inline JSON or the path of a JSON file, `{"<FHIR base>": {"org", "version", "attested_by", "reference", "not_offered": ["<R4 type>"]}}` (`default` the one organization with sign-in off). Read at startup and checked: each base on `MENDARI_FHIR_ALLOWED_SERVERS` and registered (`MENDARI_SMART_EHRS`, or a CDS client's `fhir_servers`) to its organization, each type one an agent found here reads as one of several sources of a list beside a source not declared; anything wrong stops the server. A SMART launch's decide, or a CDS hook, from that base and organization does not read a declared type for such an agent, records the declaration by version and SHA-256 on the decision, and never automates it ([Connecting an EHR](guides/connecting-an-ehr.md#what-your-ehr-does-not-offer)) | 2 |
| `MENDARI_FHIR_VALIDATION` | `warn` | The US Core and base R4 checks on FHIR input: `warn` decides input that is R4 JSON but breaks R4's other rules, with its issues recorded on the decision; `enforce` blocks it before any provider runs; `off` skips the checks. Input that is not R4 JSON is refused in every mode. Choose it for an EHR pilot before go-live | 9 |
| `MENDARI_SMART_SCOPES` | `launch openid fhirUser patient/*.rs` | What a launch asks the EHR for; with sign-in on it must keep `openid fhirUser`, and `offline_access` refuses every launch. `mendari smart check` compares each with the EHR's `scopes_supported` (`unknown` when it publishes none) | 2 |
| `MENDARI_PHI_MODE` | `encrypt` on Vercel; elsewhere `off` without sign-in or the EHR launch, and with either none (required) | `hash` or `encrypt` for real patient data; Vercel refuses `off`, so does sign-in anywhere, and so does a database once kept under `hash` or `encrypt` | 3 |
| `MENDARI_PHI_KEY` | none | 32 bytes, base64; seals inputs, evidence and notes under `encrypt` | 3 |
| `MENDARI_INPUT_HASH_KEY` | none | 32 bytes, base64, not the PHI key; required under `hash` and `encrypt` | 3 |
| `MENDARI_PHI_READ_KEYS` | none | Under `encrypt`, up to 4 keys (base64, comma-separated) the deployment opens with but never seals: the previous key during a rotation, or the next one before it becomes current | 3 |
| `MENDARI_RETENTION_DAYS` | 30 (1 to 36500) | How long kept inputs and notes are kept, by `mendari phi purge` and the scheduled purge | 3 |
| `CRON_SECRET` | unset: no scheduled purge, checkpoint or monitor | At least 16 random characters, no spaces around them: Vercel Cron's bearer token for `/api/internal/retention`, `/api/internal/checkpoint` and `/api/internal/monitor` (otherwise unused, with a warning: they stay off) | 3 |
| `MENDARI_MIGRATE` | unset, for `mendari serve` and the hosted entry point alike | Leave it unset. `on` or `off` is still taken and has no effect on an existing store, which the log says at start when it is `on`: no server start migrates one. Only `mendari migrate` (or the one-machine install's `migrate`), run by name, does. A server on an older database reads it, writes nothing and says `not_migrated` on readiness until it is migrated and the server started again ([Upgrades and going back](operations/upgrades.md)). An empty database is made at the first start. Anything but `on` or `off` stops the server | 1 |
| `MENDARI_CHECKPOINT_KEY` | unset: nothing signed or published | 32 random bytes in base64, the Ed25519 key that signs the daily checkpoint (`GET /api/audit/checkpoint`); a malformed one stops the server | 3 |
| `MENDARI_RELEASE_KEY` | unset: no release token is made, and the System view says so | 32 random bytes in base64, the Ed25519 key that signs an action's release token (`mendari.release/1`), published at `GET /.well-known/mendari-release-keys`; a malformed one stops the server | 3 |
| `MENDARI_RELEASE_NEXT_KEY` | unset | During a rotation's first step: the introduction of the next key that `mendari release-key rotate` printed, signed by `MENDARI_RELEASE_KEY` for this deployment's issuer (`MENDARI_PUBLIC_URL`), published and not yet signed with; anything else stops the server | 3 |
| `MENDARI_RELEASE_PREVIOUS_KEYS` | unset | After a rotation: the JSON list `mendari release-key rotate` printed (at most 8), each old key with the introduction it signed and its last day published (30 days on); tokens it signed are still checked until then, and not after, even while it stays listed | 3 |
| `MENDARI_RELEASE_TTL_S` | 60 (10 to 60 seconds) | How long a release token lives; never above 60. Anything else stops the server | 3 |
| `MENDARI_RECOVERY_CUSTODIAN` | unset: no erasure is recorded outside the database | The address (`https`, on another machine) of the custodian that keeps the [recovery journal](decisions/ADR-0042-erasures-survive-a-restore.md). Set with the next three or not at all. A name for this machine is refused; that the machine is really another one is yours to see to | 3 |
| `MENDARI_RECOVERY_TOKEN` | unset | The custodian's bearer token, at least 32 characters, the same on both machines | 3 |
| `MENDARI_RECOVERY_KEY` | unset | 32 random bytes in base64, the Ed25519 key that signs the journal and names the deployment. Keep a copy apart from the database's backups: without it the journal cannot be continued | 3 |
| `MENDARI_RECOVERY_TAG_KEY` | unset | 32 other random bytes in base64, which turn each erased item's id into a tag. Keep a copy apart from the backups, and from the custodian: without it nothing can be erased again from the journal, and who has both it and the journal can try ids | 3 |
| `MENDARI_RECOVERY_CA` | unset: the system's certificate authorities | The authority that signed the custodian's certificate, PEM in base64, for one of your own | 3 |
| `MENDARI_RECOVERY_HORIZON_DAYS` | 0: every erasure is carried for good | How old the oldest backup you could restore is, in days. An erasure made longer ago than that is left out when a nearly full journal begins its next generation; a restore leaves none out. Its earlier generations are kept at the custodian, and a backup older than this is recovered from them too. With 0 a journal holds about 32,000 erasures (a retention run's 90 items are one), and then refuses the next | 3 |
| `MENDARI_LOG_KEY` | unset: no head of the log over the audit trail is signed, and a server runs no integrator (its first turns with a key make the leaves) | 32 random bytes in base64, the Ed25519 key that signs the heads of the log ([ADR-0039](decisions/ADR-0039-the-log.md)); not another key's bytes. A malformed one is refused, and so is one without `MENDARI_LOG_ORIGIN`. Each process that integrates first walks the log, about 20 µs a leaf: from the checkpoint the integrator keeps under a key derived from this one (at most about 65,536 leaves behind the tip), or from leaf 0 where none holds (after a rotation, say: 21.5 s a million leaves on Postgres, measured) | 3 |
| `MENDARI_LOG_NEXT_KEY` | unset | During a rotation of the log's key: the next key, in the same form, which the log introduces and then signs with. Refused without `MENDARI_LOG_KEY`, or equal to it | 3 |
| `MENDARI_LOG_BATCH_MS` | 200 (50 to 1,000 milliseconds) | How often the events chained since are made leaves of the log under one signed head. No decision waits for it | 3 |
| `MENDARI_LOG_LAG_ALERT_S` | 300, or 3,600 on Vercel (60 to 172,800 seconds) | The maximum age of the oldest event outside any signed head before a `log.lagging` alert. The hosted schedule runs every half hour. Health shows the lag and System checks it. No alert is sent without a signing key. | 3 |
| `MENDARI_LOG_ORIGIN` | `<host>/mendari/log/<8 hex>` of `MENDARI_PUBLIC_URL` (`log.<host>/...` where the host starts with `mendari.`), else `localhost/mendari/log/<8 hex>`: the 8 lowercase hex digits drawn at random when the log is opened, so that two databases whose logs were opened apart (a staging made from a backup of production taken before the log, say) never share a name. A copy restored from a backup taken after keeps production's name: never give it production's `MENDARI_LOG_KEY` ([Starting over](operations/incident-runbook.md)) | The log's name, in every head and receipt: 1 to 255 printable ASCII characters with no space or `+`, not starting with `mendari.`. Read when the database is made or migrated, which fixes it for the log's life: set it, or `MENDARI_PUBLIC_URL`, for the process that migrates ([Upgrades and going back](operations/upgrades.md)). **Required beside `MENDARI_LOG_KEY`**, on every instance, to the name the database holds: an engine signs only the log this names. With the key and without it, the server does not start (the message says what to set); set it before the upgrade whose migration opens the log, which names the log from it, to a name no earlier log of the deployment had. Where the database names another log, an engine signs nothing and alerts `log.untrusted` (decisions go on), so a name changed in the database alone is never signed. After `mendari log reopen`, set it to the name the command printed | 3 |
| `MENDARI_MAX_BODY_BYTES` | 4 MiB (64 KiB at least) | The largest request body; a `413` above it. A body arrives within `MENDARI_DECISION_DEADLINE_S`, or this at 256 KiB/s if longer; a `408` past it | 1 |
| `MENDARI_REGISTRY_URL` | unset: the console offers no registry | The agent registry the console's Agents view searches and adds from, and the one `mendari pull` reads: https (plain http to this machine only), with no user or password in it; anything else stops the server, naming the setting and never its value. Adding a version from it also needs `MENDARI_AGENT_STORE=on` ([Adopting an agent](guides/adopting-an-agent.md)) | 5 |
| `MENDARI_AGENT_CONNECTIONS` | `on` | `off`: no organization sets its agents' connections in the console; what was set before is neither shown nor called, and every agent answers through the deployment's own `MENDARI_AGENT_URL`, or from its canned examples. Anything but `on` or `off` stops the server ([ADR-0021](decisions/ADR-0021-an-agents-connection-set-in-the-console.md)) | 5 |
| `MENDARI_REGISTRY_RECALL_CHECK_S` | 300 (1 to 604800 seconds) | How old a server's last read of the recalls of a registry its served agents came from may be before a decision for one of those agents starts another (that decision uses the last list); a recalled agent stops automating (LP-18e; [Running a registry](operations/registry.md)) | 4 |
| `MENDARI_REGISTRY_RECALL_STALE_S` | 86400 (1 to 604800 seconds, at least twice the check) | After this long without a successful read of its registry's recalls, an agent from that registry stops automating. A serverless instance starts unread, so a pulled agent waits for its first read there; `mendari decide` sees only the recall known at its last pull. These reads go to the registry an agent came from, not through `MENDARI_PROVIDER_ALLOWED_ORIGINS` | 4 |
| `MENDARI_DECISION_DEADLINE_S` | 120 (10 to 270, whole seconds) | How long one decision's remote calls may take together; past it they fail with `timeout` and a person decides, while local providers still answer | 4 |
| `MENDARI_RATE_LIMITS` | `on` with sign-in, `off` without | `on`, `log` or `off`, then overrides (`decide=1200/min:200`) | 4 |
| `MENDARI_DB_LOCK_WAIT_S`, `MENDARI_DB_STATEMENT_S`, `MENDARI_DB_IDLE_S` | 5, 30 and 15 s (0: off) | How long a transaction may wait for a lock, run one statement and sit idle; past one, a `503` with `Retry-After` ([ADR-0029](decisions/ADR-0029-every-wait-is-bounded.md)) | 4 |
| `MENDARI_DB_POOL`, `MENDARI_DB_WRITERS`, `MENDARI_DB_COUNTERS`, `MENDARI_DB_UNCHAINED`, `MENDARI_DB_CONNECT_WAIT_S` | 4, 2, 2, 2 and 30 s (0: off) | The connections a process keeps for each store, for reads, for writes to the chain, for counters and for unchained writes kept together, and how long it waits for one (a counter: the lock's bound at most) | 4 |
| `MENDARI_THREADS`, `MENDARI_MAX_DECISIONS`, `MENDARI_MAX_DECISIONS_PER_ORG` | 40, 32 (at most the threads less 8; 0: off) and half of it (0: off; with the work at once off, none unless set) | The thread pool, the work that calls a model at once (four slots kept for CDS Hooks), and one organization's share where there are several; one more is refused at once with a `503` | 4 |
| `MENDARI_TURNS` | 0 (off) | A trial: how many decisions of busy organizations a process works on at once while another organization is at work there; the rest wait their turn ([Limits and quotas](#4-limits-and-quotas)) | 4 |
| `MENDARI_DECISIONS_AT_WORK` | 8 (at most the work at once; 0: off; with the work at once off, none unless set) | How many of the decisions a process has admitted it works on at once; the rest wait, 5 s a decision at most ([Limits and quotas](#4-limits-and-quotas)) | 4 |
| `MENDARI_PROVIDER_DRAW_WIDTH` | 1 | Serial by default. Width 2 allows pairs within eligible repeated calls and keeps primary and checker in separate phases. | 4 |
| `MENDARI_PROVIDER_BREAKER` | `off` | `on` enables the experimental per-worker circuit for repeated full provider timeouts on served caller decisions. Independent of draw width. | 4 |
| `MENDARI_DRAIN_S` | 30 s (0: as long as it takes) | A stop: the server takes no new connection and each decision in flight ends by then; at least the longest call an agent here may make and the longest wait on the database, which `mendari serve` checks; give the container ten seconds more | 4 |
| `MENDARI_NOTICE_ACKNOWLEDGEMENT` | `required` | `required`: a signed-in person who may decide or review acknowledges the notice (research preview, synthetic data only) once per version when the dashboard opens, chained as `notice.acknowledged`; until then deciding, reviewing, feedback and minting an API key or client are refused (`403`, header `Mendari-Notice-Required`); `off`: a site whose own agreements replace it. Keys, clients, EHR launches and open mode are never asked | 4 |
| `MENDARI_ORG_DAILY_LIMITS` | unset: none | Per-organization daily quotas: `decisions=…,llm=…`, and its evaluations' calls `eval_llm=…` | 4 |
| `MENDARI_PRINCIPAL_DAILY_LIMIT` | unset: none | Decisions each principal may ask for a day (an order hook's draft orders each); past it `429` until midnight (sign-in only) | 4 |
| `MENDARI_PROVIDERS` | unset: each agent's default | The provider variant of each slot it applies to: `slot=variant`, or `<agent id>:slot=variant` for one agent | 5 |
| `MENDARI_LLM_DAILY_LIMIT` | 500; `none`: no limit, still counted | The deployment's daily remote calls, evaluations included; every agent's LLM calls share one budget | 4 |
| `mendari serve --proxy-headers` | on | Read the client address from `X-Forwarded-For` | 1 |
| `--forwarded-allow-ips`, `FORWARDED_ALLOW_IPS` | `127.0.0.1` (the compose template: its gateway, `172.30.0.1`) | The proxies trusted for `X-Forwarded-For`, as the engine sees them | 1 |
| `MENDARI_ALERT_WEBHOOK` | unset: no alerts posted | Where the monitor's and the quota alerts go (https; keep it as a secret) | 6 |
| `MENDARI_ALERT_FORMAT` | `mendari` | `mendari` (JSON) or `slack` | 6 |
| `MENDARI_ALERT_SECRET` | unset: unsigned, with a warning | Signs every alert (`Mendari-Signature`); 32 characters or more | 6 |
| `MENDARI_STATUS_ORG` | unset | The organization the status checks decide in, which the scheduled monitor leaves out | 6 |
| `MENDARI_REGISTRY_REVIEW_ORG` | unset: nobody reviews through the web | The one organization whose members holding `registry_reviewer` review the agent registry under this engine: the claims queue, publisher types, reviews, recalls and deletions at `/api/registry/review/...`. Needs `MENDARI_REGISTRY=on`, memberships mode and an organization with a record; otherwise the server starts, logs why and leaves reviewing off ([Registry reviewers](operations/registry.md#registry-reviewers)) | 2 |
| `MENDARI_REGISTRY` | unset: nothing mounted | `on` serves the agent registry under this engine, on its database: public reads and token-only publishing at `/registry/v1/...`, and an administrator's claims and publisher tokens at `/api/registry/...` ([Running a registry](operations/registry.md#under-the-engine)) | 2 |
| `MENDARI_REGISTRY_HUB_URL` | unset: the registry names no page | Where a registry runs (under this engine, or `mendari registry serve`): the public address of the Agent Hub that shows it, such as `https://hub.example`. With it the registry's answer for an agent's evaluation links the Hub's page, and `mendari push --evaluate` prints that link with the badge. Not an https address with nothing after its path: the registry does not start ([Publishing evaluations](guides/publishing-evaluations.md)) | 6 |
| `MENDARI_REGISTRY_SIGNING_KEY`, `MENDARI_REGISTRY_RATE_LIMITS`, `MENDARI_REGISTRY_REGRESSION` | no key (the registry recalls and counter-signs nothing); limits `on`; the regression check `on` | The registry's own settings, where one runs under this engine: the key that signs its recalls and counter-signs what it lists, its limits on reads and writes, and its regression check on a publish ([Starting a registry](operations/registry.md#starting-a-registry)) | 2 |

## 9. Before go-live

In this order: the build, the settings as the server reports them, the browser, the limits,
reads of PHI, then operations. Keep the answers with your go-live record.

- [ ] Validate the agent on your own data, with the providers your server runs:
      `mendari eval <agent> --dataset local.jsonl --provider <slot>=<variant> ...` (the command
      alone runs the agent's offline defaults, and `--provider reader=rules` runs the demo
      agent's rules), or run it from the dashboard's Evaluations view, which uses the deployed
      providers. With a remote model, the dataset goes to it.
      Bulk FHIR: `mendari bulk export` into a new folder, then `bulk dataset`; keep what both
      write outside the agent's folder. Compare with the benchmark.
- [ ] The engine image is deployed by digest (`<image>:<tag>@sha256:…`), not by tag alone.
- [ ] `MENDARI_PHI_KEY` and `MENDARI_INPUT_HASH_KEY` come from your secret manager, and they
      differ.
- [ ] Without signing in, `/api/health` shows only `status`, `version` and `sign_in: true`.
- [ ] Signed in, `/api/health` `providers` names, for every agent, only remote readers your
      agreements cover, and `without_model` lists the slots you meant to keep without a model.
- [ ] Signed in as an admin, `/api/health` shows:
      `phi_mode: encrypt`; `input_hash: hmac-sha256:<key id>` (keyed, not `sha256`);
      `rate_limits.mode: on`; `rate_limits.client_ip` equal to your browser's own public
      address (what a "what is my IP" page shows from the same machine), with
      `x_forwarded_for_used: true` behind a proxy (not the proxy's or Docker's gateway's
      address); the `sessions` policy you chose; `smart_launch: false` unless you
      need it, and then `smart_ehrs` listing exactly the EHRs you registered (§2); and only the
      providers and FHIR servers you expect.
- [ ] Daily budgets and quotas are set and visible there (`llm.daily_limit`, `org_quotas`). Choose them from a week of your traffic.
- [ ] Only if you turn on EHR launches: each EHR is registered in `MENDARI_SMART_EHRS` (§2),
      to the organization your people's sign-in gives them (`default` without
      `MENDARI_OIDC_ORG_CLAIM`), and `mendari smart check <base>`, run with the server's
      settings, reports no `fail` for it; an `unknown` for its scopes (the EHR publishes no
      `scopes_supported`) means you confirm with the EHR that it grants every scope in
      `MENDARI_SMART_SCOPES`. Then launch from the EHR in a new window or its
      embedded window (not an iframe, which fails with `browser`): the clinician sees the
      patient view alone, a decision there is in the audit trail of the registered
      organization, under the EHR's `<issuer>|<subject>` (or verified email), and a second
      launch in the same browser leaves the first window saying it was replaced.
- [ ] Only if an EHR calls with its own tokens: signed in, `/api/health` `cds_clients` lists
      exactly the clients you registered for your organization; a hook the EHR calls is in
      that organization's audit trail, asked for by `cds <id>`; the feedback the EHR sends on its
      card is chained on that decision as `card.feedback`, reported by `cds <id>`, and
      `mendari audit verify` passes after it; and a token signed with another
      key, or sent a second time, is refused with `401` and a `cds_<reason>` line in the log.
      If its pages call from a browser, `curl -i -X OPTIONS <your URL>/cds-services -H 'Origin:
      <its origin>' -H 'Access-Control-Request-Method: GET'` answers `204` naming that origin,
      and the same with any other origin answers `403` with no `Access-Control-` header.
- [ ] Only if an EHR calls Mendari or launches it: choose `MENDARI_FHIR_VALIDATION` (§8).
      Under `warn`, the default, input that is R4 JSON but breaks R4's other rules is decided
      with its issues recorded on the decision; under `enforce` it is blocked before any provider
      runs.
- [ ] Only if an EHR calls Mendari or launches it: in the first days, read the data-coverage
      record of the decisions it makes (the audit view's "What it read"). An agent reads a note
      that is only a link to a Binary only as text/plain or text/html,
      so on an EHR that sends notes as links, or as RTF, an agent that reads notes may abstain for
      most patients with one, each decision going to a person with an `info` card
      ([threat model](security/threat-model.md#residual-risks-and-assumptions)).
- [ ] Only if an EHR launches Mendari, or you export with Bulk FHIR: know what Mendari's own
      conformance runs prove and what they leave to you. Weekly, on synthetic data, Inferno's
      test kits play the other side against Mendari's engines
      ([`sandbox/inferno/README.md`](https://github.com/mendari-hq/mendari/tree/main/sandbox/inferno),
      `conformance.yml`): the SMART App Launch client suite as the EHR of a launch, and the Bulk
      Data client suite as the export's server. Each test's result is pinned, every known gap
      with its reason and requirement id. They run over plain HTTP inside Docker, so TLS (SMART
      3.01's https registration) is your deployment's to show, as are your EHR's keys, its
      requests and its own conformance; the sign-in SMART profile (`openid fhirUser`) is not
      run against Inferno (the README says why), so check a launch from your EHR as above.
      Weekly too, `terminology.yml` runs the HL7 validator over the synthetic resources the
      required offline check reads, with tx.fhir.org as its terminology server; your site's own
      codes, and the scopes your EHR grants (`mendari smart check`, above), are yours to check.
- [ ] Only if you set `MENDARI_SITE_CODES`: signed in, `/api/health` `site_codes` shows the
      version and SHA-256 of your organization's map, the same as a FHIR decision's record
      shows; and a decision whose record was read through one of its translations is
      `HUMAN_REVIEW`, with the reason `site code translated (<code set>): a person decides`.
- [ ] Only if you set `MENDARI_EHR_DECLARATIONS`: signed in, `/api/health` `ehr_declarations`
      shows each of your organization's bases with the version, SHA-256, attester, reference
      and types you meant; and a decision from that EHR shows the same `ehr_declaration`, the
      source `not_offered` in "What it read", and the reason `<list> may be incomplete: read
      without <Type>, which this EHR does not offer (declared, <attested_by>): a person
      decides`.
- [ ] Only if you turn on EHR launches: a reviewer, signed in as usual, opens the launched
      decision's id (the one the clinician's window shows, "Recorded in your organization's
      audit trail as …") in the audit trail and sees it; a HUMAN_REVIEW one is in their review
      queue. A `404` there means the EHR is registered to an organization nobody signs in to.
- [ ] The session cookie is `__Host-mendari_session` (in the browser's developer tools), and a
      session left alone past the idle time is refused ("Your session ended. Sign in again.").
- [ ] On each address people use, signed in: review a case on the dashboard and sign out, with
      no `403` "cross-site request refused" (list a rewritten name in
      `MENDARI_TRUSTED_ORIGINS`). The answers carry `Strict-Transport-Security`.
- [ ] Signed out, `/docs` shows the developer landing with "Sign-in is on here" and no agent
      names from this deployment (the examples use a fixed synthetic agent); signed in,
      `/docs/reference` shows the API reference. Neither page's browser console reports a CSP
      violation (a proxy in front must not replace Mendari's `Content-Security-Policy`).
- [ ] One API key past its decide limit gets a `429` with `Retry-After` (lower `decide` in
      `MENDARI_RATE_LIMITS` on a test instance to check), and your proxy limits `/auth/` per
      address.
- [ ] A viewer can't read an input; a reviewer can, and the read is chained: an `input.read`
      under the reviewer's verified email in the audit chain, and a `phi.inputs.read` line in
      the log.
- [ ] A viewer sees a review note only as sealed; a reviewer reads it, and
      `mendari audit verify --notes` passes.
- [ ] For an agent that writes: a decision that waits for review shows its held text to a
      reviewer and only as sealed to a viewer, a review that gives no verdict on it is refused,
      and an automated decision returns no text.
- [ ] Integrations that record outcomes send `source` as an identifier (`ehr`, not a sentence)
      and a label of the agent's primary question.
- [ ] The security log reaches your log system: a refused request (a wrong key) appears there as
      an `auth.credential.refused` line and a `request` line with the `X-Request-Id` the
      response carried, and no line holds a key, a query value or case text.
- [ ] Retention, monitoring and `mendari audit checkpoint` are scheduled (§3, *Checkpoints*);
      `mendari audit verify` passes.
- [ ] A healthcare lawyer has confirmed how long the audit history and signed reports are kept
      (at least six years here, and nothing deletes them: §3, *Retention*), and the database's
      and the backups' retention match.
- [ ] With the alert webhook set, `mendari alerts test` says `delivered`, and the receiver
      accepts its signature (§6, *Alerts*).

For the project's own public deployment (synthetic data, Vercel), the owner's launch adds, in
order:

- [ ] All of Phase 4b, then the external security review and its fixes.
- [x] `MENDARI_LLM_DAILY_LIMIT=200` and `MENDARI_ORG_DAILY_LIMITS=decisions=5000`, set for
      Production (2026-11-22; until then they were stored under the project's old
      `OPENHEALTH_*` names, which nothing reads); still to confirm in `/api/health` signed in.
- [ ] The firewall rule in [`deploy/vercel/`](https://github.com/mendari-hq/mendari/tree/main/deploy/vercel)
      added in log mode (2026-11-22), its findings read for 7 days, then enforced (from
      2026-11-29).
- [x] Vercel Authentication lifted from Production, ahead of this order, so the registry and
      the Agent Hub could read it: since then it protects Preview deployments only. Production
      holds synthetic data only and needs sign-in on everything but its public routes. The
      external review above is still to do before any real patient data.
