# E7. Key-material inventory and canary

Rows 10 (no key lives in the environment) and 11 (nothing leaks) of the E7 plan,
section 3. This work is test-only. Settings reading, `install.py` output and
the deploy templates are unchanged. Keys stay in the environment, and moving
them out is still blocked.

## What was built

- `tests/contracts/secret_settings.json`: 160 settings. 130 are read by the package and 30 are
  set by the templates and `install.py` for other programs (Postgres, the proxy, the jobs
  container and the SMART sandbox). Each one has a class:
  - 12 `secret_key`;
  - 17 `credential` (14 read by the package; `POSTGRES_PASSWORD`, `PGPASSWORD` and `SECRET` are
    other programs');
  - 3 `public_key`;
  - the rest `non_secret`.

  The file also lists the 18 dynamic read sites and the names each one is given, the
  `MENDARI_LOG_ARCHIVE_` prefix and the one sandbox literal (`SECRET`, the launcher's
  fixed value for synthetic data).
- `tests/support/environment_reads.py` reads the source of `src/mendari` as syntax trees and
  never imports it. It finds these reads:
  - `os.environ.get`, `.pop`, `.setdefault` and `os.getenv`;
  - subscripts;
  - `in os.environ` tests;
  - the same reads on a mapping named `environ`, and `environ` and `getenv` imported from `os`
    under any name.

  It resolves literals, module constants, imported constants and `module.CONSTANT`. Any other
  read is reported as a dynamic site, named `module:function`. The scan traces the names each
  site is given: the argument at every call of the helper in the package, its default, the items
  of a loop's tuple or list, and a local variable's values. It reports any name it cannot trace.
- `tests/test_secret_settings.py` checks these rules:
  - A name the package reads must be in the inventory.
  - Every package entry in the inventory must still be read.
  - A new dynamic site fails until it is listed.
  - The names listed for a dynamic site are exactly the ones traced to it. A new name passed to a
    listed helper fails, with or without the `MENDARI_` prefix, and so does one that cannot be
    traced.
  - Every `MENDARI_` string in the source must be listed.
  - `install.MANAGED` contains only listed settings, and `install.GENERATED` contains only
    secrets. The secrets the installer writes are exactly the ones it generates plus the two a
    person gives it.
  - The compose files set only listed settings. They give a secret only by `${...}` reference
    to a secret, with no default.
  - The Kubernetes ConfigMap, including its commented-out keys, holds no secret. Its
    `--from-literal` names are all secrets.
  - Control packages are read in every form the scan knows, and three calls that cannot be traced
    are reported.
- `tests/test_key_canary.py` draws a fresh value for each of the 26 secrets the package reads:
  32-byte base64 keys, an EC private key in PEM, addresses whose password or path is the
  secret, and tokens. It searches for the raw, base64, URL-safe base64, hex, PEM body,
  JSON-escaped and percent-encoded forms of each value's text. For a 32-byte key, whose setting is
  already base64 text, it also searches for the key's own bytes in hex, in base64 and URL-safe
  base64 (padded or not) and as Python shows them (`repr`, also inside JSON), plus the bytes
  themselves in files. It searches these surfaces:
  - A server on SQLite with all secrets but one set. It runs with sign-in (the fake identity
    provider), PHI mode `encrypt`, both log keys with their names, the registry mounted, and
    the agent bearer sent to the calm agent service. The test sends these requests:
    - readiness and health, signed out and signed in;
    - a decision refused without sign-in;
    - a scheduled job with the wrong bearer;
    - the sign-in callback;
    - a decision and its audit record;
    - three error paths.

    The test checks every response body and header, standard output, standard error, every
    logger record and every span and measurement.
  - Four CLI child processes with a clean environment (`PATH`, a home, `TMPDIR` and the planted
    values): `audit verify`, `phi rotate --check` and `migrate --check` on that server's
    database, and an argument the CLI does not accept.
  - Exception chains, with cause, hidden context, arguments and traceback, from these failures:
    - a sealed value that names a missing key;
    - a value whose GCM tag fails, with its `InvalidTag` context;
    - PHI, log, release and checkpoint keys, each malformed as invalid base64 and as 35 bytes;
    - the log settings a start reads, refused for an incomplete hosted archive (its mapping key alone).
  - Every file under the test folder, including the database. The in-process server's
    `tempfile` folder and the child's `TMPDIR` both point there.

  A failure reports only counts, the surface, the class and the encoding. It never reports a
  value or a setting's name.
- Controls. They write each encoding from the secret itself (`leaks`), separately from the forms the
  search uses:
  - Each encoding of each secret is found in text and in a file of its own, and the key's bytes
    are found in a file. Two hundred more drawn keys are found in every encoding.
  - A server with a leaking stub turned on is caught in every encoding of both classes, in its
    responses, its log, its telemetry and a temporary file it writes.
  - A child process that prints two secrets is caught (as raw text only), and so is an error whose
    hidden context holds a key's bytes.
  - Removing an inventory entry or adding a stale one fails seven of the inventory tests.

## Result

No planted value was found in any encoding on any surface. No redaction was needed.

## Known gaps

None of these gaps is asserted as covered.

- The scan sees reads in Mendari's own source only. Libraries also read the environment on
  their own:
  - libpq's `PG*` (the site jobs set `PGPASSWORD`);
  - httpx's proxy variables;
  - the Vercel library's `VERCEL_OIDC_TOKEN`;
  - a deployment's own OpenTelemetry SDK variables.
- An encoding not listed above is not searched. Examples are a key encoded from the middle of a
  longer value (its base64 groups then fall elsewhere), a key as a list of integers, base32, and
  anything compressed or encrypted.
- A read through a mapping not named `environ`, or through `os.environ.copy()`, is not seen. The
  control test shows `mapping.get` is not seen.
- These secrets are planted, but the canary does not run the paths that use them:
  - `MENDARI_SMART_CLIENT_SECRET` (no SMART launch);
  - `MENDARI_BULK_PRIVATE_KEY` (no Bulk export);
  - `MENDARI_KEY` and `AGENT_TOKEN` (the agent kit is not run);
  - the registry's admin and publisher tokens (no registry route is called);
  - `MENDARI_ALERT_WEBHOOK` and `MENDARI_ALERT_SECRET` (no alert is triggered, and posts are
    stubbed);
  - `LLM_API_KEY` and `AI_GATEWAY_API_KEY` (the fixture agent calls no model);
  - the database URLs (the server and CLI are given SQLite paths explicitly).
- `MENDARI_LOG_ARCHIVE_MAPPING_KEY` is checked only in a refused start. A working archive needs
  Vercel production and S3.
- The canary does not run Postgres, the MCP server, a child's own descendants, or the
  `deploy/vercel` and on-prem templates.
- Values derived from a key (key ids, HMACs, public keys) are not searched. They are meant to be
  public.
- Hosted and disconnected-site custody, and a manager adapter, need authorized disposable
  installations, as section 3 says.

## Run

```sh
uv run pytest tests/test_secret_settings.py tests/test_key_canary.py -n 6
```
