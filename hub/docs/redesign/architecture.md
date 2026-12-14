# Hub at baseline · 079ed81f

The Hub is a public, read-only directory of signed packages and published evaluations. All visitors get the same four routes. There is no identity, tenant, role check or account session in the Hub. The three audiences below describe tasks, never access levels.

| Browser route | Registry GET under `/v1` | Purpose |
| --- | --- | --- |
| `/` | `/search` | Search by `q`, `risk`, `standard`, `publisher_type`. Count matching agents, distinct verified or institutional publishers and standards. |
| `/agents/{namespace}/{name}` | `/agents/{namespace}/{name}` and its `/site-evidence` in parallel, then `/{version}/evaluations` under the same agent | Show the latest available version, registry checks, publisher claims, test results, site counts, recalls, version list and Decision Card. If all versions are recalled, only the warning and recalls remain. |
| Agent path + `/evaluation` | Agent path + `/evaluation?version=…`, optional `/badge.svg` on the latest | Compare published configurations by dataset. Show provenance, intervals, signatures, exclusions and limits. Only the registry's `comparison.best` names a winner. Older links select a version. |
| `/publishers/{namespace}` | `/namespaces/{namespace}` | List public signing key identifiers, revocation dates and links back to published agents. |

## User journeys

- **Clinical staff** search a task, read the declared risk and review status, then check the Decision Card and evidence limits before considering local assessment.
- **Hospital IT** inspect an agent's signature, digest, review, recalls and evidence. Follow the evaluation signatures to publisher keys and back to the package.
- **Developers** select a version's evidence, compare signed configurations and copy the CLI pull command or evaluation badge. The browser never runs the CLI.
- Sign-in, agent configuration and execution, patient-specific results, overrides, logs, traces, administration and deployment are absent. There are no browser actions here to test for those flows.

## Rendering and state

Node 24, npm lockfile, Next.js 16 App Router, React 19 and strict TypeScript. Dynamic server pages use `lib/registry.ts` with `REGISTRY_URL`. `REGISTRY_PUBLIC_URL` can supply a public badge address. Reads bypass cache, time out after 10 seconds per attempt and retry eligible 503 responses with Retry-After up to twice. A missing resource leads to the shared 404, missing search results to an empty catalog. Primary read failures show an outage alert. Secondary evidence failures can be reported independently. The root error boundary handles unexpected rendering failures.

`app/layout.tsx` supplies the preview notice, skip link, navigation, main and footer. `app/globals.css` holds CSS tokens, system themes and local fonts. `proxy.ts` applies per-request security headers. The GET search form persists filters in the URL and submits on select changes through `SearchBar`. `CopyCommand` holds transient clipboard feedback. No central state store. `lib/figures.ts` and `lib/evaluation.ts` format evidence, `forest.tsx` pairs plots with tables and React Markdown with GFM renders the registry's card.

Playwright exercises production builds against a sample registry, a refused connection and a dedicated evaluation-state fixture. Lint and type checks use ESLint and TypeScript.
