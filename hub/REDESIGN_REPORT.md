# Mendari Agent Hub and public site

## SUMMARY

The public Hub uses a responsive workspace and a results explorer driven by the existing registry. The [mendari.co preview](docs/redesign/mendari-co/) shares the same typography, color system and original line illustrations. The two local previews link to each other. Neither was deployed or merged.

[Catalog](docs/redesign/workspace/desktop.png) · [Mobile catalog](docs/redesign/workspace/mobile.png) · [Charts](docs/redesign/workspace/results.png) · [Exact tables](docs/redesign/workspace/table.png) · [Website](docs/redesign/workspace/website.png) · [Website on mobile](docs/redesign/workspace/website-mobile.png)

At review, the public [catalog](https://mendari-agent-hub.vercel.app/) listed one release, Portal Message Agent 0.3.0. Its [published evaluation](https://mendari-agent-hub.vercel.app/agents/mendari/portal-message-agent/evaluation) covers 600 synthetic cases, including 114 critical cases. The registry reported no site evidence. The model configuration's counts are publisher signed. The registry reran the rules configuration and matched it. These aggregate results do not establish clinical performance.

## ASSUMPTIONS MADE

**Explicit requirements.** Keep the redesign in the isolated worktree on redesign/hub-ui and every change inside hub/. Preserve the registry, API, auth, permissions, deployment configuration and dependencies. Add no fake functionality or clinical data. The later requests added results visualizations, real registry data and a matching mendari.co design. The work stayed within the phase time limits. No hard constraint was set aside.

**Interpretation.** The [architecture map](docs/redesign/architecture.md) identifies four public read-only routes. The three audiences have different questions about the same evidence. Their guide changes instructions only. Display and sorting controls operate on the presentation. All agent, publisher, key and evaluation records in the live Hub come from existing GET requests. No account or operational capability is simulated.

The public site belongs to the separate web/ directory. The explicit hub-only boundary is still in force, so the working site is provided as a four-file replacement under hub/docs/redesign/mendari-co/. Its preview server reads the unchanged web/ legal pages, fonts and assets. A human must apply the four reviewed files to web/ separately. Merging the Hub branch alone will not change mendari.co.

## DECISIONS I MADE ON MY OWN

- I chose [Atlas](docs/redesign/concepts/atlas.html) over [Station](docs/redesign/concepts/station.html) and [Folio](docs/redesign/concepts/folio.html) in the [initial design study](docs/redesign/spec.md). The second pass replaced the banner and horizontal header with a collapsible workspace. Search and the first result now appear together on a phone. Package art is decorative, independent of verification and performance.
- I replaced the earlier nine-item design fixture with the actual public catalog in the live preview. I removed the showcase switch, invented listings, associated screenshots and local saved-agent feature from the branch tip. The earlier development commit remains in history. Browser tests use standalone fixtures for edge cases, clearly separated from the live previews.
- A single result has an expanded card and a version-specific evaluation read. Only an evaluated record matching the agent ID, version and digest with verified signatures can show charts. For larger lists, cards and compact rows offer quick inspection, sorting and keyboard preview without retrieving every evaluation. The palette includes the current document's sections.
- The outcome ring shows only complete distributions. The critical-case figure switches between detection and automation, each with its own denominator. Comparison plots preserve registry ordering and show intervals. Switching measures never recomputes a winner. Missing, excluded, recalled and insufficient evidence remain explicit. Each dataset stays separate.
- For the website, I retained the tested offline decision and the 12-example smoke test, its limitations, command text and all legal notices. The page has no scripts, external fonts or simulated console. The live Hub evaluation on 600 cases is a distinct test. The preview remaps only Hub links to localhost.

## WHAT WAS TESTED

[Baseline](docs/redesign/baseline.md) · [Final verification and numerical contrast](docs/redesign/verification.md) · [Browser samples before](docs/redesign/before.json) and [after](docs/redesign/after.json)

| Check | Observed result |
| --- | --- |
| Baseline | Production build, TypeScript, ESLint and all 56 checks passed. Captured 24 views. |
| Study and foundation | Exercised the three filterable concepts and key screens at 1280 and 390 px. Re-ran the baseline suite after both phases. |
| Final Hub | Production build, lint and type-check passed. All 105 checks passed, with 132 automated visual and accessibility samples and zero reported violations. The keyboard navigation test passed eight extra repetitions. |
| Live registry | Verified the published digest and synthetic provenance, both outcome distributions and critical counts, all four comparison measures, intervals, versioned table cells, filtering, preview, publisher keys and missing site reports. |
| Website | 32 automated scans on four routes with both themes and four widths. Also checked no-script operation, keyboard access, local fragments, external destinations and navigation between previews. |
| Lab performance | Catalog LCP 166.6 → 84.3 ms. Interaction proxy 56 → 48 ms. CLS 0.000713 → 0. Large table 179.8 → 124.2 ms. Median of three local fixture runs. |

## WHAT FAILED

- Offline npm metadata was incomplete. Normal npm ci succeeded with peer warnings. The lockfile did not change.
- The first baseline flagged inaccessible scrolling commands and tables. Commands wrap and data regions have keyboard focus. The optional axe harness initially lacked a browser global type, and an icon component initially collided with a Next.js metadata route. Both were corrected.
- Browser tests exposed stale search text on rapid palette reopening, appearance settings out of sync after refresh and a keyboard shortcut racing a native GET. Updated the controls, registered the shortcut earlier and added a check that navigation had finished before testing the new document. Extra runs passed.
- Earlier test selectors matched multiple framework or product alerts and missed an outgoing document's loading frame. They now scope alerts and sample that frame. A live filter check initially used a literal label match and was repeated successfully against the exposed combobox. New tests for the removed bookmark feature were replaced with registry navigation and version checks. Existing upstream regression files remain unchanged.
- The development overlay's injected styles conflicted with the existing CSP. Used production builds without relaxing CSP. Converted screenshots to the repository's supported PNG format.
- JS plus CSS grew from 146,225 to 160,087 encoded bytes for the catalog, an additional 13,862 bytes. The live single-result page also needs one versioned evaluation request. The request streams separately from the catalog.
- One early push timed out. The next scheduled push included it.

## WHAT COULD NOT BE VERIFIED

The suite did not run a new model, independently verify cryptographic signatures, validate patient-care use, measure production INP or use real patient data. The model results were not independently reproduced by this review. There were no real site reports to inspect. Operational sign-in, tenant permissions and write actions do not exist here. The denial scenario uses a test-only 403.

Chromium accessibility snapshots, axe, visual zoom and reflow checks do not substitute for screen-reader speech, testing every browser's native zoom or a complete WCAG 2.2 AA audit. Static site tests checked displayed commands and expected example content. They did not execute publishing, installation or clinical workflows. Repository-wide Python tests were outside scope.

## FEATURES BUILT BEHIND FLAGS

No simulated product feature is present. Only test and review utilities use switches. HUB_SYNTHETIC enables isolated failure tests, HUB_REVIEW captures browser samples, and HUB_LARGE_TABLE enables the benchmark dataset. MENDARI_SITE_PREVIEW_PORT connects the Hub to a local website preview. Omit it to retain the public website address.

## API COORDINATION

The existing read-only endpoints cover these screens. [API coordination](API_COORDINATION.md) describes potential future contracts for discussion. No backend, data, permissions or API changes were necessary.

## OUT-OF-SCOPE FINDINGS

This client does not expose private execution, clinical override, deployment, identity, logs or policy management. None was added. The existing registry client collapses non-404 errors into one exception. The catalog recognizes access denials by the existing message. A structured status would be more robust for future private screens.

## PUSH STATUS

Only origin/redesign/hub-ui was targeted. The path check ran before each push. The early push of 3a9c1145 failed with `Recv failure: Operation timed out`. The scheduled publisher push advanced to c30faf62 and included it. The workspace, registry-backed charts and website preview pushed successfully at 8f639f74, d6698b69 and 1dc4e98b. No authentication or remote changes. Final report synchronization is verified separately after pushing.

## RECOMMENDED FOLLOW-UP

1. Have a clinician, IT reviewer and developer assess the wording, local testing instructions and evidence hierarchy.
2. Check speech and native zoom in Safari and Firefox. Measure field performance, particularly the extra assets and evaluation request.
3. Review the static preview separately before transferring its four files into the website project. Retain its existing fonts, legal text, contact files and deployment settings.

## HOW TO REVIEW AND MERGE

Worktree `/Users/marcsaint-jour/Documents/hub-redesign` on `redesign/hub-ui`, based on `079ed81f`. **Nothing was merged.** Review with `git log --oneline main..redesign/hub-ui`, `git diff --name-only main...redesign/hub-ui` and `git diff main...redesign/hub-ui -- hub/app hub/tests` from the worktree root. A human owns the review and merge. No pull request was opened and no deployment performed.

Use Node 24 and matching Playwright Chromium. For fresh previews, use two available ports. The example pair below is already running at handoff. The application reads the trusted public registry over HTTPS. Use only public search terms.

```sh
cd /Users/marcsaint-jour/Documents/hub-redesign/hub
npm ci
npm run lint && npm run typecheck && npm run build
REGISTRY_URL=https://openhealth-hub-gray.vercel.app/registry MENDARI_SITE_PREVIEW_PORT=45417 node_modules/.bin/next start -H 127.0.0.1 -p 53804
```

In a second terminal in hub/, run `node tests/preview-site.mjs 45417 53804`. Use `node tests/public-site.mjs http://127.0.0.1:45417` to verify the four site routes.

For regression checks use separate terminals in hub/. Start `node tests/catalog-fixture.mjs 45411` in one. Run the following in the other. Omit HUB_REVIEW and HUB_SCREENS to avoid rewriting screenshots.

```sh
export REGISTRY_URL=http://127.0.0.1:45411 HUB_TEST_PORT=45310 CI=1 HUB_SYNTHETIC=1
HUB_REVIEW=after HUB_SCREENS=catalog,agent,evaluation,comparison,evidence,publisher,empty,failure,missing,palette,preferences,guide,shell,local,revoked,unlisted,list,denied,partial,preview,charts,single npm test -- --workers=4 --reporter=dot
```

For a performance run, start a separate fixture with `HUB_LARGE_TABLE=1 node tests/catalog-fixture.mjs 45413`. Point a separate built preview at that fixture on port 45412 and run `node tests/measure.mjs http://127.0.0.1:45412`.
