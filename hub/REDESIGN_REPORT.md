# Mendari Agent Hub redesign

## SUMMARY

The public Hub now leads with discovery, risk review and evidence. Clinical staff can compare declarations with registry reviews, hospital IT can trace signed results to publishers and keys, and developers can check a version and copy commands for a local evaluation. The header provides global search, Ctrl/Command K commands, audience guides, appearance and density controls.

All four public routes remain. The production build, lint, type-check and **92 browser and regression checks passed** against synthetic data. The final automated scan found no violations in 114 viewport and theme samples. Full accessibility conformance still needs human assessment.

Start with the [desktop catalog](docs/redesign/after/catalog-desktop-light.jpg), [mobile agent](docs/redesign/after/agent-mobile-light.jpg), [dark evaluation](docs/redesign/after/evaluation-tablet-dark.jpg) and [publisher](docs/redesign/after/publisher-desktop-light.jpg). Compare [before](docs/redesign/before/) and [after](docs/redesign/after/).

**Nothing has been merged, deployed or submitted as a pull request.**

## ASSUMPTIONS MADE

**Explicit requirements.** Isolate from main and concurrent work. Keep every change under hub/, preserve routes, API, clinical distinctions and permissions, use synthetic inputs, add no dependencies and push only redesign/hub-ui. All phases stayed within their time limits. I set aside no hard constraint.

**Interpretation.** The [architecture map](docs/redesign/architecture.md) describes a public read-only Next.js site. The product brief also describes an authenticated operations system. I treated those capabilities as context for the audiences. There is no account, tenant, execution, live output, log feed or privileged action in these routes. A role choice only changes the guide. Published results are aggregate evaluations, with the registry's counts and uncertainty intervals. A CLI example is text. No button executes it, shares counts, signs a release or triggers care.

I used the locked npm project, Node 24, React server pages, small client components, local fonts, native CSS and Playwright. I read the existing synthetic evaluation fixture and shipped demo version. No registry was seeded or written. The separate GET-only fixture is for local browser work.

## DECISIONS I MADE ON MY OWN

- **Direction.** I chose Atlas after prototyping [Atlas](docs/redesign/concepts/atlas.html), [Station](docs/redesign/concepts/station.html) and [Folio](docs/redesign/concepts/folio.html). Each has a filterable catalog and an IT key screen. Atlas scored 29/30. Horizontal navigation leaves more space for evidence. See the [rubric, critique and specification](docs/redesign/spec.md).
- **Discovery.** Move shell examples below the catalog. Show conflicting risk reviews next to declarations. Keep existing GET filters and offer a denser list with package IDs. From any page, type in the palette and press Enter for a registry search. Command suggestions filter locally. Public search terms appear in URLs.
- **Evidence.** Separate registry checks from publisher statements. Link directly to versions, provenance, comparisons, limits and recalls. Keep tables grouped by dataset and measure. Avoid summarizing different denominators as a single range. Retain historical comparison bookmarks, phone measurement labels and the registry's dataset-specific verdict.
- **Safety.** A failed evidence read says unavailable, and a failed signature raises an alert and withholds the pull shortcut. Recalled releases retain their warning. No new clinical or destructive action was introduced. Publisher key controls copy public identifiers only. The research warning is unchanged.
- **Persistence and performance.** Store only layout, appearance and density locally. Native form navigation remains usable with scripts disabled. Split page-specific CSS, preload the local text font and reduce client links in large result sets. The resulting JS plus CSS transfer is still about 2.1% larger on the catalog. I kept the keyboard, display and guidance features after the measured rendering and interaction times improved.

## WHAT WAS TESTED

[Baseline](docs/redesign/baseline.md) and [verification details](docs/redesign/verification.md) include captured results, contrast calculations, limitations and raw [before](docs/redesign/before.json) and [after](docs/redesign/after.json) samples.

| Check | Observed result |
| --- | --- |
| Baseline | Build, TypeScript, ESLint and all 56 checks passed, including five new journeys. Captured 24 views. |
| Prototype and foundation | Exercised filtering and key navigation at 1280 and 390 px in all three concepts. Re-ran all 56 checks after each phase. |
| Screens | Built, linted, type-checked, ran the regression suite and captured axe reviews before each screen commit. The palette interaction passed eight extra repetitions after a timing fix. |
| Final | 92 passed, including 19 visual reviews at 1440, 820 and 390 px in light and dark. Axe reported zero automated violations. |
| Edge cases | Invalid risk and version, slow response, 403, 500, refused connection, busy retry, missing or partial evidence, empty lists, revoked key, recall, failed signature, long tokens, blocked storage and clipboard denial. |
| Interaction | Keyboard search, focus return, preference and query refresh, Back, anchored links, no-script discovery, forced colors, reduced motion, 2× visual zoom, equivalent desktop reflow and 320 px. Chromium accessibility tree spot checks for command and results semantics. |

Medians of three local production runs each, in ms except CLS and bytes.

| Metric | Before | After |
| --- | ---: | ---: |
| Catalog LCP | 166.6 | 99.3 |
| Catalog interaction time, INP proxy | 56 | 48 |
| Catalog CLS | 0.000713 | 0 |
| 250 results ready | 256.9 | 191.1 |
| 200-row Decision Card ready | 179.8 | 97.7 |
| Initial catalog JavaScript and CSS, encoded bytes | 146,225 | 149,337 |

## WHAT FAILED

- The offline npm cache lacked metadata. Standard npm ci succeeded with peer warnings. The lockfile and dependency list are unchanged.
- The baseline had keyboard-inaccessible scrolling commands and tables. Commands now wrap and scrolling data regions accept focus.
- The optional axe harness initially lacked a browser-global type. Next reserved the first icon component filename for a metadata route. Both were corrected.
- Rapid palette reopening could clear the query. Restoring a theme could leave the System radio out of sync, and an initial DOM assignment failed lint. The corrected controls passed the suite.
- Early resilience tests selected framework alerts alongside product alerts and waited until the outgoing search page was gone. Scoped the alert checks and observed the visible pending frame before navigation. All original test files remain intact.
- Catalog JavaScript grew 3,485 encoded bytes. CSS decreased 373 bytes. Richer results also cost more HTML, especially at 250 entries. See the transfer breakdown in the verification notes.
- One push timed out. The next scheduled push succeeded and included it.

## WHAT COULD NOT BE VERIFIED

No real registry integration, production traffic, field INP, authenticated permission enforcement, clinical decisions or agent execution was tested. The 403 is a fixture response. A synthetic registry cannot prove signing or service compatibility. The browser checks ran in Chromium. Accessibility-tree snapshots do not verify VoiceOver or NVDA speech. Visual zoom and equivalent reflow do not prove every browser's native toolbar zoom. WCAG 2.2 AA certification, assistive technology testing and validation with hospital staff remain open.

## FEATURES BUILT BEHIND FLAGS

None in the product. All shipped features work with existing public data. Test-only switches include `HUB_SYNTHETIC=1` for special failure cases, `HUB_REVIEW=after` for captures and axe scans, and `HUB_LARGE_TABLE=1` for the performance fixture. These require deliberately running the local harness. The HTML studies label their synthetic data.

## API COORDINATION

[API coordination](API_COORDINATION.md) records why the redesign needs no contract changes and possible future service shapes for human discussion. No new endpoints or permission assumptions entered product code.

## OUT-OF-SCOPE FINDINGS

The Hub cannot currently sign users in, configure or execute a sandbox, show live results with model confidence, escalate, override, manage API keys, surface private traces, or administer SSO, roles, audits, deployment health, usage, policies and integrations. Public signing key IDs serve a different purpose from API credentials. The existing registry client combines non-404 errors in a single exception. The catalog recognizes explicit access denials from that exception's current text. A structured status would be more robust for future private views.

## PUSH STATUS

Only `origin/redesign/hub-ui` was targeted. Before each push the branch diff against main was checked for paths outside hub/. The push of developer commit `3a9c1145` failed with `Recv failure: Operation timed out`. The normal publisher push advanced from `23b0f13b` to `c30faf62`, including the developer commit. No authentication, URL or configuration changes were attempted. The phase 4 push to `fb412878` succeeded. This report is the final commit, with the live GitHub head checked separately after pushing.

## RECOMMENDED FOLLOW-UP

1. Review the safety wording, version flow and evidence tables with a clinician, hospital IT reviewer and developer.
2. Validate screen-reader announcements, browser zoom and dark theme in Safari and Firefox. Run the existing integration suite against an approved seeded test environment.
3. Measure field interaction timing and catalog size with realistic traffic. Assess the extra JS and HTML before expanding features.
4. Agree on service ownership, authorization and data handling before adding any operational console.

## HOW TO REVIEW AND MERGE

Worktree `/Users/marcsaint-jour/Documents/hub-redesign` on `redesign/hub-ui`, based on `079ed81f`. **Nothing has been merged.** A human owns review and merge. The original checkout is untouched by the redesign.

Use Node 24, the lockfile and matching Playwright Chromium. Choose unused ports. The examples below use the ports from this review, now released. In the first terminal, from the isolated checkout, start the synthetic registry.

```sh
cd /Users/marcsaint-jour/Documents/hub-redesign/hub
npm ci
node tests/catalog-fixture.mjs 45411
```

In the second terminal run the checks, then preview the production build at [localhost](http://127.0.0.1:45412). The visual run rewrites the review captures. Omit both HUB_REVIEW and HUB_SCREENS for a non-capturing run.

```sh
cd /Users/marcsaint-jour/Documents/hub-redesign/hub
export REGISTRY_URL=http://127.0.0.1:45411 HUB_TEST_PORT=45310 CI=1 HUB_SYNTHETIC=1
npm run lint && npm run typecheck && npm run build
HUB_REVIEW=after HUB_SCREENS=catalog,agent,evaluation,comparison,evidence,publisher,empty,failure,missing,palette,preferences,guide,shell,local,revoked,unlisted,list,denied,partial npm test -- --workers=4 --reporter=dot
node_modules/.bin/next start -H 127.0.0.1 -p 45412
```

For performance, use a separate fixture on 45413 with `HUB_LARGE_TABLE=1` and point the preview's REGISTRY_URL to it before starting the preview. Run `node tests/measure.mjs http://127.0.0.1:45412` in a third terminal.

Review with `git log --oneline main..redesign/hub-ui`, `git diff --name-only main...redesign/hub-ui` and `git diff main...redesign/hub-ui -- hub/app hub/tests` from the worktree root. Verify the remote hash with `git ls-remote --heads origin redesign/hub-ui`. Use the normal human review and merge process after sign-off.
